"""受控 AST + Decimal 高精度标量算术求值器（替代 numexpr）。

安全边界：
- 仅允许白名单 AST 节点：Expression / Constant(int|float) / BinOp(+,-,*,/,**) / UnaryOp(+,-)
- 严格拒绝 bool/str/complex/变量/函数/属性/下标/元组/位运算及一切非数值字符
- 严禁先转二进制 float 再转 Decimal：数值常量一律通过 ast.get_source_segment 原文构造 Decimal
- 严禁静默删字符拼数字（如 "2024年金额100万元" 必须抛出 ValueError）
"""

from __future__ import annotations

import ast
import math
import re
from decimal import (
    Decimal,
    DecimalException,
    InvalidOperation,
    ROUND_HALF_UP,
    localcontext,
)

MAX_EXPR_LENGTH = 2048
MAX_AST_NODES = 200
MAX_AST_DEPTH = 20
MAX_EXPONENT_ABS = Decimal("1000")
MAX_PRECISION = 12
WORK_PRECISION = 34
_E_MAX = 10000
_E_MIN = -10000

# 仅归一化常见全角数学符号与减号变体，绝不剔除未知字符
_CHAR_TRANSLATION = str.maketrans({
    "×": "*",
    "÷": "/",
    "（": "(",
    "）": ")",
    "＋": "+",
    "－": "-",
    "−": "-",
    "，": ",",
})

# 仅匹配严格合法的千分位逗号（如 1,234 / 1,234,567.89 / 1,234e2）
_THOUSANDS_NUMBER_RE = re.compile(
    r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?=(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\d,]))"
)
_ALLOWED_CHARS_RE = re.compile(r"^[0-9+\-*/().eE\s]+$")


def _ensure_finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("计算结果超出有限数值范围")
    return Decimal("0") if value == 0 else value


def _check_paren_depth(expr: str) -> None:
    """在调用 ast.parse 前做 O(n) 括号深度预检，避免深嵌套触发解析栈递归。"""
    depth = 0
    for ch in expr:
        if ch == "(":
            depth += 1
            if depth > MAX_AST_DEPTH:
                raise ValueError(f"表达式嵌套层级过深（上限 {MAX_AST_DEPTH}）")
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValueError("表达式括号不匹配")
    if depth != 0:
        raise ValueError("表达式括号不匹配")


def normalize_calc_expression(expression: str) -> str:
    """预处理并严格校验计算表达式。

    仅允许首尾空白、全角运算符归一化及严格千分位逗号（``\\d{1,3}(,\\d{3})+``）。
    含任何中文、非法字母或歧义字符立即抛出 ValueError。
    """
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("计算表达式不能为空")
    raw = expression.strip()
    if len(raw) > MAX_EXPR_LENGTH:
        raise ValueError(f"计算表达式长度不能超过 {MAX_EXPR_LENGTH} 字符")

    translated = raw.translate(_CHAR_TRANSLATION)
    # 只去掉严格符合千分位格式的数字内部逗号，其余逗号保留并由下方白名单拒绝
    cleaned = _THOUSANDS_NUMBER_RE.sub(lambda m: m.group(0).replace(",", ""), translated)
    if not _ALLOWED_CHARS_RE.fullmatch(cleaned):
        raise ValueError(f"计算表达式包含非法字符，无法安全求值: {raw[:100]}")

    _check_paren_depth(cleaned)
    return cleaned


def _validate_ast_limits(tree: ast.AST) -> None:
    """迭代校验 AST 节点总数与嵌套深度，并确保全部节点均在白名单内。"""
    node_count = 0
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise ValueError(f"表达式过于复杂，节点数超过上限 {MAX_AST_NODES}")
        if depth > MAX_AST_DEPTH:
            raise ValueError(f"表达式嵌套层级过深（上限 {MAX_AST_DEPTH}）")

        if isinstance(node, ast.Expression):
            pass
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("表达式仅支持数字常量")
        elif isinstance(node, ast.BinOp):
            if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow)):
                raise ValueError(f"不支持的二元运算符: {type(node.op).__name__}")
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise ValueError(f"不支持的一元运算符: {type(node.op).__name__}")
        elif isinstance(node, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.UAdd, ast.USub)):
            pass
        else:
            raise ValueError(f"不支持的表达式语法: {type(node).__name__}")

        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))


