"""StockThinkInfoFetcher：集成测试默认 mock AkShare，不依赖外网。"""
from __future__ import annotations

import contextlib
import os
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


class _NoAdjustedMarket:
    """新浪/腾讯前复权都拿不到：InfoFetcher 应退回估值表收盘价。"""

    def fetch_history_with_source(self, code, start, end):
        raise RuntimeError("所有数据源均失败")


class _AdjustedMarket:
    """给定一张「今天为基准」的前复权日线（新浪列名），按请求区间切片。"""

    def __init__(self, frame: pd.DataFrame, source: str = "新浪前复权") -> None:
        self.frame = frame
        self.source = source
        self.calls: list[tuple] = []

    def fetch_history_with_source(self, code, start, end):
        self.calls.append((code, start, end))
        from app.services.market_service import _clean_daily

        full = _clean_daily(self.frame)
        days = full["日期"].dt.date
        return full[(days >= start) & (days <= end)].reset_index(drop=True), self.source


def test_collect_raw_and_processed_integration_mocked(monkeypatch):
    """全链路 mock：日线 + 估值表兜底个股字段 + 可选财务/十大股东，断言送模段落与 price_summary。"""
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher, top10_period_candidates

    monkeypatch.setattr(StockThinkInfoFetcher, "_backoff", lambda self, attempt, quick=False: None)
    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)

    top10_kwargs: dict = {}

    def _capture_top10(**kwargs):
        top10_kwargs.update(kwargs)
        raise ValueError("Length mismatch: Expected axis has 1 elements")  # 该期未披露时接口的真实表现

    dates = pd.bdate_range(end=pd.Timestamp(2026, 4, 28), periods=200)
    value_em_df = pd.DataFrame(
        {
            "数据日期": dates,
            "当日收盘价": np.linspace(10.0, 20.0, 200),
            "当日涨跌幅": 0.0,
            "总市值": 1e11,
            "流通市值": 9e10,
            "PE(TTM)": 20.0,
            "PE(静)": 18.0,
            "市净率": 1.5,
            "市销率": 0.5,
        }
    )

    monkeypatch.setattr(mod.ak, "stock_financial_analysis_indicator", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: value_em_df.copy())
    monkeypatch.setattr(mod.ak, "stock_gdfx_top_10_em", _capture_top10)

    proc, raw, sidecar = StockThinkInfoFetcher(_NoAdjustedMarket()).collect_raw_and_processed_text(
        "000001",
        "平安银行",
        datetime(2026, 4, 28, 12, 0, 0),
    )

    assert isinstance(sidecar, dict) and "daily" in sidecar and "basic_info" in sidecar
    assert "# 个股信息" in proc
    assert "# 行情结构化摘要" in proc
    assert "# 估值关键指标" in proc
    assert "# 个股信息" in raw
    assert len(raw) > 50
    assert '"snapshot"' in proc
    assert '"windows"' in proc
    assert '"samples"' in proc
    assert '"last_price": null' not in proc.split("# 行情结构化摘要", 1)[-1][:2000]
    assert top10_kwargs.get("date") == top10_period_candidates(datetime(2026, 4, 28).date(), live=False)[-1]
    assert top10_kwargs.get("symbol") == "sz000001"
    # 估值表没有成交量：不能把 0 当成交量送给模型
    assert '"avg_volume_60d": null' in proc
    assert "无成交量" in proc.split("# 警告", 1)[-1]
    assert "十大股东缺失" in proc
    assert sidecar["basic_info"]["市盈率-TTM"] == 20.0
    assert sidecar["basic_info"]["市盈率-静态"] == 18.0
    assert "市盈率-动态" not in sidecar["basic_info"]  # PE(静) 不再冒充动态市盈率
    # 前复权拿不到：明说是未复权的实际收盘价
    assert '"price_basis": "实际收盘价（未复权）"' in proc
    assert "未复权" in proc.split("# 警告", 1)[-1]
    assert "前复权日线拉取失败" in raw.split("# 日线来源", 1)[1]


def _value_em_frame(end: str, periods: int, pe_by_date=None) -> pd.DataFrame:
    dates = pd.bdate_range(end=pd.Timestamp(end), periods=periods)
    pe = [float(pe_by_date(d)) if pe_by_date else 20.0 for d in dates]
    return pd.DataFrame(
        {
            "数据日期": dates.date,
            "当日收盘价": np.linspace(10.0, 20.0, periods),
            "总市值": 1e11,
            "流通市值": 9e10,
            "PE(TTM)": pe,
            "PE(静)": 18.0,
            "市净率": 1.5,
        }
    )


