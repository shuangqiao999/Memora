"""记忆关系存储 — memory_relations 表（图谱 LLM 关系边）。

与向量相似度边（查询时即时计算、不落库）不同，LLM 抽取的类型化
关系边持久化在此表：source/target 按字典序规范化去重（无向边语义），
relation 为简短关系描述（如「同属工作项目」「同一位家人」）。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class RelationStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def upsert(self, source_id: str, target_id: str,
               relation: str = "", origin: str = "llm") -> bool:
        """写入/更新一条无向关系边（规范化端点顺序去重）。

        同对记忆已存在时更新关系描述；返回是否产生写入。
        """
        if not source_id or not target_id or source_id == target_id:
            return False
        a, b = sorted((source_id, target_id))
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id, relation FROM memory_relations "
                "WHERE source_id = ? AND target_id = ?", (a, b)).fetchone()
            if row:
                if relation and row["relation"] != relation:
                    conn.execute(
                        "UPDATE memory_relations SET relation = ? WHERE id = ?",
                        (relation[:60], row["id"]))
                    return True
                return False
            conn.execute(
                "INSERT INTO memory_relations (id, source_id, target_id, "
                "relation, origin, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex[:16], a, b, relation[:60], origin, _now()))
            return True

    def list_all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT source_id, target_id, relation, origin, created_at "
            "FROM memory_relations ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def delete_for(self, memory_id: str) -> int:
        """删除与某记忆相关的全部关系边（记忆删除/禁用时调用）。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM memory_relations WHERE source_id = ? OR target_id = ?",
                (memory_id, memory_id))
            return cur.rowcount

    def clear(self) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute("DELETE FROM memory_relations")
            return cur.rowcount

    def count(self) -> int:
        return self._conn.execute(
            "SELECT count(*) FROM memory_relations").fetchone()[0]
