"""本地语音朗读验收（v0.9.0）：音色解析、注入防护、不可用降级、API 接线。

真实合成会发声，测试一律以替身 _run_ps 验证命令构造，不播放音频。
"""
from __future__ import annotations

import base64
import platform
import subprocess

import pytest

from memora.core import tts


class FakePS:
    """subprocess.CompletedProcess 替身。"""

    def __init__(self, returncode: int = 0, stdout: bytes = b"",
                 stderr: bytes = b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(autouse=True)
def _clear_voice_cache():
    tts._cache["voices"] = None
    tts._cache["at"] = 0.0
    yield
    tts._cache["voices"] = None
    tts._cache["at"] = 0.0


@pytest.fixture(autouse=True)
def _simulate_windows(monkeypatch):
    """CI 在 Linux runner 上运行，而 TTS 是 Windows 专属功能：
    统一模拟 Windows 平台，使命令构造/注入防护/降级逻辑的验收
    不依赖宿主平台（真实合成仍由 _run_ps 替身拦截，不发声）。"""
    monkeypatch.setattr(platform, "system", lambda: "Windows")


def _voice_listing(monkeypatch, stdout: bytes = b"Huihui|zh-CN|Female\n"):
    """让音色列表命令返回固定结果，并记录后续朗读命令。"""
    calls: list[str] = []

    def fake_run(script: str, timeout: float = 30.0):
        calls.append(script)
        if "GetInstalledVoices" in script:
            return FakePS(stdout=stdout)
        return FakePS()

    monkeypatch.setattr(tts, "_run_ps", fake_run)
    return calls


def test_supported_matches_platform():
    assert tts.supported() == (platform.system() == "Windows")


def test_list_voices_parses_and_caches(monkeypatch):
    out = FakePS(stdout=b"Huihui|zh-CN|Female\nYunxi|zh-CN|Male\n")
    monkeypatch.setattr(tts, "_run_ps", lambda script, timeout=30.0: out)
    voices = tts.list_voices()
    assert voices == [
        {"name": "Huihui", "culture": "zh-CN", "gender": "Female"},
        {"name": "Yunxi", "culture": "zh-CN", "gender": "Male"},
    ]
    # 命中缓存（不再调 powershell）
    assert tts.list_voices() is voices


def test_list_voices_failure_returns_empty(monkeypatch):
    monkeypatch.setattr(tts, "_run_ps",
                        lambda script, timeout=30.0:
                        FakePS(returncode=1, stderr=b"boom"))
    assert tts.list_voices() == []


def test_speak_empty_text(monkeypatch):
    calls = _voice_listing(monkeypatch)
    ok, msg = tts.speak("   ")
    assert ok is False and "内容" in msg
    assert calls == []  # 空文本不触发任何进程


def test_speak_without_voices(monkeypatch):
    monkeypatch.setattr(tts, "_run_ps",
                        lambda script, timeout=30.0: FakePS(returncode=1))
    ok, msg = tts.speak("你好呀")
    assert ok is False and "语音包" in msg


def test_speak_success_passes_base64_text(monkeypatch):
    calls = _voice_listing(monkeypatch)
    ok, _ = tts.speak("今天也要开心呀", voice="Huihui")
    assert ok is True
    assert len(calls) == 2  # 列表 + 朗读
    # 文本经 base64 传递（规避引号注入），音色在白名单内
    assert base64.b64encode("今天也要开心呀".encode()).decode() in calls[-1]
    assert "SelectVoice('Huihui')" in calls[-1]


def test_speak_rejects_injected_voice(monkeypatch):
    calls = _voice_listing(monkeypatch)
    evil = "Evil'; Remove-Item C:\\ # "
    ok, _ = tts.speak("hi", voice=evil)
    assert ok is True
    # 注入音色不在白名单 → 回落系统默认，注入片段绝不进入脚本
    assert "Evil" not in calls[-1]
    assert "Remove-Item" not in calls[-1]


def test_speak_timeout_is_soft_failure(monkeypatch):
    _voice_listing(monkeypatch)

    def slow(script, timeout=30.0):
        if "GetInstalledVoices" in script:
            return FakePS(stdout=b"Huihui|zh-CN|Female\n")
        raise subprocess.TimeoutExpired(cmd="powershell", timeout=timeout)

    monkeypatch.setattr(tts, "_run_ps", slow)
    ok, msg = tts.speak("你好")
    assert ok is False and "超时" in msg


def test_speak_missing_powershell_is_soft_failure(monkeypatch):
    _voice_listing(monkeypatch)

    def missing(script, timeout=30.0):
        if "GetInstalledVoices" in script:
            return FakePS(stdout=b"Huihui|zh-CN|Female\n")
        raise OSError("No such file")

    monkeypatch.setattr(tts, "_run_ps", missing)
    ok, msg = tts.speak("你好")
    assert ok is False and "组件" in msg


def test_api_voices_endpoint(client, monkeypatch):
    # 替换真实 powershell 调用为替身：验证端点接线（跨平台确定性，
    # 不依赖宿主是否装有语音包；_creationflags 的 Windows 专属值
    # 在 Linux CI 上也不会触达 subprocess.run）
    out = FakePS(stdout=b"Huihui|zh-CN|Female\n")
    monkeypatch.setattr(tts, "_run_ps", lambda script, timeout=30.0: out)
    r = client.get("/api/v1/tts/voices")
    assert r.status_code == 200
    body = r.json()
    assert "voices" in body and "supported" in body
    assert isinstance(body["voices"], list)
    assert body["voices"] == [{"name": "Huihui", "culture": "zh-CN",
                               "gender": "Female"}]


def test_api_speak_endpoint_empty_text_is_safe(client):
    # 空文本在触达系统合成前即被拒绝 → 测试机不会发声
    r = client.post("/api/v1/tts/speak", json={"text": "", "voice": ""})
    assert r.status_code == 200
    assert r.json()["ok"] is False
