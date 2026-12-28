"""v0.17.1 综合审查回归测试（任务 outbox 合并入队 / 摘要位点 / 安全数据状态）。

对应修复：
- M2/L7：_enqueue_embed / _enqueue_graph 由「丢弃新 id / 追加重复任务」
  改为「原地并入 pending 任务」；JobStore 新增 pending_id / update_payload。
- L5：generate_summary 的 summary_upto 位点只推进到本批实际取回消息的
  末尾，积压超过取数窗口（500 条）时中段消息不再被静默标记「已摘要」。
- L8（最小版）：安全数据文件加载失败由「仅日志、完全静默」改为经
  /health 的 safety_resources_ok 暴露（降级行为本身不变）。
"""
from __future__ import annotations

import json

import pytest

from memora.services.container import Services
from memora.services.safety import SafetyService


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "v0171.db")
    yield s
    s.close()


# ── JobStore：pending_id / update_payload ──

def test_job_store_pending_id_and_update(svc):
    jid = svc.jobs.enqueue("embed_memory", {"memory_ids": ["m1"]})
    assert svc.jobs.pending_id("embed_memory") == jid
    assert svc.jobs.pending_payload("embed_memory") == {"memory_ids": ["m1"]}
    assert svc.jobs.update_payload(jid, {"memory_ids": ["m1", "m2"]}) is True
    assert svc.jobs.pending_payload("embed_memory") == {"memory_ids": ["m1", "m2"]}
    # 被领取（running）后不再是 pending，也不可原地更新
    job = svc.jobs.claim_next()
    assert job is not None and job["id"] == jid
    assert svc.jobs.pending_id("embed_memory") is None
    assert svc.jobs.update_payload(jid, {"memory_ids": ["x"]}) is False


def test_job_store_update_payload_only_pending(svc):
    """非 pending（如 dead 死信）任务不可被原地更新。"""
    jid = svc.jobs.enqueue("extract", {})
    for _ in range(3):
        svc.jobs.fail(jid, "错误")  # 三次失败 → dead
    assert svc.jobs.pending_id("extract") is None
    assert svc.jobs.update_payload(jid, {"a": 1}) is False


# ── M2：_enqueue_embed 并入 pending、不丢 id ──

def test_enqueue_embed_merges_into_pending(svc):
    """已有 pending embed 任务时，新 id 并入其 payload（此前直接丢弃，
    新确认/编辑的记忆长期没有向量；update_content 场景更糟——旧向量已删、
    新向量没入队，语义检索完全消失直至重启回填）。"""
    svc.jobs.enqueue("embed_memory", {"memory_ids": ["m1"]})
    svc.memory_service._enqueue_embed(["m2", "m3"])
    rows = [j for j in svc.jobs.recent(50) if j["kind"] == "embed_memory"]
    assert len(rows) == 1  # 原地合并，不追加第二个任务
    payload = json.loads(rows[0]["payload_json"])
    assert payload["memory_ids"] == ["m1", "m2", "m3"]


def test_enqueue_embed_new_task_when_only_running(svc):
    """仅剩 running 任务（payload 已被 worker 领取固化）时另起新任务——
    worker 串行执行，安全且任务数有界（最多 1 running + 1 pending）。"""
    svc.jobs.enqueue("embed_memory", {"memory_ids": ["m1"]})
    svc.jobs.claim_next()  # → running
    svc.memory_service._enqueue_embed(["m2"])
    rows = [j for j in svc.jobs.recent(50) if j["kind"] == "embed_memory"]
    assert len(rows) == 2
    payloads = [json.loads(r["payload_json"])["memory_ids"] for r in rows]
    assert ["m1"] in payloads and ["m2"] in payloads


# ── L7：_enqueue_graph 合并保新 id、不追加重复任务 ──

def test_enqueue_graph_merges_and_keeps_new_ids(svc):
    """合并原地更新（不追加任务 → 不再重复 LLM 抽取白耗 token），且截断
    时新 id 优先（此前旧 pending id 在前，merged[:20] 最可能截掉最新确认
    的记忆，其永远没有图谱边）。"""
    svc.settings.set("graph_llm_edges", True)
    svc.jobs.enqueue("graph_extract",
                     {"memory_ids": [f"old{i}" for i in range(18)]})
    svc.memory_service._enqueue_graph([f"new{i}" for i in range(5)])
    rows = [j for j in svc.jobs.recent(50) if j["kind"] == "graph_extract"]
    assert len(rows) == 1  # 原地合并
    ids = json.loads(rows[0]["payload_json"])["memory_ids"]
    assert len(ids) == 20
    assert all(f"new{i}" in ids for i in range(5))  # 新 id 全保留


# ── L5：摘要位点只推进到本批取回末尾 ──

async def test_summary_upto_advances_only_to_fetched_batch(svc, monkeypatch):
    """积压超过 500 条取数窗口时，summary_upto 停在本批末尾，中段消息不
    被标记「已摘要」而永久丢失（留给下一轮 summarize 拾取）。"""
    class SummaryLLM:
        async def chat(self, messages, temperature=0.2, max_tokens=512,
                       scene="summary"):
            return "摘要：用户聊了日常。"

    monkeypatch.setattr(svc.session_service, "_llm", lambda: SummaryLLM())
    sid = svc.sessions.create_session("L5 回归")["id"]
    for i in range(502):  # 超过 get_messages(limit=500) 窗口
        role, content = (("user", f"用户消息{i}") if i % 2 == 0
                         else ("assistant", f"AI消息{i}"))
        svc.sessions.add_message(sid, role, content)
    ok = await svc.session_service.generate_summary(sid)
    assert ok is True
    rows = svc.sessions.get_messages(sid, limit=500, after_id=0)
    covered = max(int(r["id"]) for r in rows)
    last = svc.sessions.last_message_rowid(sid)
    assert last > covered  # 前提：积压超出窗口
    session = svc.sessions.get_session(sid)
    assert int(session["summary_upto"]) == covered


# ── L8（最小版）：安全数据文件加载失败不再完全静默 ──

def test_safety_data_ok_flag(tmp_path):
    """数据文件齐全 → data_ok=True；缺失 → False（降级行为不变：空资源、
    扫描不报错），经 /health 的 safety_resources_ok 对外暴露。"""
    good = SafetyService()  # 包内自带数据文件齐全
    assert good.data_ok is True
    assert good.scan("今天天气不错").level == "ok"

    bad = SafetyService(data_dir=tmp_path)  # 目录存在但缺数据文件
    assert bad.data_ok is False
    assert bad.resources() == {}  # 降级行为不变：空资源
    assert bad.scan("今天天气不错").level == "ok"  # 不报错、不阻断

