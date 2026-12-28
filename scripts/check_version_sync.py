"""版本号同步检查 — CI 与本地共用。

版本号散布 6 个文件（历史原因：Python 包 / Tauri 壳 / npm / Cargo 各自
维护），本脚本保证它们一致。CI 在每次 push 时运行；发版前用
scripts/bump_version.py 统一升级。

用法：python scripts/check_version_sync.py
退出码：0 一致；1 不一致（打印明细）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    raw = (ROOT / rel).read_bytes()
    # v0.17.2：BOM 显式拒绝——此前 BOM 会让 pyproject 正则静默失配（报
    # "?"）、让 json.loads 抛裸栈，排查体验差且语义不明。
    if raw.startswith(b"\xef\xbb\xbf"):
        raise RuntimeError(f"{rel} 带有 UTF-8 BOM（本项目要求 UTF-8 无 BOM）")
    return raw.decode("utf-8")


def current_versions() -> dict[str, str]:
    """返回 {文件: 版本号}。"""
    out: dict[str, str] = {}

    m = re.search(r'^version\s*=\s*"([^"]+)"', _read("pyproject.toml"), re.M)
    out["pyproject.toml"] = m.group(1) if m else "?"

    m = re.search(r'__version__\s*=\s*"([^"]+)"',
                  _read("src/memora/__init__.py"))
    out["src/memora/__init__.py"] = m.group(1) if m else "?"

    pkg = json.loads(_read("apps/memora/package.json"))
    out["apps/memora/package.json"] = pkg.get("version", "?")

    m = re.search(r'\[package\][^[]*?version\s*=\s*"([^"]+)"',
                  _read("apps/memora/src-tauri/Cargo.toml"), re.S)
    out["src-tauri/Cargo.toml"] = m.group(1) if m else "?"

    conf = json.loads(_read("apps/memora/src-tauri/tauri.conf.json"))
    out["src-tauri/tauri.conf.json"] = conf.get("version", "?")

    # Cargo.lock：memora 包块内的 version（name 行之后第一行 version）
    lock = _read("apps/memora/src-tauri/Cargo.lock")
    m = re.search(r'name = "memora"\nversion = "([^"]+)"', lock)
    out["src-tauri/Cargo.lock"] = m.group(1) if m else "?"

    return out


def main() -> int:
    try:
        versions = current_versions()
    except (OSError, RuntimeError, ValueError) as e:
        # v0.17.2：BOM / 编码 / 缺文件等异常转为清晰 FAIL（不再裸栈）
        print(f"FAIL: 读取版本文件失败：{e}")
        return 1
    values = set(versions.values())
    for rel, ver in versions.items():
        print(f"  {rel}: {ver}")
    if len(values) != 1:
        print("FAIL: 版本号不一致：" + ", ".join(
            f"{k}={v}" for k, v in versions.items()))
        return 1
    print(f"OK: 6 处版本号一致 = {values.pop()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
