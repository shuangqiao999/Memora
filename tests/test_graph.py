"""记忆图谱测试：节点构建、相似度边、LLM 关系边双轨、关系存储 CRUD、API。"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core.llm_client import LLMError
from memora.services import graph_service
from memora.services.container import Services
from memora.storage.db import Database
from memora.storage.graph_store import RelationStore

A = "用户喜欢喝咖啡"
B = "用户常去那家咖啡馆"
C = "用户住在哈尔滨"


class FakeEmbedder:
    """显式向量映射；A/B 语义相近（余弦距离小），C 远离。3 维。"""

    def __init__(self, model: str = "fake-embed") -> None:
        self.model = model
        self.dim = 0
        self.vectors: dict[str, list[float]] = {
            A: [1.0, 0.0, 0.0],
            B: [0.98, 0.02, 0.0],
            C: [0.0, 0.0, 1.0],
        }
        self.default = [0.0, 0.0, 1.0]

    async def embed(self, texts, scene="unknown"):
        return [self.vectors.get(t, self.default) for t in texts]

    async def test_connection(self):
        return True, "ok", 3


class FakeLLM:
    """图谱关系抽取替身：返回预设 links。"""

    def __init__(self, links):
        self._links = links
        self.calls = 0

    async def chat_json(self, messages, temperature=0.0, max_tokens=0, scene="unknown"):
        self.calls += 1
        return {"links": self._links}


class TrackingLLM:
    """图谱关系抽取替身：追踪同时在飞请求的最大并发数（验证并行度与上限）。"""

    def __init__(self, links, delay: float = 0.05):
        self._links = links
        self.calls = 0
        self.inflight = 0
        self.max_inflight = 0
        self._delay = delay

    async def chat_json(self, messages, temperature=0.0, max_tokens=0, scene="unknown"):
        self.calls += 1
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(self._delay)
            return {"links": self._links}
        finally:
            self.inflight -= 1


class PartialFailLLM:
    """图谱关系抽取替身：对指定记忆抛 LLMError、其余成功（验证逐条失败隔离）。"""

    def __init__(self, links, fail_ids, delay: float = 0.01):
        self._links = links
        self._fail_ids = fail_ids
        self.calls = 0
        self._delay = delay

    async def chat_json(self, messages, temperature=0.0, max_tokens=0, scene="unknown"):
        self.calls += 1
        await asyncio.sleep(self._delay)
        content = str(messages[0].get("content", ""))
        for fid in self._fail_ids:
            if f"[{fid}]" in content:
                raise LLMError("模拟失败")
        return {"links": self._links}


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "graph.db")
    yield s
    s.close()


@pytest.fixture()
def client(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "graph-api.db")
    app = create_app(s)
    with TestClient(app) as c:
        yield c, s
    s.close()


def _confirmed(s: Services, mid: str, content: str, mtype: str = "fact") -> None:
    s.memories.insert({
        "id": mid, "type": mtype, "content": content,
        "confidence": 0.9, "status": "confirmed",
    })


def _embed(s: Services, fake: FakeEmbedder) -> None:
    s.memory_service._embeddings = lambda: fake


# ── 节点与相似度边 ──

def test_build_graph_nodes_without_vectors(svc):
    _confirmed(svc, "a", A)
    _confirmed(svc, "b", B)
    data = svc.graph_service.build_graph()
    assert data["meta"]["node_count"] == 2
    # 无向量索引 → 无相似度边，也无最小距离诊断
    assert data["meta"]["similarity_links"] == 0
    assert data["meta"]["min_distance"] is None
    assert data["links"] == []
    ids = {n["id"] for n in data["nodes"]}
    assert ids == {"a", "b"}


async def test_build_graph_similarity_edges(svc):
    _confirmed(svc, "a", A)
    _confirmed(svc, "b", B)
    _confirmed(svc, "c", C)
    _embed(svc, FakeEmbedder())
    await svc.memory_service.embed_backfill()

    data = svc.graph_service.build_graph()
    links = data["links"]
    # A-B 相近 → 有边；A-C / B-C 远离 → 无边
    pairs = {(lk["source"], lk["target"]) for lk in links}
    assert ("a", "b") in pairs or ("b", "a") in pairs
    assert all(not ({"a", "c"} <= set(p)) for p in pairs)
    assert all(not ({"b", "c"} <= set(p)) for p in pairs)
    # 边类型与权重
    ab = next(lk for lk in links if {lk["source"], lk["target"]} == {"a", "b"})
    assert ab["kind"] == "similarity"
    assert 0 < ab["weight"] <= 1
    assert data["meta"]["embedded"] == 3
    # 最小距离诊断：A-B 距离应被记录（即使有边，也反映最近节点间距）
    assert data["meta"]["min_distance"] is not None
    assert 0 <= data["meta"]["min_distance"] <= 1


async def test_build_graph_min_distance_when_no_edges(svc):
    """节点间距离均超阈值 → 无连线，但 min_distance 给出解释依据。"""
    _confirmed(svc, "a", A)
    _confirmed(svc, "c", C)
    _embed(svc, FakeEmbedder())
    await svc.memory_service.embed_backfill()
    data = svc.graph_service.build_graph()
    assert data["links"] == []  # A-C 距离 1.0 > 阈值 0.5
    assert data["meta"]["min_distance"] is not None
    assert data["meta"]["min_distance"] > data["meta"]["threshold"]


def test_graph_respects_max_nodes(svc):
    for i in range(5):
        _confirmed(svc, f"m{i}", f"记忆内容编号{i}")
    data = svc.graph_service.build_graph(limit=3)
    assert data["meta"]["node_count"] == 3


def test_graph_empty_when_memory_disabled(svc):
    _confirmed(svc, "a", A)
    svc.settings.set("memory_enabled", False)
    data = svc.graph_service.build_graph()
    assert data["nodes"] == []
    assert "记忆功能已关闭" in data["meta"]["note"]


# ── LLM 关系边（双轨第二轨）──

def test_relation_store_crud(tmp_path):
    db = Database(tmp_path / "rel.db")
    rs = RelationStore(db)
    assert rs.upsert("x", "y", "同一话题") is True
    assert rs.count() == 1
    # 反向重复 → 去重（规范化端点顺序）
    assert rs.upsert("y", "x", "同一话题") is False
    assert rs.count() == 1
    # 更新关系描述
    assert rs.upsert("x", "y", "因果关系") is True
    assert rs.list_all()[0]["relation"] == "因果关系"
    # 自环拒绝
    assert rs.upsert("x", "x", "自环") is False
    # 删除清理
    assert rs.delete_for("x") == 1
    assert rs.count() == 0
    db.close()


def test_relation_edges_merge_into_graph(svc):
    _confirmed(svc, "a", A)
    _confirmed(svc, "b", B)
    svc.relations.upsert("a", "b", "同一话题")
    data = svc.graph_service.build_graph()
    rel = [lk for lk in data["links"] if lk["kind"] == "relation"]
    assert len(rel) == 1
    assert rel[0]["label"] == "同一话题"
    assert data["meta"]["relation_links"] == 1


def test_relation_edges_filtered_to_nodes(svc):
    _confirmed(svc, "a", A)
    # 关系边指向不存在的节点 → 被过滤
    svc.relations.upsert("a", "ghost", "幽灵关联")
    data = svc.graph_service.build_graph()
    assert all(lk["kind"] != "relation" for lk in data["links"])


async def test_extract_relations_with_fake_llm(svc):
    _confirmed(svc, "a", A)   # 新记忆（待抽取）
    _confirmed(svc, "b", B)   # 候选
    _confirmed(svc, "c", C)   # 候选
    svc.settings.set("graph_llm_edges", True)
    fake = FakeLLM([{"target_id": "b", "relation": "同一话题"}])
    svc.graph_service._llm = lambda: fake

    result = await svc.graph_service.extract_relations(["a"])
    assert result["extracted"] == 1
    assert fake.calls == 1
    rows = svc.relations.list_all()
    assert len(rows) == 1
    assert {rows[0]["source_id"], rows[0]["target_id"]} == {"a", "b"}


async def test_extract_relations_skipped_when_disabled(svc):
    _confirmed(svc, "a", A)
    _confirmed(svc, "b", B)
    # 默认 graph_llm_edges=False → 跳过
    fake = FakeLLM([{"target_id": "b", "relation": "x"}])
    svc.graph_service._llm = lambda: fake
    result = await svc.graph_service.extract_relations(["a"])
    assert result["skipped"] == "disabled"
    assert fake.calls == 0
    assert svc.relations.count() == 0


async def test_extract_relations_ignores_invalid_targets(svc):
    _confirmed(svc, "a", A)
    _confirmed(svc, "b", B)
    svc.settings.set("graph_llm_edges", True)
    # LLM 返回不在候选集 / 指向自身 → 全部忽略
    fake = FakeLLM([{"target_id": "ghost", "relation": "x"},
                    {"target_id": "a", "relation": "y"}])
    svc.graph_service._llm = lambda: fake
    result = await svc.graph_service.extract_relations(["a"])
    assert result["extracted"] == 0
    assert svc.relations.count() == 0


async def test_extract_relations_parallel_within_cap(svc):
    """v0.17.8 并行化：9 条记忆并发抽取，最大在飞数 == EXTRACT_CONCURRENCY——
    >1 证明不再逐条串行，==上限证明信号量生效不越界；全部处理且边落库正确。"""
    _confirmed(svc, "target", "用户喜欢喝咖啡")   # 候选池（不在抽取列表）
    ids = [f"m{i}" for i in range(9)]
    for mid in ids:
        _confirmed(svc, mid, f"新记忆内容{mid}")
    svc.settings.set("graph_llm_edges", True)
    fake = TrackingLLM([{"target_id": "target", "relation": "同一话题"}])
    svc.graph_service._llm = lambda: fake

    result = await svc.graph_service.extract_relations(ids)
    assert fake.calls == 9
    assert result["extracted"] == 9
    assert fake.max_inflight > 1, "应并行执行而非串行"
    assert fake.max_inflight == graph_service.EXTRACT_CONCURRENCY
    assert len(svc.relations.list_all()) == 9


async def test_extract_relations_isolates_single_failure(svc):
    """v0.17.8 并行化隔离语义：单条记忆 LLM 失败只记日志，其余照常抽取。"""
    _confirmed(svc, "target", "用户常去那家咖啡馆")
    ids = [f"m{i}" for i in range(9)]
    for mid in ids:
        _confirmed(svc, mid, f"记忆内容{mid}")
    svc.settings.set("graph_llm_edges", True)
    fake = PartialFailLLM([{"target_id": "target", "relation": "x"}], {"m3"})
    svc.graph_service._llm = lambda: fake

    result = await svc.graph_service.extract_relations(ids)
    assert fake.calls == 9
    assert result["extracted"] == 8, "m3 失败不应影响其余 8 条"
    assert svc.relations.count() == 8


def test_delete_memory_cleans_relations(svc):
    _confirmed(svc, "a", A)
    _confirmed(svc, "b", B)
    svc.relations.upsert("a", "b", "相关")
    svc.memory_service.delete("a")
    assert svc.relations.count() == 0


# ── API ──

def test_api_get_graph(client):
    c, s = client
    _confirmed(s, "a", A)
    _confirmed(s, "b", B, mtype="emotion")
    r = c.get("/api/v1/graph")
    assert r.status_code == 200
    data = r.json()
    assert data["meta"]["node_count"] == 2
    assert data["meta"]["llm_edges_enabled"] is False
    types = {n["type"] for n in data["nodes"]}
    assert types == {"fact", "emotion"}


def test_api_graph_self_heals_empty_index(tmp_path):
    """自愈：有节点但向量索引为空 → 自动重新入队回填（仅当已配置 Embedding）。"""
    s = Services(data_dir=tmp_path, db_path=tmp_path / "graph-heal.db")
    app = create_app(s)
    # 不进入上下文：不启动 worker，任务保持排队便于断言
    c = TestClient(app)
    try:
        _confirmed(s, "a", A)
        # 未配置 Embedding → 不自愈、不入队
        r = c.get("/api/v1/graph")
        assert r.status_code == 200
        assert r.json()["meta"]["note"] == ""
        assert not s.jobs.has_pending("embed_backfill")
        # 配置 Embedding → 自动入队回填并给出提示
        s.get_embeddings = lambda: FakeEmbedder()  # 测试替身：避免真实 embedding 调用
        r = c.get("/api/v1/graph")
        data = r.json()
        assert "补齐" in data["meta"]["note"]
        assert s.jobs.has_pending("embed_backfill")
    finally:
        s.close()


def test_api_rebuild_relations_requires_toggle(client):
    c, s = client
    # 未开启开关 → 400
    r = c.post("/api/v1/graph/rebuild-relations")
    assert r.status_code == 400
    # 开启但未配置模型 → 400
    s.settings.set("graph_llm_edges", True)
    r = c.post("/api/v1/graph/rebuild-relations")
    assert r.status_code == 400


def test_api_rebuild_relations_enqueues(client):
    c, s = client
    _confirmed(s, "a", A)
    _confirmed(s, "b", B)
    # 配置一个假 LLM 使 llm_configured 为真
    s.settings.set("graph_llm_edges", True)
    s._llm_override = FakeLLM([])
    s.get_llm = lambda: s._llm_override  # 测试替换：桩 LLM
    r = c.post("/api/v1/graph/rebuild-relations")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["queued"] == 2
    assert s.jobs.has_pending("graph_extract")
