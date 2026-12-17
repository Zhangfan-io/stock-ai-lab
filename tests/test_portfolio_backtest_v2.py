"""组合回测 v2：自定义仓位（留现金）、曲线按跨度自动抽稀、汇总指标、行情按日磁盘缓存。全部离线。"""

from __future__ import annotations

import contextlib
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.services import market_service as ms
from app.services import portfolio_curve as pc
from app.services.backtest_service import BacktestService
from app.services.csv_backtest import resolve_csv_portfolio_line_items, run_portfolio_backtest_from_payload
from tests.synthetic_market import SyntheticMarketDataService


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    Base.metadata.create_all(bind=engine)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def svc():
    return BacktestService(SyntheticMarketDataService())


def _stock(code: str, weight=None) -> dict:
    item = {"kind": "stock", "stock_code": code, "stock_name": code}
    if weight is not None:
        item["weight"] = weight
    return item


BUY = date.today() - timedelta(days=200)


# ── 纯函数 ────────────────────────────────────────────────────────────────
def test_granularity_thresholds():
    assert pc.resolve_granularity(60) == "day"
    assert pc.resolve_granularity(pc.DAY_MAX_POINTS) == "day"
    assert pc.resolve_granularity(pc.DAY_MAX_POINTS + 1) == "week"
    assert pc.resolve_granularity(pc.WEEK_MAX_POINTS + 1) == "month"
    assert pc.resolve_granularity(10, "month") == "month"


def test_sample_dates_keeps_endpoints_and_key_days():
    days = [d.date() for d in pd.bdate_range("2025-01-01", "2025-06-30")]
    key = days[17]
    weekly = pc.sample_dates(days, "week", keep=[key])
    assert weekly[0] == days[0] and weekly[-1] == days[-1] and key in weekly
    # 每周最多 2 个点（周末日 + 可能的 keep），远少于逐日
    assert len(weekly) < len(days) / 3
    monthly = pc.sample_dates(days, "month")
    assert len(monthly) <= 7 + 1


def test_custom_weights_leave_cash_or_scale_down():
    w, cash = pc.normalize_custom_weights([30, 20, None])
    assert w == [0.3, 0.2, 0.0] and cash == pytest.approx(0.5)
    w, cash = pc.normalize_custom_weights([100, 100])
    assert w == [0.5, 0.5] and cash == 0.0
    with pytest.raises(ValueError, match="合计为 0"):
        pc.normalize_custom_weights([0, "x", -5])


def test_annualized_skips_short_holdings():
    assert pc.annualized_return_pct(10.0, date(2025, 1, 1), date(2025, 1, 3)) is None
    assert pc.annualized_return_pct(10.0, date(2025, 1, 1), date(2026, 1, 1)) == pytest.approx(10.0, abs=0.05)


# ── 组合回测 ──────────────────────────────────────────────────────────────
def test_custom_weights_allocate_by_percent_and_hold_cash(svc, db):
    res = svc.run_portfolio_backtest(
        db,
        portfolio_line_items=[_stock("600519", 60), _stock("000858", 20)],
        buy_trade_date=BUY,
        holding_period_type="trading",
        holding_period_value=30,
        weight_mode="custom",
        initial_capital=100000,
    )
    by_code = {d["stock_code"]: d for d in res["details"]}
    assert by_code["600519"]["allocated_capital"] == 60000
    assert by_code["000858"]["allocated_capital"] == 20000
    assert res["cash_pct"] == 20.0
    # 现金部分不涨不跌：期末 = 现金 + 两只的期末
    expected = 20000 + by_code["600519"]["final_capital"] + by_code["000858"]["final_capital"]
    assert res["final_capital"] == pytest.approx(expected, abs=0.05)
    assert res["positions_n"] == 2 and res["win_rate_pct"] == 100.0
    assert res["best_position"]["stock_code"] in {"600519", "000858"}


def test_zero_weight_stock_is_listed_but_not_held(svc, db):
    res = svc.run_portfolio_backtest(
        db,
        portfolio_line_items=[_stock("600519", 50), _stock("000858", 0)],
        buy_trade_date=BUY,
        holding_period_value=20,
        weight_mode="custom",
    )
    assert res["positions_n"] == 1 and res["cash_pct"] == 50.0
    assert {d["stock_code"] for d in res["details"]} == {"600519", "000858"}
    assert res["best_position"]["stock_code"] == "600519"


