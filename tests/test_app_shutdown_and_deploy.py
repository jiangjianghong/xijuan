"""Bug 09：容器优雅停机、配置边界、镜像排除与可回滚发布脚本单测。"""

from __future__ import annotations

import ast
import asyncio
import fnmatch
import shutil
import subprocess
import types
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

import app as app_module
from utils.config import ServerConfig

ROOT = Path(__file__).resolve().parent.parent


def _match_dockerignore(path: str, patterns: list[str]) -> bool:
    """按 Docker .dockerignore 规则（最后匹配生效）判断路径是否被排除。"""
    ignored = False
    norm = path.replace("\\", "/").removeprefix("./")
    for raw in patterns:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pat = line[1:] if negated else line
        if pat.endswith("/"):
            matched = norm == pat[:-1] or norm.startswith(pat)
        else:
            matched = fnmatch.fnmatch(norm, pat) or fnmatch.fnmatch(norm.split("/")[0], pat)
        if matched:
            ignored = not negated
    return ignored


class _DummyEngine:
    def __init__(self, on_dispose):
        self._on_dispose = on_dispose

    async def dispose(self):
        return await self._on_dispose()


# ── ServerConfig ─────────────────────────────────────────────


def test_server_config_defaults_and_backward_compat():
    cfg = ServerConfig()
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 8080
    assert cfg.limit_concurrency == 200
    assert cfg.timeout_keep_alive == 15
    assert cfg.timeout_graceful_shutdown == 20

    old_cfg = ServerConfig(host="127.0.0.1", port=5019)
    assert old_cfg.limit_concurrency == 200
    assert old_cfg.timeout_keep_alive == 15
    assert old_cfg.timeout_graceful_shutdown == 20


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit_concurrency": 9},
        {"timeout_keep_alive": 0},
        {"timeout_graceful_shutdown": 0},
    ],
)
def test_server_config_bounds(kwargs):
    with pytest.raises(ValidationError):
        ServerConfig(**kwargs)


# ── app.py lifespan & __main__ ──────────────────────────────


def test_app_main_passes_app_object_and_uvicorn_limits():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    run_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
        and node.func.attr == "run"
    ]
    assert len(run_calls) == 1
    call = run_calls[0]
    assert call.args and isinstance(call.args[0], ast.Name) and call.args[0].id == "app"
    kw_names = {kw.arg for kw in call.keywords}
    assert {
        "proxy_headers",
        "limit_concurrency",
        "timeout_keep_alive",
        "timeout_graceful_shutdown",
    }.issubset(kw_names)
    proxy_kw = next(kw for kw in call.keywords if kw.arg == "proxy_headers")
    assert isinstance(proxy_kw.value, ast.Constant) and proxy_kw.value.value is False


@pytest.mark.asyncio
async def test_lifespan_shutdown_order_and_task_names(monkeypatch):
    events: list[str] = []
    created_names: list[str] = []

    async def fake_loop():
        task = asyncio.current_task()
        if task is not None:
            created_names.append(task.get_name())
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            events.append(f"cancelled:{task.get_name() if task else '?'}")
            raise

    async def fake_run_init():
        events.append("run_init")

    async def fake_drain_callback(timeout=5.0):
        assert timeout == 5.0
        events.append("drain_callback")

    async def fake_close_http():
        events.append("close_http")

    async def fake_close_milvus():
        events.append("close_milvus")

    async def fake_dispose():
        events.append("engine_dispose")

    def fake_shutdown_auth():
        events.append("shutdown_auth")

    def fake_complete():
        events.append("logger_complete")
        return None

    class _FakeAccess:
        def migrate_admin_password(self):
            return None

    monkeypatch.setattr(app_module, "init_http_pools", lambda: events.append("init_http"))
    monkeypatch.setattr(app_module, "AccessControlService", _FakeAccess)
    monkeypatch.setattr(app_module, "run_init", fake_run_init)
    monkeypatch.setattr(app_module, "retention_loop", fake_loop)
    monkeypatch.setattr(app_module, "agent_conversation_retention_loop", fake_loop)
    monkeypatch.setattr(app_module, "sampler_loop", fake_loop)
    monkeypatch.setattr(app_module, "lease_reaper_loop", fake_loop)
    monkeypatch.setattr(app_module, "mineru_poller_loop", fake_loop)
    monkeypatch.setattr(app_module, "drain_callback_queue", fake_drain_callback)
    monkeypatch.setattr(app_module, "close_http_pools", fake_close_http)
    monkeypatch.setattr(app_module, "_close_milvus_safely", fake_close_milvus)
    monkeypatch.setattr(app_module, "get_engine", lambda: _DummyEngine(fake_dispose))
    monkeypatch.setattr(app_module, "shutdown_auth_executor", fake_shutdown_auth)
    monkeypatch.setattr(app_module.logger, "complete", fake_complete)

    async with app_module.lifespan(app_module.app):
        await asyncio.sleep(0)
        assert sorted(created_names) == [
            "agent-conversation-retention-loop",
            "lease-reaper-loop",
            "mineru-async-poller",
            "pdf-retention-loop",
            "runtime-monitor-sampler",
        ]

    # 严格验证清理顺序：后台任务退出 -> 排空回调队列 -> HTTP -> Milvus -> DB -> 认证线程池 -> logger.complete
    tail = events[-6:]
    assert tail == [
        "drain_callback",
        "close_http",
        "close_milvus",
        "engine_dispose",
        "shutdown_auth",
        "logger_complete",
    ]
    cancel_indices = [i for i, e in enumerate(events) if e.startswith("cancelled:")]
    assert len(cancel_indices) == 5
    assert max(cancel_indices) < events.index("drain_callback") < events.index("close_http")


