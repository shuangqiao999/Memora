"""消息重新生成验收（v0.9.0）：替换最后回复、拒绝非法目标、不重复落库。"""
from __future__ import annotations

import pytest

from memora.services.container import Services


class FakeLLM:
    def __init__(self, replies: list[str] | None = None):
        self.replies = replies or ["第一次回复", "重新生成的回复"]
        self.call = 0
        self.stream_calls: list[list[dict]] = []

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024, scene="unknown"):
        self.stream_calls.append(messages)
        self.call += 1
        yield self.replies[min(self.call - 1, len(self.replies) - 1)]

    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown"):
        return "（模拟）"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        return []


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "regen.db")
    yield s
    s.close()


async def _chat_once(svc, fake, text="今天好累", sid=""):
    events = []
    async for ev in svc.orchestrator.chat(sid, text):
        events.append(ev)
    done = next(e for e in events if e["event"] == "done")
    return done["data"]["session_id"]


async def test_regenerate_replaces_last_reply(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = await _chat_once(svc, fake)
    msgs = svc.sessions.get_recent_messages(sid, 10)
    old_id = msgs[-1]["message_id"]
    assert msgs[-1]["content"] == "第一次回复"

    events = []
    async for ev in svc.orchestrator.chat(sid, "", regenerate_message_id=old_id):
        events.append(ev)
    meta = next(e for e in events if e["event"] == "meta")
    assert meta["data"]["regenerated"] is True
    assert "done" in [e["event"] for e in events]

    msgs2 = svc.sessions.get_recent_messages(sid, 10)
    assert len(msgs2) == 2  # 用户消息不重复，旧回复被替换
    assert msgs2[-1]["role"] == "assistant"
    assert msgs2[-1]["content"] == "重新生成的回复"
    assert msgs2[-1]["message_id"] != old_id
    assert msgs2[0]["content"] == "今天好累"  # 原提问保留
    # 系统提示词以原提问为最后一条用户消息
    last_user = fake.stream_calls[-1][-1]
    assert last_user["role"] == "user" and last_user["content"] == "今天好累"


async def test_regenerate_rejects_middle_message(svc):
    fake = FakeLLM(replies=["A", "B", "C"])
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = await _chat_once(svc, fake, "第一条")
    await _chat_once(svc, fake, "第二条", sid=sid)  # 同会话续聊
    msgs = svc.sessions.get_recent_messages(sid, 10)
    assert len(msgs) == 4  # 用户/AI 各两条，确认续聊生效
    first_reply = [m for m in msgs if m["role"] == "assistant"][0]["message_id"]

    events = []
    async for ev in svc.orchestrator.chat(sid, "", regenerate_message_id=first_reply):
        events.append(ev)
    err = next((e for e in events if e["event"] == "error"), None)
    assert err is not None and "最后一条" in err["data"]["message"]


async def test_regenerate_rejects_unknown_message(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = await _chat_once(svc, fake)
    events = []
    async for ev in svc.orchestrator.chat(sid, "", regenerate_message_id="不存在"):
        events.append(ev)
    err = next((e for e in events if e["event"] == "error"), None)
    assert err is not None and "不存在" in err["data"]["message"]


async def test_regenerate_rejects_user_message_target(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = await _chat_once(svc, fake)
    msgs = svc.sessions.get_recent_messages(sid, 10)
    user_id = msgs[0]["message_id"]
    events = []
    async for ev in svc.orchestrator.chat(sid, "", regenerate_message_id=user_id):
        events.append(ev)
    err = next((e for e in events if e["event"] == "error"), None)
    assert err is not None  # 用户消息不能作为重新生成目标


async def test_regenerate_api_endpoint(client):
    # 未配置模型：重新生成走引导提示路径，旧回复仍被替换
    r = client.get("/api/v1/sessions")
    sid = r.json()["sessions"][0]["id"] if r.json()["sessions"] else None
    if sid is None:
        sid = client.post("/api/v1/sessions", json={"title": ""}
                          ).json()["session"]["id"]
    client.post("/api/v1/chat/stream",
                json={"session_id": sid, "message": "在吗"})
    msgs = client.get(f"/api/v1/sessions/{sid}").json()["messages"]
    assert msgs  # 至少用户消息
    r = client.post("/api/v1/chat/stream",
                    json={"session_id": sid, "message": "",
                          "regenerate": msgs[-1]["message_id"]})
    assert r.status_code == 200
    assert "event:" in r.text


async def test_regenerate_crisis_no_duplicate_user_message(svc):
    """v0.17.1（L1）：regenerate 模式的危机模板快路复用既有用户消息，
    不再重复落库（此前无条件 add_user_message，会话历史出现重复提问，
    且后续上下文加载会带上重复内容）。"""
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    # 第一轮：高危危机 → 模板回复（不走模型）
    events = []
    async for ev in svc.orchestrator.chat("", "我真的不想活了，结束生命算了"):
        events.append(ev)
    done = next(e for e in events if e["event"] == "done")
    sid = done["data"]["session_id"]
    msgs = svc.sessions.get_recent_messages(sid, 10)
    assert len(msgs) == 2
    old_id = msgs[-1]["message_id"]

    # 第二轮：重新生成该危机回复 → 仍走模板快路
    events2 = []
    async for ev in svc.orchestrator.chat(sid, "",
                                          regenerate_message_id=old_id):
        events2.append(ev)
    assert "done" in [e["event"] for e in events2]

    msgs2 = svc.sessions.get_recent_messages(sid, 10)
    users = [m for m in msgs2 if m["role"] == "user"]
    assert len(users) == 1   # 用户消息仍只有一条（此前会重复落库）
    assert fake.stream_calls == []  # 危机快路依然不走模型自由生成


async def test_regenerate_uses_question_before_target(svc):
    """v0.17.1（L2）：重新生成的提问 = 目标回复之前紧邻的用户消息。

    此前取全会话最后一条用户消息（users[-1]）：目标回复之后若存在孤儿
    提问（如上一条消息模型调用失败、提问已落库但未产生回复），会拿孤儿
    提问重跑——重新生成的结果答非所问，原提问永远得不到回答。"""
    fake = FakeLLM(replies=["A", "B", "C"])
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = await _chat_once(svc, fake, "第一个问题")
    msgs = svc.sessions.get_recent_messages(sid, 10)
    target = [m for m in msgs if m["role"] == "assistant"][-1]["message_id"]

    # 模拟孤儿提问：用户消息已落库，但模型调用失败、没有产生回复
    svc.session_service.add_user_message(sid, "孤儿问题", "t-orphan")

    events = []
    async for ev in svc.orchestrator.chat(sid, "", regenerate_message_id=target):
        events.append(ev)
    assert "done" in [e["event"] for e in events]

    # 重跑提问必须是「第一个问题」（目标回复紧邻的提问），而非孤儿提问；
    # 且孤儿消息被截断出上下文——提问只出现一次（不重复）
    prompt = fake.stream_calls[-1]
    users_in_prompt = [m["content"] for m in prompt if m["role"] == "user"]
    assert users_in_prompt == ["第一个问题"]
    msgs2 = svc.sessions.get_recent_messages(sid, 10)
    assert msgs2[-1]["role"] == "assistant"
    assert msgs2[-1]["content"] == "B"  # 新回复正常落库

