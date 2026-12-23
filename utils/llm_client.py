"""LLM 客户端：封装 OpenAI 兼容 API 的异步调用。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from contextlib import AsyncExitStack, aclosing, nullcontext
from typing import Any, AsyncIterator, Dict, List, Literal, Optional

import httpx
from loguru import logger

from utils.concurrency import (
    get_limiter,
    task_limiter_scope,
    work_item,
)
from utils.config import get_config, merge_extra_params
from utils.http_pool import build_httpx_timeout, compute_retry_delay, get_model_client
from utils.model_config import metric_extra_params, model_override, resolve_model_config
from utils.empty_retry import is_empty_retry_active, retry_temperature
from utils.token_usage import (
    estimate_messages_tokens,
    has_complete_usage,
    has_token_usage_scope,
    record_token_usage,
)
from utils.tokenizer import count_tokens, encoding_name_for, truncate_text_to_tokens


def _resolve_extra_params(config_group, fallback_cfg, call_extra_params):
    global_cfg = getattr(get_config(), config_group)
    params = merge_extra_params(
        global_cfg.extra_params,
        model_override(config_group, "extra_params"),
        metric_extra_params(config_group),
    )
    if config_group == "table_name_validation":
        has_own_thinking = any(
            key in params for key in ("enable_thinking", "reasoning_effort", "thinking")
        )
        if not has_own_thinking:
            fallback_extra = merge_extra_params(
                getattr(get_config().extraction, "extra_params", None),
                getattr(fallback_cfg, "extra_params", None),
            )
            for key in ("enable_thinking", "reasoning_effort"):
                inherited = fallback_extra.get(key)
                if inherited is not None:
                    params[key] = inherited
    return merge_extra_params(params, call_extra_params)


def _build_chat_payload(model, messages, temperature, top_p, extra_params, *, stream=False):
    payload: Dict[str, Any] = {"model": model, "messages": messages}
    if stream:
        payload["stream"] = True
    payload["temperature"] = temperature
    if top_p is not None:
        payload["top_p"] = top_p
    payload.update(extra_params)
    if is_empty_retry_active():
        # 开启重试时明确首次基准，追加尝试固定加 0.1，最高为 1。
        payload["temperature"] = retry_temperature(payload["temperature"])
    return payload


async def chat_completion(
    prompt: str,
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: Optional[int] = None,
    messages: Optional[List[Dict[str, str]]] = None,
    max_retries: Optional[int] = None,
    extra_params: Optional[Dict[str, Any]] = None,
    config_group: Literal["extraction", "analysis", "table_name_validation"] = "extraction",
) -> str:
    """调用 OpenAI 兼容 chat/completions 接口。

    Args:
        prompt: 用户 prompt（当 messages 为 None 时使用）。
        base_url: API 地址，默认从配置读取。
        model: 模型名称，默认从配置读取。
        api_key: API Key，默认从配置读取。
        timeout: 超时秒数，默认从配置读取。
        messages: 自定义 messages 列表，优先于 prompt。
        max_retries: 最大重试次数，默认从配置读取。
        extra_params: 额外请求参数，按键合并到请求顶层（参数优先）。
        config_group: 使用抽取或分析的完整配置，分析不回退到抽取配置。

    Returns:
        LLM 返回的文本内容。
    """
    app_cfg = resolve_model_config(get_config())
    if config_group not in ("extraction", "analysis", "table_name_validation"):
        raise ValueError("未知的模型配置分组")
    cfg = (app_cfg.analysis if config_group == "analysis" else
           app_cfg.table_name_validation if config_group == "table_name_validation" else
           app_cfg.extraction)
    fallback_cfg = app_cfg.extraction
    temperature = getattr(cfg, "temperature", None)
    top_p = getattr(cfg, "top_p", None)
    if config_group == "table_name_validation":
        temperature = fallback_cfg.temperature if temperature is None else temperature
        top_p = fallback_cfg.top_p if top_p is None else top_p
    base_url = base_url if base_url is not None else model_override(config_group, "base_url", cfg.base_url)
    model = model if model is not None else model_override(config_group, "model", cfg.model)
    if config_group == "analysis" and (not base_url.strip() or not model.strip()):
        raise ValueError("分析模型尚未配置，请在设置的逻辑分析中配置服务地址和模型名称")
    # 显式传空密钥时不发送鉴权头；未覆盖时保留服务端 EMPTY 兼容行为。
    api_key = api_key if api_key is not None else model_override(config_group, "api_key", cfg.api_key or "EMPTY")
    timeout = timeout if timeout is not None else model_override(
        config_group, "judge_timeout" if config_group == "analysis" else "timeout",
        cfg.judge_timeout if config_group == "analysis" else cfg.timeout,
    )
    if timeout is None:
        timeout = fallback_cfg.timeout
    retry_count = max_retries if max_retries is not None else model_override(config_group, "retry_count", cfg.retry_count or 1)

    if messages is None:
        messages = [{"role": "user", "content": prompt}]

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    merged_extra = _resolve_extra_params(config_group, fallback_cfg, extra_params)
    payload = _build_chat_payload(model, messages, temperature, top_p, merged_extra)

    url = f"{base_url.rstrip('/')}/chat/completions"
    limiter = get_limiter("global_llm", app_cfg.concurrency.global_llm)
    client = get_model_client()
    req_timeout = build_httpx_timeout(timeout)
    total_budget = float(timeout) * max(1, retry_count) + min(
        30.0 * max(retry_count - 1, 0), 60.0
    )

    async with asyncio.timeout(total_budget):
        for attempt in range(retry_count):
            try:
                async with limiter.context({"stage": "model_request", "model": model}):
                    resp = await client.post(
                        url, json=payload, headers=headers, timeout=req_timeout
                    )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                if has_token_usage_scope():
                    usage = data.get("usage")
                    if has_complete_usage(usage):
                        record_token_usage("chat", usage)
                    else:
                        encoding_name = encoding_name_for(app_cfg)
                        record_token_usage(
                            "chat", usage,
                            estimated_prompt_tokens=estimate_messages_tokens(messages, encoding_name),
                            estimated_completion_tokens=count_tokens(content or "", encoding_name),
                        )
                return content
            except httpx.HTTPStatusError as e:
                status_code = e.response.status_code if e.response else None
                # 4xx（除 429）通常是参数/权限/模型错误，直接抛出不重试
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    detail = ""
                    try:
                        detail = (e.response.text or "")[:500]
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"LLM 调用失败: HTTP {status_code} {e.request.url}\n{detail}"
                    ) from e

                if attempt + 1 == retry_count:
                    raise

                retry_after = e.response.headers.get("retry-after") if e.response is not None else None
                wait_time = compute_retry_delay(attempt, retry_after)
                logger.warning(
                    "chat_completion 请求失败(HTTP)，尝试 {}/{}，status={}，等待 {:.2f}s 后重试",
                    attempt + 1,
                    retry_count,
                    status_code,
                    wait_time,
                )
                await asyncio.sleep(wait_time)

            except httpx.RequestError as e:
                if attempt + 1 == retry_count:
                    raise

                wait_time = compute_retry_delay(attempt)
                logger.warning(
                    "chat_completion 请求失败(Request)，尝试 {}/{}，type={}，repr={}，等待 {:.2f}s 后重试",
                    attempt + 1,
                    retry_count,
                    type(e).__name__,
                    repr(e),
                    wait_time,
                )
                await asyncio.sleep(wait_time)


async def chat_completion_stream_events(
    prompt: str,
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: Optional[int] = None,
    messages: Optional[List[Dict[str, str]]] = None,
    max_retries: Optional[int] = None,
    extra_params: Optional[Dict[str, Any]] = None,
    config_group: Literal["extraction", "analysis", "table_name_validation"] = "extraction",
    total_stream_timeout: Optional[float] = None,
) -> AsyncIterator[Dict[str, str]]:
    """流式读取 OpenAI 兼容接口的思考与回答增量。"""
    app_cfg = resolve_model_config(get_config())
    if config_group not in ("extraction", "analysis", "table_name_validation"):
        raise ValueError("未知的模型配置分组")
    cfg = (app_cfg.analysis if config_group == "analysis" else
           app_cfg.table_name_validation if config_group == "table_name_validation" else
           app_cfg.extraction)
    fallback_cfg = app_cfg.extraction
    temperature = getattr(cfg, "temperature", None)
    top_p = getattr(cfg, "top_p", None)
    if config_group == "table_name_validation":
        temperature = fallback_cfg.temperature if temperature is None else temperature
        top_p = fallback_cfg.top_p if top_p is None else top_p
    base_url = base_url if base_url is not None else model_override(config_group, "base_url", cfg.base_url)
    model = model if model is not None else model_override(config_group, "model", cfg.model)
    if config_group == "analysis" and (not base_url.strip() or not model.strip()):
        raise ValueError("分析模型未配置，请在设置中配置逻辑分析的服务地址和模型名称")
    api_key = api_key if api_key is not None else model_override(config_group, "api_key", cfg.api_key or "EMPTY")
    timeout = timeout if timeout is not None else model_override(
        config_group, "judge_timeout" if config_group == "analysis" else "timeout",
        cfg.judge_timeout if config_group == "analysis" else cfg.timeout,
    )
    if timeout is None:
        timeout = fallback_cfg.timeout
    retry_count = max_retries if max_retries is not None else model_override(
        config_group, "retry_count", cfg.retry_count or 1
    )

    if messages is None:
        messages = [{"role": "user", "content": prompt}]

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    merged_extra = _resolve_extra_params(config_group, fallback_cfg, extra_params)
    payload = _build_chat_payload(
        model, messages, temperature, top_p, merged_extra, stream=True
    )

    url = f"{base_url.rstrip('/')}/chat/completions"
    limiter = get_limiter("global_llm", app_cfg.concurrency.global_llm)
    client = get_model_client()
    req_timeout = build_httpx_timeout(timeout)

    # 仅在调用方显式指定时启用整条流的总墙钟超时，避免误杀合法的长推理流。
    timeout_ctx = (
        asyncio.timeout(total_stream_timeout)
        if total_stream_timeout is not None
        else nullcontext()
    )

    async with timeout_ctx:
        for attempt in range(retry_count):
            observed = False
            response_parts: list[str] = []
            reported_usage = None

            def _record_stream_usage() -> None:
                if not has_token_usage_scope():
                    return
                if has_complete_usage(reported_usage):
                    record_token_usage("chat", reported_usage)
                else:
                    encoding_name = encoding_name_for(app_cfg)
                    record_token_usage(
                        "chat",
                        reported_usage,
                        estimated_prompt_tokens=estimate_messages_tokens(messages, encoding_name),
                        estimated_completion_tokens=count_tokens(
                            "".join(response_parts), encoding_name
                        ),
                    )

            try:
                async with limiter.context({"stage": "model_request", "model": model}):
                    async with client.stream(
                        "POST", url, json=payload, headers=headers, timeout=req_timeout
                    ) as resp:
                        if resp.status_code >= 400:
                            body = (await resp.aread()).decode("utf-8", errors="replace")[:500]
                            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                                raise RuntimeError(
                                    f"LLM 请求失败: HTTP {resp.status_code} {url}\n{body}"
                                )
                            raise httpx.HTTPStatusError(
                                f"HTTP {resp.status_code}", request=resp.request, response=resp
                            )

                        async for line in resp.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if not data or data == "[DONE]":
                                if data == "[DONE]":
                                    _record_stream_usage()
                                    return
                                continue
                            try:
                                chunk = json.loads(data)
                            except ValueError:
                                continue
                            if chunk.get("error"):
                                raise RuntimeError(f"LLM 流式响应失败: {chunk['error']}")
                            if chunk.get("usage"):
                                reported_usage = chunk["usage"]
                                observed = True
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            delta = choices[0].get("delta") or {}
                            if delta.get("tool_calls"):
                                observed = True
                            reasoning = next((
                                delta.get(key) for key in ("reasoning_content", "reasoning", "thinking")
                                if isinstance(delta.get(key), str) and delta.get(key)
                            ), None)
                            if reasoning:
                                observed = True
                                response_parts.append(reasoning)
                                yield {"type": "reasoning", "content": reasoning}
                            content = delta.get("content")
                            if isinstance(content, str) and content:
                                observed = True
                                response_parts.append(content)
                                yield {"type": "content", "content": content}
                        if response_parts or reported_usage:
                            _record_stream_usage()
                        # 正常 EOF 一律结束本轮调用，即使上游未发送 [DONE] 也不得自动重放。
                        return
            except httpx.HTTPStatusError as e:
                status_code = e.response.status_code if e.response else None
                if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                    raise
                # 一旦已收到任何有效 chunk/事件，禁止重试以避免重复输出与多倍计费。
                if observed or attempt + 1 == retry_count:
                    raise
                retry_after = e.response.headers.get("retry-after") if e.response is not None else None
                wait_time = compute_retry_delay(attempt, retry_after)
                logger.warning(
                    "chat_completion_stream HTTP 请求失败，尝试 {}/{}，status={}，等待 {:.2f}s 后重试",
                    attempt + 1, retry_count, status_code, wait_time,
                )
                await asyncio.sleep(wait_time)
            except httpx.RequestError as e:
                # 一旦已收到任何有效 chunk/事件，禁止重试以避免重复输出与多倍计费。
                if observed or attempt + 1 == retry_count:
                    raise
                wait_time = compute_retry_delay(attempt)
                logger.warning(
                    "chat_completion_stream 请求失败，尝试 {}/{}，type={}，等待 {:.2f}s 后重试",
                    attempt + 1, retry_count, type(e).__name__, wait_time,
                )
                await asyncio.sleep(wait_time)


async def chat_completion_stream(
    prompt: str,
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: Optional[int] = None,
    messages: Optional[List[Dict[str, str]]] = None,
    max_retries: Optional[int] = None,
    extra_params: Optional[Dict[str, Any]] = None,
    config_group: Literal["extraction", "analysis", "table_name_validation"] = "extraction",
    total_stream_timeout: Optional[float] = None,
) -> AsyncIterator[str]:
    """兼容旧调用方，仅流式返回模型最终回答文本。"""
    async with aclosing(
        chat_completion_stream_events(
            prompt,
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout=timeout,
            messages=messages,
            max_retries=max_retries,
            extra_params=extra_params,
            config_group=config_group,
            total_stream_timeout=total_stream_timeout,
        )
    ) as stream:
        async for event in stream:
            if event["type"] == "content":
                yield event["content"]


def _has_complete_embedding_usage(usage: Any) -> bool:
    """判断 embedding 响应是否携带完整 usage（prompt/input 与 total 均非负）。"""
    if not isinstance(usage, Mapping):
        return False

    def _valid_non_negative(value: Any) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        try:
            return int(value) >= 0
        except (TypeError, ValueError, OverflowError):
            return False

    has_prompt = _valid_non_negative(usage.get("prompt_tokens")) or _valid_non_negative(
        usage.get("input_tokens")
    )
    has_total = _valid_non_negative(usage.get("total_tokens"))
    return has_prompt and has_total


def _first_leaf_exception(exc: BaseException) -> BaseException:
    """从 ExceptionGroup/BaseExceptionGroup 递归解包首个叶子异常，保持既有异常契约。"""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


async def get_embeddings(
    texts: List[str],
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    batch_size: Optional[int] = None,
    timeout: Optional[int] = None,
    max_retries: int = 3,
    task_id: Optional[str] = None,
) -> List[List[float]]:
    """批量调用 OpenAI 兼容 /embeddings 接口获取向量。

    采用固定宽度 worker 池 + ``asyncio.TaskGroup`` 消费批次队列：任一批次失败时
    自动取消并等待全部兄弟 worker 完全退出后，解包抛出首个业务异常（杜绝孤儿批次）。
    结果**按批次索引回填**——顺序错乱会让向量与 chunk 静默错位，不会抛异常。

    Args:
        texts: 待向量化的文本列表。
        base_url: API 地址，默认从 embedding 配置读取。
        model: 模型名称，默认从 embedding 配置读取。
        api_key: API Key，默认从 embedding 配置读取。
        batch_size: 每批处理数量，默认从配置读取。
        timeout: 超时秒数，默认从 embedding 配置读取。
        max_retries: 最大重试次数。
        task_id: 传入时按该 id 注册 task_embedding 单文件闸门（管线向量化传
            file_id）；不传则只受 global_embedding 约束，供 /search 与
            vector_db 检索这类单条查询使用。

    Returns:
        与 texts 等长、顺序一致的向量列表。
    """
    if not texts:
        return []

    app_cfg = resolve_model_config(get_config())
    cfg = app_cfg.embedding
    base_url = base_url if base_url is not None else model_override("embedding", "base_url", cfg.base_url)
    model = model if model is not None else model_override("embedding", "model", cfg.model)
    api_key = api_key if api_key is not None else model_override("embedding", "api_key", cfg.api_key or "EMPTY")
    batch_size = batch_size or cfg.batch_size
    timeout = timeout or cfg.timeout

    url = f"{base_url.rstrip('/')}/embeddings"
    limiter = get_limiter("global_embedding", app_cfg.concurrency.global_embedding)
    encoding_name = encoding_name_for(app_cfg)

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    MAX_INPUT_TOKENS = 8192

    batches = [texts[i : i + batch_size] for i in range(0, len(texts), batch_size)]
    slots: List[Optional[List[List[float]]]] = [None] * len(batches)
    context: Dict[str, Any] = {"stage": "embedding", "model": model}
    if task_id:
        context["file_id"] = task_id

    worker_count = min(len(batches), max(1, app_cfg.concurrency.task_embedding))
    queue: asyncio.Queue[int] = asyncio.Queue()
    for index in range(len(batches)):
        queue.put_nowait(index)

    async with AsyncExitStack() as outer_stack:
        task_limiter = None
        if task_id:
            task_limiter = await outer_stack.enter_async_context(
                task_limiter_scope(
                    "task_embedding",
                    task_id,
                    app_cfg.concurrency.task_embedding,
                    {"file_id": task_id, "stage": "embedding"},
                )
            )
        client = get_model_client()
        req_timeout = build_httpx_timeout(timeout)

        async def _run_batch(batch_index: int, batch: List[str]) -> None:
            # 截断移入 worker 取出批次后并在线程中执行，避免单 tick 全量截断冻结主循环
            truncated_inputs = await asyncio.to_thread(
                lambda: [
                    truncate_text_to_tokens(
                        text, MAX_INPUT_TOKENS, encoding_name=encoding_name
                    )
                    for text in batch
                ]
            )
            payload: Dict[str, Any] = {
                "model": model,
                "input": truncated_inputs,
            }
            for attempt in range(max_retries):
                try:
                    with work_item():
                        async with AsyncExitStack() as stack:
                            if task_limiter is not None:
                                await stack.enter_async_context(task_limiter.context(context))
                            await stack.enter_async_context(limiter.context(context))
                            async with asyncio.timeout(float(timeout) + 1.0):
                                resp = await client.post(
                                    url, json=payload, headers=headers, timeout=req_timeout
                                )
                    resp.raise_for_status()
                    data = resp.json()
                    slots[batch_index] = [item["embedding"] for item in data["data"]]
                    if has_token_usage_scope():
                        usage = data.get("usage")
                        if _has_complete_embedding_usage(usage):
                            record_token_usage(
                                "embedding",
                                usage,
                                estimated_prompt_tokens=None,
                                estimated_completion_tokens=0,
                            )
                        else:
                            estimated_prompt = await asyncio.to_thread(
                                lambda: sum(
                                    count_tokens(text, encoding_name)
                                    for text in payload["input"]
                                )
                            )
                            record_token_usage(
                                "embedding",
                                usage,
                                estimated_prompt_tokens=estimated_prompt,
                                estimated_completion_tokens=0,
                            )
                    logger.debug("Embedding batch {}/{} 完成", batch_index + 1, len(batches))
                    return
                except httpx.HTTPStatusError as e:
                    status_code = e.response.status_code if e.response is not None else None
                    # 4xx（除 429）通常是参数/权限/模型错误，直接抛出不重试
                    if status_code is not None and 400 <= status_code < 500 and status_code != 429:
                        raise

                    raw_detail = ""
                    if e.response is not None:
                        try:
                            raw_detail = e.response.text or ""
                        except Exception:
                            raw_detail = ""
                    else:
                        raw_detail = str(e)
                    error_detail = raw_detail[:500]

                    if attempt + 1 == max_retries:
                        logger.error(
                            "Embedding 请求最终失败 (尝试 {}/{}): status={}, 响应: {}",
                            attempt + 1, max_retries, status_code, error_detail,
                        )
                        raise

                    retry_after = e.response.headers.get("retry-after") if e.response is not None else None
                    wait_time = compute_retry_delay(attempt, retry_after)
                    logger.warning(
                        "Embedding 请求失败 (尝试 {}/{}): status={}, 响应: {}, 等待 {:.2f}s 后重试",
                        attempt + 1, max_retries, status_code, error_detail, wait_time,
                    )
                    await asyncio.sleep(wait_time)
                except httpx.RequestError as e:
                    if attempt + 1 == max_retries:
                        raise

                    wait_time = compute_retry_delay(attempt)
                    logger.warning(
                        "Embedding 请求失败 (尝试 {}/{}): {}, 等待 {:.2f}s 后重试",
                        attempt + 1, max_retries, str(e)[:500], wait_time,
                    )
                    await asyncio.sleep(wait_time)

        async def _worker() -> None:
            while True:
                try:
                    batch_index = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    await _run_batch(batch_index, batches[batch_index])
                finally:
                    queue.task_done()

        try:
            async with asyncio.TaskGroup() as tg:
                for _ in range(worker_count):
                    tg.create_task(_worker())
        except BaseExceptionGroup as eg:
            raise _first_leaf_exception(eg) from None

    return [vector for slot in slots if slot is not None for vector in slot]
