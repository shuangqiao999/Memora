"""QQ 机器人测试：配置持久化、会话映射、分片、runner 生命周期、API 路由。

全部离线：botpy 不导入（_make_client 以替身替换）、QQ 开放平台以 monkeypatch 拦截。
"""
from __future__ import annotations

import asyncio
import json
import threading

import pytest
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


def test_run_client_binds_event_loop(tmp_path, monkeypatch):
    """v0.13 fork 适配：client.loop 是 property（未绑定且无运行中循环时抛
    RuntimeError）——_run_client 须在暴露 client 前显式绑定线程事件循环，
    否则 push/stop 线程取 loop 即崩；run() 应在已绑定循环上走
    run_until_complete 分支（与官方 1.2.1 行为一致）。"""
    s = _svc(tmp_path)
    try:
        qq_bot.save_qq_settings(tmp_path, qq_bot.QQBotSettings(
            app_id="1020300", app_secret="secret", enabled=True))
        recorded: dict = {}

        class _BindCheckClient:
            """仿 fork Client：loop 初始未绑定；run() 在绑定循环上执行。"""

            def __init__(self):
                self.loop = None  # fork 未绑定态（属性读取会抛 RuntimeError）
                self._closed = False
                self.ready = threading.Event()

            def is_closed(self):
                return self._closed

            async def close(self):
                self._closed = True

            def run(self, app_id, secret):
                recorded["loop_at_run"] = self.loop
                recorded["thread_loop"] = asyncio.get_event_loop()
                self.ready.set()

                async def main():
                    while not self._closed:
                        await asyncio.sleep(0.02)

                self.loop.run_until_complete(main())
                self.loop.close()

        client = _BindCheckClient()
        monkeypatch.setattr(qq_bot, "_make_client", lambda runner: client)
        r = qq_bot.QQBotRunner(s)
        assert r.start() is True
        assert client.ready.wait(5)
        # run() 进入时 loop 必须已绑定（非 None），且就是 bot 线程的循环
        assert recorded["loop_at_run"] is not None
        assert recorded["loop_at_run"] is recorded["thread_loop"]
        # 主线程读取 client.loop 不抛 RuntimeError
        assert r._client.loop is recorded["loop_at_run"]
        r.stop(timeout=5)
        assert not r.running
        assert client._closed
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


# ── 附件解析与图片/语音注记（v0.10.0）──

class _FakeMediaMessage:
    """带附件的消息替身（attachments 可为 dict 或对象列表）。"""

    def __init__(self, content: str = "", attachments: list | None = None,
                 group_openid: str = "GRP", user_openid: str = "USR"):
        self.id = "m-media-1"
        self.content = content
        self.attachments = attachments or []
        self.group_openid = group_openid

        class _Author:
            pass

        self.author = _Author()
        self.author.user_openid = user_openid  # type: ignore[attr-defined]
        self.sent: list = []

    async def reply(self, content=None):
        self.sent.append(content)


def _att(content_type: str, **extra) -> dict:
    base = {"content_type": content_type,
            "url": "https://multimedia.nt.qq.com.cn/download?fileid=x",
            "size": 1024, "filename": "f.bin", "asr_refer_text": ""}
    base.update(extra)
    return base


def test_extract_attachments_dict_and_object():
    """dict 与带属性对象两种形态都归一化；缺失字段给默认值。"""

    class _ObjAtt:
        content_type = "image/png"
        url = "https://x/y.png"
        size = 2048
        filename = "y.png"
        asr_refer_text = ""

    msg = _FakeMediaMessage(attachments=[_att("voice"), _ObjAtt(), None])
    atts = qq_bot.extract_attachments(msg)
    assert len(atts) == 2
    assert atts[0]["content_type"] == "voice"
    assert atts[1] == {"content_type": "image/png", "url": "https://x/y.png",
                       "size": 2048, "filename": "y.png", "asr_refer_text": "",
                       "voice_wav_url": ""}
    # 无 attachments 属性 → 空列表（旧行为不回归）
    assert qq_bot.extract_attachments(object()) == []


def _fake_vision(monkeypatch, *, desc: str = "一只猫趴在沙发上",
                 dl_ok: bool = True, dl_err: str = "") -> list:
    """替换 vision 下载/描述为替身；返回下载调用记录列表。"""
    dl_calls: list = []

    async def _dl(url, timeout=30.0):
        dl_calls.append(url)
        return (dl_ok, b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, dl_err)

    async def _desc(client, data):
        return (dl_ok, desc)

    monkeypatch.setattr(qq_bot.vision, "download_image", _dl)
    monkeypatch.setattr(qq_bot.vision, "describe_image_bytes", _desc)
    return dl_calls


