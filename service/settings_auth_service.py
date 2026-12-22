"""系统设置管理员的短期内存会话与登录限速。"""

from __future__ import annotations

import asyncio
import hashlib
import math
import secrets
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from loguru import logger

from utils.config import get_config


AUTH_VERIFY_CONCURRENCY = 4
AUTH_VERIFY_QUEUE_TIMEOUT = 5.0

_auth_executor_lock = threading.Lock()
_auth_executor: ThreadPoolExecutor | None = None


def _get_auth_executor() -> ThreadPoolExecutor:
    """获取专用于 Argon2id 校验的有界线程池，与 AnyIO 默认线程池隔离。"""
    global _auth_executor
    executor = _auth_executor
    if executor is None or getattr(executor, "_shutdown", False):
        with _auth_executor_lock:
            executor = _auth_executor
            if executor is None or getattr(executor, "_shutdown", False):
                executor = ThreadPoolExecutor(
                    max_workers=AUTH_VERIFY_CONCURRENCY,
                    thread_name_prefix="argon2",
                )
                _auth_executor = executor
    return executor


def shutdown_auth_executor(wait: bool = True) -> None:
    """释放认证专用线程池；若之后再次调用登录校验会自动重建。"""
    global _auth_executor
    with _auth_executor_lock:
        executor = _auth_executor
        _auth_executor = None
    if executor is not None:
        executor.shutdown(wait=wait)


class AuthenticationError(RuntimeError):
    """设置密码校验失败。"""


