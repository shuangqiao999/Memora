"""记忆服务（设计书 §5.3 / §8）：双路抽取、去重、确认流、检索、衰减。

检索策略（审查报告 P0-3 → 阶段 2 混合检索）：
- 字面路：「二元组重叠 + 置信度 + 时间衰减」确定性打分（中文免分词、可解释）；
- 语义路：sqlite-vec 余弦 KNN（需配置 Embedding 模型，worker 异步回填索引）；
- 融合：RRF（Reciprocal Rank Fusion）合并两路排名；未配置 Embedding、
  扩展加载失败或调用出错时自动退回纯字面检索，功能不受影响。
"""
from __future__ import annotations

import logging
import math
import re
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ..config import config
from ..core import prompts
from ..core import rules as core_rules
from ..core.llm_client import LLMClient, LLMError
from ..storage.memory_store import MEMORY_TYPES, MemoryStore

logger = logging.getLogger(__name__)

# 各类记忆的默认有效期（设计书 §7.3：情绪类短衰减、事件类有有效期）
_TTL_DAYS = {
    "emotion": 30,
    "event": 180,
}

# 待确认候选的有效期（审查意见 #4）：超时未确认自动过期，
# 防止候选积压导致记忆系统实质休眠；用户确认时按类型重新计时。
_CANDIDATE_TTL_DAYS = 14

# 时间衰减半衰期（天，审查意见 #3）：情绪/事件正常衰减；
# 事实/偏好/边界/关系属长期稳定记忆，极慢衰减（365 天），
# 避免生日、称呼、边界规则等随时间掉出检索排名。
_HALFLIFE_DAYS = {"emotion": 30.0, "event": 30.0}
_HALFLIFE_DEFAULT = 365.0

# 回填前的维度探测文本（一次轻量调用，用于发现同名模型的维度变化）
_PROBE_TEXT = "memora 向量索引维度探测"


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


# 否定词表（v0.5.0 冲突检测）：高度相似文本两侧否定标记有无不一致
# （一侧肯定、一侧否定）即判为疑似冲突（「喜欢喝奶茶」↔「不喜欢喝
# 奶茶」）。规则判定、零成本、可测试；语义级换说法冲突（「住在杭州」
# ↔「搬到上海」）不在本版规则面内，宁缺毋滥。
_NEGATION_RE = re.compile(r"不|没|无|非|未|戒|改为|换成|取消|不再")


def _negation_mismatch(a: str, b: str) -> bool:
    """两段文本否定标记有无不一致（恰一侧含否定词）→ 疑似冲突。"""
    return bool(_NEGATION_RE.search(a or "")) != bool(_NEGATION_RE.search(b or ""))


