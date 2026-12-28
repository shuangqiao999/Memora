"""LLM 客户端单元测试（成熟度审查 P1：补重试/解析盲区，覆盖率 37% → 90%+）。

全部走 httpx.MockTransport——零真实网络、零 token 消耗、确定性结果。
覆盖：JSON 稳健解析 / 模型列表多结构兼容与端点回退 / 指数退避重试
（429·5xx·连接错误·不可重试 4xx）/ 流式 SSE / chat_json 纠正重试 /
连通性测试。
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from memora.core import llm_client
from memora.core.llm_client import (
    LLMClient,
    LLMError,
    _extract_model_ids,
    fetch_model_list,
    parse_json_block,
)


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


def _ok(content: str) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": content}}]})


# ── parse_json_block ──────────────────────────────────────────

def test_parse_json_plain():
    assert parse_json_block('{"a": 1}') == {"a": 1}


def test_parse_json_fenced():
    assert parse_json_block('```json\n{"a": [1, 2]}\n```') == {"a": [1, 2]}


def test_parse_json_with_surrounding_text():
    assert parse_json_block("好的，结果如下：{\"ok\": true} 以上。") == {
        "ok": True}


def test_parse_json_array_substring():
    assert parse_json_block("前缀 [1, 2] 后缀") == [1, 2]


def test_parse_json_invalid_and_empty():
    assert parse_json_block("这不是 JSON") is None
    assert parse_json_block("") is None
    assert parse_json_block(None) is None


# ── _extract_model_ids ────────────────────────────────────────

def test_extract_model_ids_openai_style():
    data = {"data": [{"id": "b"}, {"id": "a"}, {"name": "c"}]}
    assert _extract_model_ids(data) == ["b", "a", "c"]


def test_extract_model_ids_ollama_style():
    assert _extract_model_ids({"models": [{"name": "qwen2"}]}) == ["qwen2"]


def test_extract_model_ids_plain_array():
    assert _extract_model_ids(["gpt-4", {"model": "x"}]) == ["gpt-4", "x"]


def test_extract_model_ids_unknown_structures():
    assert _extract_model_ids({"error": "no"}) is None
    assert _extract_model_ids(None) is None
    assert _extract_model_ids({}) is None


# ── fetch_model_list（端点回退）───────────────────────────────

async def test_fetch_model_list_openai_first(monkeypatch):
    def handler(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m1"},
                                                      {"id": "m2"}]})
        return httpx.Response(404, text="nope")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    assert await fetch_model_list("http://svc/v1") == ["m1", "m2"]


async def test_fetch_model_list_falls_back_to_ollama(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "qwen2"}]})
        return httpx.Response(404, text="nope")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    assert await fetch_model_list("http://svc/v1") == ["qwen2"]


async def test_fetch_model_list_all_fail_reports_details(monkeypatch):
    def handler(request):
        return httpx.Response(500, text="boom")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    with pytest.raises(LLMError, match="未能拉取模型列表"):
        await fetch_model_list("http://svc/v1")


async def test_fetch_model_list_empty_base():
    with pytest.raises(LLMError):
        await fetch_model_list("")


# ── _extract_content ──────────────────────────────────────────

def test_extract_content_plain_and_parts():
    assert LLMClient._extract_content(
        {"choices": [{"message": {"content": "hi"}}]}) == "hi"
    data = {"choices": [{"message": {"content": [{"text": "你"},
                                                  {"text": "好"}]}}]}
    assert LLMClient._extract_content(data) == "你好"
    assert LLMClient._extract_content({"choices": [{"message": {}}]}) == ""


def test_extract_content_rejects_bad_structures():
    with pytest.raises(LLMError):
        LLMClient._extract_content("not a dict")
    with pytest.raises(LLMError):
        LLMClient._extract_content({})
    with pytest.raises(LLMError):
        LLMClient._extract_content({"choices": []})
    with pytest.raises(LLMError):
        LLMClient._extract_content({"choices": ["x"]})


# ── _post 重试策略 ────────────────────────────────────────────

async def test_post_retries_429_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="rate limited")
        return _ok("ok")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m", max_retries=2)
    assert await client.chat([{"role": "user", "content": "hi"}]) == "ok"
    assert calls["n"] == 2


async def test_post_http_error_final_attempt_raises(monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(500, text="server error")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m", max_retries=2)
    with pytest.raises(LLMError) as ei:
        await client.chat([])
    assert ei.value.status == 500
    assert calls["n"] == 3  # max_retries=2 → 共 3 次尝试


async def test_post_transport_error_exhausts_retries(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m", max_retries=2)
    with pytest.raises(LLMError, match="已重试 2 次"):
        await client.chat([])


async def test_post_4xx_not_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(401, text="invalid key")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m", max_retries=3)
    with pytest.raises(LLMError) as ei:
        await client.chat([])
    assert ei.value.status == 401
    assert calls["n"] == 1  # 不可重试状态：立即失败


# ── chat_json 纠正重试 ────────────────────────────────────────

async def test_chat_json_valid_first_time(monkeypatch):
    def handler(request):
        return _ok('{"ok": 1}')

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    assert await client.chat_json([]) == {"ok": 1}


async def test_chat_json_retries_on_garbage(monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        content = "这不是JSON" if calls["n"] == 1 else '{"recovered": true}'
        return _ok(content)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    assert await client.chat_json([]) == {"recovered": True}
    assert calls["n"] == 2


async def test_chat_json_both_garbage_returns_none(monkeypatch):
    def handler(request):
        return _ok("xx")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    assert await client.chat_json([]) is None


# ── chat_json 空输出扩预算重试（v0.11.1：思考型模型预算耗尽实测修复） ──

async def test_chat_json_empty_output_retries_with_bigger_budget(monkeypatch):
    """首次输出为空（思考模型把预算耗在内部推理）→ 3 倍预算重试救回。

    实测场景：画像生成 800 预算 + 26 条来源记忆 → 模型 0 字符输出 →
    旧逻辑纠正重试同样空转 → bad_output 静默失败。修复后第二轮预算
    2400（3×）即可产出完整 JSON。
    """
    calls = {"n": 0, "tokens": []}

    def handler(request):
        calls["n"] += 1
        body = json.loads(request.content)
        calls["tokens"].append(body.get("max_tokens"))
        return _ok("" if calls["n"] == 1 else '{"ok": 2}')

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    assert await client.chat_json([], max_tokens=800) == {"ok": 2}
    assert calls["n"] == 2
    assert calls["tokens"] == [800, 2400]  # 第二轮按 3 倍预算


async def test_chat_json_empty_all_way_returns_none(monkeypatch):
    """空输出贯穿全程（首轮 + 扩预算 + 纠正）→ 返回 None 不抛异常。"""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return _ok("")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    assert await client.chat_json([], max_tokens=512) is None
    assert calls["n"] == 3


# ── chat_stream 流式 ──────────────────────────────────────────

async def test_chat_stream_collects_chunks(monkeypatch):
    sse = ('data: {"choices":[{"delta":{"content":"你"}}]}\n\n'
           'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
           "data: [DONE]\n\n")

    def handler(request):
        return httpx.Response(200, text=sse)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    chunks = [c async for c in client.chat_stream([])]
    assert "".join(chunks) == "你好"


async def test_chat_stream_skips_malformed_lines(monkeypatch):
    sse = ('data: not-json\n\n'
           'data: {"choices":[]}\n\n'
           'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
           "data: [DONE]\n\n")

    def handler(request):
        return httpx.Response(200, text=sse)

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    chunks = [c async for c in client.chat_stream([])]
    assert "".join(chunks) == "x"


async def test_chat_stream_error_status_raises(monkeypatch):
    def handler(request):
        return httpx.Response(429, text="busy")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    with pytest.raises(LLMError) as ei:
        [c async for c in client.chat_stream([])]
    assert ei.value.status == 429


# ── test_connection ───────────────────────────────────────────

async def test_test_connection_success(monkeypatch):
    def handler(request):
        return _ok("连接成功")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    ok, msg = await client.test_connection()
    assert ok and "连接成功" in msg


async def test_test_connection_missing_config():
    client = LLMClient("", model="")
    ok, msg = await client.test_connection()
    assert not ok and "请先填写" in msg


async def test_test_connection_error_path(monkeypatch):
    def handler(request):
        return httpx.Response(401, text="invalid key")

    monkeypatch.setattr(httpx, "AsyncClient", _mock_client(handler))
    client = LLMClient("http://svc/v1", model="m")
    ok, msg = await client.test_connection()
    assert not ok and "401" in msg


# ── v0.17.1 H1 回归：信号量按事件循环分桶 ─────────────────────

def test_ensure_sem_bucketed_per_loop():
    """两个独立事件循环各得各的信号量。

    此前单一全局信号量会让后创建循环的所有 LLM 调用失败（跨循环
    RuntimeError）——桌面聊天（主循环）与 QQ 机器人（独立线程循环）
    并存时必炸，且极难排查。
    """
    first: list[asyncio.Semaphore] = []
    second: list[asyncio.Semaphore] = []

    async def _grab(bucket: list) -> None:
        bucket.append(llm_client._ensure_sem())

    asyncio.run(_grab(first))   # 循环 A（asyncio.run 返回时关闭）
    asyncio.run(_grab(second))  # 循环 B：A 已关闭被清理，另起新的
    assert len(first) == 1 and len(second) == 1
    assert first[0] is not second[0]


def test_ensure_sem_shared_within_same_loop():
    """同一循环内的并发协程共享一个信号量（并发上限仍有效）。"""
    async def _grab():
        return llm_client._ensure_sem()

    async def _main():
        a, b = await asyncio.gather(_grab(), _grab())
        assert a is b

    asyncio.run(_main())
