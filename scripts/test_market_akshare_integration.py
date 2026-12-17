#!/usr/bin/env python3
"""外网冒烟：逐项检查生产代码实际调用的 AkShare 接口是否还通、列名是否还对。

- 回测行情 ``MarketDataService``：个股前复权日线（要有真实开盘价）、基准指数（HS300）。
- 送 AI 的数据 ``StockThinkInfoFetcher``：东财估值日表、财务分析指标、十大股东；日线与回测同源（前复权，换算到截止日基准）。

用法（项目根目录）::

    python scripts/test_market_akshare_integration.py
    python scripts/test_market_akshare_integration.py --code 600036 --name 招商银行
    python scripts/test_market_akshare_integration.py --quick     # 只查回测行情 + 基准
    python scripts/test_market_akshare_integration.py --fetcher   # 额外跑 InfoFetcher 全链路（较慢）

改 AkShare 相关代码前后都跑一遍；契约/列名问题记为失败，网络问题记为警告（``--strict-network`` 也算失败）。
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import akshare as ak  # noqa: E402

from app.services.batch_analysis_prescreen import extract_pe_pb, prescreen_batch_stock  # noqa: E402
from app.services.market_service import MarketDataService, _no_proxy, exchange_prefix  # noqa: E402
from app.services.stock_think_info_fetcher import (  # noqa: E402
    StockThinkInfoFetcher,
    _valuation_fields,
    filter_published_financials,
    top10_period_candidates,
)
from app.utils import calendar_today, dataframe_column_ci, normalize_zh_a_stock_code_6digit  # noqa: E402

DEFAULT_CODE = "600519"
DEFAULT_NAME = "贵州茅台"

_NETWORK_MARKERS = ("Connection", "RemoteDisconnected", "timeout", "Timeout", "timed out", "SSLError", "403", "429")


def _is_network_error(exc: BaseException) -> bool:
    msg = f"{type(exc).__name__}: {exc}"
    return any(m in msg for m in _NETWORK_MARKERS)


class CheckResult:
    def __init__(self) -> None:
        self.passed: list[str] = []
        self.failed: list[str] = []
        self.warned: list[str] = []

    def ok(self, name: str, detail: str = "") -> None:
        self.passed.append(name + (f" — {detail}" if detail else ""))

    def fail(self, name: str, detail: str) -> None:
        self.failed.append(f"{name}: {detail}")

    def warn(self, name: str, detail: str) -> None:
        self.warned.append(f"{name}: {detail}")

    def error(self, name: str, exc: BaseException) -> None:
        if _is_network_error(exc):
            self.warn(name, f"网络异常（非契约问题）: {exc}")
        else:
            self.fail(name, f"{type(exc).__name__}: {exc}")

    def exit_code(self, *, strict_network: bool = False) -> int:
        return 1 if self.failed or (strict_network and self.warned) else 0


def _call(fn, **kwargs):
    with _no_proxy():
        return fn(**kwargs)


def check_backtest_history(r: CheckResult, code: str) -> None:
    name = "回测日线 fetch_history"
    today = calendar_today()
    t0 = time.time()
    try:
        df = MarketDataService().fetch_history(code, today - timedelta(days=120), today)
    except Exception as exc:
        r.error(name, exc)
        return
    if df.empty:
        r.fail(name, "返回空表")
        return
    if (df["开盘"] == df["收盘"]).all():
        r.warn(name, "开盘价全等于收盘价：新浪/腾讯前复权都没拿到，已退到东财收盘价兜底（不复权）")
    else:
        r.ok(name, f"{time.time() - t0:.1f}s rows={len(df)} 最新 {df['日期'].iat[-1].date()} 开={df['开盘'].iat[-1]} 收={df['收盘'].iat[-1]}")


def check_benchmark(r: CheckResult) -> None:
    name = "基准指数 fetch_benchmark_history(HS300)"
    today = calendar_today()
    t0 = time.time()
    try:
        df = MarketDataService().fetch_benchmark_history("HS300", today - timedelta(days=120), today)
    except Exception as exc:
        r.error(name, exc)
        return
    elapsed = time.time() - t0
    if df.empty:
        r.fail(name, f"返回空表（{elapsed:.1f}s）：相对 HS300、基准曲线都会缺失")
    else:
        r.ok(name, f"{elapsed:.1f}s rows={len(df)} 最新 {df['日期'].iat[-1].date()} 收={df['收盘'].iat[-1]}")


def check_stock_value_em(r: CheckResult, code: str) -> dict:
    name = "stock_value_em（送 AI 估值 + 实际收盘价）"
    try:
        df = _call(ak.stock_value_em, symbol=code)
    except Exception as exc:
        r.error(name, exc)
        return {}
    if df is None or df.empty:
        r.fail(name, "返回空表")
        return {}
    date_c = dataframe_column_ci(df, "数据日期", "日期", "trade_date")
    close_c = dataframe_column_ci(df, "当日收盘价", "收盘", "close")
    if not date_c or not close_c:
        r.fail(name, f"缺日期或收盘价列，实际列: {list(df.columns)[:14]}")
        return {}
    fields = _valuation_fields(df)
    missing = [k for k in ("市盈率-TTM", "市净率", "总市值") if k not in fields]
    if missing:
        r.fail(name, f"估值字段缺失 {missing}，实际列: {list(df.columns)[:14]}")
    else:
        r.ok(name, f"rows={len(df)} 估值日期={fields.get('估值日期')} PE(TTM)={fields.get('市盈率-TTM')} PB={fields.get('市净率')}")
    return fields


def check_financials(r: CheckResult, code: str) -> None:
    name = "stock_financial_analysis_indicator"
    try:
        df = _call(ak.stock_financial_analysis_indicator, symbol=code, start_year="2020")
    except Exception as exc:
        r.error(name, exc)
        return
    if df is None or df.empty:
        r.warn(name, "空表（该股无数据或接口变动）")
        return
    kept, note = filter_published_financials(df, calendar_today() - timedelta(days=200), live=False)
    if note and "无法解析" in note:
        r.fail(name, f"报告期列无法解析，历史截止日无法过滤：{note}")
        return
    r.ok(name, f"rows={len(df)} 半年前截止日可见 {len(kept)} 期；ROE 列={'净资产收益率(%)' in df.columns}")


def check_top10(r: CheckResult, code: str) -> None:
    name = "stock_gdfx_top_10_em"
    symbol = exchange_prefix(code) + code
    tried: list[str] = []
    for period in top10_period_candidates(calendar_today(), live=True):
        tried.append(period)
        try:
            df = _call(ak.stock_gdfx_top_10_em, symbol=symbol, date=period)
        except Exception:
            continue  # 该期未披露时接口抛错属预期
        if df is not None and not df.empty:
            r.ok(name, f"symbol={symbol} 报告期={period} rows={len(df)}")
            return
    r.warn(name, f"尝试 {tried} 均无数据")


def check_prescreen(r: CheckResult, cname: str, fields: dict) -> None:
    pe, pb = extract_pe_pb(fields)
    res = prescreen_batch_stock(stock_name=cname, pe=pe, pb=pb)
    r.ok("初筛", f"reject={res.reject_reason!r} pe={pe} pb={pb}")


def check_info_fetcher(r: CheckResult, code: str, cname: str) -> None:
    name = "StockThinkInfoFetcher 全链路"
    t0 = time.time()
    try:
        proc, raw, sidecar = StockThinkInfoFetcher().collect_raw_and_processed_text(code, cname)
    except Exception as exc:
        r.error(name, exc)
        return
    daily = sidecar.get("daily")
    if daily is None or getattr(daily, "empty", True):
        r.fail(name, "sidecar.daily 为空")
        return
    warn_block = proc.split("# 警告", 1)[1].strip().replace("\n", " ") if "# 警告" in proc else "无"
    source = raw.split("# 日线来源", 1)[1].split("\n# ", 1)[0].strip().replace("\n", " ") if "# 日线来源" in raw else "?"
    detail = f"{time.time() - t0:.1f}s proc={len(proc)}字 raw={len(raw)}字 日线来源: {source[:120]} 警告: {warn_block[:160]}"
    if '"前复权": true' not in source:
        r.warn(name, "送 AI 日线退回了未复权的估值表收盘价 — " + detail)
    else:
        r.ok(name, detail)


def main() -> int:
    parser = argparse.ArgumentParser(description="AkShare 生产接口外网冒烟")
    parser.add_argument("--code", default=DEFAULT_CODE, help="6 位 A 股代码")
    parser.add_argument("--name", default=DEFAULT_NAME, help="股票简称（初筛名称规则）")
    parser.add_argument("--quick", action="store_true", help="只查回测行情与基准")
    parser.add_argument("--fetcher", action="store_true", help="额外跑 InfoFetcher 全链路（较慢）")
    parser.add_argument("--strict-network", action="store_true", help="网络类警告也视为失败")
    args = parser.parse_args()

    try:
        code = normalize_zh_a_stock_code_6digit(args.code)
    except ValueError as exc:
        print(f"代码无效: {exc}")
        return 2
    cname = (args.name or "").strip() or code
    r = CheckResult()
    print(f"=== AkShare 冒烟 code={code} name={cname!r} ===\n")

    check_backtest_history(r, code)
    check_benchmark(r)
    if not args.quick:
        fields = check_stock_value_em(r, code)
        check_financials(r, code)
        check_top10(r, code)
        check_prescreen(r, cname, fields)
        if args.fetcher:
            check_info_fetcher(r, code, cname)

    _print_summary(r)
    return r.exit_code(strict_network=args.strict_network)


def _print_summary(r: CheckResult) -> None:
    print("--- 通过 ---")
    for line in r.passed:
        print(f"  [OK] {line}")
    if r.warned:
        print("\n--- 警告（未计失败）---")
        for line in r.warned:
            print(f"  [WARN] {line}")
    if r.failed:
        print("\n--- 失败 ---")
        for line in r.failed:
            print(f"  [FAIL] {line}")
    print(f"\n合计: {len(r.passed)} 通过, {len(r.warned)} 警告, {len(r.failed)} 失败")


if __name__ == "__main__":
    pd.set_option("display.width", 200)
    raise SystemExit(main())
