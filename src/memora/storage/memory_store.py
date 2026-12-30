"""记忆存储 — memories CRUD（设计书 §3.2 记忆卡片模型）。

content/detail 字段级 AES-256-GCM 加密存储（审查意见 #6：敏感记忆的
静态保护不应弱于消息内容）；crypto.decrypt 兼容明文直通，历史数据
在启动迁移（encrypt_plaintext_legacy）前照常可读。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..core import crypto

if TYPE_CHECKING:
    from .db import Database

logger = logging.getLogger(__name__)

MEMORY_TYPES = ("fact", "preference", "event", "emotion", "relationship", "boundary")
MEMORY_STATUS = ("candidate", "confirmed", "disabled", "deleted", "expired")
# 记忆作用域：global = 所有会话可用；session = 仅来源会话可用（跨会话隔离）
MEMORY_SCOPES = ("global", "session")

# v0.12.0 多人格隔离哨兵：区分「未传参」（按 persona_provider 解析激活
# 人格）与「显式 None」（全局视图：向量回填/导出/过期清理/全库统计）。
_UNSET: Any = object()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class MemoryStore:

    def __init__(self, db: Database) -> None:
        self._db = db
        # 激活人格提供器（容器接线到 persona_catalog.is_active）：
        # 未显式传 persona_id 的读写默认按激活人格过滤/归属
        self._persona_provider: Callable[[], str] | None = None

    def set_persona_provider(self, fn: Callable[[], str]) -> None:
        self._persona_provider = fn

    def resolve_persona(self, persona_id: Any = _UNSET) -> str | None:
        """解析人格过滤目标。

        - 未传（_UNSET）：provider 的激活人格；无 provider 返回 None；
        - 显式 None：全局视图（不过滤）；
        - 字符串：指定人格。
        """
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

    def insert(self, item: dict) -> dict:
        """插入记忆卡片。item 需含 type/content；其余字段有默认值。

        user_id 即记忆归属人格（v0.12.0）：未显式给出时按 provider
        解析激活人格（无 provider 兜底 'local'，与历史行为一致）。
        """
        mid = item.get("id") or uuid.uuid4().hex[:16]
        now = _now()
        scope = item.get("scope", "global")
        if scope not in MEMORY_SCOPES:
            scope = "global"
        user_id = item.get("user_id") or self.resolve_persona() or "local"
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO memories (id, user_id, session_id, type, "
                "content, detail, source_message_ids, confidence, sensitivity, "
                "status, requires_confirmation, locked, scope, source, "
                "conflict_with, created_at, updated_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mid,
                    user_id,
                    item.get("session_id", ""),
                    item["type"] if item.get("type") in MEMORY_TYPES else "fact",
                    crypto.encrypt(item.get("content", "")[:200]),
                    crypto.encrypt(item.get("detail", "")[:500]),
                    json.dumps(item.get("source_message_ids", []),
                               ensure_ascii=False),
                    float(item.get("confidence", 0.5)),
                    item.get("sensitivity", "normal"),
                    item.get("status", "candidate"),
                    int(item.get("requires_confirmation", 0)),
                    int(item.get("locked", 0)),
                    scope,
                    item.get("source", "") or "",
                    json.dumps(item.get("conflict_with", []),
                               ensure_ascii=False),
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
        persona_id: Any = _UNSET,
    ) -> list[dict]:
        sql = "SELECT * FROM memories WHERE 1=1"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " AND user_id = ?"
            params.append(pid)
        if status:
            sql += " AND status = ?"
            params.append(status)
        else:
            sql += " AND status != 'deleted'"
        if mtype:
            sql += " AND type = ?"
            params.append(mtype)
        if q and q.strip():
            # 关键词搜索：记忆内容 + 原话引用（detail）一起匹配。
            # 内容加密落库后 SQL LIKE 无法作用于密文 → 取回解密后
            # 在 Python 侧过滤（个人库规模，成本可忽略）。
            sql += " ORDER BY updated_at DESC"
            rows = self._conn.execute(sql, params).fetchall()
            needle = q.strip().casefold()
            hits = [self._row_to_dict(r) for r in rows]
            hits = [m for m in hits
                    if needle in (m.get("content") or "").casefold()
                    or needle in (m.get("detail") or "").casefold()]
            return hits[offset:offset + limit]
        sql += " ORDER BY updated_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def active_confirmed(self, session_id: str | None = None,
                         persona_id: Any = _UNSET) -> list[dict]:
        """全部已确认且未过期的记忆（检索候选集）。

        session_id 为 None 时返回全库（图谱/向量回填/人格摘要等全局视图）；
        为字符串时按作用域过滤：global 记忆对所有会话可见，
        scope=session 的记忆仅在来源会话（session_id 相等）可见。

        persona_id（v0.12.0 多人格隔离）：未传按 provider 解析激活人格；
        显式 None = 跨人格全局视图（向量回填/导出/统计等）；字符串 =
        只看该人格的记忆。
        """
        sql = "SELECT * FROM memories WHERE status = 'confirmed'"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " AND user_id = ?"
            params.append(pid)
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

    def update(self, memory_id: str, **fields: Any) -> bool:
        allowed = {"content", "detail", "type", "confidence", "sensitivity",
                   "status", "requires_confirmation", "locked", "expires_at",
                   "source_message_ids", "scope", "source", "conflict_with"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in ("source_message_ids", "conflict_with") \
                    and isinstance(v, list):
                v = json.dumps(v, ensure_ascii=False)
            if k in ("content", "detail"):
                v = crypto.encrypt(str(v))
            if k == "requires_confirmation" or k == "locked":
                v = int(bool(v))
            sets.append(f"{k} = ?")
            params.append(v)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.extend([_now(), memory_id])
        with self._db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE memories SET {', '.join(sets)} WHERE id = ?", params)
            return cur.rowcount > 0

    def delete(self, memory_id: str) -> bool:
        """软删除（保留审计追溯；检索层永不返回）。"""
        return self.update(memory_id, status="deleted")

    def purge(self, memory_id: str) -> bool:
        """物理删除（硬删行；仅记忆服务对过期记忆调用，v0.4.1）。"""
        with self._db.transaction() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?",
                               (memory_id,))
            return cur.rowcount > 0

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

    def count_created_between(self, start: str, end: str) -> dict[str, int]:
        """[start, end]（YYYY-MM-DD，含两端）内新增的记忆数。

        全局口径（所有人格），排除已软删除；返回 {total, confirmed}。
        供陪伴月报使用（v0.16.0）。
        """
        row = self._conn.execute(
            "SELECT COUNT(*) AS total,"
            " COALESCE(SUM(CASE WHEN status = 'confirmed'"
            " THEN 1 ELSE 0 END), 0) AS confirmed"
            " FROM memories WHERE status != 'deleted'"
            " AND substr(created_at, 1, 10) BETWEEN ? AND ?",
            (start, end)).fetchone()
        return {"total": int(row["total"] or 0) if row else 0,
                "confirmed": int(row["confirmed"] or 0) if row else 0}

    def on_this_day(self, month_day: str,
                    persona_id: Any = _UNSET) -> list[dict]:
        """往年今天的同月日 created 的记忆（v0.16.0「那年今日」）。

        month_day 为 MM-DD；只取往年（年份 < 今年），排除软删除；
        默认按激活人格过滤（与记忆页其他读取一致）。按创建时间倒序
        （最近一年在前），内容已解密。格式非法返回空列表。
        """
        if len(month_day) != 5 or month_day[2] != "-":
            return []
        mm, dd = month_day.split("-")
        sql = ("SELECT * FROM memories WHERE status != 'deleted'"
               " AND substr(created_at, 6, 2) = ?"
               " AND substr(created_at, 9, 2) = ?"
               " AND CAST(substr(created_at, 1, 4) AS INTEGER) < ?")
        params: list[Any] = [mm, dd, datetime.now().year]
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " AND user_id = ?"
            params.append(pid)
        sql += " ORDER BY created_at DESC"
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def find_similar(self, content: str, limit: int = 5,
                     persona_id: Any = _UNSET) -> list[dict]:
        """去重/冲突检测用：内容子串/被包含的已有记忆。

        persona_id（v0.12.0）：默认只在同一人格内比较——冲突裁决
        不应跨人格串数据（「喜欢奶茶」在两个人格下可以并存）。
        """
        if not content:
            return []
        sql = "SELECT * FROM memories WHERE status != 'deleted'"
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            sql += " AND user_id = ?"
            params.append(pid)
        rows = self._conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = self._row_to_dict(r)
            c = d.get("content", "")
            # v0.17.6（B-L8）：包含判断加最小长度防护——空串/极短历史内容
            # （如「好」）是任何内容的子串，`c in content` 恒真会让去重
            # 全库误命中。len(c) >= 4 才做双向包含判断；bigram 重叠对短
            # 串自身返回 0（_bigrams 为空集），不受影响、照常兜底。
            contained = len(c) >= 4 and (content in c or c in content)
            if contained or _bigram_overlap(content, c) > 0.5:
                out.append(d)
            if len(out) >= limit:
                break
        return out

    def mark_expired(self) -> int:
        now = _now()
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE memories SET status = 'expired' WHERE status IN "
                "('candidate', 'confirmed') AND expires_at != '' AND expires_at < ?",
                (now,))
            return cur.rowcount

    def stats(self, persona_id: Any = _UNSET) -> dict:
        where = ""
        params: list[Any] = []
        pid = self.resolve_persona(persona_id)
        if pid:
            where = "WHERE user_id = ?"
            params.append(pid)
        rows = self._conn.execute(
            f"SELECT status, COUNT(*) AS c FROM memories {where} "
            "GROUP BY status", params).fetchall()
        out = {r["status"]: r["c"] for r in rows}
        total = sum(out.values())
        # 作用域/来源统计（v0.6.0）：未删除记忆的分布，供记忆页治理视图——
        # 作用域分布回答「多少记忆跨会话生效」，来源分布回答「多少是
        # 规则自动记住的」（「自动记住」徽标的总量口径）
        scope_rows = self._conn.execute(
            "SELECT scope, COUNT(*) AS c FROM memories "
            + ("WHERE user_id = ? AND status != 'deleted' GROUP BY scope"
               if pid else
               "WHERE status != 'deleted' GROUP BY scope"),
            params).fetchall()
        by_scope = {(r["scope"] or "global"): r["c"] for r in scope_rows}
        src_rows = self._conn.execute(
            "SELECT source, COUNT(*) AS c FROM memories "
            + ("WHERE user_id = ? AND status != 'deleted' GROUP BY source"
               if pid else
               "WHERE status != 'deleted' GROUP BY source"),
            params).fetchall()
        by_source = {(r["source"] or "legacy"): r["c"] for r in src_rows}
        return {"total": total, "by_status": out,
                "by_scope": by_scope, "by_source": by_source}

    def purge_persona(self, persona_id: str) -> list[str]:
        """硬删某人格的全部记忆（v0.12.0 人格级联删除，物理删除无残留）。

        返回被删除的记忆 ID 列表——调用方据此级联清理向量索引与
        图谱关系边（vectors.delete / relations.delete_for）。

        v0.17.5：读 ID 与删除放入同一事务——此前读在事务外，并发插入
        的新记忆会被删除却不在返回列表里，向量/关系边随之漏清。
        """
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT id FROM memories WHERE user_id = ?",
                (persona_id,)).fetchall()
            ids = [str(r["id"]) for r in rows]
            if ids:
                conn.execute("DELETE FROM memories WHERE user_id = ?",
                             (persona_id,))
        return ids

    def all_for_export(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM memories ORDER BY created_at").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def bulk_import(self, rows: list[Any]) -> tuple[int, int]:
        """批量导入记忆（v0.9.0 备份恢复）：按 ID 合并，已存在则跳过。

        导出文件中的 content/detail 为明文，insert 会用本机密钥重新
        加密落库；不覆盖本地已有同 ID 记忆（保护本地较新的编辑）。

        v0.17.6（B-M2）：rows 来自备份文件（不可信输入）——confidence/
        requires_confirmation/locked 等字段为非法值（"abc"/"yes"）时
        insert 抛 ValueError 穿透，已成功行已提交 → 半完成态 + 重试死锁。
        现按行捕获 (ValueError, TypeError) 跳过并计数（对照
        session_store._as_int 的「坏行跳过 + 计数」范式），幂等语义不变
        （按 id INSERT OR REPLACE，已存在仍跳过）。
        """
        imported = skipped = 0
        for r in rows:
            if not isinstance(r, dict):
                skipped += 1
                continue
            mid = str(r.get("id") or "")
            if not mid or not str(r.get("content") or "").strip() \
                    or self.get(mid):
                skipped += 1
                continue
            try:
                self.insert(r)
            except (ValueError, TypeError) as e:
                # 坏行（数值字段非法等）：跳过并计数，不中断其余行导入
                logger.warning("记忆导入跳过坏行 id=%s：%s", mid, e)
                skipped += 1
                continue
            imported += 1
        if skipped:
            logger.info("记忆导入完成：导入 %d 行，跳过 %d 行（坏行/已存在）",
                        imported, skipped)
        return imported, skipped

    def wipe_all(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM memories")

    def encrypt_plaintext_legacy(self) -> int:
        """一次性迁移：把历史明文记忆的 content/detail 加密（幂等）。

        启动维护时调用；crypto.encrypt 对空串与已加密值直通，
        密钥不可用时降级不动数据。返回实际加密的行数。
        """
        rows = self._conn.execute(
            "SELECT id, content, detail FROM memories").fetchall()
        n = 0
        with self._db.transaction() as conn:
            for r in rows:
                content = r["content"] or ""
                detail = r["detail"] or ""
                # 已加密值直通（encrypt 不识别前缀，重复加密会破坏数据）
                new_content = (content if crypto.is_encrypted(content)
                               else crypto.encrypt(content))
                new_detail = (detail if crypto.is_encrypted(detail)
                              else crypto.encrypt(detail))
                if (new_content, new_detail) != (content, detail):
                    conn.execute(
                        "UPDATE memories SET content = ?, detail = ? "
                        "WHERE id = ?", (new_content, new_detail, r["id"]))
                    n += 1
        return n

    @staticmethod
    def _row_to_dict(row: Any) -> dict:
        d = dict(row)
        # 字段级解密（明文直通，兼容未迁移的历史数据）
        d["content"] = crypto.decrypt(d.get("content") or "")
        d["detail"] = crypto.decrypt(d.get("detail") or "")
        try:
            d["source_message_ids"] = json.loads(d.get("source_message_ids") or "[]")
        except Exception:
            d["source_message_ids"] = []
        try:
            d["conflict_with"] = json.loads(d.get("conflict_with") or "[]")
        except Exception:
            d["conflict_with"] = []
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
