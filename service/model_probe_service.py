"""设置页模型列表获取与多协议连通性测试服务。"""

from __future__ import annotations

import base64
import io
import time
from functools import lru_cache
from typing import Any, Literal, Mapping
from urllib.parse import urlparse

import httpx
from PIL import Image

from utils.config import (
    _validate_extra_params,
    get_config,
    same_endpoint_origin,
)

MODEL_PROBE_GROUPS = (
    "embedding",
    "extraction",
    "table_name_validation",
    "analysis",
    "agent",
    "agent_helper",
    "rerank",
    "vl_model",
)

_INHERIT_PARENT: dict[str, str] = {
    "table_name_validation": "extraction",
    "agent_helper": "agent",
}

_CHAT_GROUPS = frozenset({
    "extraction",
    "table_name_validation",
    "analysis",
    "agent",
    "agent_helper",
})

_MODEL_LIST_TIMEOUT = 15.0
_DEFAULT_TEST_TIMEOUT = 25.0


class ModelProbeError(ValueError):
    """模型探测请求参数不合法或违反密钥安全校验。"""


@lru_cache(maxsize=1)
def _tiny_test_png_data_url() -> str:
    """生成 16x16 纯白 PNG Data URL，供 VL 视觉模型连通性与多模态能力探活使用。"""
    image = Image.new("RGB", (16, 16), (255, 255, 255))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _validate_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        raise ModelProbeError("请先填写服务地址（base_url）")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ModelProbeError("服务地址必须是有效的 http:// 或 https:// URL")
    return cleaned.rstrip("/")


def _saved_group_values(group: str) -> tuple[str, str, str]:
    cfg = get_config()
    section = getattr(cfg, group)
    base_url = (getattr(section, "base_url", None) or "").strip()
    model = (getattr(section, "model", None) or "").strip()
    api_key = (getattr(section, "api_key", None) or "").strip()
    return base_url, model, api_key


def _resolve_secret(
    *,
    action: Literal["keep", "replace", "clear"],
    value: str | None,
    effective_base_url: str,
    saved_base_url: str,
    saved_api_key: str,
    fallback_base_url: str = "",
    fallback_api_key: str = "",
) -> str:
    if action == "clear":
        return ""
    if action == "replace":
        cleaned = (value or "").strip()
        if not cleaned:
            raise ModelProbeError("已选择更新密钥，请输入新的 API Key")
        return cleaned
    # action == "keep"：优先使用本组已保存密钥，若本组未配置则尝试同源父组密钥。
    if saved_api_key:
        if saved_base_url and not same_endpoint_origin(effective_base_url, saved_base_url):
            raise ModelProbeError(
                "服务地址已变更为新主机，为防止旧密钥泄露，请先点击密钥旁的「更新」输入新密钥或点击「清除」"
            )
        return saved_api_key
    if fallback_api_key and (
        not fallback_base_url or same_endpoint_origin(effective_base_url, fallback_base_url)
    ):
        return fallback_api_key
    return ""


