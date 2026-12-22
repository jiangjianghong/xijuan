"""ObservableLimiter FIFO 单点唤醒、槽位直转交与防丢许可回归测试（Bug 03）。"""

from __future__ import annotations

import asyncio
import gc

import pytest

from utils.concurrency import ObservableLimiter, clear_limiters


@pytest.fixture(autouse=True)
def reset_limiters():
    clear_limiters()
    yield
    clear_limiters()


def test_condition_and_wake_waiters_removed():
    """确认旧的 asyncio.Condition 与 _wake_waiters 已被彻底移除。"""
    assert not hasattr(ObservableLimiter, "_wake_waiters")

    async def _check() -> None:
        limiter = ObservableLimiter("fifo_check", 1)
        assert not hasattr(limiter, "_condition")
        assert hasattr(limiter, "_waiters")

    asyncio.run(_check())


@pytest.mark.asyncio
async def test_strict_fifo_fairness_prevents_barging():
    """limit=1 时 T1-T20 先排队，T0 释放后同 tick 到达的 T21 严格排在 T20 之后。"""
    limiter = ObservableLimiter("fifo_fair", 1)
    order: list[str] = []

    t0_token = await limiter.acquire({"stage": "t0"})

    async def waiter(label: str) -> None:
        token = await limiter.acquire({"stage": label})
        order.append(label)
        limiter.release(token)

    tasks = []
    for i in range(1, 21):
        tasks.append(asyncio.create_task(waiter(f"T{i}")))
        await asyncio.sleep(0)

    assert limiter.snapshot()["queued"] == 20
    assert limiter.available() == 0

    # 同一 tick 内先释放 T0，再让 T21 立刻调用 acquire 尝试插队
    limiter.release(t0_token)
    t21 = asyncio.create_task(waiter("T21"))

    await asyncio.gather(*tasks, t21)

    assert order == [f"T{i}" for i in range(1, 22)]
    snap = limiter.snapshot()
    assert snap["active"] == 0
    assert snap["queued"] == 0
    assert snap["completed"] == 22
    assert len(limiter._waiters) == 0


@pytest.mark.asyncio
async def test_cancel_after_handoff_forwards_slot_to_next_waiter():
    """release() 直转交后、T1 恢复执行前被取消，槽位必须转交给 T2。"""
    limiter = ObservableLimiter("cancel_handoff_next", 1)
    t0_token = await limiter.acquire()
    t2_acquired = False

    async def waiter(is_second: bool = False) -> None:
        nonlocal t2_acquired
        token = await limiter.acquire()
        if is_second:
            t2_acquired = True
        limiter.release(token)

    t1 = asyncio.create_task(waiter())
    t2 = asyncio.create_task(waiter(is_second=True))
    await asyncio.sleep(0)
    assert limiter.snapshot()["queued"] == 2

    # 同一 tick：释放 T0（直转交给 T1）后立刻取消 T1
    limiter.release(t0_token)
    assert len(limiter._waiters) == 1
    assert limiter.snapshot()["active"] == 1
    t1.cancel()

    with pytest.raises(asyncio.CancelledError):
        await t1
    await asyncio.wait_for(t2, timeout=1.0)

    assert t2_acquired is True
    snap = limiter.snapshot()
    assert snap["active"] == 0
    assert snap["queued"] == 0
    assert len(limiter._waiters) == 0


@pytest.mark.asyncio
async def test_cancel_after_handoff_without_next_waiter_decrements_active():
    """release() 直转交后、唯一等待者 T1 恢复前被取消，_active 必须归零且无泄漏。"""
    limiter = ObservableLimiter("cancel_handoff_empty", 1)
    t0_token = await limiter.acquire()

    async def waiter() -> None:
        await limiter.acquire()

    t1 = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    assert limiter.snapshot()["queued"] == 1

    limiter.release(t0_token)
    assert limiter.snapshot()["active"] == 1
    t1.cancel()

    with pytest.raises(asyncio.CancelledError):
        await t1

    snap = limiter.snapshot()
    assert snap["active"] == 0
    assert snap["queued"] == 0
    assert len(limiter._waiters) == 0
    assert limiter.available() == 1

    # 新请求必须能立即成功获取
    new_token = await asyncio.wait_for(limiter.acquire(), timeout=1.0)
    limiter.release(new_token)
    assert limiter.snapshot()["active"] == 0


