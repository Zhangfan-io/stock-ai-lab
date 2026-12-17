"""``batch_analysis_prescreen`` 规则单测（与 AkShare 无关）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.batch_analysis_prescreen import extract_pe_pb, prescreen_batch_stock


@pytest.mark.parametrize(
    "name,pe,pb,expect_skip",
    [
        ("招商银行", 8.0, 1.0, True),
        ("某某银行H", 5.0, 0.8, True),
        ("贵州茅台", 8.0, 1.0, False),
        ("高估值股", 50.0, 11.0, True),
        ("仅PE高", 50.0, 2.0, False),
        ("仅PB高", 15.0, 15.0, False),
        ("边界PE", 40.0, 11.0, False),
        ("边界PB", 50.0, 10.0, False),
        ("*ST测试股", 10.0, 2.0, True),
        ("* ST测试股", 10.0, 2.0, True),
        ("ST华仪", 10.0, 2.0, True),
        ("sT微测", 10.0, 2.0, True),
        ("备注*号", 10.0, 2.0, True),
        ("＊全角星", 10.0, 2.0, True),
        ("ＳＴ全角", 10.0, 2.0, True),
        ("海螺水泥", 8.0, 1.0, True),
        ("上海机场", 8.0, 1.0, True),
        ("粤高速A", 8.0, 1.0, True),
        ("山西汾酒", 8.0, 1.0, True),
        ("酒鬼酒", 8.0, 1.0, True),
    ],
)
def test_prescreen_rules(
    name: str, pe: float | None, pb: float | None, expect_skip: bool
) -> None:
    r = prescreen_batch_stock(stock_name=name, pe=pe, pb=pb)
    assert (r.reject_reason is not None) == expect_skip


def test_star_reason_when_both_star_and_st() -> None:
    r = prescreen_batch_stock(stock_name="*ST混合", pe=1.0, pb=1.0)
    assert r.reject_reason is not None
    assert "星号" in (r.reject_reason or "")


def test_extract_pe_pb_prefers_dynamic_over_ttm() -> None:
    pe, pb = extract_pe_pb({"市盈率-动态": 12.0, "市盈率-TTM": 99.0, "市净率": "3.5"})
    assert pe == 12.0
    assert pb == 3.5


def test_extract_pe_pb_ttm_fallback() -> None:
    pe, pb = extract_pe_pb({"市盈率-TTM": 8.0, "市净率": 2.0})
    assert pe == 8.0
    assert pb == 2.0


def test_extract_missing_returns_none() -> None:
    pe, pb = extract_pe_pb({})
    assert pe is None and pb is None
