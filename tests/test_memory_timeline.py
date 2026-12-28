"""记忆时间线 / 那年今日验收（v0.16.0）：往年同月日召回口径与 API。"""
from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "timeline.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _mem(s, mid: str, content: str, created: str,
         status: str = "confirmed") -> None:
    """插入记忆并回填 created_at（ISO 秒级，与线上格式一致）。"""
    s.memories.insert({"id": mid, "type": "fact",
                       "content": content, "status": status})
    with s.db.conn as conn:
        conn.execute("UPDATE memories SET created_at = ? WHERE id = ?",
                     (created, mid))


# ── store 层：召回口径 ──

def test_on_this_day_past_years_only(svc):
    y = date.today().year
    _mem(svc, "m-old1", "前年", f"{y - 2}-03-15T10:00:00")
    _mem(svc, "m-old2", "去年", f"{y - 1}-03-15T09:00:00")
    _mem(svc, "m-cur", "今年不展示", f"{y}-03-15T08:00:00")
    _mem(svc, "m-other", "同月不同日", f"{y - 1}-03-16T08:00:00")
    items = svc.memories.on_this_day("03-15")
    # 只含往年同月日；按创建时间倒序（最近一年在前）
    assert [m["id"] for m in items] == ["m-old2", "m-old1"]


def test_on_this_day_excludes_deleted(svc):
    y = date.today().year
    _mem(svc, "m-keep", "保留", f"{y - 1}-03-15T10:00:00")
    _mem(svc, "m-del", "已软删除", f"{y - 1}-03-15T11:00:00")
    svc.memories.update("m-del", status="deleted")
    items = svc.memories.on_this_day("03-15")
    assert [m["id"] for m in items] == ["m-keep"]


def test_on_this_day_empty_and_invalid(svc):
    assert svc.memories.on_this_day("03-15") == []      # 无命中
    assert svc.memories.on_this_day("bad") == []        # 非法格式
    assert svc.memories.on_this_day("3-15") == []       # 月份未补零
    assert svc.memories.on_this_day("0315-") == []      # 分隔位不对


def test_on_this_day_content_decrypted(svc):
    y = date.today().year
    _mem(svc, "m-enc", "加密落库的明文内容", f"{y - 1}-03-15T10:00:00")
    items = svc.memories.on_this_day("03-15")
    assert items and items[0]["content"] == "加密落库的明文内容"


# ── service 层 ──

def test_service_on_this_day_shape(svc):
    r = svc.memory_service.on_this_day()
    assert r["month_day"] == date.today().strftime("%m-%d")
    assert r["memories"] == []


# ── API ──

def test_api_on_this_day_empty(svc, client):
    r = client.get("/api/v1/memories/on-this-day")
    assert r.status_code == 200
    body = r.json()
    assert body["month_day"] == date.today().strftime("%m-%d")
    assert body["memories"] == []


def test_api_on_this_day_returns_past(svc, client):
    t = date.today()
    try:
        past = t.replace(year=t.year - 1)
    except ValueError:  # 闰年 2/29：去年无对应日
        pytest.skip("闰年 2/29 运行，跳过该用例")
    _mem(svc, "m-year", "去年今天的记忆", past.isoformat() + "T10:00:00")
    r = client.get("/api/v1/memories/on-this-day")
    assert r.status_code == 200
    items = r.json()["memories"]
    assert len(items) == 1
    assert items[0]["content"] == "去年今天的记忆"   # 内容已解密
    assert items[0]["created_at"].startswith(past.isoformat())
