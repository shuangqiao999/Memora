"""v0.12.0 多人格数据隔离验收。

覆盖（用户要求「任何一个漏了就是跨人格串数据」）：
- 记忆归属与检索/统计按人格过滤（显式 None = 全局视图）
- 会话按人格隔离（列表过滤、显式归属、全局视图）
- 亲密度/用户画像按人格（评估锚定会话人格、注入跟随激活人格）
- 冲突裁决只在同人格内进行（跨人格相似表述互不裁决）
- worker 任务从会话派生归属（入队后切换人格不影响落点）
- 级联删除物理清除（记忆/向量ID/图谱边/会话消息/亲密度/画像）
- 导出导入归属重映射（备份数据的归属跟着人格走）
- 旧库迁移：存量会话/亲密度自动归「默认人格」并可见
- 切换人格即时性：亲密度/画像/会话列表立即跟随激活人格
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from memora.api.routes import _SETTINGS_KEYS
from memora.services import worker
from memora.services.container import Services
from memora.storage.db import Database


def _svc(tmp_path, name: str = "iso") -> Services:
    return Services(data_dir=tmp_path, db_path=tmp_path / f"{name}.db")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class _FakeExtractLLM:
    """记忆抽取模型路桩：返回预置候选（test_memory.py 同模式）。"""

    def __init__(self, items: list[dict]) -> None:
        self._items = items

    async def chat_json(self, messages, temperature=0.1, max_tokens=1024, scene="unknown"):
        return self._items


class _FakeScoreLLM:
    """亲密度评估模型路桩：固定打分。"""

    def __init__(self, score: int = 60) -> None:
        self._score = score

    async def chat_json(self, messages, temperature=0.1, max_tokens=256, scene="unknown"):
        return {"score": self._score, "reason": "聊得投机"}


# ── 记忆归属与检索隔离 ──

def test_memory_insert_attributed_to_active_persona(tmp_path):
    s = _svc(tmp_path)
    try:
        # 未显式指定 → 归属激活人格（存储层 provider）
        m1 = s.memories.insert({"id": "m1", "type": "fact",
                                "content": "默认人格的记忆",
                                "status": "confirmed"})
        assert m1["user_id"] == "local"
        # 显式指定优先于 provider
        m2 = s.memories.insert({"id": "m2", "type": "fact",
                                "content": "显式归属", "user_id": "pX",
                                "status": "confirmed"})
        assert m2["user_id"] == "pX"
        # 新建人格并激活 → 后续插入归属新人格
        p = s.persona_service.create_identity("姐姐")
        pid = p["user_id"]
        m3 = s.memories.insert({"id": "m3", "type": "fact",
                                "content": "姐姐的记忆",
                                "status": "confirmed"})
        assert m3["user_id"] == pid
    finally:
        s.close()


def test_memory_list_stats_scoped_by_persona(tmp_path):
    s = _svc(tmp_path)
    try:
        s.memories.insert({"id": "a1", "type": "fact", "content": "甲",
                           "status": "confirmed"})
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        s.memories.insert({"id": "b1", "type": "fact", "content": "乙的记忆",
                           "user_id": pid, "status": "confirmed"})
        # 默认（激活人格=乙）：只见乙
        assert {m["id"] for m in s.memories.list_memories()} == {"b1"}
        # 显式 None = 全局视图：两个人格都在
        assert {m["id"] for m in
                s.memories.list_memories(persona_id=None)} == {"a1", "b1"}
        assert {m["id"] for m in
                s.memories.list_memories(persona_id="local")} == {"a1"}
        # active_confirmed 同样按人格过滤
        assert [m["id"] for m in
                s.memories.active_confirmed(persona_id=pid)] == ["b1"]
        assert [m["id"] for m in
                s.memories.active_confirmed(persona_id=None)] \
            == ["a1", "b1"]
        # 统计口径：激活人格 vs 全局
        assert s.memories.stats()["total"] == 1
        assert s.memories.stats(persona_id=None)["total"] == 2
    finally:
        s.close()


# ── 会话按人格隔离 ──

def test_session_isolation_by_persona(tmp_path):
    s = _svc(tmp_path)
    try:
        sa = s.session_service.create("默认会话")
        assert sa["persona_id"] == "local"
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        sb = s.session_service.create("乙的会话")
        assert sb["persona_id"] == pid
        # 显式归属优先（激活乙时仍建到 local 名下）
        sc = s.session_service.create("指定归属", persona_id="local")
        assert sc["persona_id"] == "local"
        # 列表按激活人格过滤（sc 显式归属 local → 不出现在乙的列表）
        assert {x["id"] for x in s.session_service.list_sessions()} \
            == {sb["id"]}
        s.persona_service.activate_identity("local")
        assert {x["id"] for x in s.session_service.list_sessions()} \
            == {sa["id"], sc["id"]}
        # 存储层全局视图
        all_ids = {x["id"] for x in
                   s.sessions.list_sessions(limit=100, persona_id=None)}
        assert all_ids == {sa["id"], sb["id"], sc["id"]}
    finally:
        s.close()


# ── 亲密度按人格隔离 ──

def test_intimacy_scoped_by_persona(tmp_path):
    s = _svc(tmp_path)
    try:
        s.intimacies.add(30, "熟悉", "默认人格历史", session_id="s1")
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        s.intimacies.add(70, "亲近", "乙的历史", session_id="s2",
                         persona_id=pid)
        # 激活乙：latest/count 只看乙
        assert s.intimacies.latest()["persona_id"] == pid
        assert s.intimacies.count() == 1
        # 显式人格与全局视图
        assert s.intimacies.latest("local")["score"] == 30
        assert s.intimacies.count(persona_id=None) == 2
        assert {r["persona_id"] for r in
                s.intimacies.list_recent(limit=10, persona_id=None)} \
            == {"local", pid}
    finally:
        s.close()


async def test_intimacy_evaluate_anchors_session_persona(tmp_path):
    """评估归属会话的人格（而非激活人格）；current() 读激活人格。"""
    s = _svc(tmp_path)
    try:
        sess = s.session_service.create("会话")
        sid = sess["id"]
        s.session_service.add_user_message(sid, "今天好累")
        s.session_service.add_assistant_message(sid, "辛苦啦，休息一下")
        s.get_llm = lambda: _FakeScoreLLM(60)  # type: ignore[method-assign]
        row = await s.intimacy_service.evaluate(sid)
        assert row is not None and row["persona_id"] == "local"
        # 切到新人格：评估仍落 local（会话归属），乙无历史
        s.persona_service.create_identity("乙")
        assert s.intimacies.latest() is None          # 激活乙 → 无历史
        assert s.intimacy_service.current()["score"] is None
        # 切回默认人格：历史立即可见（切换即时性）
        s.persona_service.activate_identity("local")
        cur = s.intimacy_service.current()
        assert cur["score"] == 60 and cur["eval_count"] == 1
    finally:
        s.close()


# ── 用户画像按人格隔离 ──

def test_profile_isolation_and_switch_immediacy(tmp_path):
    s = _svc(tmp_path)
    try:
        # 默认人格的 active 画像
        s.profiles.create("local", status="active", summary="默认画像")
        s.profiles.insert_item("local", "frequent_topic", "默认话题",
                               status="active")
        assert "默认画像" in s.profile_service.injection_text()
        # 新人格的 active 画像
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        s.profiles.create(pid, status="active", summary="乙的画像")
        s.profiles.insert_item(pid, "frequent_topic", "乙的话题",
                               status="active")
        # 注入跟随激活人格
        assert "乙的画像" in s.profile_service.injection_text()
        assert "默认画像" not in s.profile_service.injection_text()
        # 删除画像只清目标人格
        assert s.profile_service.delete(pid) is True
        assert s.profiles.get(pid) is None
        assert s.profiles.get("local") is not None
        s.persona_service.activate_identity("local")
        assert "默认画像" in s.profile_service.injection_text()
    finally:
        s.close()


def test_profile_wipe_only_target_persona(tmp_path):
    """存储层级联原语：wipe_profile 只删目标人格（主行+分项+版本）。"""
    s = _svc(tmp_path)
    try:
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        for pid_ in ("local", pid):
            s.profiles.create(pid_, status="active", summary=f"{pid_}画像")
            s.profiles.insert_item(pid_, "frequent_topic", f"{pid_}话题",
                                   status="active")
            s.profiles.archive_version(pid_, 1, f"{pid_}摘要", [])
        s.profiles.wipe_profile(pid)
        assert s.profiles.get(pid) is None
        assert s.profiles.list_items(pid) == []
        assert s.profiles.list_versions(pid) == []
        # 默认人格完好
        block = s.profiles.get("local")
        assert block is not None and block["status"] == "active"
        assert len(s.profiles.list_items("local")) == 1
        assert len(s.profiles.list_versions("local")) == 1
    finally:
        s.close()


# ── 冲突裁决限同人格 ──

async def test_conflict_adjudication_same_persona_only(tmp_path):
    """跨人格的相似/矛盾表述互不裁决：同人格内冲突检测照常工作。"""
    s = _svc(tmp_path)
    try:
        # 默认人格内：否定翻转 → 冲突候选（对照组）
        s.memories.insert({"id": "old1", "type": "preference",
                           "content": "用户喜欢喝奶茶", "confidence": 0.9,
                           "status": "confirmed"})
        s.memory_service._llm = lambda: _FakeExtractLLM([  # type: ignore[method-assign]
            {"type": "preference", "content": "用户不喜欢喝奶茶",
             "confidence": 0.95, "sensitivity": "normal"},
        ])
        ins_local = await s.memory_service.extract(
            "s1", [{"role": "user", "content": "其实我改主意了"}], ["m1"])
        assert len(ins_local) == 1
        assert ins_local[0]["user_id"] == "local"
        assert ins_local[0]["conflict_with"] == ["old1"]
        # 切到新人格：同样表述跨人格不可见 → 无冲突、直接入库
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        ins_b = await s.memory_service.extract(
            "s2", [{"role": "user", "content": "其实我改主意了"}], ["m2"],
            persona_id=pid)
        assert len(ins_b) == 1
        assert ins_b[0]["user_id"] == pid
        assert ins_b[0]["conflict_with"] == []   # 不与 old1 裁决
        # 新人格内部照常裁决：给乙一条肯定记忆（另一话题，避免与上面
        # 入库的「不喜欢喝奶茶」构成包含关系而触发去重），再抽否定翻转
        s.memories.insert({"id": "old2", "type": "preference",
                           "content": "用户喜欢喝豆浆", "confidence": 0.9,
                           "status": "confirmed", "user_id": pid})
        s.memory_service._llm = lambda: _FakeExtractLLM([  # type: ignore[method-assign]
            {"type": "preference", "content": "用户不喜欢喝豆浆",
             "confidence": 0.95, "sensitivity": "normal"},
        ])
        ins_b2 = await s.memory_service.extract(
            "s3", [{"role": "user", "content": "闲聊"}], ["m3"],
            persona_id=pid)
        b2 = [m for m in ins_b2 if "豆浆" in m["content"]]
        assert b2 and "old2" in b2[0]["conflict_with"]
    finally:
        s.close()


# ── worker 任务从会话派生归属 ──

async def test_worker_extract_derives_persona_from_session(tmp_path):
    """记忆抽取归属 = 会话归属人格：任务入队后切换激活人格不改变落点。"""
    s = _svc(tmp_path)
    try:
        sess = s.session_service.create("会话")
        sid = sess["id"]
        s.session_service.add_user_message(sid, "我特别喜欢喝奶茶")
        # 抽取前切到新人格（模拟入队后切换）
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        await worker._handle_extract(s, {"session_id": sid})
        rows = s.memories.list_memories(persona_id=None)
        assert rows, "规则路应至少抽出一条记忆"
        assert all(m["user_id"] == "local" for m in rows)  # 会话归属
        assert pid != "local"
    finally:
        s.close()


# ── 级联物理删除 ──

def test_cascade_delete_physically_removes_persona_data(tmp_path):
    s = _svc(tmp_path)
    try:
        # 乙人格的全套数据
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        s.memories.insert({"id": "mb1", "type": "fact", "content": "乙记忆1",
                           "user_id": pid, "status": "confirmed"})
        s.memories.insert({"id": "mb2", "type": "fact", "content": "乙记忆2",
                           "user_id": pid, "status": "confirmed"})
        s.relations.upsert("mb1", "mb2", "同属一个话题")
        sess_b = s.session_service.create("乙的会话", persona_id=pid)
        sid_b = sess_b["id"]
        s.session_service.add_user_message(sid_b, "你好")
        s.session_service.add_assistant_message(sid_b, "你好呀")
        s.intimacies.add(50, "亲近", "乙亲密度", session_id=sid_b,
                         persona_id=pid)
        s.profiles.create(pid, status="active", summary="乙的画像")
        s.profiles.insert_item(pid, "frequent_topic", "乙的话题",
                               status="active")
        # 默认人格的数据（删除乙后必须完好）
        sa = s.session_service.create("默认会话", persona_id="local")
        s.profiles.create("local", status="active", summary="默认画像")
        s.memories.insert({"id": "ml1", "type": "fact", "content": "默认记忆",
                           "status": "confirmed", "user_id": "local"})
        s.intimacies.add(20, "熟悉", "默认亲密度", session_id="sx",
                         persona_id="local")

        assert s.persona_service.delete_identity(pid) is True
        # 记忆物理清除（get 直查也取不到）
        assert s.memories.get("mb1") is None and s.memories.get("mb2") is None
        assert {m["id"] for m in
                s.memories.list_memories(persona_id=None)} == {"ml1"}
        # 图谱关系边随记忆清除
        assert s.relations.count() == 0
        # 会话与消息物理清除
        assert s.sessions.get_session(sid_b) is None
        assert s.sessions.get_messages(sid_b) == []
        assert {x["id"] for x in
                s.sessions.list_sessions(limit=100, persona_id=None)} \
            == {sa["id"]}
        assert all(x["persona_id"] == "local" for x in
                   s.sessions.list_sessions(limit=100, persona_id=None))
        # 亲密度清除
        assert s.intimacies.count(persona_id=pid) == 0
        assert s.intimacies.count(persona_id=None) == 1
        # 画像清除；默认人格完好
        assert s.profiles.get(pid) is None
        assert s.profiles.get("local") is not None
        # 人格目录与档案清除，激活回落
        assert s.personas.get_profile(pid) is None
        assert pid not in {it["persona_id"]
                           for it in s.persona_service.list_identities()}
        assert s.personas.get_active_id() == "local"
    finally:
        s.close()


def test_wipe_user_data_counts_all_personas(tmp_path):
    """隐私中心「删除全部数据」的统计必须覆盖所有人格（全局视图）。"""
    s = _svc(tmp_path)
    try:
        p = s.persona_service.create_identity("乙")
        pid = p["user_id"]
        s.session_service.create("默认会话")
        s.session_service.create("乙的会话", persona_id=pid)
        s.memories.insert({"id": "w1", "type": "fact", "content": "甲",
                           "status": "confirmed"})
        s.memories.insert({"id": "w2", "type": "fact", "content": "乙",
                           "user_id": pid, "status": "confirmed"})
        s.intimacies.add(10, "陌生", "甲")
        s.intimacies.add(20, "熟悉", "乙", persona_id=pid)
        report = s.wipe_user_data()
        assert report["sessions"] == 2
        assert report["memories"] == 2
        assert report["intimacy_evals"] == 2
    finally:
        s.close()


# ── 导出导入：归属重映射 ──

def test_export_import_remaps_persona_attribution(tmp_path):
    """备份数据的记忆/会话/亲密度归属跟着人格走（重映射到新人格 ID）。

    注意：crypto 密钥为进程级单例——导出必须在创建第二个 Services 前完成。
    """
    src_dir = tmp_path / "src"
    s = Services(data_dir=src_dir, db_path=src_dir / "src.db")
    # 默认人格数据（先初始化画像行——真实使用中首轮对话即创建；
    # 空壳人格（无画像行）不随备份导出）
    s.persona_service.get_or_create()
    s.session_service.create("默认会话")
    s.memories.insert({"id": "mem-a", "type": "fact", "content": "默认记忆",
                       "status": "confirmed"})
    s.intimacies.add(30, "熟悉", "默认历史", session_id="sx")
    # 乙人格数据
    p = s.persona_service.create_identity("乙")
    pid = p["user_id"]
    sess_b = s.session_service.create("乙的会话", persona_id=pid)
    s.session_service.add_user_message(sess_b["id"], "在吗")
    s.memories.insert({"id": "mem-b", "type": "fact", "content": "乙的记忆",
                       "user_id": pid, "status": "confirmed"})
    s.intimacies.add(60, "亲近", "乙历史", session_id=sess_b["id"],
                     persona_id=pid)
    data = s.export_all()
    s.close()

    dst_dir = tmp_path / "dst"
    t = Services(data_dir=dst_dir, db_path=dst_dir / "dst.db")
    try:
        report = t.import_all(data, settings_keys=_SETTINGS_KEYS)
        assert report["persona"] == "imported(2)"
        # 备份的两个人格都成为独立新人格：目标库原有种子「默认人格」
        # (local) 仍在目录中；源库激活的是乙 → 导入后激活的即新人格乙。
        # （名字会撞车——种子与导入的默认人格都叫「默认人格」——故用
        #  is_active + 排除种子 ID 定位，不依赖名字）
        catalog = t.persona_service.list_identities()
        assert len(catalog) == 3
        active = [it for it in catalog if it["is_active"]]
        assert len(active) == 1 and active[0]["persona_id"] != "local"
        new_b = active[0]["persona_id"]
        others = [it["persona_id"] for it in catalog
                  if it["persona_id"] not in ("local", new_b)]
        assert len(others) == 1
        new_local = others[0]
        # 记忆归属重映射：不再是旧 ID
        mem_rows = {m["id"]: m for m in
                    t.memories.list_memories(persona_id=None)}
        assert mem_rows["mem-a"]["user_id"] != "local"
        assert mem_rows["mem-b"]["user_id"] != pid
        assert mem_rows["mem-a"]["user_id"] == new_local
        assert mem_rows["mem-b"]["user_id"] == new_b
        # 会话归属重映射
        sess_rows = {x["id"]: x for x in
                     t.sessions.list_sessions(limit=100, persona_id=None)}
        assert sess_rows[sess_b["id"]]["persona_id"] == new_b
        # 亲密度归属重映射
        int_rows = t.intimacies.list_recent(limit=10, persona_id=None)
        pids = {r["persona_id"] for r in int_rows}
        assert pids == {new_local, new_b}
    finally:
        t.close()


# ── 旧库迁移：存量数据归默认人格 ──

def test_migration_old_db_backfills_local_persona(tmp_path):
    """v0.11.x 旧库（无 sessions.persona_id / intimacy_evals.persona_id）
    打开后自动补列、存量行归 'local'、目录种子「默认人格」激活。"""
    db_path = tmp_path / "old.db"
    now = _now()
    conn = sqlite3.connect(db_path)
    conn.executescript(f"""
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        summary_enc TEXT NOT NULL DEFAULT '', summary_upto INTEGER NOT NULL DEFAULT 0,
        emotion TEXT NOT NULL DEFAULT '',
        relation_stage TEXT NOT NULL DEFAULT 'acquaintance',
        intimacy INTEGER NOT NULL DEFAULT 0,
        memory_disabled INTEGER NOT NULL DEFAULT 0,
        extract_upto INTEGER NOT NULL DEFAULT 0);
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
        scope TEXT NOT NULL DEFAULT 'global',
        source TEXT NOT NULL DEFAULT '',
        conflict_with TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        expires_at TEXT NOT NULL DEFAULT '');
    CREATE TABLE jobs (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL,
        payload_json TEXT NOT NULL DEFAULT '{{}}',
        status TEXT NOT NULL DEFAULT 'pending',
        error TEXT NOT NULL DEFAULT '',
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE intimacy_evals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        score INTEGER NOT NULL,
        level TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        session_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL);
    INSERT INTO sessions (id, title, created_at, updated_at)
        VALUES ('old-sess', '旧会话', '{now}', '{now}');
    INSERT INTO memories (id, type, content, status, created_at, updated_at)
        VALUES ('old-mem', 'fact', '旧记忆', 'confirmed', '{now}', '{now}');
    INSERT INTO intimacy_evals (score, level, reason, session_id, created_at)
        VALUES (30, '熟悉', '旧历史', 'old-sess', '{now}');
    """)
    conn.commit()
    conn.close()

    db = Database(db_path)
    try:
        cols_s = {r["name"] for r in
                  db.conn.execute("PRAGMA table_info(sessions)")}
        cols_i = {r["name"] for r in
                  db.conn.execute("PRAGMA table_info(intimacy_evals)")}
        assert "persona_id" in cols_s and "persona_id" in cols_i
        # 存量行回填为默认人格
        row = db.conn.execute(
            "SELECT persona_id FROM sessions WHERE id='old-sess'").fetchone()
        assert row["persona_id"] == "local"
        row = db.conn.execute(
            "SELECT persona_id FROM intimacy_evals").fetchone()
        assert row["persona_id"] == "local"
        # 目录种子：默认人格注册且激活
        cat = db.conn.execute(
            "SELECT persona_id, name, is_active FROM persona_catalog"
        ).fetchall()
        assert [dict(c) for c in cat] == [
            {"persona_id": "local", "name": "默认人格", "is_active": 1}]
    finally:
        db.close()
    # 幂等：重复打开不再报错
    Database(db_path).close()

    # 端到端：迁移后旧数据在默认人格视图下可见
    s = Services(data_dir=tmp_path, db_path=db_path)
    try:
        assert {x["id"] for x in s.session_service.list_sessions()} \
            == {"old-sess"}
        assert {m["id"] for m in s.memories.list_memories()} == {"old-mem"}
        assert s.intimacies.count() == 1
    finally:
        s.close()
