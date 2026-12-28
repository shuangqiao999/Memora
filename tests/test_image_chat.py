"""桌面端图片理解验收（v0.10.0）：orchestrator 图片事件、消息落库、
设置开关、路由接线。全部离线：模型调用以替身 LLMClient 验证。"""
from __future__ import annotations

import base64

from memora.core.llm_client import LLMError
from memora.services.container import Services

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")


def _svc(tmp_path, name: str = "img") -> Services:
    return Services(data_dir=tmp_path, db_path=tmp_path / f"{name}.db")


class _FakeVisionClient:
    """LLMClient 替身：chat 返回固定图片描述（或抛错）；
    chat_stream 供主编排回复生成使用（逐块吐出描述文本）。"""

    def __init__(self, reply: str = "画面里有一杯热咖啡",
                 raise_error: LLMError | None = None):
        self.reply = reply
        self.raise_error = raise_error
        self.calls: list[dict] = []

    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown") -> str:
        self.calls.append(messages)
        if self.raise_error is not None:
            raise self.raise_error
        return self.reply

    async def chat_stream(self, messages, temperature=0.7, max_tokens=2048, scene="unknown"):
        yield self.reply


async def _drain(agen) -> list[dict]:
    return [ev async for ev in agen]


# ── orchestrator 图片管道 ──

async def test_orchestrator_image_event_and_message(tmp_path, monkeypatch):
    """图片 → image 事件携带描述；描述注入用户消息落库（原图不保存）。"""
    s = _svc(tmp_path, "io1")
    try:
        client = _FakeVisionClient(reply="画面里有一杯热咖啡")
        monkeypatch.setattr(s, "get_llm", lambda: client)
        events = await _drain(
            s.orchestrator.chat("", "", image=DATA_URL))
        kinds = [e["event"] for e in events]
        assert "image" in kinds and "delta" in kinds and "done" in kinds
        img_ev = next(e for e in events if e["event"] == "image")
        assert img_ev["data"]["description"] == "画面里有一杯热咖啡"
        # 落库的用户消息 = 图片注记（无文字时）
        meta = next(e for e in events if e["event"] == "meta")
        sid = meta["data"]["session_id"]
        users = [m for m in s.sessions.get_messages(sid)
                 if m["role"] == "user"]
        assert len(users) == 1
        assert users[0]["content"] == "[用户发送了一张图片] 画面里有一杯热咖啡"
        # 描述确实送进了 vision 消息构造（image_url 部件）
        content = client.calls[0][0]["content"]
        assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    finally:
        s.close()


async def test_orchestrator_image_with_text(tmp_path, monkeypatch):
    """图文同时发送：文字 + 注记合并落库，顺序为文字在前。"""
    s = _svc(tmp_path, "io2")
    try:
        client = _FakeVisionClient(reply="海边日落")
        monkeypatch.setattr(s, "get_llm", lambda: client)
        events = await _drain(
            s.orchestrator.chat("", "帮我看看", image=DATA_URL))
        meta = next(e for e in events if e["event"] == "meta")
        sid = meta["data"]["session_id"]
        users = [m for m in s.sessions.get_messages(sid)
                 if m["role"] == "user"]
        assert users[0]["content"] == "帮我看看\n[用户发送了一张图片] 海边日落"
    finally:
        s.close()


async def test_orchestrator_image_disabled_setting(tmp_path, monkeypatch):
    """vision_enabled=False → 不发 image 事件、不落注记，文字照常回复。"""
    s = _svc(tmp_path, "io3")
    try:
        s.settings.set("vision_enabled", False)
        monkeypatch.setattr(s, "get_llm",
                            lambda: _FakeVisionClient(raise_error=None))
        events = await _drain(
            s.orchestrator.chat("", "你好", image=DATA_URL))
        kinds = [e["event"] for e in events]
        assert "image" not in kinds
        notice = next(e for e in events if e["event"] == "notice")
        assert notice["data"]["code"] == "vision_disabled"
        meta = next(e for e in events if e["event"] == "meta")
        sid = meta["data"]["session_id"]
        users = [m for m in s.sessions.get_messages(sid)
                 if m["role"] == "user"]
        assert users[0]["content"] == "你好"  # 无注记
    finally:
        s.close()


