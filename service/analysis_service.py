"""逻辑分析服务：对应 design.md 第 8 节（judge/calc）。"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Tuple

import numexpr
from loguru import logger
from sqlalchemy import func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.ext.asyncio import AsyncSession

from model.database import release_read_transaction, rollback_if_broken
from model.tables import AnalysisResult, AnalysisRule, ExtractionResult, File
from service.extraction_service import (
    build_temporary_extraction_plan,
    iter_temporary_extraction_results,
)
from service.stage_status import StaleRunError, assert_run_active
from utils.callback import is_simple_callback, notify_callback
from utils.config import get_config
from utils.model_config import resolve_model_config, with_model_config
from utils.concurrency import (
    get_limiter,
    task_limiter_scope,
    work_item,
)
from utils.llm_client import chat_completion, chat_completion_stream_events
from utils.errors import MAX_TEXT_BYTES, format_exception, truncate_utf8_bytes
from utils.output_schema import render_schema_prompt
from utils.prompt_contract import REASON_FIRST_RESULT_CONSTRAINT, REASON_FIRST_VALUE_CONSTRAINT
from utils.text_utils import normalize_cjk_quotes, salvage_reason, salvage_value_reason
from utils.token_usage import token_usage_scope
from utils.tokenizer import encoding_name_for, estimate_message_tokens
from utils.web_search import bocha_web_search


@dataclass(frozen=True)
class FileRuleSnapshot:
    """脱离 AsyncSession 生命周期的文件分析规则快照。"""

    rule_id: str
    rule_name: str
    rule_type: str
    depend_fields: tuple[str, ...]
    expression: str
    web_search: dict[str, Any] | None
    system_prompt: str
    is_formatted: bool
    output_schema: Any | None
    version: int = 1
    extra_params: dict[str, Any] | None = None

    @classmethod
    def from_orm(cls, rule: AnalysisRule) -> "FileRuleSnapshot":
        return cls(
            rule_id=rule.rule_id,
            rule_name=rule.rule_name,
            rule_type=rule.rule_type,
            depend_fields=tuple(rule.depend_fields or ()),
            expression=rule.expression or "",
            web_search=copy.deepcopy(rule.web_search),
            extra_params=copy.deepcopy(getattr(rule, "extra_params", None)),
            system_prompt=rule.system_prompt or "",
            is_formatted=bool(rule.is_formatted),
            output_schema=copy.deepcopy(rule.output_schema),
            version=max(1, int(getattr(rule, "version", 1) or 1)),
        )


@dataclass(frozen=True)
class FileRuleComputation:
    rule_id: str
    rule_name: str
    rule_type: str
    result: str
    reason: str
    input_values: dict[str, str]
    source_refs: dict[str, Any] | None
    success: bool
    version: int = 1
    token_usage: dict[str, Any] | None = None


async def _compute_file_rule(
    rule: FileRuleSnapshot,
    field_values: dict[str, str],
    field_source_refs: dict[str, dict],
    calc_precision: int,
    params: Optional[Mapping[str, str]] = None,
) -> FileRuleComputation:
    input_values = {
        field_id: field_values.get(field_id, "")
        for field_id in rule.depend_fields
    }
    source_refs = {
        field_id: field_source_refs[field_id]
        for field_id in rule.depend_fields
        if field_id in field_source_refs
    }

    def finish(result: str, reason: str, success: bool) -> FileRuleComputation:
        return FileRuleComputation(
            rule_id=rule.rule_id,
            rule_name=rule.rule_name,
            rule_type=rule.rule_type,
            result=result,
            reason=reason,
            input_values=input_values,
            source_refs=source_refs or None,
            success=success,
            version=rule.version,
        )

    try:
        # 参数渲染先于 <field_result> 渲染：两次独立 re.sub 意味着第二趟会扫到
        # 第一趟替换出的文本，而字段抽取值不可控。理由同 _extract_field_result。
        from service.type_params import render_rule_params

        rendered = render_rule_params(rule, params or {})
        if rendered.params_used:
            source_refs["_params"] = rendered.params_used

        valid, validation_reason = validate_field_values(
            rule.rule_type,
            list(rule.depend_fields),
            field_values,
        )
        if not valid:
            return finish("", validation_reason, False)

        resolved_expression = resolve_expression(rendered.expression, field_values)
        if rule.rule_type in {"judge", "custom"}:
            resolved_expression, web_ref = await apply_web_search(
                resolved_expression,
                rendered.web_search,
                field_values,
            )
            if web_ref:
                source_refs["_web_search"] = web_ref

        if rule.rule_type == "judge":
            result, reason = await execute_judge(
                resolved_expression,
                system_prompt=rendered.system_prompt,
                **({"extra_params": rule.extra_params} if rule.extra_params is not None else {}),
            )
        elif rule.rule_type == "calc":
            result, reason = await execute_calc(resolved_expression, calc_precision)
        elif rule.rule_type == "custom":
            result, reason = await execute_custom(
                resolved_expression,
                is_formatted=rule.is_formatted,
                output_schema=rule.output_schema,
                system_prompt=rendered.system_prompt,
                **({"extra_params": rule.extra_params} if rule.extra_params is not None else {}),
            )
        else:
            return finish("", f"未知规则类型: {rule.rule_type}", False)
        return finish(result, reason, True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("规则分析失败: rule_id={}, error={}", rule.rule_id, exc)
        return finish("", str(exc), False)


async def _iter_file_rules(
    file_id: str,
    rules: list[FileRuleSnapshot],
    field_values: dict[str, str],
    field_source_refs: dict[str, dict],
    calc_precision: int,
    params: Optional[Mapping[str, str]] = None,
) -> AsyncIterator[tuple[int, FileRuleComputation]]:
    """并发计算文件规则，按 asyncio.as_completed 完成序产出 (config_index, computation)。"""
    if not rules:
        return
    limits = get_config().concurrency
    total_limiter = get_limiter("global_analysis", limits.global_analysis)

    cancelling = False
    async with task_limiter_scope(
        "task_file_analysis",
        file_id,
        limits.task_file_analysis,
        {"file_id": file_id, "stage": "analyzing"},
    ) as file_limiter:
        async def guarded(index: int, rule: FileRuleSnapshot) -> tuple[int, FileRuleComputation]:
            nonlocal cancelling
            context = {
                "file_id": file_id,
                "stage": "analyzing",
                "rule_id": rule.rule_id,
            }
            try:
                with work_item():
                    async with token_usage_scope("rule", rule_id=rule.rule_id) as usage:
                        async with file_limiter.context(context):
                            if cancelling:
                                raise asyncio.CancelledError
                            async with total_limiter.context(context):
                                if cancelling:
                                    raise asyncio.CancelledError
                                try:
                                    computation = await _compute_file_rule(
                                        rule,
                                        field_values,
                                        field_source_refs,
                                        calc_precision,
                                        params,
                                    )
                                except asyncio.CancelledError:
                                    cancelling = True
                                    raise
                        return index, replace(computation, token_usage=usage.snapshot())
            except asyncio.CancelledError:
                cancelling = True
                raise

        tasks = [
            asyncio.create_task(guarded(index, rule))
            for index, rule in enumerate(rules, start=1)
        ]
        try:
            for completed in asyncio.as_completed(tasks):
                yield await completed
        finally:
            pending = [task for task in tasks if not task.done()]
            if pending:
                cancelling = True
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)


async def _compute_file_rules(
    file_id: str,
    rules: list[FileRuleSnapshot],
    field_values: dict[str, str],
    field_source_refs: dict[str, dict],
    calc_precision: int,
    params: Optional[Mapping[str, str]] = None,
) -> list[FileRuleComputation]:
    """_iter_file_rules 的收集封装，返回按原始配置顺序排列的规则结果。"""
    async with aclosing(
        _iter_file_rules(
            file_id, rules, field_values, field_source_refs, calc_precision, params
        )
    ) as stream:
        items = [pair async for pair in stream]
    items.sort(key=lambda pair: pair[0])
    return [comp for _, comp in items]


def resolve_expression(
    expression: str,
    field_values: Dict[str, str],
    no_result_hint: str = "（未找到字段 '{}' 的提取结果）"
) -> str:
    """将表达式中的 <field_result>field_id</field_result> 占位符替换为实际值。

    Args:
        expression: 原始表达式。
        field_values: {field_id: extracted_value} 映射。
        no_result_hint: 无结果时的提示模板，{} 会被替换为字段标识。

    Returns:
        替换后的表达式。
    """
    pattern = r"<field_result>(.+?)</field_result>"

    def replacer(match: re.Match) -> str:
        field_id = match.group(1).strip()
        if field_id in field_values and field_values[field_id]:
            return field_values[field_id]
        return no_result_hint.format(field_id)

    return re.sub(pattern, replacer, expression)


WEB_SEARCH_PLACEHOLDER = "<web_search_result/>"


async def apply_web_search(
    expression: str,
    web_search: Optional[dict],
    field_values: Dict[str, str],
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """若规则启用网络搜索，执行博查搜索并替换表达式中的占位符。

    Args:
        expression: 已完成 <field_result> 替换的表达式。
        web_search: 规则的 web_search 配置（{"enabled", "query", "count", "freshness"}）。
        field_values: {field_id: extracted_value}，用于解析搜索词中的占位符。

    Returns:
        (替换占位符后的表达式, _web_search 溯源数据或 None) 元组。
        搜索失败时占位符替换为失败提示并继续（溯源数据带 error 键），不抛异常。
    """
    if not web_search or not web_search.get("enabled"):
        return expression, None

    query = resolve_expression(web_search.get("query", ""), field_values).strip()
    try:
        formatted, results = await bocha_web_search(
            query,
            count=web_search.get("count"),
            freshness=web_search.get("freshness"),
        )
        ws_ref: Dict[str, Any] = {"query": query, "results": results}
    except Exception as e:
        logger.warning("网络搜索失败: query={}, error={}", query, e)
        formatted = f"（网络搜索失败: {e}）"
        ws_ref = {"query": query, "results": [], "error": str(e)}

    return expression.replace(WEB_SEARCH_PLACEHOLDER, formatted), ws_ref


def validate_expression_has_placeholder(expression: str) -> bool:
    """校验 expression 中是否包含至少一个有效的字段占位符。"""
    pattern = r"<field_result>.+?</field_result>"
    return bool(re.search(pattern, expression))


def validate_field_values(
    rule_type: str,
    depend_fields: List[str],
    field_values: Dict[str, str],
) -> Tuple[bool, str]:
    """校验依赖字段值是否有效。

    校验规则：只要有至少一个依赖字段有有效值即通过校验。
    - 通用校验：至少一个字段值非空
    - calc 类型额外校验：至少一个字段值为有效数字

    Args:
        rule_type: 规则类型 (judge/calc)。
        depend_fields: 依赖的字段 ID 列表。
        field_values: {field_id: extracted_value} 映射。

    Returns:
        (is_valid, reason) 元组。
        - is_valid: 是否通过校验。
        - reason: 校验失败的原因说明。
    """
    if not depend_fields:
        return True, ""

    # 检查每个字段的状态
    empty_fields = []
    non_empty_fields = []
    valid_number_fields = []
    invalid_number_fields = []

    for field_id in depend_fields:
        value = field_values.get(field_id, "")

        if not value or not value.strip():
            empty_fields.append(field_id)
        else:
            non_empty_fields.append(field_id)

            # 对于 calc 类型，检查是否为有效数字
            if rule_type == "calc":
                cleaned_value = value.strip().replace(",", "").replace(" ", "")
                if re.match(r"^-?[\d.]+(?:[eE][+-]?\d+)?$", cleaned_value):
                    valid_number_fields.append(field_id)
                else:
                    invalid_number_fields.append(field_id)

    # 所有字段都为空 → 不通过
    if not non_empty_fields:
        return False, f"所有依赖字段均为空: {', '.join(empty_fields)}"

    # calc 类型：至少需要一个有效数字
    if rule_type == "calc" and not valid_number_fields:
        reasons = []
        if empty_fields:
            reasons.append(f"字段为空: {', '.join(empty_fields)}")
        if invalid_number_fields:
            reasons.append(f"字段值不是有效数字: {', '.join(invalid_number_fields)}")
        return False, "; ".join(reasons)

    return True, ""


JUDGE_JSON_INSTRUCTION = f"""