class MemoryService:

    def __init__(
        self,
        store: MemoryStore,
        settings_store,
        audit_store,
        llm_factory: Callable[[], LLMClient | None],
        job_store=None,
        vector_store=None,
        embedding_factory: Callable[[], Any] | None = None,
        relation_store=None,
    ) -> None:
        self._store = store
        self._settings = settings_store
        self._audit = audit_store
        self._llm = llm_factory
        self._jobs = job_store
        self._vectors = vector_store
        self._embeddings = embedding_factory
        self._relations = relation_store
        # 记忆变更钩子（v0.5.0）：确认/编辑/禁用/删除/过期等使用户记忆
        # 集合变化时回调（容器接线到人格 memory_summary 重算）
        self._on_changed: Callable[[], None] | None = None

    def set_on_changed(self, hook: Callable[[], None]) -> None:
        """设置记忆变更钩子（幂等覆盖；钩子异常只记日志、不影响主流程）。"""
        self._on_changed = hook

    def _notify_changed(self) -> None:
        if self._on_changed is None:
            return
        try:
            self._on_changed()
        except Exception:
            logger.exception("记忆变更钩子执行失败（不影响主流程）")

    # ── 抽取（设计书 §8.1）──

    async def extract(
        self,
        session_id: str,
        transcript: list[dict[str, str]],
        message_ids: list[str] | None = None,
        persona_id: str | None = None,
    ) -> list[dict]:
        """从对话片段抽取候选记忆。transcript: [{role, content}]。

        规则路（确定性、零成本）+ 模型路（低温 JSON），合并去重后入库。
        persona_id（v0.12.0）：记忆归属人格——未传按激活人格解析；
        去重/冲突检测只在同人格内进行（跨人格的相似表述互不裁决）。
        返回实际插入的记忆列表。
        """
        if not config.extraction_enabled:
            return []
        pid = persona_id or self._store.resolve_persona() or "local"
        text = "\n".join(
            f"{'用户' if m.get('role') == 'user' else 'AI'}：{m.get('content', '')}"
            for m in transcript if m.get("content"))
        if not text.strip():
            return []

        try:
            candidates: list[dict] = list(core_rules.extract_rules(text))
        except Exception:
            # v0.17.5：规则路是确定性快速路，其异常不应拖垮整个抽取任务
            # （否则模型路抽取也一并丢失、任务转死信）；记录后继续走模型路。
            logger.exception("规则记忆抽取失败（本轮跳过规则路，仅模型路）")
            candidates = []
        if self._llm_extraction_on():
            candidates += await self._llm_extract(text)

        no_memory_topics = self._settings.get("no_memory_topics", []) or []
        # v0.17.6（A-M3）：防御性过滤非 str 元素——脏设置（写入口校验落地前
        # 落库的 int/dict 元素）会让下方 `t in content` 抛 TypeError，
        # 整个抽取任务崩溃；写入口已统一校验，此处兜底历史数据。
        no_memory_topics = [t for t in no_memory_topics
                            if isinstance(t, str) and t]
        inserted: list[dict] = []
        seen: set[str] = set()

        for c in candidates:
            content = (c.get("content") or "").strip()
            if not content or content in seen:
                continue
            # 「不记忆话题」过滤（设计书 §12.2：敏感话题可设置不记忆）
            # 按候选记忆自身内容匹配，避免话题词误伤同一轮里的无关记忆
            detail = c.get("detail") or ""
            quote = c.get("quote") or ""
            if any(t and (t in content or t in detail or t in quote)
                   for t in no_memory_topics):
                continue
            seen.add(content)
            # 去重与冲突检测（v0.5.0）：相似记忆分级处理——
            # 包含关系（一方为另一段子串）视为真重复，静默跳过；
            # 高重叠但不包含、且否定标记有无不一致（一侧肯定一侧否定）
            # 判为疑似冲突：带 conflict_with 入库为候选，等用户在记忆页
            # 裁决「合并/覆盖/并存」（自动确认开关不豁免）。
            # v0.12.0：只在同一人格内比较，跨人格不串数据。
            similar = self._store.find_similar(content, persona_id=pid)
            is_dup = False
            conflicts: list[str] = []
            for s in similar:
                sc = s.get("content", "")
                if content in sc or sc in content:
                    is_dup = True
                    break
                if s.get("id") and s["id"] not in conflicts \
                        and _negation_mismatch(content, sc):
                    conflicts.append(s["id"])
            # 真重复（包含关系）或相似但无冲突信号：维持保守去重（跳过，
            # 防语义重复膨胀）；仅否定不一致的相似对作为冲突候选入库。
            if is_dup or (similar and not conflicts):
                continue

            conf = max(0.0, min(1.0, float(c.get("confidence", 0.5))))
            sensitive = c.get("sensitivity") == "sensitive"
            mtype = c.get("type") if c.get("type") in MEMORY_TYPES else "fact"

            # 内容级二次兜底（v0.4.1 承诺闭环）：不信任上游（尤其模型路）
            # 的类型/敏感标签，对候选自身文本（内容+原话+引用）用规则路
            # 重扫一遍——敏感关键词或边界句式（不要再提/别问/不想聊）命中
            # 即强制人工确认，「自动确认」开关无效。
            blob = f"{content} {detail} {quote}".strip()
            sens_rescan = core_rules.detect_sensitive(blob)
            bnd_rescan = core_rules.detect_boundary(blob)
            if sens_rescan:
                sensitive = True

            # 生效判定（设计书 §5.3-3/5 + 审查意见 #1）：
            # 硬门槛——敏感内容（含重扫命中）、边界类、冲突候选**永远**
            # 需人工确认（「自动确认」开关不豁免），防止健康/财务/身份
            # 等敏感信息被静默写入、矛盾记忆未经裁决直接生效；
            # 软门槛——低置信度、模型抽取的记忆默认进候选，开启
            # 「自动确认新记忆」时直接生效（用户自担抽取误差）。
            auto_confirm = bool(self._settings.get("memory_auto_confirm", False))
            hard_gate = (sensitive or mtype == "boundary"
                         or bool(bnd_rescan) or bool(conflicts))
            soft_gate = conf < 0.85 or c.get("source") == "llm"
            requires_confirmation = hard_gate or (soft_gate and not auto_confirm)
            status = "candidate" if requires_confirmation else "confirmed"

            # 有效期：候选 14 天未确认自动过期（防积压）；
            # 已确认的按类型 TTL（情绪 30 天、事件 180 天，设计书 §7.3）。
            if requires_confirmation:
                expires_at = _iso(_now() + timedelta(days=_CANDIDATE_TTL_DAYS))
            elif mtype in _TTL_DAYS:
                expires_at = _iso(_now() + timedelta(days=_TTL_DAYS[mtype]))
            else:
                expires_at = ""

            record = {
                "id": uuid.uuid4().hex[:16],
                # 归属人格（v0.12.0 多人格隔离）：记忆只在本人格内
                # 检索/注入/冲突裁决，级联删除随人格物理清除
                "user_id": pid,
                "session_id": session_id,
                # v0.17.6（H-1c）：群聊（qqg_ 前缀）抽取的记忆绑定本群
                # （scope=session），不升为全局——群成员的话不会污染所有者的
                # 私聊/桌面陪伴体验；群聊注入侧也只读本群记忆（_visible_in）。
                "scope": ("session" if session_id.startswith("qqg_")
                          else "global"),
                "type": mtype,
                "content": content[:200],
                "detail": c.get("quote", "") or c.get("pattern", ""),
                "source_message_ids": message_ids or [],
                "confidence": conf,
                "sensitivity": "sensitive" if sensitive else "normal",
                "status": status,
                "requires_confirmation": requires_confirmation,
                "expires_at": expires_at,
                # 抽取来源（v0.5.0）：rule = 规则路 / llm = 模型路；
                # 「自动记住」标记据此展示（规则路且已确认 = 未经用户确认）
                "source": c.get("source", "") or "",
                # 冲突记忆 ID 列表（v0.5.0）：非空时前端弹出裁决对话框
                "conflict_with": conflicts[:3],
            }
            saved = self._store.insert(record)
            if saved:
                inserted.append(saved)
                # 审计不写记忆正文（v0.5.0 隐私加固）：只留类型/置信度/来源
                self._audit.add(
                    "memory.confirmed" if status == "confirmed"
                    else "memory.candidate_created",
                    object_type="memory", object_id=saved["id"],
                    detail={"type": mtype, "confidence": conf,
                            "source": c.get("source", ""),
                            "conflict": bool(conflicts)},
                    actor="system")

        if inserted:
            logger.info("记忆抽取：会话 %s 新增 %d 条", session_id, len(inserted))
            confirmed_ids = [m["id"] for m in inserted
                             if m.get("status") == "confirmed"]
            self._enqueue_embed(confirmed_ids)
            self._enqueue_graph(confirmed_ids)
        return inserted

    def _llm_extraction_on(self) -> bool:
        if not config.llm_extraction_enabled:
            return False
        try:
            return bool(self._settings.get("extraction_llm", True))
        except Exception:
            return False

    async def _llm_extract(self, text: str) -> list[dict]:
        client = self._llm()
        if client is None:
            return []
        # 限制 transcript 长度，控制成本（审查报告 P2-13）
        limited = text[-4000:]
        try:
            result = await client.chat_json(
                [{"role": "user",
                  "content": prompts.MEMORY_EXTRACTION_PROMPT.format(
                      transcript=limited)}],
                temperature=0.1, max_tokens=1024, scene="memory")
        except LLMError as e:
            logger.warning("模型记忆抽取失败（不影响规则路）：%s", e)
            return []
        except Exception:
            logger.exception("模型记忆抽取异常")
            return []

        out = []
        items = result if isinstance(result, list) else (
            result.get("memories", []) if isinstance(result, dict) else [])
        if not isinstance(items, list):
            return []
        for item in items[:10]:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content", "")).strip()
            if not content:
                continue
            try:
                conf = float(item.get("confidence", 0.6))
            except (TypeError, ValueError):
                conf = 0.6
            mtype = item.get("type", "fact")
            if mtype not in MEMORY_TYPES:
                mtype = "fact"
            sens = item.get("sensitivity", "normal")
            out.append({
                "type": mtype, "content": content[:200],
                "confidence": max(0.0, min(1.0, conf)),
                "sensitivity": "sensitive" if sens == "sensitive" else "normal",
                "quote": str(item.get("quote", ""))[:60],
                "source": "llm",
            })
        return out

    # ── 检索（设计书 §8.2：混合检索 = 字面打分 + 语义向量 RRF 融合）──

    def search(self, query: str, limit: int | None = None,
               session_id: str = "",
               persona_id: str | None = None) -> list[dict]:
        """纯字面检索（同步、零依赖；混合检索的降级路径）。

        session_id 给定时按记忆作用域过滤：「仅本会话」记忆只在来源会话出现。
        persona_id（v0.12.0）：默认按激活人格过滤；未接 provider 时不过滤。
        """
        if not self._settings.get("memory_enabled", True):
            return []
        k = limit or config.memory_top_k
        pid = persona_id or self._store.resolve_persona()
        return self._ranked(query, k, session_id, persona_id=pid)

    def _ranked(self, query: str, k: int, session_id: str = "",
                persona_id: str | None = None) -> list[dict]:
        """字面路排名：二元组重叠 × 置信度权重 × 时间衰减，过阈值后截断。"""
        if not (query or "").strip():
            return []
        candidates = self._store.active_confirmed(session_id,
                                                  persona_id=persona_id)
        if not candidates:
            return []
        scored: list[tuple[float, dict]] = []
        for m in candidates:
            if m.get("confidence", 0) < config.memory_min_confidence:
                continue
            score = self._relevance(query, m)
            if score >= config.memory_min_score:
                scored.append((score, m))
        scored.sort(key=lambda x: -x[0])
        return [m for _, m in scored[:k]]

    async def search_hybrid(self, query: str, limit: int | None = None,
                            session_id: str = "",
                            explain: bool = False,
                            persona_id: str | None = None) -> list[dict]:
        """混合检索：字面排名 + 语义 KNN 经 RRF 融合。

        自动降级（退回纯字面 search 结果）的场景：未配置 Embedding、
        sqlite-vec 不可用、查询向量化失败、KNN 无命中。

        persona_id（v0.12.0 多人格隔离）：两路检索都只在目标人格的
        记忆内进行——未传按激活人格解析；编排层以会话归属人格为锚
        显式传入（会话可能属于非激活人格）。

        explain=True（v0.6.0 检索解释）：每条结果附 `_retrieval` 说明
        （path = literal/semantic/both、两路排名、RRF 融合分），供
        聊天页「检索解释面板」展示记忆被召回的原因；字段仅本机展示，
        不参与提示词编译。
        """
        if not self._settings.get("memory_enabled", True):
            return []
        query = (query or "").strip()
        if not query:
            return []
        k = limit or config.memory_top_k
        pid = persona_id or self._store.resolve_persona()

        def _literal_only(items: list[dict]) -> list[dict]:
            """降级路径（纯字面）结果附字面路解释。"""
            if explain:
                for rank, m in enumerate(items):
                    m["_retrieval"] = {"path": "literal",
                                       "literal_rank": rank + 1,
                                       "semantic_rank": None, "rrf": None}
            return items

        # 字面路取更宽的候选池参与融合（语义命中可补入字面未进榜的记忆）；
        # 两路都按 session_id 做作用域过滤（「仅本会话」记忆不跨会话），
        # 并按 persona_id 做人格过滤（v0.12.0：记忆不跨人格召回）
        literal = self._ranked(query, max(k, config.memory_top_k * 2),
                               session_id, persona_id=pid)
        if not self._embeddings_ready():
            return _literal_only(literal[:k])
        client = self._embeddings()
        if client is None:
            return _literal_only(literal[:k])
        try:
            vec = (await client.embed([query], scene="embed_search"))[0]
        except Exception as e:  # noqa: BLE001 — 网络/服务故障一律降级
            logger.warning("查询向量化失败，本轮退回字面检索：%s", e)
            return _literal_only(literal[:k])
        # 索引维度陈旧检测（如同名模型维度变化尚未回填）：
        # 记录警告并自动入队回填自愈，本轮降级字面检索
        idx_dim = self._vectors.dim()
        if idx_dim and len(vec) != idx_dim:
            self._vectors.set_error(
                f"索引维度（{idx_dim}）与当前 Embedding 模型"
                f"（{len(vec)}）不一致，正在自动重建索引")
            self._enqueue_backfill()
            return _literal_only(literal[:k])
        # 自适应过采样（审查意见 #7 + v0.4.1）：KNN 是全局索引，直接取
        # top_k 会被其他会话的「仅本会话」记忆挤占名额。先取 3×top_k，
        # 按距离阈值与当前可见性（状态/作用域/过期/人格）过滤；可见结果
        # 不足 top_k 时倍增重取（6×、10× 封顶），极端「仅本会话」占比下
        # 全局记忆仍能召回。
        knn: list[dict] = []
        for mult in (3, 6, 10):
            knn = []
            for mid, d in self._vectors.knn(vec, config.vector_top_k * mult):
                if d > config.vector_max_distance:
                    continue
                m = self._store.get(mid)
                if not self._visible_in(m, session_id, persona_id=pid):
                    continue
                knn.append(m)
                if len(knn) >= config.vector_top_k:
                    break
            if len(knn) >= config.vector_top_k:
                break
        if not knn:
            return _literal_only(literal[:k])
        # 融合前对齐两路基数：字面路非空且 KNN 路更宽时，把 KNN 截到
        # 字面路长度，避免单凭候选数量优势主导 RRF 融合权重
        # （字面路为空时不对齐——语义路单独召回正是混合检索的价值）
        if literal and len(knn) > len(literal):
            knn = knn[:len(literal)]

        # RRF 融合：score(m) = Σ 1/(rrf_k + rank)，两路排名各自累加
        rrf: dict[str, float] = {}
        by_id: dict[str, dict] = {}
        for rank, m in enumerate(literal):
            rrf[m["id"]] = rrf.get(m["id"], 0.0) + 1.0 / (config.rrf_k + rank + 1)
            by_id[m["id"]] = m
        for rank, m in enumerate(knn):
            mid = m["id"]
            if mid not in by_id:
                by_id[mid] = m
            rrf[mid] = rrf.get(mid, 0.0) + 1.0 / (config.rrf_k + rank + 1)
        ordered = sorted(rrf.items(), key=lambda x: -x[1])
        result = [by_id[mid] for mid, _ in ordered[:k]]
        if explain:
            # 检索解释（v0.6.0）：两路排名 → 召回路径标签 + RRF 融合分
            lit_rank = {m["id"]: i + 1 for i, m in enumerate(literal)}
            sem_rank = {m["id"]: i + 1 for i, m in enumerate(knn)}
            for m in result:
                mid = m["id"]
                lr, sr = lit_rank.get(mid), sem_rank.get(mid)
                m["_retrieval"] = {
                    "path": ("both" if (lr and sr)
                             else ("literal" if lr else "semantic")),
                    "literal_rank": lr, "semantic_rank": sr,
                    "rrf": round(rrf.get(mid, 0.0), 4)}
        return result

    def _embeddings_ready(self) -> bool:
        return (self._vectors is not None and self._vectors.available
                and self._embeddings is not None)

    @staticmethod
    def _injectable(m: dict | None) -> bool:
        """记忆是否仍可注入（状态有效 + 未过期 + 置信度达标）。

        不带会话上下文（向量回填/入队等全局场景）：不做作用域过滤。
        """
        if not m or m.get("status") != "confirmed":
            return False
        if m.get("expires_at") and m["expires_at"] < _now().isoformat(
                timespec="seconds"):
            return False
        return m.get("confidence", 0) >= config.memory_min_confidence

    @classmethod
    def _visible_in(cls, m: dict | None, session_id: str,
                    persona_id: str | None = None) -> bool:
        """记忆在当前会话上下文中是否可见（_injectable + 作用域 + 人格过滤）。

        persona_id（v0.12.0）：KNN 全局索引的后过滤——向量索引保持
        全局（不按人格分表），召回时按归属人格剔除，杜绝跨人格串数据。

        v0.17.6（H-1c）渠道隔离：QQ 群聊（qqg_ 前缀）是多人在读场景，
        只注入绑定本群的记忆（scope=session 且 session_id=本群）；
        全局记忆（可能抽取自私聊/桌面）对群聊一律不可见，防私人内容
        经记忆注入泄给群成员。私聊/桌面会话维持原口径不变。
        """
        if not cls._injectable(m):
            return False
        if persona_id and (m or {}).get("user_id") != persona_id:
            return False
        if session_id.startswith("qqg_"):
            return (m.get("scope") == "session"
                    and m.get("session_id") == session_id)
        return not (m and m.get("scope") == "session" and m.get("session_id") != session_id)

    @staticmethod
    def _relevance(query: str, memory: dict) -> float:
        """确定性相关性打分：二元组重叠 × 置信度权重 × 时间衰减。"""
        text = f"{memory.get('content', '')} {memory.get('detail', '')}"
        qb = _bigrams(query)
        tb = _bigrams(text)
        if not qb or not tb:
            return 0.0
        overlap = len(qb & tb) / len(qb)
        # 前缀包含加成（用户消息开头往往是关键词）
        if len(query) >= 4 and query[:4] in text:
            overlap += 0.3
        # 时间衰减：边界类**永不衰减**（v0.4.1：边界是用户的明确指令，
        # 「不要再提 X」不因时间流逝而失效或掉出检索排名）；情绪/事件
        # 30 天半衰正常衰减；事实/偏好/关系 365 天极慢衰减（审查意见 #3）
        created = memory.get("created_at", "")
        mtype = memory.get("type", "")
        recency = 1.0
        if created and mtype != "boundary":
            try:
                days = (datetime.now()
                        - datetime.fromisoformat(created)).days
                halflife = _HALFLIFE_DAYS.get(mtype, _HALFLIFE_DEFAULT)
                recency = math.exp(-days / halflife)
            except ValueError:
                pass
        conf_w = 0.5 + 0.5 * memory.get("confidence", 0.5)
        return overlap * conf_w * (0.6 + 0.4 * recency)

    # ── 用户控制（设计书 §5.7）──

    def confirm(self, memory_id: str) -> dict | None:
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        # 确认时按类型重新计算有效期（审查意见 #4 配套）：候选不再受
        # 14 天待确认时限约束；情绪/事件类获得全新的类型 TTL。
        # 否则已过期候选被确认后会成为永不注入的「僵尸记忆」。
        mtype = m.get("type", "fact")
        if mtype in _TTL_DAYS:
            expires = _iso(_now() + timedelta(days=_TTL_DAYS[mtype]))
        else:
            expires = ""
        self._store.update(memory_id, status="confirmed",
                           requires_confirmation=False, expires_at=expires)
        # 审计不写记忆正文（v0.5.0 隐私加固）：只留类型便于追溯
        self._audit.add("memory.confirmed", object_type="memory",
                        object_id=memory_id,
                        detail={"type": mtype})
        self._enqueue_embed([memory_id])
        self._enqueue_graph([memory_id])
        self._notify_changed()
        return self._store.get(memory_id)

    def update_content(self, memory_id: str, content: str) -> dict | None:
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        self._store.update(memory_id, content=content[:200])
        # 审计不写新旧正文（v0.5.0 隐私加固）
        self._audit.add("memory.updated", object_type="memory",
                        object_id=memory_id,
                        detail={"type": m.get("type", "")})
        # 内容已变：作废旧向量，重新入队向量化
        if self._vectors is not None:
            self._vectors.delete([memory_id])
        self._enqueue_embed([memory_id])
        self._notify_changed()
        return self._store.get(memory_id)

    def set_scope(self, memory_id: str, scope: str) -> dict | None:
        """设置记忆作用域：global = 所有会话可用；session = 仅来源会话可用。

        向量无需重算（向量化文本不变），仅更新元数据并记审计。
        """
        if scope not in ("global", "session"):
            return None
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        if m.get("scope") != scope:
            self._store.update(memory_id, scope=scope)
            self._audit.add("memory.scope_changed", object_type="memory",
                            object_id=memory_id,
                            detail={"scope": scope,
                                    "type": m.get("type", "")})
            # 作用域变化改变「全局记忆」集合 → 触发摘要刷新与画像失效检查
            self._notify_changed()
        return self._store.get(memory_id)

    def disable(self, memory_id: str) -> dict | None:
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        self._store.update(memory_id, status="disabled")
        self._audit.add("memory.disabled", object_type="memory",
                        object_id=memory_id)
        if self._vectors is not None:
            self._vectors.delete([memory_id])
        if self._relations is not None:
            self._relations.delete_for(memory_id)
        self._notify_changed()
        return self._store.get(memory_id)

    def delete(self, memory_id: str) -> bool:
        """删除记忆（设计书 §8.3：软删除 + 审计；人格引用按动态渲染天然失效）。"""
        m = self._store.get(memory_id)
        if not m:
            return False
        ok = self._store.delete(memory_id)
        if ok:
            # 审计不写记忆正文（v0.5.0 隐私加固）
            self._audit.add("memory.deleted", object_type="memory",
                            object_id=memory_id,
                            detail={"type": m.get("type", "")})
            if self._vectors is not None:
                self._vectors.delete([memory_id])
            if self._relations is not None:
                self._relations.delete_for(memory_id)
            self._notify_changed()
        return ok

    def restore_expired(self, memory_id: str) -> dict | None:
        """恢复过期候选（v0.4.1 候选可查可恢复）：回到待确认并重计 14 天。

        仅对「过期的候选」（requires_confirmation）生效；已过期待确认
        时限的记忆不应静默消失，用户可在记忆页「已过期」视图找回。
        """
        m = self._store.get(memory_id)
        if not m or m["status"] != "expired" \
                or not m.get("requires_confirmation"):
            return None
        expires = _iso(_now() + timedelta(days=_CANDIDATE_TTL_DAYS))
        self._store.update(memory_id, status="candidate", expires_at=expires)
        self._audit.add("memory.restored", object_type="memory",
                        object_id=memory_id,
                        detail={"type": m.get("type", "")})
        self._notify_changed()
        return self._store.get(memory_id)

    def purge(self, memory_id: str) -> bool:
        """物理删除过期记忆（v0.4.1「永久删除」：硬删行，非软删除）。

        仅允许对已过期记忆操作（过期前仍可走确认/禁用/删除常规通道）；
        同步清理向量索引与图谱关系边，审计留痕。
        """
        m = self._store.get(memory_id)
        if not m or m["status"] != "expired":
            return False
        if not self._store.purge(memory_id):
            return False
        self._audit.add("memory.purged", object_type="memory",
                        object_id=memory_id,
                        detail={"type": m.get("type", "")})
        if self._vectors is not None:
            self._vectors.delete([memory_id])
        if self._relations is not None:
            self._relations.delete_for(memory_id)
        self._notify_changed()
        return True

    def resolve_conflict(self, memory_id: str, action: str,
                         merged_content: str = "") -> dict | None:
        """冲突裁决（v0.5.0）：用户对冲突候选选择 合并/覆盖/并存。

        - merge：本记忆内容改为合并后文本并生效，冲突记忆软删除；
        - overwrite：本记忆直接生效，冲突记忆软删除；
        - coexist：本记忆生效，冲突记忆保留不动。
        裁决后清除冲突标记；生效复用 confirm 的按类型 TTL 与向量/图谱
        入队。非法动作、非冲突记忆或缺合并文本返回 None。
        """
        if action not in ("merge", "overwrite", "coexist"):
            return None
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted" or not m.get("conflict_with"):
            return None
        with_ids = [i for i in m["conflict_with"] if self._store.get(i)]
        if action == "merge":
            new_content = (merged_content or "").strip()
            if not new_content:
                return None
            # 内容已变：先作废旧向量（confirm 会重新入队向量化）
            self._store.update(memory_id, content=new_content[:200],
                               conflict_with=[])
            if self._vectors is not None:
                self._vectors.delete([memory_id])
        else:
            self._store.update(memory_id, conflict_with=[])
        result = self.confirm(memory_id)
        if result is None:
            return None
        if action in ("merge", "overwrite"):
            # 冲突记忆被新记忆取代后不再保留：软删除并清理索引
            for cid in with_ids:
                self._store.delete(cid)
                if self._vectors is not None:
                    self._vectors.delete([cid])
                if self._relations is not None:
                    self._relations.delete_for(cid)
        # 审计不写记忆正文（v0.5.0 隐私加固）
        self._audit.add("memory.conflict_resolved", object_type="memory",
                        object_id=memory_id,
                        detail={"action": action, "with": with_ids,
                                "type": m.get("type", "")})
        self._notify_changed()
        return self._store.get(memory_id)

    def delete_session_scoped(self, session_id: str) -> list[dict]:
        """级联清理：软删除某会话名下全部「仅本会话」记忆（全局记忆保留）。

        删除会话时由路由层调用；同步清理向量索引与图谱关系边，
        审计事件带 cascade=session_deleted 标记以便追溯。
        返回实际清理的记忆列表。
        """
        items = self._store.session_scoped(session_id)
        deleted: list[dict] = []
        for m in items:
            if self._store.delete(m["id"]):
                deleted.append(m)
                # 审计不写记忆正文（v0.5.0 隐私加固）：保留级联标记
                self._audit.add("memory.deleted", object_type="memory",
                                object_id=m["id"],
                                detail={"cascade": "session_deleted"})
        if deleted:
            if self._vectors is not None:
                self._vectors.delete([m["id"] for m in deleted])
            if self._relations is not None:
                for m in deleted:
                    self._relations.delete_for(m["id"])
            self._notify_changed()
            logger.info("会话删除级联：清理 %d 条「仅本会话」记忆（会话 %s）",
                        len(deleted), session_id)
        return deleted

    # ── 衰减与过期（设计书 §7.3）──

    def apply_decay(self) -> int:
        n = self._store.mark_expired()
        if n:
            # 过期改变已确认活跃集 → 人格记忆摘要需重算（v0.5.0）
            self._notify_changed()
        return n

    def list_all(self, status: str | None = None, mtype: str | None = None,
                 limit: int = 200, offset: int = 0,
                 q: str | None = None) -> list[dict]:
        items = self._store.list_memories(status=status, mtype=mtype,
                                          limit=limit, offset=offset, q=q)
        # 冲突候选附带冲突记忆详情（v0.5.0）：前端裁决对话框需要并排
        # 展示旧记忆；已删除的冲突记忆不再返回。
        for m in items:
            if m.get("conflict_with"):
                slim = []
                for cid in m["conflict_with"]:
                    other = self._store.get(cid)
                    if other and other["status"] != "deleted":
                        slim.append({"id": cid,
                                     "content": other.get("content", ""),
                                     "type": other.get("type", ""),
                                     "status": other.get("status", "")})
                m["conflicts"] = slim
        return items

    def stats(self) -> dict:
        return self._store.stats()

    def on_this_day(self) -> dict:
        """往年今天的同月日记忆（v0.16.0「那年今日」）。

        纯本地召回：只取往年（年份 < 今年）与今天同月日创建的记忆，
        按创建时间倒序；不涉及模型、不推断内容。
        """
        month_day = datetime.now().strftime("%m-%d")
        return {"month_day": month_day,
                "memories": self._store.on_this_day(month_day)}

    # ── 语义索引（混合检索：worker 异步向量化，sqlite-vec 存储）──

    def _enqueue_embed(self, memory_ids: list[str]) -> None:
        """入队向量化任务（去重：并入既有 pending 任务，不丢新 id）。

        v0.17.1：此前「已有同类型任务在排队/执行中」就直接丢弃新 id——
        embed 任务 payload 入队时固化，新确认/新编辑的记忆长期没有向量
        （update_content 更糟：旧向量已删、新向量没入队，语义检索完全
        消失，直至重启 backfill）。现改为：有 pending 任务则原地合并
        id 进其 payload；仅有 running 任务时另起新任务（worker 串行，
        安全且最多并存 1 running + 1 pending，有界）。
        """
        if self._jobs is None or not memory_ids:
            return
        try:
            pid = self._jobs.pending_id("embed_memory")
            if pid is None:
                self._jobs.enqueue("embed_memory", {"memory_ids": memory_ids})
                return
            existing = self._jobs.pending_payload("embed_memory") or {}
            merged = list(dict.fromkeys(
                (existing.get("memory_ids") or []) + list(memory_ids)))
            self._jobs.update_payload(pid, {"memory_ids": merged})
        except Exception:
            logger.warning("向量化任务入队失败", exc_info=True)

    def _enqueue_backfill(self) -> None:
        """入队全量回填任务（去重；索引重建/维度陈旧时触发自愈）。"""
        if self._jobs is None:
            return
        try:
            if not self._jobs.has_pending("embed_backfill"):
                self._jobs.enqueue("embed_backfill")
        except Exception:
            logger.warning("向量回填任务入队失败", exc_info=True)

    def _enqueue_graph(self, memory_ids: list[str]) -> None:
        """入队图谱 LLM 关系抽取任务（仅当设置开启；合并入既有 pending 任务）。

        v0.17.1：两处修正——① 合并改为原地更新既有 pending 任务的 payload，
        此前「并入后再 enqueue 新任务、旧任务不取消」导致同一批记忆被重复
        LLM 抽取（白耗 token）；② 截断改为「新 id 优先」，此前旧 pending id
        在前，merged[:20] 最可能截掉最新确认的记忆（其永远没有图谱边）。
        """
        if self._jobs is None or not memory_ids:
            return
        try:
            if not self._settings.get("graph_llm_edges", False):
                return
            pid = self._jobs.pending_id("graph_extract")
            if pid is None:
                self._jobs.enqueue(
                    "graph_extract", {"memory_ids": list(memory_ids)[:20]})
                return
            existing = self._jobs.pending_payload("graph_extract") or {}
            merged = list(dict.fromkeys(
                list(memory_ids) + (existing.get("memory_ids") or [])))[:20]
            self._jobs.update_payload(pid, {"memory_ids": merged})
        except Exception:
            logger.warning("图谱关系任务入队失败", exc_info=True)

    @staticmethod
    def _embed_text(m: dict) -> str:
        """向量化文本：内容为主、详情为辅。"""
        return f"{m.get('content', '')} {m.get('detail', '')}".strip()

    def _check_dim(self, client, actual_dim: int) -> bool:
        """校验响应维度与用户配置维度；不符仅记录警告（不中断，实际维度优先）。"""
        if client.dim and actual_dim and client.dim != actual_dim:
            msg = (f"Embedding 维度不符：配置 {client.dim}，"
                   f"服务实际返回 {actual_dim}，已按实际维度建索引")
            logger.warning(msg)
            if self._vectors is not None:
                self._vectors.set_error(msg)
            return False
        return True

    async def embed_memories(self, memory_ids: list[str]) -> dict:
        """向量化指定记忆并写入索引（worker 调用；失效记忆自动跳过）。"""
        if self._embeddings is None or self._vectors is None:
            return {"embedded": 0}
        client = self._embeddings()
        if client is None:
            return {"embedded": 0}
        items = [m for m in (self._store.get(mid) for mid in memory_ids)
                 if self._injectable(m)]
        if not items:
            return {"embedded": 0}
        try:
            vecs = await client.embed([self._embed_text(m) for m in items],
                                      scene="embed_index")
        except Exception as e:
            self._vectors.set_error(str(e))
            raise  # 交由任务系统记录失败（后续回填可补偿）
        # v0.17.1：embedding 服务异常时可能返回空 data（不抛错）。直接取
        # vecs[0] 探测维度会 IndexError 进死信；此处明确报错兜底
        # （与 ensure_table 失败路径一致，后续回填自愈）。
        if not vecs or not vecs[0]:
            self._vectors.set_error("Embedding 服务返回空向量")
            return {"embedded": 0, "requested": len(items)}
        table_ok, rebuilt = self._vectors.ensure_table(
            client.model, len(vecs[0]))
        if not table_ok:
            self._vectors.set_error("向量索引表创建失败")
            return {"embedded": 0}
        # 维度校验放在 ensure_table 之后（重建时的 clear_error 不会覆盖本警告）
        dim_ok = self._check_dim(client, len(vecs[0]))
        n = sum(1 for m, v in zip(items, vecs, strict=True)
                if self._vectors.upsert(m["id"], v))
        if dim_ok:
            self._vectors.clear_error()
        if rebuilt:
            # 重建已作废全部旧向量 → 立即入队全量回填补齐其余记忆
            self._enqueue_backfill()
        return {"embedded": n, "requested": len(items)}

    async def embed_backfill(self) -> dict:
        """全量回填：为全部有效记忆补向量，并修剪孤儿向量行。

        幂等——重复执行只补缺失项。执行前先做一次轻量维度探测：
        模型更换或维度变化（含同名模型升级）都会触发索引自动重建
        并全量重新向量化。
        """
        result: dict = {"embedded": 0, "total": 0, "orphan_removed": 0,
                        "pending": 0}
        if (self._embeddings is None or self._vectors is None
                or not self._vectors.available):
            return result
        client = self._embeddings()
        if client is None:
            return result
        # 向量索引保持全局（v0.12.0：不按人格分表）——回填必须覆盖
        # 全部人格的有效记忆，检索时由 _visible_in 做后过滤
        valid = [m for m in self._store.active_confirmed(persona_id=None)
                 if self._injectable(m)]
        result["total"] = len(valid)
        if not valid:
            return result

        # ── 维度探测：一次轻量调用获知当前真实维度 ──
        try:
            probe = await client.embed([_PROBE_TEXT], scene="embed_backfill")
        except Exception as e:
            logger.warning("向量回填探测失败：%s", e)
            self._vectors.set_error(str(e))
            result["pending"] = len(valid)
            return result
        # v0.17.1：探测返回空 data 时 probe[0] 会 IndexError（在探测 try 之外，
        # 会以晦涩异常进死信）；与探测失败同路径优雅兜底。
        if not probe or not probe[0]:
            self._vectors.set_error("Embedding 服务返回空向量")
            result["pending"] = len(valid)
            return result
        probe_dim = len(probe[0])
        table_ok, rebuilt = self._vectors.ensure_table(client.model, probe_dim)
        if not table_ok:
            self._vectors.set_error("向量索引表创建失败")
            result["pending"] = len(valid)
            return result
        # 维度校验放在 ensure_table 之后（重建时的 clear_error 不会覆盖本警告）
        dim_ok = self._check_dim(client, probe_dim)

        # 重建 → 旧向量已全部作废，全量重新向量化；否则只补缺失项
        todo = valid if rebuilt else [
            m for m in valid if not self._vectors.has(m["id"])]
        batch_size = max(1, config.embed_batch_size)
        ok = True
        for i in range(0, len(todo), batch_size):
            batch = todo[i:i + batch_size]
            try:
                vecs = await client.embed(
                    [self._embed_text(m) for m in batch],
                    scene="embed_backfill")
            except Exception as e:
                logger.warning("向量回填批次失败：%s", e)
                self._vectors.set_error(str(e))
                ok = False
                break
            for m, v in zip(batch, vecs, strict=True):
                if self._vectors.upsert(m["id"], v):
                    result["embedded"] += 1
        # 修剪孤儿向量：对应记忆已删除/禁用/过期/置信度不达标
        result["orphan_removed"] = self._vectors.prune(
            {m["id"] for m in valid})
        if ok and dim_ok:
            self._vectors.clear_error()
        result["pending"] = len(todo) - result["embedded"]
        if result["embedded"]:
            logger.info("向量回填：新增索引 %d 条（有效记忆共 %d 条）",
                        result["embedded"], result["total"])
        return result
