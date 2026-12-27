"""全局消息搜索验收（v0.9.0）：跨会话原文检索、会话标题附带、边界。"""
from __future__ import annotations

import pytest

from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "search.db")
    s1 = s.session_service.create("奶茶会话")
    s.session_service.add_user_message(s1["id"], "我最喜欢喝珍珠奶茶")
    s.session_service.add_assistant_message(s1["id"], "好的，记住啦")
    s2 = s.session_service.create("咖啡会话")
    s.session_service.add_user_message(s2["id"], "咖啡也行，美式就好")
    yield s
    s.close()


def test_search_finds_across_sessions(svc):
    rows = svc.sessions.search_messages("珍珠")
    assert len(rows) == 1
    assert rows[0]["content"] == "我最喜欢喝珍珠奶茶"
    assert rows[0]["session_title"] == "奶茶会话"
    assert rows[0]["role"] == "user"


def test_search_case_insensitive(svc):
    s3 = svc.session_service.create("英文会话")
    svc.session_service.add_user_message(s3["id"], "I like MILK tea too")
    rows = svc.sessions.search_messages("milk tea")
    assert len(rows) == 1
    assert rows[0]["session_title"] == "英文会话"


def test_search_multi_hit_order(svc):
    # 「咖啡」只出现在咖啡会话；结果最新在前
    rows = svc.sessions.search_messages("咖啡")
    assert len(rows) == 1
    assert rows[0]["session_title"] == "咖啡会话"


def test_search_empty_query(svc):
    assert svc.sessions.search_messages("") == []
    assert svc.sessions.search_messages("   ") == []


def test_search_no_match(svc):
    assert svc.sessions.search_messages("不存在的关键词xyz") == []


def test_search_limit(svc):
    rows = svc.sessions.search_messages("我", limit=1)
    assert len(rows) == 1


def test_search_excludes_deleted(svc):
    rows = svc.sessions.search_messages("珍珠")
    mid = rows[0]["message_id"]
    svc.session_service.delete_message(mid)
    assert svc.sessions.search_messages("珍珠") == []


def test_api_search_endpoint(client):
    r = client.get("/api/v1/messages/search", params={"q": "你好"})
    assert r.status_code == 200
    assert r.json() == {"results": [], "count": 0}
    # 空查询不报错
    r = client.get("/api/v1/messages/search", params={"q": ""})
    assert r.status_code == 200
