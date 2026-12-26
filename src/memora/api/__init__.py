"""FastAPI 应用装配 — 路由、CORS、后台 worker、静态前端挂载。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..bot.qq_bot import QQBotRunner
from ..config import config
from ..core.logmask import install_mask_filter
from ..services.container import Services
from ..services.worker import worker_loop
from . import routes

logger = logging.getLogger(__name__)


def create_app(services: Services | None = None) -> FastAPI:
    svc = services or Services()
    # 日志脱敏（v0.5.0）：模块导入期先装一次；lifespan 启动时再装
    # 一次（幂等），覆盖 uvicorn.run 之后才创建的处理器。
    install_mask_filter()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        install_mask_filter()
        stop = asyncio.Event()
        task = asyncio.create_task(worker_loop(svc, stop))
        # QQ 机器人：按持久化配置自动启动（独立守护线程，不阻塞）
        qq_runner = QQBotRunner(svc)
        app.state.qq_runner = qq_runner
        try:
            qq_runner.start()
        except Exception:
            logger.exception("QQ 机器人启动失败")
        yield
        stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        qq_runner.stop()  # 先停机器人线程，再关数据库
        svc.close()

    app = FastAPI(
        title="Memora",
        version=__version__,
        description="聊天陪伴式 AI 工具：长期记忆 + 动态人格 + 用户可控",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173", "http://127.0.0.1:5173",
            "tauri://localhost", "http://tauri.localhost",
        ],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.services = svc
    app.state.qq_runner = None  # lifespan 中替换为真实 QQBotRunner
    app.include_router(routes.router)

    # 静态前端（apps/memora 构建后自动挂载，实现单端口部署）
    # 打包（PyInstaller）后前端位于 _MEIPASS/memora_web 或 exe 同级目录
    import sys as _sys
    candidates: list = []
    if getattr(_sys, "frozen", False):
        meipass = getattr(_sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / "memora_web")
        candidates.append(Path(_sys.executable).parent / "memora_web")
    candidates.append(config.project_root / "apps" / "memora" / "dist")
    dist = next((c for c in candidates if (c / "index.html").exists()), None)
    if dist:
        app.mount("/", StaticFiles(directory=str(dist), html=True),
                  name="static")
    return app


app = create_app()
