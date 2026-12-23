"""Bug 37 回归测试：ReDoS 防护、超时兜底、字面量快路径、短路匹配与投影缓存复用。"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from service import extraction_service as es
from service import search_ranking as sr
from service import text_matching as tm
from service.extraction_snapshot import ChunkRow, FileExtractionSnapshot
from service.text_matching import (
    MAX_KEYWORD_LENGTH,
    TextProjection,
    compile_keyword,
    has_nested_quantifier,
    is_literal_keyword,
    matches_text,
)


def _chunk(index: int, text: str) -> ChunkRow:
    return ChunkRow(
        chunk_id=f"c{index}",
        chunk_index=index,
        chunk_content=text,
        start_pos=index * 100,
        end_pos=index * 100 + len(text),
        page_num="1",
    )


# ---------------------------------------------------------------------------
# 1. N06 ReDoS 静态嵌套量词检测与 <10ms 快速拒绝
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pattern", [
    r"(a+)+b",
    r"(.*)*金额",
    r"(\d+\s*)+元",
    r"((a+))+b",
    r"(?:a+){2,}",
    r"([a-z]+)+$",
    r"(a(?:b+))+c",
])
@pytest.mark.parametrize("payload", ["a" * 49 + "c", "a" * 100 + "c"])
def test_redos_nested_quantifier_rejected_under_10ms(pattern, payload):
    """嵌套量词模式必须在 <10ms 内被静态检测拒绝，绝不进入回溯。"""
    t0 = time.perf_counter()
    with pytest.raises(ValueError, match="嵌套量词"):
        matches_text(payload, pattern)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 10.0, f"{pattern} 耗时过高: {elapsed_ms:.2f}ms"


@pytest.mark.parametrize("pattern", [
    r"年限为\s*[0-9]+(?:\.[0-9]+)?\s*年",
    r"(项目名称|工程名称)+",
    r"(?:\d{4})+",
    r"(?>a+)+b",
    r"a++b",
    r"[a-z+]+",
    r"\(+a+\)+",
    r"(?i)project\s+name",
    r"(?#注释a+b)正常文本",
])
def test_valid_regex_patterns_not_false_positive(pattern):
    """合法正则（包括可选子组、原子组、占有量词、注释与转义）不被误判。"""
    assert not has_nested_quantifier(pattern)
    assert compile_keyword(pattern) is not None


# ---------------------------------------------------------------------------
# 2. regex 运行时 timeout=0.2 与 asyncio.to_thread 事件循环保护
# ---------------------------------------------------------------------------

def test_regex_runtime_timeout_aborts_ambiguous_backtracking():
    """绕过静态检测的多分支回溯正则依赖 regex timeout=0.2 安全中止。"""
    evil = r"(a|aa)+$"
    # 确保测试样例确实依赖运行时 timeout 兜底
    assert not has_nested_quantifier(evil)
    payload = "a" * 35 + "c"

    t0 = time.perf_counter()
    matched = TextProjection.build(payload).has_match(evil)
    elapsed = time.perf_counter() - t0

    assert matched is False
    assert elapsed < 1.0, f"timeout=0.2 未生效，耗时 {elapsed:.3f}s"


async def test_search_context_offloads_to_thread_without_blocking_event_loop():
    """慢正则在 search_context 中通过 to_thread 执行，主事件循环定时器不被阻塞。"""
    ticks = []

    async def ticker():
        for _ in range(4):
            await asyncio.sleep(0.03)
            ticks.append(time.perf_counter())

    t0 = time.perf_counter()
    task = asyncio.create_task(ticker())
    res = await es.search_context(
        "a" * 35 + "c",
        {"keywords": [r"(a|aa)+$"], "context_before": 0, "context_after": 0},
    )
    await task

    assert res == []
    assert len(ticks) == 4
    # 首个 tick 应在 ~30ms 到达（远小于 200ms 正则超时）
    assert (ticks[0] - t0) < 0.15


# ---------------------------------------------------------------------------
# 3. 关键词长度上限 <= 256
# ---------------------------------------------------------------------------

def test_keyword_length_limit_enforced():
    ok_kw = "a" * MAX_KEYWORD_LENGTH
    too_long = "a" * (MAX_KEYWORD_LENGTH + 1)

    assert compile_keyword(ok_kw) is not None
    assert TextProjection.build(ok_kw).has_match(ok_kw)

    for fn in (
        lambda: compile_keyword(too_long),
        lambda: TextProjection.build("abc").has_match(too_long),
        lambda: list(TextProjection.build("abc").spans(too_long)),
        lambda: matches_text("abc", too_long),
    ):
        with pytest.raises(ValueError, match="关键词长度超过上限"):
            fn()


# ---------------------------------------------------------------------------
# 4. 字面量快路径与兼容语义
# ---------------------------------------------------------------------------

def test_literal_fast_path_and_explicit_use_regex_false():
    assert is_literal_keyword("项目名称")
    assert not is_literal_keyword(r"第\d+年")

    # use_regex=False 时元字符按字面量匹配
    pat = compile_keyword("a+b", use_regex=False)
    assert pat.search("a+b") is not None
    assert pat.search("aaab") is None

    proj = TextProjection.build("aaab")
    assert not proj.has_match("a+b", use_regex=False)
    assert TextProjection.build("xx a+b yy").has_match("a+b", use_regex=False)

    # 非 ASCII 大小写折叠（é ↔ É，与标准库 re.IGNORECASE 语义一致）与纯横向空白关键词
    assert TextProjection.build("CAFÉ 2026").has_match("café", case_sensitive=False)
    assert TextProjection.build("a   b", ignore_whitespace=True).has_match("   ")
    assert list(TextProjection.build("a   b", ignore_whitespace=True).spans("   ")) == [(1, 4)]


# ---------------------------------------------------------------------------
# 5. TextProjection.has_match() 短路优化
# ---------------------------------------------------------------------------

def test_has_match_short_circuits_on_projection_and_zero_length(monkeypatch):
    content = "项目 名称 甲乙丙 项目 名称"
    proj = TextProjection.build(content, ignore_whitespace=True)

    calls = []
    orig_search = tm._pattern_has_nonzero_match

    def spy_search(pattern, text, keyword):
        calls.append(text)
        return orig_search(pattern, text, keyword)

    monkeypatch.setattr(tm, "_pattern_has_nonzero_match", spy_search)
    assert proj.has_match(r"项目\s*名称", case_sensitive=True)
    # 投影首次命中即短路返回，不再第二次扫描 original
    assert len(calls) == 1
    assert calls[0] == proj.text

    # 零长度正则与 spans() 语义一致
    assert not TextProjection.build("bbb").has_match(r"a*")
    assert list(TextProjection.build("bbb").spans(r"a*")) == []
    assert TextProjection.build("bba").has_match(r"a*")
    assert list(TextProjection.build("bba").spans(r"a*")) == [(2, 3)]


def test_has_match_does_not_call_finditer_on_first_hit(monkeypatch):
    """正则首命中非零长度时直接 search 返回，不触发 finditer 全量扫描。"""
    class FakePattern:
        def search(self, text, timeout=None):
            return SimpleNamespace(start=lambda: 1, end=lambda: 3)

        def finditer(self, text, timeout=None):
            raise AssertionError("首命中非零长度时不应调用 finditer")

    monkeypatch.setattr(tm, "compile_keyword", lambda *args, **kwargs: FakePattern())
    assert TextProjection.build("abcdef").has_match(r"ab")


# ---------------------------------------------------------------------------
# 6. FileExtractionSnapshot.chunk_projections 缓存与 1 次构建复用验证
# ---------------------------------------------------------------------------

async def test_chunk_projections_cached_and_reused_across_search_and_ranking(monkeypatch):
    # 故意打乱 chunk_index 顺序，验证配对排序后仍正确
    chunks = (
        _chunk(2, "普通内容 金额"),
        _chunk(0, "项目 名称 招标人"),
        _chunk(1, "项目 名称 工程名称 金额"),
    )
    snapshot = FileExtractionSnapshot(
        file_id="f1",
        type_id="default",
        content="",
        page_mapping=[],
        page_contents={},
        tables=(),
        chunks=chunks,
    )

    build_calls = []
    real_build = TextProjection.build.__func__

    def spy_build(cls, text, ignore_whitespace=False):
        build_calls.append((text, ignore_whitespace))
        return real_build(cls, text, ignore_whitespace)

    monkeypatch.setattr(TextProjection, "build", classmethod(spy_build))

    projections_ws = snapshot.get_chunk_projections(ignore_whitespace=True)
    # 与 snapshot.chunks 按位置对应，共构建 1 轮（3 次）
    assert len(build_calls) == len(chunks)
    # 再次访问命中缓存（返回同一只读 tuple）
    assert snapshot.get_chunk_projections(ignore_whitespace=True) is projections_ws
    assert len(build_calls) == len(chunks)

    # ignore_whitespace=False 独立缓存，互不干扰
    projections_raw = snapshot.chunk_projections
    assert projections_raw is not projections_ws
    assert len(build_calls) == len(chunks) * 2

    # 使用缓存执行 search_chunk_db + compute_keyword_weights + score_segment：0 次额外 build！
    build_calls.clear()
    results = await es.search_chunk_db(
        "f1",
        {
            "keywords": ["项目名称", "工程名称"],
            "ignore_whitespace": True,
            "sort_order": "relevance",
            "max_results": 5,
            "max_total_results": 0,
        },
        snapshot.chunks,
        chunk_projections=projections_ws,
    )
    assert len(build_calls) == 0, f"复用缓存后不应再重建投影: {build_calls}"
    assert [r["chunk_index"] for r in results if r["keyword"] == "项目名称"] == [1, 0]
    assert [r["chunk_index"] for r in results if r["keyword"] == "工程名称"] == [1]
    assert all("_score" not in r and "_projection" not in r for r in results)

    # 无缓存直调 search_chunk_db 也只构建 1 轮而非 3 轮
    build_calls.clear()
    results2 = await es.search_chunk_db(
        "f1",
        {
            "keywords": ["项目名称", "工程名称"],
            "ignore_whitespace": True,
            "sort_order": "relevance",
            "max_results": 5,
            "max_total_results": 0,
        },
        snapshot.chunks,
    )
    assert len(build_calls) == len(chunks), (
        f"单次 search_chunk_db + ranking 应只构建 {len(chunks)} 次（1 轮），实际 {len(build_calls)} 次"
    )
    assert results2 == results

    # compute_keyword_weights 显式复用 projections 也为 0 次 build
    build_calls.clear()
    weights = sr.compute_keyword_weights(
        ["项目名称", "工程名称"],
        snapshot.chunks,
        ignore_whitespace=True,
        projections=projections_ws,
    )
    assert len(build_calls) == 0
    assert weights["工程名称"] > weights["项目名称"]
