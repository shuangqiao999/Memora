"""记忆作用域（全局/仅本会话）与无痕会话测试。

覆盖：旧库列迁移、存储层作用域过滤、检索过滤、set_scope、
无痕会话开关、编排器跳过记忆读写、API 路由。
"""
from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services
from memora.storage.db import Database


def _svc(tmp_path, name: str = "scope") -> Services:
    return Services(data_dir=tmp_path, db_path=tmp_path / f"{name}.db")


# ── 旧库迁移 ──

def test_migration_old_db_adds_columns(tmp_path):
    """旧版数据库（无 scope / memory_disabled 列）打开后自动补列，默认值兜底。"""
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.executescript("""
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        summary_enc TEXT NOT NULL DEFAULT '', summary_upto INTEGER NOT NULL DEFAULT 0,
        emotion TEXT NOT NULL DEFAULT '',
        relation_stage TEXT NOT NULL DEFAULT 'acquaintance',
        intimacy INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE memories (
        id TEXT PRIMARY KEY, user_id TEXT NOT NULL DEFAULT 'local',
        session_id TEXT NOT NULL DEFAULT '', type TEXT NOT NULL,
        content TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
        source_message_ids TEXT NOT NULL DEFAULT '[]',
        confidence REAL NOT NULL DEFAULT 0.5,
        sensitivity TEXT NOT NULL DEFAULT 'normal',
        status TEXT NOT NULL DEFAULT 'candidate',
        requires_confirmation INTEGER NOT NULL DEFAULT 0,
        locked INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        expires_at TEXT NOT NULL DEFAULT '');
    INSERT INTO sessions (id, title, created_at, updated_at)
        VALUES ('old1', '旧会话', 't', 't');
    INSERT INTO memories (id, type, content, status, created_at, updated_at)
        VALUES ('oldm', 'fact', '旧记忆', 'confirmed', 't', 't');
    """)
    conn.commit()
    conn.close()

    db = Database(db_path)
    try:
        cols_s = {r["name"] for r in
                  db.conn.execute("PRAGMA table_info(sessions)")}
        cols_m = {r["name"] for r in
                  db.conn.execute("PRAGMA table_info(memories)")}
        assert "memory_disabled" in cols_s
        assert "scope" in cols_m
        row = db.conn.execute(
            "SELECT memory_disabled FROM sessions WHERE id='old1'").fetchone()
        assert row["memory_disabled"] == 0
        row = db.conn.execute(
            "SELECT scope FROM memories WHERE id='oldm'").fetchone()
        assert row["scope"] == "global"
        # 旧数据仍可正常读取
        m = db.conn.execute("SELECT * FROM memories WHERE id='oldm'").fetchone()
        assert m["content"] == "旧记忆"
    finally:
        db.close()
    # 幂等：重复打开不再报错
    db2 = Database(db_path)
    db2.close()


# ── 存储层 ──

def test_store_insert_scope(tmp_path):
    s = _svc(tmp_path, "store")
    try:
        m = s.memories.insert({"id": "a", "type": "fact", "content": "x",
                               "status": "confirmed"})
        assert m["scope"] == "global"  # 默认全局
        m = s.memories.insert({"id": "b", "type": "fact", "content": "y",
                               "scope": "session", "session_id": "S",
                               "status": "confirmed"})
        assert m["scope"] == "session"
        m = s.memories.insert({"id": "c", "type": "fact", "content": "z",
                               "scope": "bogus", "status": "confirmed"})
        assert m["scope"] == "global"  # 非法值回落
    finally:
        s.close()


def test_store_active_confirmed_filter(tmp_path):
    s = _svc(tmp_path, "filter")
    try:
        base = {"type": "fact", "confidence": 0.9, "status": "confirmed"}
        s.memories.insert({**base, "id": "g", "content": "全局记忆"})
        s.memories.insert({**base, "id": "a", "content": "会话A记忆",
                           "scope": "session", "session_id": "A"})
        s.memories.insert({**base, "id": "b", "content": "会话B记忆",
                           "scope": "session", "session_id": "B"})
        # None = 全库（图谱/回填/人格摘要等全局视图）
        assert {m["id"] for m in s.memories.active_confirmed()} == {"g", "a", "b"}
        assert {m["id"] for m in s.memories.active_confirmed("A")} == {"g", "a"}
        assert {m["id"] for m in s.memories.active_confirmed("B")} == {"g", "b"}
        # 无会话上下文 → 仅全局
        assert {m["id"] for m in s.memories.active_confirmed("")} == {"g"}
    finally:
        s.close()


# ── 检索过滤 ──

