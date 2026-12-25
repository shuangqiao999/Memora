"""QQ 机器人测试：配置持久化、会话映射、分片、runner 生命周期、API 路由。

全部离线：botpy 不导入（_make_client 以替身替换）、QQ 开放平台以 monkeypatch 拦截。
"""
from __future__ import annotations

import asyncio
import threading

from fastapi.testclient import TestClient

from memora.api import create_app
from memora.bot import qq_bot
from memora.core import providers
from memora.services.container import Services


def _svc(tmp_path, name: str = "qq") -> Services:
    return Services(data_dir=tmp_path, db_path=tmp_path / f"{name}.db")


# ── 配置持久化 ──

def test_qq_settings_roundtrip(tmp_path):
    s = qq_bot.QQBotSettings(app_id="1020300", app_secret="sec", enabled=True)
    qq_bot.save_qq_settings(tmp_path, s)
    assert qq_bot.load_qq_settings(tmp_path) == s
    assert s.is_configured()


def test_qq_settings_coexists_with_other_keys(tmp_path):
    """合并写入：不覆盖聊天模型 / embedding 等其他配置键。"""
    providers.save_llm_settings(
        tmp_path, providers.LLMSettings(provider="deepseek",
                                         base_url="https://api.example.com/v1",
                                         api_key="k", model="deepseek-chat"))
    qq_bot.save_qq_settings(
        tmp_path, qq_bot.QQBotSettings(app_id="x", enabled=True))
    chat = providers.load_llm_settings(tmp_path)
    assert chat.model == "deepseek-chat"
    assert qq_bot.load_qq_settings(tmp_path).app_id == "x"
    # 未写入过 qq_bot 键时返回空配置
    qq_bot.save_qq_settings(tmp_path, qq_bot.QQBotSettings())
    raw = providers._load_raw(tmp_path)
    assert raw["qq_bot"]["enabled"] is False
    assert chat.model == providers.load_llm_settings(tmp_path).model


def test_qq_settings_missing_file(tmp_path):
    s = qq_bot.load_qq_settings(tmp_path / "nonexistent")
    assert s == qq_bot.QQBotSettings()
    assert not s.is_configured()


# ── 会话映射与分片 ──

def test_qq_session_mapping_deterministic():
    a = qq_bot.session_id_for_group("GROUP-1")
    assert a == qq_bot.session_id_for_group("GROUP-1")  # 确定性
    assert a != qq_bot.session_id_for_group("GROUP-2")
    assert a.startswith("qqg_") and len(a) == 20
    u = qq_bot.session_id_for_user("USER-1")
    assert u.startswith("qqc_") and len(u) == 20
    assert u != qq_bot.session_id_for_user("USER-2")
    assert u != a


def test_qq_split_chunks():
    assert qq_bot.split_chunks("") == []
    assert qq_bot.split_chunks("   ") == []
    assert qq_bot.split_chunks("  你好  ") == ["你好"]
    assert qq_bot.split_chunks("abc", 10) == ["abc"]
    # 无换行 → 硬切
    hard = "x" * 250
    chunks = qq_bot.split_chunks(hard, 100)
    assert [len(c) for c in chunks] == [100, 100, 50]
    assert "".join(chunks) == hard
    # 有换行 → 优先在换行处断开，内容不丢
    text = "\n".join(f"line{i}" for i in range(200))
    chunks = qq_bot.split_chunks(text, 100)
    assert all(len(c) <= 100 for c in chunks)
    joined = "\n".join(chunks)
    for i in range(200):
        assert f"line{i}" in joined


def test_ensure_session(tmp_path):
    s = _svc(tmp_path)
    try:
        a = s.sessions.ensure_session("qqc_abc", "你好")
        assert a["id"] == "qqc_abc" and a["title"] == "你好"
        # 已存在 → 原样返回，不覆盖标题
        b = s.sessions.ensure_session("qqc_abc", "另一个标题")
        assert b["id"] == "qqc_abc" and b["title"] == "你好"
        assert s.sessions.get_session("qqc_abc") is not None
    finally:
        s.close()


# ── 凭据校验（拦截 httpx）──

def _patch_httpx(monkeypatch, resp):
    """把 httpx.AsyncClient 替换为返回指定响应的上下文管理器替身。"""
    import httpx

    class _Ctx:
        async def __aenter__(self):
            return resp

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: _Ctx())