async def test_media_notes_image_success(tmp_path, monkeypatch):
    s = _svc(tmp_path, "mq1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        dl_calls = _fake_vision(monkeypatch, desc="一只猫趴在沙发上")
        notes = await r._media_notes([_att("image/jpeg")])
        assert len(notes) == 1
        assert notes[0] == "[用户发送了一张图片] 一只猫趴在沙发上"
        assert len(dl_calls) == 1
    finally:
        s.close()


async def test_media_notes_image_disabled_setting(tmp_path, monkeypatch):
    """vision_enabled=False → 图片不下载不送模型，注记明示已关闭。"""
    s = _svc(tmp_path, "mq2")
    try:
        s.settings.set("vision_enabled", False)
        r = qq_bot.QQBotRunner(s)
        dl_calls = _fake_vision(monkeypatch)
        notes = await r._media_notes([_att("image/png")])
        assert "图片理解" in notes[0] and "已关闭" in notes[0]
        assert notes[0].startswith("[系统提示]")
        assert dl_calls == []  # 未触网
    finally:
        s.close()


async def test_media_notes_image_without_llm(tmp_path, monkeypatch):
    """未配置聊天模型 → 友好注记，不抛异常。"""
    s = _svc(tmp_path, "mq3")
    try:
        r = qq_bot.QQBotRunner(s)  # get_llm() → None（未配置）
        notes = await r._media_notes([_att("image/jpeg")])
        assert "尚未配置聊天模型" in notes[0]
    finally:
        s.close()


async def test_media_notes_image_download_failure(tmp_path, monkeypatch):
    s = _svc(tmp_path, "mq4")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        _fake_vision(monkeypatch, dl_ok=False, dl_err="附件下载失败（网络错误）")
        notes = await r._media_notes([_att("image/jpeg")])
        assert "附件下载失败" in notes[0]
    finally:
        s.close()


async def test_media_notes_image_size_prescreen(tmp_path, monkeypatch):
    """附件声明 size 超 8MB → 不下载直接注记（省流量）。"""
    s = _svc(tmp_path, "mq5")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        dl_calls = _fake_vision(monkeypatch)
        big = _att("image/png", size=9 * 1024 * 1024)
        notes = await r._media_notes([big])
        assert "超过 8MB" in notes[0]
        assert dl_calls == []
    finally:
        s.close()


async def test_media_notes_image_limit(tmp_path, monkeypatch):
    """一次 4 张图：只理解前 3 张，其余明示告知（防 token 失控）。"""
    s = _svc(tmp_path, "mq6")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        dl_calls = _fake_vision(monkeypatch)
        atts = [_att("image/jpeg", filename=f"{i}.jpg") for i in range(4)]
        notes = await r._media_notes(atts)
        assert len(notes) == 4
        assert "更多图片" in notes[3]
        assert len(dl_calls) == 3
    finally:
        s.close()


async def test_media_notes_voice_with_asr(tmp_path, monkeypatch):
    """本地识别不可用 → 回退平台 ASR 参考转写注入（不下载音频、不外发）。"""
    s = _svc(tmp_path, "mq7")
    try:
        _patch_local_asr(monkeypatch, available=False)  # 确定性：本地不可用
        r = qq_bot.QQBotRunner(s)
        notes = await r._media_notes(
            [_att("voice", asr_refer_text="今天心情不太好")])
        assert notes == ["[用户发送了一段语音] 平台转写：今天心情不太好"]
    finally:
        s.close()


async def test_media_notes_voice_without_asr(tmp_path):
    """平台偶发不给转写且本地识别不可用：注记为系统指令（引导 AI 自然
    请用户补文字），不是用户原话口吻——避免模型跟着语无伦次。"""
    s = _svc(tmp_path, "mq8")
    try:
        r = qq_bot.QQBotRunner(s)
        notes = await r._media_notes([_att("voice")])
        assert notes[0].startswith("[系统提示]")
        assert "收不到" in notes[0] and "用文字" in notes[0]
    finally:
        s.close()


# ── v0.11.0：语音默认走本地识别通道（本地优先，平台转写兜底）──

def _patch_local_asr(monkeypatch, *, available=True, download_ok=True,
                     text="想找人聊聊", transcribe_ok=True):
    """替换 asr 模块的可用性探测 / 下载 / 识别；返回调用记录。"""
    calls: dict = {"download": [], "transcribe": 0}

    async def _dl(url, timeout=30.0):
        calls["download"].append(url)
        if download_ok:
            return True, b"RIFFxxxxWAVE", ""
        return False, b"", "语音下载失败（网络错误）"

    def _tr(_data):
        calls["transcribe"] += 1
        return (transcribe_ok,
                text if transcribe_ok else "没有听清内容，请再说一次")

    monkeypatch.setattr(qq_bot.asr, "available", lambda: available)
    monkeypatch.setattr(qq_bot.asr, "download_audio", _dl)
    monkeypatch.setattr(qq_bot.asr, "transcribe_wav", _tr)
    return calls


async def test_media_notes_voice_local_asr_success(tmp_path, monkeypatch):
    """平台转写缺失 + 本地识别可用 → 注入本地转写文本。"""
    s = _svc(tmp_path, "mq13")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav")])
        assert notes == ["[用户发送了一段语音] 本地转写：想找人聊聊"]
        assert calls["download"] == ["https://cdn.qq.com/v.wav"]
        assert calls["transcribe"] == 1
    finally:
        s.close()


async def test_media_notes_voice_local_asr_disabled(tmp_path, monkeypatch):
    """asr_enabled=False → 不下载不识别；有平台转写则用之。"""
    s = _svc(tmp_path, "mq14")
    try:
        s.settings.set("asr_enabled", False)
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav",
                  asr_refer_text="平台说的话")])
        assert notes == ["[用户发送了一段语音] 平台转写：平台说的话"]
        assert calls["download"] == [] and calls["transcribe"] == 0
    finally:
        s.close()


async def test_media_notes_voice_local_wins_over_platform(tmp_path, monkeypatch):
    """v0.11.0：本地识别可用且成功 → 即使有平台转写也优先用本地。"""
    s = _svc(tmp_path, "mq19")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch, text="本地听到的话")
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav",
                  asr_refer_text="平台转写的内容")])
        assert notes == ["[用户发送了一段语音] 本地转写：本地听到的话"]
        assert calls["download"] == ["https://cdn.qq.com/v.wav"]
    finally:
        s.close()


async def test_media_notes_voice_download_fail_uses_platform(tmp_path, monkeypatch):
    """本地下载失败 → 回退平台转写（免费救回，不用白不用）。"""
    s = _svc(tmp_path, "mq20")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch, download_ok=False)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav",
                  asr_refer_text="平台兜底文本")])
        assert notes == ["[用户发送了一段语音] 平台转写：平台兜底文本"]
        assert calls["transcribe"] == 0
    finally:
        s.close()


