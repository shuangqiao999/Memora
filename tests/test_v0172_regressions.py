"""v0.17.2 综合审查回归测试（核心域 + 服务/API 域）。

对应修复：
核心域：
- logmask：银行卡号模式挪到手机号之前（1[3-9] 开头的 16-19 位号码
  不再被手机号模式吃掉前 11 位、残留尾段明文）。
- providers / qq_bot：memora_config.json 增加 _rmw_lock 读-改-写整体
  互斥（「读快照→改→写回」全程临界区），并发写者不以旧快照互相覆盖。
- db：Database 增加 transaction() 事务级串行化 + _closed（close 后
  拒绝惰性重开）。
- qq_bot：生成锁在事件循环变化时重建（重启后锁不再绑在已关闭的旧
  循环上）；_stop_locked 随实例废弃锁。（v0.17.5 M-6 起演进为按会话
  分锁 + 全局信号量，重建/废弃语义不变，测试同步改写为新机制。）

服务/API 域：
- M1 persona_service.suggest_updates LLM 返回后重读最新档案再落盘
  （不回滚 await 窗口内的并行人格编辑）。
- M2 intimacy_service.evaluate 执行期复查记忆开关（无痕/全局不记忆
  → 不留关系痕迹）。
- M3 backup_service.run_backup 原子写（临时文件 + os.replace，失败清理）。
- L1 proactive_service.run 执行期复查 proactive_enabled / memory_enabled。
- L2 persona_service.import_identities 强制 MAX_PERSONAS 上限（超出跳过）。
- L3 routes.chat_stream 包装层 error 后补发 done(failed)（对齐编排器契约）。
- L4 graph_service.extract_relations 跳过其它人格记忆（不画跨人格边）。
- L5 orchestrator regenerate 模式 user_msg 绑定原用户消息（审计/payload
  不再指向被软删除的旧回复）。
"""
from __future__ import annotations

import asyncio
import copy
import threading

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.bot import qq_bot
from memora.core import logmask
from memora.core.providers import (
    EmbeddingSettings,
    LLMSettings,
    _load_raw,
    save_embedding_settings,
    save_llm_settings,
)
from memora.services import proactive_service
from memora.services.container import Services
from memora.storage.db import Database


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "v0172.db")
    yield s
    s.close()


# ── 核心域：logmask 长号码整段吞掉 ──

def test_mask_long_number_starting_like_phone_no_residual():
    # 1[3-9] 开头的 16 位号码：修复前手机号模式先吃掉前 11 位，
    # 残留 "90123" 明文；现在卡号模式先整段吞掉
    out = logmask.mask("卡号 1391234567890123 谢谢")
    assert "[卡号已脱敏]" in out
    assert "90123" not in out
    # 19 位长号码同样整段吞掉
    assert logmask.mask("1391234567890123456") == "[卡号已脱敏]"
    # 普通 11 位手机号仍按手机号脱敏（未达卡号模式的 16 位门槛）
    assert logmask.mask("手机 13912345678") == "手机 [手机号已脱敏]"


# ── 核心域：配置读-改-写整体互斥 ──

def test_config_concurrent_save_keeps_both_sections(tmp_path):
    errors: list[Exception] = []

    def emb_writer():
        try:
            for i in range(30):
                save_embedding_settings(
                    tmp_path, EmbeddingSettings(model=f"emb-{i}", dim=8))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def llm_writer():
        try:
            for i in range(30):
                save_llm_settings(
                    tmp_path, LLMSettings(base_url="http://x",
                                          model=f"llm-{i}"))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    t = threading.Thread(target=emb_writer)
    t.start()
    llm_writer()
    t.join()
    assert errors == []
    raw = _load_raw(tmp_path)
    # 并发写后两个键并存（修复前：后写者以旧快照覆盖先写者的更新，
    # 静默丢失其中一个键）
    assert str(raw.get("model", "")).startswith("llm-")
    assert isinstance(raw.get("embedding"), dict)
    assert str(raw["embedding"].get("model", "")).startswith("emb-")


