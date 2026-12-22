from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from argon2 import PasswordHasher
from pydantic import ValidationError

from service.settings_auth_service import (
    AUTH_VERIFY_CONCURRENCY,
    AuthenticationError,
    LoginRateLimitedError,
    SettingsAuthService,
    shutdown_auth_executor,
)
from utils.config import SettingsSecurityConfig


@dataclass
class FakeClock:
    value: float = 1_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def make_service(clock: FakeClock) -> SettingsAuthService:
    return SettingsAuthService(
        password_provider=lambda: "admin-password",
        session_minutes_provider=lambda: 30,
        clock=clock,
    )


def test_authenticate_creates_valid_session_and_stores_only_digest():
    clock = FakeClock()
    service = make_service(clock)

    token = service.authenticate("admin-password", "127.0.0.1")

    assert service.validate(token) is True
    assert token.encode() not in service._sessions
    assert all(len(digest) == 32 for digest in service._sessions)


def test_session_expires_after_configured_duration():
    clock = FakeClock()
    service = make_service(clock)
    token = service.authenticate("admin-password", "127.0.0.1")

    clock.advance(30 * 60 - 1)
    assert service.validate(token) is True
    clock.advance(1)
    assert service.validate(token) is False


@pytest.mark.parametrize(
    ("configured_minutes", "expected_minutes"),
    [(None, 300), (1, 1), (45, 45), (300, 300), (720, 720)],
)
def test_session_duration_uses_config_default_and_overrides(
    monkeypatch, configured_minutes, expected_minutes
):
    settings_data = {"username": "admin", "password": "admin-password"}
    if configured_minutes is not None:
        settings_data["session_minutes"] = configured_minutes
    settings = SettingsSecurityConfig(**settings_data)
    monkeypatch.setattr(
        "service.settings_auth_service.get_config",
        lambda: SimpleNamespace(settings=settings),
    )
    clock = FakeClock()
    service = SettingsAuthService(clock=clock)
    token = service.authenticate("admin-password", "127.0.0.1", "admin")

    assert settings.session_minutes == expected_minutes
    clock.advance(expected_minutes * 60 - 1)
    assert service.validate(token) is True
    clock.advance(1)
    assert service.validate(token) is False


@pytest.mark.parametrize("minutes", [0, -1])
def test_session_duration_rejects_non_positive_minutes(minutes):
    with pytest.raises(ValidationError):
        SettingsSecurityConfig(session_minutes=minutes)


def test_revoke_invalidates_session():
    clock = FakeClock()
    service = make_service(clock)
    token = service.authenticate("admin-password", "127.0.0.1")

    service.revoke(token)

    assert service.validate(token) is False


def test_five_failures_lock_ip_for_five_minutes():
    clock = FakeClock()
    service = make_service(clock)

    for _ in range(4):
        with pytest.raises(AuthenticationError):
            service.authenticate("wrong", "10.0.0.1")

    with pytest.raises(LoginRateLimitedError):
        service.authenticate("wrong", "10.0.0.1")
    with pytest.raises(LoginRateLimitedError):
        service.authenticate("admin-password", "10.0.0.1")

    clock.advance(5 * 60)
    token = service.authenticate("admin-password", "10.0.0.1")
    assert service.validate(token) is True


def test_successful_login_clears_previous_failures():
    clock = FakeClock()
    service = make_service(clock)

    for _ in range(4):
        with pytest.raises(AuthenticationError):
            service.authenticate("wrong", "10.0.0.2")
    service.authenticate("admin-password", "10.0.0.2")

    for _ in range(4):
        with pytest.raises(AuthenticationError):
            service.authenticate("wrong", "10.0.0.2")
    token = service.authenticate("admin-password", "10.0.0.2")
    assert service.validate(token) is True


def test_old_failures_do_not_count_as_consecutive_attempts():
    clock = FakeClock()
    service = make_service(clock)

    for _ in range(4):
        with pytest.raises(AuthenticationError):
            service.authenticate("wrong", "10.0.0.3")
    clock.advance(5 * 60)

    with pytest.raises(AuthenticationError):
        service.authenticate("wrong", "10.0.0.3")
    assert service.is_rate_limited("10.0.0.3") is False


