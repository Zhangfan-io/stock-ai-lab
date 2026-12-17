"""
送 AI 的行情 / 估值 / 财务 / 十大股东正文。

``collect_raw_and_processed_text`` 返回 ``(processed_text, raw_text, sidecar)``：processed 即模板里的
``{data_text}``；raw 只落盘归档；``sidecar = {"daily": DataFrame, "basic_info": dict}`` 供分析服务生成
``build_market_context_dict`` 与批量初筛。

不含 RSI、MACD、布林带等短线指标；侧重中长期收益、波动、回撤、均线位置。

--------------------------------------------------------------------
无未来信息（point-in-time）
--------------------------------------------------------------------
- 日线、估值日表按分析截止日截断；估值取截止日当天或之前最近一条。
- 日线用**以截止日为基准的前复权**（``rebase_to_cutoff``）：取回测同源的前复权日线（今天为基准，含截止日之后的
  分红送转），整段乘以「截止日实际收盘价 / 前复权收盘价」。结果只含截止日及以前的除权，截止日价位就是当天实际
  收盘价（与估值表的市值、PE 同口径），收益/回撤/均线相对位置与后复权一致；也就是当天在看盘软件里看到的前复权。
  前复权拿不到时退回估值表的实际收盘价（不复权、无成交量），并写进「警告」。
- **历史截止日**（早于昨天）时，财务指标只保留法定披露期限已过的报告期：一季报 4/30、半年报 8/31、
  三季报 10/31、年报次年 4/30。可能漏掉提前披露的报告，但不会把截止日还没公布的财报送给模型。
  十大股东同理取披露期限已过的最近报告期。
- **实时**（截止日为今天或昨天）时抓到的财务就是已公布的，原样使用；十大股东先试最近一个季度末，
  拿不到再往前退到披露期限已过的那一期（``TOP10_SHAREHOLDER_DATE`` 可强制指定 YYYYMMDD）。

--------------------------------------------------------------------
AkShare 接口契约（升级 akshare 或改逻辑前先跑 ``scripts/test_market_akshare_integration.py``）
--------------------------------------------------------------------
- ``ak.stock_value_em(symbol)``：东财个股日频估值表（数据日期、当日收盘价、总市值、PE(TTM)、PE(静)、
  市净率…）。**symbol 6 位**、不接受 ``timeout``。提供估值和实际（不复权）收盘价；**没有开高低、没有成交量**。
- 日线 OHLCV：``MarketDataService.fetch_history_with_source``（新浪前复权 → 腾讯前复权 → 东财估值表兜底），
  与回测共用进程内缓存。
- ``ak.stock_financial_analysis_indicator(symbol, start_year)``：财务分析指标；symbol 6 位；``日期`` 列为报告期末。
- ``ak.stock_gdfx_top_10_em(symbol, date)``：十大股东；symbol 为 ``sh/sz`` + 6 位；date 为报告期 ``YYYYMMDD``，
  该期尚未披露时抛异常。

所有请求经 ``market_service._no_proxy``：全进程串行，间隔约 0.8~1.2 秒（``AKSHARE_ACCESS_GAP_MIN/MAX``）。
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import time
import warnings
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

import akshare as ak
import numpy as np
import pandas as pd

from app.services.market_service import UNADJUSTED_STOCK_SOURCE, MarketDataService, _no_proxy, exchange_prefix
from app.utils import (
    calendar_today,
    dataframe_column_ci,
    normalize_zh_a_stock_code_6digit,
    sanitize_for_json,
    standardize_zh_a_daily_df,
)

logger = logging.getLogger(__name__)

# 报告期末 (月, 日) → (相对年份, 披露截止月, 日)
_DISCLOSURE_DEADLINES = {
    (3, 31): (0, 4, 30),
    (6, 30): (0, 8, 31),
    (9, 30): (0, 10, 31),
    (12, 31): (1, 4, 30),
}

# 最近一根日线距截止日超过这么多自然日，视为停牌/退市，不再分析。
_STALE_DAILY_DAYS = 30
# 财务指标取截止日往前几年（相对截止日而非写死年份：历史回放与实时看到的深度一致）。
_FIN_HISTORY_YEARS = 4

# 估值日表列 → 送模字段名（兼容东财现行列名与旧列名）。
_VALUATION_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("总市值", ("总市值",)),
    ("流通市值", ("流通市值",)),
    ("市盈率-TTM", ("市盈率-TTM", "PE(TTM)")),
    ("市盈率-动态", ("市盈率-动态", "PE(动)")),
    ("市盈率-静态", ("市盈率-静态", "PE(静)")),
    ("市净率", ("市净率",)),
    ("市销率", ("市销率",)),
    ("市现率", ("市现率",)),
    ("PEG值", ("PEG值",)),
    ("股息率", ("股息率",)),
)
_INFO_FROM_VALUATION = ("总市值", "流通市值", "市盈率-动态", "市盈率-TTM", "市盈率-静态", "市净率")


def disclosure_deadline(period_end: date) -> date | None:
    """报告期末 → 法定最晚披露日；非季末日期返回 None。"""
    rule = _DISCLOSURE_DEADLINES.get((period_end.month, period_end.day))
    if rule is None:
        return None
    years, month, day = rule
    return date(period_end.year + years, month, day)


def is_live_cutoff(cutoff_day: date, today: date | None = None) -> bool:
    """截止日为今天或昨天（跨时区写入的 cutoff 可能差一天）视为实时分析。"""
    return cutoff_day >= (today or calendar_today()) - timedelta(days=1)


def _quarter_ends_before(as_of: date, n: int = 6) -> list[date]:
    out: list[date] = []
    year = as_of.year
    while len(out) < n:
        for month, day in ((12, 31), (9, 30), (6, 30), (3, 31)):
            q = date(year, month, day)
            if q < as_of and len(out) < n:
                out.append(q)
        year -= 1
    return out


def top10_period_candidates(as_of: date, *, live: bool) -> list[str]:
    """十大股东要尝试的报告期（新→旧）。历史只给披露期限已过的那一期；实时从最近季末试到它。"""
    env_val = os.getenv("TOP10_SHAREHOLDER_DATE", "").strip()
    if re.fullmatch(r"\d{8}", env_val):
        return [env_val]
    quarters = _quarter_ends_before(as_of)
    safe = next(i for i, q in enumerate(quarters) if disclosure_deadline(q) <= as_of)
    picked = quarters[: safe + 1] if live else [quarters[safe]]
    return [q.strftime("%Y%m%d") for q in picked]


def filter_published_financials(
    df: pd.DataFrame, cutoff_day: date, *, live: bool
) -> tuple[pd.DataFrame, str | None]:
    """历史截止日：去掉截止日时法定披露期限未到的报告期。返回 (表, 给模型的说明或 None)。"""
    if df is None or df.empty or live:
        return df, None
    date_col = dataframe_column_ci(df, "日期", "date", "报告期", "report_date")
    if date_col is None:
        return df, "财务表无报告期列，未能按截止日过滤，可能含截止日之后公布的数据"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        periods = pd.to_datetime(df[date_col], errors="coerce")
    if periods.notna().sum() == 0:
        return df, "财务报告期无法解析为日期，未能按截止日过滤，可能含截止日之后公布的数据"
    keep = [
        pd.notna(p) and (dl := disclosure_deadline(p.date())) is not None and dl <= cutoff_day for p in periods
    ]
    dropped = len(keep) - sum(keep)
    note = None
    if dropped:
        note = (
            f"历史截止日 {cutoff_day.isoformat()}：按法定披露期限（一季报4/30、半年报8/31、三季报10/31、年报次年4/30）"
            f"剔除 {dropped} 个当时未必已公布的报告期"
        )
    return df.loc[keep].reset_index(drop=True), note


def _compact_number(v: Any) -> str:
    """送模表格里的数：≥1 亿写「x亿」、≥1 万写「x万」（4 位有效数字），1000～1 万取整，其余 4 位有效数字；
    空值写「-」。财务表里的金额是 12 位整数的「元」，模型读长整数容易错位，换成亿/万也更短。"""
    if v is None or isinstance(v, bool):
        return "-" if v is None else str(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        s = str(v).strip()
        return s if s and s.lower() not in ("nan", "none") else "-"
    if not math.isfinite(f):
        return "-"
    if abs(f) >= 1e8:
        return f"{f / 1e8:.4g}亿"
    if abs(f) >= 1e4:
        return f"{f / 1e4:.4g}万"
    if abs(f) >= 1000:
        return f"{f:.0f}"
    return f"{f:.4g}"


def financial_table_for_prompt(df: pd.DataFrame) -> str:
    """财务指标送模版：去掉整列为空的指标，转置成「一行一个指标、一列一个报告期（新→旧）」，数字压到 4 位有效。

    宽表 86 列 × 每期一行时，送模文本八成是这张表；转置后同一指标的趋势在一行里，字数约减半。
    """
    d = df.copy()
    d = d.loc[:, [c for c in d.columns if d[c].map(lambda x: _compact_number(x) != "-").any()]]
    date_col = dataframe_column_ci(d, "日期", "date", "报告期", "report_date")
    if date_col is None:
        return d.to_string(index=False, max_rows=30)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        periods = pd.to_datetime(d[date_col], errors="coerce")
    if periods.notna().all():
        d = d.assign(_p=periods).sort_values("_p", ascending=False).drop(columns="_p")
        labels = pd.to_datetime(d[date_col]).dt.strftime("%Y-%m-%d")
    else:
        labels = d[date_col].astype(str)
    body = d.drop(columns=[date_col]).map(_compact_number)
    body.index = list(labels)
    table = body.T
    table.columns.name = "报告期"
    return table.to_string()


def rebase_to_cutoff(adjusted: pd.DataFrame, actual: pd.DataFrame) -> tuple[pd.DataFrame, date, float] | None:
    """今天为基准的前复权日线 → 以截止日为基准：开高低收乘以「最后一个共同交易日的实际收盘价 / 前复权收盘价」。

    两张表都是 ``_normalize_daily`` 后的日线且已截到截止日；``actual`` 是不复权的实际收盘价。
    返回 (换算后日线, 换算基准日, 系数)；没有共同交易日或系数不是正数时返回 None。成交量/成交额不动。
    """
    if adjusted.empty or actual.empty:
        return None
    adj_close = pd.Series(adjusted["收盘"].to_numpy(), index=adjusted["日期"].dt.normalize())
    act_close = pd.Series(actual["收盘"].to_numpy(), index=actual["日期"].dt.normalize())
    common = adj_close.index.intersection(act_close.index)
    if common.empty:
        return None
    anchor = common.max()
    base = float(adj_close.loc[anchor])
    factor = float(act_close.loc[anchor]) / base if base else float("nan")
    if not math.isfinite(factor) or factor <= 0:
        return None
    out = adjusted.copy()
    for col in ("开盘", "收盘", "最高", "最低"):
        out[col] = out[col] * factor
    return out, anchor.date(), factor


def _valuation_as_of(val_df: pd.DataFrame, cutoff_day: date) -> pd.DataFrame:
    """估值日表截到截止日（含当日）；无日期列时原样返回。"""
    date_col = dataframe_column_ci(val_df, "数据日期", "日期", "trade_date")
    if date_col is None:
        return val_df
    dts = pd.to_datetime(val_df[date_col], errors="coerce")
    return val_df.loc[dts.dt.normalize() <= pd.Timestamp(cutoff_day)].reset_index(drop=True)


def _valuation_fields(val_df: pd.DataFrame) -> dict:
    if val_df is None or val_df.empty:
        return {}
    last = val_df.iloc[-1]
    out: dict = {}
    date_col = dataframe_column_ci(val_df, "数据日期", "日期", "trade_date")
    if date_col is not None and pd.notna(last[date_col]):
        out["估值日期"] = pd.Timestamp(last[date_col]).strftime("%Y-%m-%d")
    for key, columns in _VALUATION_FIELDS:
        for col in columns:
            if col in val_df.columns and pd.notna(last[col]):
                out[key] = _safe_float(last[col])
                break
    return out


def _safe_float(v: Any, ndigits: int = 4) -> Optional[float]:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    try:
        return round(float(v), ndigits)
    except (TypeError, ValueError):
        return None


def _safe_int(v: Any) -> Optional[int]:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


class StockThinkInfoFetcher:
    def __init__(self, market: MarketDataService | None = None) -> None:
        self.max_retries = 3
        self.market = market or MarketDataService()

    def format_symbol(self, sym: str) -> str:
        code = normalize_zh_a_stock_code_6digit(sym)
        return exchange_prefix(code) + code

    # ---------- AkShare 调用（重试 + 退避）；本类所有 HTTP 都走这里 ----------
    def _call_ak_with_retry(
        self,
        func: Callable[..., pd.DataFrame],
        *args,
        _arg_name: str = "",
        _quick_fail: bool = False,
        _attempts: int | None = None,
        **kwargs,
    ) -> pd.DataFrame:
        """失败或空表按次数重试；``_quick_fail`` 的可选块空表即返回（空也是合法答案）。"""
        cap = _attempts or (2 if _quick_fail else self.max_retries)
        last_exc: Exception | None = None
        for attempt in range(1, cap + 1):
            start = time.time()
            try:
                with _no_proxy():
                    result = func(*args, **kwargs)
            except Exception as exc:  # AkShare 各接口异常类型不统一（断连、JSON、长度不符）
                last_exc = exc
                logger.warning(
                    "[%s] 第 %d/%d 次失败（%.1fs）: %s: %s",
                    _arg_name, attempt, cap, time.time() - start, type(exc).__name__, str(exc)[:200],
                )
                if attempt < cap:
                    self._backoff(attempt, quick=_quick_fail)
                continue
            if not isinstance(result, pd.DataFrame):
                logger.warning("[%s] 返回类型异常: %s", _arg_name, type(result).__name__)
                return pd.DataFrame()
            if result.empty and not _quick_fail and attempt < cap:
                logger.warning("[%s] 第 %d/%d 次返回空表，重试", _arg_name, attempt, cap)
                self._backoff(attempt)
                continue
            logger.debug("[%s] 成功 shape=%s 耗时 %.2fs", _arg_name, result.shape, time.time() - start)
            return result
        if last_exc is not None:
            logger.warning("[%s] 重试耗尽，放弃: %s", _arg_name, last_exc)
        return pd.DataFrame()

    def _backoff(self, attempt: int, quick: bool = False) -> None:
        if quick:
            time.sleep(random.uniform(0.25, 0.75))
            return
        base = 2**attempt
        time.sleep(base + random.uniform(0, base * 0.5))

    # ---------- 日线 ----------
    def _normalize_daily(self, df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()
        d = standardize_zh_a_daily_df(df)
        if "日期" not in d.columns:
            return pd.DataFrame()
        d = d.copy()
        d["日期"] = pd.to_datetime(d["日期"], errors="coerce")
        for col in ("开盘", "收盘", "最高", "最低", "成交量", "成交额"):
            if col in d.columns:
                d[col] = pd.to_numeric(d[col], errors="coerce")
        if "成交量" not in d.columns:
            d["成交量"] = 0.0
        d = d.dropna(subset=["日期", "收盘"]).sort_values("日期")
        # 成交量缺失保留 NaN（均值自动跳过），不能补 0 冒充「零成交」。
        return d.drop_duplicates(subset=["日期"], keep="last").reset_index(drop=True)

    def _daily_for_prompt(
        self, code: str, actual: pd.DataFrame, start: date, cutoff_day: date
    ) -> tuple[pd.DataFrame, dict, list[str]]:
        """送模日线：以截止日为基准的前复权 OHLCV。返回 (日线, 来源说明, 给模型的警告)。

        来源说明里 ``前复权`` 为 False 表示退回了 ``actual``（估值表实际收盘价）：前复权拿不到、只拿到未复权兜底、
        或与实际收盘价对不上。新浪日线常比估值表晚更新一天：估值表更新的那几天按实际收盘价补在末尾，
        与估值日期对齐，量能记为缺失。
        """
        unadjusted = {"来源": "东财估值表收盘价", "前复权": False}
        fallback_warning = (
            "日线来自东财估值表：只有收盘价且未复权（除权日前后的涨跌、回撤、均线会失真），"
            "开/高/低以收盘价代替，无成交量与成交额"
        )
        try:
            adjusted, source = self.market.fetch_history_with_source(code, start, cutoff_day)
        except Exception as exc:  # 多源全挂时 MarketDataService 抛 RuntimeError；别的异常同样只降级不中止
            logger.warning("%s 前复权日线拉取失败，改用估值表收盘价: %s", code, exc)
            return actual, {**unadjusted, "原因": f"前复权日线拉取失败: {exc}"[:300]}, [fallback_warning]
        if adjusted.empty or source == UNADJUSTED_STOCK_SOURCE:
            reason = "前复权日线为空" if adjusted.empty else "新浪/腾讯前复权均不可用"
            return actual, {**unadjusted, "原因": reason}, [fallback_warning]
        rebased = rebase_to_cutoff(self._normalize_daily(adjusted), actual)
        if rebased is None:
            return actual, {**unadjusted, "原因": f"{source}与估值表无共同交易日"}, [fallback_warning]
        frame, anchor, factor = rebased
        meta = {"来源": source, "前复权": True, "换算基准日": anchor.isoformat(), "换算系数": round(factor, 6)}
        warnings_: list[str] = []
        newer = actual[actual["日期"] > frame["日期"].max()]
        if not newer.empty:
            filled = [d.strftime("%Y-%m-%d") for d in newer["日期"]]
            frame = pd.concat([frame, newer.assign(成交量=np.nan)], ignore_index=True)
            meta["估值表补齐"] = filled
            warnings_.append(f"{'、'.join(filled)} {source}尚未更新，按估值表实际收盘价补齐：当日开/高/低以收盘价代替，成交量缺失")
        return frame, meta, warnings_

    def compute_features(self, df: pd.DataFrame) -> pd.DataFrame:
        d = self._normalize_daily(df)
        if d.empty:
            return d
        close = d["收盘"].astype(float)
        vol = d["成交量"].astype(float)
        for w in (20, 60, 120):
            d[f"MA{w}"] = close.rolling(w, min_periods=max(5, w // 3)).mean()
        d["MA180"] = close.rolling(180, min_periods=1).mean()
        rets = close.pct_change()
        d["volatility_60d_annualized"] = rets.rolling(60, min_periods=20).std() * np.sqrt(252)
        d["drawdown_from_peak"] = close / close.cummax().replace(0, np.nan) - 1.0
        d["avg_volume_60d"] = vol.rolling(60, min_periods=20).mean()
        if "成交额" in d.columns:
            d["typical_daily_amount_60d"] = d["成交额"].rolling(60, min_periods=20).mean()
        else:
            d["typical_daily_amount_60d"] = (close * vol).rolling(60, min_periods=20).mean()
        return d

    def _financial_summary(self, df: pd.DataFrame, periods: int = 10) -> pd.DataFrame:
        if df is None or df.empty:
            return pd.DataFrame()
        d = df.copy()
        date_col = next((c for c in ("日期", "date", "报告期", "report_date") if c in d.columns), None)
        if date_col is None:
            return pd.DataFrame()
        if date_col != "日期":
            d = d.rename(columns={date_col: "日期"})
        # 「2025年年报」一类季报标签不能当交易日解析；强转会全是 NaT，摘要被滤空。
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            parsed = pd.to_datetime(d["日期"], errors="coerce")
        if parsed.notna().sum() == 0:
            return pd.DataFrame()
        d["日期"] = parsed
        d = d.dropna(subset=["日期"]).sort_values("日期", ascending=False)
        d = d.drop_duplicates(subset=["日期"], keep="first").head(periods)
        keep = ["日期", "净资产收益率(%)", "销售毛利率(%)", "销售净利率(%)",
                "资产负债率(%)", "流动比率", "速动比率",
                "摊薄每股收益(元)", "每股净资产_调整后(元)",
                "主营业务收入增长率(%)", "净利润增长率(%)",
                "经营现金净流量对销售收入比率(%)", "经营现金净流量与净利润的比率(%)"]
        # 整列为空的指标（接口有列无数）不进摘要，免得满屏 NaN；数字与财务表同一套紧凑格式。
        cols = [f for f in keep[1:] if f in d.columns and d[f].map(lambda x: _compact_number(x) != "-").any()]
        if not cols:
            return pd.DataFrame()
        out = d[cols].map(_compact_number)
        out.insert(0, "日期", d["日期"].dt.strftime("%Y-%m-%d"))
        return out

    def _section(self, title: str, content: Any, lines: list[str]) -> None:
        lines.append(f"# {title}")
        if isinstance(content, (dict, list)):
            # NaN 不是合法 JSON（十大股东「变动比率」常见），统一转 null
            lines.append(json.dumps(sanitize_for_json(content), ensure_ascii=False, indent=2))
        elif isinstance(content, pd.DataFrame):
            lines.append(content.to_string(index=False, max_rows=30))
        else:
            lines.append(str(content))
        lines.append("")

    def _build_market_structured(self, df: pd.DataFrame, tech: pd.DataFrame, *, price_basis: str | None = None) -> dict:
        if df.empty or tech.empty:
            raise RuntimeError("行情数据为空")
        recent = tech.tail(180).dropna(subset=["日期", "收盘"])
        if len(recent) < 20:
            raise RuntimeError(f"可用交易日仅 {len(recent)} 天")
        recent = recent.sort_values("日期").reset_index(drop=True)
        # 东财估值表没有成交量；全 0 时给 null，别让模型以为「零成交」。
        has_volume = bool((tech["成交量"] > 0).any())
        last_row = recent.iloc[-1]
        last_close = float(last_row["收盘"])

        dd_max = float((recent["收盘"] / recent["收盘"].cummax() - 1.0).min()) if not recent.empty else None
        ma60 = last_row.get("MA60")
        ma120 = last_row.get("MA120")
        ma180 = last_row.get("MA180")
        vol_ann = _safe_float(last_row.get("volatility_60d_annualized"))

        def _pct_ma(v):
            return round((last_close / float(v) - 1.0) * 100, 2) if pd.notna(v) and float(v) != 0 else None

        snapshot = {
            "date": recent["日期"].iat[-1].strftime("%Y-%m-%d"),
            "price_basis": price_basis,
            "last_price": round(last_close, 4),
            "available_days": len(recent),
            "high_180d": round(float(recent["最高"].max()), 4) if "最高" in recent else None,
            "low_180d": round(float(recent["最低"].min()), 4) if "最低" in recent else None,
            "volatility_60d_ann": vol_ann,
            "drawdown_max_180d": round(dd_max, 4) if dd_max is not None else None,
            "ma60": _safe_float(ma60),
            "ma120": _safe_float(ma120),
            "ma180": _safe_float(ma180),
            "pct_vs_ma60": _pct_ma(ma60),
            "pct_vs_ma120": _pct_ma(ma120),
            "pct_vs_ma180": _pct_ma(ma180),
            "avg_volume_60d": _safe_int(last_row.get("avg_volume_60d")) if has_volume else None,
            "avg_amount_60d": _safe_int(last_row.get("typical_daily_amount_60d")) if has_volume else None,
        }

        windows = []
        for w, ma_col in [(20, "MA20"), (60, "MA60"), (120, "MA120"), (180, "MA180")]:
            seg = tech.tail(w).dropna(subset=["收盘"])
            if len(seg) < 2:
                continue
            c0, c1 = float(seg["收盘"].iat[0]), float(seg["收盘"].iat[-1])
            ret = round((c1 / c0 - 1.0) * 100, 2) if c0 != 0 else None
            vol = float(seg["收盘"].pct_change().std() * np.sqrt(252)) if len(seg) > 4 else None
            dd = float((seg["收盘"] / seg["收盘"].cummax() - 1.0).min())
            avg_vol = avg_amt = None
            if has_volume:
                avg_vol = _safe_int(seg["成交量"].mean())
                if "成交额" in seg:
                    avg_amt = _safe_int(seg["成交额"].mean())
                else:
                    avg_amt = _safe_int((seg["收盘"] * seg["成交量"]).mean())
            ma_val = seg[ma_col].iat[-1] if ma_col in seg.columns else np.nan
            windows.append({
                "window": w,
                "return_pct": ret,
                "ann_volatility": round(vol, 4) if vol else None,
                "max_drawdown": round(dd, 4),
                "avg_volume": avg_vol,
                "avg_amount": avg_amt,
                "close_vs_ma_pct": _pct_ma(ma_val),
            })

        def _sample(row) -> dict:
            return {
                "date": row["日期"].strftime("%Y-%m-%d"),
                "open": _safe_float(row.get("开盘")),
                "close": _safe_float(row.get("收盘")),
                "high": _safe_float(row.get("最高")),
                "low": _safe_float(row.get("最低")),
                "volume": _safe_int(row.get("成交量")) if has_volume else None,
            }

        samples = []
        if "最高" in recent and "最低" in recent:
            samples.append(_sample(recent.loc[recent["最高"].idxmax()]))
            samples.append(_sample(recent.loc[recent["最低"].idxmin()]))
        if len(recent) > 4:
            for i in np.linspace(0, len(recent) - 1, 8, dtype=int)[1:-1]:
                samples.append(_sample(recent.iloc[int(i)]))

        return {"snapshot": snapshot, "windows": windows, "samples": samples}

    # ---------- 核心收集 ----------
    def collect_raw_and_processed_text(
        self,
        symbol: str,
        cname: str,
        ref_end: datetime | None = None,
    ) -> tuple[str, str, dict]:
        code = normalize_zh_a_stock_code_6digit(symbol)
        cutoff_day = ref_end.date() if ref_end is not None else calendar_today()
        live = is_live_cutoff(cutoff_day)
        logger.info("拉取 %s %s（截止 %s，%s）", code, cname, cutoff_day, "实时" if live else "历史")
        raw: list[str] = []
        out: list[str] = []
        notes: list[str] = []

        # ---------- 估值表（估值 + 实际收盘价）----------
        val_full = self._call_ak_with_retry(ak.stock_value_em, symbol=code, _arg_name="日频估值/收盘价")
        if val_full is None or val_full.empty:
            raise RuntimeError(f"日线数据为空，code={code}")
        date_c = dataframe_column_ci(val_full, "数据日期", "日期", "trade_date")
        if date_c is None:
            raise RuntimeError(f"日线数据无日期列，code={code}")
        slice_df = val_full.copy()
        slice_df["_dt"] = pd.to_datetime(slice_df[date_c], errors="coerce").dt.normalize()
        start_day = cutoff_day - timedelta(days=365)
        slice_df = slice_df[(slice_df["_dt"] >= pd.Timestamp(start_day)) & (slice_df["_dt"] <= pd.Timestamp(cutoff_day))]
        actual = self._normalize_daily(slice_df.drop(columns=["_dt"]))
        if actual.empty:
            raise RuntimeError(f"截止日前一年内无日线，code={code}")

        # ---------- 日线（以截止日为基准的前复权 OHLCV；拿不到退回实际收盘价）----------
        df, daily_meta, daily_warnings = self._daily_for_prompt(code, actual, start_day, cutoff_day)
        last_bar = df["日期"].iat[-1].date()
        if (cutoff_day - last_bar).days > _STALE_DAILY_DAYS:
            raise RuntimeError(f"股票 {code} 最近一根日线 {last_bar} 距截止日超过 {_STALE_DAILY_DAYS} 天，疑似停牌或退市")
        adjusted = bool(daily_meta.get("前复权"))
        notes.extend(daily_warnings)
        if adjusted and not bool((df["成交量"] > 0).any()):
            notes.append(f"日线（{daily_meta['来源']}）没有成交量，量能字段为 null")
        self._section("日线来源", daily_meta, raw)

        daily_for_market_ctx = df.copy()
        tech = self.compute_features(df)
        price_basis = "前复权，以截止日为基准（截止日价格即当天实际收盘价）" if adjusted else "实际收盘价（未复权）"
        market = self._build_market_structured(df, tech, price_basis=price_basis)
        self._section("行情结构化摘要", market, out)

        # ---------- 估值（取截止日当天或之前最近一条）----------
        val_df = _valuation_as_of(val_full, cutoff_day)
        if not val_df.empty:
            self._section("估值原始数据", val_df, raw)
        val_info = _valuation_fields(val_df)
        missing = [k for k in ("市盈率-TTM", "市净率", "总市值") if k not in val_info]
        if missing:
            notes.append("估值字段缺失：" + "、".join(missing))

        info = {"股票代码": code, "股票简称": cname}
        info.update({k: val_info[k] for k in _INFO_FROM_VALUATION if k in val_info})
        info["数据来源"] = "东财估值表" if val_info else "未知"
        self._section("个股信息", info, raw)
        self._section("个股信息", info, out)
        if val_info:
            self._section("估值关键指标", val_info, out)
            self._section("估值关键指标", val_info, raw)

        # ---------- 财务（历史截止日按披露期限过滤）----------
        analysis_df = self._call_ak_with_retry(
            ak.stock_financial_analysis_indicator,
            symbol=code,
            start_year=str(cutoff_day.year - _FIN_HISTORY_YEARS),
            _arg_name="财务分析指标",
            _quick_fail=True,
        )
        analysis_df, fin_note = filter_published_financials(analysis_df, cutoff_day, live=live)
        if fin_note:
            notes.append(fin_note)
        if analysis_df is not None and not analysis_df.empty:
            self._section("财务分析指标", analysis_df, raw)
            self._section("财务分析指标", financial_table_for_prompt(analysis_df), out)
            summary = self._financial_summary(analysis_df)
            if not summary.empty:
                self._section("财务指标摘要", summary, out)
        else:
            notes.append("财务分析指标为空（接口无数据或截止日前无已公布报告期）")

        # ---------- 十大股东（未披露的报告期接口会抛错，不重试直接换上一期）----------
        top10: dict = {}
        for period in top10_period_candidates(cutoff_day, live=live):
            t_df = self._call_ak_with_retry(
                ak.stock_gdfx_top_10_em,
                symbol=self.format_symbol(code),
                date=period,
                _arg_name=f"十大股东 {period}",
                _quick_fail=True,
                _attempts=1,
            )
            if not t_df.empty:
                top10 = {
                    "报告期": f"{period[:4]}-{period[4:6]}-{period[6:]}",
                    "股东": t_df.to_dict(orient="records"),
                }
                break
        if not top10:
            notes.append("十大股东缺失")
        self._section("十大股东明细", top10, raw)
        self._section("十大股东明细", top10, out)

        if notes:
            self._section("警告", notes, out)
            self._section("警告", notes, raw)

        logger.info("拉取完成 %s（%d 条提示）", code, len(notes))
        sidecar = {"daily": daily_for_market_ctx, "basic_info": dict(info)}
        return "\n".join(out), "\n".join(raw), sidecar
