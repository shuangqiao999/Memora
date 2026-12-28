"""亲密度自动评估测试：分值→状态映射、解析夹取、评估流程、
编排入队（含无痕跳过与去重）、只读 API、导出与清除。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services
from memora.services.intimacy_service import IntimacyService, level_for


class FakeLLM:
    """替身模型：记录 chat_json 调用，返回固定评分结果。"""

    def __init__(self, result=None, fail: bool = False):
        self.json_calls: list[list[dict]] = []
        self._result = result if result is not None else {
            "score": 55, "reason": "自然分享生活与感受"}
        self._fail = fail

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024, scene="unknown"):
        yield "嗯嗯，我懂你的感觉。"

    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown"):
        return "（模拟）"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        self.json_calls.append(messages)
        if self._fail:
            raise RuntimeError("模型调用失败")
        return self._result


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "intimacy.db")
    yield s
    s.close()


@pytest.fixture()
def client(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "intimacy-api.db")
    app = create_app(s)
    with TestClient(app) as c:
        yield c, s
    s.close()


def _add_dialog(svc, session_id: str, turns: int = 3, chars: int = 30):
    """写入若干轮用户/AI 对话（内容按字符数填充）。"""
    for i in range(turns):
        svc.sessions.add_message(session_id, "user", f"用户说{i}：" + "聊" * chars)
        svc.sessions.add_message(session_id, "assistant", f"AI答{i}：" + "陪" * chars)


# ── 纯函数 ──────────────────────────────────────────────

def test_level_mapping():
    assert level_for(100) == "亲密无间"
    assert level_for(60) == "亲密无间"
    assert level_for(59) == "亲近信赖"
    assert level_for(30) == "亲近信赖"
    assert level_for(29) == "熟悉融洽"
    assert level_for(10) == "熟悉融洽"
    assert level_for(9) == "普通交流"
    assert level_for(0) == "普通交流"
    assert level_for(-10) == "略有距离"
    assert level_for(-30) == "略有距离"
    assert level_for(-31) == "比较疏远"
    assert level_for(-60) == "比较疏远"
    assert level_for(-61) == "十分疏远"
    assert level_for(-100) == "十分疏远"


def test_parse_score_clamps_and_rejects():
    p = IntimacyService._parse_score
    assert p({"score": 150}) == 100
    assert p({"score": -250}) == -100
    assert p({"score": "42.6"}) == 43
    assert p({"score": -0.4}) == 0
    assert p({"score": "abc"}) is None
    assert p({}) is None
    assert p(None) is None
    assert p(["not", "a", "dict"]) is None


# ── 评估流程 ────────────────────────────────────────────

async def test_evaluate_success_stores_row(svc):
    fake = FakeLLM(result={"score": 55, "reason": "自然分享生活与感受"})
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    session = svc.session_service.create(title="测试")
    sid = session["id"]
    _add_dialog(svc, sid, turns=2)

    row = await svc.intimacy_service.evaluate(sid)
    assert row is not None
    assert row["score"] == 55
    assert row["level"] == "亲近信赖"
    assert row["reason"] == "自然分享生活与感受"
    assert row["session_id"] == sid
    assert svc.intimacies.count() == 1

    cur = svc.intimacy_service.current()
    assert cur["score"] == 55 and cur["level"] == "亲近信赖"
    assert cur["eval_count"] == 1


async def test_evaluate_transcript_contains_dialog(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = svc.session_service.create()["id"]
    _add_dialog(svc, sid, turns=2, chars=10)

    await svc.intimacy_service.evaluate(sid)
    prompt = fake.json_calls[0][0]["content"]
    assert "亲密关系分析师" in prompt
    assert "用户：用户说0" in prompt and "AI：AI答1" in prompt


async def test_evaluate_truncates_long_transcript(svc):
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = svc.session_service.create()["id"]
    _add_dialog(svc, sid, turns=60, chars=80)  # 远超 3000 字符上限

    await svc.intimacy_service.evaluate(sid)
    prompt = fake.json_calls[0][0]["content"]
    # 截断后仍包含最近对话，且总长度受控
    assert "用户说59" in prompt
    assert len(prompt) < 4500


async def test_evaluate_skipped_without_llm(svc):
    svc.get_llm = lambda: None  # type: ignore[method-assign]
    sid = svc.session_service.create()["id"]
    _add_dialog(svc, sid, turns=2)
    assert await svc.intimacy_service.evaluate(sid) is None
    assert svc.intimacies.count() == 0


async def test_evaluate_llm_failure_tolerated(svc):
    svc.get_llm = lambda: FakeLLM(fail=True)  # type: ignore[method-assign]
    sid = svc.session_service.create()["id"]
    _add_dialog(svc, sid, turns=2)
    # 模型失败只跳过本轮，绝不抛出
    assert await svc.intimacy_service.evaluate(sid) is None
    assert svc.intimacies.count() == 0


async def test_evaluate_needs_two_messages(svc):
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    sid = svc.session_service.create()["id"]
    svc.sessions.add_message(sid, "user", "在吗")
    assert await svc.intimacy_service.evaluate(sid) is None
    # 不存在的会话同样跳过
    assert await svc.intimacy_service.evaluate("no-such-session") is None


async def test_current_placeholder_when_empty(svc):
    cur = svc.intimacy_service.current()
    assert cur["score"] is None
    assert cur["level"] == "尚未评估"
    assert cur["eval_count"] == 0


# ── 编排入队 ────────────────────────────────────────────

async def test_orchestrator_enqueues_intimacy_eval(svc):
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]

    sid = None
    async for ev in svc.orchestrator.chat("", "今天和你聊天很开心"):
        if ev["event"] == "done":
            sid = ev["data"]["session_id"]
    assert sid

    kinds = [j["kind"] for j in svc.jobs.recent(limit=10)]
    assert "intimacy_eval" in kinds
    # 去重：同会话再聊一轮，排队中的任务不重复入队
    async for _ in svc.orchestrator.chat(sid, "再聊一句"):
        pass
    n = sum(1 for j in svc.jobs.recent(limit=20)
            if j["kind"] == "intimacy_eval")
    assert n == 1


async def test_traceless_session_skips_intimacy(svc):
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    sid = svc.session_service.create(title="无痕会话")["id"]
    svc.sessions.set_memory_disabled(sid, True)

    async for _ in svc.orchestrator.chat(sid, "随便聊聊"):
        pass

    kinds = [j["kind"] for j in svc.jobs.recent(limit=10)]
    assert "intimacy_eval" not in kinds


# ── API（只读）──────────────────────────────────────────

def test_api_intimacy_endpoints(client):
    c, s = client
    r = c.get("/api/v1/intimacy")
    assert r.status_code == 200
    assert r.json()["score"] is None

    s.intimacies.add(42, level_for(42), "相处自然", session_id="x")
    r = c.get("/api/v1/intimacy")
    body = r.json()
    assert body["score"] == 42
    assert body["level"] == "亲近信赖"

    r = c.get("/api/v1/intimacy/history", params={"limit": 5})
    assert r.status_code == 200
    assert len(r.json()["history"]) == 1
    assert r.json()["current"]["score"] == 42


# ── 隐私一致性：导出包含、清除归零 ───────────────────────

def test_export_and_wipe_include_intimacy(svc):
    svc.intimacies.add(70, level_for(70), "彼此扶持")
    data = svc.export_all()
    assert "intimacy_evals" in data
    assert data["intimacy_evals"][0]["score"] == 70

    svc.wipe_user_data()
    assert svc.intimacies.count() == 0
    assert svc.intimacy_service.current()["score"] is None


# ── v0.5.0 平滑限幅：±10 步进上限 + 移动平均显示 ──────────

class SeqLLM:
    """按序返回评分的替身模型（平滑限幅测试用）。"""

    def __init__(self, scores: list[int]):
        self._scores = scores
        self._i = 0

    async def chat_json(self, messages, temperature=0.1, max_tokens=256, scene="unknown"):
        score = self._scores[min(self._i, len(self._scores) - 1)]
        self._i += 1
        return {"score": score, "reason": "测试理由"}


async def test_intimacy_step_limit_and_moving_average(svc):
    """单次评估相对当前有效亲密度最多变动 ±10（首评不限幅）；
    显示值 = 最近 3 次评估的移动平均（平滑单轮跳变）。"""
    sid = svc.session_service.create(title="平滑测试")["id"]
    _add_dialog(svc, sid, turns=2)
    # 实例提到 lambda 外：每次 evaluate 都新建实例会重置序号、永远返回首个分
    seq = SeqLLM([80, -100, 100])
    svc.get_llm = lambda: seq  # type: ignore[method-assign]

    # 第 1 评：无历史 → 不限幅，生效 80；显示 avg([80]) = 80
    row = await svc.intimacy_service.evaluate(sid)
    assert row["score"] == 80
    assert svc.intimacy_service.current()["score"] == 80

    # 第 2 评：原始 -100 → 限幅到 80-10=70；显示 avg(80,70) = 75
    row = await svc.intimacy_service.evaluate(sid)
    assert row["score"] == 70
    assert svc.intimacy_service.current()["score"] == 75

    # 第 3 评：原始 100 → 以 avg(80,70)=75 为基准限幅到 85；
    # 显示 avg(80,70,85) = 78（round(78.33)）
    row = await svc.intimacy_service.evaluate(sid)
    assert row["score"] == 85
    assert svc.intimacy_service.current()["score"] == 78
    # 历史保留全部三轮原始限幅后的值（趋势可查）
    assert [r["score"] for r in
            reversed(svc.intimacies.list_recent(10))] == [80, 70, 85]
