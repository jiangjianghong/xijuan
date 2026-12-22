"""进程内并发限制器注册表与运行时观测。"""

from __future__ import annotations

import asyncio
import contextvars
import math
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any


_limiters: dict[tuple[int, str], "ObservableLimiter"] = {}
_task_limiters: dict[tuple[int, str, str], "ObservableLimiter"] = {}
_events: dict[int, deque[dict[str, Any]]] = {}

_SAFE_CONTEXT_KEYS = {
    "file_id",
    "file_name",
    "stage",
    "field_id",
    "rule_id",
    "task_id",
    "model",
    "index",
}

# 工作项起点：一条闸门链（如 task_table_validation → global_table_validation
# → global_llm）上所有 limiter 共用同一个起点，用于算端到端等待。
# 未设置时 total_wait 退化为 gate_wait（单层链下两者本就相等）。
_chain_start: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "limiter_chain_start", default=None
)

# 环境上下文：由上游（如 pipeline_slot）绑定一次，本任务及其子任务的所有
# limiter 事件自动携带，免去逐层改函数签名透传 file_name 之类的字段。
_ambient_context: contextvars.ContextVar[Mapping[str, Any]] = contextvars.ContextVar(
    "limiter_ambient_context", default={}
)


@contextmanager
def work_item() -> Iterator[None]:
    """标记一个工作项的开始，其内所有 limiter 的 total_wait 从此刻起算。

    必须包在**最外层闸门之前**。放进 pipeline_slot 之类的长生命周期上下文会
    把解析等真实工作耗时算进等待，失去意义。

    contextvars 在 asyncio.create_task() 时按任务复制，所以每个并发工作项
    自动拿到独立起点，无需显式传参。
    """
    token = _chain_start.set(time.monotonic())
    try:
        yield
    finally:
        _chain_start.reset(token)


@contextmanager
def limiter_context(**fields: Any) -> Iterator[None]:
    """绑定环境上下文，本任务及其子任务的 limiter 事件自动带上这些字段。

    与父层合并而非覆盖；只有 _SAFE_CONTEXT_KEYS 白名单内的字段会被保留。
    """
    merged = {**_ambient_context.get(), **_safe_context(fields)}
    token = _ambient_context.set(merged)
    try:
        yield
    finally:
        _ambient_context.reset(token)


