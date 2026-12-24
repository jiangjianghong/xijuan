"""统一鉴权：所有接口接受管理员会话、有效 API Key 或 IP 白名单。"""

from __future__ import annotations

import hashlib
import ipaddress
import secrets
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone

from loguru import logger
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from service.settings_auth_service import settings_auth
from utils.auth_config import APIKeyEntry, AccessControlConfig, normalize_origin
from utils.auth_context import request_identity
from utils.config import get_config

COOKIE_NAME = "xijuan_session"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class _CompiledNetworks:
    """预编译网段索引：按前缀掩码分组实现高速精确匹配，同时保留 tuple 只读语义。"""

    __slots__ = ("networks", "_v4_groups", "_v6_groups")

    def __init__(self, networks: tuple[IPNetwork, ...]) -> None:
        self.networks = networks
        v4: dict[int, set[int]] = {}
        v6: dict[int, set[int]] = {}
        for net in networks:
            mask = int(net.netmask)
            addr = int(net.network_address)
            target = v4 if net.version == 4 else v6
            target.setdefault(mask, set()).add(addr)
        self._v4_groups = tuple((mask, frozenset(addrs)) for mask, addrs in v4.items())
        self._v6_groups = tuple((mask, frozenset(addrs)) for mask, addrs in v6.items())

    def __contains__(self, parsed: object) -> bool:
        if isinstance(parsed, ipaddress.IPv4Address):
            addr_int = int(parsed)
            return any((addr_int & mask) in addrs for mask, addrs in self._v4_groups)
        if isinstance(parsed, ipaddress.IPv6Address):
            addr_int = int(parsed)
            return any((addr_int & mask) in addrs for mask, addrs in self._v6_groups)
        return False

    def __iter__(self):
        return iter(self.networks)

    def __len__(self) -> int:
        return len(self.networks)

    def __bool__(self) -> bool:
        return bool(self.networks)


@dataclass(frozen=True)
class CompiledAccessControl:
    """访问控制预编译索引；API Key 仅建哈希映射，enabled/expires_at 仍动态判定。"""

    trusted_proxies: _CompiledNetworks
    ip_allowlist: _CompiledNetworks
    api_keys_by_hash: dict[str, APIKeyEntry]


_compiled_cache: tuple[weakref.ReferenceType[AccessControlConfig], tuple, CompiledAccessControl] | None = None


def _compile_networks(raw_networks) -> _CompiledNetworks:
    return _CompiledNetworks(tuple(ipaddress.ip_network(net) for net in raw_networks))


def _compile_access_control(ac: AccessControlConfig) -> CompiledAccessControl:
    api_keys_by_hash: dict[str, APIKeyEntry] = {}
    for entry in ac.api_keys:
        api_keys_by_hash.setdefault(entry.key_hash, entry)
    return CompiledAccessControl(
        trusted_proxies=_compile_networks(ac.trusted_proxies),
        ip_allowlist=_compile_networks(entry.network for entry in ac.ip_allowlist if entry.enabled),
        api_keys_by_hash=api_keys_by_hash,
    )


def get_compiled_access_control(access_control: AccessControlConfig | None = None) -> CompiledAccessControl:
    """获取当前配置快照对应的预编译索引，使用弱引用对象身份 + 内容签名防撞号与原地修改。"""
    global _compiled_cache
    ac = get_config().access_control if access_control is None else access_control
    signature = (
        tuple(ac.trusted_proxies),
        tuple((entry.network, entry.enabled) for entry in ac.ip_allowlist),
        tuple((entry.key_hash, entry.id) for entry in ac.api_keys),
    )
    cached = _compiled_cache
    if cached is not None:
        cached_ref, cached_sig, cached_compiled = cached
        if cached_ref() is ac and cached_sig == signature:
            return cached_compiled
    compiled = _compile_access_control(ac)
    try:
        ref = weakref.ref(ac)
    except TypeError:
        return compiled
    _compiled_cache = (ref, signature, compiled)
    return compiled


