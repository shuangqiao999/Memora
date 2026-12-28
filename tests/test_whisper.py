"""全局快捷键耳语验收（v0.17.0）。

耳语 = 桌面壳全局快捷键（Ctrl+Alt+M）唤起的速记小窗：消息发给最近
活跃的桌面会话，AI 回复内联流式显示。本文件钉住后端配合面：

- whisper_enabled 设置（默认开、回环、类型校验、白名单）；
- GET /whisper/state：Rust 壳轮询面（鉴权豁免、读后即清语义）；
- POST /whisper/done：耳语页打点面（需鉴权、打点后 state 非零）；
- GET /whisper：token 注入路由（与 "/" 同机制）。
"""
from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.config import config
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "whisper.db")
    yield s
    s.close()


@pytest.fixture()
def app(svc):
    return create_app(svc)


def _client(app) -> TestClient:
    return TestClient(app)


# ── 设置：默认开 / 回环 / 校验 ────────────────────────────────

def test_whisper_enabled_by_default(app):
    """默认开启：被动功能（用户按快捷键才出现），不主动打扰。"""
    c = _client(app)
    d = c.get("/api/v1/settings").json()["settings"]
    assert d["whisper_enabled"] is True
    assert c.get("/api/v1/whisper/state").json()["enabled"] is True


def test_whisper_settings_roundtrip(app):
    c = _client(app)
    r = c.patch("/api/v1/settings",
                json={"settings": {"whisper_enabled": False}})
    assert r.status_code == 200
    assert "whisper_enabled" in r.json()["changed"]
    assert c.get("/api/v1/whisper/state").json()["enabled"] is False
    c.patch("/api/v1/settings",
            json={"settings": {"whisper_enabled": True}})
    assert c.get("/api/v1/whisper/state").json()["enabled"] is True


def test_whisper_settings_type_validated(app):
    c = _client(app)
    for bad in ("yes", 1, None):
        r = c.patch("/api/v1/settings",
                    json={"settings": {"whisper_enabled": bad}})
        assert r.status_code == 400, bad
    assert c.get("/api/v1/whisper/state").json()["enabled"] is True


# ── /whisper/state：Rust 壳轮询面 ────────────────────────────

def test_whisper_state_desktop_exempt(app, monkeypatch):
    """桌面模式无 token 可访问（Rust 壳没有 token；只含开关与时间戳，
    无用户数据，同 /proactive/last 处理）。"""
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    c = _client(app)
    r = c.get("/api/v1/whisper/state")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is True
    assert body["sent_at"] == 0.0
    # 相邻端点仍强制鉴权（豁免不扩散）
    assert c.get("/api/v1/sessions").status_code == 401


def test_whisper_state_done_requires_auth(app, monkeypatch):
    """/whisper/done 是写端点：桌面模式必须带 token（耳语页由后端
    承载、携带注入 token，天然满足）。"""
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    c = _client(app)
    assert c.post("/api/v1/whisper/done").status_code == 401
    r = c.post("/api/v1/whisper/done",
               headers={"X-Memora-Token": app.state.auth_token})
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_whisper_state_read_and_clear(app):
    """打点 → 轮询读到非零 sent_at → 读后即清（回到 0）。"""
    c = _client(app)
    assert c.get("/api/v1/whisper/state").json()["sent_at"] == 0.0
    c.post("/api/v1/whisper/done")
    first = c.get("/api/v1/whisper/state").json()
    assert first["sent_at"] > 0.0
    # 读后即清：第二次轮询回到 0（Rust 壳单一消费者语义）
    assert c.get("/api/v1/whisper/state").json()["sent_at"] == 0.0


def test_whisper_state_dev_and_frozen_exempt(app, monkeypatch):
    """开发模式与冻结模式均豁免（开发 vite 代理 / 打包桌面壳都无 token）。"""
    monkeypatch.delenv("MEMORA_DESKTOP", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert _client(app).get("/api/v1/whisper/state").status_code == 200
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert _client(app).get("/api/v1/whisper/state").status_code == 200


# ── /whisper 页面路由（token 注入）──────────────────────────

@pytest.fixture()
def fake_dist(tmp_path, monkeypatch):
    # create_app 在 config.project_root/apps/memora/dist 下找前端
    dist = tmp_path / "apps" / "memora" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><title>Memora</title></head>"
        "<body><div id=root></div></body></html>", encoding="utf-8")
    (dist / "whisper.html").write_text(
        "<!doctype html><html><head><title>耳语</title></head>"
        "<body><div id=whisper></div></body></html>", encoding="utf-8")
    monkeypatch.setattr(config, "project_root", tmp_path)
    return dist


def test_whisper_route_injects_token(svc, fake_dist):
    """GET /whisper 与 "/" 同机制：head 内注入 window.__MEMORA_TOKEN__。"""
    app = create_app(svc)
    c = _client(app)
    r = c.get("/whisper")
    assert r.status_code == 200
    html = r.text
    assert f'window.__MEMORA_TOKEN__="{app.state.auth_token}"' in html
    assert "耳语" in html
    # 注入位置在 <head> 内、正文之前
    assert html.index("__MEMORA_TOKEN__") < html.index("<body>")


def test_whisper_route_missing_when_no_dist(svc, fake_dist, monkeypatch,
                                            tmp_path):
    """前端未构建（无 whisper.html）：/whisper 路由不注册 → 404，
    其余路由与 API 照常（CI 后端 job 场景）。"""
    (tmp_path / "apps" / "memora" / "dist" / "whisper.html").unlink()
    monkeypatch.setattr(config, "project_root", tmp_path)
    app = create_app(svc)
    c = _client(app)
    assert c.get("/whisper").status_code == 404
    assert c.get("/").status_code == 200
    assert c.get("/api/v1/health").status_code == 200
