"""图片理解验收（v0.10.0）：魔数嗅探、大小校验、data URL 解析、附件下载、模型描述。

全部离线：模型调用以替身 LLMClient 验证消息构造；下载以 httpx 替身验证
流式读取与上限中断，不发起任何网络请求。
"""
from __future__ import annotations

import base64

import pytest

from memora.core import vision
from memora.core.llm_client import LLMError

# 各格式魔数 + 填充字节（足够通过大小与嗅探校验）
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 64


class _FakeClient:
    """LLMClient 替身：记录收到的消息，返回固定描述（或按配置抛错/空响应）。"""

    def __init__(self, reply: str = "一只猫趴在沙发上晒太阳",
                 raise_error: LLMError | None = None):
        self.reply = reply
        self.raise_error = raise_error
        self.messages: list[dict] = []

    async def chat(self, messages, temperature=0.7, max_tokens=2048, scene="unknown") -> str:
        self.messages.append(messages)
        if self.raise_error is not None:
            raise self.raise_error
        return self.reply


# ── 魔数嗅探 ──

@pytest.mark.parametrize(("data", "mime"), [
    (PNG, "image/png"),
    (JPEG, "image/jpeg"),
    (GIF, "image/gif"),
    (WEBP, "image/webp"),
    (b"", ""),
    (b"not an image at all", ""),
    (b"<svg></svg>", ""),  # SVG 不在白名单（脚本内容，拒绝）
])
def test_sniff_mime(data: bytes, mime: str):
    assert vision.sniff_mime(data) == mime


# ── 校验 ──

def test_validate_image_ok():
    ok, mime, err = vision.validate_image(PNG)
    assert ok is True and mime == "image/png" and err == ""


def test_validate_image_empty():
    ok, _mime, err = vision.validate_image(b"")
    assert ok is False and "为空" in err


def test_validate_image_too_large(monkeypatch):
    # 缩小上限避免测试分配 8MB 内存
    monkeypatch.setattr(vision, "MAX_IMAGE_BYTES", 16)
    ok, _mime, err = vision.validate_image(PNG)
    assert ok is False and "过大" in err


def test_validate_image_unknown_format():
    ok, _mime, err = vision.validate_image(b"\x00\x01\x02\x03 junk")
    assert ok is False and "无法识别" in err


# ── data URL 解析 ──

def test_parse_data_url_with_prefix():
    b64 = base64.b64encode(PNG).decode("ascii")
    ok, data, mime = vision.parse_data_url(f"data:image/png;base64,{b64}")
    assert ok is True and data == PNG and mime == "image/png"


def test_parse_data_url_case_insensitive_prefix():
    b64 = base64.b64encode(JPEG).decode("ascii")
    ok, data, mime = vision.parse_data_url(f"DATA:image/jpeg;BASE64,{b64}")
    assert ok is True and data == JPEG and mime == "image/jpeg"


def test_parse_data_url_bare_base64():
    b64 = base64.b64encode(GIF).decode("ascii")
    ok, data, mime = vision.parse_data_url(b64)
    assert ok is True and data == GIF and mime == ""  # MIME 以魔数为准


def test_parse_data_url_invalid():
    for bad in ("", "   ", "data:image/png,plain-text",
                "data:image/png;base64,!!!not-base64!!!"):
        ok, _data, err = vision.parse_data_url(bad)
        assert ok is False and err


# ── 模型描述 ──