@pytest.mark.asyncio
async def test_lifespan_shutdown_exception_isolation(monkeypatch):
    events: list[str] = []

    async def idle_loop():
        await asyncio.sleep(60)

    async def boom_drain_callback(timeout=5.0):
        events.append("drain_callback")
        raise RuntimeError("callback drain boom")

    async def boom_http():
        events.append("close_http")
        raise RuntimeError("http boom")

    async def boom_milvus():
        events.append("close_milvus")
        raise RuntimeError("milvus boom")

    async def boom_dispose():
        events.append("engine_dispose")
        raise RuntimeError("db boom")

    def boom_auth():
        events.append("shutdown_auth")
        raise RuntimeError("auth boom")

    def ok_complete():
        events.append("logger_complete")

    class _FakeAccess:
        def migrate_admin_password(self):
            return None

    monkeypatch.setattr(app_module, "init_http_pools", lambda: None)
    monkeypatch.setattr(app_module, "AccessControlService", _FakeAccess)
    monkeypatch.setattr(app_module, "run_init", lambda: asyncio.sleep(0))
    monkeypatch.setattr(app_module, "retention_loop", idle_loop)
    monkeypatch.setattr(app_module, "agent_conversation_retention_loop", idle_loop)
    monkeypatch.setattr(app_module, "sampler_loop", idle_loop)
    monkeypatch.setattr(app_module, "lease_reaper_loop", idle_loop)
    monkeypatch.setattr(app_module, "drain_callback_queue", boom_drain_callback)
    monkeypatch.setattr(app_module, "close_http_pools", boom_http)
    monkeypatch.setattr(app_module, "_close_milvus_safely", boom_milvus)
    monkeypatch.setattr(app_module, "get_engine", lambda: _DummyEngine(boom_dispose))
    monkeypatch.setattr(app_module, "shutdown_auth_executor", boom_auth)
    monkeypatch.setattr(app_module.logger, "complete", ok_complete)

    async with app_module.lifespan(app_module.app):
        await asyncio.sleep(0)

    assert events == [
        "drain_callback",
        "close_http",
        "close_milvus",
        "engine_dispose",
        "shutdown_auth",
        "logger_complete",
    ]


@pytest.mark.asyncio
async def test_lifespan_shutdown_times_out_stubborn_task(monkeypatch):
    events: list[str] = []
    release = asyncio.Event()

    async def stubborn_loop():
        while not release.is_set():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                # 模拟忽视取消的顽固任务
                await asyncio.sleep(0.05)

    async def quick_loop():
        await asyncio.sleep(60)

    real_wait = asyncio.wait

    async def short_wait(fs, timeout=None):
        assert timeout == 10.0
        return await real_wait(fs, timeout=0.05)

    async def fake_dispose():
        events.append("engine_dispose")

    class _FakeAccess:
        def migrate_admin_password(self):
            return None

    warnings: list[str] = []
    monkeypatch.setattr(app_module.asyncio, "wait", short_wait)
    monkeypatch.setattr(app_module.logger, "warning", lambda msg, *a, **kw: warnings.append(str(msg)))
    monkeypatch.setattr(app_module, "init_http_pools", lambda: None)
    monkeypatch.setattr(app_module, "AccessControlService", _FakeAccess)
    monkeypatch.setattr(app_module, "run_init", lambda: asyncio.sleep(0))
    monkeypatch.setattr(app_module, "retention_loop", stubborn_loop)
    monkeypatch.setattr(app_module, "agent_conversation_retention_loop", quick_loop)
    monkeypatch.setattr(app_module, "sampler_loop", quick_loop)
    monkeypatch.setattr(app_module, "lease_reaper_loop", quick_loop)
    monkeypatch.setattr(app_module, "close_http_pools", lambda: asyncio.sleep(0))
    monkeypatch.setattr(app_module, "_close_milvus_safely", lambda: asyncio.sleep(0))
    monkeypatch.setattr(app_module, "get_engine", lambda: _DummyEngine(fake_dispose))
    monkeypatch.setattr(app_module, "shutdown_auth_executor", lambda: events.append("shutdown_auth"))
    monkeypatch.setattr(app_module.logger, "complete", lambda: events.append("logger_complete"))

    async with app_module.lifespan(app_module.app):
        await asyncio.sleep(0.01)

    release.set()
    await asyncio.sleep(0.08)
    assert any("超时" in msg for msg in warnings)
    assert events == ["engine_dispose", "shutdown_auth", "logger_complete"]


