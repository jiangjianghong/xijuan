"""受统一鉴权保护的运行时设置 API。"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from model.schemas import ResponseWrapper
from service.model_probe_service import (
    MODEL_PROBE_GROUPS,
    ModelProbeError,
    fetch_model_list,
    resolve_probe_target,
    test_model_connection,
)
from service.settings_auth_service import (
    AuthenticationError,
    LoginRateLimitedError,
    SettingsAuthService,
    settings_auth,
)
from service.settings_service import (
    ConfigConflictError,
    ConfigFieldError,
    ConfigWriteError,
    SettingsService,
    notify_config_swapped,
)
from utils.concurrency import replace_limiters
from utils.config import AppConfig, get_config
from utils.auth_middleware import COOKIE_NAME, client_ip


router = APIRouter(prefix="/settings", tags=["系统设置"])
auth_router = APIRouter(prefix="/auth", tags=["管理员登录"])


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=1024)


class SecretOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["keep", "replace", "clear"]
    value: str | None = None


class SettingsPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_version: str = Field(..., min_length=1)
    changes: dict[str, dict[str, Any]] = Field(default_factory=dict)
    secrets: dict[str, SecretOperation] = Field(default_factory=dict)


class ModelProbeFallbackDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str | None = None
    model: str | None = None
    api_key: SecretOperation | None = None


class ModelListProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: Literal[
        "embedding",
        "extraction",
        "table_name_validation",
        "analysis",
        "agent",
        "agent_helper",
        "rerank",
        "vl_model",
    ]
    base_url: str | None = None
    api_key: SecretOperation = Field(default_factory=lambda: SecretOperation(action="keep"))
    fallback: ModelProbeFallbackDraft | None = None


class ModelTestProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: Literal[
        "embedding",
        "extraction",
        "table_name_validation",
        "analysis",
        "agent",
        "agent_helper",
        "rerank",
        "vl_model",
    ]
    base_url: str | None = None
    model: str | None = None
    api_key: SecretOperation = Field(default_factory=lambda: SecretOperation(action="keep"))
    extra_params: dict[str, Any] | None = None
    fallback: ModelProbeFallbackDraft | None = None


def get_settings_service() -> SettingsService:
    return SettingsService()


def get_settings_auth() -> SettingsAuthService:
    return settings_auth


def _client_ip(request: Request) -> str:
    return client_ip(request)


def require_settings_session(
    request: Request,
    settings_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
    auth: SettingsAuthService = Depends(get_settings_auth),
) -> str:
    # 身份只取自统一中间件，不接受调用方请求头自行声明身份。
    identity = getattr(request.state, "auth_identity", None)
    if isinstance(identity, str) and identity.startswith(("key:", "ip:")):
        return identity
    if not auth.validate(settings_session):
        raise HTTPException(status_code=401, detail="设置会话已过期，请重新登录")
    return settings_session or ""


@auth_router.post("/login", response_model=ResponseWrapper)
@router.post("/login", response_model=ResponseWrapper, deprecated=True)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    auth: SettingsAuthService = Depends(get_settings_auth),
):
    try:
        token = await auth.authenticate_async(payload.password, _client_ip(request), payload.username)
    except LoginRateLimitedError as exc:
        retry_after = exc.retry_after if getattr(exc, "retry_after", None) else auth.LOCK_SECONDS
        raise HTTPException(
            status_code=429,
            detail=str(exc),
            headers={"Retry-After": str(retry_after)},
        ) from exc
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    cfg = get_config().settings
    auth.revoke(request.cookies.get(COOKIE_NAME))
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=max(1, cfg.session_minutes) * 60,
        httponly=True,
        secure=cfg.secure_cookie,
        samesite="strict",
        path="/",
    )
    return ResponseWrapper(message="登录成功", data={"authenticated": True})


@auth_router.get("/session", response_model=ResponseWrapper)
@router.get("/session", response_model=ResponseWrapper, deprecated=True)
async def session_status(
    settings_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
    auth: SettingsAuthService = Depends(get_settings_auth),
):
    return ResponseWrapper(data={"authenticated": auth.validate(settings_session)})


@router.get("/config", response_model=ResponseWrapper)
async def read_config(
    _: str = Depends(require_settings_session),
    service: SettingsService = Depends(get_settings_service),
):
    try:
        data = await asyncio.to_thread(service.read_public_config)
        return ResponseWrapper(data=data)
    except (ConfigFieldError, ConfigWriteError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.patch("/config", response_model=ResponseWrapper)
async def update_config(
    payload: SettingsPatchRequest,
    _: str = Depends(require_settings_session),
    service: SettingsService = Depends(get_settings_service),
):
    secret_payload = {
        path: operation.model_dump(exclude_none=True)
        for path, operation in payload.secrets.items()
    }
    persist_task = asyncio.create_task(
        asyncio.to_thread(
            service.persist_config_update,
            base_version=payload.base_version,
            changes=payload.changes,
            secrets=secret_payload,
        )
    )
    try:
        try:
            new_cfg, new_limits, data = await asyncio.shield(persist_task)
        except asyncio.CancelledError:
            # 线程中的落盘无法中途撤回；完成后回到主循环同步限流器与订阅者，防止快照撕裂。
            def _sync_after_cancel(
                done_task: asyncio.Task[tuple[AppConfig, dict[str, int], dict[str, Any]]],
            ) -> None:
                if done_task.cancelled():
                    return
                exc = done_task.exception()
                if exc is not None:
                    logger.warning("已取消的配置更新在后台线程失败: {}", exc)
                    return
                cancelled_cfg, cancelled_limits, _ = done_task.result()
                if get_config() is cancelled_cfg:
                    replace_limiters(cancelled_limits)
                    notify_config_swapped(cancelled_cfg)

            persist_task.add_done_callback(_sync_after_cancel)
            raise
    except ConfigConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ConfigFieldError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConfigWriteError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    replace_limiters(new_limits)
    notify_config_swapped(new_cfg)
    return ResponseWrapper(message="配置已保存并即时生效", data=data)


@router.post("/models/list", response_model=ResponseWrapper)
async def list_provider_models(
    payload: ModelListProbeRequest,
    _: str = Depends(require_settings_session),
):
    """使用当前草稿或已保存配置向 `{base_url}/models` 拉取可选模型列表。"""
    fb = payload.fallback
    try:
        target = resolve_probe_target(
            group=payload.group,
            base_url=payload.base_url,
            api_key_action=payload.api_key.action,
            api_key_value=payload.api_key.value,
            fallback_base_url=fb.base_url if fb else None,
            fallback_api_key_action=fb.api_key.action if (fb and fb.api_key) else None,
            fallback_api_key_value=fb.api_key.value if (fb and fb.api_key) else None,
            require_model=False,
        )
    except ModelProbeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = await fetch_model_list(target)
    return ResponseWrapper(data=result)


@router.post("/models/test", response_model=ResponseWrapper)
async def test_provider_model(
    payload: ModelTestProbeRequest,
    _: str = Depends(require_settings_session),
):
    """按分组真实协议（Chat / VL / Embedding / Rerank）测试当前草稿连通性与参数可用性。"""
    fb = payload.fallback
    try:
        target = resolve_probe_target(
            group=payload.group,
            base_url=payload.base_url,
            model=payload.model,
            api_key_action=payload.api_key.action,
            api_key_value=payload.api_key.value,
            extra_params=payload.extra_params,
            fallback_base_url=fb.base_url if fb else None,
            fallback_model=fb.model if fb else None,
            fallback_api_key_action=fb.api_key.action if (fb and fb.api_key) else None,
            fallback_api_key_value=fb.api_key.value if (fb and fb.api_key) else None,
            require_model=True,
        )
    except ModelProbeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = await test_model_connection(target)
    return ResponseWrapper(data=result)


@auth_router.post("/logout", response_model=ResponseWrapper)
@router.post("/logout", response_model=ResponseWrapper, deprecated=True)
async def logout(
    response: Response,
    settings_session: str | None = Cookie(default=None, alias=COOKIE_NAME),
    auth: SettingsAuthService = Depends(get_settings_auth),
):
    auth.revoke(settings_session)
    response.delete_cookie(key=COOKIE_NAME, path="/", samesite="strict")
    response.delete_cookie(key="settings_session", path="/settings", samesite="strict")
    return ResponseWrapper(message="已退出登录", data={"authenticated": False})
