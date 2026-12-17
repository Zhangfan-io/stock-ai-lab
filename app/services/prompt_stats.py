"""按提示词汇总自动回测：把「哪套提示词更能选出赚钱的买入」从单份报告里抽出来。"""

from __future__ import annotations

import math
from datetime import date, datetime

from app.models import Report
from app.utils import is_scorecard_buy, is_signal_score_mismatch

SCORECARD_PERIOD_TYPE = "trading"
SCORECARD_PERIOD_VALUE = 30
SCORECARD_PERIODS = (30, 40, 50)

# 双侧 95% t 临界值，自由度 1..30；更大自由度用 1.96。
_T95 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)


def _ci95_half_width(values: list[float]) -> float | None:
    """均值的 95% 置信区间半宽（t 分布）；样本少于 2 个无从估计。"""
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))
    t = _T95[n - 2] if n - 1 <= len(_T95) else 1.96
    return round(t * sd / math.sqrt(n), 2)


def _win_rate_pct(values: list[float]) -> float | None:
    if not values:
        return None
    return round(100.0 * sum(1 for v in values if v > 0) / len(values), 1)


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        x = float(value)
        if x != x:  # NaN
            return None
        return x
    return None


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 2)


def _cutoff_day(value: object) -> str:
    if value is None:
        return "_"
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return text or "_"


def _gen_ts(row: dict) -> str:
    return str(row.get("generated_at") or "")


def _trading_hit(row: dict, period_value: int) -> dict | None:
    for bt in row.get("backtests") or []:
        if bt.get("holding_period_type") != SCORECARD_PERIOD_TYPE:
            continue
        try:
            if int(bt.get("holding_period_value") or 0) != period_value:
                continue
        except (TypeError, ValueError):
            continue
        return bt
    return None


def _completed_return(hit: dict | None) -> float | None:
    if not hit or hit.get("status") != "completed":
        return None
    return _finite(hit.get("return_pct"))


def _latest_completed_by_exam(report_rows: list[dict]) -> dict[tuple, dict]:
    """同一提示词、同一股票、同一截止日只留最新一份完成报告。"""
    best: dict[tuple, dict] = {}
    for row in report_rows:
        if row.get("status") != "completed":
            continue
        pid = row.get("prompt_version_id")
        stock = row.get("stock_id")
        if stock is None:
            stock = row.get("stock_code")
        if pid is None or stock is None:
            continue
        key = (int(pid), stock, _cutoff_day(row.get("market_data_cutoff")))
        prev = best.get(key)
        if prev is None or _gen_ts(row) >= _gen_ts(prev):
            best[key] = row
    return best


def _attach_overlap(
    out: list[dict], report_rows: list[dict], ref_prompt_id: int | None = None
) -> None:
    latest = _latest_completed_by_exam(report_rows)
    by_prompt: dict[int, dict[tuple, dict]] = {}
    for (pid, stock, day), row in latest.items():
        by_prompt.setdefault(pid, {})[(stock, day)] = row

    ref_id: int | None = None
    if ref_prompt_id is not None:
        try:
            ref_id = int(ref_prompt_id)
        except (TypeError, ValueError):
            ref_id = None
    if ref_id is None:
        active_ids: list[int] = []
        seen: set[int] = set()
        for row in report_rows:
            pid = row.get("prompt_version_id")
            if not row.get("is_active") or pid is None:
                continue
            pid_i = int(pid)
            if pid_i in seen:
                continue
            seen.add(pid_i)
            active_ids.append(pid_i)
        ref_id = next((pid for pid in active_ids if pid in by_prompt), None)
        if ref_id is None and by_prompt:
            ref_id = max(by_prompt, key=lambda pid: len(by_prompt[pid]))

    meta = {r["prompt_version_id"]: r for r in out}
    if ref_id in meta:
        ref_version = meta[ref_id]["prompt_version"]
    elif ref_id is not None:
        ref_version = str(ref_id)
    else:
        ref_version = None
    ref_map = by_prompt.get(ref_id, {}) if ref_id is not None else {}

    for rec in out:
        rec["overlap_ref_version"] = ref_version
        rec["is_overlap_ref"] = bool(ref_id is not None and rec["prompt_version_id"] == ref_id)
        mine = by_prompt.get(rec["prompt_version_id"], {})
        common = [k for k in mine if k in ref_map] if ref_map else []
        rec["overlap_n"] = len(common)
        my_buys: list[float] = []
        ref_buys: list[float] = []
        for key in common:
            my_row = mine[key]
            ref_row = ref_map[key]
            my_ret = _completed_return(_trading_hit(my_row, SCORECARD_PERIOD_VALUE))
            ref_ret = _completed_return(_trading_hit(ref_row, SCORECARD_PERIOD_VALUE))
            if is_scorecard_buy(my_row.get("signal"), my_row.get("composite_score")) and my_ret is not None:
                my_buys.append(my_ret)
            if is_scorecard_buy(ref_row.get("signal"), ref_row.get("composite_score")) and ref_ret is not None:
                ref_buys.append(ref_ret)
        rec["overlap_buy_n30"] = len(my_buys)
        rec["overlap_buy_mean_return_pct"] = _mean(my_buys)
        rec["overlap_ref_buy_mean_return_pct"] = _mean(ref_buys)
        if rec["overlap_buy_mean_return_pct"] is None or rec["overlap_ref_buy_mean_return_pct"] is None:
            rec["overlap_delta_pct"] = None
        else:
            rec["overlap_delta_pct"] = round(
                rec["overlap_buy_mean_return_pct"] - rec["overlap_ref_buy_mean_return_pct"],
                2,
            )


