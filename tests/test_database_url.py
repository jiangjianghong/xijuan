"""Bug 01 测试：数据库 URL 编码、超时配置、会话取消回滚与流式连接解耦。"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import create_async_engine

from model import database
from model.tables import ExtractionResult, File, FileContent, InvocationLog
from service import analysis_service, extraction_service
from service.init_service import ensure_database_exists
from utils.config import MySQLConfig, get_config


class _RecordingSession:
    """记录 commit / rollback / close 调用的会话桩。"""

    def __init__(self):
        self.events: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.events.append("close")
        return False

    async def commit(self):
        self.events.append("commit")

    async def rollback(self):
        self.events.append("rollback")


def test_build_mysql_url_escapes_special_password(monkeypatch):
    """密码包含 @:/#?% 等特殊字符时，URL.create 必须无损保留全部连接字段。"""
    special_pw = "p@ss:wo/rd#1?a=b%20!"
    cfg = SimpleNamespace(
        mysql=MySQLConfig(
            host="db.internal",
            port=3307,
            database="my_db",
            username="app:user",
            password=special_pw,
        )
    )
    monkeypatch.setattr(database, "get_config", lambda: cfg)

    url = database._build_database_url()
    assert url.drivername == "mysql+aiomysql"
    assert url.username == "app:user"
    assert url.password == special_pw
    assert url.host == "db.internal"
    assert url.port == 3307
    assert url.database == "my_db"
    assert dict(url.query) == {"charset": "utf8mb4"}

    # 建库用 URL 不带库名，且同样无损转义密码
    server_url = database.build_mysql_url(include_database=False)
    assert server_url.database is None
    assert server_url.password == special_pw
    assert dict(server_url.query) == {"charset": "utf8mb4"}

    # connect_args 严格只包含 aiomysql 0.3.2 支持的参数
    connect_args = database._build_connect_args()
    assert set(connect_args.keys()) == {"connect_timeout", "init_command"}
    assert "read_timeout" not in connect_args
    assert "write_timeout" not in connect_args
    init_cmd = str(connect_args["init_command"])
    for key in (
        "max_execution_time=30000",
        "lock_wait_timeout=15",
        "innodb_lock_wait_timeout=10",
        "net_read_timeout=30",
        "net_write_timeout=30",
    ):
        assert key in init_cmd


def test_module_has_no_broken_engine_property():
    """模块顶层不再暴露错误的 @property engine。"""
    assert not hasattr(database, "engine")
    assert callable(database.get_engine)


async def test_get_db_rollbacks_and_closes_on_cancelled_error(monkeypatch):
    """CancelledError（BaseException 子类）触发时必须调用 rollback 与 close，且不 commit。"""
    session = _RecordingSession()
    monkeypatch.setattr(database, "get_session_factory", lambda: lambda: session)

    gen = database.get_db()
    yielded = await gen.__anext__()
    assert yielded is session

    with pytest.raises(asyncio.CancelledError):
        await gen.athrow(asyncio.CancelledError())

    assert "commit" not in session.events
    assert session.events == ["rollback", "close"]


async def test_get_readonly_db_never_commits(monkeypatch):
    """get_readonly_db 正常退出时仅 rollback + close，不发多余 commit。"""
    session = _RecordingSession()
    monkeypatch.setattr(database, "get_session_factory", lambda: lambda: session)

    async for yielded in database.get_readonly_db():
        assert yielded is session

    assert "commit" not in session.events
    assert session.events == ["rollback", "close"]


async def test_execute_with_timeout_invalidates_connection():
    """客户端超时兜底：超时时必须调用 conn.invalidate() 并抛出 TimeoutError。"""

    class _FakeConn:
        def __init__(self):
            self.invalidated = False

        async def invalidate(self):
            self.invalidated = True

    conn = _FakeConn()
    with pytest.raises(asyncio.TimeoutError):
        await database.execute_with_timeout(conn, asyncio.sleep(5), timeout=0.05)
    assert conn.invalidated is True


