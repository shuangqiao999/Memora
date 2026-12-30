"""FastAPI 应用装配 — 路由、CORS、本地 token 鉴权、后台 worker、静态前端。"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..bot.qq_bot import QQBotRunner
from ..config import config
from ..core.logmask import install_mask_filter
from ..services.container import Services
from ..services.worker import worker_loop
from . import routes

logger = logging.getLogger(__name__)


def _auth_required() -> bool:
    """是否强制本地 token 鉴权（动态读取，便于测试 monkeypatch）。

    桌面模式：Rust 壳启动后端时设 MEMORA_DESKTOP=1；
    冻结模式：PyInstaller 打包的 memora-backend.exe（sys.frozen）。
    其余（开发：uvicorn + vite 代理 / 命令行直跑）豁免。
    """
    return (os.environ.get("MEMORA_DESKTOP") == "1"
            or getattr(sys, "frozen", False))


# 鉴权豁免的只读端点（精确匹配，v0.17.1）：桌面壳 Rust 侧轮询托盘通知 /
# 宠物窗口 / 耳语状态用，只含时间戳与布尔、无任何用户数据。旧实现用
# startswith 前缀匹配，未来若新增 /api/v1/health-xxx 等相近路由会被静默
# 豁免；改为精确集合，尾斜杠归一后比对。
_AUTH_EXEMPT_EXACT = frozenset({
    "/api/v1/health",
    "/api/v1/proactive/last",
    "/api/v1/pet/state",
    "/api/v1/whisper/state",
})


class _AuthMiddleware:
    """纯 ASGI 本地 token 鉴权中间件（v0.8.0）。

    不用 BaseHTTPMiddleware：避免包装 StreamingResponse 影响 SSE 聊天流。
    """

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            # 尾斜杠归一后与精确豁免集合比对（见 _AUTH_EXEMPT_EXACT）：
            # 前缀匹配会放行相近的新路由，精确匹配更安全。
            norm = path.rstrip("/") or "/"
            if (path.startswith("/api/v1/")
                    and norm not in _AUTH_EXEMPT_EXACT
                    and _auth_required()):
                headers = {k.lower(): v
                           for k, v in (scope.get("headers") or [])}
                sent = headers.get(b"x-memora-token", b"").decode("latin-1")
                # v0.17.6（A-L9）：常时比较（纵深防御——本地回环时序攻击
                # 实际不可行，但消除短路比较）；两侧编码为字节比较，
                # 非 ASCII 请求头不会引发 TypeError（compare_digest 的
                # str 形态仅接受 ASCII）。
                if not hmac.compare_digest(sent.encode("utf-8"),
                                           self.token.encode("utf-8")):
                    body = ('{"detail":"未授权的本地请求"}').encode()
                    await send({
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type",
                             b"application/json; charset=utf-8"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    })
                    await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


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
        # 主动关心的 QQ 投递通道（proactive_service 经此推送；
        # 机器人不在线时 push_message 自行返回 False，无需判活）
        svc.qq_bot_push = qq_runner.push_message
        try:
            qq_runner.start()
        except Exception:
            logger.exception("QQ 机器人启动失败")
        yield
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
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

    # ── 本地 API token 鉴权（v0.8.0，成熟度审查 P2.7）──
    # 桌面模式（Rust 壳设 MEMORA_DESKTOP=1）或 PyInstaller 冻结运行时，
    # /api/v1/* 强制 X-Memora-Token 头；开发模式（uvicorn + vite 代理）
    # 豁免。token 启动时随机生成、不落盘；前端由注入的 index.html 携带。
    app.state.auth_token = secrets.token_urlsafe(32)
    # 先加鉴权、后加 CORS：CORS 成为最外层，OPTIONS 预检由其直接应答
    app.add_middleware(_AuthMiddleware, token=app.state.auth_token)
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
    # v0.17.0：耳语「发送完成」通知时间戳（0 = 无）；耳语页 POST
    # /whisper/done 打点，Rust 壳轮询 /whisper/state 读后即清
    app.state.whisper_sent_at = 0.0
    app.include_router(routes.router)

    # 静态前端（apps/memora 构建后自动挂载，实现单端口部署）
    # 打包（PyInstaller）后前端位于 _MEIPASS/memora_web 或 exe 同级目录
    candidates: list = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / "memora_web")
        candidates.append(Path(sys.executable).parent / "memora_web")
    candidates.append(config.project_root / "apps" / "memora" / "dist")
    dist = next((c for c in candidates if (c / "index.html").exists()), None)
    if dist:
        # 根路径自定义路由：注入本地 token 后返回 index.html
        # （必须在 StaticFiles mount 之前注册，否则被 mount 遮蔽）。
        # 其余静态资源（assets/* 等）仍走 mount 原样服务。
        index_html = (dist / "index.html").read_bytes().decode("utf-8")
        inject = (f'<script>window.__MEMORA_TOKEN__='
                  f'"{app.state.auth_token}";</script>')
        head_m = re.search(r"<head[^>]*>", index_html)
        if head_m:
            index_html = (index_html[:head_m.end()] + inject
                          + index_html[head_m.end():])
        else:
            index_html = inject + index_html

        @app.get("/")
        async def index() -> HTMLResponse:
            return HTMLResponse(index_html)

        # v0.17.0：耳语小窗页面（全局快捷键唤起的速记窗口）。与 "/"
        # 同一 token 注入机制——耳语窗由后端承载（与 API 同源 + 携带
        # token），页面复用聊天流。旧前端产物无 whisper.html 时不
        # 注册该路由（Rust 壳打开会见到 404，升级重装即恢复）。
        whisper_html_path = dist / "whisper.html"
        if whisper_html_path.exists():
            whisper_html = whisper_html_path.read_bytes().decode("utf-8")
            head_m = re.search(r"<head[^>]*>", whisper_html)
            if head_m:
                whisper_html = (whisper_html[:head_m.end()] + inject
                                + whisper_html[head_m.end():])
            else:
                whisper_html = inject + whisper_html

            @app.get("/whisper")
            async def whisper() -> HTMLResponse:
                return HTMLResponse(whisper_html)

        app.mount("/", StaticFiles(directory=str(dist), html=True),
                  name="static")
    return app


app = create_app()