def _seed_scope_memories(s: Services) -> None:
    s.memories.insert({"id": "g", "type": "preference", "content": "喜欢喝奶茶",
                       "confidence": 0.9, "status": "confirmed"})
    s.memories.insert({"id": "a", "type": "fact", "content": "住在杭州",
                       "confidence": 0.9, "status": "confirmed",
                       "scope": "session", "session_id": "A"})


def test_search_scope_filter(tmp_path):
    s = _svc(tmp_path, "search")
    try:
        _seed_scope_memories(s)
        # 会话 A：本会话记忆可见
        assert {r["id"] for r in
                s.memory_service.search("住在杭州", session_id="A")} == {"a"}
        # 会话 B：A 的会话记忆不可见（不串扰）
        assert s.memory_service.search("住在杭州", session_id="B") == []
        # 无会话上下文：会话记忆不可见
        assert s.memory_service.search("住在杭州") == []
        # 全局记忆处处可见
        assert {r["id"] for r in
                s.memory_service.search("喜欢喝奶茶", session_id="B")} == {"g"}
        assert {r["id"] for r in
                s.memory_service.search("喜欢喝奶茶", session_id="A")} == {"g"}
    finally:
        s.close()


async def test_search_hybrid_scope_filter(tmp_path):
    """混合检索同样过滤（未配置 Embedding → 字面降级路径）。"""
    s = _svc(tmp_path, "hybrid")
    try:
        _seed_scope_memories(s)
        res = await s.memory_service.search_hybrid("住在杭州", session_id="A")
        assert {r["id"] for r in res} == {"a"}
        res = await s.memory_service.search_hybrid("住在杭州", session_id="B")
        assert res == []
    finally:
        s.close()


# ── set_scope 与审计 ──

def test_set_scope(tmp_path):
    s = _svc(tmp_path, "setscope")
    try:
        s.memories.insert({"id": "m1", "type": "fact", "content": "x",
                           "status": "confirmed"})
        r = s.memory_service.set_scope("m1", "session")
        assert r and r["scope"] == "session"
        assert s.memory_service.set_scope("m1", "bogus") is None  # 非法值
        assert s.memory_service.set_scope("nope", "global") is None  # 不存在
        events = s.audit.list_events(limit=10)
        assert any(e["event_type"] == "memory.scope_changed"
                   for e in events)
        r = s.memory_service.set_scope("m1", "global")
        assert r["scope"] == "global"
    finally:
        s.close()


# ── 无痕会话开关 ──

def test_session_memory_toggle(tmp_path):
    s = _svc(tmp_path, "toggle")
    try:
        sess = s.session_service.create("会话")
        sid = sess["id"]
        assert s.session_service.get(sid)["memory_disabled"] is False
        assert s.session_service.set_memory_disabled(sid, True) is True
        assert s.session_service.get(sid)["memory_disabled"] is True
        listed = {x["id"]: x for x in s.session_service.list_sessions()}
        assert listed[sid]["memory_disabled"] is True
        assert s.session_service.set_memory_disabled("nope", True) is False
        # 恢复
        assert s.session_service.set_memory_disabled(sid, False) is True
        assert s.session_service.get(sid)["memory_disabled"] is False
    finally:
        s.close()


# ── 编排器集成 ──

class _FakeLLM:
    async def chat_stream(self, messages, temperature=0.8, max_tokens=1024, scene="unknown"):
        yield "好呀，奶茶我也喜欢。"


async def test_orchestrator_normal_session_injects_memory(tmp_path, monkeypatch):
    """普通会话：命中记忆 → memories 事件 + 抽取任务入队。"""
    s = _svc(tmp_path, "orch-normal")
    try:
        monkeypatch.setattr(s, "get_llm", lambda: _FakeLLM())
        s.memories.insert({"id": "g", "type": "preference",
                           "content": "喜欢喝奶茶", "confidence": 0.9,
                           "status": "confirmed"})
        sess = s.session_service.create("测试会话")
        events = [ev async for ev in
                  s.orchestrator.chat(sess["id"], "我喜欢喝奶茶")]
        mem_events = [ev for ev in events if ev["event"] == "memories"]
        assert mem_events and mem_events[0]["data"]["count"] >= 1
        meta = next(ev for ev in events if ev["event"] == "meta")
        assert meta["data"]["memory_disabled"] is False
        assert s.jobs.has_pending("extract")
    finally:
        s.close()