def test_historical_cutoff_is_point_in_time(monkeypatch):
    """历史截止日：日线/估值截到截止日，财务只留披露期限已过的报告期，十大股东取已披露的那期。"""
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)

    cutoff = datetime(2026, 4, 28, 15, 0)
    # 估值表延伸到截止日之后：截止日之后的 PE 设成 987.65，一旦泄漏就能看出来
    val = _value_em_frame("2026-06-30", 320, lambda d: 987.65 if d > pd.Timestamp("2026-04-28") else 21.0)
    fin = pd.DataFrame(
        {
            "日期": [date(2025, 3, 31), date(2025, 6, 30), date(2025, 9, 30), date(2025, 12, 31), date(2026, 3, 31)],
            "净资产收益率(%)": [1.0, 2.0, 3.0, 444.44, 555.55],
            "经营现金净流量与净利润的比率(%)": [100.0] * 5,
        }
    )
    periods_asked: list[str] = []

    def top10(**kw):
        periods_asked.append(kw["date"])
        return pd.DataFrame({"名次": [1], "股东名称": ["某基金"], "持股数": [100], "变动比率": [float("nan")]})

    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val.copy())
    monkeypatch.setattr(mod.ak, "stock_financial_analysis_indicator", lambda **kw: fin.copy())
    monkeypatch.setattr(mod.ak, "stock_gdfx_top_10_em", top10)

    proc, raw, sidecar = StockThinkInfoFetcher(_NoAdjustedMarket()).collect_raw_and_processed_text(
        "600519", "测试", cutoff
    )

    assert sidecar["daily"]["日期"].max() <= pd.Timestamp("2026-04-28")
    assert sidecar["basic_info"]["市盈率-TTM"] == 21.0
    assert "987.65" not in proc and "987.65" not in raw
    fin_block = proc.split("# 财务分析指标", 1)[1].split("# 财务指标摘要", 1)[0]
    assert "2025-09-30" in fin_block
    assert "2025-12-31" not in fin_block and "2026-03-31" not in fin_block
    assert "444.44" not in proc and "555.55" not in proc
    assert periods_asked == ["20250930"]
    assert '"报告期": "2025-09-30"' in proc
    assert '"变动比率": null' in proc and "NaN" not in proc.split("# 十大股东明细", 1)[1].split("# 警告", 1)[0]
    assert "剔除 2 个" in proc.split("# 警告", 1)[-1]


def test_realtime_cutoff_keeps_all_financials_and_walks_back_top10(monkeypatch):
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)
    today = date(2026, 10, 20)
    monkeypatch.setattr(mod, "calendar_today", lambda: today)

    val = _value_em_frame("2026-10-20", 250)
    fin = pd.DataFrame({"日期": [date(2026, 3, 31), date(2026, 6, 30), date(2026, 9, 30)], "净资产收益率(%)": [1.0, 2.0, 3.0]})
    periods_asked: list[str] = []

    def top10(**kw):
        periods_asked.append(kw["date"])
        if kw["date"] == "20260930":
            raise ValueError("Length mismatch")  # 三季报还没出
        return pd.DataFrame({"名次": [1], "股东名称": ["某基金"]})

    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val.copy())
    monkeypatch.setattr(mod.ak, "stock_financial_analysis_indicator", lambda **kw: fin.copy())
    monkeypatch.setattr(mod.ak, "stock_gdfx_top_10_em", top10)

    proc, _raw, _side = StockThinkInfoFetcher(_NoAdjustedMarket()).collect_raw_and_processed_text(
        "000001", "测试", datetime(2026, 10, 20, 10, 0)
    )
    assert "2026-09-30" in proc.split("# 财务分析指标", 1)[1]
    assert periods_asked == ["20260930", "20260630"]
    assert '"报告期": "2026-06-30"' in proc


def test_stale_daily_is_rejected_as_suspended(monkeypatch):
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: _value_em_frame("2026-01-30", 200))
    with pytest.raises(RuntimeError, match="疑似停牌"):
        StockThinkInfoFetcher(_NoAdjustedMarket()).collect_raw_and_processed_text(
            "600000", "停牌股", datetime(2026, 4, 28)
        )


def _patch_optional_blocks(monkeypatch, mod) -> None:
    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(mod.ak, "stock_financial_analysis_indicator", lambda **kw: pd.DataFrame())
    monkeypatch.setattr(mod.ak, "stock_gdfx_top_10_em", lambda **kw: pd.DataFrame())


