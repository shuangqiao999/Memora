"""v0.17.6 API+服务层域修复回归测试（第五轮深度审查 A-M1~A-M3 / B-L2 / A-L1~A-L9）。

覆盖：
- A-M1 人格提议校验下沉服务层：生成侧白名单+类型过滤、采纳侧校验拒绝
  非法提议（400 + 移出待确认 + 审计），routes 与提议路径共用一份校验表；
- A-M2 图谱重建分批入队：>64 条按批拆分（queued 与实际受理一致），
  extract_relations 截断记 warning 不再静默；
- A-M3 话题列表元素级校验：三个写入口（/settings、/persona、备份导入）
  拒绝非 str/空/超长元素；消费点（提示词编译、记忆抽取）防御性过滤
  历史脏数据，不再 TypeError 瘫掉全站；
- B-L2 /tts/speak 文本长度上限 → Pydantic 422；
- A-L1 /asr 超限排空请求流后仍返回明确响应；
- A-L3 聊天流异常分级：LLMError 全文下发，其他异常泛化+trace_id；
- A-L4 摘要失败向上抛 → worker 有界重试 → 死信（不再静默标记完成）；
- A-L5 备份 .tmp 残留清理（仅 mtime 超 1 小时）+ wipe 一并清除；
- A-L6 亲密度评估人格回退对齐激活人格（不再硬编码 "local"）；
- A-L7 危机词前置排除窗前缀扩到最长排除词（双字词「无聊」可命中）；
- A-L8 regenerate 带图显式 notice（不再静默丢弃图片理解）；
- A-L9 本地 token 常时比较（hmac.compare_digest），功能等价。
"""
from __future__ import annotations

import inspect
import json
import logging
import os
import time

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core.llm_client import LLMError
from memora.services import backup_service, worker
from memora.services.container import Services
from memora.services.graph_service import EXTRACT_BATCH_LIMIT
from memora.services.persona_service import TOPIC_MAX_LEN
from memora.services.safety import _PREFIX_WINDOW, SafetyService

# ── 替身 ──────────────────────────────────────────────────────


class FakeLLM:
    """聊天替身：chat_stream 供编排器、chat_json 供提议/摘要/亲密度。"""

    def __init__(self, replies=None, json_result=None):
        self.replies = replies or ["第一次回复", "重新生成的回复"]
        self._json_result = json_result
        self.call = 0
        self.stream_calls: list[list[dict]] = []

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024,
                          scene="unknown"):
        self.stream_calls.append(messages)
        self.call += 1
        yield self.replies[min(self.call - 1, len(self.replies) - 1)]

    async def chat(self, messages, temperature=0.7, max_tokens=2048,
                   scene="unknown"):
        return "（模拟）"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048,
                        scene="unknown"):
        return self._json_result if self._json_result is not None else []


class _FailSummaryLLM:
    """摘要模型替身：无条件 LLMError（模拟模型服务故障）。"""

    async def chat(self, messages, temperature=0.2, max_tokens=512,
                   scene="summary"):
        raise LLMError("模型服务超时")


class _ExplodingOrch:
    """编排器替身：chat 首轮即抛指定异常（验证路由层兜底分级）。"""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def chat(self, *args, **kwargs):
        raise self._exc
        yield ""  # pragma: no cover — 仅为保持异步生成器形态


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "v0176-api.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _add_pending(svc: Services, sug: dict) -> None:
    """直插待确认提议（模拟历史残留/生成侧过滤落地前的脏数据）。"""
    profile = svc.persona_service.get_or_create()
    svc.persona_service._store.save_profile(
        profile["persona"], user_id=profile["user_id"],
        locked_fields=profile.get("locked_fields"), pending=[sug])


# ── A-M1：人格提议校验下沉 + 生成侧过滤 + 采纳侧拒绝 ──────────


