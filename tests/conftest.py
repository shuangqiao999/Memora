"""pytest 共享配置 — 必须在导入任何 memora 模块前把数据目录指向临时目录，
避免测试污染真实 data/（config 为导入期读取环境变量的单例）。"""
from __future__ import annotations

import contextlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="memora-test-"))
os.environ["MEMORA_DATA_DIR"] = str(_TMP)
os.environ["MEMORA_DB"] = str(_TMP / "memora-test.db")

import pytest  # noqa: E402  （必须在环境变量设置之后导入被测包）


@pytest.fixture(scope="session", autouse=True)
def _cleanup_session_tmp():
    """会话结束清理临时数据目录（v0.17.6 R-L4）。

    上面的 mkdtemp 此前从不清理——开发机跑几百次测试就累积几百个临时
    目录。两层尽力而为：
    1. 先关模块级 app 的 DB 连接——memora.api 导入期 `app = create_app()`
       建的 Services 全程持有 _TMP/memora-test.db 句柄，Windows 下打开
       的文件删不掉，不关则每次残留一个 .db；仅在模块已导入时处理
       （避免清理期反向建连）。
    2. shutil.rmtree(ignore_errors=True) 容忍其余句柄占用/权限失败
       （残留优于报错炸掉整个会话的收尾）。
    """
    yield
    api_mod = sys.modules.get("memora.api")
    if api_mod is not None:
        with contextlib.suppress(Exception):  # 清理尽力而为，失败交给 rmtree 容忍
            api_mod.app.state.services.close()
    shutil.rmtree(_TMP, ignore_errors=True)


@pytest.fixture()
def client(tmp_path):
    """全局 API 测试客户端（v0.9.0 起共享；个别文件可局部覆盖）。"""
    from fastapi.testclient import TestClient

    from memora.api import create_app
    from memora.services.container import Services

    svc = Services(data_dir=tmp_path, db_path=tmp_path / "client.db")
    app = create_app(svc)
    with TestClient(app) as c:
        yield c
    svc.close()