async def test_media_notes_voice_transcribe_fail_uses_platform(tmp_path, monkeypatch):
    """本地识别失败 → 回退平台转写。"""
    s = _svc(tmp_path, "mq21")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch, transcribe_ok=False)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav",
                  asr_refer_text="平台救回")])
        assert notes == ["[用户发送了一段语音] 平台转写：平台救回"]
        assert calls["transcribe"] == 1
    finally:
        s.close()


async def test_media_notes_voice_local_asr_unavailable(tmp_path, monkeypatch):
    """组件/模型不可用 → 指令注记，不触网。"""
    s = _svc(tmp_path, "mq15")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch, available=False)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav")])
        assert notes[0].startswith("[系统提示]")
        assert calls["download"] == []
    finally:
        s.close()


async def test_media_notes_voice_local_asr_no_wav_url(tmp_path, monkeypatch):
    """无转写也无 WAV 链接 → 指令注记（不硬下载）。"""
    s = _svc(tmp_path, "mq16")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch)
        notes = await r._media_notes([_att("voice")])
        assert notes[0].startswith("[系统提示]")
        assert calls["download"] == []
    finally:
        s.close()


async def test_media_notes_voice_local_asr_download_fail(tmp_path, monkeypatch):
    s = _svc(tmp_path, "mq17")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch, download_ok=False)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav")])
        assert notes[0].startswith("[系统提示]")
        assert calls["transcribe"] == 0
    finally:
        s.close()


async def test_media_notes_voice_local_asr_transcribe_fail(tmp_path, monkeypatch):
    s = _svc(tmp_path, "mq18")
    try:
        r = qq_bot.QQBotRunner(s)
        calls = _patch_local_asr(monkeypatch, transcribe_ok=False)
        notes = await r._media_notes(
            [_att("voice", voice_wav_url="https://cdn.qq.com/v.wav")])
        assert notes[0].startswith("[系统提示]")
        assert calls["transcribe"] == 1
    finally:
        s.close()


def test_extract_attachments_voice_wav_url_normalized():
    """协议相对的 voice_wav_url 补 https:（QQ CDN 常见 // 开头）。"""
    att = _att("voice", voice_wav_url="//cdn.qq.com/v.wav")
    msg = _FakeMediaMessage(attachments=[att])
    out = qq_bot.extract_attachments(msg)
    assert out[0]["voice_wav_url"] == "https://cdn.qq.com/v.wav"


async def test_media_notes_video_and_file(tmp_path):
    """视频/文件明示暂不支持——绝不静默忽略。"""
    s = _svc(tmp_path, "mq9")
    try:
        r = qq_bot.QQBotRunner(s)
        notes = await r._media_notes([_att("video/mp4"), _att("file")])
        assert notes[0].startswith("[系统提示]")
        assert "视频" in notes[0] and "看不了" in notes[0]
        assert notes[1].startswith("[系统提示]")
        assert "附件" in notes[1] and "不支持" in notes[1]
    finally:
        s.close()


async def test_handle_group_message_image_only(tmp_path, monkeypatch):
    """纯图片群消息（无文字）：注记进入回复管道，标题为「图片消息」。"""
    s = _svc(tmp_path, "mq10")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        _fake_vision(monkeypatch, desc="海边日落")
        captured: dict = {}

        async def _fake_gen(session_id, content, title):
            captured["content"] = content
            captured["title"] = title
            captured["session_id"] = session_id
            return "好美的日落"

        monkeypatch.setattr(r, "_generate_reply", _fake_gen)
        msg = _FakeMediaMessage(content="", attachments=[_att("image/jpeg")])
        await r.handle_group_message(msg)
        assert captured["content"] == "[用户发送了一张图片] 海边日落"
        assert captured["title"] == "图片消息"
        assert captured["session_id"] == qq_bot.session_id_for_group("GRP")
        assert msg.sent == ["好美的日落"]
    finally:
        s.close()


async def test_handle_c2c_voice_only(tmp_path, monkeypatch):
    """纯语音私聊（无文字）：转写文本进入管道（旧行为会因空内容直接忽略）。"""
    s = _svc(tmp_path, "mq11")
    try:
        r = qq_bot.QQBotRunner(s)
        captured: dict = {}

        async def _fake_gen(session_id, content, title):
            captured["content"] = content
            captured["title"] = title
            captured["session_id"] = session_id
            return "听起来你有点累"

        monkeypatch.setattr(r, "_generate_reply", _fake_gen)
        msg = _FakeMediaMessage(
            content="", attachments=[_att("voice", asr_refer_text="想找人聊聊")])
        await r.handle_c2c_message(msg)
        assert captured["content"] == "[用户发送了一段语音] 平台转写：想找人聊聊"
        assert captured["title"] == "语音消息"
        assert captured["session_id"] == qq_bot.session_id_for_user("USR")
    finally:
        s.close()


async def test_handle_group_message_text_plus_image(tmp_path, monkeypatch):
    """图文混发：文字在前、图片注记在后，合并为一条消息。"""
    s = _svc(tmp_path, "mq12")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(s, "get_llm", lambda: object())
        _fake_vision(monkeypatch, desc="桌上有杯咖啡")
        captured: dict = {}

        async def _fake_gen(session_id, content, title):
            captured["content"] = content
            return "收到"

        monkeypatch.setattr(r, "_generate_reply", _fake_gen)
        msg = _FakeMediaMessage(content="看看这个",
                                attachments=[_att("image/png")])
        await r.handle_group_message(msg)
        assert captured["content"] == "看看这个\n[用户发送了一张图片] 桌上有杯咖啡"
    finally:
        s.close()


# ── v0.11.0：QQ 系统表情标记解析 ──

