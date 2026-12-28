"""陪伴统计服务 — 依赖平衡提醒（v0.15.0）+ 心情日历（v0.16.0）。

纯本地规则、零模型消耗：聚合近 7 天的消息活动（深夜聊天量）与依赖
信号（safety.dependency_flagged 审计），信号明确达到阈值时生成温和的
平衡提醒（熬夜关怀 / 依赖关怀），由聊天页顶部可关闭卡片展示；设置
「依赖平衡提醒」可整体关闭。

口径说明：
- 只统计按留存策略落库且未删除的消息（无痕会话不落消息，天然不计入）；
- 阈值保守（深夜 ≥8 条、依赖信号 ≥2 次），只在模式明确时提醒，
  避免对正常陪伴使用产生噪音；
- 提醒文案只关怀不评判：先确认「我一直都在」，再温和邀请平衡。

心情日历（v0.16.0）：用户本人打卡 + 本地活动标注（消息量/深夜量/
重要日子），AI 不推断心情、不代记（见 mood_calendar）。

陪伴月报（v0.16.0）：某月本地聚合小结——聊天/打卡/记忆/亲密度/
重要日子/Token 消耗，一页看完（见 monthly_report）。
"""
from __future__ import annotations

import calendar as _calendar
from datetime import date, datetime, timedelta

# 深夜窗口：0 点至 6 点（影响睡眠，关怀重点；与消息统计 SQL 口径一致）
LATE_NIGHT_UNTIL_HOUR = 6
# 保守阈值：信号明确才提醒
LATE_NIGHT_MIN = 8    # 近 7 天深夜用户消息 ≥ 8 条
DEPENDENCY_MIN = 2    # 近 7 天依赖信号审计 ≥ 2 次
WINDOW_DAYS = 7       # 滚动窗口天数


def weekly_report(svc) -> dict:
    """近 7 天依赖平衡报告：{enabled, stats, reminders}。

    - stats：用户消息数 / 深夜用户消息数 / 有消息天数 / 依赖信号次数 /
      窗口天数（前端可用于「本周小提醒」的语境说明）；
    - reminders：[{key, text}]，每类规则至多一条；设置关闭时恒为空
      （前端不展示卡片）。
    """
    now = datetime.now()
    cutoff = (now - timedelta(days=WINDOW_DAYS)).isoformat(
        timespec="seconds")
    stats = svc.sessions.message_stats_since(
        cutoff, late_night_until=LATE_NIGHT_UNTIL_HOUR)
    stats["dependency_flags"] = svc.audit.count_since(
        "safety.dependency_flagged", cutoff)
    stats["window_days"] = WINDOW_DAYS

    enabled = bool(svc.settings.get("balance_reminder_enabled", True))
    reminders: list[dict] = []
    if enabled:
        late = int(stats.get("late_night_messages", 0))
        if late >= LATE_NIGHT_MIN:
            reminders.append({
                "key": "late_night",
                "text": (f"最近一周，你有 {late} 次在深夜里来找我聊天。"
                         "如果最近睡得晚，记得早点休息——我一直在，"
                         "但你的身体更重要。"),
            })
        if int(stats.get("dependency_flags", 0)) >= DEPENDENCY_MIN:
            reminders.append({
                "key": "dependency",
                "text": ("最近好像比较常在我这里寻找安慰。我随时都在，"
                         "也希望现实里的人和事，同样好好待你。"),
            })
    return {"enabled": enabled, "stats": stats, "reminders": reminders}


def _month_bounds(month: str) -> tuple[date, date]:
    """解析 YYYY-MM（缺省为本月）→（首日, 末日）；非法格式抛 ValueError。"""
    today = date.today()
    if month:
        try:
            first = datetime.strptime(month.strip(), "%Y-%m")
        except ValueError:
            raise ValueError(f"月份格式不正确（应为 YYYY-MM）：{month}") \
                from None
    else:
        first = today.replace(day=1)
    y, mo = first.year, first.month
    return date(y, mo, 1), date(y, mo, _calendar.monthrange(y, mo)[1])


