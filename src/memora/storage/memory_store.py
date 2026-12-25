"""记忆存储 — memories CRUD（设计书 §3.2 记忆卡片模型）。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from typing import Any

MEMORY_TYPES = ("fact", "preference", "event", "emotion", "relationship", "boundary")
MEMORY_STATUS = ("candidate", "confirmed", "disabled", "deleted", "expired")
# 记忆作用域：global = 所有会话可用；session = 仅来源会话可用（跨会话隔离）
MEMORY_SCOPES = ("global", "session")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class MemoryStore:

    def __init__(self, db) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def insert(self, item: dict) -> dict:
        """插入记忆卡片。item 需含 type/content；其余字段有默认值。"""
        mid = item.get("id") or uuid.uuid4().hex[:16]
        now = _now()
        scope = item.get("scope", "global")
        if scope not in MEMORY_SCOPES:
            scope = "global"
        with self._conn as conn:
            conn.execute(
                "INSERT OR REPLACE INTO memories (id, user_id, session_id, type, "
                "content, detail, source_message_ids, confidence, sensitivity, "
                "status, requires_confirmation, locked, scope, created_at, "
                "updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    item.get("user_id", "local"),
                    item.get("session_id", ""),
                    item["type"] if item.get("type") in MEMORY_TYPES else "fact",
                    item.get("content", "")[:200],
                    item.get("detail", "")[:500],
                    json.dumps(item.get("source_message_ids", []),
                               ensure_ascii=False),
                    float(item.get("confidence", 0.5)),
                    item.get("sensitivity", "normal"),
                    item.get("status", "candidate"),
                    int(item.get("requires_confirmation", 0)),
                    int(item.get("locked", 0)),
                    scope,
                    item.get("created_at", now),
                    now,
                    item.get("expires_at", ""),
                ))
        return self.get(mid) or {"id": mid, **item}

    def get(self, memory_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_memories(
        self,
        status: str | None = None,
        mtype: str | None = None,
        limit: int = 200,
        offset: int = 0,
        q: str | None = None,
    ) -> list[dict]:
        sql = "SELECT * FROM memories WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        else:
            sql += " AND status != 'deleted'"
        if mtype:
            sql += " AND type = ?"
            params.append(mtype)
        if q and q.strip():
            # 关键词搜索：记忆内容 + 原话引用（detail）一起匹配
            sql += " AND (content LIKE ? OR detail LIKE ?)"
            like = f"%{q.strip()}%"
            params.extend([like, like])
        sql += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def active_confirmed(self, session_id: str | None = None) -> list[dict]:
        """全部已确认且未过期的记忆（检索候选集）。

        session_id 为 None 时返回全库（图谱/向量回填/人格摘要等全局视图）；
        为字符串时按作用域过滤：global 记忆对所有会话可见，
        scope=session 的记忆仅在来源会话（session_id 相等）可见。
        """
        sql = "SELECT * FROM memories WHERE status = 'confirmed'"
        params: list[Any] = []
        if session_id is not None:
            sql += " AND (scope <> 'session' OR session_id = ?)"
            params.append(session_id)
        rows = self._conn.execute(sql, params).fetchall()
        now = _now()
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            if d.get("expires_at") and d["expires_at"] < now:
                continue
            out.append(d)
        return out

    def update(self, memory_id: str, **fields) -> bool:
        allowed = {"content", "detail", "type", "confidence", "sensitivity",
                   "status", "requires_confirmation", "locked", "expires_at",
                   "source_message_ids", "scope"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "source_message_ids" and isinstance(v, list):
                v = json.dumps(v, ensure_ascii=False)
            if k == "requires_confirmation" or k == "locked":
                v = int(bool(v))
            sets.append(f"{k} = ?")
            params.append(v)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.extend([_now(), memory_id])
        with self._conn as conn:
            cur = conn.execute(
                f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", params)
            return cur.rowcount > 0

    def delete(self, memory_id: str) -> bool:
        """软删除（保留审计追溯；检索层永不返回）。"""
        return self.update(memory_id, status="deleted")

    def session_scoped(self, session_id: str) -> list[dict]:
        """某会话名下全部未删除的「仅本会话」记忆（删除会话时级联清理用）。

        含 candidate/confirmed/disabled/expired 各状态（deleted 除外）——
        它们都属于该会话，会话删除后不再有会话上下文可引用。
        """
        if not session_id:
            return []
        rows = self._conn.execute(
            "SELECT * FROM memories WHERE session_id = ? "
            "AND scope = 'session' AND status != 'deleted'",
            (session_id,)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def count_session_scoped(self) -> dict[str, int]:
        """各会话名下「仅本会话」记忆计数（会话列表回显，删除确认框用）。"""
        rows = self._conn.execute(
            "SELECT session_id, COUNT(*) AS c FROM memories "
            "WHERE scope = 'session' AND status != 'deleted' "
            "GROUP BY session_id").fetchall()
        return {r["session_id"]: int(r["c"]) for r in rows}

    def find_similar(self, content: str, limit: int = 5) -> list[dict]:
        """去重用：内容子串/被包含的已有记忆。"""
        if not content:
            return []
        rows = self._conn.execute(
            "SELECT * FROM memories WHERE status != 'deleted'").fetchall()
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            c = d.get("content", "")
            if content in c or c in content or _bigram_overlap(content, c) > 0.5:
                out.append(d)
            if len(out) >= limit:
                break
        return out

    def mark_expired(self) -> int:
        now = _now()
        with self._conn as conn:
            cur = conn.execute(
                "UPDATE memories SET status = 'expired' WHERE status IN "
                "('candidate', 'confirmed') AND expires_at != '' AND expires_at < ?",
                (now,))
            return cur.rowcount

    def stats(self) -> dict:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS c FROM memories GROUP BY status").fetchall()
        out = {r["status"]: r["c"] for r in rows}
        total = sum(out.values())
        return {"total": total, "by_status": out}

    def all_for_export(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM memories ORDER BY created_at").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def wipe_all(self) -> None:
        with self._conn as conn:
            conn.execute("DELETE FROM memories")

    @staticmethod
    def _row_to_dict(row) -> dict:
        d = dict(row)
        try:
            d["source_message_ids"] = json.loads(d.get("source_message_ids") or "[]")
        except Exception:
            d["source_message_ids"] = []
        d["requires_confirmation"] = bool(d.get("requires_confirmation"))
        d["locked"] = bool(d.get("locked"))
        return d


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


def _bigram_overlap(a: str, b: str) -> float:
    ba, bb = _bigrams(a), _bigrams(b)
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / min(len(ba), len(bb))