请根据以上内容进行判断，严格按照以下要求以 JSON 格式返回结果。

【输出格式严格要求】：
1. 必须且只能输出合法的 JSON 对象，直接输出大括号 {{}} 及其内容，不要带有 ```json 或 ``` 等任何 Markdown 标识符。
2. JSON 结构的键和值，其最外层必须使用标准的英文双引号包裹。
3. 在 reason 字段的文本内容中，如果需要引用文字，请一律使用中文双引号“”，绝对不能在内容中嵌套使用英文双引号，以免破坏 JSON 结构。
4. {REASON_FIRST_RESULT_CONSTRAINT}

【通用输出示例】（请注意观察：外层使用英文引号，内层引用使用中文引号）：
{{"reason": "分步、可核验的判断依据", "result": "true"}}"""


def build_judge_prompt(resolved_expression: str, system_prompt: str = "") -> str:
    """构造 judge 的统一用户提示词；system_prompt 参数保留以兼容调用方。"""
    del system_prompt
    return f"{resolved_expression}\n{JUDGE_JSON_INSTRUCTION}"


def _normalize_judge_result(raw_result: str) -> str:
    """将 judge 的原始 result 归一化为 true/false 或原值。"""
    result_raw = str(raw_result or "").lower().strip()
    if "true" in result_raw or "是" in result_raw:
        return "true"
    if "false" in result_raw or "否" in result_raw:
        return "false"
    return result_raw


def _validate_analysis_prompt_budget(messages: list[dict[str, Any]]) -> None:
    runtime_config = get_config()
    analysis_config = resolve_model_config(runtime_config).analysis
    encoding_name = encoding_name_for(runtime_config)
    estimated_tokens = sum(
        estimate_message_tokens(message, encoding_name) for message in messages
    )
    max_context_tokens = getattr(analysis_config, "max_context_tokens", 20_000)
    if estimated_tokens > max_context_tokens:
        raise ValueError(
            "分析提示词超过 max_context_tokens，已停止发送请求；"
            "请检查字段内容或调整分析 Token 上限。"
        )


def _salvage_judge_result(response: str) -> tuple[str, str]:
    """从非法 JSON 中按字段名抢救 judge 的 result/reason，兼容字段顺序。"""
    reason = salvage_reason(response)
    result_matches = list(re.finditer(
        r'"result"\s*:\s*(?:"([^"]*)"|([^,}\s]+))', response, re.DOTALL
    ))
    reason_matches = list(re.finditer(r'"reason"\s*:\s*"', response, re.DOTALL))
    if result_matches:
        # reason 文本可能引用类似 ``"result": "true"``，按实际字段顺序
        # 选择末尾/开头的 result，避免把引用内容误当成最终判定。
        if reason_matches:
            reason_first = reason_matches[0].start() < result_matches[0].start()
            match = result_matches[-1] if reason_first else result_matches[0]
        else:
            match = result_matches[0]
        raw_result = match.group(1) if match.group(1) is not None else match.group(2)
        return _normalize_judge_result(raw_result), reason

    # 无 result 键时保留原有宽松兜底，兼容纯文本 true/false 响应。
    response_lower = response.lower()
    if "true" in response_lower or "是" in response_lower:
        return "true", reason
    if "false" in response_lower or "否" in response_lower:
        return "false", reason
    return response_lower, reason


async def execute_judge(
    resolved_expression: str,
    *,
    system_prompt: str = "",
    extra_params: Optional[dict[str, Any]] = None,
) -> Tuple[str, str]:
    """执行判断类规则：将表达式发送给 LLM，返回 true/false 及理由。

    Args:
        resolved_expression: 已替换占位符的完整 prompt。
        system_prompt: 可选的系统提示词，作为 system message 发送。

    Returns:
        (result, reason) 元组，result 为 true/false 字符串。
    """
    prompt = build_judge_prompt(resolved_expression)

    extra_param_kwargs = {"extra_params": extra_params} if extra_params is not None else {}
    try:
        sys_prompt = (system_prompt or "").strip()
        timeout = resolve_model_config(get_config()).analysis.judge_timeout
        messages = ([{"role": "system", "content": sys_prompt}] if sys_prompt else [])
        messages.append({"role": "user", "content": prompt})
        _validate_analysis_prompt_budget(messages)
        if sys_prompt:
            response = await chat_completion(
                "", messages=messages, timeout=timeout,
                config_group="analysis", **extra_param_kwargs,
            )
        else:
            response = await chat_completion(
                prompt, timeout=timeout, config_group="analysis",
                **extra_param_kwargs,
            )
        response = response.strip()

        # 尝试提取 JSON 块
        json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", response, re.DOTALL)
        if json_match:
            response = json_match.group(1)

        # 尝试解析 JSON
        try:
            data = json.loads(response)
            result_raw = str(data.get("result", "")).lower().strip()
            reason = normalize_cjk_quotes(str(data.get("reason", "")).strip())

            # 规范化返回值
            if "true" in result_raw or "是" in result_raw:
                return "true", reason
            elif "false" in result_raw or "否" in result_raw:
                return "false", reason
            else:
                return result_raw, reason
        except json.JSONDecodeError:
            pass

        # 尝试提取 JSON 对象
        json_obj_match = re.search(r"\{[^{}]*\"result\"[^{}]*\}", response, re.DOTALL)
        if json_obj_match:
            try:
                data = json.loads(json_obj_match.group())
                result_raw = str(data.get("result", "")).lower().strip()
                reason = normalize_cjk_quotes(str(data.get("reason", "")).strip())
                if "true" in result_raw or "是" in result_raw:
                    return "true", reason
                elif "false" in result_raw or "否" in result_raw:
                    return "false", reason
                else:
                    return result_raw, reason
            except json.JSONDecodeError:
                pass

        # JSON 解析失败，尝试从文本中提取结果；reason 用 salvage 抢救（模型吐裸英文双引号时常见）
        result_value, salvaged_reason = _salvage_judge_result(response)
        if result_value not in {"true", "false"}:
            logger.warning("LLM 判断返回非标准值: {}", response)
        return result_value, salvaged_reason

    except Exception as e:
        logger.error("LLM 判断执行失败: {}", e)
        raise


async def execute_calc(resolved_expression: str, precision: int = 2) -> Tuple[str, str]:
    """执行计算类规则：使用 numexpr 安全计算公式。

    Args:
        resolved_expression: 已替换占位符的数学表达式。
        precision: 小数保留位数。

    Returns:
        (result, reason) 元组，result 为计算结果字符串。
    """
    # 清理表达式：只保留数学运算符和数字
    expr = resolved_expression.strip()

    # 移除可能的文字描述，只保留数学表达式
    # 尝试提取数学表达式部分
    math_chars = set("0123456789+-*/().eE ")
    cleaned_expr = ""
    for char in expr:
        if char in math_chars:
            cleaned_expr += char

    cleaned_expr = cleaned_expr.strip()

    if not cleaned_expr:
        raise ValueError(f"无法从表达式中提取有效的数学公式: {expr}")

    try:
        # 使用 numexpr 进行安全计算
        result = numexpr.evaluate(cleaned_expr)
        result_float = float(result)

        # 格式化结果
        if result_float == int(result_float):
            result_str = str(int(result_float))
        else:
            result_str = f"{result_float:.{precision}f}"

        # 自动生成计算理由
        reason = f"计算公式: {cleaned_expr} = {result_str}"
        return result_str, reason

    except Exception as e:
        logger.error("numexpr 计算失败: expr={}, error={}", cleaned_expr, e)
        raise ValueError(f"计算失败: {e}")


# ── custom 自定义规则 ────────────────────────────────────────

CUSTOM_JSON_INSTRUCTION_PLAIN = f"""