@pytest.mark.asyncio
async def test_close_milvus_safely_supports_async_and_sync_hooks(monkeypatch):
    import utils.milvus_client as milvus_mod

    called: list[str] = []

    async def async_close():
        called.append("async_close")

    monkeypatch.setattr(milvus_mod, "close_milvus_client", async_close, raising=False)
    await app_module._close_milvus_safely()
    assert called == ["async_close"]

    def sync_close():
        called.append("sync_close")

    monkeypatch.setattr(milvus_mod, "close_milvus_client", sync_close, raising=False)
    await app_module._close_milvus_safely()
    assert called == ["async_close", "sync_close"]

    # 回退到单例 close()
    monkeypatch.delattr(milvus_mod, "close_milvus_client", raising=False)
    fake_client = types.SimpleNamespace(close=lambda: called.append("singleton_close"))
    monkeypatch.setattr(milvus_mod, "_singleton", fake_client)
    await app_module._close_milvus_safely()
    assert called == ["async_close", "sync_close", "singleton_close"]
    assert milvus_mod._singleton is None


# ── .dockerignore / Dockerfile / docker-compose.yaml ────────


def test_dockerignore_excludes_sensitive_configs_and_caches():
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert _match_dockerignore("configs/config.yaml", lines) is True
    assert _match_dockerignore("configs/config1.yaml", lines) is True
    assert _match_dockerignore("configs/config_prod.yaml", lines) is True
    assert _match_dockerignore("configs/config.yaml.example", lines) is False
    assert _match_dockerignore(".uv-cache/foo", lines) is True
    assert _match_dockerignore(".uv-cache-auth/bar", lines) is True
    assert _match_dockerignore(".worktrees/wt1/x.py", lines) is True
    assert _match_dockerignore(".auth-checks/a.json", lines) is True
    assert _match_dockerignore(".superpowers/b.md", lines) is True


def test_dockerfile_disables_uv_cache():
    content = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    sync_lines = [line.strip() for line in content.splitlines() if "uv sync" in line and not line.strip().startswith("#")]
    assert len(sync_lines) >= 2
    for line in sync_lines:
        assert "--no-cache" in line


def test_docker_compose_graceful_shutdown_limits_and_logging():
    data = yaml.safe_load((ROOT / "docker-compose.yaml").read_text(encoding="utf-8"))
    svc = data["services"]["wanz-prase2"]
    assert svc["init"] is True
    assert svc["stop_grace_period"] == "45s"
    assert svc["mem_limit"] == "${APP_MEM_LIMIT:-8g}"
    assert svc["pids_limit"] == 512

    logging_cfg = svc["logging"]
    assert logging_cfg["driver"] == "json-file"
    assert logging_cfg["options"]["max-size"] == "100m"
    assert str(logging_cfg["options"]["max-file"]) == "5"

    hc = svc["healthcheck"]
    assert hc["start_period"] == "30s"
    assert "${APP_PORT:-5019}/health" in " ".join(hc["test"])


# ── deploy.sh ────────────────────────────────────────────────


def test_deploy_script_contract_and_syntax():
    script_path = ROOT / "deploy.sh"
    content = script_path.read_text(encoding="utf-8")
    assert "set -euo pipefail" in content
    assert ":prev" in content
    assert ":next" in content
    assert 'docker stop -t "${STOP_TIMEOUT}"' in content
    assert "/health" in content
    assert ".:/app:ro" in content
    assert "git commit" in content
    assert "docker rmi $DANGLING" not in content
    assert "--prune-own" in content
    assert "dangling=true" not in content

    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    bash = str(git_bash) if git_bash.exists() else shutil.which("bash")
    if bash:
        proc = subprocess.run(
            [bash, "-n", str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        stderr_out = (proc.stderr or "") + (proc.stdout or "")
        if proc.returncode != 0 and bash.lower().endswith(r"\system32\bash.exe"):
            pytest.skip(f"当前环境仅检测到 system32 WSL bash 且未就绪: {stderr_out.strip()}")
        assert proc.returncode == 0, f"bash -n deploy.sh 失败: {stderr_out}"
