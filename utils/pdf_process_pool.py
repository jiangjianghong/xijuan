"""PyMuPDF 隔离进程池：统一收口全部 fitz 解析与渲染操作。

Windows `spawn` 铁律：
- 本模块顶层仅导入轻量标准库，绝不导入 app.py / SQLAlchemy / Milvus / loguru / fitz / PIL。
- 所有 worker 必须是顶层可 pickle 函数，并在函数内部延迟导入 fitz / PIL。
- 跨 IPC 只传递轻量参数（PDF 文件路径、页码列表、渲染选项），绝不传递整份 PDF bytes。
- 全部 `fitz.open(...)` 使用 `with` 上下文管理器确保 C 原生句柄必然关闭。
"""

from __future__ import annotations

import asyncio
import base64
import functools
import io
import logging
import multiprocessing as mp
import os
import tempfile
import threading
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence, TypeVar

T = TypeVar("T")

_logger = logging.getLogger(__name__)

_DEFAULT_MAX_WORKERS = 4
_DEFAULT_MAX_TASKS_PER_CHILD = 50
_DEFAULT_TASK_TIMEOUT = 180.0

_lock = threading.Lock()
_pool: ProcessPoolExecutor | None = None
_pool_spec: tuple[int, int] | None = None  # (max_workers, max_tasks_per_child)
_pool_generation: int = 0
_active_by_gen: dict[int, int] = {}
_retiring: dict[int, ProcessPoolExecutor] = {}
_hook_registered: bool = False


def _worker_init() -> None:
    """子进程最小化初始化，避免多线程 BLAS 争用与重库加载。"""
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("OMP_NUM_THREADS", "1")


def _extract_pool_settings(cfg: Any) -> tuple[int, int, float]:
    """从配置快照读取 (max_workers, max_tasks_per_child, task_timeout)。"""
    mineru_cfg = getattr(cfg, "mineru", None)
    max_workers = max(1, int(getattr(mineru_cfg, "pymupdf_queue_width", _DEFAULT_MAX_WORKERS) or 1))
    max_tasks_per_child = max(
        1,
        int(getattr(mineru_cfg, "pdf_max_tasks_per_child", _DEFAULT_MAX_TASKS_PER_CHILD) or 1),
    )
    task_timeout = max(
        0.1,
        float(getattr(mineru_cfg, "pdf_task_timeout", _DEFAULT_TASK_TIMEOUT) or _DEFAULT_TASK_TIMEOUT),
    )
    return max_workers, max_tasks_per_child, task_timeout


def _read_current_settings() -> tuple[int, int, float]:
    """延迟读取全局配置，保证模块顶层零业务依赖。"""
    try:
        from utils.config import get_config

        return _extract_pool_settings(get_config())
    except Exception:
        return _DEFAULT_MAX_WORKERS, _DEFAULT_MAX_TASKS_PER_CHILD, _DEFAULT_TASK_TIMEOUT


def _spawn_executor(max_workers: int, max_tasks_per_child: int) -> ProcessPoolExecutor:
    """显式使用 spawn 上下文创建有界且支持子进程轮换的进程池。"""
    ctx = mp.get_context("spawn")
    return ProcessPoolExecutor(
        max_workers=max(1, int(max_workers)),
        mp_context=ctx,
        max_tasks_per_child=max(1, int(max_tasks_per_child)),
        initializer=_worker_init,
    )


def _terminate_executor(executor: ProcessPoolExecutor | None, *, force_kill: bool = False) -> None:
    """安全关闭进程池；force_kill=True 时先终止全部活跃子进程以立即释放失控任务。"""
    if executor is None:
        return
    if force_kill:
        procs_map = getattr(executor, "_processes", None)
        if isinstance(procs_map, dict):
            procs = list(procs_map.values())
        else:
            procs = []
        for proc in procs:
            try:
                if proc.is_alive():
                    proc.terminate()
            except Exception:
                pass
        for proc in procs:
            try:
                if proc.is_alive():
                    proc.join(timeout=0.3)
            except Exception:
                pass
        for proc in procs:
            try:
                if proc.is_alive() and hasattr(proc, "kill"):
                    proc.kill()
            except Exception:
                pass
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception as exc:
        _logger.warning("关闭 PyMuPDF 进程池异常: %s", exc)


