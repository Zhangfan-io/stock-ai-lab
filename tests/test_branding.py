"""Attribution & repository metadata tests."""

from __future__ import annotations

from app.branding import AUTHOR, DISCLAIMER, PROJECT_NAME, REPO_URL, attribution_block, with_attribution


def test_branding_constants():
    assert AUTHOR == "zhangfan"
    assert REPO_URL == "https://github.com/Zhangfan-io/stock-ai-lab"
    assert PROJECT_NAME == "AI Stock Lab"


def test_with_attribution_keeps_body_and_appends_signature():
    out = with_attribution("hello")
    assert out.startswith("hello\n")
    assert "Copyright (c) 2026 zhangfan" in out
    assert "SPDX-License-Identifier: MIT" in out
    assert REPO_URL in out
    assert "AI Stock Lab v1.0.0" in out
    assert DISCLAIMER in out
    assert out.endswith(attribution_block())
    assert with_attribution("") == attribution_block()


def test_index_page_contains_author_repo_and_footer():
    from fastapi.testclient import TestClient

    from app.main import app

    r = TestClient(app).get("/")
    assert r.status_code == 200
    assert "zhangfan" in r.text
    assert REPO_URL in r.text
    assert 'class="site-footer"' in r.text
    assert 'name="author" content="zhangfan"' in r.text


def test_openapi_mentions_author_and_repo():
    from app.main import app

    schema = app.openapi()
    info = schema["info"]
    assert info["contact"]["name"] == "zhangfan"
    assert info["contact"]["url"] == REPO_URL
    assert REPO_URL in info["description"]
