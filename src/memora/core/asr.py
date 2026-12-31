"""本地语音识别（v0.11.0）— sherpa-onnx，完全离线。

桌面端麦克风输入与 QQ 语音兜底共用：把录音 / 平台语音文件转成文字，
再注入现有文本聊天管道（安全前置检查 / 记忆抽取照常生效）。设计原则：

- **完全离线**：识别在本机 CPU 上完成，不发起任何网络请求；模型文件
  随安装包分发（打包时从官方发布下载，见 docs/RELEASE.md）。
- **懒加载**：sherpa-onnx 为可选依赖（`pip install -e ".[voice]"`），
  未安装或模型缺失时 `available()` 返回 False，主程序照常运行
  （同 botpy 模式）。
- **软失败**：模型缺失 / 音频无效 / 识别出错 → 返回友好提示，
  绝不抛异常阻断调用方。
- **音频上限**：单次最多 MAX_AUDIO_BYTES（10MB ≈ 16kHz 单声道 5 分钟），
  超出即拒绝，防止内存失控。
"""
from __future__ import annotations

import array
import io
import logging
import os
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

logger = logging.getLogger(__name__)

# v0.17.5：有界重定向（与 vision.download_image 同构）——手动逐跳、
# 每跳重验 http/https 协议、跳数有界，防重定向环挂满超时。
_MAX_REDIRECTS = 5
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

# 单次识别音频上限（字节）：10MB WAV ≈ 16kHz/16bit 单声道约 5.5 分钟
MAX_AUDIO_BYTES = 10 * 1024 * 1024

# 模型目录内的文件形态（二选一，打包脚本保证）：
# - Paraformer 离线：model.int8.onnx + tokens.txt
# - Zipformer 流式：*encoder*.onnx + *decoder*.onnx + *joiner*.onnx + tokens.txt
_MODEL_DIR_ENV = "MEMORA_ASR_MODEL_DIR"

_recognizer: Any = None
_recognizer_err = ""
# v0.17.6（B-L17）：加载失败缓存——失败后 _recognizer 仍为 None，此前每次
# 语音请求都重试完整模型加载（秒级 CPU + logger.exception 日志风暴）。
# 失败记录时间戳，冷却窗口内直接复用缓存错误、跳过重载；窗口过后再试一次
# （容纳「文件被短暂占用」等瞬时故障自愈）。
_recognizer_fail_ts = 0.0
_RECOG_RETRY_COOLDOWN_S = 300.0
_offline_mode = False  # True = Paraformer 离线识别；False = Zipformer 流式
_lock = threading.Lock()


def _model_dir() -> Path | None:
    """模型目录解析：打包环境 → 资源目录；开发环境 → 环境变量指定。"""
    env = os.environ.get(_MODEL_DIR_ENV, "").strip()
    if env:
        p = Path(env)
        return p if p.is_dir() else None
    if getattr(sys, "frozen", False):
        # PyInstaller onedir：模型随包放在 <bundle>/models/asr
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        p = base / "models" / "asr"
        return p if p.is_dir() else None
    return None


def available() -> bool:
    """本地语音识别是否可用（依赖已安装 + 模型文件齐全）。"""
    d = _model_dir()
    if d is None:
        return False
    try:
        import sherpa_onnx  # noqa: F401  # eslint-disable-line 懒加载探测
    except ImportError:
        return False
    return _model_files_ok(d)


def _model_files_ok(d: Path) -> bool:
    if (d / "tokens.txt").exists():
        if (d / "model.int8.onnx").exists():
            return True
        if (next(d.glob("*encoder*.onnx"), None) is not None
                and next(d.glob("*decoder*.onnx"), None) is not None
                and next(d.glob("*joiner*.onnx"), None) is not None):
            return True
    return False


def _cpu_threads() -> int:
    """推理线程数（自适应，v0.11.0）：默认用满本机全部逻辑核心。

    可用环境变量 MEMORA_ASR_THREADS 覆盖（低配机器/想给其他程序留核时
    设个正整数即可）；非法值或读取失败回退 2。onnxruntime 在线程内做
    并行计算，线程越多小模型推理越快（收益在 4~8 线程后趋缓，但宁可
    用满也不浪费多核）。
    """
    raw = str(os.environ.get("MEMORA_ASR_THREADS", "") or "").strip()
    if raw:
        try:
            n = int(raw)
            if n > 0:
                return n
        except ValueError:
            logger.warning("MEMORA_ASR_THREADS 不是正整数（%r），改用自适应",
                           raw[:20])
    try:
        return max(2, os.cpu_count() or 2)
    except Exception:  # noqa: BLE001
        return 2


