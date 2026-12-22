# 03 · 并发原语 FIFO 单点唤醒与防 GC 丢唤醒改造（对应评估编号 #20）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `03 / 57`（第 1 波：基础设施与底层安全底座） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#20` |
| 严重级别 | `P1`（由 `P0` 下调：惊群与不公平属实测/确定性问题；GC 丢唤醒属潜在理论风险，尚无稳定业务复现） |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 B：改用 `collections.deque[asyncio.Future]` 实现严格 FIFO 槽位直转交与 $O(1)$ 单点唤醒 |
| 前置依赖 | 无 |
| 后续受影响任务 | `04`、`08`、`20`、`49` |

## 一、问题描述与精确代码定位

- `utils/concurrency.py:170`：`set_limit()` 中调用 `loop.create_task(self._wake_waiters())`，未保存返回 Task 的强引用。
- `utils/concurrency.py:172-174`：`_wake_waiters()` 内调用 `self._condition.notify_all()`，无差别唤醒全部等待协程。
- `utils/concurrency.py:190-191`：`acquire()` 通过 `while self._active >= self._limit: await self._condition.wait()` 等待。
- `utils/concurrency.py:235, 247`：`release()` 先同步递减 `self._active -= 1`，再调用无强引用的 `loop.create_task(self._wake_waiters())`。

## 二、根因、触发条件与实证影响

