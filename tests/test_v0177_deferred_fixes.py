"""v0.17.7 延后项与已知局限修复回归测试。

覆盖 v0.17.6 审查批次中「明确不修/延后」的全部条目：
- ① QQ 群聊记忆隔离（_visible_in）：全局记忆对群聊一律不可见，
  私聊/桌面口径不变（代码 v0.17.6 已完备，此处锁定行为防回归）；
- ③ Q-L7 会话锁表软上限：全活跃时允许超出 + 告警一次防风暴；
- ④ A-L2 数据清除与在途聊天流互斥（闸门 + 路由 409）；
  A-L10 worker 启动复位遗留 running（免等 10 分钟孤儿恢复）；
  A-L11 大库同步 DB 调用移入线程池（worker 装配路径）；
- ⑤ B-L3 审计事件保留期清理（365 天滚动窗口）；
  B-L12 claim_next CAS 守卫（多进程不重复领取）；
  B-L15 logmask 20+ 位连续数字整段打码（无尾段残留）；
  B-L17 asr 识别器加载失败冷却缓存（防重载风暴）；
- ⑦ 缓修项：配置读盘 mtime 缓存（命中免重复解析 + 副本防污染 +
  写入失效）；LLM/Embedding 客户端指纹缓存（同配置复用、改配置
  失效、容器实例隔离）。
"""
from __future__ import annotations

import asyncio
import logging
import time
import types
from datetime import datetime, timedelta

from memora.bot import qq_bot
from memora.core import asr, providers
from memora.core.logmask import mask
from memora.services.container import Services
from memora.services.memory_service import MemoryService
from memora.services.worker import worker_loop
from memora.storage.audit_store import AUDIT_RETENTION_DAYS, AuditStore
from memora.storage.db import Database
from memora.storage.job_store import JobStore

# ── B-L12：claim_next CAS 守卫 ────────────────────────────────────


def test_claim_next_cas_guard_blocks_interleaved_double_claim(tmp_path):
    """B-L12：SELECT 与 UPDATE 之间被其他进程抢先领取时，CAS 守卫
    （UPDATE 带 status='pending' + 核对 rowcount）必须挡住重复领取。

    用两条连接模拟两个 worker 进程交错：db1 事务内先 SELECT 到 pending
    行，db2 随后完整领取并提交，db1 再执行带守卫的 UPDATE——rowcount
    必须为 0（SQLite 单条 UPDATE 以写入时当前行状态求值 WHERE）。
    """
    p = tmp_path / "cas.db"
    db1, db2 = Database(p), Database(p)
    try:
        store1, store2 = JobStore(db1), JobStore(db2)
        jid = store1.enqueue("extract", {"session_id": "s1"})
        with db1.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM jobs WHERE status = 'pending' "
                "ORDER BY rowid ASC LIMIT 1").fetchone()
            assert row["id"] == jid
            # 模拟另一进程抢先领取（独立连接、独立事务、已提交）
            claimed = store2.claim_next()
            assert claimed is not None and claimed["id"] == jid
            # 本进程此刻才执行带守卫的 UPDATE（旧实现无守卫会成功）
            cur = conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (datetime.now().isoformat(timespec="seconds"), jid))
            assert cur.rowcount == 0, "CAS 守卫未挡住已被抢先的行"
        # 本进程再领取：任务已被置 running 且时间戳新鲜（非孤儿），不得领取
        assert store1.claim_next() is None
    finally:
        db1.close()
        db2.close()


def test_claim_next_skips_fresh_running_claimed_by_other(tmp_path):
    """B-L12 行为面：他人刚领取（running 且时间戳在孤儿窗口内）的任务
    不被本进程重复领取；仅超 10 分钟的孤儿 running 才复位重入队。"""
    db = Database(tmp_path / "fresh.db")
    try:
        store = JobStore(db)
        jid = store.enqueue("extract", {})
        with db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? "
                "WHERE id = ?",
                (datetime.now().isoformat(timespec="seconds"), jid))
        assert store.claim_next() is None
        # 孤儿化（时间戳推到 11 分钟前）→ 复位后重新可领取
        old = (datetime.now() - timedelta(minutes=11)) \
            .isoformat(timespec="seconds")
        with db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET updated_at = ? WHERE id = ?", (old, jid))
        job = store.claim_next()
        assert job is not None and job["id"] == jid
    finally:
        db.close()