def _apply_latest_exam_returns(bucket: dict, row: dict) -> None:
    bucket["exam_n"] = bucket.get("exam_n", 0) + 1
    sig = row.get("signal")
    score = _finite(row.get("composite_score"))
    is_buy = is_scorecard_buy(sig, score)
    for period in SCORECARD_PERIODS:
        hit = _trading_hit(row, period)
        if hit is None:
            continue
        if hit.get("status") == "pending":
            if period == SCORECARD_PERIOD_VALUE:
                bucket["pending30_n"] += 1
            continue
        if hit.get("status") != "completed":
            continue
        ret = _finite(hit.get("return_pct"))
        if ret is None:
            continue
        if period == 30:
            bucket["_ret30"].append(ret)
            bench = _finite(hit.get("benchmark_return_pct"))
            if bench is not None:
                bucket["_bench30"].append(bench)
            if is_buy:
                bucket["_buy_ret30"].append(ret)
                if bench is not None:
                    bucket["_buy_excess30"].append(ret - bench)
            else:
                bucket["_skip_ret30"].append(ret)
        elif period == 40 and is_buy:
            bucket["_buy_ret40"].append(ret)
        elif period == 50 and is_buy:
            bucket["_buy_ret50"].append(ret)


def summarize_prompt_scorecard(
    report_rows: list[dict], ref_prompt_id: int | None = None
) -> list[dict]:
    """纯函数：输入接近 ``report_to_dict(..., for_list=True)`` 的行。

    完成/失败/买持卖按全部报告计；收益只取同一提示词+股票+截止日的最新一份，
    避免重复分析把均值拉歪。``ref_prompt_id`` 指定相对对照基准；缺省用启用版。
    """
    buckets: dict[int, dict] = {}
    report_rows = [row for row in report_rows if not row.get("prescreen_skip")]
    for row in report_rows:
        pid = row.get("prompt_version_id")
        if pid is None:
            continue
        pid_i = int(pid)
        bucket = buckets.get(pid_i)
        if bucket is None:
            bucket = {
                "prompt_version_id": pid_i,
                "prompt_version": row.get("prompt_version") or str(pid_i),
                "prompt_name": row.get("prompt_name") or "",
                "is_active": bool(row.get("is_active")),
                "completed_n": 0,
                "failed_n": 0,
                "buy_n": 0,
                "hold_n": 0,
                "sell_n": 0,
                "exam_n": 0,
                "_scores": [],
                "_ret30": [],
                "_bench30": [],
                "_buy_ret30": [],
                "_buy_excess30": [],
                "_skip_ret30": [],
                "_buy_ret40": [],
                "_buy_ret50": [],
                "pending30_n": 0,
                "mismatch_n": 0,
                "_stock_ids": set(),
            }
            buckets[pid_i] = bucket
        if row.get("prompt_version"):
            bucket["prompt_version"] = row["prompt_version"]
        if row.get("prompt_name"):
            bucket["prompt_name"] = row["prompt_name"]
        if row.get("is_active"):
            bucket["is_active"] = True

        status = row.get("status")
        if status == "failed":
            bucket["failed_n"] += 1
            continue
        if status != "completed":
            continue
        bucket["completed_n"] += 1
        stock_key = row.get("stock_id")
        if stock_key is None:
            stock_key = row.get("stock_code")
        if stock_key is not None:
            bucket["_stock_ids"].add(stock_key)
        sig = row.get("signal")
        score = _finite(row.get("composite_score"))
        if sig == "买入":
            bucket["buy_n"] += 1
        elif sig == "卖出":
            bucket["sell_n"] += 1
        elif sig == "持有":
            bucket["hold_n"] += 1
        if score is not None:
            bucket["_scores"].append(score)
        if is_signal_score_mismatch(sig, score):
            bucket["mismatch_n"] += 1

    for row in _latest_completed_by_exam(report_rows).values():
        pid = int(row["prompt_version_id"])
        bucket = buckets.get(pid)
        if bucket is None:
            continue
        _apply_latest_exam_returns(bucket, row)

    out: list[dict] = []
    for bucket in buckets.values():
        scores = bucket.pop("_scores")
        ret30 = bucket.pop("_ret30")
        bench30 = bucket.pop("_bench30")
        buy_ret = bucket.pop("_buy_ret30")
        buy_ex = bucket.pop("_buy_excess30")
        skip_ret = bucket.pop("_skip_ret30")
        buy40 = bucket.pop("_buy_ret40")
        buy50 = bucket.pop("_buy_ret50")
        stock_ids = bucket.pop("_stock_ids")
        buy_mean = _mean(buy_ret)
        skip_mean = _mean(skip_ret)
        if buy_mean is None or skip_mean is None:
            buy_skip_delta = None
        else:
            buy_skip_delta = round(buy_mean - skip_mean, 2)
        out.append(
            {
                **bucket,
                "stock_n": len(stock_ids),
                "mean_score": _mean(scores),
                "n30": len(ret30),
                "mean_return_pct": _mean(ret30),
                "mean_benchmark_pct": _mean(bench30),
                "buy_n30": len(buy_ret),
                "buy_mean_return_pct": buy_mean,
                "buy_ci95_pct": _ci95_half_width(buy_ret),
                "buy_win_rate_pct": _win_rate_pct(buy_ret),
                "buy_mean_excess_pct": _mean(buy_ex),
                "skip_n30": len(skip_ret),
                "skip_mean_return_pct": skip_mean,
                "buy_skip_delta_pct": buy_skip_delta,
                "buy_n40": len(buy40),
                "buy_mean_return_40_pct": _mean(buy40),
                "buy_n50": len(buy50),
                "buy_mean_return_50_pct": _mean(buy50),
            }
        )
    _attach_overlap(out, report_rows, ref_prompt_id=ref_prompt_id)
    out.sort(
        key=lambda r: (
            r.get("overlap_delta_pct") is None,
            -(r["overlap_delta_pct"] if r.get("overlap_delta_pct") is not None else 0),
            r.get("buy_skip_delta_pct") is None,
            -(r["buy_skip_delta_pct"] if r.get("buy_skip_delta_pct") is not None else 0),
            r["buy_mean_return_pct"] is None,
            -(r["buy_mean_return_pct"] if r["buy_mean_return_pct"] is not None else 0),
            -r["completed_n"],
        )
    )
    return out


