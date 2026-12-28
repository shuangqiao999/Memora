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


# ── v0.4.1 承诺闭环：内容级二次兜底 / 无痕位点 / 边界不衰减 / 过期候选 ──


class _FakeExtractLLM:
    """模型路测试替身：返回预设候选（可故意误标类型/敏感度）。"""

    def __init__(self, items: list[dict]) -> None:
        self._items = items

    async def chat_json(self, messages, temperature=0.1, max_tokens=1024, scene="unknown"):
        return list(self._items)


async def test_content_rescan_blocks_mislabeled_candidates(svc):
    """v0.4.1 内容级二次兜底：模型路把边界句式/敏感内容误标为其他类型
    且敏感度标 normal 时，入库前用规则重扫候选文本——6 类误分类全部
    强制 candidate，「自动确认」开关无效。"""
    svc.settings.set("memory_auto_confirm", True)
    svc.memory_service._llm = lambda: _FakeExtractLLM([
        # ① 边界句式「不要再提」误标为 event
        {"type": "event", "content": "用户要求不要再提前男友的事",
         "confidence": 0.9, "sensitivity": "normal"},
        # ② 边界句式「别问」+ 财务敏感词误标为 preference
        {"type": "preference", "content": "用户让我别问工资多少",
         "confidence": 0.9, "sensitivity": "normal"},
        # ③ 边界句式「不想聊」误标为 event
        {"type": "event", "content": "用户不想聊家庭往事",
         "confidence": 0.9, "sensitivity": "normal"},
        # ④ 健康敏感词「失眠」误标为 fact/normal
        {"type": "fact", "content": "用户最近失眠很严重",
         "confidence": 0.9, "sensitivity": "normal"},
        # ⑤ 财务敏感词「网贷」误标为 event/normal
        {"type": "event", "content": "用户欠了网贷正在逾期",
         "confidence": 0.9, "sensitivity": "normal"},
        # ⑥ 健康敏感词「抑郁/确诊/吃药」误标为 preference/normal
        {"type": "preference", "content": "用户确诊抑郁后一直在吃药",
         "confidence": 0.9, "sensitivity": "normal"},
    ])
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "（中性对话）"}], ["m1"])
    assert len(inserted) == 6
    # 6 类误分类全部进候选（自动确认开关开着也不豁免）
    assert all(m["status"] == "candidate" for m in inserted)
    # 敏感重扫命中 → 敏感度标记升级为 sensitive（UI 展示「敏感」徽章）
    sens_ids = {m["id"] for m in inserted if m["sensitivity"] == "sensitive"}
    assert len(sens_ids) == 4  # ②工资 ④失眠 ⑤网贷 ⑥抑郁


async def test_auto_confirm_still_works_for_normal_content(svc):
    """二次兜底不误伤：普通内容在「自动确认」开启时照常直接生效。"""
    svc.settings.set("memory_auto_confirm", True)
    svc.memory_service._llm = lambda: _FakeExtractLLM([
        {"type": "preference", "content": "喜欢喝珍珠奶茶",
         "confidence": 0.9, "sensitivity": "normal"},
    ])
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "闲聊"}], ["m1"])
    assert inserted and all(m["status"] == "confirmed" for m in inserted)


async def test_traceless_messages_never_extracted(svc):
    """v0.4.1 无痕位点规则：无痕期间的消息不推进抽取位点、标记为不可
    抽取；切回普通模式后不补抽（含切换时已入队的待处理任务场景）。"""
    from memora.services import worker

    sid = svc.session_service.create("无痕测试")["id"]
    # 无痕状态聊 10 条含可抽取内容的消息
    svc.session_service.set_memory_disabled(sid, True)
    for i in range(5):
        svc.sessions.add_message(sid, "user", f"我的生日是{i + 1}月{i + 1}日")
        svc.sessions.add_message(sid, "assistant", f"记住啦，{i + 1}月{i + 1}日")
    # 切回普通模式 → 位点锁定到当前最后一条
    svc.session_service.set_memory_disabled(sid, False)
    # 执行抽取任务 → 无痕消息一条都不抽
    await worker._handle_extract(svc, {"session_id": sid})
    assert svc.memory_service.list_all() == []
    # 重复执行仍为 0；切换后的普通消息才进抽取
    await worker._handle_extract(svc, {"session_id": sid})
    assert svc.memory_service.list_all() == []
    svc.sessions.add_message(sid, "user", "我的生日是12月25日")
    await worker._handle_extract(svc, {"session_id": sid})
    items = svc.memory_service.list_all()
    assert len(items) == 1 and "12月25日" in items[0]["content"]


