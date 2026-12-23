"""vl_model：标准全量 VL 抽取（指定页一次性塞给 VL）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

from service.vl_service._common import (
    append_reason_first_output_instruction,
    build_image_messages,
    parse_vl_json_response,
)
from utils.empty_retry import (
    MAX_VL_EMPTY_RETRY_COUNT,
    mark_retry_failure,
    run_with_empty_retry,
)
from utils.pdf_process_pool import (
    resolve_pdf_path,
    run_pdf_task,
    worker_get_page_count,
    worker_render_pages,
)
from utils.vl_client import resolve_target_pages, vl_chat


DEFAULT_MAX_PAGES = 30
MAX_ALLOWED_PAGES = 100


def _validate_model_params(
    *,
    max_pages: int | None,
    max_pixels: int | None,
) -> tuple[int, int | None]:
    if max_pages is None:
        effective_max_pages = DEFAULT_MAX_PAGES
    else:
        if isinstance(max_pages, bool) or not isinstance(max_pages, int):
            raise ValueError("vl_config.max_pages 必须是整数")
        if max_pages < 1:
            raise ValueError(
                "vl_config.max_pages 必须 >= 1；如需处理大文档请改用 vl_locate 或指定 page_range"
            )
        if max_pages > MAX_ALLOWED_PAGES:
            raise ValueError(
                f"vl_config.max_pages 不能超过 {MAX_ALLOWED_PAGES}；"
                "如需扫描更多页面请改用 vl_locate 或指定 page_range"
            )
        effective_max_pages = max_pages

    checked_max_pixels: int | None = None
    if max_pixels is not None:
        if isinstance(max_pixels, bool) or not isinstance(max_pixels, int) or max_pixels <= 0:
            raise ValueError("vl_config.max_pixels 必须大于 0")
        checked_max_pixels = max_pixels

    return effective_max_pages, checked_max_pixels


async def vl_model_extract(
    file_bytes: bytes | Path | str,
    vl_extract_prompt: str,
    vl_system_prompt: str | None,
    *,
    page_range: str = "all",
    max_pages: int | None = None,
    max_pixels: int = 4_000_000,
    capture_final_prompt: bool = False,
    empty_retry_count: int = 0,
) -> tuple[str, str, dict[str, Any]]:
    """VL 全量抽取：渲染 page_range 页 → 一次调 VL → 先产出 reason 再产出 value。

    Args:
        file_bytes: PDF 本地路径（推荐，零拷贝）或 PDF 二进制（兼容旧调用方）。
        vl_extract_prompt: 用户配置的最终提示词，实际发送时固定要求 VL 输出 {reason, value}。
        vl_system_prompt: 可选系统提示。
        page_range: "all" / "1-3,5" 等。
        max_pages: 候选页上限；缺省按 DEFAULT_MAX_PAGES（30）封顶，最大允许 100。
        max_pixels: 单图像素上限。

    Returns:
        (value, reason, source_refs) — source_refs 是
        {method, total_pages, key_pages, target_pages, pages_capped, max_pages, vl_total_tokens}。
    """
    effective_max_pages, max_pixels = _validate_model_params(
        max_pages=max_pages,
        max_pixels=max_pixels,
    )

    with resolve_pdf_path(file_bytes) as pdf_path_str:
        total_pages = await run_pdf_task(worker_get_page_count, pdf_path_str)

        pages_0idx, capped = resolve_target_pages(page_range, total_pages, effective_max_pages)
        if capped:
            logger.warning(
                "vl_model 候选页数超过上限 max_pages={}（总页数={}），已截断为前 {} 页；"
                "如需处理更多页面请改用 vl_locate 或指定 page_range",
                effective_max_pages,
                total_pages,
                len(pages_0idx),
            )
        pages_1idx = [p + 1 for p in pages_0idx]
        refs: dict[str, Any] = {
            "method": "vl_model",
            "total_pages": total_pages,
            "key_pages": pages_1idx,
            "target_pages": pages_1idx,
            "pages_capped": capped,
            "max_pages": effective_max_pages,
            "vl_total_tokens": 0,
        }

        if not pages_0idx:
            # 调试调用需要明确知道没有发生最终模型调用，避免路由伪造 prompt。
            if capture_final_prompt:
                refs["final_prompt"] = ""
            return "", "", refs

        b64_images = await run_pdf_task(
            worker_render_pages,
            pdf_path_str,
            pages_0idx,
            max_pixels,
            2.0,
            "png",
        )

    final_prompt = append_reason_first_output_instruction(vl_extract_prompt)
    if capture_final_prompt:
        refs["final_prompt"] = final_prompt
    messages = build_image_messages(
        prompt=final_prompt,
        b64_images=b64_images,
        system_prompt=vl_system_prompt,
    )
    del b64_images

    # 仅对最终 VL 推理及 JSON 解析做空值重试，不重跑 PDF 页图渲染。
    async def _infer_once() -> tuple[str, str]:
        try:
            resp = await vl_chat(messages)
        except Exception:
            mark_retry_failure()
            raise
        raw = (resp.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        usage = resp.get("usage") or {}
        refs["vl_total_tokens"] += usage.get("total_tokens", 0)
        return parse_vl_json_response(raw)

    try:
        value, reason = await run_with_empty_retry(
            None,
            _infer_once,
            budget_override=empty_retry_count,
            max_retries=MAX_VL_EMPTY_RETRY_COUNT,
            timeout_fallback=lambda: ("", "VL 空值重试超过总超时预算"),
        )
    finally:
        messages = None
    return value, reason, refs