def _on_config_swapped(new_cfg: Any) -> None:
    """热更新钩子：容量或轮换阈值变更时立即切换为新池并退休旧池。"""
    global _pool, _pool_spec, _pool_generation
    new_workers, new_max_tasks, _ = _extract_pool_settings(new_cfg)
    new_spec = (new_workers, new_max_tasks)
    pool_to_shutdown: ProcessPoolExecutor | None = None

    with _lock:
        if _pool is None or _pool_spec == new_spec:
            return
        old_pool = _pool
        old_gen = _pool_generation
        old_active = _active_by_gen.get(old_gen, 0)
        _pool = _spawn_executor(*new_spec)
        _pool_spec = new_spec
        _pool_generation += 1
        _active_by_gen[_pool_generation] = 0
        if old_active > 0:
            _retiring[old_gen] = old_pool
        else:
            _active_by_gen.pop(old_gen, None)
            pool_to_shutdown = old_pool

    _logger.info(
        "PyMuPDF 进程池配置热更新，已切换新池: max_workers=%d, max_tasks_per_child=%d",
        new_workers,
        new_max_tasks,
    )
    if pool_to_shutdown is not None:
        _terminate_executor(pool_to_shutdown, force_kill=False)


def register_pdf_pool_config_hook() -> None:
    """幂等注册配置热更新钩子（延迟导入 settings_service）。"""
    global _hook_registered
    with _lock:
        if _hook_registered:
            return
        _hook_registered = True
    try:
        from service.settings_service import register_config_swapped_hook

        register_config_swapped_hook(_on_config_swapped)
    except Exception as exc:
        with _lock:
            _hook_registered = False
        _logger.debug("延迟注册 PyMuPDF 进程池热更新钩子失败: %s", exc)


def _get_or_create_pool_locked(
    desired_spec: tuple[int, int] | None = None,
) -> tuple[ProcessPoolExecutor, int, ProcessPoolExecutor | None]:
    """在持有 _lock 的前提下获取当前池；若参数已变化则切换新池并返回待立即关闭的旧池。"""
    global _pool, _pool_spec, _pool_generation
    spec = desired_spec
    if spec is None:
        workers, max_tasks, _ = _read_current_settings()
        spec = (workers, max_tasks)

    pool_to_shutdown: ProcessPoolExecutor | None = None
    if _pool is not None and _pool_spec != spec:
        old_pool = _pool
        old_gen = _pool_generation
        old_active = _active_by_gen.get(old_gen, 0)
        _pool = _spawn_executor(*spec)
        _pool_spec = spec
        _pool_generation += 1
        _active_by_gen[_pool_generation] = 0
        if old_active > 0:
            _retiring[old_gen] = old_pool
        else:
            _active_by_gen.pop(old_gen, None)
            pool_to_shutdown = old_pool
    elif _pool is None:
        _pool = _spawn_executor(*spec)
        _pool_spec = spec
        _pool_generation += 1
        _active_by_gen[_pool_generation] = 0

    return _pool, _pool_generation, pool_to_shutdown


def get_pdf_pool() -> ProcessPoolExecutor:
    """获取当前常驻 PyMuPDF 进程池（确保与当前配置容量一致）。"""
    register_pdf_pool_config_hook()
    workers, max_tasks, _ = _read_current_settings()
    with _lock:
        pool, _, old_pool = _get_or_create_pool_locked((workers, max_tasks))
    if old_pool is not None:
        _terminate_executor(old_pool, force_kill=False)
    return pool


def get_pdf_pool_max_workers() -> int:
    """返回当前活跃进程池的 max_workers（用于运行监控与测试验证）。"""
    with _lock:
        if _pool is not None:
            return int(getattr(_pool, "_max_workers", 0))
    workers, _, _ = _read_current_settings()
    return workers