def test_render_face_markers_real_samples():
    """真实平台样本（用户实测抓到的两条）→ 可读表情名。"""
    s1 = '<faceType=1,faceId="311",ext="eyJ0ZXh0Ijoi5omTY2FsbCJ9">'
    assert qq_bot.render_face_markers(s1) == "[表情:打call]"
    s2 = '<faceType=1,faceId="14",ext="eyJ0ZXh0Ijoi5b6u56yRIn0=">'
    assert qq_bot.render_face_markers(s2) == "[表情:微笑]"  # faceId=14 官方表=微笑


def test_render_face_markers_mixed_and_multiple():
    """文字 + 多个表情混排：全部替换、文字原样保留。"""
    text = ('在吗<faceType=1,faceId="76",ext="eyJpZCI6NzZ9Pg==">'
            '哈哈<faceType=2,faceId="128514">')
    out = qq_bot.render_face_markers(text)
    assert "faceType" not in out  # 原始标记不残留
    assert out.startswith("在吗[表情")
    assert "[表情]" in out  # 解不出名字的退化为通用 [表情]


def test_render_face_markers_bad_ext_falls_back():
    """ext 非法 base64 / 非 JSON / 缺 text 字段 → 退化 [表情]，不抛异常。"""
    for ext in ("!!!bad", "eyJhIjoxfQ==", ""):
        marker = f'<faceType=1,faceId="9",ext="{ext}">' if ext \
            else '<faceType=1,faceId="9">'
        assert qq_bot.render_face_markers(marker) == "[表情]"


def test_render_face_markers_passthrough():
    """无表情标记的正文原样返回（快路径）。"""
    assert qq_bot.render_face_markers("普通消息 🙂") == "普通消息 🙂"


async def test_handle_c2c_face_marker_rendered(tmp_path, monkeypatch):
    """集成：私聊收到表情标记 → 注入对话的是可读文本而非原始标记。"""
    s = _svc(tmp_path, "face2")
    try:
        r = qq_bot.QQBotRunner(s)
        captured: dict = {}

        async def _fake_gen(session_id, content, title):
            captured["content"] = content
            return "收到"

        monkeypatch.setattr(r, "_generate_reply", _fake_gen)
        msg = _FakeMediaMessage(
            content='<faceType=1,faceId="311",ext="eyJ0ZXh0Ijoi5omTY2FsbCJ9">')
        await r.handle_c2c_message(msg)
        assert captured["content"] == "[表情:打call]"
    finally:
        s.close()


# ── v0.11.0：botpy 附件模型缺失语音字段的补丁 ──

def test_patch_botpy_voice_fields(monkeypatch):
    """botpy SDK 解析附件时丢弃 asr_refer_text/voice_wav_url → 补丁补装。

    用假 botpy.message 模块注入（CI 不装 botpy 也能跑）：模拟 SDK 只取
    content_type/url 的 _Attachments 类，验证补丁后语音字段可读且幂等。
    """
    import sys
    import types

    class _Attachments:
        def __init__(self, data):
            # 模拟真实 SDK：只取部分字段，语音字段被丢弃
            self.content_type = data.get("content_type")
            self.url = data.get("url")

    class BaseMessage:
        pass

    BaseMessage._Attachments = _Attachments  # class 体取不到函数局部名

    fake_botpy = types.ModuleType("botpy")
    fake_message = types.ModuleType("botpy.message")
    fake_message.BaseMessage = BaseMessage
    fake_botpy.message = fake_message
    monkeypatch.setitem(sys.modules, "botpy", fake_botpy)
    monkeypatch.setitem(sys.modules, "botpy.message", fake_message)

    qq_bot._patch_botpy_voice_fields()
    att = _Attachments({"content_type": "voice", "url": "u",
                        "asr_refer_text": "你好呀",
                        "voice_wav_url": "//cdn.qq.com/v.wav"})
    assert att.asr_refer_text == "你好呀"
    assert att.voice_wav_url == "//cdn.qq.com/v.wav"
    # 幂等：重复补丁不报错、不叠加包装
    qq_bot._patch_botpy_voice_fields()
    att2 = _Attachments({"voice_wav_url": "v"})
    assert att2.voice_wav_url == "v"
    assert att2.asr_refer_text == ""  # 缺失字段给空串


def test_patch_botpy_voice_fields_no_botpy(monkeypatch):
    """botpy 未安装（CI 场景）→ 静默跳过，不抛异常。"""
    import sys
    monkeypatch.setitem(sys.modules, "botpy", None)  # import botpy → ImportError
    qq_bot._patch_botpy_voice_fields()  # 不应抛异常


def test_extract_attachments_reads_patched_fields(monkeypatch):
    """补丁 + 提取联动：对象形态附件的语音字段进入归一化 dict。"""
    class _PatchedAtt:
        content_type = "voice"
        url = "https://multimedia.nt.qq.com.cn/x"
        size = 2048
        filename = "v.silk"
        asr_refer_text = "平台转写"
        voice_wav_url = "//cdn.qq.com/w.wav"

    class _Msg:
        attachments = [_PatchedAtt()]

    atts = qq_bot.extract_attachments(_Msg())
    assert atts[0]["asr_refer_text"] == "平台转写"
    assert atts[0]["voice_wav_url"] == "https://cdn.qq.com/w.wav"  # 补 https


def test_extract_attachments_prefers_inbound():
    """v0.13 fork：附件兼容视图缺语音字段 → 提取优先读 _inbound.attachments
    （InboundAttachment 原生含全字段）。"""

    class _InboundAtt:
        content_type = "voice"
        url = "https://cdn.qq.com/v"
        size = 1024
        filename = "v.silk"
        asr_refer_text = "平台转写"
        voice_wav_url = "//cdn.qq.com/w.wav"

    class _Inbound:
        attachments = [_InboundAtt()]

    class _CompatAtt:
        # fork 兼容视图（_Attachments）：无语音字段
        content_type = "voice"
        url = "https://cdn.qq.com/v"
        size = 1024
        filename = "v.silk"

    class _Msg:
        _inbound = _Inbound()
        attachments = [_CompatAtt()]  # 回退源（不完整）

    atts = qq_bot.extract_attachments(_Msg())
    # 优先读 _inbound：语音字段完整，而非取自不完整的兼容视图
    assert atts[0]["asr_refer_text"] == "平台转写"
    assert atts[0]["voice_wav_url"] == "https://cdn.qq.com/w.wav"


