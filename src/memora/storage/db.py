"""SQLite 数据库 — 单文件、WAL 模式、统一建表（设计书 §6.2 核心数据表）。

表清单：users / sessions / messages / memories / persona_profiles /
persona_versions / audit_events / settings / jobs（异步任务 outbox）/
vec_meta（向量索引元信息：模型、维度、最近错误）/
intimacy_evals（亲密度自动评估历史，LLM 按聊天内容打分 -100~+100）/
user_profiles / profile_items / profile_versions（用户画像块，v0.7.0：
独立于人格文件的「用户确认画像」——聚合已确认记忆生成候选，确认后注入）/
token_usages（Token 用量统计，v0.14.0：每次模型调用一行，按场景/天聚合）。
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,
    created_at    TEXT NOT NULL,
    settings_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sessions (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    summary_enc   TEXT NOT NULL DEFAULT '',
    summary_upto  INTEGER NOT NULL DEFAULT 0,
    emotion       TEXT NOT NULL DEFAULT '',
    relation_stage TEXT NOT NULL DEFAULT 'acquaintance',
    intimacy      INTEGER NOT NULL DEFAULT 0,
    memory_disabled INTEGER NOT NULL DEFAULT 0,
    extract_upto  INTEGER NOT NULL DEFAULT 0,
    persona_id    TEXT NOT NULL DEFAULT 'local'
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);

CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id  TEXT NOT NULL UNIQUE,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content_enc TEXT NOT NULL DEFAULT '',
    sensitivity TEXT NOT NULL DEFAULT 'normal',
    status      TEXT NOT NULL DEFAULT 'normal',
    trace_id    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);

CREATE TABLE IF NOT EXISTS memories (
    id                   TEXT PRIMARY KEY,
    user_id              TEXT NOT NULL DEFAULT 'local',
    session_id           TEXT NOT NULL DEFAULT '',
    type                 TEXT NOT NULL,
    content              TEXT NOT NULL,
    detail               TEXT NOT NULL DEFAULT '',
    source_message_ids   TEXT NOT NULL DEFAULT '[]',
    confidence           REAL NOT NULL DEFAULT 0.5,
    sensitivity          TEXT NOT NULL DEFAULT 'normal',
    status               TEXT NOT NULL DEFAULT 'candidate',
    requires_confirmation INTEGER NOT NULL DEFAULT 0,
    locked               INTEGER NOT NULL DEFAULT 0,
    scope                TEXT NOT NULL DEFAULT 'global',
    source               TEXT NOT NULL DEFAULT '',
    conflict_with        TEXT NOT NULL DEFAULT '[]',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    expires_at           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_memories_status ON memories(status);
CREATE INDEX IF NOT EXISTS idx_memories_session ON memories(session_id);
CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id);

CREATE TABLE IF NOT EXISTS persona_profiles (
    user_id       TEXT PRIMARY KEY,
    persona_json  TEXT NOT NULL,
    version       INTEGER NOT NULL DEFAULT 1,
    locked_fields TEXT NOT NULL DEFAULT '[]',
    pending_json  TEXT NOT NULL DEFAULT '[]',
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS persona_versions (
    id           TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL,
    version      INTEGER NOT NULL,
    persona_json TEXT NOT NULL,
    diff_json    TEXT NOT NULL DEFAULT '[]',
    reason       TEXT NOT NULL DEFAULT '',
    source_refs  TEXT NOT NULL DEFAULT '[]',
    operator     TEXT NOT NULL DEFAULT 'user',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_persona_versions ON persona_versions(user_id, version);

CREATE TABLE IF NOT EXISTS persona_catalog (
    persona_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    is_active  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type  TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT 'user',
    object_type TEXT NOT NULL DEFAULT '',
    object_id   TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    trace_id    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
-- v0.17.6（冗余索引清理）：audit_events.id 是 INTEGER PRIMARY KEY
-- AUTOINCREMENT（即 rowid 别名），表本身即按 rowid 排序的 B-tree，
-- `ORDER BY id DESC` 走 rowid 反向扫描已是最优；原 idx_audit_time(id DESC)
-- 是对 rowid B-tree 的重复索引，只徒增每次 INSERT 的写放大，故移除
-- （存量库由 _migrate DROP）。idx_audit_type(event_type, id) 服务于
-- 按类型过滤，保留。
CREATE INDEX IF NOT EXISTS idx_audit_type ON audit_events(event_type, id);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'pending',
    error        TEXT NOT NULL DEFAULT '',
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_jobs_kind ON jobs(kind, status);

CREATE TABLE IF NOT EXISTS vec_meta (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_relations (
    id          TEXT PRIMARY KEY,
    source_id   TEXT NOT NULL,
    target_id   TEXT NOT NULL,
    relation    TEXT NOT NULL DEFAULT '',
    origin      TEXT NOT NULL DEFAULT 'llm',
    created_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_relations_pair
    ON memory_relations(source_id, target_id);
CREATE INDEX IF NOT EXISTS idx_relations_target ON memory_relations(target_id);

CREATE TABLE IF NOT EXISTS intimacy_evals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    score       INTEGER NOT NULL,
    level       TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    session_id  TEXT NOT NULL DEFAULT '',
    persona_id  TEXT NOT NULL DEFAULT 'local',
    created_at  TEXT NOT NULL
);
-- v0.17.6（冗余索引清理）：同 audit_events——intimacy_evals.id 是 rowid
-- 别名，原 idx_intimacy_time(id DESC) 重复 rowid B-tree，移除（存量库由
-- _migrate DROP）。按时间倒序取最近评估走 rowid 反向扫描即可。

CREATE TABLE IF NOT EXISTS user_profiles (
    id              TEXT PRIMARY KEY,
    status          TEXT NOT NULL DEFAULT 'off',
    summary         TEXT NOT NULL DEFAULT '',
    pending_summary TEXT NOT NULL DEFAULT '',
    version         INTEGER NOT NULL DEFAULT 0,
    auto_enabled    INTEGER NOT NULL DEFAULT 0,
    edited_by_user  INTEGER NOT NULL DEFAULT 0,
    generated_at    TEXT NOT NULL DEFAULT '',
    confirmed_at    TEXT NOT NULL DEFAULT '',
    stale_at        TEXT NOT NULL DEFAULT '',
    disabled_at     TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profile_items (
    id                     TEXT PRIMARY KEY,
    profile_id             TEXT NOT NULL,
    category               TEXT NOT NULL,
    text                   TEXT NOT NULL,
    source_memory_ids_json TEXT NOT NULL DEFAULT '[]',
    confidence             REAL NOT NULL DEFAULT 0.5,
    status                 TEXT NOT NULL DEFAULT 'candidate',
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_profile_items ON profile_items(profile_id, status);

CREATE TABLE IF NOT EXISTS profile_versions (
    id           TEXT PRIMARY KEY,
    profile_id   TEXT NOT NULL,
    version      INTEGER NOT NULL,
    summary      TEXT NOT NULL DEFAULT '',
    content_json TEXT NOT NULL DEFAULT '[]',
    operator     TEXT NOT NULL DEFAULT 'user',
    reason       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_profile_versions ON profile_versions(profile_id, version);

CREATE TABLE IF NOT EXISTS token_usages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    scene            TEXT NOT NULL DEFAULT 'unknown',
    model            TEXT NOT NULL DEFAULT '',
    prompt_tokens    INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens     INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL
);
-- 明细按 id（rowid）反扫即最优，无需额外索引；按天聚合窗口过滤走此索引
CREATE INDEX IF NOT EXISTS idx_token_created ON token_usages(created_at);

CREATE TABLE IF NOT EXISTS important_dates (
    id         TEXT PRIMARY KEY,
    label      TEXT NOT NULL DEFAULT '',
    date       TEXT NOT NULL,
    recurring  INTEGER NOT NULL DEFAULT 1,
    note       TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- date 存 YYYY-MM-DD；recurring=1 每年按月日提醒（生日/纪念日），
-- =0 为一次性日子（考试/约定），过期不再提醒。按 date 索引供窗口过滤
CREATE INDEX IF NOT EXISTS idx_important_dates_date
    ON important_dates(date);

CREATE TABLE IF NOT EXISTS mood_entries (
    day        TEXT PRIMARY KEY,
    mood       TEXT NOT NULL,
    note_enc   TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- 心情打卡（v0.16.0）：用户本人每日记录心情（day 为 YYYY-MM-DD 本地
-- 日期，一天一条）；mood 为五档白名单键；备注与消息内容同级加密
-- （note_enc）。AI 不推断、不评判心情。
"""