def test_empty_configured_password_never_authenticates():
    service = SettingsAuthService(
        password_provider=lambda: "",
        session_minutes_provider=lambda: 30,
        clock=FakeClock(),
    )

    with pytest.raises(AuthenticationError):
        service.authenticate("", "127.0.0.1")


def test_unicode_password_authenticates_and_unicode_failures_are_counted():
    clock = FakeClock()
    service = SettingsAuthService(
        password_provider=lambda: "管理员密码",
        session_minutes_provider=lambda: 30,
        clock=clock,
    )

    token = service.authenticate("管理员密码", "10.0.0.4")
    assert service.validate(token) is True
    for _ in range(4):
        with pytest.raises(AuthenticationError):
            service.authenticate("错误密码", "10.0.0.5")
    with pytest.raises(LoginRateLimitedError):
        service.authenticate("错误密码", "10.0.0.5")


def test_n01_wrong_login_does_not_block_validate():
    """回归 N01：错误密码 Argon2id 校验期间，validate() 不被全局锁阻塞。"""
    clock = FakeClock()
    encoded = PasswordHasher().hash("real-password")
    service = SettingsAuthService(
        username_provider=lambda: "admin",
        password_provider=lambda: "",
        password_hash_provider=lambda: encoded,
        session_minutes_provider=lambda: 30,
        clock=clock,
    )
    token = service.authenticate("real-password", "127.0.0.1", "admin")
    entered = threading.Event()
    release = threading.Event()
    orig_verify = service._hasher.verify

    class _WrappedHasher:
        def verify(self, hash_value: str, password: str) -> bool:
            entered.set()
            release.wait(timeout=2.0)
            return orig_verify(hash_value, password)

    service._hasher = _WrappedHasher()
    worker_exc: list[BaseException] = []

    def _run_bad_login() -> None:
        try:
            service.authenticate("wrong-password", "10.0.0.99", "admin")
        except BaseException as exc:  # pragma: no cover - 仅收集预期异常
            worker_exc.append(exc)

    thread = threading.Thread(target=_run_bad_login)
    thread.start()
    try:
        assert entered.wait(timeout=2.0)
        start = time.perf_counter()
        valid = service.validate(token)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
    finally:
        release.set()
        thread.join(timeout=5.0)

    assert valid is True
    assert elapsed_ms < 2.0
    assert worker_exc and isinstance(worker_exc[0], AuthenticationError)


def test_password_change_during_verify_rejects_stale_session():
    """校验期间管理员改密时，阶段 3 必须拒绝签发旧密码会话。"""
    clock = FakeClock()
    state = {"hash": PasswordHasher().hash("old-password")}
    service = SettingsAuthService(
        username_provider=lambda: "admin",
        password_provider=lambda: "",
        password_hash_provider=lambda: state["hash"],
        session_minutes_provider=lambda: 30,
        clock=clock,
    )
    old_token = service.authenticate("old-password", "127.0.0.1", "admin")
    new_hash = PasswordHasher().hash("new-password")
    orig_verify = service._hasher.verify

    class _RaceHasher:
        def verify(self, hash_value: str, password: str) -> bool:
            result = orig_verify(hash_value, password)
            # 模拟阶段 2 校验完成前管理员修改了密码哈希。
            state["hash"] = new_hash
            return result

    service._hasher = _RaceHasher()
    with pytest.raises(AuthenticationError):
        service.authenticate("old-password", "10.0.0.10", "admin")

    assert service.validate(old_token) is False
    assert list(service._sessions.keys()) == [service._digest(old_token)]
    assert service._failures["10.0.0.10"].attempts == 1


