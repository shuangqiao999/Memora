# -*- mode: python ; coding: utf-8 -*-
"""Memora PyInstaller 打包配置（onedir 模式，PyInstaller 6.x 语法）。

构建：pyinstaller packaging/Memora.spec --noconfirm
产物：dist-package/Memora/Memora.exe
"""
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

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

# ── v0.11.0：本地语音识别（sherpa-onnx，完全离线）──
# 依赖为可选组（pip install sherpa-onnx），未安装时跳过——打出的包
# 无语音功能但其余照常（asr.available() 返回 False，前端按钮自动禁用）。
# 模型文件由 packaging/fetch_asr_model.py 预先下载（不入 git）。
hiddenimports_extra: list[str] = []
binaries_extra: list = []
asr_model_dir = ROOT / "packaging" / "models" / "asr"
try:
    import sherpa_onnx  # noqa: F401  # 仅探测可导入性
except ImportError:
    sherpa_onnx = None
if sherpa_onnx is not None:
    hiddenimports_extra = ["sherpa_onnx", "sherpa_onnx.lib"]
    # 原生库：_sherpa_onnx pyd + onnxruntime.dll + sherpa-onnx-c-api.dll 等
    binaries_extra = collect_dynamic_libs("sherpa_onnx")
    if (asr_model_dir / "model.int8.onnx").exists() and \
            (asr_model_dir / "tokens.txt").exists():
        datas.append((str(asr_model_dir), "models/asr"))
    else:
        print("警告: 未找到 ASR 模型（packaging/models/asr），"
              "本次打包不含语音识别。先执行 packaging/fetch_asr_model.py")
else:
    print("警告: 未安装 sherpa-onnx，本次打包不含语音识别"
          "（pip install sherpa-onnx 后重新打包）")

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
    # QQ 机器人（bot/qq_bot.py 内延迟导入 botpy；qq-botpy-sdk fork 的
    # botpy/__init__ 走 importlib 懒导出，静态分析追不到，须显式列出
    # 运行时可达的入口模块；其余子模块由 client/api 的静态导入链自动收集）
    "botpy",
    "botpy.api",
    "botpy.client",
    "botpy.configuration",
    "botpy.connection",
    "botpy.flags",
    "botpy.gateway",
    "botpy.http",
    "botpy.logging",
    "botpy.message",
    "botpy.middleware",
    "botpy.robot",
    # fork 传输层用 httpx-ws（官方 SDK 的 aiohttp 已移除）
    "httpx_ws",
    "wsproto",
]
hiddenimports += hiddenimports_extra

a = Analysis(
    [str(ROOT / "packaging" / "entry_memora.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries_extra,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "scipy",
              "PyQt5", "PySide6", "IPython", "jupyter",
              # v0.17.2：开发期类型检查工具，运行期无用（约 50MB）
              "mypy", "mypy.platform", "mypy.extensions"],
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