async def test_verify_credentials_ok(monkeypatch):
    class _Resp:
        status_code = 200
        text = ""

        async def post(self, url, json=None):
            assert "getAppAccessToken" in url
            assert json == {"appId": "id", "appSecret": "sec"}
            return self

        def json(self):
            return {"access_token": "t", "expires_in": 7200}

    _patch_httpx(monkeypatch, _Resp())
    ok, msg = await qq_bot.verify_credentials("id", "sec")
    assert ok and "有效" in msg


async def test_verify_credentials_bad_secret(monkeypatch):
    class _Resp:
        status_code = 400
        text = '{"code":100002,"message":"app secret invalid"}'

        async def post(self, url, json=None):
            return self

        def json(self):
            return {"code": 100002}

    _patch_httpx(monkeypatch, _Resp())
    ok, msg = await qq_bot.verify_credentials("id", "bad")
    assert not ok and "400" in msg


# ── Runner 生命周期 ──

class _FakeClient:
    """仿 botpy.Client：run() 阻塞直至 close() 被调用。"""

    def __init__(self):
        self.loop = None
        self._closed = False
        self.ready = threading.Event()

    def is_closed(self):
        return self._closed

    async def close(self):
        self._closed = True

    def run(self, app_id, secret):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop

        async def main():
            self.ready.set()
            while not self._closed:
                await asyncio.sleep(0.05)

        try:
            loop.run_until_complete(main())
        finally:
            loop.close()


def test_runner_start_stop(tmp_path, monkeypatch):
    s = _svc(tmp_path)
    try:
        qq_bot.save_qq_settings(tmp_path, qq_bot.QQBotSettings(
            app_id="1020300", app_secret="secret", enabled=True))
        fake = _FakeClient()
        monkeypatch.setattr(qq_bot, "_make_client", lambda runner: fake)
        r = qq_bot.QQBotRunner(s)
        assert r.start() is True
        assert fake.ready.wait(5)
        assert r.running
        assert r.status()["last_error"] == ""
        r.stop(timeout=5)
        assert not r.running
        assert fake._closed
        # 幂等：重复 stop 不报错
        r.stop(timeout=1)
    finally:
        s.close()


def test_runner_disabled_and_missing_credentials(tmp_path):
    s = _svc(tmp_path)
    try:
        r = qq_bot.QQBotRunner(s)
        # 未启用 → 不启动
        qq_bot.save_qq_settings(
            tmp_path, qq_bot.QQBotSettings(enabled=False))
        assert r.start() is False
        assert not r.running
        # 启用但凭据不全 → 不启动，提示填写
        qq_bot.save_qq_settings(
            tmp_path, qq_bot.QQBotSettings(enabled=True))
        assert r.start() is False
        assert "尚未填写" in r.last_error
        assert not r.running
    finally:
        s.close()


def test_runner_restart_replaces_instance(tmp_path, monkeypatch):
    s = _svc(tmp_path)
    try:
        qq_bot.save_qq_settings(tmp_path, qq_bot.QQBotSettings(
            app_id="1020300", app_secret="secret", enabled=True))
        fake1, fake2 = _FakeClient(), _FakeClient()
        clients = iter([fake1, fake2])
        monkeypatch.setattr(qq_bot, "_make_client", lambda runner: next(clients))
        r = qq_bot.QQBotRunner(s)
        assert r.start() is True
        assert fake1.ready.wait(5)
        # 再次 start → 停旧起新
        assert r.start() is True
        assert fake2.ready.wait(5)
        assert fake1._closed
        r.stop(timeout=5)
        assert not r.running
        assert fake2._closed
    finally:
        s.close()


# ── 消息处理与回复聚合 ──

class _FakeGroupMessage:
    id = "m1"
    content = "  大家好  "
    group_openid = "GRP"

    def __init__(self):
        self.sent = []

    async def reply(self, content=None):
        self.sent.append(content)


class _FakeC2CMessage:
    id = "c1"
    content = "hi"

    class _Author:
        user_openid = "USR"

    author = _Author()

    def __init__(self):
        self.sent = []

    async def reply(self, content=None):
        self.sent.append(content)