1. **GC 丢唤醒（潜在理论风险，非当前已复现 P0）**：Python 3.12 事件循环对 `create_task()` 返回对象仅保留弱引用，官方 `asyncio.create_task` 文档明确警示必须保存强引用。理论高 GC 压力下刚创建尚未调度的 `_wake_waiters()` Task 存在被回收导致丢唤醒的风险；但目前仅基于静态分析推断、**尚无当前业务下的稳定复现证据**，因此整体严重级别定为 `P1`（不过改用 `deque[asyncio.Future]` 写法极简、可一并消除该隐患）。
2. **$O(N^2)$ 惊群效应**：每释放 1 个许可都执行 `notify_all()` 唤醒全部 $N$ 个等待者争抢 1 个槽位，其余 $N-1$ 个被迫再次挂起。在批量独立分析（如 `E09` 的 496 个排队任务）或上百个字段/表格同时排队时，事件循环 CPU 严重空转；且 `set_limit()` 缩容时也会触发无意义全员唤醒。
3. **不公平插队饥饿**：`release()` 同步减 `_active` 后唤醒延迟到下一个事件循环 tick，新到达的 `acquire()` 可在此窗口直接抢走名额，导致早期排队任务长期饥饿。
4. **实证依据**：`notify_all()` 惊群与无强引用 `create_task()` 均已静态逐行核实（Python 官方 `asyncio.create_task` 文档警示必须保存强引用）；GC 丢唤醒本身尚未在当前业务中稳定复现，故定级为 `P1` 并随 `deque[Future]` 方案一并根除。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `ObservableLimiter` 全部对外接口（`acquire`/`release`/`available`/`context`/`set_limit`/`snapshot`）、`_holders` 令牌校验、`_wait_samples` / `_total_wait_samples` 统计、事件记录 `_record_event` 完全兼容。
- 彻底移除 `asyncio.Condition` 与 `loop.create_task(self._wake_waiters())`。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。
- 内部数据结构变更：`ObservableLimiter` 增加 `self._waiters: deque[asyncio.Future[None]] = deque()`，移除 `self._condition` 与 `_wake_waiters()`。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/concurrency.py`（`ObservableLimiter` 核心重构）**
   - **辅助方法 `_pop_next_waiter()`**：循环从 `self._waiters` 左侧弹出，跳过 `fut.done()`（已被取消）的 Future；返回第一个未完成 Future 或 `None`。
   - **辅助方法 `_grant_token(safe_metadata, started, was_queued) -> int`**：统一执行 `_active += 1`（或转交时复用已计数的槽位）、分配 `_next_token`、写入 `_holders`、记录等待分位样本和压入 `_token_stack`。
   - **`acquire(metadata=None)`**：
     ```python
     # 严格 FIFO：只有存在空位且前面无人排队时才能直接通过
     if self._active < self._limit and not self._waiters:
         return self._grant_token(safe_metadata, started, was_queued=False)

     fut = asyncio.get_running_loop().create_future()
     self._waiters.append(fut)
     self._queued += 1
     _record_event(self._loop_id, self.event_pool_id, "queued", safe_metadata)
     try:
         await fut
     except BaseException:
         self._queued -= 1
         if fut.done() and not fut.cancelled():
             # 关键防丢许可：已收到 release() 直转交的槽位，但自身恰在此时被取消
             # 必须立刻把该槽位转交给下一个等待者或归还 _active
             self._handoff_or_decrement()
         raise
     # 注意：fut 被 set_result(None) 时，release() 已为本协程保留了 _active 槽位（未递减）
     self._queued -= 1
     return self._grant_token_from_handoff(safe_metadata, started)
     ```
   - **`_handoff_or_decrement()`**：
     ```python
     while self._waiters:
         nxt = self._waiters.popleft()
         if not nxt.done():
             if self._active <= self._limit:
                 nxt.set_result(None)
                 return
             # 缩容场景：当前活跃数仍高于新上限，不再继续转交
             self._waiters.appendleft(nxt)
             break
     self._active -= 1
     ```
   - **`release(token=None)`**：校验 `token in self._holders` → 弹出 `_holders` → `_completed += 1` → `_record_event("complete")` → 调用 `self._handoff_or_decrement()`（同步、$O(1)$、零 `create_task`、绝不插队）。
   - **`set_limit(limit: int)`**：校验 `limit >= 1` → 更新 `self._limit = limit` → 若扩容则执行：
     ```python
     while self._active < self._limit:
         nxt = self._pop_next_waiter()
         if nxt is None:
             break
         self._active += 1
         nxt.set_result(None)
     ```
     缩容时不唤醒任何人，自然等待存量任务归还。
   - **重要边界**：注意 `self._queued` 的统计口径与 `self._active` 的精确配对——当 `fut.set_result(None)` 到被唤醒协程真正执行到 `self._queued -= 1` 之间，`self._active` 已占位（含被转交槽位），`snapshot()` 可准确反映实时活跃与等待，但需保证若被唤醒协程在未运行前被取消，`except BaseException` 一定执行 `_handoff_or_decrement()`。

### 3.4 兼容性与防踩坑注意事项
- `available()` 仍返回 `max(0, self._limit - self._active)`；当存在排队等待者时，`self._active >= self._limit` 成立，不会误报有空位。
- 在同一 tick 内连续 `release()` 多次时，若前一个 `fut` 已 `set_result` 但还没调度运行，此时 `_active` 并未递减，下一个 `release()` 会弹出第二个等待者并保持 `_active` 不变，语义严格等价于“两个槽位分别直转交给前两个排队者”。
- 缩容场景下，当 `_active > _limit` 时，`_handoff_or_decrement()` 必须将未用槽位扣减 `_active -= 1` 而**不**再唤醒 `nxt`（并把 `nxt` 放回队首），直到 `_active` 降到 `_limit` 以下。
- 移除对 `self._condition` 的任何内部引用（排查测试文件是否直接访问了私有属性 `_condition`）。

## 四、测试计划与验收标准

1. **GC 压力防丢唤醒测试**：500 个协程排队 `limit=4`，每次 `release` 前后强制调用 `gc.collect()`，重复 50 轮，断言全部 500 个任务完成、`_active == 0`、`_queued == 0`、`len(_waiters) == 0`。
2. **严格 FIFO 公平性测试**：`limit=1`，先让 T1–T20 依次入队，T0 释放后新任务 T21 尝试插队，断言执行顺序严格为 `T1, T2, ..., T20, T21`。
3. **取消转交防丢许可测试**：在 `fut.set_result(None)` 之后、协程恢复执行之前立刻调用 `task.cancel()`，断言槽位被正确转交给下一等待者或 `_active` 归零，绝不出现许可泄漏。
4. **动态扩缩容测试**：`limit=2` 排队 10 个，扩容到 `5` 断言立刻精确唤醒 `3` 个（共 `5` 活跃）；缩容到 `1` 断言不唤醒且前 4 个释放时 `_active` 逐步降至 `1` 后才允许后续进入。
5. **兼容回归**：重跑 `tests/test_concurrency_runtime.py`、`tests/test_concurrency_wait_metrics.py`、`tests/test_pipeline_gate.py`。
6. **量化验收红线**：500 并发排队压测无任何挂死、单次 `release` 不再产生额外 `asyncio.Task`。
