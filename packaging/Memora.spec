# -*- mode: python ; coding: utf-8 -*-
"""Memora PyInstaller 打包配置（onedir 模式，PyInstaller 6.x 语法）。

构建：pyinstaller packaging/Memora.spec --noconfirm
产物：dist-package/Memora/Memora.exe
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH).parent  # 项目根目录

# ── 需要随包携带的数据 ──
datas = [
    # 前端构建产物（apps/memora 需先 npm run build）
    (str(ROOT / "apps" / "memora" / "dist"), "memora_web"),
    # 危机关键词与转介资源 JSON
    (str(ROOT / "src" / "memora" / "data"), "memora/data"),
]
# certifi CA 证书（httpx 走 HTTPS 调用模型 API 时需要）
datas += collect_data_files("certifi")
# sqlite-vec 的 vec0 扩展库（向量索引；缺失时后端自动降级为字面检索）
datas += collect_data_files("sqlite_vec")

hiddenimports = [
    # uvicorn 动态导入的协议/循环实现
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    # 函数内动态导入，PyInstaller 静态分析收集不到
    "sqlite_vec",
    # QQ 机器人（bot/qq_bot.py 内延迟导入 botpy）
    "botpy",
    "botpy.api",
    "botpy.client",
    "botpy.connection",
    "botpy.flags",
    "botpy.gateway",
    "botpy.http",
    "botpy.logging",
    "botpy.message",
    "botpy.robot",
    "aiohttp",
]

a = Analysis(
    [str(ROOT / "packaging" / "entry_memora.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "scipy",
              "PyQt5", "PySide6", "IPython", "jupyter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Memora",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "packaging" / "memora.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Memora",
)
