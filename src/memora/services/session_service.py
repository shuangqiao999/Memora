"""会话服务（设计书 §5.2）：会话/消息管理、上下文窗口、滚动摘要、留存清理。"""
from __future__ import annotations

import logging
from collections.abc import Callable

from ..config import config
from ..core import prompts
from ..core import rules as core_rules
from ..core.llm_client import LLMClient, LLMError
from ..storage.session_store import SessionStore

logger = logging.getLogger(__name__)


class SessionService:

    def __init__(
        self,
        store: SessionStore,
        audit_store,
        job_store,
        llm_factory: Callable[[], LLMClient | None],
        settings_store=None,
    ) -> None:
        self._store = store
        self._audit = audit_store
        self._jobs = job_store
        self._llm = llm_factory
        self._settings = settings_store

    # ── 会话 ──

    def create(self, title: str = "",
               persona_id: str | None = None) -> dict:
        # v0.12.0：会话归属人格——未传按激活人格解析（存储层 provider）。
        # 注意：存储层显式 None =「无归属」与哨兵 _UNSET（解析激活人格）
        # 不同，未指定时不能传参数。
        if persona_id is None:
            session = self._store.create_session(title)
        else:
            session = self._store.create_session(title, persona_id=persona_id)
        self._audit.add("session.created", object_type="session",
                        object_id=session.get("id", ""))
        return session

    def list_sessions(self, limit: int = 100) -> list[dict]:
        out = []
        for s in self._store.list_sessions(limit):
            d = dict(s)
            d.pop("summary_enc", None)
            d["memory_disabled"] = bool(d.get("memory_disabled"))
            d["message_count"] = self._store.count_messages(d["id"])
            out.append(d)
        return out

    def get(self, session_id: str) -> dict | None:
        s = self._store.get_session(session_id)
        if s:
            s.pop("summary_enc", None)
            s["memory_disabled"] = bool(s.get("memory_disabled"))
        return s

    def set_memory_disabled(self, session_id: str, disabled: bool) -> bool:
        """切换无痕会话（不读不写长期记忆）。返回会话是否存在。

        v0.4.1 承诺闭环：切换时无条件把抽取位点推进到当前最后一条
        消息——无痕期间的消息被标记为「不可抽取」，切回普通模式后
        不会补抽（含切换前已入队的待处理抽取任务）。
        """
        if not self._store.get_session(session_id):
            return False
        self._store.set_memory_disabled(session_id, disabled)
        rowid = self._store.last_message_rowid(session_id)
        self._store.set_extract_upto(session_id, rowid)
        self._audit.add("session.memory_toggled", object_type="session",
                        object_id=session_id,
                        detail={"memory_disabled": bool(disabled),
                                "extract_upto_locked": rowid})
        return True

    def delete(self, session_id: str) -> bool:
        if not self._store.get_session(session_id):
            return False
        self._store.delete_session(session_id)
        self._audit.add("session.deleted", object_type="session",
                        object_id=session_id)
        return True

    # ── 消息 ──

    def add_user_message(self, session_id: str, content: str,
                         trace_id: str = "") -> dict:
        session = self._store.get_session(session_id)
        # 首条消息自动作为会话标题（截断）
        if session and not session.get("title") and content.strip():
            self._store.rename_session(session_id, content.strip()[:24])
        sensitivity = "sensitive" if core_rules.detect_sensitive(content) else "normal"
        msg = self._store.add_message(session_id, "user", content,
                                      sensitivity=sensitivity, trace_id=trace_id)
        self._store.touch_session(session_id)
        self._audit.add("message.created", object_type="message",
                        object_id=msg.get("message_id", ""),
                        detail={"role": "user", "session_id": session_id,
                                "sensitivity": sensitivity},
                        trace_id=trace_id, actor="user")
        return msg

    def add_assistant_message(self, session_id: str, content: str,
                              trace_id: str = "", status: str = "normal") -> dict:
        msg = self._store.add_message(session_id, "assistant", content,
                                      trace_id=trace_id, status=status)
        self._store.touch_session(session_id)
        self._audit.add("message.created", object_type="message",
                        object_id=msg.get("message_id", ""),
                        detail={"role": "assistant", "session_id": session_id},
                        trace_id=trace_id, actor="system")
        return msg

    def delete_message(self, message_id: str,
                       session_id: str | None = None) -> bool:
        ok = self._store.delete_message(message_id, session_id=session_id)
        if ok:
            self._audit.add("message.deleted", object_type="message",
                            object_id=message_id)
        return ok

    def get_messages(self, session_id: str, limit: int = 200) -> list[dict]:
        return self._store.get_recent_messages(session_id, limit)

    def export_markdown(self, session_id: str) -> str | None:
        """把会话导出为 Markdown 文本（v0.9.0：纪念/分享回忆）。

        含标题、时间、会话摘要与全部消息（用户/AI 交替）；会话不存在
        返回 None。消息按时间正序，内容取解密后原文。
        """
        s = self.get(session_id)
        if not s:
            return None
        messages = self._store.get_messages(session_id, limit=100000)
        lines = [
            f"# {s.get('title') or '未命名会话'}",
            "",
            f"- 创建时间：{s.get('created_at', '')}",
            f"- 最近活动：{s.get('updated_at', '')}",
            f"- 消息数：{len(messages)}",
        ]
        summary = self._store.get_summary(session_id)
        if summary:
            lines += ["", "## 会话摘要", "", summary]
        lines += ["", "## 聊天内容", ""]
        for m in messages:
            role = "我" if m.get("role") == "user" else "AI"
            lines.append(f"**{role}** · {m.get('created_at', '')}")
            lines.append("")
            lines.append(m.get("content", "") or "（空消息）")
            lines.append("")
        lines += ["---", "", "> 由 Memora 导出 · 数据仅存储在你的本机"]
        return "\n".join(lines)

    # ── 上下文与摘要（设计书 §5.2 / §11.2：摘要异步化）──

    def load_context(self, session_id: str,
                     limit: int | None = None) -> tuple[str, list[dict]]:
        """返回 (会话摘要, 最近消息列表[{role, content, message_id}])。"""
        n = limit or config.context_recent_messages
        summary = self._store.get_summary(session_id)
        messages = self._store.get_recent_messages(session_id, n)
        # v0.17.1（L2）：附 message_id——编排器在重新生成模式按它精确截断
        # 历史（内容匹配在重复消息下不可靠）。
        ctx = [{"role": m["role"], "content": m["content"],
                "message_id": m.get("message_id", "")}
               for m in messages if m.get("content")]
        return summary, ctx

    def recent_topics(self, exclude_session_id: str = "",
                      persona_id: str | None = None,
                      days: int = 7, limit: int = 3) -> list[dict]:
        """话题连续性（v0.16.0）：近 N 天活跃的其他会话摘要。

        供编排注入作自然衔接参考（摘要截断，非全文）；按会话归属
        人格口径，排除当前会话与无痕会话。
        """
        pid = persona_id or self._store.resolve_persona()
        return self._store.recent_topic_context(
            exclude_session_id, persona_id=pid, days=days, limit=limit)

    def schedule_summary_if_needed(self, session_id: str) -> bool:
        """消息积累到阈值时入队摘要任务；返回是否入队。"""
        session = self._store.get_session(session_id)
        if not session:
            return False
        upto = int(session.get("summary_upto") or 0)
        new_count = self._store.count_messages_since(session_id, upto)
        if new_count >= config.summary_interval:
            self._jobs.enqueue("summarize", {"session_id": session_id})
            return True
        return False

    async def generate_summary(self, session_id: str) -> bool:
        """生成/更新会话滚动摘要（异步任务调用）。

        v0.17.6（A-L4）：模型调用失败（LLMError）向上抛——由 worker 的
        有界重试/死信机制接管，不再静默标记完成。返回 False 仅表示
        「无需摘要」（会话不存在/消息不足/未配置模型/摘要为空）。
        """
        session = self._store.get_session(session_id)
        if not session:
            return False
        upto = int(session.get("summary_upto") or 0)
        rows = self._store.get_messages(session_id, limit=500, after_id=upto)
        # v0.17.1：位点只推进到「本批实际取回消息」的末尾。此前用全表最新
        # rowid——积压 >500 条时未取回的中段消息被一并标记「已摘要」，从滚动
        # 摘要中永久消失（与 worker._handle_extract 的推进口径对齐）。
        covered_upto = max((int(r["id"]) for r in rows), default=upto)
        rows = [r for r in rows if r.get("content") and r["role"] in ("user", "assistant")]
        if len(rows) < 4:
            return False
        recent = rows[-config.extraction_transcript_limit * 2:]
        transcript = "\n".join(
            f"{'用户' if r['role'] == 'user' else 'AI'}：{r['content']}"
            for r in recent)
        old_summary = self._store.get_summary(session_id)

        client = self._llm()
        if client is None:
            return False
        prompt_text = prompts.SESSION_SUMMARY_PROMPT.format(transcript=transcript)
        if old_summary:
            prompt_text = (f"已有摘要：{old_summary}\n\n"
                           f"请结合新对话输出更新后的完整摘要。\n\n{prompt_text}")
        try:
            summary = await client.chat(
                [{"role": "user", "content": prompt_text}],
                temperature=0.2, max_tokens=512, scene="summary")
        except LLMError as e:
            # v0.17.6（A-L4）：向上抛交给死信机制——此前静默 return False，
            # worker 无条件 mark_done：无死信无审计，摘要持续失败用户永远
            # 不知（与 profile/proactive 的 raise→有界重试→死信契约对齐）。
            # 自愈性：失败时 summary_upto 不推进，恢复后重试自动补上本批；
            # 死信有界重试（默认 3 次），不会风暴。
            logger.warning("会话摘要生成失败（会话 %s）：%s", session_id, e)
            raise
        summary = (summary or "").strip()
        if not summary:
            return False
        last_rowid = self._store.last_message_rowid(session_id)
        summary_upto = min(covered_upto, last_rowid)
        self._store.set_summary(session_id, summary, summary_upto)
        # 摘要中的危机信号 → 更新会话情绪基线（设计书审查报告 P2-14）
        if "危机信号" in summary:
            self._store.update_emotion(session_id, "low")
        logger.info("会话 %s 摘要已更新（至消息 #%d）", session_id, summary_upto)
        return True

    # ── 留存清理（设计书 §6.1）──

    def cleanup_retention(self) -> int:
        """按用户设置的留存天数清理原始消息（0 = 只保留会话摘要）。"""
        days = 30
        if self._settings is not None:
            try:
                days = int(self._settings.get("retention_days", 30))
            except (TypeError, ValueError):
                days = 30
        removed = self._store.cleanup_older_than(max(0, days))
        if removed:
            logger.info("留存清理：删除 %d 条原始消息（留存 %s 天）", removed, days)
        return removed
