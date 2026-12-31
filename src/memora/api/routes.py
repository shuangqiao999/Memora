"""Memora API 路由 — 按设计书 §10 接口清单实现，统一前缀 /api/v1。

单用户本地工具：无鉴权（仅绑定 127.0.0.1），审计事件记录关键操作。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import __version__
from ..bot import qq_bot
from ..core import crypto, providers
from ..core.embeddings import EmbeddingClient
from ..core.llm_client import LLMClient, LLMError, fetch_model_list
from ..services import backup_service, companion_service
from ..services.container import ExportIntegrityError
from ..services.graph_service import EXTRACT_BATCH_LIMIT
from ..services.persona_service import (
    TOPIC_MAX_LEN,
    is_valid_topic_list,
    validate_persona_patch,
)
from ..storage.important_date_store import parse_date

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["memora"])

# 隐私设置白名单（设计书 §5.7）
_SETTINGS_KEYS = {
    "memory_enabled": bool,
    "retention_days": int,
    "no_memory_topics": list,
    "onboarding_done": bool,
    "extraction_llm": bool,
    "memory_auto_confirm": bool,
    "persona_llm_suggest": bool,
    "graph_llm_edges": bool,
    "safety_llm_check": bool,
    "proactive_enabled": bool,       # 主动关心开关（v0.9.0）
    "proactive_interval_hours": int,  # 主动关心间隔（小时）
    "proactive_target": str,          # 主动关心指定投递会话（v0.15.0：空 = 自动）
    "quiet_hours_enabled": bool,      # 静默时段开关（v0.15.0）
    "quiet_hours_start": str,         # 静默开始 HH:MM
    "quiet_hours_end": str,           # 静默结束 HH:MM
    "balance_reminder_enabled": bool,  # 依赖平衡提醒开关（v0.15.0）
    "tts_voice": str,                 # 语音朗读音色（空 = 系统默认）
    "vision_enabled": bool,           # 图片理解开关（v0.10.0：桌面/QQ 共用）
    "asr_enabled": bool,              # 本地语音识别开关（v0.11.0：桌面/QQ 共用）
    "auto_backup_enabled": bool,      # 定时自动备份开关（v0.16.0）
    "auto_backup_interval_hours": int,  # 定时备份间隔（小时）
    "auto_backup_keep": int,          # 本机备份保留份数
    "pet_enabled": bool,              # 桌面宠物开关（v0.17.0：仅桌面版生效）
    "whisper_enabled": bool,          # 全局快捷键耳语开关（v0.17.0：仅桌面版生效）
}


def _svc(request: Request):
    return request.app.state.services


# ── 请求模型 ──

class ChatRequest(BaseModel):
    session_id: str = ""
    message: str
    client_context: dict[str, Any] = Field(default_factory=dict)
    # 重新生成（v0.9.0）：传入要替换的最后一条 AI 消息 ID；
    # message 可为空（提问从原会话记录取回）
    regenerate: str = ""
    # 图片理解（v0.10.0）：base64 data URL（可选）；转成文字描述后
    # 进入对话管道，原图不保存。与 message 同时提供时二者合并。
    image: str = ""


class SessionCreateRequest(BaseModel):
    title: str = ""


class SessionMemoryRequest(BaseModel):
    memory_disabled: bool = False  # True = 无痕会话（不读不写长期记忆）


class MemoryPatch(BaseModel):
    content: str | None = None
    detail: str | None = None
    type: str | None = None
    scope: str | None = None  # global = 所有会话 / session = 仅来源会话


class PersonaPatchRequest(BaseModel):
    patch: dict[str, Any]


# v0.17.5：人格补丁叶字段校验下沉到服务层（v0.17.6 A-M1）——routes 与
# persona_service.approve_suggestion 共用同一份白名单/类型表，避免双份维护；
# 脏值一律 400 拒绝，绝不让非法数据进入存储（见 persona_service.validate_persona_patch）。


class LocksRequest(BaseModel):
    fields: list[str]


class RollbackRequest(BaseModel):
    version_id: str


class SettingsPatchRequest(BaseModel):
    settings: dict[str, Any]


class ResolveConflictRequest(BaseModel):
    """冲突裁决（v0.5.0）：action = merge / overwrite / coexist。"""
    action: str
    merged_content: str = ""


class ProfilePatchRequest(BaseModel):
    """用户画像编辑（v0.7.0）：summary 与分项文本均可改，可删除分项。"""
    summary: str | None = None
    item_edits: list[dict[str, Any]] | None = None  # [{id, text}]
    remove_ids: list[str] | None = None


class LLMConfigRequest(BaseModel):
    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    # 模型降级链（v0.16.0）：[{base_url, api_key, model}, …]；
    # 地址/Key 留空复用主模型配置
    fallbacks: list[dict] = []


def _clean_fallback_request(requested: list[dict], saved: list[dict],
                            primary_key: str) -> list[dict]:
    """规范化请求中的备用模型列表（保存/测试共用）。

    丢弃无模型名项；Key 留空或为掩码时复用已保存的同名备用 Key，
    找不到则复用主模型 Key（与主模型 Key 的掩码规则一致）。
    """
    saved_map = {str(f.get("model")): str(f.get("api_key") or "")
                 for f in saved if isinstance(f, dict)}
    out: list[dict] = []
    for fb in (requested or []):
        if len(out) >= providers.MAX_FALLBACKS:
            break
        if not isinstance(fb, dict):
            continue
        model = str(fb.get("model") or "").strip()
        if not model:
            continue
        key = str(fb.get("api_key") or "").strip()
        if not key or key.startswith("****"):
            key = saved_map.get(model) or primary_key
        out.append({"base_url": str(fb.get("base_url") or "").strip(),
                    "api_key": key, "model": model})
    return out


class EmbeddingConfigRequest(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    dim: int = 0


class ModelListRequest(BaseModel):
    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    kind: str = "llm"  # llm = 聊天模型服务 / embedding = 向量化模型服务


class QQConfigRequest(BaseModel):
    app_id: str = ""
    app_secret: str = ""
    enabled: bool = False


class DeleteConfirmRequest(BaseModel):
    confirm: str = ""


class SafetyReportRequest(BaseModel):
    content: str = ""
    reason: str = ""


class IdentityCreateRequest(BaseModel):
    """新建人格（v0.9.0 多人格）。"""
    name: str = ""


class IdentityPatchRequest(BaseModel):
    """重命名人格。"""
    name: str


class TTSSpeakRequest(BaseModel):
    """语音朗读（v0.9.0：Windows 本地 System.Speech，离线）。"""
    # v0.17.6（B-L2）：长度上限——超长文本 base64 后拼进 PowerShell
    # -Command 会超 Windows 32767 字符命令行上限 → OSError → 误导文案
    # 「语音合成组件不可用」。Pydantic 校验直接 422 拒绝（2000 字约当
    # 单条 AI 回复上限，覆盖前端逐条朗读的实际用量）。
    text: str = Field(default="", max_length=2000)
    voice: str = ""  # 空 = 系统默认；仅接受已安装音色白名单


class ImportantDateRequest(BaseModel):
    """登记重要日子（v0.15.0：主动关心重要日子感知）。"""
    label: str
    date: str  # YYYY-MM-DD
    recurring: bool = True  # True = 每年按月日提醒；False = 一次性
    note: str = ""


class ImportantDatePatchRequest(BaseModel):
    """部分更新重要日子；未提供的字段保持不变。"""
    label: str | None = None
    date: str | None = None
    recurring: bool | None = None
    note: str | None = None


class MoodSetRequest(BaseModel):
    """心情打卡（v0.16.0）：mood 为五档键，note 可选（加密存储）。"""
    mood: str
    note: str = ""


# ── 健康与统计 ──

_session_id_cache: tuple[bool, int | None] = (False, None)


def _windows_session_id() -> int | None:
    """当前进程的 Windows 终端会话 ID（v0.17.6 H-1a）。

    快速用户切换/RDP 多登录时，回环端口 8700 是机器级共享的：会话 B
    的壳可能探测到会话 A 的健康后端并「复用」，从而把 A 的 token 注入
    给 B 的前端——B 即获得 A 全部数据的读写能力（跨用户隐私串扰）。
    壳侧据此字段比对自身会话 ID，不一致即拒绝复用。非 Windows 或
    查询失败返回 None（壳侧视为「未知」，向后兼容旧后端）。进程生命周期
    内会话 ID 不变，故做一次性缓存。
    """
    global _session_id_cache
    resolved, sid = _session_id_cache
    if not resolved:
        sid = None
        try:
            import ctypes
            value = ctypes.c_uint32()
            ok = ctypes.windll.kernel32.ProcessIdToSessionId(  # type: ignore[attr-defined]
                ctypes.windll.kernel32.GetCurrentProcessId(),  # type: ignore[attr-defined]
                ctypes.byref(value))
            sid = int(value.value) if ok else None
        except Exception:
            sid = None
        _session_id_cache = (True, sid)
    return sid


@router.get("/health")
async def health(request: Request):
    # v0.8.0：附带存储加密状态（前端据此警示明文降级；Rust 壳只读
    # app/version，新增字段向后兼容）
    # v0.17.1（L8）：附带安全数据文件状态——false 表示危机关键词/资源
    # 处于空壳降级（聊天不受影响），无需翻日志即可发现
    # v0.17.6（H-1a）：附带终端会话 ID——Rust 壳拒绝跨会话复用后端
    enc = crypto.get_status()
    return {"status": "ok", "app": "Memora", "version": __version__,
            "time": datetime.now().isoformat(timespec="seconds"),
            "encrypted": enc["encrypted"],
            "encryption_note": enc["reason"],
            "safety_resources_ok": _svc(request).safety.data_ok,
            "session_id": _windows_session_id()}


@router.get("/stats")
async def stats(request: Request):
    svc = _svc(request)
    return {
        "sessions": len(svc.sessions.list_sessions(limit=10000)),
        "memories": svc.memory_service.stats(),
        "audit_count": svc.audit.count(),
        "jobs_pending": svc.jobs.pending_count(),
        "jobs_dead": svc.jobs.dead_count(),
        "llm_configured": svc.llm_configured(),
        "settings": {k: svc.settings.get(k) for k in _SETTINGS_KEYS},
    }


# ── Token 用量统计（v0.14.0）：全场景模型消耗计量 ──

@router.get("/tokens/usage")
async def tokens_usage(request: Request, days: int = 30):
    """用量总览：总计 + 按场景 + 按天（近 N 天）+ 最近明细。"""
    svc = _svc(request)
    return svc.tokens.summary(days=max(1, min(days, 365)))


# ── 重要日子（v0.15.0）：主动关心重要日子感知 ──

@router.get("/dates")
async def list_important_dates(request: Request):
    svc = _svc(request)
    return {"dates": svc.important_dates.list_all()}


@router.get("/dates/upcoming")
async def upcoming_important_dates(request: Request,
                                   days: int = Query(default=7, ge=0, le=90)):
    """未来 N 天内（含今天）将发生的重要日子，附下次发生日与距今天数。"""
    svc = _svc(request)
    return {"dates": svc.important_dates.upcoming(days)}


@router.post("/dates")
async def create_important_date(req: ImportantDateRequest, request: Request):
    svc = _svc(request)
    if not (req.label or "").strip():
        raise HTTPException(400, "重要日子名称不能为空")
    try:
        item = svc.important_dates.add(req.label, req.date, req.recurring,
                                       req.note)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    svc.audit.add("dates.created", object_type="important_date",
                  object_id=str(item.get("id", "")), actor="user")
    return {"date": item}


@router.patch("/dates/{date_id}")
async def update_important_date(date_id: str,
                                req: ImportantDatePatchRequest,
                                request: Request):
    svc = _svc(request)
    if req.label is not None and not (req.label or "").strip():
        raise HTTPException(400, "重要日子名称不能为空")
    try:
        item = svc.important_dates.update(
            date_id, label=req.label, date_str=req.date,
            recurring=req.recurring, note=req.note)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if item is None:
        raise HTTPException(404, "重要日子不存在")
    svc.audit.add("dates.updated", object_type="important_date",
                  object_id=date_id, actor="user")
    return {"date": item}


@router.delete("/dates/{date_id}")
async def delete_important_date(date_id: str, request: Request):
    svc = _svc(request)
    if not svc.important_dates.delete(date_id):
        raise HTTPException(404, "重要日子不存在")
    svc.audit.add("dates.deleted", object_type="important_date",
                  object_id=date_id, actor="user")
    return {"ok": True}


# ── 陪伴统计（v0.15.0）：依赖平衡提醒 ──

@router.get("/companion/balance")
async def companion_balance(request: Request):
    """依赖平衡提醒：近 7 天统计 + 温和提醒（纯本地规则，零模型消耗）。"""
    svc = _svc(request)
    return companion_service.weekly_report(svc)


# ── 心情日历（v0.16.0）：用户本人打卡 + 本地活动标注 ──

@router.get("/mood/calendar")
async def mood_calendar(request: Request, month: str = Query(default="")):
    """某月心情日历：逐日打卡 + 活动标注（消息量/深夜量/重要日子）。

    month 为 YYYY-MM（缺省本月）；心情永远由用户本人记录，AI 不推断。
    """
    svc = _svc(request)
    try:
        return companion_service.mood_calendar(svc, month)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/companion/monthly")
async def companion_monthly(request: Request,
                            month: str = Query(default="")):
    """陪伴月报（v0.16.0）：某月本地聚合小结（纯本地统计，零模型消耗）。"""
    svc = _svc(request)
    try:
        return companion_service.monthly_report(svc, month)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.put("/mood/{day}")
async def set_mood(day: str, req: MoodSetRequest, request: Request):
    """打卡/更新某天心情（同日重复提交覆盖）；未来日期拒绝。"""
    svc = _svc(request)
    d = parse_date(day)
    if d is None:
        raise HTTPException(400, f"日期格式不正确（应为 YYYY-MM-DD）：{day}")
    if d > date.today():
        raise HTTPException(400, "不能打卡未来的日期")
    try:
        entry = svc.moods.set_entry(day, req.mood, req.note)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    # 审计只记「哪天打过卡」，不带心情与备注内容（备注加密保护的一致性）
    svc.audit.add("mood.recorded", object_type="mood", object_id=day,
                  actor="user")
    return {"entry": entry}


@router.delete("/mood/{day}")
async def delete_mood(day: str, request: Request):
    """删除某天的打卡；该日无打卡返回 404。"""
    svc = _svc(request)
    if not svc.moods.delete(day):
        raise HTTPException(404, "该日没有心情打卡")
    svc.audit.add("mood.deleted", object_type="mood", object_id=day,
                  actor="user")
    return {"ok": True}


# ── 后台任务死信（v0.6.0）：重试超限的 outbox 任务人工处置 ──

@router.get("/jobs/dead")
async def list_dead_jobs(request: Request):
    """死信任务列表：失败超过重试上限的后台任务（挂起不阻塞队列）。"""
    svc = _svc(request)
    return {"dead_letters": svc.jobs.dead_letters(),
            "count": svc.jobs.dead_count()}


@router.post("/jobs/{job_id}/retry")
async def retry_dead_job(job_id: str, request: Request):
    """人工重试死信任务：重置为 pending 并清零重试计数。"""
    svc = _svc(request)
    if not svc.jobs.retry_dead(job_id):
        raise HTTPException(404, "死信任务不存在")
    return {"ok": True}


@router.delete("/jobs/{job_id}")
async def discard_dead_job(job_id: str, request: Request):
    """丢弃死信任务（物理删行）。"""
    svc = _svc(request)
    if not svc.jobs.discard_dead(job_id):
        raise HTTPException(404, "死信任务不存在")
    return {"ok": True}


# ── 会话（设计书 §5.2）──

@router.get("/sessions")
async def list_sessions(request: Request):
    svc = _svc(request)
    sessions = svc.session_service.list_sessions()
    # 附「仅本会话」记忆计数（前端删除会话确认框提示用）
    counts = svc.memories.count_session_scoped()
    for s in sessions:
        s["scoped_memory_count"] = counts.get(s["id"], 0)
    return {"sessions": sessions}


@router.post("/sessions")
async def create_session(req: SessionCreateRequest, request: Request):
    svc = _svc(request)
    return {"session": svc.session_service.create(req.title)}


@router.get("/sessions/{session_id}")
async def get_session(session_id: str, request: Request,
                      limit: int = Query(default=200, ge=1, le=1000)):
    svc = _svc(request)
    session = svc.session_service.get(session_id)
    if not session:
        raise HTTPException(404, "会话不存在")
    messages = svc.session_service.get_messages(session_id, limit)
    summary = svc.sessions.get_summary(session_id)
    return {"session": session, "messages": messages, "summary": summary}


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str, request: Request,
                         delete_memories: bool = Query(default=False)):
    """删除会话及其全部消息。

    delete_memories=true 时一并级联清理该会话名下所有「仅本会话」记忆
    （全局记忆保留）；前端删除确认框会先提示将被清理的记忆条数。
    """
    svc = _svc(request)
    if not svc.session_service.get(session_id):
        raise HTTPException(404, "会话不存在")
    cascade: list[dict] = []
    if delete_memories:
        cascade = svc.memory_service.delete_session_scoped(session_id)
    svc.session_service.delete(session_id)
    # v0.15.0：主动关心指定目标恰为本会话时清回「自动」，
    # 避免设置页残留指向已删除会话的失效选项
    if str(svc.settings.get("proactive_target", "") or "") == session_id:
        svc.settings.set("proactive_target", "")
    return {"ok": True, "deleted_memories": len(cascade)}


@router.delete("/sessions/{session_id}/messages/{message_id}")
async def delete_message(session_id: str, message_id: str, request: Request):
    svc = _svc(request)
    # v0.17.5：校验消息确属该会话——防止路径错配跨会话误删
    if not svc.session_service.delete_message(message_id,
                                              session_id=session_id):
        raise HTTPException(404, "消息不存在")
    return {"ok": True}


@router.get("/sessions/{session_id}/export")
async def export_session_markdown(session_id: str, request: Request):
    """会话导出为 Markdown（v0.9.0：纪念/分享回忆，纯文本离线）。"""
    svc = _svc(request)
    md = svc.session_service.export_markdown(session_id)
    if md is None:
        raise HTTPException(404, "会话不存在")
    session = svc.session_service.get(session_id) or {}
    safe_title = "".join(
        c for c in (session.get("title") or "会话")
        if c not in '\\/:*?"<>|').strip()[:40] or "会话"
    filename = f"memora-{safe_title}-{datetime.now():%Y%m%d}.md"
    svc.audit.add("session.exported", object_type="session",
                  object_id=session_id)
    # RFC 5987：中文文件名须百分号编码（HTTP 头仅 latin-1）
    from urllib.parse import quote
    return Response(
        content=md.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition":
                 f"attachment; filename*=UTF-8''{quote(filename)}"})


@router.patch("/sessions/{session_id}/memory")
async def set_session_memory(session_id: str, req: SessionMemoryRequest,
                             request: Request):
    """切换无痕会话：开启后本会话不读取、也不写入长期记忆。"""
    svc = _svc(request)
    if not svc.session_service.set_memory_disabled(session_id,
                                                   req.memory_disabled):
        raise HTTPException(404, "会话不存在")
    return {"ok": True, "session": svc.session_service.get(session_id)}


# ── 聊天（设计书 §10.1：SSE 流式）──

@router.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    svc = _svc(request)
    # 重新生成模式允许空消息（提问从原会话记录取回，v0.9.0）；
    # 带图片时亦允许空文本（v0.10.0 图片理解）
    if not (req.message or "").strip() and not req.regenerate \
            and not (req.image or "").strip():
        raise HTTPException(400, "消息不能为空")
    # v0.17.6（A-L2）：登记在途聊天流——数据清除进行中时拒绝新流，
    # 避免清除与生成并发读写正在删除的数据。
    if not svc.begin_chat_stream():
        raise HTTPException(409, "数据清除进行中，请稍后重试")

    async def gen():
        try:
            async for ev in svc.orchestrator.chat(
                    req.session_id, req.message, req.client_context,
                    regenerate_message_id=req.regenerate,
                    image=req.image):
                data = json.dumps(ev["data"], ensure_ascii=False)
                yield f"event: {ev['event']}\ndata: {data}\n\n"
        except Exception as e:  # noqa: BLE001
            # v0.17.6（A-L3）：异常分级外发——LLMError 全文下发有设计依据
            # （多为模型服务侧可读错误/用户可自配置的地址与模型名）；其他
            # 异常（DB 错误/代码缺陷）原文外发会泄漏内部实现细节，改为
            # 泛化消息 + 错误编号，完整堆栈经 logger.exception 留日志。
            if isinstance(e, LLMError):
                logger.warning("聊天流模型错误：%s", e)
                payload = json.dumps({"message": str(e)},
                                     ensure_ascii=False)
            else:
                err_id = uuid.uuid4().hex[:12]
                logger.exception("聊天流异常（错误编号 %s）", err_id)
                payload = json.dumps(
                    {"message": f"服务内部错误，请稍后重试（错误编号 {err_id}）",
                     "trace_id": err_id}, ensure_ascii=False)
            yield f"event: error\ndata: {payload}\n\n"
            # v0.17.2（L3）：补发收尾 done(failed)，与编排器「error 必伴随
            # done」的契约对齐——前端以 done 判定「流已结束」，缺它时客户端
            # 只能等物理流关闭，语义不一致。
            done_payload = json.dumps({"failed": True}, ensure_ascii=False)
            yield f"event: done\ndata: {done_payload}\n\n"
        finally:
            # v0.17.6（A-L2）：流结束/异常/客户端断开（GeneratorExit）三路
            # 都注销在途流计数，与 begin_chat_stream 配对，杜绝计数泄漏。
            svc.end_chat_stream()

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                 "Connection": "keep-alive"})


# ── 记忆（设计书 §10.2）──

@router.get("/memories")
async def list_memories(
        request: Request,
        status: str | None = Query(default=None),
        type: str | None = Query(default=None),
        q: str | None = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0)):
    svc = _svc(request)
    items = svc.memory_service.list_all(status=status, mtype=type,
                                        limit=limit, offset=offset, q=q)
    # 「仅本会话」记忆附上来源会话标题（前端展示用；会话可能已删除→空串）
    titles: dict[str, str] = {}
    for m in items:
        if m.get("scope") == "session" and m.get("session_id"):
            sid = m["session_id"]
            if sid not in titles:
                s = svc.sessions.get_session(sid)
                titles[sid] = (s or {}).get("title", "")
            m["source_title"] = titles[sid]
    return {"memories": items, "stats": svc.memory_service.stats()}


@router.get("/memories/on-this-day")
async def memories_on_this_day(request: Request):
    """那年今日（v0.16.0）：往年今天的同月日创建的记忆（纯本地召回）。"""
    svc = _svc(request)
    return svc.memory_service.on_this_day()


@router.post("/memories/{memory_id}/confirm")
async def confirm_memory(memory_id: str, request: Request):
    svc = _svc(request)
    m = svc.memory_service.confirm(memory_id)
    if not m:
        raise HTTPException(404, "记忆不存在")
    return {"memory": m}


@router.patch("/memories/{memory_id}")
async def patch_memory(memory_id: str, req: MemoryPatch, request: Request):
    svc = _svc(request)
    result = None
    if req.scope is not None:
        if req.scope not in ("global", "session"):
            raise HTTPException(400, "scope 只能是 global 或 session")
        result = svc.memory_service.set_scope(memory_id, req.scope)
        if not result:
            raise HTTPException(404, "记忆不存在")
    if req.content is not None and req.content.strip():
        m = svc.memory_service.update_content(memory_id, req.content.strip())
        if not m:
            raise HTTPException(404, "记忆不存在")
        result = m
    if result is None:
        raise HTTPException(400, "没有可更新的内容")
    return {"memory": result}


@router.delete("/memories/{memory_id}")
async def delete_memory(memory_id: str, request: Request):
    svc = _svc(request)
    if not svc.memory_service.delete(memory_id):
        raise HTTPException(404, "记忆不存在")
    return {"ok": True}


@router.post("/memories/{memory_id}/disable")
async def disable_memory(memory_id: str, request: Request):
    svc = _svc(request)
    m = svc.memory_service.disable(memory_id)
    if not m:
        raise HTTPException(404, "记忆不存在")
    return {"memory": m}


@router.post("/memories/{memory_id}/restore")
async def restore_memory(memory_id: str, request: Request):
    """恢复过期候选（v0.4.1）：回到待确认并重计 14 天有效期。"""
    svc = _svc(request)
    m = svc.memory_service.restore_expired(memory_id)
    if not m:
        raise HTTPException(404, "过期候选不存在或不可恢复")
    return {"memory": m}


@router.post("/memories/{memory_id}/purge")
async def purge_memory(memory_id: str, request: Request):
    """永久删除过期记忆（v0.4.1）：物理删行，非软删除。"""
    svc = _svc(request)
    if not svc.memory_service.purge(memory_id):
        raise HTTPException(404, "过期记忆不存在")
    return {"ok": True}


@router.post("/memories/{memory_id}/resolve-conflict")
async def resolve_conflict(memory_id: str, req: ResolveConflictRequest,
                           request: Request):
    """冲突裁决（v0.5.0）：冲突候选记忆选择 合并/覆盖/并存。

    merge 需附 merged_content（合并后文本）；裁决后本记忆生效、
    冲突标记清除，merge/overwrite 同时软删除冲突记忆。
    """
    svc = _svc(request)
    m = svc.memory_service.resolve_conflict(
        memory_id, req.action, req.merged_content)
    if not m:
        raise HTTPException(404, "冲突记忆不存在或裁决参数无效")
    return {"memory": m}


# ── 全局消息搜索（v0.9.0：跨会话原文关键词检索）──

@router.get("/messages/search")
async def search_messages(
        request: Request,
        q: str = Query(default="", max_length=100),
        limit: int = Query(default=50, ge=1, le=200)):
    """跨全部会话的聊天原文搜索（大小写不敏感，最新在前）。

    消息内容加密落库 → 后端解密后过滤（个人库规模成本可忽略），
    结果附来源会话标题，前端点击可跳转会话。
    """
    svc = _svc(request)
    if not q.strip():
        return {"results": [], "count": 0}
    rows = svc.sessions.search_messages(q, limit=limit)
    return {"results": [
        {"message_id": r["message_id"], "session_id": r["session_id"],
         "session_title": r.get("session_title", ""), "role": r["role"],
         "content": r["content"], "created_at": r["created_at"]}
        for r in rows],
        "count": len(rows)}


# ── 人格（设计书 §10.3）──

@router.get("/persona")
async def get_persona(request: Request):
    svc = _svc(request)
    profile = svc.persona_service.get_or_create()
    # v0.9.0 多人格：附当前激活人格的目录信息（id/name/提议数）
    profile["identity"] = svc.persona_service.get_active_identity()
    return profile


@router.patch("/persona")
async def patch_persona(req: PersonaPatchRequest, request: Request):
    svc = _svc(request)
    if not req.patch:
        raise HTTPException(400, "patch 不能为空")
    # v0.17.5：边界类型校验——脏值不得落库（v0.17.6：校验表已下沉服务层，
    # 与提议采纳路径共用，见 persona_service.validate_persona_patch）
    try:
        validate_persona_patch(req.patch)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    result = svc.persona_service.update_by_user(req.patch)
    return result


@router.get("/persona/versions")
async def list_persona_versions(request: Request):
    svc = _svc(request)
    return {"versions": svc.persona_service.list_versions()}


@router.post("/persona/rollback")
async def rollback_persona(req: RollbackRequest, request: Request):
    svc = _svc(request)
    try:
        result = svc.persona_service.rollback(req.version_id)
    except ValueError:
        raise HTTPException(404, "版本不存在") from None
    return result


@router.post("/persona/locks")
async def set_persona_locks(req: LocksRequest, request: Request):
    svc = _svc(request)
    return svc.persona_service.set_locks(req.fields)


@router.get("/intimacy")
async def get_intimacy(request: Request):
    """当前亲密度（只读）— LLM 按最近聊天内容自动评估，不可手动修改。"""
    svc = _svc(request)
    return svc.intimacy_service.current()


@router.get("/intimacy/history")
async def get_intimacy_history(
        request: Request,
        limit: int = Query(default=20, ge=1, le=200)):
    """亲密度评估历史（最新在前），用于趋势展示。"""
    svc = _svc(request)
    return {"history": svc.intimacies.list_recent(limit=limit),
            "current": svc.intimacy_service.current()}


@router.post("/persona/suggestions/{suggestion_id}/approve")
async def approve_suggestion(suggestion_id: str, request: Request):
    svc = _svc(request)
    try:
        result = svc.persona_service.approve_suggestion(suggestion_id)
    except ValueError as e:
        # v0.17.6（A-M1）：非法提议（LLM 脏输出/历史残留）拒绝采纳，
        # 提议已移出待确认并记审计（persona.suggestion_invalid）
        raise HTTPException(400, str(e)) from e
    if result is None:
        raise HTTPException(404, "提议不存在")
    return result


@router.post("/persona/suggestions/{suggestion_id}/reject")
async def reject_suggestion(suggestion_id: str, request: Request):
    svc = _svc(request)
    if not svc.persona_service.reject_suggestion(suggestion_id):
        raise HTTPException(404, "提议不存在")
    return {"ok": True}


# ── 多人格管理（v0.9.0）：目录 / 新建 / 重命名 / 切换 / 删除 ──

@router.get("/persona/identities")
async def list_persona_identities(request: Request):
    """全部人格目录（激活在前）+ 当前激活 ID。"""
    svc = _svc(request)
    return {"identities": svc.persona_service.list_identities(),
            "active_id": svc.personas.get_active_id()}


@router.post("/persona/identities")
async def create_persona_identity(req: IdentityCreateRequest,
                                  request: Request):
    """新建人格（默认模板）并立即激活；返回新人格档案视图。"""
    svc = _svc(request)
    try:
        profile = svc.persona_service.create_identity(req.name)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"profile": profile,
            "identity": svc.persona_service.get_active_identity()}


@router.patch("/persona/identities/{persona_id}")
async def rename_persona_identity(persona_id: str,
                                  req: IdentityPatchRequest,
                                  request: Request):
    svc = _svc(request)
    if not svc.persona_service.rename_identity(persona_id, req.name):
        raise HTTPException(400, "名称无效或人格不存在")
    return {"ok": True}


@router.post("/persona/identities/{persona_id}/activate")
async def activate_persona_identity(persona_id: str, request: Request):
    """切换激活人格：聊天、人格卡、AI 提议全部跟随切换。"""
    svc = _svc(request)
    profile = svc.persona_service.activate_identity(persona_id)
    if profile is None:
        raise HTTPException(404, "人格不存在")
    return {"profile": profile,
            "identity": svc.persona_service.get_active_identity()}


@router.delete("/persona/identities/{persona_id}")
async def delete_persona_identity(persona_id: str, request: Request):
    """删除人格（v0.12.0 级联物理删除：其记忆/会话/亲密度/画像一并
    硬删，不可恢复）；最后一个人格不可删。"""
    svc = _svc(request)
    try:
        if not svc.persona_service.delete_identity(persona_id):
            raise HTTPException(404, "人格不存在")
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "active_id": svc.personas.get_active_id()}


@router.get("/persona/identities/{persona_id}/card")
async def export_persona_card(persona_id: str, request: Request):
    """导出人格卡（v0.15.0）：.memora 文件（JSON 内容），换机/分享用。

    只含人格档案与锁定字段，不含聊天记录/记忆/版本历史；档案含用户
    偏好与记忆摘要，前端导出前有分享提示。
    """
    svc = _svc(request)
    try:
        card = svc.persona_service.export_card(persona_id)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    filename = f"memora-persona-{card.get('name') or persona_id}.memora"
    payload = json.dumps(card, ensure_ascii=False, indent=2)
    # 中文文件名按 RFC 5987 编码；ASCII 回退名保证旧客户端兼容
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition":
                 f"attachment; filename=\"memora-persona.memora\"; "
                 f"filename*=UTF-8''{quote(filename)}"})


@router.post("/persona/identities/import-card")
async def import_persona_card(request: Request):
    """导入人格卡（v0.15.0）：请求体为 .memora 文件 JSON 原文。

    一律建为新人格（不覆盖现有）；不改变当前激活人格。
    """
    svc = _svc(request)
    try:
        card = await request.json()
    except Exception:
        raise HTTPException(400, "文件不是有效的 JSON（请选择 Memora 人格卡文件）") from None
    try:
        entry = svc.persona_service.import_card(card)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"identity": entry,
            "active_id": svc.personas.get_active_id()}


# ── 用户画像（v0.7.0：聚合已确认记忆生成候选，用户确认后注入）──

@router.get("/profile")
async def get_user_profile(request: Request):
    """画像视图：主行状态 + 分项（含来源追溯快照）+ 可生成性。"""
    svc = _svc(request)
    return svc.profile_service.view()


@router.post("/profile/generate")
async def generate_user_profile(request: Request):
    """手动生成画像候选（异步任务；记忆不足/未配置模型/未成年/不记忆模式拒绝）。"""
    svc = _svc(request)
    result = await svc.profile_service.generate()
    if not result.get("ok"):
        raise HTTPException(400, result.get("message", "无法生成画像"))
    return result


@router.post("/profile/confirm")
async def confirm_user_profile(request: Request):
    """确认候选画像 → 生效注入（版本 +1，旧版归档；无候选返回 404）。"""
    svc = _svc(request)
    p = svc.profile_service.confirm()
    if p is None:
        raise HTTPException(404, "没有待确认的画像候选")
    return {"profile": p, **{k: v for k, v in svc.profile_service.view().items()
                             if k != "profile"}}


@router.patch("/profile")
async def patch_user_profile(req: ProfilePatchRequest, request: Request):
    """编辑画像（摘要 ≤120 字、分项 ≤60 字；可删除分项；标记已编辑）。"""
    svc = _svc(request)
    # v0.12.0：画像按人格隔离——存在性检查针对激活人格的画像行
    if svc.profiles.get(svc.personas.get_active_id()) is None:
        raise HTTPException(404, "画像不存在")
    p = svc.profile_service.update_profile(
        summary=req.summary, item_edits=req.item_edits,
        remove_ids=req.remove_ids)
    if p is None:
        raise HTTPException(400, "没有可更新的合法内容"
                                 "（摘要 ≤120 字、分项 ≤60 字）")
    return {"profile": p, **{k: v for k, v in svc.profile_service.view().items()
                             if k != "profile"}}


@router.post("/profile/disable")
async def disable_user_profile(request: Request):
    """关闭画像：停止注入（数据保留，可重新生成/确认）。"""
    svc = _svc(request)
    p = svc.profile_service.disable()
    if p is None:
        raise HTTPException(404, "画像不存在")
    return {"profile": p}


@router.delete("/profile")
async def delete_user_profile(request: Request):
    """删除画像：物理清空画像、分项与版本历史（不可恢复）。"""
    svc = _svc(request)
    if not svc.profile_service.delete():
        raise HTTPException(404, "画像不存在")
    return {"ok": True}


# ── 隐私（设计书 §10.4 / §5.7）──

@router.get("/settings")
async def get_settings(request: Request):
    svc = _svc(request)
    return {"settings": svc.settings.get_all()}


@router.patch("/settings")
async def patch_settings(req: SettingsPatchRequest, request: Request):
    svc = _svc(request)
    changed = []
    # 记忆开关旧值（v0.4.1：关闭期间产生的消息不补抽——重开时锁定全体
    # 会话的抽取位点，与无痕会话切换同一承诺）
    old_memory_enabled = bool(svc.settings.get("memory_enabled", True))
    for key, value in req.settings.items():
        if key not in _SETTINGS_KEYS:
            continue
        expected = _SETTINGS_KEYS[key]
        if not isinstance(value, expected) or (
                expected is int and isinstance(value, bool)):
            raise HTTPException(400, f"设置项 {key} 类型不正确")
        # v0.17.6（A-M3）：no_memory_topics 元素级校验——全元素须为非空
        # str 且限长；脏元素（int/dict）会经「同步进人格边界」污染
        # boundaries.no_memory_topics，消费点（提示词编译 join / 记忆抽取
        # 话题过滤）随即抛 TypeError 全站聊天瘫痪
        if key == "no_memory_topics" and not is_valid_topic_list(value):
            raise HTTPException(
                400, "不记忆话题须为非空字符串列表"
                     f"（单项 ≤ {TOPIC_MAX_LEN} 字）")
        svc.settings.set(key, value)
        changed.append(key)
    if "memory_enabled" in changed and \
            not old_memory_enabled and svc.settings.get("memory_enabled", True):
        try:
            n = svc.sessions.advance_all_extract_upto()
            logger.info("记忆重新开启：锁定 %d 个会话的抽取位点"
                        "（不记忆期间的消息不补抽）", n)
        except Exception:
            logger.exception("记忆重开位点锁定失败")
    if changed:
        svc.audit.add("settings.updated", object_type="settings",
                      object_id="local", detail={"changed": changed})
        # 留存天数变化 → 立即执行清理；不记忆话题 → 同步人格边界
        if "retention_days" in changed:
            try:
                svc.session_service.cleanup_retention()
            except Exception:
                logger.exception("留存清理失败")
        if "no_memory_topics" in changed:
            topics = svc.settings.get("no_memory_topics", []) or []
            profile = svc.persona_service.get_or_create()
            persona = profile["persona"]
            persona.setdefault("boundaries", {})["no_memory_topics"] = topics
            # v0.17.5 修复：save_profile 的 user_id 默认 "local"，而此处 profile
            # 是激活人格的档案——漏传 user_id 会把激活人格的完整 JSON 写入 local
            # 行（覆盖默认人格文件），且激活人格自身的 boundaries 反而没写入。
            svc.personas.save_profile(
                persona, user_id=profile["user_id"],
                locked_fields=profile.get("locked_fields"),
                pending=profile.get("pending"))
    return {"settings": svc.settings.get_all(), "changed": changed}


@router.post("/data/export")
async def export_data(request: Request):
    svc = _svc(request)
    try:
        data = svc.export_all()
    except ExportIntegrityError as e:
        # v0.17.6（H-1b）：解密失败即中止——宁可不产出，也不产出空内容备份
        raise HTTPException(
            409, f"导出已中止：{e.failures} 条数据无法解密（加密密钥缺失或"
                 f"数据损坏）。这是为了防止生成内容被掏空的备份；请到「隐私」"
                 f"页检查加密状态，如有 secret.key 备份请先恢复再导出。") from e
    svc.audit.add("data.exported", object_type="user", object_id="local",
                  detail={"sections": list(data.keys())})
    filename = f"memora-export-{datetime.now():%Y%m%d-%H%M%S}.json"
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/data/import")
async def import_data(request: Request):
    """从备份文件恢复数据（v0.9.0，与 /data/export 互逆）。

    请求体为导出 JSON 原文（前端读文件后 POST）。合并语义：按 ID
    合并不覆盖本地已有数据；人格导入为独立新人格。返回导入报告。
    """
    svc = _svc(request)
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "文件不是有效的 JSON（请选择 Memora 导出的备份文件）") from None
    try:
        report = svc.import_all(data, settings_keys=_SETTINGS_KEYS)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "report": report}


@router.post("/data/backup")
async def create_backup(request: Request):
    """立即生成一份本机备份（v0.16.0；定时自动备份的手动触发）。

    备份写入 data_dir/backups/（明文 JSON，与手动导出一致），
    按保留份数策略自动清理旧份。
    """
    svc = _svc(request)
    try:
        info = backup_service.run_backup(svc)
    except ExportIntegrityError as e:
        # v0.17.6（H-1b）：与 /data/export 同口径——解密失败拒绝产出备份，
        # 保留策略不运行（完好旧份不被空备份淘汰）
        raise HTTPException(
            409, f"备份已中止：{e.failures} 条数据无法解密（加密密钥缺失或"
                 f"数据损坏）。这是为了防止生成内容被掏空的备份；请到「隐私」"
                 f"页检查加密状态，如有 secret.key 备份请先恢复再备份。") from e
    except OSError as e:
        raise HTTPException(500, f"备份失败：{e}") from e
    return {"ok": True, **info}


@router.get("/data/backups")
async def list_backups(request: Request):
    """本机备份清单（新→旧）：文件名/大小/生成时间。"""
    svc = _svc(request)
    return {"backups": backup_service.list_backups(svc)}


@router.delete("/data/backups/{name}")
async def delete_backup(name: str, request: Request):
    """删除单个本机备份（v0.16.0）。"""
    svc = _svc(request)
    if not backup_service.is_backup_name(name):
        raise HTTPException(400, "备份文件名不合法")
    if not backup_service.delete_backup(svc, name):
        raise HTTPException(404, "备份不存在")
    svc.audit.add("data.backup.deleted", object_type="user",
                  object_id="local", detail={"file": name})
    return {"ok": True}


@router.post("/data/backups/{name}/restore")
async def restore_backup(name: str, request: Request):
    """从本机备份恢复（v0.16.0；合并语义与 /data/import 相同）。"""
    svc = _svc(request)
    if not backup_service.is_backup_name(name):
        raise HTTPException(400, "备份文件名不合法")
    path = Path(svc.data_dir) / backup_service.BACKUP_DIR_NAME / name
    if not path.is_file():
        raise HTTPException(404, "备份不存在")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(400, "备份文件损坏，无法读取") from None
    try:
        report = svc.import_all(data, settings_keys=_SETTINGS_KEYS)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "report": report}


@router.post("/data/delete")
async def delete_all_data(req: DeleteConfirmRequest, request: Request):
    svc = _svc(request)
    if req.confirm.strip() != "删除":
        raise HTTPException(400, "请输入「删除」以确认此不可逆操作")
    # v0.17.6（A-L2）：清除登记——存在在途聊天流时拒绝（409），防止清除与
    # 生成并发读写正被删除的数据；置清除标志后新流亦被拒（双向互斥）。
    if not svc.begin_wipe():
        raise HTTPException(409, "有对话正在进行中，请等当前回复完成后重试")
    try:
        counts = svc.wipe_user_data()
    finally:
        svc.end_wipe()
    return {"ok": True, "wiped": counts}


@router.get("/audit")
async def list_audit(
        request: Request,
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        event_type: str | None = Query(default=None)):
    svc = _svc(request)
    return {"events": svc.audit.list_events(limit, offset, event_type),
            "total": svc.audit.count()}


# ── 安全（设计书 §10.5）──

@router.get("/safety/resources")
async def safety_resources(request: Request):
    svc = _svc(request)
    return svc.safety.resources()


@router.post("/safety/report")
async def safety_report(req: SafetyReportRequest, request: Request):
    svc = _svc(request)
    svc.audit.add("safety.reported", object_type="user", object_id="local",
                  detail={"reason": req.reason[:200],
                          "content": req.content[:500]})
    return {"ok": True,
            "message": "已记录你的反馈。Memora 不是医疗服务；"
                       "如遇心理危机请拨打 12356 或前往就近医院精神科。"}


# ── 模型配置（设计书 §11：模型适配层）──

def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 4:
        return "****"
    return "****" + key[-4:]


@router.get("/config/providers")
async def list_provider_catalog():
    return {"providers": providers.list_providers()}


@router.get("/config/llm")
async def get_llm_config(request: Request):
    svc = _svc(request)
    s = providers.load_llm_settings(svc.data_dir)
    return {"provider": s.provider, "base_url": s.base_url,
            "api_key": _mask_key(s.api_key), "model": s.model,
            # 降级链回显（v0.16.0）：备用 Key 同样掩码
            "fallbacks": [{"base_url": f.get("base_url", ""),
                           "api_key": _mask_key(f.get("api_key", "")),
                           "model": f.get("model", "")}
                          for f in s.fallbacks],
            "configured": s.is_configured()}


@router.post("/config/llm")
async def save_llm_config(req: LLMConfigRequest, request: Request):
    svc = _svc(request)
    old = providers.load_llm_settings(svc.data_dir)
    # 前端回传掩码密钥或留空 → 保留已存密钥
    api_key = req.api_key
    if not api_key or api_key.startswith("****"):
        api_key = old.api_key
    if req.provider and req.provider not in providers.PROVIDER_CATALOG:
        raise HTTPException(400, "未知的模型供应商")
    fallbacks = _clean_fallback_request(req.fallbacks, old.fallbacks,
                                        api_key)
    s = providers.LLMSettings(provider=req.provider, base_url=req.base_url,
                              api_key=api_key, model=req.model,
                              fallbacks=fallbacks)
    providers.save_llm_settings(svc.data_dir, s)
    return {"ok": True, "configured": s.is_configured()}


@router.post("/config/llm/test")
async def test_llm_config(req: LLMConfigRequest, request: Request):
    svc = _svc(request)
    # 用请求中的配置测试；留空字段回退到已保存配置
    saved = providers.load_llm_settings(svc.data_dir)
    base = req.base_url.strip() or saved.base_url or (
        providers.PROVIDER_CATALOG[req.provider].base_url
        if req.provider in providers.PROVIDER_CATALOG else "")
    key = req.api_key if (req.api_key and not req.api_key.startswith("****")) \
        else saved.api_key
    model = req.model.strip() or saved.model
    if not base or not model:
        return {"ok": False, "message": "请先填写服务地址和模型名称"}
    # 降级链一并测试（v0.16.0）：备用 Key 掩码/留空按保存值解析
    fallbacks = _clean_fallback_request(req.fallbacks, saved.fallbacks, key)
    client = LLMClient(base, key, model, record_usage=svc.tokens.record,
                       fallbacks=fallbacks)
    ok, message = await client.test_connection()
    return {"ok": ok, "message": message}


# ── 语义检索配置（混合检索：Embedding + sqlite-vec）──

@router.get("/config/embedding")
async def get_embedding_config(request: Request):
    svc = _svc(request)
    s = providers.load_embedding_settings(svc.data_dir)
    chat = providers.load_llm_settings(svc.data_dir)
    base, _, model = providers.resolve_embeddings(s, chat)
    return {
        "base_url": s.base_url,
        "api_key": _mask_key(s.api_key),
        "model": s.model,
        "dim": s.dim,
        # 生效端点（base_url 留空时复用聊天模型端点）
        "effective_base_url": base,
        "effective_model": model,
        **svc.embedding_status(),
    }


@router.post("/config/embedding")
async def save_embedding_config(req: EmbeddingConfigRequest, request: Request):
    svc = _svc(request)
    old = providers.load_embedding_settings(svc.data_dir)
    # 前端回传掩码密钥或留空 → 保留已存密钥
    api_key = req.api_key
    if not api_key or api_key.startswith("****"):
        api_key = old.api_key
    s = providers.EmbeddingSettings(
        base_url=req.base_url.strip(), api_key=api_key,
        model=req.model.strip(), dim=max(0, int(req.dim or 0)))
    providers.save_embedding_settings(svc.data_dir, s)
    svc.audit.add("settings.updated", object_type="embedding",
                  object_id="local", detail={"model": s.model})
    chat = providers.load_llm_settings(svc.data_dir)
    base, _, model = providers.resolve_embeddings(s, chat)
    return {"ok": True, "configured": bool(base and model)}


@router.post("/config/embedding/test")
async def test_embedding_config(req: EmbeddingConfigRequest, request: Request):
    svc = _svc(request)
    saved = providers.load_embedding_settings(svc.data_dir)
    chat = providers.load_llm_settings(svc.data_dir)
    # 留空字段回退到已保存配置；base_url 仍空则复用聊天模型端点
    emb = providers.EmbeddingSettings(
        base_url=req.base_url.strip() or saved.base_url,
        api_key=req.api_key
        if (req.api_key and not req.api_key.startswith("****"))
        else saved.api_key,
        model=req.model.strip() or saved.model,
        dim=req.dim)
    base, key, model = providers.resolve_embeddings(emb, chat)
    if not base or not model:
        return {"ok": False, "message": "请先填写 Embedding 模型名称"
                                       "（服务地址可留空以复用聊天模型端点）"}
    client = EmbeddingClient(base, key, model,
                             record_usage=svc.tokens.record)
    ok, message, dim = await client.test_connection()
    return {"ok": ok, "message": message, "dim": dim}


# ── QQ 机器人（QQ 开放平台机器人，qq-botpy-sdk）──

@router.get("/config/qq")
async def get_qq_config(request: Request):
    svc = _svc(request)
    s = qq_bot.load_qq_settings(svc.data_dir)
    runner = getattr(request.app.state, "qq_runner", None)
    st = runner.status() if runner is not None else {
        "running": False, "last_error": "", "started_at": ""}
    return {"app_id": s.app_id, "app_secret": _mask_key(s.app_secret),
            "enabled": s.enabled, "configured": s.is_configured(), **st}


@router.post("/config/qq")
async def save_qq_config(req: QQConfigRequest, request: Request):
    svc = _svc(request)
    old = qq_bot.load_qq_settings(svc.data_dir)
    # 前端回传掩码密钥或留空 → 保留已存密钥
    secret = req.app_secret
    if not secret or secret.startswith("****"):
        secret = old.app_secret
    s = qq_bot.QQBotSettings(app_id=req.app_id.strip(),
                             app_secret=secret.strip(),
                             enabled=bool(req.enabled))
    qq_bot.save_qq_settings(svc.data_dir, s)
    svc.audit.add("settings.updated", object_type="qq_bot",
                  object_id="local", detail={"enabled": s.enabled,
                                             "configured": s.is_configured()})
    runner = getattr(request.app.state, "qq_runner", None)
    if runner is not None:
        # 按新配置幂等重启（未启用/凭据不全时内部停止旧实例并返回 False）。
        # start() 内部对旧线程 join/close 最长阻塞约 10s（见 _stop_locked），
        # 直接在事件循环线程跑会冻结并发的 SSE 聊天流与健康检查——放线程池
        # （start 自带 threading.Lock，跨线程安全）。
        await asyncio.to_thread(runner.start)
    st = runner.status() if runner is not None else {
        "running": False, "last_error": "", "started_at": ""}
    return {"ok": True, "configured": s.is_configured(), **st}


@router.post("/config/qq/test")
async def test_qq_config(req: QQConfigRequest, request: Request):
    """校验 QQ 开放平台凭据（换取 access_token，不发送消息）。"""
    svc = _svc(request)
    saved = qq_bot.load_qq_settings(svc.data_dir)
    # 用请求中的配置测试；掩码/留空字段回退到已保存配置
    app_id = req.app_id.strip() or saved.app_id
    secret = req.app_secret
    if not secret or secret.startswith("****"):
        secret = saved.app_secret
    if not app_id or not secret:
        return {"ok": False, "message": "请先填写 App ID 和 App Secret"}
    ok, message = await qq_bot.verify_credentials(app_id, secret)
    return {"ok": ok, "message": message}


@router.post("/memory/reindex")
async def reindex_memories(request: Request):
    """重建语义索引：清空向量表并入队全量回填（换模型/修索引用）。"""
    svc = _svc(request)
    if not svc.embeddings_configured():
        raise HTTPException(400, "请先配置 Embedding 模型")
    if not svc.vectors.available:
        raise HTTPException(400, "向量索引不可用："
                                f"{svc.vectors.load_error or 'sqlite-vec 未加载'}")
    svc.vectors.clear()
    svc.vectors.clear_error()
    jid = svc.jobs.enqueue("embed_backfill")
    svc.audit.add("memory.reindexed", object_type="memory",
                  object_id="local", detail={"job_id": jid})
    return {"ok": True, "job_id": jid}


# ── 记忆图谱（参照 openakita：相似度边 + LLM 关系边双轨）──

@router.get("/graph")
async def get_graph(request: Request, limit: int = Query(default=0, ge=0, le=500)):
    """图谱可视化数据：{nodes, links, meta}。相似度边即时计算，关系边并入。"""
    svc = _svc(request)
    data = svc.graph_service.build_graph(limit=limit or None)
    # meta 中的 LLM 边开关以实际设置为准（build_graph 内置 False 占位）
    data["meta"]["llm_edges_enabled"] = svc.graph_service.llm_edges_enabled()
    data["meta"]["memory_enabled"] = bool(
        svc.settings.get("memory_enabled", True))
    # 自愈：有节点但向量索引为空（如此前回填失败遗留）且已配置 Embedding
    # → 重新入队回填，避免图谱永远没有相似度边（has_pending 去重防抖）
    m = data["meta"]
    if m["node_count"] > 0 and m["embedded"] == 0 \
            and svc.embeddings_configured():
        if svc.jobs.has_pending("embed_backfill"):
            m["note"] = "向量索引补齐中，稍后刷新查看连线"
        else:
            try:
                svc.jobs.enqueue("embed_backfill")
                m["note"] = "向量索引补齐任务已入队，稍后刷新查看连线"
            except Exception:
                logger.warning("图谱自愈回填入队失败", exc_info=True)
    return data


@router.post("/graph/rebuild-relations")
async def rebuild_graph_relations(request: Request):
    """为全部有效记忆补抽 LLM 关系边（幂等；需开启 graph_llm_edges 且已配置模型）。"""
    svc = _svc(request)
    if not svc.graph_service.llm_edges_enabled():
        raise HTTPException(400, "请先在设置中开启「图谱 LLM 关系边」")
    if not svc.llm_configured():
        raise HTTPException(400, "请先配置聊天模型服务")
    active = [m["id"] for m in svc.memories.active_confirmed()]
    if not active:
        return {"ok": True, "job_id": "", "queued": 0}
    # v0.17.6（A-M2）：分批入队——extract_relations 单批有 64 条安全上限，
    # 此前单任务塞全部 id 会被静默截断：响应虚报受理数，剩余记忆永远没有
    # 图谱边。现按 64 条一批拆分入队（worker 串行消费），queued 与实际
    # 受理数一致；jobs 为批次数（1 批为常态，字段向后兼容）。
    batch = EXTRACT_BATCH_LIMIT
    job_ids = [svc.jobs.enqueue(
        "graph_extract", {"memory_ids": active[i:i + batch]})
        for i in range(0, len(active), batch)]
    svc.audit.add("graph.rebuild", object_type="graph", object_id="local",
                  detail={"job_id": job_ids[0], "count": len(active),
                          "jobs": len(job_ids)})
    return {"ok": True, "job_id": job_ids[0], "queued": len(active),
            "jobs": len(job_ids)}


# ── 模型列表拉取（设置页免手输模型名）──

@router.post("/config/models")
async def list_remote_models(req: ModelListRequest, request: Request):
    """从模型服务拉取可用模型列表（OpenAI 兼容 GET /models）。

    端点解析与「测试连接」一致：留空字段回退已保存配置；
    kind=embedding 时还可回退复用聊天模型端点。
    """
    svc = _svc(request)
    saved = providers.load_llm_settings(svc.data_dir)
    if req.kind == "embedding":
        saved_emb = providers.load_embedding_settings(svc.data_dir)
        base = req.base_url.strip() or saved_emb.base_url
        key = req.api_key \
            if (req.api_key and not req.api_key.startswith("****")) \
            else saved_emb.api_key
        base, key, _ = providers.resolve_embeddings(
            providers.EmbeddingSettings(base_url=base, api_key=key), saved)
    else:
        base = req.base_url.strip() or saved.base_url or (
            providers.PROVIDER_CATALOG[req.provider].base_url
            if req.provider in providers.PROVIDER_CATALOG else "")
        key = req.api_key \
            if (req.api_key and not req.api_key.startswith("****")) \
            else saved.api_key
    if not base:
        raise HTTPException(400, "请先填写 API 地址（或选择供应商）")
    try:
        models = await fetch_model_list(base, key)
    except LLMError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "models": models}


# ── 语音朗读（v0.9.0：Windows System.Speech 本地合成，完全离线）──

@router.get("/tts/voices")
async def tts_voices():
    """系统已安装语音包列表（空 = 无可用语音/非 Windows）。"""
    from ..core import tts
    voices = tts.list_voices()
    return {"voices": voices, "available": bool(voices),
            "supported": tts.supported()}


@router.post("/tts/speak")
def tts_speak(req: TTSSpeakRequest):
    """朗读一段文本（同步端点：FastAPI 自动放线程池，不阻塞事件循环）。"""
    from ..core import tts
    ok, message = tts.speak(req.text, req.voice)
    return {"ok": ok, "message": message}


# ── 本地语音识别（v0.11.0：sherpa-onnx 全离线；桌面麦克风输入 / QQ 语音兜底共用）──

@router.get("/asr/status")
async def asr_status(request: Request):
    """功能状态：available = 组件与模型就绪；enabled = 用户未关闭。"""
    svc = _svc(request)
    from ..core import asr
    return {"available": asr.available(),
            "enabled": bool(svc.settings.get("asr_enabled", True))}


@router.get("/proactive/last")
async def proactive_last(request: Request):
    """最近一条主动关心消息的生成时间（v0.11.0）。

    桌面壳（Rust）轮询此端点弹托盘通知；鉴权豁免（只含时间戳，
    无任何用户数据，同 /health 的处理）。
    """
    svc = _svc(request)
    return {"last_at": str(svc.settings.get("proactive_last_at", "") or "")}


@router.get("/pet/state")
async def pet_state(request: Request):
    """桌面宠物开关状态（v0.17.0）。

    桌面壳（Rust）轮询此端点决定宠物窗口的创建/销毁；鉴权豁免
    （只含一个布尔开关，无任何用户数据，同 /proactive/last 的处理）。
    """
    svc = _svc(request)
    return {"enabled": bool(svc.settings.get("pet_enabled", False))}


@router.get("/whisper/state")
async def whisper_state(request: Request):
    """耳语状态（v0.17.0）：开关 + 发送完成通知时间戳。

    桌面壳（Rust）轮询此端点：enabled 决定全局快捷键的注册/注销；
    sent_at > 0 表示耳语小窗刚发送成功 → 隐藏窗口。**读后即清**
    （单一消费者 = Rust 壳）。鉴权豁免（只含开关与时间戳，无用户
    数据，同 /proactive/last 的处理）。
    """
    svc = _svc(request)
    sent = float(getattr(request.app.state, "whisper_sent_at", 0.0) or 0.0)
    request.app.state.whisper_sent_at = 0.0
    return {
        "enabled": bool(svc.settings.get("whisper_enabled", True)),
        "sent_at": sent,
    }


@router.post("/whisper/done")
async def whisper_done(request: Request):
    """耳语页发送成功后调用（v0.17.0，需鉴权）：通知桌面壳隐藏窗口。

    耳语小窗由后端承载（携带 token），发送完成即打点；Rust 壳下一
    轮轮询读到非零 sent_at 后隐藏窗口并读清。
    """
    request.app.state.whisper_sent_at = time.time()
    return {"ok": True}


@router.post("/asr")
async def asr_transcribe(request: Request):
    """WAV 原始字节 → 识别文本。

    请求体为 16bit PCM WAV（单声道/立体声）；大小上限由 asr 模块校验
    （10MB）。识别是阻塞 CPU 工作 → 放线程池，不阻塞事件循环。
    失败绝不抛异常：返回 ok=False + 友好原因。
    """
    svc = _svc(request)
    from ..core import asr
    if not svc.settings.get("asr_enabled", True):
        return {"ok": False,
                "message": "本地语音识别已关闭，可在「隐私与设置」中开启"}
    # 流式读取 + 超限即断（v0.17.1）：此前 await request.body() 会把整个请求
    # 体先缓冲进内存、再由 asr 校验上限——超大请求体在被拒绝前即可造成内存
    # 峰值。现边读边累计，超过上限即停止缓冲，不进入识别。
    # v0.17.6（A-L1）：超限后继续排空请求流再返回——此前立即 return，客户端
    # 仍在上传，可能先收到网络错误而非「录音文件过大」的明确提示；排空保证
    # 客户端发完整个请求体后完整收到响应。
    chunks: list[bytes] = []
    total = 0
    overflow = False
    async for part in request.stream():
        if overflow:
            continue  # 已超限：仅排空丢弃，不再缓冲
        total += len(part)
        if total > asr.MAX_AUDIO_BYTES:
            overflow = True
            continue
        chunks.append(part)
    if overflow:
        return {"ok": False,
                "message": "录音文件过大"
                           f"（上限 {asr.MAX_AUDIO_BYTES // (1024 * 1024)}MB）"}
    body = b"".join(chunks)
    ok, text = await asyncio.to_thread(asr.transcribe_wav, body)
    if ok:
        return {"ok": True, "text": text}
    return {"ok": False, "message": text}
