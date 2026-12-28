"""重要日子验收（v0.15.0）：下次发生日计算、存储 CRUD、API 校验与窗口过滤。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services
from memora.storage.important_date_store import (
    ImportantDateStore,
    next_occurrence,
    parse_date,
)


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "dates.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


@pytest.fixture()
def store(svc) -> ImportantDateStore:
    return svc.important_dates


# ── 纯逻辑：下次发生日计算 ──

def test_parse_date_valid_and_invalid():
    assert parse_date("2026-05-01") == date(2026, 5, 1)
    assert parse_date(" 2026-05-01 ") == date(2026, 5, 1)
    # strptime 宽容非补零格式（2026-5-1 可解析）；真非法的拒绝
    assert parse_date("2026-05-32") is None
    assert parse_date("not-a-date") is None
    assert parse_date("") is None


def test_next_occurrence_recurring_future_and_past():
    today = date(2026, 5, 1)
    # 今年未到 → 今年
    assert next_occurrence(date(2026, 8, 15), True, today) == date(2026, 8, 15)
    # 今年已过 → 明年
    assert next_occurrence(date(2026, 2, 1), True, today) == date(2027, 2, 1)
    # 就是今天 → 今天（days_until=0 提醒当天）
    assert next_occurrence(date(2026, 5, 1), True, today) == date(2026, 5, 1)


def test_next_occurrence_feb29_fallback():
    # 平年（目标年非闰）：2 月 29 日落到 2 月 28 日
    assert next_occurrence(date(2024, 2, 29), True,
                           date(2026, 3, 1)) == date(2027, 2, 28)
    # 平年但今年未到：今年 2 月 28 日
    assert next_occurrence(date(2024, 2, 29), True,
                           date(2027, 1, 1)) == date(2027, 2, 28)
    # 目标年是闰年：保持 2 月 29 日
    assert next_occurrence(date(2024, 2, 29), True,
                           date(2028, 1, 1)) == date(2028, 2, 29)


def test_next_occurrence_one_time():
    today = date(2026, 5, 1)
    assert next_occurrence(date(2026, 6, 1), False, today) == date(2026, 6, 1)
    assert next_occurrence(date(2026, 5, 1), False, today) == date(2026, 5, 1)
    # 过期一次性 → None（不再提醒）
    assert next_occurrence(date(2026, 4, 30), False, today) is None


# ── 存储层 CRUD ──

def test_store_add_get_update_delete(store):
    item = store.add("小雨的生日", "2000-03-15", note="要吃蛋糕")
    assert item["label"] == "小雨的生日"
    assert item["date"] == "2000-03-15"
    assert item["recurring"] == 1
    assert store.get(item["id"])["note"] == "要吃蛋糕"

    upd = store.update(item["id"], label="小雨生日", recurring=False)
    assert upd is not None
    assert upd["label"] == "小雨生日" and upd["recurring"] == 0
    assert upd["date"] == "2000-03-15"  # 未提供字段保持不变

    assert store.delete(item["id"]) is True
    assert store.delete(item["id"]) is False  # 重复删除
    assert store.get(item["id"]) is None


def test_store_add_invalid_date_raises(store):
    with pytest.raises(ValueError):
        store.add("坏日期", "2026-13-45")


def test_store_update_invalid_date_raises(store):
    item = store.add("正常日子", "2026-05-01")
    with pytest.raises(ValueError):
        store.update(item["id"], date_str="bad-date")


def test_store_update_missing_returns_none(store):
    assert store.update("no_such_id", label="x") is None


def test_store_label_and_note_truncated(store):
    item = store.add("长" * 100, "2026-05-01", note="注" * 500)
    assert len(item["label"]) == 40
    assert len(item["note"]) == 200


# ── 窗口过滤 ──

def test_upcoming_window_and_sorting(store):
    today = date.today()
    store.add("明天的事", (today + timedelta(days=1)).isoformat())
    store.add("今天的事", today.isoformat())
    store.add("远处的事", (today + timedelta(days=30)).isoformat())
    store.add("过期的考试", (today - timedelta(days=1)).isoformat(),
              recurring=False)

    up = store.upcoming(7)
    labels = [d["label"] for d in up]
    assert labels == ["今天的事", "明天的事"]  # 按临近程度升序
    assert up[0]["days_until"] == 0 and up[0]["next_date"] == today.isoformat()
    assert up[1]["days_until"] == 1

    # 窗口放宽 → 远处的事进入
    assert len(store.upcoming(60)) == 3


def test_upcoming_recurring_always_within_year(store):
    today = date.today()
    tomorrow = today + timedelta(days=1)
    # 每年重复、月日就在明天 → 无论原年份多老都提醒
    store.add("老生日", f"{tomorrow.year - 50}{tomorrow.strftime('-%m-%d')}")
    up = store.upcoming(1)
    assert len(up) == 1
    assert up[0]["days_until"] == 1


# ── API ──

def test_api_dates_crud(client):
    # 创建
    r = client.post("/api/v1/dates", json={
        "label": "小雨的生日", "date": "2000-03-15", "note": "要吃蛋糕"})
    assert r.status_code == 200
    item = r.json()["date"]
    assert item["label"] == "小雨的生日" and item["recurring"] == 1
    date_id = item["id"]

    # 列表
    r = client.get("/api/v1/dates")
    assert r.status_code == 200
    assert any(d["id"] == date_id for d in r.json()["dates"])

    # 部分更新
    r = client.patch(f"/api/v1/dates/{date_id}",
                     json={"recurring": False, "label": "考试"})
    assert r.status_code == 200
    assert r.json()["date"]["recurring"] == 0
    assert r.json()["date"]["note"] == "要吃蛋糕"  # 未提供字段不变

    # 删除
    r = client.delete(f"/api/v1/dates/{date_id}")
    assert r.status_code == 200
    r = client.delete(f"/api/v1/dates/{date_id}")
    assert r.status_code == 404


def test_api_dates_validation(client):
    # 空名称拒绝
    r = client.post("/api/v1/dates", json={"label": "  ", "date": "2026-05-01"})
    assert r.status_code == 400
    # 非法日期拒绝
    r = client.post("/api/v1/dates", json={"label": "x", "date": "2026-13-01"})
    assert r.status_code == 400
    # 更新时空名称拒绝
    r = client.post("/api/v1/dates", json={"label": "x", "date": "2026-05-01"})
    date_id = r.json()["date"]["id"]
    r = client.patch(f"/api/v1/dates/{date_id}", json={"label": ""})
    assert r.status_code == 400
    # 更新不存在 → 404
    r = client.patch("/api/v1/dates/no_such", json={"label": "x"})
    assert r.status_code == 404


def test_api_dates_upcoming(client):
    today = date.today()
    client.post("/api/v1/dates", json={
        "label": "明天", "date": (today + timedelta(days=1)).isoformat()})
    client.post("/api/v1/dates", json={
        "label": "下月", "date": (today + timedelta(days=40)).isoformat()})

    r = client.get("/api/v1/dates/upcoming", params={"days": 7})
    assert r.status_code == 200
    dates = r.json()["dates"]
    assert [d["label"] for d in dates] == ["明天"]
    assert dates[0]["days_until"] == 1

    # days 越界拒绝（Query 校验）
    r = client.get("/api/v1/dates/upcoming", params={"days": 999})
    assert r.status_code == 422
