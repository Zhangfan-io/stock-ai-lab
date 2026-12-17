"""pytest 公共约束。

- 默认禁止真实 AI HTTP，避免误调 DeepSeek 产生费用。需要走 ``AIProvider.generate_report`` 真实拼装路径的
  用例，应 ``delenv("SKIP_AI_API")`` 并用客户端桩。
- 每个用例的落盘根 ``APP_DATA_DIR`` 指向自己的 ``tmp_path/data``；会话结束时检查项目 ``data/`` 没被写入。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("SKIP_AI_API", "1")
# 测试默认不读本地 config.local.json，避免真实 Key/个人配置影响用例。
os.environ.setdefault("APP_CONFIG_FILE", "")
# 行情磁盘缓存会让「TTL 过期应重拉」一类用例命中旧文件；需要它的用例自己打开。
os.environ.setdefault("MARKET_DISK_CACHE", "0")

PROJECT_DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def _clear_settings_cache() -> None:
    """HTTP 测试会 reload ``app.config``；必须清「当前」lru_cache，避免 DATABASE_URL 串到后续用例。"""
    try:
        from app.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass


def _snapshot(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(p.relative_to(root)) for p in root.rglob("*")}


@pytest.fixture(scope="session", autouse=True)
def _project_data_dir_untouched():
    before = _snapshot(PROJECT_DATA_DIR)
    yield
    leaked = sorted(_snapshot(PROJECT_DATA_DIR) - before)
    assert not leaked, f"测试写进了项目 data/ 目录（应写 APP_DATA_DIR）: {leaked[:10]}"


@pytest.fixture(autouse=True)
def _isolate_app_state(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path / "data"))
    _clear_settings_cache()
    yield
    _clear_settings_cache()