def test_daily_is_forward_adjusted_as_of_cutoff(monkeypatch):
    """前复权以今天为基准，含截止日之后的分红；送模要换算成截止日视角：
    截止日价 = 当天实际收盘价，截止日前的除权照常调整，截止日之后的除权不能影响任何价位。"""
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    _patch_optional_blocks(monkeypatch, mod)
    days = pd.bdate_range(end=pd.Timestamp("2026-06-30"), periods=260)
    cutoff = pd.Timestamp("2026-04-28")
    ex_before, ex_after = pd.Timestamp("2026-01-15"), pd.Timestamp("2026-05-20")
    # 实际价恒 20 元，截止日前后各一次每股派 2 元（除权后价格 18、16）
    actual = pd.Series(20.0, index=days)
    actual[days >= ex_before] = 18.0
    actual[days >= ex_after] = 16.0
    # 今天为基准的前复权：两次除权都折进历史 → 全程 16
    qfq = pd.Series(16.0, index=days)
    val = pd.DataFrame(
        {"数据日期": days.date, "当日收盘价": actual.to_numpy(), "总市值": 1e11, "PE(TTM)": 20.0, "市净率": 1.5}
    )
    sina = pd.DataFrame(
        {
            "date": days.date,
            "open": qfq.to_numpy(),
            "high": qfq.to_numpy() + 0.5,
            "low": qfq.to_numpy() - 0.5,
            "close": qfq.to_numpy(),
            "volume": 1_000_000.0,
            "amount": 2e7,
        }
    )
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val.copy())
    market = _AdjustedMarket(sina)

    proc, raw, sidecar = StockThinkInfoFetcher(market).collect_raw_and_processed_text("000651", "测试电器", cutoff)

    assert market.calls == [("000651", date(2025, 4, 28), date(2026, 4, 28))]
    daily = sidecar["daily"]
    assert daily["日期"].max() == cutoff
    # 截止日视角：截止日之后那次除权不在价里（18 而不是 16），截止日之前那次已调整（全程平 18，无假跌）
    assert daily["收盘"].round(6).eq(18.0).all()
    assert daily["最高"].iat[-1] == pytest.approx(16.5 * 18 / 16)
    snapshot = proc.split("# 行情结构化摘要", 1)[1].split("# 个股信息", 1)[0]
    assert '"last_price": 18.0' in snapshot
    assert '"drawdown_max_180d": 0.0' in snapshot
    assert "以截止日为基准" in snapshot
    # 新浪有成交量、成交额：量能不再是 null，也不再有「无成交量」警告
    assert '"avg_volume_60d": 1000000' in snapshot
    assert '"avg_amount_60d": 20000000\n' in snapshot
    assert "无成交量" not in proc and "未复权" not in proc
    assert sidecar["daily"]["成交额"].eq(2e7).all()
    meta = raw.split("# 日线来源", 1)[1]
    assert "新浪前复权" in meta and "2026-04-28" in meta and "1.125" in meta


def test_value_table_newer_than_sina_is_appended_with_missing_volume(monkeypatch):
    """收盘后东财估值表已有今天、新浪还没更新：今天按实际收盘价补上（与估值日期对齐），量能记缺失而非 0。"""
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    _patch_optional_blocks(monkeypatch, mod)
    val = _value_em_frame("2026-04-28", 200)  # 收盘 10→20 线性
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val.copy())
    sina = pd.DataFrame(
        {
            "date": val["数据日期"][:-1],
            "open": val["当日收盘价"][:-1] * 0.9,
            "high": val["当日收盘价"][:-1] * 0.9,
            "low": val["当日收盘价"][:-1] * 0.9,
            "close": val["当日收盘价"][:-1] * 0.9,
            "volume": 5000.0,
            "amount": 1e5,
        }
    )
    proc, raw, sidecar = StockThinkInfoFetcher(_AdjustedMarket(sina)).collect_raw_and_processed_text(
        "600000", "测试", datetime(2026, 4, 28)
    )
    daily = sidecar["daily"]
    assert daily["日期"].iat[-1] == pd.Timestamp("2026-04-28")
    assert daily["收盘"].iat[-1] == pytest.approx(20.0)
    assert pd.isna(daily["成交量"].iat[-1]) and pd.isna(daily["成交额"].iat[-1])
    snapshot = proc.split("# 行情结构化摘要", 1)[1].split("# 个股信息", 1)[0]
    assert '"last_price": 20.0' in snapshot and '"avg_volume_60d": 5000' in snapshot
    assert "2026-04-28 新浪前复权尚未更新" in proc.split("# 警告", 1)[-1]
    assert '"估值表补齐"' in raw


def test_unadjusted_fallback_source_is_not_labelled_adjusted(monkeypatch):
    """MarketDataService 退到东财估值表兜底时，那不是前复权，照样按未复权处理并警告。"""
    import app.services.stock_think_info_fetcher as mod
    from app.services.market_service import UNADJUSTED_STOCK_SOURCE
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    _patch_optional_blocks(monkeypatch, mod)
    val = _value_em_frame("2026-04-28", 200)
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val.copy())
    fallback = val.rename(columns={"数据日期": "date", "当日收盘价": "close"})[["date", "close"]]
    proc, _raw, _side = StockThinkInfoFetcher(
        _AdjustedMarket(fallback, source=UNADJUSTED_STOCK_SOURCE)
    ).collect_raw_and_processed_text("600000", "测试", datetime(2026, 4, 28))
    assert '"price_basis": "实际收盘价（未复权）"' in proc
    assert "未复权" in proc.split("# 警告", 1)[-1]


