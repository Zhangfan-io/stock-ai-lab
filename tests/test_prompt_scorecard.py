"""提示词成绩单：按版本汇总自动 30 交易日回测。"""

from __future__ import annotations

from app.services.prompt_stats import summarize_prompt_scorecard


def _row(**kwargs):
    base = {
        "prompt_version_id": 1,
        "prompt_version": "v1.0.0",
        "prompt_name": "默认",
        "is_active": True,
        "stock_id": 1,
        "stock_code": "000001",
        "status": "completed",
        "signal": "买入",
        "composite_score": 80,
        "backtests": [
            {
                "holding_period_type": "trading",
                "holding_period_value": 30,
                "status": "completed",
                "return_pct": 10.0,
                "benchmark_return_pct": 2.0,
            }
        ],
    }
    base.update(kwargs)
    return base


def test_scorecard_empty():
    assert summarize_prompt_scorecard([]) == []


def test_scorecard_ignores_pending_and_failed_for_returns():
    rows = [
        _row(),
        _row(
            status="failed",
            signal=None,
            composite_score=None,
            backtests=[],
        ),
        _row(
            signal="买入",
            composite_score=70,
            stock_id=3,
            stock_code="000003",
            backtests=[
                {
                    "holding_period_type": "trading",
                    "holding_period_value": 30,
                    "status": "pending",
                    "return_pct": None,
                    "benchmark_return_pct": None,
                }
            ],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            prompt_name="新",
            is_active=False,
            signal="持有",
            composite_score=50,
            backtests=[
                {
                    "holding_period_type": "trading",
                    "holding_period_value": 30,
                    "status": "completed",
                    "return_pct": 1.0,
                    "benchmark_return_pct": 2.0,
                }
            ],
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    by_ver = {r["prompt_version"]: r for r in out}
    a = by_ver["v1.0.0"]
    assert a["completed_n"] == 2
    assert a["failed_n"] == 1
    assert a["buy_n"] == 2
    assert a["pending30_n"] == 1
    assert a["n30"] == 1
    assert a["buy_n30"] == 1
    assert a["buy_mean_return_pct"] == 10.0
    assert a["buy_mean_excess_pct"] == 8.0
    assert a["mean_score"] == 75.0
    assert a["stock_n"] == 2
    b = by_ver["v1.1.0"]
    assert b["buy_n"] == 0
    assert b["hold_n"] == 1
    assert b["buy_mean_return_pct"] is None
    assert out[0]["prompt_version"] == "v1.0.0"


def _buy(stock_id: int, ret: float):
    return _row(
        stock_id=stock_id,
        stock_code=f"{stock_id:06d}",
        backtests=[
            {"holding_period_type": "trading", "holding_period_value": 30, "status": "completed", "return_pct": ret, "benchmark_return_pct": 0.0}
        ],
    )


def test_scorecard_buy_ci95_and_win_rate():
    out = summarize_prompt_scorecard([_buy(1, 10.0), _buy(2, -2.0), _buy(3, 4.0), _buy(4, 8.0)])
    r = out[0]
    assert r["buy_n30"] == 4
    assert r["buy_mean_return_pct"] == 5.0
    assert r["buy_win_rate_pct"] == 75.0
    # sd = sqrt(((5)^2 + (-7)^2 + (-1)^2 + 3^2) / 3) = sqrt(28)；t(3)=3.182 → 3.182*sqrt(28)/2
    assert r["buy_ci95_pct"] == 8.42


def test_scorecard_ci95_needs_two_samples():
    r = summarize_prompt_scorecard([_buy(1, 10.0)])[0]
    assert r["buy_ci95_pct"] is None
    assert r["buy_win_rate_pct"] == 100.0
    empty = summarize_prompt_scorecard([_row(signal="持有", composite_score=50)])[0]
    assert empty["buy_ci95_pct"] is None and empty["buy_win_rate_pct"] is None


def test_scorecard_ci95_large_sample_uses_normal_quantile():
    rows = [_buy(i, float(i % 2 * 2 - 1)) for i in range(1, 41)]  # ±1 交替，sd≈1.0127
    r = summarize_prompt_scorecard(rows)[0]
    assert r["buy_mean_return_pct"] == 0.0
    assert r["buy_win_rate_pct"] == 50.0
    assert r["buy_ci95_pct"] == 0.31  # 1.96 * 1.0127 / sqrt(40)


def test_scorecard_buy_only_mean_not_diluted_by_hold():
    rows = [
        _row(signal="买入", backtests=[{"holding_period_type": "trading", "holding_period_value": 30, "status": "completed", "return_pct": 20.0, "benchmark_return_pct": 0.0}]),
        _row(signal="持有", stock_id=2, stock_code="000002", composite_score=40, backtests=[{"holding_period_type": "trading", "holding_period_value": 30, "status": "completed", "return_pct": -10.0, "benchmark_return_pct": 0.0}]),
    ]
    out = summarize_prompt_scorecard(rows)
    assert len(out) == 1
    assert out[0]["mean_return_pct"] == 5.0
    assert out[0]["buy_mean_return_pct"] == 20.0
    assert out[0]["buy_n30"] == 1
    assert out[0]["n30"] == 2
    assert out[0]["stock_n"] == 2
    assert out[0]["skip_n30"] == 1
    assert out[0]["skip_mean_return_pct"] == -10.0
    assert out[0]["buy_skip_delta_pct"] == 30.0


def test_scorecard_skips_prescreen_rejects():
    rows = [
        _row(signal="买入", composite_score=80, backtests=[_bt(30, 10.0, 1.0)]),
        _row(
            stock_id=2,
            stock_code="000002",
            signal="卖出",
            composite_score=0,
            prescreen_skip=True,
            backtests=[],
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    assert out[0]["completed_n"] == 1
    assert out[0]["sell_n"] == 0
    assert out[0]["mismatch_n"] == 0
    assert out[0]["mean_score"] == 80.0
    assert out[0]["stock_n"] == 1


def test_scorecard_counts_distinct_stocks():
    rows = [
        _row(stock_id=1, stock_code="000001"),
        _row(stock_id=2, stock_code="000002"),
        _row(stock_id=1, stock_code="000001", signal="持有", composite_score=50),
    ]
    out = summarize_prompt_scorecard(rows)
    assert out[0]["stock_n"] == 2
    assert out[0]["completed_n"] == 3


def _bt(period, ret, bench=0.0, status="completed"):
    return {
        "holding_period_type": "trading",
        "holding_period_value": period,
        "status": status,
        "return_pct": ret,
        "benchmark_return_pct": bench,
    }


def test_scorecard_buy_means_include_40_and_50():
    rows = [
        _row(
            backtests=[
                _bt(30, 10.0, 2.0),
                _bt(40, 8.0, 1.0),
                _bt(50, 6.0, 0.0),
            ]
        )
    ]
    out = summarize_prompt_scorecard(rows)
    assert out[0]["buy_mean_return_pct"] == 10.0
    assert out[0]["buy_n40"] == 1
    assert out[0]["buy_mean_return_40_pct"] == 8.0
    assert out[0]["buy_n50"] == 1
    assert out[0]["buy_mean_return_50_pct"] == 6.0


def test_overlap_same_stock_and_cutoff_vs_active():
    cutoff = "2026-01-05 15:00:00"
    rows = [
        _row(
            prompt_version_id=1,
            is_active=True,
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, 20.0)],
        ),
        _row(
            prompt_version_id=1,
            is_active=True,
            stock_id=2,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="持有",
            composite_score=50,
            backtests=[_bt(30, -10.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            prompt_name="新",
            is_active=False,
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="持有",
            composite_score=50,
            backtests=[_bt(30, 20.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            prompt_name="新",
            is_active=False,
            stock_id=2,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, -10.0)],
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    by_ver = {r["prompt_version"]: r for r in out}
    a = by_ver["v1.0.0"]
    b = by_ver["v1.1.0"]
    assert a["is_overlap_ref"] is True
    assert a["overlap_n"] == 2
    assert a["overlap_delta_pct"] == 0.0
    assert b["is_overlap_ref"] is False
    assert b["overlap_ref_version"] == "v1.0.0"
    assert b["overlap_n"] == 2
    assert b["overlap_buy_n30"] == 1
    assert b["overlap_buy_mean_return_pct"] == -10.0
    assert b["overlap_ref_buy_mean_return_pct"] == 20.0
    assert b["overlap_delta_pct"] == -30.0


def test_overlap_requires_same_cutoff_day():
    rows = [
        _row(
            is_active=True,
            stock_id=1,
            market_data_cutoff="2026-01-05 15:00:00",
            generated_at="2026-01-05 16:00:00",
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            is_active=False,
            stock_id=1,
            market_data_cutoff="2026-06-01 15:00:00",
            generated_at="2026-06-01 16:00:00",
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    b = next(r for r in out if r["prompt_version"] == "v1.1.0")
    assert b["overlap_n"] == 0
    assert b["overlap_buy_mean_return_pct"] is None
    assert b["overlap_delta_pct"] is None


def test_scorecard_ignores_buy_when_score_below_band():
    rows = [
        _row(signal="买入", composite_score=80, backtests=[_bt(30, 10.0, 1.0)]),
        _row(
            stock_id=2,
            stock_code="000002",
            signal="买入",
            composite_score=40,
            backtests=[_bt(30, 90.0, 0.0)],
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    assert out[0]["buy_n"] == 2
    assert out[0]["mismatch_n"] == 1
    assert out[0]["buy_n30"] == 1
    assert out[0]["buy_mean_return_pct"] == 10.0
    assert out[0]["skip_n30"] == 1
    assert out[0]["buy_skip_delta_pct"] == -80.0


def test_scorecard_latest_exam_wins_on_same_stock_cutoff():
    cutoff = "2026-01-05 15:00:00"
    rows = [
        _row(
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 10:00:00",
            signal="买入",
            composite_score=80,
            backtests=[_bt(30, 50.0, 0.0)],
        ),
        _row(
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-06 10:00:00",
            signal="持有",
            composite_score=50,
            backtests=[_bt(30, -5.0, 0.0)],
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    assert out[0]["completed_n"] == 2
    assert out[0]["exam_n"] == 1
    assert out[0]["buy_n"] == 1
    assert out[0]["buy_n30"] == 0
    assert out[0]["buy_mean_return_pct"] is None
    assert out[0]["n30"] == 1
    assert out[0]["mean_return_pct"] == -5.0
    assert out[0]["skip_n30"] == 1


def test_scorecard_sorts_by_overlap_delta_not_raw_buy_mean():
    cutoff = "2026-01-05 15:00:00"
    rows = [
        _row(
            prompt_version_id=1,
            is_active=True,
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, 1.0)],
        ),
        _row(
            prompt_version_id=1,
            is_active=True,
            stock_id=2,
            stock_code="000002",
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="持有",
            composite_score=50,
            backtests=[_bt(30, 40.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            is_active=False,
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, 1.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            is_active=False,
            stock_id=2,
            stock_code="000002",
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, 40.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            is_active=False,
            stock_id=9,
            stock_code="000009",
            market_data_cutoff="2025-01-01 15:00:00",
            generated_at="2025-01-01 16:00:00",
            signal="买入",
            backtests=[_bt(30, -80.0)],
        ),
    ]
    out = summarize_prompt_scorecard(rows)
    assert out[0]["prompt_version"] == "v1.1.0"
    assert out[0]["overlap_delta_pct"] == 19.5
    assert out[0]["buy_mean_return_pct"] < out[1]["buy_mean_return_pct"]


def test_overlap_explicit_ref_overrides_active():
    cutoff = "2026-01-05 15:00:00"
    rows = [
        _row(
            prompt_version_id=1,
            is_active=True,
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, 20.0)],
        ),
        _row(
            prompt_version_id=1,
            is_active=True,
            stock_id=2,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="持有",
            composite_score=50,
            backtests=[_bt(30, -10.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            prompt_name="新",
            is_active=False,
            stock_id=1,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="持有",
            composite_score=50,
            backtests=[_bt(30, 20.0)],
        ),
        _row(
            prompt_version_id=2,
            prompt_version="v1.1.0",
            prompt_name="新",
            is_active=False,
            stock_id=2,
            market_data_cutoff=cutoff,
            generated_at="2026-01-05 16:00:00",
            signal="买入",
            backtests=[_bt(30, -10.0)],
        ),
    ]
    out = summarize_prompt_scorecard(rows, ref_prompt_id=2)
    by_id = {r["prompt_version_id"]: r for r in out}
    assert by_id[2]["is_overlap_ref"] is True
    assert by_id[1]["is_overlap_ref"] is False
    assert by_id[1]["overlap_ref_version"] == "v1.1.0"
    assert by_id[1]["overlap_n"] == 2
    assert by_id[1]["overlap_buy_mean_return_pct"] == 20.0
    assert by_id[1]["overlap_ref_buy_mean_return_pct"] == -10.0
    assert by_id[1]["overlap_delta_pct"] == 30.0
    default_ref = next(r for r in summarize_prompt_scorecard(rows) if r["is_overlap_ref"])
    assert default_ref["prompt_version_id"] == 1