def resolve_probe_target(
    *,
    group: str,
    base_url: str | None = None,
    model: str | None = None,
    api_key_action: Literal["keep", "replace", "clear"] = "keep",
    api_key_value: str | None = None,
    extra_params: Mapping[str, Any] | None = None,
    fallback_base_url: str | None = None,
    fallback_model: str | None = None,
    fallback_api_key_action: Literal["keep", "replace", "clear"] | None = None,
    fallback_api_key_value: str | None = None,
    require_model: bool = False,
) -> dict[str, Any]:
    """解析待探测/测试的完整连接信息，兼容未保存草稿、父组继承及防密钥外泄校验。"""
    if group not in MODEL_PROBE_GROUPS:
        raise ModelProbeError(f"不支持的模型配置分组: {group}")

    saved_base, saved_model, saved_key = _saved_group_values(group)
    parent_group = _INHERIT_PARENT.get(group)
    parent_saved_base = parent_saved_model = parent_saved_key = ""
    if parent_group:
        parent_saved_base, parent_saved_model, parent_saved_key = _saved_group_values(parent_group)

    draft_base = (base_url or "").strip()
    draft_model = (model or "").strip()
    parent_draft_base = (fallback_base_url or "").strip() if parent_group else ""
    parent_draft_model = (fallback_model or "").strip() if parent_group else ""

    inherited_fields: list[str] = []
    if draft_base:
        effective_base = draft_base
    elif parent_group and (parent_draft_base or parent_saved_base):
        effective_base = parent_draft_base or parent_saved_base
        inherited_fields.append("base_url")
    else:
        effective_base = ""
    effective_base = _validate_http_url(effective_base)

    if draft_model:
        effective_model = draft_model
    elif parent_group and (parent_draft_model or parent_saved_model):
        effective_model = parent_draft_model or parent_saved_model
        inherited_fields.append("model")
    else:
        effective_model = ""
    if require_model and not effective_model:
        raise ModelProbeError("请先填写或选择模型名称")

    # 解析父组有效密钥（仅用于可继承分组留空密钥时同源回退）。
    parent_effective_key = ""
    parent_origin_base = parent_draft_base or parent_saved_base
    if parent_group:
        p_action = fallback_api_key_action or "keep"
        if p_action == "replace":
            parent_effective_key = (fallback_api_key_value or "").strip()
        elif p_action == "keep" and parent_saved_key:
            if not parent_saved_base or same_endpoint_origin(effective_base, parent_saved_base):
                parent_effective_key = parent_saved_key

    effective_key = _resolve_secret(
        action=api_key_action,
        value=api_key_value,
        effective_base_url=effective_base,
        saved_base_url=saved_base,
        saved_api_key=saved_key,
        fallback_base_url=parent_origin_base,
        fallback_api_key=parent_effective_key,
    )
    if (
        api_key_action == "keep"
        and not saved_key
        and parent_group
        and effective_key
        and effective_key == parent_effective_key
    ):
        inherited_fields.append("api_key")

    validated_extra: dict[str, Any] = {}
    if extra_params is not None:
        if not isinstance(extra_params, Mapping):
            raise ModelProbeError("extra_params 必须是 JSON 对象")
        validated_extra = dict(_validate_extra_params(extra_params))

    return {
        "group": group,
        "base_url": effective_base,
        "model": effective_model,
        "api_key": effective_key,
        "extra_params": validated_extra,
        "inherited_from": parent_group if inherited_fields else None,
        "inherited_fields": inherited_fields,
    }


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except Exception:
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("detail") or err.get("code")
            if msg:
                return str(msg)[:300]
        elif isinstance(err, str) and err.strip():
            return err.strip()[:300]
        for key in ("detail", "message", "msg"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:300]
    text = (response.text or "").strip()
    return text[:300] if text else f"HTTP {response.status_code}"


def _extract_model_ids(payload: Any) -> list[str]:
    candidates: list[Any] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            candidates = payload["data"]
        elif isinstance(payload.get("models"), list):
            candidates = payload["models"]
    elif isinstance(payload, list):
        candidates = payload

    seen: set[str] = set()
    result: list[str] = []
    for item in candidates:
        model_id = ""
        if isinstance(item, str):
            model_id = item.strip()
        elif isinstance(item, dict):
            raw = item.get("id") or item.get("name") or item.get("model")
            if isinstance(raw, str):
                model_id = raw.strip()
        if model_id and model_id not in seen:
            seen.add(model_id)
            result.append(model_id)
    result.sort(key=lambda s: s.lower())
    return result


