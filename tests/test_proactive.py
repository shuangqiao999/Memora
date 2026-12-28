"""主动关心验收（v0.9.0）：到期判断、入队去重、消息写入、无痕保护、失败上抛。"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from memora.core.llm_client import LLMError
from memora.services import proactive_service
from memora.services.container import Services


class FakeLLM:
    def __init__(self, reply: str = "好久不见，最近过得怎么样呀？"):
        self.reply = reply
        self.calls = 0
        self.last_messages: list[dict] = []  # v0.15.0：注入断言用

    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown"):
        self.calls += 1
        self.last_messages = messages
        return self.reply

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024, scene="unknown"):
        yield self.reply

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        return []


class FailLLM:
    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown"):
        raise LLMError("模拟模型故障")

    async def chat_stream(self, messages, temperature=0.7, max_tokens=1024, scene="unknown"):
        yield "x"

    async def chat_json(self, messages, temperature=0.1, max_tokens=2048, scene="unknown"):
        return []


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "proactive.db")
    yield s
    s.close()


def _with_history(s):
    """造出「有聊天基础」+ 模型可用的测试环境。"""
    sess = s.session_service.create("普通会话")
    s.session_service.add_user_message(sess["id"], "今天加班好累")
    s.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    s.llm_configured = lambda: True  # type: ignore[method-assign]
    return sess


def test_due_requires_enabled(svc):
    _with_history(svc)
    # 默认关闭 → 永不到期
    assert proactive_service.due(svc) is False


def test_due_requires_history(svc):
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    svc.llm_configured = lambda: True  # type: ignore[method-assign]
    # 无聊天记录 → 不发第一条垃圾消息
    assert proactive_service.due(svc) is False
    _with_history(svc)
    assert proactive_service.due(svc) is True


def test_due_respects_interval(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.settings.set("proactive_interval_hours", 8)
    # 刚发过 → 未到间隔
    svc.settings.set("proactive_last_at",
                     datetime.now().isoformat(timespec="seconds"))
    assert proactive_service.due(svc) is False
    # 9 小时前发过 → 到期
    old = (datetime.now() - timedelta(hours=9)).isoformat(timespec="seconds")
    svc.settings.set("proactive_last_at", old)
    assert proactive_service.due(svc) is True


def test_due_respects_memory_off(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.settings.set("memory_enabled", False)
    assert proactive_service.due(svc) is False


def test_maybe_enqueue_and_dedup(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    assert proactive_service.maybe_enqueue(svc) is True
    assert svc.jobs.has_pending("proactive")
    # 已有待执行任务 → 去重不再入队
    assert proactive_service.maybe_enqueue(svc) is False


async def test_run_writes_latest_session(svc):
    """v0.11.0：写入最近聊天的会话，不再新建专属「主动关心」会话。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    fake = FakeLLM("今天有没有好好吃饭？")
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    sessions = svc.session_service.list_sessions()
    dedicated = [x for x in sessions if x["title"] == "主动关心"]
    assert ok is True
    assert dedicated == []  # 不新开会话
    # 消息落在既有的「普通会话」里
    target = proactive_service.target_session(svc)
    assert target is not None and target["title"] == "普通会话"
    msgs = svc.session_service.get_messages(target["id"])
    # 1 条用户消息（造背景）+ 1 条主动关心
    assert len(msgs) == 2
    assert msgs[-1]["role"] == "assistant"
    assert msgs[-1]["content"] == "今天有没有好好吃饭？"
    # 时间戳已记录（下次巡检按间隔触发）
    assert svc.settings.get("proactive_last_at")


