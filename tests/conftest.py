"""pytest 共享配置 — 必须在导入任何 memora 模块前把数据目录指向临时目录，
避免测试污染真实 data/（config 为导入期读取环境变量的单例）。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="memora-test-"))
os.environ["MEMORA_DATA_DIR"] = str(_TMP)
os.environ["MEMORA_DB"] = str(_TMP / "memora-test.db")