# ── 核心域：Database 事务串行化 / 关闭保护 ──

def test_transaction_commits_and_rolls_back(tmp_path):
    db = Database(tmp_path / "tx.db")
    try:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO users (id, created_at) VALUES ('u1', '2026-01-01')")
        assert db.conn.execute(
            "SELECT COUNT(*) FROM users").fetchone()[0] == 1
        # 事务块内异常 → 整体回滚
        with pytest.raises(RuntimeError), db.transaction() as conn:
            conn.execute(
                "INSERT INTO users (id, created_at) VALUES ('u2', '2026-01-02')")
            raise RuntimeError("boom")
        assert db.conn.execute(
            "SELECT COUNT(*) FROM users").fetchone()[0] == 1
    finally:
        db.close()


def test_close_rejects_reopen(tmp_path):
    db = Database(tmp_path / "closed.db")
    db.close()
    with pytest.raises(RuntimeError):
        _ = db.conn          # 惰性重开被拒绝
    with pytest.raises(RuntimeError), db.transaction():
        pass


# ── 核心域：QQ 机器人会话锁/信号量循环感知（v0.17.5 M-6 演进）──

def test_session_lock_rebuilt_on_new_loop():
    runner = qq_bot.QQBotRunner(services=None)

    async def _take():
        return runner._session_lock("s1")

    l1 = asyncio.run(_take())
    l2 = asyncio.run(_take())      # 新事件循环 → 整表重建
    assert l1 is not l2
    assert runner._session_locks is not None
    assert runner._session_locks["s1"] is l2

    async def _same():
        return (runner._session_lock("s1")
                is runner._session_lock("s1"))

    assert asyncio.run(_same())    # 同一循环重复获取 → 同一把锁

    # 不同会话 → 不同的锁（M-6 核心：会话之间互不阻塞）
    async def _diff():
        return runner._session_lock("a") is not runner._session_lock("b")

    assert asyncio.run(_diff())


def test_gen_sem_rebuilt_on_new_loop():
    runner = qq_bot.QQBotRunner(services=None)

    async def _take():
        return runner._gen_sem_for_loop()

    s1 = asyncio.run(_take())
    s2 = asyncio.run(_take())      # 新事件循环 → 重建
    assert s1 is not s2
    assert runner._gen_sem is s2


def test_stop_locked_resets_locks_and_bumps_generation():
    runner = qq_bot.QQBotRunner(services=None)
    gen0 = runner._generation

    async def _take():
        runner._session_lock("s1")
        runner._gen_sem_for_loop()

    asyncio.run(_take())
    assert runner._session_locks is not None
    # thread/client 均为 None → 安全早退
    runner._stop_locked(timeout=0.1)
    assert runner._session_locks is None
    assert runner._session_locks_loop is None
    assert runner._gen_sem is None
    assert runner._gen_sem_loop is None
    # 代际递增：旧实例在途回复据此放弃发送（v0.17.5 M-6）
    assert runner._generation == gen0 + 1


# ── M1：人格提议不回滚并发编辑 ──

async def test_suggest_updates_preserves_concurrent_edit(svc):
    base = svc.persona_service.get_or_create("local")
    base_traits = list(base["persona"].get("stable_traits") or [])

    class _EditingLLM:
        async def chat_json(self, messages, temperature=0.1,
                            max_tokens=2048, scene="unknown"):
            # 模拟 LLM await 窗口内用户经 PATCH /persona 编辑人格
            svc.persona_service.update_by_user(
                {"stable_traits": base_traits + ["手动添加的特质"]}, "local")
            # v0.17.6（A-M1）：提议生成侧按叶字段白名单过滤——这里用 schema
            # 内的合法叶字段（原 "user_preferences.food" 为臆造字段，现被
            # 生成侧拦截，与本测试「并发编辑不回滚」的意图无关）
            return {"suggestions": [
                {"field": "user_preferences.preferred_name", "value": "小辣",
                 "reason": "用户提到", "impact": "low"}]}

    svc.persona_service._llm = lambda: _EditingLLM()  # type: ignore[method-assign]
    added = await svc.persona_service.suggest_updates(
        [{"type": "preference", "content": "用户说喜欢吃辣"}], "local")
    assert len(added) == 1
    fresh = svc.persona_service.get_or_create("local")
    # 并发编辑未被回滚（v0.17.2：LLM 返回后重读最新档案再落盘）
    assert "手动添加的特质" in (fresh["persona"].get("stable_traits") or [])
    # 新提议追加在最新 pending 之上
    assert any(s.get("field") == "user_preferences.preferred_name"
               for s in (fresh.get("pending") or []))