@pytest.mark.asyncio
async def test_cancel_after_handoff_with_shrink_respects_new_limit():
    """转交后发生缩容且被唤醒者被取消时，必须扣减 _active 而非误唤醒队首。"""
    limiter = ObservableLimiter("cancel_handoff_shrink", 2)
    t0 = await limiter.acquire()
    t1 = await limiter.acquire()
    w2_entered = asyncio.Event()

    async def waiter(event: asyncio.Event | None = None) -> None:
        token = await limiter.acquire()
        if event is not None:
            event.set()
        limiter.release(token)

    w1 = asyncio.create_task(waiter())
    w2 = asyncio.create_task(waiter(w2_entered))
    await asyncio.sleep(0)
    assert limiter.snapshot()["queued"] == 2

    # 释放 t0 -> 槽位直转交给 w1（active=2）
    limiter.release(t0)
    # 立即缩容到 1，再取消 w1：active 应从 2 降为 1，且绝不能唤醒 w2
    limiter.set_limit(1)
    w1.cancel()

    with pytest.raises(asyncio.CancelledError):
        await w1

    await asyncio.sleep(0)
    assert not w2_entered.is_set()
    assert limiter.snapshot()["active"] == 1
    assert limiter.snapshot()["queued"] == 1

    # 释放 t1 后，active==1 <= limit==1，此时才允许唤醒 w2
    limiter.release(t1)
    await asyncio.wait_for(w2, timeout=1.0)
    assert w2_entered.is_set()
    assert limiter.snapshot()["active"] == 0
    assert limiter.snapshot()["queued"] == 0


@pytest.mark.asyncio
async def test_cancel_after_set_limit_expand_handoff_no_leak():
    """set_limit() 扩容唤醒后、协程恢复前被取消，槽位应转交或归还。"""
    limiter = ObservableLimiter("cancel_expand_handoff", 1)
    t0 = await limiter.acquire()
    w2_entered = False

    async def waiter(is_second: bool = False) -> None:
        nonlocal w2_entered
        token = await limiter.acquire()
        if is_second:
            w2_entered = True
        limiter.release(token)

    w1 = asyncio.create_task(waiter())
    w2 = asyncio.create_task(waiter(is_second=True))
    await asyncio.sleep(0)

    # 扩容至 2 唤醒 w1，同时立刻取消 w1
    limiter.set_limit(2)
    assert limiter.snapshot()["active"] == 2
    w1.cancel()

    with pytest.raises(asyncio.CancelledError):
        await w1
    await asyncio.wait_for(w2, timeout=1.0)

    assert w2_entered is True
    assert limiter.snapshot()["active"] == 1
    limiter.release(t0)
    assert limiter.snapshot()["active"] == 0
    assert limiter.snapshot()["queued"] == 0


@pytest.mark.asyncio
async def test_cancelled_waiter_in_queue_does_not_block_new_acquire():
    """队首残留已取消 Future 时，新请求不得误排队挂死。"""
    limiter = ObservableLimiter("stale_cancelled_head", 1)
    t0 = await limiter.acquire()

    async def waiter() -> None:
        await limiter.acquire()

    w1 = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    w1.cancel()
    # 在 w1 尚未执行 except 之前先释放 t0，再让新任务获取
    limiter.release(t0)
    t_new = await asyncio.wait_for(limiter.acquire(), timeout=1.0)
    with pytest.raises(asyncio.CancelledError):
        await w1
    limiter.release(t_new)

    assert limiter.snapshot()["active"] == 0
    assert limiter.snapshot()["queued"] == 0
    assert len(limiter._waiters) == 0


@pytest.mark.asyncio
async def test_dynamic_expand_and_shrink_exact_wake():
    """limit=2 排队 10 个：扩容至 5 精确唤醒 3 个；缩容至 1 逐个归还至 1 后才放行。"""
    limiter = ObservableLimiter("dynamic_resize", 2)
    tokens: list[int] = []
    entered: list[int] = []
    releases: list[asyncio.Event] = []

    tokens.append(await limiter.acquire())
    tokens.append(await limiter.acquire())

    async def waiter(idx: int) -> None:
        ev = asyncio.Event()
        releases.append(ev)
        token = await limiter.acquire({"index": idx})
        entered.append(idx)
        await ev.wait()
        limiter.release(token)

    waiters = []
    for i in range(10):
        waiters.append(asyncio.create_task(waiter(i)))
        await asyncio.sleep(0)

    assert limiter.snapshot()["active"] == 2
    assert limiter.snapshot()["queued"] == 10

    # 扩容至 5：应精确唤醒 idx=0,1,2（共 5 活跃，7 排队）
    limiter.set_limit(5)
    assert limiter.snapshot()["active"] == 5
    await asyncio.sleep(0)
    assert entered == [0, 1, 2]
    assert limiter.snapshot()["queued"] == 7

    # 缩容至 1：不应唤醒任何人
    limiter.set_limit(1)
    await asyncio.sleep(0)
    assert entered == [0, 1, 2]
    assert limiter.snapshot()["active"] == 5
    assert limiter.snapshot()["queued"] == 7

    # 前 4 个释放：active 从 5 -> 4 -> 3 -> 2 -> 1，仍不唤醒 idx=3
    limiter.release(tokens[0])
    assert limiter.snapshot()["active"] == 4
    limiter.release(tokens[1])
    assert limiter.snapshot()["active"] == 3
    releases[0].set()
    await waiters[0]
    assert limiter.snapshot()["active"] == 2
    releases[1].set()
    await waiters[1]
    assert limiter.snapshot()["active"] == 1
    await asyncio.sleep(0)
    assert entered == [0, 1, 2]
    assert limiter.snapshot()["queued"] == 7

    # 第 5 个释放：active==1 <= limit==1，开始唤醒 idx=3
    releases[2].set()
    await waiters[2]
    await asyncio.sleep(0)
    assert entered == [0, 1, 2, 3]
    assert limiter.snapshot()["active"] == 1
    assert limiter.snapshot()["queued"] == 6

    # 全部放行收尾
    for i in range(3, 10):
        releases[i].set()
    await asyncio.gather(*waiters)

    snap = limiter.snapshot()
    assert snap["active"] == 0
    assert snap["queued"] == 0
    assert snap["completed"] == 12
    assert len(limiter._waiters) == 0

    # 扩容数量大于等待者数量时，剩余可用槽位必须准确
    limiter2 = ObservableLimiter("expand_over_waiters", 1)
    held = await limiter2.acquire()
    w = asyncio.create_task(limiter2.acquire())
    await asyncio.sleep(0)
    limiter2.set_limit(5)
    assert limiter2.snapshot()["active"] == 2
    assert limiter2.available() == 3
    w_tok = await asyncio.wait_for(w, timeout=1.0)
    limiter2.release(held)
    limiter2.release(w_tok)
    assert limiter2.snapshot()["active"] == 0
    assert limiter2.available() == 5


