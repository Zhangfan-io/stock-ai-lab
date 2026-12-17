"""确定性合成日线，供回测等测试在无外网时通过。"""
from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from app.services.market_service import MarketDataService


def _stock_seed(code: str) -> float:
    return float(sum(ord(c) for c in str(code)) % 500) / 50.0


def make_synthetic_daily(stock_code: str, start: date, end: date) -> pd.DataFrame:
    """生成与 AkShare 日线结构一致的 DataFrame，覆盖 [start,end] 并适当外扩以满足回测窗口。"""
    if end < start:
        start, end = end, start
    today = date.today()
    lo = min(start, today - timedelta(days=420))
    hi = max(end, today + timedelta(days=20))
    idx = pd.bdate_range(lo, hi)
    n = len(idx)
    if n == 0:
        return pd.DataFrame(columns=["日期", "开盘", "收盘", "最高", "最低", "成交量"])
    h = _stock_seed(stock_code)
    t = np.arange(n, dtype=float)
    close = 10.0 + h + t * 0.015
    open_ = np.roll(close, 1)
    open_[0] = close[0] - 0.02
    high = close + 0.25
    low = close - 0.25
    vol = 8000 + (np.arange(n) % 60) * 120
    return (
        pd.DataFrame(
            {
                "日期": idx,
                "开盘": open_,
                "收盘": close,
                "最高": high,
                "最低": low,
                "成交量": vol,
            }
        )
        .sort_values("日期")
        .reset_index(drop=True)
    )


class SyntheticMarketDataService(MarketDataService):
    """不访问外网；fetch_history / fetch_benchmark_history 返回合成数据。"""

    def fetch_history(self, stock_code: str, start: date, end: date) -> pd.DataFrame:
        return make_synthetic_daily(stock_code, start, end)

    def fetch_history_with_source(self, stock_code: str, start: date, end: date) -> tuple[pd.DataFrame, str]:
        return self.fetch_history(stock_code, start, end), "合成日线"

    def fetch_benchmark_history(self, benchmark_code: str, start: date, end: date) -> pd.DataFrame:
        return make_synthetic_daily(f"BM:{benchmark_code}", start, end)
