"""用户设置存储 — 隐私中心键值设置（设计书 §5.7）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .db import DEFAULT_SETTINGS

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SettingsStore:

    def __init__(self, db: Database) -> None:
        self._db = db
        self._seed_defaults()

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def _seed_defaults(self) -> None:
        with self._db.transaction() as conn:
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value_json, updated_at) "
                    "VALUES (?, ?, ?)",
                    (key, json.dumps(value), _now()))

    def get(self, key: str, default: Any = None) -> Any:
        row = self._conn.execute(
            "SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return DEFAULT_SETTINGS.get(key, default)
        try:
            return json.loads(row["value_json"])
        except Exception:
            # v0.17.6（B-L11）：行存在但 JSON 损坏时与 get_all 回落口径
            # 一致——优先系统默认值（DEFAULT_SETTINGS），而非调用方传入
            # 的 default（否则同一损坏键经不同读取路径得到两种结果）。
            return DEFAULT_SETTINGS.get(key, default)

    def set(self, key: str, value: Any) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
                "updated_at = excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), _now()))

    def get_all(self) -> dict:
        rows = self._conn.execute("SELECT * FROM settings").fetchall()
        out = dict(DEFAULT_SETTINGS)
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value_json"])
            except Exception:
                continue
        return out
