"""版本号同步检查 — CI 与本地共用。

版本号散布 6 个文件（历史原因：Python 包 / Tauri 壳 / npm / Cargo 各自
维护），本脚本保证它们一致。CI 在每次 push 时运行；发版前用
scripts/bump_version.py 统一升级。

v0.17.5 起同时校验：任一文件提取失败显式 FAIL（此前静默记 "?"——
6 处全失配时会打出「OK: 一致 = ?」的假绿灯）；CHANGELOG.md 含当前
版本小节（发版漏写变更说明是常见事故）。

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


def _search(label: str, text: str, pattern: str, flags: int = 0) -> str:
    """正则提取版本号；失配即 FAIL（v0.17.5：不再静默退化为 "?"）。"""
    m = re.search(pattern, text, flags)
    if not m:
        raise RuntimeError(f"无法从 {label} 提取版本号（文件格式不符预期）")
    return m.group(1)


def _json_version(label: str, text: str) -> str:
    """JSON 文件取 version 字段；缺失/非法即 FAIL。"""
    val = json.loads(text).get("version")
    if not isinstance(val, str) or not val:
        raise RuntimeError(f"{label} 缺少有效的 version 字段")
    return val


def current_versions() -> dict[str, str]:
    """返回 {文件: 版本号}。任一文件异常抛 RuntimeError（main 转 FAIL）。"""
    out: dict[str, str] = {}

    out["pyproject.toml"] = _search(
        "pyproject.toml", _read("pyproject.toml"),
        r'^version\s*=\s*"([^"]+)"', re.M)

    out["src/memora/__init__.py"] = _search(
        "src/memora/__init__.py", _read("src/memora/__init__.py"),
        r'__version__\s*=\s*"([^"]+)"')

    out["apps/memora/package.json"] = _json_version(
        "apps/memora/package.json", _read("apps/memora/package.json"))

    out["src-tauri/Cargo.toml"] = _search(
        "src-tauri/Cargo.toml", _read("apps/memora/src-tauri/Cargo.toml"),
        r'\[package\][^[]*?version\s*=\s*"([^"]+)"', re.S)

    out["src-tauri/tauri.conf.json"] = _json_version(
        "src-tauri/tauri.conf.json",
        _read("apps/memora/src-tauri/tauri.conf.json"))

    # Cargo.lock：memora 包块内的 version（name 行之后第一行 version）
    out["src-tauri/Cargo.lock"] = _search(
        "src-tauri/Cargo.lock", _read("apps/memora/src-tauri/Cargo.lock"),
        r'name = "memora"\nversion = "([^"]+)"')

    return out


def check_changelog(version: str) -> None:
    """CHANGELOG.md 必须有当前版本小节（## [X.Y.Z] 或 ## X.Y.Z）。

    v0.17.5：发版漏写变更说明 → Release 摘要无从复制；与版本号一致性
    同门禁，bump 后忘写 CHANGELOG 在 CI 即红。
    """
    text = _read("CHANGELOG.md")
    if not re.search(rf"^##\s*\[?{re.escape(version)}\]?", text, re.M):
        raise RuntimeError(
            f"CHANGELOG.md 缺少版本 {version} 的小节"
            f"（应为 '## [{version}] - 日期'，格式遵循 Keep a Changelog）")


def main() -> int:
    try:
        versions = current_versions()
        values = set(versions.values())
        if len(values) != 1:
            print("FAIL: 版本号不一致：" + ", ".join(
                f"{k}={v}" for k, v in versions.items()))
            return 1
        ver = values.pop()
        check_changelog(ver)
    except (OSError, RuntimeError, ValueError) as e:
        # v0.17.2：BOM / 编码 / 缺文件等异常转为清晰 FAIL（不再裸栈）
        print(f"FAIL: {e}")
        return 1
    for rel, ver in versions.items():
        print(f"  {rel}: {ver}")
    print(f"OK: 6 处版本号一致 = {ver}，CHANGELOG 含该版本小节")
    return 0


if __name__ == "__main__":
    sys.exit(main())
