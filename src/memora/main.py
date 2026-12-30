"""Memora 启动入口（打包后可用 `memora` 命令；PyInstaller 冻结后直接运行 exe）。"""
from __future__ import annotations

import contextlib
import sys
import threading
import time


def _setup_file_logging() -> None:
    """memora logger 文件日志（v0.17.5：轮转 2MB × 3 份）。

    此前应用 logger 无任何处理器：INFO 级日志被静默丢弃（lastResort
    只输出 WARNING+ 到 stderr），打包版更是完全无落盘日志——出问题
    无痕迹可查。写入数据目录 logs/memora.log；脱敏过滤器在安装处理器
    后幂等补装（create_app 启动时也会装一次，双保险）。
    日志配置失败绝不阻断启动（宁可没有文件日志，不可没有服务）。
    """
    import logging
    from logging.handlers import RotatingFileHandler
    from pathlib import Path

    from .config import config
    from .core.logmask import install_mask_filter

    try:
        log_dir = Path(config.data_dir) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        lg = logging.getLogger("memora")
        if not any(isinstance(h, RotatingFileHandler) for h in lg.handlers):
            handler = RotatingFileHandler(
                log_dir / "memora.log", maxBytes=2 * 1024 * 1024,
                backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s"))
            lg.addHandler(handler)
        lg.setLevel(logging.INFO)
        install_mask_filter()
    except Exception:
        pass


def _open_browser_when_ready(port: int, timeout_s: float = 30.0) -> None:
    """后台线程：等待本地服务就绪后自动打开默认浏览器（仅打包版使用）。"""
    import urllib.request
    import webbrowser

    def _wait() -> None:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                urllib.request.urlopen(  # noqa: S310
                    f"http://127.0.0.1:{port}/api/v1/health", timeout=1)
                webbrowser.open(f"http://127.0.0.1:{port}/")
                return
            except Exception:
                time.sleep(0.5)

    threading.Thread(target=_wait, daemon=True).start()


def main() -> None:
    import os

    import uvicorn

    from .config import config

    # v0.17.5：文件日志先行（uvicorn 启动前的应用日志也能落盘）
    _setup_file_logging()

    # 桌面模式：由 Tauri 壳以内置 sidecar 方式拉起（CREATE_NO_WINDOW），
    # 不打开浏览器、不打印控制台横幅——界面由桌面窗口承载。
    desktop_mode = os.environ.get("MEMORA_DESKTOP", "") == "1"

    if getattr(sys, "frozen", False):
        # 冻结环境：直接传 app 对象（字符串导入在打包后不可靠）
        from .api import app

        if not desktop_mode:
            import ctypes

            with contextlib.suppress(Exception):
                # getattr 取 windll：Windows 专属属性，Linux 的 typeshed
                # 不含它（mypy attr-defined）；非 Windows 上 AttributeError
                # 由下方 suppress 吞掉，运行时语义不变。B009 为预期违例：
                # 常量属性 getattr 正是跨平台安全访问的本意
                getattr(ctypes, "windll").kernel32.SetConsoleTitleW(  # noqa: B009
                    "Memora 本地服务（关闭此窗口即可退出）")
            print("=" * 52)
            print("  Memora 正在启动：http://127.0.0.1:"
                  f"{config.port}  （浏览器将自动打开）")
            print(f"  数据目录：{config.data_dir}")
            print("  关闭本窗口即可停止服务")
            print("=" * 52)
            _open_browser_when_ready(config.port)
        uvicorn.run(app, host=config.host, port=config.port, log_level="info")
    else:
        uvicorn.run(
            "memora.api:app",
            host=config.host,
            port=config.port,
            log_level="info",
        )


if __name__ == "__main__":
    main()
