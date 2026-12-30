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


def test_health_reports_safety_resources(client):
    """v0.17.1（L8）：/health 暴露安全数据文件状态（包内数据齐全 → true；
    缺失时前端/运维可发现空壳降级，无需翻日志）。"""
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["safety_resources_ok"] is True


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


def test_memory_search_by_keyword(client):
    # ?q= 同时匹配记忆内容与原话引用（detail）
    svc = client.app.state.services
    svc.memories.insert({
        "id": "apiq1", "type": "fact", "content": "喜欢喝奶茶",
        "detail": "我平时最喜欢喝珍珠奶茶了", "confidence": 0.9,
        "status": "confirmed",
    })
    svc.memories.insert({
        "id": "apiq2", "type": "fact", "content": "住在杭州",
        "confidence": 0.9, "status": "confirmed",
    })
    r = client.get("/api/v1/memories", params={"q": "珍珠"})
    assert r.status_code == 200
    assert [m["id"] for m in r.json()["memories"]] == ["apiq1"]

    r = client.get("/api/v1/memories", params={"q": "杭州"})
    assert [m["id"] for m in r.json()["memories"]] == ["apiq2"]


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


def test_settings_no_memory_topics_writes_active_persona(client):
    """v0.17.5（H-2）：PATCH /settings 同步「不记忆话题」必须写入激活人格行，
    而非默认 "local" 行。此前 save_profile 漏传 user_id（默认 "local"），会把
    激活人格的完整 JSON 覆盖到 local 行——默认人格被毁、激活人格自身反而没写入。"""
    svc = client.app.state.services
    # 播种默认人格行（新库中 local 档案惰性创建）并记录其标识
    local_default_name = svc.persona_service.get_or_create("local")[
        "persona"]["stable_traits"]["ai_name"]
    # 新建并激活一个非 local 人格
    p = svc.persona_service.create_identity("温柔姐姐")
    pid = p["user_id"]
    assert pid != "local"
    assert svc.personas.get_active_id() == pid
    # 给激活人格一个区分性标识（否则与默认人格同模板，无法检测覆盖）
    svc.persona_service.update_by_user(
        {"stable_traits": {"ai_name": "小改"}}, user_id=pid)

    r = client.patch("/api/v1/settings",
                     json={"settings": {"no_memory_topics": ["前男友"]}})
    assert r.status_code == 200

    # 激活人格的 boundaries 应被更新（写到自己的行）
    active = svc.personas.get_profile(pid)
    assert active["persona"]["boundaries"]["no_memory_topics"] == ["前男友"]
    assert active["persona"]["stable_traits"]["ai_name"] == "小改"

    # local 人格不得被激活人格内容污染
    local = svc.personas.get_profile("local")
    assert local is not None
    assert local["persona"]["stable_traits"]["ai_name"] == local_default_name
    assert local["persona"].get("boundaries", {}).get(
        "no_memory_topics") != ["前男友"]


def test_proactive_target_setting_and_delete_clear(client):
    """v0.15.0：proactive_target 可设置（类型校验）；删除指定会话时清回自动。"""
    r = client.post("/api/v1/sessions", json={"title": "指定会话"})
    sid = r.json()["session"]["id"]

    # 非字符串应拒绝（白名单类型校验）
    r = client.patch("/api/v1/settings",
                     json={"settings": {"proactive_target": 123}})
    assert r.status_code == 400

    r = client.patch("/api/v1/settings",
                     json={"settings": {"proactive_target": sid}})
    assert r.status_code == 200
    assert r.json()["settings"]["proactive_target"] == sid

    # 删除被指定的会话 → 设置清回空串（自动），不残留失效指向
    r = client.delete(f"/api/v1/sessions/{sid}")
    assert r.status_code == 200
    r = client.get("/api/v1/settings")
    assert r.json()["settings"]["proactive_target"] == ""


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


# ── 模型列表拉取（设置页「拉取模型列表」）──

def test_config_models_requires_base_url(client):
    r = client.post("/api/v1/config/models", json={"kind": "llm"})
    assert r.status_code == 400
    assert "API 地址" in r.json()["detail"]


