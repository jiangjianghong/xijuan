"""Bug 26：PyMuPDF 隔离进程池、崩溃隔离、超时重建、热更新容量与静态扫描测试。"""

from __future__ import annotations

import ast
import asyncio
import base64
import io
import os
import time
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from concurrent.futures.process import BrokenProcessPool
from PIL import Image
from pydantic import ValidationError

from service.settings_service import notify_config_swapped
from utils import pdf_process_pool as pool_mod
from utils.config import MineruConfig, get_config, replace_config
from utils.pdf_process_pool import (
    get_pdf_pool_max_workers,
    register_pdf_pool_config_hook,
    run_pdf_task,
    shutdown_pdf_pool,
    worker_fast_parse,
    worker_get_page_count,
    worker_render_grid,
    worker_render_pages,
)

ROOT = Path(__file__).resolve().parent.parent


# ── 模块顶层可 pickle 辅助 worker（供 Windows spawn 测试使用） ────────


def _worker_crash_segfault() -> None:
    os._exit(139)


def _worker_sleep_slow(seconds: float) -> str:
    time.sleep(seconds)
    return "finished"


def _worker_return_pid() -> int:
    return os.getpid()


def _make_sample_pdf(path: Path, num_pages: int = 3, marker: str = "DOC") -> Path:
    with fitz.open() as doc:
        for i in range(num_pages):
            page = doc.new_page(width=240, height=320)
            page.insert_text((24, 60), f"{marker} Page {i + 1}", fontsize=18)
        doc.save(path)
    return path


@pytest.fixture(autouse=True)
def _restore_config_and_pool():
    orig_cfg = get_config().model_copy(deep=True)
    yield
    replace_config(orig_cfg)
    shutdown_pdf_pool()


def _set_mineru_pool_cfg(
    *,
    pymupdf_queue_width: int = 2,
    pdf_task_timeout: int = 60,
    pdf_max_tasks_per_child: int = 50,
):
    cfg = get_config().model_copy(deep=True)
    cfg.mineru.pymupdf_queue_width = pymupdf_queue_width
    cfg.mineru.pdf_task_timeout = pdf_task_timeout
    cfg.mineru.pdf_max_tasks_per_child = pdf_max_tasks_per_child
    replace_config(cfg)
    return cfg


# ── 配置与顶层轻依赖校验 ─────────────────────────────────────


def test_mineru_config_pdf_pool_defaults_and_bounds():
    cfg = MineruConfig()
    assert cfg.pdf_task_timeout == 180
    assert cfg.pdf_max_tasks_per_child == 50

    with pytest.raises(ValidationError):
        MineruConfig(pdf_task_timeout=9)
    with pytest.raises(ValidationError):
        MineruConfig(pdf_max_tasks_per_child=4)


