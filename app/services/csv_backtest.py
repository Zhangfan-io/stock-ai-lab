"""清单 CSV → 组合回测：解析行、执行回测、异步任务进度。"""

from __future__ import annotations

import csv
import io
import threading
import uuid
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.database import SessionLocal
from app.models import Report as ReportModel
from app.models import Stock as StockModel
from app.services.backtest_service import WEIGHT_MODES, BacktestService
from app.services.portfolio_curve import GRANULARITIES
from app.services.report_export import rewrite_import_delimiters, unify_csv_row_for_read
from app.utils import canonicalize_signal, normalize_zh_a_stock_code_6digit


def parse_report_id_cell(value: str) -> int | None:
    s = (value or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    try:
        f = float(s)
        if abs(f - round(f)) < 1e-9:
            return int(round(f))
    except ValueError:
        return None
    return None


def parse_csv_signal_cell(value: str) -> str | None:
    s = (value or "").strip()
    if not s or s in {"—", "-", "–", "na", "n/a"}:
        return None
    return canonicalize_signal(s) or s


def _latest_completed_report_for_code(db: Session, code_n: str, signal: str | None) -> ReportModel | None:
    """无报告编号时：只认已完成报告。CSV 写了信号则只匹配同信号，避免买入清单接到后来的卖出/失败行。"""
    stmt = (
        select(ReportModel)
        .join(ReportModel.stock)
        .options(joinedload(ReportModel.stock), joinedload(ReportModel.prompt_version))
        .where(StockModel.code == code_n, ReportModel.status == "completed")
        .order_by(ReportModel.generated_at.desc())
    )
    if signal:
        stmt = stmt.where(ReportModel.signal == signal)
    return db.scalar(stmt.limit(1))


def parse_composite_score_cell(value: str) -> float | None:
    s = (value or "").strip()
    if not s:
        return None
    try:
        f = float(s)
        if f != f:  # NaN
            return None
        return f
    except ValueError:
        return None


def resolve_csv_portfolio_line_items(db: Session, csv_text: str) -> tuple[list[dict], dict[int, float]]:
    """解析统一清单 CSV：有有效报告编号则用之；否则按代码匹配最新已完成报告（有信号则同信号），再否则按代码回测。"""
    if not csv_text.strip():
        return [], {}
    csv_text = rewrite_import_delimiters(csv_text.strip())
    reader = csv.DictReader(io.StringIO(csv_text))
    line_items: list[dict] = []
    seen_reports: set[int] = set()
    seen_codes: set[str] = set()
    score_overrides: dict[int, float] = {}
    for raw in reader:
        row = unify_csv_row_for_read(raw)
        csv_score = parse_composite_score_cell(row.get("composite_score", ""))
        csv_signal = parse_csv_signal_cell(row.get("signal", ""))
        csv_weight = parse_composite_score_cell((row.get("weight") or "").rstrip("%"))
        rid = parse_report_id_cell(row.get("report_id", ""))
        if rid is not None:
            rep = db.get(ReportModel, rid)
            if rep is not None:
                if rid not in seen_reports:
                    seen_reports.add(rid)
                    line_items.append(_with_weight({"kind": "report", "report_id": rid}, csv_weight))
                if csv_score is not None:
                    score_overrides[rid] = csv_score
                continue
        code_raw = row.get("symbol") or row.get("stock_code") or row.get("code") or ""
        if not (code_raw or "").strip():
            continue
        try:
            code_n = normalize_zh_a_stock_code_6digit(code_raw)
        except ValueError:
            continue
        report = _latest_completed_report_for_code(db, code_n, csv_signal)
        if report is not None:
            rid2 = report.id
            if rid2 not in seen_reports:
                seen_reports.add(rid2)
                line_items.append(_with_weight({"kind": "report", "report_id": rid2}, csv_weight))
            if csv_score is not None:
                score_overrides[rid2] = csv_score
            continue
        if code_n in seen_codes:
            continue
        seen_codes.add(code_n)
        name = (row.get("name") or row.get("stock_name") or "").strip()
        line_items.append(
            _with_weight(
                {
                    "kind": "stock",
                    "stock_code": code_n,
                    "stock_name": name or code_n,
                    "composite_score": csv_score,
                    "signal": csv_signal or "",
                },
                csv_weight,
            )
        )
    return line_items, score_overrides


def _with_weight(item: dict, weight: float | None) -> dict:
    """仓位列有值才带 ``weight`` 键：没填仓位的 CSV 解析结果与以前完全一样。"""
    if weight is not None:
        item["weight"] = weight
    return item


def _optional_weight(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value else None
    if isinstance(value, str):
        return parse_composite_score_cell(value.strip().rstrip("%"))
    return None


def _parse_optional_iso_date(raw: str | None, field: str):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError as exc:
        raise ValueError(f"{field} 必须是 YYYY-MM-DD") from exc


def run_portfolio_backtest_from_payload(
    db: Session,
    payload: dict,
    *,
    backtest_service: BacktestService,
    progress: Callable[[dict], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
) -> dict:
    report_ids: list[int] = payload.get("report_ids", [])
    raw_line_items = payload.get("portfolio_line_items")
    portfolio_line_items: list[dict] | None = None
    if isinstance(raw_line_items, list) and raw_line_items:
        portfolio_line_items = []
        for x in raw_line_items:
            if not isinstance(x, dict):
                continue
            kind = x.get("kind")
            weight = _optional_weight(x.get("weight"))
            if kind == "report" and x.get("report_id") is not None:
                try:
                    portfolio_line_items.append({"kind": "report", "report_id": int(x["report_id"]), "weight": weight})
                except (TypeError, ValueError):
                    continue
            elif kind == "stock" and (x.get("stock_code") or "").strip():
                try:
                    code_n = normalize_zh_a_stock_code_6digit(str(x["stock_code"]).strip())
                except ValueError:
                    continue
                nm = (x.get("stock_name") or "").strip() if isinstance(x.get("stock_name"), str) else ""
                sc = x.get("composite_score")
                if isinstance(sc, str):
                    sc = parse_composite_score_cell(sc)
                elif isinstance(sc, (int, float)) and sc == sc:
                    sc = float(sc)
                else:
                    sc = None
                # CSV 里的信号要带过去：结果明细按它显示，不然纯代码行一律变成「—」
                sig = x.get("signal")
                portfolio_line_items.append(
                    {
                        "kind": "stock",
                        "stock_code": code_n,
                        "stock_name": nm or code_n,
                        "composite_score": sc,
                        "signal": sig.strip() if isinstance(sig, str) else "",
                        "weight": weight,
                    }
                )
        if not portfolio_line_items:
            portfolio_line_items = None

    htype: str = payload.get("holding_period_type", "trading")
    hvalue: int = int(payload.get("holding_period_value", 30))
    weight_mode: str = payload.get("weight_mode", "equal")
    initial_capital: float = float(payload.get("initial_capital", 100000))
    benchmark_code: str | None = payload.get("benchmark_code")
    buy_trade_date = _parse_optional_iso_date(payload.get("buy_trade_date"), "buy_trade_date")
    exit_trade_date = _parse_optional_iso_date(payload.get("exit_trade_date"), "exit_trade_date")

    if htype not in {"trading", "workday", "fixed", "calendar"}:
        raise ValueError("holding_period_type 仅支持 trading / workday / calendar / fixed")
    if htype == "fixed" and exit_trade_date is None:
        raise ValueError("holding_period_type=fixed 时必须提供 exit_trade_date")
    if htype == "fixed":
        hvalue = 1
    if weight_mode not in WEIGHT_MODES:
        raise ValueError("weight_mode 仅支持 equal（等权）/ score（评分加权）/ custom（自定义仓位）")
    curve_granularity = str(payload.get("curve_granularity") or "auto").strip().lower()
    if curve_granularity not in GRANULARITIES:
        raise ValueError("curve_granularity 仅支持 auto / day / week / month")

    score_overrides: dict[int, float] = {}
    raw_over = payload.get("score_overrides")
    if isinstance(raw_over, dict):
        for k, v in raw_over.items():
            try:
                rk = int(k)
                fv = float(v)
                if fv == fv:
                    score_overrides[rk] = fv
            except (TypeError, ValueError):
                continue

    return backtest_service.run_portfolio_backtest(
        db,
        report_ids=report_ids,
        portfolio_line_items=portfolio_line_items,
        holding_period_type=htype,
        holding_period_value=hvalue,
        buy_trade_date=buy_trade_date,
        exit_trade_date=exit_trade_date,
        benchmark_code=benchmark_code,
        weight_mode=weight_mode,
        initial_capital=initial_capital,
        score_overrides=score_overrides or None,
        progress=progress,
        cancel_requested=cancel_requested,
        curve_granularity=curve_granularity,
    )


_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
CSV_JOB_RETENTION = 32
_CSV_JOB_FINISHED = frozenset({"completed", "stopped", "failed"})


def _prune_finished_csv_jobs_locked() -> None:
    """丢掉最早结束的任务，避免长驻进程里回测 result 无限堆积。"""
    while len(_jobs) >= CSV_JOB_RETENTION:
        victim = next((k for k, v in _jobs.items() if v.get("status") in _CSV_JOB_FINISHED), None)
        if victim is None:
            break
        _jobs.pop(victim, None)


def csv_job_init() -> str:
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _prune_finished_csv_jobs_locked()
        _jobs[job_id] = {
            "status": "running",
            "cancel_requested": False,
            "processed_count": 0,
            "total_count": 0,
            "current_stock_code": None,
            "current_stock_name": None,
            "phase": None,
            "result": None,
            "error": None,
        }
    return job_id


def csv_job_snapshot(job_id: str) -> dict | None:
    with _jobs_lock:
        row = _jobs.get(job_id)
        return dict(row) if row else None


def csv_job_request_cancel(job_id: str) -> bool:
    with _jobs_lock:
        row = _jobs.get(job_id)
        if not row:
            return False
        row["cancel_requested"] = True
        return True


def _csv_job_apply(job_id: str, update: dict) -> None:
    with _jobs_lock:
        row = _jobs.get(job_id)
        if not row:
            return
        row.update(update)


def _csv_job_cancel_requested(job_id: str) -> bool:
    with _jobs_lock:
        row = _jobs.get(job_id)
        return bool(row and row.get("cancel_requested"))


def _csv_job_finish(job_id: str, *, status: str, result: dict | None = None, error: str | None = None) -> None:
    with _jobs_lock:
        row = _jobs.get(job_id)
        if not row:
            return
        row["status"] = status
        row["result"] = result
        row["error"] = error


def run_csv_backtest_job(job_id: str, payload: dict, backtest_service: BacktestService) -> None:
    try:
        with SessionLocal() as db:
            # 报告库 / 股票清单直接给明细（含仓位），不必绕 CSV；CSV 页签仍按 CSV 解析（无编号时按代码匹配报告）。
            explicit = payload.get("line_items")
            if isinstance(explicit, list) and explicit:
                line_items, score_overrides = explicit, {}
            else:
                line_items, score_overrides = resolve_csv_portfolio_line_items(db, payload.get("csv_text", ""))
            if not line_items:
                _csv_job_finish(
                    job_id,
                    status="failed",
                    error="CSV 中未能解析到有效行（需含代码列或库内存在的报告编号）",
                )
                return
            has_report = any(x.get("kind") == "report" for x in line_items)
            buy_trade_date = payload.get("buy_trade_date")
            if not has_report and not (buy_trade_date or "").strip():
                _csv_job_finish(
                    job_id,
                    status="failed",
                    error="清单中仅有股票代码而无库内报告时，必须在配置中填写「买入日期」",
                )
                return
            batch_payload = {
                "portfolio_line_items": line_items,
                "holding_period_type": payload.get("holding_period_type", "trading"),
                "holding_period_value": int(payload.get("holding_period_value", 30)),
                "buy_trade_date": buy_trade_date,
                "exit_trade_date": payload.get("exit_trade_date"),
                "weight_mode": payload.get("weight_mode", "equal"),
                "initial_capital": float(payload.get("initial_capital", 100000)),
                "benchmark_code": payload.get("benchmark_code"),
                "score_overrides": score_overrides,
                "curve_granularity": payload.get("curve_granularity") or "auto",
            }
            progress: Callable[[dict], None] = lambda u: _csv_job_apply(
                job_id,
                {
                    "processed_count": u.get("processed_count", 0),
                    "total_count": u.get("total_count", 0),
                    "current_stock_code": u.get("current_stock_code"),
                    "current_stock_name": u.get("current_stock_name"),
                    "phase": u.get("phase"),
                },
            )
            result = run_portfolio_backtest_from_payload(
                db,
                batch_payload,
                backtest_service=backtest_service,
                progress=progress,
                cancel_requested=lambda: _csv_job_cancel_requested(job_id),
            )
            result["resolved_report_ids"] = [
                x["report_id"] for x in line_items if x.get("kind") == "report" and x.get("report_id") is not None
            ]
            result["standalone_stock_count"] = sum(1 for x in line_items if x.get("kind") == "stock")
            _csv_job_finish(job_id, status="stopped" if result.get("cancelled") else "completed", result=result)
    except Exception as exc:  # 后台任务：任何异常都要落到任务状态里，前端才看得到
        _csv_job_finish(job_id, status="failed", error=str(exc))
