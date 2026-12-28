"""人格服务测试：默认文件、编译、编辑、锁定、回滚（设计书 §7）。"""
from __future__ import annotations

import pytest

from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "persona.db")
    yield s
    s.close()


def test_default_persona_created(svc):
    profile = svc.persona_service.get_or_create()
    p = profile["persona"]
    assert p["stable_traits"]["ai_name"]
    assert p["version"] == 1
    assert p["boundaries"]["crisis_policy"] == "standard"


def test_compile_prompt_sections(svc):
    svc.persona_service.get_or_create()
    prompt = svc.persona_service.compile_system_prompt(
        svc.persona_service.get_or_create()["persona"],
        memories=[{"id": "m1", "type": "fact", "content": "用户喜欢猫",
                   "confidence": 0.9}],
        session_summary="用户提到最近失眠",
        emotion="anxious",
    )
    # 设计书 §7.4 编译顺序的关键节都应出现
    assert "安全策略" in prompt
    assert "近期对话摘要" in prompt
    assert "用户喜欢猫" in prompt
    assert "边界" in prompt
    assert "不要编造" in prompt or "不要逐条背" in prompt


def test_user_edit_creates_version(svc):
    svc.persona_service.get_or_create()
    res = svc.persona_service.update_by_user(
        {"stable_traits": {"ai_name": "小诺"}})
    assert res["persona"]["stable_traits"]["ai_name"] == "小诺"
    assert res["persona"]["version"] == 2
    versions = svc.persona_service.list_versions()
    assert len(versions) >= 2


def test_locked_fields_protected(svc):
    svc.persona_service.get_or_create()
    svc.persona_service.update_by_user({"stable_traits": {"ai_name": "小诺"}})
    svc.persona_service.set_locks(["stable_traits"])
    res = svc.persona_service.update_by_user(
        {"stable_traits": {"ai_name": "改不动"}})
    assert res["persona"]["stable_traits"]["ai_name"] == "小诺"


def test_rollback(svc):
    svc.persona_service.get_or_create()
    svc.persona_service.update_by_user({"stable_traits": {"ai_name": "甲"}})
    versions = svc.persona_service.list_versions()
    v1 = next(v for v in versions if v["version"] == 1)
    res = svc.persona_service.rollback(v1["id"])
    assert res["persona"]["stable_traits"]["ai_name"] == "小忆"
    # 回滚后版本递增
    assert res["persona"]["version"] == 3


def test_memory_summary_refresh(svc):
    svc.persona_service.get_or_create()
    memories = [
        {"id": "m1", "type": "fact", "content": "用户住在杭州",
         "confidence": 0.9, "created_at": "2026-12-01T10:00:00"},
        {"id": "m2", "type": "fact", "content": "用户是程序员",
         "confidence": 0.8, "created_at": "2026-12-02T10:00:00"},
    ]
    changed = svc.persona_service.refresh_memory_summary(memories)
    assert changed
    profile = svc.persona_service.get_or_create()
    assert "用户住在杭州" in profile["persona"]["memory_summary"]["key_facts"]


def test_safety_flags(svc):
    svc.persona_service.get_or_create()
    svc.persona_service.set_safety_flags(minor=True, dependency_risk="medium")
    profile = svc.persona_service.get_or_create()
    assert profile["persona"]["safety"]["minor_flag"] is True
    assert profile["persona"]["safety"]["dependency_risk"] == "medium"


def test_relationship_state_removed(svc):
    """手动关系状态已移除：默认模板不再包含 relationship_state。"""
    profile = svc.persona_service.get_or_create()
    assert "relationship_state" not in profile["persona"]


def test_compile_uses_auto_intimacy(svc):
    """编译注入自动亲密度：未评估→中性初识；有评估→分值+档位+语气指引。"""
    svc.persona_service.get_or_create()
    persona = svc.persona_service.get_or_create()["persona"]

    # 从未评估：中性文案，不出现具体分值
    prompt = svc.persona_service.compile_system_prompt(persona)
    assert "【当前关系】" in prompt
    assert "相互熟悉" in prompt

    # 有评估（高分）：出现分值、档位文字与亲近指引
    svc.intimacies.add(65, "亲密无间", "彼此扶持")
    prompt = svc.persona_service.compile_system_prompt(persona)
    assert "亲密度 +65" in prompt
    assert "亲密无间" in prompt
    assert "自然亲近" in prompt

    # 有评估（负分）：出现负分与分寸指引；旧值被最新评估覆盖
    svc.intimacies.add(-45, "比较疏远", "用户明显抗拒")
    prompt = svc.persona_service.compile_system_prompt(persona)
    assert "亲密度 -45" in prompt
    assert "比较疏远" in prompt
    assert "留白等待" in prompt
    assert "+65" not in prompt


async def test_suggestion_guard_rejects_removed_sections(svc):
    """AI 提议白名单：已移除的节（relationship_state）不被接受。"""

    class _FakeLLM:
        async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
            return {"suggestions": [
                {"field": "relationship_state.stage", "value": "close",
                 "reason": "臆造已移除的节", "impact": "medium"},
                {"field": "stable_traits.humor_level", "value": 4,
                 "reason": "用户喜欢更轻松的氛围", "impact": "low"},
            ]}

    # persona_service 持有构造时的绑定方法，需直接替换其 _llm
    svc.persona_service._llm = lambda: _FakeLLM()  # type: ignore[method-assign]
    added = await svc.persona_service.suggest_updates(
        [{"type": "fact", "content": "用户喜欢轻松的聊天氛围",
          "confidence": 0.9}])
    fields = [s["field"] for s in added]
    assert "relationship_state.stage" not in fields
    assert "stable_traits.humor_level" in fields


async def test_suggestion_skips_locked_sections(svc):
    """锁定节不生成提议：采纳会被锁定保护静默跳过，提示生效却无效果。"""

    class _FakeLLM:
        async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
            return {"suggestions": [
                {"field": "stable_traits.humor_level", "value": 4,
                 "reason": "已锁定的节", "impact": "low"},
                {"field": "user_preferences.preferred_name", "value": "阿忆",
                 "reason": "未锁定的节", "impact": "low"},
            ]}

    svc.persona_service.get_or_create()
    svc.persona_service.set_locks(["stable_traits"])
    svc.persona_service._llm = lambda: _FakeLLM()  # type: ignore[method-assign]
    added = await svc.persona_service.suggest_updates(
        [{"type": "fact", "content": "用户喜欢轻松的聊天氛围",
          "confidence": 0.9}])
    fields = [s["field"] for s in added]
    assert "stable_traits.humor_level" not in fields
    assert "user_preferences.preferred_name" in fields


def test_force_marker_stripped_before_persist(svc):
    """v0.17.1：__force__ 只是「允许写锁定字段」的放行标记，放行后须剥离、
    不得持久化进人格文件（此前会随补丁写入 JSON，进入版本 diff 与备份导出，
    属只写入、永不消费的残留键）。"""
    svc.persona_service.get_or_create()
    svc.persona_service.set_locks(["stable_traits"])
    res = svc.persona_service.update_by_user(
        {"stable_traits": {"__force__": True, "ai_name": "小诺"}})
    st = res["persona"]["stable_traits"]
    assert st["ai_name"] == "小诺"   # 放行生效：锁定字段被成功改写
    assert "__force__" not in st     # 标记已剥离，不落盘