async def test_orchestrator_traceless_session_skips_memory(tmp_path,
                                                            monkeypatch):
    """无痕会话：不注入记忆、不发 memories 事件、不入队抽取；消息仍保存。"""
    s = _svc(tmp_path, "orch-traceless")
    try:
        monkeypatch.setattr(s, "get_llm", lambda: _FakeLLM())
        s.memories.insert({"id": "g", "type": "preference",
                           "content": "喜欢喝奶茶", "confidence": 0.9,
                           "status": "confirmed"})
        sess = s.session_service.create("无痕会话")
        sid = sess["id"]
        s.session_service.set_memory_disabled(sid, True)

        events = [ev async for ev in s.orchestrator.chat(sid, "我喜欢喝奶茶")]
        assert not any(ev["event"] == "memories" for ev in events)
        notices = [ev for ev in events if ev["event"] == "notice"
                   and ev["data"].get("code") == "session_memory_off"]
        assert notices, "应提示无痕会话状态"
        meta = next(ev for ev in events if ev["event"] == "meta")
        assert meta["data"]["memory_disabled"] is True
        assert not s.jobs.has_pending("extract")
        # 聊天记录仍正常保存（无痕 ≠ 不保存消息）
        msgs = s.session_service.get_messages(sid)
        assert any(m["role"] == "user" and m["content"] == "我喜欢喝奶茶"
                   for m in msgs)
        assert any(m["role"] == "assistant" for m in msgs)
    finally:
        s.close()


async def test_orchestrator_session_scoped_not_leaked(tmp_path, monkeypatch):
    """会话级作用域：A 会话的「仅本会话」记忆不出现在 B 会话。"""
    s = _svc(tmp_path, "orch-leak")
    try:
        monkeypatch.setattr(s, "get_llm", lambda: _FakeLLM())
        s.memories.insert({"id": "a", "type": "fact", "content": "住在杭州",
                           "confidence": 0.9, "status": "confirmed",
                           "scope": "session", "session_id": "SESS-A"})
        s.sessions.ensure_session("SESS-A", "会话A")
        s.sessions.ensure_session("SESS-B", "会话B")
        ev_a = [ev async for ev in s.orchestrator.chat("SESS-A", "我住在杭州")]
        assert any(ev["event"] == "memories" for ev in ev_a)
        ev_b = [ev async for ev in s.orchestrator.chat("SESS-B", "我住在杭州")]
        assert not any(ev["event"] == "memories" for ev in ev_b)
    finally:
        s.close()


# ── API 路由 ──

def test_api_memory_scope_patch(tmp_path):
    s = _svc(tmp_path, "api-scope")
    try:
        c = TestClient(create_app(s))
        s.memories.insert({"id": "m1", "type": "fact", "content": "x",
                           "status": "confirmed"})
        r = c.patch("/api/v1/memories/m1", json={"scope": "session"})
        assert r.status_code == 200
        assert r.json()["memory"]["scope"] == "session"
        r = c.patch("/api/v1/memories/m1", json={"scope": "bogus"})
        assert r.status_code == 400
        r = c.patch("/api/v1/memories/nope", json={"scope": "global"})
        assert r.status_code == 404
        r = c.patch("/api/v1/memories/m1", json={})
        assert r.status_code == 400  # 没有可更新的内容
        # 内容与作用域可同请求更新
        r = c.patch("/api/v1/memories/m1",
                    json={"content": "改过的内容", "scope": "global"})
        assert r.status_code == 200
        m = r.json()["memory"]
        assert m["content"] == "改过的内容" and m["scope"] == "global"
    finally:
        s.close()


def test_api_memories_source_title(tmp_path):
    s = _svc(tmp_path, "api-title")
    try:
        sess = s.session_service.create("杭州闲聊")
        s.memories.insert({"id": "m1", "session_id": sess["id"],
                           "scope": "session", "type": "fact",
                           "content": "住在杭州", "confidence": 0.9,
                           "status": "confirmed"})
        s.memories.insert({"id": "m2", "type": "fact", "content": "全局记忆",
                           "confidence": 0.9, "status": "confirmed"})
        c = TestClient(create_app(s))
        items = {m["id"]: m for m in c.get("/api/v1/memories").json()["memories"]}
        assert items["m1"]["source_title"] == "杭州闲聊"
        assert "source_title" not in items["m2"]  # 全局记忆不附带
    finally:
        s.close()


def test_api_session_memory_route(tmp_path):
    s = _svc(tmp_path, "api-session")
    try:
        c = TestClient(create_app(s))
        sess = s.session_service.create("会话A")
        sid = sess["id"]
        r = c.patch(f"/api/v1/sessions/{sid}/memory",
                    json={"memory_disabled": True})
        assert r.status_code == 200
        assert r.json()["session"]["memory_disabled"] is True
        listed = {x["id"]: x for x in c.get("/api/v1/sessions").json()["sessions"]}
        assert listed[sid]["memory_disabled"] is True
        r = c.patch("/api/v1/sessions/nope/memory",
                    json={"memory_disabled": True})
        assert r.status_code == 404
        r = c.patch(f"/api/v1/sessions/{sid}/memory",
                    json={"memory_disabled": False})
        assert r.json()["session"]["memory_disabled"] is False
    finally:
        s.close()


# ── 删除会话级联清理「仅本会话」记忆 ──

