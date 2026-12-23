"""VL 视觉模型客户端：HTTP 调用、全局并发治理、PDF 渲染工具。"""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from typing import Any, Optional

import httpx
from loguru import logger
from PIL import Image

from utils.concurrency import get_limiter
from utils.config import get_config, merge_extra_params
from utils.http_pool import build_httpx_timeout, compute_retry_delay, get_model_client
from utils.model_config import metric_extra_params, model_override, resolve_model_config
from utils.empty_retry import is_empty_retry_active, retry_temperature
from utils.pdf_process_pool import resolve_pdf_path, run_pdf_task_sync, worker_render_pages
from utils.token_usage import (
    estimate_multimodal_messages_tokens,
    has_complete_usage,
    has_token_usage_scope,
    record_token_usage,
)
from utils.tokenizer import count_tokens, encoding_name_for


_PROJECT_ROOT = Path(__file__).resolve().parent.parent


class VLAPIError(RuntimeError):
    """VL API 调用最终失败（重试耗尽 / 4xx 非 429）。"""


# 兼容旧测试/外部代码的符号；实际 limiter 由 utils.concurrency registry 管理。
_global_sem: asyncio.Semaphore | None = None


def _get_global_sem() -> asyncio.Semaphore:
    return get_limiter("global_vl", get_config().concurrency.global_vl)


