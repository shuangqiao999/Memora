"""QQ 机器人 — 接入 QQ 开放平台官方机器人（qq-botpy，WebSocket 长连接）。

设计要点：
- 独立守护线程 + 独立事件循环运行 ``client.run()``（阻塞式 API）。
  SQLite 连接为 check_same_thread=False + WAL 短事务，跨线程访问安全。
- 会话映射确定化：群聊 ``qqg_``+sha1(group_openid)、私聊 ``qqc_``+sha1(user_openid)，
  同一用户/群始终复用同一会话，长期记忆与上下文得以延续。
- 回复 = 聚合 ``Orchestrator.chat()`` 的 SSE 事件为完整文本，分片发送
  （QQ 单条消息长度有限制；人格/记忆/安全策略与桌面端完全共用）。
- 凭据与开关持久化在 ``data/memora_config.json`` 的 ``qq_bot`` 键。
- botpy 延迟导入：依赖缺失只影响 QQ 机器人功能，不影响主程序。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from ..core.providers import _load_raw, _save_raw

logger = logging.getLogger(__name__)

# QQ 单条消息内容上限未官方公布，保守按 1500 字分片
_MAX_CHUNK = 1500
# 分片消息之间的间隔（秒），避免触发平台频控
_CHUNK_INTERVAL = 0.6
# 单轮回复生成上限（秒）：超时取消生成并回复提示
_REPLY_TIMEOUT = 180
# 消息去重窗口（平台可能重发同一事件，防止重复回复）
_SEEN_LIMIT = 256


@dataclass
class QQBotSettings:
    """QQ 开放平台机器人凭据（memora_config.json 的 "qq_bot" 键）。"""

    app_id: str = ""
    app_secret: str = ""
    enabled: bool = False

    def is_configured(self) -> bool:
        return bool(self.app_id.strip() and self.app_secret.strip())

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data) -> "QQBotSettings":
        data = data if isinstance(data, dict) else {}
        return cls(
            app_id=str(data.get("app_id", "")),
            app_secret=str(data.get("app_secret", "")),
            enabled=bool(data.get("enabled", False)),
        )


def load_qq_settings(data_dir: str | Path) -> QQBotSettings:
    return QQBotSettings.from_dict(_load_raw(data_dir).get("qq_bot"))


def save_qq_settings(data_dir: str | Path, s: QQBotSettings) -> None:
    # 合并写入：保留文件中聊天模型 / embedding 等其他键
    raw = _load_raw(data_dir)
    raw["qq_bot"] = s.to_dict()
    _save_raw(data_dir, raw)


def session_id_for_group(group_openid: str) -> str:
    """群聊会话 ID：同一群确定性映射到同一会话。"""
    digest = hashlib.sha1(f"group:{group_openid}".encode("utf-8")).hexdigest()
    return "qqg_" + digest[:16]


def session_id_for_user(user_openid: str) -> str:
    """私聊会话 ID：同一用户确定性映射到同一会话。"""
    digest = hashlib.sha1(f"user:{user_openid}".encode("utf-8")).hexdigest()
    return "qqc_" + digest[:16]


def split_chunks(text: str, size: int = _MAX_CHUNK) -> list[str]:
    """把长回复切成不超过 size 字的分片（优先在换行处断开）。"""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= size:
            chunks.append(text)
            break
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:  # 换行太靠前则硬切，避免产生过短分片
            cut = size
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    return [c for c in chunks if c]


async def verify_credentials(app_id: str, app_secret: str) -> tuple[bool, str]:
    """到 QQ 开放平台校验凭据（换取 access_token，不发送任何消息）。"""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                "https://bots.qq.com/app/getAppAccessToken",
                json={"appId": app_id, "appSecret": app_secret})
    except Exception as e:  # noqa: BLE001
        return False, f"请求 QQ 开放平台失败：{e}"
    if resp.status_code != 200:
        return False, f"QQ 开放平台返回 HTTP {resp.status_code}：{resp.text[:150]}"
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return False, f"QQ 开放平台响应不是 JSON：{resp.text[:150]}"
    if data.get("access_token"):
        return True, "凭据有效，机器人可以登录"
    return False, f"QQ 开放平台返回异常：{json.dumps(data, ensure_ascii=False)[:150]}"


def _make_client(runner: "QQBotRunner"):
    """构造 botpy Client 子类实例（延迟导入 botpy；依赖缺失抛 ImportError）。"""
    import botpy

    class MemoraBot(botpy.Client):
        def __init__(self) -> None:
            super().__init__(
                intents=botpy.Intents(public_messages=True, direct_message=True),
                # 不在工作目录落盘 botpy.log（Memora 有自己的日志体系）
                ext_handlers=False,
            )

        async def on_group_at_message_create(self, message) -> None:
            await runner.handle_group_message(message)

        async def on_c2c_message_create(self, message) -> None:
            await runner.handle_c2c_message(message)

    return MemoraBot()


def _close_loop_quietly(loop: asyncio.AbstractEventLoop) -> None:
    """取消残留任务、关闭异步生成器并关闭事件循环（尽力而为）。"""

    async def _cleanup() -> None:
        me = asyncio.current_task()
        pending = [t for t in asyncio.all_tasks() if t is not me]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await loop.shutdown_asyncgens()

    try:
        loop.run_until_complete(_cleanup())
    except Exception:  # noqa: BLE001
        pass
    try:
        loop.close()
    except Exception:  # noqa: BLE001
        pass


class QQBotRunner:
    """QQ 机器人生命周期管理：启动/停止/重启、消息处理与回复聚合。

    由 FastAPI lifespan 持有（app.state.qq_runner）；配置保存时调用
    ``start()`` 幂等重启。回复生成全局串行（一把异步锁），避免同会话
    上下文交错与模型并发压力。
    """

    def __init__(self, services) -> None:
        self._svc = services
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._client = None
        self._stopping = False
        self._gen_lock: asyncio.Lock | None = None  # 惰性创建（bot 线程循环内）
        self._seen: OrderedDict[str, None] = OrderedDict()
        self.last_error = ""
        self.started_at = ""

    # ── 状态 ──

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        return {"running": self.running, "last_error": self.last_error,
                "started_at": self.started_at}

    # ── 生命周期 ──

    def start(self) -> bool:
        """按当前持久化配置启动/重启机器人，不阻塞。

        返回是否启动了后台线程；未启用或凭据不全返回 False。
        登录失败等异步错误体现在 ``last_error``（线程退出后 running=False）。
        """
        s = load_qq_settings(self._svc.data_dir)
        with self._lock:
            self._stop_locked()
            if not s.enabled:
                return False
            if not s.is_configured():
                self.last_error = "尚未填写 App ID / App Secret"
                return False
            self.last_error = ""
            self._stopping = False
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self._thread = threading.Thread(
                target=self._thread_main, args=(s.app_id, s.app_secret),
                name="qq-bot", daemon=True)
            self._thread.start()
        logger.info("QQ 机器人已启动（app_id=%s…）", s.app_id[:6])
        return True

    def stop(self, timeout: float = 6.0) -> None:
        with self._lock:
            self._stop_locked(timeout)

    def _stop_locked(self, timeout: float = 6.0) -> None:
        thread = self._thread
        self._thread = None
        self._stopping = True
        client = self._client
        # client 尚未就绪（线程刚起步）：最多等 2 秒等它出现
        if client is None and thread is not None and thread.is_alive():
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                client = self._client
                if client is not None:
                    break
                time.sleep(0.05)
        self._client = None
        if client is None:
            # 仍未就绪（如依赖缺失路径）：等线程自行结束即可
            if thread is not None and thread.is_alive():
                thread.join(timeout)
            return
        # 优雅关闭：等 close() 在 bot 循环上执行完（关 REST 会话、置 _closed）
        loop = getattr(client, "loop", None)
        if loop is not None and not client.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(
                    client.close(), loop).result(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        if thread is not None and thread.is_alive():
            # botpy 的 WebSocket 断线重连会让 multi_run 一直不返回，
            # close() 未必能结束线程；兜底直接停掉 bot 循环
            #（守护线程 + 进程退出是最终兜底）。
            loop = getattr(client, "loop", None) or loop
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass
            thread.join(timeout)
            if thread.is_alive():
                logger.warning("QQ 机器人线程 %.1f 秒内未退出（守护线程，"
                               "将随进程回收）", timeout)

    def _thread_main(self, app_id: str, app_secret: str) -> None:
        """机器人线程入口：独立事件循环 + 阻塞式 client.run()。"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            self._run_client(app_id, app_secret)
            logger.info("QQ 机器人已正常退出")
        except ImportError as e:
            self.last_error = f"缺少依赖 qq-botpy：{e}"
            logger.error(self.last_error)
        except Exception as e:  # noqa: BLE001
            if self._stopping:
                logger.info("QQ 机器人线程结束（主动停止）")
            else:
                self.last_error = f"QQ 机器人启动/运行失败：{e}"
                logger.exception("QQ 机器人线程异常")
        finally:
            # _client 的清理由 _run_client 条件接管（避免误清重启后的新实例）
            _close_loop_quietly(loop)

    def _run_client(self, app_id: str, app_secret: str) -> None:
        """阻塞运行 bot 客户端（独立成方法便于测试替换）。"""
        client = _make_client(self)  # 延迟导入 botpy；缺失时抛 ImportError
        self._client = client
        try:
            client.run(app_id, app_secret)
        finally:
            # 仅当仍是自己持有的 client 才清空（避免误清新实例的引用）
            if self._client is client:
                self._client = None

    # ── 消息处理（运行在 bot 线程的事件循环上）──

    def _dedup(self, message_id: str) -> bool:
        """平台重发同一事件时只处理一次。返回 True 表示应处理。"""
        if not message_id:
            return True
        if message_id in self._seen:
            return False
        self._seen[message_id] = None
        while len(self._seen) > _SEEN_LIMIT:
            self._seen.popitem(last=False)
        return True

    async def handle_group_message(self, message) -> None:
        """群聊 @ 消息：内容 + 群 openid → 群专属会话。"""
        content = (getattr(message, "content", "") or "").strip()
        group_openid = getattr(message, "group_openid", "") or ""
        if not content or not group_openid:
            return
        if not self._dedup(str(getattr(message, "id", "") or "")):
            return
        # 日志不写消息正文（v0.5.0 脱敏）：只留群标识与长度
        logger.info("QQ 群消息到达（群 %s…，%d 字，正文不落日志）",
                    group_openid[:8], len(content))
        await self._respond(
            message, content=content,
            session_id=session_id_for_group(group_openid),
            title=content[:24])

    async def handle_c2c_message(self, message) -> None:
        """私聊（C2C）消息：用户 openid → 用户专属会话。"""
        content = (getattr(message, "content", "") or "").strip()
        author = getattr(message, "author", None)
        user_openid = getattr(author, "user_openid", "") or ""
        if not content or not user_openid:
            return
        if not self._dedup(str(getattr(message, "id", "") or "")):
            return
        # 日志不写消息正文（v0.5.0 脱敏）：只留用户标识与长度
        logger.info("QQ 私聊消息到达（用户 %s…，%d 字，正文不落日志）",
                    user_openid[:8], len(content))
        await self._respond(
            message, content=content,
            session_id=session_id_for_user(user_openid),
            title=content[:24])

    async def _respond(self, message, *, content: str, session_id: str,
                       title: str) -> None:
        """生成回复并分片发送；生成失败/超时回复兜底文案。"""
        if self._gen_lock is None:
            self._gen_lock = asyncio.Lock()
        async with self._gen_lock:
            try:
                reply = await asyncio.wait_for(
                    self._generate_reply(session_id, content, title),
                    timeout=_REPLY_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning("QQ 机器人回复生成超时（会话 %s）", session_id)
                reply = "这条回复想太久了，先撤了——再给我一次机会试试？"
            except Exception:  # noqa: BLE001
                logger.exception("QQ 机器人回复生成失败")
                reply = "我这边出了点小状况，稍后再试试好不好？"
        for chunk in split_chunks(reply):
            try:
                await message.reply(content=chunk)
            except Exception:  # noqa: BLE001
                logger.exception("QQ 机器人消息发送失败")
                break
            await asyncio.sleep(_CHUNK_INTERVAL)

    async def _generate_reply(self, session_id: str, content: str,
                              title: str) -> str:
        """聚合 Orchestrator 事件为完整回复文本。

        delta 拼接；replace（事后安全替换，如危机模板）整段作废重计；
        notice/error（如未配置模型）作为无正文时的兜底文案。
        """
        self._svc.sessions.ensure_session(session_id, title)
        parts: list[str] = []
        fallback = ""
        async for ev in self._svc.orchestrator.chat(
                session_id, content, {"channel": "qq"}):
            et = ev.get("event")
            data = ev.get("data") or {}
            if et == "delta":
                parts.append(str(data.get("text", "")))
            elif et == "replace":
                parts = [str(data.get("text", ""))]
            elif et in ("notice", "error"):
                fallback = str(data.get("message", "")) or fallback
        text = "".join(parts).strip()
        return text or fallback.strip()
