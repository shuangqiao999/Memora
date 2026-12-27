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
        with self._conn as conn:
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
        with self._conn as conn:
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
        with self._conn as conn:
            conn.execute("DELETE FROM persona_profiles")
            conn.execute("DELETE FROM persona_versions")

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