def scorecard_from_reports(reports: list[Report], ref_prompt_id: int | None = None) -> list[dict]:
    rows: list[dict] = []
    for report in reports:
        pv = report.prompt_version
        score = None
        prescreen = False
        payload = report.parsed_payload if isinstance(report.parsed_payload, dict) else None
        if payload:
            score = payload.get("composite_score")
            prescreen = bool(payload.get("prescreen_skip"))
        cutoff = report.market_data_cutoff
        generated = report.generated_at
        rows.append(
            {
                "prompt_version_id": report.prompt_version_id,
                "prompt_version": pv.version if pv else str(report.prompt_version_id),
                "prompt_name": pv.name if pv else "",
                "is_active": bool(pv.is_active) if pv else False,
                "stock_id": report.stock_id,
                "stock_code": report.stock.code if report.stock else None,
                "status": report.status,
                "signal": report.signal,
                "composite_score": score,
                "prescreen_skip": prescreen,
                "market_data_cutoff": cutoff.isoformat(sep=" ") if cutoff else None,
                "generated_at": generated.isoformat(sep=" ") if generated else None,
                "backtests": [
                    {
                        "holding_period_type": item.holding_period_type,
                        "holding_period_value": item.holding_period_value,
                        "status": item.status,
                        "return_pct": item.return_pct,
                        "benchmark_return_pct": item.benchmark_return_pct,
                    }
                    for item in (report.backtests or [])
                ],
            }
        )
    return summarize_prompt_scorecard(rows, ref_prompt_id=ref_prompt_id)
