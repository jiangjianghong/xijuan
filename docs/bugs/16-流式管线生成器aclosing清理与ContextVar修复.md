# 16 · 流式管线生成器 aclosing 清理与 ContextVar 修复（对应评估编号 #06）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `16 / 57`（第 2 波：核心索引、状态机与多实例数据一致性） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#06` |
| 严重级别 | `P0` |
| 来源 | `本次新发现` |
| 最终采纳方案 | 方案 A：自定义 `ClosingStreamingResponse` + 全部 6 处内层生成器包裹 `aclosing()` + `finally` 收尾 + 消除跨 `yield` `ContextVar` 持有 |
| 前置依赖 | `01-数据库引擎超时与密码编码及流式连接解耦.md`、`15-管线完成态唯一提交与防通知取消降级.md` |
| 后续受影响任务 | `17`、`18` |

## 一、问题描述与精确代码定位

- `service/pipeline_service.py:189, 415, 464, 941, 1195, 1245`：内层异步生成器（`_parse_file_with_stream_progress`、`run_extraction_stream`、`run_analysis_stream`）均为裸 `async for`，未包裹 `contextlib.aclosing()`。
- `service/pipeline_service.py:506-520, 1287-1301`：`run_pipeline_stream` 与 `run_from_stage_stream` 仅捕获 `CancelledError`/`Exception`，未捕获 `GeneratorExit`（`BaseException`）。
- `blue_print/file_router.py:595-632, 1074-1086`：流式路由生成器内 `log_context` 跨 `yield` 持有 `ContextVar`。
- `service/pipeline_gate.py:77`：`limiter_context` 在 `pipeline_slot` 内跨 `yield` 持有 `ContextVar`。
- `service/invocation_log_service.py:87, 90`：`token_usage_scope` 跨 `yield` 持有 `ContextVar` 且未捕 `GeneratorExit`。

## 二、根因、触发条件与实证影响

1. **Starlette/Uvicorn 断连不 `aclose`**：在 `uvicorn 0.40.0`（ASGI `2.3`）+ `starlette 0.50.0` 下，客户端中断流式 SSE 会取消 `stream_response` 任务，但 Starlette 未对 `body_iterator` 使用 `aclosing()`。
2. **GC 跨任务注入 `GeneratorExit` 引发四重故障**：当生成器恰挂起在 `yield` 时，直至 GC 在其他 Task 执行 `aclose()` 注入 `GeneratorExit`：
   - 跳过 `except CancelledError`，文件与 `InvocationLog` 永久卡 `*ing`/`running`；
   - 延迟释放 `global_pipeline` 令牌与 `AsyncSession`；
   - 跨 Task 调用 `ContextVar.reset(token)` 抛出 `ValueError: was created in a different Context`；
   - 内层异步生成器未及时 `aclose()`，后台子任务（MinerU 轮询 / 并发 LLM）继续运行并与外层 `session.rollback()` 争用同一 `AsyncSession`（`InvalidRequestError`）。
3. **实证依据**：静态源码 + `.venv` 中 `starlette 0.50.0` / `uvicorn 0.40.0` 源码联合核实。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 保持 `mode=stream` 现有「客户端断连即取消当前流式管线」的语义不变。
- 所有 `ContextVar` 上下文管理器**严禁跨越 `yield` 边界持有**（直接复用项目已验证的 `utils/model_config.py:220` `model_config_stream` 逐次 `anext()` 临时绑定模式）。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。

### 3.3 分文件改造清单与核心实现逻辑

1. **新增公共组件 `utils/streaming.py`**
   - **`ClosingStreamingResponse(StreamingResponse)`**：在 `stream_response` 的 `try...finally` 中使用 `asyncio.shield` + `await self.body_iterator.aclose()`（短超时 5s），确保无论客户端断开、异常还是 ASGI `CancelledError`，都在**原任务上下文**立刻关闭生成器。
   - **通用工具 `bind_context_stream(gen, context_factory)`**：逐次调用 `with context_factory(): item = await anext(gen)`，在 `yield item` **之前**退出 `with` 完成 `ContextVar.reset(token)`；退出时 `await gen.aclose()`。

2. **`service/pipeline_service.py`**
   - 在 `:189, 415, 464, 941, 1195, 1245` 全部 6 处内层生成器消费处统一改为 `async with contextlib.aclosing(...) as stream:`。
   - `run_pipeline_stream` 与 `run_from_stage_stream` 改为：
     ```python
     completed = False
     try:
         ...
         completed = True
         yield _sse_event("complete", ...)
     finally:
         if not completed:
             # 绝不在 finally / GeneratorExit 中 yield！
             await _finalize_aborted_stream(...)  # 配合 17 的 shield + 超时
     ```

3. **`blue_print/file_router.py`、`service/pipeline_gate.py`、`service/invocation_log_service.py`**
   - 将流式上传与流式重试返回的 `StreamingResponse` 全部替换为 `ClosingStreamingResponse`；
   - `log_context`、`limiter_context`、`token_usage_scope` 在流式路径统一通过 `bind_context_stream` 逐 `anext` 绑定（`pipeline_slot` 本身由 `ClosingStreamingResponse` 保证在原 Task 中 `__aexit__`；若将 `limiter_context` 抽成可传参的显式上下文更安全）；
   - `invocation_log_service.py:90` 捕获范围覆盖 `BaseException`（在 `finally` 中仅收尾，不吞 `CancelledError`/`GeneratorExit`）。

### 3.4 兼容性与防踩坑注意事项
- Python 语法铁律：在 `except GeneratorExit` 或 `finally`（可能正在处理 `GeneratorExit`）内**绝不能执行 `yield`**，否则立即触发 `RuntimeError: async generator ignored GeneratorExit`。
- 内部 `await gen.aclose()` 若遇 `asyncio.CancelledError`，须用 `shield` + 短超时包裹，避免二次取消遗留孤儿任务。

## 四、测试计划与验收标准

1. **跨 `yield` 强关测试**：
   - 在 `_parse_file_with_stream_progress`、`run_extraction_stream`、`run_analysis_stream` 各自 `yield` 处分别调用 `await stream.aclose()` 与 `task.cancel()`；
   - 断言：零 `ValueError: was created in a different Context`、`global_pipeline.active == 0`、内层子任务 `task.done() == True`、无 `InvalidRequestError`。
2. **`ClosingStreamingResponse` 断连集成测试**：
   - 使用 ASGI 模拟在收到第 2 个 SSE 事件后立即发 `http.disconnect`，断言 `body_iterator.aclose()` 被立即调用一次（而非等待 GC）。
3. **量化验收红线**：100 次流式随机中断零 ContextVar 错误、零槽位泄漏、零卡死 `*ing`。