@pytest.mark.asyncio
async def test_release_and_set_limit_do_not_create_tasks(monkeypatch):
    """单次 release 与 set_limit 不得创建任何额外 asyncio.Task。"""
    loop = asyncio.get_running_loop()
    limiter = ObservableLimiter("no_extra_task", 1)
    t0 = await limiter.acquire()

    async def waiter() -> None:
        token = await limiter.acquire()
        limiter.release(token)

    w1 = asyncio.create_task(waiter())
    w2 = asyncio.create_task(waiter())
    await asyncio.sleep(0)

    created: list[object] = []
    real_create_task = loop.create_task

    def spy_create_task(*args, **kwargs):
        created.append((args, kwargs))
        return real_create_task(*args, **kwargs)

    monkeypatch.setattr(loop, "create_task", spy_create_task)
    try:
        limiter.release(t0)
        limiter.set_limit(2)
        limiter.set_limit(1)
    finally:
        monkeypatch.setattr(loop, "create_task", real_create_task)

    assert created == []
    await asyncio.gather(w1, w2)
    assert limiter.snapshot()["active"] == 0
    assert limiter.snapshot()["queued"] == 0


@pytest.mark.asyncio
async def test_same_tick_multiple_releases_handoff_in_order():
    """同一 tick 内连续 release 多次时，分别直转交给前 K 个等待者且 _active 守恒。"""
    limiter = ObservableLimiter("multi_release", 3)
    held = [await limiter.acquire() for _ in range(3)]
    order: list[int] = []

    async def waiter(idx: int) -> None:
        token = await limiter.acquire()
        order.append(idx)
        limiter.release(token)

    tasks = []
    for i in range(5):
        tasks.append(asyncio.create_task(waiter(i)))
        await asyncio.sleep(0)

    # 同 tick 连续释放 3 个槽位：应精确转交给 idx=0,1,2，active 保持为 3
    for tok in held:
        limiter.release(tok)
    assert limiter.snapshot()["active"] == 3
    assert limiter.available() == 0

    await asyncio.gather(*tasks)
    assert order == [0, 1, 2, 3, 4]
    assert limiter.snapshot()["active"] == 0
    assert limiter.snapshot()["queued"] == 0


@pytest.mark.asyncio
async def test_release_without_waiters_and_invalid_token():
    """无等待者时 release 直接递减 _active；重复/非法释放仍抛 RuntimeError。"""
    limiter = ObservableLimiter("token_guard", 2)
    token = await limiter.acquire()
    assert limiter.available() == 1
    assert limiter._value == 1

    limiter.release(token)
    assert limiter.snapshot()["active"] == 0
    assert limiter.available() == 2

    with pytest.raises(RuntimeError):
        limiter.release(token)
    with pytest.raises(RuntimeError):
        limiter.release(99999)


@pytest.mark.asyncio
async def test_gc_pressure_500_concurrent_no_lost_wakeup():
    """500 个协程排队 limit=4，每次 release 前后强制 GC（代 0 回收刚创建对象），50 轮无丢唤醒挂死。"""
    limiter = ObservableLimiter("gc_stress", 4)
    rounds = 50
    concurrency = 500

    async def gc_worker(force_full: bool, idx: int) -> None:
        token = await limiter.acquire()
        try:
            await asyncio.sleep(0)
        finally:
            if force_full and idx % 100 == 0:
                gc.collect()
            else:
                gc.collect(0)
            limiter.release(token)
            if force_full and idx % 100 == 0:
                gc.collect()
            else:
                gc.collect(0)

    for r in range(rounds):
        force_full = r % 10 == 0
        await asyncio.wait_for(
            asyncio.gather(*(asyncio.create_task(gc_worker(force_full, i)) for i in range(concurrency))),
            timeout=15.0,
        )
        snap = limiter.snapshot()
        assert snap["active"] == 0
        assert snap["queued"] == 0
        assert len(limiter._waiters) == 0

    assert limiter.snapshot()["completed"] == rounds * concurrency
