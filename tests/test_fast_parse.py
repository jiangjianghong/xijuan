"""轻量快速解析（PyMuPDF）引擎、优先级路由及文件上传/重试解析器集成测试。"""

from __future__ import annotations

import io
import os
import re
import shutil
import uuid

import fitz
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
from pydantic import ValidationError

from model.schemas import DocTypeCreate
from service import parse_service
from service.extraction_service import parse_sections
from service.fast_parse_service import parse_pdf_bytes_fast, parse_pdf_fast_for_pipeline
from service.settings_service import ConfigFieldError, SettingsService
from service.type_config_service import FileTypeRuntimeConfig, normalize_parser, resolve_effective_parser
from utils.config import get_config, get_config_path, replace_config
from utils.page_mapping import build_page_mapping, build_page_projection

_WIN_FONT = r"C:\Windows\Fonts\msyh.ttc"


def _build_pdf_bytes_from_html(
    html: str,
    *,
    header_text: str = "",
    footer_template: str = "",
    columns: int = 1,
    toc: list[list] | None = None,
) -> bytes:
    """用 PyMuPDF Story 在内存中生成测试 PDF（支持中文或回退内置字体）。"""
    has_cjk = os.path.exists(_WIN_FONT)
    if has_cjk:
        css = """
        @font-face { font-family: 'CJK'; src: url('msyh.ttc'); font-weight: normal; }
        @font-face { font-family: 'CJK'; src: url('simhei.ttf'); font-weight: bold; }
        body { font-family: 'CJK', sans-serif; font-size: 10pt; line-height: 1.5; }
        h1 { font-size: 16pt; font-weight: bold; margin: 10pt 0 5pt; }
        h2 { font-size: 13pt; font-weight: bold; margin: 8pt 0 4pt; }
        p { margin: 0 0 6pt 0; }
        table.grid { width: 100%; border-collapse: collapse; margin: 6pt 0; font-size: 9pt; }
        table.grid th, table.grid td { border: 0.75pt solid #333; padding: 4pt; }
        table.three-line { width: 100%; border-collapse: collapse; border-top: 1.4pt solid #000; border-bottom: 1.4pt solid #000; }
        table.three-line th { border-bottom: 0.8pt solid #000; padding: 4pt; text-align: left; }
        table.three-line td { padding: 4pt; border: none; }
        table.zebra { width: 100%; border-collapse: collapse; border: none; }
        table.zebra th { background: #dce6f1; padding: 4pt; text-align: left; }
        table.zebra td { padding: 4pt; }
        table.zebra tr:nth-child(even) td { background: #f5f7fa; }
        """
        archive = fitz.Archive(r"C:\Windows\Fonts")
        story = fitz.Story(html=html, user_css=css, archive=archive)
    else:
        story = fitz.Story(html=html)

    mediabox = fitz.paper_rect("a4")
    margin_x = 48
    if columns == 1:
        rects = [fitz.Rect(margin_x, 56, mediabox.width - margin_x, mediabox.height - 52)]
    else:
        col_w = (mediabox.width - 2 * margin_x - 16) / 2
        rects = [
            fitz.Rect(margin_x, 56, margin_x + col_w, mediabox.height - 52),
            fitz.Rect(margin_x + col_w + 16, 56, mediabox.width - margin_x, mediabox.height - 52),
        ]

    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    more = True
    while more:
        dev = writer.begin_page(mediabox)
        for rect in rects:
            more, _ = story.place(rect)
            story.draw(dev)
            if not more:
                break
        writer.end_page()
    writer.close()

    doc = fitz.open(stream=buf.getvalue(), filetype="pdf")
    total = len(doc)
    for idx, page in enumerate(doc):
        if header_text and has_cjk:
            page.insert_font(fontname="hdr", fontfile=_WIN_FONT)
            page.insert_text(fitz.Point(margin_x, 34), header_text, fontname="hdr", fontsize=8)
        if footer_template and has_cjk:
            page.insert_font(fontname="ftr", fontfile=_WIN_FONT)
            page.insert_text(
                fitz.Point(240, mediabox.height - 26),
                footer_template.format(page=idx + 1, total=total),
                fontname="ftr",
                fontsize=8,
            )
    if toc:
        doc.set_toc([[lvl, t, min(max(1, pg), total)] for lvl, t, pg in toc])
    out = doc.tobytes()
    doc.close()
    return out


