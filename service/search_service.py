"""向量检索服务。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from loguru import logger

from utils.llm_client import get_embeddings
from utils.milvus_client import get_milvus_client, run_in_milvus_executor


async def search(
    query: str,
    top_k: int = 10,
    file_id: Optional[str] = None,
    score_threshold: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """向量检索：将 query 向量化后在 Milvus 中检索。

    Args:
        query: 查询文本。
        top_k: 返回条数。
        file_id: 限定文件 ID。
        score_threshold: 分数阈值。

    Returns:
        检索结果列表。
    """
    logger.info("执行向量检索: query={}, top_k={}", query[:200], top_k)

    if not query.strip():
        return []

    # 向量化查询文本
    embeddings = await get_embeddings([query])
    if not embeddings:
        logger.warning("查询文本向量化失败")
        return []

    query_vector = embeddings[0]

    # 复用进程级 Milvus 单例并派发至 Milvus 专用有界线程池，避免阻塞事件循环
    milvus_client = await run_in_milvus_executor(get_milvus_client)
    asearch = getattr(milvus_client, "asearch", None)
    if callable(asearch):
        results = await asearch(
            query_vector=query_vector,
            top_k=top_k,
            file_id=file_id,
            score_threshold=score_threshold,
        )
    else:
        results = await run_in_milvus_executor(
            milvus_client.search,
            query_vector=query_vector,
            top_k=top_k,
            file_id=file_id,
            score_threshold=score_threshold,
        )

    logger.info("向量检索完成，返回 {} 条结果", len(results))
    return results
