"""流式响应与异步生成器安全关闭工具。

核心约束：
1. 关闭异步生成器必须在**原任务上下文**内执行，禁止使用 ``asyncio.shield(coro)``
   新建子 Task——否则被包裹生成器在 ``finally`` 中执行 ``ContextVar.reset(token)``
   会抛出 ``ValueError: was created in a different Context``。
2. 因此采用 ``anyio.move_on_after(timeout, shield=True)`` 屏蔽 Starlette ASGI
   取消作用域与单次取消信号，同时保持在同一 Task/Context 内完成 ``aclose()``。
3. ``bind_context_stream`` 在每次 ``anext()`` 推进前后临时进入/退出上下文管理器，
   确保 ``yield`` 期间绝不持有任何 ``ContextVar`` token。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import AbstractContextManager
from typing import Any, TypeVar

import anyio
from fastapi.responses import StreamingResponse
from loguru import logger
from starlette.types import Send

T = TypeVar("T")

DEFAULT_CLOSE_TIMEOUT = 5.0


async def close_async_iterator(
    iterator: Any,
    *,
    timeout: float = DEFAULT_CLOSE_TIMEOUT,
) -> None:
    """在原任务上下文内带屏蔽与短超时地关闭异步迭代器/生成器。"""
    aclose = getattr(iterator, "aclose", None)
    if not callable(aclose):
        return
    with anyio.move_on_after(timeout, shield=True) as scope:
        await aclose()
    if scope.cancelled_caught:
        logger.warning(
            "关闭异步生成器超时: timeout={}s, iterator={}",
            timeout,
            type(iterator).__name__,
        )


class ClosingStreamingResponse(StreamingResponse):
    """在客户端断开、异常或 ASGI 取消时立即关闭 body_iterator 的流式响应。

    Starlette 0.50.0 + Uvicorn 0.40.0（ASGI 2.3）在收到 ``http.disconnect`` 后仅取消
    ``stream_response`` 任务，未对 ``body_iterator`` 调用 ``aclose()``，导致挂起在
    ``yield`` 处的生成器只能等待 GC 在其他任务上下文注入 ``GeneratorExit``。
    """

    def __init__(
        self,
        *args: Any,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._close_timeout = close_timeout

    async def stream_response(self, send: Send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": self.status_code,
                "headers": self.raw_headers,
            }
        )
        in_exception = False
        try:
            async for chunk in self.body_iterator:
                if not isinstance(chunk, (bytes, memoryview)):
                    chunk = chunk.encode(self.charset)
                await send(
                    {"type": "http.response.body", "body": chunk, "more_body": True}
                )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        except BaseException:
            in_exception = True
            raise
        finally:
            try:
                await close_async_iterator(
                    self.body_iterator, timeout=self._close_timeout
                )
            except asyncio.CancelledError:
                if not in_exception:
                    raise
                logger.warning(
                    "流式响应关闭异步生成器时再次收到取消信号: iterator={}",
                    type(self.body_iterator).__name__,
                )
            except Exception:
                if not in_exception:
                    raise
                logger.exception(
                    "流式响应关闭异步生成器失败: iterator={}",
                    type(self.body_iterator).__name__,
                )


async def bind_context_stream(
    gen: AsyncIterator[T],
    context_factory: Callable[[], AbstractContextManager[Any]],
    *,
    close_timeout: float = DEFAULT_CLOSE_TIMEOUT,
) -> AsyncGenerator[T, None]:
    """逐次推进异步生成器时临时绑定上下文，``yield`` 期间不持有 ContextVar。"""
    in_exception = False
    try:
        while True:
            with context_factory():
                try:
                    item = await anext(gen)
                except StopAsyncIteration:
                    return
            yield item
    except BaseException:
        in_exception = True
        raise
    finally:
        try:
            with context_factory():
                await close_async_iterator(gen, timeout=close_timeout)
        except asyncio.CancelledError:
            if not in_exception:
                raise
            logger.warning(
                "绑定上下文流关闭内层生成器时再次收到取消信号: iterator={}",
                type(gen).__name__,
            )
        except Exception:
            if not in_exception:
                raise
            logger.exception(
                "绑定上下文流关闭内层生成器失败: iterator={}",
                type(gen).__name__,
            )