def test_settings_reopen_memory_locks_positions(tmp_path):
    """v0.4.1：全局「不记忆模式」关闭期间产生的消息不补抽——重新开启
    记忆时锁定全部会话的抽取位点（PATCH /settings 钩子）。"""
    from fastapi.testclient import TestClient

    from memora.api import create_app

    s = Services(data_dir=tmp_path, db_path=tmp_path / "reopen.db")
    try:
        sid = s.session_service.create("会话")["id"]
        s.sessions.add_message(sid, "user", "我的生日是1月1日")
        app = create_app(s)
        with TestClient(app) as c:
            r = c.patch("/api/v1/settings",
                        json={"settings": {"memory_enabled": False}})
            assert r.status_code == 200
            # 不记忆期间新消息照常到达（仅聊天上下文，不进长期记忆）
            s.sessions.add_message(sid, "user", "我的生日是2月2日")
            last = s.sessions.last_message_rowid(sid)
            r = c.patch("/api/v1/settings",
                        json={"settings": {"memory_enabled": True}})
            assert r.status_code == 200
            pos = int(s.sessions.get_session(sid)["extract_upto"] or 0)
            assert pos >= last  # 位点已锁定：不记忆期间的消息不补抽
    finally:
        s.close()


async def test_worker_skips_traceless_even_without_lock(svc):
    """v0.4.1 worker 防御守卫：即使位点锁定被绕过（如直接改库的历史
    数据），当前处于无痕状态的会话其抽取任务也直接跳过。"""
    from memora.services import worker

    sid = svc.session_service.create("守卫")["id"]
    svc.sessions.add_message(sid, "user", "我的生日是6月1日")
    # 存储层直接改标记（绕过服务层的位点锁定）
    svc.sessions.set_memory_disabled(sid, True)
    await worker._handle_extract(svc, {"session_id": sid})
    assert svc.memory_service.list_all() == []


async def test_worker_skips_when_memory_globally_off(svc):
    """v0.4.1 worker 防御守卫：全局记忆关闭时，切换前已入队的待处理
    抽取任务同样跳过（不记忆模式承诺闭环）。"""
    from memora.services import worker

    sid = svc.session_service.create("全局关")["id"]
    svc.sessions.add_message(sid, "user", "我的生日是7月7日")
    svc.settings.set("memory_enabled", False)
    await worker._handle_extract(svc, {"session_id": sid})
    assert svc.memory_service.list_all() == []


def test_boundary_memory_never_decays(svc):
    """v0.4.1 边界类不衰减：365 天后打分不下降（与全新记忆同分）；
    对照情绪类正常衰减；确认后的边界记忆永不挂 TTL。"""
    old = (datetime.now() - timedelta(days=365)).isoformat(timespec="seconds")
    fresh = datetime.now().isoformat(timespec="seconds")
    m_old = {"type": "boundary", "content": "不希望被提及的话题：前男友",
             "confidence": 0.9, "created_at": old}
    m_new = {**m_old, "created_at": fresh}
    assert svc.memory_service._relevance("前男友", m_old) == \
        svc.memory_service._relevance("前男友", m_new)
    # 对照：情绪类同样陈旧 → 分数明显下降
    e_old = {"type": "emotion", "content": "因为前男友而难过",
             "confidence": 0.9, "created_at": old}
    e_new = {**e_old, "created_at": fresh}
    assert svc.memory_service._relevance("前男友", e_old) < \
        svc.memory_service._relevance("前男友", e_new)
    # 边界候选确认后永不挂有效期（TTL 不过期）
    svc.memories.insert({"id": "b1", "type": "boundary",
                         "content": "不要再提我的前男友", "confidence": 0.9,
                         "status": "candidate", "requires_confirmation": True})
    svc.memory_service.confirm("b1")
    assert svc.memories.get("b1")["status"] == "confirmed"
    assert svc.memories.get("b1")["expires_at"] == ""


