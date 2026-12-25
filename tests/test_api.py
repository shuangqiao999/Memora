"""API 层集成测试：健康检查、会话/记忆/人格/隐私/安全/配置端点。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services


@pytest.fixture()
def client(tmp_path):
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "api.db")
    app = create_app(svc)
    with TestClient(app) as c:
        yield c
    svc.close()


def test_health(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_session_crud(client):
    r = client.post("/api/v1/sessions", json={"title": "测试会话"})
    assert r.status_code == 200
    sid = r.json()["session"]["id"]

    r = client.get("/api/v1/sessions")
    assert any(s["id"] == sid for s in r.json()["sessions"])

    r = client.get(f"/api/v1/sessions/{sid}")
    assert r.status_code == 200
    assert r.json()["session"]["title"] == "测试会话"

    r = client.delete(f"/api/v1/sessions/{sid}")
    assert r.status_code == 200
    r = client.get(f"/api/v1/sessions/{sid}")
    assert r.status_code == 404


def test_chat_stream_sse(client):
    # 未配置模型：应返回 SSE 流并包含引导提示
    r = client.post("/api/v1/chat/stream",
                    json={"session_id": "", "message": "你好呀"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "event: meta" in r.text
    assert "llm_not_configured" in r.text
    assert "event: done" in r.text


def test_memory_endpoints(client):
    r = client.get("/api/v1/memories")
    assert r.status_code == 200
    assert r.json()["memories"] == []

    r = client.get("/api/v1/safety/resources")
    assert r.status_code == 200
    assert "12356" in r.text


def test_persona_endpoints(client):
    r = client.get("/api/v1/persona")
    assert r.status_code == 200
    persona = r.json()["persona"]
    assert persona["stable_traits"]["ai_name"]

    r = client.patch("/api/v1/persona",
                     json={"patch": {"stable_traits": {"ai_name": "小诺"}}})
    assert r.status_code == 200
    assert r.json()["persona"]["stable_traits"]["ai_name"] == "小诺"
    assert r.json()["version"] == 2

    r = client.get("/api/v1/persona/versions")
    assert len(r.json()["versions"]) >= 2


def test_settings_and_audit(client):
    r = client.patch("/api/v1/settings",
                     json={"settings": {"retention_days": 7,
                                        "no_memory_topics": ["工资"]}})
    assert r.status_code == 200
    assert r.json()["settings"]["retention_days"] == 7

    # 非法类型应拒绝
    r = client.patch("/api/v1/settings",
                     json={"settings": {"retention_days": "不是数字"}})
    assert r.status_code == 400

    r = client.get("/api/v1/audit")
    assert r.status_code == 200
    assert any(e["event_type"] == "settings.updated" for e in r.json()["events"])


def test_data_delete_requires_confirmation(client):
    r = client.post("/api/v1/data/delete", json={"confirm": "rm"})
    assert r.status_code == 400
    r = client.post("/api/v1/data/delete", json={"confirm": "删除"})
    assert r.status_code == 200


def test_llm_config_endpoints(client):
    r = client.get("/api/v1/config/providers")
    assert r.status_code == 200
    slugs = {p["slug"] for p in r.json()["providers"]}
    assert {"deepseek", "ollama", "lmstudio", "custom"} <= slugs

    r = client.post("/api/v1/config/llm", json={
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "sk-test-1234",
        "model": "deepseek-chat",
    })
    assert r.status_code == 200
    assert r.json()["configured"] is True

    r = client.get("/api/v1/config/llm")
    # API Key 应被掩码
    assert r.json()["api_key"].startswith("****")
    assert "1234" in r.json()["api_key"]