# 默认隐私设置（设计书 §5.7）
DEFAULT_SETTINGS: dict = {
    "memory_enabled": True,        # 长期记忆总开关（不记忆模式）
    "retention_days": 30,          # 原始消息留存天数（0 = 不留原始消息）
    "no_memory_topics": [],        # 不希望被记忆的话题
    "onboarding_done": False,      # 首次引导是否完成
    "extraction_llm": True,        # 是否允许模型抽取记忆
    "memory_auto_confirm": False,  # 新记忆免确认直接生效（默认关：候选需逐条确认）
    "persona_llm_suggest": True,   # 是否允许 AI 提议人格更新
    "graph_llm_edges": False,      # 图谱是否启用 LLM 关系边（消耗 token，默认关）
    "safety_llm_check": False,     # LLM 语义安检（消耗 token，默认关；关键词安检始终生效）
    "proactive_enabled": False,    # 主动关心（v0.9.0：按间隔生成主动关怀消息，默认关）
    "proactive_interval_hours": 8,  # 主动关心的最小间隔（小时）
    "proactive_target": "",         # 主动关心指定投递会话 ID（v0.15.0：空 = 自动取最近聊天会话）
    "quiet_hours_enabled": False,   # 静默时段开关（v0.15.0：期间主动关心与通知顺延）
    "quiet_hours_start": "23:00",   # 静默开始时间（HH:MM，支持跨午夜）
    "quiet_hours_end": "07:00",     # 静默结束时间（HH:MM）
    "balance_reminder_enabled": True,  # 依赖平衡提醒开关（v0.15.0：深夜/依赖信号达阈值时温和提醒，可关）
    "tts_voice": "",               # 语音朗读音色（v0.9.0：空 = 系统默认中文音色）
    "vision_enabled": True,        # 图片理解（v0.10.0：图片转文字描述后进入对话；桌面/QQ 共用，默认开）
    "asr_enabled": True,           # 本地语音识别（v0.11.0：sherpa-onnx 全离线；桌面麦克风输入与 QQ 语音兜底共用，默认开）
    "auto_backup_enabled": False,  # 定时自动备份（v0.16.0：定期整体导出 JSON 到本机 backups 目录，默认关）
    "auto_backup_interval_hours": 24,  # 定时备份间隔（小时）
    "auto_backup_keep": 7,         # 本机备份保留份数（超出自动清理最旧）
    "pet_enabled": False,          # 桌面宠物（v0.17.0：桌面壳悬浮小动物窗口，默认关；仅桌面版生效）
    "whisper_enabled": True,       # 全局快捷键耳语（v0.17.0：Ctrl+Alt+M 速记小窗，默认开；仅桌面版生效）
}


