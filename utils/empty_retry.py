"""字段空值重试；任务局部上下文防止并发字段互相影响。"""
import asyncio
import inspect
import random
from contextlib import aclosing, contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from typing import Any, Awaitable, Callable, TypeVar

from loguru import logger
from pydantic import BaseModel, Field

MAX_EMPTY_RETRY_COUNT = 5
MAX_VL_EMPTY_RETRY_COUNT = 2
DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS = 180.0
DEFAULT_EMPTY_RETRY_BACKOFF_BASE = 0.2
_MAX_BACKOFF_SECONDS = 5.0

T = TypeVar("T")


class EmptyRetryConfig(BaseModel):
    empty_retry_enabled: bool = False
    empty_retry_count: int = Field(2, ge=1, le=MAX_EMPTY_RETRY_COUNT)


_attempt = ContextVar("empty_retry_attempt", default=None)
_failure = ContextVar("empty_retry_failure", default=None)


def mark_retry_failure(*, reason: str = "error"):
    """标记当前重试轮次立即终止。

    - reason="error"（默认）：异常或真实失败，既早停重试也告知混合检索通道失败。
    - reason="deterministic_empty"：确定性无命中/空前置条件，早停重试但不把混合通道标为 error。
    """
    state = _failure.get()
    if state is None:
        return
    if reason == "deterministic_empty":
        state["stop_retry"] = True
    else:
        state["failed"] = True
        state["stop_retry"] = True


def is_empty_value(value):
    """数值 0 和布尔 false 是有效值。"""
    return value is None or (isinstance(value, str) and not value.strip())


def retry_temperature(original):
    """所有追加尝试固定加 0.1，最高为 1，不随尝试次数累加。"""
    if not _attempt.get() or original is None:
        return original
    return min(1.0, round(float(original) + 0.1, 10))


def is_empty_retry_active():
    """仅开启空值重试的字段有明确的首次温度基准。"""
    return _attempt.get() is not None


@contextmanager
def retry_failure_boundary():
    """混合检索已处理的通道失败，不应污染字段最终抽取状态。"""
    state = {"failed": False, "stop_retry": False}
    token = _failure.set(state)
    try:
        yield state
    finally:
        _failure.reset(token)


def retry_budget(field: Any, *, max_retries: int | None = None) -> int:
    """计算字段的有效空值重试次数；兼容存量超上限 DB 行并支持按阶段封顶。"""
    enabled = bool(getattr(field, "empty_retry_enabled", None) or False)
    if not enabled:
        return 0
    raw_count = getattr(field, "empty_retry_count", None)
    if raw_count is None:
        raw_count = 2
    elif type(raw_count) is int and raw_count > MAX_EMPTY_RETRY_COUNT:
        logger.warning(
            "字段空值重试次数超出上限，已截断: field_id={}, raw={}, cap={}",
            getattr(field, "field_id", None), raw_count, MAX_EMPTY_RETRY_COUNT,
        )
        raw_count = MAX_EMPTY_RETRY_COUNT
    config = EmptyRetryConfig(
        empty_retry_enabled=True,
        empty_retry_count=raw_count,
    )
    budget = config.empty_retry_count
    if max_retries is not None:
        budget = min(budget, max(0, int(max_retries)))
    return budget


def _budget(field):
    """向后兼容别名。"""
    return retry_budget(field)


def retry_backoff_delay(retry_index: int, base: float = DEFAULT_EMPTY_RETRY_BACKOFF_BASE) -> float:
    """轻量抖动退避，避免上游瞬时返回空值时毫秒级打满重试。"""
    if base <= 0 or retry_index <= 0:
        return 0.0
    raw = min(_MAX_BACKOFF_SECONDS, float(base) * retry_index)
    return raw * random.uniform(0.5, 1.5)


