"""QQ 机器人 — 接入 QQ 开放平台机器人（qq-botpy-sdk 社区维护 fork，WebSocket 长连接）。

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
import base64
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core import asr, vision
from ..core.providers import _load_raw, _rmw_lock, _save_raw

logger = logging.getLogger(__name__)

# QQ 单条消息内容上限未官方公布，保守按 1500 字分片
_MAX_CHUNK = 1500
# 分片消息之间的间隔（秒），避免触发平台频控
_CHUNK_INTERVAL = 0.6
# 单轮回复生成上限（秒）：超时取消生成并回复提示
_REPLY_TIMEOUT = 180
# 消息去重窗口（平台可能重发同一事件，防止重复回复）
_SEEN_LIMIT = 256
# 回复生成全局并发上限（v0.17.5 M-6）：按会话分锁后不同会话可并发生成，
# 信号量兜底防止齐发请求压垮本地模型 / 网关（QQ 场景并发天然低，3 足够）
_GEN_CONCURRENCY = 3
# 会话锁表容量上限：防止长期运行无限增长；淘汰判据见 _session_lock
# （v0.17.6 Q-M1：不依赖 locked()，还须不在活跃集合——有 waiter 的锁
# 在「A 释放→B 恢复」窗口内 locked() 为 False，仅凭它会误删）。
# v0.17.6（Q-L7）明确为软上限：全部锁活跃时允许超出（表规模 = 真实并发
# 会话数，自然有界），强制淘汰活跃锁会重新引入 Q-M1 竞态；超出时告警
# 一次（_lock_oversize_logged 防风暴）。
_SESSION_LOCK_LIMIT = 64
# 单条消息最多理解的图片数（防止一次多图耗尽 token；超出部分明示告知）
_MAX_IMAGES_PER_MSG = 3
# 主动推送单分片等待上限（秒；v0.17.6 Q-M4）：SDK 默认 HTTP 超时 5s，
# 15s ≈ 3 倍预算，覆盖一次慢往返；推送跑在调用方线程池，再长只是白占
# 线程额度。超时按「结果未知」处理（请求可能已到达平台并被投递），
# 绝不降级重发（见 push_message 的 outcome="unknown" 审计）。
_SEND_TIMEOUT = 15.0
# 消息处理失败时的兜底回复（v0.17.6 Q-M3）：让用户感知失败而非静默丢失；
# 文案不含任何消息内容，可安全发送
_FALLBACK_REPLY = ("我这条消息处理时出了点小状况，没能正常回复~"
                   "麻烦稍后再给我发一次好吗？")


class _GenerationChangedError(Exception):
    """推送途中机器人重启（代际变化）：旧实例放弃剩余分片（v0.17.6 Q-L2）。"""

# QQ 系统表情标记（平台直接放在正文里）：
#   <faceType=1,faceId="311",ext="eyJ0ZXh0Ijoi...In0=">
# ext 为 base64(JSON)，形如 {"text":"表情名"}；faceType=1 系统表情 / 2 emoji。
_FACE_RE = re.compile(
    r'<faceType=(\d+),faceId="?(\d+)"?(?:,ext="([^"]*)")?/?>')


def _face_label(ext: str) -> str:
    """解码表情标记 ext（base64 JSON）里的表情名；失败返回空串。"""
    if not ext:
        return ""
    try:
        raw = base64.b64decode(ext + "=" * (-len(ext) % 4))
        data = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(data, dict):
            return str(data.get("text", "")).strip()[:20]
    except Exception:  # noqa: BLE001
        pass
    return ""


def render_face_markers(text: str) -> str:
    """把正文里的 QQ 系统表情标记替换为可读文本（v0.11.0）。

    平台把内置表情以 <faceType=...> 标记直接下发，原样喂给模型只会得到
    胡乱的猜测（实测「给我call」被当成打电话）。这里解出官方表情名渲染为
    [表情:名字]；解不出名字时退化为 [表情]，绝不把原始标记漏给模型。
    """
    if "<faceType=" not in text:
        return text

    def _sub(m: re.Match) -> str:
        label = _face_label(m.group(3) or "")
        return f"[表情:{label}]" if label else "[表情]"

    return _FACE_RE.sub(_sub, text)


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _att_field(att: Any, name: str, default: Any = "") -> Any:
    """兼容读取附件字段：可能给 dict 或带属性的对象；None 视为缺失（返回 default）。

    v0.13：fork 的 InboundAttachment 字段为 Optional（默认 None），须把
    None 归一为 default，否则 str(None) 会得到字符串 "None"。
    """
    if isinstance(att, dict):
        v = att.get(name, default)
    else:
        v = getattr(att, name, default)
    return default if v is None else v


def extract_attachments(message: Any) -> list[dict]:
    """从消息事件提取附件并归一化为 dict 列表（官方 MessageAttachment）。

    字段（bot.q.qq.com 文档）：content_type（image/* / voice / video/mp4 /
    file）、url（下载链接，时效有限须立即下载）、size、filename；语音附件
    另有 asr_refer_text（平台 ASR 参考转写）与 voice_wav_url。

    数据源优先级（v0.13 fork 兼容）：fork 传统回调的附件兼容视图
    （_Attachments）不保留语音字段，而统一入站模型 message._inbound.attachments
    （InboundAttachment）原生含 asr_refer_text/voice_wav_url——故优先读
    _inbound，回退 message.attachments（官方 SDK 路径 + 语音补丁兜底）。
    """
    inbound = getattr(message, "_inbound", None)
    raw = getattr(inbound, "attachments", None) if inbound is not None else None
    if not raw:
        raw = getattr(message, "attachments", None) or []
    out: list[dict] = []
    for att in raw:
        if not att:
            continue
        out.append({
            "content_type": str(_att_field(att, "content_type", "")).strip().lower(),
            "url": str(_att_field(att, "url", "")).strip(),
            "size": _safe_int(_att_field(att, "size", 0)),
            "filename": str(_att_field(att, "filename", "")).strip(),
            "asr_refer_text": str(_att_field(att, "asr_refer_text", "")).strip(),
            # 语音专用：平台把 SILK 等转好的 WAV 链接（协议相对地址补 https）
            "voice_wav_url": _normalize_url(
                str(_att_field(att, "voice_wav_url", "")).strip()),
        })
    return out


def _normalize_url(url: str) -> str:
    """协议相对地址（//host/path）补 https:；其余原样返回。"""
    if url.startswith("//"):
        return "https:" + url
    return url


def _is_image(content_type: str) -> bool:
    return content_type.startswith("image/") or content_type == "image"


def _is_voice(content_type: str) -> bool:
    # 官方 content_type=voice；宽松兼容 audio/* 等第三方 SDK 常见写法
    return (content_type == "voice" or content_type.startswith("voice/")
            or content_type == "audio" or content_type.startswith("audio/"))


def _note_title(notes: list[str]) -> str:
    """无文字消息时的会话标题：按附件类型给个看得懂的名字。"""
    if not notes:
        return "新对话"
    first = notes[0]
    if "图片" in first[:20]:
        return "图片消息"
    if "语音" in first[:20]:
        return "语音消息"
    return "附件消息"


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
    def from_dict(cls, data: object) -> QQBotSettings:
        data = data if isinstance(data, dict) else {}
        # 严格布尔解析（v0.17.6 Q-L8）：bool("false") 为 True，旧实现
        # bool(...) 会把字符串 "false" 误判为启用；仅认真正的 bool，
        # 其他值按禁用处理并告警（配置由程序写入，非 bool 属低概率边角）。
        enabled_raw = data.get("enabled", False)
        if isinstance(enabled_raw, bool):
            enabled = enabled_raw
        else:
            logger.warning("qq_bot.enabled 不是布尔值（%r），按禁用处理",
                           enabled_raw)
            enabled = False
        return cls(
            app_id=str(data.get("app_id", "")),
            app_secret=str(data.get("app_secret", "")),
            enabled=enabled,
        )


def load_qq_settings(data_dir: str | Path) -> QQBotSettings:
    return QQBotSettings.from_dict(_load_raw(data_dir).get("qq_bot"))


def save_qq_settings(data_dir: str | Path, s: QQBotSettings) -> None:
    # 合并写入：保留文件中聊天模型 / embedding 等其他键。整体持读-改-写锁
    # （v0.17.2）：与主循环保存模型配置并发时不以旧快照覆盖对方的更新。
    with _rmw_lock:
        raw = _load_raw(data_dir)
        raw["qq_bot"] = s.to_dict()
        _save_raw(data_dir, raw)


# ── 主动推送目标（v0.11.0）：会话 ID → openid 映射 ──
# 主动关心等「无来消息」场景要往 QQ 发消息，需要会话对应的 openid。
# 会话 ID 只是 openid 的 sha1（不可逆），故单独存明文映射——仅为平台
# 标识符、非聊天内容，随 memora_config.json 只存本机。
_TARGETS_KEY = "qq_push_targets"
# 映射容量上限（v0.17.6 Q-M5）：targets 只增不减会让配置文件持续膨胀；
# 超限时按「最近最少使用」淘汰（JSON 保留写入顺序，更新即挪到队尾）。
# 256 远高于真实活跃会话规模；被淘汰的会话再次来消息时自动重新记录。
_PUSH_TARGETS_LIMIT = 256


def load_push_targets(data_dir: str | Path) -> dict:
    raw = _load_raw(data_dir)
    t = raw.get(_TARGETS_KEY)
    return t if isinstance(t, dict) else {}


def remember_push_target(data_dir: str | Path, session_id: str,
                         kind: str, openid: str) -> None:
    """记录/更新会话的推送目标；无变化不写盘。失败不阻断消息处理。

    v0.17.6（Q-M5）：本函数是「整份 JSON 读 + 共用读-改-写锁 + 整份写」
    的阻塞 I/O——主线程持锁写盘期间 bot 事件循环停摆（botpy 心跳/重连
    同循环，极端情况诱发断连）。调用方（bot 事件循环）必须经
    ``asyncio.to_thread`` 调度，不得在循环上直接调用。
    """
    try:
        # 整体持读-改-写锁（v0.17.2）：与主循环保存模型配置并发时不以旧快照
        # 覆盖对方的更新（丢配置方向不可自愈，必须串行化整个读-改-写）。
        with _rmw_lock:
            raw = _load_raw(data_dir)
            targets = raw.get(_TARGETS_KEY)
            if not isinstance(targets, dict):
                targets = {}
            cur = targets.get(session_id)
            if (isinstance(cur, dict) and cur.get("kind") == kind
                    and cur.get("openid") == openid):
                return
            # v0.17.6（Q-M5）：先删再插 = 挪到表尾（最近使用）；超限时
            # 从队首淘汰最久未用者，配置文件不再无限膨胀（JSON 读出的
            # 普通 dict 保留写入顺序，popitem 无 last 参数可用）。
            targets.pop(session_id, None)
            targets[session_id] = {"kind": kind, "openid": openid}
            while len(targets) > _PUSH_TARGETS_LIMIT:
                del targets[next(iter(targets))]
            raw[_TARGETS_KEY] = targets
            _save_raw(data_dir, raw)
    except Exception:
        logger.exception("记录 QQ 推送目标失败（不影响消息处理）")


def session_id_for_group(group_openid: str) -> str:
    """群聊会话 ID：同一群确定性映射到同一会话。"""
    digest = hashlib.sha1(f"group:{group_openid}".encode()).hexdigest()
    return "qqg_" + digest[:16]


def session_id_for_user(user_openid: str) -> str:
    """私聊会话 ID：同一用户确定性映射到同一会话。"""
    digest = hashlib.sha1(f"user:{user_openid}".encode()).hexdigest()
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


def _patch_botpy_voice_fields() -> None:
    """扩展 botpy SDK 附件模型缺失的语音字段（幂等；botpy 未装则跳过）。

    SDK 的附件兼容视图（_Attachments）解析附件时只取 content_type/
    filename/size/url 等字段，官方文档中的 ``asr_refer_text``（平台转写）
    与 ``voice_wav_url``（SILK 转好的 WAV 链接）在 SDK 层被丢弃。v0.13 的
    fork 同样在 _Attachments 与 _attachment_from_inbound 中丢弃这两字段
    （原生 InboundAttachment 有，extract_attachments 已优先从其读取）；本
    补丁仅作 fork raw payload 路径（_inbound 为 None）的兜底。这里给各
    附件类补装这两个字段（直接读网关原始 JSON），extract_attachments 即可
    正常取值。
    """
    try:
        from botpy import message as _bm
    except ImportError:
        return
    for owner in vars(_bm).values():
        if not isinstance(owner, type):
            continue
        cls = getattr(owner, "_Attachments", None)
        if cls is None or getattr(cls, "_memora_patched", False):
            continue
        _orig = cls.__init__

        def _init(self: Any, data: Any,  # noqa: ANN001
                  _orig: Any = _orig) -> None:
            _orig(self, data)
            d = data if isinstance(data, dict) else {}
            self.asr_refer_text = str(d.get("asr_refer_text") or "")
            self.voice_wav_url = str(d.get("voice_wav_url") or "")

        cls.__init__ = _init
        cls._memora_patched = True


def _make_client(runner: QQBotRunner) -> Any:
    """构造 botpy Client 子类实例（延迟导入 botpy；依赖缺失抛 ImportError）。"""
    import botpy

    _patch_botpy_voice_fields()  # 补语音字段（SDK 解析时丢弃，见函数注释）

    class MemoraBot(botpy.Client):
        def __init__(self) -> None:
            super().__init__(
                intents=botpy.Intents(public_messages=True, direct_message=True),
                # 不在工作目录落盘 botpy.log（Memora 有自己的日志体系）
                ext_handlers=False,
            )

        async def on_group_at_message_create(self, message: Any) -> None:
            await runner.handle_group_message(message)

        async def on_c2c_message_create(self, message: Any) -> None:
            await runner.handle_c2c_message(message)

        async def on_error(self, event_method: str, *args: Any,
                           **kwargs: Any) -> None:
            # v0.17.6（Q-M3）：fork 默认实现只有 traceback.print_exc()——
            # 不走 logging（logmask 脱敏不生效）、冻结模式无文件输出，
            # 事件处理异常可能零痕迹。接入 logger 至少留下脱敏后的痕迹；
            # 只记事件名不记参数（参数可能携带消息正文）。消息处理管道
            # 自身另有顶层兜底（见 _handle_message），此处是最后防线。
            logger.exception("QQ 事件处理异常：%s", event_method)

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

    with contextlib.suppress(Exception):
        loop.run_until_complete(_cleanup())
    with contextlib.suppress(Exception):
        loop.close()


class QQBotRunner:
    """QQ 机器人生命周期管理：启动/停止/重启、消息处理与回复聚合。

    由 FastAPI lifespan 持有（app.state.qq_runner）；配置保存时调用
    ``start()`` 幂等重启。

    并发模型（v0.17.5 M-6 起）：回复生成**按会话分锁**——同一会话严格
    串行（上下文不交错、分片发送不穿插），不同会话并行（一个会话的慢
    回复不再拖累其他会话的消息）；全局信号量（``_GEN_CONCURRENCY``）
    限制同时在生成的请求数，避免多会话齐发压垮本地模型 / 网关。此前为
    全局一把锁串行所有回复：任一用户的长回复（上限 180s）会让其他所有
    用户排队干等。v0.17.6（Q-M2）：锁的范围从「生成+发送」扩大为
    「媒体处理+生成+发送」整体——否则慢媒体处理（图片下载+理解，最坏
    分钟级）在锁外跑，同会话后到的纯文本消息会插队先回复（顺序颠倒、
    上下文时序倒挂）。
    """

    def __init__(self, services: Any) -> None:
        self._svc = services
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._client: Any = None  # botpy.Client（无类型存根）；None=未启动
        self._stopping = False
        # v0.17.5（M-6）：会话级回复锁 + 全局并发生成信号量，均绑定 bot
        # 事件循环惰性创建（循环变化即重建——机器人重启换新线程新循环，
        # 旧锁绑在已关闭循环上，跨循环使用会抛 RuntimeError）。
        self._session_locks: dict[str, asyncio.Lock] | None = None
        self._session_locks_loop: asyncio.AbstractEventLoop | None = None
        self._gen_sem: asyncio.Semaphore | None = None
        self._gen_sem_loop: asyncio.AbstractEventLoop | None = None
        # 重启代际（v0.17.5 M-6）：每次 start/stop 递增。旧实例线程在
        # 生成途中被重启时，代际变化 → 生成完成后放弃发送（否则旧实例
        # 还会用旧凭据身份补发一条迟到的回复）。
        self._generation = 0
        self._seen: OrderedDict[str, None] = OrderedDict()
        # v0.17.6（Q-M1）：显式活跃会话标记（session_id → 正在处理/排队
        # 的消息数，引用计数）。asyncio.Lock.locked() 只看 _locked 不看
        # waiter——A 释放锁唤醒 B 的窗口内 locked() 为 False 而 B 仍是
        # waiter，锁表淘汰仅凭 locked() 会误删「有 waiter 的锁」→ B 持
        # 孤儿锁执行、同会话新消息另建锁 → 同会话并发（消息交错/上下文
        # 互串/分片穿插）。取锁前置位、退出后清除（引用计数：同会话可
        # 有多条消息同时排队在同一把锁上，任一条退出不得清掉其他等待者
        # 的标记）；随锁表在重启时一同重置。
        self._active_sessions: dict[str, int] = {}
        # v0.17.6（Q-L7）：锁表超软上限且无锁可淘汰时的一次性告警标志
        # （表缩回上限以下时复位，允许再次告警）。
        self._lock_oversize_logged = False
        self.last_error = ""
        self.started_at = ""

    # ── 状态 ──

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        return {"running": self.running, "last_error": self.last_error,
                "started_at": self.started_at}

    # ── 主动推送（v0.11.0：主动关心等无来消息场景）──

    def _audit_push(self, session_id: str, kind: str, openid: str,
                    ok: bool, reason: str = "", error_type: str = "",
                    via: str = "", sent_chunks: int = 0,
                    outcome: str = "") -> None:
        """QQ 主动推送结果写入审计日志（v0.12.1 诊断增强）。

        尽力而为：审计写入失败只记 debug，绝不影响推送返回值与主流程。
        openid 仅记前 8 位（平台标识符，便于核对目标映射）；via 记录
        实际发送通道（wakeup=官方召回通道 / normal=普通推送）；失败时
        另记平台错误描述（reason）与异常类型（error_type）。
        sent_chunks（v0.17.5 M-6）：部分成功后失败时已发出的分片数——
        用户侧看到「半截消息」而审计只记失败原因无从对账，必须记录。
        outcome（v0.17.6 Q-M4）："unknown"=结果未知（超时，请求可能已
        到达平台）——与「确定未发出」区分，解释为何不降级重发。
        """
        detail: dict = {"kind": kind or "?",
                        "openid": (openid[:8] + "…") if openid else ""}
        if via:
            detail["via"] = via
        if not ok:
            detail["reason"] = reason
            if error_type:
                detail["error_type"] = error_type
            if sent_chunks > 0:
                detail["sent_chunks"] = sent_chunks
            if outcome:
                detail["outcome"] = outcome
        try:
            self._svc.audit.add(
                "qq.push.sent" if ok else "qq.push.failed",
                object_type="qq_session", object_id=session_id,
                detail=detail, actor="system")
        except Exception:
            logger.debug("QQ 推送审计写入失败（不影响推送）")

    def _audit_message_failed(self, object_id: str, kind: str, openid: str,
                              error: Exception) -> None:
        """消息处理失败落审计（v0.17.6 Q-M3）：与推送审计对称，杜绝零痕迹。

        detail 只记错误类型/摘要与脱敏 openid，绝不落消息正文。尽力而为：
        写入失败只记 debug，不影响兜底回复。
        """
        try:
            self._svc.audit.add(
                "qq.message.failed",
                object_type="qq_session", object_id=object_id,
                detail={"kind": kind or "?",
                        "openid": (openid[:8] + "…") if openid else "",
                        "error_type": type(error).__name__,
                        "reason": str(error)[:200]},
                actor="system")
        except Exception:
            logger.debug("QQ 消息处理失败审计写入失败（不影响主流程）")

    def _audit_reply_failed(self, session_id: str, sent_chunks: int,
                            error: Exception) -> None:
        """被动回复发送失败落审计（v0.17.6 Q-L4）：与推送路径对称。

        detail 记已发分片数与错误类型/摘要，绝不落消息正文（logmask 只
        覆盖日志输出，审计入库文本须自律脱敏）。
        """
        try:
            self._svc.audit.add(
                "qq.reply.failed",
                object_type="qq_session", object_id=session_id,
                detail={"sent_chunks": sent_chunks,
                        "error_type": type(error).__name__,
                        "reason": str(error)[:200]},
                actor="system")
        except Exception:
            logger.debug("QQ 回复失败审计写入失败（不影响主流程）")

    async def _fallback_reply(self, message: Any) -> None:
        """处理异常时的尽力兜底回复（v0.17.6 Q-M3）。

        让用户感知「这条消息没被处理好」而非静默丢失；兜底发送本身再
        失败则只记日志（不再升级处理，避免异常风暴）。
        """
        try:
            await message.reply(content=_FALLBACK_REPLY)
        except Exception:  # noqa: BLE001
            logger.exception("QQ 兜底回复发送失败（仅记日志）")

    def _send_chunk(self, client: Any, loop: Any, kind: str, openid: str,
                    chunk: str, wakeup: bool) -> None:
        """按指定通道发送一个文本分片（失败抛异常，由调用方统一处理）。

        通道差异（qq-botpy-sdk 3.0.0 实测）：
        - group：普通群消息（群主动推送 2026-06 起平台全量开放，需群主
          开启「机器人主动在群聊内发言」）。
        - user + wakeup：官方「互动召回消息」（平台 2026-01 新增 is_wakeup
          字段；每周期一条：当天 / 1-3 天 / 3-7 天 / 7-30 天）。fork 的
          post_c2c_message 原生支持 is_wakeup 参数（官方 botpy 1.2.1 未
          封装，v0.12.1 曾以裸 Route 透传，v0.13 迁移 fork 后改用原生）。
        - user + normal：SDK 封装的 C2C 消息。注意发送方法挂在
          Client.api（BotAPI）上而非 Client 本身——v0.12.0 及之前直接
          调 Client.post_c2c_message 恒抛 AttributeError，主动推送实际
          从未成功（v0.12.1 修复）。
        """
        if kind == "group":
            coro = client.api.post_group_message(
                group_openid=openid, content=chunk)
        elif wakeup:
            coro = client.api.post_c2c_message(
                openid=openid, content=chunk, is_wakeup=True)
        else:
            coro = client.api.post_c2c_message(openid=openid, content=chunk)
        # v0.17.5（M-6）：失败/超时取消 future——此前协程悬在（可能已关闭
        # 的）循环里无人认领，解释器退出时报 "coroutine was never
        # awaited"；取消后若协程尚未开始执行则由循环干净回收。
        # v0.17.6（Q-L1）：run_coroutine_threadsafe 自身也会失败（loop 已
        # 关闭 → RuntimeError）——此时协程从未被调度，显式 close() 防
        # "never awaited" 泄漏；整段包 try，失败原样上抛。
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except BaseException:
            coro.close()
            raise
        # 超时预算（v0.17.6 Q-M4③）：_SEND_TIMEOUT=15s ≈ SDK 默认 HTTP
        # 超时（5s）的 3 倍，覆盖一次慢往返；超时抛 TimeoutError，由
        # push_message 按「结果未知」处理（绝不降级重发）。
        try:
            fut.result(timeout=_SEND_TIMEOUT)
        except BaseException:
            fut.cancel()
            raise

    def push_message(self, session_id: str, text: str) -> bool:
        """向 QQ 会话主动推送文本（同步 API；调用方应放线程池）。

        从本机存的目标映射查 openid，经 SDK 接口发送。C2C 私聊优先走
        官方召回通道（is_wakeup），失败且未发出时降级普通推送；群聊走
        普通推送。受 QQ 开放平台主动消息能力与频控约束；机器人不在线 /
        无目标 / 平台拒绝一律返回 False 并记日志 + 落审计，绝不抛异常
        （消息已落库，桌面提醒不受影响，不做重试）。

        v0.17.6（Q-M4）：区分「确定未发出」（连接级错误/平台拒绝，可
        降级换通道）与「结果未知」（超时——请求可能已到达平台并被投递）；
        结果未知时绝不降级重发（否则用户收到重复消息），直接失败并审计
        outcome="unknown"。分片循环带 _CHUNK_INTERVAL 节奏（防频控）+
        每分片复查重启代际（Q-L2）。
        """
        text = (text or "").strip()
        if not text:
            return False
        client = self._client
        loop = getattr(client, "loop", None) if client is not None else None
        if client is None or loop is None or client.is_closed():
            logger.info("QQ 主动推送跳过：机器人不在线")
            self._audit_push(session_id, "", "", False, reason="机器人不在线")
            return False
        tgt = load_push_targets(self._svc.data_dir).get(session_id)
        if not isinstance(tgt, dict) or not tgt.get("openid"):
            logger.info("QQ 主动推送跳过：会话 %s… 无推送目标",
                        session_id[:8])
            self._audit_push(session_id, "", "", False, reason="无推送目标")
            return False
        kind, openid = str(tgt.get("kind", "")), str(tgt["openid"])
        if kind not in ("group", "user"):
            self._audit_push(session_id, kind, openid, False,
                             reason="推送目标类型无效")
            return False
        # 通道次序：C2C 先召回后普通；群聊仅普通（is_wakeup 为 C2C 专属）
        channels = ([("wakeup", True), ("normal", False)] if kind == "user"
                    else [("normal", False)])
        chunks = split_chunks(text)
        gen = self._generation  # v0.17.6 Q-L2：发送途中复查代际
        last_err: Exception | None = None
        last_via = channels[0][0]
        sent = 0  # 最后一次通道尝试已发出的分片数（失败审计用，v0.17.5）
        outcome_unknown = False  # v0.17.6 Q-M4：结果未知（超时），不重发
        for via, wakeup in channels:
            last_via = via
            sent = 0
            try:
                for idx, chunk in enumerate(chunks):
                    # v0.17.6（Q-L2）：每分片前复查代际——推送途中机器人
                    # 被重启时旧实例立即停手，不再用旧身份发完剩余分片
                    #（_stop_locked 置空 _client 的兜底只覆盖「尚未开
                    # 始发送」的窗口）。
                    if self._generation != gen:
                        raise _GenerationChangedError("推送途中机器人重启")
                    if idx:
                        # v0.17.6（Q-M4①）：分片间节奏（被动回复路径一直
                        # 有，推送路径此前缺失——多分片连发易触平台频控）
                        time.sleep(_CHUNK_INTERVAL)
                    self._send_chunk(client, loop, kind, openid, chunk, wakeup)
                    sent += 1
                logger.info("QQ 主动推送成功（%s %s…，%d 字，通道 %s）",
                            "群" if kind == "group" else "用户", openid[:8],
                            len(text), via)
                self._audit_push(session_id, kind, openid, True, via=via)
                return True
            except _GenerationChangedError as e:
                last_err = e
                logger.info("QQ 主动推送放弃（机器人已重启，会话 %s…）",
                            session_id[:8])
                break
            except Exception as e:
                last_err = e
                if isinstance(e, TimeoutError):
                    # v0.17.6（Q-M4②③）：超时 = 结果未知——请求可能已到达
                    # 平台并被投递（「结果未知」≠「失败」，fork 侧
                    # replay_ambiguous_proactive=False 防的就是这个）。
                    # 降级切通道重发会让用户收到重复消息：直接失败并审计。
                    outcome_unknown = True
                    logger.warning("QQ 主动推送结果未知（超时），放弃重发"
                                   "（会话 %s…，已发 %d 片）",
                                   session_id[:8], sent)
                    break
                if sent > 0:
                    # 已有分片发出：不再切换通道重发（避免重复），直接失败
                    break
                logger.info("QQ 主动推送通道 %s 失败：%s", via, str(e)[:150])
        self._audit_push(
            session_id, kind, openid, False,
            reason=str(last_err)[:200] if last_err else "未知错误",
            error_type=type(last_err).__name__ if last_err else "",
            via=last_via, sent_chunks=sent,
            outcome="unknown" if outcome_unknown else "")
        return False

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
        # 重启代际递增（v0.17.5 M-6）：旧实例线程若在生成途中，完成后
        # 依代际判定放弃发送。会话锁/信号量随实例废弃——重启后按新循环
        # 重建（_session_lock/_gen_sem_for_loop 亦兜底检测循环变化）。
        # _seen 去重表跨重启保留是正确设计（防平台重发），不动。
        self._generation += 1
        self._session_locks = None
        self._session_locks_loop = None
        self._gen_sem = None
        self._gen_sem_loop = None
        # 活跃标记随锁表一同废弃（v0.17.6 Q-M1）：旧循环上的在途处理
        # 随线程结束清理，新循环从零重建。
        self._active_sessions = {}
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
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(
                    client.close(), loop).result(timeout=2)
        if thread is not None and thread.is_alive():
            # SDK 的 WebSocket 断线重连会让 multi_run 一直不返回，
            # close() 未必能结束线程；兜底直接停掉 bot 循环
            #（守护线程 + 进程退出是最终兜底）。
            loop = getattr(client, "loop", None) or loop
            if loop is not None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(loop.stop)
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
            self.last_error = f"缺少依赖 qq-botpy-sdk：{e}"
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
        # v0.13 fork 适配：client.loop 是 property——未绑定且无运行中循环时
        # 抛 RuntimeError（官方 1.2.1 为构造时设置的属性）。显式绑定本线程
        # 事件循环（_thread_main 创建）：run() 随即走 run_until_complete
        # 分支，push_message/stop 线程即可安全取到 client.loop。
        with contextlib.suppress(Exception):  # 绑定失败不阻断启动
            client.loop = asyncio.get_event_loop()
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

    async def _handle_message(self, message: Any, *, kind: str) -> None:
        """群聊/私聊消息的统一处理管道（v0.17.6 重构）。

        顺序与理由：
        1. 去重 _dedup 最前（重复事件不浪费后续任何处理）；
        2. remember_push_target 经 asyncio.to_thread 调度（Q-M5：整份
           JSON 读-改-写是阻塞 I/O，不得停摆 bot 事件循环）；
        3. 会话锁覆盖「媒体处理+生成+发送」整体（Q-M2：否则慢媒体处理
           ——图片下载+理解，最坏分钟级——在锁外跑，同会话后到的纯文本
           消息会插队先落库先回复：回复顺序颠倒、历史时序倒挂、后到的
           上下文看不到先到的图片提问）。权衡：锁持有变长（分钟级）只
           阻塞同会话后续消息——这是到达顺序正确性的必要代价；
        4. 顶层兜底（Q-M3）：任何未捕获异常 → 日志 + 审计 + 回滚去重
           标记（给平台重发留通路）+ 尽力兜底回复，绝不静默丢消息。
        """
        mid = str(getattr(message, "id", "") or "")
        session_id = ""
        openid = ""
        try:
            content = render_face_markers(
                (getattr(message, "content", "") or "").strip())
            if kind == "group":
                openid = str(getattr(message, "group_openid", "") or "")
            else:
                author = getattr(message, "author", None)
                openid = str(getattr(author, "user_openid", "") or "")
            attachments = extract_attachments(message)
            if not content and not attachments:
                return
            if not openid:
                return
            if not self._dedup(mid):
                return
            session_id = (session_id_for_group(openid) if kind == "group"
                          else session_id_for_user(openid))
            # 记录推送目标（主动关心等无来消息场景需要 openid 发消息）。
            # v0.17.6（Q-M5）：线程池调度，bot 事件循环不阻塞在磁盘 I/O。
            await asyncio.to_thread(remember_push_target,
                                    self._svc.data_dir, session_id,
                                    kind, openid)
            # v0.17.6（Q-M1）：取锁前置位活跃标记（引用计数），finally
            # 清除；锁表淘汰只动「不活跃且未 locked」的锁。
            self._mark_session_active(session_id)
            try:
                async with self._session_lock(session_id):
                    notes = await self._media_notes(attachments)
                    parts = ([content] if content else []) + notes
                    combined = "\n".join(p for p in parts if p)
                    if not combined:
                        return
                    # 日志不写消息正文（v0.5.0 脱敏）：只留标识、长度与附件数
                    if kind == "group":
                        logger.info(
                            "QQ 群消息到达（群 %s…，%d 字，%d 个附件，"
                            "正文不落日志）",
                            openid[:8], len(content), len(attachments))
                    else:
                        logger.info(
                            "QQ 私聊消息到达（用户 %s…，%d 字，%d 个附件，"
                            "正文不落日志）",
                            openid[:8], len(content), len(attachments))
                    await self._respond(
                        message, content=combined,
                        session_id=session_id,
                        title=(content or _note_title(notes))[:24])
            finally:
                self._unmark_session_active(session_id)
        except Exception as e:  # noqa: BLE001
            # v0.17.6（Q-M3）：回滚去重标记——消息未处理完整（大概率未
            # 落库），给平台重发留通路；否则重发被 _seen 丢弃 → 消息
            # 永久丢失零痕迹（_media_notes 的「绝不抛异常」承诺此前无
            # 结构性保证：asr.available()/to_thread 调度等路径未被覆盖）。
            self._seen.pop(mid, None)
            logger.exception("QQ %s消息处理异常（已回滚去重标记，可重发）",
                             "群聊" if kind == "group" else "私聊")
            self._audit_message_failed(session_id or mid, kind, openid, e)
            await self._fallback_reply(message)

    async def handle_group_message(self, message: Any) -> None:
        """群聊 @ 消息：文本 + 图片/语音附件 → 群专属会话。"""
        await self._handle_message(message, kind="group")

    async def handle_c2c_message(self, message: Any) -> None:
        """私聊（C2C）消息：用户 openid → 用户专属会话（支持图片/语音附件）。"""
        await self._handle_message(message, kind="user")

    def _mark_session_active(self, session_id: str) -> None:
        """进入会话串行段前置位活跃标记（引用计数，见 _active_sessions 注释）。"""
        self._active_sessions[session_id] = (
            self._active_sessions.get(session_id, 0) + 1)

    def _unmark_session_active(self, session_id: str) -> None:
        """退出会话串行段后清除活跃标记；计数归零才删键。"""
        left = self._active_sessions.get(session_id, 0) - 1
        if left > 0:
            self._active_sessions[session_id] = left
        else:
            self._active_sessions.pop(session_id, None)

    async def _media_notes(self, attachments: list[dict]) -> list[str]:
        """把图片/语音附件转成注入聊天的文字注记（软失败：绝不抛异常）。

        - 图片 → 下载 + 已配置聊天模型理解 → 「[用户发送了一张图片] 描述」；
          受「图片理解」设置开关（vision_enabled）控制，原图不保存。
        - 语音 → 平台原生 ASR 参考转写（asr_refer_text）→ 文字注入；
          不下载音频、不新增任何外发路径（语音本就上传在 QQ 服务器）。
        - 视频/文件 → 明示暂不支持（绝不静默忽略）。
        """
        if not attachments:
            return []
        vision_on = bool(self._svc.settings.get("vision_enabled", True))
        client = self._svc.get_llm() if vision_on else None
        notes: list[str] = []
        images = 0
        # v0.17.6（Q-L6）：超限图片计数后合并为一条注记（含总数）——此前
        # 每张超限图追加一条相同注记（10 张图 7 条重复），白耗 token。
        extra_images = 0
        for att in attachments:
            ct = att.get("content_type", "")
            if _is_image(ct):
                if not vision_on:
                    notes.append("[系统提示] 用户发来一张图片，但「图片理解」"
                                 "功能已关闭，图片未被处理。请告知用户本次"
                                 "图片被忽略，可在「隐私与设置」中开启图片"
                                 "理解。")
                    continue
                if images >= _MAX_IMAGES_PER_MSG:
                    extra_images += 1
                    continue
                images += 1
                notes.append(await self._image_note(att, client))
            elif _is_voice(ct) or att.get("asr_refer_text"):
                # v0.11.0：语音默认走本地识别通道（本地优先，平台转写兜底）
                notes.append(await self._voice_note(att))
            elif ct.startswith("video/"):
                notes.append("[系统提示] 用户发来一个视频，你目前无法观看视频。"
                             "请告诉用户你暂时看不了视频，请用文字描述或打字"
                             "交流。")
            elif ct:
                notes.append("[系统提示] 用户发来一个文件附件，你目前不支持"
                             "处理文件。请告诉用户暂不支持处理文件，请用文字"
                             "交流。")
        if extra_images:
            notes.append(f"[系统提示] 还有更多图片未处理（共 {extra_images} 张），"
                         f"本条只理解了前 {images} 张。请告知用户你还有图片没看到。")
        return notes

    async def _voice_note(self, att: dict) -> str:
        """语音消息 → 聊天注记（v0.11.0：本地识别优先，平台转写兜底）。

        顺序：
        1. 本地 sherpa-onnx：下载平台已转好的 WAV（voice_wav_url；语音本就
           上传在 QQ 服务器，不新增外发路径）→ 本机 CPU 识别；
        2. 本地任何环节不可用/失败 → 回退平台原生转写（asr_refer_text，
           免费救回，不用白不用）；
        3. 都没有 → 系统指令注记（请用户用文字补充），绝不阻断消息。
        受 asr_enabled 开关约束（关闭后直接走平台转写）。
        """
        fallback = ("[系统提示] 用户发来一条语音，但你拿不到这条语音的"
                    "文字内容。请自然地告诉用户：你收不到这条语音的文字，"
                    "麻烦用文字再发一次。")
        if self._svc.settings.get("asr_enabled", True) and asr.available():
            url = att.get("voice_wav_url", "")
            if not url:
                logger.info("QQ 语音附件无 WAV 链接，回退平台转写")
            else:
                ok, data, err = await asr.download_audio(url)
                if not ok:
                    logger.info("QQ 语音下载失败（%s），回退平台转写", err)
                else:
                    # 识别是阻塞 CPU 工作 → 线程池，不阻塞机器人事件循环
                    ok2, text = await asyncio.to_thread(asr.transcribe_wav, data)
                    if ok2:
                        logger.info("QQ 语音本地识别成功（%d 字）", len(text))
                        return f"[用户发送了一段语音] 本地转写：{text}"
                    logger.info("QQ 语音本地识别失败（%s），回退平台转写", text)
        else:
            logger.info("本地语音识别关闭或组件不可用，QQ 语音走平台转写")
        platform_text = att.get("asr_refer_text", "")
        if platform_text:
            return f"[用户发送了一段语音] 平台转写：{platform_text}"
        return fallback

    async def _image_note(self, att: dict, client: Any) -> str:
        """单张图片 → 聊天注记。任何失败都降级为友好注记，不阻断消息。"""
        if client is None:
            return "[用户发送了一张图片]（尚未配置聊天模型，无法理解图片）"
        size = att.get("size", 0)
        if size and size > vision.MAX_IMAGE_BYTES:
            return "[用户发送了一张图片]（图片超过 8MB，未能处理）"
        ok, data, err = await vision.download_image(att.get("url", ""))
        if not ok:
            return f"[用户发送了一张图片]（{err}）"
        ok2, desc = await vision.describe_image_bytes(client, data)
        if not ok2:
            return f"[用户发送了一张图片]（{desc}）"
        return f"[用户发送了一张图片] {desc}"

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        """会话级回复锁（v0.17.5 M-6）：同会话严格串行、异会话并行。

        锁表绑定 bot 事件循环惰性创建，循环变化（机器人重启换新线程
        新循环）即整表重建——沿用旧循环上的锁跨循环使用会抛
        RuntimeError。表容量有上限，淘汰时只动空闲锁——但判据不能只看
        locked()（v0.17.6 Q-M1）：A 释放锁唤醒 waiter B 的窗口内（B 还在
        _waiters、_locked 未恢复），locked() 为 False；此时淘汰会误删
        「有 waiter 的锁」→ B 持孤儿锁执行、同会话新消息另建锁 → 两把
        锁对同一会话并发（消息交错/上下文互串/分片穿插）。故判据为
        「不在活跃集合（_active_sessions，取锁前置位/退出清除）且未
        locked」；locked() 保留为第二道保险。
        """
        loop = asyncio.get_running_loop()
        locks = self._session_locks
        if locks is None or self._session_locks_loop is not loop:
            locks = {}
            self._session_locks = locks
            self._session_locks_loop = loop
            self._lock_oversize_logged = False
        lock = locks.get(session_id)
        if lock is None:
            if len(locks) >= _SESSION_LOCK_LIMIT:
                evicted = False
                for sid in list(locks):
                    if sid in self._active_sessions:
                        continue  # 有消息在处理/排队：绝不淘汰（Q-M1）
                    if not locks[sid].locked():
                        del locks[sid]
                        evicted = True
                        break
                # v0.17.6（Q-L7）：所有锁都活跃/持锁 → 表规模等于真实并发
                # 处理的会话数，这是自然上界（随实际用户流量有界，非无界
                # 增长）；强制淘汰活跃锁会重新引入 Q-M1 孤儿锁竞态。故接受
                # 软上限超出，仅告警一次（防日志风暴；表缩回上限以下复位）。
                if not evicted and not self._lock_oversize_logged:
                    logger.warning(
                        "会话锁表已达软上限（%d）且全部锁活跃，表规模暂以"
                        "实际并发会话数为上界", _SESSION_LOCK_LIMIT)
                    self._lock_oversize_logged = True
                elif evicted and len(locks) < _SESSION_LOCK_LIMIT:
                    self._lock_oversize_logged = False
            lock = asyncio.Lock()
            locks[session_id] = lock
        return lock

    def _gen_sem_for_loop(self) -> asyncio.Semaphore:
        """全局并发生成信号量（v0.17.5 M-6）；循环变化即重建（同上）。"""
        loop = asyncio.get_running_loop()
        sem = self._gen_sem
        if sem is None or self._gen_sem_loop is not loop:
            sem = asyncio.Semaphore(_GEN_CONCURRENCY)
            self._gen_sem = sem
            self._gen_sem_loop = loop
        return sem

    async def _respond(self, message: Any, *, content: str, session_id: str,
                       title: str) -> None:
        """生成回复并分片发送；生成失败/超时回复兜底文案。

        并发模型见类 docstring：调用方已持有会话锁（v0.17.6 Q-M2 起锁
        覆盖「媒体处理+生成+发送」整体，保证同会话到达顺序）；全局信号
        量只包生成段限制同时在生成的请求数——媒体处理不占生成并发额度。
        """
        # 重启代际守卫：生成期间机器人被重启（保存配置触发，新线程新
        # 循环）时，旧实例不再补发——否则用户会收到一条用旧身份、迟到
        # 且可能重复的回复。
        gen = self._generation
        async with self._gen_sem_for_loop():
            try:
                reply = await asyncio.wait_for(
                    self._generate_reply(session_id, content, title),
                    timeout=_REPLY_TIMEOUT)
            except TimeoutError:
                logger.warning("QQ 机器人回复生成超时（会话 %s）", session_id)
                reply = "这条回复想太久了，先撤了——再给我一次机会试试？"
            except Exception:  # noqa: BLE001
                logger.exception("QQ 机器人回复生成失败")
                reply = "我这边出了点小状况，稍后再试试好不好？"
        if self._generation != gen:
            logger.info("QQ 机器人已重启，丢弃旧实例生成的回复（会话 %s…）",
                        session_id[:8])
            return
        chunks = split_chunks(reply)
        if not chunks:
            # v0.17.6（Q-L3）：空回复近乎不可达（编排器常规路径有
            # notice/error 兜底文案）；若发生须留痕可查，绝不静默。
            logger.warning("QQ 机器人回复为空（会话 %s…），未发送",
                           session_id[:8])
            return
        # 分片发送保持在会话锁内：同一会话的两条消息若并发发送，
        # 分片会互相穿插（用户读到拼接错乱的半截话）。
        # 已发分片数恒等于当前下标 idx（失败/弃发都在自增前返回）。
        total = len(chunks)
        for idx, chunk in enumerate(chunks):
            # v0.17.6（Q-L2）：每分片前复查代际——重启途中旧实例立即
            # 停手，不再用旧身份发完剩余分片（此前只在发送前查一次）。
            if self._generation != gen:
                logger.info("QQ 机器人已重启，丢弃旧实例回复的剩余分片"
                            "（会话 %s…，已发 %d/%d 片）",
                            session_id[:8], idx, total)
                return
            try:
                await message.reply(content=chunk)
            except Exception as e:  # noqa: BLE001
                # 保守权衡（v0.17.5 审查核实项）：发送失败不自动重试、
                # 不降级补发短文案——QQ 被动回复有时间窗与长度限制，
                # 失败原因未知（频控 / 时间窗过期 / 内容审核），盲目
                # 重试易造成重复发送，降级重发则丢失已生成内容。仅记
                # 日志 + 落审计（v0.17.6 Q-L4，与推送路径对称；detail
                # 不含消息正文），并放弃剩余分片（消息已落库，桌面端
                # 可见全文）。
                logger.exception("QQ 机器人消息发送失败")
                self._audit_reply_failed(session_id, idx, e)
                return
            if idx < total - 1:
                # v0.17.6（Q-L5）：仅分片间节奏等待——此前末片后仍空耗
                # _CHUNK_INTERVAL 且继续持有会话锁。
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
