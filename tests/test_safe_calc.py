"""Bug 41 回归测试：受控 AST + Decimal 求值器（替代 numexpr）与防拼字校验。"""

from __future__ import annotations

import time
import pytest

import service.analysis_service as analysis_service
from utils.safe_calc import (
    MAX_AST_DEPTH,
    MAX_AST_NODES,
    MAX_EXPR_LENGTH,
    normalize_calc_expression,
    safe_eval_arithmetic,
)


def test_analysis_service_no_longer_imports_numexpr():
    """analysis_service 不再引用 numexpr。"""
    assert not hasattr(analysis_service, "numexpr")


# ── 1. N07 回归：拒绝静默删字符拼数字 ──────────────────────────


@pytest.mark.parametrize(
    "bad_expr",
    [
        "2024年金额100万元",
        "2024年金额100万元 + 1",
        "第1期: 500 + 300",
        "100万元",
        "100%",
        "金额=100",
        "abc",
        "12,34 + 1",
        "1,23,456 + 1",
        "1,2345 + 1",
        "0.1,234 + 1",
        ",100",
        "1,000,",
        "1,234.5,6",
        "__import__('os').system('id')",
        "abs(-1)",
        "True + 1",
        "inf + 1",
        "nan",
        "1 // 2",
        "5 % 2",
        "2 ^ 3",
    ],
)
def test_rejects_illegal_chars_and_syntax(bad_expr):
    """非法字符、歧义逗号与非白名单语法一律抛 ValueError，绝不拼数字。"""
    with pytest.raises(ValueError):
        safe_eval_arithmetic(bad_expr)


@pytest.mark.asyncio
async def test_execute_calc_rejects_n07_and_rule_compute_fails():
    """N07 端到端回归：2024年金额100万元 + 1 必须明确失败而非算出 2024101。"""
    with pytest.raises(ValueError, match="非法字符"):
        await analysis_service.execute_calc("2024年金额100万元")

    with pytest.raises(ValueError, match="非法字符"):
        await analysis_service.execute_calc("第1期: 500 + 300")

    rule = analysis_service.FileRuleSnapshot(
        rule_id="r_calc_n07",
        rule_name="非法金额计算",
        rule_type="calc",
        depend_fields=("f1", "f2"),
        expression="<field_result>f1</field_result> + <field_result>f2</field_result>",
        web_search=None,
        system_prompt="",
        is_formatted=False,
        output_schema=None,
        version=1,
    )
    comp = await analysis_service._compute_file_rule(
        rule, {"f1": "2024年金额100万元", "f2": "1"}, {}, 2
    )
    assert comp.success is False
    assert comp.result == ""
    assert "非法字符" in comp.reason


# ── 2. DoS 安全边界（<5ms 快速拦截） ───────────────────────────


@pytest.mark.parametrize(
    "dos_expr",
    [
        "(" * 500 + "1" + ")" * 500,
        "9**9**9",
        "1+" * 2000 + "1",
        "1+" * (MAX_AST_NODES + 10) + "1",
        "(" * (MAX_AST_DEPTH + 1) + "1" + ")" * (MAX_AST_DEPTH + 1),
        "2**1001",
        "2**-1001",
    ],
)
def test_dos_expressions_rejected_quickly(dos_expr):
    """超长、深嵌套、节点超限与超大指数均在极短时间内安全拒绝。"""
    start = time.perf_counter()
    with pytest.raises(ValueError):
        safe_eval_arithmetic(dos_expr)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert elapsed_ms < 50  # 给 CI 留裕量；正常 < 1ms


# ── 3. 高精度、合法格式与边界运算 ──────────────────────────────


@pytest.mark.parametrize(
    ("expr", "precision", "expected"),
    [
        ("0.1 + 0.2", 2, "0.30"),
        ("1,234.56 + 100", 2, "1334.56"),
        ("1,234,567 + 33", 2, "1234600"),
        ("（1,000＋200）×2÷4", 2, "600"),
        ("1.005", 2, "1.01"),
        ("2.5", 0, "3"),
        ("1.0 + 2.0", 2, "3"),
        ("-0.001", 2, "0.00"),
        ("0 / 5", 2, "0"),
        ("1.5e2 + 50", 2, "200"),
        ("1e-2 + 2e-2", 2, "0.03"),
        # 超过 float64 53 位尾数精度的大整数加减仍保持精确
        ("10000000000000000 + 1", 2, "10000000000000001"),
        ("10000000000000000000 + 0.25", 2, "10000000000000000000.25"),
        # 负数与一元运算符
        ("-10 + +3", 2, "-7"),
        ("0**0", 2, "1"),
        ("(-2)**3", 2, "-8"),
        ("1,000.5e1 + 0.5", 2, "10005.50"),
    ],
)
def test_exact_decimal_arithmetic_and_formatting(expr, precision, expected):
    assert safe_eval_arithmetic(expr, precision=precision) == expected


def test_decimal_overflow_divzero_and_invalid_precision():
    for bad in ("1 / 0", "1e5000", "(-2)**0.5", "0**-1", "", "   ", "1 + "):
        with pytest.raises(ValueError):
            safe_eval_arithmetic(bad)

    for bad_prec in (True, -1, 13, 1.5, "2"):
        with pytest.raises(ValueError):
            safe_eval_arithmetic("1 + 1", precision=bad_prec)


def test_normalize_preserves_clean_formula():
    assert normalize_calc_expression(" 1,234.56 ＋ 100 ") == "1234.56 + 100"
    assert len("1+" * (MAX_EXPR_LENGTH + 1) + "1") > MAX_EXPR_LENGTH


@pytest.mark.asyncio
async def test_execute_calc_happy_path():
    value, reason = await analysis_service.execute_calc("1,234.56 + 100", precision=2)
    assert value == "1334.56"
    assert reason == "计算公式: 1234.56 + 100 = 1334.56"

    value2, reason2 = await analysis_service.execute_calc("0.1 + 0.2", precision=2)
    assert value2 == "0.30"
    assert reason2 == "计算公式: 0.1 + 0.2 = 0.30"