class LoginRateLimitedError(AuthenticationError):
    """客户端因连续失败被临时锁定，或并发校验排队超限。"""

    def __init__(
        self,
        message: str = "登录尝试过多，请稍后重试",
        *,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class _FailureState:
    attempts: int = 0
    locked_until: float = 0.0
    last_failed_at: float = 0.0


@dataclass(frozen=True)
class _AuthSnapshot:
    expected_user: str
    expected_plain: str
    encoded_hash: str
    credential_fp: bytes


class SettingsAuthService:
    MAX_FAILURES = 5
    LOCK_SECONDS = 5 * 60
    MAX_TRACKED = 4096
    SESSION_CLEANUP_INTERVAL = 60.0
    VERIFY_CONCURRENCY = AUTH_VERIFY_CONCURRENCY
    VERIFY_QUEUE_TIMEOUT = AUTH_VERIFY_QUEUE_TIMEOUT

    def __init__(
        self,
        *,
        password_provider: Callable[[], str] | None = None,
        session_minutes_provider: Callable[[], int] | None = None,
        username_provider: Callable[[], str] | None = None,
        password_hash_provider: Callable[[], str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._password_provider = password_provider or (
            lambda: get_config().settings.password
        )
        self._session_minutes_provider = session_minutes_provider or (
            lambda: get_config().settings.session_minutes
        )
        self._username_provider = username_provider or (lambda: get_config().settings.username)
        self._password_hash_provider = password_hash_provider or (
            (lambda: "") if password_provider else (lambda: get_config().settings.password_hash)
        )
        self._clock = clock
        self._hasher = PasswordHasher()
        self._sessions: dict[bytes, tuple[float, bytes]] = {}
        self._failures: dict[str, _FailureState] = {}
        self._last_session_cleanup: float = self._clock()
        self._fp_cache: tuple[tuple[str, str, str], bytes] | None = None
        self._lock = threading.RLock()
        self._verify_semaphore = threading.BoundedSemaphore(self.VERIFY_CONCURRENCY)
        self._async_semaphores: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakKeyDictionary()

    @staticmethod
    def _digest(token: str) -> bytes:
        return hashlib.sha256(token.encode("utf-8")).digest()

    def _cleanup_sessions(self, now: float) -> None:
        expired = [digest for digest, (expires_at, _) in self._sessions.items() if expires_at <= now]
        for digest in expired:
            self._sessions.pop(digest, None)
        self._last_session_cleanup = now

    def _get_active_failure(self, client_ip: str, now: float) -> _FailureState:
        if client_ip not in self._failures and len(self._failures) >= self.MAX_TRACKED:
            # 先清理已过期的失败状态（未锁定且超时，或锁定期已过）。
            self._failures = {
                ip: state
                for ip, state in self._failures.items()
                if (state.locked_until > now)
                or (state.locked_until == 0.0 and now - state.last_failed_at < self.LOCK_SECONDS)
            }
            if len(self._failures) >= self.MAX_TRACKED:
                unlocked = [
                    (ip, state.last_failed_at)
                    for ip, state in self._failures.items()
                    if state.locked_until <= now
                ]
                if unlocked:
                    # LRU 淘汰未锁定条目中最久未失败者，防止分散 IP 占满表导致全局拒登 DoS。
                    victim_ip = min(unlocked, key=lambda item: item[1])[0]
                    self._failures.pop(victim_ip, None)
                else:
                    # 全部处于锁定态时淘汰最早到期的记录并告警，保证新 IP 合法管理员仍可登录。
                    victim_ip = min(
                        self._failures.items(),
                        key=lambda item: item[1].locked_until,
                    )[0]
                    self._failures.pop(victim_ip, None)
                    logger.warning(
                        "登录限速表已满且全部处于锁定态，淘汰最早到期记录以接纳新请求 count={}",
                        self.MAX_TRACKED,
                    )
        state = self._failures.setdefault(client_ip, _FailureState())
        if state.locked_until and state.locked_until <= now:
            state.attempts = 0
            state.locked_until = 0.0
        elif state.attempts and now - state.last_failed_at >= self.LOCK_SECONDS:
            state.attempts = 0
        return state

    def is_rate_limited(self, client_ip: str) -> bool:
        with self._lock:
            now = self._clock()
            state = self._failures.get(client_ip)
            if state is None:
                return False
            if state.locked_until and state.locked_until <= now:
                state.attempts = 0
                state.locked_until = 0.0
            elif state.attempts and now - state.last_failed_at >= self.LOCK_SECONDS:
                state.attempts = 0
            return state.locked_until > now

    def _compute_fingerprint(self, expected_user: str, expected_plain: str, encoded_hash: str) -> bytes:
        key = (expected_user, expected_plain, encoded_hash)
        cached = self._fp_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        digest = self._digest(repr(key))
        self._fp_cache = (key, digest)
        return digest

    def _credential_fingerprint(self) -> bytes:
        return self._compute_fingerprint(
            self._username_provider(),
            self._password_provider(),
            self._password_hash_provider(),
        )

    def _get_async_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        with self._lock:
            semaphore = self._async_semaphores.get(loop)
            if semaphore is None:
                semaphore = asyncio.Semaphore(self.VERIFY_CONCURRENCY)
                self._async_semaphores[loop] = semaphore
            return semaphore

    def prepare_auth_check(self, client_ip: str) -> _AuthSnapshot:
        """阶段 1（短持锁）：检查 IP 限速并读取凭证快照，随即释放全局锁。"""
        with self._lock:
            now = self._clock()
            state = self._get_active_failure(client_ip, now)
            if state.locked_until > now:
                retry_after = max(1, math.ceil(state.locked_until - now))
                raise LoginRateLimitedError("登录尝试过多，请稍后重试", retry_after=retry_after)
            expected_user = self._username_provider()
            expected_plain = self._password_provider()
            encoded_hash = self._password_hash_provider()
            credential_fp = self._compute_fingerprint(expected_user, expected_plain, encoded_hash)
            return _AuthSnapshot(
                expected_user=expected_user,
                expected_plain=expected_plain,
                encoded_hash=encoded_hash,
                credential_fp=credential_fp,
            )

    def _verify_credentials(
        self,
        snapshot: _AuthSnapshot,
        username: str | None,
        password: str,
    ) -> bool:
        """阶段 2（锁外）：执行 Argon2id 或常量时间比较，不因用户名错误提前返回。"""
        supplied = password if isinstance(password, str) else ""
        if snapshot.encoded_hash:
            try:
                valid_password = self._hasher.verify(snapshot.encoded_hash, supplied)
            except (VerificationError, InvalidHashError):
                valid_password = False
        else:
            valid_password = bool(snapshot.expected_plain) and secrets.compare_digest(
                supplied.encode("utf-8"), snapshot.expected_plain.encode("utf-8")
            )
        supplied_user = snapshot.expected_user if username is None else username
        valid_user = secrets.compare_digest(
            supplied_user.encode("utf-8"), snapshot.expected_user.encode("utf-8")
        )
        return bool(valid_password and valid_user)

    def _verify_credentials_limited(
        self,
        snapshot: _AuthSnapshot,
        username: str | None,
        password: str,
    ) -> bool:
        """在同步/异步共用的有界信号量保护下执行阶段 2，限制 Argon2id 内存峰值。"""
        acquired = self._verify_semaphore.acquire(timeout=self.VERIFY_QUEUE_TIMEOUT)
        if not acquired:
            raise LoginRateLimitedError("登录请求过于繁忙，请稍后重试", retry_after=1)
        try:
            return self._verify_credentials(snapshot, username, password)
        finally:
            self._verify_semaphore.release()

    def finalize_auth_check(self, client_ip: str, valid: bool, credential_fp: bytes) -> str:
        """阶段 3（短持锁）：复查限速与凭证指纹，拒绝签发校验期间已改密的旧会话。"""
        with self._lock:
            now = self._clock()
            state = self._get_active_failure(client_ip, now)
            if state.locked_until > now:
                retry_after = max(1, math.ceil(state.locked_until - now))
                raise LoginRateLimitedError("登录尝试过多，请稍后重试", retry_after=retry_after)

            credentials_match = secrets.compare_digest(credential_fp, self._credential_fingerprint())
            if not (valid and credentials_match):
                state.attempts += 1
                state.last_failed_at = now
                if state.attempts >= self.MAX_FAILURES:
                    state.locked_until = now + self.LOCK_SECONDS
                    raise LoginRateLimitedError(
                        "登录尝试过多，请稍后重试",
                        retry_after=self.LOCK_SECONDS,
                    )
                raise AuthenticationError("账号或密码错误，或尚未配置管理员")

            self._failures.pop(client_ip, None)
            self._cleanup_sessions(now)
            if len(self._sessions) >= self.MAX_TRACKED:
                self._sessions.pop(next(iter(self._sessions)))
            token = secrets.token_urlsafe(32)
            minutes = max(1, int(self._session_minutes_provider()))
            self._sessions[self._digest(token)] = (now + minutes * 60, credential_fp)
            return token

    def authenticate(self, password: str, client_ip: str, username: str | None = None) -> str:
        """同步登录校验（兼容既有调用与单测），Argon2id 在锁外有界并发执行。"""
        snapshot = self.prepare_auth_check(client_ip)
        valid = self._verify_credentials_limited(snapshot, username, password)
        return self.finalize_auth_check(client_ip, valid, snapshot.credential_fp)

    async def authenticate_async(
        self,
        password: str,
        client_ip: str,
        username: str | None = None,
    ) -> str:
        """异步登录校验：经事件循环信号量限流后投递专用 argon2 线程池，不阻塞主循环。"""
        snapshot = self.prepare_auth_check(client_ip)
        semaphore = self._get_async_semaphore()
        try:
            await asyncio.wait_for(semaphore.acquire(), timeout=self.VERIFY_QUEUE_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise LoginRateLimitedError("登录请求过于繁忙，请稍后重试", retry_after=1) from exc
        try:
            loop = asyncio.get_running_loop()
            executor = _get_auth_executor()
            valid = await loop.run_in_executor(
                executor,
                self._verify_credentials_limited,
                snapshot,
                username,
                password,
            )
        finally:
            semaphore.release()
        return self.finalize_auth_check(client_ip, valid, snapshot.credential_fp)

    def validate(self, token: str | None) -> bool:
        if not token:
            return False
        digest = self._digest(token)
        with self._lock:
            now = self._clock()
            if now - self._last_session_cleanup >= self.SESSION_CLEANUP_INTERVAL:
                self._cleanup_sessions(now)
            session = self._sessions.get(digest)
            if session is None:
                return False
            if session[0] <= now:
                self._sessions.pop(digest, None)
                return False
            return secrets.compare_digest(session[1], self._credential_fingerprint())

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._sessions.pop(self._digest(token), None)


settings_auth = SettingsAuthService()
