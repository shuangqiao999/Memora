"""数据库索引验收（v0.7.1）：所有表的查询模式都有索引覆盖。

三层校验：
1. SCHEMA 声明的索引在新库全部存在（sqlite_master 名称→表 映射）；
2. 热查询的 EXPLAIN QUERY PLAN 确实命中预期索引（防「有索引但优化器
   不用」的静默回归）；
3. 旧库升级路径：删掉新索引后重新初始化，幂等补齐（CREATE INDEX IF
   NOT EXISTS 无需迁移代码）。
"""
from __future__ import annotations

import pytest

from memora.storage.db import Database

# 索引名 → 所属表（SCHEMA 显式声明的全部索引）
# v0.17.6：idx_audit_time / idx_intimacy_time 已移除——二者建在
# INTEGER PRIMARY KEY AUTOINCREMENT（rowid 别名）上，是 rowid B-tree 的
# 重复索引（见 db.py SCHEMA 注释）；改由 test_redundant_rowid_indexes_
# removed 正向锚定「确已移除」。
EXPECTED_INDEXES = {
    "idx_messages_session": "messages",
    "idx_messages_created": "messages",
    "idx_memories_status": "memories",
    "idx_memories_session": "memories",
    "idx_sessions_updated": "sessions",
    "idx_persona_versions": "persona_versions",
    "idx_audit_type": "audit_events",
    "idx_jobs_status": "jobs",
    "idx_jobs_kind": "jobs",
    "idx_relations_pair": "memory_relations",
    "idx_relations_target": "memory_relations",
    "idx_profile_items": "profile_items",
    "idx_profile_versions": "profile_versions",
    "idx_token_created": "token_usages",
}

# 热查询 → (参数, 预期命中的索引名)
HOT_QUERIES = [
    # 会话列表：按 updated_at 排序（避免全表排序）
    ("SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 20",
     [], "idx_sessions_updated"),
    # 留存清理：按 created_at 删除过期消息
    ("SELECT id FROM messages WHERE created_at < ?",
     ["2020-01-01"], "idx_messages_created"),
    # 会话名下记忆（删除会话级联 / 会话列表计数）
    ("SELECT * FROM memories WHERE session_id = ? AND scope = ?",
     ["s1", "session"], "idx_memories_session"),
    # 任务去重（每轮聊天都调用）
    ("SELECT 1 FROM jobs WHERE kind = ? AND status IN (?, ?)",
     ["extract", "pending", "running"], "idx_jobs_kind"),
    # 审计按类型过滤（隐私页 / 测试断言）
    ("SELECT * FROM audit_events WHERE event_type = ? "
     "ORDER BY id DESC LIMIT 50",
     ["memory.confirmed"], "idx_audit_type"),
    # 回归锚点：既有热查询仍命中原索引
    ("SELECT * FROM memories WHERE status = ?",
     ["confirmed"], "idx_memories_status"),
    ("SELECT * FROM jobs WHERE status = ? ORDER BY id ASC LIMIT 1",
     ["pending"], "idx_jobs_status"),
    # 用量按天聚合：窗口过滤命中 created_at 索引（v0.14.0）
    ("SELECT substr(created_at, 1, 10) AS date, COUNT(*) AS c"
     " FROM token_usages WHERE created_at >= ? GROUP BY date ORDER BY date",
     ["2020-01-01T00:00:00"], "idx_token_created"),
]


@pytest.fixture()
def db(tmp_path):
    d = Database(tmp_path / "idx.db")
    yield d
    d.close()


def _indexes(db) -> dict[str, str]:
    rows = db.conn.execute(
        "SELECT name, tbl_name FROM sqlite_master "
        "WHERE type = 'index' AND name NOT LIKE 'sqlite_autoindex%'").fetchall()
    return {r["name"]: r["tbl_name"] for r in rows}


def test_all_expected_indexes_exist(db):
    actual = _indexes(db)
    missing = {n: t for n, t in EXPECTED_INDEXES.items()
               if actual.get(n) != t}
    assert not missing, f"缺失或错表索引：{missing}"


@pytest.mark.parametrize("sql,params,expect_index", HOT_QUERIES)
def test_hot_queries_use_indexes(db, sql, params, expect_index):
    rows = db.conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    plan = " | ".join(r["detail"] for r in rows)
    assert expect_index in plan, f"查询未命中 {expect_index}：{plan}"


def test_existing_db_gets_new_indexes_on_reinit(tmp_path):
    """旧库升级：索引被删后重新初始化自动补齐（幂等，无需迁移代码）。"""
    path = tmp_path / "legacy.db"
    d1 = Database(path)
    d1.close()
    # 模拟旧库：删掉 v0.7.1 新增的三个索引（显式 commit，否则回滚）
    d2 = Database(path)
    dropped = ("idx_sessions_updated", "idx_memories_session",
               "idx_jobs_kind")
    for name in dropped:
        d2.conn.execute(f"DROP INDEX {name}")
    d2.conn.commit()
    names = {r["name"] for r in
             d2.conn.execute("SELECT name FROM sqlite_master "
                             "WHERE type = 'index'")}
    for name in dropped:
        assert name not in names, f"前置条件失败：{name} 未被删除"
    d2.close()
    # 重新初始化 → 自动补齐
    d3 = Database(path)
    actual = _indexes(d3)
    for name in dropped:
        assert name in actual, f"重init 后仍缺失：{name}"
    d3.close()


def test_redundant_rowid_indexes_removed(db):
    """v0.17.6：rowid 别名上的冗余索引不再被新库创建。"""
    actual = _indexes(db)
    for name in ("idx_audit_time", "idx_intimacy_time"):
        assert name not in actual, f"冗余索引仍存在：{name}"


def test_legacy_redundant_indexes_dropped_on_migrate(tmp_path):
    """v0.17.6：存量库（含旧冗余索引）重新初始化时由 _migrate 删除。"""
    path = tmp_path / "legacy_redundant.db"
    d1 = Database(path)
    d1.close()
    # 模拟存量库：手工重建 v0.17.6 已移除的冗余索引
    d2 = Database(path)
    d2.conn.execute("CREATE INDEX idx_audit_time ON audit_events(id DESC)")
    d2.conn.execute(
        "CREATE INDEX idx_intimacy_time ON intimacy_evals(id DESC)")
    d2.conn.commit()
    names = {r["name"] for r in
             d2.conn.execute("SELECT name FROM sqlite_master "
                             "WHERE type = 'index'")}
    assert "idx_audit_time" in names and "idx_intimacy_time" in names
    d2.close()
    # 重新初始化 → _migrate 删除冗余索引
    d3 = Database(path)
    actual = _indexes(d3)
    for name in ("idx_audit_time", "idx_intimacy_time"):
        assert name not in actual, f"存量库未清理：{name}"
    d3.close()