请根据以上内容生成结果，以 JSON 格式返回，包含 reason（生成依据）和 value（结果内容）两个字段。
{REASON_FIRST_VALUE_CONSTRAINT}
{{"reason": "分步、可核验的生成依据", "value": "生成的结果内容"}}
重点关注：只输出 JSON 结果不要带有```等标识；value 与 reason 的值中不得含有英文双引号，需引用文字请一律使用中文引号“”，否则会破坏 JSON 结构。"""


def _extract_custom_value_reason(data: Dict[str, Any]) -> Tuple[str, str]:
    """从 dict 取出 (value, reason)。value 为对象/数组时转 JSON 字符串。"""
    raw_value = data.get("value", "")
    if isinstance(raw_value, (list, dict)):
        value = json.dumps(raw_value, ensure_ascii=False)
    else:
        value = normalize_cjk_quotes(str(raw_value).strip())
    reason = normalize_cjk_quotes(str(data.get("reason", "")).strip())
    return value, reason


def parse_custom_json_response(response: str) -> Tuple[str, str]:
    """解析 custom LLM 返回的 {reason, value}（兼容旧顺序）。

    value 为对象/数组时 json.dumps 成字符串（即格式化输出的 JSON 字符串）；
    标量转字符串并归一化中文标点。解析失败时用 salvage 兜底。
    """
    response = (response or "").strip()

    json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", response, re.DOTALL)
    if json_match:
        response = json_match.group(1)

    try:
        data = json.loads(response)
        if isinstance(data, dict):
            return _extract_custom_value_reason(data)
    except json.JSONDecodeError:
        pass

    json_obj_match = re.search(r"\{[^{}]*\"value\"[^{}]*\}", response, re.DOTALL)
    if json_obj_match:
        try:
            data = json.loads(json_obj_match.group())
            return _extract_custom_value_reason(data)
        except json.JSONDecodeError:
            pass

    salvaged_value, salvaged_reason = salvage_value_reason(response)
    if salvaged_value or salvaged_reason:
        return salvaged_value, salvaged_reason
    return response.strip(), ""


def _build_custom_prompt(
    resolved_expression: str,
    is_formatted: bool,
    output_schema: Optional[list],
) -> str:
    """组装 custom 用户提示词。"""
    if is_formatted and output_schema:
        schema_block = render_schema_prompt(output_schema)
        return (
            f"{resolved_expression}\n\n{schema_block}\n\n"
            f"{REASON_FIRST_VALUE_CONSTRAINT}\n"
            '以 JSON 格式返回：{"reason": "分步、可核验的生成依据", "value": <上面结构的 JSON>}\n'
            "重点关注：只输出 JSON 结果不要带有```等标识。"
        )
    return f"{resolved_expression}{CUSTOM_JSON_INSTRUCTION_PLAIN}"