def test_extract_attachments_inbound_none_falls_back():
    """_inbound 为 None（fork raw payload 路径）→ 回退 message.attachments
    （兼容视图 + 语音补丁兜底）。"""

    class _Att:
        content_type = "voice"
        url = "https://x"
        size = 1
        filename = "v"
        asr_refer_text = "原始转写"
        voice_wav_url = ""

    class _Msg:
        _inbound = None
        attachments = [_Att()]

    atts = qq_bot.extract_attachments(_Msg())
    assert atts[0]["asr_refer_text"] == "原始转写"


def test_extract_attachments_inbound_none_fields_safe():
    """fork InboundAttachment 的 Optional 字段为 None → 归一为空串/0，
    绝不产生字符串 "None"。"""

    class _InboundAtt:
        content_type = None
        url = None
        size = None
        filename = None
        asr_refer_text = None
        voice_wav_url = None

    class _Inbound:
        attachments = [_InboundAtt()]

    class _Msg:
        _inbound = _Inbound()
        attachments = []

    atts = qq_bot.extract_attachments(_Msg())
    assert atts[0]["content_type"] == ""
    assert atts[0]["asr_refer_text"] == ""  # None → 空串，而非 "None"
    assert atts[0]["voice_wav_url"] == ""
    assert atts[0]["size"] == 0


async def test_media_notes_no_disk_persistence(tmp_path, monkeypatch):
    """隐私回归：QQ 图片/语音处理不得把附件写盘——下载与理解/识别
    全程内存字节流，处理完即丢弃，数据目录不应出现任何新文件。"""
    s = _svc(tmp_path, "np1")
    try:
        monkeypatch.setattr(s, "get_llm", lambda: object())
        _fake_vision(monkeypatch, desc="一只猫")
        _patch_local_asr(monkeypatch)
        r = qq_bot.QQBotRunner(s)
        before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
        notes = await r._media_notes(
            [_att("image/png"),
             _att("voice", voice_wav_url="https://cdn.qq.com/v.wav")])
        after = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
        assert len(notes) == 2  # 两条都走了成功路径
        assert "本地转写" in notes[1]
        assert after == before, f"处理附件时产生了落盘文件：{after - before}"
    finally:
        s.close()


async def test_voice_note_frees_audio_memory(tmp_path, monkeypatch):
    """内存回归：_voice_note 处理完语音附件字节后不驻留任何引用。

    模拟较大音频（512KB）与识别侧瞬时副本，连续 15 次后 tracemalloc
    current 应回到基线（下载字节只活在方法内，注记仅保留文字）。
    """
    import gc
    import tracemalloc

    s = _svc(tmp_path, "memv")
    try:
        big = b"RIFF" + b"\x00" * (512 * 1024)

        async def _dl(url, timeout=30.0):
            return True, big, ""

        def _tr(data):
            _tmp = bytes(data)  # 模拟识别侧瞬时副本
            return True, f"转写{len(_tmp)}字"

        monkeypatch.setattr(qq_bot.asr, "available", lambda: True)
        monkeypatch.setattr(qq_bot.asr, "download_audio", _dl)
        monkeypatch.setattr(qq_bot.asr, "transcribe_wav", _tr)
        r = qq_bot.QQBotRunner(s)
        att = _att("voice", voice_wav_url="https://cdn.qq.com/v.wav")
        note = await r._voice_note(att)  # 预热一次
        assert note.startswith("[用户发送了一段语音]")
        gc.collect()
        tracemalloc.start()
        base = tracemalloc.get_traced_memory()[0]
        try:
            for _ in range(15):
                note = await r._voice_note(att)
            gc.collect()
            cur = tracemalloc.get_traced_memory()[0]
        finally:
            tracemalloc.stop()
        assert cur - base < 64 * 1024, f"语音内存未释放：残留 {cur - base} 字节"
    finally:
        s.close()


# ── v0.11.0：主动推送目标存储与 QQBotRunner.push_message ──

def test_push_targets_roundtrip(tmp_path):
    """记录/读取会话 → openid 映射；无变化不重复写。"""
    sid = qq_bot.session_id_for_user("USR1")
    assert qq_bot.load_push_targets(tmp_path) == {}
    qq_bot.remember_push_target(tmp_path, sid, "user", "USR1")
    loaded = qq_bot.load_push_targets(tmp_path)
    assert loaded[sid] == {"kind": "user", "openid": "USR1"}
    # 相同内容再写一次 → 结果一致（幂等）
    qq_bot.remember_push_target(tmp_path, sid, "user", "USR1")
    assert qq_bot.load_push_targets(tmp_path) == loaded
    # 群目标
    gsid = qq_bot.session_id_for_group("GRP1")
    qq_bot.remember_push_target(tmp_path, gsid, "group", "GRP1")
    loaded = qq_bot.load_push_targets(tmp_path)
    assert loaded[gsid] == {"kind": "group", "openid": "GRP1"}
    assert loaded[sid]["openid"] == "USR1"  # 不互相覆盖


def test_push_targets_corrupt_file(tmp_path):
    """配置文件损坏 → 返回空映射不抛异常。"""
    (tmp_path / "memora_config.json").write_text("{坏文件", encoding="utf-8")
    assert qq_bot.load_push_targets(tmp_path) == {}