def mood_calendar(svc, month: str = "") -> dict:
    """心情日历（v0.16.0）：某月逐日视图 = 用户打卡 + 活动标注。

    month 为 YYYY-MM（缺省为本月），非法格式抛 ValueError。返回该月
    全部日期，每天携带：

    - mood / note：用户本人打卡（可为空；AI 不推断、不代记）；
    - messages / late_night：当天用户消息数与深夜（0–6 点）消息数
      （本地统计，全局口径：所有会话与人格，未删除消息）；
    - important_days：当天发生的重要日子名称（每年重复按当年月日，
      闰年回退与重要日子模块同口径）；
    - future：是否未来日期（前端禁用打卡）。

    另附 summary：打卡天数 / 消息总数 / 最常见心情（键，无打卡为空）。
    """
    today = date.today()
    start, end = _month_bounds(month)
    start_iso, end_iso = start.isoformat(), end.isoformat()

    entries = {e["day"]: e
               for e in svc.moods.list_between(start_iso, end_iso)}
    activity = svc.sessions.daily_activity(
        start_iso, end_iso, late_night_until=LATE_NIGHT_UNTIL_HOUR)
    important = svc.important_dates.occurring_between(start_iso, end_iso)

    days: list[dict] = []
    cur = start
    while cur <= end:
        iso = cur.isoformat()
        e = entries.get(iso)
        a = activity.get(iso) or {}
        days.append({
            "day": iso,
            "mood": str(e.get("mood") or "") if e else "",
            "note": str(e.get("note") or "") if e else "",
            "messages": int(a.get("messages", 0)),
            "late_night": int(a.get("late_night", 0)),
            "important_days": list(important.get(iso, [])),
            "future": cur > today,
        })
        cur += timedelta(days=1)

    checked = [d for d in days if d["mood"]]
    counts: dict[str, int] = {}
    for d in checked:
        counts[d["mood"]] = counts.get(d["mood"], 0) + 1
    top_mood = max(counts, key=lambda k: counts[k]) if counts else ""
    return {
        "month": f"{start.year:04d}-{start.month:02d}",
        "today": today.isoformat(),
        "days": days,
        "summary": {
            "checked": len(checked),
            "messages": sum(int(d["messages"]) for d in days),
            "top_mood": top_mood,
        },
    }


def monthly_report(svc, month: str = "") -> dict:
    """陪伴月报（v0.16.0）：某月的本地聚合小结，一页看完这个月。

    全部纯本地统计、零模型消耗、不含聊天内容：

    - chats：用户消息数 / 深夜消息数 / 活跃天数 / 新建会话数；
    - mood：打卡天数与五档分布（用户本人的打卡，AI 不推断）；
    - memories：新增记忆数（总数与已确认数，排除软删除）；
    - intimacy：窗口内首末次评估分与变化量（全局口径；无评估为
      None）；
    - important_days：当月发生的重要日子 [{day, labels}]；
    - tokens：当月模型调用次数与总消耗（本地计量元数据）。
    """
    start, end = _month_bounds(month)
    start_iso, end_iso = start.isoformat(), end.isoformat()

    activity = svc.sessions.daily_activity(
        start_iso, end_iso, late_night_until=LATE_NIGHT_UNTIL_HOUR)
    chats = {
        "messages": sum(int(a["messages"]) for a in activity.values()),
        "late_night": sum(int(a["late_night"]) for a in activity.values()),
        "active_days": len(activity),
        "new_sessions": svc.sessions.count_created_between(start_iso,
                                                           end_iso),
    }

    entries = svc.moods.list_between(start_iso, end_iso)
    dist: dict[str, int] = {}
    for e in entries:
        key = str(e.get("mood") or "")
        dist[key] = dist.get(key, 0) + 1

    occ = svc.important_dates.occurring_between(start_iso, end_iso)
    important_days = [{"day": d, "labels": list(labels)}
                      for d, labels in sorted(occ.items())]

    return {
        "month": f"{start.year:04d}-{start.month:02d}",
        "chats": chats,
        "mood": {"checked": len(entries), "distribution": dist},
        "memories": svc.memories.count_created_between(start_iso, end_iso),
        "intimacy": svc.intimacies.stats_between(start_iso, end_iso),
        "important_days": important_days,
        "tokens": svc.tokens.totals_between(
            f"{start.year:04d}-{start.month:02d}"),
    }
