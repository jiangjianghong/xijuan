"""日志配置模块：使用 loguru 配置控制台 + 文件日志输出。"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
import zipfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterator

from loguru import logger


_EMPTY_LOG_VALUE = "-"
_DEFAULT_LOG_LEVEL = "DEBUG"
_DEFAULT_LOG_MAX_BYTES = 50 * 1024 * 1024  # 50 MB
_DEFAULT_RETENTION_DAYS = 30
_FILE_ID_RE = re.compile(r"(?:^|[\s,，(（])file_id=([^\s,，:：)）]+)")
_TYPE_ID_RE = re.compile(r"(?:^|[\s,，(（])type_id=([^\s,，:：)）]+)")


# ---------------------------------------------------------------------------
# 屏蔽前端高频轮询接口的 uvicorn access log，避免日志刷屏
# ---------------------------------------------------------------------------
class _PollingFilter(logging.Filter):
    """过滤掉前端轮询产生的 access log。"""

    _QUIET_PATHS = ("/file/list", "/status", "/auth/session")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(p in msg for p in self._QUIET_PATHS)


logging.getLogger("uvicorn.access").addFilter(_PollingFilter())

_LOGS_DIR = Path(__file__).resolve().parent


def _normalize_log_value(value: object) -> str:
    """统一日志上下文字段的空值展示。"""
    if value is None:
        return _EMPTY_LOG_VALUE
    text = str(value).strip()
    return text or _EMPTY_LOG_VALUE


def _infer_from_message(pattern: re.Pattern[str], message: str) -> str:
    match = pattern.search(message)
    if not match:
        return _EMPTY_LOG_VALUE
    return _normalize_log_value(match.group(1))


def _ensure_log_context(record: dict) -> None:
    """补齐 type_id/file_id，未绑定时从消息中的显式字段兜底提取。"""
    extra = record["extra"]
    message = record["message"]

    type_id = _normalize_log_value(extra.get("type_id"))
    file_id = _normalize_log_value(extra.get("file_id"))

    if type_id == _EMPTY_LOG_VALUE:
        type_id = _infer_from_message(_TYPE_ID_RE, message)
    if file_id == _EMPTY_LOG_VALUE:
        file_id = _infer_from_message(_FILE_ID_RE, message)

    extra["type_id"] = type_id
    extra["file_id"] = file_id


def _console_format(record: dict) -> str:
    _ensure_log_context(record)
    location = ""
    if record["level"].no >= logging.ERROR:
        location = "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    return (
        "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{extra[type_id]}</cyan> | "
        "<cyan>{extra[file_id]}</cyan> | "
        f"{location}<level>{{message}}</level>\n{{exception}}"
    )


def _file_format(record: dict) -> str:
    _ensure_log_context(record)
    location = ""
    if record["level"].no >= logging.ERROR:
        location = "{name}:{function}:{line} - "
    return (
        "{time:YYYY-MM-DD HH:mm:ss} | "
        "{level: <8} | "
        "{extra[type_id]} | "
        "{extra[file_id]} | "
        f"{location}{{message}}\n{{exception}}"
    )


@contextmanager
def log_context(file_id: object = None, type_id: object = None) -> Iterator[None]:
    """在当前异步任务/线程内绑定日志业务上下文。"""
    extra = {}
    if file_id is not None:
        extra["file_id"] = _normalize_log_value(file_id)
    if type_id is not None:
        extra["type_id"] = _normalize_log_value(type_id)

    with logger.contextualize(**extra):
        yield


def _resolve_log_level() -> str:
    """从 APP_LOG_LEVEL 读取文件日志级别，默认保持 DEBUG。"""
    raw = (os.getenv("APP_LOG_LEVEL") or "").strip().upper()
    valid_levels = {"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"}
    return raw if raw in valid_levels else _DEFAULT_LOG_LEVEL


def _resolve_log_max_bytes() -> int:
    """从 APP_LOG_MAX_BYTES 或 APP_LOG_ROTATION_MB 读取单文件轮转阈值，默认 50 MB。"""
    raw_bytes = (os.getenv("APP_LOG_MAX_BYTES") or "").strip()
    if raw_bytes:
        try:
            value = int(raw_bytes)
            if value > 0:
                return value
        except ValueError:
            pass

    raw_mb = (os.getenv("APP_LOG_ROTATION_MB") or "").strip()
    if raw_mb:
        try:
            value_mb = float(raw_mb)
            if value_mb > 0:
                return max(1, int(value_mb * 1024 * 1024))
        except ValueError:
            pass

    return _DEFAULT_LOG_MAX_BYTES


def _make_rotation(max_bytes: int) -> Callable[[object, object], bool]:
    """构建大小上限与跨天 00:00 双限轮转策略函数。"""
    last_date: date | None = None

    def _should_rotate(message, file) -> bool:
        nonlocal last_date
        try:
            current_size = int(file.tell())
        except OSError:
            try:
                current_size = os.path.getsize(file.name)
            except OSError as exc:
                sys.stderr.write(f"[logs] 读取日志文件大小失败，跳过本次轮转判断: {exc}\n")
                return False

        msg_time = message.record["time"]
        msg_date = msg_time.date() if isinstance(msg_time, datetime) else msg_time

        if last_date is None:
            if current_size > 0:
                try:
                    last_date = datetime.fromtimestamp(os.path.getmtime(file.name)).date()
                except OSError:
                    last_date = msg_date
            else:
                last_date = msg_date

        # 空文件不触发无意义轮转，仅刷新当前日期基准
        if current_size <= 0:
            last_date = msg_date
            return False

        # 跨天（00:00 后首条日志）触发轮转
        if msg_date != last_date:
            last_date = msg_date
            return True

        # 大小达到上限或写入该条后将超过上限时触发轮转
        if current_size >= max_bytes:
            last_date = msg_date
            return True

        msg_text = str(message)
        if current_size + len(msg_text) * 4 >= max_bytes:
            msg_bytes = len(msg_text.encode("utf-8", errors="ignore"))
            if current_size + msg_bytes > max_bytes:
                last_date = msg_date
                return True

        return False

    return _should_rotate


def _safe_zip_compress(filepath: str) -> None:
    """安全 ZIP 压缩；Windows 文件被占用等 PermissionError/OSError 降级提示不崩。"""
    zip_path = f"{filepath}.zip"
    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(filepath, arcname=os.path.basename(filepath))
        os.remove(filepath)
    except PermissionError as exc:
        sys.stderr.write(f"[logs] 日志压缩遇到权限/占用冲突，暂保留原文件待下轮处理: {filepath}, error={exc}\n")
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
            except OSError:
                pass
    except OSError as exc:
        sys.stderr.write(f"[logs] 日志压缩失败，暂保留原文件: {filepath}, error={exc}\n")
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
            except OSError:
                pass


def _make_safe_retention(days: int = _DEFAULT_RETENTION_DAYS) -> Callable[[list[str]], None]:
    """安全保留策略；Windows 删除旧日志遇 PermissionError 时降级跳过不崩。"""
    max_age_seconds = days * 86400

    def _cleanup(logs: list[str]) -> None:
        cutoff = time.time() - max_age_seconds
        for path in logs:
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except FileNotFoundError:
                continue
            except PermissionError as exc:
                sys.stderr.write(f"[logs] 清理过期日志遇到权限/占用冲突，留待下轮重试: {path}, error={exc}\n")
            except OSError as exc:
                sys.stderr.write(f"[logs] 清理过期日志失败: {path}, error={exc}\n")

    return _cleanup


# 移除默认 handler
logger.remove()

# 控制台输出（异步 enqueue，避免主事件循环阻塞）
logger.add(
    sys.stderr,
    level="INFO",
    format=_console_format,
    diagnose=False,
    enqueue=True,
)

# 文件输出（异步 enqueue，大小上限与跨天 00:00 双限轮转，保留 30 天）
logger.add(
    _LOGS_DIR / "app_{time:YYYY-MM-DD}.log",
    level=_resolve_log_level(),
    rotation=_make_rotation(_resolve_log_max_bytes()),
    retention=_make_safe_retention(_DEFAULT_RETENTION_DAYS),
    compression=_safe_zip_compress,
    encoding="utf-8",
    format=_file_format,
    diagnose=False,
    enqueue=True,
)