# ── M2：亲密度评估执行期复查记忆开关 ──

class _ScoreLLM:
    async def chat_json(self, messages, temperature=0.1,
                        max_tokens=2048, scene="unknown"):
        return {"score": 55, "reason": "自然分享生活"}


def _with_dialog(svc, sid: str, turns: int = 2) -> None:
    for i in range(turns):
        svc.sessions.add_message(sid, "user", f"用户说{i}：聊聊天")
        svc.sessions.add_message(sid, "assistant", f"AI答{i}：陪着你")


async def test_evaluate_skips_traceless_after_enqueue(svc):
    svc.get_llm = lambda: _ScoreLLM()  # type: ignore[method-assign]
    sid = svc.session_service.create(title="无痕测试")["id"]
    _with_dialog(svc, sid)
    # 任务入队后用户才开启无痕（模拟排队时序窗口）
    svc.session_service.set_memory_disabled(sid, True)
    assert await svc.intimacy_service.evaluate(sid) is None
    assert svc.intimacies.count() == 0


async def test_evaluate_skips_when_memory_disabled_globally(svc):
    svc.get_llm = lambda: _ScoreLLM()  # type: ignore[method-assign]
    svc.settings.set("memory_enabled", False)
    sid = svc.session_service.create(title="不记忆模式")["id"]
    _with_dialog(svc, sid)
    assert await svc.intimacy_service.evaluate(sid) is None
    assert svc.intimacies.count() == 0


# ── M3：备份原子写 ──

def test_run_backup_failure_leaves_no_partial_file(tmp_path, monkeypatch):
    from memora.services import backup_service
    s = Services(data_dir=tmp_path, db_path=tmp_path / "bk.db")
    try:
        def boom(a, b):
            raise OSError("磁盘已满")

        monkeypatch.setattr(backup_service.os, "replace", boom)
        with pytest.raises(OSError):
            backup_service.run_backup(s)
        d = backup_service._backup_dir(s)
        # 无截断 .json 残留、无 .tmp 半成品
        assert list(d.glob("*.json")) == []
        assert list(d.glob("*.tmp")) == []
    finally:
        s.close()


# ── L1：主动关心执行期复查开关 ──

class _RecordingLLM:
    def __init__(self):
        self.stream_calls = 0

    async def chat_stream(self, messages, temperature=0.7,
                          max_tokens=1024, scene="unknown"):
        self.stream_calls += 1
        yield "今天有没有好好吃饭？"

    async def chat(self, messages, temperature=0.7,
                   max_tokens=2048, scene="unknown"):
        return "（模拟）"

    async def chat_json(self, messages, temperature=0.1,
                        max_tokens=2048, scene="unknown"):
        return []


async def test_run_skips_when_switches_off_at_runtime(svc):
    fake = _RecordingLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = svc.session_service.create(title="普通会话")["id"]
    svc.sessions.add_message(sid, "user", "今天好累")
    svc.sessions.add_message(sid, "assistant", "辛苦啦")
    # 任务入队后用户关闭主动关心 → 执行期不再调用 LLM
    svc.settings.set("proactive_enabled", False)
    assert await proactive_service.run(svc) is False
    assert fake.stream_calls == 0
    # 关闭记忆（无痕模式）同样跳过
    svc.settings.set("proactive_enabled", True)
    svc.settings.set("memory_enabled", False)
    assert await proactive_service.run(svc) is False
    assert fake.stream_calls == 0


