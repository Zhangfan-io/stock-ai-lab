"""组合回测的净值曲线与汇总指标（纯函数，无网络、无数据库）。

- 净值先按**逐个交易日**算（最大回撤、期末值都用日频，不会因为抽稀漏掉最低点）；
- 再按时间跨度自动抽稀成「日 / 周 / 月」给前端画图：半年内逐日，两年内每周最后一个交易日，再长按月。
  每只股票的买入日、卖出日和净值最低日总会保留，曲线上的跳变与回撤底不会被抹平。
- 每只股票只用回测时已经拉到的那一份日线（``history``），按日期「截至当日最近收盘」对齐，不按天再取价。
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date

import pandas as pd

GRANULARITIES = ("auto", "day", "week", "month")
GRANULARITY_LABELS = {"day": "日", "week": "周", "month": "月"}
# 交易日个数阈值：≤130（约半年）逐日；≤520（约两年）按周；再长按月。
DAY_MAX_POINTS = 130
WEEK_MAX_POINTS = 520


def resolve_granularity(n_trading_days: int, requested: str | None = "auto") -> str:
    req = (requested or "auto").strip().lower()
    if req in ("day", "week", "month"):
        return req
    if n_trading_days <= DAY_MAX_POINTS:
        return "day"
    if n_trading_days <= WEEK_MAX_POINTS:
        return "week"
    return "month"


def sample_dates(dates: list[date], granularity: str, keep: Iterable[date] = ()) -> list[date]:
    """每周 / 每月取最后一个交易日；首日、末日与 ``keep`` 里落在序列中的日期总会保留。"""
    if granularity == "day" or len(dates) <= 2:
        return list(dates)
    bucket = (lambda d: d.isocalendar()[:2]) if granularity == "week" else (lambda d: (d.year, d.month))
    last_of_bucket: dict[tuple, date] = {}
    for d in dates:
        last_of_bucket[bucket(d)] = d
    picked = set(last_of_bucket.values()) | {dates[0], dates[-1]}
    universe = set(dates)
    picked |= {d for d in keep if d in universe}
    return sorted(picked)


def close_asof(history: pd.DataFrame, dates: list[date]) -> pd.Series:
    """``dates`` 上每天「截至当日最近一根 K 线」的收盘价（停牌日沿用前收）；早于首根 K 线为 NaN。"""
    frame = history[["日期", "收盘"]].dropna()
    series = pd.Series(
        pd.to_numeric(frame["收盘"], errors="coerce").to_numpy(),
        index=pd.DatetimeIndex(frame["日期"]).normalize(),
    )
    series = series[~series.index.duplicated(keep="last")].sort_index()
    target = pd.DatetimeIndex([pd.Timestamp(d) for d in dates])
    return series.reindex(series.index.union(target)).ffill().reindex(target)


def position_values(position: dict, dates: list[date]) -> list[float]:
    """单只持仓在 ``dates`` 上的市值：买入前 = 投入资金；持有期 = 投入 × 收盘 / 买入价；卖出当日起 = 期末资金
    （与明细表的「期末资金」同一个数，组合期末值 = 各只期末 + 现金，不会差几分钱）。"""
    allocated = float(position["allocated_capital"])
    final = float(position["final_capital"])
    buy_d, exit_d = position["buy_trade_date"], position["exit_trade_date"]
    buy_px = float(position["buy_price"])
    closes = close_asof(position["history"], dates)
    out: list[float] = []
    for d, px in zip(dates, closes.tolist()):
        if d < buy_d:
            out.append(allocated)
        elif d >= exit_d:
            out.append(final)
        elif px is None or not math.isfinite(px) or buy_px <= 0:
            out.append(allocated)
        else:
            out.append(allocated * px / buy_px)
    return out


def trading_dates(positions: list[dict]) -> list[date]:
    """所有持仓在各自持有期内出现过的交易日（并集，升序）。"""
    all_dates: set[date] = set()
    for p in positions:
        days = pd.to_datetime(p["history"]["日期"]).dt.date
        mask = (days >= p["buy_trade_date"]) & (days <= p["exit_trade_date"])
        all_dates.update(days[mask].tolist())
    return sorted(all_dates)


def max_drawdown_pct(values: list[float]) -> float | None:
    if not values:
        return None
    peak = values[0]
    worst = 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return round(worst * 100, 2)


def annualized_return_pct(total_return_pct: float | None, start: date | None, end: date | None) -> float | None:
    """按自然日年化。持有不足 7 天不年化（短期年化会把一两天的波动放大成离谱数字）。"""
    if total_return_pct is None or start is None or end is None:
        return None
    days = (end - start).days
    growth = 1 + total_return_pct / 100
    if days < 7 or growth <= 0:
        return None
    return round((growth ** (365 / days) - 1) * 100, 2)


def build_portfolio_curve(
    positions: list[dict],
    *,
    cash: float,
    initial_capital: float,
    granularity: str = "auto",
) -> dict:
    """返回 ``{"curve", "daily_values", "dates", "granularity", "points_total", "max_drawdown_pct", "trough_date"}``。

    ``positions`` 每项需有 history / buy_trade_date / exit_trade_date / buy_price / allocated_capital / final_capital。
    """
    daily = trading_dates(positions)
    if not daily:
        return {"curve": [], "dates": [], "daily_values": [], "granularity": "day", "points_total": 0,
                "max_drawdown_pct": None, "trough_date": None}
    totals = [cash] * len(daily)
    for p in positions:
        totals = [t + v for t, v in zip(totals, position_values(p, daily))]
    totals = [round(v, 2) for v in totals]
    trough_idx = min(range(len(totals)), key=lambda i: totals[i])
    gran = resolve_granularity(len(daily), granularity)
    keep = {p["buy_trade_date"] for p in positions} | {p["exit_trade_date"] for p in positions} | {daily[trough_idx]}
    sampled = sample_dates(daily, gran, keep)
    value_of = dict(zip(daily, totals))
    curve = [
        {
            "date": d.isoformat(),
            "portfolio_value": value_of[d],
            "portfolio_return_pct": round((value_of[d] / initial_capital - 1) * 100, 2) if initial_capital else None,
        }
        for d in sampled
    ]
    return {
        "curve": curve,
        "dates": sampled,
        "daily_values": totals,
        "granularity": gran,
        "points_total": len(daily),
        "max_drawdown_pct": max_drawdown_pct(totals),
        "trough_date": daily[trough_idx].isoformat(),
    }


def benchmark_values(
    history: pd.DataFrame, dates: list[date], buy_date: date, buy_price: float, initial_capital: float
) -> list[float]:
    """基准按同一笔初始资金在 ``buy_date`` 开盘买入的市值；买入日之前记初始资金。"""
    closes = close_asof(history, dates)
    out: list[float] = []
    for d, px in zip(dates, closes.tolist()):
        if d < buy_date or px is None or not math.isfinite(px):
            out.append(float(initial_capital))
        else:
            out.append(round(initial_capital * px / buy_price, 2))
    return out


def normalize_custom_weights(raw: list[object]) -> tuple[list[float], float]:
    """自定义仓位（百分比）→ (各自占初始资金的比例, 现金比例)。

    合计 ≤100%：按填的比例投入，剩下留作现金；合计 >100%：等比缩到 100%，现金 0。
    空值、负数、非数当 0。全部为 0 时抛错。
    """
    vals: list[float] = []
    for v in raw:
        try:
            f = float(v)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            f = 0.0
        vals.append(f if math.isfinite(f) and f > 0 else 0.0)
    total = sum(vals)
    if total <= 0:
        raise ValueError("自定义仓位合计为 0：请至少给一只股票填大于 0 的仓位比例")
    if total > 100:
        return [v / total for v in vals], 0.0
    return [v / 100 for v in vals], round(1 - total / 100, 6)