def _rebuild_pool(
    expected_generation: int | None = None,
    *,
    force_kill: bool = True,
    reason: str = "manual",
) -> None:
    """按代次安全重建进程池，避免并发超时/崩溃误杀刚新建的新池。"""
    global _pool, _pool_spec, _pool_generation
    workers, max_tasks, _ = _read_current_settings()
    old_pool: ProcessPoolExecutor | None = None
    with _lock:
        if expected_generation is not None and _pool_generation != expected_generation:
            return
        old_pool = _pool
        old_gen = _pool_generation
        _pool = _spawn_executor(workers, max_tasks)
        _pool_spec = (workers, max_tasks)
        _pool_generation += 1
        _active_by_gen[_pool_generation] = 0
        _retiring.pop(old_gen, None)
        _active_by_gen.pop(old_gen, None)

    _logger.warning(
        "已重建 PyMuPDF 隔离进程池: reason=%s, prev_gen=%s, max_workers=%d, max_tasks_per_child=%d",
        reason,
        expected_generation,
        workers,
        max_tasks,
    )
    if old_pool is not None:
        _terminate_executor(old_pool, force_kill=force_kill)


def _acquire_pool_slot() -> tuple[ProcessPoolExecutor, int, float]:
    """获取进程池实例并增加在途引用计数。"""
    register_pdf_pool_config_hook()
    workers, max_tasks, default_timeout = _read_current_settings()
    with _lock:
        pool, gen, old_pool = _get_or_create_pool_locked((workers, max_tasks))
        _active_by_gen[gen] = _active_by_gen.get(gen, 0) + 1
    if old_pool is not None:
        _terminate_executor(old_pool, force_kill=False)
    return pool, gen, default_timeout


def _release_pool_slot(gen: int) -> None:
    """递减代次引用计数；若旧池已退休且无在途任务则回收。"""
    pool_to_shutdown: ProcessPoolExecutor | None = None
    with _lock:
        if gen in _active_by_gen:
            remaining = _active_by_gen[gen] - 1
            if remaining <= 0:
                _active_by_gen.pop(gen, None)
                pool_to_shutdown = _retiring.pop(gen, None)
            else:
                _active_by_gen[gen] = remaining
    if pool_to_shutdown is not None:
        _terminate_executor(pool_to_shutdown, force_kill=False)


def run_pdf_task_sync(
    fn: Callable[..., T],
    *args: Any,
    timeout: float | None = None,
    **kwargs: Any,
) -> T:
    """同步调用入口（供少量历史同步接口如 utils.vl_client.render_pages_to_b64 使用）。"""
    pool, gen, default_timeout = _acquire_pool_slot()
    effective_timeout = float(timeout) if timeout is not None else default_timeout
    try:
        future = pool.submit(fn, *args, **kwargs)
        return future.result(timeout=effective_timeout)
    except TimeoutError:
        _rebuild_pool(gen, force_kill=True, reason="sync_timeout")
        raise TimeoutError(
            f"PDF 子进程任务执行超时（>{effective_timeout}s），已终止并重建进程池"
        ) from None
    except BrokenProcessPool:
        _rebuild_pool(gen, force_kill=True, reason="sync_broken_pool")
        raise
    finally:
        _release_pool_slot(gen)


async def run_pdf_task(
    fn: Callable[..., T],
    *args: Any,
    timeout: float | None = None,
    **kwargs: Any,
) -> T:
    """在隔离进程池中异步执行 PyMuPDF 任务。

    - 超时或子进程崩溃（BrokenProcessPool）时立即强杀旧池并按代次重建新池，
      保证失控子进程真实终止、主 API 进程毫发无损、后续任务立即可用。
    """
    pool, gen, default_timeout = _acquire_pool_slot()
    effective_timeout = float(timeout) if timeout is not None else default_timeout
    loop = asyncio.get_running_loop()
    callable_fn = functools.partial(fn, *args, **kwargs) if kwargs else None
    try:
        if callable_fn is not None:
            fut = loop.run_in_executor(pool, callable_fn)
        else:
            fut = loop.run_in_executor(pool, fn, *args)
        return await asyncio.wait_for(fut, timeout=effective_timeout)
    except TimeoutError:
        _rebuild_pool(gen, force_kill=True, reason="timeout")
        raise TimeoutError(
            f"PDF 子进程任务执行超时（>{effective_timeout}s），已终止并重建进程池"
        ) from None
    except BrokenProcessPool:
        _rebuild_pool(gen, force_kill=True, reason="broken_pool")
        raise
    finally:
        _release_pool_slot(gen)


