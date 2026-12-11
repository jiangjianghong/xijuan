"""文档类型运行配置读取与解析器优先级解析。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from model.tables import DocType, File
from utils.config import get_config

VALID_PARSERS = ("mineru", "pymupdf")


def normalize_parser(value: Optional[str]) -> Optional[str]:
    """校验并归一化解析器标识；空串/None 返回 None，非法值抛出 ValueError。"""
    if value is None:
        return None
    cleaned = str(value).strip().lower()
    if not cleaned:
        return None
    if cleaned not in VALID_PARSERS:
        raise ValueError(f"无效的解析器: {value}，可选值: mineru / pymupdf")
    return cleaned


def resolve_effective_parser(
    request_parser: Optional[str] = None,
    type_default_parser: Optional[str] = None,
    system_default_parser: Optional[str] = None,
) -> str:
    """按优先级解析最终使用的 PDF 解析器：
    请求参数 parser > 文档类型 default_parser > 系统设置 default_parser > mineru。
    """
    req = normalize_parser(request_parser)
    if req is not None:
        return req

    t_def = normalize_parser(type_default_parser)
    if t_def is not None:
        return t_def

    if system_default_parser is None:
        system_default_parser = getattr(get_config().mineru, "default_parser", "mineru")
    sys_def = normalize_parser(system_default_parser)
    return sys_def or "mineru"


@dataclass(frozen=True)
class FileTypeRuntimeConfig:
    """文件所属类型的运行时配置；缺失类型按默认值兜底。"""

    type_id: str = "default"
    max_parse_pages: int | None = None
    enable_embedding: bool = True
    default_parser: str | None = None


async def get_file_type_runtime_config(
    file_id: str, session: AsyncSession
) -> FileTypeRuntimeConfig:
    """根据 file_id 读取文档类型运行配置。"""
    stmt = (
        select(
            File.type_id,
            DocType.max_parse_pages,
            DocType.enable_embedding,
            DocType.default_parser,
        )
        .outerjoin(DocType, File.type_id == DocType.type_id)
        .where(File.file_id == file_id)
    )
    row = (await session.execute(stmt)).first()
    if not row:
        return FileTypeRuntimeConfig()

    type_id = row[0] or "default"
    max_parse_pages = row[1]
    enable_embedding_raw = row[2]
    enable_embedding = True if enable_embedding_raw is None else bool(enable_embedding_raw)
    try:
        default_parser = normalize_parser(row[3])
    except ValueError:
        default_parser = None
    return FileTypeRuntimeConfig(
        type_id=type_id,
        max_parse_pages=max_parse_pages,
        enable_embedding=enable_embedding,
        default_parser=default_parser,
    )