async def execute_custom(
    resolved_expression: str,
    *,
    is_formatted: bool = False,
    output_schema: Optional[list] = None,
    system_prompt: str = "",
    extra_params: Optional[dict[str, Any]] = None,
) -> Tuple[str, str]:
    """执行自定义规则：LLM 自由生成，返回 (value, reason)。

    is_formatted=True 时把 output_schema 渲染成结构说明+示例 JSON 注入提示词，
    要求模型输出符合结构的 JSON（value 落库为 JSON 字符串）。
    """
    prompt = _build_custom_prompt(resolved_expression, is_formatted, output_schema)
    sys_prompt = (system_prompt or "").strip()
    timeout = resolve_model_config(get_config()).analysis.judge_timeout
    extra_param_kwargs = {"extra_params": extra_params} if extra_params is not None else {}
    messages = ([{"role": "system", "content": sys_prompt}] if sys_prompt else [])
    messages.append({"role": "user", "content": prompt})
    _validate_analysis_prompt_budget(messages)
    if sys_prompt:
        response = await chat_completion(
            "", messages=messages, timeout=timeout,
            config_group="analysis", **extra_param_kwargs,
        )
    else:
        response = await chat_completion(
            prompt, timeout=timeout, config_group="analysis",
            **extra_param_kwargs,
        )
    return parse_custom_json_response(response)