# ── A-L10：worker 启动复位遗留 running ────────────────────────────


def test_reset_running_to_pending_immediate_requeue(tmp_path):
    """A-L10：复位把遗留 running 立即打回 pending（免等 10 分钟孤儿恢复），
    无 running 时返回 0。"""
    db = Database(tmp_path / "reset.db")
    try:
        store = JobStore(db)
        jid = store.enqueue("summarize", {"session_id": "s"})
        job = store.claim_next()
        assert job is not None and job["id"] == jid
        assert store.reset_running_to_pending() == 1
        job2 = store.claim_next()
        assert job2 is not None and job2["id"] == jid
        store.mark_done(jid)
        assert store.reset_running_to_pending() == 0
    finally:
        db.close()


async def test_worker_loop_resets_orphans_on_startup():
    """A-L10 接线：worker_loop 启动路径确实调用复位（取消/崩溃后重启
    立即恢复，不再滞留 running 等孤儿超时）。stop 预置 → 仅跑启动路径。"""
    calls = {"n": 0}

    class _Jobs:
        def reset_running_to_pending(self):
            calls["n"] += 1
            return 2

    svc = types.SimpleNamespace(jobs=_Jobs())
    stop = asyncio.Event()
    stop.set()
    await worker_loop(svc, stop)
    assert calls["n"] == 1


# ── A-L2：数据清除与在途聊天流互斥 ────────────────────────────────


def test_stream_gate_wipe_mutex(tmp_path):
    """A-L2 闸门单元：在途流挡清除、清除挡新流；多流计数配对无泄漏。"""
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "gate.db")
    try:
        assert svc.begin_chat_stream() is True
        assert svc.begin_wipe() is False, "在途聊天流时应拒绝清除"
        svc.end_chat_stream()
        assert svc.begin_wipe() is True
        assert svc.begin_chat_stream() is False, "清除进行中应拒绝新流"
        svc.end_wipe()
        assert svc.begin_chat_stream() is True
        # 多路在途流：任一未注销都挡清除；全部注销后放行
        assert svc.begin_chat_stream() is True
        assert svc.begin_wipe() is False
        svc.end_chat_stream()
        assert svc.begin_wipe() is False
        svc.end_chat_stream()
        assert svc.begin_wipe() is True
        svc.end_wipe()
    finally:
        svc.close()


def test_data_delete_rejected_while_stream_inflight(client):
    """A-L2 路由面：在途聊天流期间 /data/delete 返回 409（而非并发
    读写正在删除的数据）；流注销后同一请求正常执行。"""
    svc = client.app.state.services
    assert svc.begin_chat_stream() is True
    try:
        r = client.post("/api/v1/data/delete", json={"confirm": "删除"})
        assert r.status_code == 409
    finally:
        svc.end_chat_stream()
    r = client.post("/api/v1/data/delete", json={"confirm": "删除"})
    assert r.status_code == 200


# ── B-L15：logmask 长数字串边界 ───────────────────────────────────


def test_mask_long_digit_strings_leave_no_residual():
    """B-L15：20+ 位连续数字整段打码，不残留尾段明文（旧 \\d{16,19}
    在 25 位串残留 6 位）。16 位卡号与 11 位手机号行为不变。"""
    for digits in ("62220212345678901234567890",  # 26 位
                   "6222021234567890123456789",    # 25 位（审查实证用例）
                   "12345678901234567890"):        # 20 位
        out = mask(f"卡号 {digits} 请核对")
        assert not any(ch.isdigit() for ch in out), f"残留明文：{out}"
        assert "[卡号已脱敏]" in out
    # 16 位（旧模式即覆盖）与手机号（11 位）行为不回退
    assert mask("6222021234567890") == "[卡号已脱敏]"
    assert mask("电话 13812345678") == "电话 [手机号已脱敏]"


# ── B-L17：asr 识别器失败冷却缓存 ─────────────────────────────────


