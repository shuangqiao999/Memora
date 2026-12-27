"""Memora API 路由 — 按设计书 §10 接口清单实现，统一前缀 /api/v1。

单用户本地工具：无鉴权（仅绑定 127.0.0.1），审计事件记录关键操作。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from .. import __version__
from ..bot import qq_bot
from ..core import crypto, providers
from ..core.embeddings import EmbeddingClient
from ..core.llm_client import LLMClient, LLMError, fetch_model_list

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
}


def _svc(request: Request):
    return request.app.state.services


# ── 请求模型 ──

class ChatRequest(BaseModel):
    session_id: str = ""
    message: str
    client_context: dict[str, Any] = Field(default_factory=dict)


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


# ── 健康与统计 ──

@router.get("/health")
async def health():
    # v0.8.0：附带存储加密状态（前端据此警示明文降级；Rust 壳只读
    # app/version，新增字段向后兼容）
    enc = crypto.get_status()
    return {"status": "ok", "app": "Memora", "version": __version__,
            "time": datetime.now().isoformat(timespec="seconds"),
            "encrypted": enc["encrypted"],
            "encryption_note": enc["reason"]}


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
    return {"ok": True, "deleted_memories": len(cascade)}


@router.delete("/sessions/{session_id}/messages/{message_id}")
async def delete_message(session_id: str, message_id: str, request: Request):
    svc = _svc(request)
    if not svc.session_service.delete_message(message_id):
        raise HTTPException(404, "消息不存在")
    return {"ok": True}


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
    if not (req.message or "").strip():
        raise HTTPException(400, "消息不能为空")

    async def gen():
        try:
            async for ev in svc.orchestrator.chat(
                    req.session_id, req.message, req.client_context):
                data = json.dumps(ev["data"], ensure_ascii=False)
                yield f"event: {ev['event']}\ndata: {data}\n\n"
        except Exception as e:  # noqa: BLE001
            logger.exception("聊天流异常")
            payload = json.dumps({"message": f"服务内部错误：{e}"},
                                 ensure_ascii=False)
            yield f"event: error\ndata: {payload}\n\n"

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


# ── 人格（设计书 §10.3）──

@router.get("/persona")
async def get_persona(request: Request):
    svc = _svc(request)
    profile = svc.persona_service.get_or_create()
    return profile


@router.patch("/persona")
async def patch_persona(req: PersonaPatchRequest, request: Request):
    svc = _svc(request)
    if not req.patch:
        raise HTTPException(400, "patch 不能为空")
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
    result = svc.persona_service.approve_suggestion(suggestion_id)
    if result is None:
        raise HTTPException(404, "提议不存在")
    return result


@router.post("/persona/suggestions/{suggestion_id}/reject")
async def reject_suggestion(suggestion_id: str, request: Request):
    svc = _svc(request)
    if not svc.persona_service.reject_suggestion(suggestion_id):
        raise HTTPException(404, "提议不存在")
    return {"ok": True}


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
    if svc.profiles.get() is None:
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
            svc.personas.save_profile(
                persona, locked_fields=profile.get("locked_fields"),
                pending=profile.get("pending"))
    return {"settings": svc.settings.get_all(), "changed": changed}


@router.post("/data/export")
async def export_data(request: Request):
    svc = _svc(request)
    data = svc.export_all()
    svc.audit.add("data.exported", object_type="user", object_id="local",
                  detail={"sections": list(data.keys())})
    filename = f"memora-export-{datetime.now():%Y%m%d-%H%M%S}.json"
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.post("/data/delete")
async def delete_all_data(req: DeleteConfirmRequest, request: Request):
    svc = _svc(request)
    if req.confirm.strip() != "删除":
        raise HTTPException(400, "请输入「删除」以确认此不可逆操作")
    counts = svc.wipe_user_data()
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
    s = providers.LLMSettings(provider=req.provider, base_url=req.base_url,
                              api_key=api_key, model=req.model)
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
    client = LLMClient(base, key, model)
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
    client = EmbeddingClient(base, key, model)
    ok, message, dim = await client.test_connection()
    return {"ok": ok, "message": message, "dim": dim}


# ── QQ 机器人（QQ 开放平台官方机器人，qq-botpy）──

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
        # 按新配置幂等重启（未启用/凭据不全时内部停止旧实例并返回 False）
        runner.start()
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
    jid = svc.jobs.enqueue("graph_extract", {"memory_ids": active})
    svc.audit.add("graph.rebuild", object_type="graph", object_id="local",
                  detail={"job_id": jid, "count": len(active)})
    return {"ok": True, "job_id": jid, "queued": len(active)}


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
