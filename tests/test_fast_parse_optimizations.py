"""Bug 27 快速解析优化、门控动作、畸形保护与页码映射复用测试。"""

from __future__ import annotations

import io
import os
import pickle
from unittest.mock import AsyncMock

import fitz
import pytest
from loguru import logger
from PIL import Image, ImageDraw
from pydantic import ValidationError

from service import fast_parse_service, parse_service, pipeline_service
from service.fast_parse_service import (
    MAX_GRID_WIDTH,
    MAX_TABLE_CELL_PRODUCT,
    TEXT_FLAGS_NO_IMAGES,
    FastParseFallbackRequiredError,
    _RawBlock,
    _cells_to_bare_html,
    _extract_region_as_column_table,
    _sort_reading_order,
    parse_pdf_bytes_fast,
    parse_pdf_fast_for_pipeline,
)
from service.type_config_service import FileTypeRuntimeConfig
from utils import page_mapping as page_mapping_mod
from utils.concurrency import clear_limiters, get_limiter
from utils.config import MineruConfig, get_config
from utils.page_mapping import build_page_mapping, lookup_bboxes, lookup_page_num
from utils.pdf_process_pool import worker_fast_parse

_WIN_FONT = r"C:\Windows\Fonts\msyh.ttc"


def _build_pdf_bytes_from_html(html: str, *, columns: int = 1) -> bytes:
    """用 PyMuPDF Story 在内存中生成测试 PDF。"""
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
        """
        story = fitz.Story(html=html, user_css=css, archive=fitz.Archive(r"C:\Windows\Fonts"))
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
    return buf.getvalue()


def _make_blank_pdf_bytes(pages: int = 3) -> bytes:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    try:
        return doc.tobytes()
    finally:
        doc.close()


class _FakeResult:
    def __init__(self, row=None):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    def __init__(self, initial_parser: str | None = None):
        self.initial_parser = initial_parser
        self.updates: list[dict] = []
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, stmt):
        params = stmt.compile().params
        if hasattr(stmt, "_values") or "parser" in params or "end_parsing_time" in params:
            self.updates.append(dict(params))
            return _FakeResult(None)
        return _FakeResult((self.initial_parser,))

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def test_mineru_config_fast_parse_fallback_action_validation():
    """验证 fast_parse_fallback_action 默认 warn_keep，且仅接受枚举值。"""
    assert MineruConfig().fast_parse_fallback_action == "warn_keep"
    assert MineruConfig(fast_parse_fallback_action="auto_mineru").fast_parse_fallback_action == "auto_mineru"
    assert MineruConfig(fast_parse_fallback_action="fail").fast_parse_fallback_action == "fail"
    with pytest.raises(ValidationError):
        MineruConfig(fast_parse_fallback_action="silent_ignore")


def test_text_extraction_strips_images_and_keeps_identical_text():
    """含多张嵌入大图的 PDF，去图提取标志下文本输出与含图提取 100% 一致且不返回图片块。"""
    assert (TEXT_FLAGS_NO_IMAGES & fitz.TEXT_PRESERVE_IMAGES) == 0

    base_pdf = _build_pdf_bytes_from_html(
        """
        <html><body>
          <h1>第一章 大图干扰测试</h1>
          <p>第一段正文包含稳定中文数字内容：合同总金额 1,234.56 万元，交付周期 90 日历天。</p>
          <p>第二段正文用于验证移除 TEXT_PRESERVE_IMAGES 标志后字符顺序与排版完全一致。</p>
        </body></html>
        """
    )
    img = Image.new("RGB", (800, 400), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, 780, 380], fill=(220, 235, 250), outline=(40, 80, 140), width=4)
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_bytes = img_buf.getvalue()

    doc = fitz.open(stream=base_pdf, filetype="pdf")
    try:
        # 嵌入 6 张较大 PNG 模拟高清扫描/海报干扰
        for i in range(6):
            y = 220 + i * 75
            doc[0].insert_image(fitz.Rect(60, y, 520, y + 60), stream=img_bytes)
        pdf_with_images = doc.tobytes()

        # 逐块比较 TEXTFLAGS_DICT 与 TEXT_FLAGS_NO_IMAGES 的全部文本块输出
        dict_with_img = doc[0].get_text("dict", flags=fitz.TEXTFLAGS_DICT)
        dict_no_img = doc[0].get_text("dict", flags=TEXT_FLAGS_NO_IMAGES)
    finally:
        doc.close()

    assert any(b.get("type") == 1 for b in dict_with_img.get("blocks", []))
    assert all(b.get("type") != 1 for b in dict_no_img.get("blocks", []))

    def _extract_spans(pdict: dict) -> list[str]:
        out: list[str] = []
        for b in pdict.get("blocks", []):
            if b.get("type") != 0:
                continue
            for ln in b.get("lines", []):
                for sp in ln.get("spans", []):
                    out.append(sp.get("text", ""))
        return out

    assert _extract_spans(dict_with_img) == _extract_spans(dict_no_img)

    # 验证 parse_pdf_bytes_fast 主流程走无图标志且跳过 pages_view
    observed_flags: list[int] = []
    orig_get_text = fitz.Page.get_text

    def _spy_get_text(self, option="text", *args, **kwargs):
        if option == "dict":
            observed_flags.append(kwargs.get("flags", fitz.TEXTFLAGS_DICT))
        return orig_get_text(self, option, *args, **kwargs)

    # 用 pytest monkeypatch 不方便跨局部，直接 try/finally
    fitz.Page.get_text = _spy_get_text  # type: ignore[method-assign]
    try:
        res = parse_pdf_bytes_fast(pdf_with_images, include_preview_extras=False)
    finally:
        fitz.Page.get_text = orig_get_text  # type: ignore[method-assign]

    assert observed_flags
    assert all((f & fitz.TEXT_PRESERVE_IMAGES) == 0 for f in observed_flags)
    assert res["pages"] == []
    assert res["page_mapping"]
    assert "1,234.56" in res["content"]


def test_direct_page_mapping_equivalence_repeated_table_and_twocol():
    """Triage 27: 重复文本 / 表格 / 双栏场景验证直出 page_mapping 等价性与准确性。"""
    repeated_clause = "本条款在第一页与第二页完全重复出现，用于检验重复文本锚点不会丢失页码。"
    html = f"""
    <html><body>
      <h1>第一章 重复与表格</h1>
      <p>{repeated_clause}</p>
      <p>第一页唯一标识段落 ALPHA_UNIQUE_PAGE_ONE。</p>
      <table class="grid">
        <tr><th>项目</th><th>金额（万元）</th></tr>
        <tr><td>设备购置费</td><td>320.50</td></tr>
        <tr><td>系统集成费</td><td>180.00</td></tr>
      </table>
      <div style="page-break-before: always;"></div>
      <h1>第二章 续页重复文本</h1>
      <p>{repeated_clause}</p>
      <p>第二页唯一标识段落 BETA_UNIQUE_PAGE_TWO。</p>
    </body></html>
    """
    pdf_bytes = _build_pdf_bytes_from_html(html)
    res = parse_pdf_bytes_fast(pdf_bytes, include_preview_extras=False)
    md = res["content"]
    direct_map = res["page_mapping"]
    rebuilt_map = build_page_mapping(md, res["middle_json"])

    assert direct_map
    # 1) start_pos / end_pos 单调合法且 page_num 单调非降
    for i, entry in enumerate(direct_map):
        assert 0 <= entry["start_pos"] < entry["end_pos"] <= len(md)
        assert entry["page_num"] >= 1
        assert entry.get("bbox") and entry.get("page_size")
        if i > 0:
            assert entry["start_pos"] >= direct_map[i - 1]["end_pos"]
            assert entry["page_num"] >= direct_map[i - 1]["page_num"]

    # 2) 唯一段落与表格：直出映射与 build_page_mapping 查得页码完全一致
    for needle, expected_page in (
        ("ALPHA_UNIQUE_PAGE_ONE", "1"),
        ("320.50", "1"),
        ("BETA_UNIQUE_PAGE_TWO", "2"),
    ):
        pos = md.index(needle)
        assert lookup_page_num(direct_map, pos, pos + len(needle)) == expected_page
        assert lookup_page_num(rebuilt_map, pos, pos + len(needle)) == expected_page
        assert lookup_bboxes(direct_map, pos, pos + len(needle))

    # 3) 重复文本：两次出现分别精准落到第 1 页和第 2 页
    first_pos = md.index(repeated_clause)
    second_pos = md.index(repeated_clause, first_pos + 1)
    assert lookup_page_num(direct_map, first_pos, first_pos + len(repeated_clause)) == "1"
    assert lookup_page_num(direct_map, second_pos, second_pos + len(repeated_clause)) == "2"

    # 4) 双栏场景验证直出映射阅读顺序与页码单调
    twocol_html = """
    <html><body>
      <h2>1 左栏第一部分</h2>
      <p>LEFT_COL_MARKER_ONE 左栏内容必须排在右栏之前并映射到第一页。</p>
      <h2>2 左栏第二部分</h2>
      <p>LEFT_COL_MARKER_TWO 左栏第二段继续说明双栏排序等价性验证。</p>
      <h2>3 右栏第三部分</h2>
      <p>RIGHT_COL_MARKER_ONE 右栏第一段紧随左栏全部结束之后出现。</p>
      <h2>4 右栏第四部分</h2>
      <p>RIGHT_COL_MARKER_TWO 右栏第二段用于检查页码与坐标映射完整。</p>
    </body></html>
    """
    twocol_pdf = _build_pdf_bytes_from_html(twocol_html, columns=2)
    twocol_res = parse_pdf_bytes_fast(twocol_pdf, include_preview_extras=False)
    tc_md = twocol_res["content"]
    tc_map = twocol_res["page_mapping"]
    tc_rebuilt = build_page_mapping(tc_md, twocol_res["middle_json"])
    for marker in (
        "LEFT_COL_MARKER_ONE",
        "LEFT_COL_MARKER_TWO",
        "RIGHT_COL_MARKER_ONE",
        "RIGHT_COL_MARKER_TWO",
    ):
        pos = tc_md.index(marker)
        assert lookup_page_num(tc_map, pos, pos + len(marker)) == "1"
        assert lookup_page_num(tc_rebuilt, pos, pos + len(marker)) == "1"


@pytest.mark.asyncio
async def test_pipeline_reuses_fast_parse_page_mapping_without_rebuild(monkeypatch, tmp_path):
    """spy build_page_mapping：走 PyMuPDF 快速解析管线确认零二次重建。"""
    pdf_bytes = _build_pdf_bytes_from_html(
        """
        <html><body>
          <h1>第一章 管线复用测试</h1>
          <p>快速解析直出页码映射应当直接透传给 pipeline_service 落库，不再重算。</p>
        </body></html>
        """
    )
    pdf_file = tmp_path / "fast_reuse.pdf"
    pdf_file.write_bytes(pdf_bytes)

    build_calls: list[int] = []
    orig_build = page_mapping_mod.build_page_mapping

    def _spy_build(md, mj):
        build_calls.append(len(md))
        return orig_build(md, mj)

    monkeypatch.setattr(page_mapping_mod, "build_page_mapping", _spy_build)
    monkeypatch.setattr(pipeline_service, "build_page_mapping", _spy_build)
    monkeypatch.setattr(fast_parse_service, "build_page_mapping", _spy_build)
    # 使用进程内直调验证 spy（避免子进程独立内存空间）
    monkeypatch.setattr(parse_service, "parse_pdf_fast_for_pipeline", parse_pdf_fast_for_pipeline)

    async def fake_type_cfg(file_id, session):
        return FileTypeRuntimeConfig(type_id="default", max_parse_pages=None, default_parser="pymupdf")

    monkeypatch.setattr(parse_service, "get_file_type_runtime_config", fake_type_cfg)
    monkeypatch.setattr(pipeline_service, "get_file_type_runtime_config", fake_type_cfg)
    monkeypatch.setattr(pipeline_service, "parse_file", parse_service.parse_file)

    saved_mappings: list[list] = []

    async def fake_save_content(file_id, content, session, middle_json=None, page_mapping=None, **kwargs):
        saved_mappings.append(page_mapping)

    monkeypatch.setattr(pipeline_service, "save_file_content", fake_save_content)
    monkeypatch.setattr(pipeline_service, "parse_tables", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_tables", AsyncMock())
    monkeypatch.setattr(pipeline_service, "chunk_content", AsyncMock(return_value=[]))
    monkeypatch.setattr(pipeline_service, "save_chunks", AsyncMock())
    monkeypatch.setattr(pipeline_service, "embed_chunks", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(pipeline_service, "submit_to_milvus", AsyncMock())
    monkeypatch.setattr(pipeline_service, "run_extraction", AsyncMock(return_value={"total": 0}))
    monkeypatch.setattr(pipeline_service, "run_analysis", AsyncMock(return_value={"total": 0}))
    monkeypatch.setattr(pipeline_service, "notify_callback", AsyncMock())
    monkeypatch.setattr(pipeline_service, "_commit_pipeline_complete", AsyncMock())
    monkeypatch.setattr(pipeline_service, "_resolve_initial_run_state", AsyncMock(return_value=(None, None)))

    # 验证 worker_fast_parse 同样支持透传四元组
    worker_res = worker_fast_parse(str(pdf_file), {"return_page_mapping": True})
    assert isinstance(worker_res, tuple) and len(worker_res) == 4
    assert len(worker_res[3]) > 0

    await pipeline_service.run_pipeline(
        "fid_fast_reuse",
        "fast_reuse.pdf",
        pdf_file,
        _FakeSession(initial_parser="pymupdf"),
        parser="pymupdf",
    )

    assert len(saved_mappings) == 1
    assert saved_mappings[0]
    assert len(build_calls) == 0, f"预期复用直出 page_mapping 零重建，实际调用 {len(build_calls)} 次"


def test_malformed_mediabox_and_huge_table_degrade_safely():
    """畸形超大 MediaBox / 超大表格行列积 / 非有限边界安全降级，零 MemoryError。"""
    warnings: list[str] = []
    sink_id = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        # 1) 超大表格行列积（250 x 250 = 62,500 > MAX_TABLE_CELL_PRODUCT）
        side = 251
        fake_cells = [(float(i * 10), float(i * 10), float(i * 10 + 8), float(i * 10 + 8)) for i in range(side)]
        doc = fitz.open()
        page = doc.new_page(width=600, height=800)
        try:
            assert _cells_to_bare_html(page, fake_cells) is None
            # 2) 畸形超大区域宽度（> MAX_GRID_WIDTH）
            huge_rect = fitz.Rect(0, 0, MAX_GRID_WIDTH + 5000, 120)
            assert _extract_region_as_column_table(page, huge_rect) is None
            # 3) 非有限边界
            nan_rect = fitz.Rect(0, 0, float("inf"), 100)
            assert _extract_region_as_column_table(page, nan_rect) is None
        finally:
            doc.close()

        # 4) 超大 MediaBox 真实 PDF 经 parse_pdf_bytes_fast 完成零崩溃
        huge_doc = fitz.open()
        hp = huge_doc.new_page(width=50_000, height=50_000)
        hp.insert_text(
            fitz.Point(100, 100),
            "Huge MediaBox resilience test text with enough characters to pass fast gate check.",
            fontsize=14,
        )
        huge_bytes = huge_doc.tobytes()
        huge_doc.close()
        res = parse_pdf_bytes_fast(huge_bytes, include_preview_extras=False)
        assert "Huge MediaBox resilience" in res["content"]
    finally:
        logger.remove(sink_id)

    assert any(str(MAX_TABLE_CELL_PRODUCT) in w for w in warnings)
    assert any(str(MAX_GRID_WIDTH) in w for w in warnings)


def test_raw_block_unhashable_and_sort_reading_order_uses_id_set():
    """Triage 27: 可变 _RawBlock 不可直接入 set；_sort_reading_order 按 id(b) 去重且顺序正确。"""
    sample = _RawBlock(page_idx=0, bbox=(10, 10, 100, 30), kind="text", text="probe")
    with pytest.raises(TypeError, match="unhashable"):
        _ = {sample}

    blocks = [
        _RawBlock(0, (40, 20, 560, 50), "text", "TOP_SPAN"),
        _RawBlock(0, (40, 80, 270, 150), "text", "LEFT_1"),
        _RawBlock(0, (40, 170, 270, 240), "text", "LEFT_2"),
        _RawBlock(0, (320, 80, 560, 150), "text", "RIGHT_1"),
        _RawBlock(0, (320, 170, 560, 240), "text", "RIGHT_2"),
        _RawBlock(0, (40, 300, 560, 340), "text", "BOT_SPAN"),
    ]
    ordered = _sort_reading_order(blocks, page_width=600.0)
    assert [b.text for b in ordered] == [
        "TOP_SPAN",
        "LEFT_1",
        "LEFT_2",
        "RIGHT_1",
        "RIGHT_2",
        "BOT_SPAN",
    ]


def test_fallback_error_is_pickleable():
    """验证 FastParseFallbackRequiredError 可跨 spawn 进程池安全 pickle 传输。"""
    err = FastParseFallbackRequiredError(
        "扫描件占比过高",
        gate={"decision": "fallback_mineru", "pages": 5},
        action="auto_mineru",
        stats={"parsed_pages": 0, "total_pages": 5},
    )
    restored = pickle.loads(pickle.dumps(err))
    assert isinstance(restored, FastParseFallbackRequiredError)
    assert restored.reason == "扫描件占比过高"
    assert restored.action == "auto_mineru"
    assert restored.gate == {"decision": "fallback_mineru", "pages": 5}
    assert restored.stats == {"parsed_pages": 0, "total_pages": 5}


def test_fast_parse_gate_actions_early_exit(monkeypatch):
    """验证 warn_keep 保持现行为，auto_mineru/fail 立即早退且不扫描后续页。"""
    blank_pdf = _make_blank_pdf_bytes(pages=4)
    detect_calls = 0
    orig_detect = fast_parse_service._detect_page_tables

    def _spy_detect(*args, **kwargs):
        nonlocal detect_calls
        detect_calls += 1
        return orig_detect(*args, **kwargs)

    monkeypatch.setattr(fast_parse_service, "_detect_page_tables", _spy_detect)

    # 1) warn_keep：打 WARNING，不抛错，保持现有行为（扫描完 4 页）
    warnings: list[str] = []
    sink_id = logger.add(lambda m: warnings.append(str(m)), level="WARNING")
    try:
        res = parse_pdf_bytes_fast(blank_pdf, fallback_action="warn_keep")
    finally:
        logger.remove(sink_id)
    assert res["gate"]["decision"] == "fallback_mineru"
    assert detect_calls == 4
    assert any("warn_keep" in w for w in warnings)

    # 2) auto_mineru：立即早退，0 页扫描
    detect_calls = 0
    with pytest.raises(FastParseFallbackRequiredError) as exc_auto:
        parse_pdf_bytes_fast(blank_pdf, fallback_action="auto_mineru")
    assert exc_auto.value.action == "auto_mineru"
    assert exc_auto.value.stats["parsed_pages"] == 0
    assert detect_calls == 0

    # 3) fail：立即早退，0 页扫描
    detect_calls = 0
    with pytest.raises(FastParseFallbackRequiredError) as exc_fail:
        parse_pdf_bytes_fast(blank_pdf, fallback_action="fail")
    assert exc_fail.value.action == "fail"
    assert exc_fail.value.stats["parsed_pages"] == 0
    assert detect_calls == 0


@pytest.mark.asyncio
async def test_parse_service_fallback_actions_and_slot_release(monkeypatch):
    """验证 parse_service 下 warn_keep / fail / auto_mineru（含槽位释放与统一 MinerU 入口）。"""
    clear_limiters()
    cfg = get_config().mineru
    orig_action = cfg.fast_parse_fallback_action
    orig_mode = cfg.request_mode

    async def fake_type_cfg(file_id, session):
        return FileTypeRuntimeConfig(type_id="default", max_parse_pages=None, default_parser="pymupdf")

    monkeypatch.setattr(parse_service, "get_file_type_runtime_config", fake_type_cfg)
    blank_pdf = _make_blank_pdf_bytes(pages=2)
    monkeypatch.setattr(parse_service, "parse_pdf_fast_for_pipeline", parse_pdf_fast_for_pipeline)

    try:
        # 1) warn_keep：不调 MinerU、不报错
        monkeypatch.setattr(cfg, "fast_parse_fallback_action", "warn_keep")
        monkeypatch.setattr(cfg, "request_mode", "sync")
        mineru_calls: list[dict] = []

        async def _fake_mineru(**kwargs):
            py_lim = get_limiter("pymupdf_parse", cfg.pymupdf_queue_width)
            assert py_lim._active == 0, "切入 MinerU 前必须已释放 pymupdf_parse 槽位！"
            mineru_calls.append(dict(kwargs))
            if kwargs.get("defer_remote_polling"):
                return {"deferred": True, "task_id": "t_defer_1"}
            return {"md_content": "# MinerU Fallback", "middle_json": '{"pdf_info": []}'}

        monkeypatch.setattr(parse_service, "parse_pdf", _fake_mineru)
        monkeypatch.setattr(parse_service, "_acquire_remote_submit_slot", AsyncMock())
        monkeypatch.setattr(parse_service, "_read_mineru_task_state", AsyncMock(return_value=(None, None)))
        monkeypatch.setattr(parse_service, "_persist_mineru_task_state", AsyncMock())

        s_warn = _FakeSession(initial_parser="pymupdf")
        c_warn, _, _, pm_warn = await parse_service.parse_file(
            "scan.pdf", blank_pdf, "fid_warn", s_warn, parser="pymupdf", return_page_mapping=True
        )
        assert c_warn == ""
        assert pm_warn is None
        assert len(mineru_calls) == 0

        # 2) fail：直接报错向上传播，不调 MinerU
        monkeypatch.setattr(cfg, "fast_parse_fallback_action", "fail")
        s_fail = _FakeSession(initial_parser="pymupdf")
        with pytest.raises(FastParseFallbackRequiredError) as exc_fail:
            await parse_service.parse_file(
                "scan.pdf", blank_pdf, "fid_fail", s_fail, parser="pymupdf", mark_on_failure=False
            )
        assert exc_fail.value.action == "fail"
        assert len(mineru_calls) == 0

        # 3) auto_mineru + sync：释放 pymupdf_parse 槽位后走统一 MinerU sync 入口并更新 File.parser
        monkeypatch.setattr(cfg, "fast_parse_fallback_action", "auto_mineru")
        monkeypatch.setattr(cfg, "request_mode", "sync")
        s_auto_sync = _FakeSession(initial_parser="pymupdf")
        c_sync, _, _, pm_sync = await parse_service.parse_file(
            "scan.pdf", blank_pdf, "fid_auto_sync", s_auto_sync, parser="pymupdf", return_page_mapping=True
        )
        assert c_sync == "# MinerU Fallback"
        assert pm_sync is None
        assert mineru_calls[-1]["request_mode"] == "sync"
        assert any(u.get("parser") == "mineru" for u in s_auto_sync.updates)

        # 4) auto_mineru + async + defer_remote_polling：同样走统一入口并支持延迟轮询
        monkeypatch.setattr(cfg, "request_mode", "async")
        s_auto_defer = _FakeSession(initial_parser="pymupdf")
        res_defer = await parse_service.parse_file(
            "scan.pdf",
            blank_pdf,
            "fid_auto_defer",
            s_auto_defer,
            parser="pymupdf",
            defer_remote_polling=True,
            return_page_mapping=True,
        )
        assert isinstance(res_defer, parse_service.DeferredRemoteParsing)
        assert res_defer.task_id == "t_defer_1"
        assert mineru_calls[-1]["request_mode"] == "async"
        assert mineru_calls[-1]["defer_remote_polling"] is True
        assert any(u.get("parser") == "mineru" for u in s_auto_defer.updates)
    finally:
        monkeypatch.setattr(cfg, "fast_parse_fallback_action", orig_action)
        monkeypatch.setattr(cfg, "request_mode", orig_mode)
        clear_limiters()
