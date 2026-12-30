"""人格服务（设计书 §5.4 / §7）：人格文件、编译、版本、回滚、锁定、AI 提议。

更新机制遵循「AI 提议、用户确认」（设计书 §2-3）：
- 低影响（记忆摘要）：系统自动更新，写入版本历史，用户可见；
- 中/高影响（风格、边界）：只生成提议（pending），用户在人格卡确认；
- 用户锁定字段：任何自动更新不得触碰。
"""
from __future__ import annotations

import copy
import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..config import config
from ..core import prompts
from ..core.llm_client import LLMClient, LLMError
from ..storage.persona_store import (
    PERSONA_SECTIONS,
    PersonaStore,
    apply_patch,
    compute_diff,
    get_by_path,
)
from .intimacy_service import level_for

logger = logging.getLogger(__name__)

# ── 人格补丁叶字段校验（v0.17.6 A-M1：从 routes 下沉到服务层，单一维护点）──
# 设计书 §7.1 schema 的 API 边界校验。这些字段被提示词编译与各后台流程消费
# ——脏值（如 humor_level="high"）一旦落库会污染后续每一轮聊天且跨重启持久。
# 所有写路径（PATCH /persona、AI 提议采纳）统一经 validate_persona_patch，
# 绝不让非法数据进入存储。兼容两种补丁格式：点号叶键与节级嵌套字典。
_PERSONA_LEAF_TYPES: dict[str, tuple] = {
    "stable_traits.ai_name": (str,),
    "stable_traits.address_style": (str,),
    "stable_traits.tone": (str,),
    "stable_traits.humor_level": (int,),
    "stable_traits.directness": (int,),
    "stable_traits.empathy_style": (str,),
    "user_preferences.preferred_name": (str,),
    "user_preferences.disliked_topics": (list,),
    "user_preferences.preferred_response_length": (str,),
    "user_preferences.advice_preference": (str,),
    "memory_summary.key_facts": (list,),
    "memory_summary.recent_events": (list,),
    "memory_summary.active_concerns": (list,),
    "boundaries.forbidden_topics": (list,),
    "boundaries.no_memory_topics": (list,),
    "boundaries.crisis_policy": (str,),
    "safety.minor_flag": (bool,),
    "safety.vulnerability_flag": (bool,),
    "safety.dependency_risk": (str,),
    "style_rules.do": (list,),
    "style_rules.dont": (list,),
    "style_rules.fallback_phrases": (list,),
    "source_refs.memory_ids": (list,),
    "source_refs.message_ids": (list,),
}
# apply_patch 忽略的系统字段（校验同样放行，保持行为一致）
_PERSONA_SYSTEM_KEYS = frozenset(
    ("version", "persona_id", "user_id", "updated_at"))

# no_memory_topics 元素限制（v0.17.6 A-M3）：元素必须为非空 str 且单项限长。
# 元素为 int/dict 时消费点会抛 TypeError——人格编译的「、".join(no_mem)」与
# 记忆抽取的话题过滤「t in content」——全站聊天瘫痪。三个写入口
# （PATCH /settings、PATCH /persona、备份导入）统一用本校验。
TOPIC_MAX_LEN = 50


def is_valid_topic_list(value: Any) -> bool:
    """话题列表是否合法：list 且全元素为非空 str、单项 ≤ TOPIC_MAX_LEN。"""
    return isinstance(value, list) and all(
        isinstance(t, str) and bool(t.strip()) and len(t) <= TOPIC_MAX_LEN
        for t in value)


def _check_topic_list(path: str, value: Any) -> None:
    if not is_valid_topic_list(value):
        raise ValueError(
            f"人格字段 {path} 的元素须为非空字符串"
            f"（单项 ≤ {TOPIC_MAX_LEN} 字）")


def _check_persona_leaf(path: str, value: Any, expected: tuple) -> None:
    if expected == (int,):
        # bool 是 int 的子类，显式拒绝（True 不是合法的幽默等级）
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"人格字段 {path} 应为整数")
        return
    if expected == (list,):
        if not isinstance(value, list):
            raise ValueError(f"人格字段 {path} 应为列表")
        return
    if not isinstance(value, expected):
        raise ValueError(
            f"人格字段 {path} 类型不符：应为 {expected[0].__name__}")


def validate_persona_patch(patch: dict[str, Any]) -> None:
    """校验人格补丁的键与值类型；非法抛 ValueError（路由层转 400）。

    v0.17.6（A-M1）：从 routes 下沉——提议采纳路径同样必须过此校验，
    否则绕过 API 边界的脏值可经 apply_patch 任意点号路径落库。
    v0.17.6（A-M3）：boundaries.no_memory_topics 追加元素级校验。
    """
    for key, value in patch.items():
        if key in _PERSONA_SYSTEM_KEYS:
            continue
        if "." in key:
            expected = _PERSONA_LEAF_TYPES.get(key)
            if expected is None:
                raise ValueError(f"未知的人格字段：{key}")
            _check_persona_leaf(key, value, expected)
            if key == "boundaries.no_memory_topics":
                _check_topic_list(key, value)
        elif isinstance(value, dict):
            for leaf, v in value.items():
                path = f"{key}.{leaf}"
                expected = _PERSONA_LEAF_TYPES.get(path)
                if expected is None:
                    raise ValueError(f"未知的人格字段：{path}")
                _check_persona_leaf(path, v, expected)
                if path == "boundaries.no_memory_topics":
                    _check_topic_list(path, v)
        else:
            raise ValueError(f"非法的人格补丁：{key} 应为对象或点号字段")


