"""Token 用量统计（v0.14.0）：usage 解析 / 存储聚合 / 客户端记录接线 / API。

LLM / Embedding 全部走 httpx.MockTransport——零真实网络、零 token 消耗。
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from memora.core import llm_client
from memora.core.embeddings import EmbeddingClient
from memora.core.llm_client import LLMClient, LLMError, parse_usage
from memora.storage.db import Database
from memora.storage.token_store import TokenStore


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """模块级信号量复位 + 重试 sleep 置空（避免测试真等退避时间）。"""
    monkeypatch.setattr(llm_client, "_global_sem", None)

    async def _no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)


def _mock_client(handler):
    """构造注入 MockTransport 的 AsyncClient 子类（monkeypatch 用）。"""

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(handler))
            super().__init__(**kwargs)

    return _Client


@pytest.fixture()
def store(tmp_path):
    d = Database(tmp_path / "tok.db")
    s = TokenStore(d)
    yield s
    d.close()


# ── parse_usage ─────────────────────────────────────────────

def test_parse_usage_standard():
    parsed = parse_usage({"prompt_tokens": 100, "completion_tokens": 50,
                          "total_tokens": 150})
    assert parsed == {"prompt_tokens": 100, "completion_tokens": 50,
                      "total_tokens": 150, "reasoning_tokens": 0}


def test_parse_usage_reasoning_details():
    parsed = parse_usage({"prompt_tokens": 10, "completion_tokens": 30,
                          "total_tokens": 40,
                          "completion_tokens_details": {"reasoning_tokens": 12}})
    assert parsed is not None and parsed["reasoning_tokens"] == 12


def test_parse_usage_reasoning_top_level_fallback():
    parsed = parse_usage({"prompt_tokens": 10, "completion_tokens": 30,
                          "total_tokens": 40, "reasoning_tokens": 7})
    assert parsed is not None and parsed["reasoning_tokens"] == 7


def test_parse_usage_total_missing_computed():
    parsed = parse_usage({"prompt_tokens": 10, "completion_tokens": 5})
    assert parsed is not None and parsed["total_tokens"] == 15


def test_parse_usage_empty_and_garbage():
    assert parse_usage(None) is None
    assert parse_usage("nope") is None
    assert parse_usage({}) is None
    assert parse_usage({"prompt_tokens": 0, "completion_tokens": 0,
                        "total_tokens": 0}) is None
    # 垃圾字段全归 0 → 全零视为无用量（不记账）
    assert parse_usage({"prompt_tokens": "abc", "completion_tokens": None,
                        "total_tokens": -5}) is None


def test_parse_usage_negative_clamped():
    parsed = parse_usage({"prompt_tokens": -10, "completion_tokens": 5,
                          "total_tokens": 0})
    assert parsed is not None
    assert parsed["prompt_tokens"] == 0
    assert parsed["total_tokens"] == 5  # 0 或 prompt+completion → 5


# ── TokenStore 聚合 ─────────────────────────────────────────

def test_store_record_and_totals(store):
    store.record("chat", "m", 100, 50, 0, 5)   # total 缺省 → 自动求和
    store.record("memory", "m", 30, 20, 50)
    t = store.summary()["totals"]
    assert t["calls"] == 2
    assert t["prompt_tokens"] == 130
    assert t["completion_tokens"] == 70
    assert t["total_tokens"] == 200  # 150（自动求和）+ 50（显式）
    assert t["reasoning_tokens"] == 5


def test_store_reasoning_clamped_to_completion(store):
    store.record("chat", "m", 10, 5, 0, 99)    # 思考 > 输出 → 钳制
    assert store.summary()["totals"]["reasoning_tokens"] == 5


def test_store_scenes_grouped_sorted(store):
    store.record("chat", "m", 100, 0, 100)
    store.record("memory", "m", 10, 0, 10)
    store.record("chat", "m", 50, 0, 50)
    scenes = store.summary()["scenes"]
    assert [s["scene"] for s in scenes] == ["chat", "memory"]
    assert scenes[0]["total_tokens"] == 150 and scenes[0]["calls"] == 2


def test_store_daily_window_and_recent(store):
    from datetime import datetime, timedelta

    def _insert(day: str, prompt: int) -> None:
        with store._conn as conn:
            conn.execute(
                "INSERT INTO token_usages (scene, model, prompt_tokens,"
                " completion_tokens, total_tokens, reasoning_tokens,"
                " created_at) VALUES (?, 'm', ?, 0, ?, 0, ?)",
                ("chat", prompt, prompt, f"{day}T12:00:00"))

    today = datetime.now().date()
    d2 = (today - timedelta(days=2)).isoformat()
    d1 = (today - timedelta(days=1)).isoformat()
    _insert(d2, 10)
    _insert(d1, 20)
    _insert(today.isoformat(), 30)
    s = store.summary(days=2)
    # 窗口过滤在 SQL 端（created_at >= 窗口起点）：只含昨天与今天
    assert [d["date"] for d in s["daily"]] == [d1, today.isoformat()]
    assert s["totals"]["total_tokens"] == 60  # 总计仍覆盖全部历史
    for i in range(5):
        store.record("chat", "m", i + 1, 0, 0)
    recent = store.summary(recent_limit=2)["recent"]
    assert len(recent) == 2
    assert recent[0]["id"] > recent[1]["id"]  # 新→旧


def test_store_zero_usage_rows_count_in_calls(store):
    """零用量行（嵌入服务不上报 tokens）计入场景调用次数。"""
    store.record("embed_search", "emb", 0, 0, 0)
    store.record("embed_index", "emb", 0, 0, 0)
    store.record("chat", "m", 100, 50, 150)
    s = store.summary()
    assert s["totals"]["calls"] == 3
    assert s["totals"]["total_tokens"] == 150
    scenes = {x["scene"]: x for x in s["scenes"]}
    assert scenes["embed_search"]["calls"] == 1
    assert scenes["embed_search"]["total_tokens"] == 0
    assert scenes["embed_index"]["calls"] == 1
    assert scenes["embed_index"]["total_tokens"] == 0


# ── LLMClient 记录接线 ──────────────────────────────────────

async def test_chat_records_usage_with_scene(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    assert await client.chat([], scene="chat") == "hi"
    assert recorded == [("chat", "m", 10, 5, 15, 0)]


async def test_chat_records_before_extract_error(monkeypatch):
    """响应带 usage 但结构异常（choices 缺失）：先记账再抛错。"""
    def handler(request):
        return httpx.Response(200, json={
            "usage": {"prompt_tokens": 10, "completion_tokens": 0,
                      "total_tokens": 10}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    with pytest.raises(LLMError):
        await client.chat([])
    assert len(recorded) == 1


async def test_chat_no_usage_no_record(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "hi"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    await client.chat([])
    assert recorded == []


async def test_chat_json_records_each_attempt(monkeypatch):
    """chat_json 内部重试：每次真实 API 调用分别记账。"""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        content = "not-json" if calls["n"] == 1 else '{"ok": 1}'
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4,
                      "total_tokens": 12}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    assert await client.chat_json([], scene="memory") == {"ok": 1}
    assert len(recorded) == 2
    assert all(r[0] == "memory" for r in recorded)


async def test_chat_stream_captures_trailing_usage(monkeypatch):
    """流式：stream_options 请求 + 末尾 usage chunk（choices 为空）捕获。"""
    seen_bodies: list[dict] = []
    sse = ('data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
           'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
           'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":'
           '6,"total_tokens":18,"completion_tokens_details":{"reasoning_tokens":4}}}\n\n'
           "data: [DONE]\n\n")

    def handler(request):
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(200, text=sse)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    pieces = [c async for c in client.chat_stream([], scene="chat")]
    assert "".join(pieces) == "你好"
    assert len(seen_bodies) == 1
    assert seen_bodies[0]["stream_options"] == {"include_usage": True}
    assert recorded == [("chat", "m", 12, 6, 18, 4)]


async def test_chat_stream_falls_back_without_stream_options(monkeypatch):
    """服务器不识别 stream_options（400）→ 去掉该字段降级重试一次。"""
    seen_bodies: list[dict] = []

    def handler(request):
        body = json.loads(request.content)
        seen_bodies.append(body)
        if "stream_options" in body:
            return httpx.Response(400, text="unsupported field")
        sse = ('data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
               "data: [DONE]\n\n")
        return httpx.Response(200, text=sse)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    pieces = [c async for c in client.chat_stream([])]
    assert "".join(pieces) == "ok"
    assert len(seen_bodies) == 2
    assert "stream_options" in seen_bodies[0]
    assert "stream_options" not in seen_bodies[1]


async def test_test_connection_records_scene_test(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "连接成功"}}],
            "usage": {"prompt_tokens": 6, "completion_tokens": 4,
                      "total_tokens": 10}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = LLMClient("http://svc/v1", model="m",
                       record_usage=lambda *a: recorded.append(a))
    ok, _msg = await client.test_connection()
    assert ok
    assert recorded and recorded[0][0] == "test"


# ── EmbeddingClient 记录接线 ────────────────────────────────

async def test_embed_records_usage(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "data": [{"embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 8, "total_tokens": 8}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = EmbeddingClient("http://svc/v1", model="emb",
                             record_usage=lambda *a: recorded.append(a))
    vecs = await client.embed(["你好"], scene="embed_search")
    assert len(vecs) == 1
    assert recorded == [("embed_search", "emb", 8, 0, 8, 0)]


async def test_embed_no_usage_still_counts_call(monkeypatch):
    """响应无 usage 字段：tokens 记 0，但请求次数必记（次数必记契约）。"""
    def handler(request):
        return httpx.Response(200, json={"data": [{"embedding": [0.1]}]})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = EmbeddingClient("http://svc/v1", model="emb",
                             record_usage=lambda *a: recorded.append(a))
    await client.embed(["你好"], scene="embed_index")
    assert recorded == [("embed_index", "emb", 0, 0, 0, 0)]


async def test_embed_zero_usage_still_counts_call(monkeypatch):
    """LM Studio 特征：usage 字段在但全 0——同样记次数、tokens 记 0。"""
    def handler(request):
        return httpx.Response(200, json={
            "data": [{"embedding": [0.1, 0.2]}],
            "usage": {"prompt_tokens": 0, "total_tokens": 0}})

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    recorded: list[tuple] = []
    client = EmbeddingClient("http://svc/v1", model="emb",
                             record_usage=lambda *a: recorded.append(a))
    await client.embed(["你好"], scene="embed_search")
    assert recorded == [("embed_search", "emb", 0, 0, 0, 0)]


# ── API 路由 ────────────────────────────────────────────────

def test_tokens_usage_route(tmp_path):
    from fastapi.testclient import TestClient

    from memora.api import create_app
    from memora.services.container import Services

    svc = Services(data_dir=tmp_path, db_path=tmp_path / "tok-route.db")
    try:
        svc.tokens.record("chat", "m", 100, 50, 0, 5)  # total 自动求和
        app = create_app(svc)
        with TestClient(app) as c:
            r = c.get("/api/v1/tokens/usage")
            assert r.status_code == 200
            body = r.json()
            assert body["totals"]["calls"] == 1
            assert body["totals"]["total_tokens"] == 150
            assert body["totals"]["reasoning_tokens"] == 5
            assert body["scenes"][0]["scene"] == "chat"
            assert body["recent"][0]["scene"] == "chat"
            assert body["daily"][0]["date"]
    finally:
        svc.close()


def test_wipe_user_data_clears_token_usage(tmp_path):
    from memora.services.container import Services

    svc = Services(data_dir=tmp_path, db_path=tmp_path / "tok-wipe.db")
    try:
        svc.tokens.record("chat", "m", 10, 5, 0)
        assert svc.tokens.count() == 1
        svc.wipe_user_data()
        assert svc.tokens.count() == 0
    finally:
        svc.close()