async def test_handle_group_message(tmp_path, monkeypatch):
    s = _svc(tmp_path)
    try:
        r = qq_bot.QQBotRunner(s)

        async def _fake_gen(session_id, content, title):
            assert session_id == qq_bot.session_id_for_group("GRP")
            assert content == "大家好"  # 已去空白
            assert title == "大家好"
            return "收到~"

        monkeypatch.setattr(r, "_generate_reply", _fake_gen)
        msg = _FakeGroupMessage()
        await r.handle_group_message(msg)
        assert msg.sent == ["收到~"]
        # 平台重发同一事件（同 id）→ 只处理一次
        msg2 = _FakeGroupMessage()
        await r.handle_group_message(msg2)
        assert msg2.sent == []
    finally:
        s.close()


async def test_handle_c2c_long_reply_chunked(tmp_path, monkeypatch):
    s = _svc(tmp_path)
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)  # 测试免等待

        async def _fake_gen(session_id, content, title):
            assert session_id == qq_bot.session_id_for_user("USR")
            return "y" * 3200

        monkeypatch.setattr(r, "_generate_reply", _fake_gen)
        msg = _FakeC2CMessage()
        await r.handle_c2c_message(msg)
        assert len(msg.sent) == 3
        assert all(len(c) <= 1500 for c in msg.sent)
        assert "".join(msg.sent) == "y" * 3200
    finally:
        s.close()


async def test_handle_message_generation_failure_fallback(tmp_path, monkeypatch):
    s = _svc(tmp_path)
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)

        async def _boom(session_id, content, title):
            raise RuntimeError("模型炸了")

        monkeypatch.setattr(r, "_generate_reply", _boom)
        msg = _FakeGroupMessage()
        await r.handle_group_message(msg)
        assert len(msg.sent) == 1
        assert "状况" in msg.sent[0]  # 兜底文案
    finally:
        s.close()


async def test_generate_reply_without_llm(tmp_path):
    """未配置模型 → orchestrator 发 notice → 兜底为提示文案；会话/消息已落库。"""
    s = _svc(tmp_path)
    try:
        r = qq_bot.QQBotRunner(s)
        text = await r._generate_reply("qqc_test123", "你好", "你好")
        assert text  # notice 文案非空
        assert s.sessions.get_session("qqc_test123") is not None
        msgs = s.sessions.get_messages("qqc_test123")
        assert any(m["role"] == "user" and m["content"] == "你好"
                   for m in msgs)
    finally:
        s.close()


# ── API 路由 ──

def test_api_qq_config_crud(tmp_path, monkeypatch):
    s = _svc(tmp_path, "qq-api")
    app = create_app(s)
    c = TestClient(app)  # 不进入上下文：不启动 worker / bot
    try:
        # 初始：未配置、无 runner（lifespan 未运行）
        r = c.get("/api/v1/config/qq")
        assert r.status_code == 200
        d = r.json()
        assert d["configured"] is False and d["enabled"] is False
        assert d["running"] is False and d["last_error"] == ""
        # 保存
        r = c.post("/api/v1/config/qq", json={
            "app_id": "1020300", "app_secret": "secret-value",
            "enabled": True})
        assert r.status_code == 200
        assert r.json()["configured"] is True
        d = c.get("/api/v1/config/qq").json()
        assert d["app_secret"] == "****alue"  # 掩码：**** + 后四位
        assert d["enabled"] is True
        # 回传掩码 → 保留原密钥
        r = c.post("/api/v1/config/qq", json={
            "app_id": "1020300", "app_secret": d["app_secret"],
            "enabled": False})
        assert r.status_code == 200
        saved = qq_bot.load_qq_settings(tmp_path)
        assert saved.app_secret == "secret-value"
        assert saved.enabled is False
        # 测试端点：缺凭据 → ok=False；有凭据 → 走校验（替身）
        r = c.post("/api/v1/config/qq/test", json={"app_id": "", "app_secret": ""})
        assert r.json()["ok"] is False

        async def _fake_verify(app_id, app_secret):
            assert app_id == "1020300" and app_secret == "secret-value"
            return True, "凭据有效"

        monkeypatch.setattr(qq_bot, "verify_credentials", _fake_verify)
        r = c.post("/api/v1/config/qq/test", json={
            "app_id": "1020300", "app_secret": "secret-value"})
        assert r.json() == {"ok": True, "message": "凭据有效"}
        # 掩码密钥回退到已存密钥
        r = c.post("/api/v1/config/qq/test", json={
            "app_id": "", "app_secret": "****alue"})
        assert r.json()["ok"] is True
    finally:
        s.close()
