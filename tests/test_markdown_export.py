"""会话 Markdown 导出验收（v0.9.0）：内容完整性、文件名安全、404。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from memora.api import create_app
from memora.services.container import Services


@pytest.fixture()
def env(tmp_path):
    """同时暴露 svc（造数据）与 client（打端点）。"""
    svc = Services(data_dir=tmp_path, db_path=tmp_path / "md.db")
    app = create_app(svc)
    with TestClient(app) as c:
        yield c, svc
    svc.close()


def _seed(svc, title: str = "奶茶回忆") -> str:
    sess = svc.session_service.create(title)
    sid = sess["id"]
    svc.session_service.add_user_message(sid, "我最喜欢喝珍珠奶茶")
    svc.session_service.add_assistant_message(sid, "记下啦，珍珠奶茶！")
    return sid


def test_export_markdown_content(env):
    _, svc = env
    sid = _seed(svc)
    md = svc.session_service.export_markdown(sid)
    assert md is not None
    assert md.startswith("# 奶茶回忆")
    assert "- 消息数：2" in md
    assert "**我**" in md and "**AI**" in md
    assert "我最喜欢喝珍珠奶茶" in md
    assert "记下啦，珍珠奶茶！" in md
    assert "由 Memora 导出" in md
    # 按时间正序：用户消息在 AI 回复之前
    assert md.index("我最喜欢喝珍珠奶茶") < md.index("记下啦，珍珠奶茶！")


def test_export_markdown_missing_session(env):
    _, svc = env
    assert svc.session_service.export_markdown("不存在") is None


def test_export_api_endpoint(env):
    from urllib.parse import unquote

    client, svc = env
    sid = _seed(svc, title="危险/文件名:测试?*")
    r = client.get(f"/api/v1/sessions/{sid}/export")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    disp = r.headers["content-disposition"]
    assert "attachment" in disp
    # RFC 5987：filename*=UTF-8''<百分号编码>（HTTP 头仅 latin-1）
    assert "filename*=UTF-8''" in disp
    name = unquote(disp.split("filename*=UTF-8''")[1].strip())
    assert name.endswith(".md") and name.startswith("memora-")
    # 文件名非法字符已剔除（Windows 下载安全）
    for ch in '\\/:*?"<>|':
        assert ch not in name
    body = r.content.decode("utf-8")
    assert "珍珠奶茶" in body


def test_export_api_404(env):
    client, _ = env
    r = client.get("/api/v1/sessions/不存在/export")
    assert r.status_code == 404