async def _load_file_analysis_context(
    file_id: str,
    session: AsyncSession,
    *,
    config_snapshot: Optional[Dict[str, Any]] = None,
    run_version: Optional[int] = None,
) -> tuple[list[FileRuleSnapshot], dict[str, str], dict[str, dict], dict[str, str]]:
    file_row = (
        await session.execute(select(File).where(File.file_id == file_id))
    ).scalar_one_or_none()
    if run_version is not None:
        if file_row is None:
            await release_read_transaction(session)
            raise StaleRunError(file_id, int(run_version), None)
        actual_ver = getattr(file_row, "run_version", None)
        if actual_ver is not None and int(actual_ver) != int(run_version):
            await release_read_transaction(session)
            raise StaleRunError(file_id, int(run_version), int(actual_ver))
    type_id = (file_row.type_id if file_row else None) or "default"
    # 提交时传入的入参快照，用于渲染规则里的 <param> 占位符
    input_params = copy.deepcopy(dict(getattr(file_row, "input_params", None) or {}))

    effective_snapshot = (
        config_snapshot
        if config_snapshot is not None
        else (getattr(file_row, "config_snapshot", None) if file_row else None)
    )
    if effective_snapshot is not None and "rules" in effective_snapshot:
        from types import SimpleNamespace

        selected_rules = [
            SimpleNamespace(**item)
            for item in effective_snapshot.get("rules", [])
            if item.get("enabled", 1) == 1
        ]
        selected_rules.sort(key=lambda rule: (rule.priority or 0, rule.rule_id))
        rules = [FileRuleSnapshot.from_orm(rule) for rule in selected_rules]
    else:
        result = await session.execute(
            select(AnalysisRule)
            .where(AnalysisRule.enabled == 1, AnalysisRule.type_id == type_id)
            .order_by(AnalysisRule.priority, AnalysisRule.rule_id)
        )
        rules = [FileRuleSnapshot.from_orm(rule) for rule in result.scalars().all()]

    extraction_result = await session.execute(
        select(ExtractionResult).where(ExtractionResult.file_id == file_id)
    )
    extraction_rows = extraction_result.scalars().all()
    field_values = {
        row.field_id: row.extracted_value
        for row in extraction_rows
    }
    field_source_refs = {
        row.field_id: copy.deepcopy(row.source_refs)
        for row in extraction_rows
        if row.source_refs
    }
    # 全部读取已转为脱离 ORM 会话的纯数据对象，立即释放只读事务归还连接池
    await release_read_transaction(session)
    return rules, field_values, field_source_refs, input_params


async def upsert_analysis_result(
    session: AsyncSession,
    *,
    file_id: str,
    rule_id: str,
    rule_version: Optional[int],
    result_value: Optional[str],
    input_values: Optional[Dict[str, Any]],
    reason: Optional[str],
    source_refs: Optional[Dict[str, Any]],
    token_usage: Optional[Dict[str, Any]],
    run_version: int = 0,
    is_failure: bool = False,
) -> None:
    """使用 MySQL 原子 Upsert 写入 analysis_result（供 Bug 44 复用）。

    守卫语义：
    - ``is_failure=False``：``inserted.run_version >= AnalysisResult.run_version`` 可更新；
    - ``is_failure=True``：严格 ``inserted.run_version > AnalysisResult.run_version`` 才更新，
      确保失败结果绝不覆盖同轮成功，同时允许高版本重试覆盖旧版本。
    ``run_version`` 必须位于 UPDATE 子句末尾，防止 MySQL 从左到右求值提前改写旧版本号。
    """
    safe_reason = (
        truncate_utf8_bytes(reason, MAX_TEXT_BYTES) if reason is not None else None
    )
    eff_run_version = int(run_version or 0)
    stmt = mysql_insert(AnalysisResult).values(
        file_id=file_id,
        rule_id=rule_id,
        rule_version=rule_version,
        result_value="" if result_value is None else result_value,
        input_values=input_values,
        reason=safe_reason,
        source_refs=source_refs,
        token_usage=token_usage,
        run_version=eff_run_version,
    )
    guard = (
        stmt.inserted.run_version > AnalysisResult.run_version
        if is_failure
        else stmt.inserted.run_version >= AnalysisResult.run_version
    )
    stmt = stmt.on_duplicate_key_update(
        rule_version=func.if_(
            guard, stmt.inserted.rule_version, AnalysisResult.rule_version
        ),
        result_value=func.if_(
            guard, stmt.inserted.result_value, AnalysisResult.result_value
        ),
        input_values=func.if_(
            guard, stmt.inserted.input_values, AnalysisResult.input_values
        ),
        reason=func.if_(guard, stmt.inserted.reason, AnalysisResult.reason),
        source_refs=func.if_(
            guard, stmt.inserted.source_refs, AnalysisResult.source_refs
        ),
        token_usage=func.if_(
            guard, stmt.inserted.token_usage, AnalysisResult.token_usage
        ),
        # 必须放在最后一个赋值位置：MySQL 从左到右求值 ON DUPLICATE KEY UPDATE
        run_version=func.greatest(
            AnalysisResult.run_version, stmt.inserted.run_version
        ),
    )
    await session.execute(stmt)