# ── L2：批量导入人格强制上限 ──

def test_import_identities_enforces_max_personas(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "cap.db")
    try:
        s.persona_service.MAX_PERSONAS = 2  # 实例级覆盖（类属性为 8）
        base = copy.deepcopy(
            s.persona_service.get_or_create("local")["persona"])
        entries = [{"name": f"人格{i}", "persona": copy.deepcopy(base),
                    "is_active": i == 0} for i in range(5)]
        pid_map = s.persona_service.import_identities(entries)
        # 目录已有 1 个 "local"、上限 2 → 只导入 1 个，其余 4 个跳过
        assert len(pid_map) == 1
        assert s.personas.count_catalog() == 2
    finally:
        s.close()


# ── L3：chat_stream 包装层 error 必伴随 done ──

def test_chat_stream_wrapper_emits_done_after_error(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "sse.db")
    try:
        async def _boom(*args, **kwargs):
            raise RuntimeError("boom")
            yield ""  # pragma: no cover — 使函数成为异步生成器

        s.orchestrator.chat = _boom  # type: ignore[method-assign]
        c = TestClient(create_app(s))
        r = c.post("/api/v1/chat/stream",
                   json={"session_id": "", "message": "你好"})
        assert r.status_code == 200
        assert "event: error" in r.text
        # v0.17.2：补发收尾 done(failed)，与编排器契约一致
        assert "event: done" in r.text
        assert '"failed": true' in r.text
    finally:
        s.close()


# ── L4：图谱关系抽取不画跨人格边 ──

async def test_extract_relations_skips_foreign_persona(svc):
    svc.settings.set("graph_llm_edges", True)
    svc.memories.insert({"id": "mA", "user_id": "pA", "type": "fact",
                         "content": "A的事", "status": "confirmed"})
    svc.memories.insert({"id": "mB", "user_id": "pB", "type": "fact",
                         "content": "B的事", "status": "confirmed"})
    svc.memories.insert({"id": "mC", "user_id": "pA", "type": "fact",
                         "content": "C的事", "status": "confirmed"})

    class _LinkLLM:
        async def chat_json(self, messages, temperature=0.1,
                            max_tokens=2048, scene="unknown"):
            return {"links": [{"target_id": "mC", "relation": "相关"}]}

    svc.graph_service._llm = lambda: _LinkLLM()  # type: ignore[method-assign]
    result = await svc.graph_service.extract_relations(["mA", "mB"])
    # 锚定人格 pA（首条），候选池 [mC]；mB 属 pB 应被跳过
    # （修复前：mA→mC 与 mB→mC 各画一条边，extracted==2）
    assert result["extracted"] == 1


# ── L5：regenerate 模式审计/payload 指向用户消息 ──

class _ReplyLLM:
    async def chat_stream(self, messages, temperature=0.7,
                          max_tokens=1024, scene="unknown"):
        yield "好的，那我重新说一遍。"

    async def chat(self, messages, temperature=0.7,
                   max_tokens=2048, scene="unknown"):
        return "（模拟）"

    async def chat_json(self, messages, temperature=0.1,
                        max_tokens=2048, scene="unknown"):
        return []


async def test_regenerate_extract_payload_points_to_user_message(svc):
    fake = _ReplyLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    sid = svc.session_service.create(title="重生成")["id"]
    svc.sessions.add_message(sid, "user", "今天天气怎么样？")
    svc.sessions.add_message(sid, "assistant", "今天下雨。")
    recent = svc.sessions.get_recent_messages(sid, 10)
    user_mid = str(recent[-2].get("message_id") or "")
    old_mid = str(recent[-1].get("message_id") or "")

    events = []
    async for ev in svc.orchestrator.chat(
            sid, "", regenerate_message_id=old_mid):
        events.append(ev)
    assert any(e["event"] == "done" for e in events)

    payload = svc.jobs.pending_payload("extract") or {}
    ids = payload.get("message_ids") or []
    # extract payload 指向真实用户消息，不再含被软删除的旧回复
    assert user_mid in ids
    assert old_mid not in ids