def test_fast_parse_outline_tables_and_contract():
    """验证大纲层级、裸 HTML 合并单元格/三线/无框表、页眉去噪与下游契约兼容。"""
    html = """
    <html><body>
      <h1>第一章 采购总则</h1>
      <p>第一段正文说明本项目采购范围与交付周期要求。第二句话继续补充说明系统运行环境与验收指标要求。</p>
      <h2>1.1 综合报价（合并单元格表）</h2>
      <p>表 1-1 分项报价汇总表</p>
      <table class="grid">
        <tr><th rowspan="2">标段</th><th colspan="2">费用（万元）</th></tr>
        <tr><th>设备费</th><th>实施费</th></tr>
        <tr><td>核心标段</td><td>500.00</td><td>120.00</td></tr>
      </table>
      <div style="page-break-before: always;"></div>
      <h1>第二章 财务指标（三线表与无框表）</h1>
      <p>表 2-1 核心利润表</p>
      <table class="three-line">
        <tr><th>项目</th><th>2025年</th><th>2024年</th></tr>
        <tr><td>营业收入</td><td>1,280.50</td><td>1,010.20</td></tr>
        <tr><td>净利润</td><td>220.10</td><td>175.40</td></tr>
      </table>
      <p>表 2-2 业务结构斑马表</p>
      <table class="zebra">
        <tr><th>业务板块</th><th>收入占比</th><th>毛利率</th></tr>
        <tr><td>软件平台</td><td>62.5%</td><td>54.0%</td></tr>
        <tr><td>算力服务</td><td>37.5%</td><td>31.2%</td></tr>
      </table>
    </body></html>
    """
    pdf_bytes = _build_pdf_bytes_from_html(
        html,
        header_text="内部测试统一页眉文案",
        footer_template="第 {page} 页 共 {total} 页",
    )

    res = parse_pdf_bytes_fast(pdf_bytes)
    assert res["gate"]["decision"] == "fast_ok"
    assert res["stats"]["total_pages"] == 2
    assert res["stats"]["parsed_pages"] == 2
    assert res["stats"]["rebuilt_mapping_count"] > 0
    assert res["stats"]["page_projection_count"] > 0

    md = res["content"]
    assert "内部测试统一页眉文案" not in md
    assert "第 1 页 共 2 页" not in md

    # 校验下游 parse_sections
    secs = parse_sections(md)
    assert len(secs) >= 3
    titles = [s.title for s in secs]
    assert any("采购总则" in t for t in titles)
    assert any("综合报价" in t for t in titles)
    assert any("财务指标" in t for t in titles)

    # 校验无属性裸 <table> 契约及合并单元格
    bare_tbls = re.findall(r"<table>.*?</table>", md, re.DOTALL)
    assert len(bare_tbls) == 3
    assert 'rowspan="2"' in bare_tbls[0]
    assert 'colspan="2"' in bare_tbls[0]
    assert "1,280.50" in bare_tbls[1]
    assert "62.5%" in bare_tbls[2]
    assert all("<br" not in t.lower() and "<p>" not in t.lower() for t in bare_tbls)

    # 校验 table_name_utils 与 page_mapping 兼容性
    assert [t["table_name"] for t in res["tables"]] == [
        "表 1-1 分项报价汇总表",
        "表 2-1 核心利润表",
        "表 2-2 业务结构斑马表",
    ]
    assert build_page_mapping(md, res["middle_json"])
    assert build_page_projection(res["middle_json"])

    # 验证 max_parse_pages 截断
    res_p1 = parse_pdf_bytes_fast(pdf_bytes, max_parse_pages=1)
    assert res_p1["stats"]["parsed_pages"] == 1
    assert len(res_p1["pages"]) == 1
    assert len(res_p1["tables"]) == 1


def test_fast_parse_two_column_reading_order():
    """验证双栏排版读取顺序：左栏在前、右栏在后，不被横向混排。"""
    html = """
    <html><body>
      <h2>1 左栏第一部分</h2>
      <p>这是左栏第一部分的详细说明内容，用于验证双栏阅读顺序不会被横向截断拼接。左栏继续补充第二句文本。</p>
      <h2>2 左栏第二部分</h2>
      <p>这是左栏第二部分的连续正文段落，确保读完整个左栏再进入右栏顶部。</p>
      <h2>3 右栏第三部分</h2>
      <p>这是右栏第三部分的说明文字，必须在左栏内容全部出现之后才开始呈现。</p>
      <h2>4 右栏第四部分</h2>
      <p>这是右栏第四部分的结尾论述，用于检查右栏顺序正确。</p>
    </body></html>
    """
    pdf_bytes = _build_pdf_bytes_from_html(html, columns=2)
    res = parse_pdf_bytes_fast(pdf_bytes)
    md = res["content"]
    p1, p2, p3, p4 = (
        md.find("左栏第一部分"),
        md.find("左栏第二部分"),
        md.find("右栏第三部分"),
        md.find("右栏第四部分"),
    )
    assert 0 <= p1 < p2 < p3 < p4


