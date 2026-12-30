"""CI 冒烟测试（v0.17.5 M-7；v0.17.6 加固）：隔离环境拉起后端，探测健康、鉴权与核心端点。

700+ pytest 项覆盖「功能是否符合预期」；本脚本覆盖「进程能否真的起
来服务」——uvicorn 起不来、lifespan 崩溃、依赖装配断裂时，单测可以全
绿而应用根本打不开（历次审查中反复出现的真实事故形态）。

v0.17.6 加固（第五轮审查 R-L1/L2/L3、R-M3）：
- R-L1：以 MEMORA_DESKTOP=1 拉起（桌面模式）。此前桌面模式关闭，鉴权
  中间件/401 分支/token 注入链路零冒烟覆盖。现断言：无 token 访问受
  保护端点 → 401；GET / 取回注入的 token 后带 token 访问 → 200；
  鉴权豁免端点无 token → 200。「/」路由依赖前端 dist 产物——源码模式
  未构建前端时注入断言降级为警告跳过（打包冒烟 job 构建前端，全覆盖）。
- R-M3：--frozen-exe 参数指向 PyInstaller 产物 exe，复用同一套探测
  逻辑验证 frozen 分支（main.py 的 _MEIPASS/app 直传）与 Memora.spec
  打包结果（hiddenimports/datas/icon/excludes）；CI 打包冒烟 job
  （workflow_dispatch 手动触发）用它，不拖慢常规 push CI。
- R-L2：子进程输出由后台线程持续消费。此前 stdout=PIPE 无人读，后端
  就绪前输出超过管道缓冲（~64KB）会阻塞子进程写入 → 30s 超时假红。
- R-L3：子进程提前退出时换新端口重试（最多 3 次）。_free_port 的
  bind→close→真实监听再 bind 存在 TOCTOU 窗口，CI 低概率假红由重试
  兜底（提前退出即重试——端口竞争的最典型症状就是秒退）。

隔离承诺：随机空闲端口 + 独立临时数据目录 + 独立数据库文件，绝不触碰
8700 上的既有实例与用户真实数据。

用法：
    python scripts/smoke_test.py                     # 源码模式（uvicorn）
    python scripts/smoke_test.py --frozen-exe 路径   # frozen 模式（打包产物）
退出码：0 冒烟通过；1 失败（打印后端输出尾部便于诊断）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

_STARTUP_TIMEOUT = 30.0
# R-L3：子进程提前退出（疑似端口 TOCTOU 竞争）时的最大尝试次数
_MAX_ATTEMPTS = 3
# 「/」页注入的 token：window.__MEMORA_TOKEN__="<token>";（api/__init__.py）
_TOKEN_RE = re.compile(r'window\.__MEMORA_TOKEN__="([^"]+)"')
# 鉴权豁免端点（api/__init__.py _AUTH_EXEMPT_EXACT 中除 health 外的其余
# 三个；health 本身就是就绪探测）。Rust 壳的托盘/宠物/耳语轮询依赖它们
# 无 token 可达——桌面模式打不开即壳功能残废。
_EXEMPT_PATHS = (
    "/api/v1/proactive/last",
    "/api/v1/pet/state",
    "/api/v1/whisper/state",
)


def _free_port() -> int:
    """向 OS 要一个当前空闲的端口（bind 0 → 系统分配）。

    注意（R-L3）：bind→close 之后、真实监听 bind 之前存在窗口，端口可能
    被抢占；调用方以「子进程提前退出 → 换端口重试」兜底。
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _pump_output(pipe, sink: list[str]) -> None:
    """后台线程：持续把子进程输出读进 sink（R-L2）。

    stdout=PIPE 无人读时，输出超过管道缓冲（~64KB）会阻塞子进程写入，
    父进程则等到就绪超时——假红。行迭代在进程退出/管道关闭后自然结束；
    流已被关闭（terminate 竞态）时容忍 ValueError/OSError。
    """
    try:
        for line in pipe:
            sink.append(line)
    except (ValueError, OSError):
        pass