def test_config_models_returns_list(client, monkeypatch):
    async def fake_fetch(base, key="", timeout=10.0):
        assert base == "https://example.com/v1"
        return ["b-model", "a-model"]  # 端点原样透传（排序在 fetch 内部）

    monkeypatch.setattr("memora.api.routes.fetch_model_list", fake_fetch)
    r = client.post("/api/v1/config/models", json={
        "base_url": "https://example.com/v1", "kind": "llm"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "models": ["b-model", "a-model"]}


def test_config_models_embedding_falls_back_to_chat_endpoint(client, monkeypatch):
    """Embedding 留空端点 → 回退聊天模型端点（resolve_embeddings 路径）。"""
    captured = {}

    async def fake_fetch(base, key="", timeout=10.0):
        captured["base"] = base
        return ["text-embedding-v3"]

    monkeypatch.setattr("memora.api.routes.fetch_model_list", fake_fetch)
    # 先保存聊天配置，再以空端点请求 embedding 模型列表
    client.post("/api/v1/config/llm", json={
        "provider": "custom", "base_url": "https://chat.example.com/v1",
        "api_key": "sk-c", "model": "m"})
    r = client.post("/api/v1/config/models",
                    json={"base_url": "", "kind": "embedding"})
    assert r.status_code == 200
    assert captured["base"] == "https://chat.example.com/v1"
    assert r.json()["models"] == ["text-embedding-v3"]


async def test_fetch_model_list_parses_and_dedupes(monkeypatch):
    """fetch_model_list：OpenAI 标准 data[].id 解析、去重、排序。"""
    from memora.core import llm_client

    class FakeResp:
        status_code = 200
        text = ""

        def json(self):
            return {"data": [{"id": "b"}, {"id": "a"}, {"id": "b"},
                             {"name": "c"}]}

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            assert url == "https://example.com/v1/models"
            return FakeResp()

    monkeypatch.setattr(llm_client.httpx, "AsyncClient", FakeAsyncClient)
    models = await llm_client.fetch_model_list("https://example.com/v1/")
    assert models == ["a", "b", "c"]


async def test_fetch_model_list_http_error(monkeypatch):
    """fetch_model_list：非 200 → LLMError（端点转 400）。"""
    from memora.core import llm_client

    class FakeResp:
        status_code = 401
        text = "invalid api key"

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return FakeResp()

    monkeypatch.setattr(llm_client.httpx, "AsyncClient", FakeAsyncClient)
    with pytest.raises(llm_client.LLMError):
        await llm_client.fetch_model_list("https://example.com/v1")


def test_persona_suggestion_approve_reject_flow(client):
    """人格提议采纳/忽略全链路（v0.17.0 按钮失效修复的回归保障）。

    采纳：提议值写入人格 + 提议从待确认移除；
    忽略：不写入人格 + 提议移除；不存在的提议 → 404。
    """
    svc = client.app.state.services
    ps = svc.persona_service
    profile = ps.get_or_create()
    pid = profile["user_id"]
    sugs = [
        {"id": "sugA1", "field": "user_preferences.preferred_name",
         "value": "阿忆", "reason": "测试", "impact": "low",
         "created_at": "2026-12-28T12:00:00", "status": "pending"},
        {"id": "sugB2", "field": "stable_traits.tone",
         "value": "温柔知性", "reason": "测试", "impact": "medium",
         "created_at": "2026-12-28T12:00:01", "status": "pending"},
    ]
    ps._store.save_profile(profile["persona"], user_id=pid,
                           locked_fields=profile.get("locked_fields"),
                           pending=sugs)

    r = client.get("/api/v1/persona")
    assert r.status_code == 200
    ids = [s["id"] for s in r.json()["pending"]]
    assert "sugA1" in ids and "sugB2" in ids

    # 采纳 sugA1：值生效、提议移除
    r = client.post("/api/v1/persona/suggestions/sugA1/approve")
    assert r.status_code == 200
    assert r.json()["persona"]["user_preferences"]["preferred_name"] == "阿忆"
    r = client.get("/api/v1/persona")
    assert [s["id"] for s in r.json()["pending"]] == ["sugB2"]

    # 忽略 sugB2：不生效、提议移除
    r = client.post("/api/v1/persona/suggestions/sugB2/reject")
    assert r.status_code == 200 and r.json() == {"ok": True}
    r = client.get("/api/v1/persona")
    assert r.json()["pending"] == []
    assert r.json()["persona"]["stable_traits"]["tone"] != "温柔知性"

    # 不存在的提议 → 404（前端按钮第二次点击的路径）
    assert client.post(
        "/api/v1/persona/suggestions/nope999/approve").status_code == 404
    assert client.post(
        "/api/v1/persona/suggestions/nope999/reject").status_code == 404