def _safe_context(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """白名单过滤业务上下文，并叠加当前环境上下文（显式值优先）。"""
    explicit = {
        key: value
        for key, value in (metadata or {}).items()
        if key in _SAFE_CONTEXT_KEYS and isinstance(value, (str, int, float, bool))
    }
    ambient = _ambient_context.get()
    if not ambient:
        return explicit
    return {**ambient, **explicit}


def _record_event(
    loop_id: int,
    pool_id: str,
    event_type: str,
    context: Mapping[str, Any] | None = None,
    wait_ms: float | None = None,
) -> None:
    event: dict[str, Any] = {
        "pool_id": pool_id,
        "type": event_type,
        "at": time.time(),
        "context": _safe_context(context),
    }
    if wait_ms is not None:
        event["wait_ms"] = round(wait_ms, 2)
    loop_events = _events.setdefault(loop_id, deque(maxlen=100))
    loop_events.append(event)


def _percentile(samples: deque[float], quantile: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = max(0, math.ceil(len(ordered) * quantile) - 1)
    return round(ordered[index] * 1000, 2)


class LimiterLease:
    """带业务上下文的 limiter 异步上下文管理器。"""

    def __init__(self, limiter: "ObservableLimiter", metadata: dict[str, Any] | None):
        self._limiter = limiter
        self._metadata = metadata
        self._token: int | None = None

    async def __aenter__(self) -> "ObservableLimiter":
        self._token = await self._limiter.acquire(self._metadata)
        return self._limiter

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._limiter.release(self._token)


class ObservableLimiter:
    """不依赖 asyncio.Semaphore 私有字段的可观测并发限制器。"""

    def __init__(self, name: str, limit: int):
        if limit < 1:
            raise ValueError(f"并发上限必须大于 0: {name}={limit}")
        self.name = name
        self.event_pool_id = name
        self._loop_id = id(asyncio.get_running_loop())
        self._limit = limit
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._active = 0
        self._queued = 0
        self._completed = 0
        self._wait_samples: deque[float] = deque(maxlen=256)
        self._total_wait_samples: deque[float] = deque(maxlen=256)
        self._holders: dict[int, dict[str, Any]] = {}
        self._next_token = 0
        self._token_stack: contextvars.ContextVar[tuple[int, ...]] = contextvars.ContextVar(
            f"limiter_tokens_{id(self)}", default=()
        )

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def _value(self) -> int:
        """兼容旧测试/调用方的 semaphore 可用槽位属性。"""
        return max(0, self._limit - self._active)

    def _prune_done_waiters(self) -> None:
        """移除队首已取消或已完成的等待 Future，避免残留项误阻塞快速路径。"""
        while self._waiters and self._waiters[0].done():
            self._waiters.popleft()

    def _pop_next_waiter(self) -> asyncio.Future[None] | None:
        """从队首弹出第一个未完成（未取消）的等待 Future。"""
        while self._waiters:
            fut = self._waiters.popleft()
            if not fut.done():
                return fut
        return None

    def _handoff_or_decrement(self) -> None:
        """将当前已占用的 _active 槽位直转交给队首等待者，或无等待者/缩容时归还。"""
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

    def _grant_token(
        self,
        safe_metadata: dict[str, Any],
        started: float,
        *,
        was_queued: bool,
        increment_active: bool = True,
    ) -> int:
        if increment_active:
            self._active += 1
        self._next_token += 1
        token = self._next_token
        self._holders[token] = safe_metadata
        now = time.monotonic()
        wait_seconds = now - started
        self._wait_samples.append(wait_seconds)
        # 端到端等待：从工作项起点算起，涵盖本闸之前的所有闸门排队。
        # 未标记起点时退化为本闸等待；取 max 保证「端到端不小于本闸」恒成立。
        chain_start = _chain_start.get()
        self._total_wait_samples.append(
            max(wait_seconds, now - chain_start) if chain_start is not None else wait_seconds
        )
        if was_queued:
            _record_event(
                self._loop_id,
                self.event_pool_id,
                "acquired",
                safe_metadata,
                wait_seconds * 1000,
            )
        stack = self._token_stack.get()
        self._token_stack.set(stack + (token,))
        return token

    def set_limit(self, limit: int) -> None:
        if limit < 1:
            raise ValueError(f"并发上限必须大于 0: {self.name}={limit}")
        self._limit = limit
        # 扩容时按 FIFO 精确唤醒可容纳的等待者；缩容时不唤醒任何人，等待存量归还。
        while self._active < self._limit:
            nxt = self._pop_next_waiter()
            if nxt is None:
                break
            self._active += 1
            nxt.set_result(None)

    async def acquire(self, metadata: dict[str, Any] | None = None) -> int:
        started = time.monotonic()
        safe_metadata = _safe_context(metadata)
        self._prune_done_waiters()
        # 严格 FIFO：只有存在空位且前面无人排队时才能直接通过
        if self._active < self._limit and not self._waiters:
            return self._grant_token(
                safe_metadata,
                started,
                was_queued=False,
                increment_active=True,
            )

        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        self._queued += 1
        _record_event(
            self._loop_id,
            self.event_pool_id,
            "queued",
            safe_metadata,
        )
        try:
            await fut
        except BaseException:
            self._queued -= 1
            if fut.done() and not fut.cancelled():
                # 已收到 release()/set_limit() 直转交的槽位，但自身恰在此时被取消；
                # 必须立刻把该槽位转交给下一个等待者或归还 _active，防止许可泄漏。
                self._handoff_or_decrement()
            raise

        # 注意：fut 被 set_result(None) 时，release()/set_limit() 已为本协程预留 _active 槽位
        self._queued -= 1
        return self._grant_token(
            safe_metadata,
            started,
            was_queued=True,
            increment_active=False,
        )

    def release(self, token: int | None = None) -> None:
        if token is None:
            stack = self._token_stack.get()
            if not stack:
                raise RuntimeError(f"limiter release without acquire: {self.name}")
            token = stack[-1]
        else:
            stack = self._token_stack.get()
        self._token_stack.set(tuple(item for item in stack if item != token))

        if token not in self._holders:
            raise RuntimeError(f"limiter release without acquire: {self.name}")
        context = self._holders.pop(token, None) or {}
        self._completed += 1
        _record_event(
            self._loop_id,
            self.event_pool_id,
            "complete",
            context,
        )
        self._handoff_or_decrement()

    def available(self) -> int:
        """当前剩余可用名额（<=0 表示新请求会排队）。"""
        return max(0, self._limit - self._active)

    def context(self, metadata: dict[str, Any] | None = None) -> LimiterLease:
        return LimiterLease(self, metadata)

    async def __aenter__(self) -> "ObservableLimiter":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()

    def snapshot(self) -> dict[str, Any]:
        """当前水位。

        两个等待指标口径不同，不可混用：
        - gate_wait_p95_ms：只在**这一道闸**上排了多久（局部量）
        - total_wait_p95_ms：从工作项起点到拿齐本闸令牌的**全部**等待
        分位数不可加，故 total 由每个工作项各自实测后单独取分位，
        而非把上下游的 gate_wait 分位相加。
        """
        return {
            "limit": self._limit,
            "active": self._active,
            "queued": self._queued,
            "completed": self._completed,
            "gate_wait_p95_ms": _percentile(self._wait_samples, 0.95),
            "total_wait_p95_ms": _percentile(self._total_wait_samples, 0.95),
            "holders": [dict(value) for value in self._holders.values()],
        }


def _key(name: str) -> tuple[int, str]:
    loop = asyncio.get_running_loop()
    return id(loop), name


def get_limiter(name: str, limit: int) -> ObservableLimiter:
    """获取当前事件循环内指定名称的稳定 limiter。"""
    if limit < 1:
        raise ValueError(f"并发上限必须大于 0: {name}={limit}")
    key = _key(name)
    limiter = _limiters.get(key)
    if limiter is None:
        limiter = ObservableLimiter(name, limit)
        _limiters[key] = limiter
    return limiter


def register_task_limiter(
    pool_name: str,
    instance_id: str,
    limit: int,
    metadata: dict[str, Any] | None = None,
) -> ObservableLimiter:
    """注册当前文件或请求的局部 limiter 实例。"""
    if limit < 1:
        raise ValueError(f"并发上限必须大于 0: {pool_name}={limit}")
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, pool_name, str(instance_id))
    limiter = _task_limiters.get(key)
    if limiter is None:
        limiter = ObservableLimiter(f"{pool_name}:{instance_id}", limit)
        limiter.event_pool_id = pool_name
        _task_limiters[key] = limiter
    else:
        limiter.set_limit(limit)
    if metadata:
        limiter.instance_metadata = _safe_context(metadata)
    return limiter


def unregister_task_limiter(pool_name: str, instance_id: str) -> None:
    """注销已完成的局部 limiter 实例。"""
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return
    _task_limiters.pop((loop_id, pool_name, str(instance_id)), None)


def _task_pool_snapshot(loop_id: int) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[tuple[str, ObservableLimiter]]] = {}
    for (registered_loop_id, pool_name, instance_id), limiter in _task_limiters.items():
        if registered_loop_id == loop_id:
            grouped.setdefault(pool_name, []).append((instance_id, limiter))

    result: dict[str, dict[str, Any]] = {}
    for pool_name, instances in grouped.items():
        snapshots = [limiter.snapshot() for _, limiter in instances]
        result[pool_name] = {
            "per_instance_limit": max((item["limit"] for item in snapshots), default=0),
            "instance_count": len(instances),
            "busiest_active": max((item["active"] for item in snapshots), default=0),
            "aggregate_active": sum(item["active"] for item in snapshots),
            "aggregate_queued": sum(item["queued"] for item in snapshots),
            "instances": [
                {
                    "instance_id": instance_id,
                    **limiter.snapshot(),
                }
                for instance_id, limiter in instances
            ],
        }
    return result


