"""AI 表格名称校验服务：从 Markdown 中提取表格并通过 LLM 识别表名。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Dict, List, Optional, Tuple

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from model.tables import FileTable
from service.stage_status import assert_run_active
from utils.config import get_config
from utils.model_config import resolve_model_config
from utils.tokenizer import count_tokens, encoding_name_for, truncate_text_to_tokens
from utils.concurrency import (
    get_limiter,
    task_limiter_scope,
    work_item,
)
from utils.llm_client import chat_completion
from utils.page_mapping import lookup_page_num

# 纯文本/规则函数抽到 service.table_name_utils；此处 import 同时充当 re-export，
# 保证 scripts/debug_table_name_extraction.py 的 parse_service._clean_text_line /
# _extract_table_name 等旧引用继续可用。
from service.table_name_utils import (
    _build_llm_context_text,
    _clean_text_line,
    _extract_last_line,
    _extract_table_name,
    _extract_table_header_name,
    _find_tables,
    _is_unknown_table_name,
    _resolve_continuation_names,
)

# 获取信号量后才按需截取的前文窗口上限（字符数），消除 O(T*L) 排队期前缀复制
_PRECEDING_WINDOW_CHARS = 4096


async def _cancel_and_drain(tasks: List[asyncio.Task]) -> None:
    """取消未完成任务并等待全部子任务收尾，避免提前注销局部 limiter。"""
    for task in tasks:
        # 避免对已在取消收尾中的子任务重复发送 cancel，防止打断其异步清理
        if not task.done() and task.cancelling() == 0:
            task.cancel()
    pending = [task for task in tasks if not task.done()]
    while pending:
        try:
            # 使用 asyncio.wait 而非 gather：外层再次取消时不会把第二次 CancelledError 转发给正在收尾的子任务
            _, pending_set = await asyncio.wait(pending)
            pending = list(pending_set)
        except asyncio.CancelledError:
            # 收尾期间再次收到取消信号时继续等子任务真正退出
            pending = [task for task in pending if not task.done()]


def _extract_json_obj(text: str) -> Dict:
    """从 LLM 文本中提取 JSON 对象。"""
    text = (text or "").strip()
    if not text:
        return {}

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)

    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        pass

    inline = re.search(r"\{.*\}", text, re.DOTALL)
    if inline:
        try:
            data = json.loads(inline.group(0))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    return {}


async def _extract_table_name_with_llm(
    preceding_text: str,
    table_index: int,
    fallback_name: str,
    table_content: str = "",
) -> str:
    """调用 LLM 提取表名，失败时按局部关键词优先、最近文本行兜底。"""
    runtime_config = get_config()
    app_cfg = resolve_model_config(runtime_config)
    extraction_cfg = app_cfg.extraction
    table_name_cfg = app_cfg.table_name_validation

    max_lines = max(1, table_name_cfg.max_context_lines or 3)
    max_context_length = table_name_cfg.max_context_length or extraction_cfg.max_context_length
    max_context_tokens = table_name_cfg.max_context_tokens or extraction_cfg.max_context_tokens
    encoding_name = encoding_name_for(runtime_config)
    context_text = _build_llm_context_text(preceding_text, max_lines=max_lines) or "(无)"
    if max_context_length and len(context_text) > max_context_length:
        context_text = context_text[-max_context_length:]
    # 只补充表格开头，供模型检查表内标题，避免大表占用过多上下文。
    table_head = truncate_text_to_tokens(
        table_content, 4000, encoding_name=encoding_name
    ) or "(无)"
    # 局部先取最近含表题关键词的行，否则取最近文本行；无文本才检查表内标题。
    fallback_name = (
        _extract_table_name(context_text if context_text != "(无)" else "")
        or _extract_table_header_name(table_content)
        or fallback_name
    )

    base_url = table_name_cfg.base_url or extraction_cfg.base_url
    model = table_name_cfg.model or extraction_cfg.model
    api_key = extraction_cfg.api_key if table_name_cfg.api_key is None else table_name_cfg.api_key
    timeout = table_name_cfg.timeout or extraction_cfg.timeout
    retry_count = table_name_cfg.retry_count or extraction_cfg.retry_count

    def build_prompt(context: str, head: str) -> str:
        return (
            "你是文档表格标题抽取助手。\n"
            "请优先根据给定上文，找出当前表格最贴近的标题。\n"
            "只有上文中确实没有合适的表名时，才查看表格内部的标题行或表头，"
            "判断是否存在能作为整个表格名称的标题（例如首行合并单元格中的标题）。\n"
            "不要把普通列名（如序号、项目、金额）、单位说明或数据内容当作表名，"
            "也不要拼接列名或根据表格内容自行概括表名。\n"
            "核心要求：table_name 必须【原样复制】上文或表格内部出现的标题文字，"
            "逐字照抄，不得改写、概括、缩写、翻译、补充或删减任何字词"
            "（包括年份、单位、编号、括号注释等修饰成分都要完整保留）。\n"
            "若上文有多个候选，选与当前表格最贴近且最完整的那一条。\n"
            "若无法确定标题，table_name 必须输出固定值\"未知\"。\n"
            "不要输出\"无法提取\"、\"未找到明确标题\"等其他失败文案。\n"
            "仅输出 JSON：{\"table_name\":\"...\", \"reason\":\"...\"}\n\n"
            f"表格序号: {table_index}\n"
            f"上文片段:\n{context}\n\n"
            f"表格开头片段（HTML，可能截断）:\n{head}"
        )

    def prompt_tokens(prompt_text: str) -> int:
        serialized = json.dumps(
            {"role": "user", "content": prompt_text},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return count_tokens(serialized, encoding_name) + 4

    prompt = build_prompt(context_text, table_head)
    if prompt_tokens(prompt) > max_context_tokens:
        if prompt_tokens(build_prompt("", "")) > max_context_tokens:
            logger.warning("表格名识别固定提示词超过 max_context_tokens，使用规则回退")
            return fallback_name

        context_size = count_tokens(context_text, encoding_name)
        head_size = count_tokens(table_head, encoding_name)
        low, high = 0, 1000
        best_context, best_head = "", ""
        while low < high:
            ratio = (low + high + 1) // 2
            candidate_context = truncate_text_to_tokens(
                context_text, context_size * ratio // 1000,
                side="end", encoding_name=encoding_name,
            )
            candidate_head = truncate_text_to_tokens(
                table_head, head_size * ratio // 1000,
                encoding_name=encoding_name,
            )
            candidate = build_prompt(candidate_context, candidate_head)
            if prompt_tokens(candidate) <= max_context_tokens:
                low = ratio
                best_context, best_head = candidate_context, candidate_head
            else:
                high = ratio - 1
        prompt = build_prompt(best_context, best_head)

    try:
        response = await chat_completion(
            prompt,
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout=timeout,
            max_retries=retry_count,
            config_group="table_name_validation",
        )
        data = _extract_json_obj(response)
        llm_name = _clean_text_line(str(data.get("table_name", "")))
        if not llm_name or _is_unknown_table_name(llm_name):
            return fallback_name
        return llm_name[:200]
    except Exception as e:
        logger.warning(
            "LLM 表名抽取失败，使用规则回退: table_index={}, type={}, repr={}",
            table_index,
            type(e).__name__,
            repr(e),
        )
        return fallback_name


async def parse_tables(content: str, file_id: str, page_mapping: Optional[List] = None) -> List[Dict]:
    """解析 Markdown 中的 HTML 表格。"""
    spans: List[Tuple[int, int]] = _find_tables(content)
    total_table = len(spans)
    logger.info("开始 AI 校验表格名称: file_id={}, 共 {} 个表格", file_id, total_table)

    if total_table == 0:
        return []

    app_cfg = get_config()
    global_semaphore = get_limiter(
        "global_table_validation",
        app_cfg.concurrency.global_table_validation,
    )

    async with task_limiter_scope(
        "task_table_validation",
        file_id,
        app_cfg.concurrency.task_table_validation,
        {"file_id": file_id, "stage": "tableing"},
    ) as task_semaphore:
        async def _process_single_table(
            table_index: int,
            prev_table_end: int,
            start_pos: int,
            end_pos: int,
        ) -> Dict:
            # 排队期间仅持有整数坐标；取得局部与全局双信号量后再截取有界窗口与表格内容
            context = {"file_id": file_id, "stage": "tableing", "index": table_index}
            # 标记本张表的等待起点：单文件闸的排队不在运行台展示，
            # 只有端到端指标能把它暴露出来
            with work_item():
                async with task_semaphore.context(context):
                    async with global_semaphore.context(context):
                        window_start = max(prev_table_end, start_pos - _PRECEDING_WINDOW_CHARS)
                        preceding_text = content[window_start:start_pos].rstrip()
                        table_content = content[start_pos:end_pos]
                        fallback_name = _extract_table_name(preceding_text)
                        table_name = await _extract_table_name_with_llm(
                            preceding_text=preceding_text,
                            table_index=table_index,
                            fallback_name=fallback_name,
                            table_content=table_content,
                        )

            logger.info("表格名称校验完成: file_id={}, {}/{}, name={}", file_id, table_index, total_table, table_name)

            return {
                "file_id": file_id,
                "table_index": table_index,
                "total_table": total_table,
                "table_name": table_name,
                "table_content": table_content,
                "start_pos": start_pos,
                "end_pos": end_pos,
                "page_num": lookup_page_num(page_mapping or [], start_pos, end_pos),
            }

        tasks: List[asyncio.Task] = []
        prev_end = 0
        for table_index, (start_pos, end_pos) in enumerate(spans, 1):
            tasks.append(
                asyncio.create_task(
                    _process_single_table(table_index, prev_end, start_pos, end_pos)
                )
            )
            prev_end = end_pos
        try:
            tables: List[Dict] = await asyncio.gather(*tasks)
        except BaseException:
            await _cancel_and_drain(tasks)
            raise
        tables.sort(key=lambda x: x["table_index"])

        # 跨页续表回填：相邻两表之间无标题、且不在同一页时，沿用上一张表的名字
        resolved = _resolve_continuation_names(
            [t["table_name"] for t in tables],
            content,
            spans,
            [t.get("page_num") or "" for t in tables],
        )
        for table_data, name in zip(tables, resolved):
            table_data["table_name"] = name

    logger.info("AI 校验表格名称完成: file_id={}, 共 {} 个表格", file_id, total_table)
    return tables


async def save_tables(
    tables: List[Dict],
    session: AsyncSession,
    *,
    run_version: int | None = None,
) -> None:
    """将表格信息批量存入 file_table 表（带可选执行版本栅栏，防删除后回写孤儿）。"""
    if not tables:
        return

    if run_version is not None:
        for fid in sorted({str(t["file_id"]) for t in tables}):
            await assert_run_active(session, fid, run_version, for_update=True)

    for table_data in tables:
        file_table = FileTable(
            file_id=table_data["file_id"],
            table_index=table_data["table_index"],
            total_table=table_data["total_table"],
            table_name=table_data["table_name"],
            table_content=table_data["table_content"],
            start_pos=table_data.get("start_pos", 0),
            end_pos=table_data.get("end_pos", 0),
            page_num=table_data.get("page_num", ""),
        )
        session.add(file_table)

    await session.commit()
    logger.info("表格已保存: {} 个", len(tables))