class _PushFakeAPI:
    """client.api 替身（fork 发送方法挂 BotAPI；post_c2c_message 原生
    支持 is_wakeup 参数——v0.13 召回通道走它，不再用裸 Route 透传）。"""

    def __init__(self, owner: _PushFakeClient):
        self._owner = owner

    async def post_group_message(self, group_openid=None, content=None, **kw):
        self._owner.sent.append(("group", content))

    async def post_c2c_message(self, openid=None, content=None,
                               is_wakeup=None, **kw):
        owner = self._owner
        if is_wakeup and owner.wakeup_fails:
            raise RuntimeError("召回通道不可用（平台政策）")
        owner.sent.append(("user", content))
        owner.c2c_calls.append(
            {"openid": openid, "content": content, "is_wakeup": is_wakeup})


class _PushFakeClient:
    """push_message 用的机器人替身：记录发出的消息分片。

    结构与 fork 的 Client 一致：发送方法挂 .api（BotAPI），C2C 召回
    通道走 post_c2c_message(is_wakeup=True)（v0.13 起不再用裸 Route
    透传）；wakeup_fails=True 模拟召回通道被平台拒绝。
    """

    def __init__(self, wakeup_fails: bool = False):
        self.loop = object()
        self.sent: list[tuple[str, str]] = []
        self.wakeup_fails = wakeup_fails
        self.c2c_calls: list[dict] = []
        self.api = _PushFakeAPI(self)

    def is_closed(self):
        return False


def _patch_rtc(monkeypatch, client):
    """拦截 run_coroutine_threadsafe：直接驱动协程并记录。"""
    async def _drive(coro):
        await coro
    monkeypatch.setattr(
        qq_bot.asyncio, "run_coroutine_threadsafe",
        lambda coro, loop: _DoneFuture(_drive(coro)))


class _DoneFuture:
    """run_coroutine_threadsafe 返回值替身（.result() 立即完成）。"""

    def __init__(self, coro):
        self._coro = coro

    def result(self, timeout=None):
        try:
            self._coro.send(None)
        except StopIteration:
            pass
        else:  # pragma: no cover - 协程不应挂起
            self._coro.close()
            raise AssertionError("协程不应挂起")

    def cancel(self):
        # v0.17.5：_send_chunk 失败路径会取消 future；替身协程已跑完，
        # 无事可做（真实 future 语义：未开始执行的协程被干净回收）
        pass


def test_push_message_offline_returns_false(tmp_path):
    s = _svc(tmp_path, "push1")
    try:
        r = qq_bot.QQBotRunner(s)  # _client 为 None
        assert r.push_message(qq_bot.session_id_for_user("USR"), "你好") is False
    finally:
        s.close()


def test_push_message_no_target_returns_false(tmp_path):
    s = _svc(tmp_path, "push2")
    try:
        r = qq_bot.QQBotRunner(s)
        r._client = _PushFakeClient()
        # 未记录过推送目标 → False
        assert r.push_message("qqc_unknown", "你好") is False
        assert r._client.sent == []
    finally:
        s.close()


def test_push_message_c2c_success(tmp_path, monkeypatch):
    sid = qq_bot.session_id_for_user("USR9")
    qq_bot.remember_push_target(tmp_path, sid, "user", "USR9")
    s = _svc(tmp_path, "push3")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "最近还好吗？") is True
        assert client.sent == [("user", "最近还好吗？")]
    finally:
        s.close()


def test_push_message_group_success(tmp_path, monkeypatch):
    gsid = qq_bot.session_id_for_group("GRP9")
    qq_bot.remember_push_target(tmp_path, gsid, "group", "GRP9")
    s = _svc(tmp_path, "push4")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(gsid, "大家晚上好") is True
        assert client.sent == [("group", "大家晚上好")]
    finally:
        s.close()


def test_push_message_platform_reject_returns_false(tmp_path, monkeypatch):
    """平台拒绝（能力未开通/频控）→ False 不抛异常。"""
    sid = qq_bot.session_id_for_user("USR9")
    qq_bot.remember_push_target(tmp_path, sid, "user", "USR9")
    s = _svc(tmp_path, "push5")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient(wakeup_fails=True)

        async def _reject(**kw):
            raise RuntimeError("40005 无权限")

        client.api.post_c2c_message = _reject  # type: ignore[method-assign]
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "在吗") is False
    finally:
        s.close()


def test_push_message_empty_text_returns_false(tmp_path):
    s = _svc(tmp_path, "push6")
    try:
        r = qq_bot.QQBotRunner(s)
        assert r.push_message("qqc_x", "   ") is False
    finally:
        s.close()


# ── v0.12.1：推送结果落审计（成功/失败 + 平台错误码）──

def _push_events(svc: Services, event_type: str) -> list[dict]:
    return svc.audit.list_events(limit=50, event_type=event_type)


def test_push_success_writes_audit(tmp_path, monkeypatch):
    """推送成功 → 审计 qq.push.sent，detail 含目标类型与脱敏 openid。"""
    sid = qq_bot.session_id_for_user("USR8")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENID88888888")
    s = _svc(tmp_path, "audit1")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "在忙吗？") is True
        evs = _push_events(s, "qq.push.sent")
        assert len(evs) == 1
        ev = evs[0]
        assert ev["object_id"] == sid
        assert ev["detail"]["kind"] == "user"
        # openid 脱敏：只留前 8 位
        assert ev["detail"]["openid"].startswith("OPENID88")
        assert "OPENID88888888" not in json.dumps(ev, ensure_ascii=False)
        assert ev["label"] == "QQ 主动推送成功"
        assert ev["detail"].get("via") == "wakeup"
    finally:
        s.close()


