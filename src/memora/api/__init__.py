"""FastAPI 应用装配 — 路由、CORS、后台 worker、静态前端挂载。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from ..config import config
from ..services.container import Services
from ..services.worker import worker_loop
from . import routes

logger = logging.getLogger(__name__)


def create_app(services: Services | None = None) -> FastAPI:
    svc = services or Services()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = asyncio.Event()
        task = asyncio.create_task(worker_loop(svc, stop))
        yield
        stop.set()
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        svc.close()

    app = FastAPI(
        title="Memora",
        version="0.1.0",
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
