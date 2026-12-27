"""Embedding / 模型列表多响应结构兼容测试。

覆盖用户反馈场景：服务返回 200 但非 OpenAI 标准 data[] 结构
（Ollama 原生 /api/tags、/api/embed、{"embeddings":[…]}、
{"embedding":[…]}、裸数组）时不再报「缺少 data 数组」。
"""
from __future__ import annotations

import json

import pytest

from memora.core import embeddings as emb_mod
from memora.core import llm_client
from memora.core.embeddings import EmbeddingClient, EmbeddingError


class _FakeResp:
    def __init__(self, code: int, body):
        self.status_code = code
        self._body = body
        self.text = body if isinstance(body, str) \
            else json.dumps(body, ensure_ascii=False)

    def json(self):
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body


def _fake_client_factory(responses: list):
    """按请求顺序消费 responses 的 httpx.AsyncClient 替身；记录调用 URL。"""
    calls: list[tuple] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append(("POST", url, json))
            code, body = responses.pop(0)
            return _FakeResp(code, body)

        async def get(self, url, headers=None):
            calls.append(("GET", url, None))
            code, body = responses.pop(0)
            return _FakeResp(code, body)

    FakeAsyncClient.calls = calls
    return FakeAsyncClient


# ── _parse 宽松解析 ──

def test_parse_openai_shape_still_works():
    vecs = EmbeddingClient._parse(
        {"data": [{"index": 0, "embedding": [0.1, 0.2]}]}, 1)
    assert vecs == [[0.1, 0.2]]


def test_parse_ollama_native_embeddings():
    vecs = EmbeddingClient._parse(
        {"model": "bge-m3", "embeddings": [[0.1, 0.2], [0.3, 0.4]]}, 2)
    assert vecs == [[0.1, 0.2], [0.3, 0.4]]


def test_parse_single_embedding_vector():
    assert EmbeddingClient._parse({"embedding": [0.5, 0.6]}, 1) == [[0.5, 0.6]]


def test_parse_bare_list_of_vectors():
    assert EmbeddingClient._parse([[0.1, 0.2]], 1) == [[0.1, 0.2]]


def test_parse_list_of_embedding_dicts():
    assert EmbeddingClient._parse([{"embedding": [0.7]}], 1) == [[0.7]]


def test_parse_unknown_shape_includes_snippet():
    with pytest.raises(EmbeddingError, match="结构无法识别"):
        EmbeddingClient._parse({"status": "ok"}, 1)


def test_parse_provider_error_field_surfaced():
    with pytest.raises(EmbeddingError, match="服务报错"):
        EmbeddingClient._parse({"error": {"message": "model not found"}}, 1)


# ── embed 端点回退 ──

