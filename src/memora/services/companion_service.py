"""陪伴统计服务 — 依赖平衡提醒（v0.15.0）。

纯本地规则、零模型消耗：聚合近 7 天的消息活动（深夜聊天量）与依赖
信号（safety.dependency_flagged 审计），信号明确达到阈值时生成温和的
平衡提醒（熬夜关怀 / 依赖关怀），由聊天页顶部可关闭卡片展示；设置
「依赖平衡提醒」可整体关闭。

口径说明：
- 只统计按留存策略落库且未删除的消息（无痕会话不落消息，天然不计入）；
- 阈值保守（深夜 ≥8 条、依赖信号 ≥2 次），只在模式明确时提醒，
  避免对正常陪伴使用产生噪音；
- 提醒文案只关怀不评判：先确认「我一直都在」，再温和邀请平衡。
"""
from __future__ import annotations

from datetime import datetime, timedelta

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
