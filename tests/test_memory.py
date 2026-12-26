"""记忆服务测试：规则抽取入库、确认流、检索相关性、去重（设计书 §8）。"""
from __future__ import annotations

from datetime import datetime, timedelta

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
    await svc.memory_service.extract("s1", text, ["m1"])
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


async def test_auto_confirm_never_skips_sensitive_gate(svc):
    """审查意见 #1：「自动确认」只豁免低置信/模型路门槛；
    敏感内容与边界类永远走 candidate 人工确认。"""
    # 默认：敏感（失眠→健康类）与低置信非敏感（喜好路 0.75）都是候选
    first = await svc.memory_service.extract(
        "s1",
        [{"role": "user", "content": "最近失眠了，我特别喜欢喝奶茶"}], ["m1"])
    sens = [m for m in first if m.get("sensitivity") == "sensitive"]
    like = [m for m in first if "奶茶" in m["content"]]
    assert sens and all(m["status"] == "candidate" for m in sens)
    assert like and all(m["status"] == "candidate" for m in like)
    # 清理：敏感占位模板仅类别一词之差，会被相似度去重拦截
    for m in first:
        svc.memory_service.delete(m["id"])

    # 开启「自动确认新记忆」：
    # - 低置信非敏感（喜好路）→ 直接生效
    # - 敏感（失眠）→ 仍然候选，人工把关
    # - 边界类（禁忌话题）→ 仍然候选
    svc.settings.set("memory_auto_confirm", True)
    second = await svc.memory_service.extract(
        "s2",
        [{"role": "user",
          "content": "我特别喜欢喝咖啡，最近失眠了，不要再提我的前男友"}],
        ["m2"])
    like2 = [m for m in second if "咖啡" in m["content"]]
    assert like2 and all(m["status"] == "confirmed" for m in like2)
    sens2 = [m for m in second if m.get("sensitivity") == "sensitive"]
    assert sens2 and all(m["status"] == "candidate" for m in sens2)
    bnd = [m for m in second if m["type"] == "boundary"]
    assert bnd and all(m["status"] == "candidate" for m in bnd)


async def test_candidate_ttl_and_confirm_renews(svc):
    """审查意见 #4：候选有 14 天有效期（未确认自动过期防积压）；
    确认后按类型重新计时，不会变成永不注入的僵尸记忆。"""
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "我特别喜欢喝奶茶"}], ["m1"])
    cand = [m for m in inserted if m["status"] == "candidate"]
    assert cand and all(m["expires_at"] for m in cand)
    expect = datetime.now() + timedelta(days=14)
    for m in cand:
        delta = abs((datetime.fromisoformat(m["expires_at"])
                     - expect).total_seconds())
        assert delta < 120  # 14 天时限，允许 2 分钟误差

    # 确认 → 偏好类无类型 TTL：有效期清空
    svc.memory_service.confirm(cand[0]["id"])
    r = svc.memories.get(cand[0]["id"])
    assert r["status"] == "confirmed" and r["expires_at"] == ""

    # 事件类候选 → 确认后获得全新 180 天 TTL（而非沿用候选时限）
    svc.memories.insert({"id": "e1", "type": "event",
                         "content": "下个月去北京看演唱会",
                         "confidence": 0.6, "status": "candidate"})
    svc.memory_service.confirm("e1")
    r2 = svc.memories.get("e1")
    expect180 = datetime.now() + timedelta(days=180)
    delta = abs((datetime.fromisoformat(r2["expires_at"])
                 - expect180).total_seconds())
    assert delta < 120


def test_decay_halflife_by_type(svc):
    """审查意见 #3：同样陈旧的记忆，事实类排名应高于情绪类
    （事实/偏好/边界/关系 365 天极慢衰减 vs 情绪/事件 30 天正常衰减）。"""
    old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")
    # 先插情绪：若衰减统一（旧行为）两者同分，稳定排序会按插入序
    # 把情绪排在前面——本断言可区分新旧行为
    svc.memories.insert({"id": "em", "type": "emotion",
                         "content": "因为奶茶而难过", "confidence": 0.9,
                         "status": "confirmed", "created_at": old})
    svc.memories.insert({"id": "fa", "type": "fact", "content": "喜欢喝奶茶",
                         "confidence": 0.9, "status": "confirmed",
                         "created_at": old})
    res = svc.memory_service.search("奶茶")
    assert [m["id"] for m in res] == ["fa", "em"]