def test_recognizer_failure_cooldown(tmp_path, monkeypatch):
    """B-L17：加载失败进入冷却窗口——窗口内复用缓存错误、不再重载模型
    （防每次语音请求触发秒级加载 + 日志风暴）；窗口过后放行一次重试。"""
    monkeypatch.setattr(asr, "_recognizer", None)
    monkeypatch.setattr(asr, "_recognizer_err", "")
    monkeypatch.setattr(asr, "_recognizer_fail_ts", 0.0)
    monkeypatch.setattr(asr, "_offline_mode", False)
    # 首次失败：模型目录不存在
    monkeypatch.setattr(asr, "_model_dir", lambda: None)
    rec, err = asr._get_recognizer()
    assert rec is None and err == "语音模型未安装"
    assert asr._recognizer_fail_ts > 0

    # 冷却窗口内：即使模型目录「出现」也不得重载——仍复用缓存错误。
    # （若误重载会走到 sherpa 加载分支，错误文本必然不同。）
    d = tmp_path / "asr-model"
    d.mkdir()
    (d / "tokens.txt").write_text("t", encoding="utf-8")
    (d / "model.int8.onnx").write_bytes(b"\x00")
    monkeypatch.setattr(asr, "_model_dir", lambda: d)
    rec2, err2 = asr._get_recognizer()
    assert rec2 is None and err2 == "语音模型未安装", "冷却窗口内不应重载"

    # 冷却窗口过后：放行重试（哑模型文件不可能加载成功，错误文本必变）
    monkeypatch.setattr(
        asr, "_recognizer_fail_ts",
        time.monotonic() - asr._RECOG_RETRY_COOLDOWN_S - 1)
    rec3, err3 = asr._get_recognizer()
    assert err3 != "语音模型未安装", "冷却过后应放行重试"


# ── B-L3：审计事件保留期清理 ──────────────────────────────────────


def test_audit_purge_older_than_retention(tmp_path):
    """B-L3：超出保留期（365 天）的审计事件被清理，保留期内的完整保留；
    边界（366 天删 / 364 天留）精确。"""
    db = Database(tmp_path / "audit.db")
    try:
        store = AuditStore(db)
        store.add("data.backup", detail={"n": 1})
        store.add("settings.updated", detail={"n": 2})
        now = datetime.now()
        for days in (400, 366, 364):
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO audit_events (event_type, actor, object_type,"
                    " object_id, detail_json, trace_id, created_at) "
                    "VALUES ('data.backup', 'user', '', '', '{}', '', ?)",
                    ((now - timedelta(days=days))
                     .isoformat(timespec="seconds"),))
        removed = store.purge_older_than(AUDIT_RETENTION_DAYS)
        assert removed == 2, "400/366 天前的应被清理，364 天前的保留"
        assert store.count() == 3
        # 幂等：再清一次无多余删除
        assert store.purge_older_than(AUDIT_RETENTION_DAYS) == 0
    finally:
        db.close()


# ── Q-L7：会话锁表软上限告警 ──────────────────────────────────────


async def test_session_lock_oversize_warns_once(caplog):
    """Q-L7：全部锁活跃时表允许超出软上限（强制淘汰会重引 Q-M1 竞态），
    但只告警一次（防日志风暴）；循环重建（机器人重启）后告警标志复位。"""
    runner = qq_bot.QQBotRunner(services=None)
    for i in range(qq_bot._SESSION_LOCK_LIMIT):
        await runner._session_lock(f"b{i}").acquire()
    with caplog.at_level(logging.WARNING, logger="memora.bot.qq_bot"):
        runner._session_lock("x1")
        assert len(runner._session_locks) == qq_bot._SESSION_LOCK_LIMIT + 1
        assert runner._lock_oversize_logged is True
        warns = [r for r in caplog.records if "软上限" in r.getMessage()]
        assert len(warns) == 1
        # x1 置为占用态（否则它成为唯一可淘汰候选，x2 请求会先淘汰它）
        await runner._session_lock("x1").acquire()
        # 继续超出：不再重复告警
        runner._session_lock("x2")
        assert len(runner._session_locks) == qq_bot._SESSION_LOCK_LIMIT + 2
        warns = [r for r in caplog.records if "软上限" in r.getMessage()]
        assert len(warns) == 1
    # 循环重建 → 锁表重建，告警标志复位（可再次告警）
    runner._session_locks_loop = object()
    runner._session_lock("y1")
    assert len(runner._session_locks) == 1
    assert runner._lock_oversize_logged is False


# ── ①：QQ 群聊记忆隔离行为锁定 ────────────────────────────────────