@contextmanager
def empty_retry_scope(attempt: int, state: dict[str, bool] | None = None):
    """在单次尝试内隔离 _attempt 与 _failure 上下文。"""
    token = _attempt.set(attempt)
    state = state if state is not None else {"failed": False, "stop_retry": False}
    failure_token = _failure.set(state)
    try:
        yield state
    finally:
        _failure.reset(failure_token)
        _attempt.reset(token)


_scope = empty_retry_scope


def _default_is_empty(result: Any) -> bool:
    if isinstance(result, tuple):
        return is_empty_value(result[0] if result else None)
    return is_empty_value(result)


async def run_with_empty_retry(
    field: Any,
    call: Callable[[], Awaitable[T]],
    *,
    is_empty: Callable[[T], bool] = _default_is_empty,
    max_retries: int | None = None,
    budget_override: int | None = None,
    total_timeout_seconds: float | None = DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
    backoff_base: float = DEFAULT_EMPTY_RETRY_BACKOFF_BASE,
    on_retry: Callable[[int, int], Any] | None = None,
    timeout_fallback: Callable[[], T] | None = None,
) -> T:
    """仅对最终推理调用执行空值重试，带总超时预算与抖动退避。

    嵌套调用（`_attempt.get() is not None`）时直接透传，不叠加重试预算。
    """
    if _attempt.get() is not None:
        return await call()

    if budget_override is not None:
        budget = max(0, int(budget_override))
        if max_retries is not None:
            budget = min(budget, max(0, int(max_retries)))
    else:
        budget = retry_budget(field, max_retries=max_retries)

    if not budget:
        return await call()

    field_id = getattr(field, "field_id", None)
    loop = asyncio.get_running_loop()
    deadline = (
        loop.time() + total_timeout_seconds
        if total_timeout_seconds is not None
        else None
    )
    timeout_ctx = (
        asyncio.timeout(total_timeout_seconds)
        if total_timeout_seconds is not None
        else nullcontext()
    )

    last_result: Any = None
    has_result = False
    try:
        async with timeout_ctx:
            for attempt in range(budget + 1):
                with empty_retry_scope(attempt) as state:
                    result = await call()
                last_result = result
                has_result = True
                if (
                    state["failed"]
                    or state.get("stop_retry")
                    or not is_empty(result)
                    or attempt == budget
                ):
                    return result
                if deadline is not None and loop.time() >= deadline:
                    logger.warning(
                        "字段空值重试已达总超时预算: field_id={}, timeout={}s, attempts={}",
                        field_id, total_timeout_seconds, attempt + 1,
                    )
                    return last_result
                delay = retry_backoff_delay(attempt + 1, backoff_base)
                logger.info(
                    "字段空值重试: field_id={}, retry={}/{}, backoff={:.3f}s",
                    field_id, attempt + 1, budget, delay,
                )
                if on_retry is not None:
                    maybe_coro = on_retry(attempt + 1, budget)
                    if inspect.isawaitable(maybe_coro):
                        await maybe_coro
                if delay > 0:
                    await asyncio.sleep(delay)
    except TimeoutError:
        logger.warning(
            "字段空值重试超过总超时预算: field_id={}, timeout={}s, has_result={}",
            field_id, total_timeout_seconds, has_result,
        )
        if has_result:
            return last_result
        mark_retry_failure()
        if timeout_fallback is not None:
            return timeout_fallback()
        raise
    return last_result


def retry_empty(
    func=None,
    *,
    total_timeout_seconds: float | None = DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
    backoff_base: float = DEFAULT_EMPTY_RETRY_BACKOFF_BASE,
    max_retries: int | None = None,
):
    """兼容装饰器；混合通道嵌套调用不叠加重试预算，带总超时与抖动退避。"""
    def decorator(target):
        @wraps(target)
        async def wrapped(file_id, field, *args, **kwargs):
            def _on_retry(_retry_index, _total):
                # 调试仅展示最终一次尝试的证据和提示词。
                if kwargs.get("debug_events") is not None:
                    kwargs["debug_events"].clear()

            return await run_with_empty_retry(
                field,
                lambda: target(file_id, field, *args, **kwargs),
                max_retries=max_retries,
                total_timeout_seconds=total_timeout_seconds,
                backoff_base=backoff_base,
                on_retry=_on_retry,
                timeout_fallback=lambda: (
                    "",
                    f"空值重试超过总超时预算（{total_timeout_seconds}s）",
                    None,
                    [],
                ),
            )

        return wrapped

    return decorator(func) if func is not None else decorator


