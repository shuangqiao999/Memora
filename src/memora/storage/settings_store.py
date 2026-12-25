"""用户设置存储 — 隐私中心键值设置（设计书 §5.7）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from .db import DEFAULT_SETTINGS


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SettingsStore:

    def __init__(self, db) -> None:
        self._db = db
        self._seed_defaults()

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def _seed_defaults(self) -> None:
        with self._conn as conn:
            for key, value in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value_json, updated_at) "
                    "VALUES (?, ?, ?)",
                    (key, json.dumps(value), _now()))

    def get(self, key: str, default=None):
        row = self._conn.execute(
            "SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return DEFAULT_SETTINGS.get(key, default)
        try:
            return json.loads(row["value_json"])
        except Exception:
            return default

    def set(self, key: str, value) -> None:
        with self._conn as conn:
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