def _address(value: str):
    try:
        address = ipaddress.ip_address(value)
        return getattr(address, "ipv4_mapped", None) or address
    except ValueError:
        return None


def in_networks(address: str, networks) -> bool:
    parsed = _address(address)
    if parsed is None:
        return False
    if isinstance(networks, _CompiledNetworks):
        return parsed in networks
    return any(
        parsed in (
            net if isinstance(net, (ipaddress.IPv4Network, ipaddress.IPv6Network))
            else ipaddress.ip_network(net)
        )
        for net in networks
    )


def client_ip(request: Request, *, compiled: CompiledAccessControl | None = None) -> str:
    peer = request.client.host if request.client else "unknown"
    trusted = (compiled or get_compiled_access_control()).trusted_proxies
    if not in_networks(peer, trusted):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    if not forwarded or len(forwarded) > 2048:
        # 可信代理缺失/截断来源信息时不能回退代理自身 IP，否则可能命中内网白名单。
        return "unknown"
    chain = [part.strip() for part in forwarded.split(",")]
    if any(_address(part) is None for part in chain):
        return "unknown"
    # 从直连代理向外剥离，只接受第一个不可信节点；不接受客户端伪造的最左端。
    for candidate in reversed(chain):
        peer = candidate
        if not in_networks(peer, trusted):
            break
    return peer


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    if origin is None:
        return True
    try:
        origin = normalize_origin(origin)
    except ValueError:
        return False
    # 外部入口只通过来源检查；后续登录、CSRF 请求头和接口权限仍照常验证。
    if origin in get_config().access_control.allowed_origins:
        return True
    scheme = request.url.scheme
    peer = request.client.host if request.client else "unknown"
    if in_networks(peer, get_compiled_access_control().trusted_proxies):
        forwarded = request.headers.get("x-forwarded-proto")
        if forwarded in {"http", "https"}:
            scheme = forwarded
    try:
        expected_origin = normalize_origin(f"{scheme}://{request.headers.get('host', '')}")
    except ValueError:
        return False
    return origin == expected_origin


def _log_login_origin_rejection(request: Request) -> None:
    """只记录排查代理所需的来源信息，不记录凭证、请求体或完整请求头。"""
    def endpoint(value: str | None) -> str:
        if value is None:
            return "<缺失>"
        try:
            return normalize_origin(value)[:256]
        except ValueError:
            return "<无效来源>"

    peer = request.client.host if request.client else "unknown"
    forwarded_proto = request.headers.get("x-forwarded-proto")
    fetch_site = request.headers.get("sec-fetch-site")
    logger.warning(
        "登录来源校验拒绝 origin={} host_origin={} transport_scheme={} "
        "forwarded_proto={} fetch_site={} peer={} trusted_proxy={}",
        endpoint(request.headers.get("origin")),
        endpoint(f"{request.url.scheme}://{request.headers.get('host', '')}"),
        request.url.scheme,
        forwarded_proto if forwarded_proto in {None, "http", "https"} else "<无效协议>",
        fetch_site if fetch_site in {None, "same-origin", "same-site", "cross-site", "none"} else "<无效标记>",
        str(_address(peer) or "unknown"),
        in_networks(peer, get_compiled_access_control().trusted_proxies),
    )


def api_key_identity(header: str | None, *, compiled: CompiledAccessControl | None = None) -> str | None:
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.startswith("xj_") or len(token) > 256:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    entry = (compiled or get_compiled_access_control()).api_keys_by_hash.get(digest)
    if entry is None:
        return None
    # 命中哈希索引后再做常量时间复核，并动态判定启用状态与过期时间。
    if not secrets.compare_digest(entry.key_hash, digest):
        return None
    if not entry.enabled:
        return None
    if entry.expires_at is not None and entry.expires_at <= datetime.now(timezone.utc):
        return None
    return entry.id


