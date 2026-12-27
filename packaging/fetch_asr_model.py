# -*- coding: utf-8 -*-
"""下载本地语音识别模型（sherpa-onnx Paraformer-zh-small int8，~78MB）。

打包前执行一次（幂等：文件已存在且大小正确则跳过）：

    python packaging/fetch_asr_model.py

模型来源：Hugging Face 官方导出仓库（csukuangfj/sherpa-onnx-paraformer-zh-small-2024-03-09）。
国内网络 GitHub Releases 常不可达，默认走 hf-mirror.com 镜像（可用
``--source official`` 切回 huggingface.co 官方源）。

产物目录：packaging/models/asr/（Memora.spec 自动打入安装包的 models/asr/）
"""
from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent / "models" / "asr"

REPO = "csukuangfj/sherpa-onnx-paraformer-zh-small-2024-03-09"
MIRRORS = {
    "mirror": "https://hf-mirror.com",
    "official": "https://huggingface.co",
}

# 文件名 → 最小合理字节数（防截断/半损文件混进安装包）
FILES = {
    "model.int8.onnx": 70 * 1024 * 1024,
    "tokens.txt": 1024,
}


def download(base: str, name: str, dest: Path) -> None:
    url = f"{base}/{REPO}/resolve/main/{name}"
    print(f"下载 {name} …（{url}）")
    req = urllib.request.Request(url, headers={"User-Agent": "memora-build"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    size = tmp.stat().st_size
    if size < FILES[name]:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{name} 下载不完整（{size} 字节 < {FILES[name]}）")
    tmp.replace(dest)
    print(f"  完成：{dest.name}（{size / 1048576:.1f} MB）")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", choices=sorted(MIRRORS), default="mirror",
                    help="模型下载源（默认 hf-mirror 国内镜像）")
    args = ap.parse_args()
    base = MIRRORS[args.source]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, min_bytes in FILES.items():
        dest = OUT_DIR / name
        if dest.exists() and dest.stat().st_size >= min_bytes:
            print(f"已存在跳过：{name}（{dest.stat().st_size / 1048576:.1f} MB）")
            continue
        download(base, name, dest)

    print(f"\n模型就绪：{OUT_DIR}")
    print("下一步：python -m PyInstaller packaging\\Memora.spec --noconfirm --distpath dist-package")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"模型下载失败：{e}", file=sys.stderr)
        print("可尝试官方源：python packaging/fetch_asr_model.py --source official",
              file=sys.stderr)
        sys.exit(1)
