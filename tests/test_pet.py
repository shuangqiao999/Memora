"""桌面宠物开关验收（v0.17.0）。

桌面宠物是桌面壳（Tauri）的悬浮小动物窗口：设置页开关写入
`pet_enabled`，Rust 壳轮询只读端点 `GET /pet/state` 决定宠物窗口
的创建/销毁。本文件钉住：

- 默认关闭（QQ/命令行用户不受影响）；
- 设置回环（GET/PATCH /settings 含 pet_enabled，类型校验）；
- /pet/state 端点语义（回显开关、鉴权豁免、豁免不扩散）。
"""
from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services


@pytest.fixture()
def svc(tmp_path):
    s = Services(data_dir=tmp_path, db_path=tmp_path / "pet.db")
    yield s
    s.close()


@pytest.fixture()
def app(svc):
    return create_app(svc)


def _client(app) -> TestClient:
    return TestClient(app)


# ── 默认值 ────────────────────────────────────────────────────

def test_pet_disabled_by_default(app):
    """默认关闭：不主动打扰，QQ/命令行用户无感知。"""
    c = _client(app)
    d = c.get("/api/v1/settings").json()["settings"]
    assert d["pet_enabled"] is False
    assert c.get("/api/v1/pet/state").json() == {"enabled": False}


# ── 设置回环 ──────────────────────────────────────────────────

def test_pet_settings_roundtrip(app):
    """PATCH 开启 → GET /settings 与 /pet/state 同步回显。"""
    c = _client(app)
    r = c.patch("/api/v1/settings",
                json={"settings": {"pet_enabled": True}})
    assert r.status_code == 200
    assert "pet_enabled" in r.json()["changed"]
    assert r.json()["settings"]["pet_enabled"] is True
    assert c.get("/api/v1/pet/state").json() == {"enabled": True}
    # 再关闭 → 同步回落
    c.patch("/api/v1/settings",
            json={"settings": {"pet_enabled": False}})
    assert c.get("/api/v1/pet/state").json() == {"enabled": False}


def test_pet_settings_type_validated(app):
    """非布尔值（字符串/整数）一律 400，不落库。"""
    c = _client(app)
    for bad in ("yes", 1, 0, None, ["true"]):
        r = c.patch("/api/v1/settings",
                    json={"settings": {"pet_enabled": bad}})
        assert r.status_code == 400, bad
    assert c.get("/api/v1/pet/state").json() == {"enabled": False}


def test_pet_settings_unknown_key_ignored(app):
    """白名单外键不生效（防注入任意设置）。"""
    c = _client(app)
    r = c.patch("/api/v1/settings",
                json={"settings": {"pet_enabledX": True}})
    assert r.status_code == 200
    assert r.json()["changed"] == []


# ── /pet/state 端点（Rust 壳轮询面）──────────────────────────

def test_pet_state_desktop_exempt(app, monkeypatch):
    """桌面模式（强制鉴权）下无 token 可访问——Rust 壳没有 token；
    只含一个布尔开关、无任何用户数据，同 /proactive/last 处理。"""
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    c = _client(app)
    r = c.get("/api/v1/pet/state")
    assert r.status_code == 200
    assert r.json() == {"enabled": False}
    # 相邻端点仍强制鉴权（豁免不扩散）
    assert c.get("/api/v1/sessions").status_code == 401


def test_pet_state_exempt_not_sprawling(app, monkeypatch):
    """前缀豁免只覆盖本端点：相近路径不放行。"""
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    c = _client(app)
    # 带后缀的相近路径：豁免前缀匹配不到路由 → 404（也非 200 放行）
    assert c.get("/api/v1/pet/stateX").status_code in (401, 404)


def test_pet_state_dev_mode_no_token(app, monkeypatch):
    """开发模式（vite 代理）无 token 照常可用。"""
    monkeypatch.delenv("MEMORA_DESKTOP", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    c = _client(app)
    assert c.get("/api/v1/pet/state").status_code == 200


def test_pet_state_frozen_mode_exempt(app, monkeypatch):
    """PyInstaller 冻结模式同样豁免（打包后的桌面壳没有 token）。"""
    monkeypatch.delenv("MEMORA_DESKTOP", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    c = _client(app)
    assert c.get("/api/v1/pet/state").status_code == 200
