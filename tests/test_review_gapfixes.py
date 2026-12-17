"""Review 补漏：无未来信息买入日、中文报告期不可按日切、筛选仅 completed、价格边界。"""

from __future__ import annotations

import math
import os
import sys
import warnings
from datetime import date, datetime, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import Base
from app.models import BacktestResult, PromptVersion, Report, Stock
from app.services.backtest_service import BacktestService
from app.services.stock_service import StockService
from app.services.stock_think_info_fetcher import StockThinkInfoFetcher, top10_period_candidates
from tests.synthetic_market import SyntheticMarketDataService


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def backtest_service():
    return BacktestService(SyntheticMarketDataService())


def _seed_report(db, *, cutoff: datetime, code: str = "000001") -> Report:
    prompt = PromptVersion(
        version="rev-v1",
        name="rev",
        template="t",
        model_name="deepseek-chat",
        temperature=0.1,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    db.add(prompt)
    db.flush()
    stock = Stock(code=code, name="测", market="SZ", industry=None)
    db.add(stock)
    db.flush()
    report = Report(
        stock_id=stock.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=cutoff,
        status="completed",
        signal="持有",
        parsed_payload={"composite_score": 60},
    )
    db.add(report)
    db.flush()
    bt = BacktestResult(
        report_id=report.id,
        holding_period_type="trading",
        holding_period_value=3,
        status="pending",
    )
    db.add(bt)
    db.commit()
    return report


def test_auto_backtest_buys_next_session_after_cutoff(backtest_service, db):
    """分析截止日当日 K 线已纳入报告，买入必须是其后第一个交易日开盘。"""
    cutoff_d = date(2026, 1, 5)  # 周一
    report = _seed_report(db, cutoff=datetime(2026, 1, 5, 15, 0, 0))
    bt = db.scalar(select(BacktestResult).where(BacktestResult.report_id == report.id))
    out = backtest_service.run_backtest(db, bt)
    assert out.status == "completed"
    assert out.buy_trade_date is not None
    assert out.buy_trade_date > cutoff_d
    assert out.buy_trade_date == date(2026, 1, 6)
    db.refresh(report)
    assert report.buy_trade_date == date(2026, 1, 6)
    assert report.buy_price is not None


def test_explicit_buy_date_allows_cutoff_session(backtest_service, db):
    report = _seed_report(db, cutoff=datetime(2026, 1, 5, 15, 0, 0), code="000002")
    bt = db.scalar(select(BacktestResult).where(BacktestResult.report_id == report.id))
    out = backtest_service.run_backtest(db, bt, buy_trade_date=date(2026, 1, 5))
    assert out.status == "completed"
    assert out.buy_trade_date == date(2026, 1, 5)
    db.refresh(report)
    assert report.buy_trade_date is None
    assert report.buy_price is None


def test_pending_does_not_lock_cutoff_as_buy_date(backtest_service, db):
    future = date.today() + timedelta(days=60)
    report = _seed_report(db, cutoff=datetime.combine(future, datetime.min.time()), code="600000")
    bt = db.scalar(select(BacktestResult).where(BacktestResult.report_id == report.id))
    out = backtest_service.run_backtest(db, bt)
    assert out.status == "pending"
    assert out.buy_trade_date is None
    assert "下一交易日" in (out.error_message or "")


def test_zero_open_price_fails(db):
    class ZeroOpenMarket(SyntheticMarketDataService):
        def fetch_history(self, stock_code: str, start: date, end: date) -> pd.DataFrame:
            frame = super().fetch_history(stock_code, start, end)
            frame = frame.copy()
            frame["开盘"] = 0.0
            return frame

    svc = BacktestService(ZeroOpenMarket())
    report = _seed_report(db, cutoff=datetime(2026, 1, 5, 15, 0, 0), code="000003")
    bt = db.scalar(select(BacktestResult).where(BacktestResult.report_id == report.id))
    out = svc.run_backtest(db, bt, buy_trade_date=date(2026, 1, 6))
    assert out.status == "failed"
    assert "买入开盘价" in (out.error_message or "")


def test_standalone_future_buy_is_pending(backtest_service, db):
    future = date.today() + timedelta(days=60)
    detail, pos = backtest_service._simulate_standalone_symbol_leg(
        "000001",
        "平安银行",
        future,
        "trading",
        5,
        None,
        None,
        50.0,
        buy_inclusive=True,
    )
    assert pos is None
    assert detail["status"] == "pending"
    assert "尚未到来" in (detail["error"] or "")


def test_filter_from_reports_skips_failed(db):
    prompt = PromptVersion(
        version="flt",
        name="f",
        template="t",
        model_name="m",
        temperature=0.1,
        top_p=1.0,
        max_tokens=8,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    db.add(prompt)
    db.flush()
    ok = Stock(code="600519", name="茅台", market="SH")
    bad = Stock(code="000001", name="平安", market="SZ")
    db.add_all([ok, bad])
    db.flush()
    now = datetime(2026, 1, 5)
    db.add(
        Report(
            stock_id=ok.id,
            prompt_version_id=prompt.id,
            status="completed",
            signal="买入",
            market_data_cutoff=now,
            parsed_payload={"composite_score": 80},
        )
    )
    db.add(
        Report(
            stock_id=bad.id,
            prompt_version_id=prompt.id,
            status="failed",
            signal="买入",
            market_data_cutoff=now,
            error_message="x",
        )
    )
    db.commit()
    lst = StockService().filter_from_reports(db, "好清单", "买入", None, None, None)
    codes = [item.stock.code for item in lst.items]
    assert codes == ["600519"]


def test_top10_period_respects_as_of():
    # 历史截止日只取披露期限已过的报告期：2/1 时年报未到期限 → 上年三季报
    assert top10_period_candidates(date(2026, 2, 1), live=False) == ["20250930"]
    assert top10_period_candidates(date(2026, 4, 1), live=False) == ["20250930"]


def test_think_info_uses_shanghai_calendar_today_not_machine_now():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "stock_think_info_fetcher.py").read_text(
        encoding="utf-8"
    )
    assert "datetime.now().date()" not in src
    assert "calendar_today()" in src


def test_backtest_history_window_uses_shanghai_calendar_today():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "services" / "backtest_service.py").read_text(encoding="utf-8")
    assert "utcnow().date()" not in src
    assert "calendar_today()" in src
    assert "search_date = calendar_today()" in src
    # T+1 仍以 cutoff 的 naive .date() 为准（test_auto_backtest_buys_next_session_after_cutoff）
    assert "market_data_cutoff.date()" in src


