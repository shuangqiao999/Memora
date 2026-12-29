"""时间感知验收（v0.17.4）：LLM 自身没有时钟，系统提示词必须注入本机
当前日期/星期/时刻，防止白天问候幻觉出「这么晚还没睡」之类的时段错位；
是否在回复中提及日期时间视语境而定，不强制（TIME_USAGE_RULES 约束）。

覆盖：编译层注入（固定时间/默认本机时钟/位置/规则文案）、编排层集成
（UI 聊天与 QQ 共用 orchestrator.chat）、主动关心问候同路径生效。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from memora.services import proactive_service
from memora.services.container import Services


class FakeLLM:
    """替身模型：记录收到的消息并返回固定回复。"""

    def __init__(self, reply: str = "我在的，慢慢说。"):
        self.reply = reply
        self.stream_calls: list[list[dict]] = []
        self.last_messages: list[dict] = []

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024,
                          scene="unknown"):
        self.stream_calls.append(messages)
        yield self.reply

    async def chat(self, messages, temperature=0.7, max_tokens=2048,
                   scene="unknown"):
        self.last_messages = messages
        return self.reply

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048,
                        scene="unknown"):
        return []


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "time_aware.db")
    yield s
    s.close()


def _compile(svc, **kw) -> str:
    persona = svc.persona_service.get_or_create()["persona"]
    return svc.persona_service.compile_system_prompt(persona, **kw)


# ── 编译层：注入内容 ──

def test_compile_injects_fixed_time(svc):
    # 2026-03-14 是星期六（与 2026-12-29 星期二互相印证）
    prompt = _compile(svc, now=datetime(2026, 3, 14, 9, 5))
    assert "【当前时间】" in prompt
    assert "2026年3月14日" in prompt
    assert "星期六" in prompt
    assert "09:05" in prompt


def test_time_block_always_present(svc):
    # 无摘要/情绪/记忆/话题时时间块也必须在（回归护栏：不得被条件门跳过）
    prompt = _compile(svc)
    assert "【当前时间】" in prompt


def test_default_uses_local_clock(svc):
    # 不传 now 时用本机时钟：今天的日期必须出现（离线、不联网取时）
    prompt = _compile(svc)
    today = datetime.now()
    assert f"{today.year}年{today.month}月{today.day}日" in prompt


def test_usage_rules_not_forced(svc):
    prompt = _compile(svc)
    assert "时间感知规则" in prompt
    assert "本机时钟" in prompt
    assert "视语境而定" in prompt
    assert "不要每轮主动报时" in prompt
    # 时段匹配的正反例都要在模板里（白天/深夜两个方向）
    assert "这么晚还没睡" in prompt
    assert "起得真早" in prompt


def test_time_block_position(svc):
    # 顺序：安全策略（最高优先级）→ 时间感知 → 人格设定（事实在风格之前）
    prompt = _compile(svc)
    i_safety = prompt.index("安全策略")
    i_time = prompt.index("【当前时间】")
    i_persona = prompt.index("【你的人格设定】")
    assert i_safety < i_time < i_persona


# ── 编排层集成（UI 聊天 / QQ 机器人共用 orchestrator.chat）──

async def test_orchestrator_system_prompt_has_time(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]

    async for _ in svc.orchestrator.chat("", "今天好累"):
        pass

    assert fake.stream_calls, "编排器应至少发起一次模型调用"
    prompt = fake.stream_calls[0][0]["content"]
    assert "【当前时间】" in prompt
    today = datetime.now()
    assert f"{today.year}年{today.month}月{today.day}日" in prompt


# ── 主动关心：问候时段错位的高发场景，同一路径必须生效 ──

async def test_proactive_prompt_has_time(svc):
    fake = FakeLLM(reply="今天过得怎么样呀？")
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    svc.llm_configured = lambda: True  # type: ignore[method-assign]
    svc.settings.set("proactive_enabled", True)
    sess = svc.session_service.create("普通会话")
    svc.session_service.add_user_message(sess["id"], "今天加班好累")

    ok = await proactive_service.run(svc)
    assert ok is True

    prompt = fake.last_messages[0]["content"]
    assert "【当前时间】" in prompt
    today = datetime.now()
    assert f"{today.year}年{today.month}月{today.day}日" in prompt
