"""Bug 38：VL 配置双层强校验、大页数/批次数封顶、历史 token 裁剪、像素上限与按需网格渲染测试。"""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path

import fitz
import pytest
from fastapi import HTTPException
from PIL import Image
from pydantic import ValidationError

from blue_print.extraction_router import _build_temp_field
from model.schemas import ExtractionFieldCreate, VLConfig
from service.vl_service import locate as vl_locate_module
from service.vl_service import model as vl_model_module
from service.vl_service import progressive as vl_progressive_module
from utils import vl_client
from utils.pdf_process_pool import worker_render_grid
from utils.tokenizer import count_tokens

ROOT = Path(__file__).resolve().parent.parent


def _make_pdf_file(path: Path, num_pages: int, *, width: float = 200, height: float = 300) -> Path:
    with fitz.open() as doc:
        for i in range(num_pages):
            page = doc.new_page(width=width, height=height)
            page.insert_text((20, 40), f"Page {i + 1}", fontsize=14)
        doc.save(path)
    return path


# ── 1. Schema 强校验（第一层防线） ─────────────────────────────


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_concurrent": 0},
        {"max_concurrent": 33},
        {"max_concurrent": True},
        {"batch_size": 0},
        {"batch_size": 11},
        {"grid_pages": 0},
        {"grid_pages": 17},
        {"grid_cols": 0},
        {"grid_cols": 7},
        {"thumb_scale": 0.1},
        {"thumb_scale": 2.1},
        {"thumb_scale": False},
        {"max_pixels": 0},
        {"max_pixels": 99_999},
        {"max_pixels": 16_000_001},
        {"key_pages_limit": 0},
        {"key_pages_limit": 21},
        {"fallback_pages": -1},
        {"fallback_pages": 11},
        {"max_pages": 0},
        {"max_pages": 101},
        {"max_batches": 0},
        {"max_batches": 201},
    ],
)
def test_vl_config_rejects_out_of_range_values(kwargs):
    with pytest.raises(ValidationError):
        VLConfig(**kwargs)


def test_vl_config_allows_extra_and_valid_defaults():
    cfg = VLConfig(page_range="1-5", field_hints="金额", page_source_field="f_src")
    assert cfg.max_concurrent == 4
    assert cfg.batch_size == 2
    assert cfg.grid_pages == 4
    assert cfg.grid_cols == 2
    assert cfg.max_pages == 30
    assert cfg.max_batches == 60
    assert cfg.page_range == "1-5"


def test_extraction_field_create_rejects_invalid_vl_config():
    with pytest.raises(ValidationError):
        ExtractionFieldCreate(
            field_id="vl_bad_001",
            field_name="非法VL",
            source_type="vl",
            vl_method="vl_locate",
            vl_config={"max_concurrent": 0},
            vl_extract_prompt="提取值并输出 JSON {reason, value}",
        )


def test_extraction_field_create_rejects_invalid_hybrid_vl_config():
    with pytest.raises(ValidationError):
        ExtractionFieldCreate(
            field_id="hybrid_bad_001",
            field_name="非法混合VL",
            source_type="hybrid",
            search_config={
                "strategy": "fallback",
                "items": [
                    {
                        "source_type": "vl",
                        "method": "vl_locate",
                        "config": {"max_concurrent": 0},
                    }
                ],
            },
        )


def test_build_temp_field_rejects_invalid_vl_config_with_422():
    with pytest.raises(HTTPException) as exc_info:
        _build_temp_field(
            {
                "field_name": "临时VL",
                "source_type": "vl",
                "vl_method": "vl_locate",
                "vl_config": {"max_concurrent": 0},
                "vl_extract_prompt": "输出 {reason, value}",
            }
        )
    assert exc_info.value.status_code == 422


# ── 2. 运行时防呆与 E13 死锁回归（第二层防线） ──────────────────