_TONE_MAP = {"warm": "温暖", "calm": "沉稳", "playful": "活泼", "concise": "简洁"}
_WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_EMPATHY_MAP = {"validating": "先验证情绪再回应", "practical": "偏重实际建议",
                "balanced": "情绪与实际建议平衡"}
_LENGTH_MAP = {"short": "简短（2-4 句）", "medium": "适中（一段左右）",
               "long": "详细（可分段）"}
_ADVICE_MAP = {"listen_first": "先倾听，用户明确要建议时才给建议",
               "advice_when_asked": "用户询问时给建议，不主动说教"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def default_persona() -> dict:
    """人格文件 v1 默认模板（设计书 §7.1 schema，中文化默认值）。"""
    return {
        "persona_id": "local-default",
        "user_id": "local",
        "version": 1,
        "status": "active",
        "updated_at": _now(),
        "stable_traits": {
            "ai_name": "小忆",
            "address_style": "亲切自然",
            "tone": "warm",
            "humor_level": 2,
            "directness": 2,
            "empathy_style": "balanced",
        },
        "user_preferences": {
            "preferred_name": "",
            "disliked_topics": [],
            "preferred_response_length": "medium",
            "advice_preference": "listen_first",
        },
        "memory_summary": {
            "key_facts": [],
            "recent_events": [],
            "active_concerns": [],
        },
        "boundaries": {
            "forbidden_topics": [],
            "no_memory_topics": [],
            "crisis_policy": "standard",
        },
        "safety": {
            "minor_flag": False,
            "vulnerability_flag": False,
            "dependency_risk": "low",
        },
        "style_rules": {
            "do": ["先共情，再回应内容", "使用用户喜欢的称呼",
                   "像朋友一样自然对话，不用列表说教"],
            "dont": ["不编造用户信息", "不承诺绝对保密",
                     "不使用「只有我懂你」类排他话术", "不进行医疗诊断"],
            "fallback_phrases": [],
        },
        "source_refs": {"memory_ids": [], "message_ids": []},
    }


class PersonaService:

    def __init__(
        self,
        store: PersonaStore,
        audit_store,
        llm_factory: Callable[[], LLMClient | None],
        safety_service=None,
        intimacy_provider: Callable[[], dict | None] | None = None,
        on_identity_deleted: Callable[[str], None] | None = None,
    ) -> None:
        self._store = store
        self._audit = audit_store
        self._llm = llm_factory
        self._safety = safety_service
        # 自动亲密度提供器（返回最新评估行或 None）——取代原手动
        # relationship_state：关系语气由 LLM 按聊天内容评估的亲密度驱动
        self._intimacy = intimacy_provider
        # 人格级联删除钩子（v0.12.0）：删除人格时物理清除其记忆/向量/
        # 图谱边/会话/亲密度/画像（容器接线；钩子先于人格文件删除执行，
        # 中途失败可安全重试——人格文件最后删，删失败不丢关联数据）
        self._on_identity_deleted = on_identity_deleted

    def _uid(self, user_id: str | None) -> str:
        """v0.9.0 多人格：未显式指定时解析为当前激活人格 ID。"""
        return user_id or self._store.get_active_id()

    # ── 读取与初始化 ──

    def get_or_create(self, user_id: str | None = None) -> dict:
        user_id = self._uid(user_id)
        profile = self._store.get_profile(user_id)
        if profile:
            return profile
        persona = default_persona()
        self._store.save_profile(persona, user_id=user_id)
        self._store.add_version(persona, [], "初始人格文件",
                                operator="system", user_id=user_id)
        return {"user_id": user_id, "persona": persona, "version": 1,
                "locked_fields": [], "pending": []}

    # ── 人格编译（设计书 §7.4 编译顺序）──

    def compile_system_prompt(
        self,
        persona: dict,
        memories: list[dict] | None = None,
        session_summary: str = "",
        safety=None,
        emotion: str = "",
        user_profile: str = "",
        intimacy_row: dict | None = None,
        recent_topics: list[dict] | None = None,
        now: datetime | None = None,
    ) -> str:
        st = persona.get("stable_traits", {}) or {}
        up = persona.get("user_preferences", {}) or {}
        bd = persona.get("boundaries", {}) or {}
        sf = persona.get("safety", {}) or {}
        sr = persona.get("style_rules", {}) or {}
        ai_name = st.get("ai_name") or "小忆"

        parts: list[str] = []

        # 1. 安全策略与危机策略（最高优先级）
        parts.append(prompts.SAFETY_HEADER.format(ai_name=ai_name))
        if (sf.get("minor_flag") or (safety and safety.is_minor)) and self._safety:
            parts.append(self._safety.minor_guard_prompt())
        if (sf.get("dependency_risk") in ("medium", "high")
                or (safety and safety.is_dependency)) and self._safety:
            parts.append(self._safety.dependency_guard_prompt())
        if safety and safety.is_crisis and safety.level != "crisis_high" and self._safety:
            parts.append(self._safety.crisis_guard_prompt())

        # 1b. 时间感知（v0.17.4）：LLM 自身没有时钟，不注入就会在白天问候时
        #     幻觉出「这么晚还没睡」。每轮编译注入本机当前日期/星期/时刻
        #     （compile 随请求调用，时间始终新鲜，无缓存）；回复中是否提及
        #     日期时间视语境而定，由 TIME_USAGE_RULES 约束、不强制。
        now = now or datetime.now()
        parts.append("\n".join([
            f"【当前时间】{now.year}年{now.month}月{now.day}日 "
            f"{_WEEKDAY_CN[now.weekday()]} {now.hour:02d}:{now.minute:02d}"
            "（来自用户本机时钟）",
            prompts.TIME_USAGE_RULES,
        ]))

        # 2. 用户当前情境（会话摘要 + 情绪基线）
        situ = ["【当前情境】"]
        if session_summary:
            situ.append(f"近期对话摘要：{session_summary}")
        if emotion:
            situ.append(f"用户近期情绪基调：{emotion}")
        if up.get("preferred_name"):
            situ.append(f"你正在与「{up['preferred_name']}」对话。")
        if len(situ) > 1:
            parts.append("\n".join(situ))

        # 3. 人格稳定特质
        humor = int(st.get("humor_level", 2))
        direct = int(st.get("directness", 2))
        traits = [
            "【你的人格设定】",
            f"你的名字是「{ai_name}」，说话风格：{_TONE_MAP.get(st.get('tone'), '温暖')}。",
            f"幽默程度 {humor}/5（{'较少开玩笑，认真为主' if humor <= 2 else '适度幽默' if humor <= 4 else '经常轻松打趣'}）。",
            f"直接程度 {direct}/5（{'委婉含蓄' if direct <= 2 else '温和直接' if direct <= 4 else '直接坦率'}）。",
            f"共情方式：{_EMPATHY_MAP.get(st.get('empathy_style'), '情绪与实际建议平衡')}。",
        ]
        parts.append("\n".join(traits))

        # 4. 回复风格规则
        do_list = sr.get("do") or []
        dont_list = sr.get("dont") or []
        style = ["【回复风格】"]
        style.append(f"回复长度：{_LENGTH_MAP.get(up.get('preferred_response_length'), '适中（一段左右）')}。")
        style.append(f"建议策略：{_ADVICE_MAP.get(up.get('advice_preference'), '先倾听')}。")
        if do_list:
            style.append("要做：" + "；".join(do_list))
        if dont_list:
            style.append("不要做：" + "；".join(dont_list))
        parts.append("\n".join(style))

        # 5. 相关记忆卡片（只注入与当前对话相关的记忆）
        if memories:
            lines = [prompts.MEMORY_INJECTION_NOTE, "相关记忆卡片："]
            type_cn = {"fact": "事实", "preference": "偏好", "event": "事件",
                       "emotion": "情绪", "relationship": "关系", "boundary": "边界"}
            for m in memories:
                tcn = type_cn.get(m.get("type"), "事实")
                conf = m.get("confidence", 0)
                sens = "，敏感信息" if m.get("sensitivity") == "sensitive" else ""
                lines.append(
                    f"- [{tcn}{sens}｜置信度 {conf:.1f}] {m.get('content', '')}")
            parts.append("\n".join(lines))

        # 5b. 用户画像（v0.7.0：用户确认的画像，仅校准沟通方式；
        #     位于安全策略/危机护栏之后——危机模板优先；当前消息优先于画像）
        if user_profile and user_profile.strip():
            parts.append("\n".join(
                [prompts.PROFILE_INJECTION_NOTE, user_profile.strip()]))

        # 5c. 最近聊过的话题（v0.16.0 话题连续性：近 7 天其他活跃会话的
        #     摘要片段，仅作自然衔接参考；不主动罗列、不生硬提起）
        if recent_topics:
            topic_lines = ["【最近聊过的话题】（供衔接参考）"]
            for t in recent_topics:
                title = (t.get("title") or "").strip() or "之前的对话"
                topic_lines.append(f"- 「{title}」：{t.get('summary', '')}")
            topic_lines.append(
                "只有当用户自然提及相关内容时，才顺着这些话题自然接话；"
                "不要主动罗列或生硬提起。")
            parts.append("\n".join(topic_lines))

        # 6. 当前关系状态（来自自动亲密度评估，取代原手动 relationship_state；
        #    v0.12.0：编排层传入会话归属人格的最新评估行，关系语气不跨人格）
        parts.append(self._intimacy_line(intimacy_row))

        # 7. 禁止事项与边界
        # v0.17.6（A-M3）：防御性过滤非 str 元素——历史脏数据（写入口校验
        # 落地前落库的 int/dict 元素）不得让提示词编译抛 TypeError 瘫掉聊天
        boundary_lines = ["【边界】"]
        forbidden = [t for t in (bd.get("forbidden_topics") or [])
                     if isinstance(t, str)]
        if forbidden:
            boundary_lines.append("绝不主动提及或深挖这些话题：" + "、".join(forbidden))
        no_mem = [t for t in (bd.get("no_memory_topics") or [])
                  if isinstance(t, str)]
        if no_mem:
            boundary_lines.append("这些话题不要记入长期记忆：" + "、".join(no_mem))
        if bd.get("crisis_policy") == "strict":
            boundary_lines.append("危机策略为严格模式：出现危机信号一律模板优先。")
        boundary_lines.append("用户没有问就不要给建议；用户想停就温和告别，不挽留纠缠。")
        parts.append("\n".join(boundary_lines))

        # 8. 输出格式要求
        parts.append(prompts.OUTPUT_RULES.format(
            response_length=_LENGTH_MAP.get(
                up.get("preferred_response_length"), "适中")))

        return "\n\n".join(parts)

    def _intimacy_line(self, row: dict | None = None) -> str:
        """把自动亲密度评估编译进系统提示词（取代原手动关系状态）。

        row 为 None 时回退 intimacy_provider（激活人格的最新评估）。
        从未评估时给出中性的初识语气；有评估时按分值分档给出
        语气指引——高分自然亲近，低分/负分保持温和分寸、给足空间，
        始终不刻意推进、不黏人、不操控。
        """
        if row is None and self._intimacy is not None:
            try:
                row = self._intimacy()
            except Exception:
                row = None
        if not row or row.get("score") is None:
            return ("【当前关系】你们还在相互熟悉的阶段，保持自然、温和，"
                    "不刻意套近乎，也不推进关系。")
        try:
            score = int(row.get("score"))
        except (TypeError, ValueError):
            score = 0
        score = max(-100, min(100, score))
        level = row.get("level") or level_for(score)
        if score >= 30:
            guide = "可以自然亲近、分享日常，体现默契与关心。"
        elif score >= 10:
            guide = "友好融洽，保持温暖但不越界。"
        elif score >= -9:
            guide = "以自然交流为主，温暖而不过分亲密。"
        elif score >= -30:
            guide = "用户略显疏离或敷衍：保持耐心温和，不追问、不施压，给足空间。"
        else:
            guide = "用户明显疏远或抗拒：保持尊重与分寸，减少主动靠近，留白等待。"
        sign = "+" if score > 0 else ""
        return (f"【当前关系】亲密度 {sign}{score}（{level}）。{guide}"
                "关系随信任自然发展，不要刻意推进或黏人。")

    # ── 用户编辑 / 锁定 / 回滚 ──

    def update_by_user(self, patch: dict, user_id: str | None = None,
                       reason: str = "用户手动编辑") -> dict:
        user_id = self._uid(user_id)
        profile = self.get_or_create(user_id)
        persona = copy.deepcopy(profile["persona"])
        old_persona = copy.deepcopy(persona)
        locked = set(profile.get("locked_fields") or [])

        # 锁定字段保护（设计书 §5.4：用户锁定字段不得自动修改；
        # 手动编辑同样跳过锁定节，除非补丁显式带 __force__ 标记）
        effective: dict[str, Any] = {}
        for key, value in patch.items():
            top = key.split(".")[0]
            if top in locked and "__force__" not in (value if isinstance(value, dict) else {}):
                logger.info("跳过锁定字段：%s", key)
                continue
            # v0.17.1：__force__ 只是「允许写锁定字段」的放行标记，放行后
            # 剥离再交给 apply_patch——否则它会随补丁持久化进人格文件，
            # 进入版本 diff 与备份导出（只写入、永不消费的残留键）。
            if isinstance(value, dict) and "__force__" in value:
                value = {k: v for k, v in value.items() if k != "__force__"}
            effective[key] = value
        new_persona = apply_patch(persona, effective)
        new_persona["version"] = int(old_persona.get("version", 1)) + 1
        new_persona["updated_at"] = _now()

        diff = compute_diff(old_persona, new_persona)
        self._store.save_profile(new_persona, user_id=user_id,
                                 locked_fields=profile.get("locked_fields"),
                                 pending=profile.get("pending"))
        self._store.add_version(new_persona, diff, reason, operator="user",
                                user_id=user_id)
        self._audit.add("persona.updated", object_type="persona",
                        object_id=user_id,
                        detail={"reason": reason, "changes": len(diff)})
        return {"persona": new_persona, "version": new_persona["version"],
                "diff": diff}

    def set_locks(self, fields: list[str], user_id: str | None = None) -> dict:
        user_id = self._uid(user_id)
        profile = self.get_or_create(user_id)
        self._store.save_profile(profile["persona"], user_id=user_id,
                                 locked_fields=fields,
                                 pending=profile.get("pending"))
        self._audit.add("persona.updated", object_type="persona",
                        object_id=user_id,
                        detail={"reason": "更新锁定字段", "locked": fields})
        return {"locked_fields": fields}

    def rollback(self, version_id: str, user_id: str | None = None) -> dict:
        user_id = self._uid(user_id)
        version = self._store.get_version(version_id)
        if not version or version.get("user_id", user_id) != user_id:
            raise ValueError("版本不存在")
        import json as _json
        old_persona = _json.loads(version["persona_json"])
        profile = self.get_or_create(user_id)
        current = profile["persona"]
        restored = copy.deepcopy(old_persona)
        restored["version"] = int(current.get("version", 1)) + 1
        restored["updated_at"] = _now()
        diff = compute_diff(current, restored)
        self._store.save_profile(restored, user_id=user_id,
                                 locked_fields=profile.get("locked_fields"),
                                 pending=profile.get("pending"))
        self._store.add_version(
            restored, diff,
            f"回滚至版本 {old_persona.get('version')}",
            operator="user", user_id=user_id)
        self._audit.add("persona.rolled_back", object_type="persona",
                        object_id=user_id,
                        detail={"to_version": old_persona.get("version")})
        return {"persona": restored, "diff": diff}

    def list_versions(self, user_id: str | None = None) -> list[dict]:
        return self._store.list_versions(self._uid(user_id))

    # ── 安全标记（系统写入，不算人格变更）──

    def set_safety_flags(self, *, minor: bool | None = None,
                         dependency_risk: str | None = None,
                         user_id: str | None = None) -> None:
        user_id = self._uid(user_id)
        profile = self.get_or_create(user_id)
        persona = profile["persona"]
        changed = False
        sf = persona.setdefault("safety", {})
        if minor is not None and sf.get("minor_flag") != minor:
            sf["minor_flag"] = minor
            changed = True
        if dependency_risk and sf.get("dependency_risk") != dependency_risk:
            sf["dependency_risk"] = dependency_risk
            persona.setdefault("boundaries", {})["crisis_policy"] = (
                "strict" if dependency_risk == "high" else
                persona.get("boundaries", {}).get("crisis_policy", "standard"))
            changed = True
        if changed:
            persona["updated_at"] = _now()
            self._store.save_profile(persona, user_id=user_id,
                                     locked_fields=profile.get("locked_fields"),
                                     pending=profile.get("pending"))

    # ── 记忆摘要自动刷新（低影响，设计书 §7.2-4）──

    def refresh_memory_summary(self, confirmed_memories: list[dict],
                               user_id: str | None = None) -> bool:
        """用最新已确认记忆刷新 memory_summary 节；有变化才写版本。"""
        user_id = self._uid(user_id)
        profile = self.get_or_create(user_id)
        persona = profile["persona"]
        old = copy.deepcopy(persona)

        def _pick(mtype: str, n: int) -> list[str]:
            items = [m for m in confirmed_memories if m.get("type") == mtype]
            items.sort(key=lambda m: (-m.get("confidence", 0),
                                      m.get("created_at", "")))
            return [m.get("content", "") for m in items[:n]]

        summary = {
            "key_facts": _pick("fact", 5),
            "recent_events": _pick("event", 3),
            "active_concerns": _pick("emotion", 3),
        }
        if persona.get("memory_summary") == summary:
            return False
        # 锁定 memory_summary 节时跳过
        if "memory_summary" in (profile.get("locked_fields") or []):
            return False
        persona["memory_summary"] = summary
        persona["version"] = int(old.get("version", 1)) + 1
        persona["updated_at"] = _now()
        diff = compute_diff(old, persona)
        self._store.save_profile(persona, user_id=user_id,
                                 locked_fields=profile.get("locked_fields"),
                                 pending=profile.get("pending"))
        self._store.add_version(persona, diff, "记忆摘要自动更新",
                                operator="system", user_id=user_id)
        return True

    # ── AI 提议（中/高影响更新，设计书 §7.2）──

    async def suggest_updates(self, new_memories: list[dict],
                              user_id: str | None = None) -> list[dict]:
        """根据新增记忆生成人格更新提议（仅提议，不自动生效）。"""
        user_id = self._uid(user_id)
        try:
            if not config.persona_llm_suggest:
                return []
        except Exception:
            pass
        client = self._llm()
        if client is None or not new_memories:
            return []
        import json as _json
        profile = self.get_or_create(user_id)
        persona = profile["persona"]
        slim_memories = [
            {"type": m.get("type"), "content": m.get("content"),
             "confidence": m.get("confidence")}
            for m in new_memories[:8]
        ]
        try:
            result = await client.chat_json(
                [{"role": "user", "content": prompts.PERSONA_SUGGEST_PROMPT.format(
                    persona_json=_json.dumps(
                        {k: persona.get(k) for k in
                         ("stable_traits", "user_preferences", "boundaries")},
                        ensure_ascii=False),
                    memories_json=_json.dumps(slim_memories, ensure_ascii=False))}],
                temperature=0.1, max_tokens=1024, scene="persona")
        except LLMError as e:
            logger.warning("人格提议生成失败：%s", e)
            return []
        except Exception:
            logger.exception("人格提议生成异常")
            return []

        suggestions = result.get("suggestions", []) if isinstance(result, dict) else []
        # v0.17.2（M1）：LLM 调用返回后重新读取最新档案。await 窗口内用户
        # 可能经 PATCH /persona 编辑了人格、或采纳/拒绝了提议；save_profile
        # 是全量 UPSERT，用调用前的过期快照写回会把这些改动静默回滚
        # （persona 退回旧版本、已采纳的提议复活）。重读与落盘之间无 await，
        # 单事件循环下安全。
        profile = self.get_or_create(user_id)
        persona = profile["persona"]
        existing_pending = profile.get("pending") or []
        existing_keys = {(s.get("field"), str(s.get("value")))
                         for s in existing_pending}
        # 锁定节不提议：采纳时 update_by_user 会按锁定保护静默跳过，
        # 提示「已采纳」却毫无效果，误导用户（v0.17.0 修复）
        locked_sections = set(profile.get("locked_fields") or [])
        added = []
        for s in suggestions:
            if not isinstance(s, dict):
                continue
            field_path = str(s.get("field", "")).strip()
            value = s.get("value")
            if not field_path or value is None:
                continue
            # 只接受已知人格节的提议（防止模型臆造已移除或不存在的节，
            # 如旧版的 relationship_state）
            top = field_path.split(".")[0]
            if top not in PERSONA_SECTIONS:
                continue
            # v0.17.6（A-M1）：生成侧按叶字段白名单 + 值类型过滤——脏提议
            # （未知字段/类型不符/no_memory_topics 非法元素）在生成源头拦截，
            # 不等采纳时才暴露（采纳侧另有校验兜底，双保险）
            try:
                validate_persona_patch({field_path: value})
            except ValueError:
                continue
            if top in locked_sections:
                continue
            if get_by_path(persona, field_path) == value:
                continue  # 与当前值相同，无需提议
            if (field_path, str(value)) in existing_keys:
                continue
            sug = {
                "id": uuid.uuid4().hex[:12],
                "field": field_path,
                "value": value,
                "reason": str(s.get("reason", ""))[:120],
                "impact": s.get("impact", "medium")
                if s.get("impact") in ("low", "medium", "high") else "medium",
                "created_at": _now(),
                "status": "pending",
            }
            existing_pending.append(sug)
            existing_keys.add((field_path, str(value)))
            added.append(sug)
        if added:
            self._store.save_profile(persona, user_id=user_id,
                                     locked_fields=profile.get("locked_fields"),
                                     pending=existing_pending)
            logger.info("生成 %d 条人格更新提议", len(added))
        return added

    def approve_suggestion(self, suggestion_id: str,
                           user_id: str | None = None) -> dict | None:
        user_id = self._uid(user_id)
        profile = self.get_or_create(user_id)
        pending = profile.get("pending") or []
        sug = next((s for s in pending if s.get("id") == suggestion_id), None)
        if not sug:
            return None
        # v0.17.6（A-M1）：采纳前校验——提议由 LLM 生成，历史脏提议（或经
        # 生成侧过滤前落库的残留）若 field/value 非法，会经 apply_patch 的
        # 任意点号路径写入存储，消费点（如 compile 的「、".join(no_memory_topics)」）
        # 随即每轮聊天必崩。非法即拒绝采纳：提议移出待确认、审计记录拒绝
        # 原因，并抛 ValueError 由路由层转 400（用户可见、可重试/忽略）。
        try:
            validate_persona_patch(
                {str(sug.get("field", "")): sug.get("value")})
        except ValueError as e:
            new_pending = [s for s in pending
                           if s.get("id") != suggestion_id]
            self._store.save_profile(profile["persona"], user_id=user_id,
                                     locked_fields=profile.get("locked_fields"),
                                     pending=new_pending)
            self._audit.add("persona.suggestion_invalid",
                            object_type="persona", object_id=suggestion_id,
                            detail={"field": sug.get("field"),
                                    "reason": str(e)[:200]})
            logger.warning("拒绝采纳非法人格提议 %s：%s", suggestion_id, e)
            raise ValueError(f"提议数据非法，已拒绝采纳：{e}") from e
        patch = {sug["field"]: sug["value"]}
        result = self.update_by_user(
            patch, user_id=user_id,
            reason=f"采纳人格提议：{sug.get('reason', '')[:60]}")
        # update_by_user 已保存 persona；这里再清掉该提议
        profile2 = self.get_or_create(user_id)
        new_pending = [s for s in (profile2.get("pending") or [])
                       if s.get("id") != suggestion_id]
        self._store.save_profile(profile2["persona"], user_id=user_id,
                                 locked_fields=profile2.get("locked_fields"),
                                 pending=new_pending)
        self._audit.add("persona.suggestion_approved", object_type="persona",
                        object_id=suggestion_id,
                        detail={"field": sug.get("field")})
        return result

    def reject_suggestion(self, suggestion_id: str,
                          user_id: str | None = None) -> bool:
        user_id = self._uid(user_id)
        profile = self.get_or_create(user_id)
        pending = profile.get("pending") or []
        new_pending = [s for s in pending if s.get("id") != suggestion_id]
        if len(new_pending) == len(pending):
            return False
        self._store.save_profile(profile["persona"], user_id=user_id,
                                 locked_fields=profile.get("locked_fields"),
                                 pending=new_pending)
        self._audit.add("persona.suggestion_rejected", object_type="persona",
                        object_id=suggestion_id)
        return True

    # ── 多人格管理（v0.9.0）：目录 + 切换 + 增删改 ──

    MAX_PERSONAS = 8

    def list_identities(self) -> list[dict]:
        """全部人格目录（激活在前），附待确认提议数。"""
        return self._store.list_catalog()

    def get_active_identity(self) -> dict:
        """当前激活人格的目录信息（id/name）。"""
        pid = self._store.get_active_id()
        for it in self._store.list_catalog():
            if it["persona_id"] == pid:
                return {"id": pid, "name": it.get("name", ""),
                        "pending_count": it.get("pending_count", 0)}
        return {"id": pid, "name": "默认人格", "pending_count": 0}

    def create_identity(self, name: str) -> dict:
        """新建人格（默认模板）并立即激活；返回新人格的档案视图。"""
        name = (name or "").strip()[:24] or "新人格"
        if self._store.count_catalog() >= self.MAX_PERSONAS:
            raise ValueError(f"最多支持 {self.MAX_PERSONAS} 个人格")
        pid = uuid.uuid4().hex[:16]
        persona = default_persona()
        persona["persona_id"] = pid
        persona["version"] = 1
        self._store.save_profile(persona, user_id=pid)
        self._store.add_version(persona, [], "初始人格文件",
                                operator="user", user_id=pid)
        self._store.add_catalog_entry(pid, name)
        self._store.set_active(pid)
        self._audit.add("persona.identity_created", object_type="persona",
                        object_id=pid, detail={"name": name})
        return self.get_or_create(pid)

    def rename_identity(self, persona_id: str, name: str) -> bool:
        name = (name or "").strip()[:24]
        if not name:
            return False
        ok = self._store.rename_catalog_entry(persona_id, name)
        if ok:
            self._audit.add("persona.identity_renamed", object_type="persona",
                            object_id=persona_id, detail={"name": name})
        return ok

    def export_card(self, persona_id: str) -> dict:
        """导出单个人格卡（v0.15.0）：换机/分享用，纯本机文件。

        只含人格本身：目录名称 + 人格档案 + 锁定字段；不含聊天记录、
        记忆、版本历史与待确认提议（完整数据备份见隐私中心 /data/export）。
        注意：人格档案含用户偏好与记忆摘要，分享前请留意内容。
        """
        catalog = {it["persona_id"]: it for it in self._store.list_catalog()}
        if persona_id not in catalog:
            raise ValueError("人格不存在")
        prof = self._store.get_profile(persona_id)
        if not prof or not prof.get("persona"):
            raise ValueError("人格档案不存在")
        return {
            "format": "memora-persona-card",
            "version": 1,
            "app": "Memora",
            "exported_at": _now(),
            "persona_id": persona_id,
            "name": str(catalog[persona_id].get("name") or ""),
            "persona": copy.deepcopy(prof["persona"]),
            "locked_fields": list(prof.get("locked_fields") or []),
        }

    def import_card(self, card: Any) -> dict:
        """导入人格卡（v0.15.0）：一律建为新人格，绝不覆盖现有。

        复用备份导入路径（import_identities，新 ID、不动现有数据）；
        导入不改变当前激活人格（导入后可在人格页手动切换）。名称与
        现有人格重复时自动加「（导入）」后缀。返回新人格的目录条目。
        """
        if not isinstance(card, dict):
            raise ValueError("人格卡数据无效")
        if card.get("format") != "memora-persona-card":
            raise ValueError("这不是 Memora 人格卡文件")
        persona = card.get("persona")
        if not isinstance(persona, dict) or not persona:
            raise ValueError("人格卡缺少人格档案")
        if self._store.count_catalog() >= self.MAX_PERSONAS:
            raise ValueError(f"最多支持 {self.MAX_PERSONAS} 个人格")
        prev_active = self._store.get_active_id()
        name = str(card.get("name") or "").strip()[:24] or "导入的人格"
        existing = {str(it.get("name") or "")
                    for it in self._store.list_catalog()}
        if name in existing:
            name = f"{name}（导入）"[:24]
        old_pid = str(card.get("persona_id") or "local")
        pid_map = self.import_identities([{
            "persona_id": old_pid,
            "name": name,
            "persona": persona,
            "locked_fields": card.get("locked_fields") or [],
            "is_active": False,
        }])
        new_pid = pid_map.get(old_pid)
        if not new_pid:
            raise ValueError("人格卡导入失败")
        # 导入不改变当前人格：切回原激活人格（备份导入路径会激活导入项）
        self._store.set_active(prev_active)
        entry = next((it for it in self._store.list_catalog()
                      if it["persona_id"] == new_pid), {})
        self._audit.add("persona.card_imported", object_type="persona",
                        object_id=new_pid, detail={"name": name})
        return entry

    def activate_identity(self, persona_id: str) -> dict | None:
        """切换激活人格（聊天/人格卡/提议全部跟随）；不存在返回 None。"""
        if not self._store.set_active(persona_id):
            return None
        self._audit.add("persona.identity_activated", object_type="persona",
                        object_id=persona_id)
        return self.get_or_create(persona_id)

    def delete_identity(self, persona_id: str) -> bool:
        """删除人格（级联物理删除，不可恢复）；最后一个人格不可删。

        v0.12.0 级联删除：先经 on_identity_deleted 钩子物理清除该人格的
        记忆（含向量/图谱边）、会话与消息、亲密度历史、用户画像，再删
        人格文件/版本/目录——钩子先行保证「删一半失败可重试」（人格
        文件最后删，失败时用户可再次触发完整删除，无隐私残留）。

        删除的是激活人格时，自动激活剩余人格中更新时间最近的一个。
        """
        catalog = self._store.list_catalog()
        if persona_id not in {it["persona_id"] for it in catalog}:
            return False
        if len(catalog) <= 1:
            raise ValueError("至少保留一个人格，无法删除")
        was_active = any(it["persona_id"] == persona_id and it["is_active"]
                         for it in catalog)
        if self._on_identity_deleted is not None:
            self._on_identity_deleted(persona_id)
        self._store.delete_persona_data(persona_id)
        self._store.remove_catalog_entry(persona_id)
        if was_active:
            remaining = [it for it in catalog
                         if it["persona_id"] != persona_id]
            if remaining:
                self._store.set_active(remaining[0]["persona_id"])
        self._audit.add("persona.identity_deleted", object_type="persona",
                        object_id=persona_id)
        return True

    def import_identities(self, entries: list[dict]) -> dict[str, str]:
        """从备份导入多个人格（v0.9.0）：全部建为独立新人格，不覆盖现有。

        entries: [{name, persona, is_active}]；导入后激活备份中标记的
        激活人格（缺失则激活第一个导入的）。

        返回 {旧人格 ID: 新人格 ID} 映射（v0.12.0）——导入方据此把
        记忆 user_id / 会话 persona_id / 亲密度 persona_id 重映射到
        本机新人格，备份数据的归属跟着人格走。旧 ID 优先取条目顶层
        persona_id（v0.9.0+ 导出格式），回退 persona 档案的 user_id /
        persona_id / 'local'（旧版单人格备份）。
        """
        if not isinstance(entries, list):
            raise ValueError("人格导入数据无效")
        pid_map: dict[str, str] = {}
        imported_pids: list[str] = []
        target_active: str | None = None
        # v0.17.2（L2）：强制硬性上限（与 create_identity / import_card
        # 对齐）——批量导入是唯一绕过 MAX_PERSONAS 的路径。超出名额的条目
        # 跳过并记日志；其旧 ID 不进 pid_map，导入方 _remap 对未映射旧 ID
        # 保持原值兜底，数据不丢失。
        slots = max(0, self.MAX_PERSONAS - self._store.count_catalog())
        skipped_overflow = 0
        for e in entries:
            if not isinstance(e, dict):
                continue
            persona = e.get("persona")
            if not isinstance(persona, dict) or not persona:
                continue
            if slots <= 0:
                skipped_overflow += 1
                continue
            slots -= 1
            old_pid = str(e.get("persona_id")
                          or persona.get("user_id")
                          or persona.get("persona_id") or "local")
            pid = uuid.uuid4().hex[:16]
            imported = copy.deepcopy(persona)
            imported["persona_id"] = pid
            imported["user_id"] = pid
            try:
                imported["version"] = max(1, int(imported.get("version", 1)))
            except (TypeError, ValueError):
                imported["version"] = 1
            imported["updated_at"] = _now()
            # locked_fields：人格卡导入携带（v0.15.0）；旧备份无此键 → []，
            # 与旧行为一致（save_profile 对 None/[] 同样落空列表）
            self._store.save_profile(imported, user_id=pid,
                                     locked_fields=e.get("locked_fields") or [])
            self._store.add_version(imported, [], "来自备份导入",
                                    operator="system", user_id=pid)
            name = str(e.get("name") or "").strip()[:24] or "导入的人格"
            self._store.add_catalog_entry(pid, name)
            if e.get("is_active") and target_active is None:
                target_active = pid
            imported_pids.append(pid)
            if old_pid not in pid_map:
                pid_map[old_pid] = pid
        if not imported_pids:
            return {}
        self._store.set_active(target_active or imported_pids[0])
        self._audit.add("persona.imported", object_type="persona",
                        object_id=",".join(imported_pids),
                        detail={"count": len(imported_pids)})
        return pid_map
