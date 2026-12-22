"""服务初始化：建表检查、异常状态恢复、垃圾数据清理。"""

from __future__ import annotations

import hashlib
import json
import re
import time
from contextlib import asynccontextmanager
from typing import Optional

from loguru import logger
from sqlalchemy import select, update, delete, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from model.database import build_mysql_url, get_engine, get_session_factory
from utils.config import get_config
from model.tables import (
    AnalysisResult,
    Base,
    DocType,
    ExtractionResult,
    File,
    FileChunk,
    FileContent,
    FileTable,
)
from utils.milvus_client import MilvusClient


# 数据库 schema 版本与初始化锁配置
CURRENT_SCHEMA_VERSION = 3
SCHEMA_VERSION_META_KEY = "schema_version"
SCHEMA_INIT_LOCK_NAME = "xijuan_schema_init"
SCHEMA_INIT_LOCK_TIMEOUT = 30
# 孤儿 PDF 保护窗（秒）：仅清理创建时间与修改时间均超过 30 分钟的孤儿文件
ORPHAN_PDF_MIN_AGE_SECONDS = 30 * 60
_DB_NAME_RE = re.compile(r"^[a-zA-Z0-9_]+$")

_SCHEMA_META_DDL = (
    "CREATE TABLE IF NOT EXISTS `schema_meta` ("
    "`meta_key` VARCHAR(64) PRIMARY KEY, "
    "`meta_value` VARCHAR(255) NOT NULL, "
    "`updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
    "ON UPDATE CURRENT_TIMESTAMP"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
)

