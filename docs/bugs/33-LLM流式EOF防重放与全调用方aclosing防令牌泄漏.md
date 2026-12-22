# 33 · LLM 流式 EOF 防重放与全调用方 aclosing 防令牌泄漏（对应评估编号 #30）

| 字段 | 说明 |
|---|---|
| 执行顺序 | `33 / 57`（第 4 波：公网 Milvus 纯异步化、向量检索与 LLM/回调客户端加固） |
| 对应评估项 | `docs/CONCURRENCY_RISK_ASSESSMENT.md` `#30` |
| 严重级别 | `P0` |
| 来源 | `延续 E10 + 新发现` |
| 最终采纳方案 | 方案 A：`chat_completion_stream_events()` 正常 EOF 立即 `return` + 全部 5 处调用方包裹 `contextlib.aclosing()` + 上层总墙钟超时 |
| 前置依赖 | `08-全局共享HTTP连接池与统一退避及联网搜索限流.md` |
| 后续受影响任务 | `34`、`51` |

## 一、问题描述与精确代码定位

- `utils/llm_client.py:241-305`：`chat_completion_stream_events()` 仅在收到 `data: [DONE]`（`:263-271`）时 `return`；正常 EOF 迭代结束后（`:298-304`）未 `return`，继续进入下一轮 `for attempt in range(retry_count)`。
- `utils/llm_client.py:246-297`：`yield` 位于 `async with limiter.context(...)` 内部。
- 裸 `async for` 未包裹 `aclosing()` 的 5 处调用点：
  - `utils/llm_client.py:341`
  - `service/extraction_service.py:3360, 4245, 4540`
  - `service/analysis_service.py:1055, 1179`

## 二、根因、触发条件与实证影响

1. **正常 EOF 重复输出 3 遍与 3 倍计费（`E10`）**：当兼容 OpenAI 的网关或本地推理引擎在吐完最后一段 chunk 后直接正常关闭 HTTP 流而未发送 `[DONE]` 帧时，代码记录完 token 用量却跌入重试循环，立刻无退避重发请求，连吐 3 遍相同答案、耗 3 倍 token、占 3 倍 `global_llm` 槽位。
2. **提前中断永久泄漏 `global_llm` 令牌（`N09`）**：SSE 客户端断开或循环内 `break`/异常时，裸 `async for` 不主动调用 `gen.aclose()`。若异步生成器延迟回收，GC 无法 `await __aexit__`，`LimiterLease.__aexit__` 永不执行，`global_llm.active` 永久泄漏（满 16 次后全站 LLM 池彻底死锁！）。
3. **实证依据**：
   - **已复现 `E10`**：缺 `[DONE]` 正常 EOF 时请求 3 次输出 `"AAA"`；
   - **已实证 `N09`**：裸 `async for ...: break` 后 `global_llm.active` 停在 `1`，显式 `await gen.aclose()` 后才归 `0`。

## 三、已确认改造方案与详细实施设计

### 3.1 设计原则与定制约束
- 仅在流尚未吐出任何有效数据（`observed == False`）且遭遇可重试网络/5xx/429 错误时才允许重试；一旦正常 EOF 结束或已产出任何有效 chunk，**绝对禁止自动重放**。
- 全部流式消费统一强制使用 `async with contextlib.aclosing(...) as stream:`。

### 3.2 数据模型 / 配置变更
- 无 DDL / 配置变更。

### 3.3 分文件改造清单与核心实现逻辑

1. **`utils/llm_client.py:241-305`（`chat_completion_stream_events`）**
   - 维护布尔标志 `observed = False`，收到任何有效 `delta`（content / reasoning_content / tool_calls）即置 `observed = True`。
   - 在 `async for line in resp.aiter_lines():` 正常结束、记录 token usage 之后，**无条件执行 `return`**（不再依赖 `[DONE]` 标记存在！）。
   - 同时对 `except` 重试分支增加防御断言：若 `observed` 已为 `True`，直接上抛不再重试（防重复输出）。
   - 在外层补充总墙钟超时（`asyncio.timeout(total_stream_timeout)`，如 `max(read_timeout * 3, 180)`），防止慢速滴流永久霸占 `global_llm`。

2. **全部 5 处调用方强制 `aclosing()`**
   - `utils/llm_client.py:341`
   - `service/extraction_service.py:3360, 4245, 4540`
   - `service/analysis_service.py:1055, 1179`
   - 统一改写为：
     ```python
     async with contextlib.aclosing(chat_completion_stream_events(...)) as stream:
         async for event in stream:
             ...
     ```
   - 同步全局 grep 检查 `chat_completion_stream_events(`，确保仓库内不存在任何遗漏的裸 `async for` 调用点（包括 `tests/` 之外的新代码）。

### 3.4 兼容性与防踩坑注意事项
- 若有上游异常返回 200 空 body（零 chunk、无 `[DONE]`），正常 EOF 直接 `return` 返回空结果（由调用方按空响应处理），不再盲目重放 3 次。
- 若外层消费侧同时使用 `model_config_stream`，注意保持 `aclosing` 包在最内层与外层同时收尾。

## 四、测试计划与验收标准

1. **回归 `E10` EOF 测试**：模拟返回 1 个 `content="A"` 后直接 EOF（无 `[DONE]`），断言请求次数 `== 1`、输出 `"A"`。
2. **回归 `N09` 令牌防泄漏测试**：对全部 5 处调用方模拟中途 `break` 或客户端断连取消，断言退出循环瞬间 `global_llm.active == 0` 且上游 HTTP 响应流已关闭。
3. **滴流总超时测试**：模拟每 10ms 持续吐 1 字节超过总墙钟上限，断言按时抛 `TimeoutError` 并释放 `global_llm` 槽位。
4. **单测回归**：`tests/test_llm_streaming.py` 全绿。
5. **量化验收红线**：零 EOF 重复输出、零 `global_llm` 令牌泄漏。
