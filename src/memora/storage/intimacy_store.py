"""亲密度评估存储 — append-only 历史表（最新一条即当前值）。

每次 LLM 按聊天内容打分后追加一行（score/level/reason/session_id），
当前亲密度 = 最新一行的 score；历史保留用于趋势展示与审计。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class IntimacyStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def add(self, score: int, level: str, reason: str,
            session_id: str = "") -> dict:
        with self._conn as conn:
            cur = conn.execute(
                "INSERT INTO intimacy_evals (score, level, reason, "
                "session_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (int(score), level, reason[:200], session_id, _now()))
            row = conn.execute(
                "SELECT * FROM intimacy_evals WHERE id = ?",
                (cur.lastrowid,)).fetchone()
        return dict(row)

    def latest(self) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM intimacy_evals ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def list_recent(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM intimacy_evals ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM intimacy_evals").fetchone()
        return int(row["c"]) if row else 0

    def bulk_import(self, rows: list[Any]) -> int:
        """批量导入亲密度评估历史（v0.9.0 备份恢复）。

        append-only 表无自然主键 → 按 (created_at, score) 去重，
        重复导入同一份备份不会产生双份历史。返回实际导入条数。
        """
        n = 0
        with self._conn as conn:
            for r in rows:
                if not isinstance(r, dict):
                    continue
                created = str(r.get("created_at") or "")
                try:
                    score = int(r.get("score") or 0)
                except (TypeError, ValueError):
                    continue
                if not created:
                    continue
                dup = conn.execute(
                    "SELECT 1 FROM intimacy_evals WHERE created_at = ? "
                    "AND score = ?", (created, score)).fetchone()
                if dup:
                    continue
                conn.execute(
                    "INSERT INTO intimacy_evals (score, level, reason, "
                    "session_id, created_at) VALUES (?, ?, ?, ?, ?)",
                    (score, str(r.get("level") or ""),
                     str(r.get("reason") or "")[:200],
                     str(r.get("session_id") or ""), created))
                n += 1
        return n

    def clear_all(self) -> None:
        with self._conn as conn:
            conn.execute("DELETE FROM intimacy_evals")
