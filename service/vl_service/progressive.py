"""vl_progressive：逐批扫描 + 伪历史累积 + 最终文本聚合。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable

from loguru import logger

from service.vl_service._common import (
    append_reason_first_output_instruction,
    build_image_messages,
    parse_vl_json_response,
)
from service.vl_service._defaults import DEFAULT_BATCH_PROMPT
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
from utils.tokenizer import count_tokens, truncate_text_to_tokens
from utils.vl_client import resolve_target_pages, vl_chat


_NO_INFO_KEYWORD = "无相关信息"
DEFAULT_MAX_BATCHES = 60
MAX_ALLOWED_BATCHES = 200
MAX_HISTORY_TOKENS = 12_000
_TRIM_NOTICE = "...（早期摘要已按 token 上限滚动裁剪）"


def _validate_progressive_params(
    *,
    batch_size: Any,
    max_batches: Any,
    max_pixels: Any,
    max_pages: Any,
    max_history_tokens: Any,
) -> tuple[int, int, int | None, int | None, int]:
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("vl_config.batch_size 必须 >= 1")
    if batch_size > 10:
        raise ValueError("vl_config.batch_size 不能超过 10")

    if max_batches is None:
        effective_max_batches = DEFAULT_MAX_BATCHES
    else:
        if isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1:
            raise ValueError("vl_config.max_batches 必须 >= 1")
        if max_batches > MAX_ALLOWED_BATCHES:
            raise ValueError(
                f"vl_config.max_batches 不能超过 {MAX_ALLOWED_BATCHES}；"
                "如需扫描超大文档请调大 batch_size 或改用 vl_locate"
            )
        effective_max_batches = max_batches

    checked_max_pixels: int | None = None
    if max_pixels is not None:
        if isinstance(max_pixels, bool) or not isinstance(max_pixels, int) or max_pixels <= 0:
            raise ValueError("vl_config.max_pixels 必须大于 0")
        checked_max_pixels = max_pixels

    checked_max_pages: int | None = None
    if max_pages is not None:
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1:
            raise ValueError("vl_config.max_pages 必须 >= 1")
        checked_max_pages = max_pages

    if (
        isinstance(max_history_tokens, bool)
        or not isinstance(max_history_tokens, int)
        or max_history_tokens < 1
    ):
        raise ValueError("max_history_tokens 必须 >= 1")

    return batch_size, effective_max_batches, checked_max_pixels, checked_max_pages, max_history_tokens


def _trim_accumulated_history(
    accumulated: list[str],
    max_tokens: int,
    *,
    already_trimmed: bool = False,
) -> tuple[str, bool]:
    """按 token 上限滚动裁剪累积历史，优先保留最新条目并原地瘦身列表。"""
    if not accumulated:
        return "", already_trimmed

    notice_prefix = f"{_TRIM_NOTICE}\n"
    full_text = "\n".join(accumulated)
    candidate = f"{notice_prefix}{full_text}" if already_trimmed else full_text
    if count_tokens(candidate) <= max_tokens:
        return candidate, already_trimmed

    notice_tokens = count_tokens(notice_prefix)
    budget = max(1, max_tokens - notice_tokens)

    kept_rev: list[str] = []
    for entry in reversed(accumulated):
        trial_rev = [*kept_rev, entry]
        trial_text = "\n".join(reversed(trial_rev))
        if count_tokens(trial_text) <= budget:
            kept_rev.append(entry)
        else:
            break

    if kept_rev:
        kept = list(reversed(kept_rev))
        accumulated[:] = kept
        trimmed_text = f"{notice_prefix}" + "\n".join(kept)
        if count_tokens(trimmed_text) <= max_tokens:
            return trimmed_text, True

    # 即使最新单条也超预算时，截断最新一条尾部，确保严格 <= max_tokens。
    latest = accumulated[-1]
    if max_tokens <= notice_tokens:
        clipped = truncate_text_to_tokens(latest, max_tokens, side="end")
        accumulated[:] = [clipped] if clipped else []
        return clipped, True

    clipped_latest = truncate_text_to_tokens(latest, budget, side="end")
    accumulated[:] = [clipped_latest] if clipped_latest else []
    trimmed_text = f"{notice_prefix}{clipped_latest}" if clipped_latest else _TRIM_NOTICE
    if count_tokens(trimmed_text) > max_tokens:
        trimmed_text = truncate_text_to_tokens(trimmed_text, max_tokens, side="end")
    return trimmed_text, True


def _format_page_label(pages_0idx: list[int]) -> str:
    """批次页码 → 中文标注。连续用区间，不连续用逗号列举。

    限页后批次可能不连续（例如只扫第 3、9 页），标注必须如实反映，
    否则累积摘要里的页码引用会指错页。
    """
    nums = [p + 1 for p in pages_0idx]
    if len(nums) == 1:
        return f"第{nums[0]}页"
    if nums[-1] - nums[0] + 1 == len(nums):
        return f"第{nums[0]}-{nums[-1]}页"
    return "第" + ",".join(str(n) for n in nums) + "页"


async def vl_progressive_extract(
    file_bytes: bytes | Path | str,
    vl_extract_prompt: str,
    vl_system_prompt: str | None,
    *,
    field_hints: str,
    page_range: str = "all",
    max_pages: int | None = None,
    batch_size: int = 2,
    max_batches: int | None = DEFAULT_MAX_BATCHES,
    max_pixels: int = 4_000_000,
    max_history_tokens: int = MAX_HISTORY_TOKENS,
    batch_prompt_template: str | None = None,
    progress_cb: Callable[[dict], Awaitable[None]] | None = None,
    capture_final_prompt: bool = False,
    empty_retry_count: int = 0,
) -> tuple[str, str, dict[str, Any]]:
    """VL 逐批扫描 + 最后一次文本聚合。

    每批：渲染 batch_size 页，VL 自判相关性，输出摘要或"无相关信息"。
    累积历史按 max_history_tokens（默认 ~12k tokens）滚动裁剪，防止 O(B^2) 膨胀。
    最后：用纯文本（无图）调一次 VL，把累积摘要 + vl_extract_prompt 合并，先产出 reason 再产出 value。

    page_range / max_pages 限定扫描范围；max_batches 限定最大批次数（默认 60，上限 200）。
    capture_final_prompt 仅供调试使用：将真实聚合 prompt 放入 refs；无相关摘要时为空串。
    """
    (
        batch_size,
        effective_max_batches,
        max_pixels,
        max_pages,
        max_history_tokens,
    ) = _validate_progressive_params(
        batch_size=batch_size,
        max_batches=max_batches,
        max_pixels=max_pixels,
        max_pages=max_pages,
        max_history_tokens=max_history_tokens,
    )

    with resolve_pdf_path(file_bytes) as pdf_path_str:
        total_pages = await run_pdf_task(worker_get_page_count, pdf_path_str)

        target_pages, capped = resolve_target_pages(page_range, total_pages, max_pages)

        refs: dict[str, Any] = {
            "method": "vl_progressive",
            "total_pages": total_pages,
            "key_pages": None,
            "target_pages": [p + 1 for p in target_pages],
            "pages_capped": capped,
            "batches_capped": False,
            "max_batches": effective_max_batches,
            "history_trimmed": False,
            "batches_with_info": 0,
            "vl_total_tokens": 0,
        }

        if total_pages == 0 or not target_pages:
            if capture_final_prompt:
                refs["final_prompt"] = ""
            return "", "", refs

        template = batch_prompt_template or DEFAULT_BATCH_PROMPT
        accumulated: list[str] = []
        history_trimmed = False

        # 全文扫描时 scan_scope 为空串，提示词与限页前完全一致
        scan_scope = (
            ""
            if len(target_pages) == total_pages
            else "本次仅扫描第 {} 页，共 {} 页".format(
                ",".join(str(p + 1) for p in target_pages), len(target_pages)
            )
        )
        all_batches = [
            target_pages[batch_start : batch_start + batch_size]
            for batch_start in range(0, len(target_pages), batch_size)
        ]
        if len(all_batches) > effective_max_batches:
            logger.warning(
                "vl_progressive 批次数 {} 超过上限 max_batches={}，已截断为前 {} 批；"
                "如需扫描更大范围请调大 batch_size 或改用 vl_locate",
                len(all_batches),
                effective_max_batches,
                effective_max_batches,
            )
            batches = all_batches[:effective_max_batches]
            refs["batches_capped"] = True
        else:
            batches = all_batches
        total_batches = len(batches)

        for batch_index, batch_pages in enumerate(batches):
            b64_images = await run_pdf_task(
                worker_render_pages,
                pdf_path_str,
                batch_pages,
                max_pixels,
                2.0,
                "png",
            )

            page_label = _format_page_label(batch_pages)

            history_text, history_trimmed = _trim_accumulated_history(
                accumulated, max_history_tokens, already_trimmed=history_trimmed
            )
            history = (
                "【已扫描页面的累积信息】：\n" + history_text + "\n\n"
                if history_text
                else ""
            )

            # scan_scope 是新增占位符：老的自定义模板不含它，str.format() 对
            # 模板未用到的 kwargs 是宽容的，因此不会报错
            prompt = template.format(
                history=history,
                field_hints=field_hints,
                page_label=page_label,
                total_pages=total_pages,
                scan_scope=scan_scope,
            )

            messages = None
            try:
                messages = build_image_messages(
                    prompt=prompt, b64_images=b64_images, system_prompt=vl_system_prompt
                )
                resp = await vl_chat(messages)
            finally:
                del b64_images
                messages = None
            raw = (resp.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
            usage = resp.get("usage") or {}
            refs["vl_total_tokens"] += usage.get("total_tokens", 0)

            has_info = _NO_INFO_KEYWORD not in raw[:20]
            if has_info and raw:
                accumulated.append(f"- {page_label}：{raw}")
                refs["batches_with_info"] += 1

            if progress_cb:
                await progress_cb({
                    "page_label": page_label,
                    "has_info": has_info,
                    "summary_preview": raw[:100] if has_info else "",
                    "batch_index": batch_index,
                    "total_batches": total_batches,
                })

    # 最终聚合（文本无图）
    if not accumulated:
        if capture_final_prompt:
            refs["final_prompt"] = ""
        return "", "文档全程无相关信息", refs

    accumulated_text, history_trimmed = _trim_accumulated_history(
        accumulated, max_history_tokens, already_trimmed=history_trimmed
    )
    refs["history_trimmed"] = history_trimmed
    final_prompt = (
        f"以下是逐页扫描得到的累积信息：\n{accumulated_text}\n\n"
        f"{append_reason_first_output_instruction(vl_extract_prompt)}"
    )
    if capture_final_prompt:
        # 仅供调试展示；生产抽取默认不把包含文档内容的 prompt 放入 refs。
        refs["final_prompt"] = final_prompt
    final_messages = build_image_messages(
        prompt=final_prompt, b64_images=[], system_prompt=vl_system_prompt
    )
    # 仅对最终文本聚合推理做空值重试，不重跑逐批页面扫描与渲染。
    async def _infer_once() -> tuple[str, str]:
        try:
            resp = await vl_chat(final_messages)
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