def test_tencent_adjusted_without_volume_says_so_without_blaming_value_table(monkeypatch):
    """腾讯前复权没有成交量：价格照样换算，量能 null，警告说的是真实来源。"""
    import app.services.stock_think_info_fetcher as mod
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    _patch_optional_blocks(monkeypatch, mod)
    val = _value_em_frame("2026-04-28", 200)
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val.copy())
    tx = pd.DataFrame(
        {
            "date": val["数据日期"],
            "open": val["当日收盘价"] / 2,
            "close": val["当日收盘价"] / 2,
            "high": val["当日收盘价"] / 2,
            "low": val["当日收盘价"] / 2,
            "amount": 12345.0,  # 腾讯的 amount 其实是成交量（手），不能当成交额
        }
    )
    proc, _raw, sidecar = StockThinkInfoFetcher(_AdjustedMarket(tx, source="腾讯前复权")).collect_raw_and_processed_text(
        "300750", "测试", datetime(2026, 4, 28)
    )
    assert sidecar["daily"]["收盘"].iat[-1] == pytest.approx(20.0)
    assert "成交额" not in sidecar["daily"].columns
    warn = proc.split("# 警告", 1)[-1]
    assert "腾讯前复权" in warn and "没有成交量" in warn
    assert "东财估值表" not in warn


def test_rebase_to_cutoff_without_common_day_returns_none():
    from app.services.stock_think_info_fetcher import rebase_to_cutoff

    a = pd.DataFrame({"日期": pd.to_datetime(["2026-01-05"]), "开盘": [1.0], "收盘": [1.0], "最高": [1.0], "最低": [1.0]})
    b = pd.DataFrame({"日期": pd.to_datetime(["2026-01-06"]), "收盘": [2.0]})
    assert rebase_to_cutoff(a, b) is None
    zero = a.assign(收盘=0.0)
    assert rebase_to_cutoff(zero, b.assign(日期=a["日期"])) is None


def test_write_market_io_under_project_data_market_io(tmp_path, monkeypatch):
    from datetime import datetime

    from app.services import report_export as re

    monkeypatch.setattr(re, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(re, "utcnow", lambda: datetime(2026, 5, 8, 12, 0, 0))

    paths = re.write_market_io_files(7, "002594", "比亚迪", "RAW_LINE", "PROC_LINE")
    raw_p = Path(paths["raw"])
    pro_p = Path(paths["processed"])
    assert raw_p.parent.name == "info"
    assert raw_p.parent == pro_p.parent
    assert raw_p.parent.parent.name == "2026-05-08"
    assert raw_p.parent.parent.parent.name == "data"
    assert "002594" in raw_p.name and "比亚迪" in raw_p.name and "rid7" in raw_p.name
    assert raw_p.name.endswith("_01_RAW.txt")
    assert pro_p.name.endswith("_02_POST.txt")
    raw_text = raw_p.read_text(encoding="utf-8")
    proc_text = pro_p.read_text(encoding="utf-8")
    assert raw_text.startswith("RAW_LINE\n")
    assert proc_text.startswith("PROC_LINE\n")
    for text in (raw_text, proc_text):
        assert "zhangfan" in text
        assert "https://github.com/Zhangfan-io/stock-ai-lab" in text

    ai_path = Path(re.write_analysis_result_txt(7, "002594", "比亚迪", 88, "AI_FULL"))
    assert ai_path.parent == raw_p.parent
    assert "002594" in ai_path.name and "比亚迪" in ai_path.name and "rid7" in ai_path.name
    assert ai_path.name.endswith("_03_AI_088分.txt")
    ai_text = ai_path.read_text(encoding="utf-8")
    assert ai_text.startswith("AI_FULL\n")
    assert "Copyright (c) 2026 zhangfan" in ai_text
    assert "https://github.com/Zhangfan-io/stock-ai-lab" in ai_text


def test_write_market_io_empty_name_uses_placeholder(tmp_path, monkeypatch):
    from datetime import datetime

    from app.services import report_export as re

    monkeypatch.setattr(re, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(re, "utcnow", lambda: datetime(2026, 5, 8, 12, 0, 0))
    paths = re.write_market_io_files(1, "600000", "", "R", "P")
    assert "未命名" in Path(paths["raw"]).name