@pytest.mark.asyncio
async def test_vl_locate_max_concurrent_zero_raises_immediately(tmp_path):
    """回归 E13：绕过 API 直接传入 max_concurrent=0 时立即抛 ValueError，绝不挂死。"""
    pdf_path = _make_pdf_file(tmp_path / "e13.pdf", 2)
    with pytest.raises(ValueError, match="max_concurrent"):
        await asyncio.wait_for(
            vl_locate_module.vl_locate_extract(
                pdf_path,
                vl_extract_prompt="提取 {reason, value}",
                vl_system_prompt=None,
                field_hints="test",
                max_concurrent=0,
            ),
            timeout=0.5,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_kwargs, match",
    [
        ({"grid_pages": 0}, "grid_pages"),
        ({"grid_cols": 0}, "grid_cols"),
        ({"thumb_scale": 0.0}, "thumb_scale"),
        ({"max_pixels": 0}, "max_pixels"),
        ({"key_pages_limit": 0}, "key_pages_limit"),
        ({"fallback_pages": -1}, "fallback_pages"),
    ],
)
async def test_vl_locate_rejects_bad_runtime_params(tmp_path, bad_kwargs, match):
    pdf_path = _make_pdf_file(tmp_path / "bad_locate.pdf", 1)
    with pytest.raises(ValueError, match=match):
        await vl_locate_module.vl_locate_extract(
            pdf_path,
            vl_extract_prompt="提取 {reason, value}",
            vl_system_prompt=None,
            field_hints="test",
            **bad_kwargs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_kwargs, match",
    [
        ({"max_pages": 0}, "max_pages"),
        ({"max_pages": 101}, "max_pages"),
        ({"max_pixels": -1}, "max_pixels"),
    ],
)
async def test_vl_model_rejects_bad_runtime_params(tmp_path, bad_kwargs, match):
    pdf_path = _make_pdf_file(tmp_path / "bad_model.pdf", 1)
    with pytest.raises(ValueError, match=match):
        await vl_model_module.vl_model_extract(
            pdf_path,
            vl_extract_prompt="提取 {reason, value}",
            vl_system_prompt=None,
            **bad_kwargs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_kwargs, match",
    [
        ({"batch_size": 0}, "batch_size"),
        ({"batch_size": 11}, "batch_size"),
        ({"max_batches": 0}, "max_batches"),
        ({"max_batches": 201}, "max_batches"),
        ({"max_pixels": 0}, "max_pixels"),
    ],
)
async def test_vl_progressive_rejects_bad_runtime_params(tmp_path, bad_kwargs, match):
    pdf_path = _make_pdf_file(tmp_path / "bad_prog.pdf", 1)
    with pytest.raises(ValueError, match=match):
        await vl_progressive_module.vl_progressive_extract(
            pdf_path,
            vl_extract_prompt="提取 {reason, value}",
            vl_system_prompt=None,
            field_hints="test",
            **bad_kwargs,
        )


# ── 3. 像素上限 & 零 optimize=True 测试 ─────────────────────────


def test_compute_safe_scale_rejects_non_positive_max_pixels():
    for bad in (0, -100, False):
        with pytest.raises(ValueError, match="max_pixels"):
            vl_client._compute_safe_scale(1000, 1000, 2.0, bad)  # type: ignore[arg-type]


def test_render_thumbnail_respects_max_pixels(tmp_path):
    # A0 工程图尺寸：2384 x 3370 pt
    pdf_path = _make_pdf_file(tmp_path / "a0.pdf", 1, width=2384, height=3370)
    with fitz.open(str(pdf_path)) as doc:
        img = vl_client.render_thumbnail(doc, 0, scale=2.0, max_pixels=200_000)
    assert img.width * img.height <= 200_000


def test_make_grid_image_caps_total_pixels():
    big_imgs = [Image.new("RGB", (1200, 1600), "white") for _ in range(16)]
    b64 = vl_client.make_grid_image(big_imgs, cols=4, padding=20, max_pixels=500_000)
    raw = base64.b64decode(b64)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(raw)) as grid:
        assert grid.width * grid.height <= 500_000

    with pytest.raises(ValueError, match="cols"):
        vl_client.make_grid_image(big_imgs[:1], cols=0)
    with pytest.raises(ValueError, match="max_pixels"):
        vl_client.make_grid_image(big_imgs[:1], cols=1, max_pixels=0)


def test_worker_render_grid_a0_respects_max_pixels(tmp_path):
    # A0 页面 16 页叠加 thumb_scale=2.0，无上限时会产生数亿像素巨图。
    pdf_path = _make_pdf_file(tmp_path / "a0_16.pdf", 16, width=2384, height=3370)
    max_pixels = 400_000
    b64 = worker_render_grid(
        str(pdf_path),
        list(range(16)),
        cols=4,
        thumb_scale=2.0,
        max_grid_pixels=max_pixels,
    )
    raw = base64.b64decode(b64)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    with Image.open(io.BytesIO(raw)) as grid:
        assert grid.width * grid.height <= max_pixels

    with pytest.raises(ValueError, match="grid_cols"):
        worker_render_grid(str(pdf_path), [0], cols=0)
    with pytest.raises(ValueError, match="max_pixels"):
        worker_render_grid(str(pdf_path), [0], cols=1, max_grid_pixels=0)


