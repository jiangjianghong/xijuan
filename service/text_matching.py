"""文本检索共用受控正则/字面量匹配与原文坐标投影。

安全约束（Bug 37）：
- 关键词长度上限 ``MAX_KEYWORD_LENGTH``（默认 256）；
- 无正则元字符或显式 ``use_regex=False`` 的关键词走字面量快路径；
- 正则模式经静态嵌套量词检测拒绝指数回溯危险表达式，运行时统一走
  ``regex`` 库并携带 ``timeout=0.2``；
- ``TextProjection.has_match()`` 首命中即短路，不收集全量 spans。
"""

from array import array
from bisect import bisect_left
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
import re
from typing import Iterator, Tuple

from loguru import logger
import regex

MAX_KEYWORD_LENGTH = 256
REGEX_TIMEOUT_SECONDS = 0.2

_REGEX_META_CHARS = frozenset(r"\.^$*+?{}[]|()")
_QUANTIFIER_BRACE_RE = re.compile(r"\{(\d+)(?:,(\d*))?\}")
_INLINE_FLAG_CHARS = frozenset("aiLmsuxV-")


def _is_horizontal_space(char: str) -> bool:
    return char.isspace() and char not in "\r\n\v\f\u0085\u2028\u2029"


def strip_horizontal_space(text: str) -> str:
    """只忽略横向排版空白，保留换行、段落及页边界。"""
    return "".join(c for c in text if not _is_horizontal_space(c))


def is_literal_keyword(keyword: str) -> bool:
    """判断关键词是否不含任何正则元字符（可走字面量快路径）。"""
    return not any(c in _REGEX_META_CHARS for c in keyword)


def _validate_keyword_length(keyword: str) -> None:
    if len(keyword) > MAX_KEYWORD_LENGTH:
        raise ValueError(
            f"关键词长度超过上限（{len(keyword)} > {MAX_KEYWORD_LENGTH}）："
            f"请缩短至 {MAX_KEYWORD_LENGTH} 字符以内"
        )


def _compact_pattern(keyword: str) -> str:
    """只忽略模式里的普通行内空格，保护转义、字符组和扩展模式注释。"""
    if re.search(r"\(\?[aiLmsux-]*x", keyword):
        return keyword
    output = []
    escaped = False
    in_class = False
    for char in keyword:
        if escaped:
            output.append(char)
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        if in_class or not _is_horizontal_space(char):
            output.append(char)
    return "".join(output)


def _parse_quantifier(pattern: str, index: int) -> Tuple[int, int | None, int, bool] | None:
    """解析位于 index 的量词，返回 (min_rep, max_rep, next_index, possessive)。

    不是合法量词（例如孤立的 ``{foo}``）时返回 ``None``。
    """
    ch = pattern[index]
    if ch == "*":
        min_rep, max_rep, nxt = 0, None, index + 1
    elif ch == "+":
        min_rep, max_rep, nxt = 1, None, index + 1
    elif ch == "?":
        min_rep, max_rep, nxt = 0, 1, index + 1
    elif ch == "{":
        m = _QUANTIFIER_BRACE_RE.match(pattern, index)
        if not m:
            return None
        min_rep = int(m.group(1))
        if m.group(2) is None:
            max_rep = min_rep
        elif m.group(2) == "":
            max_rep = None
        else:
            max_rep = int(m.group(2))
        nxt = m.end()
    else:
        return None

    possessive = False
    if nxt < len(pattern):
        if pattern[nxt] == "+":
            possessive = True
            nxt += 1
        elif pattern[nxt] == "?":
            nxt += 1
    return min_rep, max_rep, nxt, possessive


