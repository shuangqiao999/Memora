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
