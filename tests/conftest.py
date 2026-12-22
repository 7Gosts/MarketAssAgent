from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = REPO_ROOT / "runtime"
SRC_ROOT = REPO_ROOT / "src"

for path in (str(RUNTIME_ROOT), str(SRC_ROOT), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)


@pytest.fixture(autouse=True)
def block_production_database(monkeypatch):
    """测试默认不能连接真实数据库：没有替换 get_session 的测试会在这里直接失败，而不是写入生产数据。"""
    if os.getenv("MARKETASSAGENT_TEST_ALLOW_POSTGRES") == "1":
        return
    def refuse():
        raise RuntimeError("测试不能连接真实数据库：请在测试里替换 get_session（或相关的数据库入口）")

    monkeypatch.setattr("infrastructure.persistence.db.get_postgres_dsn", refuse)
