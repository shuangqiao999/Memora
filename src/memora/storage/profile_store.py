"""用户画像存储（v0.7.0）— user_profiles / profile_items / profile_versions。

画像独立于人格文件（persona_profiles）：人格文件描述「AI 是谁」，
用户画像描述「用户希望被如何对待」，由已确认记忆聚合生成、经用户
确认后注入系统提示词。状态机：

    off（关闭/未生成）→ pending（候选，不注入）→ active（生效，注入）
    active → stale（来源记忆变化，失效停注入）→ 重新生成 pending → active
    任意 → off（用户关闭）；DELETE 物理清空画像、分项与版本。

版本策略（MVP）：确认生效时把上一版 active 归档进 profile_versions
（至少保留上一版），当前版只存 user_profiles 一行。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

PROFILE_STATUSES = ("off", "insufficient", "pending", "active", "stale")
# 画像分项类别（spec：沟通偏好/常聊话题/关系节奏/明确边界/不喜欢的方式）
PROFILE_CATEGORIES = ("communication_preference", "frequent_topic",
                      "relationship_pace", "boundary", "dislike")
CATEGORY_NAMES = {
    "communication_preference": "沟通偏好",
    "frequent_topic": "常聊话题",
    "relationship_pace": "关系节奏",
    "boundary": "明确边界",
    "dislike": "不喜欢的方式",
}
# 分项与摘要长度上限（spec：text ≤ 60 字、summary ≤ 120 字）
MAX_ITEM_TEXT = 60
MAX_SUMMARY = 120
# 注入提示词的最大字数（spec：≤ 600 字）
MAX_INJECTION_CHARS = 600


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class ProfileStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    # ── 画像主行 ──

    def get(self, profile_id: str = "local") -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM user_profiles WHERE id = ?",
            (profile_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def create(self, profile_id: str = "local", **fields: Any) -> dict:
        """新建画像行（默认 off）；已存在则更新给定字段。"""
        now = _now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO user_profiles (id, updated_at) "
                "VALUES (?, ?)", (profile_id, now))
        # 先写入字段，再返回当前行（原表达式 `update() or get() or {}`
        # 在 update 成功时短路返回 True 而非 dict，mypy 捕获的潜在 bug）
        self.update(profile_id, **fields)
        return self.get(profile_id) or {}

    def update(self, profile_id: str, **fields: Any) -> bool:
        allowed = {"status", "summary", "pending_summary", "version",
                   "auto_enabled", "edited_by_user", "generated_at",
                   "confirmed_at", "stale_at", "disabled_at"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in ("auto_enabled", "edited_by_user"):
                v = int(bool(v))
            sets.append(f"{k} = ?")
            params.append(v)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.extend([_now(), profile_id])
        with self._db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE user_profiles SET {', '.join(sets)} WHERE id = ?",
                params)
            return cur.rowcount > 0

    def set_status(self, profile_id: str, status: str, **extra: Any) -> bool:
        if status not in PROFILE_STATUSES:
            return False
        return self.update(profile_id, status=status, **extra)

    # ── 分项 ──

    def list_items(self, profile_id: str = "local",
                   status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM profile_items WHERE profile_id = ?"
        params: list = [profile_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        else:
            sql += " AND status != 'rejected'"
        sql += " ORDER BY category, created_at"
        rows = self._conn.execute(sql, params).fetchall()
        return [self._item_to_dict(r) for r in rows]

    def insert_item(self, profile_id: str, category: str, text: str,
                    source_memory_ids: list[str] | None = None,
                    confidence: float = 0.5,
                    status: str = "candidate") -> dict | None:
        if category not in PROFILE_CATEGORIES:
            return None
        text = (text or "").strip()
        if not text or len(text) > MAX_ITEM_TEXT:
            return None
        iid = uuid.uuid4().hex[:16]
        now = _now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO profile_items (id, profile_id, category, text, "
                "source_memory_ids_json, confidence, status, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (iid, profile_id, category, text[:MAX_ITEM_TEXT],
                 json.dumps(source_memory_ids or [], ensure_ascii=False),
                 max(0.0, min(1.0, float(confidence))), status, now, now))
        return self.get_item(iid)

    def get_item(self, item_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM profile_items WHERE id = ?",
            (item_id,)).fetchone()
        return self._item_to_dict(row) if row else None

    def update_item(self, item_id: str, **fields: Any) -> bool:
        allowed = {"category", "text", "source_memory_ids", "confidence",
                   "status"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "source_memory_ids" and isinstance(v, list):
                v = json.dumps(v, ensure_ascii=False)
            if k == "text":
                v = (v or "").strip()[:MAX_ITEM_TEXT]
                if not v:
                    continue
            if k == "category" and v not in PROFILE_CATEGORIES:
                continue
            sets.append(f"{k} = ?")
            params.append(v)
        if not sets:
            return False
        sets.append("updated_at = ?")
        params.extend([_now(), item_id])
        with self._db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE profile_items SET {', '.join(sets)} WHERE id = ?",
                params)
            return cur.rowcount > 0

    def delete_item(self, item_id: str) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute("DELETE FROM profile_items WHERE id = ?",
                               (item_id,))
            return cur.rowcount > 0

    def set_items_status(self, profile_id: str, status: str,
                         only: str | None = None) -> int:
        """批量改分项状态（candidate → active 等；only 限定原状态）。"""
        sql = ("UPDATE profile_items SET status = ?, updated_at = ? "
               "WHERE profile_id = ?")
        params: list = [status, _now(), profile_id]
        if only:
            sql += " AND status = ?"
            params.append(only)
        else:
            sql += " AND status != 'rejected'"
        with self._db.transaction() as conn:
            cur = conn.execute(sql, params)
            return cur.rowcount

    def promote_candidates(self, profile_id: str) -> int:
        """候选 → 生效（用户确认画像时调用）。"""
        return self.set_items_status(profile_id, "active", only="candidate")

    def delete_by_status(self, profile_id: str, status: str) -> int:
        """删除指定状态的全部分项（旧候选清理 / 旧 active 归档后清除）。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM profile_items WHERE profile_id = ? AND status = ?",
                (profile_id, status))
            return cur.rowcount

    def clear_items(self, profile_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM profile_items WHERE profile_id = ?",
                         (profile_id,))

    # ── 版本归档（MVP：至少保留上一版）──

    def archive_version(self, profile_id: str, version: int, summary: str,
                        items: list[dict], operator: str = "user",
                        reason: str = "") -> str:
        vid = uuid.uuid4().hex[:16]
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO profile_versions (id, profile_id, version, "
                "summary, content_json, operator, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (vid, profile_id, version, summary,
                 json.dumps(items, ensure_ascii=False), operator, reason,
                 _now()))
        return vid

    def list_versions(self, profile_id: str = "local",
                      limit: int = 10) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM profile_versions WHERE profile_id = ? "
            "ORDER BY version DESC LIMIT ?", (profile_id, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["items"] = json.loads(d.pop("content_json") or "[]")
            except Exception:
                d["items"] = []
            out.append(d)
        return out

    # ── 导出 / 清空 ──

    def all_for_export(self, profile_id: str = "local") -> dict:
        """导出某人格的画像块：主行 + 分项 + 版本（明文，随整体导出声明）。

        v0.12.0：画像按人格隔离，导出/导入以 profile_id（= 人格 ID）
        为单位；无画像行返回空 dict。
        """
        profile = self.get(profile_id)
        if not profile:
            return {}
        return {
            "profile": profile,
            "items": self.list_items(profile_id),
            "versions": self.list_versions(profile_id, limit=50),
        }

    def wipe_profile(self, profile_id: str) -> None:
        """物理删除某人格的画像主行、分项与版本（v0.12.0 人格级联删除
        与画像删除共用；绝不影响其他人格的画像）。"""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM profile_items WHERE profile_id = ?",
                         (profile_id,))
            conn.execute("DELETE FROM profile_versions WHERE profile_id = ?",
                         (profile_id,))
            conn.execute("DELETE FROM user_profiles WHERE id = ?",
                         (profile_id,))

    def wipe_all(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM profile_items")
            conn.execute("DELETE FROM profile_versions")
            conn.execute("DELETE FROM user_profiles")

    def count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM user_profiles").fetchone()
        return int(row["c"]) if row else 0

    # ── 行转换 ──

    @staticmethod
    def _row_to_dict(row: Any) -> dict:
        d = dict(row)
        d["auto_enabled"] = bool(d.get("auto_enabled"))
        d["edited_by_user"] = bool(d.get("edited_by_user"))
        return d

    @staticmethod
    def _item_to_dict(row: Any) -> dict:
        d = dict(row)
        try:
            d["source_memory_ids"] = json.loads(
                d.pop("source_memory_ids_json") or "[]")
        except Exception:
            d["source_memory_ids"] = []
        d["confidence"] = float(d.get("confidence") or 0.0)
        return d