class Database:
    """SQLite 连接管理 + 建表。WAL + NORMAL 同步，短事务安全。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        # v0.17.2：事务级串行化。单连接被主循环 / QQ 线程 / worker 线程共享，
        # sqlite3 的 `with conn:` 提交/回滚的是连接上「全部」未提交语句——并发
        # 写事务会互相连带提交或回滚（如备份恢复的长事务回滚掉 QQ 刚写的消息，
        # 或短事务提前提交半截导入）。此锁把每个写事务（transaction()）变成
        # 互斥临界区；RLock 允许同线程嵌套重入。
        self._tx_lock = threading.RLock()
        # v0.17.5（M-4）：事务重入深度（线程本地）——嵌套 transaction() 时
        # 内层只复用连接、不再进入 `with conn:`，避免提前提交外层半截语句。
        self._tx_local = threading.local()
        self._closed = False
        self._init()

    def _get_conn(self) -> sqlite3.Connection:
        if self._closed:
            # close() 后拒绝惰性重开（v0.17.2）：存活的 QQ 线程若在此后再写，
            # 会打到一条应用以为已关闭、实际被新建的连接上，造成静默数据丢失。
            raise RuntimeError("数据库已关闭")
        if self._conn is None:
            # check_same_thread=False：请求处理可能与建连线程不同；WAL 短事务安全
            #（参照 StrategyForge session_store 模式）。
            self._conn = sqlite3.connect(
                str(self._db_path), check_same_thread=False, timeout=10)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            # v0.17.6（B-L9）说明：SCHEMA 零 FOREIGN KEY 声明，此 pragma
            # 当前是 no-op——按「防御性保留」处理：若后续表结构补充 FK
            # 约束即自动生效。现有引用完整性由应用层级联清理代码保证
            # （memory_store.purge_persona / session 删除级联 / vectors.
            # delete 等），不依赖数据库 FK 级联；补 FK 需迁移全部存量库，
            # 改动过大故维持现状（审查结论：注释清楚即可，不移除）。
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.row_factory = sqlite3.Row
        return self._conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._get_conn()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """串行化写事务（v0.17.2）：整个 with 块先持有事务锁，再进入 sqlite3
        的连接事务上下文。各 store 的写路径应使用本方法而非直接 `with
        self._conn:`，避免多线程在共享连接上交错提交/回滚彼此未提交的事务。

        v0.17.5（M-4）：同线程重入安全——事务内再次进入 transaction() 时
        仅复用连接、不再进入 `with conn:`。sqlite3 连接上下文退出时会提交/
        回滚连接上「全部」未提交语句，若无此保护，嵌套内层会提前提交外层
        半截语句（实例：vector_store.ensure_table 外层 DROP/CREATE 被内层
        _meta_set 提前提交，后续步骤失败时索引与元信息不一致）。
        """
        if self._closed:
            raise RuntimeError("数据库已关闭")
        with self._tx_lock:
            conn = self._get_conn()
            if getattr(self._tx_local, "depth", 0) > 0:
                yield conn  # 重入调用：提交/回滚由外层事务负责
                return
            self._tx_local.depth = 1
            try:
                with conn:
                    yield conn
            finally:
                self._tx_local.depth = 0

    def _init(self) -> None:
        with self._get_conn() as conn:
            conn.executescript(SCHEMA)
            self._migrate(conn)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """旧库轻量列迁移（幂等）：新增列用 ALTER TABLE 补齐，默认值兜底。

        - memories.scope：记忆作用域（global = 所有会话可用 / session = 仅来源会话）
        - memories.source：抽取来源（rule = 规则路 / llm = 模型路 / 空 = 历史数据）
        - memories.conflict_with：冲突记忆 ID 列表（JSON 数组，待用户裁决）
        - sessions.memory_disabled：无痕会话标记（不读不写长期记忆）
        - sessions.extract_upto：记忆增量抽取位点（已抽取到的消息 rowid）
        - jobs.attempts：任务失败重试计数（v0.6.0 死信：超限转 dead）
        - user_profiles.pending_summary：候选区摘要（v0.7.0：active 存在时
          重新生成只写候选区，不覆盖生效版摘要）
        - sessions.persona_id / intimacy_evals.persona_id：v0.12.0 多人格
          数据隔离（会话/亲密度评估按人格归属；存量数据默认归 'local'）
        """
        def _cols(table: str) -> set[str]:
            return {r["name"] for r in
                    conn.execute(f"PRAGMA table_info({table})")}

        if "scope" not in _cols("memories"):
            conn.execute("ALTER TABLE memories ADD COLUMN "
                         "scope TEXT NOT NULL DEFAULT 'global'")
            logger.info("数据库迁移：memories 新增 scope 列")
        if "source" not in _cols("memories"):
            conn.execute("ALTER TABLE memories ADD COLUMN "
                         "source TEXT NOT NULL DEFAULT ''")
            logger.info("数据库迁移：memories 新增 source 列")
        if "conflict_with" not in _cols("memories"):
            conn.execute("ALTER TABLE memories ADD COLUMN "
                         "conflict_with TEXT NOT NULL DEFAULT '[]'")
            logger.info("数据库迁移：memories 新增 conflict_with 列")
        if "memory_disabled" not in _cols("sessions"):
            conn.execute("ALTER TABLE sessions ADD COLUMN "
                         "memory_disabled INTEGER NOT NULL DEFAULT 0")
            logger.info("数据库迁移：sessions 新增 memory_disabled 列")
        if "extract_upto" not in _cols("sessions"):
            conn.execute("ALTER TABLE sessions ADD COLUMN "
                         "extract_upto INTEGER NOT NULL DEFAULT 0")
            logger.info("数据库迁移：sessions 新增 extract_upto 列")
        if "persona_id" not in _cols("sessions"):
            conn.execute("ALTER TABLE sessions ADD COLUMN "
                         "persona_id TEXT NOT NULL DEFAULT 'local'")
            logger.info("数据库迁移：sessions 新增 persona_id 列")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_persona "
                     "ON sessions(persona_id)")
        if "persona_id" not in _cols("intimacy_evals"):
            conn.execute("ALTER TABLE intimacy_evals ADD COLUMN "
                         "persona_id TEXT NOT NULL DEFAULT 'local'")
            logger.info("数据库迁移：intimacy_evals 新增 persona_id 列")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_intimacy_persona "
                     "ON intimacy_evals(persona_id)")
        if "attempts" not in _cols("jobs"):
            conn.execute("ALTER TABLE jobs ADD COLUMN "
                         "attempts INTEGER NOT NULL DEFAULT 0")
            logger.info("数据库迁移：jobs 新增 attempts 列")
        # user_profiles 为 v0.7.0 新表；pending_summary 为开发期补列
        # （CREATE TABLE IF NOT EXISTS 不会给已存在的表加列，幂等兜底）
        if "user_profiles" in {r["name"] for r in
                               conn.execute(
                                   "SELECT name FROM sqlite_master "
                                   "WHERE type='table'")} \
                and "pending_summary" not in _cols("user_profiles"):
            conn.execute("ALTER TABLE user_profiles ADD COLUMN "
                         "pending_summary TEXT NOT NULL DEFAULT ''")
            logger.info("数据库迁移：user_profiles 新增 pending_summary 列")
        # 多人格目录（v0.9.0）：旧库无 persona_catalog 行时，把既有的
        # "local" 人格注册为「默认人格」并设为激活（幂等）
        from datetime import datetime as _dt
        now = _dt.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT OR IGNORE INTO persona_catalog "
            "(persona_id, name, is_active, created_at, updated_at) "
            "SELECT 'local', '默认人格', 1, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM persona_catalog)", (now, now))
        # v0.17.6（冗余索引清理）：删除 SCHEMA 已移除的 rowid 别名重复索引
        # （audit_events.id / intimacy_evals.id 均为 INTEGER PRIMARY KEY
        # AUTOINCREMENT = rowid，专用索引徒增写放大）。幂等（IF EXISTS），
        # 存量库升级后首次启动即清理；按时间倒序查询改走 rowid 反向扫描。
        conn.execute("DROP INDEX IF EXISTS idx_audit_time")
        conn.execute("DROP INDEX IF EXISTS idx_intimacy_time")

    def close(self) -> None:
        # v0.17.5：排空语义——等在途写事务结束后再关连接。_tx_lock 覆盖
        # transaction() 整个临界区，此处取到锁即所有在途事务已结束；此前
        # close() 立即关连接，并发中的 transaction() 会打到已关闭连接上。
        with self._tx_lock:
            self._closed = True
            if self._conn:
                self._conn.close()
                self._conn = None