def shutdown_pdf_pool() -> None:
    """在应用关闭时强制终止并清理全部活跃与退休中的进程池。"""
    global _pool, _pool_spec, _pool_generation
    executors: list[ProcessPoolExecutor] = []
    with _lock:
        if _pool is not None:
            executors.append(_pool)
            _pool = None
        _pool_spec = None
        _pool_generation += 1
        executors.extend(_retiring.values())
        _retiring.clear()
        _active_by_gen.clear()

    for executor in executors:
        _terminate_executor(executor, force_kill=True)


@contextmanager
def resolve_pdf_path(source: bytes | bytearray | memoryview | Path | str) -> Iterator[str]:
    """将 PDF 来源统一转为本地文件路径；兼容旧调用方传 bytes 时落临时文件并在退出时删除。"""
    if isinstance(source, (Path, str)):
        yield str(source)
        return

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="xijuan_pdf_", suffix=".pdf", delete=False) as tmp:
            tmp.write(source)
            tmp_path = tmp.name
        yield tmp_path
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


# ── 纯顶层可 pickle worker 函数（内部延迟导入 fitz / PIL，强关闭句柄） ─────


def _compute_safe_scale(
    base_w: float,
    base_h: float,
    target_scale: float,
    max_pixels: int | None,
) -> float:
    """如果 target_scale 渲染会超过 max_pixels，按比例降到刚好不超。"""
    if max_pixels is not None and (isinstance(max_pixels, bool) or max_pixels <= 0):
        raise ValueError("max_pixels 必须大于 0")
    if max_pixels is None or base_w <= 0 or base_h <= 0:
        return target_scale
    target_pixels = (base_w * target_scale) * (base_h * target_scale)
    if target_pixels <= max_pixels:
        return target_scale
    return (max_pixels / (base_w * base_h)) ** 0.5


def worker_fast_parse(
    pdf_path: str,
    options: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any]] | tuple[str, str, dict[str, Any], list[dict[str, Any]]] | dict[str, Any]:
    """在隔离子进程内执行 PyMuPDF 快速解析。"""
    opts = dict(options or {})
    from service.fast_parse_service import parse_pdf_bytes_fast, parse_pdf_fast_for_pipeline

    if opts.get("full_result"):
        return parse_pdf_bytes_fast(
            str(pdf_path),
            max_parse_pages=opts.get("max_parse_pages"),
            strip_header_footer=opts.get("strip_header_footer", True),
            detect_three_line=opts.get("detect_three_line", True),
            detect_borderless=opts.get("detect_borderless", True),
            include_preview_extras=opts.get("include_preview_extras", True),
            fallback_action=opts.get("fallback_action", "warn_keep"),
        )
    return parse_pdf_fast_for_pipeline(
        str(pdf_path),
        max_parse_pages=opts.get("max_parse_pages"),
        fallback_action=opts.get("fallback_action", "warn_keep"),
        return_page_mapping=bool(opts.get("return_page_mapping", False)),
    )


def worker_get_page_count(pdf_path: str) -> int:
    """在隔离子进程内读取 PDF 总页数，并确保句柄立即关闭。"""
    import fitz

    with fitz.open(str(pdf_path)) as doc:
        return int(len(doc))


def worker_render_pages(
    pdf_path: str,
    pages: Sequence[int],
    max_pixels: int | None = 4_000_000,
    scale: float = 2.0,
    fmt: str = "png",
    *,
    jpeg_quality: int | None = None,
    return_total_pages: bool = False,
    check_bounds: bool = False,
) -> list[str] | tuple[int, list[str]]:
    """在隔离子进程内单次打开 PDF，可选校验页数边界并渲染指定 0-indexed 页列表为 base64。"""
    import fitz

    fmt_lower = (fmt or "png").strip().lower()
    use_jpeg = jpeg_quality is not None or fmt_lower in ("jpg", "jpeg")
    quality = int(jpeg_quality if jpeg_quality is not None else 88)

    with fitz.open(str(pdf_path)) as doc:
        total_pages = int(len(doc))
        page_list = list(pages)
        if check_bounds:
            if any(p < 0 or p >= total_pages for p in page_list):
                raise ValueError(f"请求页码超出 PDF 总页数（共 {total_pages} 页）")

        results: list[str] = []
        for page_idx in page_list:
            page = doc.load_page(page_idx)
            rect = page.rect
            actual_scale = _compute_safe_scale(rect.width, rect.height, scale, max_pixels)
            pix = page.get_pixmap(matrix=fitz.Matrix(actual_scale, actual_scale))

            if not use_jpeg:
                img_bytes = pix.tobytes("png")
            else:
                from PIL import Image

                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality)
                img_bytes = buf.getvalue()

            results.append(base64.b64encode(img_bytes).decode("ascii"))

    if return_total_pages:
        return total_pages, results
    return results


