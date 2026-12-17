"""
回测服务测试。

默认使用 ``SyntheticMarketDataService``（无外网、确定性日线），保证 CI 与本地均可通过。
若需拉真实东财数据，设置环境变量 ``RUN_LIVE_AKSHARE=1``。
"""
from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import BacktestResult, PromptVersion, Report, Stock
from app.services.backtest_service import BacktestService
from app.services.market_service import MarketDataService
from app.utils import utcnow

from tests.synthetic_market import SyntheticMarketDataService


def _live_akshare_enabled() -> bool:
    return os.getenv("RUN_LIVE_AKSHARE", "").strip().lower() in ("1", "true", "yes")


def _akshare_or_skip() -> MarketDataService:
    try:
        m = MarketDataService()
        df = m.fetch_history("000001", date.today() - timedelta(days=400), date.today())
        if df is None or df.empty or "日期" not in df.columns:
            pytest.skip("AkShare 未返回 000001 日线")
        return m
    except Exception as exc:
        pytest.skip(f"AkShare 不可用: {exc}")


@pytest.fixture
def market_service():
    if _live_akshare_enabled():
        return _akshare_or_skip()
    return SyntheticMarketDataService()


@pytest.fixture
def backtest_service(market_service):
    return BacktestService(market_service)


@pytest.fixture
def real_db():
    engine = create_engine("sqlite:///:memory:", future=True)
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
        Base.metadata.drop_all(bind=engine)


def _first_trade_date(df: pd.DataFrame) -> date:
    row = df.iloc[0]
    d = row["日期"]
    return d.date() if hasattr(d, "date") else pd.Timestamp(d).date()


def _pick_buy_and_exit_trading(df: pd.DataFrame, hold_trading_days: int) -> tuple[date, date | None]:
    """取 DataFrame 中第 0 根 K 为买入，按索引 hold_trading_days-1 根为卖出（若存在）。"""
    buy = _first_trade_date(df)
    idx = min(hold_trading_days - 1, len(df) - 1)
    if idx < 0:
        return buy, None
    ex = df.iloc[idx]["日期"]
    exit_d = ex.date() if hasattr(ex, "date") else pd.Timestamp(ex).date()
    return buy, exit_d


def test_real_fetch_history_has_ohlcv(backtest_service: BacktestService):
    m = backtest_service.market_service
    df = m.fetch_history("000001", date.today() - timedelta(days=120), date.today())
    assert not df.empty
    for col in ("日期", "开盘", "收盘"):
        assert col in df.columns


