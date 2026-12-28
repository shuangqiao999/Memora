"""模型降级链验收（v0.16.0）：配置规范化、chat/流式降级切换、
连通性链式探测、配置 API 回环。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core import providers
from memora.core.llm_client import LLMClient, LLMError
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "fb.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _patch_post(monkeypatch, fails: set[str]) -> list[str]:
    """_post 对 fails 中模型抛错，其余返回固定成功响应；返回调用序。"""
    seen: list[str] = []

    async def fake_post(self, http_client, payload):
        seen.append(payload["model"])
        if payload["model"] in fails:
            raise LLMError("模拟故障", status=500)
        return {"choices": [{"message": {"content": f"ok:{payload['model']}"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                          "total_tokens": 2}}

    monkeypatch.setattr(LLMClient, "_post", fake_post)
    return seen


def _patch_stream(monkeypatch, mode: str) -> list[str]:
    """_stream_impl 替身：mode=fail 全失败前抛错；mode=mid 先出半截
    再抛错（m1 专属）；其余模型正常出一块。返回调用序。"""
    seen: list[str] = []

    async def fake_stream(self, payload, holder):
        seen.append(payload["model"])
        if payload["model"] in ("m1",):
            if mode == "mid":
                yield "半截"
            raise LLMError("流式故障", status=503)
        holder["usage"] = {"prompt_tokens": 1, "completion_tokens": 1,
                           "total_tokens": 2}
        yield "你好"

    monkeypatch.setattr(LLMClient, "_stream_impl", fake_stream)
    return seen


def _client(fallbacks: list[dict] | None = None, **kw) -> LLMClient:
    return LLMClient("http://primary/v1", "k1", "m1", max_retries=0,
                     fallbacks=fallbacks, **kw)


FB2 = [{"model": "m2"}, {"model": "m3"}]


# ── 配置层 ──

def test_settings_fallbacks_roundtrip(tmp_path):
    s = providers.LLMSettings(
        provider="custom", base_url="http://x/v1", api_key="k", model="m1",
        fallbacks=[{"base_url": "", "api_key": "", "model": "m2"}])
    providers.save_llm_settings(tmp_path, s)
    got = providers.load_llm_settings(tmp_path)
    assert got.fallbacks == [{"base_url": "", "api_key": "", "model": "m2"}]
    # 旧配置文件（无 fallbacks 键）→ 空列表，向后兼容
    (tmp_path / "memora_config.json").write_text(
        '{"model": "m1", "base_url": "http://x/v1"}', encoding="utf-8")
    assert providers.load_llm_settings(tmp_path).fallbacks == []


def test_clean_fallbacks_filters_and_caps():
    raw = ["not-a-dict", {"model": ""}, {"base_url": " u ", "model": " m2 "},
           {"model": "m3"}, {"model": "m4"}, {"model": "m5"},
           {"model": "m6"}, {"model": "m7"}]
    out = providers._clean_fallbacks(raw)
    # 先过滤无效项再截断：有效条目上限 MAX_FALLBACKS=5
    assert [f["model"] for f in out] == ["m2", "m3", "m4", "m5", "m6"]
    assert out[0]["base_url"] == "u"                               # 去空格
    assert providers._clean_fallbacks("not-a-list") == []


# ── chat 降级 ──

async def test_chat_falls_back_to_secondary(monkeypatch):
    seen = _patch_post(monkeypatch, fails={"m1"})
    out = await _client(FB2).chat([{"role": "user", "content": "hi"}])
    assert out == "ok:m2"
    assert seen == ["m1", "m2"]          # 第二备用即成功，不再试 m3


async def test_chat_falls_through_all(monkeypatch):
    seen = _patch_post(monkeypatch, fails={"m1", "m2", "m3"})
    with pytest.raises(LLMError):
        await _client(FB2).chat([{"role": "user", "content": "hi"}])
    assert seen == ["m1", "m2", "m3"]    # 全试过后才抛错


async def test_chat_without_fallbacks_raises(monkeypatch):
    _patch_post(monkeypatch, fails={"m1"})
    with pytest.raises(LLMError):
        await _client().chat([{"role": "user", "content": "hi"}])


async def test_fallback_usage_recorded_under_backup_model(monkeypatch):
    _patch_post(monkeypatch, fails={"m1"})
    recs: list[tuple] = []
    c = _client(FB2, record_usage=lambda *a: recs.append(a))
    await c.chat([{"role": "user", "content": "hi"}], scene="chat")
    assert recs and recs[0][1] == "m2"   # 用量记在真正干活的备用模型下


# ── 流式降级 ──

async def test_stream_falls_back_before_output(monkeypatch):
    seen = _patch_stream(monkeypatch, mode="fail")
    pieces = [p async for p in _client(FB2).chat_stream(
        [{"role": "user", "content": "hi"}])]
    assert pieces == ["你好"]
    assert seen == ["m1", "m2"]


async def test_stream_no_fallback_after_output_started(monkeypatch):
    seen = _patch_stream(monkeypatch, mode="mid")
    got: list[str] = []
    with pytest.raises(LLMError):
        async for p in _client(FB2).chat_stream(
                [{"role": "user", "content": "hi"}]):
            got.append(p)
    assert got == ["半截"]               # 已输出内容不重发
    assert seen == ["m1"]                # 不切换备用模型


# ── 连通性链式探测 ──

async def test_test_connection_uses_chain(monkeypatch):
    _patch_post(monkeypatch, fails={"m1"})
    ok, msg = await _client(FB2).test_connection()
    assert ok and "备用模型 m2" in msg


async def test_test_connection_all_fail(monkeypatch):
    _patch_post(monkeypatch, fails={"m1", "m2", "m3"})
    ok, msg = await _client(FB2).test_connection()
    assert not ok and "m1" in msg and "m3" in msg   # 汇总各模型错误


# ── 容器与配置 API ──

def test_get_llm_builds_fallback_chain(svc):
    providers.save_llm_settings(svc.data_dir, providers.LLMSettings(
        base_url="http://x/v1", model="m1", fallbacks=FB2))
    c = svc.get_llm()
    assert c is not None
    assert c.fallback_models == ["m2", "m3"]


def test_api_llm_config_fallbacks_roundtrip(svc, client):
    r = client.post("/api/v1/config/llm", json={
        "provider": "custom", "base_url": "http://x/v1",
        "api_key": "sk-real", "model": "m1",
        "fallbacks": [
            {"base_url": "", "api_key": "", "model": "m2"},     # 复用主 Key
            {"base_url": "http://y/v1", "api_key": "sk-two",
             "model": "m3"},
            {"base_url": "", "api_key": "", "model": ""},        # 无名丢弃
        ],
    })
    assert r.status_code == 200 and r.json()["configured"]
    body = client.get("/api/v1/config/llm").json()
    assert [f["model"] for f in body["fallbacks"]] == ["m2", "m3"]
    assert body["fallbacks"][0]["api_key"].startswith("****")   # 掩码回显
    # 落库：m2 复用主 Key；m3 用自带 Key
    saved = providers.load_llm_settings(svc.data_dir)
    assert saved.fallbacks[0]["api_key"] == "sk-real"
    assert saved.fallbacks[1]["api_key"] == "sk-two"
    # 掩码回传保存 → 已存 Key 保留（与主 Key 同规则）
    r2 = client.post("/api/v1/config/llm", json={
        "provider": "custom", "base_url": "http://x/v1",
        "api_key": "****", "model": "m1",
        "fallbacks": [{"base_url": "", "api_key": "****", "model": "m2"}],
    })
    assert r2.status_code == 200
    saved2 = providers.load_llm_settings(svc.data_dir)
    assert saved2.fallbacks[0]["api_key"] == "sk-real"
