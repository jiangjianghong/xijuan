"""基于分块快照的 BM25 文本检索。"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple


_TOKEN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[a-z0-9]+(?:[._/-][a-z0-9]+)*", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")

# candidate_only 候选数上限下界与倍数，避免高命中词把数百/上千候选直接塞给 Rerank API。
_MIN_RERANK_CANDIDATES = 50
_RERANK_CANDIDATE_FACTOR = 5


def _tokenize(text: str) -> List[str]:
    """英文/数字按词切分，连续汉字按双字词切分。"""
    tokens: List[str] = []
    for match in _TOKEN_RE.finditer((text or "").lower()):
        term = match.group(0)
        if _CJK_RE.fullmatch(term):
            if len(term) == 1:
                tokens.append(term)
            else:
                tokens.extend(term[i:i + 2] for i in range(len(term) - 1))
        else:
            tokens.append(term)
    return tokens


def _query_texts(config: Dict[str, Any]) -> List[str]:
    raw = config.get("query_text", "")
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    queries: List[str] = []
    seen = set()
    for value in values:
        if not isinstance(value, str):
            continue
        query = value.strip()
        if query and query not in seen:
            seen.add(query)
            queries.append(query)
    return queries


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _bm25_parameters(config: Dict[str, Any]) -> Tuple[float, float]:
    try:
        k1 = float(config.get("k1", 1.5))
        b = float(config.get("b", 0.75))
    except (TypeError, ValueError) as exc:
        raise ValueError("BM25 的 k1、b 必须是数字") from exc
    if not math.isfinite(k1) or k1 <= 0:
        raise ValueError("BM25 的 k1 必须大于 0")
    if not math.isfinite(b) or not 0 <= b <= 1:
        raise ValueError("BM25 的 b 必须在 0 到 1 之间")
    return k1, b


@dataclass(frozen=True)
class BM25Index:
    """只读线程安全的轻量 BM25 倒排索引。

    仅保留有效文档引用、文档长度、平均长度与倒排表，构建完毕立刻释放原始 token 列表。
    """

    chunks: Tuple[Any, ...]
    doc_lengths: Tuple[int, ...]
    avgdl: float
    postings: Dict[str, Tuple[Tuple[int, int], ...]]

    @property
    def doc_count(self) -> int:
        return len(self.doc_lengths)

    def search(
        self,
        config: Dict[str, Any],
        *,
        candidate_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """使用已构建索引按 BM25 排序，结果形态兼容 chunk_db。"""
        queries = _query_texts(config)
        if not queries:
            return []

        k1, b = _bm25_parameters(config)
        top_k = _positive_int(config.get("top_k", config.get("max_results", 10)), 10)

        doc_count = self.doc_count
        if doc_count == 0 or self.avgdl <= 0:
            return []

        doc_lengths = self.doc_lengths
        avgdl = self.avgdl
        postings = self.postings
        chunks = self.chunks

        results: List[Dict[str, Any]] = []
        for query in queries:
            query_terms = dict.fromkeys(_tokenize(query))
            if not query_terms:
                continue

            scores = [0.0] * doc_count
            for term in query_terms:
                matching = postings.get(term)
                if not matching:
                    continue
                document_frequency = len(matching)
                inverse_frequency = math.log(
                    1 + (doc_count - document_frequency + 0.5) / (document_frequency + 0.5)
                )
                for doc_index, frequency in matching:
                    document_length = doc_lengths[doc_index]
                    denominator = frequency + k1 * (
                        1 - b + b * document_length / avgdl
                    )
                    scores[doc_index] += inverse_frequency * frequency * (k1 + 1) / denominator

            ranked = sorted(
                ((i, score) for i, score in enumerate(scores) if score > 0),
                key=lambda item: (-item[1], getattr(chunks[item[0]], "chunk_index", 0)),
            )
            if candidate_only:
                candidate_limit = min(
                    len(ranked), max(top_k * _RERANK_CANDIDATE_FACTOR, _MIN_RERANK_CANDIDATES)
                )
                ranked = ranked[:candidate_limit]
            else:
                ranked = ranked[:top_k]

            for doc_index, score in ranked:
                chunk = chunks[doc_index]
                results.append({
                    "keyword": query,
                    "chunk_id": chunk.chunk_id,
                    "chunk_index": chunk.chunk_index,
                    "chunk_content": chunk.chunk_content,
                    "start_pos": chunk.start_pos,
                    "end_pos": chunk.end_pos,
                    "page_num": chunk.page_num,
                    "score": score,
                })
        return results


def build_bm25_index(chunks: Sequence[Any]) -> BM25Index:
    """从分块序列构建只读 BM25Index，构建完立即释放临时 token 列表。"""
    valid_chunks: List[Any] = []
    doc_lengths: List[int] = []
    raw_postings: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    total_length = 0

    for chunk in chunks:
        content = getattr(chunk, "chunk_content", "") or ""
        terms = _tokenize(content)
        if not terms:
            continue
        doc_index = len(valid_chunks)
        term_count = len(terms)
        valid_chunks.append(chunk)
        doc_lengths.append(term_count)
        total_length += term_count
        for term, frequency in Counter(terms).items():
            raw_postings[term].append((doc_index, frequency))
        # 显式释放当前文档原始 token 列表引用
        del terms

    doc_count = len(valid_chunks)
    if doc_count == 0 or total_length <= 0:
        return BM25Index(chunks=(), doc_lengths=(), avgdl=0.0, postings={})

    frozen_postings = {term: tuple(items) for term, items in raw_postings.items()}
    return BM25Index(
        chunks=tuple(valid_chunks),
        doc_lengths=tuple(doc_lengths),
        avgdl=total_length / doc_count,
        postings=frozen_postings,
    )


def search_bm25(
    file_id: str,
    config: Dict[str, Any],
    chunks: Sequence[Any],
    *,
    candidate_only: bool = False,
    index: Optional[BM25Index] = None,
) -> List[Dict[str, Any]]:
    """按 BM25 对当前文件的文本分块排序，结果形态兼容 chunk_db。"""
    del file_id  # 保持与其他检索器一致的调用签名。
    if index is None:
        index = build_bm25_index(chunks)
    return index.search(config, candidate_only=candidate_only)
