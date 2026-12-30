"""CI 冒烟测试（v0.17.5 M-7）：隔离环境拉起后端，探测健康与核心端点。

700+ pytest 项覆盖「功能是否符合预期」；本脚本覆盖「进程能否真的起
来服务」——uvicorn 起不来、lifespan 崩溃、依赖装配断裂时，单测可以全
绿而应用根本打不开（历次审查中反复出现的真实事故形态）。

隔离承诺：随机空闲端口 + 独立临时数据目录 + 独立数据库文件，绝不触碰
8700 上的既有实例与用户真实数据。

用法：python scripts/smoke_test.py   （需在已安装本项目的环境运行）
退出码：0 冒烟通过；1 失败（打印后端输出尾部便于诊断）。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

_STARTUP_TIMEOUT = 30.0


def _free_port() -> int:
    """向 OS 要一个当前空闲的端口（bind 0 → 系统分配）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def main() -> int:
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="memora-smoke-") as data_dir:
        env = {
            **os.environ,
            "MEMORA_PORT": str(port),
            "MEMORA_DATA_DIR": data_dir,
            "MEMORA_DB": str(Path(data_dir) / "smoke.db"),
        }
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "memora.api:app",
             "--host", "127.0.0.1", "--port", str(port),
             "--log-level", "warning"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            base = f"http://127.0.0.1:{port}"
            health: dict | None = None
            last_err = ""
            deadline = time.time() + _STARTUP_TIMEOUT
            while time.time() < deadline:
                if proc.poll() is not None:
                    out = (proc.stdout.read() if proc.stdout else "")[-2000:]
                    print(f"FAIL: 后端进程提前退出"
                          f"（code={proc.returncode}）：\n{out}")
                    return 1
                try:
                    with urllib.request.urlopen(  # noqa: S310
                            f"{base}/api/v1/health", timeout=2) as r:
                        health = json.loads(r.read().decode("utf-8"))
                    break
                except Exception as e:  # 未就绪：继续等
                    last_err = str(e)
                    time.sleep(0.5)
            if health is None:
                print(f"FAIL: 后端 {_STARTUP_TIMEOUT:.0f} 秒内未就绪"
                      f"（最后错误：{last_err}）")
                return 1

            problems: list[str] = []
            if health.get("app") != "Memora":
                problems.append(f"health.app={health.get('app')!r}")
            if not re.match(r"^\d+\.\d+\.\d+$", str(health.get("version", ""))):
                problems.append(f"health.version={health.get('version')!r}")
            # 走 DB + 服务链的核心端点（lifespan 装配、存储可用性一次验证）
            for path in ("/api/v1/stats", "/api/v1/sessions"):
                try:
                    with urllib.request.urlopen(  # noqa: S310
                            base + path, timeout=5) as r:
                        if r.status != 200:
                            problems.append(f"{path} → HTTP {r.status}")
                except Exception as e:
                    problems.append(f"{path} → {e}")
            if problems:
                print("FAIL: " + "；".join(problems))
                return 1
            print(f"OK: 冒烟通过（端口 {port}，版本 {health['version']}，"
                  "health/stats/sessions 均 200）")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    sys.exit(main())