def test_wrong_username_still_runs_argon2_verify():
    """即使用户名错误也执行 Argon2id 校验，避免时序枚举。"""
    encoded = PasswordHasher().hash("real-password")
    service = SettingsAuthService(
        username_provider=lambda: "admin",
        password_provider=lambda: "",
        password_hash_provider=lambda: encoded,
        session_minutes_provider=lambda: 30,
        clock=FakeClock(),
    )
    calls = 0
    orig_verify = service._hasher.verify

    class _CountingHasher:
        def verify(self, hash_value: str, password: str) -> bool:
            nonlocal calls
            calls += 1
            return orig_verify(hash_value, password)

    service._hasher = _CountingHasher()
    with pytest.raises(AuthenticationError):
        service.authenticate("real-password", "10.0.0.11", "not-admin")

    assert calls == 1


async def test_authenticate_async_bounds_concurrency_and_uses_dedicated_pool():
    """20 路并发登录校验严格限制活跃数 <= AUTH_VERIFY_CONCURRENCY 且运行在 argon2 线程。"""
    encoded = PasswordHasher().hash("real-password")
    service = SettingsAuthService(
        username_provider=lambda: "admin",
        password_provider=lambda: "",
        password_hash_provider=lambda: encoded,
        session_minutes_provider=lambda: 30,
        clock=FakeClock(),
    )
    active = 0
    max_active = 0
    thread_names: set[str] = set()
    counter_lock = threading.Lock()

    class _SlowHasher:
        def verify(self, hash_value: str, password: str) -> bool:
            nonlocal active, max_active
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
                thread_names.add(threading.current_thread().name)
            try:
                time.sleep(0.05)
                return False
            finally:
                with counter_lock:
                    active -= 1

    service._hasher = _SlowHasher()

    results = await asyncio.gather(
        *(service.authenticate_async("wrong", f"10.1.0.{i}", "admin") for i in range(20)),
        return_exceptions=True,
    )

    assert len(results) == 20
    assert all(isinstance(item, AuthenticationError) for item in results)
    assert max_active <= AUTH_VERIFY_CONCURRENCY
    assert thread_names and all(name.startswith("argon2") for name in thread_names)


async def test_authenticate_async_recreates_executor_after_shutdown():
    """lifespan 关闭释放线程池后，后续登录校验可自动重建线程池。"""
    service = make_service(FakeClock())
    shutdown_auth_executor()
    token = await service.authenticate_async("admin-password", "127.0.0.1", "admin")
    assert service.validate(token) is True
    shutdown_auth_executor()


async def test_authenticate_async_queue_timeout_raises_rate_limited():
    """信号量排队超时后快拒 LoginRateLimitedError 并携带 retry_after。"""
    service = make_service(FakeClock())
    service.VERIFY_QUEUE_TIMEOUT = 0.05
    sem = service._get_async_semaphore()
    for _ in range(AUTH_VERIFY_CONCURRENCY):
        await sem.acquire()
    try:
        with pytest.raises(LoginRateLimitedError) as exc_info:
            await service.authenticate_async("admin-password", "10.2.0.1", "admin")
        assert exc_info.value.retry_after == 1
    finally:
        for _ in range(AUTH_VERIFY_CONCURRENCY):
            sem.release()


def test_real_argon2_n01_without_lock_contention():
    """使用真实 Argon2id 错误校验（不 mock verify），确认锁外校验不阻塞 validate()。"""
    encoded = PasswordHasher().hash("real-password")
    service = SettingsAuthService(
        username_provider=lambda: "admin",
        password_provider=lambda: "",
        password_hash_provider=lambda: encoded,
        session_minutes_provider=lambda: 30,
        clock=FakeClock(),
    )
    token = service.authenticate("real-password", "127.0.0.1", "admin")
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            service.authenticate("wrong-password", "10.3.0.1", "admin")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=_run)
    thread.start()
    time.sleep(0.01)
    start = time.perf_counter()
    assert service.validate(token) is True
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    thread.join(timeout=5.0)

    assert elapsed_ms < 2.0
    assert errors and isinstance(errors[0], AuthenticationError)


