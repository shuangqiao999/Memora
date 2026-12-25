"""记忆服务测试：规则抽取入库、确认流、检索相关性、去重（设计书 §8）。"""
from __future__ import annotations

import pytest

from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "memory.db")
    yield s
    s.close()


async def test_rule_extraction_inserts(svc):
    inserted = await svc.memory_service.extract(
        "s1",
        [{"role": "user", "content": "以后叫我阿蓝就好，我的生日是5月20日"}],
        ["msg-1", "msg-2"],
    )
    # 未配置模型 → 仅规则路
    assert any("阿蓝" in m["content"] for m in inserted)
    assert any("5月20日" in m["content"] for m in inserted)
    # 规则路高置信非敏感 → 自动确认
    assert any(m["status"] == "confirmed" for m in inserted)


async def test_candidate_not_injected_until_confirmed(svc):
    svc.memories.insert({
        "id": "c1", "type": "event", "content": "下周要参加研究生考试",
        "confidence": 0.6, "status": "candidate", "requires_confirmation": True,
    })
    assert svc.memory_service.search("下周要考试了") == []
    svc.memory_service.confirm("c1")
    results = svc.memory_service.search("下周要考试了")
    assert any(r["id"] == "c1" for r in results)


async def test_search_relevance_ranking(svc):
    svc.memories.insert({
        "id": "x1", "type": "preference", "content": "喜欢喝奶茶",
        "confidence": 0.9, "status": "confirmed",
    })
    svc.memories.insert({
        "id": "x2", "type": "fact", "content": "住在杭州",
        "confidence": 0.9, "status": "confirmed",
    })
    results = svc.memory_service.search("我平时喜欢喝奶茶和咖啡")
    assert results and results[0]["id"] == "x1"


async def test_memory_off_mode(svc):
    svc.memories.insert({
        "id": "y1", "type": "fact", "content": "喜欢喝奶茶",
        "confidence": 0.9, "status": "confirmed",
    })
    svc.settings.set("memory_enabled", False)
    assert svc.memory_service.search("喜欢喝奶茶") == []


async def test_dedup_on_extract(svc):
    text = [{"role": "user", "content": "我的生日是5月20日"}]
    first = await svc.memory_service.extract("s1", text, ["m1"])
    second = await svc.memory_service.extract("s2", text, ["m2"])
    # 同一信息重复出现不应重复入库
    assert len(second) == 0 or all(
        "5月20日" not in m["content"] for m in second)


async def test_delete_and_audit(svc):
    svc.memories.insert({
        "id": "d1", "type": "fact", "content": "临时事实",
        "confidence": 0.9, "status": "confirmed",
    })
    assert svc.memory_service.delete("d1")
    m = svc.memories.get("d1")
    assert m["status"] == "deleted"
    events = svc.audit.list_events(limit=10)
    assert any(e["event_type"] == "memory.deleted" for e in events)


async def test_sensitive_topic_never_remembered(svc):
    svc.settings.set("no_memory_topics", ["前男友"])
    inserted = await svc.memory_service.extract(
        "s1",
        [{"role": "user", "content": "我特别喜欢和前男友复合这种事，但我的生日是6月1日"}],
        ["m1"],
    )
    # 「前男友」相关记忆被过滤；无关的生日记忆不受影响
    assert all("前男友" not in m["content"] for m in inserted)
    assert any("6月1日" in m["content"] for m in inserted)