async def _persist_file_computation(
    file_id: str,
    item: FileRuleComputation,
    session: AsyncSession,
    *,
    run_version: Optional[int] = None,
) -> None:
    # 同一写事务内锁定并校验执行版本，防止删除或新任务接管后回写孤儿/旧结果
    await assert_run_active(session, file_id, run_version, for_update=True)
    await upsert_analysis_result(
        session,
        file_id=file_id,
        rule_id=item.rule_id,
        rule_version=item.version,
        result_value=item.result,
        input_values=item.input_values,
        reason=item.reason,
        source_refs=item.source_refs,
        token_usage=item.token_usage,
        run_version=int(run_version) if run_version is not None else 0,
        is_failure=not item.success,
    )
    await session.commit()


async def _persist_file_computation_safely(
    file_id: str,
    item: FileRuleComputation,
    session: AsyncSession,
    *,
    run_version: Optional[int] = None,
) -> FileRuleComputation:
    try:
        await _persist_file_computation(
            file_id, item, session, run_version=run_version
        )
        return item
    except StaleRunError:
        await rollback_if_broken(session)
        raise
    except Exception as exc:
        logger.error("分析结果落库失败: rule_id={}, error={}", item.rule_id, exc)
        await rollback_if_broken(session)
        # 彻底移除失败空值二次覆写，防止并发冲突后覆盖已提交的成功结果（E14）
        return replace(
            item,
            result="",
            reason=format_exception(exc),
            source_refs=None,
            success=False,
        )


def _callback_item(
    item: FileRuleComputation,
    index: int,
    total: int,
) -> dict[str, Any]:
    return {
        "rule_id": item.rule_id,
        "version": item.version,
        "rule_name": item.rule_name,
        "rule_type": item.rule_type,
        "result": item.result,
        "reason": item.reason,
        "input_values": item.input_values,
        "source_refs": item.source_refs,
        "token_usage": item.token_usage,
        "success": item.success,
        "index": index,
        "total": total,
    }


def _stream_item(
    item: FileRuleComputation,
    index: int,
    total: int,
) -> dict[str, Any]:
    return {
        "rule_id": item.rule_id,
        "version": item.version,
        "rule_name": item.rule_name,
        "rule_type": item.rule_type,
        "result_value": item.result,
        "input_values": item.input_values,
        "reason": item.reason,
        "source_refs": item.source_refs,
        "token_usage": item.token_usage,
        "success": item.success,
        "current": index,
        "total": total,
    }


async def run_analysis(
    file_id: str,
    session: AsyncSession,
    callback_url: Optional[str] = None,
    callback_mode: Optional[str] = None,
    *,
    config_snapshot: Optional[Dict[str, Any]] = None,
    run_version: Optional[int] = None,
    emit_stage_done: bool = True,
    mark_complete: bool = True,
) -> Dict[str, Any]:
    """并发计算文件规则，按完成顺序落库和发送 rule_done，汇总与 stage_done 按配置顺序重排。

    callback_mode=simple 时跳过全部 rule_done，只发一次 stage_done。
    """
    logger.info("开始逻辑分析: {}", file_id)
    rules, field_values, field_source_refs, input_params = await _load_file_analysis_context(
        file_id,
        session,
        config_snapshot=config_snapshot,
        run_version=run_version,
    )
    # 兜底确保进入 LLM/WebSearch 计算前只读事务已释放
    await release_read_transaction(session)
    total = len(rules)
    aggregated: list[dict[str, Any]] = []
    simple_cb = is_simple_callback(callback_mode)
    calc_precision = resolve_model_config(get_config()).analysis.calc_precision
    async with aclosing(
        _iter_file_rules(
            file_id,
            rules,
            field_values,
            field_source_refs,
            calc_precision,
            input_params,
        )
    ) as rule_stream:
        async for index, computation in rule_stream:
            settled = await _persist_file_computation_safely(
                file_id,
                computation,
                session,
                run_version=run_version,
            )
            outward = _callback_item(settled, index, total)
            aggregated.append(outward)
            if not simple_cb:
                await notify_callback(
                    callback_url,
                    file_id,
                    "analyzing",
                    event="rule_done",
                    data=outward,
                )
    # rule_done 按完成序推送，汇总返回与 stage_done.results 按原始规则顺序重排
    aggregated.sort(key=lambda item: item["index"])

    if mark_complete:
        complete_conds = [File.file_id == file_id]
        if run_version is not None:
            complete_conds.append(File.run_version == int(run_version))
        complete_res = await session.execute(
            update(File).where(*complete_conds).values(progress="complete")
        )
        if run_version is not None and (getattr(complete_res, "rowcount", None) == 0):
            await assert_run_active(session, file_id, run_version)
        await session.commit()
    succeeded = sum(bool(item["success"]) for item in aggregated)
    summary: Dict[str, Any] = {
        "total": total,
        "succeeded": succeeded,
        "failed": total - succeeded,
        "results": aggregated,
    }
    if emit_stage_done:
        await notify_callback(
            callback_url,
            file_id,
            "analyzing",
            event="stage_done",
            data=summary,
        )
    logger.info("逻辑分析完成: {}", file_id)
    return summary