async def vl_chat(
    messages: list[dict[str, Any]],
    *,
    max_tokens: Optional[int] = None,
    extra_params: Optional[dict[str, Any]] = None,
    max_retries: int = 3,
) -> dict[str, Any]:
    """调用 VL 模型的 OpenAI 兼容 chat/completions 接口。

    返回原始 JSON dict，调用方自己解 choices/usage。

    重试：max_retries 次指数退避（1s/2s/4s）；4xx（除 429）直接抛 VLAPIError。
    全局并发限：concurrency.global_vl。
    """
    base_config = get_config()
    cfg = resolve_model_config(base_config).vl_model

    params = merge_extra_params(
        base_config.vl_model.extra_params,
        model_override("vl_model", "extra_params"),
        metric_extra_params("extraction"),
        metric_extra_params("vl_model"),
        extra_params,
    )

    payload: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "temperature": cfg.temperature,
        "max_tokens": max_tokens or cfg.max_tokens,
    }
    payload.update(params)
    if is_empty_retry_active():
        payload["temperature"] = retry_temperature(payload["temperature"])

    headers = {"Content-Type": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = f"Bearer {cfg.api_key}"
    url = f"{cfg.base_url.rstrip('/')}/chat/completions"

    sem = _get_global_sem()
    client = get_model_client()
    req_timeout = build_httpx_timeout(cfg.timeout)
    last_exc: Exception | None = None

    for attempt in range(max_retries):
        try:
            async with sem.context({"stage": "vl_request", "model": cfg.model}):
                resp = await client.post(
                    url, json=payload, headers=headers, timeout=req_timeout
                )
            # 释放视觉并发槽位后再做响应校验、JSON 解析与 token 估算。
            resp.raise_for_status()
            data = resp.json()
            message = ((data.get("choices") or [{}])[0].get("message") or {})
            content = message.get("content") or ""
            if isinstance(content, list):
                content = "".join(
                    str(part.get("text") or "") for part in content
                    if isinstance(part, dict)
                )
            if has_token_usage_scope():
                usage = data.get("usage")
                if has_complete_usage(usage):
                    record_token_usage("vl", usage)
                else:
                    encoding_name = encoding_name_for(base_config)
                    record_token_usage(
                        "vl", usage,
                        estimated_prompt_tokens=estimate_multimodal_messages_tokens(messages, encoding_name),
                        estimated_completion_tokens=count_tokens(str(content), encoding_name),
                    )
            return data
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response else None
            if status is not None and 400 <= status < 500 and status != 429:
                raise VLAPIError(f"VL API {status}: {e}") from e
            last_exc = e
            if attempt + 1 == max_retries:
                raise VLAPIError(f"VL API 重试 {max_retries} 次仍失败: {e}") from e
            retry_after = e.response.headers.get("retry-after") if e.response is not None else None
            wait = compute_retry_delay(attempt, retry_after)
            logger.warning(
                "vl_chat HTTP {} 第 {}/{} 次重试，{:.2f}s 后",
                status,
                attempt + 1,
                max_retries,
                wait,
            )
            await asyncio.sleep(wait)
        except httpx.RequestError as e:
            last_exc = e
            if attempt + 1 == max_retries:
                raise VLAPIError(f"VL API 网络错误重试 {max_retries} 次: {e}") from e
            wait = compute_retry_delay(attempt)
            logger.warning(
                "vl_chat RequestError 第 {}/{} 次重试，{:.2f}s 后: {}",
                attempt + 1,
                max_retries,
                wait,
                e,
            )
            await asyncio.sleep(wait)

    raise VLAPIError(f"vl_chat 重试耗尽: {last_exc}")


def _get_pdf_storage_dir() -> Path:
    """按 vl_model.pdf_storage_dir 配置返回绝对路径目录。"""
    cfg = get_config().vl_model
    p = Path(cfg.pdf_storage_dir)
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    return p


def pdf_path(file_id: str) -> Path:
    """返回 {pdf_storage_dir}/{file_id}.pdf 的绝对路径（不保证文件存在）。"""
    return _get_pdf_storage_dir() / f"{file_id}.pdf"


def parse_page_range(page_range: str, total_pages: int) -> list[int]:
    """解析 "1-2,5" / "all" 这类字符串为 0-indexed 页码列表。"""
    if not page_range:
        return []
    if page_range == "all":
        return list(range(total_pages))
    pages: list[int] = []
    for part in page_range.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start_s, end_s = part.split("-", 1)
            pages.extend(range(int(start_s) - 1, int(end_s)))
        else:
            pages.append(int(part) - 1)
    return [p for p in pages if 0 <= p < total_pages]


def resolve_target_pages(
    page_range: str, total_pages: int, max_pages: int | None = None
) -> tuple[list[int], bool]:
    """把 page_range 配置收敛为最终要看的 0-indexed 目标页列表。

    三种 VL 方法共用的唯一入口：解析 → 去重升序 → 按 max_pages 截前 N 页。
    去重是必要的：parse_page_range("5-7,6") 会返回 [4,5,6,5]，直接拿去渲染
    等于同一页塞两张图白烧 token。

    Args:
        page_range: "all" / "1-3,5" 等；空串解析为空列表。
        total_pages: 文档总页数，用于越界过滤与 "all" 展开。
        max_pages: 候选页上限；None / 0 / 负数均视为不限制。

    Returns:
        (pages_0idx, capped)。capped 表示是否因 max_pages 被截断。
    """
    pages = sorted(set(parse_page_range(page_range, total_pages)))
    if max_pages and max_pages > 0 and len(pages) > max_pages:
        return pages[:max_pages], True
    return pages, False


def _compute_safe_scale(
    base_w: float, base_h: float, target_scale: float, max_pixels: int | None
) -> float:
    """如果 target_scale 渲染会超 max_pixels，按比例降到刚好不超。"""
    if max_pixels is not None:
        if isinstance(max_pixels, bool) or max_pixels <= 0:
            raise ValueError("max_pixels 必须大于 0")
    if max_pixels is None or base_w <= 0 or base_h <= 0:
        return target_scale
    target_pixels = (base_w * target_scale) * (base_h * target_scale)
    if target_pixels <= max_pixels:
        return target_scale
    return (max_pixels / (base_w * base_h)) ** 0.5


def render_pages_to_b64(
    file_bytes: bytes | Path | str,
    pages: list[int],
    *,
    scale: float = 2.0,
    max_pixels: int | None = None,
    jpeg_quality: int | None = None,
) -> list[str]:
    """渲染指定页为 base64 字符串列表（经隔离进程池执行）。

    - jpeg_quality=None：输出 PNG（推荐用于含文字 PDF）
    - jpeg_quality 给数值：输出 JPEG（仅彩色扫描件用，省体积）
    """
    fmt = "jpeg" if jpeg_quality is not None else "png"
    with resolve_pdf_path(file_bytes) as pdf_path_str:
        return run_pdf_task_sync(
            worker_render_pages,
            pdf_path_str,
            list(pages),
            max_pixels,
            scale,
            fmt,
            jpeg_quality=jpeg_quality,
        )


def render_thumbnail(
    doc: Any,
    page_idx: int,
    *,
    scale: float = 0.75,
    max_pixels: int | None = 4_000_000,
) -> Image.Image:
    """渲染单页为受 max_pixels 约束的低清 PIL Image（保留供单元测试兼容性调用）。"""
    import fitz

    if isinstance(scale, bool) or scale <= 0:
        raise ValueError("scale 必须大于 0")
    page = doc.load_page(page_idx)
    rect = page.rect
    actual_scale = _compute_safe_scale(rect.width, rect.height, scale, max_pixels)
    pix = page.get_pixmap(matrix=fitz.Matrix(actual_scale, actual_scale))
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if max_pixels is not None and img.width * img.height > max_pixels:
        # fitz 对像素尺寸向上取整，可能略超 max_pixels，在此精确限幅。
        ratio = (max_pixels / float(img.width * img.height)) ** 0.5
        new_w = max(1, int(img.width * ratio))
        new_h = max(1, int(img.height * ratio))
        while new_w * new_h > max_pixels and (new_w > 1 or new_h > 1):
            if new_w >= new_h and new_w > 1:
                new_w -= 1
            elif new_h > 1:
                new_h -= 1
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    return img


def render_hires(
    doc: Any,
    page_idx: int,
    *,
    scale: float = 2.0,
    max_pixels: int | None = None,
) -> str:
    """渲染单页为高清 base64 PNG（保留供单元测试兼容性调用）。"""
    import fitz

    page = doc.load_page(page_idx)
    rect = page.rect
    actual_scale = _compute_safe_scale(rect.width, rect.height, scale, max_pixels)
    pix = page.get_pixmap(matrix=fitz.Matrix(actual_scale, actual_scale))
    return base64.b64encode(pix.tobytes("png")).decode("ascii")


def make_grid_image(
    images: list[Image.Image],
    *,
    cols: int = 3,
    padding: int = 30,
    max_pixels: int | None = 4_000_000,
) -> str:
    """把多张缩略图拼成 cols 列的网格 PNG（受 max_pixels 总像素上限约束），返回 base64。"""
    if isinstance(cols, bool) or cols < 1:
        raise ValueError("cols 必须 >= 1")
    if isinstance(padding, bool) or padding < 0:
        raise ValueError("padding 必须 >= 0")
    if max_pixels is not None and (isinstance(max_pixels, bool) or max_pixels <= 0):
        raise ValueError("max_pixels 必须大于 0")
    if not images:
        return ""
    rows_count = (len(images) + cols - 1) // cols
    cell_w = max(1, max(img.width for img in images))
    cell_h = max(1, max(img.height for img in images))
    cell_padding = padding
    grid_w = cols * cell_w
    grid_h = rows_count * (cell_h + cell_padding)

    # 在分配网格画布前先按 max_pixels 等比缩小单元格，避免先创建巨图导致 OOM。
    if max_pixels is not None and grid_w * grid_h > max_pixels:
        ratio = (max_pixels / float(grid_w * grid_h)) ** 0.5
        cell_w = max(1, int(cell_w * ratio))
        cell_h = max(1, int(cell_h * ratio))
        cell_padding = int(cell_padding * ratio) if padding > 0 else 0
        grid_w = cols * cell_w
        grid_h = rows_count * (cell_h + cell_padding)
        if grid_w * grid_h > max_pixels:
            # 处理 int() 取整边界，确保画布总像素严格 <= max_pixels。
            cell_padding = 0
            grid_h = rows_count * cell_h
            if grid_w * grid_h > max_pixels:
                ratio2 = (max_pixels / float(grid_w * grid_h)) ** 0.5
                cell_w = max(1, int(cell_w * ratio2))
                cell_h = max(1, int(cell_h * ratio2))
                grid_w = cols * cell_w
                grid_h = rows_count * cell_h

    grid = Image.new("RGB", (grid_w, grid_h), "white")
    for i, img in enumerate(images):
        row, col = divmod(i, cols)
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