def test_fast_parse_gate_mixed_image_and_scanned_fallback():
    """验证混合贴图表格陷阱触发 warn，空白/纯图片 PDF 触发 fallback_mineru。"""
    doc_empty = fitz.open()
    doc_empty.new_page()
    res_empty = parse_pdf_bytes_fast(doc_empty.tobytes())
    doc_empty.close()
    assert res_empty["gate"]["decision"] == "fallback_mineru"

    img = Image.new("RGB", (600, 220), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, 590, 210], outline="black", width=2)
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")

    base_pdf = _build_pdf_bytes_from_html(
        "<html><body><h1>第一章 指标说明</h1><p>本文件正文为系统导出的数字原生文本，所有文字均可正常复制阅读。</p>"
        "<p>表 1-1 核心指标采用截图形式嵌入文档页面当中，请前置门控识别提示。</p></body></html>"
    )
    doc_mix = fitz.open(stream=base_pdf, filetype="pdf")
    doc_mix[0].insert_image(fitz.Rect(60, 160, 520, 340), stream=img_buf.getvalue())
    mix_bytes = doc_mix.tobytes()
    doc_mix.close()

    res_mix = parse_pdf_bytes_fast(mix_bytes)
    assert res_mix["gate"]["decision"] == "warn_mixed_image_tables"
    assert res_mix["gate"]["suspect_image_table_pages"] == [1]


def test_parse_pdf_fast_for_pipeline_and_max_pages():
    """验证生产管线专用快速解析入口返回三元组，并遵守 max_parse_pages。"""
    html = """
    <html><body>
      <h1>第一章 第一页</h1>
      <p>第一页包含足够长度的中文说明文字，用于验证生产管线专用快速解析函数能够正确提取文本并生成页码映射。</p>
      <div style="page-break-before: always;"></div>
      <h1>第二章 第二页</h1>
      <p>第二页内容在限制 max_parse_pages=1 时应当被截断忽略，不应出现在返回的 Markdown 中。</p>
    </body></html>
    """
    pdf_bytes = _build_pdf_bytes_from_html(html)

    content, middle_json_str, gate = parse_pdf_fast_for_pipeline(pdf_bytes, max_parse_pages=1)
    assert isinstance(content, str)
    assert isinstance(middle_json_str, str)
    assert gate["decision"] == "fast_ok"
    assert "第一页" in content
    assert "第二页" not in content
    mapping = build_page_mapping(content, middle_json_str)
    assert mapping


def test_parser_normalization_and_priority_chain(monkeypatch):
    """验证解析器参数校验及四级优先级链：request > doc_type > system_config > mineru。"""
    assert normalize_parser(None) is None
    assert normalize_parser("  ") is None
    assert normalize_parser("PyMuPDF") == "pymupdf"
    assert normalize_parser("MINERU") == "mineru"
    with pytest.raises(ValueError, match="无效的解析器"):
        normalize_parser("unknown_engine")

    cfg = get_config()
    monkeypatch.setattr(cfg.mineru, "default_parser", "mineru")
    assert resolve_effective_parser(None, None) == "mineru"
    assert resolve_effective_parser(None, "pymupdf") == "pymupdf"
    assert resolve_effective_parser("mineru", "pymupdf") == "mineru"

    monkeypatch.setattr(cfg.mineru, "default_parser", "pymupdf")
    assert resolve_effective_parser(None, None) == "pymupdf"
    assert resolve_effective_parser(None, "mineru") == "mineru"
    assert resolve_effective_parser("pymupdf", "mineru") == "pymupdf"


