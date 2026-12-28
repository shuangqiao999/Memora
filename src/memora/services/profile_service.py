"""用户画像服务（v0.7.0）：聚合生成 → 二次过滤 → pending 候选 → 用户确认
→ active 注入 → 来源记忆变化自动失效（stale）。

核心原则（spec）：
- 只聚合「全局作用域 + 已确认 + 未过期 + 非敏感」记忆，绝不读原始聊天；
- AI 只提议：生成结果一律 pending，用户确认后才 active 注入；
- 每条画像必须带 source_memory_ids，无来源/来源失效的条目丢弃；
- 二次过滤：敏感词、诊断/人格标签、绝对化推断、超长一律丢弃；
  summary 命中黑名单则整次生成丢弃（生成失败不改 active）；
- 不推断人格/依恋类型/脆弱点；未成年人不生成画像；
- 无痕会话与不记忆模式不读不写画像；危机模板优先（编排在注入前已短路）；
- 当前消息优先于画像（注入说明中明示）。
"""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from datetime import datetime

from ..core import prompts
from ..core import rules as core_rules
from ..core.llm_client import LLMClient, LLMError
from ..core.source_selection import plan_selection, select_representatives
from ..storage.profile_store import (
    CATEGORY_NAMES,
    MAX_INJECTION_CHARS,
    MAX_ITEM_TEXT,
    MAX_SUMMARY,
    PROFILE_CATEGORIES,
    ProfileStore,
)

logger = logging.getLogger(__name__)

# 生成画像所需的最少「全局已确认非敏感」记忆条数（spec：≥ 5）
MIN_SOURCES = 5
# 单次喂给模型的来源记忆上限（控制 token）
MAX_PROMPT_SOURCES = 40
# 单次生成保留的画像条目上限（spec：≤ 10 条）
MAX_ITEMS = 10
# 摘要/条目二次过滤：绝对化推断句式（spec：禁止推断，只写可观察偏好）
_ABSOLUTE_RE = re.compile(
    r"你(就是|一定是|肯定是|本质是|本质就是|天生|这种人|这类人|就是那种)")
# 诊断/人格标签黑名单（spec：不做心理诊断/人格标签/依恋类型推断）
_LABEL_RE = re.compile(
    r"抑郁症|焦虑症|双相|强迫症|躁郁|精分|确诊|心理疾病|精神疾病|"
    r"人格障碍|依恋类型|回避型|焦虑型|安全型依恋|抑郁质|"
    r"人格类型|性格类型|人格标签|MBTI|INFJ|INFP|ENFP|INTJ|ENTP|ENFJ|"
    r"ISFJ|ISFP|ESFJ|ESFP|ISTJ|ISTP|ESTJ|ESTP", re.IGNORECASE)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _hits_blacklist(text: str) -> bool:
    """条目/摘要二次过滤：敏感类别 + 诊断/人格标签 + 绝对化推断。"""
    if core_rules.detect_sensitive(text or ""):
        return True
    if _LABEL_RE.search(text or ""):
        return True
    return bool(_ABSOLUTE_RE.search(text or ""))


