"""陪伴月报验收（v0.16.0）：本地聚合口径、窗口过滤与 API。"""
from __future__ import annotations

import calendar as cal
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services import companion_service
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "monthly.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _bounds(month: str) -> tuple[str, str]:
    """YYYY-MM →（首日, 末日）ISO 字符串。"""
    y, m = (int(x) for x in month.split("-"))
    return f"{y:04d}-{m:02d}-01", \
        f"{y:04d}-{m:02d}-{cal.monthrange(y, m)[1]:02d}"


def _cur_month() -> str:
    return date.today().strftime("%Y-%m")


def _backfill(s, sql: str, params: tuple) -> None:
    with s.db.conn as conn:
        conn.execute(sql, params)


def _msg_at(s, session_id: str, when: str, role: str = "user",
            status: str = "normal") -> None:
    row = s.sessions.add_message(session_id, role, "测试消息",
                                 status=status)
    _backfill(s, "UPDATE messages SET created_at = ? WHERE message_id = ?",
              (when, row["message_id"]))


# ── 聚合口径 ──

def test_monthly_report_empty_month(svc):
    r = companion_service.monthly_report(svc, month="2020-01")
    assert r["month"] == "2020-01"
    assert r["chats"] == {"messages": 0, "late_night": 0,
                          "active_days": 0, "new_sessions": 0}
    assert r["mood"] == {"checked": 0, "distribution": {}}
    assert r["memories"] == {"total": 0, "confirmed": 0}
    assert r["intimacy"] == {"evaluations": 0, "first_score": None,
                             "last_score": None, "delta": None}
    assert r["important_days"] == []
    assert r["tokens"] == {"calls": 0, "total_tokens": 0}


def test_monthly_report_chats(svc):
    month = _cur_month()
    first, _ = _bounds(month)
    sid = svc.session_service.create("测试会话")["id"]
    # 显式构造月内日期（与运行时刻无关）：05 日两条用户（一条深夜）、
    # 06 日一条用户、05 日 assistant 与软删除各一条（均不计用户消息）
    _msg_at(svc, sid, f"{first[:8]}05T14:00:00")
    _msg_at(svc, sid, f"{first[:8]}05T02:30:00")   # 深夜
    _msg_at(svc, sid, f"{first[:8]}06T14:00:00")
    _msg_at(svc, sid, f"{first[:8]}05T14:05:00", role="assistant")
    _msg_at(svc, sid, f"{first[:8]}05T14:06:00", status="deleted")
    r = companion_service.monthly_report(svc, month=month)
    assert r["chats"]["messages"] == 3
    assert r["chats"]["late_night"] == 1
    assert r["chats"]["active_days"] == 2


def test_monthly_report_new_sessions(svc):
    month = _cur_month()
    first, _ = _bounds(month)
    # 本月新建的会话计入；回填到上月的不计
    svc.session_service.create("本月会话")
    sid_last = svc.session_service.create("上月会话")["id"]
    prev = (date.today().replace(day=1) - timedelta(days=1))
    _backfill(svc, "UPDATE sessions SET created_at = ? WHERE id = ?",
              (prev.isoformat() + "T10:00:00", sid_last))
    r = companion_service.monthly_report(svc, month=month)
    assert r["chats"]["new_sessions"] == 1
    # 两个会话都还在（上月那个只是归属上月，窗口过滤正确）
    assert len(svc.sessions.list_sessions(limit=100)) == 2
    assert svc.sessions.count_created_between(first, first[:8] + "31") >= 1


def test_monthly_report_mood_distribution(svc):
    month = _cur_month()
    first, _ = _bounds(month)
    svc.moods.set_entry(f"{first[:8]}01", "good")
    svc.moods.set_entry(f"{first[:8]}02", "low")
    svc.moods.set_entry(f"{first[:8]}02", "low")  # 同日覆盖不重复计
    r = companion_service.monthly_report(svc, month=month)
    assert r["mood"]["checked"] == 2
    assert r["mood"]["distribution"] == {"good": 1, "low": 1}


def test_monthly_report_memories(svc):
    month = _cur_month()
    for mid, status in (("m-1", "confirmed"), ("m-2", "candidate"),
                        ("m-3", "confirmed")):
        svc.memories.insert({"id": mid, "type": "preference",
                             "content": f"记忆{mid}", "status": status})
    # 回填到月内并软删除一条（不计入）
    _backfill(svc, "UPDATE memories SET created_at = ? WHERE id = ?",
              (f"{month}-05T10:00:00", "m-1"))
    _backfill(svc, "UPDATE memories SET created_at = ? WHERE id = ?",
              (f"{month}-06T10:00:00", "m-2"))
    svc.memories.update("m-3", status="deleted")
    r = companion_service.monthly_report(svc, month=month)
    assert r["memories"] == {"total": 2, "confirmed": 1}


def test_monthly_report_intimacy(svc):
    month = _cur_month()
    first, _ = _bounds(month)
    for score in (10, 20, 15):
        row = svc.intimacies.add(score, "亲近", "测试")
        _backfill(svc,
                  "UPDATE intimacy_evals SET created_at = ? WHERE id = ?",
                  (f"{month}-05T10:00:00", row["id"]))
    r = companion_service.monthly_report(svc, month=month)
    assert r["intimacy"] == {"evaluations": 3, "first_score": 10,
                             "last_score": 15, "delta": 5}
    # 窗口外（上月）→ 空
    r2 = companion_service.monthly_report(svc, month="2020-01")
    assert r2["intimacy"]["evaluations"] == 0
    assert r2["intimacy"]["first_score"] is None


def test_monthly_report_important_days_and_tokens(svc):
    month = _cur_month()
    first, _ = _bounds(month)
    svc.important_dates.add("纪念日", f"{month}-15", recurring=True)
    svc.tokens.record("chat", "test-model", 100, 50, 150)
    svc.tokens.record("memory", "test-model", 200, 100, 300)
    r = companion_service.monthly_report(svc, month=month)
    assert r["important_days"] == [
        {"day": f"{first[:8]}15", "labels": ["纪念日"]}]
    assert r["tokens"] == {"calls": 2, "total_tokens": 450}


def test_monthly_report_invalid_month(svc):
    with pytest.raises(ValueError):
        companion_service.monthly_report(svc, month="2026-99")


# ── API ──

def test_api_monthly(svc, client):
    r = client.get("/api/v1/companion/monthly")
    assert r.status_code == 200
    body = r.json()
    assert body["month"] == _cur_month()
    assert "chats" in body and "mood" in body
    r = client.get("/api/v1/companion/monthly",
                   params={"month": "not-a-month"})
    assert r.status_code == 400