_PENDING_CLEANUP_DDL = (
    "CREATE TABLE IF NOT EXISTS `pending_cleanup` ("
    "`id` BIGINT AUTO_INCREMENT PRIMARY KEY, "
    "`file_id` VARCHAR(64) NOT NULL, "
    "`target` VARCHAR(32) NOT NULL, "
    "`status` VARCHAR(16) NOT NULL DEFAULT 'pending', "
    "`attempts` INT NOT NULL DEFAULT 0, "
    "`last_error` TEXT NULL, "
    "`created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "`updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
    "ON UPDATE CURRENT_TIMESTAMP, "
    "INDEX `ix_pending_cleanup_status` (`status`, `created_at`), "
    "INDEX `ix_pending_cleanup_file` (`file_id`, `target`)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
)

# 自动补充列清单（仅当列不存在时添加）
_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("agent_conversation", "context_usage", "JSON NULL"),
    ("invocation_log", "token_usage", "JSON NULL"),
    ("invocation_log", "actual_total_tokens", "BIGINT NULL"),
    ("invocation_log", "estimated_total_tokens", "BIGINT NULL"),
    ("invocation_log", "actual_calls", "INT NULL"),
    ("invocation_log", "estimated_calls", "INT NULL"),
    ("extraction_result", "token_usage", "JSON NULL"),
    ("analysis_result", "token_usage", "JSON NULL"),
    ("extraction_field", "table_match_keywords", "JSON"),
    ("extraction_field", "table_match_max_results", "INT"),
    ("files", "type_id", "VARCHAR(64) NOT NULL DEFAULT 'default'"),
    ("extraction_field", "type_id", "VARCHAR(64) NOT NULL DEFAULT 'default'"),
    ("analysis_rule", "type_id", "VARCHAR(64) NOT NULL DEFAULT 'default'"),
    ("extraction_field", "vl_method", "VARCHAR(32) NULL"),
    ("extraction_field", "vl_config", "JSON NULL"),
    ("extraction_field", "vl_system_prompt", "TEXT NULL"),
    ("extraction_field", "vl_extract_prompt", "TEXT NULL"),
    ("extraction_field", "use_llm", "TINYINT NOT NULL DEFAULT 1"),
    ("extraction_field", "empty_retry_enabled", "TINYINT NOT NULL DEFAULT 0"),
    ("extraction_field", "empty_retry_count", "INT NOT NULL DEFAULT 2"),
    ("doc_type", "is_template", "TINYINT NOT NULL DEFAULT 0"),
    ("doc_type", "parent_type_id", "VARCHAR(64) NULL"),
    ("doc_type", "project_id", "VARCHAR(64) NULL"),
    ("doc_type", "max_parse_pages", "INT NULL"),
    ("doc_type", "default_parser", "VARCHAR(32) NULL"),
    ("doc_type", "enable_embedding", "TINYINT NOT NULL DEFAULT 1"),
    ("files", "parser", "VARCHAR(32) NULL"),
    ("analysis_rule", "web_search", "JSON NULL"),
    ("files", "start_extracting_time", "DATETIME NULL"),
    ("files", "start_analyzing_time", "DATETIME NULL"),
    ("analysis_rule", "is_formatted", "TINYINT NOT NULL DEFAULT 0"),
    ("analysis_rule", "output_schema", "JSON NULL"),
    ("extraction_field", "latest_version", "INT NOT NULL DEFAULT 1"),
    ("analysis_rule", "latest_version", "INT NOT NULL DEFAULT 1"),
    ("extraction_field", "default_version", "INT NULL"),
    ("analysis_rule", "default_version", "INT NULL"),
    ("extraction_field_version", "name", "VARCHAR(200) NULL"),
    ("analysis_rule_version", "name", "VARCHAR(200) NULL"),
    ("extraction_field", "is_advanced", "TINYINT NOT NULL DEFAULT 0"),
    ("extraction_field", "depend_fields", "JSON NULL"),
    ("extraction_field", "extra_params", "JSON NULL"),
    ("analysis_rule", "extra_params", "JSON NULL"),
    ("extraction_result", "model_pages", "JSON NULL"),
    ("extraction_field", "table_match_prompt", "TEXT NULL"),
    ("files", "input_params", "JSON NULL"),
    ("files", "config_snapshot", "JSON NULL"),
    ("extraction_result", "field_version", "INT NULL"),
    ("analysis_result", "rule_version", "INT NULL"),
    ("files", "mineru_task_id", "VARCHAR(128) NULL"),
]

# ENUM 扩展迁移清单：(表名, 列名, 必须包含的枚举字面量, 目标列定义, 日志说明)
_ENUM_MIGRATIONS: list[tuple[str, str, tuple[str, ...], str, str]] = [
    (
        "extraction_field",
        "source_type",
        ("'vl'",),
        "ENUM('table','text','vl') NOT NULL",
        "已扩展 extraction_field.source_type 枚举：加入 'vl'",
    ),
    (
        "extraction_field",
        "search_type",
        ("'bm25'", "'page'", "'hybrid'"),
        "ENUM('context','section','rule','chunk_db','bm25','vector_db','page','hybrid') NULL",
        "已扩展 extraction_field.search_type 枚举：加入 'bm25'、'page'、'hybrid'",
    ),
    (
        "analysis_rule",
        "rule_type",
        ("'custom'",),
        "ENUM('judge','calc','custom') NOT NULL",
        "已扩展 analysis_rule.rule_type 枚举：加入 'custom'",
    ),
]

# 大文本列扩容：→ LONGTEXT。TEXT 上限 65535 字节，utf8mb4 中文只能存约
# 21845 字，而 page 检索 + use_llm=0 会把整章原文直接当字段值落库
# （max_length 默认 30000 字符即已超限），2026-07-28 线上 DataError 1406。
# result_value 同理：规则通过 <field_result> 引用超长字段，结果也会超限。
_LONGTEXT_MIGRATIONS: list[tuple[str, str]] = [
    ("extraction_result", "extracted_value"),
    ("analysis_result", "result_value"),
]

# 索引补充清单
_INDEX_MIGRATIONS: list[tuple[str, str, str]] = [
    ("files", "ix_files_type_id", "type_id"),
    ("extraction_field", "ix_extraction_field_type_id", "type_id"),
    ("analysis_rule", "ix_analysis_rule_type_id", "type_id"),
    ("doc_type", "ix_doc_type_parent_type_id", "parent_type_id"),
    ("doc_type", "ix_doc_type_project_id", "project_id"),
    # 核心表复合索引（Bug 10）
    ("files", "ix_files_progress_create", "`progress`, `create_time`, `file_id`"),
    ("files", "ix_files_type_progress_create", "`type_id`, `progress`, `create_time`, `file_id`"),
    ("files", "ix_files_create", "`create_time`, `file_id`"),
    ("invocation_log", "ix_inv_kind_created", "`kind`, `created_at`, `log_id`"),
    ("invocation_log", "ix_inv_status_created", "`status`, `created_at`, `log_id`"),
    ("invocation_log", "ix_inv_type_created", "`type_id`, `created_at`, `log_id`"),
    ("analysis_task", "ix_analysis_task_status_created", "`status`, `created_at`"),
]

# 待移除冗余单列索引清单（主键均已以 file_id 打头，Bug 11）
_INDEX_DROP_MIGRATIONS: list[tuple[str, str]] = [
    ("file_table", "ix_file_table_file_id"),
    ("file_chunk", "ix_file_chunk_file_id"),
    ("extraction_result", "ix_extraction_result_file_id"),
    ("analysis_result", "ix_analysis_result_file_id"),
]


def compute_migrations_hash() -> str:
    """计算当前全部结构迁移清单的 SHA-256 哈希，防止增改迁移漏递增版本号。"""
    payload = {
        "columns": [list(item) for item in _COLUMN_MIGRATIONS],
        "enums": [
            [table_name, column_name, list(required), definition]
            for table_name, column_name, required, definition, _ in _ENUM_MIGRATIONS
        ],
        "longtext": [list(item) for item in _LONGTEXT_MIGRATIONS],
        "indexes": [list(item) for item in _INDEX_MIGRATIONS],
        "drop_indexes": [list(item) for item in _INDEX_DROP_MIGRATIONS],
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_schema_version_tag(version: int = CURRENT_SCHEMA_VERSION) -> str:
    """生成写入 schema_meta 的版本标签：'{version}:{migrations_hash[:8]}'。"""
    return f"{version}:{compute_migrations_hash()[:8]}"


def _parse_schema_version_tag(value: str | None) -> tuple[int | None, str | None]:
    if not value:
        return None, None
    raw = str(value).strip()
    if ":" in raw:
        ver_part, hash_part = raw.split(":", 1)
    else:
        ver_part, hash_part = raw, None
    try:
        return int(ver_part), hash_part
    except ValueError:
        return None, None


def _is_mysql_duplicate_ddl_error(exc: DBAPIError) -> bool:
    """识别 MySQL 幂等 DDL 竞争错误：1060 Duplicate column / 1061 Duplicate key。"""
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    return bool(args and args[0] in (1060, 1061))


def _is_mysql_missing_index_error(exc: DBAPIError) -> bool:
    """识别 MySQL 索引已不存在的竞争错误：1091 Can't DROP key。"""
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", ())
    return bool(args and args[0] == 1091)


@asynccontextmanager
async def _schema_init_lock(
    conn,
    lock_name: str = SCHEMA_INIT_LOCK_NAME,
    timeout: int = SCHEMA_INIT_LOCK_TIMEOUT,
):
    """在单一专用连接上获取并释放 MySQL 咨询锁，串行化多实例启动迁移。"""
    result = await conn.execute(
        text("SELECT GET_LOCK(:name, :timeout)"),
        {"name": lock_name, "timeout": timeout},
    )
    acquired = result.scalar()
    if acquired != 1:
        raise RuntimeError(
            f"获取数据库初始化锁 {lock_name!r} 失败 (result={acquired}, timeout={timeout}s)"
        )
    logger.debug("已获取数据库初始化锁 {}", lock_name)
    try:
        yield
    finally:
        # 仅在当前仍处于活跃事务时做回滚清理，避免异常中断后在脏事务上释放锁
        in_tx = getattr(conn, "in_transaction", None)
        if callable(in_tx) and in_tx():
            try:
                await conn.rollback()
            except Exception as exc:
                logger.warning("释放锁前回滚事务失败 ({}): {}", lock_name, exc)
        try:
            release_result = await conn.execute(
                text("SELECT RELEASE_LOCK(:name)"),
                {"name": lock_name},
            )
            released = release_result.scalar()
            if released != 1:
                logger.warning(
                    "释放数据库初始化锁 {} 返回异常状态: {}", lock_name, released
                )
            else:
                logger.debug("已释放数据库初始化锁 {}", lock_name)
        except Exception as exc:
            logger.warning("释放数据库初始化锁 {} 时出错: {}", lock_name, exc)


async def ensure_database_exists() -> None:
    """确保数据库存在，如果不存在则创建。"""
    cfg = get_config().mysql
    db_name = cfg.database
    if not _DB_NAME_RE.fullmatch(db_name):
        raise ValueError(f"非法数据库名 {db_name!r}，仅允许字母、数字与下划线")

    # 连接到 MySQL 服务器（不指定数据库），复用 URL.create 转义密码特殊字符
    server_url = build_mysql_url(include_database=False)
    temp_engine = create_async_engine(
        server_url,
        echo=False,
        connect_args={"connect_timeout": 5},
    )

    try:
        async with temp_engine.begin() as conn:
            await conn.execute(
                text(
                    f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            )
            logger.info("数据库 {} 已就绪", db_name)
    finally:
        await temp_engine.dispose()


async def _ensure_config_identity_unique_index(
    conn,
    *,
    table_name: str,
    column_name: str,
    index_name: str,
) -> None:
    """为旧配置表补齐单列唯一索引，供版本表外键引用。"""
    table_exists = await conn.execute(
        text(
            "SELECT COUNT(*) FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name"
        ),
        {"table_name": table_name},
    )
    if not table_exists.scalar():
        return

    column_exists = await conn.execute(
        text(
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
            "AND COLUMN_NAME = :column_name"
        ),
        {"table_name": table_name, "column_name": column_name},
    )
    if not column_exists.scalar():
        raise RuntimeError(
            f"旧表 {table_name} 缺少必要列 {column_name}，无法创建配置版本外键"
        )

    index_result = await conn.execute(
        text(
            "SELECT INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME "
            "FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
            "ORDER BY INDEX_NAME, SEQ_IN_INDEX"
        ),
        {"table_name": table_name},
    )
    indexes: dict[str, dict[str, object]] = {}
    for row in index_result.fetchall():
        name, non_unique, sequence, indexed_column = row
        index = indexes.setdefault(
            name, {"non_unique": non_unique, "columns": []}
        )
        index["columns"].append((sequence, indexed_column))
    if any(
        index["non_unique"] == 0
        and [name for _, name in sorted(index["columns"])] == [column_name]
        for index in indexes.values()
    ):
        return

    duplicate_result = await conn.execute(
        text(
            f"SELECT `{column_name}`, COUNT(*) AS duplicate_count "
            f"FROM `{table_name}` GROUP BY `{column_name}` "
            "HAVING COUNT(*) > 1 LIMIT 5"
        )
    )
    duplicates = duplicate_result.fetchall()
    if duplicates:
        samples = ", ".join(str(row[0]) for row in duplicates)
        raise RuntimeError(
            f"旧表 {table_name}.{column_name} 存在重复值（例如：{samples}），"
            "为避免错误关联配置版本，已停止初始化；请先人工处理重复 ID 后重试"
        )

    await conn.execute(
        text(
            f"CREATE UNIQUE INDEX `{index_name}` "
            f"ON `{table_name}` (`{column_name}`)"
        )
    )
    logger.info("已为旧表 {}.{} 添加唯一索引 {}", table_name, column_name, index_name)


async def _ensure_agent_attachment_mediumblob(conn) -> None:
    result = await conn.execute(
        text(
            "SELECT DATA_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'agent_conversation_attachment' "
            "AND COLUMN_NAME = 'image_bytes'"
        )
    )
    data_type = (result.scalar() or "").lower()
    if data_type in {"tinyblob", "blob"}:
        await conn.execute(
            text(
                "ALTER TABLE `agent_conversation_attachment` "
                "MODIFY COLUMN `image_bytes` MEDIUMBLOB NOT NULL"
            )
        )
        logger.info("已扩展智能体页图附件容量为 MEDIUMBLOB")


async def _run_schema_ddl_and_backfills(conn) -> None:
    """执行幂等 DDL、索引补齐与基础历史数据回填（需在 _schema_init_lock 内调用）。"""
    # 旧库的配置表曾使用 (project_id, config_id) 复合主键；版本表按稳定
    # 配置 ID 建立外键前，必须先确保该 ID 全局唯一且有单列唯一索引。
    for table_name, column_name, index_name in (
        ("extraction_field", "field_id", "uq_extraction_field_field_id"),
        ("analysis_rule", "rule_id", "uq_analysis_rule_rule_id"),
    ):
        await _ensure_config_identity_unique_index(
            conn,
            table_name=table_name,
            column_name=column_name,
            index_name=index_name,
        )

    await conn.run_sync(Base.metadata.create_all)
    await conn.execute(text(_PENDING_CLEANUP_DDL))
    await _ensure_agent_attachment_mediumblob(conn)

    # 自动补充新列（仅当列不存在时添加）
    for table_name, column_name, column_type in _COLUMN_MIGRATIONS:
        result = await conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
                "AND COLUMN_NAME = :column_name"
            ),
            {"table_name": table_name, "column_name": column_name},
        )
        if result.scalar() == 0:
            try:
                await conn.execute(
                    text(
                        f"ALTER TABLE `{table_name}` "
                        f"ADD COLUMN `{column_name}` {column_type}"
                    )
                )
                logger.info("已为 {} 表添加 {} 列", table_name, column_name)
            except DBAPIError as exc:
                if _is_mysql_duplicate_ddl_error(exc):
                    logger.debug("列 {}.{} 已存在，跳过", table_name, column_name)
                else:
                    raise

    # 枚举扩展
    for table_name, column_name, required_tokens, definition, log_msg in _ENUM_MIGRATIONS:
        result = await conn.execute(
            text(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
                "AND COLUMN_NAME = :column_name"
            ),
            {"table_name": table_name, "column_name": column_name},
        )
        col_type = (result.scalar() or "").lower()
        if col_type and any(token not in col_type for token in required_tokens):
            await conn.execute(
                text(
                    f"ALTER TABLE `{table_name}` "
                    f"MODIFY COLUMN `{column_name}` {definition}"
                )
            )
            logger.info(log_msg)

    # 大文本列扩容：→ LONGTEXT
    for table_name, column_name in _LONGTEXT_MIGRATIONS:
        result = await conn.execute(
            text(
                "SELECT DATA_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
                "AND COLUMN_NAME = :column_name"
            ),
            {"table_name": table_name, "column_name": column_name},
        )
        data_type = (result.scalar() or "").lower()
        if data_type and data_type != "longtext":
            await conn.execute(
                text(
                    f"ALTER TABLE `{table_name}` "
                    f"MODIFY COLUMN `{column_name}` LONGTEXT NOT NULL"
                )
            )
            logger.info("已将 {}.{} 扩容为 LONGTEXT", table_name, column_name)

    # 索引补充
    for table_name, index_name, columns in _INDEX_MIGRATIONS:
        result = await conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
                "AND INDEX_NAME = :index_name"
            ),
            {"table_name": table_name, "index_name": index_name},
        )
        if result.scalar() == 0:
            try:
                await conn.execute(
                    text(f"CREATE INDEX `{index_name}` ON `{table_name}` ({columns})")
                )
                logger.info("已为 {} 表添加索引 {}", table_name, index_name)
            except DBAPIError as exc:
                if _is_mysql_duplicate_ddl_error(exc):
                    logger.debug("索引 {}.{} 已存在，跳过", table_name, index_name)
                else:
                    raise

    # 幂等移除冗余单列索引（复合主键已以 file_id 打头）
    for table_name, index_name in _INDEX_DROP_MIGRATIONS:
        result = await conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table_name "
                "AND INDEX_NAME = :index_name"
            ),
            {"table_name": table_name, "index_name": index_name},
        )
        if result.scalar() > 0:
            try:
                await conn.execute(
                    text(f"DROP INDEX `{index_name}` ON `{table_name}`")
                )
                logger.info("已移除 {} 表冗余索引 {}", table_name, index_name)
            except DBAPIError as exc:
                if _is_mysql_missing_index_error(exc):
                    logger.debug("索引 {}.{} 已不存在，跳过", table_name, index_name)
                else:
                    raise

    # 回填 default 类型（兼容老数据：旧列可能仍为 NULL/空串）
    await conn.execute(
        text("UPDATE files SET type_id = 'default' WHERE type_id IS NULL OR type_id = ''")
    )
    await conn.execute(
        text("UPDATE extraction_field SET type_id = 'default' WHERE type_id IS NULL OR type_id = ''")
    )
    await conn.execute(
        text("UPDATE analysis_rule SET type_id = 'default' WHERE type_id IS NULL OR type_id = ''")
    )
    await conn.execute(
        text("UPDATE doc_type SET enable_embedding = 1 WHERE enable_embedding IS NULL")
    )

    # 确保默认类型记录存在
    await conn.execute(
        text(
            "INSERT IGNORE INTO doc_type "
            "(type_id, type_name, description, is_default, enabled, enable_embedding) "
            "VALUES ('default', '默认类型', '系统默认文档类型，不可删除', 1, 1, 1)"
        )
    )


async def _write_schema_version(conn, version_tag: str) -> None:
    await conn.execute(
        text(
            "INSERT INTO `schema_meta` (`meta_key`, `meta_value`) "
            "VALUES (:meta_key, :meta_value) "
            "ON DUPLICATE KEY UPDATE `meta_value` = VALUES(`meta_value`)"
        ),
        {"meta_key": SCHEMA_VERSION_META_KEY, "meta_value": version_tag},
    )


async def init_database() -> None:
    """检查并创建所有数据库表（持 MySQL 咨询锁 + schema_meta 版本快路径）。"""
    await ensure_database_exists()

    logger.info("正在检查并创建数据库表...")
    engine = get_engine()
    target_tag = build_schema_version_tag()
    target_ver, target_hash = _parse_schema_version_tag(target_tag)

    async with engine.connect() as lock_conn:
        async with _schema_init_lock(lock_conn):
            # CREATE TABLE IF NOT EXISTS 在 MySQL 会隐式提交，确保后续读取可见最新已提交版本。
            await lock_conn.execute(text(_SCHEMA_META_DDL))
            meta_result = await lock_conn.execute(
                text(
                    "SELECT `meta_value` FROM `schema_meta` "
                    "WHERE `meta_key` = :meta_key"
                ),
                {"meta_key": SCHEMA_VERSION_META_KEY},
            )
            stored_tag = meta_result.scalar()
            stored_ver, stored_hash = _parse_schema_version_tag(stored_tag)
            await lock_conn.commit()

            if stored_ver is not None and stored_ver > target_ver:
                logger.info(
                    "数据库 schema 版本 ({}) 高于当前应用版本 ({})，跳过自动迁移",
                    stored_tag,
                    target_tag,
                )
                return
            if stored_ver == target_ver and stored_hash == target_hash:
                logger.info(
                    "数据库 schema 已是最新版本 ({})，快路径跳过表结构检查与历史回填",
                    stored_tag,
                )
                return

            logger.info(
                "检测到数据库 schema 需要迁移（当前={}，目标={}）",
                stored_tag or "none",
                target_tag,
            )

            await _run_schema_ddl_and_backfills(lock_conn)
            await lock_conn.commit()

            # 业务数据回填仍在初始化锁内执行；只有全部成功后才更新 schema_meta。
            from service.agent_conversation_service import (
                migrate_legacy_agent_conversations,
            )
            from service.config_version_service import backfill_config_versions

            session_factory = get_session_factory()
            async with session_factory() as session:
                await backfill_config_versions(session)
                migrated_conversations = await migrate_legacy_agent_conversations(
                    session
                )
                if migrated_conversations:
                    logger.info("已迁移旧智能体会话: {} 条", migrated_conversations)

            await _write_schema_version(lock_conn, target_tag)
            await lock_conn.commit()

    logger.info("数据库表检查完成 (schema_meta={})", target_tag)


async def recover_abnormal_status(session: AsyncSession) -> None:
    """将所有处理中（*ing）状态恢复为对应的失败状态。

    - queued → parsing_failed
    - parsing → parsing_failed
    - tableing → tableing_failed
    - chunking → chunking_failed
    - embedding → embedding_failed
    - extracting → extracting_failed
    - analyzing → analyzing_failed
    """
    # 先归一化历史状态名，确保后续统一按 tableing/tableing_failed 处理
    legacy_status_mapping = {
        "table_name_validating": "tableing",
        "table_name_validating_failed": "tableing_failed",
    }
    for old_status, new_status in legacy_status_mapping.items():
        stmt = (
            update(File)
            .where(File.progress == old_status)
            .values(progress=new_status)
        )
        result = await session.execute(stmt)
        if result.rowcount > 0:
            logger.info("归一化历史状态 {} -> {}: {} 条记录", old_status, new_status, result.rowcount)

    status_mapping = {
        # 排队中的文件在重启后不会自行启动（BackgroundTasks 已丢失），
        # 归入 parsing_failed 让用户可以显式重试
        "queued": "parsing_failed",
        "parsing": "parsing_failed",
        "tableing": "tableing_failed",
        "chunking": "chunking_failed",
        "embedding": "embedding_failed",
        "extracting": "extracting_failed",
        "analyzing": "analyzing_failed",
    }

    for ing_status, failed_status in status_mapping.items():
        stmt = (
            update(File)
            .where(File.progress == ing_status)
            .values(progress=failed_status, error=f"服务重启时状态恢复：{ing_status} -> {failed_status}")
        )
        result = await session.execute(stmt)
        if result.rowcount > 0:
            logger.info("恢复 {} 状态为 {}: {} 条记录", ing_status, failed_status, result.rowcount)

    await session.commit()
    logger.info("异常状态恢复完成")


async def cleanup_garbage_data(
    session: AsyncSession,
    milvus_client: Optional[MilvusClient] = None,
) -> None:
    """根据失败状态执行对应的垃圾数据清理。

    - parsing_failed → 清理 file_content, file_table, file_chunk, Milvus
    - tableing_failed → 清理 file_table, file_chunk, extraction_result, analysis_result, Milvus
    - chunking_failed → 清理 file_chunk, Milvus
    - embedding_failed → 清理 Milvus 中 file_id 对应记录
    - extracting_failed → 清理 extraction_result 中 file_id 对应记录
    - analyzing_failed → 清理 analysis_result 中 file_id 对应记录
    """
    def delete_milvus_file(file_id: str) -> None:
        if milvus_client is None:
            return
        try:
            milvus_client.delete_by_file_id(file_id)
        except Exception as e:
            logger.warning("Milvus 删除 file_id={} 失败: {}", file_id, e)

    # parsing_failed: 清理 file_content, file_table, file_chunk, Milvus
    stmt = select(File.file_id).where(File.progress == "parsing_failed")
    result = await session.execute(stmt)
    parsing_failed_ids = [row[0] for row in result.fetchall()]
    for file_id in parsing_failed_ids:
        await session.execute(delete(FileContent).where(FileContent.file_id == file_id))
        await session.execute(delete(FileTable).where(FileTable.file_id == file_id))
        await session.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
        delete_milvus_file(file_id)
    if parsing_failed_ids:
        logger.info("清理 parsing_failed 数据: {} 个文件", len(parsing_failed_ids))

    # tableing_failed: 清理 file_table, file_chunk, extraction_result, analysis_result, Milvus
    stmt = select(File.file_id).where(File.progress == "tableing_failed")
    result = await session.execute(stmt)
    tableing_failed_ids = [row[0] for row in result.fetchall()]
    for file_id in tableing_failed_ids:
        await session.execute(delete(FileTable).where(FileTable.file_id == file_id))
        await session.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
        await session.execute(delete(ExtractionResult).where(ExtractionResult.file_id == file_id))
        await session.execute(delete(AnalysisResult).where(AnalysisResult.file_id == file_id))
        delete_milvus_file(file_id)
    if tableing_failed_ids:
        logger.info("清理 tableing_failed 数据: {} 个文件", len(tableing_failed_ids))

    # chunking_failed: 清理 file_chunk, Milvus
    stmt = select(File.file_id).where(File.progress == "chunking_failed")
    result = await session.execute(stmt)
    chunking_failed_ids = [row[0] for row in result.fetchall()]
    for file_id in chunking_failed_ids:
        await session.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
        delete_milvus_file(file_id)
    if chunking_failed_ids:
        logger.info("清理 chunking_failed 数据: {} 个文件", len(chunking_failed_ids))

    # embedding_failed: 清理 Milvus
    stmt = select(File.file_id).where(File.progress == "embedding_failed")
    result = await session.execute(stmt)
    embedding_failed_ids = [row[0] for row in result.fetchall()]
    for file_id in embedding_failed_ids:
        delete_milvus_file(file_id)
    if embedding_failed_ids:
        logger.info("清理 embedding_failed 数据: {} 个文件", len(embedding_failed_ids))

    # extracting_failed: 清理 extraction_result
    stmt = select(File.file_id).where(File.progress == "extracting_failed")
    result = await session.execute(stmt)
    extracting_failed_ids = [row[0] for row in result.fetchall()]
    for file_id in extracting_failed_ids:
        await session.execute(delete(ExtractionResult).where(ExtractionResult.file_id == file_id))
    if extracting_failed_ids:
        logger.info("清理 extracting_failed 数据: {} 个文件", len(extracting_failed_ids))

    # analyzing_failed: 清理 analysis_result
    stmt = select(File.file_id).where(File.progress == "analyzing_failed")
    result = await session.execute(stmt)
    analyzing_failed_ids = [row[0] for row in result.fetchall()]
    for file_id in analyzing_failed_ids:
        await session.execute(delete(AnalysisResult).where(AnalysisResult.file_id == file_id))
    if analyzing_failed_ids:
        logger.info("清理 analyzing_failed 数据: {} 个文件", len(analyzing_failed_ids))

    await session.commit()
    logger.info("垃圾数据清理完成")


async def cleanup_orphan_pdfs(
    session: AsyncSession,
    *,
    min_age_seconds: int = ORPHAN_PDF_MIN_AGE_SECONDS,
) -> None:
    """清理 uploads/ 下不在 files 表中且超过保护窗的孤儿 PDF。"""
    from utils import vl_client

    storage_dir = vl_client._get_pdf_storage_dir()
    if not storage_dir.exists():
        return

    stmt = select(File.file_id)
    result = await session.execute(stmt)
    valid_ids = {row[0] for row in result.fetchall()}

    now = time.time()
    removed = 0
    skipped_recent = 0
    for pdf_file in storage_dir.glob("*.pdf"):
        file_id = pdf_file.stem
        if file_id in valid_ids:
            continue
        if min_age_seconds > 0:
            try:
                stat = pdf_file.stat()
            except OSError as e:
                logger.warning("读取孤儿 PDF 状态失败 {}: {}", pdf_file, e)
                continue
            # 同时考虑创建时间与修改时间，避免误删仍在上传或刚落盘但尚未入库的文件
            file_ts = max(stat.st_ctime, stat.st_mtime)
            if now - file_ts <= min_age_seconds:
                skipped_recent += 1
                continue
        try:
            pdf_file.unlink()
            removed += 1
        except OSError as e:
            logger.warning("删除孤儿 PDF 失败 {}: {}", pdf_file, e)
    if removed > 0 or skipped_recent > 0:
        logger.info("清理孤儿 PDF: 删除 {} 个，保护窗内跳过 {} 个", removed, skipped_recent)


async def run_init() -> None:
    """启动时执行完整初始化流程。"""
    await init_database()

    # 确保 Milvus Collection 存在
    milvus_client: Optional[MilvusClient] = None
    try:
        client = MilvusClient()
        client.connect()
        client.ensure_collection()
        milvus_client = client
        logger.info("Milvus collection 检查完成")
    except Exception as e:
        logger.warning(
            "Milvus 初始化失败，服务将继续启动；向量化和语义检索暂不可用，"
            "启动时 Milvus 向量清理将跳过: {}",
            e,
        )

    # 执行状态恢复和垃圾清理
    session_factory = get_session_factory()
    async with session_factory() as session:
        await recover_abnormal_status(session)
        from service.analysis_task_store import recover_interrupted_tasks
        await recover_interrupted_tasks(session)
        from service.invocation_log_service import recover_interrupted_logs
        await recover_interrupted_logs(session)
        await cleanup_garbage_data(session, milvus_client=milvus_client)
        await cleanup_orphan_pdfs(session)
        from service.retention_service import enforce_pdf_retention
        await enforce_pdf_retention(session)
        from service.agent_conversation_retention_service import cleanup_expired_agent_conversations
        try:
            await cleanup_expired_agent_conversations(session)
        except Exception as e:
            logger.error("启动时智能体会话保留清理失败，将由后台周期任务重试: {}", e)

    logger.info("服务初始化完成")