async def test_run_reuses_latest_session(svc):
    """两次执行都写入同一个最近会话（不产生新会话）。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    await proactive_service.run(svc)
    await proactive_service.run(svc)
    sessions = svc.session_service.list_sessions()
    assert len(sessions) == 1  # 仍只有初始那一个会话
    target = proactive_service.target_session(svc)
    msgs = svc.session_service.get_messages(target["id"])
    assert len(msgs) == 3  # 1 条用户消息 + 两条主动关心都进了同一会话


async def test_run_skips_memory_disabled_session(svc):
    """唯一会话被切成无痕 → 无可投递会话，停止生成。"""
    sess = _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    await proactive_service.run(svc)
    # 用户把会话切成无痕 → 不再往里写
    svc.session_service.set_memory_disabled(sess["id"], True)
    assert proactive_service.due(svc) is False
    ok = await proactive_service.run(svc)
    assert ok is False


async def test_run_falls_back_to_next_session(svc):
    """最新会话无痕时回退到次新的可投递会话。"""
    newest = svc.session_service.create("最新会话")
    svc.session_service.add_user_message(newest["id"], "你好")
    older = _with_history(svc)  # 「普通会话」（更早创建）
    svc.session_service.set_memory_disabled(newest["id"], True)
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert proactive_service.target_session(svc)["id"] == older["id"]
    assert len(svc.session_service.get_messages(older["id"])) == 2


async def test_target_skips_legacy_dedicated_session(svc):
    """旧版专属会话（历史遗留的「主动关心」）不再作为投递目标。"""
    legacy = svc.session_service.create("主动关心")
    svc.session_service.add_assistant_message(legacy["id"], "旧消息")
    _with_history(svc)
    svc.settings.set("proactive_session_id", legacy["id"])
    target = proactive_service.target_session(svc)
    assert target is not None
    assert target["id"] != legacy["id"]


async def test_run_pushes_qq_session(svc):
    """v0.11.0：QQ 会话（qqc_ 前缀）投递后调用主动推送回调。"""
    _with_history(svc)  # 先有普通会话作背景
    qq = svc.session_service.create("QQ 私聊")
    # 测试内把会话 id 改成 qqc_ 前缀以模拟 QQ 会话映射
    svc.sessions._conn.execute(  # noqa: SLF001
        "UPDATE sessions SET id = ? WHERE id = ?", ("qqc_test01", qq["id"]))
    svc.sessions._conn.commit()  # noqa: SLF001
    svc.session_service.add_user_message("qqc_test01", "在吗")
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM("最近好吗？")  # type: ignore[method-assign]
    pushed: list[tuple[str, str]] = []
    svc.qq_bot_push = lambda sid, text: pushed.append((sid, text)) or True  # type: ignore[method-assign,assignment]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert pushed == [("qqc_test01", "最近好吗？")]


async def test_run_qq_push_failure_does_not_break(svc):
    """QQ 推送抛异常不影响任务成功（消息已落库）。"""
    sess = svc.session_service.create("QQ 私聊")
    svc.sessions._conn.execute(  # noqa: SLF001
        "UPDATE sessions SET id = ? WHERE id = ?", ("qqc_fail01", sess["id"]))
    svc.sessions._conn.commit()  # noqa: SLF001
    svc.session_service.add_user_message("qqc_fail01", "hi")

    def _boom(sid, text):
        raise RuntimeError("模拟推送崩溃")

    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    svc.qq_bot_push = _boom  # type: ignore[method-assign,assignment]
    # v0.17.2：run() 执行期复查开关——测试须显式开启（断言不变）
    svc.settings.set("proactive_enabled", True)
    ok = await proactive_service.run(svc)
    assert ok is True
    assert svc.settings.get("proactive_last_at")


async def test_run_desktop_session_no_push(svc):
    """桌面会话不触发 QQ 推送。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    called = []
    svc.qq_bot_push = lambda sid, text: called.append(sid)  # type: ignore[method-assign,assignment]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert called == []



async def test_run_no_llm_returns_false(svc):
    _with_history(svc)
    # v0.17.2：run() 执行期复查开关——开启后本测试才真正走「无 LLM」路径
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: None  # type: ignore[method-assign]
    assert await proactive_service.run(svc) is False


async def test_run_llm_error_propagates_for_retry(svc):
    # 模型故障向上抛 → worker 有界重试 / 死信，不在服务层吞掉
    _with_history(svc)
    # v0.17.2：run() 执行期复查开关——测试须显式开启（断言不变）
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FailLLM()  # type: ignore[method-assign]
    with pytest.raises(LLMError):
        await proactive_service.run(svc)


