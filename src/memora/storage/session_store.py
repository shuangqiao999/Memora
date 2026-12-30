"""会话存储 — sessions / messages CRUD，消息内容字段级加密（设计书 §5.2）。

v0.12.0 多人格隔离：sessions.persona_id 标记会话归属人格；会话列表/
消息搜索默认按激活人格过滤，新建会话归属激活人格（或显式指定）。
"""
from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..core import crypto

if TYPE_CHECKING:
    from .db import Database

# v0.12.0 多人格隔离哨兵：未传参按 persona_provider 解析激活人格；
# 显式 None = 跨人格全局视图（导出/全库统计等）。
_UNSET: Any = object()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _as_int(value: Any) -> int | None:
    """备份行的数值字段安全解析；非法（如手改损坏的 "abc"）返回 None。

    v0.17.5（M-2）：此前 bulk_import 对 summary_upto 等裸 int()，单条坏
    数据抛 ValueError 会回滚整个导入事务——且人格已先行提交，恢复处于
    半完成态。现由调用方按「坏行跳过 + 计数」处理。
    """
    if value is None or value == "":
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class SessionStore:

    def __init__(self, db: Database) -> None:
        self._db = db
        # 激活人格提供器（容器接线到 persona_catalog.is_active）
        self._persona_provider: Callable[[], str] | None = None

    def set_persona_provider(self, fn: Callable[[], str]) -> None:
        self._persona_provider = fn

    def resolve_persona(self, persona_id: Any = _UNSET) -> str | None:
        """解析人格过滤目标（未传 → 激活人格；显式 None → 全局）。"""
        if persona_id is not _UNSET:
            return persona_id
        if self._persona_provider is not None:
            try:
                return self._persona_provider() or None
            except Exception:
                return None
        return None

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    # ── 会话 ──

    def create_session(self, title: str = "",
                       persona_id: Any = _UNSET) -> dict:
        sid = uuid.uuid4().hex[:16]
        now = _now()
        pid = self.resolve_persona(persona_id) or "local"
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at, "
                "persona_id) VALUES (?, ?, ?, ?, ?)",
                (sid, title, now, now, pid))
        return self.get_session(sid) or {"id": sid, "title": title}

    def ensure_session(self, session_id: str, title: str = "",
                       persona_id: Any = _UNSET) -> dict:
        """按固定 ID 获取会话，不存在则创建（QQ 机器人等外部通道用）。

        与 create_session（随机 ID）不同：外部通道需要把同一用户/群
        确定性映射到同一会话，保证记忆与上下文延续。
        """
        existing = self.get_session(session_id)
        if existing:
            return existing
        now = _now()
        pid = self.resolve_persona(persona_id) or "local"
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created_at, "
                "updated_at, persona_id) VALUES (?, ?, ?, ?, ?)",
                (session_id, title, now, now, pid))
        return self.get_session(session_id) or {"id": session_id, "title": title}

    def list_sessions(self, limit: int = 100,
                      persona_id: Any = _UNSET) -> list[dict]:
        sql = "SELECT * FROM sessions"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " WHERE persona_id = ?"
            params.append(pid)
        # rowid DESC 兜底平局（updated_at 秒级精度，同秒更新的会话按
        # 创建序倒序——确定性排序，不受查询计划影响）
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def purge_persona(self, persona_id: str) -> int:
        """硬删某人格的全部会话与消息（v0.12.0 人格级联删除）。

        返回删除的会话数。会话名下的记忆由记忆存储按归属人格
        （memories.user_id）一并硬删，两条路径互不重叠。
        """
        with self._db.transaction() as conn:
            sids = [str(r["id"]) for r in conn.execute(
                "SELECT id FROM sessions WHERE persona_id = ?",
                (persona_id,)).fetchall()]
            if sids:
                conn.execute(
                    "DELETE FROM messages WHERE session_id IN ("
                    + ",".join("?" * len(sids)) + ")", sids)
                conn.execute(
                    "DELETE FROM sessions WHERE id IN ("
                    + ",".join("?" * len(sids)) + ")", sids)
            return len(sids)

    def get_session(self, session_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def rename_session(self, session_id: str, title: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
                (title, _now(), session_id))

    def set_memory_disabled(self, session_id: str, disabled: bool) -> bool:
        """设置无痕会话标记（不读不写长期记忆）。返回是否命中会话。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE sessions SET memory_disabled = ?, updated_at = ? "
                "WHERE id = ?",
                (int(bool(disabled)), _now(), session_id))
            return cur.rowcount > 0

    def touch_session(self, session_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (_now(), session_id))

    def delete_session(self, session_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def set_summary(self, session_id: str, summary: str, upto_message_id: int) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET summary_enc = ?, summary_upto = ?, "
                "updated_at = ? WHERE id = ?",
                (crypto.encrypt(summary), upto_message_id, _now(), session_id))

    def set_extract_upto(self, session_id: str, rowid: int) -> None:
        """推进记忆增量抽取位点（已抽取到的消息 rowid；审查意见 #2）。"""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET extract_upto = ? WHERE id = ?",
                (int(rowid), session_id))

    def advance_all_extract_upto(self) -> int:
        """全部会话位点推进到各自当前最后一条消息（v0.4.1）。

        「不记忆模式」全局关闭期间产生的消息视为不可抽取——重新开启
        记忆后不补抽；返回受影响的会话数。
        """
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE sessions SET extract_upto = ("
                "  SELECT COALESCE(MAX(id), 0) FROM messages "
                "  WHERE messages.session_id = sessions.id)")
            return cur.rowcount

    def get_summary(self, session_id: str) -> str:
        row = self._conn.execute(
            "SELECT summary_enc, summary_upto FROM sessions WHERE id = ?",
            (session_id,)).fetchone()
        if not row:
            return ""
        return crypto.decrypt(row["summary_enc"] or "")

    def recent_topic_context(self, exclude_session_id: str = "",
                             persona_id: Any = _UNSET,
                             days: int = 7, limit: int = 3) -> list[dict]:
        """最近聊过的话题（v0.16.0 话题连续性）：近 N 天活跃的其他会话摘要。

        口径（与记忆/画像注入的隐私边界一致）：
        - 只取同归属人格的会话（不跨人格）；
        - 排除当前会话与无痕会话（memory_disabled）；
        - v0.17.6（H-1c）渠道隔离：QQ 群聊（qqg_ 前缀）是多人在读场景，
          只注入其他群聊的摘要；非群聊（桌面/私聊）只注入非群聊摘要——
          防私聊内容经「话题连续性」泄入群聊；
        - 只取已有非空摘要的会话，按最近活动倒序，最多 limit 条；
        - 摘要解密后截断 120 字——仅作自然衔接参考，不整段注入。
        """
        cutoff = (datetime.now() - timedelta(days=max(1, days))).isoformat(
            timespec="seconds")
        sql = ("SELECT id, title, summary_enc, updated_at FROM sessions"
               " WHERE summary_enc != '' AND memory_disabled = 0"
               " AND updated_at >= ?")
        params: list[Any] = [cutoff]
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " AND persona_id = ?"
            params.append(pid)
        if exclude_session_id:
            sql += " AND id != ?"
            params.append(exclude_session_id)
            # v0.17.6（H-1c）：按当前会话的渠道类过滤（群聊 ↔ 群聊，
            # 非群聊 ↔ 非群聊）。substr 精确前缀比较，避免 LIKE 的
            # 下划线通配语义（qqg_ 的 _ 会匹配任意字符）。
            if exclude_session_id.startswith("qqg_"):
                sql += " AND substr(id, 1, 4) = 'qqg_'"
            else:
                sql += " AND substr(id, 1, 4) != 'qqg_'"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, limit))
        rows = self._conn.execute(sql, params).fetchall()
        out: list[dict] = []
        for r in rows:
            summary = (crypto.decrypt(r["summary_enc"] or "") or "").strip()
            if not summary:
                continue
            out.append({"session_id": r["id"],
                        "title": r["title"] or "未命名会话",
                        "summary": summary[:120],
                        "updated_at": r["updated_at"]})
        return out

    def update_emotion(self, session_id: str, emotion: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE sessions SET emotion = ? WHERE id = ?", (emotion, session_id))

    # ── 消息 ──

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        sensitivity: str = "normal",
        trace_id: str = "",
        status: str = "normal",
    ) -> dict:
        mid = uuid.uuid4().hex[:16]
        now = _now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO messages (message_id, session_id, role, content_enc, "
                "sensitivity, status, trace_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (mid, session_id, role, crypto.encrypt(content), sensitivity,
                 status, trace_id, now))
            row = conn.execute(
                "SELECT * FROM messages WHERE message_id = ?", (mid,)).fetchone()
        return dict(row)

    def get_messages(
        self,
        session_id: str,
        limit: int = 50,
        after_id: int = 0,
        decrypt_content: bool = True,
    ) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND id > ? "
            "AND status != 'deleted' ORDER BY id ASC LIMIT ?",
            (session_id, after_id, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if decrypt_content:
                d["content"] = crypto.decrypt(d.pop("content_enc", ""))
            else:
                d.pop("content_enc", None)
            out.append(d)
        return out

    def get_recent_messages(self, session_id: str, limit: int = 20) -> list[dict]:
        """最近 N 条（按时间正序返回），内容已解密。"""
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND status != 'deleted' "
            "ORDER BY id DESC LIMIT ?", (session_id, limit)).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["content"] = crypto.decrypt(d.pop("content_enc", ""))
            out.append(d)
        return out

    def get_message_by_id(self, message_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone()
        return dict(row) if row else None

    def delete_message(self, message_id: str,
                       session_id: str | None = None) -> bool:
        """软删消息。v0.17.5：可选校验会话归属——路由层传入 session_id
        防止路径错配跨会话误删（此前仅按 message_id 删除，URL 中的
        session_id 形同虚设）。"""
        sql = "UPDATE messages SET status = 'deleted' WHERE message_id = ?"
        params: tuple[Any, ...] = (message_id,)
        if session_id is not None:
            sql += " AND session_id = ?"
            params = (message_id, session_id)
        with self._db.transaction() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount > 0

    def count_messages(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE session_id = ? "
            "AND status != 'deleted'", (session_id,)).fetchone()
        return int(row["c"]) if row else 0

    def count_messages_since(self, session_id: str, after_rowid: int) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE session_id = ? AND id > ? "
            "AND status != 'deleted'", (session_id, after_rowid)).fetchone()
        return int(row["c"]) if row else 0

    def message_stats_since(self, cutoff: str,
                            late_night_until: int = 6) -> dict:
        """统计 cutoff 以来的消息活动（v0.15.0：依赖平衡提醒）。

        cutoff 为 ISO 时间戳（字符串比较，与留存清理同口径）；返回用户
        消息数、深夜（0 点至 late_night_until 点）用户消息数与有消息的
        天数。只统计未删除消息；无痕会话本就不落消息，天然不计入。
        """
        row = self._conn.execute(
            "SELECT "
            "SUM(CASE WHEN role = 'user' THEN 1 ELSE 0 END) AS user_msgs,"
            "SUM(CASE WHEN role = 'user'"
            " AND CAST(substr(created_at, 12, 2) AS INTEGER) < ?"
            " THEN 1 ELSE 0 END) AS late_night,"
            "COUNT(DISTINCT substr(created_at, 1, 10)) AS days"
            " FROM messages WHERE created_at >= ? AND status != 'deleted'",
            (late_night_until, cutoff)).fetchone()
        return {
            "user_messages": int(row["user_msgs"] or 0) if row else 0,
            "late_night_messages": int(row["late_night"] or 0) if row else 0,
            "days_with_messages": int(row["days"] or 0) if row else 0,
        }

    def last_message_rowid(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT MAX(id) AS m FROM messages WHERE session_id = ?",
            (session_id,)).fetchone()
        return int(row["m"] or 0)

    def daily_activity(self, start: str, end: str,
                       late_night_until: int = 6) -> dict[str, dict[str, int]]:
        """[start, end]（YYYY-MM-DD，含两端）内逐日活动（v0.16.0）。

        返回 {day: {messages, late_night}}：用户消息数与深夜（0 点至
        late_night_until 点）用户消息数。全局口径（所有会话与人格），
        只统计未删除消息；无消息的日期不出现在结果里。供心情日历的
        活动标注使用。
        """
        rows = self._conn.execute(
            "SELECT substr(created_at, 1, 10) AS day,"
            "COUNT(*) AS messages,"
            "SUM(CASE WHEN CAST(substr(created_at, 12, 2) AS INTEGER) < ?"
            " THEN 1 ELSE 0 END) AS late_night"
            " FROM messages WHERE role = 'user' AND status != 'deleted'"
            " AND substr(created_at, 1, 10) BETWEEN ? AND ?"
            " GROUP BY day",
            (late_night_until, start, end)).fetchall()
        return {str(r["day"]): {"messages": int(r["messages"] or 0),
                                "late_night": int(r["late_night"] or 0)}
                for r in rows}

    def count_created_between(self, start: str, end: str) -> int:
        """[start, end]（YYYY-MM-DD，含两端）内新建的会话数。

        全局口径（所有会话与人格）；供陪伴月报使用（v0.16.0）。
        """
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM sessions"
            " WHERE substr(created_at, 1, 10) BETWEEN ? AND ?",
            (start, end)).fetchone()
        return int(row["c"]) if row else 0

    def cleanup_older_than(self, days: int) -> int:
        """留存清理（设计书 §6.1：原始消息分级留存）。返回删除条数。"""
        if days <= 0:
            # retention=0：仅保留会话摘要，删除全部原始消息
            cutoff = _now()
        else:
            cutoff = (datetime.now() - timedelta(days=days)).isoformat(
                timespec="seconds")
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM messages WHERE created_at < ?", (cutoff,))
            return cur.rowcount

    def all_messages_for_export(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE status != 'deleted' ORDER BY id").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["content"] = crypto.decrypt(d.pop("content_enc", ""))
            out.append(d)
        return out

    def all_sessions_for_export(self) -> list[dict]:
        rows = self._conn.execute("SELECT * FROM sessions").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["summary"] = crypto.decrypt(d.pop("summary_enc", "") or "")
            out.append(d)
        return out

    # ── 全局消息搜索（v0.9.0）──

    def search_messages(self, q: str, limit: int = 50,
                        max_scan: int = 20000,
                        persona_id: Any = _UNSET) -> list[dict]:
        """跨全部会话的原文关键词搜索（大小写不敏感，最新在前）。

        消息内容字段级加密落库，SQL LIKE 无法作用于密文 → 取回解密后
        在 Python 侧过滤（个人库规模，成本可忽略；扫描上限 max_scan
        条最近消息兜底极端数据量）。附来源会话标题供前端跳转。

        persona_id（v0.12.0）：默认只搜激活人格名下会话的消息——
        搜索不应跨人格泄露聊天内容；显式 None = 全库搜索。
        """
        q = (q or "").strip().lower()
        if not q:
            return []
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE status != 'deleted' "
            "ORDER BY id DESC LIMIT ?", (max_scan,)).fetchall()
        sess_rows = self._conn.execute(
            "SELECT id, title, persona_id FROM sessions").fetchall()
        titles = {str(r["id"]): (r["title"] or "") for r in sess_rows}
        personas = {str(r["id"]): (r["persona_id"] or "local")
                    for r in sess_rows}
        pid = self.resolve_persona(persona_id)
        out: list[dict] = []
        for r in rows:
            d = dict(r)
            sid = str(d["session_id"])
            if pid and personas.get(sid, "local") != pid:
                continue
            content = crypto.decrypt(d.pop("content_enc", ""))
            if q in content.lower():
                d["content"] = content
                d["session_title"] = titles.get(sid, "")
                out.append(d)
                if len(out) >= limit:
                    break
        return out

    # ── 备份导入（v0.9.0）：按 ID 合并，已存在则跳过 ──

    def bulk_import_sessions(self, rows: list[Any]) -> tuple[int, int]:
        """批量导入会话（导出格式：summary 为明文，persona_id 为备份
        内的人格归属；v0.12.0 起由导入方重映射到本机新人格 ID）。"""
        imported = skipped = 0
        with self._db.transaction() as conn:
            for r in rows:
                if not isinstance(r, dict):
                    skipped += 1
                    continue
                sid = str(r.get("id") or "")
                if not sid or conn.execute(
                        "SELECT 1 FROM sessions WHERE id = ?",
                        (sid,)).fetchone():
                    skipped += 1
                    continue
                now = _now()
                # v0.17.5（M-2）：数值字段非法 → 整行跳过并计数，
                # 不再让单条坏数据回滚整个导入事务
                nums = (_as_int(r.get("summary_upto")),
                        _as_int(r.get("intimacy")),
                        _as_int(r.get("memory_disabled")),
                        _as_int(r.get("extract_upto")))
                if any(v is None for v in nums):
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO sessions (id, title, created_at, updated_at, "
                    "summary_enc, summary_upto, emotion, relation_stage, "
                    "intimacy, memory_disabled, extract_upto, persona_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sid, str(r.get("title") or "")[:100],
                     str(r.get("created_at") or now),
                     str(r.get("updated_at") or now),
                     crypto.encrypt(str(r.get("summary") or "")),
                     nums[0],
                     str(r.get("emotion") or ""),
                     str(r.get("relation_stage") or "acquaintance"),
                     nums[1],
                     nums[2],
                     nums[3],
                     str(r.get("persona_id") or "local")))
                imported += 1
        return imported, skipped

    def bulk_import_messages(self, rows: list[Any]) -> tuple[int, int]:
        """批量导入消息（导出格式：content 为明文，导入时用本机密钥
        重新加密）。孤儿消息（来源会话不存在）计入跳过。"""
        imported = skipped = 0
        with self._db.transaction() as conn:
            for r in rows:
                if not isinstance(r, dict):
                    skipped += 1
                    continue
                mid = str(r.get("message_id") or "")
                sid = str(r.get("session_id") or "")
                if not mid or conn.execute(
                        "SELECT 1 FROM messages WHERE message_id = ?",
                        (mid,)).fetchone() \
                        or not sid or not conn.execute(
                        "SELECT 1 FROM sessions WHERE id = ?",
                        (sid,)).fetchone():
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO messages (message_id, session_id, role, "
                    "content_enc, sensitivity, status, trace_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'normal', ?, ?)",
                    (mid, sid, str(r.get("role") or "user"),
                     crypto.encrypt(str(r.get("content") or "")),
                     str(r.get("sensitivity") or "normal"),
                     str(r.get("trace_id") or ""),
                     str(r.get("created_at") or _now())))
                imported += 1
        return imported, skipped

    def wipe_all(self) -> None:
        """删除全部会话与消息（保留用户/审计/设置）。"""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM sessions")