def test_visible_in_group_excludes_global_memories():
    """①（存量全局记忆泄漏回归锁定）：群聊（qqg_）只注入绑定本群的
    session 记忆；全局记忆（可能抽取自私聊/桌面）对群聊一律不可见。
    私聊/桌面会话维持原口径（全局可见、他群 session 不可见）。"""
    base = {"status": "confirmed", "confidence": 1.0, "user_id": "local"}
    g_mem = {**base, "scope": "global", "session_id": "", "content": "私人内容"}
    own = {**base, "scope": "session", "session_id": "qqg_g1",
           "content": "群内共识"}
    other = {**base, "scope": "session", "session_id": "qqg_g2",
             "content": "其他群的"}
    # 群聊：仅本群 session 记忆可见
    assert MemoryService._visible_in(g_mem, "qqg_g1") is False
    assert MemoryService._visible_in(own, "qqg_g1") is True
    assert MemoryService._visible_in(other, "qqg_g1") is False
    # 私聊/桌面：全局记忆维持可见（渠道隔离不误伤既有口径）
    assert MemoryService._visible_in(g_mem, "desktop_s1") is True
    assert MemoryService._visible_in(own, "desktop_s1") is False
    own_desk = {**base, "scope": "session", "session_id": "desktop_s1",
                "content": "本会话的"}
    assert MemoryService._visible_in(own_desk, "desktop_s1") is True


# ── ⑦：配置读盘缓存 ───────────────────────────────────────────────


def test_load_raw_cache_hit_and_copy_protection(tmp_path, monkeypatch):
    """⑦：文件未变时命中缓存（不再重复解析 JSON）；返回浅副本，
    调用方改写结果不污染缓存。"""
    cfg = tmp_path / "memora_config.json"
    cfg.write_text('{"llm": {"model": "m1"}}', encoding="utf-8")
    n = {"loads": 0}
    real_loads = providers.json.loads

    def counting_loads(*a, **k):
        n["loads"] += 1
        return real_loads(*a, **k)

    monkeypatch.setattr(providers.json, "loads", counting_loads)
    r1 = providers._load_raw(tmp_path)
    assert n["loads"] == 1
    r2 = providers._load_raw(tmp_path)
    assert n["loads"] == 1, "第二次读取应命中缓存（零次额外解析）"
    assert r1 == r2
    r1["polluted"] = True
    r3 = providers._load_raw(tmp_path)
    assert "polluted" not in r3, "缓存命中须返回副本"


def test_load_raw_cache_invalidated_on_rewrite(tmp_path):
    """⑦：文件被重写（os.replace → mtime/size 变化）后缓存自动失效，
    读到新内容（QQ 线程写入同样生效）。"""
    cfg = tmp_path / "memora_config.json"
    cfg.write_text('{"llm": {"model": "m1"}}', encoding="utf-8")
    assert providers._load_raw(tmp_path)["llm"]["model"] == "m1"
    time.sleep(0.05)  # 确保 mtime_ns 变化（NTFS 100ns 分辨率下的写间隔）
    cfg.write_text('{"llm": {"model": "m2-longer"}}', encoding="utf-8")
    assert providers._load_raw(tmp_path)["llm"]["model"] == "m2-longer"


# ── ⑦：模型客户端指纹缓存 ─────────────────────────────────────────


def test_get_llm_fingerprint_cache(tmp_path):
    """⑦：同配置重复 get_llm 命中缓存（同一对象）；配置变更 → 指纹
    变更 → 新对象；容器实例间缓存隔离（record_usage 各归各容器）。"""
    from memora.core.providers import LLMSettings, save_llm_settings

    svc = Services(data_dir=tmp_path, db_path=tmp_path / "cache.db")
    svc2 = Services(data_dir=tmp_path, db_path=tmp_path / "cache2.db")
    try:
        cfg = LLMSettings(provider="custom", base_url="http://127.0.0.1:9/v1",
                          api_key="sk-t", model="m1")
        save_llm_settings(tmp_path, cfg)
        c1 = svc.get_llm()
        assert c1 is not None
        assert svc.get_llm() is c1, "同配置应命中指纹缓存"
        save_llm_settings(tmp_path, LLMSettings(
            provider="custom", base_url="http://127.0.0.1:9/v1",
            api_key="sk-t", model="m2"))
        c2 = svc.get_llm()
        assert c2 is not c1 and c2.model == "m2", "配置变更应生成新客户端"
        # 实例隔离：svc2 与 svc 配置相同也不共享缓存对象
        assert svc2.get_llm() is not c2
    finally:
        svc.close()
        svc2.close()
