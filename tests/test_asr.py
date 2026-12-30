"""本地语音识别（v0.11.0）验收：asr 模块单测 + /asr 路由 + 设置键。

全部离线：sherpa-onnx 以替身验证（CI 未装 voice 依赖也确定性通过）。
"""
from __future__ import annotations

import array
import io
import sys
import types
import wave

from memora.core import asr
from memora.services.container import Services

# ── 测试音频工具 ──


def make_wav(seconds: float = 0.5, rate: int = 16000,
             channels: int = 1) -> bytes:
    """生成 16bit PCM WAV 字节（正弦波，够转写链路用）。"""
    import math
    n = int(seconds * rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = array.array("h")
        for i in range(n):
            v = int(12000 * math.sin(2 * math.pi * 440 * i / rate))
            for _ in range(channels):
                frames.append(v)
        w.writeframes(frames.tobytes())
    return buf.getvalue()


# ── 识别器替身 ──


class _FakeStream:
    def __init__(self):
        self.accepted: list[tuple[int, list[float]]] = []
        self.finished = False

        class _Result:
            text = ""

        self.result = _Result()

    def accept_waveform(self, rate: int, samples):
        self.accepted.append((rate, list(samples)))

    def input_finished(self):
        self.finished = True


class _FakeStreamingRec:
    """流式 Zipformer 替身：is_ready 首轮 True 后 False。"""

    def __init__(self, text: str = "你好世界", raise_on: str = ""):
        self.text = text
        self.raise_on = raise_on
        self.stream = _FakeStream()
        self._ready = True

    def create_stream(self):
        return self.stream

    def is_ready(self, _stream):
        if self._ready:
            self._ready = False
            return True
        return False

    def decode_stream(self, _stream):
        if self.raise_on:
            raise RuntimeError(self.raise_on)

    def get_result(self, _stream) -> str:
        return self.text


class _FakeOfflineRec:
    """离线 Paraformer 替身：decode_stream 后 stream.result.text 可读。"""

    def __init__(self, text: str = "你好世界", raise_on: str = ""):
        self.text = text
        self.raise_on = raise_on
        self.stream = _FakeStream()

    def create_stream(self):
        return self.stream

    def decode_stream(self, _stream):
        if self.raise_on:
            raise RuntimeError(self.raise_on)
        self.stream.result.text = self.text


def _patch_rec(monkeypatch, rec, *, offline: bool):
    monkeypatch.setattr(asr, "_get_recognizer", lambda: (rec, ""))
    monkeypatch.setattr(asr, "_offline_mode", offline)


# ── transcribe_wav 单测 ──

def test_transcribe_wav_empty():
    ok, msg = asr.transcribe_wav(b"")
    assert ok is False and "为空" in msg


def test_transcribe_wav_too_large(monkeypatch):
    monkeypatch.setattr(asr, "MAX_AUDIO_BYTES", 16)
    ok, msg = asr.transcribe_wav(b"\x00" * 20)
    assert ok is False and "过长" in msg


def test_transcribe_wav_invalid_format():
    ok, msg = asr.transcribe_wav(b"this is not a wav file at all")
    assert ok is False and "格式无效" in msg


def test_transcribe_wav_streaming_ok(monkeypatch):
    rec = _FakeStreamingRec("今天天气真好")
    _patch_rec(monkeypatch, rec, offline=False)
    ok, text = asr.transcribe_wav(make_wav(rate=22050))
    assert ok is True and text == "今天天气真好"
    rate, samples = rec.stream.accepted[0]
    assert rate == 22050 and len(samples) > 0  # 原始采样率直传（sherpa 内部重采样）
    assert rec.stream.finished is True


def test_transcribe_wav_offline_ok(monkeypatch):
    rec = _FakeOfflineRec("本地转写文本")
    _patch_rec(monkeypatch, rec, offline=True)
    ok, text = asr.transcribe_wav(make_wav(channels=2))
    assert ok is True and text == "本地转写文本"
    rate, samples = rec.stream.accepted[0]
    # 立体声已折单声道：0.5s × 16000 = 8000 样本
    assert rate == 16000 and len(samples) == 8000


def test_transcribe_wav_empty_result(monkeypatch):
    rec = _FakeStreamingRec("   ")
    _patch_rec(monkeypatch, rec, offline=False)
    ok, msg = asr.transcribe_wav(make_wav())
    assert ok is False and "没有听清" in msg


def test_transcribe_wav_recognizer_error(monkeypatch):
    rec = _FakeStreamingRec(raise_on="onnx runtime boom")
    _patch_rec(monkeypatch, rec, offline=False)
    ok, msg = asr.transcribe_wav(make_wav())
    assert ok is False and "识别出错" in msg


def test_transcribe_wav_no_model_dir(monkeypatch):
    """开发环境未指定模型目录 → 友好提示，不抛异常。"""
    monkeypatch.delenv("MEMORA_ASR_MODEL_DIR", raising=False)
    monkeypatch.setattr(asr, "_recognizer", None)
    monkeypatch.setattr(asr, "_recognizer_err", "")
    ok, msg = asr.transcribe_wav(make_wav())
    assert ok is False and "模型未安装" in msg


def test_transcribe_wav_sherpa_not_installed(monkeypatch, tmp_path):
    """模型目录齐但 sherpa-onnx 未安装（CI 场景）→ 提示安装组件。"""
    (tmp_path / "tokens.txt").write_text("a b", encoding="utf-8")
    (tmp_path / "model.int8.onnx").write_bytes(b"\x00" * 8)
    monkeypatch.setenv("MEMORA_ASR_MODEL_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)  # import → ImportError
    monkeypatch.setattr(asr, "_recognizer", None)
    monkeypatch.setattr(asr, "_recognizer_err", "")
    ok, msg = asr.transcribe_wav(make_wav())
    assert ok is False and "sherpa-onnx" in msg


# ── _cpu_threads 自适应线程数（v0.11.0）──

def test_cpu_threads_default_uses_all_cores(monkeypatch):
    """无环境变量 → 用满本机逻辑核心（至少 2）。"""
    import os as _os
    monkeypatch.delenv("MEMORA_ASR_THREADS", raising=False)
    monkeypatch.setattr(_os, "cpu_count", lambda: 16)
    assert asr._cpu_threads() == 16


def test_cpu_threads_floor_two(monkeypatch):
    """单核/探测失败 → 回退 2（保持旧行为下限）。"""
    import os as _os
    monkeypatch.delenv("MEMORA_ASR_THREADS", raising=False)
    monkeypatch.setattr(_os, "cpu_count", lambda: 1)
    assert asr._cpu_threads() == 2
    monkeypatch.setattr(_os, "cpu_count", lambda: None)
    assert asr._cpu_threads() == 2


def test_cpu_threads_env_override(monkeypatch):
    """MEMORA_ASR_THREADS 正整数 → 覆盖自适应值。"""
    monkeypatch.setenv("MEMORA_ASR_THREADS", "4")
    assert asr._cpu_threads() == 4


def test_cpu_threads_env_invalid_falls_back(monkeypatch):
    """环境变量非法（0/负数/非数字）→ 回退自适应，不抛异常。"""
    import os as _os
    monkeypatch.setattr(_os, "cpu_count", lambda: 8)
    for bad in ("0", "-3", "abc", ""):
        monkeypatch.setenv("MEMORA_ASR_THREADS", bad)
        assert asr._cpu_threads() == 8


# ── available() 单测 ──

def test_available_false_without_dir(monkeypatch):
    monkeypatch.delenv("MEMORA_ASR_MODEL_DIR", raising=False)
    assert asr.available() is False


def test_available_true_with_model(monkeypatch, tmp_path):
    (tmp_path / "tokens.txt").write_text("a b", encoding="utf-8")
    (tmp_path / "model.int8.onnx").write_bytes(b"\x00" * 8)
    monkeypatch.setenv("MEMORA_ASR_MODEL_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "sherpa_onnx", types.SimpleNamespace())
    assert asr.available() is True


def test_available_false_missing_tokens(monkeypatch, tmp_path):
    (tmp_path / "model.int8.onnx").write_bytes(b"\x00" * 8)  # 缺 tokens.txt
    monkeypatch.setenv("MEMORA_ASR_MODEL_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "sherpa_onnx", types.SimpleNamespace())
    assert asr.available() is False


def test_available_false_sherpa_missing(monkeypatch, tmp_path):
    (tmp_path / "tokens.txt").write_text("a b", encoding="utf-8")
    (tmp_path / "model.int8.onnx").write_bytes(b"\x00" * 8)
    monkeypatch.setenv("MEMORA_ASR_MODEL_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    assert asr.available() is False


# ── download_audio（httpx 替身，同 test_vision 模式）──

class _HttpFakeStream:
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
    def __init__(self, stream, captured: list):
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
    HTTPError = Exception  # 替身约定

    def __init__(self, stream):
        self._stream = stream
        self.captured: list = []

    def AsyncClient(self, **_kwargs):  # noqa: N802
        return _FakeHttpxClient(self._stream, self.captured)


async def test_download_audio_ok(monkeypatch):
    chunks = [b"RIFF....WAVE", b"\x00" * 32]
    monkeypatch.setattr(asr, "httpx", _FakeHttpx(_HttpFakeStream(chunks)))
    ok, data, err = await asr.download_audio("https://multimedia.nt.qq.com.cn/v")
    assert ok is True and data == b"".join(chunks) and err == ""


async def test_download_audio_rejects_non_http(monkeypatch):
    monkeypatch.setattr(asr, "httpx", _FakeHttpx(_HttpFakeStream([b""])))
    ok, _data, err = await asr.download_audio("file:///etc/passwd")
    assert ok is False and "http" in err


async def test_download_audio_http_error(monkeypatch):
    monkeypatch.setattr(asr, "httpx",
                        _FakeHttpx(_HttpFakeStream([b""], status=403)))
    ok, _data, err = await asr.download_audio("https://example.com/v.wav")
    assert ok is False and "403" in err


async def test_download_audio_too_large(monkeypatch):
    monkeypatch.setattr(asr, "MAX_AUDIO_BYTES", 16)
    monkeypatch.setattr(asr, "httpx",
                        _FakeHttpx(_HttpFakeStream([b"\x00" * 20, b"\x00" * 20])))
    ok, _data, err = await asr.download_audio("https://example.com/big.wav")
    assert ok is False and "过大" in err


async def test_download_audio_network_error(monkeypatch):
    class _BoomClient:
        def stream(self, method, url):
            raise OSError("connection reset")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _BoomHttpx:
        HTTPError = Exception

        def AsyncClient(self, **_kwargs):  # noqa: N802
            return _BoomClient()

    monkeypatch.setattr(asr, "httpx", _BoomHttpx())
    ok, _data, err = await asr.download_audio("https://example.com/v.wav")
    assert ok is False and "网络错误" in err


# ── v0.17.5 回归：有界重定向（与 test_vision 同构）──


class _RedirectStream(_HttpFakeStream):
    """重定向响应：携带 Location 头。"""

    def __init__(self, location: str, status: int = 302):
        super().__init__([], status)
        self.headers: dict = {"Location": location}


class _SequenceHttpx:
    """按队列依次返回响应的 httpx 替身。"""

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


async def test_download_audio_follows_redirect(monkeypatch):
    fake = _SequenceHttpx([
        _RedirectStream("https://cdn.example.com/final.wav"),
        _HttpFakeStream([b"RIFF....WAVE"]),
    ])
    monkeypatch.setattr(asr, "httpx", fake)
    ok, data, err = await asr.download_audio("https://example.com/short")
    assert ok is True and data == b"RIFF....WAVE" and err == ""
    assert fake.captured[-1] == ("GET", "https://cdn.example.com/final.wav")


async def test_download_audio_rejects_non_http_redirect(monkeypatch):
    fake = _SequenceHttpx([_RedirectStream("ftp://example.com/v.wav")])
    monkeypatch.setattr(asr, "httpx", fake)
    ok, _data, err = await asr.download_audio("https://example.com/v.wav")
    assert ok is False and "http" in err


async def test_download_audio_redirect_loop_bounded(monkeypatch):
    fake = _SequenceHttpx(
        [_RedirectStream("https://example.com/v.wav")] * 10)
    monkeypatch.setattr(asr, "httpx", fake)
    ok, _data, err = await asr.download_audio("https://example.com/v.wav")
    assert ok is False and "重定向" in err
    assert len(fake.captured) <= asr._MAX_REDIRECTS + 1


# ── 路由与设置键 ──

def test_asr_status_route(client, monkeypatch):
    monkeypatch.setattr(asr, "available", lambda: True)
    d = client.get("/api/v1/asr/status").json()
    assert d == {"available": True, "enabled": True}


def test_asr_route_success(client, monkeypatch):
    calls: list = []

    def _fake(data: bytes):
        calls.append(data)
        return True, "你好，我是转写文本"

    monkeypatch.setattr(asr, "transcribe_wav", _fake)
    wav = make_wav()
    r = client.post("/api/v1/asr", content=wav)
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["text"] == "你好，我是转写文本"
    assert calls == [wav]  # 原始字节直传


def test_asr_route_failure(client, monkeypatch):
    monkeypatch.setattr(asr, "transcribe_wav",
                        lambda _data: (False, "没有听清内容，请再说一次"))
    d = client.post("/api/v1/asr", content=make_wav()).json()
    assert d["ok"] is False and "没有听清" in d["message"]


def test_asr_route_disabled(client, monkeypatch):
    """asr_enabled=False → 不触识别，直接返回关闭提示。"""
    client.app.state.services.settings.set("asr_enabled", False)
    called: list = []
    monkeypatch.setattr(
        asr, "transcribe_wav",
        lambda _data: called.append(1) or (True, "x"))
    d = client.post("/api/v1/asr", content=make_wav()).json()
    assert d["ok"] is False and "已关闭" in d["message"]
    assert called == []


def test_asr_route_no_disk_persistence(client, monkeypatch, tmp_path):
    """隐私回归：/asr 处理不得把音频写盘——录音全程内存处理，
    处理完即随字节对象丢弃，数据目录不应出现任何新文件。"""
    monkeypatch.setattr(asr, "transcribe_wav", lambda _d: (True, "好"))
    before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
    r = client.post("/api/v1/asr", content=make_wav())
    assert r.status_code == 200
    after = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}
    assert after == before, f"处理音频时产生了落盘文件：{after - before}"


def test_settings_asr_enabled_roundtrip(client):
    d = client.get("/api/v1/settings").json()["settings"]
    assert d["asr_enabled"] is True
    r = client.patch("/api/v1/settings",
                     json={"settings": {"asr_enabled": False}})
    assert r.status_code == 200
    assert r.json()["settings"]["asr_enabled"] is False
    assert "asr_enabled" in r.json()["changed"]
    # 类型校验
    assert client.patch("/api/v1/settings",
                        json={"settings": {"asr_enabled": "yes"}}
                        ).status_code == 400


def test_conftest_services_sanity(tmp_path):
    """Services 构造正常（确保 fixture 依赖的容器无回归）。"""
    s = Services(data_dir=tmp_path, db_path=tmp_path / "asr.db")
    try:
        assert s.settings.get("asr_enabled", True) is True
    finally:
        s.close()


# ── 内存释放回归（媒体内存处理的另一半契约：不落盘、用完即释） ──


def test_transcribe_wav_frees_audio_memory(monkeypatch):
    """内存回归：transcribe_wav 内部大对象（WAV 字节 / 解析中间量 /
    样本列表 / 识别流）在函数返回后必须全部被引用计数即时释放。

    连续 15 次调用后 tracemalloc current 应回到基线——若将来有人误把
    音频字节或样本列表挂到模块级缓存 / 长命结构上，此测试会红。
    """
    import gc
    import tracemalloc

    class _Result:
        text = "内存回归转写文本"

    class _Stream:
        def __init__(self):
            self.result = _Result()
            self._buf: list = []  # 模拟识别流内部持有样本副本

        def accept_waveform(self, rate, samples):
            self._buf = list(samples)

    class _Rec:
        def create_stream(self):
            return _Stream()

        def decode_stream(self, stream):
            pass

    monkeypatch.setattr(asr, "_recognizer", _Rec())
    monkeypatch.setattr(asr, "_offline_mode", True)
    wav = make_wav(1.0)  # 1.6 万样本，瞬时浮点列表 ~0.5MB
    assert asr.transcribe_wav(wav)[0] is True  # 预热一次，排除一次性开销
    gc.collect()
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    try:
        for _ in range(15):
            assert asr.transcribe_wav(wav)[0] is True
        gc.collect()
        cur = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert cur - base < 256 * 1024, f"音频内存未释放：残留 {cur - base} 字节"