async def test_suggest_updates_filters_invalid_suggestions(svc,
                                                           monkeypatch):
    """生成侧白名单+类型过滤：未知字段/类型不符/no_memory_topics 脏元素
    在生成源头拦截，合法提议照常保留。"""

    class _DirtyLLM:
        async def chat_json(self, messages, temperature=0.1,
                            max_tokens=2048, scene="unknown"):
            return {"suggestions": [
                # 臆造字段（不在叶字段白名单）
                {"field": "user_preferences.food", "value": "喜欢辣食",
                 "reason": "r", "impact": "low"},
                # 类型不符（humor_level 应为 int）
                {"field": "stable_traits.humor_level", "value": "high",
                 "reason": "r", "impact": "low"},
                # no_memory_topics 崩溃链负例：int 元素落库后消费点必崩
                {"field": "boundaries.no_memory_topics", "value": 5,
                 "reason": "r", "impact": "medium"},
                # 超长元素
                {"field": "boundaries.no_memory_topics",
                 "value": ["x" * (TOPIC_MAX_LEN + 1)],
                 "reason": "r", "impact": "medium"},
                # 合法提议（应保留）
                {"field": "stable_traits.ai_name", "value": "小雪",
                 "reason": "r", "impact": "low"},
            ]}

    monkeypatch.setattr(svc.persona_service, "_llm", lambda: _DirtyLLM())
    added = await svc.persona_service.suggest_updates(
        [{"type": "preference", "content": "用户说喜欢辣"}])
    assert len(added) == 1
    assert added[0]["field"] == "stable_traits.ai_name"
    assert added[0]["value"] == "小雪"


def test_approve_invalid_suggestion_rejected_400(client):
    """采纳侧校验：历史脏提议（no_memory_topics=5 崩溃链）拒绝采纳——
    400 + 移出待确认 + 审计记录拒绝原因，人格文件不被污染。"""
    svc = client.app.state.services
    _add_pending(svc, {
        "id": "bad1", "field": "boundaries.no_memory_topics", "value": 5,
        "reason": "r", "impact": "medium",
        "created_at": "2026-12-30T12:00:00", "status": "pending"})

    r = client.post("/api/v1/persona/suggestions/bad1/approve")
    assert r.status_code == 400
    assert "非法" in r.json()["detail"]

    # 提议已移出待确认（不会反复弹给用户）
    fresh = svc.persona_service.get_or_create()
    assert all(s.get("id") != "bad1"
               for s in (fresh.get("pending") or []))
    # 人格文件未被污染：编译不崩、脏值未落库
    persona = fresh["persona"]
    assert persona["boundaries"].get("no_memory_topics") in ([], None)
    svc.persona_service.compile_system_prompt(persona)
    # 审计留痕
    events = svc.audit.list_events(limit=20)
    assert any(e["event_type"] == "persona.suggestion_invalid"
               for e in events)


def test_approve_valid_suggestion_still_works(client):
    """合法提议采纳不受校验影响（回归保障：校验只拦脏值）。"""
    svc = client.app.state.services
    _add_pending(svc, {
        "id": "ok1", "field": "user_preferences.preferred_name",
        "value": "阿忆", "reason": "r", "impact": "low",
        "created_at": "2026-12-30T12:00:00", "status": "pending"})
    r = client.post("/api/v1/persona/suggestions/ok1/approve")
    assert r.status_code == 200
    fresh = svc.persona_service.get_or_create()
    assert fresh["persona"]["user_preferences"]["preferred_name"] == "阿忆"


def test_patch_persona_validation_shared_with_approve(client):
    """routes 的 PATCH /persona 改调服务层校验表（单一维护点）：
    类型校验行为不变。"""
    r = client.patch("/api/v1/persona",
                     json={"patch": {"stable_traits": {"humor_level": "high"}}})
    assert r.status_code == 400
    r = client.patch("/api/v1/persona",
                     json={"patch": {"boundaries": {"no_memory_topics": [1]}}})
    assert r.status_code == 400


# ── A-M2：图谱重建分批入队 + 截断告警 ─────────────────────────


def test_rebuild_relations_batches_over_limit(client):
    """>64 条有效记忆按批拆分入队：queued 与实际受理数一致，
    各批 payload 并集覆盖全部 id、单批不超上限。"""
    svc = client.app.state.services
    n = EXTRACT_BATCH_LIMIT + 1  # 65 条 → 2 批
    expected = {f"m{i:03d}" for i in range(n)}
    for mid in expected:
        svc.memories.insert({"id": mid, "type": "fact",
                             "content": f"记忆 {mid}", "confidence": 0.9,
                             "status": "confirmed"})
    svc.settings.set("graph_llm_edges", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]

    r = client.post("/api/v1/graph/rebuild-relations")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["queued"] == n          # 如实受理（不再静默截断）
    assert body["jobs"] == 2            # 65 条 → 64 + 1 两批

    jobs = [j for j in svc.jobs.recent(10)
            if j["kind"] == "graph_extract"]
    assert len(jobs) == 2
    covered: set[str] = set()
    for j in jobs:
        payload = json.loads(j["payload_json"])
        ids = payload["memory_ids"]
        assert 0 < len(ids) <= EXTRACT_BATCH_LIMIT
        covered.update(ids)
    assert covered == expected


