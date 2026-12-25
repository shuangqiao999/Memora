"""异步任务 outbox — SQLite 任务表 + asyncio worker（设计书 §11.1）。

记忆抽取、会话摘要、人格评估均为异步任务，避免阻塞聊天主流程；
进程重启后未完成任务可恢复（status=pending/running 重新入队）。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class JobStore:

    def __init__(self, db) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def enqueue(self, kind: str, payload: dict | None = None) -> str:
        jid = uuid.uuid4().hex[:16]
        now = _now()
        with self._conn as conn:
            conn.execute(
                "INSERT INTO jobs (id, kind, payload_json, status, created_at, "
                "updated_at) VALUES (?, ?, ?, 'pending', ?, ?)",
                (jid, kind, json.dumps(payload or {}, ensure_ascii=False), now, now))
        return jid

    def claim_next(self) -> dict | None:
        """原子地领取一个待处理任务（含崩溃恢复：running 超时重置）。"""
        now = _now()
        with self._conn as conn:
            # 恢复长时间处于 running 的孤儿任务（进程崩溃）
            conn.execute(
                "UPDATE jobs SET status = 'pending', updated_at = ? "
                "WHERE status = 'running' AND updated_at < ?",
                (now, _minutes_ago(10)))
            row = conn.execute(
                "SELECT * FROM jobs WHERE status = 'pending' "
                "ORDER BY id ASC LIMIT 1").fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? WHERE id = ?",
                (now, row["id"]))
        d = dict(row)
        try:
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        return d

    def mark_done(self, job_id: str) -> None:
        with self._conn as conn:
            conn.execute(
                "UPDATE jobs SET status = 'done', updated_at = ? WHERE id = ?",
                (_now(), job_id))

    def mark_failed(self, job_id: str, error: str) -> None:
        with self._conn as conn:
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, updated_at = ? "
                "WHERE id = ?", (error[:300], _now(), job_id))

    def pending_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status IN ('pending', 'running')"
        ).fetchone()
        return int(row["c"]) if row else 0

    def has_pending(self, kind: str) -> bool:
        """是否已有同类型任务在排队/执行（用于去重入队）。"""
        row = self._conn.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND status IN "
            "('pending', 'running') LIMIT 1", (kind,)).fetchone()
        return row is not None

    def pending_payload(self, kind: str) -> dict | None:
        """同类型最早排队任务的 payload（合并入队用，如 graph_extract）。"""
        row = self._conn.execute(
            "SELECT payload_json FROM jobs WHERE kind = ? AND status = 'pending' "
            "ORDER BY id ASC LIMIT 1", (kind,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload_json"] or "{}")
        except Exception:
            return {}

    def recent(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def _minutes_ago(minutes: int) -> str:
    from datetime import timedelta
    return (datetime.now() - timedelta(minutes=minutes)).isoformat(
        timespec="seconds")