def test_failures_lru_evicts_unlocked_oldest_prevents_global_dos():
    """4096 个分散 IP 各错 1 次后，第 4097 个新 IP 合法登录仍成功且优先淘汰最旧未锁定条目。"""
    clock = FakeClock()
    service = make_service(clock)

    for i in range(service.MAX_TRACKED):
        ip = f"198.51.{i // 256}.{i % 256}"
        with pytest.raises(AuthenticationError):
            service.authenticate("wrong", ip)
        clock.advance(0.01)

    oldest_ip = "198.51.0.0"
    newest_ip = f"198.51.{(service.MAX_TRACKED - 1) // 256}.{(service.MAX_TRACKED - 1) % 256}"
    assert len(service._failures) == service.MAX_TRACKED

    # 第 4097 个新 IP 输错 1 次触发 LRU 淘汰最旧未锁定 IP，不抛 LoginRateLimitedError
    with pytest.raises(AuthenticationError):
        service.authenticate("wrong", "203.0.113.10")
    assert oldest_ip not in service._failures
    assert newest_ip in service._failures
    assert len(service._failures) == service.MAX_TRACKED

    # 第 4098 个新 IP 使用正确密码登录直接成功
    token = service.authenticate("admin-password", "203.0.113.11")
    assert service.validate(token) is True


def test_failures_all_locked_evicts_earliest_expiry_with_warning(monkeypatch):
    """全部 4096 条均处于锁定态时，淘汰最早到期记录并打 WARNING 日志，放行新 IP 登录。"""
    from service import settings_auth_service as mod

    clock = FakeClock()
    service = make_service(clock)
    warnings: list[str] = []
    monkeypatch.setattr(mod.logger, "warning", lambda msg, *args: warnings.append(msg.format(*args)))

    now = clock()
    for i in range(service.MAX_TRACKED):
        ip = f"192.0.{i // 256}.{i % 256}"
        service._failures[ip] = mod._FailureState(
            attempts=service.MAX_FAILURES,
            locked_until=now + 100.0 + i,
            last_failed_at=now,
        )

    token = service.authenticate("admin-password", "203.0.113.99")
    assert service.validate(token) is True
    assert "192.0.0.0" not in service._failures
    assert "192.0.0.1" in service._failures
    assert len(warnings) == 1
    assert "锁定态" in warnings[0]


def test_validate_lazy_session_cleanup_and_fingerprint_cache(monkeypatch):
    """validate() 惰性清理：单 token 过期立即 pop；60s 内不全量扫描，超 60s 触发；凭证指纹缓存生效。"""
    clock = FakeClock()
    service = make_service(clock)
    token_a = service.authenticate("admin-password", "127.0.0.1")
    clock.advance(10)
    token_b = service.authenticate("admin-password", "127.0.0.1")

    cleanup_calls = 0
    orig_cleanup = service._cleanup_sessions

    def spy_cleanup(now):
        nonlocal cleanup_calls
        cleanup_calls += 1
        return orig_cleanup(now)

    monkeypatch.setattr(service, "_cleanup_sessions", spy_cleanup)

    # 60s 内 validate 不触发全量 _cleanup_sessions
    clock.advance(30)
    assert service.validate(token_a) is True
    assert service.validate(token_b) is True
    assert cleanup_calls == 0

    # 手工将 token_a 置为过期，单次 validate 直接 pop token_a 且仍不触发全量清理
    digest_a = service._digest(token_a)
    service._sessions[digest_a] = (clock() - 1, service._sessions[digest_a][1])
    assert service.validate(token_a) is False
    assert digest_a not in service._sessions
    assert cleanup_calls == 0

    # 距上次清理超过 60s，validate 触发一次全量清理
    clock.advance(35)
    assert service.validate(token_b) is True
    assert cleanup_calls == 1

    # 凭证指纹按 (username, password, password_hash) 缓存，仅变更时重算
    digest_calls = 0
    orig_digest = service._digest

    def spy_digest(value):
        nonlocal digest_calls
        digest_calls += 1
        return orig_digest(value)

    monkeypatch.setattr(service, "_digest", spy_digest)
    fp1 = service._credential_fingerprint()
    fp2 = service._credential_fingerprint()
    assert fp1 == fp2
    assert digest_calls == 0

    service._password_provider = lambda: "rotated-password"
    fp3 = service._credential_fingerprint()
    assert fp3 != fp1
    assert digest_calls == 1
