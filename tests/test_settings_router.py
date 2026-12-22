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


async def test_patch_config_slow_disk_does_not_block_event_loop_or_health(
    router_dependencies, monkeypatch
):
    """慢盘 300ms 时，事件循环 asyncio.sleep(0.01) 探针与 /health 延迟均 <20ms。"""
    settings_service, auth_service = router_dependencies
    orig_write = settings_service._write_atomic
    write_threads: list[str] = []
    entered = threading.Event()

    def slow_write(document):
        write_threads.append(threading.current_thread().name)
        entered.set()
        time.sleep(0.3)
        return orig_write(document)

    monkeypatch.setattr(settings_service, "_write_atomic", slow_write)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    main_thread = threading.current_thread().name
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/health")).status_code == 200
        await login(client)
        current = (await client.get("/settings/config")).json()["data"]

        patch_task = asyncio.create_task(
            client.patch(
                "/settings/config",
                json={
                    "base_version": current["version"],
                    "changes": {"mineru": {"queue_width": 3}},
                    "secrets": {},
                },
            )
        )
        while not entered.is_set():
            await asyncio.sleep(0.002)

        t0 = time.perf_counter()
        await asyncio.sleep(0.01)
        sleep_lag_ms = (time.perf_counter() - t0 - 0.01) * 1000.0

        t1 = time.perf_counter()
        health_resp = await client.get("/health")
        health_ms = (time.perf_counter() - t1) * 1000.0

        patch_resp = await patch_task

    assert patch_resp.status_code == 200
    assert patch_resp.json()["data"]["config"]["mineru"]["queue_width"] == 3
    assert write_threads and write_threads[0] != main_thread
    assert health_resp.status_code == 200
    assert sleep_lag_ms < 20.0, f"事件循环探针延迟过高: {sleep_lag_ms:.2f}ms"
    assert health_ms < 20.0, f"/health 延迟过高: {health_ms:.2f}ms"


async def test_concurrent_access_control_write_and_get_config_no_freeze(
    router_dependencies, monkeypatch
):
    """线程池持锁写 API Key 时，主循环 GET /settings/config 与 /health 不冻结且版本一致。"""
    from service.access_control_service import AccessControlService

    settings_service, auth_service = router_dependencies
    access_service = AccessControlService(settings_service.config_path)
    orig_write = access_service._write_atomic
    holding_lock = threading.Event()

    def slow_key_write(document):
        holding_lock.set()
        time.sleep(0.15)
        return orig_write(document)

    monkeypatch.setattr(access_service, "_write_atomic", slow_key_write)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    before_version = access_service.read()["version"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await login(client)
        assert (await client.get("/health")).status_code == 200

        write_task = asyncio.create_task(
            asyncio.to_thread(
                access_service.mutate,
                version=before_version,
                kind="api_keys",
                operation="create",
                values={"name": "并发测试Key"},
            )
        )
        while not holding_lock.is_set():
            await asyncio.sleep(0.002)

        read_task = asyncio.create_task(client.get("/settings/config"))
        t0 = time.perf_counter()
        health_resp = await client.get("/health")
        health_ms = (time.perf_counter() - t0) * 1000.0

        created, read_resp = await asyncio.gather(write_task, read_task)

    assert health_resp.status_code == 200
    assert health_ms < 20.0
    assert read_resp.status_code == 200
    assert read_resp.json()["data"]["version"] in {before_version, created["version"]}
    after_resp = await asyncio.to_thread(settings_service.read_public_config)
    assert after_resp["version"] == created["version"]


async def test_patch_config_updates_global_and_task_limiters_on_main_loop(
    router_dependencies,
):
    """更新 concurrency.global_llm 与 task_extraction 后，限流器容量在主循环立即生效。"""
    from service.settings_service import (
        register_config_swapped_hook,
        unregister_config_swapped_hook,
    )
    from utils.concurrency import (
        clear_limiters,
        get_limiter,
        register_task_limiter,
        runtime_snapshot,
        unregister_task_limiter,
    )

    settings_service, auth_service = router_dependencies
    clear_limiters()
    hook_threads: list[tuple[str, int, int]] = []
    main_thread = threading.current_thread().name

    def hook(cfg):
        hook_threads.append(
            (
                threading.current_thread().name,
                cfg.concurrency.global_llm,
                cfg.concurrency.task_extraction,
            )
        )

    register_config_swapped_hook(hook)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    global_llm = get_limiter("global_llm", 1)
    task_ext = register_task_limiter("task_extraction", "file-1", 1)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await login(client)
            current = (await client.get("/settings/config")).json()["data"]
            resp = await client.patch(
                "/settings/config",
                json={
                    "base_version": current["version"],
                    "changes": {"concurrency": {"global_llm": 5, "task_extraction": 4}},
                    "secrets": {},
                },
            )
        assert resp.status_code == 200
        assert global_llm.limit == 5
        assert task_ext.limit == 4
        assert "task_extraction" not in runtime_snapshot()["pools"]
        assert hook_threads == [(main_thread, 5, 4)]
    finally:
        unregister_config_swapped_hook(hook)
        unregister_task_limiter("task_extraction", "file-1")
        clear_limiters()


async def test_patch_config_cancelled_mid_write_still_syncs_limiters_and_hooks(
    router_dependencies, monkeypatch
):
    """PATCH 中途取消时，后台落盘完成后仍回到主循环同步限流器与订阅者。"""
    from service.settings_service import (
        register_config_swapped_hook,
        unregister_config_swapped_hook,
    )
    from utils.concurrency import clear_limiters, get_limiter

    settings_service, auth_service = router_dependencies
    orig_write = settings_service._write_atomic
    entered = threading.Event()
    proceed = threading.Event()
    hook_called = asyncio.Event()
    hook_values: list[int] = []

    def gated_write(document):
        entered.set()
        assert proceed.wait(timeout=2.0)
        return orig_write(document)

    def hook(cfg):
        hook_values.append(cfg.concurrency.global_llm)
        hook_called.set()

    monkeypatch.setattr(settings_service, "_write_atomic", gated_write)
    register_config_swapped_hook(hook)
    clear_limiters()
    global_llm = get_limiter("global_llm", 1)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_settings_service] = lambda: settings_service
    app.dependency_overrides[get_settings_auth] = lambda: auth_service

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await login(client)
            current = (await client.get("/settings/config")).json()["data"]
            patch_task = asyncio.create_task(
                client.patch(
                    "/settings/config",
                    json={
                        "base_version": current["version"],
                        "changes": {"concurrency": {"global_llm": 6}},
                        "secrets": {},
                    },
                )
            )
            while not entered.is_set():
                await asyncio.sleep(0.002)

            patch_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await patch_task

            proceed.set()
            await asyncio.wait_for(hook_called.wait(), timeout=2.0)

        assert config_module.get_config().concurrency.global_llm == 6
        assert global_llm.limit == 6
        assert hook_values == [6]
    finally:
        proceed.set()
        unregister_config_swapped_hook(hook)
        clear_limiters()