def has_nested_quantifier(pattern: str) -> bool:
    """线性扫描正则模式，静态检测可能引发 ReDoS 的嵌套量词。

    说明：
    - 正确跳过转义字符、``\\p{...}`` 属性、字符组 ``[...]`` 与注释 ``(?#...)``；
    - 原子组 ``(?>...)`` 与占有量词（``++``/``*+``/``{m,n}+``）不回溯，不判定为危险；
    - 当分组内含有可变重复量词（``+``/``*``/``?``/``{m,}``/``{m,n}`` 且 ``m != n``），
      且该分组外层又被可重复多次的非占有量词（无界或 ``max_rep >= 2``）修饰时返回 ``True``。
    """
    n = len(pattern)
    i = 0
    in_class = False
    class_start = False
    # 栈元素：(is_atomic, has_variable_quantifier)
    stack: list[list[bool]] = []
    last_was_group = False
    last_group_has_var_quant = False

    while i < n:
        ch = pattern[i]

        if in_class:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "]" and not class_start:
                in_class = False
            class_start = False
            i += 1
            continue

        if ch == "\\":
            # \p{...} / \P{...} 中的花括号不是量词
            if i + 2 < n and pattern[i + 1] in ("p", "P") and pattern[i + 2] == "{":
                close = pattern.find("}", i + 3)
                i = close + 1 if close != -1 else n
            else:
                i += 2 if i + 1 < n else 1
            last_was_group = False
            last_group_has_var_quant = False
            continue

        if ch == "[":
            in_class = True
            class_start = True
            if i + 1 < n and pattern[i + 1] == "^":
                i += 2
            else:
                i += 1
            last_was_group = False
            last_group_has_var_quant = False
            continue

        if ch == "(":
            is_atomic = False
            if i + 1 < n and pattern[i + 1] == "?":
                if i + 2 >= n:
                    i += 2
                    last_was_group = False
                    last_group_has_var_quant = False
                    continue
                nxt = pattern[i + 2]
                if nxt == "#":
                    # (?#...) 注释直接跳过
                    close = pattern.find(")", i + 3)
                    i = close + 1 if close != -1 else n
                    last_was_group = False
                    last_group_has_var_quant = False
                    continue
                if nxt == ">":
                    is_atomic = True
                    i += 3
                elif nxt == ":":
                    i += 3
                elif nxt in ("=", "!"):
                    i += 3
                elif nxt == "<":
                    if i + 3 < n and pattern[i + 3] in ("=", "!"):
                        i += 4
                    else:
                        close = pattern.find(">", i + 3)
                        i = close + 1 if close != -1 else n
                elif nxt == "P":
                    if i + 3 < n and pattern[i + 3] == "<":
                        close = pattern.find(">", i + 4)
                        i = close + 1 if close != -1 else n
                    elif i + 3 < n and pattern[i + 3] == "=":
                        # (?P=name) 反向引用不是新分组
                        close = pattern.find(")", i + 4)
                        i = close + 1 if close != -1 else n
                        last_was_group = False
                        last_group_has_var_quant = False
                        continue
                    else:
                        i += 3
                elif nxt in _INLINE_FLAG_CHARS:
                    j = i + 2
                    while j < n and pattern[j] in _INLINE_FLAG_CHARS:
                        j += 1
                    if j < n and pattern[j] == ")":
                        # 纯内联标志 (?i)，不是分组
                        i = j + 1
                        last_was_group = False
                        last_group_has_var_quant = False
                        continue
                    if j < n and pattern[j] == ":":
                        i = j + 1
                    else:
                        i += 2
                else:
                    i += 2
            else:
                i += 1
            stack.append([is_atomic, False])
            last_was_group = False
            last_group_has_var_quant = False
            continue

        if ch == ")":
            i += 1
            if not stack:
                last_was_group = False
                last_group_has_var_quant = False
                continue
            is_atomic, inner_has_var = stack.pop()
            exposed_var = False if is_atomic else inner_has_var
            last_was_group = True
            last_group_has_var_quant = exposed_var
            if exposed_var and stack:
                stack[-1][1] = True
            continue

        if ch in ("*", "+", "?", "{"):
            parsed = _parse_quantifier(pattern, i)
            if parsed is not None:
                min_rep, max_rep, nxt, possessive = parsed
                i = nxt
                if not possessive:
                    can_repeat_multiple = max_rep is None or max_rep >= 2
                    is_variable = max_rep is None or max_rep != min_rep
                    if last_was_group and last_group_has_var_quant and can_repeat_multiple:
                        return True
                    if is_variable and stack:
                        stack[-1][1] = True
                last_was_group = False
                last_group_has_var_quant = False
                continue

        i += 1
        last_was_group = False
        last_group_has_var_quant = False

    return False


