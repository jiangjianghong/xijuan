"""回调通知工具：纯内存有界异步保序队列（best-effort 语义）与共享连接池推送。

设计边界说明（Bug 35）：
- 严格保留 ``callback_mode=full`` 的全部字段明细，不做任何裁剪或抽样；
- 采用纯内存队列，对外承诺 **best-effort（尽力而为）** 语义：进程 SIGKILL/OOM
  时未发出的回调允许丢失，调用方应通过状态查询接口兜底；
- 仅在单进程存活、未发生满队丢弃或熔断跳过的同一 ``scope_key``
  （``callback_url|file_id_or_task_id``）内保证 FIFO 发送顺序；
- 队列满时：非终态事件快速丢弃 + WARNING 日志 + 丢弃计数，绝不阻塞主管线；
  终态事件最多短暂反压 100ms 并优先破例入队保送（受硬上限兜底防 OOM）；
- 目标连续超时/5xx 触发 per-host 短熔断（默认 15s），期间跳过非终态事件，
  终态事件绕过熔断并执行有限退避重试。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, Optional
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

from loguru import logger

from utils.config import get_config
from utils.http_pool import (
    build_httpx_timeout,
    compute_retry_delay,
    get_callback_client,
)


CALLBACK_MODE_FULL = "full"
CALLBACK_MODE_SIMPLE = "simple"
CALLBACK_MODES = (CALLBACK_MODE_FULL, CALLBACK_MODE_SIMPLE)

_TERMINAL_EVENTS = frozenset({"stage_done", "stage_failed", "task_done", "task_failed"})
_TERMINAL_BACKPRESSURE_SECONDS = 0.1
_TERMINAL_RETRY_BASE_SECONDS = 0.5
_TERMINAL_RETRY_CAP_SECONDS = 5.0


def is_simple_callback(mode: Optional[str]) -> bool:
    """回调粒度是否为简洁版（只发阶段/任务终态，不发 field_done / rule_done）。"""
    return (mode or CALLBACK_MODE_FULL) == CALLBACK_MODE_SIMPLE


def is_terminal_callback(payload: Dict[str, Any]) -> bool:
    """判定回调是否为终态事件（满队优先保送、绕过熔断、有限退避重试）。"""
    event = payload.get("event")
    if event in _TERMINAL_EVENTS:
        return True
    status = payload.get("status")
    if isinstance(status, str) and (status == "complete" or status.endswith("_failed")):
        return True
    return False


def _resolve_timeout(timeout: Optional[float]) -> float:
    """显式参数优先，否则取当前配置快照。

    每次调用都重读配置，故设置页改完即生效，无需重启（默认参数写死会在
    函数定义时求值一次，热配置就失效了）。
    """
    if timeout is not None:
        return timeout
    return get_config().callback.timeout


def _extract_host(callback_url: str) -> str:
    """提取用于并发限流与熔断隔离的目标 host（netloc）。"""
    parsed = urlparse(callback_url)
    return parsed.netloc.lower() if parsed.netloc else callback_url


def _extract_scope_key(callback_url: str, payload: Dict[str, Any]) -> str:
    """构造保序分片键：同一目标 URL + file_id/task_id 内严格 FIFO 发送。"""
    entity_id = payload.get("file_id") or payload.get("task_id") or ""
    return f"{callback_url}|{entity_id}"


def _dump_json_bytes(payload: Dict[str, Any]) -> bytes:
    """将回调载荷编码为 UTF-8 JSON 字节（供大载荷线程池序列化调用）。"""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _estimate_payload_bytes(value: Any, limit: int) -> int:
    """快速估算载荷 JSON 体积下界，超过 ``limit`` 立即早退避免主循环开销。"""
    if limit <= 0:
        return 1
    total = 0
    stack: list[Any] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            total += len(cur) + 2
        elif isinstance(cur, (bytes, bytearray)):
            total += len(cur)
        elif isinstance(cur, dict):
            total += 2
            for k, v in cur.items():
                if isinstance(k, str):
                    total += len(k) + 4
                else:
                    total += 8
                if total > limit:
                    return total
                stack.append(v)
        elif isinstance(cur, (list, tuple)):
            total += 2
            for item in cur:
                total += 1
                stack.append(item)
        elif cur is None or isinstance(cur, bool):
            total += 5
        else:
            total += 12
        if total > limit:
            return total
    return total


@dataclass(slots=True)
class _CallbackItem:
    callback_url: str
    host: str
    scope_key: str
    payload: Dict[str, Any]
    timeout: float
    is_terminal: bool
    enqueued_at: float


@dataclass(slots=True)
class _HostCircuitState:
    consecutive_failures: int = 0
    open_until: float = 0.0
    half_open_in_flight: bool = False


@dataclass(slots=True)
class _SendOutcome:
    ok: bool
    retryable: bool
    status_code: Optional[int] = None
    retry_after: Optional[str] = None
    error: Optional[BaseException] = None


async def _send_callback_once(
    callback_url: str,
    payload: Dict[str, Any],
    *,
    timeout: Optional[float] = None,
) -> _SendOutcome:
    """执行单次回调 HTTP POST；网络/配置异常只记日志，HTTP >=400 记 warning。"""
    try:
        cfg = get_config().callback
        resolved_timeout = _resolve_timeout(timeout)
        client = get_callback_client()
        req_timeout = build_httpx_timeout(
            resolved_timeout, connect_timeout=min(resolved_timeout, 2.0)
        )
        threshold = cfg.serialize_thread_threshold_bytes
        if _estimate_payload_bytes(payload, threshold) > threshold:
            raw_bytes = await asyncio.to_thread(_dump_json_bytes, payload)
            resp = await client.post(
                callback_url,
                content=raw_bytes,
                headers={"Content-Type": "application/json"},
                timeout=req_timeout,
            )
        else:
            resp = await client.post(callback_url, json=payload, timeout=req_timeout)

        status_code = resp.status_code
        if status_code >= 400:
            logger.warning(
                "回调通知返回错误状态: url={}, status={}, event={}, status_code={}",
                callback_url,
                payload.get("status"),
                payload.get("event", "-"),
                status_code,
            )
            retry_after = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
            return _SendOutcome(
                ok=False,
                retryable=status_code >= 500,
                status_code=status_code,
                retry_after=retry_after,
            )

        logger.debug(
            "回调通知已发送: url={}, status={}, event={}, status_code={}",
            callback_url,
            payload.get("status"),
            payload.get("event", "-"),
            status_code,
        )
        return _SendOutcome(ok=True, retryable=False, status_code=status_code)
    except Exception as e:
        logger.warning(
            "回调通知失败: url={}, status={}, event={}, type={}, error={}",
            callback_url,
            payload.get("status"),
            payload.get("event", "-"),
            type(e).__name__,
            e,
        )
        return _SendOutcome(ok=False, retryable=True, error=e)


async def _post_callback_payload(
    callback_url: Optional[str],
    payload: Dict[str, Any],
    *,
    timeout: Optional[float] = None,
) -> None:
    """发送回调；任何网络、配置解析或接收端错误都只记录日志。"""
    if not callback_url:
        return
    await _send_callback_once(callback_url, payload, timeout=timeout)


_DEFAULT_POST_CALLBACK_PAYLOAD = _post_callback_payload


class CallbackDispatcher:
    """绑定单个事件循环的纯内存有界异步保序回调分发器。"""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._queues: Dict[str, Deque[_CallbackItem]] = {}
        self._scope_workers: Dict[str, asyncio.Task[None]] = {}
        self._host_semaphores: Dict[str, tuple[int, asyncio.Semaphore]] = {}
        self._circuits: Dict[str, _HostCircuitState] = {}

        self._pending_count = 0
        self._inflight_count = 0
        self._accepting = True

        self._space_event = asyncio.Event()
        self._space_event.set()
        self._idle_event = asyncio.Event()
        self._idle_event.set()

        # 可观测指标计数器
        self._enqueued_total = 0
        self._sent_total = 0
        self._failed_total = 0
        self._retried_total = 0
        self._dropped_queue_full = 0
        self._dropped_draining = 0
        self._skipped_circuit_open = 0
        self._terminal_overflow_enqueued = 0

    def _get_host_semaphore(self, host: str, limit: int) -> asyncio.Semaphore:
        entry = self._host_semaphores.get(host)
        if entry is None or entry[0] != limit:
            sem = asyncio.Semaphore(limit)
            self._host_semaphores[host] = (limit, sem)
            return sem
        return entry[1]

    def _get_circuit(self, host: str) -> _HostCircuitState:
        state = self._circuits.get(host)
        if state is None:
            state = _HostCircuitState()
            self._circuits[host] = state
        return state

    def _should_skip_by_circuit(
        self,
        item: _CallbackItem,
        *,
        fail_threshold: int,
    ) -> tuple[bool, bool]:
        """返回 ``(skip, is_half_open_probe)``。终态事件始终绕过熔断。"""
        if item.is_terminal:
            return False, False
        state = self._circuits.get(item.host)
        if state is None or state.consecutive_failures < fail_threshold:
            return False, False
        now = time.monotonic()
        if now < state.open_until:
            return True, False
        # 冷却结束进入半开：仅放行一个探测请求，避免惊群
        if state.half_open_in_flight:
            return True, False
        state.half_open_in_flight = True
        return False, True

    def _record_circuit_result(
        self,
        host: str,
        outcome: _SendOutcome,
        *,
        fail_threshold: int,
        cooldown_seconds: float,
        is_half_open_probe: bool,
    ) -> None:
        state = self._get_circuit(host)
        if outcome.ok:
            if state.open_until > 0.0 or state.consecutive_failures > 0:
                logger.info("回调目标熔断已恢复: host={}", host)
            state.consecutive_failures = 0
            state.open_until = 0.0
            state.half_open_in_flight = False
            return

        if not outcome.retryable:
            # 4xx 不代表目标宕机；仅释放半开探测标记，不触发熔断打开
            if is_half_open_probe:
                state.half_open_in_flight = False
            return

        state.consecutive_failures += 1
        if is_half_open_probe or state.consecutive_failures >= fail_threshold:
            was_open = state.open_until > time.monotonic()
            state.open_until = time.monotonic() + cooldown_seconds
            state.half_open_in_flight = False
            if not was_open:
                logger.warning(
                    "回调目标触发短熔断: host={}, consecutive_failures={}, cooldown={}s",
                    host,
                    state.consecutive_failures,
                    cooldown_seconds,
                )

    def _enqueue_item_sync(self, item: _CallbackItem) -> None:
        queue = self._queues.get(item.scope_key)
        if queue is None:
            queue = deque()
            self._queues[item.scope_key] = queue
        queue.append(item)
        self._pending_count += 1
        self._enqueued_total += 1
        self._idle_event.clear()

        if item.scope_key not in self._scope_workers:
            worker = asyncio.create_task(
                self._run_scope_worker(item.scope_key),
                name=f"callback-worker:{item.host}",
            )
            self._scope_workers[item.scope_key] = worker

    def _update_idle_state(self) -> None:
        if self._pending_count == 0 and self._inflight_count == 0 and not self._scope_workers:
            self._idle_event.set()

    def _update_space_state(self, maxsize: int) -> None:
        if self._pending_count < maxsize:
            self._space_event.set()
        else:
            self._space_event.clear()

    async def enqueue(
        self,
        callback_url: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> bool:
        """非阻塞入队（终态满队最多短暂反压 100ms 并优先破例保送）。"""
        if not self._accepting:
            self._dropped_draining += 1
            logger.warning(
                "回调队列正在停机排空，丢弃事件(best-effort): url={}, status={}, event={}",
                callback_url,
                payload.get("status"),
                payload.get("event", "-"),
            )
            return False

        # 入队时快照 timeout，保证热配置改前改后入队的事件各自使用对应超时
        try:
            resolved_timeout = _resolve_timeout(timeout)
        except Exception as e:
            logger.warning(
                "回调通知失败: url={}, status={}, event={}, type={}, error={}",
                callback_url,
                payload.get("status"),
                payload.get("event", "-"),
                type(e).__name__,
                e,
            )
            return False

        cfg = get_config().callback
        maxsize = cfg.queue_maxsize
        terminal = is_terminal_callback(payload)
        item = _CallbackItem(
            callback_url=callback_url,
            host=_extract_host(callback_url),
            scope_key=_extract_scope_key(callback_url, payload),
            payload=payload,
            timeout=resolved_timeout,
            is_terminal=terminal,
            enqueued_at=time.monotonic(),
        )

        if self._pending_count < maxsize:
            self._enqueue_item_sync(item)
            self._update_space_state(maxsize)
            return True

        # 队列已满：非终态事件快速丢弃，绝不阻塞主管线
        if not terminal:
            self._dropped_queue_full += 1
            logger.warning(
                "回调队列已满，丢弃非终态事件(best-effort): url={}, status={}, event={}, "
                "scope_key={}, pending={}, maxsize={}, callback_dropped_total={}",
                item.callback_url,
                payload.get("status"),
                payload.get("event", "-"),
                item.scope_key,
                self._pending_count,
                maxsize,
                self._dropped_queue_full + self._dropped_draining,
            )
            return False

        # 终态事件：最多等待 100ms 短暂反压
        deadline = self._loop.time() + _TERMINAL_BACKPRESSURE_SECONDS
        while self._pending_count >= maxsize and self._accepting:
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                break
            self._space_event.clear()
            try:
                await asyncio.wait_for(self._space_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                break

        if not self._accepting:
            self._dropped_draining += 1
            logger.warning(
                "回调队列正在停机排空，丢弃终态事件(best-effort): url={}, status={}, event={}",
                item.callback_url,
                payload.get("status"),
                payload.get("event", "-"),
            )
            return False

        cfg = get_config().callback
        maxsize = cfg.queue_maxsize
        if self._pending_count < maxsize:
            self._enqueue_item_sync(item)
            self._update_space_state(maxsize)
            return True

        # 100ms 反压后仍满：受硬上限保护破例保送终态，既不挂死管线又尽量不丢终态
        hard_maxsize = maxsize + max(100, maxsize // 2)
        if self._pending_count < hard_maxsize:
            self._terminal_overflow_enqueued += 1
            self._enqueue_item_sync(item)
            self._space_event.clear()
            logger.warning(
                "回调队列已满且 100ms 反压超时，终态事件优先破例入队: url={}, status={}, "
                "event={}, pending={}, maxsize={}, hard_maxsize={}",
                item.callback_url,
                payload.get("status"),
                payload.get("event", "-"),
                self._pending_count,
                maxsize,
                hard_maxsize,
            )
            return True

        self._dropped_queue_full += 1
        logger.warning(
            "回调队列达到终态硬上限，丢弃终态事件(best-effort): url={}, status={}, "
            "event={}, pending={}, hard_maxsize={}, callback_dropped_total={}",
            item.callback_url,
            payload.get("status"),
            payload.get("event", "-"),
            self._pending_count,
            hard_maxsize,
            self._dropped_queue_full + self._dropped_draining,
        )
        return False

    async def _deliver_item(self, item: _CallbackItem) -> None:
        cfg = get_config().callback
        fail_threshold = cfg.circuit_fail_threshold
        cooldown_seconds = cfg.circuit_cooldown_seconds

        skip, is_half_open_probe = self._should_skip_by_circuit(
            item, fail_threshold=fail_threshold
        )
        if skip:
            self._skipped_circuit_open += 1
            logger.warning(
                "回调目标熔断打开，跳过非终态事件(best-effort): host={}, url={}, status={}, event={}",
                item.host,
                item.callback_url,
                item.payload.get("status"),
                item.payload.get("event", "-"),
            )
            return

        max_retries = cfg.terminal_retry_count if item.is_terminal else 0
        sem = self._get_host_semaphore(item.host, cfg.max_concurrency_per_host)
        use_custom_post = _post_callback_payload is not _DEFAULT_POST_CALLBACK_PAYLOAD

        for attempt in range(max_retries + 1):
            async with sem:
                if use_custom_post:
                    try:
                        await _post_callback_payload(
                            item.callback_url,
                            item.payload,
                            timeout=item.timeout,
                        )
                        outcome = _SendOutcome(ok=True, retryable=False)
                    except Exception as e:
                        logger.warning(
                            "回调通知失败: url={}, status={}, event={}, type={}, error={}",
                            item.callback_url,
                            item.payload.get("status"),
                            item.payload.get("event", "-"),
                            type(e).__name__,
                            e,
                        )
                        outcome = _SendOutcome(ok=False, retryable=True, error=e)
                else:
                    outcome = await _send_callback_once(
                        item.callback_url,
                        item.payload,
                        timeout=item.timeout,
                    )

            self._record_circuit_result(
                item.host,
                outcome,
                fail_threshold=fail_threshold,
                cooldown_seconds=cooldown_seconds,
                is_half_open_probe=is_half_open_probe and attempt == 0,
            )

            if outcome.ok:
                self._sent_total += 1
                return

            if not outcome.retryable or attempt >= max_retries:
                self._failed_total += 1
                return

            self._retried_total += 1
            delay = compute_retry_delay(
                attempt,
                retry_after_header=outcome.retry_after,
                base=_TERMINAL_RETRY_BASE_SECONDS,
                cap=_TERMINAL_RETRY_CAP_SECONDS,
            )
            logger.warning(
                "终态回调将在 {:.2f}s 后重试 ({}/{}): url={}, status={}, event={}, status_code={}",
                delay,
                attempt + 1,
                max_retries,
                item.callback_url,
                item.payload.get("status"),
                item.payload.get("event", "-"),
                outcome.status_code,
            )
            await asyncio.sleep(delay)

    async def _run_scope_worker(self, scope_key: str) -> None:
        try:
            while True:
                queue = self._queues.get(scope_key)
                if not queue:
                    break
                item = queue.popleft()
                self._pending_count -= 1
                self._inflight_count += 1
                self._update_space_state(get_config().callback.queue_maxsize)
                try:
                    await self._deliver_item(item)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._failed_total += 1
                    logger.warning(
                        "回调分发器执行异常: scope_key={}, type={}, error={}",
                        scope_key,
                        type(exc).__name__,
                        exc,
                    )
                finally:
                    self._inflight_count -= 1
        finally:
            queue = self._queues.get(scope_key)
            if not queue:
                self._queues.pop(scope_key, None)
                self._scope_workers.pop(scope_key, None)
            else:
                # 极少数外部取消场景：保持队列状态一致
                self._scope_workers.pop(scope_key, None)
            self._update_idle_state()

    async def flush(self, timeout: float = 10.0) -> bool:
        """等待当前所有已入队与在途回调发送完毕，但不关闭队列。"""
        if self._idle_event.is_set():
            return True
        try:
            await asyncio.wait_for(self._idle_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            logger.warning(
                "等待回调队列排空超时: timeout={}s, pending={}, inflight={}, active_scopes={}",
                timeout,
                self._pending_count,
                self._inflight_count,
                len(self._scope_workers),
            )
            return False

    async def drain(self, timeout: float = 5.0) -> bool:
        """停机优雅排空：停止接收新事件，等待队列发空；超时则取消残留任务。"""
        self._accepting = False
        self._space_event.set()
        drained = await self.flush(timeout=timeout)
        if not drained and self._scope_workers:
            tasks = list(self._scope_workers.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            remaining_pending = sum(len(q) for q in self._queues.values())
            if remaining_pending:
                self._dropped_draining += remaining_pending
                logger.warning(
                    "回调队列停机超时强制丢弃剩余事件(best-effort): dropped={}",
                    remaining_pending,
                )
            self._queues.clear()
            self._scope_workers.clear()
            self._pending_count = 0
            self._inflight_count = 0
            self._idle_event.set()
        return drained

    def get_metrics(self) -> Dict[str, Any]:
        """返回当前分发器的可观测运行指标快照。"""
        now = time.monotonic()
        open_circuits = sum(
            1 for state in self._circuits.values() if state.open_until > now
        )
        return {
            "enqueued_total": self._enqueued_total,
            "sent_total": self._sent_total,
            "failed_total": self._failed_total,
            "retried_total": self._retried_total,
            "dropped_queue_full": self._dropped_queue_full,
            "dropped_draining": self._dropped_draining,
            "callback_dropped_total": self._dropped_queue_full + self._dropped_draining,
            "skipped_circuit_open": self._skipped_circuit_open,
            "terminal_overflow_enqueued": self._terminal_overflow_enqueued,
            "pending": self._pending_count,
            "inflight": self._inflight_count,
            "active_scopes": len(self._scope_workers),
            "open_circuits": open_circuits,
            "accepting": self._accepting,
        }


# 按事件循环隔离分发器实例，避免 Windows / 多事件循环测试下跨 loop 复用队列或 Task。
_dispatchers: WeakKeyDictionary[asyncio.AbstractEventLoop, CallbackDispatcher] = (
    WeakKeyDictionary()
)


def _prune_closed_dispatchers() -> None:
    stale = [loop for loop in list(_dispatchers.keys()) if loop.is_closed()]
    for loop in stale:
        _dispatchers.pop(loop, None)


def get_callback_dispatcher() -> CallbackDispatcher:
    """获取当前运行事件循环对应的回调分发器。"""
    loop = asyncio.get_running_loop()
    dispatcher = _dispatchers.get(loop)
    if dispatcher is None:
        _prune_closed_dispatchers()
        dispatcher = CallbackDispatcher()
        _dispatchers[loop] = dispatcher
    return dispatcher


def get_callback_metrics() -> Dict[str, Any]:
    """获取当前事件循环回调分发器的运行指标快照。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return {
            "enqueued_total": 0,
            "sent_total": 0,
            "failed_total": 0,
            "retried_total": 0,
            "dropped_queue_full": 0,
            "dropped_draining": 0,
            "callback_dropped_total": 0,
            "skipped_circuit_open": 0,
            "terminal_overflow_enqueued": 0,
            "pending": 0,
            "inflight": 0,
            "active_scopes": 0,
            "open_circuits": 0,
            "accepting": True,
        }
    dispatcher = _dispatchers.get(loop)
    if dispatcher is None:
        return {
            "enqueued_total": 0,
            "sent_total": 0,
            "failed_total": 0,
            "retried_total": 0,
            "dropped_queue_full": 0,
            "dropped_draining": 0,
            "callback_dropped_total": 0,
            "skipped_circuit_open": 0,
            "terminal_overflow_enqueued": 0,
            "pending": 0,
            "inflight": 0,
            "active_scopes": 0,
            "open_circuits": 0,
            "accepting": True,
        }
    return dispatcher.get_metrics()