async def run_analysis_stream(
    file_id: str,
    session: AsyncSession,
    *,
    config_snapshot: Optional[Dict[str, Any]] = None,
    run_version: Optional[int] = None,
    emit_stage_done: bool = True,
    mark_complete: bool = True,
):
    """并发计算文件规则，并按完成顺序落库和流式输出（current 为原始规则序号）。"""
    logger.info("开始流式逻辑分析: {}", file_id)
    rules, field_values, field_source_refs, input_params = await _load_file_analysis_context(
        file_id,
        session,
        config_snapshot=config_snapshot,
        run_version=run_version,
    )
    # 兜底确保进入 LLM/WebSearch 计算前只读事务已释放
    await release_read_transaction(session)
    total = len(rules)
    calc_precision = resolve_model_config(get_config()).analysis.calc_precision
    async with aclosing(
        _iter_file_rules(
            file_id,
            rules,
            field_values,
            field_source_refs,
            calc_precision,
            input_params,
        )
    ) as rule_stream:
        async for index, computation in rule_stream:
            settled = await _persist_file_computation_safely(
                file_id,
                computation,
                session,
                run_version=run_version,
            )
            yield _stream_item(settled, index, total)

    if mark_complete:
        complete_conds = [File.file_id == file_id]
        if run_version is not None:
            complete_conds.append(File.run_version == int(run_version))
        complete_res = await session.execute(
            update(File).where(*complete_conds).values(progress="complete")
        )
        if run_version is not None and (getattr(complete_res, "rowcount", None) == 0):
            await assert_run_active(session, file_id, run_version)
        await session.commit()
    logger.info("流式逻辑分析完成: {}", file_id)


