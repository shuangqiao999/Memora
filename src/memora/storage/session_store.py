"""会话存储 — sessions / messages CRUD，消息内容字段级加密（设计书 §5.2）。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..core import crypto

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SessionStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    # ── 会话 ──

    def create_session(self, title: str = "") -> dict:
        sid = uuid.uuid4().hex[:16]
        now = _now()
        with self._conn as conn:
            conn.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (sid, title, now, now))
        return self.get_session(sid) or {"id": sid, "title": title}

    def ensure_session(self, session_id: str, title: str = "") -> dict:
        """按固定 ID 获取会话，不存在则创建（QQ 机器人等外部通道用）。

        与 create_session（随机 ID）不同：外部通道需要把同一用户/群
        确定性映射到同一会话，保证记忆与上下文延续。
        """
        existing = self.get_session(session_id)
        if existing:
            return existing
        now = _now()
        with self._conn as conn:
            conn.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)", (session_id, title, now, now))
        return self.get_session(session_id) or {"id": session_id, "title": title}

    def list_sessions(self, limit: int = 100) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_session(self, session_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def rename_session(self, session_id: str, title: str) -> None:
        with self._conn as conn:
            conn.execute(
                "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
                (title, _now(), session_id))

    def set_memory_disabled(self, session_id: str, disabled: bool) -> bool:
        """设置无痕会话标记（不读不写长期记忆）。返回是否命中会话。"""
        with self._conn as conn:
            cur = conn.execute(
                "UPDATE sessions SET memory_disabled = ?, updated_at = ? "
                "WHERE id = ?",
                (int(bool(disabled)), _now(), session_id))
            return cur.rowcount > 0

    def touch_session(self, session_id: str) -> None:
        with self._conn as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (_now(), session_id))

    def delete_session(self, session_id: str) -> None:
        with self._conn as conn:
            conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def set_summary(self, session_id: str, summary: str, upto_message_id: int) -> None:
        with self._conn as conn:
            conn.execute(
                "UPDATE sessions SET summary_enc = ?, summary_upto = ?, "
                "updated_at = ? WHERE id = ?",
                (crypto.encrypt(summary), upto_message_id, _now(), session_id))

    def set_extract_upto(self, session_id: str, rowid: int) -> None:
        """推进记忆增量抽取位点（已抽取到的消息 rowid；审查意见 #2）。"""
        with self._conn as conn:
            conn.execute(
                "UPDATE sessions SET extract_upto = ? WHERE id = ?",
                (int(rowid), session_id))

    def advance_all_extract_upto(self) -> int:
        """全部会话位点推进到各自当前最后一条消息（v0.4.1）。

        「不记忆模式」全局关闭期间产生的消息视为不可抽取——重新开启
        记忆后不补抽；返回受影响的会话数。
        """
        with self._conn as conn:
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

    def update_emotion(self, session_id: str, emotion: str) -> None:
        with self._conn as conn:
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
        with self._conn as conn:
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

    def delete_message(self, message_id: str) -> bool:
        with self._conn as conn:
            cur = conn.execute(
                "UPDATE messages SET status = 'deleted' WHERE message_id = ?",
                (message_id,))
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

    def last_message_rowid(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT MAX(id) AS m FROM messages WHERE session_id = ?",
            (session_id,)).fetchone()
        return int(row["m"] or 0)

    def cleanup_older_than(self, days: int) -> int:
        """留存清理（设计书 §6.1：原始消息分级留存）。返回删除条数。"""
        if days <= 0:
            # retention=0：仅保留会话摘要，删除全部原始消息
            cutoff = _now()
        else:
            cutoff = (datetime.now() - timedelta(days=days)).isoformat(
                timespec="seconds")
        with self._conn as conn:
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

    def wipe_all(self) -> None:
        """删除全部会话与消息（保留用户/审计/设置）。"""
        with self._conn as conn:
            conn.execute("DELETE FROM messages")
            conn.execute("DELETE FROM sessions")
