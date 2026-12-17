"""StockThinkInfoFetcher 离线单测：规范化列名、报告期选择、无成交量日线。"""
from __future__ import annotations

import contextlib
import os
import sys
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.stock_think_info_fetcher import (  # noqa: E402
    StockThinkInfoFetcher,
    disclosure_deadline,
    filter_published_financials,
    financial_table_for_prompt,
    is_live_cutoff,
    top10_period_candidates,
)
from app.utils import (  # noqa: E402
    normalize_zh_a_stock_code_6digit,
    standardize_zh_a_daily_df,
)


def test_normalize_zfill_and_strip_prefix():
    assert normalize_zh_a_stock_code_6digit("sz000001") == "000001"
    assert normalize_zh_a_stock_code_6digit("SH600036") == "600036"
    assert normalize_zh_a_stock_code_6digit("2594") == "002594"


def test_normalize_invalid():
    with pytest.raises(ValueError):
        normalize_zh_a_stock_code_6digit("xxx")


def test_standardize_daily_english_columns():
    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=5),
            "open": [1.0] * 5,
            "close": [10, 11, 12, 13, 14],
            "high": [2.0] * 5,
            "low": [0.5] * 5,
            "volume": [1000.0] * 5,
        }
    )
    out = standardize_zh_a_daily_df(df)
    assert list(out.columns) == ["日期", "开盘", "收盘", "最高", "最低", "成交量"]
    assert len(out) == 5


def test_standardize_daily_amount_only_with_volume():
    """新浪 volume+amount：amount 是成交额；腾讯只有 amount：那是成交量（手），不能当成交额。"""
    base = {"date": pd.date_range("2026-01-01", periods=2), "close": [10.0, 11.0]}
    sina = standardize_zh_a_daily_df(pd.DataFrame({**base, "volume": [100.0, 200.0], "amount": [1e3, 2.2e3]}))
    assert sina["成交额"].tolist() == [1e3, 2.2e3]
    tx = standardize_zh_a_daily_df(pd.DataFrame({**base, "amount": [5.0, 6.0]}))
    assert "成交额" not in tx.columns and tx["成交量"].eq(0).all()


def test_disclosure_deadlines():
    assert disclosure_deadline(date(2026, 3, 31)) == date(2026, 4, 30)
    assert disclosure_deadline(date(2026, 6, 30)) == date(2026, 8, 31)
    assert disclosure_deadline(date(2026, 9, 30)) == date(2026, 10, 31)
    assert disclosure_deadline(date(2025, 12, 31)) == date(2026, 4, 30)
    assert disclosure_deadline(date(2026, 5, 15)) is None


@pytest.mark.parametrize(
    ("as_of", "live", "expected"),
    [
        # 季末当天（三季报不可能已出）→ 半年报
        (date(2026, 9, 30), True, ["20260630"]),
        (date(2026, 9, 30), False, ["20260630"]),
        # 三季报披露期内：实时先试三季报再退半年报；历史只给期限已过的半年报
        (date(2026, 10, 20), True, ["20260930", "20260630"]),
        (date(2026, 10, 20), False, ["20260630"]),
        # 4 月下旬：年报、一季报期限都未到 → 历史只能用上年三季报
        (date(2026, 4, 28), False, ["20250930"]),
        (date(2026, 4, 28), True, ["20260331", "20251231", "20250930"]),
        (date(2026, 5, 1), False, ["20260331"]),
    ],
)
def test_top10_period_candidates(as_of, live, expected):
    assert top10_period_candidates(as_of, live=live) == expected


def test_top10_period_env_override(monkeypatch):
    monkeypatch.setenv("TOP10_SHAREHOLDER_DATE", "20241231")
    assert top10_period_candidates(date(2026, 9, 30), live=True) == ["20241231"]


def test_realtime_cutoff_tolerates_one_day():
    today = date(2026, 9, 30)
    assert is_live_cutoff(today, today)
    assert is_live_cutoff(date(2026, 9, 29), today)
    assert not is_live_cutoff(date(2026, 9, 28), today)


def test_financial_table_for_prompt_is_compact_and_transposed():
    df = pd.DataFrame(
        {
            "日期": [date(2025, 3, 31), date(2025, 12, 31), date(2025, 6, 30)],
            "净资产收益率(%)": [10.061234, 33.65, 19.0321],
            "每股净资产_调整后(元)": [216.32234, 195.3554, 1899.75],
            "全空指标": [float("nan")] * 3,
            "部分空": [1.5, None, 2.0],
        }
    )
    text = financial_table_for_prompt(df)
    lines = text.splitlines()
    # 表头是报告期（新→旧），每行一个指标
    assert lines[0].split() == ["报告期", "2025-12-31", "2025-06-30", "2025-03-31"]
    body = {ln.split()[0]: ln.split()[1:] for ln in lines[1:]}
    assert body["净资产收益率(%)"] == ["33.65", "19.03", "10.06"]
    assert body["每股净资产_调整后(元)"] == ["195.4", "1900", "216.3"]
    assert body["部分空"] == ["-", "2", "1.5"]
    assert "全空指标" not in text


