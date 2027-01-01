"""记忆图谱服务（参照 openakita 关系图谱，双轨边）。

节点 = 已确认且未过期的记忆卡片（按类型着色、按连接数定大小）。
边分两轨：
- 相似度边（默认、零成本）：复用已配置的 Embedding 向量索引，
  逐节点做余弦 KNN 取近邻，距离 ≤ 阈值即连边，权重 = 1 - 距离；
  查询时即时计算、不落库，记忆确认并回填向量后自动出现。
- LLM 关系边（可选、消耗 token）：设置开启后，记忆确认时入队
  graph_extract 任务，由模型判断新记忆与已有记忆的明确关联并持久化
  到 memory_relations 表；build_graph 时并入。

未配置 Embedding 或向量索引不可用时，相似度边自动为空（图仍可展示
节点与 LLM 关系边），不影响聊天主流程。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from ..config import config
from ..core import prompts
from ..core.llm_client import LLMClient, LLMError

logger = logging.getLogger(__name__)

# 节点标签截断长度（图谱悬浮提示用）
_LABEL_LIMIT = 28

# 单次关系抽取任务的安全上限（v0.17.6 A-M2）：超出部分不在本任务处理，
# 调用方须分批入队（/graph/rebuild-relations 已按此分批；memory_service
# 增量路径封顶 20 条并入 pending 任务）。截断发生时记 warning，不再静默。
EXTRACT_BATCH_LIMIT = 64

# 关系抽取 LLM 请求并行度（v0.17.8 用户诉求）：「补抽关系」此前逐条串行，
# 存量大时墙钟时间随条数线性增长；改为 3 路并行。取值与全局 LLM 并发信号量
# 默认值一致（config.llm_max_concurrent=3，见 llm_client._ensure_sem）——
# 所有 HTTP 请求最终都过全局信号量，开更大只会堆积等全局信号量的协程、
# 并无实际提速；调大 MEMORA_LLM_MAX_CONCURRENT 时应同步调大本值。
EXTRACT_CONCURRENCY = 3


class GraphService:

    def __init__(
        self,
        memory_store,
        vector_store,
        relation_store,
        settings_store,
        llm_factory: Callable[[], LLMClient | None],
    ) -> None:
        self._memories = memory_store
        self._vectors = vector_store
        self._relations = relation_store
        self._settings = settings_store
        self._llm = llm_factory

    # ── 图谱构建（前端可视化数据）──

    def build_graph(self, limit: int | None = None) -> dict:
        """构建图谱数据：{nodes, links, meta}。同步、纯本地计算。"""
        if not self._settings.get("memory_enabled", True):
            return {"nodes": [], "links": [],
                    "meta": self._meta(0, 0, 0, 0, 0, "记忆功能已关闭")}

        max_nodes = limit or config.graph_max_nodes
        # 节点候选：已确认、未过期、置信度达标；按创建时间取最近 max_nodes 条
        candidates = [
            m for m in self._memories.active_confirmed()
            if m.get("confidence", 0) >= config.memory_min_confidence
        ]
        candidates.sort(key=lambda m: m.get("created_at", ""), reverse=True)
        nodes_src = candidates[:max_nodes]
        node_ids = {m["id"] for m in nodes_src}

        links, sim_count, min_dist = self._similarity_links(node_ids)
        rel_count = self._merge_relation_links(links, node_ids)

        # 连接数 → 节点大小（度数越大越醒目）
        degree: dict[str, int] = {}
        for lk in links:
            degree[lk["source"]] = degree.get(lk["source"], 0) + 1
            degree[lk["target"]] = degree.get(lk["target"], 0) + 1

        nodes = [{
            "id": m["id"],
            "label": (m.get("content", "") or "")[:_LABEL_LIMIT],
            "content": (m.get("content", "") or "")[:200],
            "type": m.get("type", "fact"),
            "confidence": round(float(m.get("confidence", 0.5)), 2),
            "sensitive": m.get("sensitivity") == "sensitive",
            "created_at": m.get("created_at", ""),
            "degree": degree.get(m["id"], 0),
            "size": 6 + min(degree.get(m["id"], 0), 12),
        } for m in nodes_src]

        embedded = sum(1 for m in nodes_src
                       if self._vectors is not None
                       and self._vectors.has(m["id"]))
        meta = self._meta(len(nodes), len(links), sim_count, rel_count,
                          embedded, "", min_dist)
        return {"nodes": nodes, "links": links, "meta": meta}

    def _similarity_links(self, node_ids: set[str]) -> tuple[list[dict], int, float | None]:
        """相似度边：逐节点 KNN 取近邻（C 层计算，避免 O(n²) Python）。

        返回 (边列表, 边数, 节点间最小余弦距离)；最小距离用于前端解释
        「为什么没有连线」（距离均超阈值 vs 索引为空）。
        """
        links: list[dict] = []
        min_dist: float | None = None
        if self._vectors is None or not self._vectors.available:
            return links, 0, None
        if not node_ids:
            return links, 0, None
        threshold = config.graph_edge_max_distance
        per_node = max(1, config.graph_max_edges_per_node)
        # 无向边去重：键为有序端点对，值保留最强（距离最小）的一条
        best: dict[tuple[str, str], float] = {}
        # 取一个略大的 k，过滤掉非节点/超阈值的近邻后仍够用
        k = min(max(len(node_ids), 1), per_node * 3 + 2)
        for mid in node_ids:
            vec = self._vectors.fetch_vector(mid)
            if not vec:
                continue
            try:
                neighbors = self._vectors.knn(vec, k)
            except Exception:
                logger.debug("图谱 KNN 失败：%s", mid)
                continue
            for nid, dist in neighbors:
                if nid == mid or nid not in node_ids:
                    continue
                if min_dist is None or dist < min_dist:
                    min_dist = dist  # 记录最小距离（不受阈值过滤影响）
                if dist > threshold:
                    continue
                pair = (mid, nid) if mid < nid else (nid, mid)
                if pair not in best or dist < best[pair]:
                    best[pair] = dist
        for (a, b), dist in best.items():
            links.append({
                "source": a, "target": b,
                "weight": round(max(0.0, min(1.0, 1.0 - dist)), 3),
                "kind": "similarity",
            })
        return links, len(links), min_dist

    def _merge_relation_links(self, links: list[dict],
                              node_ids: set[str]) -> int:
        """并入已持久化的 LLM 关系边（仅保留两端都在当前节点集内的）。"""
        existing = {(lk["source"], lk["target"]) for lk in links}
        added = 0
        try:
            for r in self._relations.list_all():
                a, b = r["source_id"], r["target_id"]
                if a not in node_ids or b not in node_ids:
                    continue
                key = (a, b) if a < b else (b, a)
                if key in existing:
                    continue  # 相似度边已覆盖该对，避免重边
                existing.add(key)
                links.append({
                    "source": a, "target": b,
                    "weight": 1.0,
                    "kind": "relation",
                    "label": r.get("relation", "") or "相关",
                })
                added += 1
        except Exception:
            logger.exception("读取关系边失败")
        return added

    @staticmethod
    def _meta(node_count: int, link_count: int, sim_count: int,
              rel_count: int, embedded: int, note: str,
              min_distance: float | None = None) -> dict:
        return {
            "node_count": node_count,
            "link_count": link_count,
            "similarity_links": sim_count,
            "relation_links": rel_count,
            "embedded": embedded,
            "threshold": config.graph_edge_max_distance,
            "max_nodes": config.graph_max_nodes,
            "min_distance": round(min_distance, 3) if min_distance is not None else None,
            "llm_edges_enabled": False,  # 由调用方/路由按设置覆盖
            "note": note,
        }

    # ── LLM 关系边抽取（worker 异步调用，可选双轨）──

    def llm_edges_enabled(self) -> bool:
        try:
            return bool(self._settings.get("graph_llm_edges", False))
        except Exception:
            return False

    async def extract_relations(self, memory_ids: list[str]) -> dict:
        """为新确认的记忆抽取与已有记忆的 LLM 关系边（消耗 token）。

        幂等：重复执行只补充缺失边。未开启开关 / 未配置模型时静默跳过。
        LLM 请求按 EXTRACT_CONCURRENCY 路并行（v0.17.8，此前逐条串行），
        单条失败只记日志不影响其余（隔离语义与串行版一致）。
        """
        result: dict = {"extracted": 0, "skipped": ""}
        if not self.llm_edges_enabled():
            result["skipped"] = "disabled"
            return result
        client = self._llm()
        if client is None:
            result["skipped"] = "no_llm"
            return result
        raw_ids = [i for i in (memory_ids or []) if i]
        ids = raw_ids[:EXTRACT_BATCH_LIMIT]  # 单次任务安全上限
        # v0.17.6（A-M2）：截断不再静默——此前超出部分被悄悄丢弃，剩余
        # 记忆永远没有图谱边且调用方无从感知（响应虚报受理数）。
        if len(raw_ids) > len(ids):
            logger.warning(
                "图谱关系抽取：本批 %d 条超出单次上限 %d，仅处理前 %d 条，"
                "剩余应由调用方分批入队",
                len(raw_ids), EXTRACT_BATCH_LIMIT, len(ids))
        if not ids:
            result["skipped"] = "empty"
            return result

        # 向量/候选集取全局视图后按人格锚定（v0.12.0）：以首条新记忆
        # 的归属人格限定候选池——关系边只在同一人格内绘制，不跨人格
        all_active = list(self._memories.active_confirmed(persona_id=None))
        by_id = {m["id"]: m for m in all_active}
        anchor_pid = ""
        for mid in ids:
            m = by_id.get(mid)
            if m:
                anchor_pid = str(m.get("user_id") or "local")
                break
        pool = [m for m in all_active
                if m["id"] not in set(ids)
                and str(m.get("user_id") or "local") == anchor_pid
                ][:config.graph_relation_candidates]
        if not pool:
            result["skipped"] = "no_candidates"
            return result

        cand_lines = "\n".join(
            f"- [{m['id']}] {(m.get('content', '') or '')[:60]}" for m in pool)
        pool_ids = {m["id"] for m in pool}
        # v0.17.8：信号量必须在函数内创建——asyncio.Semaphore 在首次 acquire
        # 的事件循环上绑定（v0.17.1 教训：模块级共享信号量跨循环使用直接抛
        # RuntimeError，见 llm_client._global_sem 的分桶说明）；本任务只在
        # worker 所在循环执行，函数内创建即天然按循环隔离。
        sem = asyncio.Semaphore(EXTRACT_CONCURRENCY)

        async def _extract_one(mid: str) -> int:
            """单条记忆的关系抽取：返回新增边数；失败返回 0，不影响其余。"""
            new_m = by_id.get(mid)
            if not new_m:
                return 0
            # v0.17.2（L4）：跳过其它人格的记忆——合并任务可能跨人格
            # （合并源不按人格过滤），而关系边只在同一人格内绘制；候选池
            # 已按锚定人格过滤，此处不再过滤会把其它人格的记忆画边到
            # 锚定人格的候选池上，违反人格隔离不变量。
            if str(new_m.get("user_id") or "local") != anchor_pid:
                return 0
            new_line = f"[{mid}] {(new_m.get('content', '') or '')[:80]}"
            async with sem:
                try:
                    data = await client.chat_json(
                        [{"role": "user",
                          "content": prompts.GRAPH_RELATION_PROMPT.format(
                              candidates=cand_lines, new_memory=new_line)}],
                        temperature=0.1, max_tokens=512, scene="graph")
                except LLMError as e:
                    logger.warning("图谱关系抽取失败（%s）：%s", mid, e)
                    return 0
                except Exception:
                    logger.exception("图谱关系抽取异常（%s）", mid)
                    return 0
            items = data.get("links", []) if isinstance(data, dict) else []
            if not isinstance(items, list):
                return 0
            added = 0
            for it in items[:8]:
                if not isinstance(it, dict):
                    continue
                tid = str(it.get("target_id", "")).strip()
                rel = str(it.get("relation", "")).strip()[:12]
                if tid in pool_ids and tid != mid \
                        and self._relations.upsert(mid, tid, rel):
                    added += 1
            return added

        # v0.17.8：EXTRACT_CONCURRENCY 路并行（此前 for 循环严格串行，
        # 存量大时补抽耗时线性增长）。upsert 为同步 SQLite 调用，仍在事件
        # 循环上串行执行，写路径无并发变化；extracted 由各任务返回值累加，
        # 无共享可变状态、无需加锁。
        counts = await asyncio.gather(*(_extract_one(mid) for mid in ids))
        extracted = sum(counts)
        result["extracted"] = extracted
        if extracted:
            logger.info("图谱关系抽取：新增 %d 条关系边", extracted)
        return result