@lru_cache(maxsize=512)
def compile_keyword(
    keyword: str,
    case_sensitive: bool = True,
    ignore_whitespace: bool = False,
    *,
    use_regex: bool | None = None,
) -> regex.Pattern:
    """编译关键词为受控 ``regex.Pattern``；错误或危险表达式抛出中文 ``ValueError``。

    - 长度限制：``len(keyword) <= MAX_KEYWORD_LENGTH``（256）。
    - 字面量快路径：当 ``use_regex=False`` 或 ``use_regex is None`` 且不含正则元字符时，
      走 ``re.escape`` 编译（线性匹配，零回溯风险）。
    - 正则模式：先经 ``has_nested_quantifier`` 静态检测拦截嵌套量词 ReDoS，
      再交由 ``regex.compile`` 编译（运行时统一携带 ``timeout=REGEX_TIMEOUT_SECONDS``）。
    """
    _validate_keyword_length(keyword)
    flags = 0 if case_sensitive else regex.IGNORECASE
    literal_mode = (use_regex is False) or (use_regex is None and is_literal_keyword(keyword))

    if literal_mode:
        target = strip_horizontal_space(keyword) if ignore_whitespace else keyword
        return regex.compile(re.escape(target), flags)

    target = _compact_pattern(keyword) if ignore_whitespace else keyword
    if has_nested_quantifier(target):
        raise ValueError(f"关键词正则存在回溯风险（嵌套量词）「{keyword}」")
    try:
        return regex.compile(target, flags)
    except regex.error as exc:
        raise ValueError(f"关键词正则无效「{keyword}」：{exc}") from exc


def _safe_search(
    pattern: regex.Pattern,
    text: str,
    keyword: str,
    *,
    fullmatch: bool = False,
) -> regex.Match | None:
    """执行带超时保护的正则单次匹配；超时时记录告警并返回 ``None``。"""
    try:
        if fullmatch:
            return pattern.fullmatch(text, timeout=REGEX_TIMEOUT_SECONDS)
        return pattern.search(text, timeout=REGEX_TIMEOUT_SECONDS)
    except TimeoutError:
        logger.warning(
            "正则匹配超时（>{}s），已中止关键词「{}」", REGEX_TIMEOUT_SECONDS, keyword
        )
        return None


def _iter_matches(pattern: regex.Pattern, text: str, keyword: str) -> Iterator[regex.Match]:
    """执行带超时保护的正则迭代匹配；超时时记录告警并终止迭代。"""
    try:
        for match in pattern.finditer(text, timeout=REGEX_TIMEOUT_SECONDS):
            yield match
    except TimeoutError:
        logger.warning(
            "正则扫描超时（>{}s），已中止关键词「{}」", REGEX_TIMEOUT_SECONDS, keyword
        )


def _pattern_has_nonzero_match(pattern: regex.Pattern, text: str, keyword: str) -> bool:
    """短路判断是否存在至少一个非零长度匹配。"""
    try:
        match = pattern.search(text, timeout=REGEX_TIMEOUT_SECONDS)
        if match is None:
            return False
        if match.start() != match.end():
            return True
        # 极少数零长度正则（如 ^ / a*）首命中为空串，继续寻找首个非零命中。
        for candidate in pattern.finditer(text, timeout=REGEX_TIMEOUT_SECONDS):
            if candidate.start() != candidate.end():
                return True
        return False
    except TimeoutError:
        logger.warning(
            "正则匹配超时（>{}s），已中止关键词「{}」", REGEX_TIMEOUT_SECONDS, keyword
        )
        return False


def _iter_literal_spans(text: str, needle: str) -> Iterator[Tuple[int, int]]:
    """纯字面量线性子串查找（大小写敏感，零正则开销）。"""
    step = len(needle)
    pos = 0
    while True:
        idx = text.find(needle, pos)
        if idx == -1:
            return
        yield idx, idx + step
        pos = idx + step


