"""异步任务 outbox — SQLite 任务表 + asyncio worker（设计书 §11.1）。

记忆抽取、会话摘要、人格评估均为异步任务，避免阻塞聊天主流程；
进程重启后未完成任务可恢复（status=pending/running 重新入队）。

死信机制（v0.6.0）：任务失败不再直接终态——fail() 计数重试，
未超限回到 pending 等待下轮调度（LLM 超时等瞬时故障自愈）；
超限转 dead（死信）挂起，经 API 人工重试或丢弃，错误文本脱敏后落库。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..core.logmask import mask

if TYPE_CHECKING:
    from .db import Database


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class JobStore:

    def __init__(self, db: Database) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    def enqueue(self, kind: str, payload: dict | None = None) -> str:
        jid = uuid.uuid4().hex[:16]
        now = _now()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO jobs (id, kind, payload_json, status, created_at, "
                "updated_at) VALUES (?, ?, ?, 'pending', ?, ?)",
                (jid, kind, json.dumps(payload or {}, ensure_ascii=False), now, now))
        return jid

    def claim_next(self) -> dict | None:
        """原子地领取一个待处理任务（含崩溃恢复：running 超时重置）。

        v0.17.6（B-L12）：领取改为 CAS——UPDATE 带 status='pending' 守卫并
        核对 rowcount。此前 SELECT 与 UPDATE 非原子：多进程下两个 worker
        可能同时 SELECT 到同一 pending 行、各自 UPDATE，导致同一任务被重复
        领取（重复抽取/重复推送）。SQLite 单条 UPDATE 以写入时的当前行状态
        求值 WHERE（非本事务读快照），故守卫能可靠挡住「已被抢先」的行；
        失败即放弃本轮（下轮 poll 以新事务重试，不 starvation）。线程内
        已由 Database._tx_lock 串行化，此守卫进一步覆盖多进程场景。
        """
        now = _now()
        with self._db.transaction() as conn:
            # 恢复长时间处于 running 的孤儿任务（进程崩溃）
            conn.execute(
                "UPDATE jobs SET status = 'pending', updated_at = ? "
                "WHERE status = 'running' AND updated_at < ?",
                (now, _minutes_ago(10)))
            # v0.17.6（B-L1）：按 rowid（插入序）先进先出——id 是随机 uuid
            # 前缀，ORDER BY id 并非 FIFO，与「最早」语义不符。
            row = conn.execute(
                "SELECT * FROM jobs WHERE status = 'pending' "
                "ORDER BY rowid ASC LIMIT 1").fetchone()
            if not row:
                return None
            cur = conn.execute(
                "UPDATE jobs SET status = 'running', updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (now, row["id"]))
            if cur.rowcount == 0:
                # CAS 失败：该行已被其他进程置为 running。放弃本轮，
                # 下一轮 poll（新事务、新读快照）自动重试下一条。
                return None
        d = dict(row)
        try:
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        return d

    def reset_running_to_pending(self) -> int:
        """把遗留 running 任务复位为 pending（v0.17.6 A-L10）。

        worker 被取消（lifespan 的 task.cancel() 会在在途 _dispatch 处抛
        CancelledError——BaseException，不被 worker 的 except Exception 捕获）
        或进程崩溃时，在途任务 status 滞留 running。此前要等下次启动后
        claim_next 的「10 分钟孤儿恢复」才复位，恢复延迟最长 10 分钟。
        worker 启动时调用本方法立即复位：单进程部署下启动即意味着无任务
        真正在执行，running 全是上一轮遗留，复位后马上重新入队（任务幂等，
        与崩溃恢复同语义）。返回复位条数。
        """
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'pending', updated_at = ? "
                "WHERE status = 'running'", (_now(),))
            return cur.rowcount

    def mark_done(self, job_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'done', updated_at = ? WHERE id = ?",
                (_now(), job_id))

    def fail(self, job_id: str, error: str, max_attempts: int = 3) -> str:
        """标记失败并计数（v0.6.0 有界重试 + 死信）。

        重试未超限 → 状态回 pending 等待下轮调度（瞬时故障自愈）；
        超限 → 转 dead（死信）挂起待人工处理。返回新状态
        （'pending' / 'dead'）。错误文本经 logmask 脱敏后落库
        （异常串可能回显请求内容，与日志脱敏同一原则）。
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
            attempts = (int(row["attempts"]) if row else 0) + 1
            status = "dead" if attempts >= max_attempts else "pending"
            conn.execute(
                "UPDATE jobs SET status = ?, attempts = ?, error = ?, "
                "updated_at = ? WHERE id = ?",
                (status, attempts, mask(error[:300]), _now(), job_id))
        return status

    def dead_letters(self, limit: int = 50) -> list[dict]:
        """死信任务列表（最近优先），payload 已解析。"""
        rows = self._conn.execute(
            "SELECT * FROM jobs WHERE status = 'dead' "
            "ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        out: list[dict] = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
            except Exception:
                d["payload"] = {}
            out.append(d)
        return out

    def dead_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status = 'dead'").fetchone()
        return int(row["c"]) if row else 0

    def retry_dead(self, job_id: str) -> bool:
        """人工重试死信：重置为 pending 并清零计数。仅对 dead 状态生效。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE jobs SET status = 'pending', attempts = 0, "
                "updated_at = ? WHERE id = ? AND status = 'dead'",
                (_now(), job_id))
            return cur.rowcount > 0

    def discard_dead(self, job_id: str) -> bool:
        """丢弃死信（物理删行）。仅对 dead 状态生效。"""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM jobs WHERE id = ? AND status = 'dead'", (job_id,))
            return cur.rowcount > 0

    def pending_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status IN ('pending', 'running')"
        ).fetchone()
        return int(row["c"]) if row else 0

    def has_pending(self, kind: str) -> bool:
        """是否已有同类型任务在排队/执行（用于去重入队）。"""
        row = self._conn.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND status IN "
            "('pending', 'running') LIMIT 1", (kind,)).fetchone()
        return row is not None

    def pending_payload(self, kind: str) -> dict | None:
        """同类型最早排队任务的 payload（合并入队用，如 graph_extract）。"""
        # rowid = 插入序（v0.17.6 B-L1：id 为随机 uuid 前缀，非 FIFO）
        row = self._conn.execute(
            "SELECT payload_json FROM jobs WHERE kind = ? AND status = 'pending' "
            "ORDER BY rowid ASC LIMIT 1", (kind,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload_json"] or "{}")
        except Exception:
            return {}

    def pending_id(self, kind: str) -> str | None:
        """同类型最早排队（pending）任务的 id；无则 None（合并入队用）。

        仅 pending：running 任务的 payload 已被 worker 领取固化，无法原地
        合并——调用方此时应另起新任务（worker 串行执行，安全）。
        """
        # rowid = 插入序（v0.17.6 B-L1：id 为随机 uuid 前缀，非 FIFO）
        row = self._conn.execute(
            "SELECT id FROM jobs WHERE kind = ? AND status = 'pending' "
            "ORDER BY rowid ASC LIMIT 1", (kind,)).fetchone()
        return str(row["id"]) if row else None

    def update_payload(self, job_id: str, payload: dict) -> bool:
        """原地更新 pending 任务的 payload（合并入队，v0.17.1）。

        仅对 pending 生效（running/done/dead 返回 False）：避免「合并后追加
        新任务、旧任务仍执行」造成的重复处理，也避免新 id 被直接丢弃。
        """
        with self._db.transaction() as conn:
            cur = conn.execute(
                "UPDATE jobs SET payload_json = ?, updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (json.dumps(payload, ensure_ascii=False), _now(), job_id))
            return cur.rowcount > 0

    def purge_finished(self, done_days: int = 30, dead_days: int = 90) -> int:
        """定期清理已完成任务（v0.8.0）：jobs 表只增不减，无界增长治理。

        仅删除 updated_at 早于保留期的 done（默认 30 天）与 dead（默认 90 天，
        留足人工处置时间）；pending / running 永不清理。返回删除条数。
        """
        now = datetime.now()
        done_cut = (now - timedelta(days=done_days)).isoformat(
            timespec="seconds")
        dead_cut = (now - timedelta(days=dead_days)).isoformat(
            timespec="seconds")
        with self._db.transaction() as conn:
            c1 = conn.execute(
                "DELETE FROM jobs WHERE status = 'done' AND updated_at < ?",
                (done_cut,))
            c2 = conn.execute(
                "DELETE FROM jobs WHERE status = 'dead' AND updated_at < ?",
                (dead_cut,))
            return c1.rowcount + c2.rowcount

    def recent(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def _minutes_ago(minutes: int) -> str:
    from datetime import timedelta
    return (datetime.now() - timedelta(minutes=minutes)).isoformat(
        timespec="seconds")
