"""心情打卡存储 — 用户每日心情记录（v0.16.0）。

用户本人记录每天的心情（一天一条），供「陪伴」页心情日历展示。
设计原则：

- 心情永远由用户本人记录：AI 不推断、不评判、不代记；
- day 为 YYYY-MM-DD 本地日期（主键，一天一条，重复提交覆盖更新）；
- mood 为五档白名单键（MOOD_LEVELS），非法键拒绝；
- note 备注与消息内容同级 AES-256-GCM 字段级加密（note_enc），
  crypto.decrypt 兼容明文直通；导出时随明文导出文件携带，导入时用
  本机密钥重新加密；
- 纯本机数据，不含聊天内容；随隐私中心「删除全部数据」一并清空。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..core import crypto
from .important_date_store import parse_date

if TYPE_CHECKING:
    from .db import Database

# 五档心情（键 → 前端展示 emoji/文案；顺序即情绪由好到差）
MOOD_LEVELS = ("great", "good", "ok", "low", "hard")

# 备注长度上限（与记忆 detail 一致的量级；打卡备注是短记）
_NOTE_MAX = 500


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class MoodStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    @staticmethod
    def _row_to_dict(row: Any) -> dict:
        d = dict(row)
        d["note"] = crypto.decrypt(d.pop("note_enc", "") or "")
        return d

    def get(self, day: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM mood_entries WHERE day = ?", (day,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_between(self, start: str, end: str) -> list[dict]:
        """[start, end]（YYYY-MM-DD，含两端）内的打卡，按日期升序。"""
        rows = self._conn.execute(
            "SELECT * FROM mood_entries WHERE day BETWEEN ? AND ? "
            "ORDER BY day", (start, end)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def set_entry(self, day: str, mood: str, note: str = "") -> dict:
        """写入/更新某天的打卡（同日重复提交覆盖）；返回解密后的条目。

        日期格式非法或 mood 不在五档白名单抛 ValueError。
        """
        d = parse_date(day)
        if d is None:
            raise ValueError(f"日期格式不正确（应为 YYYY-MM-DD）：{day}")
        m = str(mood or "").strip()
        if m not in MOOD_LEVELS:
            raise ValueError(f"心情级别无效：{mood}")
        day_iso = d.isoformat()
        now = _now()
        note_enc = crypto.encrypt(str(note or "").strip()[:_NOTE_MAX])
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO mood_entries (day, mood, note_enc, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(day) DO UPDATE SET mood = excluded.mood,"
                " note_enc = excluded.note_enc,"
                " updated_at = excluded.updated_at",
                (day_iso, m, note_enc, now, now))
        return self.get(day_iso) or {}

    def delete(self, day: str) -> bool:
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM mood_entries WHERE day = ?", (day,))
        return cur.rowcount > 0

    def count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM mood_entries").fetchone()
        return int(row["n"]) if row else 0

    def wipe_all(self) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM mood_entries")

    # ── 备份导出/导入（与消息同级的加密语义）──

    def all_for_export(self) -> list[dict]:
        """全量导出（备注解密为明文——导出文件本身即明文，随文件携带提醒）。"""
        rows = self._conn.execute(
            "SELECT * FROM mood_entries ORDER BY day").fetchall()
        return [self._row_to_dict(r) for r in rows]

    def bulk_import(self, rows: list[Any]) -> int:
        """导入打卡：按 day 合并，本地已存在的跳过（本地优先，不覆盖）。

        备注用本机密钥重新加密（导出文件为明文，密钥不随文件迁移）；
        非法行（缺 day/mood 或 mood 不在白名单）静默跳过。返回导入条数。
        rows 来自备份文件（不可信输入），逐项校验。
        """
        n = 0
        for r in rows:
            if not isinstance(r, dict):
                continue
            d = parse_date(str(r.get("day") or ""))
            mood = str(r.get("mood") or "").strip()
            if d is None or mood not in MOOD_LEVELS:
                continue
            day_iso = d.isoformat()
            with self._db.transaction() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM mood_entries WHERE day = ?",
                    (day_iso,)).fetchone()
                if exists:
                    continue
                created = str(r.get("created_at") or _now())
                conn.execute(
                    "INSERT INTO mood_entries (day, mood, note_enc,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (day_iso, mood,
                     # v0.17.6（B-L10）：导入侧与写入路径（set_entry）同口径
                     # 截断——rows 来自备份文件（不可信输入），超长备注不得
                     # 注入落库。
                     crypto.encrypt(str(r.get("note") or "")[:_NOTE_MAX]),
                     created, str(r.get("updated_at") or created)))
            n += 1
        return n