def runtime_snapshot() -> dict[str, dict[str, Any]]:
    """返回当前事件循环中的全局 limiter 快照。"""
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return {"pools": {}}
    return {
        "pools": {
            name: limiter.snapshot()
            for (registered_loop_id, name), limiter in _limiters.items()
            if registered_loop_id == loop_id
        },
        "task_pools": _task_pool_snapshot(loop_id),
        "events": list(_events.get(loop_id, ())),
    }


def replace_limiters(limits: Mapping[str, int]) -> None:
    """更新 limiter 容量，保留已有对象以保证运行中 acquire/release 配对。"""
    for name, limit in limits.items():
        if limit < 1:
            raise ValueError(f"并发上限必须大于 0: {name}={limit}")
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop_id = id(loop)
    for name, limit in limits.items():
        limiter = _limiters.get((loop_id, name))
        if limiter is None:
            _limiters[(loop_id, name)] = ObservableLimiter(name, limit)
        else:
            limiter.set_limit(limit)


def clear_limiters() -> None:
    """清空当前事件循环 limiter，供测试和生命周期重建使用。"""
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        _limiters.clear()
        _task_limiters.clear()
        _events.clear()
        return
    for key in [key for key in _limiters if key[0] == loop_id]:
        _limiters.pop(key, None)
    for key in [key for key in _task_limiters if key[0] == loop_id]:
        _task_limiters.pop(key, None)
    _events.pop(loop_id, None)
