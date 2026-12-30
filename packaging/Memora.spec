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
    # v0.17.6（R-L15）：排除 numpy/pandas/scipy 是隐式约束——已核实当前
    # src 无 numpy/pandas 导入（sherpa-onnx 纯 ctypes，不传递依赖 numpy），
    # 排除无实际影响。但若未来某依赖传递引入 numpy，excludes 会在 Analysis
    # 阶段静默不收集，frozen 运行时才 ImportError。验证方法：
    # ① grep src/ 与 packaging/ 确认无 numpy/pandas 导入；② 打包后跑
    # frozen 冒烟（scripts/smoke_test.py --frozen-exe），启动/lifespan
    # 装配即暴露缺模块。若确需 numpy，从这里移除并重新验证包体大小。
    excludes=["tkinter", "matplotlib", "numpy", "pandas", "scipy",
              "PyQt5", "PySide6", "IPython", "jupyter",
              # v0.17.2：开发期类型检查工具，运行期无用（约 50MB）
              "mypy", "mypy.platform", "mypy.extensions"],
    noarchive=False,
)

pyz = PYZ(a.pure)

# ── v0.17.5：EXE 版本资源 ──
# 无版本信息时文件属性/任务管理器显示空版本，用户反馈问题时报不出
# 自己跑的是哪个版本。版本号从 pyproject.toml 动态读取（单一事实源，
# check_version_sync 保证 6 处一致），打包时生成 VS 版本信息文件。
def _exe_version_text() -> str:
    import re

    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"(\d+)\.(\d+)\.(\d+)"', text, re.M)
    if m is None:
        # v0.17.6（R-L14）：失配即构建期报错——此前静默回退 (0,0,0)，
        # 版本格式漂移（如加预发布后缀 1.2.3-rc1）会打出版本 0.0.0 的
        # exe 且几乎无法察觉；构建期报错优于静默错版本。
        raise RuntimeError(
            "无法从 pyproject.toml 提取 X.Y.Z 版本号（exe 版本资源需要）；"
            "版本格式若已漂移，请同步更新 packaging/Memora.spec 中的正则")
    major, minor, patch = (int(g) for g in m.groups())
    nums = (major, minor, patch, 0)
    dot = ".".join(str(x) for x in nums)
    return f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={nums},
    prodvers={nums},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable('080404B0', [
        StringStruct('CompanyName', 'Memora'),
        StringStruct('FileDescription', 'Memora local-first memory companion'),
        StringStruct('FileVersion', '{dot}'),
        StringStruct('InternalName', 'Memora'),
        StringStruct('OriginalFilename', 'Memora.exe'),
        StringStruct('ProductName', 'Memora'),
        StringStruct('ProductVersion', '{dot}'),
      ])
    ]),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""


_version_file = ROOT / "dist-package" / "memora-version.txt"
_version_file.parent.mkdir(parents=True, exist_ok=True)
_version_file.write_text(_exe_version_text(), encoding="utf-8")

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
    # console=True 保留（v0.17.5 评估结论）：直接双击/便携运行的用户需要
    # 启动横幅与「关窗即停」的可见反馈；Tauri 壳路径以 CREATE_NO_WINDOW
    # 拉起、根本不显示控制台，两者不冲突。改 windowed 反而让手动运行的
    # 启动期崩溃完全不可见（无窗口无日志入口）。
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "packaging" / "memora.ico"),
    version=str(_version_file),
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
