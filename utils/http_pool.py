"""全局共享 HTTP 连接池、分阶段超时与统一重试退避工具。"""

from __future__ import annotations

import asyncio
import math
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from weakref import WeakKeyDictionary

import httpx

_MODEL_LIMITS = httpx.Limits(
    max_connections=200,
    max_keepalive_connections=60,
    keepalive_expiry=30.0,
)
_MODEL_DEFAULT_TIMEOUT = httpx.Timeout(
    connect=10.0,
    pool=10.0,
    write=30.0,
    read=60.0,
)

_CALLBACK_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=30,
    keepalive_expiry=30.0,
)
_CALLBACK_DEFAULT_TIMEOUT = httpx.Timeout(
    connect=2.0,
    pool=2.0,
    write=2.5,
    read=2.5,
)

# 按事件循环隔离共享客户端，避免跨测试事件循环复用已关闭客户端或发生内存泄漏。
_model_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = WeakKeyDictionary()
_callback_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = WeakKeyDictionary()


def _create_model_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        limits=_MODEL_LIMITS,
        timeout=_MODEL_DEFAULT_TIMEOUT,
        trust_env=False,
        follow_redirects=False,
    )


def _create_callback_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        limits=_CALLBACK_LIMITS,
        timeout=_CALLBACK_DEFAULT_TIMEOUT,
        trust_env=False,
        follow_redirects=False,
    )


def init_http_pools() -> None:
    """在当前事件循环中预热模型与回调共享连接池。"""
    get_model_client()
    get_callback_client()


def get_model_client() -> httpx.AsyncClient:
    """获取当前事件循环的模型/外部检索常驻共享客户端。

    调用方严禁对返回实例调用 ``aclose()``，统一由应用关闭钩子释放。
    """
    loop = asyncio.get_running_loop()
    client = _model_clients.get(loop)
    if client is None or client.is_closed:
        client = _create_model_client()
        _model_clients[loop] = client
    return client


def get_callback_client() -> httpx.AsyncClient:
    """获取当前事件循环的回调通知常驻共享客户端。

    调用方严禁对返回实例调用 ``aclose()``，统一由应用关闭钩子释放。
    """
    loop = asyncio.get_running_loop()
    client = _callback_clients.get(loop)
    if client is None or client.is_closed:
        client = _create_callback_client()
        _callback_clients[loop] = client
    return client


async def close_http_pools() -> None:
    """安全关闭当前事件循环拥有的共享 HTTP 连接池。"""
    loop = asyncio.get_running_loop()
    clients: list[httpx.AsyncClient] = []
    for registry in (_model_clients, _callback_clients):
        client = registry.pop(loop, None)
        if client is not None and not client.is_closed:
            clients.append(client)
        # 顺带清理已关闭事件循环的残留条目。
        stale_loops = [existing for existing in list(registry.keys()) if existing.is_closed()]
        for existing in stale_loops:
            registry.pop(existing, None)

    for client in clients:
        await client.aclose()


def build_httpx_timeout(
    read_timeout: float,
    connect_timeout: float = 10.0,
) -> httpx.Timeout:
    """构造分阶段 HTTP 超时对象，避免标量超时导致建连与池等待过长。"""
    read = float(read_timeout)
    connect = min(float(connect_timeout), read) if read > 0 else float(connect_timeout)
    pool = min(connect, 10.0)
    write = min(max(read, 1.0), 30.0) if read >= 1.0 else read
    return httpx.Timeout(
        connect=connect,
        read=read,
        write=write,
        pool=pool,
    )


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        if math.isfinite(seconds):
            return seconds
        return None
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    delta = (target - datetime.now(timezone.utc)).total_seconds()
    return delta if math.isfinite(delta) else None


def compute_retry_delay(
    attempt: int,
    retry_after_header: str | None = None,
    base: float = 1.0,
    cap: float = 30.0,
) -> float:
    """计算重试退避秒数。

    优先解析 ``Retry-After``（支持整数/浮点秒与 HTTP-date）并夹逼到 ``[0.1, cap]``；
    否则采用 Full Jitter：``random.uniform(0, min(cap, base * (2 ** attempt)))``。
    """
    parsed = _parse_retry_after(retry_after_header)
    if parsed is not None:
        return max(0.1, min(float(cap), parsed))
    upper = min(float(cap), float(base) * (2 ** max(0, attempt)))
    return random.uniform(0.0, upper)
