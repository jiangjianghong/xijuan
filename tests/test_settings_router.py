from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import anyio
import pytest
import yaml
from argon2 import PasswordHasher
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from blue_print.settings_router import (
    auth_router,
    get_settings_auth,
    get_settings_service,
    router,
)
from service.settings_auth_service import (
    AUTH_VERIFY_CONCURRENCY,
    LoginRateLimitedError,
    SettingsAuthService,
)
from service.settings_service import SettingsService
from utils import config as config_module
from utils.config import AppConfig


ROUTER_CONFIG = """\
mineru:
  base_url: http://mineru.test
  backend: vllm-async-engine
  queue_width: 1
  parse_timeout: 1200
  max_file_size: 104857600
embedding:
  base_url: http://embedding.test/v1
  model_name: embedding-old
  api_key: router-secret-key
  embedding_dim: 1024
  batch_size: 8
  timeout: 60
  retry_count: 3
mysql:
  password: hidden-mysql-password
settings:
  password: admin-password
  session_minutes: 30
  secure_cookie: false
"""


@pytest.fixture
def session_minutes():
    return 30


@pytest.fixture
def router_dependencies(tmp_path: Path, monkeypatch, session_minutes):
    config_data = yaml.safe_load(ROUTER_CONFIG)
    if session_minutes is None:
        config_data["settings"].pop("session_minutes")
    else:
        config_data["settings"]["session_minutes"] = session_minutes
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    config = AppConfig.model_validate(config_data)
    monkeypatch.setattr(config_module, "_current_config", config)
    settings_service = SettingsService(config_path)
    auth_service = SettingsAuthService(
        password_provider=lambda: "admin-password",
        session_minutes_provider=lambda: config.settings.session_minutes,
    )
    return settings_service, auth_service


@pytest.fixture
async def settings_client(router_dependencies):
    settings_service, auth_service = router_dependencies
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def login(client: AsyncClient, password: str = "admin-password"):
    return await client.post("/settings/login", json={"username": "admin", "password": password})


@pytest.mark.parametrize("session_minutes", [None, 30, 45, 300])
async def test_login_sets_protected_session_cookie(settings_client: AsyncClient, session_minutes):
    response = await login(settings_client)

    assert response.status_code == 200
    cookie = response.headers["set-cookie"].lower()
    assert "xijuan_session=" in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/;" in cookie
    expected_minutes = 300 if session_minutes is None else session_minutes
    assert f"max-age={expected_minutes * 60}" in cookie


async def test_config_requires_valid_session(settings_client: AsyncClient):
    response = await settings_client.get("/settings/config")

    assert response.status_code == 401


async def test_session_endpoint_reports_login_state(settings_client: AsyncClient):
    before = await settings_client.get("/settings/session")
    await login(settings_client)
    after = await settings_client.get("/settings/session")

    assert before.status_code == 200
    assert before.json()["data"] == {"authenticated": False}
    assert after.json()["data"] == {"authenticated": True}


async def test_config_response_never_contains_secrets(settings_client: AsyncClient):
    await login(settings_client)
    response = await settings_client.get("/settings/config")

    assert response.status_code == 200
    body = response.text
    assert "router-secret-key" not in body
    assert "hidden-mysql-password" not in body
    assert "admin-password" not in body
    assert response.json()["data"]["config"]["embedding"]["api_key"] == {
        "configured": True
    }
    assert "o200k_base" in {
        item["value"]
        for item in response.json()["data"]["options"]["tokenizer"]["encoding"]
    }


async def test_patch_updates_config_and_rejects_stale_version(
    settings_client: AsyncClient, router_dependencies
):
    config_path = router_dependencies[0].config_path
    await login(settings_client)
    current = (await settings_client.get("/settings/config")).json()["data"]
    payload = {
        "base_version": current["version"],
        "changes": {"mineru": {"queue_width": 2}},
        "secrets": {},
    }

    updated = await settings_client.patch("/settings/config", json=payload)
    stale = await settings_client.patch("/settings/config", json=payload)

    assert updated.status_code == 200
    assert updated.json()["data"]["config"]["mineru"]["queue_width"] == 2
    assert stale.status_code == 409
    assert "queue_width: 2" in config_path.read_text(encoding="utf-8")