@pytest.mark.asyncio
async def test_parse_service_branches_between_pymupdf_and_mineru(monkeypatch):
    """验证 parse_file 根据有效解析器准确分流到 PyMuPDF 或 MinerU 并更新 File.parser。"""

    class FakeResult:
        def __init__(self, row):
            self._row = row

        def first(self):
            return self._row

    class FakeSession:
        def __init__(self, initial_parser=None):
            self.initial_parser = initial_parser
            self.updates: list[dict] = []
            self.rollback_calls = 0
            self.commit_calls = 0

        async def execute(self, stmt):
            params = stmt.compile().params
            if hasattr(stmt, "_values") or "parser" in params or "end_parsing_time" in params:
                self.updates.append(dict(params))
                return FakeResult(None)
            return FakeResult((self.initial_parser,))

        async def rollback(self):
            self.rollback_calls += 1

        async def commit(self):
            self.commit_calls += 1

    calls = {"fast": 0, "mineru": 0}

    def fake_fast(file_bytes, max_parse_pages=None):
        calls["fast"] += 1
        return "# Fast Title\n\nfast content", '{"pdf_info": []}', {"decision": "fast_ok"}

    async def fake_mineru(**kwargs):
        calls["mineru"] += 1
        return {"md_content": "# MinerU Title\n\nmineru content", "middle_json": '{"pdf_info": []}'}

    async def fake_type_cfg(file_id, session):
        return FileTypeRuntimeConfig(type_id="default", max_parse_pages=None, default_parser="mineru")

    monkeypatch.setattr(parse_service, "parse_pdf_fast_for_pipeline", fake_fast)
    monkeypatch.setattr(parse_service, "parse_pdf", fake_mineru)
    monkeypatch.setattr(parse_service, "get_file_type_runtime_config", fake_type_cfg)

    s_fast = FakeSession()
    content_fast, mj_fast = await parse_service.parse_file(
        "demo.pdf", b"%PDF-1.4\n", "file_fast_1", s_fast, parser="pymupdf"
    )
    assert calls["fast"] == 1 and calls["mineru"] == 0
    assert "fast content" in content_fast
    assert mj_fast == '{"pdf_info": []}'
    assert s_fast.rollback_calls >= 1
    assert any(u.get("parser") == "pymupdf" for u in s_fast.updates)

    s_mineru = FakeSession(initial_parser="pymupdf")
    content_mineru, _ = await parse_service.parse_file(
        "demo.pdf", b"%PDF-1.4\n", "file_mineru_1", s_mineru, parser="mineru"
    )
    assert calls["fast"] == 1 and calls["mineru"] == 1
    assert "mineru content" in content_mineru
    assert any(u.get("parser") == "mineru" for u in s_mineru.updates)


def test_settings_service_and_doctype_schema_default_parser(tmp_path):
    """验证系统设置读写 mineru.default_parser 与 DocTypeCreate schema 校验。"""
    orig_cfg = get_config().model_copy(deep=True)
    tmp_yaml = tmp_path / "config.yaml"
    shutil.copyfile(get_config_path(), tmp_yaml)

    svc = SettingsService(tmp_yaml)
    try:
        pub = svc.read_public_config()
        assert pub["config"]["mineru"]["default_parser"] in ("mineru", "pymupdf")

        updated = svc.update_config(
            base_version=pub["version"],
            changes={"mineru": {"default_parser": "pymupdf"}},
            secrets={},
        )
        assert updated["config"]["mineru"]["default_parser"] == "pymupdf"
        assert get_config().mineru.default_parser == "pymupdf"

        with pytest.raises(ConfigFieldError):
            svc.update_config(
                base_version=updated["version"],
                changes={"mineru": {"default_parser": "bad_parser"}},
                secrets={},
            )
    finally:
        replace_config(orig_cfg)

    dt_fast = DocTypeCreate(type_id="t1", type_name="测试1", default_parser="pymupdf")
    assert dt_fast.default_parser == "pymupdf"
    dt_blank = DocTypeCreate(type_id="t2", type_name="测试2", default_parser="  ")
    assert dt_blank.default_parser is None
    with pytest.raises(ValidationError):
        DocTypeCreate(type_id="t3", type_name="测试3", default_parser="bad")


