"""话题连续性验收（v0.16.0）：近 N 天会话摘要召回口径、Prompt 注入
与编排层隐私门槛（无痕会话/不记忆模式不跨会话读取）。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from memora.services.container import Services


class FakeLLM:
    """替身模型：记录系统提示词并返回固定增量（同 test_orchestrator）。"""

    def __init__(self):
        self.stream_calls: list[list[dict]] = []

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024,
                          scene="unknown"):
        self.stream_calls.append(messages)
        yield "我在的，慢慢说。"

    async def chat(self, messages, temperature=0.7, max_tokens=2048,
                   scene="unknown"):
        return "（模拟摘要）"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048,
                        scene="unknown"):
        return []


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "topics.db")
    yield s
    s.close()


def _session_with_summary(s, title: str, summary: str,
                          days_ago: int = 0,
                          persona_id: str | None = None) -> str:
    """建会话 + 写摘要（可回填活动时间/归属人格），返回会话 id。"""
    sid = s.session_service.create(title, persona_id=persona_id)["id"]
    s.sessions.set_summary(sid, summary, 0)
    if days_ago:
        when = (datetime.now() - timedelta(days=days_ago)) \
            .isoformat(timespec="seconds")
        with s.db.conn as conn:
            conn.execute("UPDATE sessions SET updated_at = ? WHERE id = ?",
                         (when, sid))
    return sid


# ── store 层召回口径 ──

def test_recent_topic_context_basic(svc):
    a = _session_with_summary(svc, "换工作", "用户最近在看工作机会。")
    out = svc.sessions.recent_topic_context(exclude_session_id="other")
    assert [t["session_id"] for t in out] == [a]
    assert out[0]["title"] == "换工作"
    assert "工作机会" in out[0]["summary"]


def test_recent_topic_context_excludes_current_and_traceless(svc):
    a = _session_with_summary(svc, "A", "有摘要的普通会话。")
    cur = _session_with_summary(svc, "当前会话", "不应出现。")
    _session_with_summary(svc, "无痕会话", "不应出现。")
    # 无痕标记
    sids = svc.sessions.list_sessions(limit=10)
    traceless = next(x for x in sids if x["title"] == "无痕会话")
    svc.session_service.set_memory_disabled(traceless["id"], True)
    out = svc.sessions.recent_topic_context(exclude_session_id=cur)
    assert [t["session_id"] for t in out] == [a]


def test_recent_topic_context_window_and_limit(svc):
    now = _session_with_summary(svc, "刚刚", "最近活跃。", days_ago=0)
    d3 = _session_with_summary(svc, "三天前", "窗口内。", days_ago=3)
    d30 = _session_with_summary(svc, "一个月前", "窗口外。", days_ago=30)
    out = svc.sessions.recent_topic_context("x", days=7, limit=5)
    assert [t["session_id"] for t in out] == [now, d3]   # 倒序、窗口过滤
    out1 = svc.sessions.recent_topic_context("x", days=7, limit=1)
    assert [t["session_id"] for t in out1] == [now]      # limit 截断
    out_all = svc.sessions.recent_topic_context("x", days=40, limit=5)
    assert d30 in [t["session_id"] for t in out_all]     # 放宽窗口后命中


def test_recent_topic_context_persona_isolation(svc):
    p1 = _session_with_summary(svc, "人格一", "人格一的会话。",
                               persona_id="persona-a")
    _session_with_summary(svc, "人格二", "人格二的会话。",
                          persona_id="persona-b")
    out = svc.sessions.recent_topic_context("x", persona_id="persona-a")
    assert [t["session_id"] for t in out] == [p1]        # 不跨人格


def test_recent_topic_context_no_summary_excluded(svc):
    svc.session_service.create("没摘要的会话")
    assert svc.sessions.recent_topic_context("x") == []


def test_recent_topic_context_summary_truncated(svc):
    _session_with_summary(svc, "长摘要", "长" * 300)
    out = svc.sessions.recent_topic_context("x")
    assert out and len(out[0]["summary"]) == 120         # 截断 120 字


# ── service 透传 ──

def test_service_recent_topics(svc):
    a = _session_with_summary(svc, "话题", "摘要内容。")
    out = svc.session_service.recent_topics("x", persona_id="local")
    assert [t["session_id"] for t in out] == [a]


# ── Prompt 注入 ──

def test_compile_prompt_topics_section(svc):
    persona = svc.persona_service.get_or_create()["persona"]
    prompt = svc.persona_service.compile_system_prompt(
        persona,
        recent_topics=[{"session_id": "s1", "title": "换工作",
                        "summary": "用户最近在看工作机会。"}])
    assert "【最近聊过的话题】" in prompt
    assert "「换工作」" in prompt
    assert "用户最近在看工作机会。" in prompt
    assert "不要主动罗列" in prompt


def test_compile_prompt_without_topics(svc):
    persona = svc.persona_service.get_or_create()["persona"]
    prompt = svc.persona_service.compile_system_prompt(persona)
    assert "【最近聊过的话题】" not in prompt


# ── 编排层集成与隐私门槛 ──

async def test_orchestrator_injects_recent_topics(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    _session_with_summary(svc, "搬家", "用户下周要搬家，正在收拾东西。")

    async for _ in svc.orchestrator.chat("", "今天好累"):
        pass

    prompt = fake.stream_calls[0][0]["content"]
    assert "【最近聊过的话题】" in prompt
    assert "用户下周要搬家" in prompt


async def test_orchestrator_skips_topics_for_traceless(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    _session_with_summary(svc, "搬家", "用户下周要搬家。")
    quiet = svc.session_service.create("无痕会话")["id"]
    svc.session_service.set_memory_disabled(quiet, True)

    async for _ in svc.orchestrator.chat(quiet, "今天好累"):
        pass

    prompt = fake.stream_calls[0][0]["content"]
    assert "【最近聊过的话题】" not in prompt    # 无痕会话不跨会话读取


async def test_orchestrator_skips_topics_when_memory_off(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    _session_with_summary(svc, "搬家", "用户下周要搬家。")
    svc.settings.set("memory_enabled", False)

    async for _ in svc.orchestrator.chat("", "今天好累"):
        pass

    prompt = fake.stream_calls[0][0]["content"]
    assert "【最近聊过的话题】" not in prompt    # 不记忆模式不跨会话读取
