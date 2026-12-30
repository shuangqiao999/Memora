"""v0.17.6 QQ 机器人域修复回归测试（Q-M1..Q-M5 / Q-L1..Q-L8）。

覆盖：
- Q-M1 会话锁淘汰竞态：有 waiter 的锁在「A 释放→B 恢复」窗口内不被淘汰；
- Q-M2 媒体处理移入会话锁：同会话「带图慢消息 + 纯文本快消息」按到达顺序处理；
- Q-M3 处理器异常兜底：on_error 接入 logger、顶层 try/except 兜底回复 + 审计、
  _seen 回滚给平台重发留通路；
- Q-M4 主动推送：超时的「结果未知」不降级重发（审计 outcome="unknown"）、
  分片循环补 _CHUNK_INTERVAL 节奏；
- Q-M5 remember_push_target 经 asyncio.to_thread 调度 + targets 映射 LRU 上限；
- Q-L1 rtc 自身失败时协程显式 close；Q-L2 分片中代际停止（推送+被动回复）；
- Q-L3 空回复记 warning；Q-L4 被动回复失败落审计；Q-L6 超限图片注记合并；
- Q-L8 from_dict 严格布尔解析。

复用 tests/test_qq_bot.py 的假 SDK / 假循环设施（_PushFakeClient、_patch_rtc 等）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import types

import pytest
from test_qq_bot import (
    _att,
    _fake_vision,
    _FakeC2CMessage,
    _FakeGroupMessage,
    _patch_rtc,
    _PushFakeClient,
    _svc,
)

from memora.bot import qq_bot

# ── Q-M1：会话锁淘汰竞态 ──────────────────────────────────────────


def test_session_lock_not_evicted_while_waiter_pending():
    """Q-M1：有 waiter 的锁绝不被淘汰。

    复现竞态窗口：任务 A 持锁完成 → 释放锁唤醒 waiter B（B 还在
    _waiters、_locked 未恢复，此刻 locked() 为 False）——此时表满触发
    淘汰，旧实现「只看 locked()」的判据会误删这把锁 → B 持孤儿锁执行、
    同会话新消息另建锁 → 两把锁对同一会话并发（消息交错/上下文互串/
    分片穿插）。修复后：活跃标记（取锁前置位 / finally 清除）保护。
    """
    runner = qq_bot.QQBotRunner(services=None)

    async def _run():
        # 表内先放满 64 把「使用中」的锁：淘汰扫描绕不过它们，
        # 目标锁将是唯一候选（旧实现会在这里误删它）
        for i in range(qq_bot._SESSION_LOCK_LIMIT):
            await runner._session_lock(f"b{i}").acquire()
        sid = "target"
        lock = runner._session_lock(sid)  # 表满且无可淘汰 → 软上限溢出
        assert len(runner._session_locks) == qq_bot._SESSION_LOCK_LIMIT + 1

        started = asyncio.Event()
        release_a = asyncio.Event()

        async def _worker():
            runner._mark_session_active(sid)
            try:
                async with lock:
                    started.set()
                    await release_a.wait()
            finally:
                runner._unmark_session_active(sid)

        asyncio.create_task(_worker())
        await started.wait()  # A 持锁工作中
        task_b = asyncio.create_task(_worker())
        await asyncio.sleep(0)  # B 进入锁等待（waiter 挂入 _waiters）
        await asyncio.sleep(0)
        assert lock.locked()
        assert getattr(lock, "_waiters", None)  # B 在排队
        assert runner._active_sessions.get(sid) == 2  # A+B 都有活跃标记

        # A 结束：释放锁 → 唤醒 B；A 的 finally 清自己的标记。
        # 让出一次循环后恰在竞态窗口内：B 的唤醒回调已排队未执行
        # （locked() 为 False，B 仍在 _waiters、_locked 未恢复）。
        release_a.set()
        await asyncio.sleep(0)
        assert not lock.locked()
        assert getattr(lock, "_waiters", None)
        assert runner._active_sessions.get(sid) == 1  # A 已清，B 的标记还在

        # 触发表顶淘汰：旧实现在此会误删该锁（b* 全部使用中不可淘汰，
        # 扫描直达目标锁且它「未 locked」）；新实现按活跃标记跳过
        for i in range(3):
            runner._session_lock(f"e{i}")
        assert runner._session_locks.get(sid) is lock  # 未被误删
        # B 正常醒来跑完，标记归零
        await task_b
        assert runner._active_sessions.get(sid) is None
        assert not lock.locked()

    asyncio.run(_run())


# ── Q-M2：媒体处理在会话锁内，到达顺序正确 ────────────────────────


async def test_media_inside_lock_preserves_arrival_order(tmp_path, monkeypatch):
    """Q-M2：同会话「图片消息（慢媒体）+ 后到纯文本消息」按到达顺序处理。

    修复前：_media_notes 在会话锁之外——慢图片消息 A 还在下载/理解时，
    快的纯文本消息 B 插队先落库先回复（回复顺序颠倒、历史时序倒挂、
    B 的上下文看不到 A 的图片提问）。修复后：锁覆盖「媒体处理+生成+
    发送」整体，B 必须等 A 完整结束。
    """
    s = _svc(tmp_path, "ord1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        timeline: list[str] = []

        async def _slow_dl(url, timeout=30.0):
            timeline.append("A:img-download")
            await asyncio.sleep(0.15)  # 模拟图片下载+理解的分钟级耗时
            return True, b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, ""

        async def _desc(client, data):
            timeline.append("A:img-describe")
            return True, "一只猫趴在沙发上"

        monkeypatch.setattr(qq_bot.vision, "download_image", _slow_dl)
        monkeypatch.setattr(qq_bot.vision, "describe_image_bytes", _desc)

        async def _gen(session_id, content, title):
            timeline.append(f"gen:{content.splitlines()[0]}")
            await asyncio.sleep(0.01)
            return f"R[{len(content)}]"

        monkeypatch.setattr(r, "_generate_reply", _gen)

        class _Msg:
            def __init__(self, mid, content, attachments):
                self.id = mid
                self.content = content
                self.attachments = attachments
                self.group_openid = "GRP-ORDER"
                self.sent: list = []

            async def reply(self, content=None):
                timeline.append(f"reply:{self.id}")
                self.sent.append(content)

        msg_a = _Msg("ordA", "图片里是什么", [_att("image/jpeg")])
        msg_b = _Msg("ordB", "顺便打个招呼", [])
        await asyncio.gather(r.handle_group_message(msg_a),
                             r.handle_group_message(msg_b))
        # 生成顺序 = 到达顺序：A（带图）先、B 后（修复前 B 会插队）
        gen_events = [t for t in timeline if t.startswith("gen:")]
        assert gen_events == ["gen:图片里是什么", "gen:顺便打个招呼"]
        # A 的回复完成早于 B 开始生成（严格串行）
        assert timeline.index("reply:ordA") < timeline.index(
            "gen:顺便打个招呼")
        assert msg_a.sent and msg_b.sent
    finally:
        s.close()


# ── Q-M3：异常兜底 / on_error / _seen 回滚 ────────────────────────


async def test_handler_exception_fallback_reply_and_audit(tmp_path, monkeypatch):
    """Q-M3②：处理器顶层兜底——未捕获异常 → 兜底回复 + 审计 + 回滚去重
    标记（给平台重发留通路），绝不静默丢消息。

    修复前：_dedup 先于处理打标，_media_notes 的「绝不抛异常」承诺无
    结构性保证——异常穿透后消息未回复未落库、平台重发被 _seen 丢弃 →
    永久丢失零痕迹。
    """
    s = _svc(tmp_path, "err1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)

        async def _boom(*args, **kwargs):
            raise RuntimeError("视觉组件炸了")

        monkeypatch.setattr(r, "_media_notes", _boom)
        msg = _FakeGroupMessage()  # id="m1"，content="  大家好  "
        await r.handle_group_message(msg)
        # ① 尽力兜底回复：用户感知失败而非静默
        assert msg.sent == [qq_bot._FALLBACK_REPLY]
        # ② 审计事件：错误类型 + 摘要，绝不落消息正文
        failed = s.audit.list_events(limit=50, event_type="qq.message.failed")
        assert len(failed) == 1
        detail = failed[0]["detail"]
        assert detail["error_type"] == "RuntimeError"
        assert "视觉组件炸了" in detail["reason"]
        assert "大家好" not in json.dumps(failed[0], ensure_ascii=False)
        # ③ 去重标记回滚：平台重发同一消息可被重新处理
        assert "m1" not in r._seen
        # 不污染推送审计（两条审计路径各自独立）
        assert s.audit.list_events(limit=50, event_type="qq.push.failed") == []
    finally:
        s.close()


async def test_handler_failure_seen_rollback_allows_retry(tmp_path, monkeypatch):
    """Q-M3③：处理失败后 _seen 回滚 → 平台重发被重新处理。

    修复前：重发被去重表丢弃（处理前已打标）→ 消息永久丢失。
    """
    s = _svc(tmp_path, "err2")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)
        state = {"fail": True}

        async def _flaky(*args, **kwargs):
            if state["fail"]:
                raise RuntimeError("组件暂时不可用")
            return ["[用户发送了一张图片] 恢复测试"]

        monkeypatch.setattr(r, "_media_notes", _flaky)
        captured: dict = {}

        async def _gen(session_id, content, title):
            captured["content"] = content
            return "回复成功"

        monkeypatch.setattr(r, "_generate_reply", _gen)

        msg1 = _FakeGroupMessage()
        await r.handle_group_message(msg1)
        assert msg1.sent == [qq_bot._FALLBACK_REPLY]  # 首次失败 → 兜底回复
        assert "m1" not in r._seen  # 标记已回滚
        state["fail"] = False
        msg2 = _FakeGroupMessage()  # 同 id（平台重发）
        await r.handle_group_message(msg2)
        assert msg2.sent == ["回复成功"]  # 重发被重新处理
        assert captured["content"] == "大家好\n[用户发送了一张图片] 恢复测试"
    finally:
        s.close()


async def test_memora_bot_on_error_goes_through_logger(monkeypatch, caplog):
    """Q-M3①：MemoraBot 覆写 fork 默认 on_error（traceback.print_exc——
    不走 logging、logmask 脱敏不生效、冻结模式可能无迹可查）——接入
    logger 后事件异常留下带回溯的痕迹（经 logmask 脱敏）。
    """
    class _FakeIntents:
        def __init__(self, **kwargs):
            pass

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

    fake_botpy = types.ModuleType("botpy")
    fake_botpy.Intents = _FakeIntents
    fake_botpy.Client = _FakeClient
    fake_message = types.ModuleType("botpy.message")
    fake_botpy.message = fake_message
    monkeypatch.setitem(sys.modules, "botpy", fake_botpy)
    monkeypatch.setitem(sys.modules, "botpy.message", fake_message)

    runner = qq_bot.QQBotRunner(services=None)
    bot = qq_bot._make_client(runner)
    with caplog.at_level(logging.ERROR, logger="memora.bot.qq_bot"):
        try:
            raise RuntimeError("处理器炸了")
        except RuntimeError:
            await bot.on_error("on_group_at_message_create")
    recs = [rec for rec in caplog.records
            if "on_group_at_message_create" in rec.getMessage()]
    assert recs, "on_error 应经 logger 落痕（而非 fork 默认的 print_exc）"
    assert recs[-1].exc_info is not None  # logger.exception：附异常回溯


# ── Q-M4：推送「结果未知」不重发 + 分片节奏 ───────────────────────


def test_push_timeout_outcome_unknown_no_resend(tmp_path, monkeypatch):
    """Q-M4②③：推送超时 = 「结果未知」（请求可能已到达平台并被投递）——
    绝不降级重发（普通通道），直接失败并审计 outcome="unknown"。

    修复前：超时 → fut.cancel() → sent 仍 0 → 判定可切通道 → normal
    通道重发同一分片 → 用户收到重复消息（「结果未知」≠「失败」）。
    """
    sid = qq_bot.session_id_for_user("USR-TO")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENIDTO0001")
    s = _svc(tmp_path, "pto1")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client

        class _TimeoutFut:
            def result(self, timeout=None):
                raise TimeoutError("发送超时")

            def cancel(self):
                pass

        def _rtc(coro, loop):
            coro.close()  # 替身未驱动协程：显式关闭防 never-awaited
            return _TimeoutFut()

        monkeypatch.setattr(qq_bot.asyncio, "run_coroutine_threadsafe", _rtc)
        assert r.push_message(sid, "你好") is False
        # 超时后绝不再降级重发（没有任何第二次发送调用）
        assert client.sent == []
        assert client.c2c_calls == []
        failed = s.audit.list_events(limit=50, event_type="qq.push.failed")
        assert len(failed) == 1
        detail = failed[0]["detail"]
        assert detail["outcome"] == "unknown"
        assert detail["via"] == "wakeup"  # 停在首通道，未降级
        assert "sent_chunks" not in detail  # 一片未发
        assert s.audit.list_events(limit=50, event_type="qq.push.sent") == []
    finally:
        s.close()


def test_push_chunk_interval_rhythm(tmp_path, monkeypatch):
    """Q-M4①：主动推送分片循环带 _CHUNK_INTERVAL 节奏（被动回复路径
    一直有，推送路径此前缺失——多分片连发易触平台频控）。
    """
    sid = qq_bot.session_id_for_user("USR-RHY")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENIDRHY001")
    s = _svc(tmp_path, "rhy1")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        sleeps: list[float] = []
        monkeypatch.setattr(qq_bot.time, "sleep", lambda d: sleeps.append(d))
        assert r.push_message(sid, "x" * 3000) is True  # 2 分片
        # 分片间恰好一次节奏间隔（修复前：零节奏连发）
        assert sleeps == [qq_bot._CHUNK_INTERVAL]
    finally:
        s.close()


# ── Q-M5：to_thread 调度 + targets 映射 LRU 上限 ──────────────────


async def test_remember_push_target_via_to_thread(tmp_path, monkeypatch):
    """Q-M5①：remember_push_target 的整份 JSON 读-改-写经 asyncio.to_thread
    调度——bot 事件循环（botpy 心跳/重连同循环）不得停摆在磁盘 I/O 上
    （主线程持锁写盘期间 bot 循环停摆，极端情况诱发断连）。
    """
    s = _svc(tmp_path, "thr1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)
        to_thread_calls: list = []
        real_to_thread = asyncio.to_thread

        async def _spy(fn, *args, **kwargs):
            to_thread_calls.append(fn)
            return await real_to_thread(fn, *args, **kwargs)

        monkeypatch.setattr(qq_bot.asyncio, "to_thread", _spy)
        msg = _FakeGroupMessage()
        await r.handle_group_message(msg)
        assert qq_bot.remember_push_target in to_thread_calls
        # 且确实生效：映射已落盘
        tgt = qq_bot.load_push_targets(tmp_path)
        assert qq_bot.session_id_for_group("GRP") in tgt
    finally:
        s.close()


def test_push_targets_lru_eviction(tmp_path):
    """Q-M5②：targets 映射有容量上限——超限按最近最少使用淘汰
    （修复前只增不减，配置文件持续膨胀）。
    """
    limit = qq_bot._PUSH_TARGETS_LIMIT
    for i in range(limit):  # s0 最先写入 = 最久未用
        qq_bot.remember_push_target(tmp_path, f"s{i}", "user", f"OID{i}")
    assert len(qq_bot.load_push_targets(tmp_path)) == limit
    # 第 limit+1 条 → 淘汰最旧的 s0
    qq_bot.remember_push_target(tmp_path, f"s{limit}", "user", "OID-new")
    loaded = qq_bot.load_push_targets(tmp_path)
    assert len(loaded) == limit
    assert "s0" not in loaded  # 最久未用被淘汰
    assert f"s{limit}" in loaded  # 最新保留
    # 更新旧条目刷新使用序：重写 s0 挪到队尾，下次超限淘汰的变成 s1
    qq_bot.remember_push_target(tmp_path, "s0", "user", "OID0-refreshed")
    loaded = qq_bot.load_push_targets(tmp_path)
    assert loaded.get("s0", {}).get("openid") == "OID0-refreshed"
    qq_bot.remember_push_target(tmp_path, "s-new2", "user", "OID-new2")
    loaded = qq_bot.load_push_targets(tmp_path)
    assert "s1" not in loaded  # s1 成为最久未用
    assert "s0" in loaded


# ── Q-L1：rtc 自身失败时协程显式 close ────────────────────────────


def test_send_chunk_closes_coro_when_rtc_fails(monkeypatch):
    """Q-L1：run_coroutine_threadsafe 自身失败（loop 已关闭 → RuntimeError）
    ——已创建的协程显式 close()（修复前在 try 块之外，协程泄漏并触发
    "coroutine was never awaited" 告警）。
    """
    runner = qq_bot.QQBotRunner(services=None)

    class _SpyCoro:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    spy = _SpyCoro()

    class _API:
        def post_group_message(self, group_openid=None, content=None, **kw):
            return spy

    class _Client:
        api = _API()

    def _rtc(coro, loop):
        raise RuntimeError("event loop is closed")

    monkeypatch.setattr(qq_bot.asyncio, "run_coroutine_threadsafe", _rtc)
    with pytest.raises(RuntimeError):
        runner._send_chunk(_Client(), object(), "group", "OID1", "hi", False)
    assert spy.closed  # 协程被显式关闭，无泄漏


# ── Q-L2：分片中代际停止（推送 + 被动回复）────────────────────────


def test_push_generation_change_aborts_remaining_chunks(tmp_path, monkeypatch):
    """Q-L2（推送侧）：每分片前复查代际——推送途中机器人重启，旧实例
    立即停手（修复前：仅推送开始时检查，旧实例继续用旧身份发完剩余
    分片）。
    """
    sid = qq_bot.session_id_for_user("USR-GENP")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENIDGEN01")
    s = _svc(tmp_path, "genp1")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)

        def _sleep_bump(_d):
            r._generation += 1  # 模拟分片节奏等待期间发生重启

        monkeypatch.setattr(qq_bot.time, "sleep", _sleep_bump)
        assert r.push_message(sid, "x" * 4400) is False  # 3 分片
        # 仅前 2 片发出：第 3 片前置检查发现代际变化 → 停手
        assert len(client.sent) == 2
        failed = s.audit.list_events(limit=50, event_type="qq.push.failed")
        assert len(failed) == 1
        assert "重启" in failed[0]["detail"]["reason"]
        assert failed[0]["detail"]["sent_chunks"] == 2
    finally:
        s.close()


async def test_respond_generation_change_mid_chunks_aborts(tmp_path, monkeypatch):
    """Q-L2（被动回复侧）：每分片前复查代际——回复途中机器人重启，
    旧实例停止发送剩余分片（修复前：仅发送前检查一次）。
    """
    s = _svc(tmp_path, "genr1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)

        async def _gen(session_id, content, title):
            return "y" * 3000  # 2 分片

        monkeypatch.setattr(r, "_generate_reply", _gen)

        class _GenBumpMessage:
            id = "genbump1"
            content = "测试"
            group_openid = "GRP-GENB"

            def __init__(self):
                self.sent = []

            async def reply(self, content=None):
                self.sent.append(content)
                r._generation += 1  # 模拟首片发出后立即发生重启

        msg = _GenBumpMessage()
        await r.handle_group_message(msg)
        # 仅首片发出：第 2 片前置检查发现代际变化 → 弃发
        assert len(msg.sent) == 1
    finally:
        s.close()


# ── Q-L3：空回复留痕 ──────────────────────────────────────────────


async def test_respond_empty_reply_logs_warning(tmp_path, monkeypatch, caplog):
    """Q-L3：空回复（split_chunks 返回 []）——记 warning 留痕可查，
    绝不静默（编排器常规路径有 notice/error 兜底文案，近乎不可达，
    但防御缺口须补上）。
    """
    s = _svc(tmp_path, "empty1")
    try:
        r = qq_bot.QQBotRunner(s)

        async def _gen(session_id, content, title):
            return "   "  # 全空白 → split_chunks 返回 []

        monkeypatch.setattr(r, "_generate_reply", _gen)
        msg = _FakeC2CMessage()
        with caplog.at_level(logging.WARNING, logger="memora.bot.qq_bot"):
            await r.handle_c2c_message(msg)
        assert msg.sent == []
        assert any("回复为空" in rec.getMessage() for rec in caplog.records)
    finally:
        s.close()


# ── Q-L4：被动回复失败落审计 ──────────────────────────────────────


async def test_reply_send_failure_writes_audit(tmp_path, monkeypatch):
    """Q-L4：被动回复分片发送失败 → 审计 qq.reply.failed（与推送路径
    对称），detail 含已发分片数；绝不落消息正文（logmask 只覆盖日志，
    审计入库文本须自律脱敏）。
    """
    s = _svc(tmp_path, "rep1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)

        async def _gen(session_id, content, title):
            return "z" * 3000  # 2 分片

        monkeypatch.setattr(r, "_generate_reply", _gen)

        class _FailReply:
            id = "fail1"
            content = "测试"
            group_openid = "GRP-FAIL"

            def __init__(self):
                self.sent = []

            async def reply(self, content=None):
                if self.sent:  # 首片成功、第二片失败
                    raise RuntimeError("被动回复时间窗过期")
                self.sent.append(content)

        msg = _FailReply()
        await r.handle_group_message(msg)
        assert len(msg.sent) == 1  # 首片发出、第二片失败 → 弃剩余
        failed = s.audit.list_events(limit=50, event_type="qq.reply.failed")
        assert len(failed) == 1
        detail = failed[0]["detail"]
        assert detail["sent_chunks"] == 1
        assert detail["error_type"] == "RuntimeError"
        assert "被动回复时间窗过期" in detail["reason"]
        # 绝不落消息正文：回复内容（z 长串）不得出现在审计里
        assert "zzz" not in json.dumps(detail, ensure_ascii=False)
        assert s.audit.list_events(limit=50, event_type="qq.push.failed") == []
    finally:
        s.close()


# ── Q-L6：超限图片注记合并 ────────────────────────────────────────


async def test_media_notes_extra_images_single_merged_note(tmp_path, monkeypatch):
    """Q-L6：10 张图 → 只理解前 3 张，其余合并为一条含总数的注记
    （修复前：每张超限图追加一条相同注记——10 张图 7 条重复，白耗
    token）。
    """
    s = _svc(tmp_path, "lim1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        dl_calls = _fake_vision(monkeypatch, desc="测试图片")
        atts = [_att("image/jpeg", filename=f"{i}.jpg") for i in range(10)]
        notes = await r._media_notes(atts)
        assert len(notes) == 4  # 3 条图片注记 + 1 条合并超限注记
        assert "更多图片" in notes[3]
        assert "7" in notes[3]  # 总数：还有 7 张未处理
        assert "3" in notes[3]  # 只理解前 3 张
        assert len(dl_calls) == 3
    finally:
        s.close()


# ── Q-L8：from_dict 严格布尔解析 ──────────────────────────────────


def test_qq_settings_strict_bool_enabled(caplog):
    """Q-L8：from_dict 严格布尔解析——bool("false") 为 True，旧实现会
    把字符串误判为启用；现在仅真 bool 生效，其他值按禁用 + 告警。
    """
    assert qq_bot.QQBotSettings.from_dict({"enabled": True}).enabled is True
    assert qq_bot.QQBotSettings.from_dict({"enabled": False}).enabled is False
    assert qq_bot.QQBotSettings.from_dict({}).enabled is False
    with caplog.at_level(logging.WARNING, logger="memora.bot.qq_bot"):
        assert qq_bot.QQBotSettings.from_dict({"enabled": "false"}).enabled \
            is False
        assert qq_bot.QQBotSettings.from_dict({"enabled": "true"}).enabled \
            is False
        assert qq_bot.QQBotSettings.from_dict({"enabled": 1}).enabled is False
    warns = [rec.getMessage() for rec in caplog.records
             if "qq_bot.enabled" in rec.getMessage()]
    assert len(warns) == 3  # 三个非 bool 值各告警一次
