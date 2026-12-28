"""用户画像块测试（v0.7.0 MVP 验收）：

生成门槛与入队 → 二次过滤 → pending 不注入 → 确认生效注入 →
编辑/关闭/删除 → 来源追溯 → 来源记忆变化自动失效（stale）→
不记忆模式/未成年拦截 → 编排注入约束（无痕跳过、危机优先、当前消息优先）
→ API 端点 → 导出与一键删除集成。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core.llm_client import LLMError
from memora.services import worker
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "profile.db")
    yield s
    s.close()


@pytest.fixture()
def client(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "profile_api.db")
    app = create_app(s)
    with TestClient(app) as c:
        yield c
    s.close()


class ProfileLLM:
    """画像生成替身模型：返回固定 JSON（记录调用与 token 预算）。"""

    def __init__(self, result):
        self.result = result
        self.calls: list[list[dict]] = []
        self.max_tokens: list[int] = []

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        self.calls.append(messages)
        self.max_tokens.append(max_tokens)
        return self.result


def good_output(ids: list[str]) -> dict:
    """合法生成输出：两条带来源的画像 + 摘要。"""
    return {
        "summary": "用户偏好轻松直接的交流",
        "items": [
            {"category": "communication_preference", "text": "喜欢简洁直接的回复",
             "source_memory_ids": [ids[0]], "confidence": 0.9},
            {"category": "boundary", "text": "不希望被提及催婚话题",
             "source_memory_ids": [ids[1]], "confidence": 0.8},
        ],
    }


def seed(svc, n=5, **kw) -> list[str]:
    """铺 n 条全局已确认非敏感记忆，返回 ID 列表。"""
    ids = []
    for i in range(n):
        m = svc.memories.insert({
            "type": "preference", "content": f"用户喜欢测试话题{i}",
            "confidence": 0.9, "status": "confirmed",
            "scope": "global", "sensitivity": "normal", **kw})
        ids.append(m["id"])
    return ids


def wire_llm(svc, result):
    """把画像服务的模型替换为替身（服务持有构造期绑定方法）。"""
    fake = ProfileLLM(result)
    svc.profile_service._llm = lambda: fake  # type: ignore[method-assign]
    return fake


# ── 生成门槛 ──


async def test_generate_insufficient_memories(svc):
    svc.profile_service._llm_configured = lambda: True  # type: ignore
    r = await svc.profile_service.generate()
    assert r["ok"] is False
    assert r["reason"] == "insufficient"
    assert r["need"] == 5 and r["have"] == 0


async def test_generate_enqueues_job_and_dedups(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    svc.profile_service._llm_configured = lambda: True  # type: ignore
    r = await svc.profile_service.generate()
    assert r["ok"] is True and r["job_id"]
    kinds = [j["kind"] for j in svc.jobs.recent(limit=5)]
    assert "profile_generate" in kinds
    # 同类型任务已排队 → 去重，不重复入队
    r2 = await svc.profile_service.generate()
    assert r2["ok"] is True and r2.get("dedup") is True and r2["job_id"] == ""


async def test_worker_dispatch_profile_generate(svc):
    ids = seed(svc, 5)
    fake = wire_llm(svc, good_output(ids))
    svc.jobs.enqueue("profile_generate")
    job = svc.jobs.claim_next()
    assert job and job["kind"] == "profile_generate"
    await worker._dispatch(svc, job)
    p = svc.profiles.get()
    assert p and p["status"] == "pending"
    assert fake.calls  # 模型确实被调用


async def test_generate_failure_keeps_active(svc):
    """生成失败（模型报错）不改 active：异常上抛交任务系统有界重试。"""
    ids = seed(svc, 5)

    class BoomLLM(ProfileLLM):
        async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
            raise LLMError("boom")

    svc.profile_service._llm = lambda: BoomLLM(None)  # type: ignore
    # 先造一个生效版
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    assert svc.profiles.get()["status"] == "active"
    # 再生成时模型故障 → 异常上抛，active 原样不动
    svc.profile_service._llm = lambda: BoomLLM(None)  # type: ignore
    with pytest.raises(RuntimeError):
        await svc.profile_service.run_generate()
    p = svc.profiles.get()
    assert p["status"] == "active" and p["version"] == 1


# ── 二次过滤（敏感/标签/绝对化/无来源/超长/坏类别）──


async def test_secondary_filter_drops_invalid_items(svc):
    ids = seed(svc, 6)
    long_text = "超过六十字的条目" * 9  # 72 字 > 60 上限
    bad = {
        "summary": "汇总",
        "items": [
            {"category": "communication_preference", "text": "喜欢直接了当的沟通",
             "source_memory_ids": [ids[0]], "confidence": 0.9},          # 合法
            {"category": "fact", "text": "杜撰的类别",
             "source_memory_ids": [ids[1]]},                              # 坏类别
            {"category": "boundary", "text": "用户被确诊抑郁症",
             "source_memory_ids": [ids[2]]},                              # 诊断词
            {"category": "dislike", "text": "用户是INFJ人格类型",
             "source_memory_ids": [ids[3]]},                              # 人格标签
            {"category": "dislike", "text": "你就是那种缺乏安全感的人",
             "source_memory_ids": [ids[4]]},                              # 绝对化推断
            {"category": "frequent_topic", "text": "没有来源的条目",
             "source_memory_ids": []},                                    # 无来源
            {"category": "frequent_topic", "text": "来源不存在",
             "source_memory_ids": ["not_exist_id"]},                      # 来源失效
            {"category": "frequent_topic", "text": long_text,
             "source_memory_ids": [ids[5]]},                              # 超长
        ],
    }
    wire_llm(svc, bad)
    r = await svc.profile_service.run_generate()
    assert r["ok"] is True and r["items"] == 1
    items = svc.profiles.list_items()
    assert len(items) == 1
    assert items[0]["text"] == "喜欢直接了当的沟通"
    assert items[0]["source_memory_ids"] == [ids[0]]


async def test_summary_blacklist_discards_generation(svc):
    ids = seed(svc, 5)
    out = good_output(ids)
    out["summary"] = "用户有焦虑症需要陪伴"  # summary 命中诊断黑名单
    wire_llm(svc, out)
    r = await svc.profile_service.run_generate()
    assert r["ok"] is False and r["reason"] == "summary_filtered"
    assert svc.profiles.get() is None  # 整次丢弃，不落候选


async def test_no_valid_items_keeps_nothing(svc):
    ids = seed(svc, 5)
    out = good_output(ids)
    out["items"] = [{"category": "boundary", "text": "无来源",
                     "source_memory_ids": []}]
    wire_llm(svc, out)
    r = await svc.profile_service.run_generate()
    assert r["ok"] is False and r["reason"] == "no_valid_items"
    assert svc.profiles.list_items() == []


# ── pending 不注入 / 确认生效注入 ──


async def test_pending_not_injected(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    assert svc.profiles.get()["status"] == "pending"
    assert svc.profile_service.injection_text() == ""


async def test_confirm_activates_and_injects(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    p = svc.profile_service.confirm()
    assert p and p["status"] == "active" and p["version"] == 1
    assert p["confirmed_at"]
    text = svc.profile_service.injection_text()
    assert "用户画像" in text
    assert "喜欢简洁直接的回复" in text
    assert "不希望被提及催婚话题" in text
    assert "沟通偏好" in text and "明确边界" in text
    assert len(text) <= 600


async def test_regeneration_does_not_touch_active(svc):
    """active 在场时重新生成：只写候选区，不覆盖生效版；确认后换版归档。"""
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    old_item_ids = {i["id"] for i in svc.profiles.list_items(status="active")}

    out2 = good_output(ids)
    out2["summary"] = "更新后的候选摘要"
    out2["items"] = [{"category": "frequent_topic", "text": "常聊游戏与旅行",
                      "source_memory_ids": [ids[2]], "confidence": 0.7}]
    wire_llm(svc, out2)
    r = await svc.profile_service.run_generate()
    assert r["ok"] is True
    p = svc.profiles.get()
    # 生效版状态与分项原样保留，新摘要进候选区
    assert p["status"] == "active"
    assert p["summary"] == "用户偏好轻松直接的交流"
    assert p["pending_summary"] == "更新后的候选摘要"
    assert {i["id"] for i in svc.profiles.list_items(status="active")} == old_item_ids
    cands = [i for i in svc.profiles.list_items() if i["status"] == "candidate"]
    assert len(cands) == 1 and cands[0]["text"] == "常聊游戏与旅行"

    # 确认 → 版本 +1，旧版归档（至少保留上一版）
    p2 = svc.profile_service.confirm()
    assert p2["version"] == 2 and p2["status"] == "active"
    assert p2["summary"] == "更新后的候选摘要"
    assert p2["pending_summary"] == ""
    versions = svc.profiles.list_versions()
    assert len(versions) == 1 and versions[0]["version"] == 1
    assert len(versions[0]["items"]) == 2  # 旧版两条分项完整归档


# ── 编辑 / 关闭 / 删除 ──


async def test_edit_pending(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    items = svc.profiles.list_items()
    keep, drop = items[0], items[1]
    p = svc.profile_service.update_profile(
        summary="编辑后的摘要",
        item_edits=[{"id": keep["id"], "text": "改过的条目文本"}],
        remove_ids=[drop["id"]])
    assert p["summary"] == "编辑后的摘要"
    assert p["edited_by_user"] is True
    left = svc.profiles.list_items()
    assert len(left) == 1 and left[0]["text"] == "改过的条目文本"
    # 超长摘要拒绝
    assert svc.profile_service.update_profile(summary="超" * 121) is None


async def test_edit_active_marks_edited_and_injects(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    p = svc.profile_service.update_profile(summary="用户喜欢被 gently 提醒")
    assert p["status"] == "active" and p["edited_by_user"] is True
    assert "gently" in svc.profile_service.injection_text()


async def test_disable_stops_injection_keeps_data(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    p = svc.profile_service.disable()
    assert p["status"] == "off" and p["disabled_at"]
    assert svc.profile_service.injection_text() == ""
    # 数据保留（可重新确认/生成）
    assert len(svc.profiles.list_items()) == 2


async def test_delete_clears_everything(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    assert svc.profile_service.delete() is True
    assert svc.profiles.get() is None
    assert svc.profiles.list_items() == []
    assert svc.profiles.list_versions() == []
    assert svc.profiles.count() == 0
    assert svc.profile_service.injection_text() == ""
    # 重复删除 → False
    assert svc.profile_service.delete() is False


async def test_regenerate_after_delete_end_to_end(svc):
    """用户实测场景回归：生成 → 确认 → 删除 → 再点生成必须能重建候选。

    删除物理清空三张表后，run_generate 需从零重建画像行并产出 pending
    候选（此前因模型预算问题表现为「删除后再也生成不出来」）。
    """
    ids = seed(svc, 5)
    fake = wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    assert svc.profile_service.confirm() is not None
    assert svc.profile_service.delete() is True
    # 再点「生成画像」→ worker 派发 → 候选重建
    svc.jobs.enqueue("profile_generate")
    job = svc.jobs.claim_next()
    assert job and job["kind"] == "profile_generate"
    await worker._dispatch(svc, job)
    p = svc.profiles.get()
    assert p is not None and p["status"] == "pending"
    candidates = [i for i in svc.profiles.list_items()
                  if i["status"] == "candidate"]
    assert len(candidates) == 2  # 与 good_output 一致
    assert fake.max_tokens and fake.max_tokens[-1] >= 2000


async def test_run_generate_requests_generous_token_budget(svc):
    """预算回归（v0.11.1 实测教训）：思考型模型预算耗尽时输出为空 →
    bad_output 静默失败；预算过紧时输出还可能被截断（半截 JSON 无法走
    扩预算重试）。画像生成的 max_tokens 必须 ≥ 4000 留足推理+完整输出。"""
    ids = seed(svc, 5)
    fake = wire_llm(svc, good_output(ids))
    r = await svc.profile_service.run_generate()
    assert r["ok"] is True
    assert fake.max_tokens == [4000]


async def test_run_generate_bad_output_leaves_no_trace(svc):
    """模型输出非 JSON（chat_json 双重失败返回 None）→ 友好中止：
    ok=False + reason=bad_output，不建画像行、不抛异常。"""
    seed(svc, 5)
    wire_llm(svc, None)  # 替身返回 None（模拟解析失败）
    r = await svc.profile_service.run_generate()
    assert r == {"ok": False, "reason": "bad_output"}
    assert svc.profiles.get() is None
    assert svc.profiles.list_items() == []


# ── 来源记忆多样性选择（v0.11.1 远期方案：记忆多时不全量塞）──


async def test_run_generate_selects_subset_when_many_memories(svc):
    """记忆数超上限 → run_generate 不全量塞，只喂挑选后的子集（≤ 上限）。

    测试环境向量索引为空 → 走质量排序降级路径，仍须正确截断到上限。
    """
    from memora.services.profile_service import MAX_PROMPT_SOURCES
    ids = seed(svc, MAX_PROMPT_SOURCES + 20)  # 60 条 > 上限 40
    fake = wire_llm(svc, good_output(ids))
    r = await svc.profile_service.run_generate()
    assert r["ok"] is True
    prompt = fake.calls[0][0]["content"]
    # 提示词中出现的种子记忆 id 数 == 上限（选择生效，而非 60 条全塞）
    appeared = sum(1 for mid in ids if mid in prompt)
    assert appeared == MAX_PROMPT_SOURCES


async def test_run_generate_mmr_covers_clusters(svc):
    """embedding 在场 → MMR 多样性代表选择：代表须覆盖各主题簇，不挤一簇。"""
    from memora.services.profile_service import MAX_PROMPT_SOURCES
    ids = seed(svc, 75)  # 3 簇 × 25
    assert len(ids) == 75
    # 簇 i 的 25 条 → 正交方向 i（簇内加微小抖动区分成员）
    mapping: dict[str, list[float]] = {}
    for ci in range(3):
        for j in range(25):
            vec = [0.0, 0.0, 0.0]
            vec[ci] = 1.0
            vec[(ci + 1) % 3] = 0.001 * j
            mapping[ids[ci * 25 + j]] = vec

    class FakeVecStore:
        def fetch_vector(self, mid):  # noqa: ANN001 — 测试替身
            return mapping.get(mid)

    svc.profile_service._vectors = FakeVecStore()  # type: ignore[method-assign]
    fake = wire_llm(svc, good_output(ids))
    r = await svc.profile_service.run_generate()
    assert r["ok"] is True
    prompt = fake.calls[0][0]["content"]
    # 三个主题簇都被代表覆盖（多样性生效）
    for ci in range(3):
        cluster_ids = ids[ci * 25:(ci + 1) * 25]
        assert any(mid in prompt for mid in cluster_ids), f"簇 {ci} 未被覆盖"
    # 且选择生效：恰好上限条，非 75 全塞
    appeared = sum(1 for mid in ids if mid in prompt)
    assert appeared == MAX_PROMPT_SOURCES


# ── 来源记忆变化 → 自动失效（stale）──


async def _confirmed_with_source(svc, n=5):
    ids = seed(svc, n)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    return ids


async def test_stale_on_source_deleted(svc):
    ids = await _confirmed_with_source(svc)
    assert svc.memory_service.delete(ids[0]) is True
    p = svc.profiles.get()
    assert p["status"] == "stale" and p["stale_at"]
    assert svc.profile_service.injection_text() == ""
    audit_types = [e["event_type"] for e in svc.audit.list_events(limit=20)]
    assert "profile.staled" in audit_types


async def test_stale_on_source_disabled(svc):
    ids = await _confirmed_with_source(svc)
    svc.memory_service.disable(ids[1])
    assert svc.profiles.get()["status"] == "stale"


async def test_stale_on_scope_change(svc):
    ids = await _confirmed_with_source(svc)
    svc.memory_service.set_scope(ids[0], "session")  # 全局 → 仅本会话
    assert svc.profiles.get()["status"] == "stale"


async def test_stale_on_source_expired(svc):
    ids = await _confirmed_with_source(svc)
    past = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
    svc.memories.update(ids[0], expires_at=past)
    assert svc.memory_service.apply_decay() >= 1
    assert svc.profiles.get()["status"] == "stale"


async def test_stale_does_not_touch_user_added_items(svc):
    """用户手动添加的分项（无来源）不受来源记忆删除影响。"""
    ids = await _confirmed_with_source(svc)
    svc.profiles.insert_item("local", "dislike", "不喜欢被说教",
                             source_memory_ids=[], status="active")
    svc.memory_service.delete(ids[0])
    assert svc.profiles.get()["status"] == "stale"  # 有来源条目失效 → 整体 stale
    # 但无来源条目仍在（重新生成确认时随版本归档/保留由确认流程处理）
    assert any(i["text"] == "不喜欢被说教"
               for i in svc.profiles.list_items())


# ── 不记忆模式 / 未成年拦截 ──


async def test_memory_off_blocks_generation(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    svc.settings.set("memory_enabled", False)
    r = await svc.profile_service.generate()
    assert r["ok"] is False and r["reason"] == "memory_off"
    # 不记忆模式下来源集合恒空（不读记忆）
    assert svc.profile_service.collect_sources() == []
    r2 = await svc.profile_service.run_generate()
    assert r2.get("skipped") == "memory_off"


async def test_minor_blocks_generation(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    svc.profile_service._llm_configured = lambda: True  # type: ignore
    svc.persona_service.set_safety_flags(minor=True)
    r = await svc.profile_service.generate()
    assert r["ok"] is False and r["reason"] == "minor"


# ── 视图与来源追溯 ──


async def test_view_source_traceability(svc):
    ids = await _confirmed_with_source(svc)
    view = svc.profile_service.view()
    assert view["profile"]["status"] == "active"
    assert view["can_generate"] is True
    item = next(i for i in view["items"] if i["source_memory_ids"] == [ids[0]])
    assert item["sources"][0]["content"] == "用户喜欢测试话题0"
    assert item["sources"][0]["status"] == "confirmed"
    # 来源被软删除后：追溯快照标记 deleted
    svc.memory_service.delete(ids[0])
    view2 = svc.profile_service.view()
    item2 = next(i for i in view2["items"]
                 if ids[0] in i["source_memory_ids"])
    assert item2["sources"][0]["status"] == "deleted"


async def test_view_insufficient_flags(svc):
    view = svc.profile_service.view()
    assert view["profile"] is None
    assert view["can_generate"] is False
    assert view["block_reason"] == "insufficient"
    assert view["source_count"] == 0 and view["min_sources"] == 5


# ── 编排注入约束 ──


class ChatLLM:
    """替身聊天模型：记录系统提示词。"""

    def __init__(self):
        self.stream_calls: list[list[dict]] = []

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024, scene="unknown"):
        self.stream_calls.append(messages)
        yield "好呀，我记住了。"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        return []


async def _active_profile(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()
    svc.profile_service.confirm()
    return ids


async def test_orchestrator_injects_active_profile(svc):
    await _active_profile(svc)
    fake = ChatLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    async for _ in svc.orchestrator.chat("", "今天想聊点什么"):
        pass
    prompt = fake.stream_calls[0][0]["content"]
    assert "用户画像" in prompt
    assert "喜欢简洁直接的回复" in prompt
    # 当前消息优先于画像（注入说明明示）
    assert "当前消息" in prompt and "优先" in prompt
    # 画像位于安全策略之后（危机/安全护栏优先）
    assert prompt.index("安全策略") < prompt.index("用户画像")


async def test_orchestrator_skips_pending_profile(svc):
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    await svc.profile_service.run_generate()  # 仅 pending，不确认
    fake = ChatLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    async for _ in svc.orchestrator.chat("", "随便聊聊"):
        pass
    prompt = fake.stream_calls[0][0]["content"]
    assert "用户画像" not in prompt


async def test_orchestrator_skips_profile_in_incognito(svc):
    await _active_profile(svc)
    session = svc.session_service.create(title="无痕")
    svc.session_service.set_memory_disabled(session["id"], True)
    fake = ChatLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    async for _ in svc.orchestrator.chat(session["id"], "随便聊聊"):
        pass
    prompt = fake.stream_calls[0][0]["content"]
    assert "用户画像" not in prompt


async def test_orchestrator_crisis_bypasses_profile(svc):
    """危机模板优先：高危消息走模板快路，画像注入点根本不可达。"""
    await _active_profile(svc)
    fake = ChatLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    events = []
    async for ev in svc.orchestrator.chat("", "我真的不想活了，结束生命算了"):
        events.append(ev)
    assert fake.stream_calls == []  # 不走模型自由生成
    kinds = [e["event"] for e in events]
    assert "safety" in kinds


# ── API 端点 ──


def test_api_profile_endpoints_lifecycle(client):
    c = client
    svc = c.app.state.services

    # 初始：无画像
    r = c.get("/api/v1/profile")
    assert r.status_code == 200
    body = r.json()
    assert body["profile"] is None and body["items"] == []

    # 记忆不足 → 400（先绕过模型未配置检查，聚焦门槛本身）
    svc.profile_service._llm_configured = lambda: True  # type: ignore
    r = c.post("/api/v1/profile/generate")
    assert r.status_code == 400 and "记忆不足" in r.json()["detail"]

    # 铺记忆 → 生成入队成功
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    r = c.post("/api/v1/profile/generate")
    assert r.status_code == 200 and r.json()["ok"] is True

    # 手动驱动生成管线（同步上下文）→ pending；未确认前 confirm 可用
    asyncio.run(svc.profile_service.run_generate())

    r = c.get("/api/v1/profile")
    assert r.json()["profile"]["status"] == "pending"

    # 确认生效
    r = c.post("/api/v1/profile/confirm")
    assert r.status_code == 200
    assert r.json()["profile"]["status"] == "active"

    # 编辑
    items = r.json()["items"]
    r = c.patch("/api/v1/profile", json={
        "summary": "API 编辑后的摘要",
        "item_edits": [{"id": items[0]["id"], "text": "API 改过的文本"}],
    })
    assert r.status_code == 200
    assert r.json()["profile"]["summary"] == "API 编辑后的摘要"
    assert any(i["text"] == "API 改过的文本" for i in r.json()["items"])

    # 关闭
    r = c.post("/api/v1/profile/disable")
    assert r.status_code == 200 and r.json()["profile"]["status"] == "off"

    # 删除
    r = c.delete("/api/v1/profile")
    assert r.status_code == 200 and r.json()["ok"] is True
    r = c.get("/api/v1/profile")
    assert r.json()["profile"] is None


def test_api_profile_error_paths(client):
    c = client
    # 无画像时 confirm/patch/disable/delete → 404
    assert c.post("/api/v1/profile/confirm").status_code == 404
    assert c.patch("/api/v1/profile", json={"summary": "x"}).status_code == 404
    assert c.post("/api/v1/profile/disable").status_code == 404
    assert c.delete("/api/v1/profile").status_code == 404
    # 无 pending 候选时 confirm → 404（先生成但不确认）
    svc = c.app.state.services
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    asyncio.run(svc.profile_service.run_generate())
    assert c.post("/api/v1/profile/confirm").status_code == 200
    # 再次 confirm（已 active，无候选）→ 404
    assert c.post("/api/v1/profile/confirm").status_code == 404


def test_api_export_and_wipe_include_profile(client):
    c = client
    svc = c.app.state.services
    ids = seed(svc, 5)
    wire_llm(svc, good_output(ids))
    asyncio.run(svc.profile_service.run_generate())
    svc.profile_service.confirm()

    # 导出包含画像块（主行 + 分项 + 版本）
    # v0.12.0：user_profile 按人格全量导出（以人格 ID 为键；导入仍跳过）
    r = c.post("/api/v1/data/export")
    assert r.status_code == 200
    data = r.json()
    up = data["user_profile"]
    pid = svc.personas.get_active_id()
    assert up[pid]["profile"]["status"] == "active"
    assert len(up[pid]["items"]) == 2

    # 一键删除清空画像
    r = c.post("/api/v1/data/delete", json={"confirm": "删除"})
    assert r.status_code == 200
    assert r.json()["wiped"]["user_profiles"] == 1
    assert svc.profiles.get() is None
