"""Bug 40 回归测试：MySQL 原子 Upsert（含版本守卫）、reason 截断、单条隔离与 as_completed 流式推进。

真实 MySQL 测试全部在随机命名的临时隔离库中执行（Base.metadata.create_all），
并在 finally 中无条件 DROP DATABASE，绝不触碰默认开发库。
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, aclosing
from types import SimpleNamespace
from uuid import uuid4

import pymysql
import pytest
from sqlalchemy import URL, event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import service.analysis_service as analysis_service
import service.extraction_service as extraction_service
from model.tables import AnalysisResult, Base, ExtractionResult, File
from service.stage_status import StaleRunError
from utils.concurrency import clear_limiters
from utils.config import get_config
from utils.errors import MAX_TEXT_BYTES, truncate_utf8_bytes


def _mysql_cfg():
    return get_config().mysql


@asynccontextmanager
async def _isolated_mysql_db():
    """创建临时 MySQL 隔离库并建表，退出时无条件删除。"""
    cfg = _mysql_cfg()
    db_name = f"xijuan_bug40_{uuid4().hex[:12]}"
    admin_conn = pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.username,
        password=cfg.password,
        connect_timeout=5,
        autocommit=True,
    )
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    except Exception:
        admin_conn.close()
        raise

    url = URL.create(
        drivername="mysql+aiomysql",
        username=cfg.username,
        password=cfg.password,
        host=cfg.host,
        port=cfg.port,
        database=db_name,
        query={"charset": "utf8mb4"},
    )
    engine = create_async_engine(url, pool_size=10, max_overflow=4, echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield SimpleNamespace(engine=engine, factory=factory, db_name=db_name)
    finally:
        await engine.dispose()
        try:
            with admin_conn.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
        finally:
            admin_conn.close()


def _rule_snapshot(rule_id: str) -> analysis_service.FileRuleSnapshot:
    return analysis_service.FileRuleSnapshot(
        rule_id=rule_id,
        rule_name=f"规则-{rule_id}",
        rule_type="judge",
        depend_fields=(),
        expression="expr",
        web_search=None,
        system_prompt="",
        is_formatted=False,
        output_schema=None,
        version=1,
    )


def _rule_comp(rule_id: str, *, result: str = "true", reason: str = "ok", success: bool = True):
    return analysis_service.FileRuleComputation(
        rule_id=rule_id,
        rule_name=f"规则-{rule_id}",
        rule_type="judge",
        result=result,
        reason=reason,
        input_values={"k": "v"},
        source_refs={"r": [{"text": "证据"}]},
        success=success,
        version=2,
        token_usage={"total_tokens": 10},
    )


# ── 1. truncate_utf8_bytes 单元验证 ───────────────────────────


def test_truncate_utf8_bytes_respects_utf8_limit_and_boundaries():
    """短文本原样返回；超长中文/Emoji 按 UTF-8 字节截断且不撕裂多字节字符。"""
    assert truncate_utf8_bytes("", 100) == ""
    assert truncate_utf8_bytes("短文本abc", 100) == "短文本abc"

    long_cjk = "中文内容" * 15000  # 约 180 KB
    truncated = truncate_utf8_bytes(long_cjk, MAX_TEXT_BYTES)
    encoded = truncated.encode("utf-8")
    assert len(encoded) <= MAX_TEXT_BYTES
    assert truncated.endswith("...(已截断)")
    assert encoded.decode("utf-8") == truncated

    long_emoji = "😀" * 20000  # 每字 4 字节，共 80 KB
    emoji_trunc = truncate_utf8_bytes(long_emoji, 60000)
    assert len(emoji_trunc.encode("utf-8")) <= 60000
    assert emoji_trunc.endswith("...(已截断)")

    tiny = truncate_utf8_bytes("你好世界", 5)
    assert len(tiny.encode("utf-8")) <= 5


# ── 2. 真实 MySQL 并发 Upsert & 守卫验证（隔离临时库） ─────────


@pytest.mark.asyncio
async def test_mysql_concurrent_upsert_analysis_and_extraction():
    """8 路并发写入不同 run_version，零冲突零死锁且最终严格保留 run_version=8。"""
    async with _isolated_mysql_db() as iso:
        async def _write_analysis(ver: int):
            async with iso.factory() as session:
                await analysis_service.upsert_analysis_result(
                    session,
                    file_id="f1",
                    rule_id="r1",
                    rule_version=ver,
                    result_value=f"val_{ver}",
                    input_values={"v": str(ver)},
                    reason=f"reason_{ver}",
                    source_refs={"src": [{"ver": ver}]},
                    token_usage={"total": ver},
                    run_version=ver,
                    is_failure=False,
                )
                await session.commit()

        async def _write_extraction(ver: int):
            async with iso.factory() as session:
                await extraction_service.upsert_extraction_result(
                    session,
                    file_id="f1",
                    field_id="k1",
                    field_version=ver,
                    extracted_value=f"ext_{ver}",
                    reason=f"ereason_{ver}",
                    source_refs={"src": [{"ver": ver}]},
                    model_pages=[ver],
                    token_usage={"total": ver},
                    run_version=ver,
                    is_failure=False,
                )
                await session.commit()

        await asyncio.gather(*[_write_analysis(v) for v in (3, 1, 8, 5, 2, 7, 4, 6)])
        await asyncio.gather(*[_write_extraction(v) for v in (4, 2, 6, 8, 1, 5, 3, 7)])

        async with iso.factory() as session:
            ar = (
                await session.execute(
                    select(AnalysisResult).where(
                        AnalysisResult.file_id == "f1",
                        AnalysisResult.rule_id == "r1",
                    )
                )
            ).scalar_one()
            er = (
                await session.execute(
                    select(ExtractionResult).where(
                        ExtractionResult.file_id == "f1",
                        ExtractionResult.field_id == "k1",
                    )
                )
            ).scalar_one()

        assert ar.run_version == 8
        assert ar.result_value == "val_8"
        assert ar.rule_version == 8
        assert ar.input_values == {"v": "8"}
        assert ar.source_refs == {"src": [{"ver": 8}]}
        assert ar.token_usage == {"total": 8}

        assert er.run_version == 8
        assert er.extracted_value == "ext_8"
        assert er.field_version == 8
        assert er.model_pages == [8]
        assert er.source_refs == {"src": [{"ver": 8}]}
        assert er.token_usage == {"total": 8}


@pytest.mark.asyncio
async def test_mysql_failure_guard_strict_gt_never_overwrites_same_run_success():
    """E14 回归：is_failure=True 用严格 > 守卫，绝不覆盖同轮成功，但高版本重试可覆盖旧版本。"""
    async with _isolated_mysql_db() as iso:
        async with iso.factory() as s:
            await analysis_service.upsert_analysis_result(
                s,
                file_id="f1",
                rule_id="r1",
                rule_version=2,
                result_value="ok",
                input_values={"a": "1"},
                reason="good",
                source_refs={"k": [{"p": 1}]},
                token_usage={"t": 5},
                run_version=5,
                is_failure=False,
            )
            await s.commit()

            # 同轮失败：5 > 5 为假，必须完整保留成功值
            await analysis_service.upsert_analysis_result(
                s,
                file_id="f1",
                rule_id="r1",
                rule_version=1,
                result_value="",
                input_values={},
                reason="same_run_fail",
                source_refs=None,
                token_usage=None,
                run_version=5,
                is_failure=True,
            )
            # 旧轮失败：4 > 5 为假，必须完整保留成功值
            await analysis_service.upsert_analysis_result(
                s,
                file_id="f1",
                rule_id="r1",
                rule_version=1,
                result_value="",
                input_values={},
                reason="old_run_fail",
                source_refs=None,
                token_usage=None,
                run_version=4,
                is_failure=True,
            )
            await s.commit()

            row = (
                await s.execute(
                    select(AnalysisResult).where(
                        AnalysisResult.file_id == "f1", AnalysisResult.rule_id == "r1"
                    )
                )
            ).scalar_one()
            assert (row.run_version, row.result_value, row.reason, row.rule_version) == (
                5,
                "ok",
                "good",
                2,
            )

            # 高版本失败重试：6 > 5 为真，允许覆盖旧版本
            await analysis_service.upsert_analysis_result(
                s,
                file_id="f1",
                rule_id="r1",
                rule_version=3,
                result_value="",
                input_values={},
                reason="retry_fail_v6",
                source_refs=None,
                token_usage=None,
                run_version=6,
                is_failure=True,
            )
            # 低版本成功晚到：5 >= 6 为假，不得覆盖 v6
            await analysis_service.upsert_analysis_result(
                s,
                file_id="f1",
                rule_id="r1",
                rule_version=9,
                result_value="stale_ok",
                input_values={},
                reason="stale",
                source_refs=None,
                token_usage=None,
                run_version=5,
                is_failure=False,
            )
            await s.commit()
            s.expire_all()

            row2 = (
                await s.execute(
                    select(AnalysisResult).where(
                        AnalysisResult.file_id == "f1", AnalysisResult.rule_id == "r1"
                    )
                )
            ).scalar_one()
            assert (row2.run_version, row2.result_value, row2.reason, row2.rule_version) == (
                6,
                "",
                "retry_fail_v6",
                3,
            )

        # extraction_result 同构验证
        async with iso.factory() as s:
            await extraction_service.upsert_extraction_result(
                s,
                file_id="f1",
                field_id="k1",
                field_version=2,
                extracted_value="ok_ext",
                reason="good_ext",
                source_refs={"x": [1]},
                model_pages=[1],
                token_usage={"t": 3},
                run_version=5,
                is_failure=False,
            )
            await s.execute(select(ExtractionResult))
            await s.commit()

            await extraction_service.upsert_extraction_result(
                s,
                file_id="f1",
                field_id="k1",
                field_version=1,
                extracted_value="",
                reason="same_run_fail",
                source_refs=None,
                model_pages=None,
                token_usage=None,
                run_version=5,
                is_failure=True,
            )
            await s.commit()

            er = (
                await s.execute(
                    select(ExtractionResult).where(
                        ExtractionResult.file_id == "f1", ExtractionResult.field_id == "k1"
                    )
                )
            ).scalar_one()
            assert (er.run_version, er.extracted_value, er.reason, er.field_version) == (
                5,
                "ok_ext",
                "good_ext",
                2,
            )

            await extraction_service.upsert_extraction_result(
                s,
                file_id="f1",
                field_id="k1",
                field_version=3,
                extracted_value="",
                reason="v6_fail",
                source_refs=None,
                model_pages=None,
                token_usage=None,
                run_version=6,
                is_failure=True,
            )
            await s.commit()
            s.expire_all()

            er2 = (
                await s.execute(
                    select(ExtractionResult).where(
                        ExtractionResult.file_id == "f1", ExtractionResult.field_id == "k1"
                    )
                )
            ).scalar_one()
            assert (er2.run_version, er2.extracted_value, er2.reason) == (6, "", "v6_fail")


@pytest.mark.asyncio
async def test_mysql_zero_existence_select_for_20_new_rules():
    """20 条新规则原子 Upsert 零存在性 SELECT 查询（消除 N+1 SELECT）。"""
    async with _isolated_mysql_db() as iso:
        sql_log: list[str] = []

        @event.listens_for(iso.engine.sync_engine, "before_cursor_execute")
        def _record(_conn, _cursor, stmt, _params, _ctx, _many):
            sql_log.append(stmt.lower())

        async with iso.factory() as s:
            for i in range(20):
                await analysis_service.upsert_analysis_result(
                    s,
                    file_id="f_batch",
                    rule_id=f"r_{i}",
                    rule_version=1,
                    result_value=f"ok_{i}",
                    input_values={},
                    reason="r",
                    source_refs=None,
                    token_usage=None,
                    run_version=1,
                )
                await s.commit()

        selects = [q for q in sql_log if q.strip().startswith("select") and "analysis_result" in q]
        assert selects == []


@pytest.mark.asyncio
async def test_mysql_single_field_oversized_reason_and_failure_isolation(monkeypatch):
    """超长 120KB 中文 reason 安全截断落库；单字段注入 DB 异常不连坐其余字段。"""
    async with _isolated_mysql_db() as iso:
        async with iso.factory() as s:
            s.add(
                File(
                    file_id="f_iso",
                    type_id="default",
                    file_name="iso.pdf",
                    progress="extracting",
                    run_version=1,
                )
            )
            await s.commit()

        real_upsert = extraction_service.upsert_extraction_result

        async def flaky_upsert(session, **kwargs):
            if kwargs["field_id"] == "f_boom":
                raise RuntimeError("injected db boom")
            return await real_upsert(session, **kwargs)

        monkeypatch.setattr(extraction_service, "upsert_extraction_result", flaky_upsert)

        long_reason = "理由说明" * 15000  # > 180 KB UTF-8
        comps = [
            extraction_service.FieldComputation(
                index=1,
                field=SimpleNamespace(field_id="f_ok1", field_name="F1", version=1, is_advanced=0),
                success=True,
                value="v1",
                reason="short",
                source_refs=None,
                model_pages=[1],
            ),
            extraction_service.FieldComputation(
                index=2,
                field=SimpleNamespace(field_id="f_long", field_name="F2", version=1, is_advanced=0),
                success=True,
                value="v2",
                reason=long_reason,
                source_refs=None,
                model_pages=[1],
            ),
            extraction_service.FieldComputation(
                index=3,
                field=SimpleNamespace(field_id="f_boom", field_name="F3", version=1, is_advanced=0),
                success=True,
                value="v3",
                reason="ok",
                source_refs=None,
                model_pages=[1],
            ),
        ]

        field_values: dict[str, str] = {}
        field_pages: dict[str, list[int] | None] = {}
        field_from: dict[str, str] = {}
        results = []
        async with iso.factory() as s:
            for comp in comps:
                results.append(
                    await extraction_service._persist_field_computation(
                        "f_iso",
                        s,
                        comp,
                        None,
                        3,
                        field_values,
                        field_pages,
                        field_from,
                        run_version=1,
                    )
                )

            rows = (
                await s.execute(
                    select(ExtractionResult).where(ExtractionResult.file_id == "f_iso")
                )
            ).scalars().all()

        by_id = {r.field_id: r for r in rows}
        assert set(by_id) == {"f_ok1", "f_long"}
        assert by_id["f_ok1"].extracted_value == "v1"
        assert len(by_id["f_long"].reason.encode("utf-8")) <= MAX_TEXT_BYTES
        assert by_id["f_long"].reason.endswith("...(已截断)")
        assert [r["success"] for r in results] == [True, True, False]
        assert "injected db boom" in results[2]["reason"]
        # 落库失败的普通字段不应留在内存映射供进阶字段误用
        assert field_values["f_boom"] == ""


# ── 3. _persist_file_computation_safely 禁止二次覆写 ───────────


@pytest.mark.asyncio
async def test_persist_file_computation_safely_no_second_overwrite_and_propagates_stale(
    monkeypatch,
):
    """落库异常不得触发二次空值覆写；StaleRunError 仍原样上抛。"""
    calls = 0

    async def fail_persist(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("duplicate key race")

    monkeypatch.setattr(analysis_service, "_persist_file_computation", fail_persist)
    session = SimpleNamespace(is_active=True, rollback=lambda: asyncio.sleep(0))
    settled = await analysis_service._persist_file_computation_safely(
        "f1", _rule_comp("r1", result="ok"), session, run_version=2
    )
    assert calls == 1
    assert settled.success is False
    assert settled.result == ""
    assert "duplicate key race" in settled.reason

    async def stale_persist(*args, **kwargs):
        raise StaleRunError("f1", 2, 3)

    monkeypatch.setattr(analysis_service, "_persist_file_computation", stale_persist)
    with pytest.raises(StaleRunError):
        await analysis_service._persist_file_computation_safely(
            "f1", _rule_comp("r1"), session, run_version=2
        )


# ── 4. as_completed 流式推进与汇总重排 ─────────────────────────


@pytest.mark.asyncio
async def test_run_analysis_streams_as_completed_and_sorts_summary(monkeypatch):
    """规则 B(300ms) 在前、规则 A(40ms) 在后：A 先落库并推 rule_done，summary/stage_done 重排回 [B, A]。"""
    clear_limiters()
    cfg = SimpleNamespace(
        analysis=SimpleNamespace(calc_precision=2),
        concurrency=SimpleNamespace(task_file_analysis=4, global_analysis=4),
    )
    monkeypatch.setattr(analysis_service, "get_config", lambda: cfg)

    rules = [_rule_snapshot("B"), _rule_snapshot("A")]
    events: list[tuple[str, float]] = []
    callbacks: list[tuple[str, dict]] = []
    t0 = time.monotonic()

    async def fake_load(file_id, session, **_kwargs):
        return rules, {}, {}, {}

    async def fake_compute(rule, *args, **kwargs):
        delay = 0.25 if rule.rule_id == "B" else 0.03
        await asyncio.sleep(delay)
        return _rule_comp(rule.rule_id, result=rule.rule_id)

    async def fake_persist(file_id, item, session, **_kwargs):
        events.append((f"persist:{item.rule_id}", time.monotonic() - t0))

    async def fake_cb(_url, _file_id, _status, *, event=None, data=None):
        if event == "rule_done":
            events.append((f"cb:{data['rule_id']}", time.monotonic() - t0))
        callbacks.append((event, data))

    monkeypatch.setattr(analysis_service, "_load_file_analysis_context", fake_load)
    monkeypatch.setattr(analysis_service, "_compute_file_rule", fake_compute)
    monkeypatch.setattr(analysis_service, "_persist_file_computation", fake_persist)
    monkeypatch.setattr(analysis_service, "notify_callback", fake_cb)

    summary = await analysis_service.run_analysis(
        "f_stream",
        SimpleNamespace(in_transaction=lambda: False),
        "http://cb.invalid",
        mark_complete=False,
    )

    order = [label for label, _ in events]
    assert order == ["persist:A", "cb:A", "persist:B", "cb:B"]
    ts = dict(events)
    assert ts["cb:A"] < ts["persist:B"] - 0.1
    assert [r["rule_id"] for r in summary["results"]] == ["B", "A"]
    assert [r["index"] for r in summary["results"]] == [1, 2]
    stage_done = next(data for ev, data in callbacks if ev == "stage_done")
    assert [r["rule_id"] for r in stage_done["results"]] == ["B", "A"]


@pytest.mark.asyncio
async def test_iter_file_rules_cancels_pending_tasks_on_early_close(monkeypatch):
    """流提前关闭时取消并回收全部未完成规则任务，不遗留后台孤儿 task。"""
    clear_limiters()
    cfg = SimpleNamespace(
        analysis=SimpleNamespace(calc_precision=2),
        concurrency=SimpleNamespace(task_file_analysis=4, global_analysis=4),
    )
    monkeypatch.setattr(analysis_service, "get_config", lambda: cfg)

    cancelled = asyncio.Event()

    async def fake_compute(rule, *args, **kwargs):
        if rule.rule_id == "fast":
            return _rule_comp("fast")
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(analysis_service, "_compute_file_rule", fake_compute)

    async with aclosing(
        analysis_service._iter_file_rules(
            "f_cancel", [_rule_snapshot("slow"), _rule_snapshot("fast")], {}, {}, 2
        )
    ) as stream:
        first_index, first_comp = await stream.__anext__()
        assert (first_index, first_comp.rule_id) == (2, "fast")

    assert cancelled.is_set()
