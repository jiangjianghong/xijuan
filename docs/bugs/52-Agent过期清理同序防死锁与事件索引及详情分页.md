# 52 · Agent 过期清理同序防死锁与事件索引及详情分页（对应评估编号 #49）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `52 / 57`（第 7 波：Agent 与会话子系统多进程高并发治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#49` |
| 严重级别 | `P1` |
| 来源 | `延续 + 深化` |
| 最终采纳方案 | 方案 A：`FOR UPDATE SKIP LOCKED` 父行同序分批清理（`LIMIT 100`）依赖 `ON DELETE CASCADE` + 移出启动同步阻塞 + 迁移分批化 + 补建复合索引与详情游标分页 + 仅保留最新 `model_state` + 补齐 `DELETE /agent/conversations/{id}` |
| 前置依赖 | `02-多实例启动锁与自动迁移版本快路径优化.md`、`48-Agent多实例MySQL原子租约锁与全局会话限流.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `service/agent_conversation_retention_service.py:24-56`：先无锁查过期 `conversation_id` 列表，再按 **`attachment → event → conversation`** 反向顺序逐表删除；无 `LIMIT` 单事务全量删（含大 `MEDIUMBLOB` 附件）；在服务启动阶段同步执行。
- `service/agent_conversation_service.py:55-102`：`migrate_legacy_agent_conversations` 每次启动无 `WHERE` 全表扫描历史会话。
- `service/agent_conversation_service.py:294-306, 373-414, 768-778, 829-840`：`get_model_state`、会话详情与追问生成全量拉取会话下的**全部历史事件（包含每轮重复保存的完整 `model_state` 快照）**。
- `model/tables.py:81-83`：`agent_conversation_event` 仅建 `(conversation_id, event_id)` 索引，缺 `(conversation_id, event_type, event_id)` 与 `(conversation_id, turn_id, event_type)`；`agent_conversation` 列表查询缺 `(updated_at, created_at, conversation_id)` 复合索引；系统未提供 `DELETE /agent/conversations/{id}` 删除接口。

## 二、根因、触发条件与实证影响

1. **严格反向锁序死锁（MySQL 1213）**：线上写入/续聊链路锁序为 `agent_conversation (FOR UPDATE) → event / attachment`，而清理任务锁序恰好相反为 `attachment → event → conversation`。当清理周期与临期会话续聊并发撞车时，必然构成 InnoDB 死锁环路。
2. **TOCTOU 误删活跃会话与单事务阻塞**：先查后删期间不复查 `updated_at < cutoff`、也不检查租约锁或活跃状态，刚好在临界点被续聊的会话会被直接误删；无 `LIMIT` 单事务删除大量带 `MEDIUMBLOB` 附件行容易撑爆 undo log / `max_allowed_packet` 并卡死启动。
3. **启动全表扫描与详情读放大**：每次启动无条件扫描全表执行存量迁移；每轮对话都追加一份完整 `model_state` 事件快照，长对话详情与追问接口拉取数据量随轮次呈 $O(N^2)$ 膨胀，缺按 `event_type` / `turn_id` 的复合索引。
4. **实证依据**：静态逐行核实保留清理、迁移、查询 SQL 与 `model/tables.py` 索引定义。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 多实例部署下（联动 `02` 与 `48`），清理任务必须天然支持多实例并发运行不死锁、不误删、不互相阻塞。
- 锁序统一严格为：**父表 `agent_conversation` 在前，子表依赖外键 `ON DELETE CASCADE` 自动清理**。
- 详情分页与 `model_state` 裁剪需保持前端现有消息渲染与续聊语义兼容。

### 3.2 数据模型 / 配置变更
- **`agent_conversation_event` 新增复合索引**：
  - `idx_ace_conv_type_event (conversation_id, event_type, event_id)`（加速查最新 `model_state` 与排除 `model_state` 查展示事件）；
  - `idx_ace_conv_turn_type (conversation_id, turn_id, event_type)`（加速追问、取消收尾按轮次查询）。
- **`agent_conversation` 新增复合索引**：
  - `idx_ac_updated_created_id (updated_at, created_at, conversation_id)`（加速会话列表倒序分页与过期扫描）。
- **验证外键级联**：确认 `agent_conversation_event.conversation_id` 与 `agent_conversation_attachment.conversation_id` 均已声明 `ON DELETE CASCADE`；若存量库缺少外键约束，则在迁移脚本中补齐或在锁父行后显式按 `event → attachment` 同父子顺序删除。
- 全部 DDL 接入 `02` 的轻量自动迁移（受 `GET_LOCK` + `schema_meta` 版本快路径保护）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`service/agent_conversation_retention_service.py:24-56`**
   - 改为**分批同序循环清理**，每批独立事务、`LIMIT 100`：
     ```sql
     SELECT conversation_id
     FROM agent_conversation
     WHERE updated_at < :cutoff
       AND (turn_lock_expires_at IS NULL OR turn_lock_expires_at < NOW(6))
     ORDER BY conversation_id
     LIMIT 100
     FOR UPDATE SKIP LOCKED
     ```
   - 拿到锁定父行 ID 列表后，再次排除本进程活跃内存租约中的 ID（双保险）；直接执行：
     ```sql
     DELETE FROM agent_conversation WHERE conversation_id IN (:ids)
     ```
     依赖 `ON DELETE CASCADE` 自动级联清除对应 `event` 与 `attachment`；每批立刻 `commit()`，若本批删除行数 `< 100` 则结束本轮，否则短暂 `await asyncio.sleep(0.05)` 让出数据库 I/O。
   - **移出启动同步阻塞**：服务启动时不再同步执行全量清理，交由后台定时任务（异步 delay 启动后按周期循环）执行。

2. **`service/agent_conversation_service.py:55-102`**
   - `migrate_legacy_agent_conversations` 改为仅扫描**尚未迁移**的记录（例如 `WHERE schema_version < :target` 或通过 `02` 的 `schema_meta` 版本号控制跳过），且按主键游标 `LIMIT 200` 分批处理提交，避免每次启动全表锁读。

3. **`service/agent_conversation_service.py:294-306, 373-414, 768-778, 829-840`**
   - **`model_state` 仅留最新 1 份**：每轮写入新 `model_state` 时覆盖更新（或同事务删除该会话旧的 `model_state` 事件 / 迁入 `agent_conversation` 独立快照列，推荐在 `agent_conversation` 仅保存最新快照或保留同事务 `DELETE old model_state`），彻底阻止历史体积滚雪球。
   - **`get_model_state()`** 走 `(conversation_id, event_type, event_id)` 索引 `WHERE event_type = 'model_state' ORDER BY event_id DESC LIMIT 1`。
   - **详情接口游标分页**：默认 `WHERE event_type != 'model_state'`，支持 `before_event_id` + `limit`（默认如 200，上限 500）倒序取一页后反转为正序返回 `{items, next_cursor, has_more}`（向后兼容：未传游标时返回最近一页）。
   - **追问生成查询**只按 `turn_id` 走 `(conversation_id, turn_id, event_type)` 取目标轮次问答文本，不再加载全部历史。

4. **`xijuan_agent/router.py`（补齐删除接口）**
   - 新增 `DELETE /agent/conversations/{conversation_id}`：
     - 使用与清理任务相同的父行锁 `SELECT ... FOR UPDATE` 检查 `turn_lock_expires_at`；
     - 若存在活跃未过期租约，返回 HTTP `409`（提示会话正在生成中，请先停止或稍后删除）；
     - 否则删除父行（级联清理事件与附件）并提交，返回 `{"deleted": true, "conversation_id": ...}`。

### 3.4 兼容性与防踩坑注意事项
- MySQL 8.0+ 原生支持 `FOR UPDATE SKIP LOCKED`；执行 `DELETE ... IN (:ids)` 前若 ID 列表为空直接跳过提交。
- 在大表添加复合索引时建议使用 `ALGORITHM=INPLACE, LOCK=NONE`（若引擎/版本允许），避免在线 DDL 长期锁写。
- 详情接口默认过滤 `event_type != 'model_state'` 前，先确认前端 `ui/js/agent.js` 不依赖 `model_state` 渲染任何 UI。
- 若存在删除 `File` 时需同步清理引用该文件的会话附件或标记失效的需求，需明确只清理附件关联元数据而不误删整个用户对话正文。

## 四、测试计划与验收标准

1. **反向锁序死锁压测（本地 127.0.0.1 MySQL）**：构造 50 条临界过期会话，并发启动 2 个清理协程与 10 个续聊写入协程交叉操作同一批 `conversation_id`，断言 **零 MySQL 1213 死锁**、且持有有效 `turn_lock_expires_at` 或 `updated_at >= cutoff` 的会话 **0 条被误删**。
2. **分批提交与非阻塞启动验证**：预置 250 条过期会话，验证单批最多删 100 条并执行 3 批独立事务；启动应用时清理任务不阻塞 `/health` 就绪。
3. **执行计划与查询体积验证**：对 `get_model_state`、详情分页与列表接口执行 `EXPLAIN`，断言命中新复合索引且无 `filesort`/全表扫；构造 20 轮对话后查详情接口，断言响应中不含任何 `model_state` 事件且数据库内仅保留最新 1 份 `model_state`。
4. **删除接口验证**：会话生成中调用 `DELETE /agent/conversations/{id}` 返回 `409`；空闲会话调用返回 `200` 且事件/附件表对应记录全部级联清空。
5. **量化验收红线**：零 1213 死锁、零 TOCTOU 误删、详情响应不再回传全量历史 `model_state`。
