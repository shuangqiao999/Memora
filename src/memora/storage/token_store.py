"""Token 用量统计存储 — append-only，每次模型调用一行（v0.14.0）。

记录每次 LLM / Embedding 调用的真实消耗（场景、模型、输入/输出/合计/
思考 tokens），供前端「用量」页展示；「思考」为模型服务返回的推理
token 部分（completion_tokens_details.reasoning_tokens，输出 tokens 的
子集，OpenAI 约定）。

用量统计为本地计量元数据，不含对话内容；不随备份导出；随隐私中心
「删除全部数据」一并清空。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _to_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


class TokenStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def record(self, scene: str, model: str, prompt_tokens: int,
               completion_tokens: int, total_tokens: int,
               reasoning_tokens: int = 0) -> None:
        """追加一条用量记录（LLM / Embedding 客户端记录钩子调用）。"""
        prompt = _to_int(prompt_tokens)
        completion = _to_int(completion_tokens)
        total = _to_int(total_tokens) or prompt + completion
        # 思考 tokens 为输出 tokens 的子集（OpenAI 约定），钳制上限防脏数据
        reasoning = min(_to_int(reasoning_tokens), completion)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO token_usages (scene, model, prompt_tokens,"
                " completion_tokens, total_tokens, reasoning_tokens,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(scene or "unknown")[:32], str(model or "")[:100],
                 prompt, completion, total, reasoning, _now()))

    def summary(self, days: int = 30, recent_limit: int = 50) -> dict[str, Any]:
        """聚合视图：总计 + 按场景 + 按天（近 N 天）+ 最近明细。

        无记录时返回 totals 全零的空结构（前端据此渲染空态）。
        """
        agg = ("COUNT(*) AS calls,"
               " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
               " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
               " COALESCE(SUM(total_tokens), 0) AS total_tokens,"
               " COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens")
        from datetime import timedelta

        # 按天聚合在 SQL 端按窗口过滤（命中 idx_token_created；总计仍覆盖全史）
        cutoff = ((datetime.now() - timedelta(days=max(1, days) - 1))
                  .date().isoformat() + "T00:00:00")
        # v0.17.6（B-L5）：纯读聚合直接走 self._conn（对照同文件 count/
        # totals_between 的读范式）——此前用写事务包裹 4 条 SELECT，持
        # _tx_lock 阻塞并发写；WAL 下读无需事务锁。
        conn = self._conn
        row = conn.execute(f"SELECT {agg} FROM token_usages").fetchone()
        totals = dict(row) if row else {
            "calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "reasoning_tokens": 0}
        scenes = [dict(r) for r in conn.execute(
            f"SELECT scene, {agg} FROM token_usages"
            " GROUP BY scene ORDER BY total_tokens DESC")]
        daily = [dict(r) for r in conn.execute(
            f"SELECT substr(created_at, 1, 10) AS date, {agg}"
            " FROM token_usages WHERE created_at >= ?"
            " GROUP BY date ORDER BY date", (cutoff,))]
        recent = [dict(r) for r in conn.execute(
            "SELECT id, scene, model, prompt_tokens, completion_tokens,"
            " total_tokens, reasoning_tokens, created_at"
            " FROM token_usages ORDER BY id DESC LIMIT ?",
            (recent_limit,))]
        return {
            "totals": totals,
            "scenes": scenes,
            "daily": daily,
            "recent": recent,
        }

    def count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM token_usages").fetchone()
        return int(row["c"]) if row else 0

    def totals_between(self, month: str) -> dict[str, int]:
        """某月（YYYY-MM）的调用次数与总消耗（v0.16.0 陪伴月报）。

        命中 idx_token_created 前缀（created_at 为 ISO 字符串，前缀
        匹配可走索引）；无记录时全零。
        """
        row = self._conn.execute(
            "SELECT COUNT(*) AS calls,"
            " COALESCE(SUM(total_tokens), 0) AS total_tokens"
            " FROM token_usages WHERE substr(created_at, 1, 7) = ?",
            (month,)).fetchone()
        return {"calls": int(row["calls"] or 0) if row else 0,
                "total_tokens": int(row["total_tokens"] or 0) if row else 0}

    def clear_all(self) -> None:
        """清空全部用量统计（隐私中心「删除全部数据」联动）。"""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM token_usages")
