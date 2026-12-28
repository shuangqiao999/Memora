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
        self.dim = 0  # 配置维度（0 = 自动探测），与 EmbeddingClient 对齐
        self.vectors: dict[str, list[float]] = {
            QUERY: [1.0, 0.0, 0.0, 0.0, 0.0],
            CAT: [0.95, 0.05, 0.0, 0.0, 0.0],
        }
        self.default = [0.0, 0.0, 0.0, 0.0, 1.0]

    async def embed(self, texts, scene="unknown"):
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


async def test_knn_oversamples_before_scope_filter(svc, monkeypatch):
    """审查意见 #7：全局 KNN 索引被其他会话的「仅本会话」记忆挤占时，
    过采样 3×top_k 再按可见性过滤，本会话可见的全局记忆仍被召回。"""
    from memora.config import config
    monkeypatch.setattr(config, "vector_top_k", 2)

    fake = FakeEmbedder()
    b1, b2, b3 = "B会话的猫私密事一", "B会话的猫私密事二", "B会话的猫话题三"
    a1 = "A会话的全局猫记忆"
    # B 会话三条记忆向量最贴近查询（占据最近邻），A 的全局记忆排第四；
    # top_k=2 时直接取最近邻会全是 B 的会话记忆 → 全局记忆被挤掉
    fake.vectors.update({
        b1: [0.999, 0.014, 0.0, 0.0, 0.0],
        b2: [0.998, 0.028, 0.0, 0.0, 0.0],
        b3: [0.997, 0.042, 0.0, 0.0, 0.0],
        a1: [0.990, 0.050, 0.0, 0.0, 0.0],
    })
    for mid, content, scope, sid in [
            ("b1", b1, "session", "B"), ("b2", b2, "session", "B"),
            ("b3", b3, "session", "B"), ("a1", a1, "global", "A")]:
        svc.memories.insert({"id": mid, "type": "fact", "content": content,
                             "confidence": 0.9, "status": "confirmed",
                             "scope": scope, "session_id": sid})
    _attach(svc, fake)
    await svc.memory_service.embed_backfill()
    assert svc.vectors.count() == 4

    res = await svc.memory_service.search_hybrid(QUERY, session_id="A")
    ids = [m["id"] for m in res]
    assert "a1" in ids                            # 全局记忆未被挤掉
    assert not any(i.startswith("b") for i in ids)  # B 的会话记忆不串扰


async def test_knn_adaptive_oversample_extreme_scope_ratio(svc, monkeypatch):
    """v0.4.1 KNN 自适应过采样：「仅本会话」记忆挤占最近邻且超出 3×top_k
    时，倍增过采样（6×、10× 封顶）仍能召回全局记忆；旧固定 3× 逻辑在
    此极端占比下会整体降级、全局记忆漏召。"""
    import math

    from memora.config import config
    monkeypatch.setattr(config, "vector_top_k", 4)

    fake = FakeEmbedder()
    # 20 条 B 会话「仅本会话」记忆占据最近邻（角度 0.01~0.20 rad），
    # 3×top_k=12 的全被作用域过滤；全局记忆在 21/22 位（6×=24 才够到）
    for i in range(20):
        th = 0.01 * (i + 1)
        fake.vectors[f"B会话的猫话题{i}"] = [math.cos(th), math.sin(th), 0, 0, 0]
    fake.vectors["全局猫记忆甲"] = [math.cos(0.30), math.sin(0.30), 0, 0, 0]
    fake.vectors["全局猫记忆乙"] = [math.cos(0.31), math.sin(0.31), 0, 0, 0]
    for i in range(20):
        svc.memories.insert({"id": f"b{i}", "type": "fact",
                             "content": f"B会话的猫话题{i}", "confidence": 0.9,
                             "status": "confirmed", "scope": "session",
                             "session_id": "B"})
    svc.memories.insert({"id": "a1", "type": "fact", "content": "全局猫记忆甲",
                         "confidence": 0.9, "status": "confirmed"})
    svc.memories.insert({"id": "a2", "type": "fact", "content": "全局猫记忆乙",
                         "confidence": 0.9, "status": "confirmed"})
    _attach(svc, fake)
    await svc.memory_service.embed_backfill()
    assert svc.vectors.count() == 22

    res = await svc.memory_service.search_hybrid(QUERY, session_id="A")
    ids = [m["id"] for m in res]
    assert "a1" in ids and "a2" in ids        # 全局记忆经倍增过采样被召回
    assert not any(i.startswith("b") for i in ids)  # B 会话记忆不串扰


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


