"""逻辑分析服务测试。"""

from __future__ import annotations

import pytest

from service import analysis_service
from service.analysis_service import resolve_expression


def test_resolve_expression_empty():
    """测试空表达式。"""
    result = resolve_expression("", {})
    assert result == ""


def test_resolve_expression_basic():
    """测试基本占位符替换。"""
    expression = "<field_result>total</field_result> + 100"
    values = {"total": "200"}
    result = resolve_expression(expression, values)
    assert result == "200 + 100"


def test_resolve_expression_multiple():
    """测试多个占位符替换。"""
    expression = "<field_result>a</field_result>*<field_result>b</field_result>"
    values = {"a": "10", "b": "20"}
    result = resolve_expression(expression, values)
    assert result == "10*20"


@pytest.mark.parametrize("method", ["judge", "custom"])
async def test_analysis_prompt_stops_before_call_when_token_budget_is_exceeded(monkeypatch, method):
    from utils.config import AppConfig, get_config, replace_config

    previous = get_config()
    replace_config(AppConfig(
        analysis={"max_context_tokens": 10},
        tokenizer={"encoding": "o200k_base"},
    ))

    async def unexpected_chat(*args, **kwargs):
        raise AssertionError("over-budget prompt must not be sent")

    monkeypatch.setattr(analysis_service, "chat_completion", unexpected_chat)
    try:
        with pytest.raises(ValueError, match="超过 max_context_tokens"):
            if method == "judge":
                await analysis_service.execute_judge("重要字段" * 100)
            else:
                await analysis_service.execute_custom("重要字段" * 100)
    finally:
        replace_config(previous)
