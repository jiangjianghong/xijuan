# 51 · Agent 断连关流保序与标题并发覆盖及追问防击穿（对应评估编号 #48）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `51 / 57`（第 7 波：Agent 与会话子系统多进程高并发治理） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#48` |
| 严重级别 | `P1` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：`shield + timeout(3s)` 先关流写取消终态再释放租约 + `finally` 取消 `title_task` 与全链路 `aclosing` + 条件 `UPDATE` 防标题覆写 + `suggestions` single-flight 与负缓存 |
| 前置依赖 | `33-LLM流式EOF防重放与全调用方aclosing防令牌泄漏.md`、`48-Agent多实例MySQL原子租约锁与全局会话限流.md` |
| 后续受影响任务 | 无 |

## 一、问题描述与精确代码定位

- `xijuan_agent/router.py:35-52, 493-500, 515-654`：`AgentStreamingResponse` 关闭顺序颠倒（先关迭代器解锁、后写取消终态）；`:636` 仅捕获 `CancelledError`，遗漏 `aclose()` 注入的 `GeneratorExit`，导致 `title_task` 变孤儿任务持续占 `global_llm`；`source.aclose()` 未受 `shield` 保护；`title_task` 建在 `token_usage_scope` 外未计费且 `await title_task` 拖住 `done` 与租约。
- `xijuan_agent/agent.py:703, 878-880` 与 `xijuan_agent/context.py:1230-1236`：内层 `agent_stream` / `_stream_turn` 未包 `contextlib.aclosing`，`window.close()` 吞掉取消异常，导致断连时底层 LLM 令牌延迟释放甚至泄漏。
- `service/agent_conversation_service.py:318-334, 470-543`：`generate_title` 虽已在调用 LLM 前（`:515-520`）与写回前（`:526-531`）两次检查了 `row.title_edited` 和 `row.title_generation_count != question_count`，但 `update_conversation` 与 `generate_title` 均无 `FOR UPDATE` 且未使用原子条件 `UPDATE ... WHERE title_edited=0 AND title_generation_count=:n`；在 `:525 session.get()` 与 `:534 commit()` 之间的窄窗口内（MySQL `REPEATABLE READ`），并发手动改名仍存在 TOCTOU 丢更新风险；标题 prompt 未截断（最高可达约 6 万字）。
- `service/agent_conversation_service.py:763-859`：`generate_follow_up_questions`（`POST .../suggestions`）无 `(conversation_id, turn_id)` single-flight 合并与负缓存，并发 N 次请求调 N 次 LLM 并丢弃 N-1 份结果；失败或空数组也不缓存，导致重复烧 token。

## 二、根因、触发条件与实证影响

1. **先解锁再写取消终态竞态**：客户端断开 SSE 后，`AgentStreamingResponse` 先执行 `body_iterator.aclose()` 触发 `finally: release_turn_lock()`，随后才调用 `persist_cancelled_turn()`。在多实例高并发下，新续聊请求可在无锁空窗抢入并基于未闭合的轮次历史写入冲突事件。
2. **孤儿 `title_task` 与令牌泄漏**：异步迭代器被 `aclose()` 时 Python 注入的是 `GeneratorExit`（继承自 `BaseException`），`:636` 的 `except asyncio.CancelledError` 无法拦截，导致后台 `title_task` 继续占用 `global_llm` 信号量；同时内层流缺 `aclosing`、`window.close()` 吞取消，放大断连时的信号量泄漏与连接滞留。
3. **标题窄窗口 TOCTOU 竞态与长 prompt 浪费**：当前代码已在 LLM 调用前和写回前做了两次前置检查，并非无条件覆盖；但 `:525 session.get()` 到 `:534 commit()` 之间缺乏行锁或原子条件 `UPDATE`，用户恰在此窄窗口内手动改名时仍可能被并发提交覆写（TOCTOU / `REPEATABLE READ` 丢更新）。此外首轮问题若含超长粘贴文本，未截断直塞标题 prompt 会无谓消耗数万 token 并拖慢 `done` 释放。
4. **追问接口并发击穿**：同一轮对话被多标签页、前端重试或连点同时触发 `suggestions`，N 路并发直击 LLM，造成 N 倍延迟与费用；若返回空列表或偶发报错，下次打开详情又会反复触发调用。
5. **实证依据**：静态逐行核实 `router.py`、`agent.py`、`context.py` 与 `agent_conversation_service.py` 控制流。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 Agent SSE 事件名与载荷结构、标题字段及追问接口响应契约向后兼容。
- 严格遵循「**先完成取消收尾与落库，最后释放 MySQL 原子租约锁**」的不变量（与 `48` 的租约锁配合）。
- 不吞 `CancelledError` / `GeneratorExit`，清理路径必须在有界超时内完成，避免客户端断连拖挂 worker。

