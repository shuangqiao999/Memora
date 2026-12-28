"""审计事件存储 — append-only（设计书 §6.3；本地场景不做哈希链，见审查报告 P2-9）。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import Database

EVENT_LABELS = {
    "message.created": "消息已创建",
    "message.deleted": "消息已删除",
    "memory.candidate_created": "候选记忆已生成",
    "memory.confirmed": "记忆已确认",
    "memory.updated": "记忆已修改",
    "memory.deleted": "记忆已删除",
    "memory.disabled": "记忆已禁用",
    "persona.updated": "人格文件已更新",
    "persona.rolled_back": "人格文件已回滚",
    "persona.suggestion_approved": "人格提议已采纳",
    "persona.suggestion_rejected": "人格提议已忽略",
    "persona.identity_created": "新建人格",
    "persona.identity_renamed": "人格已重命名",
    "persona.identity_activated": "人格已切换",
    "persona.identity_deleted": "人格已删除",
    "persona.card_imported": "人格卡已导入",
    "mood.recorded": "心情已打卡",
    "mood.deleted": "心情打卡已删除",
    "dates.created": "重要日子已登记",
    "dates.updated": "重要日子已修改",
    "dates.deleted": "重要日子已删除",
    "profile.generated": "用户画像候选已生成",
    "profile.confirmed": "用户画像已确认生效",
    "profile.updated": "用户画像已编辑",
    "profile.disabled": "用户画像已关闭",
    "profile.deleted": "用户画像已删除",
    "profile.staled": "用户画像已失效（来源记忆变化）",
    "safety.triggered": "安全策略已触发",
    "safety.llm_escalated": "语义安检升级了风险等级",
    "safety.minor_detected": "检测到可能未成年",
    "safety.dependency_flagged": "检测到依赖风险信号",
    "data.exported": "数据已导出",
    "data.backup": "已生成数据备份",
    "data.backup.deleted": "数据备份已删除",
    "data.deleted": "数据已删除",
    "settings.updated": "隐私设置已更新",
    "session.created": "会话已创建",
    "session.deleted": "会话已删除",
    "qq.push.sent": "QQ 主动推送成功",
    "qq.push.failed": "QQ 主动推送失败",
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class AuditStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def add(
        self,
        event_type: str,
        object_type: str = "",
        object_id: str = "",
        detail: dict | None = None,
        trace_id: str = "",
        actor: str = "user",
    ) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_events (event_type, actor, object_type, "
                "object_id, detail_json, trace_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_type, actor, object_type, object_id,
                 json.dumps(detail or {}, ensure_ascii=False), trace_id, _now()))

    def list_events(self, limit: int = 50, offset: int = 0,
                    event_type: str | None = None) -> list[dict]:
        sql = "SELECT * FROM audit_events"
        params: list = []
        if event_type:
            sql += " WHERE event_type = ?"
            params.append(event_type)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = self._conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(d.pop("detail_json") or "{}")
            except Exception:
                d["detail"] = {}
            # event_type 来自 NOT NULL 列，必为 str；显式 str() 收敛
            # Optional 类型供 mypy（原 d.get 返回 Any | None 不匹配 dict.get 键型）
            event_type = str(d.get("event_type") or "")
            d["label"] = EVENT_LABELS.get(event_type, event_type)
            out.append(d)
        return out

    def count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM audit_events").fetchone()
        return int(row["c"]) if row else 0

    def count_since(self, event_type: str, cutoff: str) -> int:
        """统计 cutoff 以来某类事件的次数（v0.15.0：依赖平衡提醒）。"""
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM audit_events"
            " WHERE event_type = ? AND created_at >= ?",
            (event_type, cutoff)).fetchone()
        return int(row["c"]) if row else 0
