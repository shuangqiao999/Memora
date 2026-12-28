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
import hashlib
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

# 文件名 → SHA-256（v0.17.2）：大小校验挡不住「等长但内容不同」的损坏
# （镜像投毒/磁盘坏块改写）。哈希对不上即拒绝入包。
SHA256 = {
    "model.int8.onnx":
        "3ef6c19369b912f7caf3cef8e545c5ccd1a33d9d7ec792a46668dc41c4b229ec",
    "tokens.txt":
        "4b2d964e18b9cf139b473003b6698fb2ed9a2a5ec55b93daa677b28f578897aa",
}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _check(name: str, path: Path) -> bool:
    """大小 + SHA-256 双校验；通过返回 True。"""
    if path.stat().st_size < FILES[name]:
        return False
    return _sha256(path) == SHA256[name]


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
    # v0.17.2：大小过关后再验 SHA-256，对不上即丢弃（不留半成品）
    if not _check(name, tmp):
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{name} 校验失败：SHA-256 与打包基准不符（来源可能被篡改）")
    tmp.replace(dest)
    print(f"  完成：{dest.name}（{size / 1048576:.1f} MB）")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", choices=sorted(MIRRORS), default="mirror",
                    help="模型下载源（默认 hf-mirror 国内镜像）")
    args = ap.parse_args()
    base = MIRRORS[args.source]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        dest = OUT_DIR / name
        # v0.17.2：已存在文件也要过大小+SHA-256 校验——此前只看大小，
        # 等长损坏文件（镜像投毒/磁盘坏块）会被原样打进安装包
        if dest.exists() and _check(name, dest):
            print(f"已存在且校验通过，跳过：{name}（{dest.stat().st_size / 1048576:.1f} MB）")
            continue
        if dest.exists():
            print(f"已存在但校验失败（大小/SHA-256 不符），重新下载：{name}")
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
