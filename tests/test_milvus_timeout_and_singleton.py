"""Bug 28 测试：Milvus 超时热配置白名单、单例双检锁缓存、分级超时透传与裸建扫描。"""

from __future__ import annotations

import ast
import concurrent.futures
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from blue_print.settings_router import get_settings_auth, get_settings_service, router as settings_router
from service.settings_auth_service import SettingsAuthService
from service.settings_service import MILVUS_EDITABLE, SettingsService
from utils import config as config_module
from utils import milvus_client as mc_module
from utils.config import AppConfig, MilvusConfig, get_config, replace_config
from utils.milvus_client import MilvusClient, build_collection_schema, get_milvus_client


ROOT = Path(__file__).resolve().parents[1]

PATCH_CONFIG_YAML = """\
milvus:
  host: milvus.internal
  port: 19530
  user: milvus-user
  password: milvus-secret-value
  collection_name: xijuan_prod
  index_type: IVF_FLAT
  metric_type: COSINE
  nlist: 1024
embedding:
  base_url: http://embedding.test/v1
  model_name: bge-test
  api_key: emb-secret
  embedding_dim: 4
settings:
  password: admin-password
  session_minutes: 30
  secure_cookie: false
"""


@pytest.fixture(autouse=True)
def reset_milvus_and_config():
    orig_cfg = get_config()
    orig_singleton = mc_module._singleton
    mc_module._singleton = None
    yield
    mc_module._singleton = orig_singleton
    replace_config(orig_cfg)


def _make_schema_fields(dim: int):
    return build_collection_schema(dim).fields


def _make_settings_app(tmp_path: Path, monkeypatch):
    cfg_data = yaml.safe_load(PATCH_CONFIG_YAML)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    cfg = AppConfig.model_validate(cfg_data)
    monkeypatch.setattr(config_module, "_current_config", cfg)
    settings_svc = SettingsService(cfg_path)
    auth_svc = SettingsAuthService(
        password_provider=lambda: "admin-password",
        session_minutes_provider=lambda: 30,
    )
    app = FastAPI()
    app.include_router(settings_router)
    app.dependency_overrides[get_settings_service] = lambda: settings_svc
    app.dependency_overrides[get_settings_auth] = lambda: auth_svc
    return app, cfg_path


