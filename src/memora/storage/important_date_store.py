"""重要日子存储 — 生日/纪念日/一次性日子（v0.15.0）。

用户手动登记的重要日子，供主动关心「重要日子感知」：日子临近时
关怀消息会自然带上祝贺或加油。

- recurring=1：每年按月日提醒（生日/纪念日）；2 月 29 日在平年
  自动落到 2 月 28 日；
- recurring=0：一次性日子（考试/约定），过期不再提醒。

纯本机数据，不含聊天内容；随隐私中心「删除全部数据」一并清空。
"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_date(value: str) -> date | None:
    """解析 YYYY-MM-DD；非法返回 None。"""
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def next_occurrence(d: date, recurring: bool,
                    today: date | None = None) -> date | None:
    """计算重要日子的下一次发生日；一次性且已过期返回 None。

    - 每年重复：取今年月日；已过则取明年（2 月 29 日在平年落到 2 月 28 日）；
    - 一次性：即原日期，早于今天不再提醒。
    """
    today = today or date.today()
    if not recurring:
        return d if d >= today else None
    try:
        candidate = d.replace(year=today.year)
    except ValueError:
        candidate = date(today.year, 2, 28)  # 2 月 29 日：平年回退
    if candidate < today:
        try:
            candidate = d.replace(year=today.year + 1)
        except ValueError:
            candidate = date(today.year + 1, 2, 28)
    return candidate


class ImportantDateStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def list_all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM important_dates ORDER BY date, rowid").fetchall()
        return [dict(r) for r in rows]

    def get(self, date_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM important_dates WHERE id = ?",
            (date_id,)).fetchone()
        return dict(row) if row else None

    def add(self, label: str, date_str: str, recurring: bool = True,
            note: str = "") -> dict:
        """登记一个重要日子；日期格式非法抛 ValueError。"""
        d = parse_date(date_str)
        if d is None:
            raise ValueError(f"日期格式不正确（应为 YYYY-MM-DD）：{date_str}")
        date_id = uuid.uuid4().hex[:12]
        now = _now()
        with self._conn as conn:
            conn.execute(
                "INSERT INTO important_dates (id, label, date, recurring,"
                " note, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (date_id, str(label or "").strip()[:40], d.isoformat(),
                 1 if recurring else 0, str(note or "").strip()[:200],
                 now, now))
        return self.get(date_id) or {}

    def update(self, date_id: str, *, label: str | None = None,
               date_str: str | None = None, recurring: bool | None = None,
               note: str | None = None) -> dict | None:
        """部分更新；不存在返回 None，日期非法抛 ValueError。"""
        cur = self.get(date_id)
        if cur is None:
            return None
        new_label = cur["label"] if label is None else str(label).strip()[:40]
        if date_str is None:
            new_date = str(cur["date"])
        else:
            d = parse_date(date_str)
            if d is None:
                raise ValueError(f"日期格式不正确（应为 YYYY-MM-DD）：{date_str}")
            new_date = d.isoformat()
        new_rec = (cur["recurring"] if recurring is None
                   else (1 if recurring else 0))
        new_note = cur["note"] if note is None else str(note).strip()[:200]
        with self._conn as conn:
            conn.execute(
                "UPDATE important_dates SET label = ?, date = ?,"
                " recurring = ?, note = ?, updated_at = ? WHERE id = ?",
                (new_label, new_date, new_rec, new_note, _now(), date_id))
        return self.get(date_id)

    def delete(self, date_id: str) -> bool:
        with self._conn as conn:
            cur = conn.execute(
                "DELETE FROM important_dates WHERE id = ?", (date_id,))
        return cur.rowcount > 0

    def upcoming(self, days: int = 7,
                 today: date | None = None) -> list[dict[str, Any]]:
        """未来 days 天内（含今天）将发生的重要日子，按临近程度升序。

        每条附计算字段：next_date（下次发生 YYYY-MM-DD）与
        days_until（距今天数，0 = 今天）。一次性且已过期的不出现。
        """
        today = today or date.today()
        out: list[dict[str, Any]] = []
        for row in self.list_all():
            d = parse_date(str(row.get("date", "")))
            if d is None:
                continue
            nxt = next_occurrence(d, bool(row.get("recurring")), today)
            if nxt is None:
                continue
            delta = (nxt - today).days
            if 0 <= delta <= max(0, days):
                item = dict(row)
                item["next_date"] = nxt.isoformat()
                item["days_until"] = delta
                out.append(item)
        out.sort(key=lambda x: (str(x.get("next_date", "")),
                                str(x.get("label", ""))))
        return out