def test_pdf_process_pool_top_level_imports_are_lightweight():
    source = (ROOT / "utils" / "pdf_process_pool.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_roots = {"app", "sqlalchemy", "pymilvus", "loguru", "fitz", "PIL", "utils", "service"}

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots, f"禁止顶层导入 {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_roots, f"禁止顶层导入 {node.module}"


# ── 并发与事件循环响应性 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_pdf_tasks_and_event_loop_responsiveness(tmp_path):
    _set_mineru_pool_cfg(pymupdf_queue_width=2, pdf_task_timeout=60, pdf_max_tasks_per_child=50)
    pdf_a = _make_sample_pdf(tmp_path / "a.pdf", num_pages=3, marker="ALPHA")
    pdf_b = _make_sample_pdf(tmp_path / "b.pdf", num_pages=4, marker="BETA")

    # 预热进程池，避免将 Windows spawn 首次冷启动计入任务调度时延
    assert await run_pdf_task(worker_get_page_count, str(pdf_a)) == 3

    max_jitter_ms = 0.0
    stop = asyncio.Event()

    async def timer_probe():
        nonlocal max_jitter_ms
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            t0 = loop.time()
            await asyncio.sleep(0.01)
            jitter_ms = (loop.time() - t0 - 0.01) * 1000.0
            if jitter_ms > max_jitter_ms:
                max_jitter_ms = jitter_ms

    probe_task = asyncio.create_task(timer_probe())
    try:
        tasks = [
            *(run_pdf_task(worker_fast_parse, str(pdf_a), {"max_parse_pages": 2}) for _ in range(3)),
            *(run_pdf_task(worker_get_page_count, str(pdf_b)) for _ in range(3)),
            *(
                run_pdf_task(worker_render_pages, str(pdf_a), [0, 1], 200_000, 1.0, "png")
                for _ in range(3)
            ),
            *(
                run_pdf_task(worker_render_grid, str(pdf_b), [0, 1, 2, 3], 2, 0.5, 250_000)
                for _ in range(3)
            ),
        ]
        results = await asyncio.gather(*tasks)
    finally:
        stop.set()
        await probe_task

    for content, _, _ in results[:3]:
        assert "ALPHA" in content and "BETA" not in content
    assert results[3:6] == [4, 4, 4]
    for images in results[6:9]:
        assert len(images) == 2
        assert base64.b64decode(images[0])[:8] == b"\x89PNG\r\n\x1a\n"
    for grid_b64 in results[9:12]:
        raw = base64.b64decode(grid_b64)
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"
        img = Image.open(io.BytesIO(raw))
        assert img.width * img.height <= 250_000

    assert max_jitter_ms < 30.0, f"主事件循环定时器延迟过高: {max_jitter_ms:.1f}ms"


# ── 子进程崩溃隔离 / 超时终止重建 / 轮换 ───────────────────────


@pytest.mark.asyncio
async def test_worker_crash_isolation_and_auto_rebuild(tmp_path):
    _set_mineru_pool_cfg(pymupdf_queue_width=2, pdf_task_timeout=60, pdf_max_tasks_per_child=50)
    pdf = _make_sample_pdf(tmp_path / "ok.pdf", num_pages=2)

    with pytest.raises(BrokenProcessPool):
        await run_pdf_task(_worker_crash_segfault, timeout=10.0)

    # 崩溃后主进程存活，池已自动重建，后续任务立即成功
    pages = await run_pdf_task(worker_get_page_count, str(pdf), timeout=15.0)
    assert pages == 2


@pytest.mark.asyncio
async def test_worker_timeout_terminates_and_rebuilds_pool(tmp_path):
    _set_mineru_pool_cfg(pymupdf_queue_width=1, pdf_task_timeout=60, pdf_max_tasks_per_child=50)
    pdf = _make_sample_pdf(tmp_path / "after_timeout.pdf", num_pages=2)

    # 预热
    assert await run_pdf_task(worker_get_page_count, str(pdf), timeout=15.0) == 2

    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        await run_pdf_task(_worker_sleep_slow, 10.0, timeout=0.5)
    elapsed = time.monotonic() - t0
    assert elapsed < 4.0, f"超时回收耗时异常: {elapsed:.2f}s"

    # 若旧子进程未被强杀，max_workers=1 的池会被阻塞 10s；重建后应迅速成功
    pages = await run_pdf_task(worker_get_page_count, str(pdf), timeout=10.0)
    assert pages == 2


@pytest.mark.asyncio
async def test_worker_rotation_by_max_tasks_per_child():
    _set_mineru_pool_cfg(pymupdf_queue_width=1, pdf_task_timeout=60, pdf_max_tasks_per_child=5)
    pids = []
    for _ in range(12):
        pids.append(await run_pdf_task(_worker_return_pid, timeout=15.0))
    assert len(set(pids)) >= 2, f"期望子进程按 max_tasks_per_child=5 轮换，实际 PID 列表: {pids}"


# ── 热更新容量生效 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_hot_reload_updates_pool_max_workers(tmp_path):
    _set_mineru_pool_cfg(pymupdf_queue_width=1, pdf_task_timeout=60, pdf_max_tasks_per_child=50)
    register_pdf_pool_config_hook()
    pool_mod.get_pdf_pool()
    assert get_pdf_pool_max_workers() == 1

    new_cfg = _set_mineru_pool_cfg(
        pymupdf_queue_width=3, pdf_task_timeout=60, pdf_max_tasks_per_child=50
    )
    notify_config_swapped(new_cfg)
    assert get_pdf_pool_max_workers() == 3

    pdf = _make_sample_pdf(tmp_path / "hot.pdf", num_pages=2)
    assert await run_pdf_task(worker_get_page_count, str(pdf), timeout=15.0) == 2


# ── render_pages 边界校验 & Agent pdf_reader 路径化 ──────────


@pytest.mark.asyncio
async def test_worker_render_pages_meta_and_bounds(tmp_path):
    pdf = _make_sample_pdf(tmp_path / "bounds.pdf", num_pages=2)
    total_pages, imgs = await run_pdf_task(
        worker_render_pages,
        str(pdf),
        [0, 1],
        200_000,
        1.0,
        "jpeg",
        jpeg_quality=80,
        return_total_pages=True,
        check_bounds=True,
    )
    assert total_pages == 2
    assert len(imgs) == 2
    assert base64.b64decode(imgs[0])[:2] == b"\xff\xd8"  # JPEG magic

    with pytest.raises(ValueError, match="超出 PDF 总页数"):
        await run_pdf_task(
            worker_render_pages,
            str(pdf),
            [0, 2],
            200_000,
            1.0,
            "jpeg",
            return_total_pages=True,
            check_bounds=True,
        )


@pytest.mark.asyncio
async def test_agent_pdf_reader_uses_path_without_read_bytes(tmp_path, monkeypatch):
    from xijuan_agent import tools as agent_tools

    pdf = _make_sample_pdf(tmp_path / "agent.pdf", num_pages=2, marker="AGENT")
    monkeypatch.setattr(agent_tools, "pdf_path", lambda _fid: pdf)
    monkeypatch.setattr(
        Path,
        "read_bytes",
        lambda self: (_ for _ in ()).throw(AssertionError("不应整本 read_bytes 读取 PDF")),
    )

    file_ctx = SimpleNamespace(file_id="f-agent", file_name="agent.pdf")
    out = await agent_tools._execute_pdf_reader(file_ctx, {"start_page": 1, "end_page": 2})
    assert "第 1-2 页（共 2 页）" in out.content
    assert len(out.images) == 2
    assert all(img["mime_type"] == "image/jpeg" for img in out.images)


# ── 静态扫描红线：业务代码禁止直接调用 fitz.open ──────────────


def test_no_direct_fitz_open_in_business_code():
    allowed = {
        (ROOT / "utils" / "pdf_process_pool.py").resolve(),
        (ROOT / "service" / "fast_parse_service.py").resolve(),
    }
    scan_dirs = ("blue_print", "service", "utils", "xijuan_agent", "model")
    offenders: list[str] = []

    for d in scan_dirs:
        base = ROOT / d
        if not base.exists():
            continue
        for py_file in base.rglob("*.py"):
            if py_file.resolve() in allowed:
                continue
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(py_file))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "open"
                    and isinstance(node.func.value, ast.Name)
                    and "fitz" in node.func.value.id.lower()
                ):
                    offenders.append(f"{py_file.relative_to(ROOT)}:{node.lineno}")

    app_py = ROOT / "app.py"
    tree = ast.parse(app_py.read_text(encoding="utf-8"), filename=str(app_py))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "open"
            and isinstance(node.func.value, ast.Name)
            and "fitz" in node.func.value.id.lower()
        ):
            offenders.append(f"app.py:{node.lineno}")

    assert not offenders, f"检测到业务代码直接调用 fitz.open: {offenders}"