async def fetch_model_list(target: Mapping[str, Any]) -> dict[str, Any]:
    """从 `{base_url}/models` 拉取可用模型 ID 列表。"""
    base_url = str(target["base_url"])
    api_key = str(target.get("api_key") or "")
    group = str(target["group"])
    url = f"{base_url}/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    started = time.monotonic()
    timeout = httpx.Timeout(_MODEL_LIST_TIMEOUT, connect=min(_MODEL_LIST_TIMEOUT, 10.0))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, headers=headers)
    except httpx.TimeoutException:
        return {
            "ok": False,
            "models": [],
            "total": 0,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "message": f"获取模型列表超时（>{int(_MODEL_LIST_TIMEOUT)}s），请检查服务地址是否可达",
            "inherited_from": target.get("inherited_from"),
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "models": [],
            "total": 0,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "message": f"连接模型服务失败：{str(exc)[:240]}",
            "inherited_from": target.get("inherited_from"),
        }

    latency_ms = round((time.monotonic() - started) * 1000)
    if response.status_code >= 400:
        detail = _extract_error_detail(response)
        if group == "rerank" and response.status_code in {404, 405}:
            msg = "该 Rerank 服务未提供 /models 列表接口，请直接手动输入模型名称"
        else:
            msg = f"HTTP {response.status_code}：{detail}"
        return {
            "ok": False,
            "models": [],
            "total": 0,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "message": msg,
            "inherited_from": target.get("inherited_from"),
        }

    try:
        data = response.json()
    except Exception:
        return {
            "ok": False,
            "models": [],
            "total": 0,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "message": "服务返回的不是合法 JSON，无法解析模型列表",
            "inherited_from": target.get("inherited_from"),
        }

    models = _extract_model_ids(data)
    return {
        "ok": True,
        "models": models,
        "total": len(models),
        "status_code": response.status_code,
        "latency_ms": latency_ms,
        "message": f"已获取 {len(models)} 个可用模型" if models else "接口连通成功，但未返回可用模型项",
        "inherited_from": target.get("inherited_from"),
    }


def _has_thinking_enabled(extra: Mapping[str, Any]) -> bool:
    effort = extra.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip().lower() not in {"", "none", "off", "false"}:
        return True
    if extra.get("enable_thinking") is True:
        return True
    thinking = extra.get("thinking")
    if isinstance(thinking, Mapping) and str(thinking.get("type") or "").lower() == "enabled":
        return True
    chat_kwargs = extra.get("chat_template_kwargs")
    if isinstance(chat_kwargs, Mapping) and chat_kwargs.get("enable_thinking") is True:
        return True
    return False


