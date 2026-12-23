"""MinerU 解析客户端：调用 MinerU 服务解析 PDF 文件（支持同步与异步任务模式）。"""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import inspect
import io
import json
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import quote

import httpx
from loguru import logger

from utils.config import get_config
from utils.http_pool import build_httpx_timeout, compute_retry_delay, get_model_client


class MineruTaskTerminalError(RuntimeError):
    """远端 MinerU 任务已进入不可续接的终态（如 404 不存在、failed、cancelled 或 4xx）。"""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class MineruAuthError(RuntimeError):
    """MinerU 认证/鉴权失败（HTTP 401/403）。

    刻意不继承 ``MineruTaskTerminalError``，避免网关短暂鉴权抖动误清有效 ``mineru_task_id``。
    """


class MineruUnknownStateError(RuntimeError):
    """远端 MinerU 任务连续返回未知或空状态。

    刻意不继承 ``MineruTaskTerminalError``，确保上层保留 ``mineru_task_id`` 供人工或重试核对。
    """


@dataclass(frozen=True)
class DeferredRemoteParsing:
    """MinerU 异步任务已提交落库并释放管线槽位，等待后台轮询器接管。"""

    file_id: str
    task_id: str
    fingerprint: str
    run_version: Optional[int] = None


def compute_mineru_task_fingerprint(
    base_url: Optional[str],
    backend: Optional[str],
    max_parse_pages: Optional[int],
) -> str:
    """计算 MinerU 异步任务参数指纹，用于防跨参数/跨服务误续接。"""
    normalized_url = (base_url or "").rstrip("/")
    normalized_backend = (backend or "").strip()
    pages_token = str(max_parse_pages) if max_parse_pages else "all"
    raw = f"{normalized_url}|{normalized_backend}|{pages_token}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_not_found_terminal_error(exc: MineruTaskTerminalError) -> bool:
    """判断终态错误是否属于 404 / 任务不存在或已过期（可触发 1 次回落重提交）。"""
    if getattr(exc, "status_code", None) == 404:
        return True
    msg = str(exc).lower()
    return "404" in msg or "不存在" in msg or "未找到" in msg or "not found" in msg


async def cancel_remote_task(base_url: str, task_id: str) -> bool:
    """尽力向远端 MinerU 发送取消任务请求（DELETE /tasks/{task_id}，超时 2s）。

    任何 404/405/非 2xx/网络异常均仅记录日志，绝不向上抛错干扰本地取消或删除流程。
    """
    clean_url = (base_url or "").rstrip("/")
    clean_task_id = (task_id or "").strip()
    if not clean_url or not clean_task_id:
        return False
    cancel_url = f"{clean_url}/tasks/{quote(clean_task_id, safe='')}"
    try:
        client = get_model_client()
        resp = await client.delete(cancel_url, timeout=build_httpx_timeout(2.0))
    except Exception as exc:
        logger.debug(
            "尽力取消远端 MinerU 任务异常（已忽略）: task_id={}, error={}",
            clean_task_id,
            exc,
        )
        return False

    status_code = getattr(resp, "status_code", None)
    if status_code in (404, 405):
        logger.debug(
            "远端 MinerU 不支持取消或任务已不存在 (HTTP {}): task_id={}",
            status_code,
            clean_task_id,
        )
        return False
    if status_code is not None and not (200 <= status_code < 300):
        logger.warning(
            "尽力取消远端 MinerU 任务返回非 2xx (HTTP {}，已忽略): task_id={}",
            status_code,
            clean_task_id,
        )
        return False
    logger.info("已向远端 MinerU 发送任务取消请求: task_id={}", clean_task_id)
    return True


class _TransientResponseError(RuntimeError):
    """非 2xx（含 3xx 重定向维护页）或响应体非合法 JSON 的可重试瞬断异常。"""


_ACTIVE_STATES = {
    "pending",
    "queued",
    "processing",
    "running",
    "started",
    "waiting",
    "waiting-file",
    "in_progress",
    "parsing",
    "converting",
}
_COMPLETED_STATES = {"completed", "success", "succeeded", "finished", "done"}
_FAILED_STATES = {"failed", "failure", "error", "cancelled", "canceled"}
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_SUBMIT_RETRY_DELAYS = (1.0, 2.0)
_RESULT_RETRY_DELAYS = (1.0, 2.0)
_PROBE_RETRY_DELAYS = (0.5, 1.0)
_LOG_HEARTBEAT_SECONDS = 30.0
_MAX_UNKNOWN_STATES = 3
_SPOOL_CHUNK_SIZE = 1024 * 1024
_ZIP_READ_CHUNK_SIZE = 64 * 1024
_ZIP_MAGIC = b"PK\x03\x04"
_DEFAULT_SPOOL_THRESHOLD_BYTES = 32 * 1024 * 1024
_DEFAULT_ZIP_WARN_RATIO = 50.0


def _parse_json_safe(resp: Any) -> Any:
    """安全校验响应状态并解析 JSON；将非 2xx（含 3xx）与 JSON 解析失败统一转为可重试瞬断异常。"""
    status_code = getattr(resp, "status_code", None)
    if status_code is not None and not (200 <= status_code < 300):
        try:
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise _TransientResponseError(f"HTTP {status_code}: {exc}") from exc
        raise _TransientResponseError(f"HTTP {status_code}: 非 2xx 响应")
    try:
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise _TransientResponseError(f"响应状态异常: {exc}") from exc
    try:
        return resp.json()
    except (ValueError, json.JSONDecodeError) as exc:
        raise _TransientResponseError(f"响应体不是合法 JSON: {exc}") from exc


def _resolve_deadline_timeout(
    stage_timeout: float,
    deadline: Optional[float],
    err_msg: str,
) -> httpx.Timeout:
    """按剩余总期限截断单阶段超时并构造分阶段 ``httpx.Timeout``。"""
    effective = float(stage_timeout)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(err_msg)
        effective = min(effective, remaining)
    return build_httpx_timeout(effective)


async def _sleep_with_deadline(
    delay: float,
    deadline: Optional[float],
    err_msg: str,
) -> None:
    """受总期限约束的退避等待。"""
    sleep_seconds = float(delay)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(err_msg)
        sleep_seconds = min(sleep_seconds, remaining)
    await asyncio.sleep(sleep_seconds)