# ── 4. vl_locate 按需渲染（仅在获取信号量后渲染） ───────────────


@pytest.mark.asyncio
async def test_vl_locate_renders_grids_on_demand_under_semaphore(tmp_path, monkeypatch):
    pdf_path = _make_pdf_file(tmp_path / "hundred.pdf", 100)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(AssertionError("VL locate 不应调用 read_bytes()")),
    )

    in_flight_grids = 0
    peak_in_flight_grids = 0
    render_calls = 0
    locate_calls = 0

    async def fake_run_pdf_task(fn, *args, **kwargs):
        nonlocal in_flight_grids, peak_in_flight_grids, render_calls
        name = getattr(fn, "__name__", "")
        if name == "worker_get_page_count":
            return 100
        if name == "worker_render_grid":
            render_calls += 1
            in_flight_grids += 1
            peak_in_flight_grids = max(peak_in_flight_grids, in_flight_grids)
            await asyncio.sleep(0.005)
            return "GRID_B64"
        if name == "worker_render_pages":
            return ["HIRES_B64"]
        raise AssertionError(f"意外调用 {name}")

    async def fake_vl_chat(messages, **kwargs):
        nonlocal in_flight_grids, locate_calls
        text_parts = [
            c.get("text", "")
            for c in messages[-1]["content"]
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        if any("缩略图网格" in t for t in text_parts):
            locate_calls += 1
            try:
                if locate_calls == 1:
                    # 若存在全量预渲染，首次进入 vl_chat 时 render_calls 会等于 25。
                    assert render_calls <= 2, f"检测到预渲染：首次 VL 调用前已渲染 {render_calls} 张网格"
                await asyncio.sleep(0.01)
                return {
                    "choices": [{"message": {"content": '{"found_pages": []}'}}],
                    "usage": {"total_tokens": 5},
                }
            finally:
                in_flight_grids -= 1
        return {
            "choices": [{"message": {"content": '{"value": "ok", "reason": "done"}'}}],
            "usage": {"total_tokens": 10},
        }

    monkeypatch.setattr(vl_locate_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_locate_module, "vl_chat", fake_vl_chat)

    value, reason, refs = await vl_locate_module.vl_locate_extract(
        pdf_path,
        vl_extract_prompt="提取 {reason, value}",
        vl_system_prompt=None,
        field_hints="合同金额",
        grid_pages=4,
        grid_cols=2,
        max_concurrent=2,
        fallback_pages=1,
    )
    assert value == "ok"
    assert reason == "done"
    assert locate_calls == 25
    assert render_calls == 25
    assert peak_in_flight_grids <= 2
    assert refs["total_pages"] == 100


# ── 5. vl_model 默认 max_pages 封顶 ────────────────────────────


@pytest.mark.asyncio
async def test_vl_model_caps_large_pdf_by_default_max_pages(tmp_path, monkeypatch):
    pdf_path = _make_pdf_file(tmp_path / "fifty.pdf", 50)
    rendered_pages: list[int] = []

    async def fake_run_pdf_task(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "worker_get_page_count":
            return 50
        if name == "worker_render_pages":
            rendered_pages.extend(args[1])
            return ["IMG"] * len(args[1])
        raise AssertionError(f"意外调用 {name}")

    async def fake_vl_chat(messages, **kwargs):
        return {
            "choices": [{"message": {"content": '{"value": "v", "reason": "r"}'}}],
            "usage": {"total_tokens": 10},
        }

    monkeypatch.setattr(vl_model_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_model_module, "vl_chat", fake_vl_chat)

    _, _, refs = await vl_model_module.vl_model_extract(
        pdf_path,
        vl_extract_prompt="提取 {reason, value}",
        vl_system_prompt=None,
        page_range="all",
        max_pages=None,
    )
    assert refs["pages_capped"] is True
    assert refs["max_pages"] == vl_model_module.DEFAULT_MAX_PAGES == 30
    assert len(refs["target_pages"]) == 30
    assert len(rendered_pages) == 30


# ── 6. vl_progressive max_batches 与滚动 token 上限 ────────────


@pytest.mark.asyncio
async def test_vl_progressive_trims_history_and_caps_batches(tmp_path, monkeypatch):
    assert vl_progressive_module.MAX_HISTORY_TOKENS == 12_000
    pdf_path = _make_pdf_file(tmp_path / "prog50.pdf", 50)

    history_token_counts: list[int] = []
    batch_call_count = 0

    async def fake_run_pdf_task(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "worker_get_page_count":
            return 50
        if name == "worker_render_pages":
            return ["IMG"]
        raise AssertionError(f"意外调用 {name}")

    async def fake_vl_chat(messages, **kwargs):
        nonlocal batch_call_count
        content = messages[-1]["content"]
        if isinstance(content, list):
            batch_call_count += 1
            text = next(c["text"] for c in content if c.get("type") == "text")
            if "HIST_START[" in text and "]HIST_END" in text:
                hist = text.split("HIST_START[", 1)[1].split("]HIST_END", 1)[0]
                marker = "【已扫描页面的累积信息】：\n"
                if hist.startswith(marker):
                    hist = hist[len(marker) :].rstrip("\n")
                history_token_counts.append(count_tokens(hist))
            return {
                "choices": [
                    {
                        "message": {
                            "content": f"第{batch_call_count}批摘要：" + ("重要条款金额数据" * 25)
                        }
                    }
                ],
                "usage": {"total_tokens": 10},
            }
        # 最终聚合
        return {
            "choices": [{"message": {"content": '{"value": "done", "reason": "ok"}'}}],
            "usage": {"total_tokens": 10},
        }

    monkeypatch.setattr(vl_progressive_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_progressive_module, "vl_chat", fake_vl_chat)

    tpl = "HIST_START[{history}]HIST_END hints={field_hints} label={page_label} total={total_pages}"
    value, reason, refs = await vl_progressive_module.vl_progressive_extract(
        pdf_path,
        vl_extract_prompt="提取 {reason, value}",
        vl_system_prompt=None,
        field_hints="条款",
        batch_size=1,
        max_batches=50,
        max_history_tokens=600,
        batch_prompt_template=tpl,
        capture_final_prompt=True,
    )
    assert value == "done"
    assert reason == "ok"
    assert batch_call_count == 50
    assert refs["batches_with_info"] == 50
    assert refs["history_trimmed"] is True
    assert refs["batches_capped"] is False
    assert max(history_token_counts) <= 600
    assert "早期摘要已按 token 上限滚动裁剪" in refs["final_prompt"]


@pytest.mark.asyncio
async def test_vl_progressive_enforces_max_batches_cap(tmp_path, monkeypatch):
    pdf_path = _make_pdf_file(tmp_path / "prog_cap.pdf", 20)
    batch_calls = 0

    async def fake_run_pdf_task(fn, *args, **kwargs):
        name = getattr(fn, "__name__", "")
        if name == "worker_get_page_count":
            return 20
        if name == "worker_render_pages":
            return ["IMG"]
        raise AssertionError(f"意外调用 {name}")

    async def fake_vl_chat(messages, **kwargs):
        nonlocal batch_calls
        if isinstance(messages[-1]["content"], list):
            batch_calls += 1
            return {
                "choices": [{"message": {"content": f"批{batch_calls}有信息"}}],
                "usage": {"total_tokens": 5},
            }
        return {
            "choices": [{"message": {"content": '{"value": "ok", "reason": "r"}'}}],
            "usage": {"total_tokens": 5},
        }

    monkeypatch.setattr(vl_progressive_module, "run_pdf_task", fake_run_pdf_task)
    monkeypatch.setattr(vl_progressive_module, "vl_chat", fake_vl_chat)

    _, _, refs = await vl_progressive_module.vl_progressive_extract(
        pdf_path,
        vl_extract_prompt="提取 {reason, value}",
        vl_system_prompt=None,
        field_hints="条款",
        batch_size=1,
        max_batches=5,
    )
    assert batch_calls == 5
    assert refs["batches_capped"] is True
    assert refs["max_batches"] == 5


# ── 7. 静态扫描红线 ────────────────────────────────────────────


def test_no_optimize_true_or_vl_read_bytes():
    for rel in ("utils/vl_client.py", "utils/pdf_process_pool.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "optimize=True" not in text, f"{rel} 仍包含 optimize=True"

    for py_file in (ROOT / "service" / "vl_service").glob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "read_bytes(" not in text, f"{py_file.relative_to(ROOT)} 仍包含 read_bytes("
