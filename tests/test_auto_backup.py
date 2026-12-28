"""定时自动备份验收（v0.16.0）：备份生成/保留策略/清单删除/
清空联动/调度语义/配置与 API 回环。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.api.routes import _SETTINGS_KEYS
from memora.services import backup_service
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "bk.db")
    yield s
    s.close()


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def _write_dummy(d, name: str, content: str = "{}"):
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(content, encoding="utf-8")
    return p


# ── 默认值与配置 ────────────────────────────────────────────

def test_defaults_seeded(svc):
    assert svc.settings.get("auto_backup_enabled") is False
    assert svc.settings.get("auto_backup_interval_hours") == 24
    assert svc.settings.get("auto_backup_keep") == 7


def test_interval_and_keep_clamped(svc):
    svc.settings.set("auto_backup_interval_hours", 0)
    assert backup_service._interval_hours(svc) == 24    # 非法 → 默认
    svc.settings.set("auto_backup_interval_hours", 99999)
    assert backup_service._interval_hours(svc) == 720   # 上限截断（30 天）
    svc.settings.set("auto_backup_keep", 0)
    assert backup_service._keep_count(svc) == 1
    svc.settings.set("auto_backup_keep", 999)
    assert backup_service._keep_count(svc) == 50
    svc.settings.set("auto_backup_keep", "x")
    assert backup_service._keep_count(svc) == 7         # 不可解析 → 默认


# ── 备份生成 ────────────────────────────────────────────────

def test_run_backup_creates_valid_file(svc):
    s = svc.sessions.create_session("备份测试")
    svc.sessions.add_message(s["id"], "user", "记得给我备份")
    info = backup_service.run_backup(svc)
    path = svc.data_dir / "backups" / info["file"]
    assert path.is_file()
    assert info["size"] == path.stat().st_size
    text = path.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["app"] == "Memora" and data["privacy_notice"]
    assert "记得给我备份" in text           # 消息以明文入备份（与手动导出一致）
    # 时间戳刷新 + 审计记录
    datetime.fromisoformat(str(svc.settings.get("auto_backup_last_at")))
    evs = svc.audit.list_events(10, 0, "data.backup")
    assert evs and evs[0]["detail"]["file"] == info["file"]


def test_run_backup_same_second_collision(svc, monkeypatch):
    class _FakeDT:
        @staticmethod
        def now():
            return datetime(2026, 1, 1, 12, 0, 0)

        fromtimestamp = staticmethod(datetime.fromtimestamp)
        fromisoformat = staticmethod(datetime.fromisoformat)

    monkeypatch.setattr(backup_service, "datetime", _FakeDT)
    a = backup_service.run_backup(svc)
    b = backup_service.run_backup(svc)
    assert a["file"] == "memora-backup-20260101-120000.json"
    assert b["file"] == "memora-backup-20260101-120000-2.json"  # 同秒加后缀
    assert len(backup_service.list_backups(svc)) == 2


# ── 保留策略 ────────────────────────────────────────────────

def test_retention_prunes_old(svc):
    svc.settings.set("auto_backup_keep", 3)
    d = svc.data_dir / "backups"
    now = datetime.now()
    old_names = []
    for days_ago in (5, 4, 3):
        n = f"memora-backup-{now - timedelta(days=days_ago):%Y%m%d-%H%M%S}.json"
        _write_dummy(d, n)
        old_names.append(n)
    info = backup_service.run_backup(svc)   # 当前时间 → 最新一份
    remaining = sorted(p.name for p in d.iterdir())
    assert len(remaining) == 3              # 3+1=4 份只留 3
    assert info["removed"] == 1
    assert old_names[0] not in remaining    # 最旧被清理
    assert info["file"] in remaining


# ── 清单与删除 ──────────────────────────────────────────────

def test_list_backups_sorted_with_meta(svc):
    d = svc.data_dir / "backups"
    _write_dummy(d, "memora-backup-20260101-000001.json", '{"a": 1}')
    _write_dummy(d, "memora-backup-20260102-000002.json", '{"a": 22}')
    out = backup_service.list_backups(svc)
    assert [b["name"] for b in out] == [
        "memora-backup-20260102-000002.json",
        "memora-backup-20260101-000001.json",
    ]                                        # 新→旧（文件名含时间戳）
    assert out[0]["size"] == len(b'{"a": 22}')
    datetime.fromisoformat(out[0]["created_at"])
    _write_dummy(d, "evil.json")             # 非备份名不入清单
    assert len(backup_service.list_backups(svc)) == 2


def test_delete_backup_validates_name(svc):
    d = svc.data_dir / "backups"
    good = "memora-backup-20260101-000001.json"
    _write_dummy(d, good)
    assert backup_service.delete_backup(svc, "../evil.json") is False
    assert backup_service.delete_backup(svc, "C:\\Windows\\evil.json") is False
    assert backup_service.delete_backup(svc, "evil.json") is False
    assert backup_service.delete_backup(svc, good + ".bak") is False
    assert (d / good).is_file()              # 非法名一律不删
    assert backup_service.delete_backup(
        svc, "memora-backup-20260109-000009.json") is False  # 不存在
    assert backup_service.delete_backup(svc, good) is True
    assert not (d / good).exists()


def test_clear_backups(svc):
    d = svc.data_dir / "backups"
    for i in range(3):
        _write_dummy(d, f"memora-backup-2026010{i}-00000{i}.json")
    _write_dummy(d, "keep-me.txt")
    assert backup_service.clear_backups(svc) == 3
    assert [p.name for p in d.iterdir()] == ["keep-me.txt"]


# ── 调度语义 ────────────────────────────────────────────────

def test_maybe_backup_disabled_by_default(svc):
    assert backup_service.maybe_backup(svc) is False
    assert not (svc.data_dir / "backups").exists()


def test_maybe_backup_first_run_when_enabled(svc):
    svc.settings.set("auto_backup_enabled", True)
    assert backup_service.maybe_backup(svc) is True   # 从未备份 → 立即
    assert len(backup_service.list_backups(svc)) == 1
    assert svc.settings.get("auto_backup_last_at")


def test_maybe_backup_respects_interval(svc):
    svc.settings.set("auto_backup_enabled", True)
    backup_service.run_backup(svc)                    # last_at = 现在
    assert backup_service.maybe_backup(svc) is False  # 间隔未到
    old = (datetime.now() - timedelta(hours=25)).isoformat(timespec="seconds")
    svc.settings.set("auto_backup_last_at", old)
    assert backup_service.maybe_backup(svc) is True   # 超过 24h → 触发
    assert len(backup_service.list_backups(svc)) == 2


def test_maybe_backup_corrupt_timestamp_backs_up(svc):
    svc.settings.set("auto_backup_enabled", True)
    svc.settings.set("auto_backup_last_at", "not-a-date")
    assert backup_service.maybe_backup(svc) is True   # 时间戳损坏 → 视为从未备份


# ── 清空联动 ────────────────────────────────────────────────

def test_wipe_user_data_clears_backups(svc):
    backup_service.run_backup(svc)
    _write_dummy(svc.data_dir / "backups",
                 "memora-backup-20260101-000001.json")
    counts = svc.wipe_user_data()
    assert counts["backups"] == 2
    assert backup_service.list_backups(svc) == []


# ── 配置与 API ──────────────────────────────────────────────

def test_api_settings_patch_backup_keys(svc, client):
    r = client.patch("/api/v1/settings", json={"settings": {
        "auto_backup_enabled": True,
        "auto_backup_interval_hours": 6,
        "auto_backup_keep": 3,
    }})
    assert r.status_code == 200
    assert {"auto_backup_enabled", "auto_backup_interval_hours",
            "auto_backup_keep"} <= set(r.json()["changed"])
    got = client.get("/api/v1/settings").json()["settings"]
    assert got["auto_backup_enabled"] is True
    assert got["auto_backup_interval_hours"] == 6
    bad = client.patch("/api/v1/settings",
                       json={"settings": {"auto_backup_keep": "x"}})
    assert bad.status_code == 400            # 类型校验


def test_backup_settings_in_import_whitelist(svc):
    assert {"auto_backup_enabled", "auto_backup_interval_hours",
            "auto_backup_keep"} <= set(_SETTINGS_KEYS)
    svc.import_all({"app": "Memora", "settings": {
        "auto_backup_enabled": True, "auto_backup_keep": 5,
        "auto_backup_last_at": "2020-01-01T00:00:00"}},
        settings_keys=_SETTINGS_KEYS)
    assert svc.settings.get("auto_backup_enabled") is True
    assert svc.settings.get("auto_backup_keep") == 5
    # 内部状态键（last_at）不在白名单 → 不随备份导入
    assert not str(svc.settings.get("auto_backup_last_at", "")).startswith("2020")


def test_api_backup_create_list_delete(svc, client):
    r = client.post("/api/v1/data/backup")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and backup_service.is_backup_name(body["file"])
    lst = client.get("/api/v1/data/backups").json()["backups"]
    assert [b["name"] for b in lst] == [body["file"]]
    d = client.delete(f"/api/v1/data/backups/{body['file']}")
    assert d.status_code == 200 and d.json()["ok"]
    assert client.get("/api/v1/data/backups").json()["backups"] == []
    evs = svc.audit.list_events(10, 0, "data.backup.deleted")
    assert evs and evs[0]["detail"]["file"] == body["file"]


def test_api_backup_delete_bad_requests(client):
    assert client.delete("/api/v1/data/backups/evil.json").status_code == 400
    miss = client.delete(
        "/api/v1/data/backups/memora-backup-20260101-000001.json")
    assert miss.status_code == 404


def test_api_restore_from_backup(svc, client):
    s = svc.sessions.create_session("恢复测试")
    svc.sessions.add_message(s["id"], "user", "备份里说的话")
    file = client.post("/api/v1/data/backup").json()["file"]
    svc.sessions.wipe_all()                   # 清空本机 → 恢复应合并导入
    assert svc.sessions.list_sessions(limit=10, persona_id=None) == []
    r = client.post(f"/api/v1/data/backups/{file}/restore")
    assert r.status_code == 200
    report = r.json()["report"]
    assert report["sessions"]["imported"] == 1
    msgs = svc.sessions.get_messages(s["id"])
    assert any("备份里说的话" in str(m.get("content")) for m in msgs)


def test_api_restore_errors(client, svc):
    assert client.post("/api/v1/data/backups/evil.json/restore").status_code == 400
    miss = client.post(
        "/api/v1/data/backups/memora-backup-20260101-000001.json/restore")
    assert miss.status_code == 404
    _write_dummy(svc.data_dir / "backups",
                 "memora-backup-20260101-000001.json", "{ broken")
    bad = client.post(
        "/api/v1/data/backups/memora-backup-20260101-000001.json/restore")
    assert bad.status_code == 400             # 损坏文件 → 400