def _get_recognizer() -> tuple[Any, str]:
    """懒加载识别器（单例 + 锁；阻塞 CPU 工作，调用方应在线程池）。

    每次调用都过锁：加载只发生一次，之后仅是无竞争的锁获取，
    开销相对推理可忽略；换来实现简单且类型检查干净。

    v0.17.6（B-L17）：加载失败后进入冷却窗口（_RECOG_RETRY_COOLDOWN_S），
    窗口内直接复用上次的错误、不再重载模型（防每次语音请求都触发秒级
    加载 + 日志风暴）；窗口过后再放行一次重试，容纳瞬时故障自愈。
    """
    global _recognizer, _recognizer_err, _offline_mode, _recognizer_fail_ts
    with _lock:
        if _recognizer is not None:
            return _recognizer, ""
        # v0.17.6（B-L17）：失败缓存——冷却窗口内不重载，直接复用上次的
        # 错误（防每次语音请求都重载模型 + 刷 logger.exception 日志）。
        if _recognizer_err and \
                time.monotonic() - _recognizer_fail_ts < _RECOG_RETRY_COOLDOWN_S:
            return None, _recognizer_err
        d = _model_dir()
        if d is None:
            _recognizer_err = "语音模型未安装"
            _recognizer_fail_ts = time.monotonic()
            return None, _recognizer_err
        threads = _cpu_threads()
        try:
            import sherpa_onnx
            if (d / "model.int8.onnx").exists():
                _offline_mode = True
                _recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(
                    paraformer=str(d / "model.int8.onnx"),
                    tokens=str(d / "tokens.txt"),
                    num_threads=threads, provider="cpu")
            else:
                _offline_mode = False
                _recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                    tokens=str(d / "tokens.txt"),
                    encoder=str(next(d.glob("*encoder*.onnx"))),
                    decoder=str(next(d.glob("*decoder*.onnx"))),
                    joiner=str(next(d.glob("*joiner*.onnx"))),
                    num_threads=threads, sample_rate=16000, feature_dim=80,
                    decoding_method="greedy_search", provider="cpu")
        except ImportError:
            _recognizer_err = "未安装语音识别组件（sherpa-onnx）"
            _recognizer_fail_ts = time.monotonic()
            return None, _recognizer_err
        except Exception as e:  # noqa: BLE001
            logger.exception("语音识别器加载失败")
            _recognizer_err = f"语音模型加载失败：{str(e)[:120]}"
            _recognizer_fail_ts = time.monotonic()
            return None, _recognizer_err
        logger.info("本地语音识别器已加载（%s，%d 线程）", d, threads)
        _recognizer_err = ""
        _recognizer_fail_ts = 0.0
        return _recognizer, ""


def _wav_to_samples(data: bytes) -> tuple[int, list[float]]:
    """WAV 字节 → (采样率, float 单声道样本)；仅接受 16bit PCM。"""
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2:
                raise ValueError("仅支持 16bit PCM WAV")
            n_ch = w.getnchannels()
            if n_ch not in (1, 2):
                raise ValueError("仅支持单声道 / 立体声")
            rate = w.getframerate()
            raw = array.array("h")
            raw.frombytes(w.readframes(w.getnframes()))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"音频格式无效：{str(e)[:80]}") from e
    if n_ch == 2:  # 立体声取左声道
        raw = raw[0::2]
    return rate, [v / 32768.0 for v in raw]


def transcribe_wav(data: bytes) -> tuple[bool, str]:
    """WAV 字节 → 识别文本。返回 (是否成功, 文本或失败原因)，绝不抛异常。"""
    if not data:
        return False, "音频内容为空"
    if len(data) > MAX_AUDIO_BYTES:
        return False, "录音过长（上限 10MB）"
    # 先验音频格式再加载模型（fail fast：垃圾数据不触发模型加载）
    try:
        rate, samples = _wav_to_samples(data)
    except ValueError as e:
        return False, str(e)
    if not samples:
        return False, "没有检测到录音内容"
    rec, err = _get_recognizer()
    if rec is None:
        return False, err
    try:
        # sherpa-onnx 内部自带高质量重采样（accept_waveform 传入原始
        # 采样率即可），切勿手动预重采样——双重采样会劣化识别质量。
        if _offline_mode:
            stream = rec.create_stream()
            stream.accept_waveform(rate, samples)
            rec.decode_stream(stream)
            text = stream.result.text.strip()
        else:
            stream = rec.create_stream()
            stream.accept_waveform(rate, samples)
            stream.input_finished()
            while rec.is_ready(stream):
                rec.decode_stream(stream)
            text = rec.get_result(stream).strip()
    except Exception as e:  # noqa: BLE001
        logger.exception("语音识别失败")
        return False, f"语音识别出错：{str(e)[:120]}"
    if not text:
        return False, "没有听清内容，请再说一次"
    return True, text


async def download_audio(
        url: str, timeout: float = 30.0) -> tuple[bool, bytes, str]:
    """下载远程音频（QQ 语音 voice_wav_url 等）。返回 (是否可用, 字节, 原因)。

    仅接受 http/https；流式读取并超过 MAX_AUDIO_BYTES 立即中断。
    重定向手动逐跳跟随（每跳重验协议、跳数有界，v0.17.5）。
    （与 vision.download_image 同构，但上限与文案面向音频。）
    """
    if not url.lower().startswith(("http://", "https://")):
        return False, b"", "语音链接不是 http(s) 地址"
    chunks: list[bytes] = []
    try:
        current = url
        for _hop in range(_MAX_REDIRECTS + 1):
            async with (
                httpx.AsyncClient(timeout=timeout) as client,
                client.stream("GET", current) as resp,
            ):
                status = resp.status_code
                if status in _REDIRECT_CODES:
                    # v0.17.5：手动逐跳——每跳重验协议、跳数有界
                    nxt = urljoin(
                        current, str(resp.headers.get("Location") or ""))
                    if not nxt.lower().startswith(("http://", "https://")):
                        return False, b"", "语音重定向目标不是 http(s) 地址"
                    current = nxt
                    continue
                if status != 200:
                    return False, b"", f"语音下载失败（HTTP {status}）"
                total = 0
                async for piece in resp.aiter_bytes(64 * 1024):
                    total += len(piece)
                    if total > MAX_AUDIO_BYTES:
                        return False, b"", "语音过大（上限 10MB）"
                    chunks.append(piece)
                break
        else:
            return False, b"", "语音重定向次数过多（疑似重定向环）"
    except httpx.HTTPError as e:
        logger.warning("语音下载失败：%s", str(e)[:200])
        return False, b"", "语音下载失败（网络错误）"
    except Exception as e:  # noqa: BLE001
        logger.exception("语音下载异常")
        return False, b"", f"语音下载出错：{str(e)[:120]}"
    if not chunks:
        return False, b"", "语音内容为空"
    return True, b"".join(chunks), ""