def test_push_platform_reject_writes_audit(tmp_path, monkeypatch):
    """平台拒绝 → 审计 qq.push.failed，含错误描述与异常类型。"""
    sid = qq_bot.session_id_for_user("USR7")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENID77777777")
    s = _svc(tmp_path, "audit2")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient(wakeup_fails=True)

        async def _reject(**kw):
            raise RuntimeError("40054013 用户未开启主动消息接收")

        client.api.post_c2c_message = _reject  # type: ignore[method-assign]
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "在吗") is False
        failed = _push_events(s, "qq.push.failed")
        assert len(failed) == 1
        detail = failed[0]["detail"]
        assert "40054013" in detail["reason"]
        assert detail["error_type"] == "RuntimeError"
        assert detail["via"] == "normal"
        assert _push_events(s, "qq.push.sent") == []
    finally:
        s.close()


def test_push_offline_writes_audit(tmp_path):
    """机器人不在线 → 审计 qq.push.failed，reason 说明原因。"""
    s = _svc(tmp_path, "audit3")
    try:
        r = qq_bot.QQBotRunner(s)  # _client 为 None
        assert r.push_message("qqc_any", "你好") is False
        failed = _push_events(s, "qq.push.failed")
        assert len(failed) == 1
        assert failed[0]["detail"]["reason"] == "机器人不在线"
    finally:
        s.close()


def test_push_no_target_writes_audit(tmp_path):
    """无推送目标 → 审计 qq.push.failed，不抛异常。"""
    s = _svc(tmp_path, "audit4")
    try:
        r = qq_bot.QQBotRunner(s)
        r._client = _PushFakeClient()
        assert r.push_message("qqc_unknown", "你好") is False
        failed = _push_events(s, "qq.push.failed")
        assert len(failed) == 1
        assert failed[0]["detail"]["reason"] == "无推送目标"
    finally:
        s.close()


def test_push_empty_text_no_audit(tmp_path):
    """空文本直接返回，不产生审计事件。"""
    s = _svc(tmp_path, "audit5")
    try:
        r = qq_bot.QQBotRunner(s)
        assert r.push_message("qqc_x", "  ") is False
        assert _push_events(s, "qq.push.sent") == []
        assert _push_events(s, "qq.push.failed") == []
    finally:
        s.close()


def test_push_c2c_wakeup_channel_payload(tmp_path, monkeypatch):
    """C2C 推送默认走官方召回通道：post_c2c_message 以 is_wakeup=True 调用
    （v0.13 fork 原生参数，不再裸 Route 透传）。"""
    sid = qq_bot.session_id_for_user("USR6")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENID66666666")
    s = _svc(tmp_path, "wakeup1")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "好久不见") is True
        assert client.sent == [("user", "好久不见")]
        # 走召回通道：恰好一次 is_wakeup=True 调用
        wakeup_calls = [c for c in client.c2c_calls if c["is_wakeup"]]
        assert len(wakeup_calls) == 1
        assert wakeup_calls[0]["openid"] == "OPENID66666666"
        assert wakeup_calls[0]["content"] == "好久不见"
        # 召回成功 → 未降级普通通道（避免重复发送）
        assert len(client.c2c_calls) == 1
    finally:
        s.close()


def test_push_c2c_wakeup_failure_falls_back_to_normal(tmp_path, monkeypatch):
    """召回通道被拒 → 降级普通推送（v0.12.1 通道策略）。"""
    sid = qq_bot.session_id_for_user("USR5")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENID55555555")
    s = _svc(tmp_path, "wakeup2")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient(wakeup_fails=True)
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "在吗") is True
        # 仅普通通道发出：召回通道（is_wakeup=True）被拒，未发出任何内容
        assert client.sent == [("user", "在吗")]
        assert all(not c["is_wakeup"] for c in client.c2c_calls)
        evs = _push_events(s, "qq.push.sent")
        assert len(evs) == 1
        assert evs[0]["detail"]["via"] == "normal"
    finally:
        s.close()


def test_push_c2c_both_channels_fail(tmp_path, monkeypatch):
    """召回与普通通道均被拒 → False，审计记最后通道错误。"""
    sid = qq_bot.session_id_for_user("USR4")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENID44444444")
    s = _svc(tmp_path, "wakeup3")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient(wakeup_fails=True)

        async def _reject(**kw):
            raise RuntimeError("40054013 用户拒收")

        client.api.post_c2c_message = _reject  # type: ignore[method-assign]
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "在吗") is False
        assert client.sent == []
        failed = _push_events(s, "qq.push.failed")
        assert len(failed) == 1
        assert "40054013" in failed[0]["detail"]["reason"]
        assert failed[0]["detail"]["via"] == "normal"
    finally:
        s.close()


def test_push_group_never_uses_wakeup(tmp_path, monkeypatch):
    """群聊推送不走召回通道（is_wakeup 为 C2C 专属能力）。"""
    gsid = qq_bot.session_id_for_group("GRP6")
    qq_bot.remember_push_target(tmp_path, gsid, "group", "GRP6")
    s = _svc(tmp_path, "wakeup4")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(gsid, "大家晚上好") is True
        assert client.sent == [("group", "大家晚上好")]
        # 群聊根本不调 post_c2c_message（is_wakeup 为 C2C 专属能力）
        assert client.c2c_calls == []
        evs = _push_events(s, "qq.push.sent")
        assert evs[0]["detail"]["via"] == "normal"
    finally:
        s.close()


# ── v0.17.5（M-6）：按会话分锁并发、代际守卫、future 取消、部分发送审计 ──

class _DistinctC2CMessage:
    """可指定 openid 与消息 id 的私聊消息替身（并发/串行测试用）。"""

    def __init__(self, mid: str, user_openid: str):
        self.id = mid
        self.content = "你好"
        self.attachments = []
        author_type = type("_A", (), {"user_openid": user_openid})
        self.author = author_type()
        self.sent: list = []

    async def reply(self, content=None):
        self.sent.append(content)