async def test_orchestrator_image_invalid_no_text(tmp_path, monkeypatch):
    """非法图片 + 无文字 → error 事件终止（不产生空回复）。"""
    s = _svc(tmp_path, "io4")
    try:
        monkeypatch.setattr(s, "get_llm", lambda: _FakeVisionClient())
        events = await _drain(
            s.orchestrator.chat("", "", image="data:image/png,not-base64!!"))
        kinds = [e["event"] for e in events]
        assert "error" in kinds and "delta" not in kinds
    finally:
        s.close()


async def test_orchestrator_image_llm_failure_with_text(tmp_path, monkeypatch):
    """模型读图失败但有文字 → notice 提示 + 文字照常回复（软失败）。"""
    s = _svc(tmp_path, "io5")
    try:
        monkeypatch.setattr(s, "get_llm",
                            lambda: _FakeVisionClient(
                                raise_error=LLMError("vision unsupported")))
        events = await _drain(
            s.orchestrator.chat("", "今天好累", image=DATA_URL))
        kinds = [e["event"] for e in events]
        assert "notice" in kinds and "delta" in kinds
        notice = next(e for e in events if e["event"] == "notice")
        assert notice["data"]["code"] == "image_understand_failed"
        meta = next(e for e in events if e["event"] == "meta")
        sid = meta["data"]["session_id"]
        users = [m for m in s.sessions.get_messages(sid)
                 if m["role"] == "user"]
        assert users[0]["content"] == "今天好累"  # 注记未并入
    finally:
        s.close()


async def test_orchestrator_image_without_llm(tmp_path):
    """未配置模型：图片发 llm_not_configured notice；文字回复也走未配置提示。"""
    s = _svc(tmp_path, "io6")
    try:
        events = await _drain(s.orchestrator.chat("", "在吗", image=DATA_URL))
        kinds = [e["event"] for e in events]
        assert "image" not in kinds
        codes = [e["data"].get("code") for e in events
                 if e["event"] == "notice"]
        assert "llm_not_configured" in codes
        assert "done" in kinds
    finally:
        s.close()


async def test_orchestrator_image_ignored_in_regenerate(tmp_path, monkeypatch):
    """重新生成模式忽略 image 字段（沿用原提问，不重复理解图片）。"""
    s = _svc(tmp_path, "io7")
    try:
        client = _FakeVisionClient()
        monkeypatch.setattr(s, "get_llm", lambda: client)
        first = await _drain(s.orchestrator.chat("", "你好"))
        sid = next(e for e in first if e["event"] == "meta")["data"]["session_id"]
        msgs = s.sessions.get_messages(sid)
        assistant_id = [m for m in msgs if m["role"] == "assistant"][-1]["message_id"]
        second = await _drain(
            s.orchestrator.chat(sid, "", regenerate_message_id=assistant_id,
                                image=DATA_URL))
        kinds = [e["event"] for e in second]
        assert "image" not in kinds
        assert client.calls == []  # 未触达模型读图
    finally:
        s.close()


# ── 路由接线 ──

def test_chat_stream_route_image(client, monkeypatch):
    """POST /chat/stream 带 image → SSE 流含 image 事件与描述。"""
    svc = client.app.state.services
    monkeypatch.setattr(svc, "get_llm",
                        lambda: _FakeVisionClient(reply="一只小狗"))
    with client.stream("POST", "/api/v1/chat/stream",
                       json={"message": "", "image": DATA_URL}) as r:
        assert r.status_code == 200
        body = "".join(r.iter_text())
    assert "event: image" in body
    assert "一只小狗" in body


def test_chat_stream_route_image_empty_rejected(client):
    """无文字且无图片 → 400（原校验不回归）。"""
    r = client.post("/api/v1/chat/stream", json={"message": ""})
    assert r.status_code == 400


def test_settings_include_vision_enabled(client):
    """新设置键 vision_enabled：默认开、可改、GET 回显。"""
    d = client.get("/api/v1/settings").json()["settings"]
    assert d["vision_enabled"] is True
    r = client.patch("/api/v1/settings",
                     json={"settings": {"vision_enabled": False}})
    assert r.status_code == 200
    assert r.json()["settings"]["vision_enabled"] is False
    assert "vision_enabled" in r.json()["changed"]


def test_settings_vision_enabled_type_check(client):
    """类型校验：vision_enabled 传字符串 → 400。"""
    r = client.patch("/api/v1/settings",
                     json={"settings": {"vision_enabled": "yes"}})
    assert r.status_code == 400
