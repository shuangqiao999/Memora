"""依赖平衡提醒验收（v0.15.0）：统计口径、阈值规则、开关与 API。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services import companion_service
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "balance.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _session(s) -> str:
    return s.session_service.create("测试会话")["id"]


def _at(days_ago: int, hour: int) -> datetime:
    """N 天前 H 点整的确定时刻（days_ago ≥ 1 必在过去；避免测试结果
    受运行时刻影响——深夜/白天语义必须显式构造）。"""
    return (datetime.now() - timedelta(days=days_ago)).replace(
        hour=hour, minute=0, second=0, microsecond=0)


def _msg(s, session_id: str, role: str = "user",
         when: datetime | None = None, status: str = "normal") -> None:
    """写一条消息并可回填 created_at（统计窗口测试用）。"""
    row = s.sessions.add_message(session_id, role, "测试消息",
                                 status=status)
    if when is not None:
        with s.db.conn as conn:
            conn.execute(
                "UPDATE messages SET created_at = ? WHERE message_id = ?",
                (when.isoformat(timespec="seconds"), row["message_id"]))


def _late_nights(n: int, s, session_id: str) -> None:
    """造 n 条深夜（凌晨 2 点）用户消息，分布在最近 1–5 天。"""
    for i in range(n):
        _msg(s, session_id, "user", when=_at(1 + i % 5, 2))


# ── 统计口径 ──

def test_stats_window_and_counts(svc):
    sid = _session(svc)
    _msg(svc, sid, "user", when=_at(1, 2))       # 深夜
    _msg(svc, sid, "user", when=_at(2, 14))      # 白天
    _msg(svc, sid, "assistant", when=_at(2, 14))  # 不计用户
    _msg(svc, sid, "user", when=_at(10, 12))     # 窗口外
    stats = companion_service.weekly_report(svc)["stats"]
    assert stats["user_messages"] == 2
    assert stats["late_night_messages"] == 1
    assert stats["days_with_messages"] == 2
    assert stats["window_days"] == companion_service.WINDOW_DAYS


def test_deleted_messages_not_counted(svc):
    sid = _session(svc)
    _msg(svc, sid, "user")
    _msg(svc, sid, "user", status="deleted")  # 软删除不计入
    stats = companion_service.weekly_report(svc)["stats"]
    assert stats["user_messages"] == 1


def test_audit_count_since_filters_type_and_window(svc):
    svc.audit.add("safety.dependency_flagged", actor="system")
    svc.audit.add("safety.triggered", actor="system")  # 其他类型不计
    cutoff = (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds")
    assert svc.audit.count_since("safety.dependency_flagged", cutoff) == 1
    # 明显未来的截止时刻 → 0（不用 now：秒级精度下与刚写入的事件同秒）
    future = (datetime.now() + timedelta(days=1)).isoformat(
        timespec="seconds")
    assert svc.audit.count_since("safety.dependency_flagged", future) == 0


# ── 阈值规则 ──

def test_no_reminders_below_thresholds(svc):
    sid = _session(svc)
    _late_nights(companion_service.LATE_NIGHT_MIN - 1, svc, sid)  # 差一条
    report = companion_service.weekly_report(svc)
    assert report["enabled"] is True
    assert report["reminders"] == []


def test_late_night_reminder_fires(svc):
    sid = _session(svc)
    _late_nights(companion_service.LATE_NIGHT_MIN, svc, sid)
    reminders = companion_service.weekly_report(svc)["reminders"]
    assert [r["key"] for r in reminders] == ["late_night"]
    assert str(companion_service.LATE_NIGHT_MIN) in reminders[0]["text"]


def test_dependency_reminder_fires(svc):
    for _ in range(companion_service.DEPENDENCY_MIN):
        svc.audit.add("safety.dependency_flagged", actor="system")
    reminders = companion_service.weekly_report(svc)["reminders"]
    assert [r["key"] for r in reminders] == ["dependency"]
    assert "我随时都在" in reminders[0]["text"]


def test_both_reminders_in_order(svc):
    sid = _session(svc)
    _late_nights(companion_service.LATE_NIGHT_MIN, svc, sid)
    svc.audit.add("safety.dependency_flagged", actor="system")
    svc.audit.add("safety.dependency_flagged", actor="system")
    reminders = companion_service.weekly_report(svc)["reminders"]
    assert [r["key"] for r in reminders] == ["late_night", "dependency"]


def test_disabled_setting_returns_empty_reminders(svc):
    sid = _session(svc)
    _late_nights(companion_service.LATE_NIGHT_MIN + 5, svc, sid)
    svc.audit.add("safety.dependency_flagged", actor="system")
    svc.audit.add("safety.dependency_flagged", actor="system")
    svc.settings.set("balance_reminder_enabled", False)
    report = companion_service.weekly_report(svc)
    assert report["enabled"] is False
    assert report["reminders"] == []
    assert report["stats"]["late_night_messages"] > 0  # 统计照常，仅不提醒


# ── API ──

def test_api_balance_endpoint(svc, client):
    r = client.get("/api/v1/companion/balance")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["reminders"] == []
    assert set(body["stats"]) >= {
        "user_messages", "late_night_messages", "days_with_messages",
        "dependency_flags", "window_days"}


def test_api_settings_toggle_balance(svc, client):
    r = client.patch("/api/v1/settings",
                     json={"settings": {"balance_reminder_enabled": False}})
    assert r.status_code == 200
    assert client.get("/api/v1/companion/balance").json()["enabled"] is False
    # 白名单内键可改；默认开启（新装/升级播种后为 True）
    r = client.patch("/api/v1/settings",
                     json={"settings": {"balance_reminder_enabled": True}})
    assert r.status_code == 200
    assert svc.settings.get("balance_reminder_enabled") is True