def test_expired_candidate_restore_and_purge(svc):
    """v0.4.1 候选过期可查：过期候选可恢复（重计 14 天）或永久删除
    （硬删）；非候选的过期记忆只能永久删除；未过期不可操作。"""
    past = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
    svc.memories.insert({"id": "c1", "type": "preference", "content": "喜欢喝奶茶",
                         "confidence": 0.6, "status": "candidate",
                         "requires_confirmation": True, "expires_at": past})
    svc.memories.insert({"id": "c2", "type": "fact", "content": "住在杭州",
                         "confidence": 0.6, "status": "candidate",
                         "requires_confirmation": True, "expires_at": past})
    assert svc.memory_service.apply_decay() == 2
    # 「已过期」视图可查（不静默消失）
    expired = svc.memory_service.list_all(status="expired")
    assert {m["id"] for m in expired} == {"c1", "c2"}
    # 恢复候选 → 回到待确认，有效期重计 14 天
    r = svc.memory_service.restore_expired("c1")
    assert r["status"] == "candidate"
    expect = datetime.now() + timedelta(days=14)
    assert abs((datetime.fromisoformat(r["expires_at"])
                - expect).total_seconds()) < 120
    # 永久删除 → 硬删（get 返回 None）
    assert svc.memory_service.purge("c2") is True
    assert svc.memories.get("c2") is None
    # 已恢复的候选不再处于过期态：不可再恢复、不可永久删除
    assert svc.memory_service.restore_expired("c1") is None
    assert svc.memory_service.purge("c1") is False
    # 已确认但过期（情绪 TTL）：不可恢复为候选，但可永久删除
    svc.memories.insert({"id": "e1", "type": "emotion", "content": "很难过",
                         "confidence": 0.8, "status": "confirmed",
                         "expires_at": past})
    assert svc.memory_service.apply_decay() == 1
    assert svc.memory_service.restore_expired("e1") is None
    assert svc.memory_service.purge("e1") is True


def test_restore_purge_api(tmp_path):
    """v0.4.1 过期候选 API：GET ?status=expired 可查、POST /restore 恢复、
    POST /purge 永久删除；非法状态与不存在 ID 返回 404。"""
    from fastapi.testclient import TestClient

    from memora.api import create_app

    s = Services(data_dir=tmp_path, db_path=tmp_path / "api-exp.db")
    try:
        past = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
        s.memories.insert({"id": "x1", "type": "preference", "content": "喜欢喝茶",
                           "confidence": 0.6, "status": "candidate",
                           "requires_confirmation": True, "expires_at": past})
        s.memories.insert({"id": "x2", "type": "fact", "content": "住在苏州",
                           "confidence": 0.6, "status": "candidate",
                           "requires_confirmation": True, "expires_at": past})
        s.memory_service.apply_decay()
        app = create_app(s)
        with TestClient(app) as c:
            r = c.get("/api/v1/memories", params={"status": "expired"})
            assert r.status_code == 200
            assert {m["id"] for m in r.json()["memories"]} == {"x1", "x2"}
            # 恢复 → 200，回到候选
            r = c.post("/api/v1/memories/x1/restore")
            assert r.status_code == 200
            assert r.json()["memory"]["status"] == "candidate"
            # 已恢复（非过期）→ 恢复/永久删除均 404
            assert c.post("/api/v1/memories/x1/restore").status_code == 404
            assert c.post("/api/v1/memories/x1/purge").status_code == 404
            # 永久删除过期候选 → 200，列表中消失
            r = c.post("/api/v1/memories/x2/purge")
            assert r.status_code == 200 and r.json()["ok"] is True
            r = c.get("/api/v1/memories", params={"status": "expired"})
            assert r.json()["memories"] == []
            # 不存在的 ID → 404
            assert c.post("/api/v1/memories/nope/restore").status_code == 404
            assert c.post("/api/v1/memories/nope/purge").status_code == 404
    finally:
        s.close()


