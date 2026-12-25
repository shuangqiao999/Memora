"""混合检索测试（阶段 2）：字面降级、语义召回、RRF 融合、索引回填/重建/孤儿修剪。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core import providers
from memora.services.container import Services

QUERY = "我家猫咪最近怎么样"
CAT = "用户养了一只猫，小名叫咪咪"
CITY = "用户住在哈尔滨"


class FakeEmbedder:
    """测试替身 Embedding 客户端：显式向量映射；未映射文本得默认向量（与查询正交）。"""

    def __init__(self, model: str = "fake-embed") -> None:
        self.model = model
        self.vectors: dict[str, list[float]] = {
            QUERY: [1.0, 0.0, 0.0, 0.0, 0.0],
            CAT: [0.95, 0.05, 0.0, 0.0, 0.0],
        }
        self.default = [0.0, 0.0, 0.0, 0.0, 1.0]

    async def embed(self, texts):
        return [self.vectors.get(t, self.default) for t in texts]

    async def test_connection(self):
        return True, "连接成功（测试替身）", len(self.default)


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "hybrid.db")
    yield s
    s.close()


@pytest.fixture()
def client(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "hybrid-api.db")
    app = create_app(s)
    with TestClient(app) as c:
        yield c, s
    s.close()


def _confirmed(s: Services, mid: str, content: str) -> None:
    s.memories.insert({
        "id": mid, "type": "fact", "content": content,
        "confidence": 0.9, "status": "confirmed",
    })


def _attach(s: Services, fake: FakeEmbedder) -> None:
    """把记忆服务的 embedding 工厂替换为测试替身。"""
    s.memory_service._embeddings = lambda: fake


# ── 降级与融合 ──

async def test_hybrid_falls_back_to_literal_without_embeddings(svc):
    _confirmed(svc, "m1", "用户喜欢喝奶茶")
    # 未配置 Embedding → 混合检索与纯字面结果一致
    hybrid = await svc.memory_service.search_hybrid("喜欢喝奶茶")
    literal = svc.memory_service.search("喜欢喝奶茶")
    assert [m["id"] for m in hybrid] == [m["id"] for m in literal]
    assert literal  # 字面路本身有命中
    # 字面路无命中且无语义 → 返回空（不编造结果）
    assert await svc.memory_service.search_hybrid("量子力学") == []


async def test_semantic_recall_without_bigram_overlap(svc):
    _confirmed(svc, "cat", CAT)
    _confirmed(svc, "city", CITY)
    _attach(svc, FakeEmbedder())

    # 字面路：查询与猫记忆无二元组重叠 → 无命中
    assert svc.memory_service.search(QUERY) == []

    result = await svc.memory_service.embed_backfill()
    assert result["embedded"] == 2
    assert svc.vectors.count() == 2

    hybrid = await svc.memory_service.search_hybrid(QUERY)
    ids = [m["id"] for m in hybrid]
    assert "cat" in ids        # 语义召回成功（字面路做不到的部分）
    assert "city" not in ids   # 无关记忆被余弦距离阈值过滤


async def test_backfill_idempotent_and_orphan_pruned(svc):
    _confirmed(svc, "cat", CAT)
    _confirmed(svc, "city", CITY)
    fake = FakeEmbedder()
    _attach(svc, fake)

    first = await svc.memory_service.embed_backfill()
    assert first["embedded"] == 2
    second = await svc.memory_service.embed_backfill()
    assert second["embedded"] == 0  # 幂等：已有向量不重复计算

    # 删除记忆 → 向量行同步删除（软删除后不再参与召回）
    svc.memory_service.delete("cat")
    assert not svc.vectors.has("cat")
    assert svc.vectors.count() == 1

    # 禁用记忆同样移出索引
    _confirmed(svc, "herb", "用户讨厌吃香菜")
    fake.vectors["用户讨厌吃香菜"] = [0.0, 1.0, 0.0, 0.0, 0.0]
    await svc.memory_service.embed_backfill()
    assert svc.vectors.has("herb")
    svc.memory_service.disable("herb")
    assert not svc.vectors.has("herb")


async def test_model_change_rebuilds_index(svc):
    _confirmed(svc, "cat", CAT)
    _attach(svc, FakeEmbedder("fake-embed-v1"))
    await svc.memory_service.embed_backfill()
    assert svc.vectors.model() == "fake-embed-v1"

    # 更换模型 → 自动重建索引并全量重新向量化
    _attach(svc, FakeEmbedder("fake-embed-v2"))
    result = await svc.memory_service.embed_backfill()
    assert result["embedded"] == 1
    assert svc.vectors.model() == "fake-embed-v2"
    assert svc.vectors.count() == 1


async def test_confirm_and_update_enqueue_embed_job(svc):
    svc.memories.insert({
        "id": "c1", "type": "fact", "content": "用户下周去东京出差",
        "confidence": 0.6, "status": "candidate",
        "requires_confirmation": True,
    })
    assert not svc.jobs.has_pending("embed_memory")
    svc.memory_service.confirm("c1")
    assert svc.jobs.has_pending("embed_memory")

    # 内容变更 → 旧向量作废并重新入队
    svc.memory_service.update_content("c1", "用户下周去大阪出差")
    assert not svc.vectors.has("c1")
    assert svc.jobs.has_pending("embed_memory")


# ── API 层 ──

def test_embedding_config_endpoints(client):
    c, s = client
    r = c.get("/api/v1/config/embedding")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is False
    assert body["available"] is True  # 测试环境 sqlite-vec 应正常加载

    r = c.post("/api/v1/config/embedding", json={
        "base_url": "https://api.example.com/v1",
        "api_key": "sk-emb-1234",
        "model": "text-embedding-test",
        "dim": 0,
    })
    assert r.status_code == 200
    assert r.json()["configured"] is True

    r = c.get("/api/v1/config/embedding")
    assert r.json()["api_key"].startswith("****")
    assert r.json()["model"] == "text-embedding-test"

    # 掩码密钥回传 → 保留原密钥不覆盖
    r = c.post("/api/v1/config/embedding", json={
        "base_url": "", "api_key": "****1234", "model": "text-embedding-test",
    })
    assert r.status_code == 200
    saved = providers.load_embedding_settings(s.data_dir)
    assert saved.api_key == "sk-emb-1234"


def test_reindex_requires_embedding_config(client):
    c, s = client
    r = c.post("/api/v1/memory/reindex")
    assert r.status_code == 400  # 未配置 Embedding → 拒绝

    c.post("/api/v1/config/embedding", json={
        "base_url": "https://api.example.com/v1",
        "api_key": "sk-emb", "model": "emb-1",
    })
    r = c.post("/api/v1/memory/reindex")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert s.jobs.has_pending("embed_backfill")