def test_memory_content_encrypted_at_rest(svc):
    """审查意见 #6：记忆正文/原话字段级加密落库；读取透明解密；
    历史明文数据兼容直通并可一次性迁移加密（幂等）。"""
    svc.memories.insert({"id": "enc1", "type": "fact", "content": "喜欢喝奶茶",
                         "detail": "我平时最喜欢喝珍珠奶茶了",
                         "confidence": 0.9, "status": "confirmed"})
    raw = svc.db.conn.execute(
        "SELECT content, detail FROM memories WHERE id = 'enc1'").fetchone()
    assert raw["content"].startswith("enc:v1:")
    assert raw["detail"].startswith("enc:v1:")
    # 读取路径透明解密；关键词搜索在加密存储上照常工作（含原话命中）
    m = svc.memories.get("enc1")
    assert m["content"] == "喜欢喝奶茶"
    assert m["detail"] == "我平时最喜欢喝珍珠奶茶了"
    assert [x["id"] for x in svc.memory_service.list_all(q="珍珠")] == ["enc1"]
    # 内容更新 → 新值同样加密
    svc.memory_service.update_content("enc1", "喜欢喝咖啡")
    raw2 = svc.db.conn.execute(
        "SELECT content FROM memories WHERE id = 'enc1'").fetchone()
    assert raw2["content"].startswith("enc:v1:")
    assert svc.memories.get("enc1")["content"] == "喜欢喝咖啡"
    # 历史明文：直通可读 + 启动迁移加密
    svc.db.conn.execute(
        "INSERT INTO memories (id, type, content, detail, confidence, "
        "status, created_at, updated_at) VALUES "
        "('legacy', 'fact', '住在杭州', '我住在杭州', 0.9, 'confirmed', "
        "'2026-01-01T00:00:00', '2026-01-01T00:00:00')")
    assert svc.memories.get("legacy")["content"] == "住在杭州"
    assert svc.memories.encrypt_plaintext_legacy() == 1
    raw3 = svc.db.conn.execute(
        "SELECT content FROM memories WHERE id = 'legacy'").fetchone()
    assert raw3["content"].startswith("enc:v1:")
    assert svc.memories.get("legacy")["content"] == "住在杭州"
    assert svc.memories.encrypt_plaintext_legacy() == 0  # 幂等：重跑无变化


async def test_incremental_extraction_only_new_messages(svc):
    """审查意见 #2：按会话位点增量抽取——同一批消息不重复抽取，
    新消息只抽新增轮次，位点随成功抽取推进。"""
    from memora.services import worker

    sess = svc.session_service.create("增量抽取")
    sid = sess["id"]
    svc.sessions.add_message(sid, "user", "以后叫我阿蓝就好")
    await worker._handle_extract(svc, {"session_id": sid})
    first = svc.memory_service.list_all()
    assert any("阿蓝" in m["content"] for m in first)
    marker = svc.sessions.get_session(sid)["extract_upto"]
    assert marker > 0

    # 无新消息重跑 → 位点不推进、不重复抽取
    await worker._handle_extract(svc, {"session_id": sid})
    assert len(svc.memory_service.list_all()) == len(first)
    assert svc.sessions.get_session(sid)["extract_upto"] == marker

    # 新消息 → 只抽新增轮次，位点前进
    svc.sessions.add_message(sid, "user", "我的生日是3月8日")
    await worker._handle_extract(svc, {"session_id": sid})
    all_m = svc.memory_service.list_all()
    assert any("3月8日" in m["content"] for m in all_m)
    assert len(all_m) > len(first)
    assert svc.sessions.get_session(sid)["extract_upto"] > marker


def test_list_search_by_content_and_quote(svc):
    svc.memories.insert({
        "id": "q1", "type": "fact", "content": "喜欢喝奶茶",
        "detail": "我平时最喜欢喝珍珠奶茶了", "confidence": 0.9,
        "status": "confirmed",
    })
    svc.memories.insert({
        "id": "q2", "type": "fact", "content": "住在杭州",
        "confidence": 0.9, "status": "confirmed",
    })
    # 按记忆内容命中
    assert [m["id"] for m in svc.memory_service.list_all(q="奶茶")] == ["q1"]
    # 按原话引用（detail）命中——该内容不出现在记忆正文里
    assert [m["id"] for m in svc.memory_service.list_all(q="珍珠")] == ["q1"]
    # 无命中返回空
    assert svc.memory_service.list_all(q="不存在的词") == []
