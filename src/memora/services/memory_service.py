"""记忆服务（设计书 §5.3 / §8）：双路抽取、去重、确认流、检索、衰减。

检索策略（审查报告 P0-3）：MVP 用「二元组重叠 + 置信度 + 时间衰减」的确定性
打分，中文无需分词器、可解释、可测试；阶段 2 再引入 embedding 向量检索。
"""
from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from ..config import config
from ..core import prompts, rules as core_rules
from ..core.llm_client import LLMClient, LLMError
from ..storage.memory_store import MEMORY_TYPES, MemoryStore

logger = logging.getLogger(__name__)

# 各类记忆的默认有效期（设计书 §7.3：情绪类短衰减、事件类有有效期）
_TTL_DAYS = {
    "emotion": 30,
    "event": 180,
}


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


class MemoryService:

    def __init__(
        self,
        store: MemoryStore,
        settings_store,
        audit_store,
        llm_factory: Callable[[], LLMClient | None],
    ) -> None:
        self._store = store
        self._settings = settings_store
        self._audit = audit_store
        self._llm = llm_factory

    # ── 抽取（设计书 §8.1）──

    async def extract(
        self,
        session_id: str,
        transcript: list[dict[str, str]],
        message_ids: list[str] | None = None,
    ) -> list[dict]:
        """从对话片段抽取候选记忆。transcript: [{role, content}]。

        规则路（确定性、零成本）+ 模型路（低温 JSON），合并去重后入库。
        返回实际插入的记忆列表。
        """
        if not config.extraction_enabled:
            return []
        text = "\n".join(
            f"{'用户' if m.get('role') == 'user' else 'AI'}：{m.get('content', '')}"
            for m in transcript if m.get("content"))
        if not text.strip():
            return []

        candidates: list[dict] = list(core_rules.extract_rules(text))
        if self._llm_extraction_on():
            candidates += await self._llm_extract(text)

        no_memory_topics = self._settings.get("no_memory_topics", []) or []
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
            # 去重：与已有记忆高度相似则跳过（MVP 保守策略）
            if self._store.find_similar(content):
                continue

            conf = max(0.0, min(1.0, float(c.get("confidence", 0.5))))
            sensitive = c.get("sensitivity") == "sensitive"
            mtype = c.get("type") if c.get("type") in MEMORY_TYPES else "fact"

            # 生效判定（设计书 §5.3-3/5）：低置信度、敏感、边界类 → 候选待确认；
            # 规则路高置信非敏感 → 自动生效（用户仍可在记忆中心撤销）
            requires_confirmation = (
                sensitive or mtype == "boundary" or conf < 0.85
                or c.get("source") == "llm"
            )
            status = "candidate" if requires_confirmation else "confirmed"

            expires_at = ""
            if mtype in _TTL_DAYS:
                expires_at = _iso(_now() + timedelta(days=_TTL_DAYS[mtype]))

            record = {
                "id": uuid.uuid4().hex[:16],
                "session_id": session_id,
                "type": mtype,
                "content": content[:200],
                "detail": c.get("quote", "") or c.get("pattern", ""),
                "source_message_ids": message_ids or [],
                "confidence": conf,
                "sensitivity": "sensitive" if sensitive else "normal",
                "status": status,
                "requires_confirmation": requires_confirmation,
                "expires_at": expires_at,
            }
            saved = self._store.insert(record)
            if saved:
                inserted.append(saved)
                self._audit.add(
                    "memory.confirmed" if status == "confirmed"
                    else "memory.candidate_created",
                    object_type="memory", object_id=saved["id"],
                    detail={"type": mtype, "content": content[:80],
                            "confidence": conf, "source": c.get("source", "")},
                    actor="system")

        if inserted:
            logger.info("记忆抽取：会话 %s 新增 %d 条", session_id, len(inserted))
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
                temperature=0.1, max_tokens=1024)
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

    # ── 检索（设计书 §8.2）──

    def search(self, query: str, limit: int | None = None,
               session_id: str = "") -> list[dict]:
        """按当前消息检索相关记忆（仅已确认、未过期、非禁用）。"""
        if not self._settings.get("memory_enabled", True):
            return []
        k = limit or config.memory_top_k
        candidates = self._store.active_confirmed()
        if not candidates or not (query or "").strip():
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
        # 时间衰减：30 天半衰
        created = memory.get("created_at", "")
        recency = 1.0
        if created:
            try:
                days = (datetime.now()
                        - datetime.fromisoformat(created)).days
                recency = math.exp(-days / 30.0)
            except ValueError:
                pass
        conf_w = 0.5 + 0.5 * memory.get("confidence", 0.5)
        return overlap * conf_w * (0.6 + 0.4 * recency)

    # ── 用户控制（设计书 §5.7）──

    def confirm(self, memory_id: str) -> dict | None:
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        self._store.update(memory_id, status="confirmed",
                           requires_confirmation=False)
        self._audit.add("memory.confirmed", object_type="memory",
                        object_id=memory_id,
                        detail={"content": m.get("content", "")[:80]})
        return self._store.get(memory_id)

    def update_content(self, memory_id: str, content: str) -> dict | None:
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        self._store.update(memory_id, content=content[:200])
        self._audit.add("memory.updated", object_type="memory",
                        object_id=memory_id,
                        detail={"old": m.get("content", "")[:80],
                                "new": content[:80]})
        return self._store.get(memory_id)

    def disable(self, memory_id: str) -> dict | None:
        m = self._store.get(memory_id)
        if not m or m["status"] == "deleted":
            return None
        self._store.update(memory_id, status="disabled")
        self._audit.add("memory.disabled", object_type="memory",
                        object_id=memory_id)
        return self._store.get(memory_id)

    def delete(self, memory_id: str) -> bool:
        """删除记忆（设计书 §8.3：软删除 + 审计；人格引用按动态渲染天然失效）。"""
        m = self._store.get(memory_id)
        if not m:
            return False
        ok = self._store.delete(memory_id)
        if ok:
            self._audit.add("memory.deleted", object_type="memory",
                            object_id=memory_id,
                            detail={"content": m.get("content", "")[:80]})
        return ok

    # ── 衰减与过期（设计书 §7.3）──

    def apply_decay(self) -> int:
        return self._store.mark_expired()

    def list_all(self, status: str | None = None, mtype: str | None = None,
                 limit: int = 200, offset: int = 0) -> list[dict]:
        return self._store.list_memories(status=status, mtype=mtype,
                                         limit=limit, offset=offset)

    def stats(self) -> dict:
        return self._store.stats()