async def test_dim_change_same_model_self_heals(svc):
    """同名模型维度变化：检索时检测陈旧索引 → 自动回填 → 语义召回恢复。"""
    _confirmed(svc, "cat", CAT)
    _attach(svc, FakeEmbedder("same-model"))  # 5 维
    await svc.memory_service.embed_backfill()
    assert svc.vectors.dim() == 5

    # 同名模型但服务升级后返回 8 维向量
    fake2 = FakeEmbedder("same-model")
    fake2.vectors[QUERY] = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    fake2.vectors[CAT] = [0.95, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    fake2.default = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0]
    _attach(svc, fake2)

    # 聊天检索路径：检测维度不一致 → 降级字面 + 自动入队回填
    hybrid = await svc.memory_service.search_hybrid(QUERY)
    assert hybrid == []  # 字面无命中，语义本轮降级
    assert svc.vectors.dim() == 5  # 索引尚未重建
    assert svc.jobs.has_pending("embed_backfill")
    assert "不一致" in svc.vectors.error()

    # 回填执行（模拟 worker）→ 探测到新维度 → 重建 + 全量重embed
    result = await svc.memory_service.embed_backfill()
    assert result["embedded"] == 1
    assert svc.vectors.dim() == 8
    assert svc.vectors.error() == ""  # 成功后清除警告

    # 语义召回恢复
    hybrid2 = await svc.memory_service.search_hybrid(QUERY)
    assert [m["id"] for m in hybrid2] == ["cat"]


async def test_configured_dim_mismatch_warns(svc):
    """配置维度与服务实际返回不符：按实际维度建索引，仅记录警告不中断。"""
    _confirmed(svc, "cat", CAT)
    fake = FakeEmbedder()
    fake.dim = 999  # 配置 999，实际响应 5 维
    _attach(svc, fake)
    result = await svc.memory_service.embed_backfill()
    assert result["embedded"] == 1  # 未中断
    assert svc.vectors.dim() == 5   # 按实际维度建索引
    assert "维度不符" in svc.vectors.error()


async def test_embed_memories_rebuild_enqueues_backfill(svc):
    """增量向量化触发索引重建 → 旧向量作废 → 自动入队回填补齐其余记忆。"""
    _confirmed(svc, "cat", CAT)
    _confirmed(svc, "city", CITY)
    _attach(svc, FakeEmbedder("m1"))
    await svc.memory_service.embed_backfill()
    assert svc.vectors.count() == 2

    # 更换模型后新记忆入库：embed_memories 触发重建（m1 → m2）
    fake2 = FakeEmbedder("m2")
    _attach(svc, fake2)
    _confirmed(svc, "dog", "用户捡了一只流浪狗")
    result = await svc.memory_service.embed_memories(["dog"])
    assert result["embedded"] == 1
    assert svc.vectors.model() == "m2"
    assert svc.vectors.has("dog")
    # 重建作废了 cat/city 的旧向量 → 已自动入队全量回填
    assert not svc.vectors.has("cat")
    assert svc.jobs.has_pending("embed_backfill")

    # 回填补齐 → 索引完整
    await svc.memory_service.embed_backfill()
    assert svc.vectors.has("cat")
    assert svc.vectors.has("city")
    assert svc.vectors.count() == 3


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


# ── v0.6.0 检索解释：explain=True 附召回路径说明 ──

async def test_hybrid_explain_literal_only_path(svc):
    """未配置 Embedding（降级路径）：每条结果附 path=literal 的字面解释。"""
    _confirmed(svc, "cat", CAT)
    _confirmed(svc, "city", CITY)
    r = await svc.memory_service.search_hybrid("用户养猫", explain=True)
    assert r and r[0]["id"] == "cat"
    reason = r[0]["_retrieval"]
    assert reason["path"] == "literal"
    assert reason["literal_rank"] == 1
    assert reason["semantic_rank"] is None
    assert reason["rrf"] is None
    # 不带 explain → 不附字段（默认行为不变）
    r2 = await svc.memory_service.search_hybrid("用户养猫")
    assert "_retrieval" not in r2[0]


async def test_hybrid_explain_fusion_and_semantic_paths(svc):
    """配置 Embedding 后：双路命中 path=both（带两路排名与 RRF 分）、
    仅语义召回 path=semantic（字面路无重叠）。"""
    _confirmed(svc, "cat", CAT)
    _confirmed(svc, "city", CITY)
    fake = FakeEmbedder()
    # 给双路测试查询显式映射：贴近 CAT 向量（语义命中）且与 CAT 有
    # 字面重叠（literal 命中）→ 才能构造 path=both 场景
    fake.vectors["用户养猫"] = [0.96, 0.04, 0.0, 0.0, 0.0]
    _attach(svc, fake)
    await svc.memory_service.embed_backfill()

    # 「用户养猫」与 CAT 有字面重叠、且 CAT 向量贴近查询 → 双路融合
    r = await svc.memory_service.search_hybrid("用户养猫", explain=True)
    cat = next(m for m in r if m["id"] == "cat")
    reason = cat["_retrieval"]
    assert reason["path"] == "both"
    assert reason["literal_rank"] == 1
    assert reason["semantic_rank"] == 1
    assert reason["rrf"] is not None and reason["rrf"] > 0

    # QUERY 与 CAT 无字面重叠 → 纯语义召回
    r2 = await svc.memory_service.search_hybrid(QUERY, explain=True)
    cat2 = next(m for m in r2 if m["id"] == "cat")
    reason2 = cat2["_retrieval"]
    assert reason2["path"] == "semantic"
    assert reason2["literal_rank"] is None
    assert reason2["semantic_rank"] == 1