class AuthMiddleware:
    """使用纯 ASGI 中间件，不读取请求体、不缓冲上传或 SSE。"""

    def __init__(self, app, auth=None):
        self.app = app
        self.auth = auth or settings_auth

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        # ASGI path 已经解码；不能再经 URL 解析，否则 %23/%3F 会截断授权路径。
        path = scope["path"]
        canonical = path.rstrip("/") or "/"
        method = request.method

        async def respond(response):
            response.headers["Cache-Control"] = "no-store"
            await response(scope, receive, send)

        # Uvicorn 的外层 ProxyHeadersMiddleware 会把原始对端覆写为 (转发 IP, 0)。
        # 原始地址丢失后无法判断可信代理，必须拒绝，不能再拿覆写后的 IP 匹配白名单。
        if request.client and request.client.port == 0 and request.headers.get("x-forwarded-for"):
            await respond(JSONResponse({"detail": "代理配置冲突，请使用 --no-proxy-headers 启动服务"}, status_code=503))
            return

        origin_allowed = same_origin(request)
        cross_site_entry = (method == "GET" and canonical in {"/", "/ui", "/ui/index.html", "/ui/login", "/ui/login.html"}
                            and request.headers.get("sec-fetch-mode") == "navigate"
                            and request.headers.get("sec-fetch-dest") == "document")
        if not origin_allowed and cross_site_entry and canonical != "/ui/login":
            await respond(RedirectResponse("/ui/login", status_code=303))
            return
        if not origin_allowed and not cross_site_entry:
            if method == "POST" and canonical in {"/auth/login", "/settings/login"}:
                _log_login_origin_rejection(request)
            await respond(JSONResponse({"detail": "不允许跨站访问"}, status_code=403))
            return

        is_login = canonical in {"/auth/login", "/settings/login"} and method == "POST"
        public = ((canonical in {"/health", "/auth/session", "/settings/session", "/ui/login", "/ui/login.html", "/favicon.ico", "/ui/favicon.svg"}
                   and method in {"GET", "HEAD"})
                  or (any(path.startswith(prefix) for prefix in ("/ui/css/", "/ui/js/", "/ui/vendor/"))
                      and method in {"GET", "HEAD"} and ".." not in path and "\\" not in path))
        if is_login:
            if request.headers.get("x-requested-with") != "XMLHttpRequest":
                await respond(JSONResponse({"detail": "登录请求缺少安全请求头"}, status_code=403))
                return
            public = True

        identity = None
        if not public:
            authenticated = self.auth.validate(request.cookies.get(COOKIE_NAME))
            if authenticated:
                identity = "admin"
                if method not in SAFE_METHODS and request.headers.get("x-requested-with") != "XMLHttpRequest":
                    await respond(JSONResponse({"detail": "请求缺少安全请求头，请刷新页面"}, status_code=403))
                    return
            else:
                compiled = get_compiled_access_control()
                key_id = api_key_identity(request.headers.get("authorization"), compiled=compiled)
                if key_id:
                    identity = f"key:{key_id}"
                else:
                    ip = client_ip(request, compiled=compiled)
                    if in_networks(ip, compiled.ip_allowlist):
                        identity = f"ip:{ip}"
                    else:
                        if path == "/" or path.startswith("/ui"):
                            await respond(RedirectResponse("/ui/login", status_code=303))
                        else:
                            await respond(JSONResponse(
                                {"detail": "请登录或提供有效 API Key"},
                                status_code=401, headers={"WWW-Authenticate": "Bearer"},
                            ))
                        return
        scope.setdefault("state", {})["auth_identity"] = identity

        async def secured_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                # 仅在响应头尚未设置 cache-control 时补 no-store，保留附件私有缓存与 SSE no-cache。
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", b"no-store"))
                headers.extend([(b"x-content-type-options", b"nosniff"),
                                (b"x-frame-options", b"DENY"), (b"referrer-policy", b"same-origin")])
                message = {**message, "headers": headers}
            await send(message)

        token = request_identity.set(identity)
        try:
            await self.app(scope, receive, secured_send)
        finally:
            request_identity.reset(token)