@pytest.mark.asyncio
async def test_patch_milvus_whitelist_hot_updates_and_rejects_sensitive_fields(
    tmp_path: Path, monkeypatch
):
    """PATCH /settings/config 修改白名单字段成功并即时生效，非白名单字段 422 拒绝。"""
    app, cfg_path = _make_settings_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        login = await client.post(
            "/settings/login",
            json={"username": "admin", "password": "admin-password"},
        )
        assert login.status_code == 200

        cfg_resp = await client.get("/settings/config")
        assert cfg_resp.status_code == 200
        data = cfg_resp.json()["data"]
        version = data["version"]

        # GET /settings/config 只暴露白名单 6 字段，绝不泄露敏感/只读字段
        assert set(data["config"]["milvus"]) == MILVUS_EDITABLE
        assert "milvus-secret-value" not in cfg_resp.text
        assert "milvus.internal" not in cfg_resp.text

        # 允许修改 rpc_timeout 等白名单字段
        ok_resp = await client.patch(
            "/settings/config",
            json={
                "base_version": version,
                "changes": {
                    "milvus": {
                        "connect_timeout": 12.0,
                        "rpc_timeout": 45.0,
                        "insert_timeout": 90.0,
                        "flush_timeout": 80.0,
                        "keep_alive_time_ms": 40000,
                        "keep_alive_timeout_ms": 15000,
                    }
                },
                "secrets": {},
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["data"]["config"]["milvus"]["rpc_timeout"] == 45.0
        assert get_config().milvus.rpc_timeout == 45.0
        assert get_config().milvus.insert_timeout == 90.0
        assert get_config().milvus.flush_timeout == 80.0
        new_version = ok_resp.json()["data"]["version"]

        # 验证下一次 RPC 立即读取新超时值
        recorded_timeout = {}

        class FakeCol:
            def delete(self, expr, timeout=None):
                recorded_timeout["delete"] = timeout

        milvus = MilvusClient()
        milvus._collection = FakeCol()
        milvus.delete_by_file_id("f1")
        assert recorded_timeout["delete"] == 45.0

        # 非白名单字段（敏感或需重启）全部 422 拒绝，且磁盘配置不变
        before_yaml = cfg_path.read_text(encoding="utf-8")
        for forbidden_payload in (
            {"host": "evil.example.com"},
            {"port": 19531},
            {"user": "root"},
            {"password": "hacked"},
            {"collection_name": "other_col"},
            {"index_type": "HNSW"},
            {"metric_type": "L2"},
            {"nlist": 2048},
        ):
            bad_resp = await client.patch(
                "/settings/config",
                json={
                    "base_version": new_version,
                    "changes": {"milvus": forbidden_payload},
                    "secrets": {},
                },
            )
            assert bad_resp.status_code == 422, f"应拒绝 {forbidden_payload}"

        # 通过 secrets 修改 milvus.password 同样被拒绝
        bad_secret = await client.patch(
            "/settings/config",
            json={
                "base_version": new_version,
                "changes": {},
                "secrets": {"milvus.password": {"action": "replace", "value": "x"}},
            },
        )
        assert bad_secret.status_code == 422
        assert cfg_path.read_text(encoding="utf-8") == before_yaml


@pytest.mark.parametrize(
    "field, bad_value",
    [
        ("connect_timeout", 0.5),
        ("connect_timeout", 121.0),
        ("rpc_timeout", 0.5),
        ("rpc_timeout", 301.0),
        ("insert_timeout", 0.5),
        ("insert_timeout", 601.0),
        ("flush_timeout", 0.5),
        ("flush_timeout", 601.0),
        ("keep_alive_time_ms", 4999),
        ("keep_alive_time_ms", 300001),
        ("keep_alive_timeout_ms", 999),
        ("keep_alive_timeout_ms", 60001),
    ],
)
def test_milvus_config_validates_timeout_and_keepalive_ranges(field: str, bad_value):
    with pytest.raises(Exception):
        MilvusConfig(**{field: bad_value})


def test_ensure_collection_double_checked_cache_executes_control_rpc_once(monkeypatch):
    """连续调用 10 次 ensure_collection()，远端 has_collection/load 仅执行 1 次。"""
    calls = {"has_collection": 0, "load": 0, "init": 0}
    dim = get_config().embedding.embedding_dim

    class FakeCollection:
        def __init__(self, name, schema=None):
            calls["init"] += 1
            self.schema = SimpleNamespace(fields=_make_schema_fields(dim))

        def load(self, timeout=None):
            calls["load"] += 1

    def fake_has(name, timeout=None):
        calls["has_collection"] += 1
        return True

    monkeypatch.setattr(mc_module.utility, "has_collection", fake_has)
    monkeypatch.setattr(mc_module, "Collection", FakeCollection)

    client = MilvusClient()
    results = [client.ensure_collection() for _ in range(10)]

    assert all(item is results[0] for item in results)
    assert calls["has_collection"] == 1
    assert calls["load"] == 1
    assert calls["init"] == 1


def test_get_milvus_client_is_thread_safe_singleton(monkeypatch):
    """多线程并发冷启动 get_milvus_client()，只建连并初始化一次。"""
    counter = {"connect": 0, "ensure": 0}
    lock = threading.Lock()

    def slow_connect(self):
        time.sleep(0.03)
        with lock:
            counter["connect"] += 1

    def slow_ensure(self, embedding_dim=None, force_refresh=False):
        time.sleep(0.02)
        with lock:
            counter["ensure"] += 1
        return object()

    monkeypatch.setattr(MilvusClient, "connect", slow_connect)
    monkeypatch.setattr(MilvusClient, "ensure_collection", slow_ensure)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        instances = list(pool.map(lambda _: get_milvus_client(), range(8)))

    assert len({id(x) for x in instances}) == 1
    assert counter["connect"] == 1
    assert counter["ensure"] == 1


def test_all_milvus_rpcs_pass_tiered_timeouts(monkeypatch):
    """全部 RPC 调用均携带分级 timeout，且每次调用现读最新配置。"""
    cfg = get_config().model_copy(
        update={
            "milvus": MilvusConfig(
                host="127.0.0.1",
                port=19530,
                collection_name="test_col",
                connect_timeout=11.0,
                rpc_timeout=27.0,
                insert_timeout=73.0,
                flush_timeout=84.0,
                keep_alive_time_ms=25000,
                keep_alive_timeout_ms=8000,
            )
        }
    )
    replace_config(cfg)

    recorded = {}
    dim = cfg.embedding.embedding_dim

    def fake_connect(**kwargs):
        recorded["connect"] = kwargs

    def fake_has(name, timeout=None):
        recorded["has_collection"] = timeout
        return False

    class FakeIterator:
        def next(self):
            return []

        def close(self):
            recorded["iterator_closed"] = True

    class FakeCollection:
        def __init__(self, name, schema=None):
            self.schema = SimpleNamespace(fields=_make_schema_fields(dim))

        def create_index(self, field_name, index_params, timeout=None):
            recorded["create_index"] = timeout

        def load(self, timeout=None):
            recorded["load"] = timeout

        def insert(self, data, timeout=None):
            recorded["insert"] = timeout

        def flush(self, timeout=None):
            recorded["flush"] = timeout

        def search(self, **kwargs):
            recorded["search"] = kwargs.get("timeout")
            return []

        def search_iterator(self, **kwargs):
            recorded["search_iterator"] = kwargs.get("timeout")
            return FakeIterator()

        def delete(self, expr, timeout=None):
            recorded["delete"] = timeout

    monkeypatch.setattr(mc_module.connections, "connect", fake_connect)
    monkeypatch.setattr(mc_module.utility, "has_collection", fake_has)
    monkeypatch.setattr(mc_module, "Collection", FakeCollection)

    client = MilvusClient()
    client.connect()
    client.ensure_collection()
    client.insert(
        [
            {
                "chunk_id": "c1",
                "file_id": "f1",
                "parent_chunk_id": "p1",
                "chunk_index": 0,
                "total_chunks": 1,
                "chunk_content": "hello",
                "start_pos": 0,
                "end_pos": 5,
                "page_num": "1",
                "embedding": [0.1] * dim,
            }
        ]
    )
    client.search([0.1] * dim, top_k=5)
    client.search_candidates([0.1] * dim, file_id="f1")
    client.delete_by_file_id("f1")

    assert recorded["connect"]["timeout"] == 11.0
    assert recorded["connect"]["keep_alive"] is True
    assert recorded["has_collection"] == 27.0
    assert recorded["create_index"] == 27.0
    assert recorded["load"] == 27.0
    assert recorded["insert"] == 73.0
    assert recorded["flush"] == 84.0
    assert recorded["search"] == 27.0
    assert recorded["search_iterator"] == 27.0
    assert recorded["delete"] == 27.0
    assert recorded["iterator_closed"] is True


def test_collection_missing_error_triggers_single_force_refresh_retry(monkeypatch):
    """遇集合不存在/被重建异常时自动触发 1 次 force_refresh=True 并重试成功。"""
    attempts = {"delete": 0, "refresh": 0}

    class StaleCol:
        def delete(self, expr, timeout=None):
            attempts["delete"] += 1
            raise RuntimeError("collection not found[collection=test_col]")

    class FreshCol:
        def delete(self, expr, timeout=None):
            attempts["delete"] += 1

    client = MilvusClient()
    client._collection = StaleCol()

    def fake_ensure(embedding_dim=None, force_refresh=False):
        if force_refresh:
            attempts["refresh"] += 1
            client._collection = FreshCol()
        return client._collection

    monkeypatch.setattr(client, "ensure_collection", fake_ensure)
    client.delete_by_file_id("f1")

    assert attempts["refresh"] == 1
    assert attempts["delete"] == 2


def test_keepalive_config_swap_marks_reconnect_needed(monkeypatch):
    """keepalive 参数热更新通过回调标记按需重连，并在下次 RPC 前断开重连。"""
    events = []
    dim = get_config().embedding.embedding_dim

    def fake_disconnect(alias):
        events.append(("disconnect", alias))

    def fake_connect(**kwargs):
        events.append(("connect", kwargs["timeout"]))

    class FakeCollection:
        def __init__(self, name, schema=None):
            self.schema = SimpleNamespace(fields=_make_schema_fields(dim))

        def load(self, timeout=None):
            events.append(("load", timeout))

        def delete(self, expr, timeout=None):
            events.append(("delete", timeout))

    monkeypatch.setattr(mc_module.connections, "disconnect", fake_disconnect)
    monkeypatch.setattr(mc_module.connections, "connect", fake_connect)
    monkeypatch.setattr(mc_module.utility, "has_collection", lambda name, timeout=None: True)
    monkeypatch.setattr(mc_module, "Collection", FakeCollection)

    client = get_milvus_client()
    assert events == [("connect", get_config().milvus.connect_timeout), ("load", get_config().milvus.rpc_timeout)]
    events.clear()

    # 模拟热更新 keep_alive_time_ms
    updated = get_config().model_copy(
        update={
            "milvus": get_config().milvus.model_copy(
                update={"keep_alive_time_ms": 45000, "connect_timeout": 15.0, "rpc_timeout": 35.0}
            )
        }
    )
    replace_config(updated)
    mc_module._on_config_swapped(updated)
    assert client._needs_reconnect is True

    client.delete_by_file_id("f1")
    assert events == [
        ("disconnect", "default"),
        ("connect", 15.0),
        ("load", 35.0),
        ("delete", 35.0),
    ]
    assert client._needs_reconnect is False


def test_no_bare_milvus_client_connect_in_modified_business_modules():
    """静态 AST 扫描本次范围业务模块，确认零裸 MilvusClient().connect()。"""
    targets = [
        ROOT / "service" / "search_service.py",
        ROOT / "service" / "pipeline_service.py",
        ROOT / "blue_print" / "doctype_router.py",
        ROOT / "service" / "embedding_service.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                # 禁止直接调用 MilvusClient().connect() 或裸 MilvusClient()
                if isinstance(node.func, ast.Name) and node.func.id == "MilvusClient":
                    pytest.fail(f"{path}:{node.lineno} 存在裸 MilvusClient() 调用")
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "connect"
                    and isinstance(node.func.value, ast.Call)
                    and isinstance(node.func.value.func, ast.Name)
                    and node.func.value.func.id == "MilvusClient"
                ):
                    pytest.fail(f"{path}:{node.lineno} 存在裸 MilvusClient().connect() 调用")