async def test_patch_rejects_forbidden_and_readonly_fields(settings_client: AsyncClient):
    await login(settings_client)
    version = (await settings_client.get("/settings/config")).json()["data"]["version"]

    forbidden = await settings_client.patch(
        "/settings/config",
        json={
            "base_version": version,
            "changes": {"mysql": {"host": "attacker"}},
            "secrets": {},
        },
    )
    readonly = await settings_client.patch(
        "/settings/config",
        json={
            "base_version": version,
            "changes": {"embedding": {"embedding_dim": 4096}},
            "secrets": {},
        },
    )

    assert forbidden.status_code == 422
    assert readonly.status_code == 422


async def test_fifth_failed_login_is_rate_limited(settings_client: AsyncClient):
    responses = [await login(settings_client, "wrong") for _ in range(5)]

    assert [response.status_code for response in responses[:4]] == [401] * 4
    assert responses[4].status_code == 429
    assert int(responses[4].headers["retry-after"]) >= 1


async def test_logout_revokes_session_and_clears_cookie(settings_client: AsyncClient):
    await login(settings_client)

    logout = await settings_client.post("/settings/logout")
    config = await settings_client.get("/settings/config")

    assert logout.status_code == 200
    assert "xijuan_session=" in logout.headers["set-cookie"].lower()
    assert config.status_code == 401


async def test_invalid_config_response_does_not_echo_bad_input(
    settings_client: AsyncClient, router_dependencies
):
    marker = "private-invalid-input"
    path = router_dependencies[0].config_path
    path.write_text(
        path.read_text(encoding="utf-8").replace("queue_width: 1", f"queue_width: {marker}"),
        encoding="utf-8",
    )
    await login(settings_client)

    response = await settings_client.get("/settings/config")

    assert response.status_code == 500
    assert marker not in response.text
    assert "mineru.queue_width" in response.text


async def test_login_queue_overflow_returns_429_with_retry_after(router_dependencies):
    settings_service, auth_service = router_dependencies

    async def _overloaded(*args, **kwargs):
        raise LoginRateLimitedError("登录请求过于繁忙，请稍后重试", retry_after=1)

    auth_service.authenticate_async = _overloaded
    app = FastAPI()
    app.include_router(auth_router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/auth/login", json={"username": "admin", "password": "wrong"})

    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"


async def test_concurrent_logins_do_not_block_health_or_anyio_pool(router_dependencies):
    """20 路并发错误登录隔离在 argon2 池，/health 与 AnyIO to_thread 探针不被阻塞。"""
    settings_service, _ = router_dependencies
    encoded = PasswordHasher().hash("admin-password")
    auth_service = SettingsAuthService(
        username_provider=lambda: "admin",
        password_provider=lambda: "",
        password_hash_provider=lambda: encoded,
        session_minutes_provider=lambda: 30,
    )
    active = 0
    max_active = 0
    lock = threading.Lock()
    entered = threading.Event()
    orig_verify = auth_service._hasher.verify

    class _ObservedHasher:
        def verify(self, hash_value: str, password: str) -> bool:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                entered.set()
            try:
                time.sleep(0.08)
                return orig_verify(hash_value, password)
            finally:
                with lock:
                    active -= 1

    auth_service._hasher = _ObservedHasher()

    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    async def _post_from_ip(index: int):
        async with AsyncClient(
            transport=ASGITransport(app=app, client=(f"10.8.0.{index + 1}", 50000)),
            base_url="http://test",
        ) as ip_client:
            return await ip_client.post(
                "/auth/login",
                json={"username": "admin", "password": "wrong-password"},
            )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 预热一次连接/路由分发，避免首请求冷启动抖动影响延迟观测。
        assert (await client.get("/health")).status_code == 200

        login_tasks = [asyncio.create_task(_post_from_ip(i)) for i in range(20)]
        while not entered.is_set():
            await asyncio.sleep(0.002)

        t0 = time.perf_counter()
        health_resp = await client.get("/health")
        health_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        probe_thread = await anyio.to_thread.run_sync(lambda: threading.current_thread().name)
        to_thread_ms = (time.perf_counter() - t1) * 1000.0

        responses = await asyncio.gather(*login_tasks)

    assert health_resp.status_code == 200
    assert health_ms < 10.0
    assert not probe_thread.startswith("argon2")
    assert to_thread_ms < 20.0
    assert max_active <= AUTH_VERIFY_CONCURRENCY
    assert len(responses) == 20
    assert all(resp.status_code == 401 for resp in responses)