def test_long_holding_curve_is_downsampled_but_metrics_use_daily(svc, db):
    res = svc.run_portfolio_backtest(
        db,
        portfolio_line_items=[_stock("600519")],
        buy_trade_date=date.today() - timedelta(days=400),
        holding_period_type="trading",
        holding_period_value=250,
        weight_mode="equal",
        benchmark_code="HS300",
    )
    assert res["curve_points_total"] >= 250
    assert res["curve_granularity"] == "week"
    assert len(res["curve"]) < res["curve_points_total"] / 3
    assert res["curve"][0]["date"] == res["buy_trade_date"]
    assert res["curve"][-1]["date"] == res["exit_trade_date"]
    assert all("benchmark_value" in p for p in res["curve"])
    assert res["excess_return_pct"] == pytest.approx(res["final_return_pct"] - res["benchmark_return_pct"], abs=0.01)

    daily = svc.run_portfolio_backtest(
        db,
        portfolio_line_items=[_stock("600519")],
        buy_trade_date=date.today() - timedelta(days=400),
        holding_period_type="trading",
        holding_period_value=250,
        curve_granularity="day",
    )
    assert len(daily["curve"]) == daily["curve_points_total"]
    assert daily["final_capital"] == res["final_capital"]


def test_rejects_unknown_modes(svc, db):
    with pytest.raises(ValueError, match="weight_mode"):
        svc.run_portfolio_backtest(db, portfolio_line_items=[_stock("600519")], buy_trade_date=BUY, weight_mode="x")
    with pytest.raises(ValueError, match="curve_granularity"):
        svc.run_portfolio_backtest(
            db, portfolio_line_items=[_stock("600519")], buy_trade_date=BUY, curve_granularity="hour"
        )


def test_payload_path_keeps_weight_and_signal(svc, db):
    res = run_portfolio_backtest_from_payload(
        db,
        {
            "portfolio_line_items": [
                {**_stock("600519", "70%"), "signal": "买入"},
                _stock("000858", 30),
            ],
            "buy_trade_date": BUY.isoformat(),
            "weight_mode": "custom",
            "curve_granularity": "month",
        },
        backtest_service=svc,
    )
    by_code = {d["stock_code"]: d for d in res["details"]}
    assert by_code["600519"]["weight_pct"] == 70.0
    assert by_code["600519"]["signal"] == "买入"  # 以前纯代码行的 CSV 信号会被丢成「—」
    assert res["curve_granularity"] == "month"


def test_csv_weight_column_is_read(db):
    items, _ = resolve_csv_portfolio_line_items(db, "代码,名称,仓位\n600519,茅台,40%\n000858,五粮液,\n")
    assert items[0]["weight"] == 40.0
    assert "weight" not in items[1]


# ── 行情按日磁盘缓存 ──────────────────────────────────────────────────────
class _CountingAk:
    def __init__(self):
        self.calls = 0

    def stock_zh_a_daily(self, **kw):
        self.calls += 1
        days = pd.to_datetime(["2026-08-03", "2026-08-04", "2026-08-05"])
        return pd.DataFrame({"date": days, "open": [1.0, 1.1, 1.2], "close": [1.0, 1.1, 1.2],
                             "high": [1.3] * 3, "low": [0.9] * 3, "volume": [100] * 3})


def test_disk_cache_survives_memory_clear_same_day(monkeypatch):
    monkeypatch.setenv("MARKET_DISK_CACHE", "1")
    monkeypatch.setattr(ms, "_no_proxy", contextlib.nullcontext)
    ak = _CountingAk()
    service = ms.MarketDataService()
    monkeypatch.setattr(service, "_get_akshare", lambda: ak)
    ms.clear_history_cache()
    try:
        service.fetch_history("600519", date(2026, 8, 1), date(2026, 8, 31))
        ms.clear_history_cache()  # 模拟进程重启
        df = service.fetch_history("600519", date(2026, 8, 1), date(2026, 8, 31))
        assert ak.calls == 1 and len(df) == 3

        # 换一天就作废
        path = ms._disk_cache_path(("stock", "600519"))
        entry = pd.read_pickle(path)
        entry["fetched_at"] = (datetime.fromisoformat(entry["fetched_at"]) - timedelta(days=1)).isoformat()
        pd.to_pickle(entry, path)
        ms.clear_history_cache()
        service.fetch_history("600519", date(2026, 8, 1), date(2026, 8, 31))
        assert ak.calls == 2
    finally:
        ms.clear_history_cache()


def test_disk_cache_off_switch(monkeypatch):
    monkeypatch.setenv("MARKET_DISK_CACHE", "0")
    assert not ms.disk_cache_enabled()
    assert ms._disk_cache_load(("stock", "600519"), date(2026, 1, 1)) is None