@pytest.mark.asyncio
async def test_pymupdf_queue_width_hot_reload_and_monitor_snapshot(tmp_path):
    """验证 mineru.pymupdf_queue_width 的设置校验、热更新限流器与并发监控快照暴露。"""
    from service.runtime_monitor_service import build_snapshot
    from utils.concurrency import get_limiter, replace_limiters

    orig_cfg = get_config().model_copy(deep=True)
    tmp_yaml = tmp_path / "config.yaml"
    shutil.copyfile(get_config_path(), tmp_yaml)

    svc = SettingsService(tmp_yaml)
    try:
        pub = svc.read_public_config()
        assert pub["config"]["mineru"]["pymupdf_queue_width"] >= 1

        limiter = get_limiter("pymupdf_parse", orig_cfg.mineru.pymupdf_queue_width)
        updated = svc.update_config(
            base_version=pub["version"],
            changes={"mineru": {"pymupdf_queue_width": 7}},
            secrets={},
        )
        assert updated["config"]["mineru"]["pymupdf_queue_width"] == 7
        assert get_config().mineru.pymupdf_queue_width == 7
        assert get_limiter("pymupdf_parse", 4) is limiter
        assert limiter.limit == 7

        snap = build_snapshot()
        pool = next(p for p in snap["pools"] if p["id"] == "pymupdf_parse")
        assert pool["label"] == "PyMuPDF 解析"
        assert pool["group"] == "管线调度"
        assert pool["limit"] == 7
        assert pool["constraints"] == ["global_pipeline"]

        with pytest.raises(ConfigFieldError):
            svc.update_config(
                base_version=updated["version"],
                changes={"mineru": {"pymupdf_queue_width": 0}},
                secrets={},
            )
    finally:
        orig_limits = orig_cfg.concurrency.model_dump(mode="python")
        orig_limits["mineru_parse"] = orig_cfg.mineru.queue_width
        orig_limits["pymupdf_parse"] = orig_cfg.mineru.pymupdf_queue_width
        replace_limiters(orig_limits)
        replace_config(orig_cfg)


def test_pymupdf_queue_width_over_pipeline_warns_and_ui_contracts():
    """验证 pymupdf_queue_width 超过 global_pipeline 的日志告警及设置/监控 UI 契约。"""
    from pathlib import Path
    from loguru import logger
    from utils.config import AppConfig

    messages: list[str] = []
    sink_id = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        cfg = AppConfig(mineru={"pymupdf_queue_width": 8}, concurrency={"global_pipeline": 4})
        assert cfg.mineru.pymupdf_queue_width == 8
        assert any(
            "mineru.pymupdf_queue_width" in msg and "global_pipeline" in msg
            for msg in messages
        )
    finally:
        logger.remove(sink_id)

    root = Path(__file__).resolve().parents[1]
    settings_js = (root / "ui" / "js" / "settings.js").read_text(encoding="utf-8")
    monitor_js = (root / "ui" / "js" / "runtime-monitor.js").read_text(encoding="utf-8")
    assert "'MinerU 解析 backend'" in settings_js
    assert "'pymupdf_queue_width'" in settings_js
    assert "'pymupdf_parse'" in monitor_js


@pytest.mark.asyncio
async def test_standalone_fast_parse_routes_removed(monkeypatch):
    """验证临时独立快速解析对比页面及预览接口已彻底下线（返回 404）。"""
    from app import app
    from service.settings_auth_service import settings_auth
    from utils.auth_middleware import COOKIE_NAME

    monkeypatch.setattr(get_config().access_control, "ip_allowlist", [])
    monkeypatch.setattr(settings_auth, "_password_provider", lambda: "test-fast-parse-pw")
    monkeypatch.setattr(settings_auth, "_password_hash_provider", lambda: "")
    monkeypatch.setattr(settings_auth, "_username_provider", lambda: "test-admin")
    token = settings_auth.authenticate("test-fast-parse-pw", "127.0.0.1", "test-admin")
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={COOKIE_NAME: token},
            headers={"X-Requested-With": "XMLHttpRequest"},
        ) as authed:
            page_resp = await authed.get("/ui/fast-parse")
            assert page_resp.status_code == 404

            api_resp = await authed.post(
                "/fast_parse/preview",
                files={"file": ("demo.pdf", b"%PDF-1.4\n", "application/pdf")},
            )
            assert api_resp.status_code == 404
    finally:
        settings_auth.revoke(token)