async def test_extract_relations_warns_on_truncation(svc, caplog):
    """extract_relations 收到超上限批次时记 warning（不再静默丢弃）。"""
    svc.settings.set("graph_llm_edges", True)
    # GraphService 构造时捕获了 get_llm 绑定方法——直接替换其 _llm
    svc.graph_service._llm = lambda: FakeLLM()  # type: ignore[method-assign]
    ids = [f"ghost{i}" for i in range(EXTRACT_BATCH_LIMIT + 5)]
    with caplog.at_level(logging.WARNING,
                         logger="memora.services.graph_service"):
        result = await svc.graph_service.extract_relations(ids)
    # 无真实记忆 → 候选池为空跳过，但截断告警必须已发出
    assert result["skipped"] == "no_candidates"
    assert any("超出单次上限" in rec.getMessage() for rec in caplog.records)


# ── A-M3：话题列表元素级校验（写入口）+ 消费点防御 ────────────


def test_settings_topics_reject_dirty_elements(client):
    """PATCH /settings：非 str/空/超长元素一律 400；合法值通过并
    同步进激活人格边界。"""
    svc = client.app.state.services
    for dirty in ([5], [""], ["   "], ["x" * (TOPIC_MAX_LEN + 1)],
                  [{"topic": "工资"}]):
        r = client.patch("/api/v1/settings",
                         json={"settings": {"no_memory_topics": dirty}})
        assert r.status_code == 400, f"应拒绝 {dirty!r}"

    r = client.patch("/api/v1/settings",
                     json={"settings": {"no_memory_topics": ["工资"]}})
    assert r.status_code == 200
    profile = svc.persona_service.get_or_create()
    assert profile["persona"]["boundaries"]["no_memory_topics"] == ["工资"]


def test_import_all_skips_dirty_topics(svc):
    """备份导入（第三写入口）：脏 no_memory_topics 与类型不符同口径
    跳过，不计入导入数、不落库。"""
    keys = {"no_memory_topics": list, "retention_days": int}
    report = svc.import_all(
        {"app": "Memora",
         "settings": {"no_memory_topics": [5], "retention_days": 30}},
        settings_keys=keys)
    assert report["settings"] == 1  # 仅 retention_days 计入
    assert svc.settings.get("no_memory_topics", []) == []
    assert svc.settings.get("retention_days") == 30


def test_compile_survives_dirty_topics(svc):
    """消费点防御①：历史脏数据（写入口校验落地前落库）不让提示词
    编译抛 TypeError——非 str 元素被过滤，合法元素照常注入。"""
    persona = svc.persona_service.get_or_create()["persona"]
    persona["boundaries"]["no_memory_topics"] = [5, {"a": 1}, "工资"]
    persona["boundaries"]["forbidden_topics"] = [None, "前任"]
    text = svc.persona_service.compile_system_prompt(persona)
    assert "工资" in text
    assert "前任" in text


async def test_extract_survives_dirty_topics(svc):
    """消费点防御②：脏设置（int 元素）不让记忆抽取任务崩溃——
    过滤脏元素后话题过滤照常生效。"""
    svc.settings.set("no_memory_topics", [5, "前男友"])
    inserted = await svc.memory_service.extract(
        "s1",
        [{"role": "user",
          "content": "我特别喜欢和前男友复合这种事，但我的生日是6月1日"}],
        ["m1"])
    assert all("前男友" not in m["content"] for m in inserted)
    assert any("6月1日" in m["content"] for m in inserted)


# ── B-L2：/tts/speak 文本长度上限 ─────────────────────────────


def test_tts_speak_length_limit(client, monkeypatch):
    """超长文本 Pydantic 422 拒绝（不再进 SAPI 拼超长命令行）；
    上限内正常放行。"""
    import memora.core.tts as tts_mod
    monkeypatch.setattr(tts_mod, "speak",
                        lambda text, voice="": (True, "ok"))
    r = client.post("/api/v1/tts/speak", json={"text": "x" * 2000})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    r = client.post("/api/v1/tts/speak", json={"text": "x" * 2001})
    assert r.status_code == 422


# ── A-L1：/asr 超限排空请求流 ─────────────────────────────────


def test_asr_oversized_body_still_gets_response(client):
    """超限请求：排空请求流后返回明确的「录音文件过大」响应
    （客户端不会先收到网络错误）。"""
    from memora.core import asr as asr_mod
    payload = b"\x00" * (asr_mod.MAX_AUDIO_BYTES + 4096)
    r = client.post("/api/v1/asr", content=payload)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert "过大" in body["message"]


# ── A-L3：聊天流异常分级外发 ──────────────────────────────────


