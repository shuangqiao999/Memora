"""人格文件存储 — persona_profiles / persona_versions（设计书 §7）。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database

PERSONA_SECTIONS = (
    "stable_traits", "user_preferences",
    "memory_summary", "boundaries", "safety", "style_rules",
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class PersonaStore:

    def __init__(self, db: Database) -> None:
        self._db = db
        # v0.17.5：目录无激活行时的自愈移到启动期执行一次——此前该写入
        # 藏在 get_active_id 读路径里（读操作可能意外触发写事务）。
        self._ensure_active_row()

    def _ensure_active_row(self) -> None:
        """启动自愈：目录无激活行时把最早的人格设为激活（失败不阻断启动）。"""
        try:
            row = self._conn.execute(
                "SELECT 1 FROM persona_catalog WHERE is_active = 1 "
                "LIMIT 1").fetchone()
            if row:
                return
            first = self._conn.execute(
                "SELECT persona_id FROM persona_catalog ORDER BY created_at "
                "LIMIT 1").fetchone()
            if first:
                self.set_active(str(first["persona_id"]))
        except Exception:
            pass  # 自愈失败不阻断启动：get_active_id 仍有只读兜底

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def get_profile(self, user_id: str = "local") -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM persona_profiles WHERE user_id = ?", (user_id,)).fetchone()
        if not row:
            return None
        return self._row_to_dict(row)

    def save_profile(
        self,
        persona: dict,
        user_id: str = "local",
        locked_fields: list[str] | None = None,
        pending: list[dict] | None = None,
    ) -> None:
        now = _now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO persona_profiles (user_id, persona_json, version, "
                "locked_fields, pending_json, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET persona_json = excluded.persona_json, "
                "version = excluded.version, locked_fields = excluded.locked_fields, "
                "pending_json = excluded.pending_json, updated_at = excluded.updated_at",
                (user_id, json.dumps(persona, ensure_ascii=False),
                 int(persona.get("version", 1)),
                 json.dumps(locked_fields or [], ensure_ascii=False),
                 json.dumps(pending or [], ensure_ascii=False), now))

    def add_version(
        self,
        persona: dict,
        diff: list[dict],
        reason: str,
        source_refs: list[str] | None = None,
        operator: str = "user",
        user_id: str = "local",
    ) -> dict:
        vid = uuid.uuid4().hex[:16]
        now = _now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO persona_versions (id, user_id, version, persona_json, "
                "diff_json, reason, source_refs, operator, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (vid, user_id, int(persona.get("version", 1)),
                 json.dumps(persona, ensure_ascii=False),
                 json.dumps(diff, ensure_ascii=False), reason,
                 json.dumps(source_refs or [], ensure_ascii=False), operator, now))
        return {"id": vid, "version": persona.get("version"), "reason": reason,
                "operator": operator, "created_at": now, "diff": diff}

    def list_versions(self, user_id: str = "local", limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM persona_versions WHERE user_id = ? "
            "ORDER BY version DESC LIMIT ?", (user_id, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for src, dst in (("diff_json", "diff"), ("source_refs", "source_refs")):
                try:
                    d[dst] = json.loads(d.pop(src) or "[]")
                except Exception:
                    d[dst] = []
            d.pop("persona_json", None)
            out.append(d)
        return out

    def get_version(self, version_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM persona_versions WHERE id = ?", (version_id,)).fetchone()
        return dict(row) if row else None

    def wipe_all(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM persona_profiles")
            conn.execute("DELETE FROM persona_versions")
            conn.execute("DELETE FROM persona_catalog")

    # ── 多人格目录（v0.9.0）：persona_profiles.user_id 即 persona_id ──

    def count_catalog(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM persona_catalog").fetchone()
        return int(row["c"])

    def list_catalog(self) -> list[dict]:
        """全部人格（激活在前，其余按更新时间倒序），附待确认提议数。"""
        rows = self._conn.execute(
            "SELECT * FROM persona_catalog ORDER BY is_active DESC, "
            "updated_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_active"] = bool(d["is_active"])
            prof = self.get_profile(d["persona_id"])
            d["pending_count"] = len((prof or {}).get("pending") or [])
            d.pop("updated_at", None)
            out.append(d)
        return out

    def get_active_id(self) -> str:
        """当前激活人格 ID；目录异常时兜底最早人格或 "local"。

        纯读、无写副作用（v0.17.5）：无激活行的自愈已移至启动期
        _ensure_active_row——读路径不再可能意外触发写事务。
        """
        row = self._conn.execute(
            "SELECT persona_id FROM persona_catalog WHERE is_active = 1 "
            "LIMIT 1").fetchone()
        if row:
            return str(row["persona_id"])
        # 无激活行（启动自愈后理论不发生）：只读兜底，不落盘
        first = self._conn.execute(
            "SELECT persona_id FROM persona_catalog ORDER BY created_at "
            "LIMIT 1").fetchone()
        return str(first["persona_id"]) if first else "local"

    def set_active(self, persona_id: str) -> bool:
        """切换激活人格（事务内先清后设；目标不存在返回 False）。"""
        now = _now()
        with self._db.transaction() as conn:
            hit = conn.execute(
                "SELECT 1 FROM persona_catalog WHERE persona_id = ?",
                (persona_id,)).fetchone()
            if not hit:
                return False
            conn.execute("UPDATE persona_catalog SET is_active = 0")
            conn.execute(
                "UPDATE persona_catalog SET is_active = 1, updated_at = ? "
                "WHERE persona_id = ?", (now, persona_id))
        return True

    def add_catalog_entry(self, persona_id: str, name: str) -> None:
        now = _now()
        with self._db.transaction() as conn:
            # v0.17.6（B-L14）：INSERT OR REPLACE 对已存在 persona_id 重入
            # 会「删旧行插新行」——is_active 被清 0（激活人格被重入调用
            # 直接 deactivate）、created_at 重置。改 ON CONFLICT 只更新
            # name/updated_at，保留 is_active/created_at。
            conn.execute(
                "INSERT INTO persona_catalog "
                "(persona_id, name, is_active, created_at, updated_at) "
                "VALUES (?, ?, 0, ?, ?) "
                "ON CONFLICT(persona_id) DO UPDATE SET "
                "name = excluded.name, updated_at = excluded.updated_at",
                (persona_id, name, now, now))

    def rename_catalog_entry(self, persona_id: str, name: str) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE persona_catalog SET name = ?, updated_at = ? "
                "WHERE persona_id = ?", (name, _now(), persona_id))
            return cur.rowcount > 0

    def remove_catalog_entry(self, persona_id: str) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM persona_catalog WHERE persona_id = ?",
                (persona_id,))
            return cur.rowcount > 0

    def delete_persona_data(self, persona_id: str) -> None:
        """物理删除一个人格的文件与全部版本历史。"""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM persona_profiles WHERE user_id = ?",
                         (persona_id,))
            conn.execute("DELETE FROM persona_versions WHERE user_id = ?",
                         (persona_id,))

    @staticmethod
    def _row_to_dict(row: Any) -> dict:
        d = dict(row)
        try:
            d["persona"] = json.loads(d.pop("persona_json"))
        except Exception:
            d["persona"] = {}
        try:
            d["locked_fields"] = json.loads(d.get("locked_fields") or "[]")
        except Exception:
            d["locked_fields"] = []
        try:
            d["pending"] = json.loads(d.get("pending_json") or "[]")
        except Exception:
            d["pending"] = []
        return d


def compute_diff(old: dict, new: dict, path: str = "") -> list[dict]:
    """递归比较两份人格文件，输出扁平 diff 列表 [{path, old, new}]。"""
    diffs: list[dict] = []

    def _walk(a: Any, b: Any, p: str) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(set(a) | set(b)):
                _walk(a.get(k), b.get(k), f"{p}.{k}" if p else k)
        elif isinstance(a, list) and isinstance(b, list):
            if a != b:
                diffs.append({"path": p, "old": a, "new": b})
        elif a != b:
            diffs.append({"path": p, "old": a, "new": b})

    _walk(old, new, path)
    return diffs


def apply_patch(persona: dict, patch: dict) -> dict:
    """把用户编辑的补丁合并进人格文件（点号路径或顶层节覆盖）。"""
    import copy
    result = copy.deepcopy(persona)

    def _set_by_path(obj: dict, path: str, value: Any) -> None:
        parts = path.split(".")
        cur = obj
        for part in parts[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value

    for key, value in patch.items():
        if key in ("version", "persona_id", "user_id", "updated_at"):
            continue
        if "." in key:
            _set_by_path(result, key, value)
        elif key in result and isinstance(result[key], dict) \
                and isinstance(value, dict):
            result[key] = {**result[key], **value}
        else:
            result[key] = value
    return result


def get_by_path(obj: dict, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_by_path(obj: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    cur = obj
    for part in parts[:-1]:
        if not isinstance(cur.get(part), dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value