async def test_embed_falls_back_to_ollama_api_embed(monkeypatch):
    responses = [(404, "404 page not found"), (404, "404 page not found"),
                 (200, {"model": "bge-m3", "embeddings": [[0.1, 0.2, 0.3]]})]
    monkeypatch.setattr(emb_mod.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    client = EmbeddingClient("http://127.0.0.1:11434", model="bge-m3")
    vecs = await client.embed(["文本"])
    assert vecs == [[0.1, 0.2, 0.3]]
    assert emb_mod.httpx.AsyncClient.calls[2][1].endswith("/api/embed")


async def test_embed_falls_back_to_legacy_api_embeddings(monkeypatch):
    responses = [(404, ""), (404, ""), (200, {"embedding": [0.5, 0.6]})]
    monkeypatch.setattr(emb_mod.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    client = EmbeddingClient("http://127.0.0.1:11434/v1", model="bge-m3")
    vecs = await client.embed(["文本"])
    assert vecs == [[0.5, 0.6]]
    assert emb_mod.httpx.AsyncClient.calls[2][1].endswith("/api/embeddings")


async def test_embed_strips_v1_for_native_fallback(monkeypatch):
    """base_url 带 /v1 但服务只有原生端点：回退地址应去掉 /v1。"""
    responses = [(404, ""), (200, {"embeddings": [[0.9]]})]
    monkeypatch.setattr(emb_mod.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    client = EmbeddingClient("http://127.0.0.1:11434/v1", model="bge-m3")
    vecs = await client.embed(["文本"])
    assert vecs == [[0.9]]
    assert emb_mod.httpx.AsyncClient.calls[1][1] \
        == "http://127.0.0.1:11434/api/embed"


async def test_embed_all_fail_reports_each_endpoint(monkeypatch):
    one = [(200, {"status": "ok"}), (404, "a"), (404, "b"), (404, "c")]
    monkeypatch.setattr(emb_mod.httpx, "AsyncClient",
                        _fake_client_factory(one + one))
    client = EmbeddingClient("http://x.example", model="m")
    with pytest.raises(EmbeddingError, match="结构无法识别"):
        await client.embed(["文本"])
    assert len(emb_mod.httpx.AsyncClient.calls) == 8  # 两轮 × 四候选


async def test_embed_lmstudio_error_envelope_then_v1(monkeypatch):
    """LM Studio 特征：无 /v1 路径返回 200 + {"error":…} → 继续补试 /v1。"""
    responses = [
        (200, {"error": "Unexpected endpoint or method. (POST /embeddings)"}),
        (200, {"data": [{"index": 0,
                         "embedding": [0.1, 0.2, 0.3, 0.4]}]}),
    ]
    monkeypatch.setattr(emb_mod.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    client = EmbeddingClient("http://10.0.0.186:1234",
                             model="text-embedding-qwen3-embedding-0.6b")
    vecs = await client.embed(["文本"])
    assert vecs == [[0.1, 0.2, 0.3, 0.4]]
    assert emb_mod.httpx.AsyncClient.calls[1][1] \
        == "http://10.0.0.186:1234/v1/embeddings"


# ── fetch_model_list 回退 ──

async def test_fetch_models_ollama_tags_fallback(monkeypatch):
    responses = [(404, "404 page not found"),
                 (200, {"models": [{"name": "nomic-embed-text"},
                                   {"name": "bge-m3"}]})]
    monkeypatch.setattr(llm_client.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    models = await llm_client.fetch_model_list("http://127.0.0.1:11434/v1")
    assert models == ["bge-m3", "nomic-embed-text"]
    assert llm_client.httpx.AsyncClient.calls[1][1] \
        == "http://127.0.0.1:11434/api/tags"


async def test_fetch_models_native_base_without_v1(monkeypatch):
    responses = [(404, ""), (404, ""), (200, {"models": [{"name": "qwen3-embed"}]})]
    monkeypatch.setattr(llm_client.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    models = await llm_client.fetch_model_list("http://127.0.0.1:11434")
    assert models == ["qwen3-embed"]
    assert llm_client.httpx.AsyncClient.calls[0][1] \
        == "http://127.0.0.1:11434/models"
    assert llm_client.httpx.AsyncClient.calls[2][1] \
        == "http://127.0.0.1:11434/api/tags"


async def test_fetch_models_lmstudio_error_envelope_then_v1(monkeypatch):
    """LM Studio 特征：无 /v1 路径返回 200 + {"error":…} → 继续补试 /v1/models。"""
    responses = [
        (200, {"error": "Unexpected endpoint or method. (GET /models)"}),
        (200, {"data": [{"id": "text-embedding-qwen3-embedding-0.6b"},
                        {"id": "other-model"}]}),
    ]
    monkeypatch.setattr(llm_client.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    models = await llm_client.fetch_model_list("http://10.0.0.186:1234")
    assert models == ["other-model", "text-embedding-qwen3-embedding-0.6b"]
    assert llm_client.httpx.AsyncClient.calls[1][1] \
        == "http://10.0.0.186:1234/v1/models"


async def test_fetch_models_unknown_shape_reports_snippet(monkeypatch):
    responses = [(200, {"status": "ok"}), (200, {"status": "ok"})]
    monkeypatch.setattr(llm_client.httpx, "AsyncClient",
                        _fake_client_factory(responses))
    with pytest.raises(llm_client.LLMError, match="结构无法识别"):
        await llm_client.fetch_model_list("http://x.example/v1")