def test_chat_stream_llm_error_full_message(client):
    """LLMError 保留全文下发（模型服务侧可读错误，用户可自排查）。"""
    svc = client.app.state.services
    svc.orchestrator = _ExplodingOrch(LLMError("模型服务连接失败：401"))  # type: ignore[assignment]
    r = client.post("/api/v1/chat/stream", json={"message": "你好"})
    assert r.status_code == 200
    assert "模型服务连接失败" in r.text
    assert "event: done" in r.text


def test_chat_stream_internal_error_generalized(client):
    """其他异常泛化消息 + trace_id，内部细节（表名/堆栈）不外泄。"""
    svc = client.app.state.services
    svc.orchestrator = _ExplodingOrch(  # type: ignore[assignment]
        RuntimeError("sqlite3.OperationalError: disk I/O error "
                     "while reading secret_table"))
    r = client.post("/api/v1/chat/stream", json={"message": "你好"})
    assert r.status_code == 200
    assert "服务内部错误" in r.text
    assert "trace_id" in r.text
    assert "secret_table" not in r.text
    assert "OperationalError" not in r.text
    assert "event: done" in r.text


# ── A-L4：摘要失败走有界重试/死信 ─────────────────────────────


def _seed_session_for_summary(svc: Services) -> str:
    sid = svc.sessions.create_session("A-L4 回归")["id"]
    for role, content in (("user", "今天好累"), ("assistant", "辛苦啦"),
                          ("user", "早点休息"), ("assistant", "嗯，晚安")):
        svc.sessions.add_message(sid, role, content)
    return sid


async def test_generate_summary_raises_on_llm_error(svc, monkeypatch):
    """模型失败向上抛（不再静默 return False 被无条件标记完成）；
    失败时 summary_upto 不推进——恢复后重试自动补上本批（自愈）。"""
    monkeypatch.setattr(svc.session_service, "_llm", lambda: _FailSummaryLLM())
    sid = _seed_session_for_summary(svc)
    with pytest.raises(LLMError):
        await svc.session_service.generate_summary(sid)
    session = svc.sessions.get_session(sid)
    assert int(session.get("summary_upto") or 0) == 0


async def test_summarize_failure_bounded_retry_then_dead(svc, monkeypatch):
    """worker 链路契约：dispatch 抛异常 → fail 有界重试（3 次）→ 死信。"""
    monkeypatch.setattr(svc.session_service, "_llm", lambda: _FailSummaryLLM())
    sid = _seed_session_for_summary(svc)
    jid = svc.jobs.enqueue("summarize", {"session_id": sid})
    job = svc.jobs.claim_next()
    assert job is not None and job["id"] == jid
    with pytest.raises(LLMError):
        await worker._dispatch(svc, job)
    # worker 主循环对异常调用 jobs.fail：未超限回 pending，超限转 dead
    assert svc.jobs.fail(jid, "模型服务超时") == "pending"
    assert svc.jobs.fail(jid, "模型服务超时") == "pending"
    assert svc.jobs.fail(jid, "模型服务超时") == "dead"
    assert any(j["kind"] == "summarize" for j in svc.jobs.dead_letters())


# ── A-L5：备份 .tmp 残留清理 ──────────────────────────────────


def _make_tmp(d, name: str, age_s: float):
    p = d / name
    p.write_text("半成品数据", encoding="utf-8")
    ts = time.time() - age_s
    os.utime(p, (ts, ts))
    return p


def test_cleanup_stale_tmp_only_old(svc):
    """仅清理 mtime 超 1 小时的 .tmp 残留；近期文件（疑似并发写入中）
    保守不动。"""
    d = backup_service._backup_dir(svc)
    d.mkdir(parents=True, exist_ok=True)
    old = _make_tmp(d, "memora-backup-20200101-000000.json.tmp",
                    backup_service._TMP_MAX_AGE_S + 60)
    fresh = _make_tmp(d, "memora-backup-20200101-000001.json.tmp", 1)
    removed = backup_service._cleanup_stale_tmp(d)
    assert removed == 1
    assert not old.exists()
    assert fresh.exists()


def test_run_backup_cleans_stale_tmp(svc):
    """run_backup 开头顺手清理历史残留（异常退出累积的 .tmp）。"""
    d = backup_service._backup_dir(svc)
    d.mkdir(parents=True, exist_ok=True)
    old = _make_tmp(d, "memora-backup-20200101-000000.json.tmp",
                    backup_service._TMP_MAX_AGE_S + 60)
    backup_service.run_backup(svc)
    assert not old.exists()
    # 本次备份正常产出
    assert backup_service._backup_files(d)