async def test_describe_image_bytes_ok():
    client = _FakeClient(reply="画面里有一杯咖啡和一本笔记本书")
    ok, desc = await vision.describe_image_bytes(client, PNG)
    assert ok is True and desc == "画面里有一杯咖啡和一本笔记本书"
    # 验证 vision 消息构造：text 提示词 + image_url data URL
    msg = client.messages[0][0]  # 每次 chat 调用传入的消息列表
    content = msg["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_describe_image_bytes_llm_error():
    client = _FakeClient(raise_error=LLMError("model does not support vision"))
    ok, msg = await vision.describe_image_bytes(client, PNG)
    assert ok is False and "不支持读图" in msg


async def test_describe_image_bytes_empty_reply():
    client = _FakeClient(reply="   ")
    ok, msg = await vision.describe_image_bytes(client, PNG)
    assert ok is False and "没有给出图片描述" in msg


async def test_describe_image_bytes_invalid_image_skips_llm():
    # 非法图片应在调用模型前被拦截（省 token）
    client = _FakeClient()
    ok, msg = await vision.describe_image_bytes(client, b"\x00 junk")
    assert ok is False and "无法识别" in msg
    assert client.messages == []


# ── 附件下载（httpx 替身）──

class _FakeStream:
    def __init__(self, chunks: list[bytes], status: int = 200):
        self._chunks = chunks
        self.status_code = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aiter_bytes(self, _size: int):
        for c in self._chunks:
            yield c


class _FakeHttpxClient:
    def __init__(self, stream: _FakeStream, captured: list):
        self._stream = stream
        self._captured = captured

    def stream(self, method: str, url: str):
        self._captured.append((method, url))
        return self._stream

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeHttpx:
    """vision.httpx 替身：按配置返回流式响应。"""

    HTTPError = Exception  # 占位：替身不抛真实 httpx 异常

    def __init__(self, stream: _FakeStream):
        self._stream = stream
        self.captured: list = []

    def AsyncClient(self, **_kwargs):  # noqa: N802
        # ↑ 与 httpx.AsyncClient 同名（测试替身约定）
        return _FakeHttpxClient(self._stream, self.captured)


def _patch_httpx(monkeypatch, stream: _FakeStream) -> _FakeHttpx:
    fake = _FakeHttpx(stream)
    monkeypatch.setattr(vision, "httpx", fake)
    return fake


async def test_download_image_ok(monkeypatch):
    chunks = [b"\x89PNG\r\n\x1a\n", b"\x00" * 32]
    _patch_httpx(monkeypatch, _FakeStream(chunks))
    ok, data, err = await vision.download_image("https://multimedia.nt.qq.com.cn/x")
    assert ok is True and data == b"".join(chunks) and err == ""


async def test_download_image_rejects_non_http(monkeypatch):
    _patch_httpx(monkeypatch, _FakeStream([b""]))
    ok, _data, err = await vision.download_image("file:///etc/passwd")
    assert ok is False and "http" in err

async def test_download_image_http_error_status(monkeypatch):
    _patch_httpx(monkeypatch, _FakeStream([b""], status=403))
    ok, _data, err = await vision.download_image("https://example.com/a.png")
    assert ok is False and "403" in err


async def test_download_image_too_large(monkeypatch):
    # 流式中断：分片累计超过上限即返回，不再读取后续分片
    monkeypatch.setattr(vision, "MAX_IMAGE_BYTES", 16)
    _patch_httpx(monkeypatch, _FakeStream([b"\x00" * 20, b"\x00" * 20]))
    ok, _data, err = await vision.download_image("https://example.com/big.png")
    assert ok is False and "过大" in err


async def test_download_image_network_error(monkeypatch):
    class _BoomClient:
        def stream(self, method, url):
            raise OSError("connection reset")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _BoomHttpx:
        HTTPError = Exception  # 替身约定：让 OSError 落入网络错误分支

        def AsyncClient(self, **_kwargs):  # noqa: N802
            return _BoomClient()

    monkeypatch.setattr(vision, "httpx", _BoomHttpx())
    ok, _data, err = await vision.download_image("https://example.com/a.png")
    assert ok is False and "网络错误" in err


# ── v0.17.5 回归：有界重定向（手动逐跳 + 协议重验 + 跳数上限）──


class _RedirectStream(_FakeStream):
    """重定向响应：携带 Location 头（dict 模拟 httpx.Headers 的 .get）。"""

    def __init__(self, location: str, status: int = 302):
        super().__init__([], status)
        self.headers: dict = {"Location": location}


class _SequenceHttpx:
    """按队列依次返回响应的 httpx 替身（测试多跳重定向）。"""

    HTTPError = Exception  # 替身约定

    def __init__(self, responses: list):
        self._responses = list(responses)
        self.captured: list = []

    def AsyncClient(self, **_kwargs):  # noqa: N802
        outer = self

        class _Client:
            def stream(self, method, url):
                outer.captured.append((method, url))
                return outer._responses.pop(0)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        return _Client()


async def test_download_image_follows_redirect(monkeypatch):
    fake = _SequenceHttpx([
        _RedirectStream("https://cdn.example.com/final.png"),
        _FakeStream([b"\x89PNG\r\n\x1a\n"]),
    ])
    monkeypatch.setattr(vision, "httpx", fake)
    ok, data, err = await vision.download_image("https://example.com/short")
    assert ok is True and data == b"\x89PNG\r\n\x1a\n" and err == ""
    # 第二跳请求的确实是重定向目标
    assert fake.captured[-1] == ("GET", "https://cdn.example.com/final.png")


async def test_download_image_rejects_non_http_redirect(monkeypatch):
    fake = _SequenceHttpx([_RedirectStream("file:///etc/passwd")])
    monkeypatch.setattr(vision, "httpx", fake)
    ok, _data, err = await vision.download_image("https://example.com/a.png")
    assert ok is False and "http" in err


async def test_download_image_redirect_loop_bounded(monkeypatch):
    # 自指重定向环：必须在跳数上限处终止，绝不无限跟随
    fake = _SequenceHttpx(
        [_RedirectStream("https://example.com/a.png")] * 10)
    monkeypatch.setattr(vision, "httpx", fake)
    ok, _data, err = await vision.download_image("https://example.com/a.png")
    assert ok is False and "重定向" in err
    assert len(fake.captured) <= vision._MAX_REDIRECTS + 1
