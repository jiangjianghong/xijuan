"""程序入口：FastAPI + uvicorn。"""

from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger

from blue_print import register_routers
from model.database import get_engine
from service.init_service import run_init
from service.agent_conversation_retention_service import agent_conversation_retention_loop
from service.lease_service import lease_reaper_loop
from service.mineru_poller import mineru_poller_loop
from service.retention_service import retention_loop
from service.runtime_monitor_service import sampler_loop
from service.settings_auth_service import shutdown_auth_executor
from utils.config import get_config
from utils.callback import drain_callback_queue
from utils.concurrency import bind_main_loop
from utils.http_pool import close_http_pools, init_http_pools
from utils.pdf_process_pool import shutdown_pdf_pool
from utils.auth_middleware import AuthMiddleware
from service.access_control_service import AccessControlService
from utils.openapi_enrich import enrich, get_version
from xijuan_agent.router import shutdown_background_title_tasks

import logs  # noqa: F401  初始化日志配置
from logs import log_context


def _log_startup_banner() -> None:
    """打印启动标识，方便从终端和日志页确认当前服务。"""
    cfg = get_config().server
    lines = (
        "============================================================",
        "  XIJUAN AI / 析卷 AI",
        "  PDF 文档解析、字段抽取与逻辑分析平台",
        "  pipeline: parsing -> tableing -> chunking -> embedding -> extracting -> analyzing",
        f"  ui: http://{cfg.host}:{cfg.port}/ui    api docs: http://{cfg.host}:{cfg.port}/docs",
        "============================================================",
    )
    for line in lines:
        logger.info(line)


def _on_background_task_done(task: asyncio.Task) -> None:
    """记录常驻后台任务的意外终止异常，避免异常静默丢失。"""
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        logger.warning("后台任务异常退出: task={}, error={}", task.get_name(), exc)


async def _close_milvus_safely() -> None:
    """兼容关闭 Milvus 客户端：优先调用模块级 close_milvus_client，否则安全断开已有单例连接。"""
    import utils.milvus_client as milvus_mod

    close_fn = getattr(milvus_mod, "close_milvus_client", None)
    if callable(close_fn):
        res = close_fn()
        if inspect.isawaitable(res):
            await res
        return

    client = getattr(milvus_mod, "_singleton", None)
    if client is None:
        return

    client_close = getattr(client, "close", None)
    if callable(client_close):
        res = client_close()
        if inspect.isawaitable(res):
            await res
        milvus_mod._singleton = None
        return

    from pymilvus import connections

    await asyncio.to_thread(connections.disconnect, "default")
    milvus_mod._singleton = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动时初始化，关闭时清理。"""
    bind_main_loop(asyncio.get_running_loop())
    init_http_pools()
    await asyncio.to_thread(AccessControlService().migrate_admin_password)
    with log_context(type_id="system", file_id="startup"):
        _log_startup_banner()
        await run_init()
    # 后台 PDF 保留清理:周期扫描 uploads,按总量/时间清理(配置全关时循环内快速空转)
    cleanup_task = asyncio.create_task(retention_loop(), name="pdf-retention-loop")
    agent_cleanup_task = asyncio.create_task(
        agent_conversation_retention_loop(),
        name="agent-conversation-retention-loop",
    )
    # 并发水位按秒采样,供运行台展示历史曲线(纯内存,重启清零)
    sampler_task = asyncio.create_task(sampler_loop(), name="runtime-monitor-sampler")
    # Bug 13 阶段 1：后台租约回收巡检（仅回收过期/无租约异常行，不删上游数据）
    lease_reaper_task = asyncio.create_task(
        lease_reaper_loop(),
        name="lease-reaper-loop",
    )
    # Bug 25 阶段 1：MinerU 异步任务轻量后台轮询器
    mineru_poller_task = asyncio.create_task(
        mineru_poller_loop(),
        name="mineru-async-poller",
    )
    background_tasks = (
        cleanup_task,
        agent_cleanup_task,
        sampler_task,
        lease_reaper_task,
        mineru_poller_task,
    )
    for task in background_tasks:
        task.add_done_callback(_on_background_task_done)
    try:
        yield
    finally:
        for task in background_tasks:
            task.cancel()
        if background_tasks:
            done, pending = await asyncio.wait(background_tasks, timeout=10.0)
            for task in done:
                if task.cancelled():
                    continue
                try:
                    exc = task.exception()
                except asyncio.CancelledError:
                    continue
                if exc is not None:
                    logger.warning("后台任务关闭异常: task={}, error={}", task.get_name(), exc)
            if pending:
                pending_names = ", ".join(task.get_name() for task in pending)
                logger.warning("后台任务在 10s 关闭超时内未退出: {}", pending_names)
        try:
            await shutdown_background_title_tasks(timeout=2.0)
        except Exception as exc:
            logger.warning("关闭智能体后台标题任务异常: {}", exc)
        try:
            shutdown_pdf_pool()
        except Exception as exc:
            logger.warning("关闭 PyMuPDF 进程池异常: {}", exc)
        try:
            await drain_callback_queue(timeout=5.0)
        except Exception as exc:
            logger.warning("排空回调队列异常: {}", exc)
        try:
            await close_http_pools()
        except Exception as exc:
            logger.warning("关闭 HTTP 连接池异常: {}", exc)
        finally:
            try:
                await _close_milvus_safely()
            except Exception as exc:
                logger.warning("关闭 Milvus 客户端异常: {}", exc)
            finally:
                try:
                    await get_engine().dispose()
                except Exception as exc:
                    logger.warning("释放数据库引擎异常: {}", exc)
                finally:
                    try:
                        shutdown_auth_executor()
                    except Exception as exc:
                        logger.warning("关闭认证线程池异常: {}", exc)
                    finally:
                        complete_res = logger.complete()
                        if inspect.isawaitable(complete_res):
                            await complete_res


app = FastAPI(title="析卷 AI", version=get_version(), lifespan=lifespan)

app.add_middleware(AuthMiddleware)

register_routers(app)


def _custom_openapi():
    """活的 /docs 与导出的 docs/openapi.json 同源：原生 schema + 共享 enrich 富化，消除版本/内容三方漂移。"""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    app.openapi_schema = enrich(schema)
    return app.openapi_schema


app.openapi = _custom_openapi

# 登录入口必须先于静态目录注册，公开地址不暴露文件扩展名。
@app.api_route("/ui/login", methods=["GET", "HEAD"], include_in_schema=False)
async def login_page():
    return FileResponse(Path(__file__).resolve().parent / "ui" / "login.html")


@app.api_route("/ui/login/", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/ui/login.html", methods=["GET", "HEAD"], include_in_schema=False)
async def legacy_login_page():
    return RedirectResponse("/ui/login", status_code=303)


# 挂载静态文件服务
app.mount("/ui", StaticFiles(directory="ui", html=True), name="ui")


@app.get("/health", include_in_schema=False)
async def health():
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
async def index():
    return RedirectResponse("/ui/")


@app.get("/favicon.ico", include_in_schema=False)
async def _favicon():
    return RedirectResponse(url="/ui/favicon.svg")


if __name__ == "__main__":
    cfg = get_config().server
    # 直接传入 app 对象消除双倍导入；原始对端地址由鉴权中间件按 trusted_proxies 自行处理。
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        proxy_headers=False,
        limit_concurrency=cfg.limit_concurrency,
        timeout_keep_alive=cfg.timeout_keep_alive,
        timeout_graceful_shutdown=cfg.timeout_graceful_shutdown,
    )
