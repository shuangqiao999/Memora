"""后台任务 worker — SQLite outbox + asyncio 轮询（设计书 §11.1）。

任务类型：
- extract：记忆抽取（规则 + 模型双路）
- summarize：会话滚动摘要
- persona_eval：人格摘要刷新 + AI 提议生成
- embed_memory：记忆向量化入索引（混合检索·语义路）
- embed_backfill：向量索引全量回填 / 孤儿修剪（幂等）
- graph_extract：图谱 LLM 关系边抽取（可选双轨，幂等）
- intimacy_eval：亲密度自动评估（LLM 按最近聊天内容打分 -100~+100）
- profile_generate：用户画像聚合生成（v0.7.0，生成 pending 候选待确认）
- proactive：主动关心消息生成（v0.9.0，按用户设定间隔触发）

另有定期巡检（不走任务队列）：定时自动备份（v0.16.0，到期直接生成
本机备份文件）。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from ..config import config
from ..storage.audit_store import AUDIT_RETENTION_DAYS
from . import backup_service, proactive_service

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 2.0  # 秒
_PURGE_INTERVAL_S = 24 * 3600  # 已完成任务清理周期：一天一次（v0.8.0）
_AUDIT_PURGE_INTERVAL_S = 24 * 3600  # 审计保留清理周期：一天一次（v0.17.6 B-L3）
_PROACTIVE_CHECK_INTERVAL_S = 300  # 主动关心巡检周期：5 分钟（v0.9.0）
_BACKUP_CHECK_INTERVAL_S = 600  # 定时备份巡检周期：10 分钟（v0.16.0）


async def worker_loop(svc, stop_event: asyncio.Event) -> None:
    """主循环：领取任务 → 分发 → 标记完成/失败。"""
    # v0.17.6（A-L10）：启动即复位上一轮遗留的 running 任务——worker 被取消
    # （lifespan task.cancel() 在在途 _dispatch 处抛 CancelledError）或进程
    # 崩溃时 status 滞留 running，此前要等 10 分钟孤儿恢复，恢复延迟过长。
    # 单进程部署下启动时无任务真正执行，复位安全（任务幂等重跑）。
    try:
        # A-L11：同步 SQLite 调用移入线程池（同下方 claim/purge）。
        n_reset = await asyncio.to_thread(svc.jobs.reset_running_to_pending)
        if n_reset:
            logger.info("已复位 %d 个遗留运行中任务为待处理", n_reset)
    except Exception:
        logger.exception("遗留任务复位失败（不影响 worker 启动）")
    logger.info("后台任务 worker 已启动")
    # 已完成任务定期清理（v0.8.0）：基准回退一个周期 → 首轮（启动后）立即执行
    last_purge = time.monotonic() - _PURGE_INTERVAL_S
    # 审计保留清理（v0.17.6 B-L3）：同样首轮即查
    last_audit_purge = time.monotonic() - _AUDIT_PURGE_INTERVAL_S
    # 主动关心巡检（v0.9.0）：同样首轮即查（开启且到期则立即发第一条）
    last_proactive = time.monotonic() - _PROACTIVE_CHECK_INTERVAL_S
    # 定时自动备份巡检（v0.16.0）：同样首轮即查（开启且到期则启动后立即备份）
    last_backup = time.monotonic() - _BACKUP_CHECK_INTERVAL_S
    while not stop_event.is_set():
        if time.monotonic() - last_purge >= _PURGE_INTERVAL_S:
            try:
                # v0.17.6（A-L11）：同步 SQLite 调用移入线程池——大库/慢盘下
                # purge/claim 若阻塞事件循环会拖累聊天流响应；连接为
                # check_same_thread=False 且写事务由 _tx_lock 串行化，跨线程安全。
                n = await asyncio.to_thread(svc.jobs.purge_finished)
                if n:
                    logger.info("已清理 %d 条已完成任务（done>30天 / dead>90天）", n)
            except Exception:
                logger.exception("已完成任务清理失败（不影响任务调度）")
            last_purge = time.monotonic()
        if time.monotonic() - last_audit_purge >= _AUDIT_PURGE_INTERVAL_S:
            try:
                # v0.17.6（B-L3）：审计事件保留期清理（365 天滚动窗口），
                # 防 audit_events 无界膨胀；同样移入线程池。
                n = await asyncio.to_thread(
                    svc.audit.purge_older_than, AUDIT_RETENTION_DAYS)
                if n:
                    logger.info("已清理 %d 条超保留期（%d 天）的审计事件",
                                n, AUDIT_RETENTION_DAYS)
            except Exception:
                logger.exception("审计保留清理失败（不影响任务调度）")
            last_audit_purge = time.monotonic()
        if time.monotonic() - last_proactive >= _PROACTIVE_CHECK_INTERVAL_S:
            try:
                # A-L11：maybe_enqueue 含同步 DB 读（设置/位点），移入线程池。
                if await asyncio.to_thread(proactive_service.maybe_enqueue, svc):
                    logger.info("主动关心任务已入队")
            except Exception:
                logger.exception("主动关心巡检失败（不影响任务调度）")
            last_proactive = time.monotonic()
        if time.monotonic() - last_backup >= _BACKUP_CHECK_INTERVAL_S:
            try:
                # A-L11：maybe_backup 可能触发整库备份（重文件 I/O），
                # 务必移入线程池，绝不在事件循环上执行。
                if await asyncio.to_thread(backup_service.maybe_backup, svc):
                    logger.info("定时自动备份已完成")
            except Exception:
                logger.exception("定时备份巡检失败（不影响任务调度）")
            last_backup = time.monotonic()
        job = None
        try:
            # v0.17.6（A-L11）：同 purge——claim_next 同步 SQLite 调用移入
            # 线程池，避免大库/慢盘下阻塞事件循环。
            job = await asyncio.to_thread(svc.jobs.claim_next)
        except Exception:
            logger.exception("任务领取失败")
        if job is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=_POLL_INTERVAL)
            continue
        try:
            await _dispatch(svc, job)
            svc.jobs.mark_done(job["id"])
        except Exception as e:
            logger.exception("任务 %s（%s）执行失败", job["id"], job.get("kind"))
            try:
                status = svc.jobs.fail(job["id"], str(e))
                if status == "dead":
                    logger.warning("任务 %s（%s）重试超限，已转入死信待人工处理",
                                   job["id"], job.get("kind"))
            except Exception:
                pass
    logger.info("后台任务 worker 已停止")


async def _dispatch(svc, job: dict) -> None:
    kind = job.get("kind")
    payload = job.get("payload") or {}
    if kind == "extract":
        await _handle_extract(svc, payload)
    elif kind == "summarize":
        await _handle_summarize(svc, payload)
    elif kind == "persona_eval":
        await _handle_persona_eval(svc, payload)
    elif kind == "embed_memory":
        await svc.memory_service.embed_memories(payload.get("memory_ids") or [])
    elif kind == "embed_backfill":
        await svc.memory_service.embed_backfill()
    elif kind == "graph_extract":
        await svc.graph_service.extract_relations(payload.get("memory_ids") or [])
    elif kind == "intimacy_eval":
        await svc.intimacy_service.evaluate(payload.get("session_id", ""))
    elif kind == "profile_generate":
        # 用户画像生成（v0.7.0）：失败有界重试（fail 死信机制已就位），
        # 任何失败路径都不触碰已有 active 画像。
        # v0.12.0：入队时已捕获归属人格（入队后切换人格不影响生成目标）
        await svc.profile_service.run_generate(payload.get("persona_id"))
    elif kind == "proactive":
        # 主动关心（v0.9.0）：LLM 失败向上抛 → 有界重试 → 死信，
        # 绝不阻塞其他任务
        await proactive_service.run(svc)
    else:
        logger.warning("未知任务类型：%s", kind)


async def _handle_extract(svc, payload: dict) -> None:
    session_id = payload.get("session_id", "")
    if not session_id:
        return
    session = svc.sessions.get_session(session_id) or {}
    # v0.4.1 承诺闭环双保险：会话当前处于无痕状态、或全局记忆已关闭时，
    # 即使任务在切换前已入队也不抽取（位点锁定在切换时已兜底，此处
    # 防御队列时序竞争）。位点不推进，切回后只抽切换后的新消息。
    if session.get("memory_disabled") or \
            not svc.settings.get("memory_enabled", True):
        return
    # 增量抽取（审查意见 #2）：只取会话上次抽取位点之后的新消息，
    # 杜绝滑动窗口对同一批对话的重复抽取与语义重复膨胀。
    # 抽取失败时位点不推进（任务标记失败），下轮任务自动补上。
    after = int(session.get("extract_upto") or 0)
    messages = svc.sessions.get_messages(
        session_id, limit=config.extraction_transcript_limit * 2,
        after_id=after)
    if not messages:
        return
    transcript = [{"role": m["role"], "content": m["content"]}
                  for m in messages if m.get("content")]
    # 记忆归属人格 = 会话归属人格（v0.12.0：任务从会话派生归属，
    # 入队后切换激活人格不影响抽取结果落在哪个人格）
    pid = str(session.get("persona_id") or "") \
        or svc.personas.get_active_id()
    inserted = await svc.memory_service.extract(
        session_id, transcript, [m["message_id"] for m in messages],
        persona_id=pid)
    svc.sessions.set_extract_upto(
        session_id, max(int(m["id"]) for m in messages))
    if not inserted:
        return
    confirmed = [m for m in inserted if m.get("status") == "confirmed"]
    if confirmed:
        # 低影响：刷新记忆摘要（自动）；中/高影响：生成提议（待用户确认）
        # ——都作用于会话归属人格（v0.12.0），不串到激活人格
        svc.persona_service.refresh_memory_summary(
            svc.memories.active_confirmed(persona_id=pid), user_id=pid)
        if svc.settings.get("persona_llm_suggest", True) and \
                config.persona_llm_suggest:
            await svc.persona_service.suggest_updates(confirmed, user_id=pid)


async def _handle_summarize(svc, payload: dict) -> None:
    session_id = payload.get("session_id", "")
    if session_id:
        await svc.session_service.generate_summary(session_id)


async def _handle_persona_eval(svc, payload: dict) -> None:
    # v0.12.0：摘要刷新作用于会话归属人格（而非一律激活人格）
    session_id = payload.get("session_id", "")
    session = svc.sessions.get_session(session_id) if session_id else None
    pid = str((session or {}).get("persona_id") or "") \
        or svc.personas.get_active_id()
    svc.persona_service.refresh_memory_summary(
        svc.memories.active_confirmed(persona_id=pid), user_id=pid)