def test_clear_backups_removes_tmp_too(svc):
    """wipe 场景：.tmp 半成品同为明文用户数据，一并清除（隐私一致性）。"""
    d = backup_service._backup_dir(svc)
    d.mkdir(parents=True, exist_ok=True)
    (d / "memora-backup-20200101-000000.json").write_text("{}", encoding="utf-8")
    _make_tmp(d, "memora-backup-20200101-000000.json.tmp", 0)
    n = backup_service.clear_backups(svc)
    assert n == 2
    assert list(d.iterdir()) == []


# ── A-L6：亲密度评估人格回退对齐激活人格 ──────────────────────


async def test_intimacy_falls_back_to_active_persona(svc):
    """会话 persona_id 为空时回退激活人格（与编排器/worker 口径一致），
    而非硬编码 "local"。"""
    sid = svc.sessions.create_session("A-L6 回归")["id"]  # 归属 "local"
    ident = svc.persona_service.create_identity("二号人格")
    pid2 = ident["user_id"]
    # 模拟历史数据：会话未带 persona_id
    with svc.db.transaction() as conn:
        conn.execute("UPDATE sessions SET persona_id = '' WHERE id = ?", (sid,))
    svc.sessions.add_message(sid, "user", "今天有点累")
    svc.sessions.add_message(sid, "assistant", "辛苦啦，早点休息")

    class _ScoreLLM:
        async def chat_json(self, messages, temperature=0.1,
                            max_tokens=256, scene="intimacy"):
            return {"score": 40, "reason": "聊得投机"}

    svc.get_llm = lambda: _ScoreLLM()  # type: ignore[method-assign]
    row = await svc.intimacy_service.evaluate(sid)
    assert row is not None
    assert row["persona_id"] == pid2  # 回退激活人格
    # "local" 人格下无评估行（不再串到硬编码回退）
    assert svc.intimacies.list_recent(10, persona_id="local") == []


# ── A-L7：危机词前置排除窗前缀扩展 ────────────────────────────


def test_two_char_prefix_exclusion_hits():
    """双字词排除前缀「无聊」可命中（此前前缀窗只有 1 字符，排除
    形同虚设）；无前缀的真实危机表达照常检出。"""
    safety = SafetyService()
    assert _PREFIX_WINDOW >= 2
    assert safety.scan("无聊想死").is_crisis is False
    assert safety.scan("我真的想死").is_crisis is True


# ── A-L8：regenerate 带图显式 notice ──────────────────────────


async def test_regenerate_with_image_emits_notice(svc):
    """重新生成模式携带图片时显式告知「不处理图片」，不再静默丢弃
    （用户以为图片会参与重跑）。"""
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    events = []
    async for ev in svc.orchestrator.chat("", "今天好累"):
        events.append(ev)
    sid = next(e for e in events if e["event"] == "done")["data"]["session_id"]
    msgs = svc.sessions.get_recent_messages(sid, 10)
    old_id = msgs[-1]["message_id"]

    events = []
    async for ev in svc.orchestrator.chat(
            sid, "", image="data:image/png;base64,AAAA",
            regenerate_message_id=old_id):
        events.append(ev)
    notice = next((e for e in events if e["event"] == "notice"), None)
    assert notice is not None
    assert notice["data"]["code"] == "image_skipped_on_regenerate"
    # 重跑照常完成（图片跳过不阻断文字回复）
    assert any(e["event"] == "done" for e in events)
    msgs2 = svc.sessions.get_recent_messages(sid, 10)
    assert msgs2[-1]["content"] == "重新生成的回复"


# ── A-L9：本地 token 常时比较 ─────────────────────────────────


def test_auth_token_compare_digest_functional(tmp_path, monkeypatch):
    """compare_digest 改造功能等价：正确 token 放行、错误/缺失拒绝；
    实现层确认已消除短路比较。"""
    from memora.api import _AuthMiddleware
    src = inspect.getsource(_AuthMiddleware.__call__)
    assert "hmac.compare_digest" in src
    assert "sent != self.token" not in src

    s = Services(data_dir=tmp_path, db_path=tmp_path / "tok.db")
    app = create_app(s)
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    with TestClient(app) as c:
        token = app.state.auth_token
        assert token
        r = c.get("/api/v1/sessions", headers={"X-Memora-Token": token})
        assert r.status_code == 200
        r = c.get("/api/v1/sessions", headers={"X-Memora-Token": "wrong"})
        assert r.status_code == 401
        r = c.get("/api/v1/sessions")
        assert r.status_code == 401
    s.close()
