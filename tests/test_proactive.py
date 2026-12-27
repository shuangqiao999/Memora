"""主动关心验收（v0.9.0）：到期判断、入队去重、消息写入、无痕保护、失败上抛。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from memora.core.llm_client import LLMError
from memora.services import proactive_service
from memora.services.container import Services


class FakeLLM:
    def __init__(self, reply: str = "好久不见，最近过得怎么样呀？"):
        self.reply = reply
        self.calls = 0

    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        self.calls += 1
        return self.reply

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024):
        yield self.reply

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048):
        return []


class FailLLM:
    async def chat(self, messages, temperature=0.7, max_tokens=2048):
        raise LLMError("模拟模型故障")

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024):
        yield "x"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048):
        return []


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "proactive.db")
    yield s
    s.close()


def _with_history(s):
    """造出「有聊天基础」+ 模型可用的测试环境。"""
    sess = s.session_service.create("普通会话")
    s.session_service.add_user_message(sess["id"], "今天加班好累")
    s.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    s.llm_configured = lambda: True  # type: ignore[method-assign]
    return sess


def test_due_requires_enabled(svc):
    _with_history(svc)
    # 默认关闭 → 永不到期
    assert proactive_service.due(svc) is False


def test_due_requires_history(svc):
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    svc.llm_configured = lambda: True  # type: ignore[method-assign]
    # 无聊天记录 → 不发第一条垃圾消息
    assert proactive_service.due(svc) is False
    _with_history(svc)
    assert proactive_service.due(svc) is True


def test_due_respects_interval(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.settings.set("proactive_interval_hours", 8)
    # 刚发过 → 未到间隔
    svc.settings.set("proactive_last_at",
                     datetime.now().isoformat(timespec="seconds"))
    assert proactive_service.due(svc) is False
    # 9 小时前发过 → 到期
    old = (datetime.now() - timedelta(hours=9)).isoformat(timespec="seconds")
    svc.settings.set("proactive_last_at", old)
    assert proactive_service.due(svc) is True


def test_due_respects_memory_off(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.settings.set("memory_enabled", False)
    assert proactive_service.due(svc) is False


def test_maybe_enqueue_and_dedup(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    assert proactive_service.maybe_enqueue(svc) is True
    assert svc.jobs.has_pending("proactive")
    # 已有待执行任务 → 去重不再入队
    assert proactive_service.maybe_enqueue(svc) is False


async def _run_and_collect(s):
    ok = await proactive_service.run(s)
    sessions = s.session_service.list_sessions()
    dedicated = [x for x in sessions if x["title"] == "主动关心"]
    return ok, dedicated


async def test_run_creates_session_and_message(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    fake = FakeLLM("今天有没有好好吃饭？")
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    ok, dedicated = await _run_and_collect(svc)
    assert ok is True
    assert len(dedicated) == 1
    sid = dedicated[0]["id"]
    msgs = svc.session_service.get_messages(sid)
    assert len(msgs) == 1
    assert msgs[0]["role"] == "assistant"
    assert msgs[0]["content"] == "今天有没有好好吃饭？"
    # 时间戳与专属会话 ID 均已记录（下次巡检按间隔触发）
    assert svc.settings.get("proactive_last_at")
    assert svc.settings.get("proactive_session_id") == sid


async def test_run_reuses_existing_session(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    await proactive_service.run(svc)
    await proactive_service.run(svc)
    # 两次执行只创建一个专属会话
    dedicated = [x for x in svc.session_service.list_sessions()
                 if x["title"] == "主动关心"]
    assert len(dedicated) == 1


async def test_run_skips_memory_disabled_session(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    await proactive_service.run(svc)
    sid = svc.settings.get("proactive_session_id")
    # 用户把专属会话切成无痕 → 停止生成
    svc.session_service.set_memory_disabled(sid, True)
    ok = await proactive_service.run(svc)
    assert ok is False


async def test_run_no_llm_returns_false(svc):
    _with_history(svc)
    svc.get_llm = lambda: None  # type: ignore[method-assign]
    assert await proactive_service.run(svc) is False


async def test_run_llm_error_propagates_for_retry(svc):
    # 模型故障向上抛 → worker 有界重试 / 死信，不在服务层吞掉
    _with_history(svc)
    svc.get_llm = lambda: FailLLM()  # type: ignore[method-assign]
    with pytest.raises(LLMError):
        await proactive_service.run(svc)
