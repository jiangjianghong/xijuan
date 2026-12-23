"""Bug 24 回归测试：MinerU 结果流式落盘防 OOM、高压缩比 ZIP 仅告警不拒收与消除二次 JSON 解析。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from loguru import logger
from pydantic import ValidationError

from service import mineru_client, parse_service, pipeline_service
from utils import vl_client
from utils.concurrency import clear_limiters
from utils.config import AppConfig, MineruConfig


class _FakeStreamResponse:
    """模拟 httpx 流式响应对象（支持 aiter_bytes / status_code / headers / aread）。"""

    def __init__(
        self,
        body: bytes,
        *,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunk_size: int = 32 * 1024,
        fail_after_bytes: int | None = None,
    ) -> None:
        self._body = body
        self.status_code = status_code
        self.headers = headers or {}
        self._chunk_size = chunk_size
        self._fail_after_bytes = fail_after_bytes
        self.text = body[:500].decode("utf-8", errors="replace") if body else ""

    def raise_for_status(self) -> None:
        if not (200 <= self.status_code < 300):
            req = httpx.Request("GET", "http://mineru.example")
            resp = httpx.Response(self.status_code, request=req, text=self.text)
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=req, response=resp
            )

    async def aread(self) -> bytes:
        return self._body

    async def aiter_bytes(self, chunk_size: int | None = None):
        step = min(chunk_size or self._chunk_size, self._chunk_size)
        sent = 0
        for start in range(0, len(self._body), step):
            if self._fail_after_bytes is not None and sent >= self._fail_after_bytes:
                raise httpx.ReadTimeout("simulated stream read timeout")
            chunk = self._body[start : start + step]
            sent += len(chunk)
            yield chunk


def _make_stream_client(handler):
    class StreamClient:
        def __init__(self, timeout=None):
            self.timeout = timeout
            self.stream_calls: list[tuple[str, str]] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        @asynccontextmanager
        async def stream(self, method: str, url: str, **kwargs):
            self.stream_calls.append((method, url))
            resp = await handler(method, url, **kwargs)
            yield resp

        async def post(self, *args, **kwargs):
            raise AssertionError("存在 stream() 时应优先使用流式下载")

        async def get(self, *args, **kwargs):
            raise AssertionError("存在 stream() 时应优先使用流式下载")

    return StreamClient


def _build_large_json_bytes(target_bytes: int) -> tuple[bytes, str]:
    """构造超过 target_bytes 的合法 MinerU JSON 响应体。"""
    sample_paragraph = "第一段用于验证页码映射构建逻辑且无需二次反序列化的测试正文内容。"
    text_block = "这是用于流式落盘测试的中文正文片段。" * 32
    repeat_count = max(1, (target_bytes // len(text_block.encode("utf-8"))) + 2)
    payload = {
        "results": {
            "big_doc": {
                "md_content": f"# 大文档标题\n\n{sample_paragraph}",
                "middle_json": {
                    "pdf_info": [
                        {
                            "page_idx": 0,
                            "page_size": [600, 800],
                            "para_blocks": [
                                {
                                    "type": "text",
                                    "bbox": [10, 20, 300, 40],
                                    "lines": [
                                        {
                                            "spans": [
                                                {"content": sample_paragraph},
                                            ]
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                    "padding": [text_block for _ in range(repeat_count)],
                },
            }
        }
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(raw) >= target_bytes
    return raw, sample_paragraph


def _build_high_ratio_zip_bytes(uncompressed_bytes: int) -> tuple[bytes, str]:
    """构造高压缩比且含跨 chunk 多字节 UTF-8 字符的 ZIP 响应体。"""
    # 大量重复文本：deflate 后体积很小，解压后 > uncompressed_bytes
    unit_md = "# 压缩测试标题\n\n中文字段测试内容0123456789\n"
    repeat_md = max(1, uncompressed_bytes // len(unit_md.encode("utf-8")) + 1)
    md_text = unit_md * repeat_md
    middle_obj = {
        "pdf_info": [
            {
                "page_idx": 0,
                "page_size": [595, 842],
                "para_blocks": [
                    {
                        "type": "text",
                        "bbox": [0, 0, 100, 20],
                        "lines": [{"spans": [{"content": "压缩测试标题"}]}],
                    }
                ],
            }
        ],
        "pad": "A" * (uncompressed_bytes // 2),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("doc/auto/doc.md", md_text)
        zf.writestr("doc/auto/doc_middle.json", json.dumps(middle_obj, ensure_ascii=False))
    zip_bytes = buf.getvalue()
    assert len(md_text.encode("utf-8")) / max(len(zip_bytes), 1) > 50.0
    return zip_bytes, md_text


def test_mineru_config_spool_defaults_and_constraints():
    cfg = MineruConfig()
    assert cfg.result_spool_threshold_bytes == 32 * 1024 * 1024
    assert cfg.zip_warn_ratio == 50.0

    # 不得放宽 Pydantic 下限
    with pytest.raises(ValidationError):
        MineruConfig(result_spool_threshold_bytes=64 * 1024)
    with pytest.raises(ValidationError):
        MineruConfig(zip_warn_ratio=1.5)


@pytest.mark.asyncio
async def test_large_json_spools_to_disk_and_leaves_no_temp_files(tmp_path, monkeypatch):
    """64 KiB 阈值下下载 2 MiB JSON：正常解析、spool._rolled==True、结束后无临时文件残留。"""
    raw_json, _ = _build_large_json_bytes(2 * 1024 * 1024)
    spool_threshold = 64 * 1024
    # 预先触发一次配置加载，避免 tiktoken 缓存目录干扰 tmp_path 检查
    mineru_client.get_config()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    created_spools: list[tempfile.SpooledTemporaryFile] = []

    orig_drain = mineru_client._drain_response_to_spool

    async def spy_drain(resp, threshold):
        result = await orig_drain(resp, threshold)
        created_spools.append(result[0])
        return result

    monkeypatch.setattr(mineru_client, "_drain_response_to_spool", spy_drain)

    async def handler(method, url, **kwargs):
        return _FakeStreamResponse(
            raw_json,
            headers={"content-type": "application/json"},
            chunk_size=32 * 1024,
        )

    client_cls = _make_stream_client(handler)
    monkeypatch.setattr(mineru_client.httpx, "AsyncClient", client_cls)

    res = await mineru_client.parse_pdf(
        "big.pdf",
        b"%PDF",
        file_id="fid-big-json",
        base_url="http://mineru.example",
        timeout=10,
        request_mode="sync",
        result_spool_threshold_bytes=spool_threshold,
        return_parsed_middle=True,
    )

    assert res["md_content"].startswith("# 大文档标题\n\n")
    assert isinstance(res["middle_json_obj"], dict)
    assert isinstance(res["middle_json"], str) and len(res["middle_json"].encode("utf-8")) > 1024 * 1024
    assert len(created_spools) == 1
    assert created_spools[0]._rolled is True
    assert created_spools[0].closed is True
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_high_ratio_zip_warns_without_rejecting_and_cleans_temp(tmp_path, monkeypatch):
    """高膨胀比 ZIP：正常解析不拒收、记录 WARNING、流式 UTF-8 无乱码、结束后无临时文件残留。"""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    zip_bytes, expected_md = _build_high_ratio_zip_bytes(2 * 1024 * 1024)
    # 故意把阈值设得小于 zip_bytes 以同时验证 ZIP 也确实溢出磁盘
    spool_threshold = max(1024, len(zip_bytes) // 2)
    created_spools: list[tempfile.SpooledTemporaryFile] = []

    orig_drain = mineru_client._drain_response_to_spool

    async def spy_drain(resp, threshold):
        result = await orig_drain(resp, threshold)
        created_spools.append(result[0])
        return result

    monkeypatch.setattr(mineru_client, "_drain_response_to_spool", spy_drain)

    warn_messages: list[str] = []
    sink_id = logger.add(
        lambda msg: warn_messages.append(str(msg)),
        level="WARNING",
    )
    try:
        async def handler(method, url, **kwargs):
            return _FakeStreamResponse(
                zip_bytes,
                headers={"content-type": "application/zip"},
                chunk_size=4 * 1024,
            )

        client_cls = _make_stream_client(handler)
        client = client_cls()
        res = await mineru_client._fetch_async_result(
            client,
            base_url="http://mineru.example",
            task_id="t-zip-bomb-legit",
            result_timeout=10,
            result_spool_threshold_bytes=spool_threshold,
            zip_warn_ratio=50.0,
            return_parsed_middle=True,
        )
    finally:
        logger.remove(sink_id)

    assert res["md_content"] == expected_md
    assert "中文字段测试内容" in res["md_content"]
    assert "\ufffd" not in res["md_content"]
    assert isinstance(res["middle_json_obj"], dict)
    assert any("膨胀比" in m for m in warn_messages)
    assert len(created_spools) == 1
    assert created_spools[0]._rolled is True
    assert created_spools[0].closed is True
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_stream_error_and_retry_do_not_leak_spool_files(tmp_path, monkeypatch):
    """流式读取中途超时重试时，失败尝试的 spool 文件必须立即关闭不泄漏。"""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(mineru_client, "_RESULT_RETRY_DELAYS", (0.001,))
    raw_json, _ = _build_large_json_bytes(200 * 1024)
    created_spools: list[tempfile.SpooledTemporaryFile] = []

    orig_drain = mineru_client._drain_response_to_spool

    async def spy_drain(resp, threshold):
        result = await orig_drain(resp, threshold)
        created_spools.append(result[0])
        return result

    # 跟踪 spool 构造以便验证失败那次也被 close
    real_spooled = tempfile.SpooledTemporaryFile
    all_spools: list[tempfile.SpooledTemporaryFile] = []

    def tracking_spooled(*args, **kwargs):
        obj = real_spooled(*args, **kwargs)
        all_spools.append(obj)
        return obj

    monkeypatch.setattr(mineru_client, "_drain_response_to_spool", spy_drain)
    monkeypatch.setattr(mineru_client.tempfile, "SpooledTemporaryFile", tracking_spooled)

    attempt = 0

    async def handler(method, url, **kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return _FakeStreamResponse(
                raw_json,
                headers={"content-type": "application/json"},
                chunk_size=32 * 1024,
                fail_after_bytes=96 * 1024,
            )
        return _FakeStreamResponse(
            raw_json,
            headers={"content-type": "application/json"},
            chunk_size=32 * 1024,
        )

    client_cls = _make_stream_client(handler)
    res = await mineru_client._fetch_async_result(
        client_cls(),
        base_url="http://mineru.example",
        task_id="t-retry-spool",
        result_timeout=10,
        result_spool_threshold_bytes=64 * 1024,
    )
    assert attempt == 2
    assert res["md_content"].startswith("# 大文档标题\n\n")
    assert len(all_spools) == 2
    assert all(sp.closed for sp in all_spools)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_parse_30mb_json_does_not_block_event_loop():
    """在工作线程解析 30 MB middle_json 期间，并发 10ms 定时器探针延迟必须 <50ms。"""
    target_bytes = 30 * 1024 * 1024
    raw_json, _ = _build_large_json_bytes(target_bytes)
    spool = tempfile.SpooledTemporaryFile(max_size=64 * 1024)
    spool.write(raw_json)
    spool.seek(0)
    assert spool._rolled is True
    # 尽早释放测试侧引用，仅由 spool 持有
    del raw_json

    max_delay_ms = 0.0
    stop_flag = asyncio.Event()

    async def probe_loop():
        nonlocal max_delay_ms
        while not stop_flag.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.01)
            delay_ms = (time.perf_counter() - t0 - 0.01) * 1000.0
            if delay_ms > max_delay_ms:
                max_delay_ms = delay_ms

    probe_task = asyncio.create_task(probe_loop())
    try:
        res = await mineru_client._parse_spool_in_thread(
            spool,
            "application/json",
            50.0,
            downloaded_bytes=target_bytes,
            return_parsed_middle=True,
        )
    finally:
        stop_flag.set()
        await probe_task

    assert res["md_content"].startswith("# 大文档标题\n\n")
    assert isinstance(res["middle_json_obj"], dict)
    assert spool.closed is True
    assert max_delay_ms < 50.0, f"事件循环最大抖动 {max_delay_ms:.1f}ms 超过 50ms 红线"


@pytest.mark.asyncio
async def test_no_duplicate_middle_json_loads_from_mineru_to_page_mapping(monkeypatch):
    """JSON 响应从 MinerU 解析到 build_page_mapping 全链路不得出现二次 json.loads(middle_json)。"""
    clear_limiters()
    try:
        raw_json, _ = _build_large_json_bytes(128 * 1024)
        cfg = AppConfig(mineru={"request_mode": "sync", "queue_width": 2})
        monkeypatch.setattr(parse_service, "get_config", lambda: cfg)
        monkeypatch.setattr(mineru_client, "get_config", lambda: cfg)
        monkeypatch.setattr(
            parse_service,
            "get_file_type_runtime_config",
            AsyncMock(
                return_value=SimpleNamespace(
                    type_id="default", max_parse_pages=None, default_parser="mineru"
                )
            ),
        )

        class _SimpleResult:
            def first(self):
                return ("mineru",)

        class _SimpleSession:
            async def execute(self, stmt, *args, **kwargs):
                return _SimpleResult()

            async def rollback(self):
                return None

            async def commit(self):
                return None

        async def handler(method, url, **kwargs):
            return _FakeStreamResponse(
                raw_json,
                headers={"content-type": "application/json"},
                chunk_size=32 * 1024,
            )

        monkeypatch.setattr(mineru_client.httpx, "AsyncClient", _make_stream_client(handler))

        loads_calls: list[int] = []
        orig_loads = json.loads

        def spy_loads(s, *args, **kwargs):
            loads_calls.append(len(s) if isinstance(s, (str, bytes, bytearray)) else -1)
            return orig_loads(s, *args, **kwargs)

        monkeypatch.setattr(json, "loads", spy_loads)

        content, middle_json_str, middle_json_obj = await parse_service.parse_file(
            "demo.pdf",
            b"%PDF",
            "fid-no-dup-loads",
            _SimpleSession(),
            return_parsed_middle=True,
        )
        assert isinstance(middle_json_obj, dict)
        assert isinstance(middle_json_str, str) and middle_json_str
        # CPython 的 json.load 内部仅调用 1 次 json.loads（反序列化响应体本身）
        assert len(loads_calls) == 1
        loads_after_parse = len(loads_calls)

        mapping = await asyncio.to_thread(
            pipeline_service._build_page_mapping_with_metrics,
            "fid-no-dup-loads",
            content,
            middle_json_obj,
        )
        assert len(mapping) >= 1
        assert len(loads_calls) == loads_after_parse, (
            f"build_page_mapping 不得再触发 json.loads，实际新增: {loads_calls[loads_after_parse:]}"
        )
    finally:
        clear_limiters()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_mode", [False, True])
async def test_retry_parsing_does_not_reselect_file_content_after_save(
    tmp_path, monkeypatch, stream_mode
):
    """retry/parsing 在 save_file_content 后不得再发冗余 SELECT file_content。"""
    pdf_file = tmp_path / "fid_no_res.pdf"
    pdf_file.write_bytes(b"%PDF-no-reselect")
    monkeypatch.setattr(vl_client, "_get_pdf_storage_dir", lambda: tmp_path)

    async def _fake_parse_file(
        file_path, source, file_id, session, parser=None, return_parsed_middle=False, **kwargs
    ):
        md = "# 解析结果"
        mj_obj = {"pdf_info": []}
        mj_str = '{"pdf_info": []}'
        if return_parsed_middle:
            return md, mj_str, mj_obj
        return md, mj_str

    seen_table_contents: list[str] = []

    async def _fake_parse_tables(content, file_id, page_mapping=None):
        seen_table_contents.append(content)
        return []

    class _FakeMilvus:
        def connect(self):
            pass

        def delete_by_file_id(self, fid):
            pass

    monkeypatch.setattr(pipeline_service, "parse_file", _fake_parse_file)
    monkeypatch.setattr(pipeline_service, "save_file_content", AsyncMock())
    monkeypatch.setattr(pipeline_service, "parse_tables", _fake_parse_tables)
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(pipeline_service, "embed_chunks", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(pipeline_service, "submit_to_milvus", AsyncMock())
    monkeypatch.setattr(pipeline_service, "run_extraction", AsyncMock(return_value={"total": 0}))
    monkeypatch.setattr(pipeline_service, "run_analysis", AsyncMock(return_value={"total": 0}))

    async def _fake_extraction_stream(*args, **kwargs):
        if False:
            yield {}

    async def _fake_analysis_stream(*args, **kwargs):
        if False:
            yield {}

    monkeypatch.setattr(pipeline_service, "run_extraction_stream", _fake_extraction_stream)
    monkeypatch.setattr(pipeline_service, "run_analysis_stream", _fake_analysis_stream)
    monkeypatch.setattr(pipeline_service, "notify_callback", AsyncMock())
    monkeypatch.setattr(pipeline_service, "mark_file_failed_with_retry", AsyncMock(return_value=True))
    monkeypatch.setattr(pipeline_service, "MilvusClient", _FakeMilvus)
    monkeypatch.setattr(
        pipeline_service,
        "get_file_type_runtime_config",
        AsyncMock(return_value=SimpleNamespace(type_id="default", enable_embedding=False)),
    )

    class _Res:
        def __init__(self, scalar_val=None, all_items=None):
            self._scalar = scalar_val
            self._all = all_items or []
            self.rowcount = 1

        def scalar_one_or_none(self):
            return self._scalar

        def scalars(self):
            return self

        def all(self):
            return list(self._all)

    select_file_content_calls = 0

    class _SpySession:
        async def execute(self, stmt, *args, **kwargs):
            nonlocal select_file_content_calls
            sql = str(stmt).lower()
            if sql.lstrip().startswith("select") and "file_content" in sql:
                select_file_content_calls += 1
            if "from file_chunk" in sql:
                return _Res(
                    all_items=[
                        SimpleNamespace(
                            file_id="fid_no_res",
                            chunk_id="c1",
                            chunk_index=0,
                            total_chunks=1,
                            chunk_content="ok",
                        )
                    ]
                )
            return _Res(
                scalar_val=SimpleNamespace(
                    file_id="fid_no_res",
                    file_name="orig.pdf",
                    run_version=1,
                    config_snapshot={"fields": [], "rules": []},
                    mineru_task_id=None,
                    mineru_task_fingerprint=None,
                    file_content="# old",
                    page_mapping=[],
                )
            )

        async def commit(self):
            return None

        async def rollback(self):
            return None

    if stream_mode:
        async for _ in pipeline_service.run_from_stage_stream(
            "fid_no_res", "parsing", _SpySession(), run_version=1
        ):
            pass
    else:
        await pipeline_service.run_from_stage(
            "fid_no_res", "parsing", _SpySession(), run_version=1
        )

    assert select_file_content_calls == 0
    assert seen_table_contents == ["# 解析结果"]


@pytest.mark.asyncio
async def test_save_file_content_warns_large_middle_json_without_truncating_or_encoding(monkeypatch):
    """save_file_content 对超大 middle_json 打 max_allowed_packet 提示，不截断、不做全量 utf-8 编码。"""
    saved_args = {}

    async def spy_save_once(file_id, content, session, middle_json, page_mapping, *, run_version=None):
        saved_args["middle_json_len"] = len(middle_json or "")

    monkeypatch.setattr(parse_service, "_save_file_content_once", spy_save_once)

    warn_messages: list[str] = []
    sink_id = logger.add(
        lambda msg: warn_messages.append(str(msg)),
        level="WARNING",
    )
    large_middle = "a" * (parse_service._LARGE_MIDDLE_JSON_WARN_CHARS + 10)
    try:
        await parse_service.save_file_content(
            "fid-large-mj",
            "# title",
            SimpleNamespace(),
            middle_json=large_middle,
            page_mapping=[{"page": 1}],
        )
    finally:
        logger.remove(sink_id)

    assert saved_args["middle_json_len"] == len(large_middle)
    assert any("max_allowed_packet" in m for m in warn_messages)