async def test_mysql_session_timeouts_and_ensure_database_exists():
    """真实本地 MySQL 上验证 init_command 会话超时变量生效及建库检查正常。"""
    await ensure_database_exists()

    engine = database.get_engine()
    cfg = get_config().mysql
    async with engine.connect() as conn:
        for var, expected in (
            ("max_execution_time", cfg.max_execution_time_ms),
            ("lock_wait_timeout", cfg.lock_wait_timeout),
            ("innodb_lock_wait_timeout", cfg.innodb_lock_wait_timeout),
            ("net_read_timeout", cfg.net_read_timeout),
            ("net_write_timeout", cfg.net_write_timeout),
        ):
            val = (await conn.execute(text(f"SELECT @@SESSION.{var}"))).scalar()
            assert int(val) == expected, f"{var} 期望 {expected}，实际 {val}"


async def test_mysql_connect_timeout_fails_fast_on_unreachable_port():
    """不可达端口应在 connect_timeout 附近快速失败，不会挂起。"""
    cfg = get_config().mysql
    bad_url = database.build_mysql_url(include_database=False).set(port=19999)
    temp_engine = create_async_engine(
        bad_url,
        echo=False,
        connect_args={"connect_timeout": 1},
    )
    start = time.monotonic()
    try:
        with pytest.raises(Exception):
            async with temp_engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
    finally:
        await temp_engine.dispose()
    elapsed = time.monotonic() - start
    assert elapsed < 5.0, f"建连超时耗时过长: {elapsed:.2f}s"


async def test_mysql_wait_for_timeout_discards_connection():
    """慢查询 SELECT SLEEP 命中 execute_with_timeout 后连接被丢弃而非归还池。"""
    engine = database.get_engine()
    async with engine.connect() as conn:
        with pytest.raises(asyncio.TimeoutError):
            await database.execute_with_timeout(
                conn,
                conn.execute(text("SELECT SLEEP(3)")),
                timeout=0.2,
            )
        assert conn.invalidated is True
    assert engine.pool.checkedout() == 0


async def test_stream_debug_endpoints_hold_zero_connections_during_llm_wait(
    client, monkeypatch
):
    """20 个慢 /extraction/test/stream 与 /analysis/test/stream 并发等待 LLM 时 checkedout == 0。"""
    file_id = f"test_bug01_{uuid.uuid4().hex[:12]}"
    factory = database.get_session_factory()
    async with factory() as session:
        session.add(
            File(
                file_id=file_id,
                type_id="default",
                file_name="bug01.pdf",
                file_size=10,
                progress="complete",
            )
        )
        session.add(
            FileContent(
                file_id=file_id,
                file_content="测试合同金额为 100 万元。",
                page_mapping=[],
            )
        )
        session.add(
            ExtractionResult(
                file_id=file_id,
                field_id="amount",
                extracted_value="100",
                reason="test",
            )
        )
        await session.commit()

    waiting_count = 0
    all_waiting = asyncio.Event()
    release_llm = asyncio.Event()
    observed_checkedout: list[int] = []
    engine = database.get_engine()

    async def _slow_llm_stream(*args, **kwargs):
        nonlocal waiting_count
        waiting_count += 1
        if waiting_count == 20:
            all_waiting.set()
        await release_llm.wait()
        yield {"type": "content", "content": '{"value": "100", "reason": "ok", "result": "true"}'}

    monkeypatch.setattr(extraction_service, "chat_completion_stream_events", _slow_llm_stream)
    monkeypatch.setattr(analysis_service, "chat_completion_stream_events", _slow_llm_stream)

    async def _call_extraction():
        async with client.stream(
            "POST",
            "/extraction/test/stream",
            json={
                "file_id": file_id,
                "config": {
                    "field_id": "tmp_amount",
                    "field_name": "金额",
                    "source_type": "text",
                    "search_type": "context",
                    "search_config": {"keywords": ["金额"], "window_size": 20},
                    "text_extract_prompt": "<search_result>金额</search_result>",
                },
            },
        ) as resp:
            assert resp.status_code == 200
            return await resp.aread()

    async def _call_analysis():
        async with client.stream(
            "POST",
            "/analysis/test/stream",
            json={
                "file_id": file_id,
                "config": {
                    "rule_type": "judge",
                    "expression": "金额是否为 <field_result>amount</field_result>",
                    "depend_fields": ["amount"],
                },
            },
        ) as resp:
            assert resp.status_code == 200
            return await resp.aread()

    try:
        tasks = [
            asyncio.create_task(_call_extraction() if i < 10 else _call_analysis())
            for i in range(20)
        ]
        await asyncio.wait_for(all_waiting.wait(), timeout=10.0)
        observed_checkedout.append(engine.pool.checkedout())
        release_llm.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
        assert observed_checkedout == [0], f"LLM 等待期间仍占用连接: {observed_checkedout}"
        for body in results:
            assert b"event: done" in body
        assert engine.pool.checkedout() == 0
    finally:
        release_llm.set()
        async with factory() as session:
            await session.execute(delete(ExtractionResult).where(ExtractionResult.file_id == file_id))
            await session.execute(delete(FileContent).where(FileContent.file_id == file_id))
            await session.execute(delete(File).where(File.file_id == file_id))
            await session.commit()