@pytest.mark.asyncio
async def test_file_parse_and_retry_parsing_parser_api(client: AsyncClient, monkeypatch):
    """验证 /file/parse 与 /file/{id}/retry/parsing 的 parser 优先级、切换与校验。"""
    import importlib
    import service.pipeline_service as pipeline_service
    from utils import vl_client

    file_router_mod = importlib.import_module("blue_print.file_router")

    async def noop_pipeline(*args, **kwargs):
        return None

    async def noop_retry(*args, **kwargs):
        return None

    monkeypatch.setattr(file_router_mod, "run_pipeline", noop_pipeline)
    monkeypatch.setattr(pipeline_service, "run_pipeline", noop_pipeline)
    monkeypatch.setattr(file_router_mod, "run_from_stage", noop_retry)
    monkeypatch.setattr(pipeline_service, "run_from_stage", noop_retry)

    temp_type_id = f"tp_parser_{uuid.uuid4().hex[:8]}"
    created_file_ids: list[str] = []
    pdf_bytes = _build_pdf_bytes_from_html("<html><body><p>测试上传接口解析器优先级正文。</p></body></html>")

    try:
        # 1. 创建默认使用 pymupdf 的文档类型
        dt_resp = await client.post(
            "/doctype",
            json={
                "type_id": temp_type_id,
                "type_name": "测试快速解析类型",
                "enabled": 1,
                "default_parser": "pymupdf",
            },
        )
        assert dt_resp.status_code == 200
        assert dt_resp.json()["data"]["type_id"] == temp_type_id
        list_resp = await client.get(f"/doctype/list?q={temp_type_id}")
        assert list_resp.status_code == 200
        matched = [t for t in list_resp.json()["data"] if t["type_id"] == temp_type_id]
        assert len(matched) == 1
        assert matched[0]["default_parser"] == "pymupdf"
        assert matched[0]["effective_parser"] == "pymupdf"

        # 2. 非法 parser 查询参数应直接 400
        bad_resp = await client.post(
            f"/file/parse?mode=async&type_id={temp_type_id}&parser=invalid_engine",
            files={"file": ("bad.pdf", pdf_bytes, "application/pdf")},
        )
        assert bad_resp.status_code == 400

        # 3. 上传不传 parser -> 继承文档类型的 pymupdf
        up_default = await client.post(
            f"/file/parse?mode=async&type_id={temp_type_id}",
            files={"file": ("inherit.pdf", pdf_bytes, "application/pdf")},
        )
        assert up_default.status_code == 200
        fid_inherit = up_default.json()["data"]["file_id"]
        created_file_ids.append(fid_inherit)
        assert up_default.json()["data"]["parser"] == "pymupdf"

        detail_inherit = await client.get(f"/file/{fid_inherit}/detail")
        assert detail_inherit.status_code == 200
        assert detail_inherit.json()["data"]["parser"] == "pymupdf"

        # 4. 上传显式传 parser=mineru -> 覆盖文档类型默认的 pymupdf
        up_override = await client.post(
            f"/file/parse?mode=async&type_id={temp_type_id}&parser=mineru",
            files={"file": ("override.pdf", pdf_bytes, "application/pdf")},
        )
        assert up_override.status_code == 200
        fid_override = up_override.json()["data"]["file_id"]
        created_file_ids.append(fid_override)
        assert up_override.json()["data"]["parser"] == "mineru"

        # 5. 非 parsing 阶段传 parser 应 400；非法 parser 应 400
        bad_stage = await client.post(
            f"/file/{fid_override}/retry/tableing?mode=async&parser=pymupdf"
        )
        assert bad_stage.status_code == 400
        bad_retry_parser = await client.post(
            f"/file/{fid_override}/retry/parsing?mode=async&parser=not_a_parser"
        )
        assert bad_retry_parser.status_code == 400

        # 6. 重试 parsing 切换为 pymupdf -> 返回与 detail 均为 pymupdf
        retry_switch = await client.post(
            f"/file/{fid_override}/retry/parsing?mode=async&parser=pymupdf"
        )
        assert retry_switch.status_code == 200
        assert retry_switch.json()["data"]["parser"] == "pymupdf"
        detail_switched = await client.get(f"/file/{fid_override}/detail")
        assert detail_switched.status_code == 200
        assert detail_switched.json()["data"]["parser"] == "pymupdf"

        # 7. 重试 parsing 不传 parser -> 保留原 file.parser (pymupdf)
        retry_keep = await client.post(
            f"/file/{fid_override}/retry/parsing?mode=async"
        )
        assert retry_keep.status_code == 200
        assert retry_keep.json()["data"]["parser"] == "pymupdf"

        # 8. 删除本地原始 PDF 后重试 parsing 应返回 400
        pdf_file = vl_client.pdf_path(fid_override)
        if pdf_file.exists():
            pdf_file.unlink()
        missing_pdf_resp = await client.post(
            f"/file/{fid_override}/retry/parsing?mode=async"
        )
        assert missing_pdf_resp.status_code == 400
    finally:
        for fid in created_file_ids:
            try:
                await client.delete(f"/file/{fid}")
            except Exception:
                pass
            pdf_file = vl_client.pdf_path(fid)
            if pdf_file.exists():
                pdf_file.unlink(missing_ok=True)
        try:
            await client.delete(f"/doctype/{temp_type_id}?force=true")
        except Exception:
            pass