def test_q_search_and_dedup_scale_1000(svc):
    """v0.4.1 加密后检索/去重方案验收：1000 条记忆下关键词搜索
    （解密后内存过滤）P95 < 300ms；去重 find_similar 在密文存储上
    照常工作（解密后比对）。"""
    import time

    from memora.core import crypto

    base = datetime.now().isoformat(timespec="seconds")
    rows = []
    for i in range(1000):
        content = f"测试记忆条目第{i}号，内容关键词是奶茶咖啡{i % 100}"
        rows.append((
            f"bulk{i:04d}", "local", "", "fact",
            crypto.encrypt(content), crypto.encrypt(f"原话引用{i}"),
            "[]", 0.8, "normal", "confirmed", 0, 0, "global",
            base, base, ""))
    with svc.db.conn as conn:
        conn.executemany(
            "INSERT INTO memories (id, user_id, session_id, type, content, "
            "detail, source_message_ids, confidence, sensitivity, status, "
            "requires_confirmation, locked, scope, created_at, updated_at, "
            "expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    # 搜索：20 次取 P95
    times = []
    hits = 0
    for _ in range(20):
        t0 = time.perf_counter()
        res = svc.memory_service.list_all(q="奶茶", limit=1000)
        times.append(time.perf_counter() - t0)
        hits = len(res)
    assert hits == 1000  # 全部命中（内容含「奶茶」）
    times.sort()
    p95 = times[int(0.95 * len(times)) - 1]
    assert p95 < 0.3, f"1000 条搜索 P95 {p95 * 1000:.0f}ms 超过 300ms"

    # 去重：子串命中 + 返回解密后明文（密文存储不影响去重）
    similar = svc.memories.find_similar("测试记忆条目第0号")
    assert similar and similar[0]["id"] == "bulk0000"
    assert similar[0]["content"].startswith("测试记忆条目第0号")
    assert not similar[0]["content"].startswith("enc:")


# ── v0.5.0：冲突检测与裁决 / 摘要重算 / 自动记住标记 / 审计脱敏 / 导出声明 ──


def test_negation_mismatch_heuristic():
    """否定不一致启发式：恰一侧含否定标记才算冲突信号；
    「特别」等非否定词不误报。"""
    from memora.services.memory_service import _negation_mismatch

    assert _negation_mismatch("用户喜欢喝奶茶", "用户不喜欢喝奶茶")
    assert _negation_mismatch("用户喜欢喝咖啡", "用户没怎么喝咖啡")
    assert not _negation_mismatch("用户喜欢喝奶茶", "用户喜欢喝珍珠奶茶")
    # 语义级换说法冲突不在规则面内（已知局限，文档明示）
    assert not _negation_mismatch("用户住在杭州", "用户搬到上海了")
    assert not _negation_mismatch("特别喜欢喝奶茶", "喜欢喝奶茶")


async def test_conflict_candidate_inserted_with_negation_flip(svc):
    """v0.5.0 冲突检测：新记忆与已有记忆高度相似但否定不一致 →
    带 conflict_with 入库为候选；「自动确认」开着也必须经裁决
    （conf 0.95 + 模型路本会被自动确认，candidate 状态证明硬门槛）。"""
    svc.memories.insert({"id": "old1", "type": "preference",
                         "content": "用户喜欢喝奶茶", "confidence": 0.9,
                         "status": "confirmed"})
    svc.settings.set("memory_auto_confirm", True)
    svc.memory_service._llm = lambda: _FakeExtractLLM([
        {"type": "preference", "content": "用户不喜欢喝奶茶",
         "confidence": 0.95, "sensitivity": "normal"},
    ])
    # transcript 用中性文本：避开「我不喜欢…」等规则句式（规则路会
    # 额外抽取，干扰「恰好一条冲突候选」的断言）
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "其实我改主意了"}], ["m1"])
    assert len(inserted) == 1
    m = inserted[0]
    assert m["status"] == "candidate"
    assert m["conflict_with"] == ["old1"]
    # list_all 附带冲突记忆详情（前端裁决对话框并排展示用）
    listed = {x["id"]: x for x in svc.memory_service.list_all()}
    assert listed[m["id"]]["conflicts"][0]["id"] == "old1"


async def test_duplicate_and_similar_still_skipped(svc):
    """去重语义回归：包含关系（真重复）与相似但无冲突信号的候选
    都静默跳过，不产生语义重复膨胀。"""
    svc.memories.insert({"id": "old1", "type": "preference",
                         "content": "用户喜欢喝奶茶", "confidence": 0.9,
                         "status": "confirmed"})
    svc.memory_service._llm = lambda: _FakeExtractLLM([
        {"type": "preference", "content": "用户喜欢喝奶茶",
         "confidence": 0.95, "sensitivity": "normal"},    # 包含 → 真重复
        {"type": "preference", "content": "用户喜欢喝珍珠奶茶",
         "confidence": 0.95, "sensitivity": "normal"},    # 相似无冲突信号
    ])
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "闲聊"}], ["m1"])
    assert inserted == []


