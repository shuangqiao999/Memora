"""本地语音识别内存压力验证（v0.11.0，Windows 专用）。

用途：验证「媒体内存处理、用完即释」——真 sherpa-onnx 模型连续识别多轮，
观察进程工作集（RSS）与 Python 侧分配是否随轮次累积。判定标准：

- 首轮 RSS 抬升属正常（模型单例加载，有意设计、只加载一次）；
- 第 N/3 轮之后的 RSS 波动应趋近 0（识别流的原生内存随析构即时释放）；
- Python 侧 tracemalloc current 每轮应回到基线（无字节/样本列表驻留）。

用法（需已安装 sherpa-onnx 与模型文件）：
    python scripts/asr_memory_stress.py [轮数，默认 30]
模型目录：环境变量 MEMORA_ASR_MODEL_DIR，默认 packaging/models/asr。
"""
from __future__ import annotations

import ctypes
import gc
import io
import math
import os
import struct
import sys
import tracemalloc
import wave
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


def _rss_mb() -> float:
    """Windows 进程工作集（WorkingSetSize）。

    两处 ctypes 陷阱：
    1. GetCurrentProcess 的 restype 必须设 c_void_p（默认 c_int 会截断
       伪句柄 -1，后续调用全部失败）；
    2. PROCESS_MEMORY_COUNTERS 在 x64 上是 72 字节（不是 32 位时代的
       48），cb 给小了会 ERROR_INVALID_DATA(122)。WorkingSetSize 在偏移 16。
    """
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi = ctypes.windll.psapi
    psapi.GetProcessMemoryInfo.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_bool
    pmc = (ctypes.c_byte * 88)()
    ctypes.cast(pmc, ctypes.POINTER(ctypes.c_ulong))[0] = 72
    if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), pmc, 88):
        raise OSError(f"GetProcessMemoryInfo 失败（err={ctypes.GetLastError()}）")
    resident = ctypes.cast(ctypes.addressof(pmc) + 16,
                           ctypes.POINTER(ctypes.c_size_t))[0]
    return resident / 1048576


def _make_wav(seconds: float = 4.0, rate: int = 16000) -> bytes:
    n = int(rate * seconds)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(n):
            v = int(12000 * math.sin(2 * math.pi * 220 * i / rate))
            frames += struct.pack("<h", v)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def main() -> int:
    if not sys.platform.startswith("win"):
        print("仅支持 Windows（依赖 psapi 工作集查询）")
        return 2
    # v0.17.2：轮数先行校验（此前非法参数直接抛栈、0/负数会静默跑空轮）
    try:
        rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    except ValueError:
        print(f"用法：python scripts/asr_memory_stress.py [轮数]（轮数须为正整数，收到：{sys.argv[1]!r}）")
        return 2
    if rounds < 1:
        print(f"轮数至少为 1（收到：{rounds}）")
        return 2
    model_dir = os.environ.get(
        "MEMORA_ASR_MODEL_DIR", str(_ROOT / "packaging" / "models" / "asr"))
    os.environ["MEMORA_ASR_MODEL_DIR"] = model_dir
    sys.path.insert(0, str(_ROOT / "src"))
    from memora.core import asr

    if not asr.available():
        print(f"模型或 sherpa-onnx 不可用（模型目录：{model_dir}）")
        return 2
    wav = _make_wav()
    print(f"模型目录：{model_dir}")
    print(f"合成 WAV：{len(wav) / 1048576:.2f}MB / 4s × {rounds} 轮\n")

    tracemalloc.start()
    rows: list[tuple[int, bool, float, float, int]] = []
    for i in range(1, rounds + 1):
        gc.collect()
        ok, text = asr.transcribe_wav(wav)
        gc.collect()
        _, py_cur = tracemalloc.get_traced_memory()
        rows.append((i, ok, _rss_mb(), py_cur / 1048576, len(text)))
    tracemalloc.stop()

    print(f"{'轮':>4} {'ok':>6} {'RSS(MB)':>9} {'PyCur(MB)':>10} {'字数':>4}")
    for i, ok, rss, pym, n in rows:
        print(f"{i:>4} {str(ok):>6} {rss:>9.1f} {pym:>10.2f} {n:>4}")

    warm = max(1, rounds // 3)  # 前 1/3 轮视为预热（onnxruntime 线程池/arena）
    late = [r[2] for r in rows[warm:]]
    drift = max(late) - min(late)
    pym_base = rows[warm][3]
    pym_worst = max(r[3] for r in rows) - pym_base
    print(f"\n首轮 RSS（含模型加载）: {rows[0][2]:.1f} MB")
    print(f"预热后（第 {warm + 1}~{rounds} 轮）RSS 区间: "
          f"{min(late):.1f} ~ {max(late):.1f} MB（漂移 {drift:.1f} MB）")
    print(f"Python 侧 current 最大偏离基线: {pym_worst:.2f} MB")
    if drift < 40 and pym_worst < 30:
        print("结论：PASS——媒体内存无累积增长（原生内存随析构即时释放）")
        return 0
    print("结论：REVIEW——疑似累积增长，需排查驻留点")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
