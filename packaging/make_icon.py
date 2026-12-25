"""生成 Memora 应用图标（琥珀色圆角方块 + 白色 M，呼应 Tailwind amber 主题）。

用法：python packaging/make_icon.py  →  输出 packaging/memora.ico
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).parent / "memora.ico"
SIZES = [16, 24, 32, 48, 64, 128, 256]

AMBER = (217, 119, 6)      # amber-600
AMBER_DARK = (180, 83, 9)  # amber-700
WHITE = (255, 251, 235)    # amber-50


def _find_font(size: int):
    candidates = [
        r"C:\Windows\Fonts\msyhbd.ttc",   # 微软雅黑 Bold
        r"C:\Windows\Fonts\segoeuib.ttf",  # Segoe UI Bold
        r"C:\Windows\Fonts\arialbd.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def draw(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 圆角方块（上下渐变近似：画两块）
    r = max(2, size // 6)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=r, fill=AMBER_DARK)
    d.rounded_rectangle([0, 0, size - 1, int(size * 0.72)], radius=r, fill=AMBER)
    # 字母 M
    font = _find_font(int(size * 0.62))
    bbox = d.textbbox((0, 0), "M", font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    d.text(((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1]),
           "M", font=font, fill=WHITE)
    return img


def main() -> None:
    images = [draw(s) for s in SIZES]
    images[0].save(
        OUT,
        format="ICO",
        sizes=[(s, s) for s in SIZES],
        append_images=images[1:],
    )
    print(f"已生成 {OUT}")


if __name__ == "__main__":
    main()