async def test_model_connection(target: Mapping[str, Any]) -> dict[str, Any]:
    """按分组真实协议发送最小探活请求，验证连通性、模型可用性与附加参数兼容性。"""
    group = str(target["group"])
    base_url = str(target["base_url"])
    model = str(target["model"])
    api_key = str(target.get("api_key") or "")
    extra_params = dict(target.get("extra_params") or {})

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    if group == "embedding":
        url = f"{base_url}/embeddings"
        payload: dict[str, Any] = {"model": model, "input": "hello"}
    elif group == "rerank":
        url = f"{base_url}/rerank"
        payload = {
            "model": model,
            "query": "合同付款期限",
            "documents": ["本合同付款期限为验收后30日。", "其他无关条目。"],
            "top_n": 1,
        }
    elif group == "vl_model":
        url = f"{base_url}/chat/completions"
        test_max_tokens = 256 if _has_thinking_enabled(extra_params) else 64
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "请仅回复OK"},
                        {"type": "image_url", "image_url": {"url": _tiny_test_png_data_url()}},
                    ],
                }
            ],
            "temperature": 0,
            "max_tokens": test_max_tokens,
            "stream": False,
        }
        payload.update(extra_params)
        payload["model"] = model
        payload["stream"] = False
    else:
        url = f"{base_url}/chat/completions"
        test_max_tokens = 256 if _has_thinking_enabled(extra_params) else 64
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "请仅回复OK"}],
            "temperature": 0,
            "max_tokens": test_max_tokens,
            "stream": False,
        }
        payload.update(extra_params)
        payload["model"] = model
        payload["stream"] = False

    started = time.monotonic()
    timeout = httpx.Timeout(_DEFAULT_TEST_TIMEOUT, connect=min(_DEFAULT_TEST_TIMEOUT, 10.0))
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.TimeoutException:
        return {
            "ok": False,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "message": f"模型连接测试超时（>{int(_DEFAULT_TEST_TIMEOUT)}s）",
            "inherited_from": target.get("inherited_from"),
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "message": f"网络请求失败：{str(exc)[:240]}",
            "inherited_from": target.get("inherited_from"),
        }

    latency_ms = round((time.monotonic() - started) * 1000)
    if response.status_code >= 400:
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "message": f"HTTP {response.status_code}：{_extract_error_detail(response)}",
            "inherited_from": target.get("inherited_from"),
        }

    try:
        data = response.json()
    except Exception:
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "message": "模型响应不是合法 JSON",
            "inherited_from": target.get("inherited_from"),
        }

    if group == "embedding":
        items = data.get("data") if isinstance(data, dict) else None
        vector = items[0].get("embedding") if isinstance(items, list) and items and isinstance(items[0], dict) else None
        if not isinstance(vector, list) or not vector:
            return {
                "ok": False,
                "status_code": response.status_code,
                "latency_ms": latency_ms,
                "message": "Embedding 响应缺少有效的 data[0].embedding 向量",
                "inherited_from": target.get("inherited_from"),
            }
        actual_dim = len(vector)
        configured_dim = get_config().embedding.embedding_dim
        warning = (
            f"返回向量维度为 {actual_dim}，与当前只读配置 embedding_dim={configured_dim} 不一致，入库 Milvus 将报错"
            if actual_dim != configured_dim
            else None
        )
        return {
            "ok": True,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "embedding_dim": actual_dim,
            "configured_dim": configured_dim,
            "warning": warning,
            "message": f"连通成功，返回 {actual_dim} 维向量（{latency_ms} ms）",
            "inherited_from": target.get("inherited_from"),
        }

    if group == "rerank":
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            return {
                "ok": False,
                "status_code": response.status_code,
                "latency_ms": latency_ms,
                "message": "Rerank 响应缺少有效 results 列表",
                "inherited_from": target.get("inherited_from"),
            }
        return {
            "ok": True,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "message": f"Rerank 连通成功，返回 {len(results)} 条重排结果（{latency_ms} ms）",
            "inherited_from": target.get("inherited_from"),
        }

    # Chat / VL 响应校验
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return {
            "ok": False,
            "status_code": response.status_code,
            "latency_ms": latency_ms,
            "message": "模型响应缺少 choices[0]",
            "inherited_from": target.get("inherited_from"),
        }
    msg_obj = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
    content = msg_obj.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict)
        )
    reply_text = str(content or "").strip()
    has_reasoning = any(
        isinstance(msg_obj.get(key), str) and bool(msg_obj.get(key).strip())
        for key in ("reasoning_content", "reasoning", "thinking", "analysis")
    )
    model_echo = str(data.get("model") or model)
    label = "多模态图像测试" if group == "vl_model" else "模型测试"
    preview = reply_text[:80] if reply_text else ("（仅返回思考链，未输出正文）" if has_reasoning else "（空回复）")
    warning = (
        "思考链消耗了本次测试输出，建议在轻量任务关闭思考或调大 max_tokens"
        if not reply_text and has_reasoning
        else None
    )
    return {
        "ok": True,
        "status_code": response.status_code,
        "latency_ms": latency_ms,
        "model_echo": model_echo,
        "reply_preview": preview,
        "has_reasoning": has_reasoning,
        "warning": warning,
        "message": f"{label}通过（{latency_ms} ms）：{preview}",
        "inherited_from": target.get("inherited_from"),
    }
