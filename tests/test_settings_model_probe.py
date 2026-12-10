from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from blue_print.settings_router import get_settings_auth, get_settings_service, router
from service import model_probe_service
from service.settings_auth_service import SettingsAuthService
from service.settings_service import SettingsService
from utils import config as config_module
from utils.config import AppConfig


PROBE_CONFIG = """\
embedding:
  base_url: http://embed.local/v1
  model: bge-large-zh
  api_key: saved-embed-key
  embedding_dim: 1024
  batch_size: 8
  timeout: 60
  retry_count: 3
extraction:
  base_url: http://llm.local/v1
  model: qwen3-extract
  api_key: saved-extract-key
table_name_validation:
  base_url: null
  model: null
  api_key: null
agent:
  base_url: http://gateway.local:3000/v1
  model: qwen3-max
  api_key: saved-agent-key
agent_helper:
  base_url: null
  model: null
  api_key: null
vl_model:
  base_url: http://vl.local/v1
  model: qwen-vl-max
  api_key: saved-vl-key
rerank:
  base_url: http://rerank.local/v1
  model: bge-reranker
  api_key: saved-rerank-key
settings:
  password: admin-password
  session_minutes: 30
  secure_cookie: false
"""


@pytest.fixture
async def probe_client(tmp_path: Path, monkeypatch):
    config_data = yaml.safe_load(PROBE_CONFIG)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    config = AppConfig.model_validate(config_data)
    monkeypatch.setattr(config_module, "_current_config", config)
    settings_service = SettingsService(config_path)
    auth_service = SettingsAuthService(
        password_provider=lambda: "admin-password",
        session_minutes_provider=lambda: config.settings.session_minutes,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login_res = await client.post(
            "/settings/login",
            json={"username": "admin", "password": "admin-password"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert login_res.status_code == 200
        yield client, settings_service


def _patch_httpx_mock(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(model_probe_service.httpx, "AsyncClient", fake_async_client)


@pytest.mark.asyncio
async def test_models_list_fetches_deduped_sorted_models_and_checks_origin(probe_client, monkeypatch):
    client, _ = probe_client
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "auth": request.headers.get("authorization")})
        return httpx.Response(
            200,
            json={"data": [{"id": "qwen3-max"}, {"id": "deepseek-chat"}, {"id": "qwen3-max"}]},
        )

    _patch_httpx_mock(monkeypatch, handler)

    # 同源 keep 密钥：放行并携带已保存密钥
    res = await client.post(
        "/settings/models/list",
        json={"group": "agent", "base_url": "http://gateway.local:3000/v1", "api_key": {"action": "keep"}},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["ok"] is True
    assert data["models"] == ["deepseek-chat", "qwen3-max"]
    assert data["total"] == 2
    assert captured[-1]["url"] == "http://gateway.local:3000/v1/models"
    assert captured[-1]["auth"] == "Bearer saved-agent-key"

    # 更换不同源主机但仍使用 keep：拒绝并返回 400（防泄密）
    bad = await client.post(
        "/settings/models/list",
        json={"group": "agent", "base_url": "http://evil.example/v1", "api_key": {"action": "keep"}},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert bad.status_code == 400
    assert "防止旧密钥泄露" in bad.json()["detail"]

    # 更换主机同时显式 replace 新密钥：允许
    ok_replace = await client.post(
        "/settings/models/list",
        json={
            "group": "agent",
            "base_url": "http://new-gateway.local:4000/v1",
            "api_key": {"action": "replace", "value": "brand-new-key"},
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert ok_replace.status_code == 200
    assert captured[-1]["auth"] == "Bearer brand-new-key"


@pytest.mark.asyncio
async def test_models_list_inherits_parent_draft_and_handles_rerank_404(probe_client, monkeypatch):
    client, _ = probe_client
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append({"url": str(request.url), "auth": request.headers.get("authorization")})
        if "rerank.local" in str(request.url):
            return httpx.Response(404, text="not found")
        return httpx.Response(200, json={"models": ["helper-mini", "helper-pro"]})

    _patch_httpx_mock(monkeypatch, handler)

    # agent_helper 留空时继承父组 agent 草稿地址与密钥
    res = await client.post(
        "/settings/models/list",
        json={
            "group": "agent_helper",
            "base_url": None,
            "api_key": {"action": "keep"},
            "fallback": {
                "base_url": "http://draft-agent.local/v1",
                "api_key": {"action": "replace", "value": "draft-parent-key"},
            },
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["ok"] is True
    assert data["models"] == ["helper-mini", "helper-pro"]
    assert data["inherited_from"] == "agent"
    assert captured[-1]["url"] == "http://draft-agent.local/v1/models"
    assert captured[-1]["auth"] == "Bearer draft-parent-key"

    # rerank 404 返回友好引导提示
    rerank_res = await client.post(
        "/settings/models/list",
        json={"group": "rerank", "base_url": "http://rerank.local/v1", "api_key": {"action": "keep"}},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert rerank_res.status_code == 200
    rdata = rerank_res.json()["data"]
    assert rdata["ok"] is False
    assert "手动输入" in rdata["message"]


@pytest.mark.asyncio
async def test_models_test_protocols_chat_vl_embedding_rerank(probe_client, monkeypatch):
    client, _ = probe_client
    payloads: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(request.content.decode("utf-8"))
        payloads.append((str(request.url), body))
        if request.url.path.endswith("/embeddings"):
            dim = 512 if body.get("model") == "small-embed" else 1024
            return httpx.Response(200, json={"data": [{"embedding": [0.1] * dim}]})
        if request.url.path.endswith("/rerank"):
            return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.99}]})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]},
        )

    _patch_httpx_mock(monkeypatch, handler)

    # 1. Chat 协议 + extra_params.reasoning_effort 透传
    chat_res = await client.post(
        "/settings/models/test",
        json={
            "group": "agent",
            "base_url": "http://gateway.local:3000/v1",
            "model": "qwen3-max",
            "api_key": {"action": "keep"},
            "extra_params": {"reasoning_effort": "low"},
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert chat_res.status_code == 200
    cdata = chat_res.json()["data"]
    assert cdata["ok"] is True
    assert cdata["model_echo"] == "qwen3-max"
    assert cdata["reply_preview"] == "OK"
    assert payloads[-1][1]["reasoning_effort"] == "low"

    # 2. VL 协议：必须附带 PNG data URL image_url
    vl_res = await client.post(
        "/settings/models/test",
        json={
            "group": "vl_model",
            "base_url": "http://vl.local/v1",
            "model": "qwen-vl-max",
            "api_key": {"action": "keep"},
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert vl_res.status_code == 200
    vdata = vl_res.json()["data"]
    assert vdata["ok"] is True
    assert "多模态图像测试通过" in vdata["message"]
    vl_content = payloads[-1][1]["messages"][0]["content"]
    assert any(
        isinstance(part, dict)
        and part.get("type") == "image_url"
        and str(part.get("image_url", {}).get("url", "")).startswith("data:image/png;base64,")
        for part in vl_content
    )

    # 3. Embedding 协议：维度一致无 warning；维度不一致给出 warning
    emb_ok = await client.post(
        "/settings/models/test",
        json={
            "group": "embedding",
            "base_url": "http://embed.local/v1",
            "model": "bge-large-zh",
            "api_key": {"action": "keep"},
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert emb_ok.status_code == 200
    assert emb_ok.json()["data"]["warning"] is None
    assert emb_ok.json()["data"]["embedding_dim"] == 1024
    assert emb_ok.json()["data"]["configured_dim"] == 1024

    emb_warn = await client.post(
        "/settings/models/test",
        json={
            "group": "embedding",
            "base_url": "http://embed.local/v1",
            "model": "small-embed",
            "api_key": {"action": "keep"},
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert emb_warn.status_code == 200
    edata = emb_warn.json()["data"]
    assert edata["ok"] is True
    assert edata["embedding_dim"] == 512
    assert edata["warning"] and "512" in edata["warning"] and "1024" in edata["warning"]

    # 4. Rerank 协议
    rr_res = await client.post(
        "/settings/models/test",
        json={
            "group": "rerank",
            "base_url": "http://rerank.local/v1",
            "model": "bge-reranker",
            "api_key": {"action": "keep"},
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert rr_res.status_code == 200
    rrdata = rr_res.json()["data"]
    assert rrdata["ok"] is True
    assert "1 条重排结果" in rrdata["message"]


@pytest.mark.asyncio
async def test_settings_config_supports_agent_helper_group_and_secret(probe_client):
    client, _ = probe_client

    get_res = await client.get("/settings/config")
    assert get_res.status_code == 200
    payload = get_res.json()["data"]
    assert "agent_helper" in payload["config"]
    assert payload["config"]["agent_helper"]["api_key"] == {"configured": False}

    patch_res = await client.patch(
        "/settings/config",
        json={
            "base_version": payload["version"],
            "changes": {
                "agent_helper": {
                    "model": "qwen3-flash",
                    "extra_params": {"reasoning_effort": "none"},
                }
            },
            "secrets": {
                "agent_helper.api_key": {"action": "replace", "value": "helper-secret-123"},
            },
        },
        headers={"X-Requested-With": "XMLHttpRequest"},
    )
    assert patch_res.status_code == 200
    updated = patch_res.json()["data"]["config"]["agent_helper"]
    assert updated["model"] == "qwen3-flash"
    assert updated["extra_params"] == {"reasoning_effort": "none"}
    assert updated["api_key"] == {"configured": True}