@with_model_config
async def test_rule_analysis_stream(
    file_id: str,
    rule_type: str,
    expression: str,
    depend_fields: List[str],
    system_prompt: str,
    session: AsyncSession,
    web_search: Optional[dict] = None,
    is_formatted: int = 0,
    output_schema: Optional[list] = None,
    re_extract: bool = False,
    extra_params: Optional[dict[str, Any]] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """单条规则调试流式接口，分步 yield 各阶段结果。

    Judge 类型事件序列：input_values → resolved_expression → [web_search] → prompt → llm_response → result → done
    Calc 类型事件序列：input_values → resolved_expression → result → done
    Custom 类型事件序列：input_values → resolved_expression → [web_search] → prompt → llm_response → result → done

    Args:
        file_id: 文件 ID。
        rule_type: 规则类型 (judge/calc/custom)。
        expression: 规则表达式（含占位符）。
        depend_fields: 依赖的字段 ID 列表。
        system_prompt: 系统提示词（judge/custom 使用）。
        session: 数据库会话。
        web_search: 可选的网络搜索配置（judge/custom 使用）。
        is_formatted: custom 是否格式化输出（1 时按 output_schema 注入结构）。
        output_schema: custom 格式化输出结构定义。

    Yields:
        Dict: {"event": str, "data": dict}
    """
    logger.info("开始规则调试流: file_id={}, rule_type={}", file_id, rule_type)

    cfg = resolve_model_config(get_config()).analysis
    extra_param_kwargs = {"extra_params": extra_params} if extra_params is not None else {}

    # ── Step 1: 获取依赖字段值 ──
    try:
        if re_extract:
            plan = await build_temporary_extraction_plan(
                file_id, depend_fields, session
            )
            # 先将计划中的 ORM 字段移出 session，避免 rollback 触发属性过期
            if isinstance(session, AsyncSession):
                for _field in getattr(plan, "ordered_fields", ()):
                    if hasattr(_field, "_sa_instance_state") and _field in session:
                        session.expunge(_field)
            await release_read_transaction(session)
            yield {
                "event": "extraction_started",
                "data": {"total": len(plan.ordered_fields)},
            }
            extraction_items = []
            async for item in iter_temporary_extraction_results(plan):
                extraction_items.append(item)
                yield {"event": "extraction_field", "data": item}

            succeeded = sum(1 for item in extraction_items if item["success"])
            yield {
                "event": "extraction_done",
                "data": {
                    "total": len(extraction_items),
                    "succeeded": succeeded,
                    "failed": len(extraction_items) - succeeded,
                },
            }
            items_by_id = {item["field_id"]: item for item in extraction_items}
            # 失败字段按空值处理，统一由下方校验判断是否有可用依赖。
            field_values = {
                field_id: str(item["value"] or "") if item["success"] else ""
                for field_id, item in items_by_id.items()
            }
        else:
            stmt = select(ExtractionResult).where(ExtractionResult.file_id == file_id)
            result = await session.execute(stmt)
            extraction_results = result.scalars().all()
            field_values = {
                er.field_id: er.extracted_value for er in extraction_results
            }
            await release_read_transaction(session)

        input_values: Dict[str, str] = {}
        for fid in depend_fields:
            input_values[fid] = field_values.get(fid, "")

        yield {
            "event": "input_values",
            "data": {"input_values": input_values, "depend_fields": depend_fields},
        }

        # 校验依赖字段值
        is_valid, validate_reason = validate_field_values(
            rule_type, depend_fields, field_values
        )
        if not is_valid:
            yield {
                "event": "error",
                "data": {"message": f"字段校验失败: {validate_reason}"},
            }
            return
    except Exception as e:
        logger.error("规则调试 - 获取字段值失败: {}", e)
        yield {"event": "error", "data": {"message": f"获取字段值失败: {e}"}}
        return

    # ── Step 2: 解析表达式 ──
    try:
        resolved = resolve_expression(expression, field_values)
        yield {
            "event": "resolved_expression",
            "data": {
                "original_expression": expression,
                "resolved_expression": resolved,
            },
        }
    except Exception as e:
        logger.error("规则调试 - 表达式解析失败: {}", e)
        yield {"event": "error", "data": {"message": f"表达式解析失败: {e}"}}
        return

    # ── Judge 类型：LLM 调用 ──
    if rule_type == "judge":
        # Step 2.5: 网络搜索（启用时）
        if web_search and web_search.get("enabled"):
            resolved, ws_ref = await apply_web_search(resolved, web_search, field_values)
            yield {"event": "web_search", "data": ws_ref or {}}

        # Step 3: 组装 prompt
        try:
            user_prompt = build_judge_prompt(resolved)

            sys_prompt = (system_prompt or "").strip()
            yield {
                "event": "prompt",
                "data": {
                    "system_prompt": sys_prompt,
                    "user_prompt": user_prompt,
                },
            }
        except Exception as e:
            logger.error("规则调试 - 组装 prompt 失败: {}", e)
            yield {"event": "error", "data": {"message": f"组装 prompt 失败: {e}"}}
            return

        # Step 4: 调用 LLM
        try:
            parts = []
            if sys_prompt:
                messages = [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ]
            else:
                messages = None
            async with aclosing(
                chat_completion_stream_events(
                    "" if messages else user_prompt,
                    messages=messages,
                    timeout=cfg.judge_timeout,
                    config_group="analysis",
                    **extra_param_kwargs,
                )
            ) as stream:
                async for part in stream:
                    if part["type"] == "reasoning":
                        yield {"event": "llm_reasoning_delta", "data": {"content": part["content"]}}
                    else:
                        parts.append(part["content"])
                        yield {"event": "llm_delta", "data": {"content": part["content"]}}
            raw_response = "".join(parts).strip()

            yield {
                "event": "llm_response",
                "data": {"raw_response": raw_response},
            }
        except Exception as e:
            logger.error("规则调试 - LLM 调用失败: {}", e)
            yield {"event": "error", "data": {"message": f"LLM 调用失败: {e}"}}
            return

        # Step 5: 解析 LLM 结果
        try:
            # 复用 execute_judge 的 JSON 解析逻辑
            response = raw_response
            json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", response, re.DOTALL)
            if json_match:
                response = json_match.group(1)

            result_value = ""
            reason = ""
            parsed = False

            try:
                data = json.loads(response)
                result_raw = str(data.get("result", "")).lower().strip()
                reason = normalize_cjk_quotes(str(data.get("reason", "")).strip())
                if "true" in result_raw or "是" in result_raw:
                    result_value = "true"
                elif "false" in result_raw or "否" in result_raw:
                    result_value = "false"
                else:
                    result_value = result_raw
                parsed = True
            except json.JSONDecodeError:
                pass

            if not parsed:
                json_obj_match = re.search(
                    r"\{[^{}]*\"result\"[^{}]*\}", response, re.DOTALL
                )
                if json_obj_match:
                    try:
                        data = json.loads(json_obj_match.group())
                        result_raw = str(data.get("result", "")).lower().strip()
                        reason = normalize_cjk_quotes(str(data.get("reason", "")).strip())
                        if "true" in result_raw or "是" in result_raw:
                            result_value = "true"
                        elif "false" in result_raw or "否" in result_raw:
                            result_value = "false"
                        else:
                            result_value = result_raw
                        parsed = True
                    except json.JSONDecodeError:
                        pass

            if not parsed:
                result_value, reason = _salvage_judge_result(raw_response)

            yield {
                "event": "result",
                "data": {"result_value": result_value, "reason": reason},
            }
        except Exception as e:
            logger.error("规则调试 - 结果解析失败: {}", e)
            yield {"event": "error", "data": {"message": f"结果解析失败: {e}"}}
            return

    # ── Calc 类型：直接计算 ──
    elif rule_type == "calc":
        # Step 3: 计算
        try:
            result_value, reason = await execute_calc(resolved, cfg.calc_precision)
            yield {
                "event": "result",
                "data": {"result_value": result_value, "reason": reason},
            }
        except Exception as e:
            logger.error("规则调试 - 计算失败: {}", e)
            yield {"event": "error", "data": {"message": f"计算失败: {e}"}}
            return

    # ── Custom 类型：LLM 自由生成（含格式化） ──
    elif rule_type == "custom":
        # Step 2.5: 网络搜索（启用时）
        if web_search and web_search.get("enabled"):
            resolved, ws_ref = await apply_web_search(resolved, web_search, field_values)
            yield {"event": "web_search", "data": ws_ref or {}}

        # Step 3: 组装 prompt（复用 execute_custom 的组装逻辑）
        try:
            user_prompt = _build_custom_prompt(resolved, bool(is_formatted), output_schema)
            sys_prompt = (system_prompt or "").strip()
            yield {
                "event": "prompt",
                "data": {"system_prompt": sys_prompt, "user_prompt": user_prompt},
            }
        except Exception as e:
            logger.error("规则调试 - 组装 custom prompt 失败: {}", e)
            yield {"event": "error", "data": {"message": f"组装 prompt 失败: {e}"}}
            return

        # Step 4: 调用 LLM
        try:
            parts = []
            if sys_prompt:
                messages = [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_prompt},
                ]
            else:
                messages = None
            async with aclosing(
                chat_completion_stream_events(
                    "" if messages else user_prompt,
                    messages=messages,
                    timeout=cfg.judge_timeout,
                    config_group="analysis",
                    **extra_param_kwargs,
                )
            ) as stream:
                async for part in stream:
                    if part["type"] == "reasoning":
                        yield {"event": "llm_reasoning_delta", "data": {"content": part["content"]}}
                    else:
                        parts.append(part["content"])
                        yield {"event": "llm_delta", "data": {"content": part["content"]}}
            raw_response = "".join(parts).strip()
            yield {"event": "llm_response", "data": {"raw_response": raw_response}}
        except Exception as e:
            logger.error("规则调试 - custom LLM 调用失败: {}", e)
            yield {"event": "error", "data": {"message": f"LLM 调用失败: {e}"}}
            return

        # Step 5: 解析结果
        try:
            value, reason = parse_custom_json_response(raw_response)
            yield {"event": "result", "data": {"result_value": value, "reason": reason}}
        except Exception as e:
            logger.error("规则调试 - custom 结果解析失败: {}", e)
            yield {"event": "error", "data": {"message": f"结果解析失败: {e}"}}
            return

    else:
        yield {
            "event": "error",
            "data": {"message": f"未知规则类型: {rule_type}"},
        }
        return

    # ── Done ──
    yield {"event": "done", "data": {}}
