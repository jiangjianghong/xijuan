"""析卷智能体使用的安全高精度数学计算器。"""

from __future__ import annotations

import ast
import math
from decimal import (
    Decimal,
    DecimalException,
    InvalidOperation,
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_UP,
    localcontext,
)
from typing import Any


MAX_EXPRESSION_LENGTH = 2000
MAX_AST_NODES = 500
MAX_AST_DEPTH = 32
MAX_EXPONENT_ABS = Decimal("1000")
MAX_EXP_ARG = 700.0
MAX_COLLECTION_ITEMS = 500
MAX_PRECISION = 12
WORK_PRECISION = 34
DISPLAY_PRECISION = 28

_CHAR_TRANSLATION = str.maketrans({
    "×": "*",
    "÷": "/",
    "（": "(",
    "）": ")",
    "［": "[",
    "］": "]",
    "＋": "+",
    "－": "-",
    "−": "-",
    "，": ",",
})

_CONSTANTS: dict[str, Decimal] = {
    "pi": Decimal("3.141592653589793238462643383279502884"),
    "e": Decimal("2.718281828459045235360287471352662498"),
}


def _ensure_finite(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("计算结果超出有限数值范围")
    return Decimal("0") if value == 0 else value


def _to_float(value: Decimal, func_name: str) -> float:
    try:
        num = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{func_name} 参数超出可计算范围") from exc
    if not math.isfinite(num):
        raise ValueError(f"{func_name} 参数超出可计算范围")
    return num


def _from_float(value: float, func_name: str) -> Decimal:
    if not math.isfinite(value):
        raise ValueError(f"{func_name} 计算结果不是有限实数")
    result = Decimal(str(value))
    return Decimal("0") if result == 0 else result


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
        if base < 0:
            int_exp = int(exponent)
            result = base ** int_exp
        else:
            result = base ** exponent
    except (DecimalException, OverflowError, ValueError) as exc:
        raise ValueError(f"乘方计算溢出或无效: {exc}") from exc
    return _ensure_finite(result)


def _flatten_numbers(args: list[Decimal | list[Decimal]], func_name: str) -> list[Decimal]:
    if not args:
        raise ValueError(f"{func_name} 至少需要 1 个数值参数")
    values: list[Decimal] = []
    if len(args) == 1 and isinstance(args[0], list):
        values = args[0]
    else:
        for arg in args:
            if isinstance(arg, list):
                raise ValueError(f"{func_name} 不能混用列表与独立数值参数")
            values.append(arg)
    if not values:
        raise ValueError(f"{func_name} 不能为空")
    if len(values) > MAX_COLLECTION_ITEMS:
        raise ValueError(f"{func_name} 最多支持 {MAX_COLLECTION_ITEMS} 个数值")
    return values


def _require_scalars(args: list[Decimal | list[Decimal]], func_name: str, min_args: int, max_args: int) -> list[Decimal]:
    if not (min_args <= len(args) <= max_args):
        if min_args == max_args:
            raise ValueError(f"{func_name} 需要 {min_args} 个参数")
        raise ValueError(f"{func_name} 需要 {min_args} 到 {max_args} 个参数")
    scalars: list[Decimal] = []
    for arg in args:
        if isinstance(arg, list):
            raise ValueError(f"{func_name} 不接受列表参数")
        scalars.append(arg)
    return scalars


def _round_decimal(value: Decimal, ndigits: int) -> Decimal:
    if not -MAX_PRECISION <= ndigits <= MAX_PRECISION:
        raise ValueError(f"round 小数位数必须在 {-MAX_PRECISION} 到 {MAX_PRECISION} 之间")
    quantum = Decimal("1") if ndigits == 0 else Decimal(10) ** (-ndigits)
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, WORK_PRECISION + MAX_PRECISION + 10)
        try:
            rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ValueError("数值过大，无法按指定小数位数四舍五入") from exc
    return Decimal("0") if rounded == 0 else rounded


