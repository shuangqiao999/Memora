"""v0.8.0 维护特性验收：jobs 定期清理 / 加密状态暴露 / health 扩展。

背景（成熟度审查 P1）：
- jobs 表只增不减 → purge_finished 清理 done>30天 / dead>90天；
- 加密失败此前静默降级明文（只写日志）→ get_status() 暴露给 UI；
- health 端点附带加密状态（Rust 壳只读 app/version，向后兼容）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.core import crypto
from memora.services.container import Services
from memora.storage.db import Database
from memora.storage.job_store import JobStore


def _old_iso(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).isoformat(
        timespec="seconds")


def _seed_job(conn, jid: str, status: str, updated: str) -> None:
    conn.execute(
        "INSERT INTO jobs (id, kind, payload_json, status, created_at, "
        "updated_at) VALUES (?, 'extract', '{}', ?, ?, ?)",
        (jid, status, updated, updated))


# ── jobs 定期清理 ──────────────────────────────────────────────

def test_purge_finished_removes_only_old_done_and_dead(tmp_path):
    db = Database(tmp_path / "j.db")
    js = JobStore(db)
    with db.conn as conn:
        _seed_job(conn, "old_done", "done", _old_iso(40))     # >30天 → 删
        _seed_job(conn, "old_dead", "dead", _old_iso(100))    # >90天 → 删
        _seed_job(conn, "recent_done", "done", _old_iso(5))   # 保留
        _seed_job(conn, "mid_dead", "dead", _old_iso(40))     # <90天 → 保留
        _seed_job(conn, "old_pending", "pending", _old_iso(200))  # 永不删
        _seed_job(conn, "old_running", "running", _old_iso(200))  # 永不删
    n = js.purge_finished()
    assert n == 2
    ids = {r["id"] for r in db.conn.execute("SELECT id FROM jobs")}
    assert ids == {"recent_done", "mid_dead", "old_pending", "old_running"}
    db.close()


def test_purge_finished_idempotent_and_empty(tmp_path):
    db = Database(tmp_path / "j2.db")
    js = JobStore(db)
    assert js.purge_finished() == 0          # 空库
    with db.conn as conn:
        _seed_job(conn, "d1", "done", _old_iso(60))
    assert js.purge_finished() == 1
    assert js.purge_finished() == 0          # 再跑无可删（幂等）
    db.close()


# ── 加密状态暴露 ───────────────────────────────────────────────

@pytest.fixture()
def crypto_state(tmp_path, monkeypatch):
    """隔离 crypto 模块级状态（全局单例，测试间必须重置/恢复）。"""
    monkeypatch.setattr(crypto, "_key", None)
    monkeypatch.setattr(crypto, "_key_path", None)
    monkeypatch.setattr(crypto, "_degraded", "")
    monkeypatch.setattr(crypto, "_warned", False)
    yield
    # monkeypatch 自动恢复原值


def test_crypto_status_encrypted_and_roundtrip(crypto_state, tmp_path):
    crypto.init(tmp_path)
    st = crypto.get_status()
    assert st["encrypted"] is True
    assert st["reason"] == ""
    enc = crypto.encrypt("你好")
    assert enc.startswith("enc:v1:")
    assert crypto.decrypt(enc) == "你好"
    # 状态在加解密后依然正常
    assert crypto.get_status()["encrypted"] is True


def test_crypto_status_degraded_when_key_unreadable(crypto_state, tmp_path):
    # 密钥路径指向一个目录：read_text 必失败 → 密钥不可用
    bad = tmp_path / "secret.key"
    bad.mkdir()
    crypto.init(tmp_path)  # 先正常 init
    crypto._key_path = bad  # 故意破坏（fixture 会恢复模块状态）
    crypto._key = None
    st = crypto.get_status()
    assert st["encrypted"] is False
    assert "密钥" in st["reason"]
    # 降级期间 encrypt 直通明文（不崩溃）
    assert crypto.encrypt("x") == "x"


def test_crypto_status_degraded_on_write_failure(crypto_state, tmp_path,
                                                 monkeypatch):
    crypto.init(tmp_path)
    assert crypto.get_status()["encrypted"] is True  # 先加载真实密钥

    class BrokenAESGCM:
        def __init__(self, key):
            pass

        def encrypt(self, nonce, data, aad):
            raise RuntimeError("模拟加密硬件故障")

    monkeypatch.setattr(crypto, "AESGCM", BrokenAESGCM)
    out = crypto.encrypt("敏感内容")
    assert out == "敏感内容"  # 降级明文，不抛异常
    st = crypto.get_status()
    assert st["encrypted"] is False
    assert "明文" in st["reason"]


# ── health 端点扩展 ────────────────────────────────────────────

@pytest.fixture()
def client(tmp_path):
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "m.db")
    app = create_app(svc)
    with TestClient(app) as c:
        yield c
    svc.close()


def test_health_carries_encryption_status(client):
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    data = r.json()
    # Rust 壳依赖的字段原样保留（向后兼容锚点）
    assert data["app"] == "Memora"
    assert data["version"]
    assert data["status"] == "ok"
    # v0.8.0 新增：加密状态（测试环境密钥可用 → True）
    assert data["encrypted"] is True
    assert data["encryption_note"] == ""


def test_concurrent_first_key_fetch_yields_single_key(crypto_state, tmp_path):
    """v0.17.1 竞态回归：多线程同时首次取密钥只能产生一把密钥。

    此前无锁时两个线程可同时发现密钥文件缺失、各自生成不同密钥并落盘，
    后写覆盖先写——先写入的密文将永远无法解密（静默数据丢失）。主循环与
    QQ 机器人线程正是这种并发场景（_get_key 的 _key_lock 双重检查修复）。
    """
    import threading

    crypto.init(tmp_path)
    results: list = []
    barrier = threading.Barrier(8)

    def _worker():
        barrier.wait()  # 最大化竞争窗口：8 线程同时进入 _get_key
        results.append(crypto._get_key())

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    keys = [k for k in results if k is not None]
    assert keys, "密钥应全部生成成功"
    assert all(k is keys[0] for k in keys)
    assert (tmp_path / "secret.key").exists()
