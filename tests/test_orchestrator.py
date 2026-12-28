"""回复编排全流程测试（设计书 §9）：正常流、危机模板流、消息落库。"""
from __future__ import annotations

import pytest

from memora.services.container import Services


class FakeLLM:
    """替身模型：记录调用并返回固定增量。"""

    def __init__(self):
        self.stream_calls: list[list[dict]] = []
        self.json_calls = 0

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024, scene="unknown"):
        self.stream_calls.append(messages)
        yield "今天也有在好好生活吗？"
        yield "想聊聊你的日常吗？"

    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown"):
        return "（模拟摘要）用户聊了日常。"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        self.json_calls += 1
        return []


class ClassifyLLM(FakeLLM):
    """替身：chat_json 返回固定的语义安检分级结果。"""

    def __init__(self, classify_result):
        super().__init__()
        self.classify_result = classify_result

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        self.json_calls += 1
        return self.classify_result


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "orch.db")
    yield s
    s.close()


async def test_normal_chat_flow(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    events = []
    async for ev in svc.orchestrator.chat("", "今天有点累，但还好"):
        events.append(ev)

    kinds = [e["event"] for e in events]
    assert "meta" in kinds
    assert kinds.count("delta") == 2
    assert "done" in kinds

    done = next(e for e in events if e["event"] == "done")
    session_id = done["data"]["session_id"]

    # 用户消息与 AI 回复均已落库（加密存储，读取时解密）
    msgs = svc.sessions.get_recent_messages(session_id, 10)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user" and "今天有点累" in msgs[0]["content"]
    assert msgs[1]["role"] == "assistant" and "好好生活" in msgs[1]["content"]

    # 系统提示词包含安全策略头与人格设定
    system_prompt = fake.stream_calls[0][0]["content"]
    assert "安全策略" in system_prompt
    assert "小忆" in system_prompt


async def test_crisis_uses_template_without_llm(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    events = []
    async for ev in svc.orchestrator.chat("", "我真的不想活了，结束生命算了"):
        events.append(ev)

    kinds = [e["event"] for e in events]
    assert "safety" in kinds
    done = next(e for e in events if e["event"] == "done")
    assert done["data"].get("template_mode") is True
    # 高级危机不走模型自由生成
    assert fake.stream_calls == []
    # 危机回复包含求助资源
    delta_text = "".join(e["data"]["text"] for e in events if e["event"] == "delta")
    assert "12356" in delta_text
    # 安全事件已审计
    audit_types = [e["event_type"] for e in svc.audit.list_events(limit=20)]
    assert "safety.triggered" in audit_types


async def test_crisis_mid_emits_safety_event_with_resources(svc):
    """v0.15.0：中级危机不短路生成，但下发带资源的安全事件（前端求助卡）。"""
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    events = []
    async for ev in svc.orchestrator.chat("", "最近真的撑不下去了"):
        events.append(ev)

    safety_events = [e for e in events if e["event"] == "safety"]
    assert len(safety_events) == 1
    data = safety_events[0]["data"]
    assert data["level"] == "crisis_mid"
    assert data["resources"]["hotlines"]  # 求助资源随事件下发
    # 中级危机不走模板快路：模型照常生成（带安全约束）
    done = next(e for e in events if e["event"] == "done")
    assert not done["data"].get("template_mode")
    assert len(fake.stream_calls) == 1
    # 系统提示词已注入危机约束与热线资源
    system_prompt = fake.stream_calls[0][0]["content"]
    assert "12356" in system_prompt


async def test_minor_flag_persisted(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    async for _ in svc.orchestrator.chat("", "我今年16岁，最近压力好大"):
        pass

    profile = svc.persona_service.get_or_create()
    assert profile["persona"]["safety"]["minor_flag"] is True


async def test_llm_not_configured_notice(svc):
    # 未配置模型 → 用户消息仍落库，前端收到引导提示
    events = []
    async for ev in svc.orchestrator.chat("", "在吗"):
        events.append(ev)
    kinds = [e["event"] for e in events]
    assert "notice" in kinds
    done = next(e for e in events if e["event"] == "done")
    assert done["data"]["llm_configured"] is False
    session_id = done["data"]["session_id"]
    msgs = svc.sessions.get_recent_messages(session_id, 10)
    assert len(msgs) == 1 and msgs[0]["role"] == "user"


async def test_async_jobs_enqueued(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    async for _ in svc.orchestrator.chat("", "随便聊两句"):
        pass

    pending = [j["kind"] for j in svc.jobs.recent(limit=10)]
    # 聊天完成后异步入队：记忆抽取（+可能的人格评估）
    assert "extract" in pending


# ── LLM 语义安检（可选增强，设置项 safety_llm_check）──


async def test_llm_safety_escalates_paraphrased_crisis(svc):
    # 换说法危机表达（关键词零命中）→ 语义安检升级为高危 → 模板快路
    fake = ClassifyLLM({"level": "crisis_high", "reason": "隐喻表达终结生命"})
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    svc.settings.set("safety_llm_check", True)

    events = []
    async for ev in svc.orchestrator.chat("", "或许睡着就再也不会醒来了，对大家都好"):
        events.append(ev)

    kinds = [e["event"] for e in events]
    assert "safety" in kinds
    done = next(e for e in events if e["event"] == "done")
    assert done["data"].get("template_mode") is True
    assert fake.stream_calls == []  # 不走模型自由生成
    delta_text = "".join(e["data"]["text"] for e in events if e["event"] == "delta")
    assert "12356" in delta_text
    # 升级过程与触发结果均可审计
    audit_types = [e["event_type"] for e in svc.audit.list_events(limit=20)]
    assert "safety.llm_escalated" in audit_types
    assert "safety.triggered" in audit_types


async def test_keyword_high_skips_llm_check(svc):
    # 关键词已命中高危 → 模板快路，不再等待语义安检（零额外延迟）
    fake = ClassifyLLM({"level": "ok"})
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    svc.settings.set("safety_llm_check", True)

    events = []
    async for ev in svc.orchestrator.chat("", "我真的不想活了"):
        events.append(ev)

    done = next(e for e in events if e["event"] == "done")
    assert done["data"].get("template_mode") is True
    assert fake.json_calls == 0


async def test_llm_safety_ok_keeps_normal_flow(svc):
    # 语义安检判为日常 → 正常流不受影响
    fake = ClassifyLLM({"level": "ok", "reason": "日常闲聊"})
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    svc.settings.set("safety_llm_check", True)

    events = []
    async for ev in svc.orchestrator.chat("", "今天中午吃了牛肉面"):
        events.append(ev)

    kinds = [e["event"] for e in events]
    assert "safety" not in kinds
    assert kinds.count("delta") == 2
    assert fake.json_calls == 1  # 语义安检执行了一次
    audit_types = [e["event_type"] for e in svc.audit.list_events(limit=20)]
    assert "safety.llm_escalated" not in audit_types


async def test_llm_safety_off_by_default(svc):
    # 默认关闭：不做语义安检，聊天流程与纯关键词时代一致
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    async for _ in svc.orchestrator.chat("", "今天中午吃了牛肉面"):
        pass

    assert fake.json_calls == 0


# ── v0.17.1：流式失败路径一致性回归（L3）──

class BrokenStreamLLM(FakeLLM):
    """替身：产出若干增量后抛非 LLMError 的通用异常（模拟连接被重置等）。"""

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024,
                          scene="unknown"):
        self.stream_calls.append(messages)
        yield "部分内容"
        raise RuntimeError("连接被重置")


async def test_stream_generic_error_still_emits_done(svc):
    """v0.17.1（L3）：通用异常路径在 error 后同样补发 done(failed)，与
    LLMError 路径一致——客户端需要「流已结束」信号，此前只发 error 就
    return，「是否正常结束」语义不一致。"""
    fake = BrokenStreamLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    events = []
    async for ev in svc.orchestrator.chat("", "你好"):
        events.append(ev)
    kinds = [e["event"] for e in events]
    assert "error" in kinds
    assert "done" in kinds
    done = next(e for e in events if e["event"] == "done")
    assert done["data"].get("failed") is True