def test_chinese_report_period_cannot_be_sliced_by_daily_cutoff():
    """改估值/财务过滤前的实测：中文「报告期」无法按日解析，按截止日一切就空。"""
    fin = pd.DataFrame(
        {
            "报告期": ["2024年年报", "2025年年报"],
            "净资产收益率(%)": [8.0, 9.0],
        }
    )
    val = pd.DataFrame({"市盈率-动态": [12.0], "报告期": ["2025年年报"]})
    as_of = pd.Timestamp("2026-04-28").normalize()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        for frame in (fin, val):
            parsed = pd.to_datetime(frame["报告期"], errors="coerce")
            assert parsed.isna().all()
            kept = frame.loc[parsed.dt.normalize() <= as_of]
            assert kept.empty


def test_collect_keeps_unparseable_financial_periods_with_warning(monkeypatch):
    """中文「报告期」无法按日期过滤：整表保留（不能切成空），但在警告里说明未做截止日过滤。"""
    import contextlib

    import app.services.stock_think_info_fetcher as mod

    monkeypatch.setattr(StockThinkInfoFetcher, "_backoff", lambda self, attempt, quick=False: None)
    monkeypatch.setattr(mod, "_no_proxy", contextlib.nullcontext)
    monkeypatch.setattr(mod.time, "sleep", lambda *a, **k: None)

    dates = pd.date_range(end=datetime(2026, 4, 28), periods=200, freq="B")
    val = pd.DataFrame(
        {
            "数据日期": dates,
            "当日收盘价": 10.0,
            "市盈率-动态": 12.0,
            "市净率": 1.5,
            "总市值": 1e9,
        }
    )
    fin = pd.DataFrame(
        {
            "报告期": ["2024年年报", "2025年年报"],
            "净资产收益率(%)": [8.0, 9.0],
            "摊薄每股收益(元)": [1.1, 1.2],
        }
    )
    monkeypatch.setattr(mod.ak, "stock_value_em", lambda **kw: val)
    monkeypatch.setattr(mod.ak, "stock_financial_analysis_indicator", lambda **kw: fin)
    monkeypatch.setattr(mod.ak, "stock_gdfx_top_10_em", lambda **kw: pd.DataFrame())

    class _NoAdjustedMarket:
        def fetch_history_with_source(self, code, start, end):
            raise RuntimeError("offline")

    proc, raw, sidecar = StockThinkInfoFetcher(_NoAdjustedMarket()).collect_raw_and_processed_text(
        "000001",
        "测试股",
        datetime(2026, 4, 28),
    )
    info = sidecar["basic_info"]
    assert info.get("市盈率-动态") == 12.0
    assert info.get("市净率") == 1.5
    assert "# 估值关键指标" in proc
    assert "# 财务分析指标" in proc
    assert "2025年年报" in proc
    assert "# 估值原始数据" in raw
    assert "# 财务分析指标" in raw
    assert "无法解析为日期" in proc.split("# 警告", 1)[-1]