async def test_file_parse_stream_uses_at_most_one_connection_per_request(
    client, monkeypatch, tmp_path
):
    """4 并发 /file/parse?mode=stream 时，路由层已释放连接，整体最多 1 连接/请求。"""
    import importlib
    from contextlib import asynccontextmanager
    from utils import vl_client

    file_router = importlib.import_module("blue_print.file_router")
    engine = database.get_engine()
    started = 0
    all_started = asyncio.Event()
    release = asyncio.Event()
    observed_checkedout: list[int] = []
    created_file_ids: list[str] = []

    @asynccontextmanager
    async def _slot(file_id, file_name=""):
        created_file_ids.append(file_id)
        yield

    @asynccontextmanager
    async def _track(log_id, file_id, session, **kwargs):
        yield

    async def _noop(*args, **kwargs):
        return None

    async def _fake_pipeline_stream(file_id, file_name, file_bytes, session, **kwargs):
        nonlocal started
        started += 1
        if started == 4:
            all_started.set()
        await release.wait()
        yield f"event: complete\ndata: {{\"file_id\": \"{file_id}\"}}\n\n"

    monkeypatch.setattr(file_router, "pipeline_slot", _slot)
    monkeypatch.setattr(file_router, "track_file_call", _track)
    monkeypatch.setattr(file_router, "trigger_retention_check", lambda: None)
    monkeypatch.setattr(file_router, "run_pipeline_stream", _fake_pipeline_stream)
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)

    async def _upload(idx: int):
        async with client.stream(
            "POST",
            "/file/parse",
            params={"mode": "stream"},
            files={"file": (f"bug01_{idx}.pdf", b"%PDF-1.4", "application/pdf")},
        ) as resp:
            assert resp.status_code == 200
            return await resp.aread()

    try:
        tasks = [asyncio.create_task(_upload(i)) for i in range(4)]
        await asyncio.wait_for(all_started.wait(), timeout=10.0)
        # fake_pipeline_stream 未执行任何 SQL，且路由签名已无 Depends(get_db)，此处应为 0
        observed_checkedout.append(engine.pool.checkedout())
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
        assert observed_checkedout == [0], f"流式上传等待期间仍占用连接: {observed_checkedout}"
        for body in results:
            assert b"event: complete" in body
    finally:
        release.set()
        if created_file_ids:
            factory = database.get_session_factory()
            async with factory() as session:
                await session.execute(delete(InvocationLog).where(InvocationLog.file_id.in_(created_file_ids)))
                await session.execute(delete(File).where(File.file_id.in_(created_file_ids)))
                await session.commit()