def test_resolve_conflict_three_actions(svc):
    """裁决三动作：merge（合并文本生效+旧删）/ overwrite（新生效+旧删）
    / coexist（双留）；非法动作、非冲突记忆、缺合并文本返回 None。"""
    def _mk(mid: str, content: str, old_id: str) -> None:
        svc.memories.insert({"id": mid, "type": "preference",
                             "content": content, "confidence": 0.6,
                             "status": "candidate",
                             "requires_confirmation": True,
                             "conflict_with": [old_id]})

    # merge：合并文本生效，冲突旧记忆软删除
    svc.memories.insert({"id": "old1", "type": "preference",
                         "content": "用户喜欢喝奶茶", "confidence": 0.9,
                         "status": "confirmed"})
    _mk("c1", "用户不喜欢喝奶茶", "old1")
    r = svc.memory_service.resolve_conflict(
        "c1", "merge", "用户以前喜欢喝奶茶，现在不喜欢了")
    assert r["status"] == "confirmed"
    assert r["content"] == "用户以前喜欢喝奶茶，现在不喜欢了"
    assert r["conflict_with"] == []
    assert svc.memories.get("old1")["status"] == "deleted"

    # overwrite：新记忆直接生效，旧记忆软删除
    svc.memories.insert({"id": "old2", "type": "fact",
                         "content": "用户住在杭州", "confidence": 0.9,
                         "status": "confirmed"})
    _mk("c2", "用户没住在杭州", "old2")
    r = svc.memory_service.resolve_conflict("c2", "overwrite")
    assert r["status"] == "confirmed" and r["conflict_with"] == []
    assert svc.memories.get("old2")["status"] == "deleted"

    # coexist：两条都保留
    svc.memories.insert({"id": "old3", "type": "emotion",
                         "content": "用户最近有点焦虑", "confidence": 0.9,
                         "status": "confirmed"})
    _mk("c3", "用户没有焦虑", "old3")
    assert svc.memory_service.resolve_conflict("c3", "bogus") is None
    r = svc.memory_service.resolve_conflict("c3", "coexist")
    assert r["status"] == "confirmed"
    assert svc.memories.get("old3")["status"] == "confirmed"

    # 非法输入：非冲突记忆 / merge 缺合并文本 / 已裁决记忆
    assert svc.memory_service.resolve_conflict("old1", "merge", "x") is None
    _mk("c4", "测试缺合并文本", "old3")
    assert svc.memory_service.resolve_conflict("c4", "merge", "") is None
    assert svc.memory_service.resolve_conflict("c3", "overwrite") is None


def test_resolve_conflict_api(tmp_path):
    """API：POST /memories/{id}/resolve-conflict；已裁决与非冲突记忆 404。"""
    from fastapi.testclient import TestClient

    from memora.api import create_app

    s = Services(data_dir=tmp_path, db_path=tmp_path / "conflict.db")
    try:
        s.memories.insert({"id": "o1", "type": "preference",
                           "content": "用户喜欢喝奶茶", "confidence": 0.9,
                           "status": "confirmed"})
        s.memories.insert({"id": "n1", "type": "preference",
                           "content": "用户不喜欢喝奶茶", "confidence": 0.6,
                           "status": "candidate",
                           "requires_confirmation": True,
                           "conflict_with": ["o1"]})
        app = create_app(s)
        with TestClient(app) as c:
            r = c.post("/api/v1/memories/n1/resolve-conflict",
                       json={"action": "coexist"})
            assert r.status_code == 200
            assert r.json()["memory"]["status"] == "confirmed"
            # 已裁决（conflict_with 已清）→ 404
            assert c.post("/api/v1/memories/n1/resolve-conflict",
                          json={"action": "coexist"}).status_code == 404
            # 非冲突记忆 → 404
            r = c.post("/api/v1/memories/o1/resolve-conflict",
                       json={"action": "merge", "merged_content": "x"})
            assert r.status_code == 404
    finally:
        s.close()


