"""vl_locate：缩略图并行定位 + 关键页高清提取。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Awaitable, Callable

from loguru import logger

from service.vl_service._common import (
    append_reason_first_output_instruction,
    build_image_messages,
    parse_vl_json_response,
    strip_think_tags,
)
from service.vl_service._defaults import DEFAULT_LOCATE_PROMPT
from utils.empty_retry import (
    MAX_VL_EMPTY_RETRY_COUNT,
    mark_retry_failure,
    run_with_empty_retry,
)
from utils.pdf_process_pool import (
    resolve_pdf_path,
    run_pdf_task,
    worker_get_page_count,
    worker_render_grid,
    worker_render_pages,
)
from utils.vl_client import resolve_target_pages, vl_chat


async def vl_locate_extract(
    file_bytes: bytes | Path | str,
    vl_extract_prompt: str,
    vl_system_prompt: str | None,
    *,
    field_hints: str,
    page_range: str = "all",
    max_pages: int | None = None,
    grid_pages: int = 6,
    grid_cols: int = 3,
    max_concurrent: int = 20,
    thumb_scale: float = 0.75,
    key_pages_limit: int = 6,
    fallback_pages: int = 3,
    max_pixels: int = 4_000_000,
    locate_prompt_template: str | None = None,
    progress_cb: Callable[[dict], Awaitable[None]] | None = None,
    capture_final_prompt: bool = False,
    empty_retry_count: int = 0,
) -> tuple[str, str, dict[str, Any]]:
    """两轮 VL 抽取：缩略图网格并行定位 → 关键页高清提取。

    page_range / max_pages 限定**定位阶段**的候选页；key_pages_limit 限定
    定位**之后**进入高清提取的页数。两者是不同阶段的约束，互不替代。
    """
    with resolve_pdf_path(file_bytes) as pdf_path_str:
        total_pages = await run_pdf_task(worker_get_page_count, pdf_path_str)

        target_pages, capped = resolve_target_pages(page_range, total_pages, max_pages)

        refs: dict[str, Any] = {
            "method": "vl_locate",
            "total_pages": total_pages,
            "key_pages": [],
            "target_pages": [p + 1 for p in target_pages],
            "pages_capped": capped,
            "vl_total_tokens": 0,
        }

        if total_pages == 0 or not target_pages:
            # 调试调用需要明确知道没有发生最终模型调用，避免路由伪造 prompt。
            if capture_final_prompt:
                refs["final_prompt"] = ""
            return "", "", refs

        template = locate_prompt_template or DEFAULT_LOCATE_PROMPT
        grid_rows = (grid_pages + grid_cols - 1) // grid_cols
        grid_batches = [
            target_pages[batch_start : batch_start + grid_pages]
            for batch_start in range(0, len(target_pages), grid_pages)
        ]
        total_grids = len(grid_batches)
        sem = asyncio.Semaphore(max(1, int(max_concurrent)))

        async def scan_grid(grid_idx: int, page_indices: list[int]) -> tuple[list[int], int]:
            page_labels = ", ".join(str(idx + 1) for idx in page_indices)
            position_lines = []
            for i, idx in enumerate(page_indices):
                row, col = divmod(i, grid_cols)
                position_lines.append(f"第{row+1}行第{col+1}列=第{idx+1}页")
            position_map = "；".join(position_lines)

            prompt = template.format(
                field_hints=field_hints,
                page_labels=page_labels,
                position_map=position_map,
                grid_rows=grid_rows,
                grid_cols=grid_cols,
            )

            try:
                async with sem:
                    b64 = await run_pdf_task(
                        worker_render_grid,
                        pdf_path_str,
                        page_indices,
                        grid_cols,
                        thumb_scale,
                        max_pixels,
                    )
                    messages = build_image_messages(
                        prompt=prompt, b64_images=[b64], system_prompt=vl_system_prompt
                    )
                    resp = await vl_chat(messages, max_tokens=512)
            except Exception as e:
                logger.warning("vl_locate 网格 {} 调用失败: {}", grid_idx + 1, e)
                return [], 0

            raw = (resp.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
            raw = strip_think_tags(raw)
            usage = resp.get("usage") or {}
            tokens = usage.get("total_tokens", 0)

            valid_set = {idx + 1 for idx in page_indices}
            found: list[int] = []
            try:
                s, e_idx = raw.find("{"), raw.rfind("}")
                if s != -1 and e_idx != -1:
                    obj = json.loads(raw[s : e_idx + 1])
                    raw_pages = [int(p) for p in obj.get("found_pages", [])]
                    found = [p for p in raw_pages if p in valid_set]
            except (json.JSONDecodeError, ValueError, TypeError):
                pass

            if progress_cb:
                await progress_cb({
                    "phase": "locate",
                    "grid_idx": grid_idx + 1,
                    "total_grids": total_grids,
                    "page_labels": page_labels,
                    "found_pages": found,
                })

            return [p - 1 for p in found], tokens

        tasks = [scan_grid(i, pages) for i, pages in enumerate(grid_batches)]
        results = await asyncio.gather(*tasks)
        for _, tokens in results:
            refs["vl_total_tokens"] += tokens

        key_pages_0idx = sorted(
            {p for found_0idx, _ in results for p in found_0idx if 0 <= p < total_pages}
        )
        if len(key_pages_0idx) > key_pages_limit:
            key_pages_0idx = key_pages_0idx[:key_pages_limit]

        if not key_pages_0idx:
            key_pages_0idx = target_pages[:fallback_pages]

        refs["key_pages"] = [p + 1 for p in key_pages_0idx]

        if progress_cb:
            await progress_cb({
                "phase": "extract",
                "key_pages": refs["key_pages"],
            })

        # 第二轮：关键页高清提取
        b64_hires = await run_pdf_task(
            worker_render_pages,
            pdf_path_str,
            key_pages_0idx,
            max_pixels,
            2.0,
            "png",
        )

    final_prompt = append_reason_first_output_instruction(vl_extract_prompt)
    if capture_final_prompt:
        refs["final_prompt"] = final_prompt
    extract_messages = build_image_messages(
        prompt=final_prompt,
        b64_images=b64_hires,
        system_prompt=vl_system_prompt,
    )
    # 仅对最终关键页 VL 推理做空值重试，不重跑缩略图网格定位与高清渲染。
    async def _infer_once() -> tuple[str, str]:
        try:
            resp = await vl_chat(extract_messages)
        except Exception:
            mark_retry_failure()
            raise
        raw = (resp.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        raw = strip_think_tags(raw)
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