def test_financial_table_money_in_yi_and_wan():
    df = pd.DataFrame(
        {
            "日期": [date(2026, 6, 30), date(2025, 12, 31)],
            "总资产(元)": [399137072925.0, 391371999819.0],
            "2-3年以内预付货款(元)": [15880749.0, -21198239.0],
            "利息支付倍数": [-860.1, -1018.0],
        }
    )
    body = {ln.split()[0]: ln.split()[1:] for ln in financial_table_for_prompt(df).splitlines()[1:]}
    assert body["总资产(元)"] == ["3991亿", "3914亿"]
    assert body["2-3年以内预付货款(元)"] == ["1588万", "-2120万"]
    assert body["利息支付倍数"] == ["-860.1", "-1018"]


def test_financial_summary_drops_empty_columns_and_formats_compactly():
    df = pd.DataFrame(
        {
            "日期": [date(2025, 12, 31), date(2026, 6, 30)],
            "净资产收益率(%)": [19.8712, 8.94],
            "销售毛利率(%)": [float("nan")] * 2,
            "销售净利率(%)": [16.93361, None],
        }
    )
    text = StockThinkInfoFetcher()._financial_summary(df).to_string(index=False)
    assert "销售毛利率" not in text and "NaN" not in text
    lines = text.splitlines()
    assert lines[1].split() == ["2026-06-30", "8.94", "-"]
    assert lines[2].split() == ["2025-12-31", "19.87", "16.93"]
    assert StockThinkInfoFetcher()._financial_summary(df[["日期", "销售毛利率(%)"]]).empty


def test_financial_table_for_prompt_keeps_unparseable_period_labels():
    df = pd.DataFrame({"报告期": ["2024年年报", "2025年年报"], "净资产收益率(%)": [8.0, 9.0]})
    text = financial_table_for_prompt(df)
    assert "2024年年报" in text and "2025年年报" in text


def test_filter_published_financials_realtime_keeps_everything():
    df = pd.DataFrame({"日期": [date(2026, 3, 31)], "x": [1]})
    out, note = filter_published_financials(df, date(2026, 4, 1), live=True)
    assert len(out) == 1 and note is None


def test_filter_published_financials_unparseable_periods_kept_with_note():
    df = pd.DataFrame({"报告期": ["2024年年报", "2025年年报"], "x": [1, 2]})
    out, note = filter_published_financials(df, date(2026, 4, 1), live=False)
    assert len(out) == 2
    assert "无法解析" in note


def test_standardize_daily_uses_close_alias():
    df = pd.DataFrame(
        {
            "数据日期": pd.date_range("2026-01-01", periods=5),
            "当日收盘价": [10.0, 11.0, 12.0, 13.0, 14.0],
            "成交量": [1000.0] * 5,
        }
    )
    out = standardize_zh_a_daily_df(df)
    assert not out["收盘"].isna().all()
    assert (out["开盘"] == out["收盘"]).all() and (out["最高"] == out["收盘"]).all()


def test_standardize_datetime_index():
    ix = pd.date_range("2026-01-01", periods=3)
    df = pd.DataFrame({"close": [1.0, 2.0, 3.0], "volume": [1.0, 1.0, 1.0]}, index=ix)
    out = standardize_zh_a_daily_df(df)
    assert not out.empty
    assert "日期" in out.columns


def test_format_symbol():
    f = StockThinkInfoFetcher()
    assert f.format_symbol("600036") == "sh600036"
    assert f.format_symbol("000001") == "sz000001"


def test_collect_close_only_daily_keeps_rows_and_nulls_volume(monkeypatch):
    """东财估值表只有收盘价、没有成交量：行不能被删，量能字段给 null，并写警告。"""
    import app.services.stock_think_info_fetcher as mod

    monkeypatch.setattr(StockThinkInfoFetcher, "_backoff", lambda self, attempt, quick=False: None)
    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)

    dates = pd.date_range(end=datetime(2026, 4, 28), periods=200, freq="B")
    value_em = pd.DataFrame(
        {"数据日期": dates, "当日收盘价": np.linspace(10.0, 20.0, 200), "总市值": 1e12, "PE(TTM)": 8.0, "市净率": 0.9}
    )
    monkeypatch.setattr(mod.ak, "stock_financial_analysis_indicator", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: value_em.copy())
    monkeypatch.setattr(mod.ak, "stock_gdfx_top_10_em", lambda **kw: pd.DataFrame())

    class _NoAdjustedMarket:
        def fetch_history_with_source(self, code, start, end):
            return pd.DataFrame(), ""

    proc, _raw, sidecar = StockThinkInfoFetcher(_NoAdjustedMarket()).collect_raw_and_processed_text(
        "000001", "测试银行", datetime(2026, 4, 28)
    )

    assert len(sidecar["daily"]) == 200
    assert sidecar["basic_info"]["总市值"] == 1e12
    tail = proc.split("# 行情结构化摘要", 1)[-1]
    block = tail[:8000]
    assert '"last_price": 20.0' in block
    assert '"snapshot"' in block and '"windows"' in block and '"samples"' in block
    assert '"avg_volume_60d": null' in block
    assert '"avg_amount": 0' not in block
    warn = proc.split("# 警告", 1)[-1]
    assert "无成交量" in warn
    assert "财务分析指标为空" in warn