async def test_respond_parallel_across_sessions(tmp_path, monkeypatch):
    """M-6 核心：不同会话的回复并发生成（不再全局串行排队）。"""
    s = _svc(tmp_path, "par1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)
        active = 0
        max_active = 0

        async def _gen(session_id, content, title):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)  # 模拟模型生成耗时：重叠窗口
            active -= 1
            return "好"

        monkeypatch.setattr(r, "_generate_reply", _gen)
        m1 = _DistinctC2CMessage("p1", "USR-A")
        m2 = _DistinctC2CMessage("p2", "USR-B")  # 不同用户 → 不同会话
        await asyncio.gather(r.handle_c2c_message(m1),
                             r.handle_c2c_message(m2))
        assert max_active == 2, "不同会话应并发生成"
        assert m1.sent == ["好"] and m2.sent == ["好"]
    finally:
        s.close()


async def test_respond_serial_within_session(tmp_path, monkeypatch):
    """M-6：同一会话严格串行（上下文不交错），两条消息都正常回复。"""
    s = _svc(tmp_path, "par2")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)
        active = 0
        max_active = 0

        async def _gen(session_id, content, title):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            active -= 1
            return f"回:{content}"

        monkeypatch.setattr(r, "_generate_reply", _gen)
        m1 = _DistinctC2CMessage("s1", "USR-SAME")
        m2 = _DistinctC2CMessage("s2", "USR-SAME")  # 同用户 → 同会话
        await asyncio.gather(r.handle_c2c_message(m1),
                             r.handle_c2c_message(m2))
        assert max_active == 1, "同会话不应并发生成"
        assert sorted(m1.sent + m2.sent) == ["回:你好", "回:你好"]
    finally:
        s.close()


async def test_respond_drops_reply_after_restart(tmp_path, monkeypatch):
    """M-6 代际守卫：生成途中机器人被重启 → 旧实例的回复放弃发送。"""
    s = _svc(tmp_path, "gen1")
    try:
        r = qq_bot.QQBotRunner(s)
        monkeypatch.setattr(qq_bot, "_CHUNK_INTERVAL", 0)

        async def _gen(session_id, content, title):
            r._generation += 1  # 模拟生成期间发生重启（start/stop 递增）
            return "迟到的回复"

        monkeypatch.setattr(r, "_generate_reply", _gen)
        msg = _DistinctC2CMessage("g1", "USR-G")
        await r.handle_c2c_message(msg)
        assert msg.sent == [], "重启后旧实例不应再发消息"
    finally:
        s.close()


def test_session_lock_table_evicts_idle():
    """M-6：锁表达容量上限时淘汰空闲锁；使用中的锁绝不淘汰。"""
    runner = qq_bot.QQBotRunner(services=None)

    async def _run():
        busy = runner._session_lock("busy")
        await busy.acquire()  # 占住：淘汰扫描必须跳过它
        for i in range(qq_bot._SESSION_LOCK_LIMIT):
            runner._session_lock(f"s{i}")
        fresh = runner._session_lock("new")  # 触发表顶淘汰
        assert len(runner._session_locks) <= qq_bot._SESSION_LOCK_LIMIT
        assert runner._session_locks["busy"] is busy
        assert busy.locked()
        assert fresh is not busy

    asyncio.run(_run())


def test_send_chunk_cancels_future_on_timeout(tmp_path, monkeypatch):
    """M-6：发送 future 超时/失败即取消——协程不悬死在（可能已关闭的）循环里。"""
    s = _svc(tmp_path, "cxl1")
    try:
        r = qq_bot.QQBotRunner(s)
        cancelled: list = []

        class _Fut:
            def result(self, timeout=None):
                raise TimeoutError("bot 循环无响应")

            def cancel(self):
                cancelled.append(True)

        def _fake_rtc(coro, loop):
            coro.close()  # 替身未驱动协程：显式关闭防 never-awaited 告警
            return _Fut()

        monkeypatch.setattr(qq_bot.asyncio, "run_coroutine_threadsafe",
                            _fake_rtc)
        client = _PushFakeClient()
        with pytest.raises(TimeoutError):
            r._send_chunk(client, object(), "user", "OID1", "hi", False)
        assert cancelled == [True]
    finally:
        s.close()


def test_push_partial_failure_audits_sent_chunks(tmp_path, monkeypatch):
    """M-6：多分片推送中途失败 → 审计记录已发出分片数（半截消息可对账）。"""
    sid = qq_bot.session_id_for_user("USR-PART")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENIDPARTY")
    s = _svc(tmp_path, "part1")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        calls = {"n": 0}
        orig = client.api.post_c2c_message

        async def _fail_second(**kw):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("平台频控")
            await orig(**kw)

        client.api.post_c2c_message = _fail_second  # type: ignore[method-assign]
        r._client = client
        _patch_rtc(monkeypatch, client)
        # 3000 字 → 2 分片：第 1 片成功、第 2 片失败 → 不切通道重发
        assert r.push_message(sid, "x" * 3000) is False
        assert len(client.sent) == 1
        failed = _push_events(s, "qq.push.failed")
        assert len(failed) == 1
        assert failed[0]["detail"]["sent_chunks"] == 1
        assert "频控" in failed[0]["detail"]["reason"]
    finally:
        s.close()


def test_push_full_success_audit_has_no_sent_chunks(tmp_path, monkeypatch):
    """全部发出的成功推送 → 审计不带 sent_chunks 字段（无部分发送语义）。"""
    sid = qq_bot.session_id_for_user("USR-OK")
    qq_bot.remember_push_target(tmp_path, sid, "user", "OPENIDOK00")
    s = _svc(tmp_path, "part2")
    try:
        r = qq_bot.QQBotRunner(s)
        client = _PushFakeClient()
        r._client = client
        _patch_rtc(monkeypatch, client)
        assert r.push_message(sid, "你好") is True
        sent = _push_events(s, "qq.push.sent")
        assert len(sent) == 1
        assert "sent_chunks" not in sent[0]["detail"]
    finally:
        s.close()
