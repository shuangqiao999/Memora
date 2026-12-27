"""本地语音朗读（v0.9.0）— Windows System.Speech（SAPI）。

完全离线、零第三方依赖：调用系统自带 powershell + .NET System.Speech
合成语音，不发起任何网络请求。音色列表来自系统已安装语音包
（中文环境通常自带 Huihui / Yunxi 等）。

安全：朗读文本经 base64 传递（规避引号/特殊字符注入）；音色名只接受
list_voices() 白名单内的值，杜绝命令拼接注入。
"""
from __future__ import annotations

import base64
import logging
import platform
import subprocess
import time

logger = logging.getLogger(__name__)

# 音色列表缓存 5 分钟（系统语音包几乎不变）
_cache: dict = {"voices": None, "at": 0.0}
_CACHE_TTL = 300.0

_PS_LIST_VOICES = (
    "Add-Type -AssemblyName System.Speech;"
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
    "$s.GetInstalledVoices() | Where-Object { $_.Enabled } | "
    "ForEach-Object { \"$($_.VoiceInfo.Name)|$($_.VoiceInfo.Culture)|"
    "$($_.VoiceInfo.Gender)\" }"
)

_PS_SPEAK = (
    "Add-Type -AssemblyName System.Speech;"
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
    "$t = [System.Text.Encoding]::UTF8.GetString("
    "[System.Convert]::FromBase64String('{b64}'));"
    "if ('{voice}') {{ $s.SelectVoice('{voice}') }};"
    "$s.Speak($t)"
)


def _creationflags() -> int:
    if platform.system() == "Windows":
        return 0x0800_0000  # CREATE_NO_WINDOW：不闪黑窗
    return 0


def _run_ps(script: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True, timeout=timeout,
        creationflags=_creationflags())


def supported() -> bool:
    """当前平台是否支持本地语音朗读（仅 Windows）。"""
    return platform.system() == "Windows"


def list_voices(force: bool = False) -> list[dict]:
    """系统已安装语音包列表：[{name, culture, gender}]（缓存 5 分钟）。"""
    now = time.monotonic()
    if not force and _cache["voices"] is not None \
            and now - _cache["at"] < _CACHE_TTL:
        return _cache["voices"]  # type: ignore[return-value]
    if not supported():
        return []
    try:
        out = _run_ps(_PS_LIST_VOICES, timeout=20.0)
    except (subprocess.TimeoutExpired, OSError):
        logger.warning("语音包列表获取失败（powershell 不可用或超时）")
        return _cache["voices"] or []  # 失败时沿用旧缓存
    if out.returncode != 0:
        logger.warning("语音包列表获取失败：%s",
                       out.stderr.decode("utf-8", "replace")[:200])
        return _cache["voices"] or []
    voices: list[dict] = []
    text = out.stdout.decode("utf-8", "replace")
    for line in text.splitlines():
        parts = [p.strip() for p in line.strip().split("|")]
        if len(parts) >= 2 and parts[0]:
            voices.append({"name": parts[0], "culture": parts[1],
                           "gender": parts[2] if len(parts) > 2 else ""})
    _cache["voices"] = voices
    _cache["at"] = now
    return voices


def _ps_quote(value: str) -> str:
    """PowerShell 单引号字符串转义（内部单引号 doubling）。"""
    return value.replace("'", "''")


def speak(text: str, voice: str = "") -> tuple[bool, str]:
    """朗读一段文本（同步阻塞，调用方应放线程池）。

    返回 (是否成功, 提示信息)。文本为空/平台不支持/系统无语音包
    时返回失败原因，绝不抛异常阻断前端。
    """
    text = (text or "").strip()
    if not text:
        return False, "没有可朗读的内容"
    if not supported():
        return False, "语音朗读仅支持 Windows 系统"
    voices = list_voices()
    if not voices:
        return False, "系统未安装语音包，无法朗读"
    if voice and voice not in {v["name"] for v in voices}:
        # 音色白名单校验：只接受系统已安装音色，杜绝注入
        voice = ""
    script = _PS_SPEAK.format(
        b64=base64.b64encode(text.encode("utf-8")).decode("ascii"),
        voice=_ps_quote(voice))
    try:
        out = _run_ps(script, timeout=60.0)
    except subprocess.TimeoutExpired:
        return False, "语音朗读超时"
    except OSError:
        return False, "语音合成组件不可用"
    if out.returncode != 0:
        return False, (f"语音合成失败："
                       f"{out.stderr.decode('utf-8', 'replace')[:120]}")
    return True, "ok"
