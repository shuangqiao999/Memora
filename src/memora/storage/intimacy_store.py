"""亲密度评估存储 — append-only 历史表（最新一条即当前值）。

每次 LLM 按聊天内容打分后追加一行（score/level/reason/session_id），
当前亲密度 = 最新一行的 score；历史保留用于趋势展示与审计。

v0.12.0 多人格隔离：persona_id 标记评估归属人格；查询默认按激活
人格过滤，平滑限幅的基准历史也只看本人格（关系进度互不串扰）。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

# v0.12.0 多人格隔离哨兵：未传参按 persona_provider 解析激活人格；
# 显式 None = 跨人格全局视图（导出/全库计数等）。
_UNSET: Any = object()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class IntimacyStore:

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

    def add(self, score: int, level: str, reason: str,
            session_id: str = "", persona_id: Any = _UNSET) -> dict:
        pid = self.resolve_persona(persona_id) or "local"
        with self._db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO intimacy_evals (score, level, reason, "
                "session_id, persona_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(score), level, reason[:200], session_id, pid, _now()))
            row = conn.execute(
                "SELECT * FROM intimacy_evals WHERE id = ?",
                (cur.lastrowid,)).fetchone()
        return dict(row)

    def latest(self, persona_id: Any = _UNSET) -> dict | None:
        sql = "SELECT * FROM intimacy_evals"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " WHERE persona_id = ?"
            params.append(pid)
        sql += " ORDER BY id DESC LIMIT 1"
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def list_recent(self, limit: int = 20,
                    persona_id: Any = _UNSET) -> list[dict]:
        sql = "SELECT * FROM intimacy_evals"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " WHERE persona_id = ?"
            params.append(pid)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count(self, persona_id: Any = _UNSET) -> int:
        sql = "SELECT COUNT(*) AS c FROM intimacy_evals"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " WHERE persona_id = ?"
            params.append(pid)
        row = self._conn.execute(sql, params).fetchone()
        return int(row["c"]) if row else 0

    def stats_between(self, start: str, end: str) -> dict:
        """[start, end]（YYYY-MM-DD，含两端）内的亲密度变化。

        全局口径（所有人格），返回 {evaluations, first_score, last_score,
        delta}：窗口内首末次评估分与变化量；窗口内无评估时分数与变化
        为 None。供陪伴月报使用（v0.16.0）。
        """
        rows = self._conn.execute(
            "SELECT score FROM intimacy_evals"
            " WHERE substr(created_at, 1, 10) BETWEEN ? AND ?"
            " ORDER BY id", (start, end)).fetchall()
        scores = [int(r["score"]) for r in rows]
        if not scores:
            return {"evaluations": 0, "first_score": None,
                    "last_score": None, "delta": None}
        return {"evaluations": len(scores), "first_score": scores[0],
                "last_score": scores[-1], "delta": scores[-1] - scores[0]}

    def purge_persona(self, persona_id: str) -> int:
        """硬删某人格的全部评估历史（v0.12.0 人格级联删除）。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM intimacy_evals WHERE persona_id = ?",
                (persona_id,))
            return cur.rowcount

    def bulk_import(self, rows: list[Any]) -> int:
        """批量导入亲密度评估历史（v0.9.0 备份恢复）。

        append-only 表无自然主键 → 按 (created_at, score) 去重，
        重复导入同一份备份不会产生双份历史。persona_id 随导出行
        携带（v0.12.0 起由导入方重映射到本机新人格 ID）。
        返回实际导入条数。
        """
        n = 0
        with self._db.transaction() as conn:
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
                    "session_id, persona_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (score, str(r.get("level") or ""),
                     str(r.get("reason") or "")[:200],
                     str(r.get("session_id") or ""),
                     str(r.get("persona_id") or "local"), created))
                n += 1
        return n

    def clear_all(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM intimacy_evals")