def _safe_pow(base: Decimal, exponent: Decimal) -> Decimal:
    if abs(exponent) > MAX_EXPONENT_ABS:
        raise ValueError(f"乘方指数绝对值不能超过 {MAX_EXPONENT_ABS}")
    if base == 0:
        if exponent < 0:
            raise ValueError("0 不能求负数次幂")
        if exponent == 0:
            return Decimal("1")
        return Decimal("0")
    is_integer_exp = exponent == exponent.to_integral_value()
    if base < 0 and not is_integer_exp:
        raise ValueError("负数不支持非整数次幂")
    try:
        result = base ** int(exponent) if base < 0 else base ** exponent
    except (DecimalException, OverflowError, ValueError) as exc:
        raise ValueError(f"乘方计算溢出或无效: {exc}") from exc
    return _ensure_finite(result)


def _constant_to_decimal(source_expr: str, node: ast.Constant) -> Decimal:
    """从源码 token 原文构造 Decimal，禁止经二进制 float 中转。"""
    if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
        raise ValueError("表达式仅支持数字常量")
    if isinstance(node.value, float) and not math.isfinite(node.value):
        raise ValueError("数字常量必须是有限实数")

    source_text = ast.get_source_segment(source_expr, node)
    if source_text is None:
        if isinstance(node.value, int):
            return Decimal(node.value)
        raise ValueError("无法解析数字常量源码文本")
    token = source_text.strip()
    try:
        return _ensure_finite(Decimal(token))
    except InvalidOperation as exc:
        raise ValueError(f"无效的数字常量: {token}") from exc


def _eval_node(source_expr: str, node: ast.AST) -> Decimal:
    if isinstance(node, ast.Expression):
        return _eval_node(source_expr, node.body)

    if isinstance(node, ast.Constant):
        return _constant_to_decimal(source_expr, node)

    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(source_expr, node.operand)
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return _ensure_finite(-operand)
        raise ValueError("不支持的一元运算符")

    if isinstance(node, ast.BinOp):
        left = _eval_node(source_expr, node.left)
        right = _eval_node(source_expr, node.right)
        try:
            if isinstance(node.op, ast.Add):
                return _ensure_finite(left + right)
            if isinstance(node.op, ast.Sub):
                return _ensure_finite(left - right)
            if isinstance(node.op, ast.Mult):
                return _ensure_finite(left * right)
            if isinstance(node.op, ast.Div):
                if right == 0:
                    raise ValueError("除数不能为 0")
                return _ensure_finite(left / right)
            if isinstance(node.op, ast.Pow):
                return _safe_pow(left, right)
        except DecimalException as exc:
            raise ValueError(f"数值运算溢出或无效: {exc}") from exc
        raise ValueError("不支持的二元运算符")

    raise ValueError(f"不支持的表达式语法: {type(node).__name__}")


def _format_result(value: Decimal, precision: int) -> str:
    """整数保持原整数格式，小数按 precision 以 ROUND_HALF_UP 四舍五入。"""
    value = _ensure_finite(value)
    if value == 0:
        return "0"
    if value == value.to_integral_value():
        return format(value.to_integral_value(), "f")

    quantum = Decimal("1") if precision == 0 else Decimal(10) ** (-precision)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, WORK_PRECISION + precision + 10)
        ctx.Emax = _E_MAX
        ctx.Emin = _E_MIN
        try:
            rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ValueError("数值过大，无法按指定小数位数四舍五入") from exc
    if rounded == 0:
        return "0" if precision == 0 else f"0.{'0' * precision}"
    formatted = format(rounded, f".{precision}f")
    if formatted.startswith("-0") and Decimal(formatted) == 0:
        return formatted[1:]
    return formatted


def safe_eval_arithmetic(expression: str, precision: int = 2) -> str:
    """安全求值纯标量算术表达式并返回格式化字符串。"""
    if isinstance(precision, bool) or not isinstance(precision, int) or not 0 <= precision <= MAX_PRECISION:
        raise ValueError(f"precision 必须是 0 到 {MAX_PRECISION} 之间的整数")

    cleaned = normalize_calc_expression(expression)
    try:
        tree = ast.parse(cleaned, mode="eval")
    except (SyntaxError, RecursionError, MemoryError) as exc:
        raise ValueError(f"表达式语法错误: {exc}") from exc

    _validate_ast_limits(tree)
    with localcontext() as ctx:
        ctx.prec = WORK_PRECISION
        ctx.Emax = _E_MAX
        ctx.Emin = _E_MIN
        value = _eval_node(cleaned, tree)
        value = _ensure_finite(value)

    return _format_result(value, precision)
