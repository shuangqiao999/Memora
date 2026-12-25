"""生成 Tauri 桌面壳所需的全套图标（PNG + ICO）。

复用 make_icon.py 的绘制逻辑，输出到 apps/memora/src-tauri/icons/。
用法：python packaging/make_app_icons.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image

from make_icon import draw  # 同目录模块

OUT_DIR = Path(__file__).parent.parent / "apps" / "memora" / "src-tauri" / "icons"
ICO_SIZES = [16, 24, 32, 48, 64, 128, 256]


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # PNG（Tauri bundle 配置要求）
    for name, size in [("32x32.png", 32), ("128x128.png", 128),
                       ("128x128@2x.png", 256), ("icon.png", 512)]:
        img = draw(size)
        if size != 512:
            img = img.resize((size, size), Image.LANCZOS)
        img.save(OUT_DIR / name)
        print(f"  {name} ({size}x{size})")

    # ico（多尺寸合一，供 NSIS/窗口/托盘使用）
    images = [draw(s) for s in ICO_SIZES]
    images[0].save(
        OUT_DIR / "icon.ico",
        format="ICO",
        sizes=[(s, s) for s in ICO_SIZES],
        append_images=images[1:],
    )
    print(f"  icon.ico ({len(ICO_SIZES)} sizes)")
    print(f"输出目录：{OUT_DIR}")


if __name__ == "__main__":
    main()