### 3.2 数据模型 / 配置变更
- 核对 `agent_conversation` 表具备以下列（若缺失随迁移补齐）：
  - `title_edited TINYINT(1) NOT NULL DEFAULT 0`（用户手动改名置 `1`）；
  - `title_generation_count INT NOT NULL DEFAULT 0`（每次发起自动标题生成递增或校验期望代次）。
- 无新增 YAML 必填配置项；清理超时与负缓存 TTL 先作为模块常量（`CANCEL_CLEANUP_TIMEOUT_SEC = 3.0`、`TITLE_PROMPT_MAX_CHARS = 500`、`SUGGESTION_NEG_CACHE_TTL_SEC = 60.0`）。

### 3.3 分文件改造清单与核心实现逻辑

1. **`xijuan_agent/router.py:35-52, 493-500, 515-654`**
   - 调整 `AgentStreamingResponse` 断连关闭时序：
     1. 取消并等待内部流生成器时，把 `source.aclose()` 与 `persist_cancelled_turn()` 放进**同一 `asyncio.shield` + `asyncio.timeout(3.0)` 保护块**（若超时则记警告日志并继续释放租约，防止僵尸锁）；
     2. **严格在 `persist_cancelled_turn()` 完成（或超时兜底）之后**，才调用 `release_turn_lease()`（对应 `48` 的原子租约释放）。
   - 将 `_event_stream` 中的 `title_task` 清理移入 `finally` 块（覆盖正常结束、`CancelledError` 与 `GeneratorExit`）：
     - 若 `title_task` 尚未完成且非正常待下发标题阶段，立即 `title_task.cancel()` 并以 `with suppress(asyncio.CancelledError, Exception): await asyncio.wait_for(title_task, timeout=1.0)` 收敛；
     - 标题生成本身改为在 `token_usage_scope` 内执行（或在独立轻量后台任务中记录 token 账单），不拖住主 SSE `done` 与 `turn_lock` 的及时释放。
   - 外层对 `agent_stream` 使用 `contextlib.aclosing`。

2. **`xijuan_agent/agent.py:703, 878-880` & `xijuan_agent/context.py:1230-1236`**
   - 内层 `_stream_turn` 及所有消费 LLM 流式迭代器的位置统一用 `async with contextlib.aclosing(...)`，确保断连瞬间立即向上游断开 HTTP 流并归还 `global_llm` 令牌（联动 `33`）。
   - 修复 `window.close()`：不再无条件吞掉 `asyncio.CancelledError` / `GeneratorExit`，清理本地资源后继续向外传播取消语义。

3. **`service/agent_conversation_service.py:318-334, 470-543`**
   - `update_conversation` 手动改名时，在同一 `UPDATE` 中原子置 `title_edited = 1` 并自增 `title_generation_count = title_generation_count + 1`。
   - `generate_title` 改造：
     - 进入 LLM 前将单条用户提问截断至 `<= 500` 字符（多轮仅取首轮摘要）；
     - 写回数据库改为条件原子更新：
       ```sql
       UPDATE agent_conversation
       SET title = :title,
           title_generation_count = title_generation_count + 1,
           updated_at = updated_at
       WHERE conversation_id = :id
         AND title_edited = 0
         AND title_generation_count = :expected_count
       ```
     - 若 `rowcount == 0`，说明用户在生成期间已手动改名或被另一任务更新，直接放弃写回并记 `debug` 日志，避免覆盖且不误抬高 `updated_at` 排序。