def worker_render_grid(
    pdf_path: str,
    page_batch: Sequence[int],
    cols: int = 3,
    thumb_scale: float = 0.75,
    max_grid_pixels: int | None = 4_000_000,
    padding: int = 30,
) -> str:
    """在隔离子进程内渲染一批缩略图并拼成 cols 列 PNG 网格（受 max_grid_pixels 约束）。"""
    if isinstance(cols, bool) or int(cols) < 1:
        raise ValueError("grid_cols 必须 >= 1")
    if isinstance(thumb_scale, bool) or thumb_scale <= 0:
        raise ValueError("thumb_scale 必须大于 0")
    if isinstance(padding, bool) or padding < 0:
        raise ValueError("padding 必须 >= 0")
    if max_grid_pixels is not None and (isinstance(max_grid_pixels, bool) or max_grid_pixels <= 0):
        raise ValueError("max_pixels 必须大于 0")

    indices = list(page_batch)
    if not indices:
        return ""

    import fitz
    from PIL import Image

    safe_cols = int(cols)
    rows_count = (len(indices) + safe_cols - 1) // safe_cols
    per_cell_max_pixels: int | None = None
    if max_grid_pixels is not None:
        # 渲染每张缩略图时就按单格像素预算限幅，防止 A0/A1 工程图叠加高倍率爆内存。
        per_cell_max_pixels = max(1, int(max_grid_pixels // max(1, rows_count * safe_cols)))

    images: list[Image.Image] = []
    with fitz.open(str(pdf_path)) as doc:
        for page_idx in indices:
            page = doc.load_page(page_idx)
            rect = page.rect
            actual_scale = _compute_safe_scale(
                rect.width, rect.height, thumb_scale, per_cell_max_pixels
            )
            pix = page.get_pixmap(matrix=fitz.Matrix(actual_scale, actual_scale))
            images.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))

    cell_w = max(1, max(img.width for img in images))
    cell_h = max(1, max(img.height for img in images))
    cell_padding = padding
    grid_w = safe_cols * cell_w
    grid_h = rows_count * (cell_h + cell_padding)

    if max_grid_pixels is not None and grid_w * grid_h > max_grid_pixels:
        ratio = (max_grid_pixels / float(grid_w * grid_h)) ** 0.5
        cell_w = max(1, int(cell_w * ratio))
        cell_h = max(1, int(cell_h * ratio))
        cell_padding = int(cell_padding * ratio) if padding > 0 else 0
        grid_w = safe_cols * cell_w
        grid_h = rows_count * (cell_h + cell_padding)
        if grid_w * grid_h > max_grid_pixels:
            cell_padding = 0
            grid_h = rows_count * cell_h
            if grid_w * grid_h > max_grid_pixels:
                ratio2 = (max_grid_pixels / float(grid_w * grid_h)) ** 0.5
                cell_w = max(1, int(cell_w * ratio2))
                cell_h = max(1, int(cell_h * ratio2))
                grid_w = safe_cols * cell_w
                grid_h = rows_count * cell_h

    grid = Image.new("RGB", (grid_w, grid_h), "white")
    for i, img in enumerate(images):
        row, col = divmod(i, safe_cols)
        tile = img
        if img.width > cell_w or img.height > cell_h:
            tile_ratio = min(cell_w / float(img.width), cell_h / float(img.height))
            new_w = max(1, int(img.width * tile_ratio))
            new_h = max(1, int(img.height * tile_ratio))
            tile = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        grid.paste(tile, (col * cell_w, row * (cell_h + cell_padding) + cell_padding))

    buf = io.BytesIO()
    grid.save(buf, format="PNG", compress_level=1)
    return base64.b64encode(buf.getvalue()).decode("ascii")