def _call_function(name: str, args: list[Decimal | list[Decimal]]) -> Decimal:
    func = name.lower()

    if func == "sum":
        values = _flatten_numbers(args, "sum")
        return _ensure_finite(sum(values, Decimal("0")))
    if func in {"avg", "mean"}:
        values = _flatten_numbers(args, func)
        return _ensure_finite(sum(values, Decimal("0")) / Decimal(len(values)))
    if func == "min":
        values = _flatten_numbers(args, "min")
        return min(values)
    if func == "max":
        values = _flatten_numbers(args, "max")
        return max(values)

    if func == "abs":
        (x,) = _require_scalars(args, "abs", 1, 1)
        return abs(x)
    if func == "round":
        scalars = _require_scalars(args, "round", 1, 2)
        ndigits = 0
        if len(scalars) == 2:
            if scalars[1] != scalars[1].to_integral_value():
                raise ValueError("round 的第二个参数必须是整数")
            ndigits = int(scalars[1])
        return _round_decimal(scalars[0], ndigits)
    if func == "floor":
        (x,) = _require_scalars(args, "floor", 1, 1)
        return _ensure_finite(x.to_integral_value(rounding=ROUND_FLOOR))
    if func == "ceil":
        (x,) = _require_scalars(args, "ceil", 1, 1)
        return _ensure_finite(x.to_integral_value(rounding=ROUND_CEILING))
    if func == "sqrt":
        (x,) = _require_scalars(args, "sqrt", 1, 1)
        if x < 0:
            raise ValueError("sqrt 参数不能为负数")
        return _ensure_finite(x.sqrt())
    if func == "pow":
        base, exponent = _require_scalars(args, "pow", 2, 2)
        return _safe_pow(base, exponent)

    if func == "ln":
        (x,) = _require_scalars(args, "ln", 1, 1)
        if x <= 0:
            raise ValueError("ln 参数必须大于 0")
        return _from_float(math.log(_to_float(x, "ln")), "ln")
    if func == "log":
        scalars = _require_scalars(args, "log", 1, 2)
        if scalars[0] <= 0:
            raise ValueError("log 参数必须大于 0")
        x_val = _to_float(scalars[0], "log")
        if len(scalars) == 1:
            return _from_float(math.log(x_val), "log")
        if scalars[1] <= 0 or scalars[1] == 1:
            raise ValueError("log 底数必须大于 0 且不等于 1")
        base_val = _to_float(scalars[1], "log")
        try:
            result = math.log(x_val, base_val)
        except (ZeroDivisionError, ValueError, OverflowError) as exc:
            raise ValueError("log 底数过于接近 1 或参数超出可计算范围") from exc
        return _from_float(result, "log")
    if func == "log10":
        (x,) = _require_scalars(args, "log10", 1, 1)
        if x <= 0:
            raise ValueError("log10 参数必须大于 0")
        return _from_float(math.log10(_to_float(x, "log10")), "log10")
    if func == "exp":
        (x,) = _require_scalars(args, "exp", 1, 1)
        x_val = _to_float(x, "exp")
        if abs(x_val) > MAX_EXP_ARG:
            raise ValueError(f"exp 参数绝对值不能超过 {int(MAX_EXP_ARG)}")
        return _from_float(math.exp(x_val), "exp")
    if func == "sin":
        (x,) = _require_scalars(args, "sin", 1, 1)
        return _from_float(math.sin(_to_float(x, "sin")), "sin")
    if func == "cos":
        (x,) = _require_scalars(args, "cos", 1, 1)
        return _from_float(math.cos(_to_float(x, "cos")), "cos")
    if func == "tan":
        (x,) = _require_scalars(args, "tan", 1, 1)
        return _from_float(math.tan(_to_float(x, "tan")), "tan")

    raise ValueError(f"不支持的函数: {name}")


def _validate_ast_limits(tree: ast.AST) -> None:
    node_count = 0
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise ValueError("表达式过于复杂，超出允许长度")
        if depth > MAX_AST_DEPTH:
            raise ValueError("表达式嵌套层级过深")
        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))