class ProfileService:

    def __init__(
        self,
        store: ProfileStore,
        memory_store,
        audit_store,
        llm_factory: Callable[[], LLMClient | None],
        settings_store=None,
        job_store=None,
        persona_provider: Callable[[str | None], dict | None] | None = None,
        persona_id_provider: Callable[[], str] | None = None,
        llm_configured: Callable[[], bool] | None = None,
        vector_store=None,
    ) -> None:
        self._store = store
        self._memories = memory_store
        self._audit = audit_store
        self._llm = llm_factory
        self._settings = settings_store
        self._jobs = job_store
        # 人格档案提供器（v0.12.0 契约：接受可选 persona_id，None → 激活人格）
        self._persona = persona_provider
        # 激活人格提供器（v0.12.0）：未显式传 persona_id 时画像读写
        # 默认作用于激活人格（容器接线到 persona_catalog.is_active）
        self._persona_id_provider = persona_id_provider
        self._llm_configured = llm_configured
        self._vectors = vector_store

    def _pid(self, persona_id: str | None = None) -> str:
        """解析目标人格：显式参数优先；否则 provider 激活人格；兜底 'local'。"""
        if persona_id:
            return persona_id
        if self._persona_id_provider is not None:
            try:
                return self._persona_id_provider() or "local"
            except Exception:
                return "local"
        return "local"

    # ── 来源记忆（唯一数据源：全局 + 已确认 + 未过期 + 非敏感）──

    def _memory_on(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get("memory_enabled", True))
        except Exception:
            return True

    def _minor_flag(self, persona_id: str | None = None) -> bool:
        if self._persona is None:
            return False
        try:
            p = self._persona(self._pid(persona_id)) or {}
            return bool((p.get("persona") or p).get("safety", {})
                        .get("minor_flag"))
        except Exception:
            return False

    def collect_sources(self, persona_id: str | None = None) -> list[dict]:
        """可参与画像生成的记忆集合（不记忆模式下一律为空）。

        v0.12.0：只聚合目标人格归属的记忆——画像的来源校验与失效
        检查不跨人格（别的人格删记忆不会误伤本画像）。
        """
        if not self._memory_on():
            return []
        out = []
        for m in self._memories.active_confirmed(persona_id=self._pid(persona_id)):
            if m.get("scope") != "global":
                continue
            if m.get("sensitivity") == "sensitive":
                continue
            out.append(m)
        return out

    async def _select_sources(self, sources: list[dict]) -> list[dict]:
        """从候选记忆中挑出喂给模型的代表集（v0.11.1 远期方案）。

        数量 ≤ MAX_PROMPT_SOURCES 时原样返回；否则质量预筛 → 读向量 →
        MMR 多样性代表选择。重计算丢线程池（asyncio.to_thread），避免阻塞
        worker 事件循环；embedding 不可用时自动降级为质量排序（见
        core.source_selection）。
        """
        if len(sources) <= MAX_PROMPT_SOURCES:
            return sources
        now = datetime.now()
        pool, ranked = plan_selection(sources, MAX_PROMPT_SOURCES, now)
        vectors: dict[str, list[float]] = {}
        if self._vectors is not None:
            for m in pool:
                v = self._vectors.fetch_vector(m["id"])
                if v:
                    vectors[m["id"]] = v
        return await asyncio.to_thread(
            select_representatives, pool, vectors, ranked, MAX_PROMPT_SOURCES)

    # ── 手动生成入口（路由调用；worker 异步执行实际生成）──

    async def generate(self, persona_id: str | None = None) -> dict:
        """请求生成画像：前置检查 → 入队 profile_generate 任务。

        返回 {ok, job_id?, reason?, message?, have?, need?}。
        无任务队列（测试/降级）时就地同步执行。

        v0.12.0：目标人格入队时已捕获（默认激活人格）——入队后切换
        人格不影响生成目标，worker 按 payload 里的 persona_id 执行。
        """
        pid = self._pid(persona_id)
        if not self._memory_on():
            return {"ok": False, "reason": "memory_off",
                    "message": "当前处于不记忆模式，不能生成用户画像。"}
        if self._minor_flag(pid):
            return {"ok": False, "reason": "minor",
                    "message": "检测到可能未成年，不生成用户画像。"}
        if self._llm_configured is not None and not self._llm_configured():
            return {"ok": False, "reason": "llm_not_configured",
                    "message": "请先在「设置」中配置聊天模型服务。"}
        sources = self.collect_sources(pid)
        if len(sources) < MIN_SOURCES:
            # 记忆不足：已有画像行且未在生效/候选状态时标记 insufficient
            p = self._store.get(pid)
            if p and p.get("status") in ("off", "insufficient"):
                self._store.set_status(pid, "insufficient")
            return {"ok": False, "reason": "insufficient",
                    "have": len(sources), "need": MIN_SOURCES,
                    "message": f"记忆不足：至少需要 {MIN_SOURCES} 条已确认的"
                               f"非敏感全局记忆（当前 {len(sources)} 条）。"}
        if self._jobs is not None:
            if self._jobs.has_pending("profile_generate"):
                return {"ok": True, "job_id": "", "dedup": True,
                        "message": "画像生成任务已在排队，请稍候。"}
            job_id = self._jobs.enqueue("profile_generate",
                                        {"persona_id": pid})
            return {"ok": True, "job_id": job_id,
                    "message": "画像生成任务已入队。"}
        # 无任务队列：就地执行（测试与无 worker 场景）
        return await self.run_generate(pid)

    async def run_generate(self, persona_id: str | None = None) -> dict:
        """实际生成（worker 调用）：LLM 聚合 → 二次过滤 → 存 pending。

        任何失败路径都不触碰已有 active 画像（生成失败不改 active）。
        v0.12.0：生成目标人格由调用方（worker）从任务 payload 传入，
        缺省按激活人格解析。
        """
        pid = self._pid(persona_id)
        profile = self._store.get(pid)
        if not self._memory_on():
            return {"ok": False, "skipped": "memory_off"}
        if self._minor_flag(pid):
            return {"ok": False, "skipped": "minor"}
        sources = self.collect_sources(pid)
        if len(sources) < MIN_SOURCES:
            return {"ok": False, "skipped": "insufficient",
                    "have": len(sources)}
        client = self._llm()
        if client is None:
            return {"ok": False, "skipped": "llm_not_configured"}

        # ── 挑代表记忆（多样性选择，记忆多时不全量塞）→ 调模型（低温、固定 JSON schema）──
        selected = await self._select_sources(sources)
        lines = [f"[{m['id']}] {m.get('content', '')}" for m in selected]
        try:
            result = await client.chat_json(
                [{"role": "user",
                  "content": prompts.PROFILE_GENERATE_PROMPT.format(
                      memories="\n".join(lines))}],
                # 4000 而非 800：思考型模型内部推理耗预算，实测 800 下
                # 26 条记忆输出为空（bad_output 静默失败）；2000 实测产出完整
                # 但留给「输出被截断」的余量偏紧（截断的 JSON 无法走扩预算
                # 重试）；4000 上限、按用计费，给推理+完整输出都留足空间
                temperature=0.1, max_tokens=4000, scene="profile")
        except LLMError as e:
            # 交由任务系统记录失败并有界重试（瞬时故障自愈）
            raise RuntimeError(f"画像生成模型调用失败：{e}") from e

        # ── 解析 + 二次过滤 ──
        if not isinstance(result, dict):
            # 静默失败必须留痕（此前无任何日志，用户只见「生成没反应」）
            logger.warning("画像生成中止：模型输出不是 JSON 对象（type=%s，"
                           "长度=%d）——请检查模型服务与 token 预算",
                           type(result).__name__,
                           len(str(result)) if result is not None else 0)
            return {"ok": False, "reason": "bad_output"}
        summary = str(result.get("summary") or "").strip()
        raw_items = result.get("items")
        if not isinstance(raw_items, list):
            raw_items = []

        if summary and _hits_blacklist(summary):
            # summary 命中黑名单 → 整次生成丢弃（MVP：不自动重生成）
            logger.warning("画像生成被丢弃：summary 命中敏感/标签黑名单")
            return {"ok": False, "reason": "summary_filtered"}

        valid_ids = {m["id"] for m in sources}
        kept: list[dict] = []
        seen: set[str] = set()
        for it in raw_items[:MAX_ITEMS]:
            if not isinstance(it, dict):
                continue
            cat = it.get("category")
            if cat not in PROFILE_CATEGORIES:
                continue
            text = str(it.get("text") or "").strip()
            if not text or len(text) > MAX_ITEM_TEXT:
                continue  # 超长/空丢弃
            if _hits_blacklist(text):
                continue  # 敏感/诊断/人格标签/绝对化推断丢弃
            srcs = [str(s) for s in (it.get("source_memory_ids") or [])
                    if str(s) in valid_ids]
            if not srcs:
                continue  # 无来源丢弃
            if text in seen:
                continue
            seen.add(text)
            try:
                conf = float(it.get("confidence", 0.6))
            except (TypeError, ValueError):
                conf = 0.6
            kept.append({"category": cat, "text": text,
                         "source_memory_ids": srcs[:5],
                         "confidence": max(0.0, min(1.0, conf))})

        if not kept:
            # 静默失败必须留痕：候选全被二次过滤丢弃时给出数量线索
            logger.warning("画像生成中止：模型给出 %d 条候选，全部被二次"
                           "过滤丢弃（类别/长度/黑名单/来源校验）",
                           len(raw_items))
            return {"ok": False, "reason": "no_valid_items"}

        # ── 存候选（覆盖上一轮未确认候选；active 存在时只写候选区，
        #    不覆盖生效版——spec：自动/手动刷新只生成 pending 不覆盖 active）──
        if not profile:
            self._store.create(pid)
        # 清掉上一轮未确认的候选（新一轮生成取代旧候选）
        self._store.delete_by_status(pid, "candidate")
        for k in kept:
            self._store.insert_item(pid, k["category"], k["text"],
                                    source_memory_ids=k["source_memory_ids"],
                                    confidence=k["confidence"],
                                    status="candidate")
        cur = self._store.get(pid)
        if cur and cur.get("status") in ("active", "stale"):
            # 生效版在场：摘要进候选区（pending_summary），状态保持不动
            self._store.update(pid, pending_summary=summary[:MAX_SUMMARY],
                               generated_at=_now())
        else:
            self._store.update(pid, status="pending",
                               summary=summary[:MAX_SUMMARY],
                               pending_summary="",
                               generated_at=_now(), stale_at="")
        # 审计不写画像正文：只留条数与版本
        self._audit.add("profile.generated", object_type="user_profile",
                        object_id=pid, actor="system",
                        detail={"items": len(kept),
                                "sources": len(sources)})
        logger.info("用户画像候选已生成：%d 条（来源记忆 %d 条），待用户确认",
                    len(kept), len(sources))
        return {"ok": True, "pending_created": True, "items": len(kept)}

    # ── 用户确认：候选 → active（版本 +1，旧版归档）──

    def confirm(self, profile_id: str | None = None) -> dict | None:
        """确认画像候选使其生效注入。

        两种路径：
        - 无生效版（status=pending）：候选直接生效，版本 0→1；
        - 生效版在场（status=active/stale 且有候选）：旧版归档后换版，
          摘要取候选区 pending_summary（自动生成时不覆盖生效版摘要）。

        v0.12.0：profile_id 缺省按激活人格解析（画像按人格隔离）。
        """
        pid = self._pid(profile_id)
        p = self._store.get(pid)
        if not p or p["status"] not in ("pending", "active", "stale"):
            return None
        candidates = [i for i in self._store.list_items(pid)
                      if i["status"] == "candidate"]
        if not candidates:
            return None
        old_version = int(p.get("version") or 0)
        # 生效版在场：先把旧 active 分项归档（至少保留上一版），再清除
        if old_version >= 1:
            old_items = self._store.list_items(pid, status="active")
            if old_items:
                self._store.archive_version(
                    pid, old_version, p.get("summary", ""),
                    [{"category": i["category"], "text": i["text"],
                      "source_memory_ids": i["source_memory_ids"]}
                     for i in old_items],
                    operator="user", reason="被新画像版本取代")
            self._store.delete_by_status(pid, "active")
        promoted = self._store.promote_candidates(pid)
        if not promoted:
            return None
        new_version = old_version + 1
        # 候选区摘要优先（active 在场时生成只写 pending_summary）
        new_summary = (p.get("pending_summary") or p.get("summary") or "")
        self._store.update(pid, status="active", version=new_version,
                           summary=new_summary[:MAX_SUMMARY],
                           pending_summary="",
                           confirmed_at=_now(), stale_at="")
        self._audit.add("profile.confirmed", object_type="user_profile",
                        object_id=pid,
                        detail={"version": new_version, "items": promoted})
        logger.info("用户画像已确认生效：v%d（%d 条）", new_version, promoted)
        return self._store.get(pid)

    # ── 用户编辑（pending/active/stale 均可；标记 edited_by_user）──

    def update_profile(self, profile_id: str | None = None,
                       summary: str | None = None,
                       item_edits: list[dict] | None = None,
                       remove_ids: list[str] | None = None) -> dict | None:
        pid = self._pid(profile_id)
        p = self._store.get(pid)
        if not p or p["status"] not in ("pending", "active", "stale"):
            return None
        if summary is not None:
            summary = summary.strip()
            if len(summary) > MAX_SUMMARY:
                return None
            # 候选在场时编辑候选区摘要（不覆盖生效版）；否则编辑生效摘要
            has_candidates = any(i["status"] == "candidate"
                                 for i in self._store.list_items(pid))
            if has_candidates and p["status"] != "pending":
                self._store.update(pid, pending_summary=summary)
            else:
                self._store.update(pid, summary=summary)
        removed = 0
        for rid in (remove_ids or []):
            item = self._store.get_item(rid)
            if (item and item["profile_id"] == pid
                    and self._store.delete_item(rid)):
                removed += 1
        edited = 0
        for e in (item_edits or []):
            iid = str(e.get("id") or "")
            text = str(e.get("text") or "").strip()
            item = self._store.get_item(iid)
            if not item or item["profile_id"] != pid:
                continue
            if not text or len(text) > MAX_ITEM_TEXT:
                continue
            if self._store.update_item(iid, text=text):
                edited += 1
        self._store.update(pid, edited_by_user=True)
        self._audit.add("profile.updated", object_type="user_profile",
                        object_id=pid,
                        detail={"summary": summary is not None,
                                "items_edited": edited,
                                "items_removed": removed})
        return self._store.get(pid)

    # ── 关闭 / 删除 ──

    def disable(self, profile_id: str | None = None) -> dict | None:
        """关闭画像：停止注入（状态 off），数据保留可重新生成/确认。"""
        pid = self._pid(profile_id)
        p = self._store.get(pid)
        if not p:
            return None
        self._store.update(pid, status="off", disabled_at=_now())
        self._audit.add("profile.disabled", object_type="user_profile",
                        object_id=pid,
                        detail={"version": p.get("version", 0)})
        return self._store.get(pid)

    def delete(self, profile_id: str | None = None) -> bool:
        """删除画像：物理清空该人格的画像主行、分项与版本（不可恢复）。

        v0.12.0：只删目标人格（wipe_profile）——绝不影响其他人格的
        画像（原 wipe_all 全表误删即跨人格串数据的隐患）。
        """
        pid = self._pid(profile_id)
        p = self._store.get(pid)
        if not p:
            return False
        self._store.wipe_profile(pid)
        self._audit.add("profile.deleted", object_type="user_profile",
                        object_id=pid,
                        detail={"version": p.get("version", 0)})
        logger.info("用户画像已删除（含版本历史）")
        return True

    # ── 注入（编排调用：只取 active 且未失效；≤ 600 字）──

    def injection_text(self, persona_id: str | None = None) -> str:
        """目标人格的生效画像注入文本（v0.12.0：编排层传会话归属人格）。"""
        pid = self._pid(persona_id)
        p = self._store.get(pid)
        if not p or p["status"] != "active":
            return ""
        items = self._store.list_items(pid, status="active")
        if not items:
            return ""
        lines = ["【用户画像】（由用户确认，仅用于校准沟通方式）"]
        summary = (p.get("summary") or "").strip()
        if summary:
            lines.append(summary)
        for cat in PROFILE_CATEGORIES:
            texts = [i["text"] for i in items if i["category"] == cat]
            if texts:
                lines.append(f"{CATEGORY_NAMES[cat]}：" + "；".join(texts))
        text = "\n".join(lines)
        return text[:MAX_INJECTION_CHARS]

    # ── 来源记忆变化 → 自动失效（stale，停注入）──

    def on_memory_changed(self, persona_id: str | None = None) -> None:
        """记忆变更钩子（容器接线）：目标人格的 active 画像来源记忆被
        删除/禁用/改作用域/过期 → 立即标 stale 停注入，等用户重新生成。
        用户手动添加的分项（无来源）不受影响。

        v0.12.0：按人格检查——容器遍历人格目录逐个人格调用；别的人格
        的记忆变化不会误标本画像 stale（来源校验只看本人格记忆）。"""
        try:
            pid = self._pid(persona_id)
            p = self._store.get(pid)
            if not p or p["status"] != "active":
                return
            valid_ids = {m["id"] for m in self.collect_sources(pid)}
            broken = any(
                any(s not in valid_ids for s in i.get("source_memory_ids") or [])
                for i in self._store.list_items(pid, status="active"))
            if broken:
                self._store.update(p["id"], status="stale", stale_at=_now())
                self._audit.add("profile.staled", object_type="user_profile",
                                object_id=p["id"],
                                detail={"version": p.get("version", 0)})
                logger.info("用户画像已失效（来源记忆变化），停止注入")
        except Exception:
            logger.exception("画像失效检查失败（不影响主流程）")

    # ── 视图（GET /profile：画像 + 分项 + 来源追溯 + 可生成性）──

    def view(self, persona_id: str | None = None) -> dict:
        """画像视图（v0.12.0：按人格——缺省激活人格，路由/前端无需传参）。"""
        pid = self._pid(persona_id)
        p = self._store.get(pid)
        sources = self.collect_sources(pid)
        items = self._store.list_items(pid) if p else []
        # 来源追溯：把 source_memory_ids 解析为记忆快照（含已删除/禁用状态）
        for it in items:
            snaps = []
            for sid in it.get("source_memory_ids") or []:
                m = self._memories.get(sid)
                if m:
                    snaps.append({"id": sid,
                                  "content": m.get("content", ""),
                                  "status": m.get("status", "")})
                else:
                    snaps.append({"id": sid, "content": "",
                                  "status": "deleted"})
            it["sources"] = snaps
        can_generate = (self._memory_on() and not self._minor_flag(pid)
                        and len(sources) >= MIN_SOURCES)
        block_reason = ""
        if not self._memory_on():
            block_reason = "memory_off"
        elif self._minor_flag(pid):
            # v0.17.1：与 can_generate 同用目标人格的标记——此前无参调用
            # 取的是激活人格，view(persona_id=其他人格) 时两者自相矛盾
            block_reason = "minor"
        elif len(sources) < MIN_SOURCES:
            block_reason = "insufficient"
        return {
            "profile": p,
            "items": items,
            "source_count": len(sources),
            "min_sources": MIN_SOURCES,
            "can_generate": can_generate,
            "block_reason": block_reason,
        }
