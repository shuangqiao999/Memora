"""本地 API token 鉴权验收（v0.8.0，成熟度审查 P2.7）。

规则：
- 开发模式（无 MEMORA_DESKTOP 且非冻结）：豁免，兼容既有测试与 vite 代理；
- 桌面模式（MEMORA_DESKTOP=1）或冻结（sys.frozen）：/api/v1/* 强制
  X-Memora-Token 头；/api/v1/health 豁免（Rust 壳健康探测）；
  docs/openapi 不在 /api/v1 前缀下，天然豁免；
- 根路径 index.html 注入 window.__MEMORA_TOKEN__（mount 之前注册的路由）。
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
    s = Services(data_dir=tmp_path, db_path=tmp_path / "auth.db")
    yield s
    s.close()


@pytest.fixture()
def app(svc):
    return create_app(svc)


def _client(app) -> TestClient:
    return TestClient(app)


# ── 开发模式豁免（向后兼容锚点：既有 268 项测试全部无 token）──

def test_dev_mode_no_token_still_works(app, monkeypatch):
    monkeypatch.delenv("MEMORA_DESKTOP", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    c = _client(app)
    r = c.post("/api/v1/sessions", json={"title": "开发模式"})
    assert r.status_code == 200


# ── 桌面模式强制 ─────────────────────────────────────────────

@pytest.fixture()
def desktop_app(app, monkeypatch):
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    return app


def test_desktop_missing_token_rejected(desktop_app):
    c = _client(desktop_app)
    r = c.post("/api/v1/sessions", json={"title": "x"})
    assert r.status_code == 401
    assert "detail" in r.json()


def test_desktop_wrong_token_rejected(desktop_app):
    c = _client(desktop_app)
    r = c.get("/api/v1/sessions", headers={"X-Memora-Token": "wrong"})
    assert r.status_code == 401


def test_desktop_correct_token_allowed(desktop_app):
    c = _client(desktop_app)
    token = desktop_app.state.auth_token
    assert token  # 启动时随机生成
    r = c.post("/api/v1/sessions", json={"title": "桌面"},
               headers={"X-Memora-Token": token})
    assert r.status_code == 200
    r2 = c.get("/api/v1/sessions", headers={"X-Memora-Token": token})
    assert r2.status_code == 200


def test_desktop_health_exempt(desktop_app):
    # Rust 壳健康探测不带 token，必须豁免
    c = _client(desktop_app)
    r = c.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_desktop_docs_exempt(desktop_app):
    c = _client(desktop_app)
    assert c.get("/api/docs").status_code == 200
    assert c.get("/api/openapi.json").status_code == 200


def test_desktop_proactive_last_exempt(desktop_app):
    """v0.11.0：主动关心时间戳端点豁免鉴权（Rust 壳轮询弹托盘通知，
    只含时间戳、无用户数据，同 /health 处理）。"""
    c = _client(desktop_app)
    r = c.get("/api/v1/proactive/last")
    assert r.status_code == 200
    assert "last_at" in r.json()
    # 相邻端点仍强制鉴权（豁免不扩散）
    assert c.get("/api/v1/proactive/last ").status_code in (401, 404)


def test_proactive_last_reports_timestamp(app):
    """端点回显 proactive_last_at 设置值（未生成过为空串）。"""
    c = _client(app)
    svc = app.state.services
    assert c.get("/api/v1/proactive/last").json()["last_at"] == ""
    svc.settings.set("proactive_last_at", "2026-05-01T08:00:00")
    assert (c.get("/api/v1/proactive/last")
            .json()["last_at"] == "2026-05-01T08:00:00")


def test_frozen_mode_enforces(app, monkeypatch):
    # PyInstaller 冻结（无 MEMORA_DESKTOP）同样强制
    monkeypatch.delenv("MEMORA_DESKTOP", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    c = _client(app)
    assert c.get("/api/v1/stats").status_code == 401
    r = c.get("/api/v1/stats",
              headers={"X-Memora-Token": app.state.auth_token})
    assert r.status_code == 200


# ── token 随机性 ─────────────────────────────────────────────

def test_token_unique_per_app(svc):
    a1 = create_app(svc)
    a2 = create_app(svc)
    assert a1.state.auth_token != a2.state.auth_token
    assert len(a1.state.auth_token) >= 32


# ── index.html token 注入 ────────────────────────────────────

@pytest.fixture()
def fake_dist(tmp_path, monkeypatch):
    # create_app 在 config.project_root/apps/memora/dist 下找前端
    dist = tmp_path / "apps" / "memora" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><title>Memora</title></head>"
        "<body><div id=root></div></body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)",
                                            encoding="utf-8")
    monkeypatch.setattr(config, "project_root", tmp_path)
    return dist


def test_index_injects_token(svc, fake_dist):
    app = create_app(svc)
    c = _client(app)
    r = c.get("/")
    assert r.status_code == 200
    html = r.text
    assert f'window.__MEMORA_TOKEN__="{app.state.auth_token}"' in html
    # 注入位置在 <head> 内、正文之前
    assert html.index("__MEMORA_TOKEN__") < html.index("<body>")


def test_static_assets_served_unmodified(svc, fake_dist):
    app = create_app(svc)
    c = _client(app)
    r = c.get("/assets/app.js")
    assert r.status_code == 200
    assert r.text == "console.log(1)"  # mount 原样服务，不注入


def test_no_dist_no_index_route(svc, tmp_path, monkeypatch):
    # 前端未构建（CI 后端 job）：无 "/" 路由，API 照常
    monkeypatch.setattr(config, "project_root", tmp_path / "nonexistent")
    app = create_app(svc)
    c = _client(app)
    assert c.get("/").status_code == 404
    assert c.get("/api/v1/health").status_code == 200


# ── v0.8.1 桌面导航修复回归锚点 ──────────────────────────────
# 桌面壳在后端就绪后把主窗口导航到 http://127.0.0.1:8700/（main.rs
# spawn_backend_page_navigator）：内嵌 tauri.localhost 资产不经过
# "/" 注入路由，导航是桌面版拿到 token 的唯一路径。以下两钉住投递面。

def test_desktop_root_serves_injected_index(svc, fake_dist, monkeypatch):
    # 桌面模式（强制鉴权）下 "/" 仍返回注入 token 的页面
    # （鉴权中间件只挡 /api/v1/*，不挡前端页面投递）
    monkeypatch.setenv("MEMORA_DESKTOP", "1")
    app = create_app(svc)
    c = _client(app)
    r = c.get("/")
    assert r.status_code == 200
    assert f'window.__MEMORA_TOKEN__="{app.state.auth_token}"' in r.text


def test_index_html_direct_access_is_raw(svc, fake_dist):
    # 静态 mount 对 /index.html 原样服务（无注入）——说明桌面壳
    # 必须导航到 "/"（注入路由）而非 /index.html，否则前端拿不到 token
    app = create_app(svc)
    c = _client(app)
    r = c.get("/index.html")
    assert r.status_code == 200
    assert "__MEMORA_TOKEN__" not in r.text


# ── v0.17.1：鉴权豁免精确匹配回归（L4）─────────────────────────

def test_desktop_exempt_is_exact_not_prefix(desktop_app):
    """豁免从 startswith 前缀匹配改为精确集合：相近的新路由不再被静默
    豁免；豁免端点的尾斜杠变体归一后仍豁免。"""
    c = _client(desktop_app)
    # 精确豁免仍生效
    assert c.get("/api/v1/health").status_code == 200
    # 尾斜杠变体：鉴权层不再 401 拦截（归一后豁免）。路由层对尾斜杠
    # 变体回 404（Starlette 嵌套路由的既有行为）——非鉴权层职责。
    assert c.get("/api/v1/health/").status_code != 401
    # 相近前缀路由：中间件先行拦截（401），不再被静默放行
    assert c.get("/api/v1/health-check").status_code == 401
    assert c.get("/api/v1/proactive/latest").status_code == 401


def test_desktop_pet_whisper_state_exempt(desktop_app):
    """桌面壳轮询宠物/耳语窗状态（只含时间戳与布尔、无用户数据），同样豁免。"""
    c = _client(desktop_app)
    assert c.get("/api/v1/pet/state").status_code == 200
    assert c.get("/api/v1/whisper/state").status_code == 200