def _literal_contains(text: str, needle: str, case_sensitive: bool) -> bool | None:
    """字面量短路包含检测；非 ASCII 大小写不敏感时返回 ``None`` 交由 regex 折叠。"""
    if case_sensitive:
        return needle in text
    if needle.isascii():
        return needle.lower() in text.lower()
    return None


@dataclass(frozen=True)
class TextProjection:
    text: str
    offsets: array
    ignore_whitespace: bool = False
    original: str = ""

    @classmethod
    def build(cls, text: str, ignore_whitespace: bool = False):
        if not ignore_whitespace:
            return cls(text, array("Q"), False, text)
        offsets = array("Q", (i for i, c in enumerate(text) if not _is_horizontal_space(c)))
        return cls("".join(text[i] for i in offsets), offsets, True, text)

    def has_match(
        self,
        keyword: str,
        case_sensitive: bool = True,
        *,
        use_regex: bool | None = None,
    ) -> bool:
        """短路判断关键词是否命中（首个非零长度命中即返回 ``True``）。

        相比 ``next(self.spans(...), None)``：
        - 不收集也不排序全量 spans；
        - ``ignore_whitespace=True`` 下投影命中即直接返回，不再重复扫描原文；
        - 字面量走子串快路径，正则走 ``regex.search(..., timeout=0.2)``。
        """
        if not keyword:
            return False
        _validate_keyword_length(keyword)
        literal_mode = (use_regex is False) or (use_regex is None and is_literal_keyword(keyword))

        if literal_mode:
            if self.ignore_whitespace:
                compact = strip_horizontal_space(keyword)
                if compact:
                    fast = _literal_contains(self.text, compact, case_sensitive)
                    if fast is True:
                        return True
                    if fast is None:
                        pat = compile_keyword(keyword, case_sensitive, True, use_regex=False)
                        if _pattern_has_nonzero_match(pat, self.text, keyword):
                            return True
            else:
                fast = _literal_contains(self.text, keyword, case_sensitive)
                if fast is not None:
                    return fast
                pat = compile_keyword(keyword, case_sensitive, False, use_regex=False)
                return _pattern_has_nonzero_match(pat, self.text, keyword)

            # 投影未命中时回退原文匹配（保留全空白或显式空格关键词语义）
            fast_orig = _literal_contains(self.original, keyword, case_sensitive)
            if fast_orig is not None:
                return fast_orig
            orig_pat = compile_keyword(keyword, case_sensitive, False, use_regex=False)
            return _pattern_has_nonzero_match(orig_pat, self.original, keyword)

        pattern = compile_keyword(keyword, case_sensitive, self.ignore_whitespace, use_regex=True)
        if _pattern_has_nonzero_match(pattern, self.text, keyword):
            return True
        if self.ignore_whitespace:
            orig_pattern = compile_keyword(keyword, case_sensitive, False, use_regex=True)
            return _pattern_has_nonzero_match(orig_pattern, self.original, keyword)
        return False

    def spans(
        self,
        keyword: str,
        case_sensitive: bool = True,
        *,
        use_regex: bool | None = None,
    ):
        """投影上匹配后恢复原文半开区间；忽略零长度命中。"""
        if not keyword:
            return
        _validate_keyword_length(keyword)
        literal_mode = (use_regex is False) or (use_regex is None and is_literal_keyword(keyword))

        if literal_mode and case_sensitive:
            if not self.ignore_whitespace:
                yield from _iter_literal_spans(self.text, keyword)
                return
            spans = set()
            compact = strip_horizontal_space(keyword)
            if compact:
                for start, end in _iter_literal_spans(self.text, compact):
                    spans.add((self.offsets[start], self.offsets[end - 1] + 1))
            for start, end in _iter_literal_spans(self.original, keyword):
                spans.add((start, end))
            yield from sorted(spans)
            return

        spans = set()
        if not (literal_mode and self.ignore_whitespace and not strip_horizontal_space(keyword)):
            pattern = compile_keyword(
                keyword, case_sensitive, self.ignore_whitespace, use_regex=not literal_mode
            )
            for match in _iter_matches(pattern, self.text, keyword):
                start, end = match.span()
                if start == end:
                    continue
                if self.ignore_whitespace:
                    spans.add((self.offsets[start], self.offsets[end - 1] + 1))
                else:
                    yield start, end
        if self.ignore_whitespace:
            # 原文匹配与投影匹配取并集：显式要求空格的正则仍能命中。
            orig_pattern = compile_keyword(
                keyword, case_sensitive, False, use_regex=not literal_mode
            )
            for match in _iter_matches(orig_pattern, self.original, keyword):
                if match.start() != match.end():
                    spans.add(match.span())
            yield from sorted(spans)

    def literal_spans(self, literal: str, start: int = 0, end: int | None = None,
                      require_end: bool = True, from_end: bool = False):
        """按字面量查找指定原文窗口，并在启用空白容忍时忽略横向空白。

        ``require_end=False`` 用于前向边界：停止词起点落入窗口即可截断，
        即使停止词末端越过窗口也不能漏掉。``from_end=True`` 只返回窗口内
        最靠近末端的一次命中，适合反向边界判断。
        """
        use_projection = self.ignore_whitespace
        if use_projection:
            compact_literal = strip_horizontal_space(literal)
            if compact_literal:
                literal = compact_literal
            else:
                # 全是横向空白时保留停止词的字面量语义，避免配置项静默失效。
                use_projection = False
        if end is None:
            end = len(self.original)
        if end < start:
            return
        if not literal:
            boundary = end if from_end else start
            yield boundary, boundary
            return
        if end == start:
            return

        if use_projection:
            search_start = bisect_left(self.offsets, start)
            projected_end = bisect_left(self.offsets, end)
            search_text = self.text
        else:
            search_start = start
            projected_end = end
            search_text = self.original

        while search_start < projected_end:
            if from_end:
                match_start = search_text.rfind(literal, search_start, projected_end)
            else:
                # require_end=False 允许停止词末端越出窗口，但起点必须落在窗口内，
                # 因此把 find 上界放宽一个字面量长度而不是扫描到全文末尾。
                find_end = projected_end if require_end else projected_end + len(literal) - 1
                match_start = search_text.find(literal, search_start, find_end)
            if match_start == -1 or match_start >= projected_end:
                return
            match_end = match_start + len(literal)
            if not require_end or match_end <= projected_end:
                if use_projection:
                    yield self.offsets[match_start], self.offsets[match_end - 1] + 1
                else:
                    yield match_start, match_end
            if from_end:
                return
            # 停止词需要保留重叠命中，才能复现 rfind 的最近字面量边界。
            search_start = match_start + 1