def test_real_run_backtest_trading_short(backtest_service, real_db):
    m = backtest_service.market_service
    df = m.fetch_history("000001", date.today() - timedelta(days=120), date.today())
    buy_d, exit_d = _pick_buy_and_exit_trading(df, 3)
    if exit_d is None:
        pytest.skip("日线不足")

    prompt = PromptVersion(
        version="v-int-1",
        name="int",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    stock = Stock(code="000001", name="平安银行", market="SZ", industry=None)
    real_db.add(stock)
    real_db.flush()
    cutoff = datetime.combine(buy_d, datetime.min.time())
    report = Report(
        stock_id=stock.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=cutoff,
        status="completed",
    )
    real_db.add(report)
    real_db.flush()
    bt = BacktestResult(
        report_id=report.id,
        holding_period_type="trading",
        holding_period_value=3,
        status="pending",
    )
    real_db.add(bt)
    real_db.commit()

    out = backtest_service.run_backtest(real_db, bt, benchmark_code="000300")
    assert out.status in ("completed", "pending", "failed")
    if out.status == "completed":
        assert out.return_pct is not None
        assert out.buy_trade_date is not None
        assert out.exit_trade_date is not None


def test_real_run_backtest_fixed_dates(backtest_service, real_db):
    m = backtest_service.market_service
    df = m.fetch_history("000001", date.today() - timedelta(days=120), date.today())
    if len(df) < 5:
        pytest.skip("日线不足")
    d0 = _first_trade_date(df)
    d_buy = d0
    # 取之后第 3 个交易日附近
    i_exit = min(4, len(df) - 1)
    ex = df.iloc[i_exit]["日期"]
    d_exit = ex.date() if hasattr(ex, "date") else pd.Timestamp(ex).date()

    prompt = PromptVersion(
        version="v-int-2",
        name="int2",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    stock = Stock(code="000001", name="平安银行", market="SZ", industry=None)
    real_db.add(stock)
    real_db.flush()
    report = Report(
        stock_id=stock.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=datetime.combine(d_buy, datetime.min.time()),
        status="completed",
    )
    real_db.add(report)
    real_db.flush()
    bt = BacktestResult(
        report_id=report.id,
        holding_period_type="fixed",
        holding_period_value=1,
        status="pending",
    )
    real_db.add(bt)
    real_db.commit()

    out = backtest_service.run_backtest(
        real_db,
        bt,
        buy_trade_date=d_buy,
        exit_trade_date=d_exit,
    )
    assert out.status == "completed"
    assert out.exit_trade_date == d_exit


def test_real_portfolio_backtest_curve(backtest_service, real_db):
    m = backtest_service.market_service
    codes = ("000001", "600000")
    dfs = {}
    for c in codes:
        d = m.fetch_history(c, date.today() - timedelta(days=120), date.today())
        if d is None or d.empty:
            pytest.skip(f"无 {c} 数据")
        dfs[c] = d
    buy_d = max(_first_trade_date(dfs["000001"]), _first_trade_date(dfs["600000"]))

    prompt = PromptVersion(
        version="v-int-pf",
        name="pf",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    stocks = []
    reports = []
    for i, code in enumerate(codes):
        st = Stock(code=code, name=f"N{i}", market="SH" if code.startswith("6") else "SZ", industry=None)
        real_db.add(st)
        real_db.flush()
        stocks.append(st)
        rp = Report(
            stock_id=st.id,
            prompt_version_id=prompt.id,
            market_data_cutoff=datetime.combine(buy_d, datetime.min.time()),
            signal="买入",
            parsed_payload={"composite_score": 70 - i * 10},
            status="completed",
        )
        real_db.add(rp)
        real_db.flush()
        reports.append(rp)
    real_db.commit()
    rids = [r.id for r in reports]

    result = backtest_service.run_portfolio_backtest(
        real_db,
        report_ids=rids,
        holding_period_type="trading",
        holding_period_value=3,
        buy_trade_date=buy_d,
        benchmark_code="000300",
        weight_mode="equal",
        initial_capital=100000,
    )
    assert "details" in result and len(result["details"]) == 2
    if result.get("final_capital") is not None:
        assert result["final_capital"] > 0
        assert len(result.get("curve") or []) >= 1


def test_portfolio_benchmark_starts_on_actual_buy_bar(backtest_service, real_db):
    """未填买入日：个股截止日次一交易日开盘买入，组合基准与「建仓日期」也必须从那根 K 起算。"""
    cutoff_day = date.today() - timedelta(days=90)
    while cutoff_day.weekday() >= 5:
        cutoff_day -= timedelta(days=1)
    prompt = PromptVersion(
        version="v-bm-start", name="d", template="t", model_name="m",
        temperature=0.2, top_p=1.0, max_tokens=256, web_search=False, deep_think=False,
        status="active", is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    rids = []
    for code in ("000001", "600000"):
        st = Stock(code=code, name=code)
        real_db.add(st)
        real_db.flush()
        rp = Report(
            stock_id=st.id, prompt_version_id=prompt.id, status="completed", signal="买入",
            parsed_payload={"composite_score": 70},
            market_data_cutoff=datetime.combine(cutoff_day, datetime.min.time()).replace(hour=15),
        )
        real_db.add(rp)
        real_db.flush()
        rids.append(rp.id)
    real_db.commit()

    res = backtest_service.run_portfolio_backtest(
        real_db, report_ids=rids, holding_period_type="trading", holding_period_value=10, benchmark_code="HS300"
    )
    leg = res["details"][0]
    assert leg["status"] == "completed"
    assert date.fromisoformat(leg["buy_trade_date"]) > cutoff_day
    assert res["buy_trade_date"] == leg["buy_trade_date"]
    assert res["benchmark_return_pct"] == pytest.approx(leg["benchmark_return_pct"], abs=0.02)


def test_custom_runs_never_overwrite_auto_scorecard_rows(backtest_service, real_db):
    """自定义买入日 / 非沪深300 基准的 trading-30 不能覆盖自动 30 日那一行（成绩单读它）。"""
    bt = _seed_report_with_pending_bt(real_db, code="000021")
    assert backtest_service.process_pending(real_db) == 1
    real_db.refresh(bt)
    standard = (bt.status, bt.buy_trade_date, bt.return_pct, bt.benchmark_return_pct)
    assert standard[0] == "completed" and standard[3] is not None

    rid = bt.report_id
    custom_buy = bt.buy_trade_date + timedelta(days=7)
    res = backtest_service.run_portfolio_backtest(
        real_db, report_ids=[rid], holding_period_type="trading", holding_period_value=30,
        buy_trade_date=custom_buy, benchmark_code="HS300",
    )
    assert res["details"][0]["status"] == "completed"
    assert res["details"][0]["backtest_id"] is None
    assert date.fromisoformat(res["details"][0]["buy_trade_date"]) >= custom_buy
    res2 = backtest_service.run_portfolio_backtest(
        real_db, report_ids=[rid], holding_period_type="trading", holding_period_value=30, benchmark_code="中证500",
    )
    assert res2["details"][0]["backtest_id"] is None

    real_db.expire_all()
    rows = real_db.query(BacktestResult).filter_by(report_id=rid, holding_period_type="trading", holding_period_value=30).all()
    assert len(rows) == 1
    assert (rows[0].status, rows[0].buy_trade_date, rows[0].return_pct, rows[0].benchmark_return_pct) == standard


def test_standard_portfolio_run_reuses_auto_row(backtest_service, real_db):
    bt = _seed_report_with_pending_bt(real_db, code="000022")
    res = backtest_service.run_portfolio_backtest(
        real_db, report_ids=[bt.report_id], holding_period_type="trading", holding_period_value=30, benchmark_code="沪深300",
    )
    assert res["details"][0]["backtest_id"] == bt.id
    real_db.refresh(bt)
    assert bt.status == "completed" and bt.benchmark_return_pct is not None


def test_is_standard_run(backtest_service):
    std = backtest_service.is_standard_run
    assert std(buy_trade_date=None, exit_trade_date=None, benchmark_code="HS300")
    assert std(buy_trade_date=None, exit_trade_date=None, benchmark_code="000300")
    assert not std(buy_trade_date=date(2026, 1, 5), exit_trade_date=None, benchmark_code="HS300")
    assert not std(buy_trade_date=None, exit_trade_date=None, benchmark_code="中证500")
    assert not std(buy_trade_date=None, exit_trade_date=None, benchmark_code="")


def test_portfolio_standalone_codes_no_db_report(backtest_service, real_db):
    """CSV 仅有代码、无 Report 时仍可回测（不写库表）。"""
    buy_d = date.today() - timedelta(days=30)
    result = backtest_service.run_portfolio_backtest(
        real_db,
        portfolio_line_items=[
            {"kind": "stock", "stock_code": "000001", "stock_name": "平安银行", "composite_score": 55.0},
            {"kind": "stock", "stock_code": "600000", "stock_name": "浦发银行", "composite_score": 45.0},
        ],
        holding_period_type="trading",
        holding_period_value=5,
        buy_trade_date=buy_d,
        benchmark_code="HS300",
        weight_mode="equal",
        initial_capital=100000,
    )
    assert len(result["details"]) == 2
    assert result["details"][0].get("report_id") is None
    if result.get("curve"):
        assert any(p.get("benchmark_value") is not None for p in result["curve"])


def test_should_defer_pending_market_retry():
    from types import SimpleNamespace

    now = datetime(2026, 9, 15, 12, 0, 0)
    fresh = SimpleNamespace(
        error_message="未来行情不足，等待更多数据",
        calculated_at=now - timedelta(hours=1),
    )
    assert BacktestService._should_defer_pending_market_retry(fresh, now) is True

    stale = SimpleNamespace(
        error_message="买入日 2099-01-01 尚未到来",
        calculated_at=now - timedelta(hours=7),
    )
    assert BacktestService._should_defer_pending_market_retry(stale, now) is False

    fetch_fresh = SimpleNamespace(error_message="行情数据加载失败: x", calculated_at=now - timedelta(minutes=5))
    assert BacktestService._should_defer_pending_market_retry(fetch_fresh, now) is True
    fetch_stale = SimpleNamespace(error_message="行情数据加载失败: x", calculated_at=now - timedelta(minutes=31))
    assert BacktestService._should_defer_pending_market_retry(fetch_stale, now) is False
    no_data = SimpleNamespace(error_message="未获取到行情数据", calculated_at=now)
    assert BacktestService._should_defer_pending_market_retry(no_data, now) is True

    other = SimpleNamespace(error_message="买入开盘价无效: 0.0", calculated_at=now)
    assert BacktestService._should_defer_pending_market_retry(other, now) is False

    no_ts = SimpleNamespace(error_message="未来行情不足，等待更多数据", calculated_at=None)
    assert BacktestService._should_defer_pending_market_retry(no_ts, now) is False


def test_process_pending_skips_fresh_market_wait(backtest_service, real_db, monkeypatch):
    prompt = PromptVersion(
        version="v-defer",
        name="d",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    st = Stock(code="000001", name="x", market="SZ", industry=None)
    real_db.add(st)
    real_db.flush()
    rp = Report(
        stock_id=st.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=utcnow(),
        status="completed",
        signal="持有",
    )
    real_db.add(rp)
    real_db.flush()
    bt = BacktestResult(
        report_id=rp.id,
        holding_period_type="trading",
        holding_period_value=30,
        status="pending",
        error_message="未来行情不足，等待更多数据",
        calculated_at=utcnow(),
    )
    real_db.add(bt)
    real_db.commit()

    calls: list[int] = []
    monkeypatch.setattr(backtest_service, "run_backtest", lambda *a, **k: calls.append(1) or bt)
    n = backtest_service.process_pending(real_db)
    assert n == 0
    assert calls == []


def test_process_pending_filters_recent_attempts_in_sql(backtest_service, real_db, monkeypatch):
    """30 分钟内试过的 pending 不从库里取出来；更早的才交给 Python 判断等多久。"""
    fresh = _seed_report_with_pending_bt(real_db, code="000011")
    old = _seed_report_with_pending_bt(real_db, code="000012")
    fresh.calculated_at = utcnow() - timedelta(minutes=10)
    fresh.error_message = "未来行情不足，等待更多数据"
    old.calculated_at = utcnow() - timedelta(hours=2)
    old.error_message = "未来行情不足，等待更多数据"
    real_db.commit()
    considered: list[int] = []

    def spy(item, now):
        considered.append(item.id)
        return True

    monkeypatch.setattr(BacktestService, "_should_defer_pending_market_retry", staticmethod(spy))
    assert backtest_service.process_pending(real_db) == 0
    assert considered == [old.id]


def test_process_pending_uses_hs300_benchmark(backtest_service, real_db, monkeypatch):
    prompt = PromptVersion(
        version="v-hs300",
        name="d",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    st = Stock(code="000002", name="x", market="SZ", industry=None)
    real_db.add(st)
    real_db.flush()
    rp = Report(
        stock_id=st.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=utcnow(),
        status="completed",
        signal="买入",
    )
    real_db.add(rp)
    real_db.flush()
    bt = BacktestResult(
        report_id=rp.id,
        holding_period_type="trading",
        holding_period_value=30,
        status="pending",
    )
    real_db.add(bt)
    real_db.commit()

    seen: list[dict] = []

    def fake_run(db, item, **kwargs):
        seen.append(kwargs)
        return item

    monkeypatch.setattr(backtest_service, "run_backtest", fake_run)
    n = backtest_service.process_pending(real_db)
    assert n == 1
    assert seen == [{"benchmark_code": BacktestService.DEFAULT_BENCHMARK_CODE, "fetch_error_status": "pending"}]
    assert BacktestService.DEFAULT_BENCHMARK_CODE == "000300"


def _seed_report_with_pending_bt(db, code: str = "000004") -> BacktestResult:
    prompt = PromptVersion(
        version=f"v-net-{code}",
        name="d",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    db.add(prompt)
    db.flush()
    st = Stock(code=code, name="x", market="SZ", industry=None)
    db.add(st)
    db.flush()
    rp = Report(
        stock_id=st.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=utcnow() - timedelta(days=60),
        status="completed",
        signal="买入",
    )
    db.add(rp)
    db.flush()
    bt = BacktestResult(report_id=rp.id, holding_period_type="trading", holding_period_value=30, status="pending")
    db.add(bt)
    db.commit()
    return bt


class _DownMarket(SyntheticMarketDataService):
    def fetch_history(self, stock_code, start, end):
        raise RuntimeError("所有数据源均失败")


def test_manual_backtest_network_error_fails(real_db):
    svc = BacktestService(_DownMarket())
    bt = _seed_report_with_pending_bt(real_db)
    out = svc.run_backtest(real_db, bt)
    assert out.status == "failed"
    assert out.error_message.startswith(BacktestService.FETCH_FAIL_PREFIX)


def test_auto_backtest_network_error_stays_pending_then_defers(real_db):
    """维护环遇到断网不能把 30/40/50 判死：保持 pending，30 分钟内不再重打。"""
    svc = BacktestService(_DownMarket())
    bt = _seed_report_with_pending_bt(real_db)
    assert svc.process_pending(real_db) == 1
    real_db.refresh(bt)
    assert bt.status == "pending"
    assert bt.error_message.startswith(BacktestService.FETCH_FAIL_PREFIX)
    assert bt.calculated_at is not None
    assert svc.process_pending(real_db) == 0

    svc.market_service = SyntheticMarketDataService()
    bt.calculated_at = utcnow() - timedelta(minutes=31)
    real_db.commit()
    assert svc.process_pending(real_db) == 1
    real_db.refresh(bt)
    assert bt.status == "completed"
    assert bt.return_pct is not None
    assert bt.benchmark_return_pct is not None


def test_fill_missing_benchmarks_keeps_return(backtest_service, real_db):
    m = backtest_service.market_service
    df = m.fetch_history("000001", date.today() - timedelta(days=180), date.today())
    buy_d, exit_d = _pick_buy_and_exit_trading(df, 30)
    if exit_d is None:
        pytest.skip("日线不足 30 交易日")

    prompt = PromptVersion(
        version="v-fill-bm",
        name="d",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    st = Stock(code="000001", name="x", market="SZ", industry=None)
    real_db.add(st)
    real_db.flush()
    rp = Report(
        stock_id=st.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=datetime.combine(buy_d, datetime.min.time()),
        status="completed",
        signal="买入",
    )
    real_db.add(rp)
    real_db.flush()
    bt = BacktestResult(
        report_id=rp.id,
        holding_period_type="trading",
        holding_period_value=30,
        status="pending",
    )
    real_db.add(bt)
    real_db.commit()

    out = backtest_service.run_backtest(real_db, bt, benchmark_code="000300")
    if out.status != "completed":
        pytest.skip(f"回测未完成: {out.status} {out.error_message}")
    saved_ret = out.return_pct
    assert saved_ret is not None
    assert out.benchmark_return_pct is not None
    out.benchmark_return_pct = None
    real_db.commit()

    n = backtest_service.fill_missing_benchmarks(real_db)
    assert n == 1
    real_db.refresh(out)
    assert out.return_pct == saved_ret
    assert out.benchmark_return_pct is not None
    assert out.status == "completed"


def test_fill_missing_benchmarks_defers_recent_failure(backtest_service, real_db):
    prompt = PromptVersion(
        version="v-fill-defer",
        name="d",
        template="t",
        model_name="deepseek-chat",
        temperature=0.2,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    real_db.add(prompt)
    real_db.flush()
    st = Stock(code="000003", name="x", market="SZ", industry=None)
    real_db.add(st)
    real_db.flush()
    rp = Report(
        stock_id=st.id,
        prompt_version_id=prompt.id,
        market_data_cutoff=utcnow(),
        status="completed",
        signal="买入",
    )
    real_db.add(rp)
    real_db.flush()
    bt = BacktestResult(
        report_id=rp.id,
        holding_period_type="trading",
        holding_period_value=30,
        status="completed",
        return_pct=5.0,
        buy_trade_date=date.today() - timedelta(days=40),
        exit_trade_date=date.today() - timedelta(days=1),
        error_message=f"{BacktestService.FILL_BENCHMARK_FAIL_PREFIX}：x",
        calculated_at=utcnow(),
    )
    real_db.add(bt)
    real_db.commit()
    n = backtest_service.fill_missing_benchmarks(real_db)
    assert n == 0
    real_db.refresh(bt)
    assert bt.benchmark_return_pct is None
