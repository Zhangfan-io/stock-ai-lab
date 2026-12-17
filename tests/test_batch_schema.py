"""批量分析请求体与 MAX_BATCH_ANALYZE_STOCKS 一致。"""
from __future__ import annotations

import os
import sys

import pytest
from pydantic import ValidationError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


def test_batch_unlimited_when_env_unset(monkeypatch):
    from app.config import get_settings
    from app.schemas import BatchAnalyzeRequest

    monkeypatch.delenv("MAX_BATCH_ANALYZE_STOCKS", raising=False)
    get_settings.cache_clear()

    ids = list(range(1, 25))
    BatchAnalyzeRequest(prompt_version_id=1, stock_ids=ids)
    get_settings.cache_clear()


def test_batch_analyze_rejects_when_env_capped(monkeypatch):
    from app.config import get_settings
    from app.schemas import BatchAnalyzeRequest

    monkeypatch.setenv("MAX_BATCH_ANALYZE_STOCKS", "3", prepend=False)
    get_settings.cache_clear()

    BatchAnalyzeRequest(prompt_version_id=1, stock_ids=[1, 2, 3])
    with pytest.raises(ValidationError) as exc:
        BatchAnalyzeRequest(prompt_version_id=1, stock_ids=[1, 2, 3, 4])
    assert "批量分析最多允许" in str(exc.value)
    get_settings.cache_clear()


def test_batch_analyze_allows_five_when_env_is_five(monkeypatch):
    from app.config import get_settings
    from app.schemas import BatchAnalyzeRequest

    monkeypatch.setenv("MAX_BATCH_ANALYZE_STOCKS", "5", prepend=False)
    get_settings.cache_clear()

    BatchAnalyzeRequest(prompt_version_id=1, stock_ids=[1, 2, 3, 4, 5])
    with pytest.raises(ValidationError):
        BatchAnalyzeRequest(prompt_version_id=1, stock_ids=[1, 2, 3, 4, 5, 6])
    get_settings.cache_clear()


def test_batch_analyze_unique_ids_count_toward_cap(monkeypatch):
    from app.config import get_settings
    from app.schemas import BatchAnalyzeRequest

    monkeypatch.setenv("MAX_BATCH_ANALYZE_STOCKS", "3", prepend=False)
    get_settings.cache_clear()
    req = BatchAnalyzeRequest(prompt_version_id=1, stock_ids=[1, 1, 2, 3])
    assert req.stock_ids == [1, 2, 3]
    get_settings.cache_clear()