def test_build_weights_nan_score_is_finite():
    svc = BacktestService(SyntheticMarketDataService())
    weights = svc._build_weights(
        [{"score": float("nan")}, {"score": 80.0}],
        "score",
    )
    assert all(math.isfinite(w) for w in weights)
    assert abs(sum(weights) - 1.0) < 1e-9
    assert weights[1] > weights[0]


def test_csv_job_stop_keeps_partial_result(monkeypatch):
    from app.services import csv_backtest as csv_mod

    class _Sess:
        def __enter__(self):
            return object()

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(csv_mod, "SessionLocal", lambda: _Sess())
    monkeypatch.setattr(
        csv_mod,
        "resolve_csv_portfolio_line_items",
        lambda db, text: ([{"kind": "stock", "stock_code": "000001", "stock_name": "平安"}], {}),
    )
    monkeypatch.setattr(
        csv_mod,
        "run_portfolio_backtest_from_payload",
        lambda *a, **k: {
            "cancelled": True,
            "details": [{"stock_code": "000001", "status": "ok"}],
            "curve": [],
        },
    )
    job_id = csv_mod.csv_job_init()
    csv_mod.run_csv_backtest_job(
        job_id,
        {"csv_text": "code\n000001", "buy_trade_date": "2026-01-06"},
        None,
    )
    snap = csv_mod.csv_job_snapshot(job_id)
    assert snap["status"] == "stopped"
    assert snap["result"]["details"][0]["stock_code"] == "000001"


def test_csv_job_init_prunes_oldest_finished(monkeypatch):
    from app.services import csv_backtest as csv_mod

    monkeypatch.setattr(csv_mod, "CSV_JOB_RETENTION", 3)
    csv_mod._jobs.clear()
    try:
        kept: list[str] = []
        for _ in range(3):
            jid = csv_mod.csv_job_init()
            csv_mod._jobs[jid]["status"] = "completed"
            kept.append(jid)
        new_id = csv_mod.csv_job_init()
        assert csv_mod.csv_job_snapshot(kept[0]) is None
        assert csv_mod.csv_job_snapshot(kept[1]) is not None
        assert csv_mod.csv_job_snapshot(new_id) is not None
        assert len(csv_mod._jobs) == 3
    finally:
        csv_mod._jobs.clear()


def test_portfolio_pending_leg_reserves_equal_cash(db):
    class ShortHistory(SyntheticMarketDataService):
        def fetch_history(self, stock_code: str, start: date, end: date) -> pd.DataFrame:
            frame = super().fetch_history(stock_code, start, end)
            if stock_code == "000002":
                return frame[frame["日期"] < pd.Timestamp("2026-01-01")].copy()
            return frame

    svc = BacktestService(ShortHistory())
    result = svc.run_portfolio_backtest(
        db,
        portfolio_line_items=[
            {"kind": "stock", "stock_code": "000001", "stock_name": "甲", "composite_score": 50},
            {"kind": "stock", "stock_code": "000002", "stock_name": "乙", "composite_score": 50},
        ],
        holding_period_type="trading",
        holding_period_value=3,
        buy_trade_date=date(2026, 1, 6),
        weight_mode="equal",
        initial_capital=100000,
    )
    by_code = {row["stock_code"]: row for row in result["details"]}
    assert by_code["000001"]["status"] == "completed"
    assert by_code["000002"]["status"] == "pending"
    assert by_code["000001"]["weight_pct"] == 50.0
    assert by_code["000002"]["weight_pct"] == 50.0
    assert by_code["000001"]["allocated_capital"] == 50000
    assert by_code["000002"]["allocated_capital"] == 50000
    assert by_code["000002"]["final_capital"] == 50000