4. **`service/agent_conversation_service.py:763-859`**
   - 为 `generate_follow_up_questions` 增加进程内 single-flight 合并与短 TTL 负缓存：
     - 使用 `weakref.WeakValueDictionary[tuple[str, str], asyncio.Task]`（key 为 `(conversation_id, turn_id)`）合并并发请求，确保同轮次在途期间仅启动 1 个 LLM 任务；
     - 维护有界 TTL 负缓存（如 `dict` + 最大容量 1024，TTL 60s）：当 LLM 返回空列表或抛出非瞬态异常时记录冷却时间，窗口内直接返回 `[]` 而不再重复请求 LLM；
     - 单飞任务本身需在创建时捕获异常并通过负缓存收口，避免无人等待的 task 告警；跨进程并发时可再配合数据库已有 `follow_up_questions` 字段检查（二次确认已生成则直接返回）。

### 3.4 兼容性与防踩坑注意事项
- `asyncio.shield` 内超时后不能丢弃被取消任务的异常，必须为其挂载回调或 `await` 收敛，避免 `Task exception was never retrieved`。
- `title_task` 若改为脱钩主 SSE 执行，必须注意在进程关闭（lifespan shutdown）时统一 cancel/drain 后台标题任务，且不再持有请求级已关闭的 `AsyncSession`（需自建短会话）。
- `generate_title` 条件更新中保持 `updated_at = updated_at`（防止 MySQL `ON UPDATE CURRENT_TIMESTAMP` 因异步标题回写意外把会话顶到列表最前）。
- `suggestions` 的 `WeakValueDictionary` 在 Python 中对 `asyncio.Task` 的强引用需由调用方栈帧维持，并确保在 `finally` 或 `done_callback` 中清理键，防止弱引用残留或复用已失败的 Task。

## 四、测试计划与验收标准

1. **断连关流保序单测**：构造慢 `persist_cancelled_turn()`（如延迟 200ms）与记录调用序列的 mock `release_turn_lease()`，模拟客户端断连触发 `aclose()`，断言事件顺序严格为 `source.aclose -> persist_cancelled_turn -> release_turn_lease`，且在 `persist_cancelled_turn` 完成前发起的新续聊会被 `48` 的租约锁拦截（返回 409）。
2. **`GeneratorExit` 取消 `title_task` 验证**：在 SSE 流刚创建 `title_task` 后主动调用 `await stream.aclose()`，断言 `title_task.cancelled()` 为 `True`（或已收敛退出），`global_llm` 令牌计数器归零、无孤儿任务。
3. **标题条件更新防覆盖验证**：模拟 `generate_title` 在途期间并发调用 `update_conversation(title="手动标题")`，随后让 `generate_title` 返回 `"AI标题"`，断言数据库中标题仍为 `"手动标题"` 且 `title_edited = 1`；同时验证超长 10,000 字问题被截断到 `<= 500` 字传入 LLM。
4. **追问 single-flight 与负缓存验证**：对同一 `(conversation_id, turn_id)` 发起 5 路并发 `POST .../suggestions`，断言 LLM 仅被调用 **`1` 次**且 5 个请求均获得相同结果；mock LLM 返回 `[]` 后 60s 内再次请求 3 次，断言 LLM 调用次数不增加。
5. **量化验收红线**：断连瞬间零新续聊抢入未闭合终态；用户改名后零异步覆写；5 路并发追问 LLM 调用严格 `= 1`；断连后零 `global_llm` 令牌滞留。