# ── v0.15.0：指定投递会话（proactive_target）──

def test_resolve_target_explicit_valid(svc):
    """指定会话有效时优先于「最近聊天」（哪怕它不是最新的）。"""
    older = _with_history(svc)  # 「普通会话」（先创建，有消息）
    newest = svc.session_service.create("新会话")
    svc.session_service.add_user_message(newest["id"], "你好")
    svc.settings.set("proactive_target", older["id"])
    target = proactive_service.resolve_target(svc)
    assert target is not None and target["id"] == older["id"]


def test_resolve_target_explicit_deleted_falls_back(svc):
    """指定会话已删除（ID 不存在）→ 回退自动。"""
    sess = _with_history(svc)
    svc.settings.set("proactive_target", "no_such_session")
    target = proactive_service.resolve_target(svc)
    assert target is not None and target["id"] == sess["id"]


def test_resolve_target_explicit_trace_falls_back(svc):
    """指定会话被切成无痕 → 无效（不留痕承诺），回退自动。"""
    older = _with_history(svc)
    newest = svc.session_service.create("新会话")
    svc.session_service.add_user_message(newest["id"], "你好")
    svc.session_service.set_memory_disabled(older["id"], True)
    svc.settings.set("proactive_target", older["id"])
    target = proactive_service.resolve_target(svc)
    assert target is not None and target["id"] == newest["id"]


def test_resolve_target_explicit_empty_falls_back(svc):
    """指定会话没有任何消息（QQ 会话无消息则未登记推送目标）→ 回退自动。"""
    _with_history(svc)
    empty = svc.session_service.create("空会话")
    newest = svc.session_service.create("新会话")
    svc.session_service.add_user_message(newest["id"], "你好")
    svc.settings.set("proactive_target", empty["id"])
    target = proactive_service.resolve_target(svc)
    assert target is not None and target["id"] == newest["id"]


async def test_run_writes_to_explicit_target(svc):
    """run() 写入指定会话，最近会话不受扰。"""
    older = _with_history(svc)  # 「普通会话」
    newest = svc.session_service.create("新会话")
    svc.session_service.add_user_message(newest["id"], "你好")
    svc.settings.set("proactive_target", older["id"])
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM("今天有没有好好吃饭？")  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert len(svc.session_service.get_messages(older["id"])) == 2
    assert len(svc.session_service.get_messages(newest["id"])) == 1


async def test_run_explicit_qq_target_pushes(svc):
    """指定目标为 QQ 群会话时照常推送（通道频控规则不变）。"""
    _with_history(svc)  # 背景普通会话
    qq = svc.session_service.create("QQ 群聊")
    svc.sessions._conn.execute(  # noqa: SLF001
        "UPDATE sessions SET id = ? WHERE id = ?", ("qqg_target1", qq["id"]))
    svc.sessions._conn.commit()  # noqa: SLF001
    svc.session_service.add_user_message("qqg_target1", "在吗")
    svc.settings.set("proactive_target", "qqg_target1")
    svc.settings.set("proactive_enabled", True)
    svc.get_llm = lambda: FakeLLM("大家早上好呀！")  # type: ignore[method-assign]
    pushed: list[tuple[str, str]] = []
    svc.qq_bot_push = lambda sid, text: pushed.append((sid, text)) or True  # type: ignore[method-assign,assignment]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert pushed == [("qqg_target1", "大家早上好呀！")]


def test_due_with_explicit_target(svc):
    """due() 走 resolve_target：指定失效回退自动；回退也无目标才不到期。"""
    sess = _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    svc.settings.set("proactive_target", "no_such_session")
    # 指定失效 → 回退自动找到「普通会话」→ 到期
    assert proactive_service.due(svc) is True
    # 回退目标也被切无痕 → 无可投递会话 → 不到期
    svc.session_service.set_memory_disabled(sess["id"], True)
    assert proactive_service.due(svc) is False


# ── v0.15.0：静默时段（quiet_hours）──

