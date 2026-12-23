"""vl_model：标准全量 VL 抽取（指定页一次性塞给 VL）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
        max_pages: 候选页上限；None/0 表示不限。
        max_pixels: 单图像素上限。

    Returns:
        (value, reason, source_refs) — source_refs 是
        {method, total_pages, key_pages, target_pages, pages_capped, vl_total_tokens}。
    """
    with resolve_pdf_path(file_bytes) as pdf_path_str:
        total_pages = await run_pdf_task(worker_get_page_count, pdf_path_str)

        pages_0idx, capped = resolve_target_pages(page_range, total_pages, max_pages)
        pages_1idx = [p + 1 for p in pages_0idx]
        refs: dict[str, Any] = {
            "method": "vl_model",
            "total_pages": total_pages,
            "key_pages": pages_1idx,
            "target_pages": pages_1idx,
            "pages_capped": capped,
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

    value, reason = await run_with_empty_retry(
        None,
        _infer_once,
        budget_override=empty_retry_count,
        max_retries=MAX_VL_EMPTY_RETRY_COUNT,
        timeout_fallback=lambda: ("", "VL 空值重试超过总超时预算"),
    )
    return value, reason, refs