def test_memory_change_refreshes_persona_summary(svc):
    """v0.5.0：确认/删除记忆后人格 memory_summary 自动重算（钩子接线），
    摘要不残留已失效的记忆。"""
    svc.memories.insert({"id": "c1", "type": "fact",
                         "content": "用户喜欢喝奶茶", "confidence": 0.6,
                         "status": "candidate", "requires_confirmation": True})
    summary = (svc.persona_service.get_or_create()["persona"]
               .get("memory_summary") or {})
    assert "用户喜欢喝奶茶" not in summary.get("key_facts", [])
    svc.memory_service.confirm("c1")
    summary = (svc.persona_service.get_or_create()["persona"]
               .get("memory_summary") or {})
    assert "用户喜欢喝奶茶" in summary.get("key_facts", [])
    svc.memory_service.delete("c1")
    summary = (svc.persona_service.get_or_create()["persona"]
               .get("memory_summary") or {})
    assert "用户喜欢喝奶茶" not in summary.get("key_facts", [])


async def test_rule_memory_marked_auto_remembered(svc):
    """v0.5.0：规则路记忆携带 source=rule 并自动确认生效——
    前端据此显示「自动记住」标记（可一键删除撤销）。"""
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "我的生日是3月8日"}], ["m1"])
    assert inserted
    m = inserted[0]
    assert m["source"] == "rule"
    assert m["status"] == "confirmed"  # 高置信非敏感 → 自动记住
    listed = svc.memory_service.list_all()
    assert listed[0]["source"] == "rule"


async def test_audit_events_never_contain_memory_content(svc):
    """v0.5.0 审计隐私加固：全生命周期（抽取/确认/编辑/禁用/删除）
    审计事件都不写记忆正文。"""
    import json

    secret = "用户喜欢喝奶茶"
    svc.memory_service._llm = lambda: _FakeExtractLLM([
        {"type": "preference", "content": secret,
         "confidence": 0.9, "sensitivity": "normal"},
    ])
    inserted = await svc.memory_service.extract(
        "s1", [{"role": "user", "content": "闲聊"}], ["m1"])
    assert inserted and inserted[0]["status"] == "candidate"
    mid = inserted[0]["id"]
    svc.memory_service.confirm(mid)
    svc.memory_service.update_content(mid, secret + "第二版")
    svc.memory_service.disable(mid)
    svc.memory_service.delete(mid)
    events = svc.audit.list_events(limit=200)
    assert events
    for ev in events:
        blob = json.dumps(ev.get("detail") or {}, ensure_ascii=False)
        assert secret not in blob


def test_export_contains_plaintext_notice(svc):
    """v0.5.0：导出数据开头携带明文警示声明（privacy_notice）。"""
    data = svc.export_all()
    assert "明文" in data.get("privacy_notice", "")


def test_stats_include_scope_and_source(svc):
    """v0.6.0 作用域/来源统计：未删除记忆的分布（治理视图口径），
    已删除记忆不计入。"""
    svc.memories.insert({"id": "g1", "type": "fact", "content": "用户喜欢喝奶茶",
                         "confidence": 0.9, "status": "confirmed",
                         "scope": "global", "source": "rule"})
    svc.memories.insert({"id": "s1", "type": "fact", "content": "用户住在杭州",
                         "confidence": 0.9, "status": "candidate",
                         "requires_confirmation": True,
                         "scope": "session", "source": "llm"})
    svc.memories.insert({"id": "d1", "type": "fact", "content": "用户喜欢喝咖啡",
                         "confidence": 0.9, "status": "confirmed",
                         "scope": "global", "source": "rule"})
    svc.memories.delete("d1")  # 软删除 → 不计入作用域/来源统计
    st = svc.memory_service.stats()
    assert st["by_scope"]["global"] == 1
    assert st["by_scope"]["session"] == 1
    assert st["by_source"]["rule"] == 1
    assert st["by_source"]["llm"] == 1
    # 历史数据（无 source）归入 legacy 口径
    svc.memories.insert({"id": "l1", "type": "fact", "content": "用户养猫",
                         "confidence": 0.9, "status": "confirmed"})
    st2 = svc.memory_service.stats()
    assert st2["by_source"]["legacy"] == 1