def matches_text(text: str, keyword: str, *, match_type: str = "contains",
                 ignore_whitespace: bool = False, threshold: float = 0.8,
                 case_sensitive: bool = False) -> bool:
    """精确模式全串匹配；模糊模式普通词算相似度、正则按搜索执行。"""
    if not keyword:
        return False
    _validate_keyword_length(keyword)
    original = text or ""
    if match_type == "exact":
        pattern = compile_keyword(keyword, True, ignore_whitespace)
        projected = strip_horizontal_space(original) if ignore_whitespace else original
        if not (ignore_whitespace and is_literal_keyword(keyword) and not strip_horizontal_space(keyword)):
            match = _safe_search(pattern, projected, keyword, fullmatch=True)
            if match and match.start() != match.end():
                return True
        if ignore_whitespace:
            orig_pattern = compile_keyword(keyword, True, False)
            original_match = _safe_search(orig_pattern, original, keyword, fullmatch=True)
            return bool(original_match and original_match.start() != original_match.end())
        return False
    if match_type == "fuzzy" and is_literal_keyword(keyword):
        projected = strip_horizontal_space(original) if ignore_whitespace else original
        needle = strip_horizontal_space(keyword) if ignore_whitespace else keyword
        return SequenceMatcher(None, projected, needle).ratio() >= threshold
    return TextProjection.build(original, ignore_whitespace).has_match(keyword, case_sensitive)