async def flush_callback_queue(timeout: float = 10.0) -> bool:
    """等待当前事件循环已入队回调全部发送完成（不停止后续接收）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return True
    dispatcher = _dispatchers.get(loop)
    if dispatcher is None:
        return True
    return await dispatcher.flush(timeout=timeout)


async def drain_callback_queue(timeout: float = 5.0) -> bool:
    """停机前排空当前事件循环的回调队列并清理分发器引用。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return True
    dispatcher = _dispatchers.get(loop)
    if dispatcher is None:
        _prune_closed_dispatchers()
        return True
    try:
        return await dispatcher.drain(timeout=timeout)
    finally:
        _dispatchers.pop(loop, None)
        _prune_closed_dispatchers()


async def enqueue_callback(
    callback_url: Optional[str],
    payload: Dict[str, Any],
    *,
    timeout: Optional[float] = None,
) -> bool:
    """将回调事件非阻塞入队至当前事件循环的保序分发器。"""
    if not callback_url:
        return False
    dispatcher = get_callback_dispatcher()
    return await dispatcher.enqueue(callback_url, payload, timeout=timeout)


async def notify_callback(
    callback_url: Optional[str],
    file_id: str,
    status: str,
    *,
    event: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> None:
    """向回调地址异步投递阶段状态（非阻塞保序队列，full 载荷 100% 完整保留）。

    Payload 形式：
        {"file_id": ..., "status": ...}                            # 阶段入口（event/data 均不传）
        {"file_id": ..., "status": ..., "event": "field_done", "data": {...}}   # 单字段完成
        {"file_id": ..., "status": ..., "event": "rule_done",  "data": {...}}   # 单规则完成
        {"file_id": ..., "status": ..., "event": "stage_done", "data": {...}}   # 阶段完整数据

    Args:
        callback_url: 回调地址，为 None 时静默跳过。
        file_id: 文件 ID。
        status: 当前阶段状态（parsing / tableing / chunking / embedding / extracting / analyzing / complete）。
        event: 可选事件类型（field_done / rule_done / stage_done）。
        data: 可选事件数据，仅在 event 非空时携带。
        timeout: HTTP 请求超时（秒）。为空时取 callback.timeout 配置（默认
            2.5s，避免接收端慢拖累主流程）。
    """
    payload: Dict[str, Any] = {"file_id": file_id, "status": status}
    if event:
        payload["event"] = event
        if data is not None:
            payload["data"] = data

    await enqueue_callback(callback_url, payload, timeout=timeout)


def build_analysis_task_payload(
    task_id: str,
    status: str,
    *,
    event: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构造独立分析任务的 callback/SSE 公共 envelope。"""

    payload: Dict[str, Any] = {"task_id": task_id, "status": status}
    if event:
        payload["event"] = event
        if data is not None:
            payload["data"] = data
    return payload


async def notify_analysis_task_callback(
    callback_url: Optional[str],
    task_id: str,
    status: str,
    *,
    event: Optional[str] = None,
    data: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
) -> None:
    """异步投递独立逻辑分析任务事件，失败不影响任务执行。

    timeout 为空时取 callback.timeout 配置。
    """

    await enqueue_callback(
        callback_url,
        build_analysis_task_payload(
            task_id,
            status,
            event=event,
            data=data,
        ),
        timeout=timeout,
    )