def _eval_node(node: ast.AST, *, allow_list: bool = False) -> Decimal | list[Decimal]:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)

    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ValueError("表达式仅支持数字常量")
        if isinstance(node.value, float) and not math.isfinite(node.value):
            raise ValueError("数字常量必须是有限实数")
        try:
            return Decimal(node.value) if isinstance(node.value, int) else Decimal(str(node.value))
        except InvalidOperation as exc:
            raise ValueError("无效的数字常量") from exc

    if isinstance(node, ast.Name):
        key = node.id.lower()
        if key in _CONSTANTS:
            return _CONSTANTS[key]
        raise ValueError(f"不支持的变量或常量: {node.id}")

    if isinstance(node, ast.List):
        if not allow_list:
            raise ValueError("列表仅允许作为 sum/avg/mean/min/max 的参数")
        if len(node.elts) > MAX_COLLECTION_ITEMS:
            raise ValueError(f"列表最多支持 {MAX_COLLECTION_ITEMS} 个数值")
        items: list[Decimal] = []
        for element in node.elts:
            evaluated = _eval_node(element)
            assert isinstance(evaluated, Decimal)
            items.append(evaluated)
        return items

    if isinstance(node, ast.Tuple):
        raise ValueError("不支持元组；数字请勿使用千位分隔逗号，多值聚合请使用 sum(...) 等函数")

    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand)
        assert isinstance(operand, Decimal)
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return _ensure_finite(-operand)
        raise ValueError("不支持的一元运算符")

    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.BitXor):
            raise ValueError("不支持 ^ 运算符，乘方请使用 **")
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        assert isinstance(left, Decimal) and isinstance(right, Decimal)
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
            if isinstance(node.op, ast.FloorDiv):
                if right == 0:
                    raise ValueError("除数不能为 0")
                return _ensure_finite((left / right).to_integral_value(rounding=ROUND_FLOOR))
            if isinstance(node.op, ast.Mod):
                if right == 0:
                    raise ValueError("取模除数不能为 0")
                quotient = (left / right).to_integral_value(rounding=ROUND_FLOOR)
                return _ensure_finite(left - quotient * right)
            if isinstance(node.op, ast.Pow):
                return _safe_pow(left, right)
        except DecimalException as exc:
            raise ValueError(f"数值运算溢出或无效: {exc}") from exc
        raise ValueError("不支持的二元运算符")

    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise ValueError("仅支持直接调用内置数学函数")
        if node.keywords:
            raise ValueError("数学函数不支持关键字参数")
        func_name = node.func.id
        allow_list_arg = func_name.lower() in {"sum", "avg", "mean", "min", "max"}
        args = [_eval_node(arg, allow_list=allow_list_arg) for arg in node.args]
        return _call_function(func_name, args)

    raise ValueError(f"不支持的表达式语法: {type(node).__name__}")


def _format_decimal(value: Decimal) -> str:
    value = _ensure_finite(value)
    if value == 0:
        return "0"
    abs_value = abs(value)
    if Decimal("1e-9") <= abs_value < Decimal("1e21"):
        text = format(value, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in {"", "-0"} else text
    return format(value.normalize(), "g")


def _to_json_number(value: Decimal) -> int | float | None:
    if value == value.to_integral_value() and abs(value) <= Decimal("9007199254740991"):
        return int(value)
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def evaluate_expression(expression: str, precision: int | None = None) -> dict[str, Any]:
    """安全计算数学表达式，返回精确十进制结果及可选四舍五入值。"""
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("expression 不能为空")
    raw = expression.strip()
    if len(raw) > MAX_EXPRESSION_LENGTH:
        raise ValueError(f"expression 长度不能超过 {MAX_EXPRESSION_LENGTH} 字符")
    if precision is not None:
        if isinstance(precision, bool) or not isinstance(precision, int) or not 0 <= precision <= MAX_PRECISION:
            raise ValueError(f"precision 必须是 0 到 {MAX_PRECISION} 之间的整数")

    normalized = raw.translate(_CHAR_TRANSLATION)
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"表达式语法错误: {exc.msg}") from exc

    _validate_ast_limits(tree)
    with localcontext() as ctx:
        ctx.prec = WORK_PRECISION
        ctx.Emax = 10000
        ctx.Emin = -10000
        evaluated = _eval_node(tree)
        assert isinstance(evaluated, Decimal)
        _ensure_finite(evaluated)

    with localcontext() as display_ctx:
        display_ctx.prec = DISPLAY_PRECISION
        display_ctx.Emax = 10000
        display_ctx.Emin = -10000
        display_value = _ensure_finite(+evaluated)

    exact_text = _format_decimal(display_value)
    if precision is None:
        return {
            "expression": raw,
            "result": exact_text,
            "numeric": _to_json_number(display_value),
        }

    rounded = _round_decimal(display_value, precision)
    formatted = format(rounded, f".{precision}f")
    if formatted == f"-0.{ '0' * precision }" or formatted == "-0":
        formatted = formatted[1:]
    return {
        "expression": raw,
        "result": formatted,
        "exact_result": exact_text,
        "precision": precision,
        "numeric": _to_json_number(rounded),
    }
