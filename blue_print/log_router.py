"""日志查看路由：/log/*"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from model.schemas import ResponseWrapper


router = APIRouter(prefix="/log", tags=["log"])

_LOGS_DIR = Path(__file__).resolve().parents[1] / "logs"
_MAX_TAIL_LINES = 2000
_POLL_INTERVAL_SECONDS = 0.8
_HEARTBEAT_SECONDS = 15
_TAIL_CHUNK_SIZE = 65536
_STREAM_BATCH_LINES = 200
_AUTH_CHECK_INTERVAL_SECONDS = 1.5
MAX_LOG_SUBSCRIBERS = 20
_LOG_LEVELS = ("TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL")

_active_subscribers = 0


def _sse_event(event: str, data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {payload}\n\n"


def _collect_log_files() -> list[tuple[Path, int, float, int]]:
    """收集应用日志文件元数据，单次 stat 并跳过并发删除的文件。"""
    if not _LOGS_DIR.exists():
        return []
    entries: list[tuple[Path, int, float, int]] = []
    for path in _LOGS_DIR.glob("app_*.log"):
        try:
            st = path.stat()
            if not path.is_file():
                continue
        except FileNotFoundError:
            continue
        entries.append((path, st.st_size, st.st_mtime, st.st_mtime_ns))
    entries.sort(key=lambda item: (item[3], item[0].name), reverse=True)
    return entries


def _log_files() -> list[Path]:
    return [item[0] for item in _collect_log_files()]


def _latest_log_file() -> Path | None:
    files = _log_files()
    return files[0] if files else None


def _resolve_log_file(file_name: str | None) -> Path | None:
    if not file_name:
        return _latest_log_file()

    safe_name = Path(file_name).name
    candidate = (_LOGS_DIR / safe_name).resolve()
    logs_dir = _LOGS_DIR.resolve()

    if candidate.parent != logs_dir or not safe_name.startswith("app_") or candidate.suffix != ".log":
        raise HTTPException(status_code=400, detail="日志文件名不合法")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="日志文件不存在")
    return candidate


def _clamp_tail_lines(lines: int) -> int:
    return max(0, min(lines, _MAX_TAIL_LINES))


def _normalize_level(level: str | None) -> str:
    value = (level or "").strip().upper()
    if value and value not in _LOG_LEVELS:
        raise HTTPException(status_code=400, detail="日志等级不合法")
    return value


def _detect_level(line: str) -> str:
    parts = line.split(" | ", 4)
    if len(parts) >= 3:
        maybe_level = parts[1].strip().upper()
        if maybe_level in _LOG_LEVELS:
            return maybe_level
    return "INFO"


def _parse_log_line(line: str) -> dict:
    """解析当前日志格式，给前端分列展示；兼容旧格式。"""
    raw = line.rstrip("\r\n")
    parts = raw.split(" | ", 4)
    if len(parts) >= 5 and parts[1].strip().upper() in _LOG_LEVELS:
        return {
            "timestamp": parts[0].strip(),
            "level": parts[1].strip().upper(),
            "type_id": parts[2].strip() or "-",
            "file_id": parts[3].strip() or "-",
            "message": parts[4],
        }
    if len(parts) >= 3 and parts[1].strip().upper() in _LOG_LEVELS:
        return {
            "timestamp": parts[0].strip(),
            "level": parts[1].strip().upper(),
            "type_id": "-",
            "file_id": "-",
            "message": parts[-1],
        }
    return {
        "timestamp": "",
        "level": "INFO",
        "type_id": "-",
        "file_id": "-",
        "message": raw,
    }


def _line_payload(path: Path, line: str, offset: int | None = None) -> dict:
    parsed = _parse_log_line(line)
    return {
        "file": path.name,
        "level": parsed["level"],
        "line": line.rstrip("\r\n"),
        "timestamp": parsed["timestamp"],
        "type_id": parsed["type_id"],
        "file_id": parsed["file_id"],
        "message": parsed["message"],
        "offset": offset,
    }


def _match_level(line: str, level: str) -> bool:
    return not level or _detect_level(line) == level


def _tail_lines_with_meta(
    path: Path,
    lines: int,
    chunk_size: int = _TAIL_CHUNK_SIZE,
) -> tuple[list[str], int, tuple[int, int]]:
    """从文件末尾按字节倒序分块读取最近 lines 行，同时在同一句柄上返回 end_offset 与文件标识。"""
    step = max(1, int(chunk_size))
    with path.open("rb") as fh:
        st = os.fstat(fh.fileno())
        file_sig = (st.st_dev, st.st_ino)
        fh.seek(0, os.SEEK_END)
        end_offset = fh.tell()

        if lines <= 0 or end_offset <= 0:
            return [], end_offset, file_sig

        chunks: list[bytes] = []
        newline_count = 0
        pos = end_offset
        ends_with_nl: bool | None = None
        target_newlines = lines

        while pos > 0:
            read_start = max(0, pos - step)
            fh.seek(read_start)
            data = fh.read(pos - read_start)
            if not data:
                break

            if ends_with_nl is None:
                ends_with_nl = data.endswith(b"\n")
                # 末尾带换行时，凑够 N 行需要往回看到 N+1 个换行（或到达文件头）
                target_newlines = lines + 1 if ends_with_nl else lines

            newline_count += data.count(b"\n")
            chunks.append(data)
            pos = read_start
            if newline_count >= target_newlines:
                break

    if not chunks:
        return [], end_offset, file_sig

    # 字节级倒序拼合后再做 UTF-8 解码，彻底避免多字节字符跨 64 KB 块边界被截断乱码
    raw = b"".join(reversed(chunks))
    raw_lines = raw.split(b"\n")
    if ends_with_nl and raw_lines and raw_lines[-1] == b"":
        raw_lines.pop()

    selected = raw_lines[-lines:]
    last_idx = len(selected) - 1
    result: list[str] = []
    for idx, item in enumerate(selected):
        line_text = item.rstrip(b"\r").decode("utf-8", errors="replace")
        if idx < last_idx or ends_with_nl:
            line_text += "\n"
        result.append(line_text)
    return result, end_offset, file_sig


def _tail_lines_with_offset(
    path: Path,
    lines: int,
    chunk_size: int = _TAIL_CHUNK_SIZE,
) -> tuple[list[str], int]:
    """倒序分块读取末尾 lines 行并返回 (result_lines, end_offset)。"""
    result, end_offset, _ = _tail_lines_with_meta(path, lines, chunk_size=chunk_size)
    return result, end_offset


def _tail_lines(path: Path, lines: int) -> list[str]:
    result, _ = _tail_lines_with_offset(path, lines)
    return result


def _read_log_batch(
    path: Path,
    position: int,
    last_inode: tuple[int, int] | None,
    batch_lines: int = _STREAM_BATCH_LINES,
) -> tuple[list[tuple[str, int]], int, tuple[int, int] | None, bool, bool]:
    """在工作线程中读取最多 batch_lines 行增量日志后立即关闭文件句柄。

    返回: (rows, new_position, new_inode, rotated_in_place, has_more)
    """
    try:
        fh = path.open("rb")
    except FileNotFoundError:
        return [], position, last_inode, False, False

    rows: list[tuple[str, int]] = []
    with fh:
        st = os.fstat(fh.fileno())
        inode = (st.st_dev, st.st_ino)
        current_size = st.st_size
        rotated_in_place = (last_inode is not None and inode != last_inode) or current_size < position
        if rotated_in_place:
            position = 0

        fh.seek(position)
        for _ in range(max(1, batch_lines)):
            raw_line = fh.readline()
            if not raw_line:
                break
            position = fh.tell()
            rows.append((raw_line.decode("utf-8", errors="replace"), position))
        has_more = len(rows) >= batch_lines and position < current_size

    return rows, position, inode, rotated_in_place, has_more


@router.get("/files", response_model=ResponseWrapper)
async def list_log_files():
    """列出可查看的应用日志文件。"""
    items = await asyncio.to_thread(_collect_log_files)
    return ResponseWrapper(
        data={
            "current": items[0][0].name if items else None,
            "items": [
                {
                    "name": path.name,
                    "size": size,
                    "modified_at": mtime,
                }
                for path, size, mtime, _ in items
            ],
        }
    )


@router.get("/recent", response_model=ResponseWrapper)
async def get_recent_logs(
    file: str | None = None,
    lines: int = Query(default=200, ge=0, le=_MAX_TAIL_LINES),
    level: str | None = None,
):
    """读取最近若干行应用日志。"""
    level_filter = _normalize_level(level)
    path = await asyncio.to_thread(_resolve_log_file, file)

    if path is None:
        return ResponseWrapper(data={"file": None, "lines": []})

    raw_lines, _ = await asyncio.to_thread(
        _tail_lines_with_offset,
        path,
        _clamp_tail_lines(lines),
    )
    recent_lines = [
        _line_payload(path, line)
        for line in raw_lines
        if _match_level(line, level_filter)
    ]
    return ResponseWrapper(data={"file": path.name, "lines": recent_lines})


@router.get("/stream")
async def stream_logs(
    request: Request,
    file: str | None = None,
    tail: int = Query(default=200, ge=0, le=_MAX_TAIL_LINES),
    level: str | None = None,
):
    """实时推送应用日志。未指定 file 时自动跟随最新 app_*.log。"""
    global _active_subscribers

    level_filter = _normalize_level(level)
    if _active_subscribers >= MAX_LOG_SUBSCRIBERS:
        raise HTTPException(
            status_code=429,
            detail="日志实时订阅连接数已达上限，请稍后重试",
        )

    _active_subscribers += 1
    released = False

    def release_subscriber() -> None:
        global _active_subscribers
        nonlocal released
        if not released:
            released = True
            _active_subscribers = max(0, _active_subscribers - 1)

    try:
        initial_path = await asyncio.to_thread(_resolve_log_file, file)
    except Exception:
        release_subscriber()
        raise

    follow_latest = not file

    async def event_generator():
        from service.settings_auth_service import settings_auth
        from utils.auth_middleware import COOKIE_NAME, api_key_identity, client_ip, in_networks
        from utils.config import get_config

        def session_valid() -> bool:
            # 持续连接跟随会话、Key 禁用/过期或来源白名单撤销而失效。
            identity = getattr(request.state, "auth_identity", None)
            if identity == "admin":
                return settings_auth.validate(request.cookies.get(COOKIE_NAME))
            if identity and identity.startswith("key:"):
                return identity == f"key:{api_key_identity(request.headers.get('authorization'))}"
            if identity and identity.startswith("ip:"):
                address = client_ip(request)
                return identity == f"ip:{address}" and in_networks(address, (
                    entry.network for entry in get_config().access_control.ip_allowlist if entry.enabled
                ))
            return True

        last_auth_check = 0.0

        def auth_ok(force: bool = False) -> bool:
            nonlocal last_auth_check
            now = time.monotonic()
            if not force and (now - last_auth_check) < _AUTH_CHECK_INTERVAL_SECONDS:
                return True
            last_auth_check = now
            return session_valid()

        path = initial_path
        position = 0
        last_inode: tuple[int, int] | None = None
        last_heartbeat = time.monotonic()

        try:
            if not auth_ok(force=True):
                yield _sse_event("auth_required", {"message": "登录已过期"})
                return
            if path is None:
                yield _sse_event("ready", {"file": None, "message": "暂无日志文件"})
            else:
                tail_lines, position, last_inode = await asyncio.to_thread(
                    _tail_lines_with_meta,
                    path,
                    _clamp_tail_lines(tail),
                )
                yield _sse_event("ready", {"file": path.name, "message": "日志连接已建立"})
                for idx, line in enumerate(tail_lines):
                    if idx > 0 and idx % _STREAM_BATCH_LINES == 0 and not auth_ok():
                        yield _sse_event("auth_required", {"message": "登录已过期"})
                        return
                    if _match_level(line, level_filter):
                        yield _sse_event("line", _line_payload(path, line))

            while not await request.is_disconnected():
                if not auth_ok():
                    yield _sse_event("auth_required", {"message": "登录已过期"})
                    return
                if follow_latest:
                    latest = await asyncio.to_thread(_latest_log_file)
                    if latest != path:
                        # 切换日志文件（低频轮转）前强制复核身份，避免向已失效连接推送新文件事件
                        if not auth_ok(force=True):
                            yield _sse_event("auth_required", {"message": "登录已过期"})
                            return
                        path = latest
                        position = 0
                        last_inode = None
                        if path is not None:
                            yield _sse_event("rotated", {"file": path.name, "message": "已切换到最新日志"})

                has_more = False
                if path is not None:
                    rows, position, last_inode, _, has_more = await asyncio.to_thread(
                        _read_log_batch,
                        path,
                        position,
                        last_inode,
                        _STREAM_BATCH_LINES,
                    )
                    # 文件句柄已在工作线程内关闭，再回到主循环逐条 yield
                    for line, line_offset in rows:
                        if _match_level(line, level_filter):
                            yield _sse_event("line", _line_payload(path, line, line_offset))

                now = time.monotonic()
                if now - last_heartbeat >= _HEARTBEAT_SECONDS:
                    yield _sse_event("heartbeat", {"file": path.name if path else None, "ts": now})
                    last_heartbeat = now

                if has_more:
                    await asyncio.sleep(0)
                else:
                    await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        finally:
            release_subscriber()

    try:
        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except Exception:
        release_subscriber()
        raise
