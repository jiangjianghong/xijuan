"""Bug 04 回归测试：跨线程热更新、全局/局部池隔离、引用计数与调试隔离。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from loguru import logger

import service.extraction_service as es
from utils import concurrency as cc
from utils.concurrency import (
    TASK_POOL_NAMES,
    bind_main_loop,
    clear_limiters,
    get_limiter,
    register_task_limiter,
    replace_limiters,
    runtime_snapshot,
    task_limiter_scope,
    unregister_task_limiter,
)


@pytest.fixture(autouse=True)
def reset_limiters():
    clear_limiters()
    yield
    clear_limiters()


def _field(field_id: str, *, is_advanced: int = 0):
    return SimpleNamespace(
        field_id=field_id,
        field_name=f"字段{field_id}",
        priority=0,
        is_advanced=is_advanced,
        source_type="text",
        search_type="context",
        search_config={},
        use_llm=1,
    )


@pytest.mark.asyncio
async def test_n04_cross_thread_replace_limiters_applies_to_main_loop():
    """工作线程无 running loop 时，应通过 call_soon_threadsafe 投递到主循环生效。"""
    loop = asyncio.get_running_loop()
    bind_main_loop(loop)
    glim = get_limiter("global_llm", 16)
    tlim = register_task_limiter("task_extraction", "file-hot", 4)

    await asyncio.to_thread(
        replace_limiters,
        {
            "global_llm": 24,
            "task_extraction": 2,
            "task_table_validation": 3,
            "task_file_analysis": 5,
            "task_embedding": 6,
        },
    )
    # 让主循环调度一次 call_soon_threadsafe 回调
    await asyncio.sleep(0)

    assert glim.limit == 24
    assert get_limiter("global_llm", 16).limit == 24
    assert tlim.limit == 2

    loop_id = id(loop)
    for task_pool in TASK_POOL_NAMES:
        assert (loop_id, task_pool) not in cc._limiters
    assert "pools" in runtime_snapshot()
    for task_pool in TASK_POOL_NAMES:
        assert task_pool not in runtime_snapshot()["pools"]


@pytest.mark.asyncio
async def test_n04_main_loop_replace_limiters_updates_active_task_pool_only():
    """主循环调用 replace_limiters 时，局部池更新活跃实例且绝不污染全局 _limiters。"""
    loop_id = id(asyncio.get_running_loop())
    glim = get_limiter("global_llm", 16)
    tlim_a = register_task_limiter("task_extraction", "file-a", 4)
    tlim_b = register_task_limiter("task_extraction", "file-b", 4)

    replace_limiters({"global_llm": 12, "task_extraction": 2})

    assert glim.limit == 12
    assert tlim_a.limit == 2
    assert tlim_b.limit == 2
    assert (loop_id, "task_extraction") not in cc._limiters


@pytest.mark.asyncio
async def test_replace_limiters_warns_when_no_loop_bound():
    """既无 running loop 又未绑定 _main_loop 时，必须记录 warning 而非静默吞掉。"""
    clear_limiters()
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING")
    try:
        await asyncio.to_thread(replace_limiters, {"global_llm": 8})
    finally:
        logger.remove(sink_id)

    assert any("未生效" in m for m in messages)


@pytest.mark.asyncio
async def test_replace_limiters_rejects_non_positive_limit():
    with pytest.raises(ValueError):
        await asyncio.to_thread(replace_limiters, {"global_llm": 0})


@pytest.mark.asyncio
async def test_task_limiter_reference_counting():
    """同 file_id 并发注册两次时，先退出不删除条目，最后一次退出才清理。"""
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, "task_extraction", "file-ref")

    first = register_task_limiter("task_extraction", "file-ref", 4)
    second = register_task_limiter("task_extraction", "file-ref", 4)
    assert first is second
    assert cc._task_limiter_refs[key] == 2

    unregister_task_limiter("task_extraction", "file-ref")
    assert key in cc._task_limiters
    assert cc._task_limiter_refs[key] == 1
    snapshot = runtime_snapshot()["task_pools"]["task_extraction"]
    assert snapshot["instance_count"] == 1
    assert snapshot["instances"][0]["instance_id"] == "file-ref"

    unregister_task_limiter("task_extraction", "file-ref")
    assert key not in cc._task_limiters
    assert key not in cc._task_limiter_refs
    assert "task_extraction" not in runtime_snapshot()["task_pools"]


@pytest.mark.asyncio
async def test_unregister_waits_for_active_and_queued_holders():
    """即使引用计数归零，只要仍有活跃或排队任务，就不能移除注册表条目。"""
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, "task_extraction", "file-busy")
    limiter = register_task_limiter("task_extraction", "file-busy", 1)
    token = await limiter.acquire()

    unregister_task_limiter("task_extraction", "file-busy")
    assert key in cc._task_limiters
    assert cc._task_limiter_refs[key] == 0

    limiter.release(token)
    unregister_task_limiter("task_extraction", "file-busy")
    assert key not in cc._task_limiters
    assert key not in cc._task_limiter_refs


@pytest.mark.asyncio
async def test_task_limiter_scope_cleans_up_on_error():
    with pytest.raises(RuntimeError, match="boom"):
        async with task_limiter_scope("task_extraction", "file-err", 2):
            assert "task_extraction" in runtime_snapshot()["task_pools"]
            raise RuntimeError("boom")

    assert "task_extraction" not in runtime_snapshot()["task_pools"]
    assert cc._task_limiter_refs == {}


def test_clear_limiters_resets_refs_and_main_loop():
    async def _run():
        loop = asyncio.get_running_loop()
        bind_main_loop(loop)
        register_task_limiter("task_extraction", "f1", 2)
        assert cc._main_loop is loop
        assert cc._task_limiter_refs
        clear_limiters()
        assert cc._main_loop is None
        assert cc._task_limiter_refs == {}
        assert cc._task_limiters == {}
        assert cc._limiters == {}

    asyncio.run(_run())


@pytest.mark.asyncio
async def test_run_field_group_does_not_leak_task_limiter(monkeypatch):
    async def fake_extract(file_id, field, snapshot, values, pages, pages_from=None):
        return "v", "r", None, []

    monkeypatch.setattr(es, "_extract_field_result", fake_extract)

    await es._run_field_group(
        "file-single",
        [_field("f1"), _field("f2")],
        snapshot=None,
        field_values={},
        field_source_pages={},
        field_pages_from={},
        task_limit=2,
        global_limit=4,
        start_index=0,
    )

    assert "task_extraction" not in runtime_snapshot()["task_pools"]
    assert cc._task_limiter_refs == {}


class _DummySession:
    async def execute(self, stmt):
        return SimpleNamespace(scalar_one_or_none=lambda: None)

    def add(self, obj):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass


@pytest.mark.asyncio
async def test_debug_reextract_is_isolated_from_formal_pipeline(monkeypatch):
    """调试重抽与正式抽取并发运行时，调试退出不得注销正式管线的 task_extraction。"""
    formal_started = asyncio.Event()
    debug_done = asyncio.Event()
    release_formal = asyncio.Event()
    seen_instances_during_debug: list[str] = []

    async def fake_extract(file_id, field, snapshot, values, pages, pages_from=None):
        if field.field_id == "formal":
            formal_started.set()
            await release_formal.wait()
            return "fv", "fr", None, []
        snap = runtime_snapshot()["task_pools"]["task_extraction"]
        seen_instances_during_debug.extend(item["instance_id"] for item in snap["instances"])
        return "dv", "dr", None, []

    monkeypatch.setattr(es, "_extract_field_result", fake_extract)
    monkeypatch.setattr(
        es,
        "get_config",
        lambda: SimpleNamespace(
            concurrency=SimpleNamespace(task_extraction=2, global_extraction=4)
        ),
    )

    async def run_formal():
        return [
            item
            async for item in es._iter_extraction_results(
                "file-iso",
                _DummySession(),
                snapshot=None,
                ordered_fields=[_field("formal")],
                basic_count=1,
                task_limit=2,
                global_limit=4,
            )
        ]

    async def run_debug():
        await formal_started.wait()
        plan = SimpleNamespace(
            file_id="file-iso",
            direct_field_ids=["dbg"],
            ordered_fields=[_field("dbg")],
            basic_count=1,
            snapshot=None,
        )
        items = [item async for item in es.iter_temporary_extraction_results(plan)]
        debug_done.set()
        return items

    formal_task = asyncio.create_task(run_formal())
    debug_task = asyncio.create_task(run_debug())

    await asyncio.wait_for(debug_done.wait(), timeout=2)
    # 调试结束后，正式管线的实例必须仍在注册表中，且调试实例已清理
    instances_after_debug = [
        item["instance_id"]
        for item in runtime_snapshot()["task_pools"]["task_extraction"]["instances"]
    ]
    assert instances_after_debug == ["file-iso"]
    assert "file-iso" in seen_instances_during_debug
    assert any(inst.startswith("debug:file-iso:") for inst in seen_instances_during_debug)

    release_formal.set()
    await asyncio.gather(formal_task, debug_task)
    assert "task_extraction" not in runtime_snapshot()["task_pools"]
    assert cc._task_limiter_refs == {}
