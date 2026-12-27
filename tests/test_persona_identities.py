"""多人格管理验收（v0.9.0）：目录、新建、重命名、切换、删除、默认解析。"""
from __future__ import annotations

import pytest

from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "pid.db")
    yield s
    s.close()


def test_default_catalog_has_local_active(svc):
    # 迁移保证：新库也有「默认人格」且激活
    catalog = svc.persona_service.list_identities()
    assert len(catalog) == 1
    assert catalog[0]["persona_id"] == "local"
    assert catalog[0]["name"] == "默认人格"
    assert catalog[0]["is_active"] is True
    assert svc.personas.get_active_id() == "local"


def test_create_identity_activates_and_isolates(svc):
    p = svc.persona_service.create_identity("温柔姐姐")
    pid = p["user_id"]
    assert pid != "local"
    # 新建即激活：get_or_create() 无参解析到新人格
    assert svc.personas.get_active_id() == pid
    assert p["persona"]["stable_traits"]["ai_name"]  # 默认模板完整
    # 旧人格数据保留、未激活
    catalog = {it["persona_id"]: it for it in svc.persona_service.list_identities()}
    assert len(catalog) == 2
    assert catalog["local"]["is_active"] is False
    assert catalog[pid]["name"] == "温柔姐姐"
    # 新人格有初始版本
    versions = svc.persona_service.list_versions()
    assert any(v["reason"] == "初始人格文件" for v in versions)


def test_switch_back_and_edit_follows_active(svc):
    svc.persona_service.create_identity("B")
    pid_b = svc.personas.get_active_id()
    # 切回默认人格后编辑 → 只改 local
    svc.persona_service.activate_identity("local")
    svc.persona_service.update_by_user({"stable_traits": {"ai_name": "小改"}})
    local = svc.personas.get_profile("local")["persona"]
    other = svc.personas.get_profile(pid_b)["persona"]
    assert local["stable_traits"]["ai_name"] == "小改"
    assert other["stable_traits"]["ai_name"] == "小忆"  # 未被波及


def test_rename(svc):
    p = svc.persona_service.create_identity("旧名")
    pid = p["user_id"]
    assert svc.persona_service.rename_identity(pid, "新名") is True
    names = {it["persona_id"]: it["name"]
             for it in svc.persona_service.list_identities()}
    assert names[pid] == "新名"
    # 空名拒绝
    assert svc.persona_service.rename_identity(pid, "  ") is False


def test_delete_last_rejected(svc):
    with pytest.raises(ValueError):
        svc.persona_service.delete_identity("local")


def test_delete_active_falls_back(svc):
    p = svc.persona_service.create_identity("临时")
    pid = p["user_id"]
    assert svc.persona_service.delete_identity(pid) is True
    # 激活态回落到剩余人格（local），数据物理清除
    assert svc.personas.get_active_id() == "local"
    assert svc.personas.get_profile(pid) is None
    assert all(it["persona_id"] != pid
               for it in svc.persona_service.list_identities())


def test_delete_unknown(svc):
    assert svc.persona_service.delete_identity("不存在") is False


def test_max_personas(svc):
    for i in range(svc.persona_service.MAX_PERSONAS - 1):
        svc.persona_service.create_identity(f"P{i}")
    # 已达上限（1 默认 + N-1 新建 = MAX）
    with pytest.raises(ValueError):
        svc.persona_service.create_identity("超限")


def test_safety_flags_follow_active(svc):
    # 系统安全标记写入当前激活人格（编排器路径）
    svc.persona_service.get_or_create()  # 先落库默认人格
    p = svc.persona_service.create_identity("安全测试")
    pid = p["user_id"]
    svc.persona_service.set_safety_flags(minor=True)
    assert svc.personas.get_profile(pid)["persona"]["safety"]["minor_flag"] is True
    assert svc.personas.get_profile("local")["persona"]["safety"]["minor_flag"] is False


def test_refresh_memory_summary_follows_active(svc):
    svc.persona_service.get_or_create()  # 先落库默认人格
    svc.persona_service.create_identity("摘要测试")
    pid = svc.personas.get_active_id()
    svc.persona_service.refresh_memory_summary(
        [{"id": "m1", "type": "fact", "content": "喜欢猫", "confidence": 0.9}])
    prof = svc.personas.get_profile(pid)["persona"]
    assert "喜欢猫" in prof["memory_summary"]["key_facts"]
    assert svc.personas.get_profile("local")["persona"]["memory_summary"]["key_facts"] == []
