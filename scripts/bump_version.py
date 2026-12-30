"""版本号统一升级 — 发版时用，一次改齐 6 个文件（UTF-8 无 BOM，保持 LF）。

用法：python scripts/bump_version.py 0.8.0
之后运行 python scripts/check_version_sync.py 验证。

安全性：先在内存中完成全部替换并校验每个文件恰好匹配 1 处，
任何一处失败都不写任何文件（避免半升级状态）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (相对路径, 版本段正则：group(1)=前缀 group(2)=后缀)
FILES = [
    ("pyproject.toml", r'(?m)^(version = ")[^"]+(")'),
    ("src/memora/__init__.py", r'(__version__ = ")[^"]+(")'),
    ("apps/memora/package.json", r'("version": ")[^"]+(")'),
    ("apps/memora/src-tauri/Cargo.toml",
     r'(?s)(\[package\][^[]*?version = ")[^"]+(")'),
    ("apps/memora/src-tauri/tauri.conf.json", r'("version": ")[^"]+(")'),
    ("apps/memora/src-tauri/Cargo.lock",
     r'(name = "memora"\nversion = ")[^"]+(")'),
]


def main() -> int:
    # v0.17.2：$ 锚定——此前 "0.17.2abc"、"1.2.3.4" 这类非法号也放行，
    # 会把脏版本号写进全部 6 处文件
    if len(sys.argv) != 2 or not re.match(r"^\d+\.\d+\.\d+$", sys.argv[1]):
        print("用法：python scripts/bump_version.py <新版本号，如 0.8.0>")
        return 2
    new = sys.argv[1]

    # 第一遍：内存替换 + 校验
    staged: list[tuple[Path, bytes, bytes]] = []  # (路径, 新内容, 原内容)
    old_versions: set[str] = set()
    for rel, pattern in FILES:
        p = ROOT / rel
        orig = p.read_bytes()
        text = orig.decode("utf-8")
        hits = re.findall(pattern, text)
        if len(hits) != 1:
            print(f"FAIL: {rel} 匹配 {len(hits)} 处（应为 1），中止，未写任何文件")
            return 1
        m = re.search(pattern, text)
        # 版本段 = 匹配文本中 group(1) 与 group(2) 之间的内容
        ver = m.group(0)[len(m.group(1)):len(m.group(0)) - len(m.group(2))]
        old_versions.add(ver)
        new_text = re.sub(pattern, lambda mm: mm.group(1) + new + mm.group(2),
                          text, count=1)
        data = new_text.encode("utf-8")
        if data.startswith(b"\xef\xbb\xbf"):
            print(f"FAIL: {rel} 将产生 BOM，中止")
            return 1
        staged.append((p, data, orig))

    if len(old_versions) != 1:
        print(f"FAIL: 当前版本号不一致 {old_versions}，请先手工对齐")
        return 1

    # 第二遍：统一写入（v0.17.2：任一文件写入失败 → 回滚已写文件，
    # 不留半升级状态；此前写一半失败会让 6 处版本号分裂）
    old = old_versions.pop()
    # v0.17.5：单调性门禁——新版本必须严格大于当前版本。此前 0.17.4 →
    # 0.17.4（原地踏步）甚至降级都放行：重复 tag 推送冲突、发版机打出
    # 「新版本号更旧」的安装包。
    def _tup(v: str) -> tuple[int, int, int]:
        return tuple(int(x) for x in v.split("."))  # type: ignore[return-value]

    if _tup(new) <= _tup(old):
        print(f"FAIL: 新版本 {new} 未大于当前版本 {old}（发版必须单调递增）")
        return 1
    for idx, (p, data, _) in enumerate(staged):
        try:
            p.write_bytes(data)
        except OSError as e:
            print(f"FAIL: {p.relative_to(ROOT)} 写入失败：{e}")
            for rp, _, rorig in staged[:idx]:  # 按原始字节尽力回滚
                try:
                    rp.write_bytes(rorig)
                except OSError:
                    print(f"  警告: 回滚 {rp.relative_to(ROOT)} 失败，请手工恢复")
            return 1
        print(f"  {p.relative_to(ROOT)}: {old} -> {new}")
    print(f"OK: 已升级 {old} -> {new}（请运行 check_version_sync.py 验证）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
