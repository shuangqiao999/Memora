"""向量索引存储 — sqlite-vec vec0 虚拟表（余弦距离 KNN）。

设计要点（阶段 2 混合检索）：
- 与 memories 同库同连接（WAL 短事务安全），扩展不可用时整体降级为 no-op，
  检索层自动退回纯字面检索，功能不受影响；
- vec_meta 记录当前索引的模型与维度；两者任一变化即自动重建（旧索引作废，
  由 embed_backfill 任务回填）；
- 所有查询结果仍需业务层按记忆有效性过滤（KNN 不感知过期/删除状态）。
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3
from typing import TYPE_CHECKING

from ..core.logmask import mask

if TYPE_CHECKING:
    from .db import Database

logger = logging.getLogger(__name__)

_TABLE = "memory_vec"


class VectorStore:

    def __init__(self, db: Database) -> None:
        self._db = db
        self.available = False
        self.load_error = ""
        try:
            import sqlite_vec

            conn = self._conn
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            self.available = True
        except Exception as e:  # noqa: BLE001 — 任何加载失败都静默降级
            self.load_error = str(e)[:200]
            logger.warning("sqlite-vec 扩展不可用，语义检索降级为字面检索：%s", e)

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    # ── 元信息（vec_meta 表）──

    def _meta_get(self, key: str, default: str = "") -> str:
        try:
            row = self._conn.execute(
                "SELECT value_json FROM vec_meta WHERE key = ?", (key,)).fetchone()
            return row["value_json"] if row else default
        except Exception:
            return default

    def _meta_set(self, key: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO vec_meta(key, value_json) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
                (key, value))

    def model(self) -> str:
        return self._meta_get("model")

    def dim(self) -> int:
        try:
            return int(self._meta_get("dim", "0"))
        except ValueError:
            return 0

    def error(self) -> str:
        return self._meta_get("error")

    def set_error(self, msg: str) -> None:
        if not self.available:
            return
        with contextlib.suppress(Exception):
            # v0.17.6（B-L4）：错误文本可能内嵌服务端响应片段（或许回显
            # 用户查询原文），落库前经 logmask 脱敏（对照 job_store.fail
            # 的 mask 范式——vec_meta 与任务错误表同级隐私口径）。
            self._meta_set("error", mask(str(msg)[:200]))

    def clear_error(self) -> None:
        self.set_error("")

    # ── 表管理 ──

    def ensure_table(self, model: str, dim: int) -> tuple[bool, bool]:
        """确保 vec0 表存在且与当前模型/维度匹配；不匹配则重建（索引清零）。

        返回 (是否可用, 是否发生了重建)。调用方据 rebuilt 决定是否触发全量回填。
        """
        if not self.available or dim <= 0:
            return False, False
        try:
            need_rebuild = self.model() != model or self.dim() != dim
            if not need_rebuild:
                try:
                    self._conn.execute(f"SELECT count(*) FROM {_TABLE}").fetchone()
                except sqlite3.OperationalError:
                    need_rebuild = True  # 元信息在但表缺失（异常状态自愈）
            if need_rebuild:
                with self._db.transaction() as conn:
                    conn.execute(f"DROP TABLE IF EXISTS {_TABLE}")
                    conn.execute(
                        f"CREATE VIRTUAL TABLE {_TABLE} USING vec0("
                        f"memory_id TEXT PRIMARY KEY, "
                        f"embedding FLOAT[{dim}] distance_metric=cosine)")
                    self._meta_set("model", model)
                    self._meta_set("dim", str(dim))
                self.clear_error()
                logger.info("向量索引已重建（model=%s, dim=%d）", model, dim)
                return True, True
            return True, False
        except Exception:
            logger.exception("向量索引表创建失败")
            return False, False

    # ── 写入 ──

    def upsert(self, memory_id: str, vec: list[float]) -> bool:
        if not self.available:
            return False
        try:
            import sqlite_vec

            with self._db.transaction() as conn:
                conn.execute(
                    f"DELETE FROM {_TABLE} WHERE memory_id = ?", (memory_id,))
                conn.execute(
                    f"INSERT INTO {_TABLE}(memory_id, embedding) VALUES (?, ?)",
                    (memory_id, sqlite_vec.serialize_float32(vec)))
            return True
        except Exception:
            logger.exception("向量写入失败：%s", memory_id)
            return False

    def delete(self, memory_ids: list[str]) -> int:
        if not self.available:
            return 0
        n = 0
        try:
            with self._db.transaction() as conn:
                for mid in memory_ids:
                    cur = conn.execute(
                        f"DELETE FROM {_TABLE} WHERE memory_id = ?", (mid,))
                    n += cur.rowcount
            return n
        except Exception:
            logger.exception("向量删除失败")
            return n

    def clear(self) -> None:
        if not self.available:
            return
        try:
            with self._db.transaction() as conn:
                conn.execute(f"DELETE FROM {_TABLE}")
        except sqlite3.OperationalError:
            pass  # 表尚不存在
        except Exception:
            logger.exception("清空向量索引失败")

    def prune(self, valid_ids: set[str]) -> int:
        """删除已无对应有效记忆的向量行。"""
        if not self.available:
            return 0
        try:
            stale = [r[0] for r in self._conn.execute(
                f"SELECT memory_id FROM {_TABLE}").fetchall()
                if r[0] not in valid_ids]
            return self.delete(stale)
        except Exception:
            logger.exception("向量索引修剪失败")
            return 0

    # ── 查询 ──

    def knn(self, vec: list[float], k: int) -> list[tuple[str, float]]:
        """余弦 KNN，返回 [(memory_id, distance)]，按距离升序。

        任何失败（表缺失、维度不符等）都返回空列表——调用方自动降级字面检索。
        """
        if not self.available or not vec or k <= 0:
            return []
        try:
            import sqlite_vec

            rows = self._conn.execute(
                f"SELECT memory_id, distance FROM {_TABLE} "
                f"WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
                (sqlite_vec.serialize_float32(vec), int(k))).fetchall()
            return [(r[0], float(r[1])) for r in rows]
        except sqlite3.OperationalError:
            return []  # 表不存在/维度不符——静默降级
        except Exception as e:  # noqa: BLE001
            logger.warning("向量 KNN 查询失败：%s", e)
            return []

    def has(self, memory_id: str) -> bool:
        if not self.available:
            return False
        try:
            return self._conn.execute(
                f"SELECT 1 FROM {_TABLE} WHERE memory_id = ?",
                (memory_id,)).fetchone() is not None
        except Exception:
            return False

    def fetch_vector(self, memory_id: str) -> list[float] | None:
        """按 id 取回单个向量（图谱逐节点求近邻用）；无则 None。

        sqlite-vec 仅提供 serialize_float32（原生字节序 float32），
        反序列化用 array('f') 还原（同机序列化/反序列化，格式一致）。
        """
        if not self.available:
            return None
        try:
            import array as _array

            row = self._conn.execute(
                f"SELECT embedding FROM {_TABLE} WHERE memory_id = ?",
                (memory_id,)).fetchone()
            if not row or not row[0]:
                return None
            buf = _array.array("f")
            buf.frombytes(bytes(row[0]))
            return list(buf)
        except Exception:
            logger.debug("向量读取失败：%s", memory_id)
            return None

    def count(self) -> int:
        if not self.available:
            return 0
        try:
            return int(self._conn.execute(
                f"SELECT count(*) FROM {_TABLE}").fetchone()[0])
        except Exception:
            return 0

    def ids(self) -> set[str]:
        if not self.available:
            return set()
        try:
            return {r[0] for r in self._conn.execute(
                f"SELECT memory_id FROM {_TABLE}").fetchall()}
        except Exception:
            return set()
