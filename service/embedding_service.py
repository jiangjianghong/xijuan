"""向量化服务：将分块切成子块、向量化并提交到 Milvus。

**向量化的是子块，不是父块**——父块（512 字）留在 file_chunk 表当 LLM 的
返回单元，子块（128 字）只进 Milvus 当匹配单元。父块不 embed。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from loguru import logger

from service.stage_status import StaleRunError, assert_run_active, shield_async
from service.subchunk_service import split_into_subchunks
from utils.config import get_config
from utils.model_config import resolve_model_config
from utils.llm_client import get_embeddings
from utils.milvus_client import get_milvus_client, run_in_milvus_executor
from utils.tokenizer import encoding_name_for


def _build_milvus_rows(
    sub_chunks: List[Dict], embeddings: List[List[float]]
) -> List[Dict[str, Any]]:
    if len(sub_chunks) != len(embeddings):
        raise ValueError(
            f"子块数量 ({len(sub_chunks)}) 与 embeddings 数量 ({len(embeddings)}) 不匹配"
        )
    return [
        {
            "chunk_id": sub["chunk_id"],
            "parent_chunk_id": sub["parent_chunk_id"],
            "file_id": sub["file_id"],
            "chunk_index": sub["chunk_index"],
            "total_chunks": sub["total_chunks"],
            "chunk_content": sub["chunk_content"],
            "start_pos": sub.get("start_pos", 0),
            "end_pos": sub.get("end_pos", 0),
            "page_num": sub.get("page_num", ""),
            "embedding": embedding,
        }
        for sub, embedding in zip(sub_chunks, embeddings)
    ]


async def _delete_file_vectors(client: Any, file_id: str) -> None:
    if not file_id or client is None:
        return
    adelete = getattr(client, "adelete_by_file_id", None)
    if callable(adelete):
        await adelete(file_id)
        return
    delete_sync = getattr(client, "delete_by_file_id", None)
    if callable(delete_sync):
        await run_in_milvus_executor(delete_sync, file_id)


async def _insert_milvus_rows(client: Any, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    ainsert = getattr(client, "ainsert", None)
    if callable(ainsert):
        await ainsert(rows)
    else:
        await run_in_milvus_executor(client.insert, rows)


async def _cleanup_vectors_shielded(client: Any, file_id: str, *, reason: str) -> None:
    if not file_id or client is None:
        return
    try:
        await shield_async(
            _delete_file_vectors(client, file_id),
            timeout=5.0,
            desc=f"embedding_rollback:{file_id}",
        )
    except Exception as cleanup_exc:
        logger.warning(
            "窗口向量化{}后清理残余向量失败: file_id={}, err={}",
            reason,
            file_id,
            cleanup_exc,
        )


async def embed_and_submit_chunks(
    chunks: List[Dict],
    *,
    file_id: str | None = None,
    session: Any = None,
    run_version: int | None = None,
    flush_window: int | None = None,
) -> int:
    """将父块切为子块，按窗口流式向量化并逐窗异步写入 Milvus，返回写入子块总数。

    流程：
    1. 写入前核对执行版本（如提供）并异步清理同 file_id 的旧残余向量；
    2. 按 ``embedding.milvus_flush_window`` 分窗，每窗依次执行
       ``get_embeddings -> 构行 -> assert_run_active -> ainsert -> 释放本窗引用``；
    3. 任一窗口失败（含取消，不含 ``StaleRunError``）时通过 ``shield_async``
       尽力清理已写入的前序窗口，防止残缺脏向量残留。
    """
    if not chunks:
        return 0

    app_cfg = get_config()
    sub_chunks = split_into_subchunks(
        chunks,
        length_unit=app_cfg.chunking.length_unit,
        encoding_name=encoding_name_for(app_cfg),
    )
    if not sub_chunks:
        logger.warning("父块 {} 个但切不出任何子块（内容全空）", len(chunks))
        return 0

    target_file_id = file_id or sub_chunks[0].get("file_id")
    cfg = resolve_model_config(app_cfg).embedding
    window_size = max(
        1, int(flush_window if flush_window is not None else cfg.milvus_flush_window)
    )
    total_sub = len(sub_chunks)
    total_windows = (total_sub + window_size - 1) // window_size

    logger.info(
        "开始流式窗口向量化：{} 个父块 -> {} 个子块（window={}, windows={}）",
        len(chunks),
        total_sub,
        window_size,
        total_windows,
    )

    client = await run_in_milvus_executor(get_milvus_client)

    # 写入前先核对版本，避免过期任务误删新任务的向量
    if session is not None and run_version is not None and target_file_id:
        await assert_run_active(session, target_file_id, run_version)

    if target_file_id:
        await _delete_file_vectors(client, target_file_id)

    wrote_any = False
    written_count = 0
    try:
        for win_idx in range(total_windows):
            start = win_idx * window_size
            end = min(start + window_size, total_sub)
            window_subs = sub_chunks[start:end]
            window_texts = [sub["chunk_content"] for sub in window_subs]

            window_embeddings = await get_embeddings(
                texts=window_texts,
                base_url=cfg.base_url,
                model=cfg.model,
                api_key=cfg.api_key,
                batch_size=cfg.batch_size,
                timeout=cfg.timeout,
                max_retries=cfg.retry_count,
                task_id=target_file_id,
            )

            window_rows = _build_milvus_rows(window_subs, window_embeddings)
            del window_texts, window_embeddings

            if session is not None and run_version is not None and target_file_id:
                await assert_run_active(session, target_file_id, run_version)

            wrote_any = True
            await _insert_milvus_rows(client, window_rows)
            written_count += len(window_rows)
            del window_rows

            logger.debug(
                "窗口向量化写入完成: file_id={}, window={}/{}, 累计 {}/{}",
                target_file_id,
                win_idx + 1,
                total_windows,
                written_count,
                total_sub,
            )
    except StaleRunError:
        logger.warning(
            "窗口向量化检测到执行版本过期，停止后续写入（不清理可能属于新任务的向量）: file_id={}, written={}/{}",
            target_file_id,
            written_count,
            total_sub,
        )
        raise
    except BaseException:
        if wrote_any and target_file_id:
            await _cleanup_vectors_shielded(client, target_file_id, reason="失败")
        raise

    logger.info("流式窗口向量化完成，共写入 {} 条向量记录", written_count)
    return written_count


async def embed_chunks(chunks: List[Dict]) -> Tuple[List[Dict], List[List[float]]]:
    """把父块切成子块并批量向量化。

    Args:
        chunks: 父块列表，每项含 chunk_content。

    Returns:
        (子块列表, 向量列表) 二元组，两者等长且顺序一致。
        返回子块而非只返回向量，是因为子块数 != 父块数，调用方必须拿到
        子块才能正确写 Milvus。
    """
    if not chunks:
        return [], []

    app_cfg = get_config()
    sub_chunks = split_into_subchunks(
        chunks,
        length_unit=app_cfg.chunking.length_unit,
        encoding_name=encoding_name_for(app_cfg),
    )
    if not sub_chunks:
        logger.warning("父块 {} 个但切不出任何子块（内容全空）", len(chunks))
        return [], []

    logger.info("开始向量化：{} 个父块 -> {} 个子块", len(chunks), len(sub_chunks))

    texts = [sub["chunk_content"] for sub in sub_chunks]

    cfg = resolve_model_config(app_cfg).embedding
    embeddings = await get_embeddings(
        texts=texts,
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        batch_size=cfg.batch_size,
        timeout=cfg.timeout,
        max_retries=cfg.retry_count,
        task_id=sub_chunks[0].get("file_id"),
    )

    logger.info("向量化完成，共 {} 个向量", len(embeddings))
    return sub_chunks, embeddings


async def submit_to_milvus(
    sub_chunks: List[Dict], embeddings: List[List[float]]
) -> None:
    """将子块及向量批量提交到 Milvus。

    Args:
        sub_chunks: 子块列表（embed_chunks 的第一个返回值）。
        embeddings: 对应的向量列表。
    """
    if not sub_chunks or not embeddings:
        return

    data = _build_milvus_rows(sub_chunks, embeddings)

    # 复用进程级单例并派发至 Milvus 专用有界线程池（零阻塞主事件循环、零挤占默认线程池）
    client = await run_in_milvus_executor(get_milvus_client)
    await _insert_milvus_rows(client, data)

    logger.info("提交到 Milvus 完成，共 {} 条记录", len(data))
