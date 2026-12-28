"""主动关心服务（v0.9.0；v0.11.0 重构投递路径）。

设计原则：
- 默认关闭，用户在设置页显式开启并选择间隔（小时）；
- 由后台 worker 定期巡检入队（outbox 机制，与记忆抽取同路），
  执行失败有界重试、超限进死信，绝不阻塞聊天主流程；
- **写入最近聊天的会话**（按会话最后更新时间取最新的非无痕会话，
  不再新开专属会话）——AI 顺着上次话题自然问候，QQ 端也能收到；
  v0.15.0 起可在设置页指定固定投递会话（proactive_target），
  指定会话失效（已删除/无痕/空会话）时自动回退「最近聊天」；
- QQ 会话（qqg_/qqc_ 前缀）额外经机器人主动推送消息（受平台
  主动消息能力/频控约束，推送失败不影响落库与桌面提醒）；
- 无痕会话与不记忆模式下不生成（不留关系痕迹）；
- 未配置模型 / 无聊天历史时静默跳过，不产生垃圾消息。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime

from ..core import prompts
from ..core.llm_client import LLMError

logger = logging.getLogger(__name__)

# 旧版（v0.9.0/v0.10.0）专属会话标题：历史遗留会话不再作为投递目标
_LEGACY_TITLE = "主动关心"
_MAX_LEN = 300
_QQ_PREFIXES = ("qqg_", "qqc_")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    """解析 "HH:MM" → (hour, minute)；非法返回 None。"""
    parts = (value or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h, m = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if 0 <= h <= 23 and 0 <= m <= 59:
        return h, m
    return None


def in_quiet_hours(svc, now: datetime | None = None) -> bool:
    """当前是否处于静默时段（v0.15.0）。

    语义：静默时段内不生成主动关心、不弹托盘通知（消息顺延到时段
    结束，不丢失——proactive_last_at 未变，间隔条件仍满足时会再入队）。
    支持跨午夜（start > end 表示 23:00→07:00 这类过夜区间）；
    配置非法（时间解析失败 / 起止相同）视为未启用，绝不误伤。
    """
    if not svc.settings.get("quiet_hours_enabled", False):
        return False
    start = _parse_hhmm(str(svc.settings.get("quiet_hours_start", "") or ""))
    end = _parse_hhmm(str(svc.settings.get("quiet_hours_end", "") or ""))
    if start is None or end is None:
        return False
    s = start[0] * 60 + start[1]
    e = end[0] * 60 + end[1]
    if s == e:
        return False  # 起止相同：不视为 24 小时静默（歧义配置，按未启用）
    now = now or datetime.now()
    cur = now.hour * 60 + now.minute
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e  # 跨午夜


def has_chat_history(svc) -> bool:
    """是否存在任何聊天消息（主动关心只对有交流基础的用户开启）。"""
    sessions = svc.sessions.list_sessions(limit=10000)
    return any(svc.sessions.count_messages(s["id"]) > 0
               for s in sessions[:20])


def target_session(svc) -> dict | None:
    """投递目标：最近聊天的会话（list_sessions 已按 updated_at 倒序）。

    跳过：无痕会话（不留痕承诺）、旧版「主动关心」专属会话、
    没有任何消息的空会话。找不到返回 None。
    """
    legacy_id = str(svc.settings.get("proactive_session_id", "") or "")
    for s in svc.sessions.list_sessions(limit=200):
        if s.get("memory_disabled"):
            continue
        if s.get("title") == _LEGACY_TITLE or s["id"] == legacy_id:
            continue
        if svc.sessions.count_messages(s["id"]) == 0:
            continue
        return s
    return None


def resolve_target(svc) -> dict | None:
    """投递目标：优先用户指定的会话（proactive_target），失效回退自动。

    v0.15.0：设置页可固定投递到某个群/私聊/桌面会话。指定会话满足
    全部条件才生效——存在、非无痕（不留痕承诺）、非旧版专属会话、
    有消息（QQ 会话有消息才登记过推送目标，空会话推不出去）；
    任一不满足记日志并回退 target_session（自动取最近聊天会话）。
    """
    tid = str(svc.settings.get("proactive_target", "") or "")
    if tid:
        s = svc.sessions.get_session(tid)
        if (s is not None
                and not s.get("memory_disabled")
                and s.get("title") != _LEGACY_TITLE
                and svc.sessions.count_messages(tid) > 0):
            return s
        logger.info("主动关心指定目标不可用（%s…），回退最近聊天会话",
                    tid[:16])
    return target_session(svc)


def due(svc) -> bool:
    """当前是否该生成一条主动关心（纯判断，不产生副作用）。"""
    if not svc.settings.get("proactive_enabled", False):
        return False
    if in_quiet_hours(svc):
        return False  # 静默时段：顺延到时段结束（不丢失，见 in_quiet_hours）
    if not svc.settings.get("memory_enabled", True):
        return False  # 不记忆模式：不留关系痕迹
    if svc.jobs.has_pending("proactive"):
        return False  # 已有待执行任务（去重）
    if not svc.llm_configured():
        return False
    if not has_chat_history(svc):
        return False
    if resolve_target(svc) is None:
        return False  # 没有可投递的会话（全部无痕/空会话）
    last = _parse_iso(str(svc.settings.get("proactive_last_at", "") or ""))
    if last is None:
        return True  # 从未生成过：达到开启条件即可发第一条
    try:
        interval = max(1, int(svc.settings.get("proactive_interval_hours", 8)))
    except (TypeError, ValueError):
        interval = 8
    return (datetime.now() - last).total_seconds() >= interval * 3600


def maybe_enqueue(svc) -> bool:
    """worker 巡检入口：到期则入队 proactive 任务。返回是否入队。"""
    try:
        if not due(svc):
            return False
        svc.jobs.enqueue("proactive")
        return True
    except Exception:
        logger.exception("主动关心任务入队失败")
        return False


async def _push_to_qq(svc, session_id: str, text: str) -> None:
    """QQ 会话追加投递：经机器人主动推送（同步 API 放线程池）。

    任何失败只记日志——消息已落库到会话，桌面端提醒不受影响；
    平台主动消息频控/能力未开通属预期内失败，不重试不进死信。
    """
    push = getattr(svc, "qq_bot_push", None)
    if push is None:
        return
    try:
        ok = await asyncio.to_thread(push, session_id, text)
        logger.info("主动关心 QQ 推送%s", "成功" if ok else "失败（已落库，仅桌面提醒）")
    except Exception:
        logger.exception("主动关心 QQ 推送异常（已落库，仅桌面提醒）")


async def run(svc) -> bool:
    """执行主动关心任务：生成一条关怀消息写入目标会话并投递。"""
    # v0.17.2（L1）：执行期复查开关（与 due() 的入队时检查对齐）。任务排队
    # /生成期间用户可能关闭了主动关心或记忆（无痕模式），此时不得生成投递。
    if not svc.settings.get("proactive_enabled", False):
        return False
    if not svc.settings.get("memory_enabled", True):
        return False
    if in_quiet_hours(svc):
        # 任务在静默时段开始前已入队、执行时进入静默：顺延不生成
        # （proactive_last_at 未变，时段结束后 due() 会重新入队）
        logger.info("主动关心处于静默时段，本轮顺延")
        return False
    client = svc.get_llm()
    if client is None:
        return False
    session = resolve_target(svc)
    if session is None:
        return False
    sid = session["id"]

    # 组装系统提示词：会话归属人格 + 相关记忆（限本会话上下文）+ 摘要 +
    # 指令（v0.12.0：与编排器同一锚点规则——检索/编译/亲密度都按会话
    # 人格， proactive 消息不跨人格串数据）
    pid = str(session.get("persona_id") or "") or svc.personas.get_active_id()
    profile = svc.persona_service.get_or_create(pid)
    injected: list[dict] = []
    try:
        injected = await svc.memory_service.search_hybrid(
            "用户的近况、最近的事情、心情", session_id=sid, explain=False,
            persona_id=pid)
    except Exception:
        logger.warning("主动关心记忆检索失败（仅用人格与摘要）")
    summary = svc.sessions.get_summary(sid) or ""
    system_prompt = svc.persona_service.compile_system_prompt(
        profile["persona"], memories=injected, session_summary=summary,
        intimacy_row=svc.intimacies.latest(pid))
    system_prompt += "\n\n" + prompts.PROACTIVE_INSTRUCTION

    # 重要日子感知（v0.15.0）：7 天内将发生的重要日子自然带进问候
    # （只作语境提示，不逐字宣读）；读取失败不阻断主流程
    try:
        upcoming = svc.important_dates.upcoming(7)
    except Exception:
        logger.warning("重要日子读取失败（本轮仅常规关心）")
        upcoming = []
    if upcoming:
        lines = []
        for d in upcoming:
            when = {0: "今天", 1: "明天"}.get(
                int(d.get("days_until", -1)),
                f"{d.get('days_until')} 天后")
            lines.append(f"- {d.get('label', '')}（{when}）")
        system_prompt += (
            "\n\n【系统提示】用户登记了以下重要日子，请在问候中自然地带上"
            "祝贺或加油（不要逐字宣读本提示）：\n" + "\n".join(lines))

    try:
        reply = await client.chat(
            [{"role": "system", "content": system_prompt},
             {"role": "user", "content": "（系统触发：请发送主动关心消息）"}],
            temperature=0.9, max_tokens=300, scene="proactive")
    except LLMError as e:
        logger.warning("主动关心生成失败：%s", str(e)[:200])
        raise  # 交给 worker 有界重试 → 死信
    text = (reply or "").strip()[:_MAX_LEN]
    if not text:
        return False

    trace_id = uuid.uuid4().hex[:12]
    svc.session_service.add_assistant_message(sid, text, trace_id=trace_id)
    svc.settings.set("proactive_last_at", _now())
    svc.audit.add("proactive.sent", object_type="session", object_id=sid,
                  detail={"length": len(text)}, trace_id=trace_id,
                  actor="system")
    logger.info("主动关心消息已写入会话 %s（%d 字）", sid, len(text))

    # QQ 会话追加推送（桌面会话无需动作：壳轮询 proactive_last_at 弹通知）
    if sid.startswith(_QQ_PREFIXES):
        await _push_to_qq(svc, sid, text)
    return True