def _build_parse_form_data(
    file_id: Optional[str],
    max_parse_pages: Optional[int],
    backend: Optional[str],
) -> Dict[str, str]:
    """构造 MinerU /file_parse 与 /tasks 共用的表单参数。"""
    end_page_id = str(max_parse_pages - 1) if max_parse_pages else "99999"
    data: Dict[str, str] = {
        "return_middle_json": "true",
        "return_model_output": "false",
        "return_md": "true",
        "return_images": "false",
        "response_format_zip": "false",
        "start_page_id": "0",
        "end_page_id": end_page_id,
        "parse_method": "auto",
        "lang_list": "ch",
        "output_dir": f"./{file_id}" if file_id else ".",
    }
    clean_backend = (backend or "").strip()
    if clean_backend:
        data["backend"] = clean_backend
    return data


def _stringify_middle_json(middle_json_raw: Any) -> str:
    """将 middle_json 统一规范化为 JSON 字符串。"""
    if middle_json_raw and not isinstance(middle_json_raw, str):
        return json.dumps(middle_json_raw, ensure_ascii=False)
    return middle_json_raw or ""


def _build_parse_result_dict(
    md_content: Any,
    middle_json_raw: Any,
    *,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """构建标准解析结果字典；按需携带已解析的 middle_json dict 以消除二次反序列化。"""
    middle_json_obj = middle_json_raw if isinstance(middle_json_raw, dict) else None
    middle_json_str = _stringify_middle_json(middle_json_raw)
    if (
        return_parsed_middle
        and middle_json_obj is None
        and isinstance(middle_json_raw, str)
        and middle_json_raw
    ):
        try:
            parsed = json.loads(middle_json_raw)
            if isinstance(parsed, dict):
                middle_json_obj = parsed
        except (ValueError, json.JSONDecodeError):
            middle_json_obj = None
    result: Dict[str, Any] = {
        "md_content": md_content or "",
        "middle_json": middle_json_str,
    }
    if return_parsed_middle:
        result["middle_json_obj"] = middle_json_obj
    return result


def _extract_parse_result(
    payload: Any,
    *,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """从 MinerU 返回 JSON 中提取 md_content 和 middle_json。"""
    if not isinstance(payload, dict):
        preview = repr(payload)[:300]
        raise RuntimeError(f"MinerU 返回了无法识别的非对象结果结构: {preview}")

    results = payload.get("results")
    if isinstance(results, dict) and results:
        first_result = next(iter(results.values()), None)
        if isinstance(first_result, dict):
            return _build_parse_result_dict(
                first_result.get("md_content", ""),
                first_result.get("middle_json"),
                return_parsed_middle=return_parsed_middle,
            )

    # 顶层兜底（兼容部分包装器或任务结果结构）
    if "md_content" in payload or "middle_json" in payload:
        return _build_parse_result_dict(
            payload.get("md_content", ""),
            payload.get("middle_json"),
            return_parsed_middle=return_parsed_middle,
        )

    preview = repr(payload)[:300]
    raise RuntimeError(f"MinerU 返回了无法识别的结果结构（缺少 results/md_content/middle_json）: {preview}")


def _extract_zip_stream(
    file_obj: Any,
    zip_warn_ratio: float = _DEFAULT_ZIP_WARN_RATIO,
    *,
    downloaded_bytes: int = 0,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """从 ZIP 文件对象流式提取首个 .md 与 middle_json；高膨胀比仅打 WARNING，绝不拒收。"""
    md_content = ""
    middle_json_str = ""
    middle_json_obj: Optional[Dict[str, Any]] = None
    total_uncompressed = 0
    total_compressed = 0
    warned = False

    def _check_ratio() -> None:
        nonlocal warned
        if warned or zip_warn_ratio <= 0:
            return
        denom = max(total_compressed if total_compressed > 0 else downloaded_bytes, 1)
        ratio = total_uncompressed / denom
        if ratio > zip_warn_ratio:
            warned = True
            logger.warning(
                "MinerU 返回 ZIP 解压膨胀比较高（已告警但继续正常处理，不拒收）: "
                "ratio={:.1f}, uncompressed_bytes={}, compressed_bytes={}, warn_ratio={}",
                ratio,
                total_uncompressed,
                denom,
                zip_warn_ratio,
            )

    def _read_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
        nonlocal total_uncompressed, total_compressed
        total_compressed += max(int(getattr(info, "compress_size", 0) or 0), 0)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        parts: list[str] = []
        with zf.open(info, "r") as member_fp:
            while True:
                chunk = member_fp.read(_ZIP_READ_CHUNK_SIZE)
                if not chunk:
                    break
                total_uncompressed += len(chunk)
                _check_ratio()
                decoded = decoder.decode(chunk, final=False)
                if decoded:
                    parts.append(decoded)
        tail = decoder.decode(b"", final=True)
        if tail:
            parts.append(tail)
        return "".join(parts)

    with zipfile.ZipFile(file_obj) as zf:
        infos = [info for info in zf.infolist() if not info.filename.endswith("/")]
        md_info = next((info for info in infos if info.filename.lower().endswith(".md")), None)
        middle_info = next(
            (
                info
                for info in infos
                if info.filename.lower().endswith("_middle.json")
                or Path(info.filename).name.lower() == "middle.json"
            ),
            None,
        )
        if md_info is not None:
            md_content = _read_member(zf, md_info)
        if middle_info is not None:
            middle_json_str = _read_member(zf, middle_info)
            if return_parsed_middle and middle_json_str:
                try:
                    parsed = json.loads(middle_json_str)
                    if isinstance(parsed, dict):
                        middle_json_obj = parsed
                except (ValueError, json.JSONDecodeError):
                    middle_json_obj = None

    result: Dict[str, Any] = {
        "md_content": md_content,
        "middle_json": middle_json_str,
    }
    if return_parsed_middle:
        result["middle_json_obj"] = middle_json_obj
    return result


def _extract_parse_result_from_zip(raw_bytes: bytes) -> Dict[str, str]:
    """从 MinerU 返回的 ZIP 压缩包中提取首个 .md 与 middle_json。"""
    return _extract_zip_stream(io.BytesIO(raw_bytes), downloaded_bytes=len(raw_bytes))


def _parse_response_payload(
    resp: Any,
    *,
    zip_warn_ratio: float = _DEFAULT_ZIP_WARN_RATIO,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """自动识别 JSON / ZIP 响应并提取解析结果（兼容轻量测试 FakeResponse）。"""
    headers = getattr(resp, "headers", None) or {}
    content_type = ""
    if hasattr(headers, "get"):
        content_type = str(headers.get("content-type", "") or "").lower()
    raw_content = getattr(resp, "content", None)
    is_zip = "zip" in content_type or (
        isinstance(raw_content, (bytes, bytearray)) and bytes(raw_content).startswith(_ZIP_MAGIC)
    )
    if is_zip and isinstance(raw_content, (bytes, bytearray)):
        raw_bytes = bytes(raw_content)
        return _extract_zip_stream(
            io.BytesIO(raw_bytes),
            zip_warn_ratio=zip_warn_ratio,
            downloaded_bytes=len(raw_bytes),
            return_parsed_middle=return_parsed_middle,
        )
    return _extract_parse_result(resp.json(), return_parsed_middle=return_parsed_middle)


def _get_content_type(resp: Any) -> str:
    headers = getattr(resp, "headers", None) or {}
    if hasattr(headers, "get"):
        return str(headers.get("content-type", "") or "").lower()
    return ""


async def _read_error_preview(resp: Any, limit: int = 300) -> str:
    """安全读取非 2xx 流式响应的简短错误文本，不吞掉主错误逻辑。"""
    aread = getattr(resp, "aread", None)
    if callable(aread):
        try:
            await aread()
        except Exception:
            return ""
    return (getattr(resp, "text", "") or "")[:limit]


async def _drain_response_to_spool(
    resp: Any,
    spool_threshold: int,
) -> tuple[tempfile.SpooledTemporaryFile[bytes], str, int, bytes]:
    """将已打开的响应流式写入 SpooledTemporaryFile（超出阈值自动溢出磁盘，零拒收）。"""
    content_type = _get_content_type(resp)
    spool: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
        max_size=spool_threshold
    )
    downloaded_bytes = 0
    head = b""
    try:
        aiter_bytes = getattr(resp, "aiter_bytes", None)
        if callable(aiter_bytes):
            async for chunk in aiter_bytes(chunk_size=_SPOOL_CHUNK_SIZE):
                if not chunk:
                    continue
                if len(head) < 4:
                    head += chunk[: 4 - len(head)]
                downloaded_bytes += len(chunk)
                if getattr(spool, "_rolled", False) or downloaded_bytes > spool_threshold:
                    await asyncio.to_thread(spool.write, chunk)
                else:
                    spool.write(chunk)
        else:
            raw = getattr(resp, "content", b"") or b""
            if raw:
                head = bytes(raw[:4])
                downloaded_bytes = len(raw)
                if downloaded_bytes > spool_threshold:
                    await asyncio.to_thread(spool.write, raw)
                else:
                    spool.write(raw)
        spool.seek(0)
        return spool, content_type, downloaded_bytes, head
    except BaseException:
        spool.close()
        raise


async def _download_to_spool(
    client: Any,
    method: str,
    url: str,
    *,
    timeout: Any = None,
    spool_threshold: int = _DEFAULT_SPOOL_THRESHOLD_BYTES,
    **request_kwargs: Any,
) -> tuple[tempfile.SpooledTemporaryFile[bytes], str, int, bytes]:
    """使用 client.stream 流式下载响应体到 SpooledTemporaryFile（自动溢出磁盘，零拒收）。"""
    stream_fn = getattr(client, "stream", None)
    if callable(stream_fn):
        call_kwargs = dict(request_kwargs)
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        async with stream_fn(method, url, **call_kwargs) as resp:
            resp.raise_for_status()
            return await _drain_response_to_spool(resp, spool_threshold)

    # 兼容无 stream() 方法的轻量测试客户端（FakeResponse fallback）
    http_fn = getattr(client, method.lower())
    call_kwargs = dict(request_kwargs)
    if timeout is not None:
        call_kwargs["timeout"] = timeout
    resp = await http_fn(url, **call_kwargs)
    resp.raise_for_status()
    return await _drain_response_to_spool(resp, spool_threshold)


def _parse_spool_sync(
    spool_file: tempfile.SpooledTemporaryFile[bytes],
    content_type: str = "",
    zip_warn_ratio: float = _DEFAULT_ZIP_WARN_RATIO,
    *,
    head: bytes = b"",
    downloaded_bytes: int = 0,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """在工作线程中解析已落盘/内存缓冲的 MinerU 响应体，并在 finally 中关闭释放临时文件。"""
    try:
        if not head:
            spool_file.seek(0)
            head = spool_file.read(4)
        spool_file.seek(0)
        is_zip = "zip" in (content_type or "").lower() or head.startswith(_ZIP_MAGIC)
        if is_zip:
            return _extract_zip_stream(
                spool_file,
                zip_warn_ratio=zip_warn_ratio,
                downloaded_bytes=downloaded_bytes,
                return_parsed_middle=return_parsed_middle,
            )
        payload = json.load(spool_file)
        return _extract_parse_result(
            payload,
            return_parsed_middle=return_parsed_middle,
        )
    finally:
        spool_file.close()


async def _parse_spool_in_thread(
    spool_file: tempfile.SpooledTemporaryFile[bytes],
    content_type: str,
    zip_warn_ratio: float,
    *,
    head: bytes = b"",
    downloaded_bytes: int = 0,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """将 spool 解析提交至工作线程；若调度前即被取消或抛错则由主线程兜底关闭。"""
    started = False

    def _run() -> Dict[str, Any]:
        nonlocal started
        started = True
        return _parse_spool_sync(
            spool_file,
            content_type,
            zip_warn_ratio,
            head=head,
            downloaded_bytes=downloaded_bytes,
            return_parsed_middle=return_parsed_middle,
        )

    try:
        return await asyncio.to_thread(_run)
    except BaseException:
        if not started:
            spool_file.close()
        raise


def _extract_task_id(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    value = payload.get("task_id") or payload.get("id") or ""
    return str(value).strip()


def _extract_task_status(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    value = payload.get("status") or payload.get("state") or ""
    return str(value).strip().lower()


def _extract_task_error(payload: Any) -> str:
    if not isinstance(payload, dict):
        return "未知错误"
    for key in ("error", "error_message", "detail", "message"):
        val = payload.get(key)
        if val:
            return str(val)
    return "未知错误"


async def _invoke_callback(cb: Optional[Callable[..., Any]], *args: Any) -> None:
    if cb is None:
        return
    result = cb(*args)
    if inspect.isawaitable(result):
        await result


def _ensure_pdf_source(
    file_content: Optional[bytes],
    pdf_path: Optional[Path],
) -> tuple[Optional[bytes], Optional[Path]]:
    """校验并返回可用的 PDF 输入源（优先使用磁盘路径流式上传）。"""
    if pdf_path is not None:
        return None, Path(pdf_path)
    if file_content is not None:
        return file_content, None
    raise FileNotFoundError("缺少 PDF 文件源（pdf_path 与 file_content 均为空），无法提交解析")


async def _parse_pdf_sync(
    *,
    file_name: str,
    file_content: Optional[bytes] = None,
    pdf_path: Optional[Path] = None,
    file_id: Optional[str],
    base_url: str,
    timeout: int,
    max_parse_pages: Optional[int],
    backend: Optional[str],
    result_spool_threshold_bytes: int = _DEFAULT_SPOOL_THRESHOLD_BYTES,
    zip_warn_ratio: float = _DEFAULT_ZIP_WARN_RATIO,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """同步调用 MinerU POST /file_parse 解析 PDF（支持路径流式读取与结果流式落盘）。"""
    url = f"{base_url.rstrip('/')}/file_parse"
    data = _build_parse_form_data(file_id, max_parse_pages, backend)
    actual_bytes, actual_path = _ensure_pdf_source(file_content, pdf_path)

    page_limit = f"前 {max_parse_pages} 页" if max_parse_pages else "全部页"
    logger.info("调用 MinerU 同步解析: file_name={}, page_limit={}", file_name, page_limit)

    async with httpx.AsyncClient(timeout=build_httpx_timeout(timeout)) as client:
        stream_fn = getattr(client, "stream", None)
        if callable(stream_fn):
            fh = open(actual_path, "rb") if actual_path is not None else None
            try:
                source = fh if fh is not None else actual_bytes
                files = {"files": (file_name, source, "application/pdf")}
                spool, content_type, downloaded_bytes, head = await _download_to_spool(
                    client,
                    "POST",
                    url,
                    spool_threshold=result_spool_threshold_bytes,
                    files=files,
                    data=data,
                )
            finally:
                if fh is not None:
                    fh.close()
            return await _parse_spool_in_thread(
                spool,
                content_type,
                zip_warn_ratio,
                head=head,
                downloaded_bytes=downloaded_bytes,
                return_parsed_middle=return_parsed_middle,
            )

        # 兼容无 stream() 方法的轻量测试客户端
        if actual_path is not None:
            fh = open(actual_path, "rb")
            try:
                files = {"files": (file_name, fh, "application/pdf")}
                resp = await client.post(url, files=files, data=data)
            finally:
                fh.close()
        else:
            files = {"files": (file_name, actual_bytes, "application/pdf")}
            resp = await client.post(url, files=files, data=data)
        resp.raise_for_status()
        return _parse_response_payload(
            resp,
            zip_warn_ratio=zip_warn_ratio,
            return_parsed_middle=return_parsed_middle,
        )


async def _submit_async_task(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    file_name: str,
    file_content: Optional[bytes] = None,
    pdf_path: Optional[Path] = None,
    file_id: Optional[str],
    max_parse_pages: Optional[int],
    backend: Optional[str],
    submit_timeout: int,
    deadline: Optional[float] = None,
) -> str:
    """向 MinerU POST /tasks 提交异步解析任务，返回 task_id。

    当传入 `pdf_path` 时，每次重试循环内都会重新 `open(pdf_path, "rb")`
    并在 `finally` 中关闭句柄，确保重试不会上传已读到 EOF 的 0 字节文件。
    """
    submit_url = f"{base_url.rstrip('/')}/tasks"
    data = _build_parse_form_data(file_id, max_parse_pages, backend)
    actual_bytes, actual_path = _ensure_pdf_source(file_content, pdf_path)
    max_attempts = len(_SUBMIT_RETRY_DELAYS) + 1
    timeout_msg = f"MinerU 异步解析超时（提交阶段）(file_name={file_name})"

    for attempt in range(1, max_attempts + 1):
        req_timeout = _resolve_deadline_timeout(submit_timeout, deadline, timeout_msg)
        fh = open(actual_path, "rb") if actual_path is not None else None
        try:
            source = fh if fh is not None else actual_bytes
            files = {"files": (file_name, source, "application/pdf")}
            resp = await client.post(
                submit_url,
                files=files,
                data=data,
                timeout=req_timeout,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if attempt >= max_attempts:
                raise RuntimeError(f"提交 MinerU 异步任务连接失败: {exc}") from exc
            delay = _SUBMIT_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "提交 MinerU 异步任务建连异常，{}s 后重试 ({}/{}): file_name={}, error={}",
                delay,
                attempt,
                max_attempts,
                file_name,
                exc,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue
        finally:
            if fh is not None:
                fh.close()

        if resp.status_code in (429, 503):
            if attempt >= max_attempts:
                resp.raise_for_status()
            delay = _SUBMIT_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "MinerU 异步任务提交返回 HTTP {}，{}s 后重试 ({}/{}): file_name={}",
                resp.status_code,
                delay,
                attempt,
                max_attempts,
                file_name,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue

        if resp.status_code in (401, 403):
            body_preview = getattr(resp, "text", "") or ""
            raise MineruAuthError(
                f"提交 MinerU 异步任务鉴权失败 (HTTP {resp.status_code}): {body_preview[:300]}"
            )

        if 400 <= resp.status_code < 500:
            body_preview = getattr(resp, "text", "") or ""
            raise MineruTaskTerminalError(
                f"提交 MinerU 异步任务被拒绝 (HTTP {resp.status_code}): {body_preview[:300]}",
                status_code=resp.status_code,
            )

        resp.raise_for_status()
        payload = resp.json()
        task_id = _extract_task_id(payload)
        if not task_id:
            raise RuntimeError(f"MinerU /tasks 未返回 task_id: {payload}")
        return task_id

    raise RuntimeError("提交 MinerU 异步任务失败：重试耗尽")


async def _fetch_async_result(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    task_id: str,
    result_timeout: int,
    deadline: Optional[float] = None,
    result_spool_threshold_bytes: int = _DEFAULT_SPOOL_THRESHOLD_BYTES,
    zip_warn_ratio: float = _DEFAULT_ZIP_WARN_RATIO,
    return_parsed_middle: bool = False,
) -> Dict[str, Any]:
    """幂等拉取 MinerU GET /tasks/{task_id}/result 解析结果（支持流式落盘防 OOM）。"""
    result_url = f"{base_url.rstrip('/')}/tasks/{quote(task_id, safe='')}/result"
    max_attempts = len(_RESULT_RETRY_DELAYS) + 1
    timeout_msg = f"MinerU 异步解析超时（拉取结果阶段）(task_id={task_id})"
    stream_fn = getattr(client, "stream", None)

    for attempt in range(1, max_attempts + 1):
        req_timeout = _resolve_deadline_timeout(result_timeout, deadline, timeout_msg)
        should_retry = False
        spool_payload: Optional[tuple[tempfile.SpooledTemporaryFile[bytes], str, int, bytes]] = None
        legacy_resp: Any = None
        try:
            if callable(stream_fn):
                async with stream_fn("GET", result_url, timeout=req_timeout) as resp:
                    status_code = resp.status_code
                    if status_code in (401, 403):
                        body_preview = await _read_error_preview(resp)
                        raise MineruAuthError(
                            f"拉取 MinerU 异步结果鉴权失败 (task_id={task_id}, HTTP {status_code}): {body_preview}"
                        )
                    if status_code == 404:
                        raise MineruTaskTerminalError(
                            f"MinerU 异步任务结果不存在或已过期 (task_id={task_id}, HTTP 404)",
                            status_code=404,
                        )
                    if status_code in _RETRYABLE_STATUS_CODES:
                        if attempt >= max_attempts:
                            resp.raise_for_status()
                        should_retry = True
                        retry_status = status_code
                    elif 400 <= status_code < 500:
                        body_preview = await _read_error_preview(resp)
                        raise MineruTaskTerminalError(
                            f"拉取 MinerU 异步结果失败 (task_id={task_id}, HTTP {status_code}): {body_preview}",
                            status_code=status_code,
                        )
                    else:
                        resp.raise_for_status()
                        spool_payload = await _drain_response_to_spool(
                            resp,
                            result_spool_threshold_bytes,
                        )
            else:
                resp = await client.get(result_url, timeout=req_timeout)
                status_code = resp.status_code
                if status_code in (401, 403):
                    body_preview = getattr(resp, "text", "") or ""
                    raise MineruAuthError(
                        f"拉取 MinerU 异步结果鉴权失败 (task_id={task_id}, HTTP {status_code}): {body_preview[:300]}"
                    )
                if status_code == 404:
                    raise MineruTaskTerminalError(
                        f"MinerU 异步任务结果不存在或已过期 (task_id={task_id}, HTTP 404)",
                        status_code=404,
                    )
                if status_code in _RETRYABLE_STATUS_CODES:
                    if attempt >= max_attempts:
                        resp.raise_for_status()
                    should_retry = True
                    retry_status = status_code
                elif 400 <= status_code < 500:
                    body_preview = getattr(resp, "text", "") or ""
                    raise MineruTaskTerminalError(
                        f"拉取 MinerU 异步结果失败 (task_id={task_id}, HTTP {status_code}): {body_preview[:300]}",
                        status_code=status_code,
                    )
                else:
                    resp.raise_for_status()
                    legacy_resp = resp
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.HTTPStatusError):
                raise
            if attempt >= max_attempts:
                raise RuntimeError(
                    f"拉取 MinerU 异步结果失败 (task_id={task_id}): {exc}"
                ) from exc
            delay = _RESULT_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "拉取 MinerU 异步结果网络异常，{}s 后重试 ({}/{}): task_id={}, error={}",
                delay,
                attempt,
                max_attempts,
                task_id,
                exc,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue

        if should_retry:
            delay = _RESULT_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "拉取 MinerU 异步结果返回 HTTP {}，{}s 后重试 ({}/{}): task_id={}",
                retry_status,
                delay,
                attempt,
                max_attempts,
                task_id,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue

        if spool_payload is not None:
            spool, content_type, downloaded_bytes, head = spool_payload
            return await _parse_spool_in_thread(
                spool,
                content_type,
                zip_warn_ratio,
                head=head,
                downloaded_bytes=downloaded_bytes,
                return_parsed_middle=return_parsed_middle,
            )

        return _parse_response_payload(
            legacy_resp,
            zip_warn_ratio=zip_warn_ratio,
            return_parsed_middle=return_parsed_middle,
        )

    raise RuntimeError(f"拉取 MinerU 异步结果失败：重试耗尽 (task_id={task_id})")


async def _probe_resume_task(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    resume_task_id: str,
    poll_timeout: float,
    deadline: Optional[float] = None,
) -> tuple[str, Optional[Dict[str, str]]]:
    """探测已有 task_id 的远端状态，返回 ('completed'|'active'|'unknown'|'miss', 可选结果)。"""
    status_url = f"{base_url.rstrip('/')}/tasks/{quote(resume_task_id, safe='')}"
    max_attempts = len(_PROBE_RETRY_DELAYS) + 1
    timeout_msg = f"MinerU 异步解析超时（续接探测阶段）(task_id={resume_task_id})"

    for attempt in range(1, max_attempts + 1):
        req_timeout = _resolve_deadline_timeout(poll_timeout, deadline, timeout_msg)
        try:
            resp = await client.get(status_url, timeout=req_timeout)
        except httpx.HTTPError as exc:
            if attempt >= max_attempts:
                raise
            delay = _PROBE_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "探测 MinerU 旧任务网络异常，{}s 后重试 ({}/{}): task_id={}, error={}",
                delay,
                attempt,
                max_attempts,
                resume_task_id,
                exc,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue

        if resp.status_code in (401, 403):
            body_preview = getattr(resp, "text", "") or ""
            raise MineruAuthError(
                f"探测 MinerU 旧任务鉴权失败 (task_id={resume_task_id}, HTTP {resp.status_code}): {body_preview[:300]}"
            )

        if resp.status_code in (404, 422):
            logger.info(
                "MinerU 旧任务已失效 (HTTP {})，将重新提交: task_id={}",
                resp.status_code,
                resume_task_id,
            )
            return "miss", None

        if resp.status_code >= 500 or resp.status_code in _RETRYABLE_STATUS_CODES:
            if attempt >= max_attempts:
                resp.raise_for_status()
            headers = getattr(resp, "headers", None)
            retry_after = headers.get("retry-after") if headers and hasattr(headers, "get") else None
            delay = compute_retry_delay(
                attempt - 1,
                retry_after,
                base=_PROBE_RETRY_DELAYS[min(attempt - 1, len(_PROBE_RETRY_DELAYS) - 1)],
                cap=10.0,
            )
            logger.warning(
                "探测 MinerU 旧任务返回 HTTP {}，{}s 后重试 ({}/{}): task_id={}",
                resp.status_code,
                delay,
                attempt,
                max_attempts,
                resume_task_id,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue

        if 400 <= resp.status_code < 500:
            logger.info(
                "MinerU 旧任务状态不可续接 (HTTP {})，将重新提交: task_id={}",
                resp.status_code,
                resume_task_id,
            )
            return "miss", None

        try:
            payload = _parse_json_safe(resp)
        except _TransientResponseError as exc:
            if attempt >= max_attempts:
                raise RuntimeError(
                    f"探测 MinerU 旧任务响应异常 (task_id={resume_task_id}): {exc}"
                ) from exc
            delay = _PROBE_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "探测 MinerU 旧任务响应异常，{}s 后重试 ({}/{}): task_id={}, error={}",
                delay,
                attempt,
                max_attempts,
                resume_task_id,
                exc,
            )
            await _sleep_with_deadline(delay, deadline, timeout_msg)
            continue

        status = _extract_task_status(payload)
        if status in _COMPLETED_STATES:
            logger.info("MinerU 旧任务已完成，直接拉取结果: task_id={}", resume_task_id)
            return "completed", None
        if status in _FAILED_STATES:
            logger.info(
                "MinerU 旧任务已失败 ({})，将重新提交: task_id={}",
                status,
                resume_task_id,
            )
            return "miss", None

        if status in _ACTIVE_STATES:
            logger.info(
                "MinerU 旧任务仍在处理中 ({})，继续轮询: task_id={}",
                status,
                resume_task_id,
            )
            return "active", None

        logger.warning(
            "MinerU 旧任务返回未知状态 ({!r})，保留 task_id 并转入有限退避轮询: task_id={}",
            status,
            resume_task_id,
        )
        return "unknown", None

    raise RuntimeError(f"探测 MinerU 旧任务失败：重试耗尽 (task_id={resume_task_id})")


async def _parse_pdf_async(
    *,
    file_name: str,
    file_content: Optional[bytes] = None,
    pdf_path: Optional[Path] = None,
    file_id: Optional[str],
    base_url: str,
    timeout: int,
    max_parse_pages: Optional[int],
    backend: Optional[str],
    submit_timeout: int,
    poll_interval: float,
    poll_timeout: int,
    result_timeout: int,
    poll_max_consecutive_errors: int,
    resume_task_id: Optional[str] = None,
    on_task_submitted: Optional[Callable[[str], Any]] = None,
    on_task_cleared: Optional[Callable[[], Any]] = None,
    on_progress: Optional[Callable[[str, str], Any]] = None,
    result_spool_threshold_bytes: int = _DEFAULT_SPOOL_THRESHOLD_BYTES,
    zip_warn_ratio: float = _DEFAULT_ZIP_WARN_RATIO,
    return_parsed_middle: bool = False,
    defer_remote_polling: bool = False,
) -> Dict[str, Any]:
    """异步调用 MinerU：提交 /tasks → 轮询 /tasks/{id} → 拉取 /tasks/{id}/result。"""
    deadline = time.monotonic() + timeout
    loop_deadline = asyncio.get_running_loop().time() + timeout
    page_limit = f"前 {max_parse_pages} 页" if max_parse_pages else "全部页"
    logger.info(
        "调用 MinerU 异步解析: file_name={}, page_limit={}, resume_task_id={}",
        file_name,
        page_limit,
        resume_task_id or "-",
    )

    task_id: Optional[str] = None
    try:
        async with httpx.AsyncClient(timeout=build_httpx_timeout(poll_timeout)) as client:
            async with asyncio.timeout_at(loop_deadline):
                unknown_state_count = 0

                if resume_task_id:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"MinerU 异步解析超时 (task_id={resume_task_id}, timeout={timeout}s)"
                        )
                    probe_outcome, _ = await _probe_resume_task(
                        client,
                        base_url=base_url,
                        resume_task_id=resume_task_id,
                        poll_timeout=min(float(poll_timeout), remaining),
                        deadline=deadline,
                    )
                    if probe_outcome == "completed":
                        try:
                            return await _fetch_async_result(
                                client,
                                base_url=base_url,
                                task_id=resume_task_id,
                                result_timeout=result_timeout,
                                deadline=deadline,
                                result_spool_threshold_bytes=result_spool_threshold_bytes,
                                zip_warn_ratio=zip_warn_ratio,
                                return_parsed_middle=return_parsed_middle,
                            )
                        except MineruTaskTerminalError as exc:
                            if not _is_not_found_terminal_error(exc):
                                raise
                            logger.warning(
                                "MinerU 旧任务探测为 completed 但拉取结果返回 404，清理旧 ID 并回落重提交 1 次: "
                                "task_id={}, error={}",
                                resume_task_id,
                                exc,
                            )
                            await _invoke_callback(on_task_cleared)
                            task_id = None
                    elif probe_outcome == "miss":
                        # 先清掉远端已失效/失败的旧死 ID，避免重提失败时 DB 仍残留死 ID
                        await _invoke_callback(on_task_cleared)
                    elif probe_outcome == "active":
                        task_id = resume_task_id
                    elif probe_outcome == "unknown":
                        # 未知状态不盲目重提覆盖旧 task_id，计入连续未知计数后有限退避轮询
                        task_id = resume_task_id
                        unknown_state_count = 1

                if not task_id:
                    task_id = await _submit_async_task(
                        client,
                        base_url=base_url,
                        file_name=file_name,
                        file_content=file_content,
                        pdf_path=pdf_path,
                        file_id=file_id,
                        max_parse_pages=max_parse_pages,
                        backend=backend,
                        submit_timeout=submit_timeout,
                        deadline=deadline,
                    )
                    logger.info("MinerU 异步任务已提交: file_name={}, task_id={}", file_name, task_id)
                    await _invoke_callback(on_task_submitted, task_id)
                elif defer_remote_polling:
                    # 续接任务仍处于 active/unknown，同样通知上层落库 remote_polling 并立即释放槽位
                    await _invoke_callback(on_task_submitted, task_id)

                if defer_remote_polling:
                    logger.info(
                        "MinerU 异步任务已转入后台统一轮询: file_name={}, task_id={}",
                        file_name,
                        task_id,
                    )
                    return {"deferred": True, "task_id": task_id}

                status_url = f"{base_url.rstrip('/')}/tasks/{quote(task_id, safe='')}"
                consecutive_errors = 0
                last_retry_after: Optional[str] = None
                last_status: Optional[str] = None
                last_log_at = time.monotonic()
                safe_poll_interval = max(0.0, float(poll_interval))

                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"MinerU 异步解析超时 (task_id={task_id}, timeout={timeout}s)"
                        )

                    if consecutive_errors > 0:
                        sleep_seconds = compute_retry_delay(
                            consecutive_errors - 1,
                            last_retry_after,
                            base=safe_poll_interval,
                            cap=30.0,
                        )
                    else:
                        sleep_seconds = safe_poll_interval
                    await asyncio.sleep(min(sleep_seconds, remaining))
                    last_retry_after = None

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"MinerU 异步解析超时 (task_id={task_id}, timeout={timeout}s)"
                        )

                    try:
                        resp = await client.get(
                            status_url,
                            timeout=build_httpx_timeout(min(float(poll_timeout), remaining)),
                        )
                    except httpx.HTTPError as exc:
                        consecutive_errors += 1
                        logger.warning(
                            "查询 MinerU 异步状态网络异常 ({}/{}): task_id={}, error={}",
                            consecutive_errors,
                            poll_max_consecutive_errors,
                            task_id,
                            exc,
                        )
                        if consecutive_errors >= poll_max_consecutive_errors:
                            raise RuntimeError(
                                f"查询 MinerU 任务状态连续异常达 {consecutive_errors} 次 "
                                f"(task_id={task_id}): {exc}"
                            ) from exc
                        continue

                    headers = getattr(resp, "headers", None)
                    retry_after = (
                        headers.get("retry-after")
                        if headers and hasattr(headers, "get")
                        else None
                    )

                    if resp.status_code in _RETRYABLE_STATUS_CODES:
                        consecutive_errors += 1
                        last_retry_after = retry_after
                        logger.warning(
                            "查询 MinerU 异步状态返回 HTTP {} ({}/{}): task_id={}",
                            resp.status_code,
                            consecutive_errors,
                            poll_max_consecutive_errors,
                            task_id,
                        )
                        if consecutive_errors >= poll_max_consecutive_errors:
                            raise RuntimeError(
                                f"查询 MinerU 任务状态连续返回 HTTP {resp.status_code} 达 "
                                f"{consecutive_errors} 次 (task_id={task_id})"
                            )
                        continue

                    if resp.status_code in (401, 403):
                        body_preview = getattr(resp, "text", "") or ""
                        raise MineruAuthError(
                            f"查询 MinerU 异步状态鉴权失败 (task_id={task_id}, HTTP {resp.status_code}): "
                            f"{body_preview[:300]}"
                        )

                    if resp.status_code == 404 or (400 <= resp.status_code < 500):
                        body_preview = getattr(resp, "text", "") or ""
                        raise MineruTaskTerminalError(
                            f"MinerU 异步任务不可用 (task_id={task_id}, HTTP {resp.status_code}): "
                            f"{body_preview[:300]}",
                            status_code=resp.status_code,
                        )

                    try:
                        payload = _parse_json_safe(resp)
                    except _TransientResponseError as exc:
                        consecutive_errors += 1
                        last_retry_after = retry_after
                        logger.warning(
                            "查询 MinerU 异步状态响应异常 ({}/{}): task_id={}, error={}",
                            consecutive_errors,
                            poll_max_consecutive_errors,
                            task_id,
                            exc,
                        )
                        if consecutive_errors >= poll_max_consecutive_errors:
                            raise RuntimeError(
                                f"查询 MinerU 任务状态连续异常达 {consecutive_errors} 次 "
                                f"(task_id={task_id}): {exc}"
                            ) from exc
                        continue

                    consecutive_errors = 0
                    status = _extract_task_status(payload)
                    if status in _COMPLETED_STATES:
                        logger.info("MinerU 异步解析完成: file_name={}, task_id={}", file_name, task_id)
                        break

                    if status in _FAILED_STATES:
                        err_msg = _extract_task_error(payload)
                        raise MineruTaskTerminalError(
                            f"MinerU 异步任务失败 (task_id={task_id}, status={status}): {err_msg}"
                        )

                    if status not in _ACTIVE_STATES:
                        unknown_state_count += 1
                        logger.warning(
                            "MinerU 返回未知任务状态 ({}/{}): task_id={}, status={!r}",
                            unknown_state_count,
                            _MAX_UNKNOWN_STATES,
                            task_id,
                            status,
                        )
                        if unknown_state_count >= _MAX_UNKNOWN_STATES:
                            raise MineruUnknownStateError(
                                f"MinerU 任务连续返回未知状态 {unknown_state_count} 次 "
                                f"(task_id={task_id}, status={status!r})"
                            )
                        continue

                    unknown_state_count = 0
                    now = time.monotonic()
                    active_status = status
                    if active_status != last_status or (now - last_log_at) >= _LOG_HEARTBEAT_SECONDS:
                        logger.info(
                            "MinerU 异步解析进行中: file_name={}, task_id={}, status={}",
                            file_name,
                            task_id,
                            active_status,
                        )
                        last_status = active_status
                        last_log_at = now
                        if on_progress is not None:
                            try:
                                await _invoke_callback(on_progress, task_id, active_status)
                            except Exception as cb_exc:
                                logger.warning(
                                    "MinerU 异步进度回调异常 (task_id={}): {}",
                                    task_id,
                                    cb_exc,
                                )

                return await _fetch_async_result(
                    client,
                    base_url=base_url,
                    task_id=task_id,
                    result_timeout=result_timeout,
                    deadline=deadline,
                    result_spool_threshold_bytes=result_spool_threshold_bytes,
                    zip_warn_ratio=zip_warn_ratio,
                    return_parsed_middle=return_parsed_middle,
                )
    except TimeoutError as exc:
        if str(exc):
            raise
        raise TimeoutError(
            f"MinerU 异步解析超时 (task_id={task_id or resume_task_id or '-'}, timeout={timeout}s)"
        ) from exc


async def poll_task_status_once(
    base_url: str,
    task_id: str,
    *,
    poll_timeout: float = 15.0,
    client: Any = None,
) -> tuple[str, Dict[str, Any]]:
    """轻量单次查询 MinerU 异步任务状态，供后台轮询器复用。

    返回 `(state, payload)`，state 取值：
    - `"completed"`：远端已完成，可抢单拉取结果；
    - `"active"`：仍在排队或处理中；
    - `"failed"`：远端明确失败或取消（可安全清 ID 并标失败）；
    - `"not_found"`：远端 404/4xx 任务不存在或不可用（可清 ID 并标失败）；
    - `"auth_error"`：401/403 鉴权失败（必须保留 ID）；
    - `"unknown"`：未知或空状态（累计满 3 次才标失败，且保留 ID）；
    - `"transient_error"`：网络异常、5xx/429/408 或非合法 JSON（下一轮重试）。
    """
    clean_url = (base_url or "").rstrip("/")
    clean_task_id = (task_id or "").strip()
    status_url = f"{clean_url}/tasks/{quote(clean_task_id, safe='')}"
    http_client = client if client is not None else get_model_client()
    timeout_cfg = build_httpx_timeout(float(poll_timeout))
    try:
        resp = await http_client.get(status_url, timeout=timeout_cfg)
    except httpx.HTTPError as exc:
        return "transient_error", {"error": str(exc)}

    status_code = getattr(resp, "status_code", 200)
    if status_code in (401, 403):
        body_preview = getattr(resp, "text", "") or ""
        return "auth_error", {
            "status_code": status_code,
            "error": f"HTTP {status_code}: {body_preview[:300]}",
        }
    if status_code in _RETRYABLE_STATUS_CODES or status_code >= 500:
        return "transient_error", {
            "status_code": status_code,
            "error": f"HTTP {status_code}",
        }
    if status_code == 404 or (400 <= status_code < 500):
        body_preview = getattr(resp, "text", "") or ""
        return "not_found", {
            "status_code": status_code,
            "error": f"MinerU 异步任务不可用 (HTTP {status_code}): {body_preview[:300]}",
        }

    try:
        payload = _parse_json_safe(resp)
    except _TransientResponseError as exc:
        return "transient_error", {"error": str(exc)}

    if not isinstance(payload, dict):
        return "unknown", {"status": "", "raw": str(payload)[:200]}

    raw_status = _extract_task_status(payload)
    if raw_status in _COMPLETED_STATES:
        return "completed", payload
    if raw_status in _FAILED_STATES:
        return "failed", {"status": raw_status, "error": _extract_task_error(payload)}
    if raw_status in _ACTIVE_STATES:
        return "active", {"status": raw_status}
    return "unknown", {"status": raw_status}


async def fetch_async_result_once(
    base_url: str,
    task_id: str,
    *,
    result_timeout: Optional[int] = None,
    result_spool_threshold_bytes: Optional[int] = None,
    zip_warn_ratio: Optional[float] = None,
    return_parsed_middle: bool = False,
    client: Any = None,
) -> Dict[str, Any]:
    """使用共享 HTTP 连接池流式拉取已完成的 MinerU 异步结果。"""
    cfg = get_config().mineru
    effective_timeout = (
        int(result_timeout)
        if result_timeout is not None
        else int(getattr(cfg, "result_timeout", 120))
    )
    effective_spool = (
        int(result_spool_threshold_bytes)
        if result_spool_threshold_bytes is not None
        else int(getattr(cfg, "result_spool_threshold_bytes", _DEFAULT_SPOOL_THRESHOLD_BYTES))
    )
    effective_zip_ratio = (
        float(zip_warn_ratio)
        if zip_warn_ratio is not None
        else float(getattr(cfg, "zip_warn_ratio", _DEFAULT_ZIP_WARN_RATIO))
    )
    http_client = client if client is not None else get_model_client()
    return await _fetch_async_result(
        http_client,
        base_url=base_url,
        task_id=task_id,
        result_timeout=effective_timeout,
        deadline=time.monotonic() + effective_timeout,
        result_spool_threshold_bytes=effective_spool,
        zip_warn_ratio=effective_zip_ratio,
        return_parsed_middle=return_parsed_middle,
    )


async def parse_pdf(
    file_name: str,
    file_content: Optional[bytes] = None,
    *,
    pdf_path: Optional[Path] = None,
    file_id: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: Optional[int] = None,
    max_parse_pages: Optional[int] = None,
    request_mode: Optional[str] = None,
    backend: Optional[str] = None,
    submit_timeout: Optional[int] = None,
    poll_interval: Optional[float] = None,
    poll_timeout: Optional[int] = None,
    result_timeout: Optional[int] = None,
    poll_max_consecutive_errors: Optional[int] = None,
    resume_task_id: Optional[str] = None,
    on_task_submitted: Optional[Callable[[str], Any]] = None,
    on_task_cleared: Optional[Callable[[], Any]] = None,
    on_progress: Optional[Callable[[str, str], Any]] = None,
    result_spool_threshold_bytes: Optional[int] = None,
    zip_warn_ratio: Optional[float] = None,
    return_parsed_middle: bool = False,
    defer_remote_polling: bool = False,
) -> Dict[str, Any]:
    """调用 MinerU 服务解析 PDF 文件，按配置在 sync / async 两种请求模式间分流。"""
    cfg = get_config().mineru
    effective_base_url = cfg.base_url if base_url is None else base_url
    effective_timeout = cfg.parse_timeout if timeout is None else timeout
    effective_backend = cfg.backend if backend is None else backend
    effective_spool_threshold = (
        result_spool_threshold_bytes
        if result_spool_threshold_bytes is not None
        else getattr(cfg, "result_spool_threshold_bytes", _DEFAULT_SPOOL_THRESHOLD_BYTES)
    )
    effective_zip_warn_ratio = (
        zip_warn_ratio
        if zip_warn_ratio is not None
        else getattr(cfg, "zip_warn_ratio", _DEFAULT_ZIP_WARN_RATIO)
    )
    if max_parse_pages is not None and max_parse_pages <= 0:
        max_parse_pages = None

    raw_mode = getattr(cfg, "request_mode", "sync") if request_mode is None else request_mode
    effective_mode = (raw_mode or "sync").strip().lower()
    if effective_mode == "async":
        return await _parse_pdf_async(
            file_name=file_name,
            file_content=file_content,
            pdf_path=Path(pdf_path) if pdf_path is not None else None,
            file_id=file_id,
            base_url=effective_base_url,
            timeout=effective_timeout,
            max_parse_pages=max_parse_pages,
            backend=effective_backend,
            submit_timeout=(
                submit_timeout
                if submit_timeout is not None
                else getattr(cfg, "submit_timeout", 60)
            ),
            poll_interval=(
                poll_interval
                if poll_interval is not None
                else getattr(cfg, "poll_interval", 2.0)
            ),
            poll_timeout=(
                poll_timeout
                if poll_timeout is not None
                else getattr(cfg, "poll_timeout", 15)
            ),
            result_timeout=(
                result_timeout
                if result_timeout is not None
                else getattr(cfg, "result_timeout", 120)
            ),
            poll_max_consecutive_errors=(
                poll_max_consecutive_errors
                if poll_max_consecutive_errors is not None
                else getattr(cfg, "poll_max_consecutive_errors", 8)
            ),
            resume_task_id=resume_task_id,
            on_task_submitted=on_task_submitted,
            on_task_cleared=on_task_cleared,
            on_progress=on_progress,
            result_spool_threshold_bytes=effective_spool_threshold,
            zip_warn_ratio=effective_zip_warn_ratio,
            return_parsed_middle=return_parsed_middle,
            defer_remote_polling=defer_remote_polling,
        )

    return await _parse_pdf_sync(
        file_name=file_name,
        file_content=file_content,
        pdf_path=Path(pdf_path) if pdf_path is not None else None,
        file_id=file_id,
        base_url=effective_base_url,
        timeout=effective_timeout,
        max_parse_pages=max_parse_pages,
        backend=effective_backend,
        result_spool_threshold_bytes=effective_spool_threshold,
        zip_warn_ratio=effective_zip_warn_ratio,
        return_parsed_middle=return_parsed_middle,
    )
