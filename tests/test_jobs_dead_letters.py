"""outbox 死信测试（v0.6.0）：有界重试、死信转态、人工重试/丢弃、
错误文本脱敏、claim 隔离与 API 端点。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "jobs.db")
    yield s
    s.close()


def test_fail_retries_then_dead(svc):
    """有界重试：前两次失败回 pending（瞬时故障自愈），第三次转 dead。"""
    jid = svc.jobs.enqueue("extract", {"session_id": "s1"})
    assert svc.jobs.fail(jid, "瞬时失败一") == "pending"
    assert svc.jobs.fail(jid, "瞬时失败二") == "pending"
    assert svc.jobs.fail(jid, "持久失败") == "dead"
    # 死信不阻塞队列：claim_next 不再领取 dead 任务
    assert svc.jobs.claim_next() is None
    assert svc.jobs.dead_count() == 1


def test_dead_letters_listing_and_manual_retry(svc):
    """死信列表含 payload；人工重试重置 pending 并清零计数；
    非 dead 状态不可重试/丢弃。"""
    jid = svc.jobs.enqueue("summarize", {"session_id": "s2"})
    for _ in range(3):
        svc.jobs.fail(jid, "错误")
    dead = svc.jobs.dead_letters()
    assert len(dead) == 1
    assert dead[0]["id"] == jid
    assert dead[0]["attempts"] == 3
    assert dead[0]["payload"] == {"session_id": "s2"}

    assert svc.jobs.retry_dead(jid) is True
    assert svc.jobs.dead_count() == 0
    job = svc.jobs.claim_next()
    assert job is not None and job["id"] == jid
    assert job["attempts"] == 0  # 计数已清零，重新享有完整重试预算
    # 已被领取（running）→ 不可再重试/丢弃
    assert svc.jobs.retry_dead(jid) is False
    assert svc.jobs.discard_dead(jid) is False


def test_discard_dead(svc):
    """丢弃死信：物理删行、列表归零。"""
    jid = svc.jobs.enqueue("embed_memory")
    for _ in range(3):
        svc.jobs.fail(jid, "x")
    assert svc.jobs.discard_dead(jid) is True
    assert svc.jobs.dead_count() == 0
    assert svc.jobs.dead_letters() == []


def test_dead_letter_error_is_masked(svc):
    """死信错误文本脱敏（v0.6.0 隐私加固）：异常串可能回显请求内容，
    落库前经 logmask 打码。"""
    jid = svc.jobs.enqueue("extract")
    for _ in range(3):
        svc.jobs.fail(jid, "模型调用失败，请求含手机号 13812345678")
    dead = svc.jobs.dead_letters()
    assert dead[0]["status"] == "dead"
    assert "13812345678" not in dead[0]["error"]
    assert "[手机号已脱敏]" in dead[0]["error"]


def test_dead_letter_api(tmp_path):
    """API：GET /jobs/dead 列表与计数；retry/discard 成功路径与 404；
    /stats 附 jobs_dead 计数。"""
    s = Services(data_dir=tmp_path, db_path=tmp_path / "jobs-api.db")
    try:
        jid = s.jobs.enqueue("extract")
        for _ in range(3):
            s.jobs.fail(jid, "boom")
        app = create_app(s)
        with TestClient(app) as c:
            assert c.get("/api/v1/stats").json()["jobs_dead"] == 1
            r = c.get("/api/v1/jobs/dead")
            assert r.status_code == 200
            assert r.json()["count"] == 1
            assert r.json()["dead_letters"][0]["id"] == jid
            # 不存在的任务 → 404
            assert c.post("/api/v1/jobs/nope/retry").status_code == 404
            assert c.delete("/api/v1/jobs/nope").status_code == 404
            # 人工重试 → 重新排队，死信计数归零
            assert c.post(f"/api/v1/jobs/{jid}/retry").status_code == 200
            assert c.get("/api/v1/jobs/dead").json()["count"] == 0
            # 已非 dead → 丢弃 404
            assert c.delete(f"/api/v1/jobs/{jid}").status_code == 404
    finally:
        s.close()