def _http(url: str, token: str | None = None, timeout: float = 5.0):
    """GET 请求，返回 (状态码, body 文本)。4xx/5xx 不上抛——冒烟要断言状态码。"""
    req = urllib.request.Request(url)
    if token is not None:
        req.add_header("X-Memora-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def _check_problems(base: str, health: dict) -> list[str]:
    """对已就绪的后端做全部断言，返回问题列表（空 = 通过）。"""
    problems: list[str] = []
    if health.get("app") != "Memora":
        problems.append(f"health.app={health.get('app')!r}")
    if not re.match(r"^\d+\.\d+\.\d+$", str(health.get("version", ""))):
        problems.append(f"health.version={health.get('version')!r}")

    # ── v0.17.6（R-L1）：桌面模式鉴权链路 ──
    # 无 token 访问受保护端点 → 401（鉴权中间件必须生效；此前桌面模式
    # 关闭，这条分支零覆盖）
    status, _ = _http(f"{base}/api/v1/stats")
    if status != 401:
        problems.append(
            f"无 token 访问 /api/v1/stats → HTTP {status}（期望 401，"
            "桌面模式鉴权未生效？）")
    # 豁免端点无 token → 200（Rust 壳托盘/宠物/耳语轮询依赖）
    for path in _EXEMPT_PATHS:
        status, _ = _http(f"{base}{path}")
        if status != 200:
            problems.append(f"豁免端点 {path} 无 token → HTTP {status}（期望 200）")

    # ── token 注入链路 ──
    # 「/」页含 __MEMORA_TOKEN__ 注入；带该 token 访问受保护端点 → 200，
    # 带错误 token → 401（防注入串号）。源码模式依赖 apps/memora/dist：
    # 未构建时「/」路由不存在（404），这组断言降级为警告跳过——打包冒烟
    # job 构建前端后 frozen exe 全覆盖。
    status, body = _http(f"{base}/")
    if status == 404:
        print("WARN: 「/」路由不存在（前端 dist 未构建），跳过 token 注入断言；"
              "401/豁免端点断言已生效")
    elif status != 200:
        problems.append(f"GET / → HTTP {status}（期望 200）")
    else:
        m = _TOKEN_RE.search(body)
        if not m:
            problems.append("GET / 页面未包含 __MEMORA_TOKEN__ 注入")
        else:
            token = m.group(1)
            status, _ = _http(f"{base}/api/v1/stats", token=token)
            if status != 200:
                problems.append(
                    f"带注入 token 访问 /api/v1/stats → HTTP {status}（期望 200）")
            status, _ = _http(f"{base}/api/v1/stats", token="wrong-token")
            if status != 401:
                problems.append(
                    f"带错误 token 访问 /api/v1/stats → HTTP {status}（期望 401）")
    return problems


def _attempt(make_cmd, port: int, env_base: dict[str, str]):
    """单次「拉起 + 探测」。

    返回 (outcome, detail, output_lines)：
    - ("pass", "", lines)   全部断言通过；
    - ("retry", "", lines)  子进程提前退出（疑似端口 TOCTOU，R-L3），
                            调用方应换端口重试；
    - ("fail", 原因, lines) 断言失败或就绪超时（不重试，直接终态）。
    output_lines 供调用方在终态失败时打印尾部诊断。
    """
    env = {**env_base, "MEMORA_PORT": str(port)}
    proc = subprocess.Popen(
        make_cmd(port),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output: list[str] = []
    pump = threading.Thread(
        target=_pump_output, args=(proc.stdout, output), daemon=True)
    pump.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 1) 等就绪：health 是鉴权豁免端点，桌面模式下无 token 也 200
        health: dict | None = None
        last_err = ""
        deadline = time.time() + _STARTUP_TIMEOUT
        while time.time() < deadline:
            if proc.poll() is not None:
                return "retry", "", output
            try:
                status, body = _http(f"{base}/api/v1/health", timeout=2)
                if status == 200:
                    health = json.loads(body)
                    break
                last_err = f"HTTP {status}"
            except Exception as e:  # 未就绪：继续等
                last_err = str(e)
            time.sleep(0.5)
        if health is None:
            # 超时不重试：不是端口竞争的症状，重试只浪费时间；输出尾部
            # 由调用方打印帮助诊断
            return "fail", (
                f"后端 {_STARTUP_TIMEOUT:.0f} 秒内未就绪（最后错误：{last_err}）"
            ), output

        # 2) 走 DB + 服务链的核心端点 + 鉴权/注入断言（lifespan 装配、
        # 存储可用性、桌面模式鉴权一次验证）
        problems = _check_problems(base, health)
        if problems:
            return "fail", "；".join(problems), output
        print(f"OK: 冒烟通过（端口 {port}，版本 {health['version']}，"
              "health/鉴权/注入/豁免端点均符合预期）")
        return "pass", "", output
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        pump.join(timeout=5)  # 等输出线程收尾，保证 output 完整可读


def _print_output_tail(output: list[str]) -> None:
    tail = "".join(output)[-2000:]
    if tail:
        print(f"---- 后端输出尾部 ----\n{tail}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Memora 后端冒烟测试（源码模式或 PyInstaller frozen 模式）")
    parser.add_argument(
        "--frozen-exe", default=None, metavar="PATH",
        help="PyInstaller 产物 exe 路径（frozen 模式，验证打包链路）；"
             "缺省为源码模式（uvicorn 拉起）")
    args = parser.parse_args()

    if args.frozen_exe:
        exe = Path(args.frozen_exe)
        if not exe.exists():
            print(f"FAIL: --frozen-exe 不存在: {exe}")
            return 1

        def make_cmd(port: int) -> list[str]:
            return [str(exe)]
    else:
        def make_cmd(port: int) -> list[str]:
            return [sys.executable, "-m", "uvicorn", "memora.api:app",
                    "--host", "127.0.0.1", "--port", str(port),
                    "--log-level", "warning"]

    # ignore_cleanup_errors（Windows 必需）：后端进程 terminate 后 sqlite
    # 的 -wal/-shm 文件句柄可能仍被 OS 短暂占用（进程句柄释放是异步的），
    # TemporaryDirectory 清理会 PermissionError 崩溃——冒烟结论已出，
    # 残留一个临时目录无关紧要，容忍即可（与 conftest R-L4 同思路）。
    with tempfile.TemporaryDirectory(
            prefix="memora-smoke-", ignore_cleanup_errors=True) as data_dir:
        env_base = {
            **os.environ,
            # v0.17.6（R-L1）：桌面模式——否则鉴权中间件不生效，401 分支
            # 与 token 注入链路零冒烟覆盖（frozen exe 因 sys.frozen 天然
            # 开启，此处显式设置让源码模式与壳真实行为一致）
            "MEMORA_DESKTOP": "1",
            "MEMORA_DATA_DIR": data_dir,
            "MEMORA_DB": str(Path(data_dir) / "smoke.db"),
        }
        last_output: list[str] = []
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            port = _free_port()
            outcome, reason, output = _attempt(make_cmd, port, env_base)
            last_output = output
            if outcome == "pass":
                return 0
            if outcome == "fail":
                _print_output_tail(output)
                print(f"FAIL: {reason}")
                return 1
            # retry（R-L3）：提前退出多为 _free_port 与真实 bind 之间的
            # 端口被抢占（TOCTOU），换端口重试
            if attempt < _MAX_ATTEMPTS:
                print(f"WARN: 第 {attempt} 次尝试后端提前退出"
                      f"（疑似端口竞争），换端口重试...")
        _print_output_tail(last_output)
        print(f"FAIL: 后端连续 {_MAX_ATTEMPTS} 次提前退出（输出尾部见上）")
        return 1


if __name__ == "__main__":
    sys.exit(main())
