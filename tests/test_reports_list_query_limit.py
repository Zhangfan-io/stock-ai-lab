"""GET /api/reports 的 limit 须与前端大批量拉取一致（避免 le=500 时 422）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _reload_app_modules() -> None:
    for key in list(sys.modules):
        if key != "app" and key.startswith("app."):
            sys.modules.pop(key, None)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_reports_list_accepts_limit_above_500(tmp_path, monkeypatch):
    db_url = "sqlite:///" + str((tmp_path / "limit.db").resolve()).replace("\\", "/")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.chdir(PROJECT_ROOT)

    from app.config import get_settings

    get_settings.cache_clear()
    _reload_app_modules()

    from fastapi.testclient import TestClient

    from app.main import REPORTS_LIST_QUERY_MAX, app

    with TestClient(app) as c:
        r = c.get("/api/reports", params={"limit": REPORTS_LIST_QUERY_MAX})
        assert r.status_code == 200, r.text
        assert isinstance(r.json(), list)

        bad = c.get("/api/reports", params={"limit": REPORTS_LIST_QUERY_MAX + 1})
        assert bad.status_code == 422
