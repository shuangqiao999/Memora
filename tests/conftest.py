"""pytest 共享配置 — 必须在导入任何 memora 模块前把数据目录指向临时目录，
避免测试污染真实 data/（config 为导入期读取环境变量的单例）。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="memora-test-"))
os.environ["MEMORA_DATA_DIR"] = str(_TMP)
os.environ["MEMORA_DB"] = str(_TMP / "memora-test.db")

import pytest  # noqa: E402  （必须在环境变量设置之后导入被测包）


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