def _quiet_window(hours: int) -> tuple[str, str]:
    """生成覆盖当前时间的 [now-hours, now+hours] 窗口（含跨午夜形态）。"""
    now = datetime.now()
    return ((now - timedelta(hours=hours)).strftime("%H:%M"),
            (now + timedelta(hours=hours)).strftime("%H:%M"))


def test_quiet_hours_off_by_default(svc):
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    assert proactive_service.in_quiet_hours(svc) is False
    assert proactive_service.due(svc) is True


def test_in_quiet_hours_window_logic(svc):
    """纯逻辑：当日窗口 / 跨午夜窗口 / 非法配置 / 起止相同。"""
    svc.settings.set("quiet_hours_enabled", True)
    # 当日窗口 09:00–17:00（左闭右开）
    svc.settings.set("quiet_hours_start", "09:00")
    svc.settings.set("quiet_hours_end", "17:00")
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 1, 12, 0)) is True
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 1, 8, 59)) is False
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 1, 17, 0)) is False  # 右开：结束点不算
    # 跨午夜窗口 23:00–07:00
    svc.settings.set("quiet_hours_start", "23:00")
    svc.settings.set("quiet_hours_end", "07:00")
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 1, 23, 30)) is True
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 2, 3, 0)) is True
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 2, 7, 0)) is False
    # 非法配置视为未启用（绝不误伤）
    svc.settings.set("quiet_hours_start", "not-a-time")
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 1, 12, 0)) is False
    # 起止相同不视为 24 小时静默（歧义配置按未启用）
    svc.settings.set("quiet_hours_start", "09:00")
    svc.settings.set("quiet_hours_end", "09:00")
    assert proactive_service.in_quiet_hours(
        svc, datetime(2026, 1, 1, 12, 0)) is False


def test_due_deferred_in_quiet_hours(svc):
    """到期但处于静默时段 → 不到期；关闭后立即恢复到期。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    s, e = _quiet_window(2)  # ±2 小时窗口必覆盖当前时间
    svc.settings.set("quiet_hours_enabled", True)
    svc.settings.set("quiet_hours_start", s)
    svc.settings.set("quiet_hours_end", e)
    assert proactive_service.due(svc) is False
    svc.settings.set("quiet_hours_enabled", False)
    assert proactive_service.due(svc) is True


async def test_run_deferred_in_quiet_hours(svc):
    """任务在静默时段开始前入队、执行时进入静默：顺延不生成、不落时间戳。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    s, e = _quiet_window(2)
    svc.settings.set("quiet_hours_enabled", True)
    svc.settings.set("quiet_hours_start", s)
    svc.settings.set("quiet_hours_end", e)
    svc.get_llm = lambda: FakeLLM()  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    assert ok is False
    # 时间戳未更新 → 时段结束后 due() 仍成立，消息顺延不丢失
    assert not svc.settings.get("proactive_last_at")


# ── v0.15.0：重要日子感知（主动关心注入）──

async def test_run_injects_upcoming_important_dates(svc):
    """7 天内的重要日子注入系统提示词（语境提示，非逐字宣读）。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    svc.important_dates.add("小雨的生日", tomorrow)
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    assert ok is True
    system_prompt = fake.last_messages[0]["content"]
    assert "【系统提示】" in system_prompt
    assert "小雨的生日" in system_prompt
    assert "明天" in system_prompt


async def test_run_without_important_dates_no_injection(svc):
    """没有登记重要日子 → 提示词不含系统提示段（零噪声）。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert "【系统提示】" not in fake.last_messages[0]["content"]


async def test_run_skips_expired_one_time_date(svc):
    """过期的一次性日子不注入（只有每年重复的会跨年提醒）。"""
    _with_history(svc)
    svc.settings.set("proactive_enabled", True)
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    svc.important_dates.add("昨天的考试", yesterday, recurring=False)
    fake = FakeLLM()
    svc.get_llm = lambda: fake  # type: ignore[method-assign]
    ok = await proactive_service.run(svc)
    assert ok is True
    assert "【系统提示】" not in fake.last_messages[0]["content"]