def retry_empty_stream(
    func=None,
    *,
    total_timeout_seconds: float | None = DEFAULT_EMPTY_RETRY_TOTAL_TIMEOUT_SECONDS,
    backoff_base: float = DEFAULT_EMPTY_RETRY_BACKOFF_BASE,
    max_retries: int | None = None,
):
    """保留中间调试事件，只发布最终一次 result/done，带总超时与抖动退避。"""
    def decorator(target):
        @wraps(target)
        async def wrapped(file_id, field, *args, **kwargs):
            budget = retry_budget(field, max_retries=max_retries)
            if not budget:
                async with aclosing(target(file_id, field, *args, **kwargs)) as stream:
                    async for event in stream:
                        yield event
                return

            loop = asyncio.get_running_loop()
            deadline = (
                loop.time() + total_timeout_seconds
                if total_timeout_seconds is not None
                else None
            )
            last_result = None
            last_done = None
            timed_out = False

            for attempt in range(budget + 1):
                result = None
                done = None
                failed = False
                state = {"failed": False, "stop_retry": False}
                stream = target(file_id, field, *args, **kwargs)
                async with aclosing(stream):
                    while True:
                        # 不跨 yield 持有 ContextVar 或 timeout，避免泄漏到消费者或异任务关闭。
                        try:
                            with empty_retry_scope(attempt, state):
                                if deadline is not None:
                                    async with asyncio.timeout_at(deadline):
                                        event = await anext(stream)
                                else:
                                    event = await anext(stream)
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            timed_out = True
                            break
                        if event["event"] == "result":
                            result = event
                            last_result = event
                        elif event["event"] == "done":
                            done = event
                            last_done = event
                        else:
                            failed = failed or event["event"] == "error"
                            yield event

                if timed_out:
                    logger.warning(
                        "流式空值重试超过总超时预算: field_id={}, timeout={}s, attempts={}",
                        getattr(field, "field_id", None), total_timeout_seconds, attempt + 1,
                    )
                    if last_result is not None:
                        yield last_result
                    if last_done is not None:
                        yield last_done
                    else:
                        yield {"event": "done", "data": {}}
                    return

                should_retry = (
                    not failed
                    and not state["failed"]
                    and not state.get("stop_retry")
                    and result is not None
                    and is_empty_value(result["data"].get("extracted_value"))
                    and attempt < budget
                )
                if should_retry:
                    if deadline is not None and loop.time() >= deadline:
                        logger.warning(
                            "流式空值重试已达总超时预算: field_id={}, timeout={}s, attempts={}",
                            getattr(field, "field_id", None), total_timeout_seconds, attempt + 1,
                        )
                        yield result
                        if done is not None:
                            yield done
                        return
                    delay = retry_backoff_delay(attempt + 1, backoff_base)
                    yield {"event": "retry", "data": {"attempt": attempt + 1, "total": budget}}
                    if delay > 0:
                        try:
                            if deadline is not None:
                                async with asyncio.timeout_at(deadline):
                                    await asyncio.sleep(delay)
                            else:
                                await asyncio.sleep(delay)
                        except TimeoutError:
                            logger.warning(
                                "流式空值重试退避期间超过总超时预算: field_id={}, timeout={}s",
                                getattr(field, "field_id", None), total_timeout_seconds,
                            )
                            yield result
                            if done is not None:
                                yield done
                            return
                    continue

                if result is not None:
                    yield result
                if done is not None:
                    yield done
                return

        return wrapped

    return decorator(func) if func is not None else decorator
