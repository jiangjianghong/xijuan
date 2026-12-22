# 48 · Agent 多实例 MySQL 原子租约锁与全局会话限流（对应评估编号 #47）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `48 / 57`（第 7 波：Agent 与会话子系统多进程高并发治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#47` |
| 严重级别 | `P1` |
| 来源 | `延续 E17 + 新发现` |
| 最终采纳方案 | **多进程/多实例共用同一 MySQL 原子租约锁**（`agent_conversation` 增租约 3 列 + UUID 归一化小写 + 首轮预生成 ID 带锁入库 + 原子 CAS 409 + 心跳续约 + `max_active_agent_sessions`） |
| 前置依赖 | `02-多实例启动锁与自动迁移版本快路径优化.md`、`13-持久任务表租约恢复与多版本状态机底座.md` |
| 后续受影响任务 | `49`、`51`、`52` |

## 一、问题描述与精确代码定位

- `xijuan_agent/router.py:60, 363-390, 487-492`：`AgentRunRequest.conversation_id` 未 `.strip().lower()`；首轮创建 `turn_lock=None` 并在进入流之前就已通过 SSE 交付新 ID。
- `service/agent_conversation_service.py:38-52`：`_CONVERSATION_TURN_LOCKS` 为单进程内存 `WeakValueDictionary`。
- `model/database.py:17`：MySQL `utf8mb4` 默认排序规则大小写不敏感。

## 二、根因、触发条件与实证影响

1. **多进程/多实例完全无互斥（用户明确部署场景）**：两个实例共用同一 MySQL 时，内存 `WeakValueDictionary` 锁互相不可见，打到不同实例的同会话续聊会直接并行执行，导致事件交错、`get_model_state` 读旧与 `model_state` 后写覆盖。
2. **首轮无锁竞态（`E17`）**：首轮未持锁且先发出了新 `conversation_id`，第二轮续聊可立刻抢入并发。
3. **大小写绕过内存锁（`N12`）**：`"abc-123"` 与 `"ABC-123"` 在 MySQL `*_ci` 排序规则下命中同一行，在 Python 内存字典里却拿到两把不同的锁。
4. **无全局最大活跃会话限制**：突发并发可先全量预加载文件快照耗爆内存与连接池，再全堆在 `global_llm` 队列。
5. **实证依据**：**已复现 `E17`**（首轮 200、续聊 200、第三轮 409）；**已实证 `N12`**（`case_variant_both_acquired: true`）。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束（按用户确认）
- **零外部中间件**：直接使用多实例共享的 MySQL 实现**跨进程原子租约锁**（与 `13` 的 `job_run` 租约设计完全同构）。
- 保留清晰的 409 冲突响应；实例崩溃后最多 `TTL=60s` 自动过期释放，永不永久死锁。

### 3.2 数据模型 / 配置变更（纳入 `02` 迁移并递增 `CURRENT_SCHEMA_VERSION`）
- `agent_conversation` 表新增 3 列：
  ```sql
  ALTER TABLE agent_conversation
      ADD COLUMN active_turn_id VARCHAR(64) NULL,
      ADD COLUMN turn_lock_owner VARCHAR(128) NULL,
      ADD COLUMN turn_lock_expires_at DATETIME NULL;
  ```
- 新增索引（可选辅助全局并发统计）：`KEY ix_agent_conv_lock_exp (turn_lock_expires_at)`。
- `utils/config.py` `AgentConfig` 新增可选字段（支持热配置）：
  - `turn_lock_ttl_seconds: int = Field(60, ge=20, le=300)`
  - `max_active_sessions: int = Field(20, ge=1, le=500)`（设为进程内或按活跃租约数限流，默认建议先按全库活跃租约数 `COUNT(*)` 控制以跨实例生效）

### 3.3 分文件改造清单与核心实现逻辑

1. **`xijuan_agent/router.py`**
   - `AgentRunRequest.conversation_id`：校验合法 UUID 格式并强制归一化为 `value.strip().lower()`。
   - **首轮预生成 UUID 并带锁创建**：若 `payload.conversation_id` 为空，先在内存生成小写 `cid = str(uuid4())` 与 `turn_id = str(uuid4())`，**随首条 `INSERT` 直接写入租约列**，然后再向外发出 `conversation_id` SSE 事件！
   - 入口先检查全局活跃会话数（`WHERE turn_lock_expires_at > NOW()`），达 `max_active_sessions` 直接返回 **HTTP 429**。

2. **`service/agent_conversation_service.py`**
   - 实现跨进程原子租约锁方法（全部使用 MySQL `NOW()`，防跨主机时钟漂移）：
     - **`try_acquire_turn_lease(conversation_id, turn_id, owner, ttl)`**：
       ```sql
       UPDATE agent_conversation
       SET active_turn_id = :turn_id,
           turn_lock_owner = :owner,
           turn_lock_expires_at = DATE_ADD(NOW(), INTERVAL :ttl SECOND)
       WHERE conversation_id = :cid
         AND (turn_lock_expires_at IS NULL OR turn_lock_expires_at < NOW())
       ```
       `rowcount == 0` 立即返回 `False`（路由返回 **HTTP 409**）。
     - **`renew_turn_lease(conversation_id, turn_id, owner, ttl)`**：后台心跳协程每 `ttl // 3` 秒（默认 20s）续约一次（`WHERE conversation_id=:cid AND active_turn_id=:tid AND turn_lock_owner=:owner`）；发现 `rowcount == 0` 说明锁已丢失，主动取消当前轮流式执行。
     - **`release_turn_lease(conversation_id, turn_id)`**：**严格在终态/取消事件落库之后调用**（联动 `51`），按 `WHERE conversation_id=:cid AND active_turn_id=:tid` 精准清零三列（绝不误释放下一轮的锁！）。
   - 同时可保留内存 `WeakValueDictionary` 仅作可选本机快速拦截，正确性 100% 由 MySQL 租约保障。

### 3.4 兼容性与防踩坑注意事项
- 确认历史已有 `agent_conversation.conversation_id` 均为小写 UUID（如存在大写，在 `02` 迁移中提示或兼容）。
- 若 `AgentStreamingResponse` 首帧 `send` 抛任意非预期异常（不仅限 `OSError`/`CancelledError`），在 `finally` 中仍须按 `active_turn_id` 执行 `shield` 释放租约。
- `PATCH /agent/conversations/{id}` 与 `52` 的 30 天清理同样需尊重 `turn_lock_expires_at > NOW()`。

## 四、测试计划与验收标准（本地 `127.0.0.1` MySQL）

1. **回归 `E17` 首轮并发测试**：首轮未结束时立刻带着首帧 SSE 返回的 `conversation_id` 发起续聊，断言续聊返回 **HTTP 409**。
2. **回归 `N12` 大小写绕过测试**：同时发起 `'abc-...'` 与 `'ABC-...'`（经校验归一化后一致），断言 1 个 200、1 个 **409**。
3. **跨进程多实例互斥测试**：启动两个独立服务实例/进程（各自无共享内存）同时对同一 `conversation_id` 调 `try_acquire_turn_lease`，断言恰好 **1 个成功、1 个失败**。
4. **崩溃过期自动恢复测试**：手工将 `turn_lock_expires_at` 设为 `NOW() - 5s`，断言新请求成功接管并写入新 `active_turn_id`；旧 `turn_id` 尝试释放时 `rowcount == 0` 不误删新锁。
5. **全局会话上限测试**：设 `max_active_sessions=2`，断言第 3 路活跃请求返回 **HTTP 429**。
