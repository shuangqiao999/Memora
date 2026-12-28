"""心情日历验收（v0.16.0）：打卡存储/加密、活动统计、重要日子标注、
日历聚合与 API、备份导出导入与「删除全部数据」接线。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core import crypto
from memora.services import companion_service
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "mood.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _today() -> str:
    return date.today().isoformat()


def _msg(s, session_id: str, role: str = "user",
         when: datetime | None = None, status: str = "normal") -> None:
    """写一条消息并可回填 created_at（活动统计测试用，同 test_balance）。"""
    row = s.sessions.add_message(session_id, role, "测试消息",
                                 status=status)
    if when is not None:
        with s.db.conn as conn:
            conn.execute(
                "UPDATE messages SET created_at = ? WHERE message_id = ?",
                (when.isoformat(timespec="seconds"), row["message_id"]))


def _at(days_ago: int, hour: int, minute: int = 0) -> datetime:
    return (datetime.now() - timedelta(days=days_ago)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


# ── 打卡存储 ──

def test_set_get_roundtrip(svc):
    entry = svc.moods.set_entry(_today(), "good", "今天心情不错")
    assert entry["day"] == _today()
    assert entry["mood"] == "good"
    assert entry["note"] == "今天心情不错"
    got = svc.moods.get(_today())
    assert got and got["note"] == "今天心情不错"


def test_note_encrypted_at_rest(svc):
    svc.moods.set_entry(_today(), "ok", "不想让别人看到的备注")
    row = svc.db.conn.execute(
        "SELECT note_enc FROM mood_entries WHERE day = ?",
        (_today(),)).fetchone()
    assert row is not None
    assert "不想让别人看到的备注" not in (row["note_enc"] or "")
    assert crypto.is_encrypted(row["note_enc"])


def test_upsert_same_day_overwrites(svc):
    svc.moods.set_entry(_today(), "low", "第一次")
    svc.moods.set_entry(_today(), "great", "第二次")
    assert svc.moods.count() == 1
    got = svc.moods.get(_today())
    assert got and got["mood"] == "great" and got["note"] == "第二次"


def test_invalid_inputs_rejected(svc):
    with pytest.raises(ValueError):
        svc.moods.set_entry(_today(), "angry")       # 心情不在五档白名单
    with pytest.raises(ValueError):
        svc.moods.set_entry("2026-13-45", "good")    # 非法日期
    with pytest.raises(ValueError):
        svc.moods.set_entry("abc", "good")


def test_list_between_window(svc):
    svc.moods.set_entry("2026-03-01", "good")
    svc.moods.set_entry("2026-03-15", "low")
    svc.moods.set_entry("2026-04-01", "ok")
    days = [e["day"] for e in svc.moods.list_between("2026-03-01",
                                                     "2026-03-31")]
    assert days == ["2026-03-01", "2026-03-15"]  # 窗口外不出现，按日期升序


def test_delete_and_wipe(svc):
    svc.moods.set_entry(_today(), "good")
    svc.moods.set_entry("2026-01-01", "ok")
    assert svc.moods.delete(_today()) is True
    assert svc.moods.delete(_today()) is False   # 再删返回 False
    assert svc.moods.count() == 1
    svc.moods.wipe_all()
    assert svc.moods.count() == 0


# ── 备份导出/导入 ──

def test_bulk_import_skips_existing_and_invalid(svc):
    svc.moods.set_entry("2026-03-01", "good", "本地已有")
    n = svc.moods.bulk_import([
        {"day": "2026-03-01", "mood": "great", "note": "不覆盖本地"},
        {"day": "2026-03-02", "mood": "low", "note": "新的一天"},
        {"day": "2026-03-03", "mood": "angry"},        # 非法心情跳过
        {"day": "bad-day", "mood": "good"},            # 非法日期跳过
        "not-a-dict",                                   # 非字典跳过
    ])
    assert n == 1
    assert svc.moods.get("2026-03-01")["note"] == "本地已有"
    assert svc.moods.get("2026-03-02")["note"] == "新的一天"


def test_export_contains_plaintext_note(svc):
    svc.moods.set_entry("2026-03-01", "good", "明文导出")
    data = svc.export_all()
    rows = data["mood_entries"]
    assert any(r["day"] == "2026-03-01" and r["note"] == "明文导出"
               for r in rows)


# ── 逐日活动统计 ──

def test_daily_activity_counts_and_late_night(svc):
    sid = svc.session_service.create("测试会话")["id"]
    _msg(svc, sid, "user", when=_at(1, 14))            # 白天
    _msg(svc, sid, "user", when=_at(1, 2))             # 深夜
    _msg(svc, sid, "user", when=_at(1, 5, 59))         # 深夜边界内
    _msg(svc, sid, "user", when=_at(1, 6))             # 6 点起不算深夜
    _msg(svc, sid, "assistant", when=_at(1, 14))       # 不计
    _msg(svc, sid, "user", when=_at(1, 14), status="deleted")  # 不计
    day1 = (datetime.now() - timedelta(days=1)).date().isoformat()
    act = svc.sessions.daily_activity(day1, day1)
    assert act[day1] == {"messages": 4, "late_night": 2}


def test_daily_activity_window_excludes_outside(svc):
    sid = svc.session_service.create("测试会话")["id"]
    _msg(svc, sid, "user", when=_at(10, 12))
    act = svc.sessions.daily_activity("2020-01-01", "2020-01-31")
    assert act == {}


# ── 重要日子窗口标注 ──

def test_occurring_between_recurring_and_once(svc):
    svc.important_dates.add("小忆的生日", "2000-03-15", recurring=True)
    svc.important_dates.add("演唱会", "2026-03-20", recurring=False)
    out = svc.important_dates.occurring_between("2026-03-01",
                                                "2026-03-31")
    assert out.get("2026-03-15") == ["小忆的生日"]   # 每年重复
    assert out.get("2026-03-20") == ["演唱会"]       # 一次性当年命中
    out2 = svc.important_dates.occurring_between("2027-03-01",
                                                 "2027-03-31")
    assert out2.get("2027-03-15") == ["小忆的生日"]  # 重复次年仍在
    assert "2027-03-20" not in out2                  # 一次性过期不再现


def test_occurring_between_leap_fallback(svc):
    svc.important_dates.add("闰日朋友", "2024-02-29", recurring=True)
    out = svc.important_dates.occurring_between("2026-02-01",
                                                "2026-02-28")
    assert out.get("2026-02-28") == ["闰日朋友"]     # 平年回退 2/28
    out_leap = svc.important_dates.occurring_between("2028-02-01",
                                                      "2028-02-29")
    assert out_leap.get("2028-02-29") == ["闰日朋友"]  # 闰年正日


def test_occurring_between_invalid_window(svc):
    assert svc.important_dates.occurring_between("bad", "2026-03-31") == {}
    assert svc.important_dates.occurring_between("2026-04-01",
                                                 "2026-03-01") == {}


# ── 日历聚合 ──

def test_mood_calendar_shape_and_summary(svc):
    import calendar as cal
    today = date.today()
    svc.moods.set_entry(today.isoformat(), "good", "今天")
    if today.day > 1:  # 昨天也属本月时才写入，避免跨月干扰断言
        svc.moods.set_entry((today - timedelta(days=1)).isoformat(), "low")
    sid = svc.session_service.create("测试会话")["id"]
    _msg(svc, sid, "user")  # 今天一条用户消息
    r = companion_service.mood_calendar(svc)
    assert r["month"] == today.strftime("%Y-%m")
    assert r["today"] == today.isoformat()
    assert len(r["days"]) == cal.monthrange(today.year, today.month)[1]
    by_day = {d["day"]: d for d in r["days"]}
    assert by_day[today.isoformat()]["mood"] == "good"
    assert by_day[today.isoformat()]["future"] is False
    assert r["summary"]["checked"] >= 1
    assert r["summary"]["top_mood"] in ("good", "low")
    assert r["summary"]["messages"] >= 1


def test_mood_calendar_future_days_flagged(svc):
    r = companion_service.mood_calendar(svc, month="2099-01")
    assert all(d["future"] for d in r["days"])
    assert r["summary"]["checked"] == 0
    assert r["summary"]["top_mood"] == ""


def test_mood_calendar_invalid_month(svc):
    with pytest.raises(ValueError):
        companion_service.mood_calendar(svc, month="2026-13")
    with pytest.raises(ValueError):
        companion_service.mood_calendar(svc, month="not-a-month")


def test_mood_calendar_includes_important_days(svc):
    today = date.today()
    # 登记一个「今天」发生的重要日子（每年重复 → 命中今天月日）
    svc.important_dates.add("纪念日", today.strftime("%Y-%m-%d"),
                            recurring=True)
    r = companion_service.mood_calendar(svc)
    by_day = {d["day"]: d for d in r["days"]}
    assert by_day[today.isoformat()]["important_days"] == ["纪念日"]


# ── API ──

def test_api_calendar_get(svc, client):
    r = client.get("/api/v1/mood/calendar")
    assert r.status_code == 200
    body = r.json()
    assert body["today"] == _today()
    assert body["days"]
    r = client.get("/api/v1/mood/calendar", params={"month": "2026-99"})
    assert r.status_code == 400


def test_api_set_and_delete_mood(svc, client):
    r = client.put(f"/api/v1/mood/{_today()}",
                   json={"mood": "good", "note": "打卡"})
    assert r.status_code == 200
    assert r.json()["entry"]["mood"] == "good"
    # 审计记录动作但不带内容
    assert svc.audit.count_since("mood.recorded", "0") == 1

    r = client.delete(f"/api/v1/mood/{_today()}")
    assert r.status_code == 200
    assert svc.audit.count_since("mood.deleted", "0") == 1
    r = client.delete(f"/api/v1/mood/{_today()}")
    assert r.status_code == 404  # 再删 404


def test_api_set_mood_validation(svc, client):
    future = (date.today() + timedelta(days=1)).isoformat()
    r = client.put(f"/api/v1/mood/{future}", json={"mood": "good"})
    assert r.status_code == 400  # 未来日期拒绝
    r = client.put(f"/api/v1/mood/{_today()}", json={"mood": "angry"})
    assert r.status_code == 400  # 非法心情
    r = client.put("/api/v1/mood/bad-day", json={"mood": "good"})
    assert r.status_code == 400  # 非法日期格式


# ── 隐私接线：删除全部数据 / 备份 ──

def test_wipe_includes_mood_and_dates(svc):
    svc.moods.set_entry(_today(), "good")
    svc.important_dates.add("生日", "2000-01-01")
    counts = svc.wipe_user_data()
    assert counts["mood_entries"] == 1
    assert counts["important_dates"] == 1
    assert svc.moods.count() == 0
    assert svc.important_dates.list_all() == []


def test_export_import_roundtrip_dates_and_mood(svc):
    svc.important_dates.add("生日", "2000-01-01", recurring=True,
                            note="每年")
    svc.moods.set_entry("2026-03-01", "good", "换机带走")
    data = svc.export_all()
    # 清空后从备份恢复（同一库模拟换机：导出文件 →  wiping → 导入）
    svc.wipe_user_data()
    report = svc.import_all(data)
    assert report["important_dates"] == 1
    assert report["mood_entries"] == 1
    assert svc.moods.get("2026-03-01")["note"] == "换机带走"
    dates = svc.important_dates.list_all()
    assert len(dates) == 1 and dates[0]["label"] == "生日"
    # 重复导入：按（名称+日期+重复方式）/ day 去重，不再新增
    report2 = svc.import_all(data)
    assert report2["important_dates"] == 0
    assert report2["mood_entries"] == 0