def test_store_session_scoped_and_count(tmp_path):
    s = _svc(tmp_path, "cascade-store")
    try:
        s.memories.insert({"id": "g1", "session_id": "A", "type": "fact",
                           "content": "A全局", "status": "confirmed"})
        s.memories.insert({"id": "s1", "session_id": "A", "type": "fact",
                           "content": "A会话记忆", "status": "confirmed",
                           "scope": "session"})
        s.memories.insert({"id": "s2", "session_id": "A", "type": "fact",
                           "content": "A会话候选", "status": "candidate",
                           "scope": "session"})
        s.memories.insert({"id": "s3", "session_id": "B", "type": "fact",
                           "content": "B会话记忆", "status": "confirmed",
                           "scope": "session"})
        s.memories.insert({"id": "s4", "session_id": "A", "type": "fact",
                           "content": "A已删", "status": "deleted",
                           "scope": "session"})
        # 只取该会话名下未删除的「仅本会话」记忆
        assert {m["id"] for m in s.memories.session_scoped("A")} == {"s1", "s2"}
        assert {m["id"] for m in s.memories.session_scoped("B")} == {"s3"}
        assert s.memories.session_scoped("") == []
        assert s.memories.session_scoped("nope") == []
        counts = s.memories.count_session_scoped()
        assert counts == {"A": 2, "B": 1}
    finally:
        s.close()


def test_service_delete_session_scoped(tmp_path):
    s = _svc(tmp_path, "cascade-svc")
    try:
        s.memories.insert({"id": "g1", "session_id": "A", "type": "fact",
                           "content": "A全局", "status": "confirmed"})
        s.memories.insert({"id": "s1", "session_id": "A", "type": "fact",
                           "content": "A会话记忆", "status": "confirmed",
                           "scope": "session"})
        deleted = s.memory_service.delete_session_scoped("A")
        assert [m["id"] for m in deleted] == ["s1"]
        # 全局记忆保留；会话记忆软删除
        assert s.memories.get("g1") is not None
        assert s.memories.get("s1")["status"] == "deleted"
        # 审计带级联标记
        events = s.audit.list_events(limit=10)
        cascaded = [e for e in events
                    if e["event_type"] == "memory.deleted"
                    and e["detail"].get("cascade") == "session_deleted"]
        assert len(cascaded) == 1
        # 无记忆 / 空会话 ID → 空列表，不报错
        assert s.memory_service.delete_session_scoped("A") == []
        assert s.memory_service.delete_session_scoped("") == []
    finally:
        s.close()


def test_api_session_list_scoped_count(tmp_path):
    s = _svc(tmp_path, "cascade-count")
    try:
        sess = s.session_service.create("会话A")
        sid = sess["id"]
        s.memories.insert({"id": "s1", "session_id": sid, "type": "fact",
                           "content": "会话记忆", "status": "confirmed",
                           "scope": "session"})
        s.memories.insert({"id": "g1", "session_id": sid, "type": "fact",
                           "content": "全局", "status": "confirmed"})
        c = TestClient(create_app(s))
        listed = {x["id"]: x
                  for x in c.get("/api/v1/sessions").json()["sessions"]}
        assert listed[sid]["scoped_memory_count"] == 1
    finally:
        s.close()


def test_api_delete_session_cascade(tmp_path):
    s = _svc(tmp_path, "cascade-api")
    try:
        sess = s.session_service.create("会话A")
        sid = sess["id"]
        s.memories.insert({"id": "g1", "session_id": sid, "type": "fact",
                           "content": "A全局", "status": "confirmed"})
        s.memories.insert({"id": "s1", "session_id": sid, "type": "fact",
                           "content": "A会话记忆", "status": "confirmed",
                           "scope": "session"})
        c = TestClient(create_app(s))
        # 默认不级联：会话删除，记忆保留
        r = c.delete(f"/api/v1/sessions/{sid}")
        assert r.status_code == 200
        assert r.json()["deleted_memories"] == 0
        assert s.memories.get("s1") is not None
        # 带级联参数：清理「仅本会话」记忆，全局保留
        sess2 = s.session_service.create("会话B")
        sid2 = sess2["id"]
        s.memories.insert({"id": "s2", "session_id": sid2, "type": "fact",
                           "content": "B会话记忆", "status": "confirmed",
                           "scope": "session"})
        r = c.delete(f"/api/v1/sessions/{sid2}?delete_memories=true")
        assert r.status_code == 200
        assert r.json()["deleted_memories"] == 1
        assert s.memories.get("s2")["status"] == "deleted"
        assert s.memories.get("g1") is not None
        assert s.memories.get("s1") is not None
        # 不存在的会话 → 404
        r = c.delete("/api/v1/sessions/nope?delete_memories=true")
        assert r.status_code == 404
    finally:
        s.close()
