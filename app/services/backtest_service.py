from __future__ import annotations

import math
from collections.abc import Callable
from datetime import date, timedelta

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, defer, joinedload

from app.models import BacktestResult, Report
from app.services import portfolio_curve
from app.services.market_service import MarketDataService
from app.utils import calendar_today, is_signal_score_mismatch, utcnow

# 回测只用到报告的截止日、信号、评分：不加载 AI 全文与行情归档（单条可达几十 KB）。
_LIGHT_REPORT = (defer(Report.raw_report), defer(Report.market_snapshot))
# equal 等权；score 按评分加权；custom 按每只填的仓位百分比（合计不足 100% 留现金）
WEIGHT_MODES = ("equal", "score", "custom")


class BacktestService:
    DEFAULT_TRADING_PERIODS = (30, 40, 50)
    # 自动 pending 回测默认对照沪深300；手工/CSV 仍用请求里的 benchmark_code。
    DEFAULT_BENCHMARK_CODE = "000300"
    FILL_BENCHMARK_FAIL_PREFIX = "基准补全失败"
    FILL_BENCHMARK_BATCH = 4
    # 「等行情」的 pending 不要每 10 秒打一次外网；6 小时后再试足够（A 股按日更新）。
    PENDING_MARKET_RETRY_SECONDS = 6 * 3600
    # 自动回测拉行情失败（断网、源抽风）不判死刑：保持 pending，30 分钟后再试。
    PENDING_FETCH_RETRY_SECONDS = 30 * 60
    FETCH_FAIL_PREFIX = "行情数据加载失败"
    NO_DATA_MESSAGE = "未获取到行情数据"

    def __init__(self, market_service: MarketDataService) -> None:
        self.market_service = market_service

    def ensure_default_backtests(self, db: Session, report: Report) -> None:
        for period in self.DEFAULT_TRADING_PERIODS:
            self.upsert_backtest(db, report.id, "trading", period)

    def is_standard_run(
        self,
        *,
        buy_trade_date: date | None,
        exit_trade_date: date | None,
        benchmark_code: str | None,
    ) -> bool:
        """与自动回测同口径：截止日次一交易日开盘买入、对照沪深300。"""
        if buy_trade_date is not None or exit_trade_date is not None:
            return False
        symbol = self.market_service.benchmark_symbol
        return symbol(benchmark_code or "") == symbol(self.DEFAULT_BENCHMARK_CODE)

    def backtest_slot(
        self, db: Session, report_id: int, period_type: str, period_value: int, *, standard: bool
    ) -> BacktestResult:
        """取要写入的回测行。自动 30/40/50 是成绩单口径，只接受标准参数；自定义买入日/基准时
        给一个不入库的临时对象，算完即弃，不覆盖成绩单用的那一行。"""
        if period_type == "trading" and period_value in self.DEFAULT_TRADING_PERIODS and not standard:
            return BacktestResult(
                report_id=report_id, holding_period_type=period_type, holding_period_value=period_value, status="pending"
            )
        return self.upsert_backtest(db, report_id, period_type, period_value)

    def upsert_backtest(self, db: Session, report_id: int, period_type: str, period_value: int) -> BacktestResult:
        result = db.scalar(
            select(BacktestResult).where(
                BacktestResult.report_id == report_id,
                BacktestResult.holding_period_type == period_type,
                BacktestResult.holding_period_value == period_value,
            )
        )
        if result is None:
            result = BacktestResult(
                report_id=report_id,
                holding_period_type=period_type,
                holding_period_value=period_value,
                status="pending",
            )
            db.add(result)
        return result

    def run_backtest(
        self,
        db: Session,
        backtest: BacktestResult,
        benchmark_code: str | None = None,
        buy_trade_date: date | None = None,
        exit_trade_date: date | None = None,
        *,
        fetch_error_status: str = "failed",
    ) -> BacktestResult:
        """``fetch_error_status``：拉不到行情时的落库状态。自动回测传 ``pending``，由维护环稍后重试。"""
        report = db.scalar(
            select(Report)
            .options(*_LIGHT_REPORT, joinedload(Report.stock))
            .where(Report.id == backtest.report_id)
        )
        if report is None:
            raise ValueError("报告不存在")

        if report.stock is None:
            raise ValueError("报告的股票信息未加载")

        # 用户显式买入日：当日及之后第一根 K；否则取分析截止日之后的下一交易日开盘（无未来信息）。
        explicit_buy = buy_trade_date is not None
        if explicit_buy:
            search_date = buy_trade_date
        elif report.market_data_cutoff is not None:
            search_date = report.market_data_cutoff.date()
        else:
            search_date = calendar_today()

        fetch_error = None
        try:
            history = self.market_service.fetch_history(
                report.stock.code,
                search_date - timedelta(days=30),
                calendar_today() + timedelta(days=5),
            )
        except Exception as e:
            fetch_error = f"{self.FETCH_FAIL_PREFIX}: {e}"
        else:
            if history is None or history.empty or "日期" not in history.columns:
                fetch_error = self.NO_DATA_MESSAGE
        if fetch_error:
            backtest.status = fetch_error_status
            backtest.error_message = fetch_error
            backtest.calculated_at = utcnow()
            db.commit()
            return backtest

        buy_row = self._history_buy_row(history, search_date, inclusive=explicit_buy)
        if buy_row.empty:
            backtest.status = "pending"
            if explicit_buy:
                hint = f"买入日 {search_date.isoformat()} 尚未到来"
            else:
                hint = f"分析截止日 {search_date.isoformat()} 之后的下一交易日尚未到来"
            backtest.error_message = hint
            backtest.calculated_at = utcnow()
            db.commit()
            return backtest

        buy_idx = buy_row.index[0]
        buy_bar = history.loc[buy_idx]
        try:
            buy_price = self._finite_positive_price(buy_bar["开盘"], "买入开盘价")
        except ValueError as exc:
            backtest.status = "failed"
            backtest.error_message = str(exc)
            db.commit()
            return backtest

        actual_buy_date = buy_bar["日期"].date()
        backtest.buy_trade_date = actual_buy_date
        backtest.buy_price = buy_price
        # 自动回测才回写报告上的建议买入；组合/手工指定买入日不得覆盖。
        if not explicit_buy:
            report.buy_trade_date = actual_buy_date
            report.buy_price = buy_price

        exit_bar = self._resolve_exit_bar(
            history,
            buy_idx,
            backtest.holding_period_type,
            backtest.holding_period_value,
            exit_trade_date=exit_trade_date,
        )
        if exit_bar is None:
            backtest.status = "pending"
            backtest.error_message = "未来行情不足，等待更多数据"
            backtest.calculated_at = utcnow()
            db.commit()
            return backtest

        exit_date, exit_price = exit_bar
        try:
            exit_px = self._finite_positive_price(exit_price, "卖出收盘价")
        except ValueError as exc:
            backtest.status = "failed"
            backtest.error_message = str(exc)
            db.commit()
            return backtest

        backtest.exit_trade_date = exit_date
        backtest.exit_price = round(exit_px, 4)
        backtest.return_pct = round((exit_px / buy_price - 1) * 100, 2)

        # 没给基准就清空：同一行可能留着上次不同买入日算出的基准
        backtest.benchmark_return_pct = (
            self._compute_benchmark_return_pct(
                buy_trade_date=actual_buy_date,
                holding_period_type=backtest.holding_period_type,
                holding_period_value=backtest.holding_period_value,
                exit_trade_date=exit_trade_date if backtest.holding_period_type == "fixed" else None,
                benchmark_code=benchmark_code,
            )
            if benchmark_code
            else None
        )

        backtest.status = "completed"
        backtest.error_message = None
        backtest.calculated_at = utcnow()
        db.commit()
        if sa_inspect(backtest).persistent:  # backtest_slot 给的临时对象不入库
            db.refresh(backtest)
        return backtest

    @staticmethod
    def _history_buy_row(history, as_of: date, *, inclusive: bool):
        dates = history["日期"].dt.date
        mask = dates >= as_of if inclusive else dates > as_of
        return history[mask].head(1)

    @staticmethod
    def _finite_positive_price(value: object, label: str) -> float:
        try:
            px = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}无效") from exc
        if not math.isfinite(px) or px <= 0:
            raise ValueError(f"{label}无效: {px}")
        return px

    def _simulate_standalone_symbol_leg(
        self,
        stock_code: str,
        stock_name: str,
        effective_buy_date: date,
        holding_period_type: str,
        holding_period_value: int,
        exit_trade_date: date | None,
        benchmark_code: str | None,
        composite_score: float | None,
        *,
        buy_inclusive: bool = True,
    ) -> tuple[dict, dict | None]:
        """无库内 Report 时仅按代码与行情做一条腿；不写 BacktestResult 表。"""
        def err_detail(msg: str, status: str = "failed"):
            return (
                {
                    "report_id": None,
                    "backtest_id": None,
                    "stock_code": stock_code,
                    "stock_name": stock_name,
                    "signal": "—",
                    "composite_score": composite_score,
                    "status": status,
                    "buy_trade_date": None,
                    "buy_price": None,
                    "exit_trade_date": None,
                    "exit_price": None,
                    "return_pct": None,
                    "benchmark_return_pct": None,
                    "weight_pct": None,
                    "allocated_capital": None,
                    "final_capital": None,
                    "error": msg,
                },
                None,
            )

        history = None
        try:
            history = self.market_service.fetch_history(
                stock_code,
                effective_buy_date - timedelta(days=30),
                calendar_today() + timedelta(days=5),
            )
        except Exception as exc:
            return err_detail(f"行情数据加载失败: {exc}")

        if history is None or history.empty or "日期" not in history.columns:
            return err_detail("未获取到行情数据")

        buy_row = self._history_buy_row(history, effective_buy_date, inclusive=buy_inclusive)
        if buy_row.empty:
            if buy_inclusive:
                msg = f"买入日 {effective_buy_date.isoformat()} 尚未到来"
            else:
                msg = f"分析截止日 {effective_buy_date.isoformat()} 之后的下一交易日尚未到来"
            return err_detail(msg, status="pending")

        buy_idx = buy_row.index[0]
        buy_bar = history.loc[buy_idx]
        actual_buy_date = buy_bar["日期"].date()
        try:
            buy_price = self._finite_positive_price(buy_bar["开盘"], "买入开盘价")
        except ValueError as exc:
            return err_detail(str(exc))

        exit_bar = self._resolve_exit_bar(
            history,
            buy_idx,
            holding_period_type,
            holding_period_value,
            exit_trade_date=exit_trade_date,
        )
        if exit_bar is None:
            detail = {
                "report_id": None,
                "backtest_id": None,
                "stock_code": stock_code,
                "stock_name": stock_name,
                "signal": "—",
                "composite_score": composite_score,
                "status": "pending",
                "buy_trade_date": actual_buy_date.isoformat(),
                "buy_price": buy_price,
                "exit_trade_date": None,
                "exit_price": None,
                "return_pct": None,
                "benchmark_return_pct": None,
                "weight_pct": None,
                "allocated_capital": None,
                "final_capital": None,
                "error": "未来行情不足，等待更多数据",
            }
            return detail, None

        exit_d, exit_price = exit_bar
        try:
            exit_px = self._finite_positive_price(exit_price, "卖出收盘价")
        except ValueError as exc:
            return err_detail(str(exc))
        ret_pct = round((exit_px / buy_price - 1) * 100, 2)
        bench_ret = None
        if benchmark_code:
            bench_ret = self._compute_benchmark_return_pct(
                buy_trade_date=actual_buy_date,
                holding_period_type=holding_period_type,
                holding_period_value=holding_period_value,
                exit_trade_date=exit_trade_date if holding_period_type == "fixed" else None,
                benchmark_code=benchmark_code,
            )

        detail = {
            "report_id": None,
            "backtest_id": None,
            "stock_code": stock_code,
            "stock_name": stock_name,
            "signal": "—",
            "composite_score": composite_score,
            "status": "completed",
            "buy_trade_date": actual_buy_date.isoformat(),
            "buy_price": buy_price,
            "exit_trade_date": exit_d.isoformat(),
            "exit_price": round(exit_px, 4),
            "return_pct": ret_pct,
            "benchmark_return_pct": bench_ret,
            "weight_pct": None,
            "allocated_capital": None,
            "final_capital": None,
            "error": None,
        }

        position = {
            "report_id": None,
            "score": self._finite_weight_score(composite_score),
            "history": history,
            "buy_trade_date": actual_buy_date,
            "buy_price": buy_price,
            "exit_trade_date": exit_d,
            "final_return_pct": float(ret_pct),
            "detail": detail,
        }
        return detail, position

    def run_portfolio_backtest(
        self,
        db: Session,
        report_ids: list[int] | None = None,
        holding_period_type: str = "trading",
        holding_period_value: int = 30,
        buy_trade_date: date | None = None,
        exit_trade_date: date | None = None,
        benchmark_code: str | None = None,
        weight_mode: str = "equal",
        initial_capital: float = 100000.0,
        score_overrides: dict[int, float] | None = None,
        progress: Callable[[dict], None] | None = None,
        cancel_requested: Callable[[], bool] | None = None,
        portfolio_line_items: list[dict] | None = None,
        curve_granularity: str = "auto",
    ) -> dict:
        """组合回测。``weight_mode``：equal 等权 / score 评分加权 / custom 按每项 ``weight``（百分比，合计不足 100% 留现金）。

        ``curve_granularity``：auto（按跨度自动日/周/月）或强制 day / week / month；只影响返回的曲线点数，
        回撤与期末值总按日频算。
        """
        if weight_mode not in WEIGHT_MODES:
            raise ValueError("weight_mode 仅支持 equal / score / custom")
        if curve_granularity not in portfolio_curve.GRANULARITIES:
            raise ValueError("curve_granularity 仅支持 auto / day / week / month")
        if portfolio_line_items is None:
            portfolio_line_items = [{"kind": "report", "report_id": int(r)} for r in (report_ids or [])]
        if not portfolio_line_items:
            raise ValueError("回测清单为空")

        report_id_list = [int(x["report_id"]) for x in portfolio_line_items if x.get("kind") == "report" and x.get("report_id") is not None]
        reports_by_id: dict[int, Report] = {}
        if report_id_list:
            found = list(
                db.scalars(
                    select(Report)
                    .options(*_LIGHT_REPORT, joinedload(Report.stock))
                    .where(Report.id.in_(report_id_list))
                ).unique().all()
            )
            reports_by_id = {r.id: r for r in found}

        cutoff_dates = [
            reports_by_id[rid].market_data_cutoff.date() for rid in report_id_list if rid in reports_by_id and reports_by_id[rid].market_data_cutoff
        ]
        if buy_trade_date is not None:
            effective_buy_date = buy_trade_date
        elif cutoff_dates:
            effective_buy_date = max(cutoff_dates)
        else:
            effective_buy_date = None

        if effective_buy_date is None:
            raise ValueError("无法确定组合买入日：请填写「买入日期」，或清单中至少包含一条库内分析报告。")

        standard_run = self.is_standard_run(
            buy_trade_date=buy_trade_date, exit_trade_date=exit_trade_date, benchmark_code=benchmark_code
        )
        details: list[dict] = []
        weight_slots: list[dict] = []
        n = len(portfolio_line_items)

        def empty(**overrides) -> dict:
            """没有可画曲线时的结果骨架；正常结果在它上面覆盖。"""
            base = {
                "initial_capital": initial_capital,
                "weight_mode": weight_mode,
                "buy_trade_date": effective_buy_date.isoformat(),
                "exit_trade_date": exit_trade_date.isoformat() if exit_trade_date else None,
                "final_capital": None,
                "final_return_pct": None,
                "annualized_return_pct": None,
                "benchmark_code": benchmark_code,
                "benchmark_final_capital": None,
                "benchmark_return_pct": None,
                "excess_return_pct": None,
                "max_drawdown_pct": None,
                "trough_date": None,
                "positions_n": 0,
                "win_rate_pct": None,
                "best_position": None,
                "worst_position": None,
                "cash_pct": 0.0,
                "curve": [],
                "curve_granularity": None,
                "curve_points_total": 0,
                "details": details,
            }
            base.update(overrides)
            return base

        for i, item in enumerate(portfolio_line_items):
            if cancel_requested is not None and cancel_requested():
                return empty(cancelled=True)
            custom_weight = item.get("weight")

            kind = item.get("kind")
            if kind == "stock":
                code = str(item.get("stock_code") or "").strip()
                if not code:
                    details.append(
                        {
                            "report_id": None,
                            "backtest_id": None,
                            "stock_code": None,
                            "stock_name": None,
                            "signal": "—",
                            "composite_score": None,
                            "status": "failed",
                            "buy_trade_date": None,
                            "buy_price": None,
                            "exit_trade_date": None,
                            "exit_price": None,
                            "return_pct": None,
                            "benchmark_return_pct": None,
                            "weight_pct": None,
                            "allocated_capital": None,
                            "final_capital": None,
                            "error": "缺少股票代码",
                        }
                    )
                    continue
                name = (item.get("stock_name") or code or "—").strip() or code
                if progress is not None:
                    progress(
                        {
                            "processed_count": i,
                            "total_count": n,
                            "current_stock_code": code or None,
                            "current_stock_name": name,
                            "phase": "获取行情",
                        }
                    )
                sc = item.get("composite_score")
                if not isinstance(sc, (int, float)) or sc != sc:
                    sc = None
                detail, pos = self._simulate_standalone_symbol_leg(
                    code,
                    name,
                    effective_buy_date,
                    holding_period_type,
                    holding_period_value,
                    exit_trade_date,
                    benchmark_code,
                    sc,
                    buy_inclusive=buy_trade_date is not None,
                )
                csv_sig = str(item.get("signal") or "").strip()
                if csv_sig and csv_sig not in {"—", "-"}:
                    detail["signal"] = csv_sig
                detail["signal_score_mismatch"] = is_signal_score_mismatch(
                    detail.get("signal"), detail.get("composite_score")
                )
                details.append(detail)
                if pos is not None:
                    weight_slots.append(self._weight_slot(detail, position=pos, score=pos.get("score"), custom_weight=custom_weight))
                elif detail.get("status") == "pending":
                    weight_slots.append(self._weight_slot(detail, custom_weight=custom_weight))
                continue

            rid = int(item["report_id"]) if item.get("report_id") is not None else None
            if rid is None:
                details.append(
                    {
                        "report_id": None,
                        "backtest_id": None,
                        "stock_code": None,
                        "stock_name": None,
                        "signal": None,
                        "composite_score": None,
                        "status": "failed",
                        "buy_trade_date": None,
                        "buy_price": None,
                        "exit_trade_date": None,
                        "exit_price": None,
                        "return_pct": None,
                        "benchmark_return_pct": None,
                        "weight_pct": None,
                        "allocated_capital": None,
                        "final_capital": None,
                        "error": "无效的报告项",
                    }
                )
                continue

            report = reports_by_id.get(rid)
            if report is None:
                details.append(
                    {
                        "report_id": rid,
                        "backtest_id": None,
                        "stock_code": None,
                        "stock_name": None,
                        "signal": None,
                        "composite_score": None,
                        "status": "failed",
                        "buy_trade_date": None,
                        "buy_price": None,
                        "exit_trade_date": None,
                        "exit_price": None,
                        "return_pct": None,
                        "benchmark_return_pct": None,
                        "weight_pct": None,
                        "allocated_capital": None,
                        "final_capital": None,
                        "error": "报告不存在或已删除",
                    }
                )
                continue

            if progress is not None:
                progress(
                    {
                        "processed_count": i,
                        "total_count": n,
                        "current_stock_code": report.stock.code if report.stock else None,
                        "current_stock_name": (report.stock.name if report.stock else None) or "—",
                        "phase": "获取行情",
                    }
                )
            backtest = self.backtest_slot(
                db, report.id, holding_period_type, holding_period_value, standard=standard_run
            )
            db.commit()
            backtest = self.run_backtest(
                db,
                backtest,
                benchmark_code=benchmark_code,
                buy_trade_date=buy_trade_date,
                exit_trade_date=exit_trade_date,
            )

            payload = report.parsed_payload if isinstance(report.parsed_payload, dict) else None
            score = None
            if score_overrides and report.id in score_overrides:
                ov = score_overrides[report.id]
                if isinstance(ov, (int, float)) and ov == ov:
                    score = ov
            if score is None and payload:
                score = payload.get("composite_score")

            buy_px = backtest.buy_price if backtest.buy_price is not None else report.buy_price
            detail = {
                "report_id": report.id,
                "backtest_id": backtest.id,
                "stock_code": report.stock.code if report.stock else None,
                "stock_name": report.stock.name if report.stock else None,
                "signal": report.signal,
                "composite_score": score,
                "signal_score_mismatch": is_signal_score_mismatch(report.signal, score, payload=payload),
                "status": backtest.status,
                "buy_trade_date": backtest.buy_trade_date.isoformat() if backtest.buy_trade_date else None,
                "buy_price": buy_px,
                "exit_trade_date": backtest.exit_trade_date.isoformat() if backtest.exit_trade_date else None,
                "exit_price": backtest.exit_price,
                "return_pct": backtest.return_pct,
                "benchmark_return_pct": backtest.benchmark_return_pct,
                "weight_pct": None,
                "allocated_capital": None,
                "final_capital": None,
                "error": backtest.error_message,
            }
            details.append(detail)

            if backtest.status == "pending":
                weight_slots.append(self._weight_slot(detail, score=score, custom_weight=custom_weight))
                continue
            if backtest.status != "completed" or buy_px is None or backtest.exit_trade_date is None:
                continue

            # 各报告截止日不同则各自买入日不同；窗口从较早者起，净值曲线才取得到买入当天。
            curve_from = min(effective_buy_date, backtest.buy_trade_date or effective_buy_date)
            try:
                history = self.market_service.fetch_history(
                    report.stock.code,
                    curve_from - timedelta(days=30),
                    backtest.exit_trade_date + timedelta(days=5),
                )
            except Exception as exc:
                detail["error"] = f"{self.FETCH_FAIL_PREFIX}（净值曲线）: {exc}"
                continue
            if history is None or history.empty:
                continue

            pos = {
                "report_id": report.id,
                "score": self._finite_weight_score(score),
                "history": history,
                "buy_trade_date": backtest.buy_trade_date,
                "buy_price": float(buy_px),
                "exit_trade_date": backtest.exit_trade_date,
                "final_return_pct": float(backtest.return_pct or 0.0),
                "detail": detail,
            }
            weight_slots.append(self._weight_slot(detail, position=pos, score=pos["score"], custom_weight=custom_weight))

        if not weight_slots:
            return empty()

        cash_pct = 0.0
        if weight_mode == "custom":
            weights, cash_pct = portfolio_curve.normalize_custom_weights([s.get("custom_weight") for s in weight_slots])
        else:
            weights = self._build_weights(weight_slots, weight_mode)
        completed_positions: list[dict] = []
        # 自定义仓位合计不足 100% 的部分一直拿现金
        cash_reserved = round(initial_capital * cash_pct, 2)
        for slot, weight in zip(weight_slots, weights):
            allocated = round(initial_capital * weight, 2)
            slot["detail"]["allocated_capital"] = allocated
            slot["detail"]["weight_pct"] = round(weight * 100, 2)
            position = slot.get("position")
            if position is None:
                slot["detail"]["final_capital"] = allocated
                cash_reserved += allocated
                continue
            final_capital = round(allocated * (1 + position["final_return_pct"] / 100), 2)
            position["allocated_capital"] = allocated
            position["final_capital"] = final_capital
            position["weight_pct"] = round(weight * 100, 2)
            position["detail"]["allocated_capital"] = allocated
            position["detail"]["final_capital"] = final_capital
            position["detail"]["weight_pct"] = round(weight * 100, 2)
            if weight <= 0:  # 自定义仓位填 0：只列出单股收益，不算持仓、不进胜率与最佳/最差
                continue
            completed_positions.append(position)

        if not completed_positions:
            cash_total = round(cash_reserved, 2)  # 未投入的现金 + 尚未到买入日 / 等行情的那几份
            return empty(final_capital=cash_total, final_return_pct=0.0, max_drawdown_pct=0.0, cash_pct=round(cash_pct * 100, 2))

        # 净值逐日算（回撤、期末值用日频），再按跨度抽稀成日 / 周 / 月给前端画图。
        built = portfolio_curve.build_portfolio_curve(
            completed_positions,
            cash=cash_reserved,
            initial_capital=initial_capital,
            granularity=curve_granularity,
        )
        curve = built["curve"]
        curve_dates = built["dates"]

        # 未指定买入日时个股按截止日次一交易日开盘买入：基准也从真实建仓那根 K 起算，不能提前一天。
        first_buy_date = min(position["buy_trade_date"] for position in completed_positions)
        benchmark_curve = self._build_benchmark_curve(benchmark_code, first_buy_date, curve_dates, initial_capital)
        for idx, point in enumerate(curve):
            if benchmark_curve:
                point["benchmark_value"] = benchmark_curve[idx]["benchmark_value"]
                point["benchmark_return_pct"] = benchmark_curve[idx]["benchmark_return_pct"]

        final_capital = built["daily_values"][-1]
        final_return_pct = round((final_capital / initial_capital - 1) * 100, 2)
        benchmark_final_capital = benchmark_curve[-1]["benchmark_value"] if benchmark_curve else None
        benchmark_return_pct = benchmark_curve[-1]["benchmark_return_pct"] if benchmark_curve else None
        last_exit = max(position["exit_trade_date"] for position in completed_positions)
        returns = [float(p["final_return_pct"]) for p in completed_positions]
        best = max(completed_positions, key=lambda p: p["final_return_pct"])["detail"]
        worst = min(completed_positions, key=lambda p: p["final_return_pct"])["detail"]

        return {
            **empty(),
            "buy_trade_date": first_buy_date.isoformat(),
            "exit_trade_date": last_exit.isoformat(),
            "final_capital": final_capital,
            "final_return_pct": final_return_pct,
            "annualized_return_pct": portfolio_curve.annualized_return_pct(final_return_pct, first_buy_date, last_exit),
            "benchmark_final_capital": benchmark_final_capital,
            "benchmark_return_pct": benchmark_return_pct,
            "excess_return_pct": (
                round(final_return_pct - benchmark_return_pct, 2) if benchmark_return_pct is not None else None
            ),
            "max_drawdown_pct": built["max_drawdown_pct"],
            "trough_date": built["trough_date"],
            "positions_n": len(completed_positions),
            "win_rate_pct": round(100.0 * sum(1 for r in returns if r > 0) / len(returns), 1),
            "best_position": {"stock_code": best.get("stock_code"), "stock_name": best.get("stock_name"),
                              "return_pct": best.get("return_pct")},
            "worst_position": {"stock_code": worst.get("stock_code"), "stock_name": worst.get("stock_name"),
                               "return_pct": worst.get("return_pct")},
            "cash_pct": round(cash_pct * 100, 2),
            "curve": curve,
            "curve_granularity": built["granularity"],
            "curve_points_total": built["points_total"],
        }

    def process_pending(self, db: Session) -> int:
        """维护环每 10 秒调一次：SQL 先滤掉 30 分钟内刚试过的，报告由 run_backtest 按需加载（不带大字段）。"""
        now = utcnow()
        recently = now - timedelta(seconds=self.PENDING_FETCH_RETRY_SECONDS)
        pending = list(
            db.scalars(
                select(BacktestResult)
                .where(
                    BacktestResult.status == "pending",
                    or_(BacktestResult.calculated_at.is_(None), BacktestResult.calculated_at < recently),
                )
                .order_by(BacktestResult.id.asc())
            ).all()
        )
        count = 0
        for item in pending:
            if self._should_defer_pending_market_retry(item, now):
                continue
            self.run_backtest(
                db,
                item,
                benchmark_code=self.DEFAULT_BENCHMARK_CODE,
                fetch_error_status="pending",
            )
            count += 1
        return count

    def _should_defer_benchmark_fill(self, item: BacktestResult, now) -> bool:
        msg = item.error_message or ""
        if not msg.startswith(self.FILL_BENCHMARK_FAIL_PREFIX):
            return False
        if item.calculated_at is None:
            return False
        age = (now - item.calculated_at).total_seconds()
        return age < self.PENDING_MARKET_RETRY_SECONDS

    def _compute_benchmark_return_pct(
        self,
        *,
        buy_trade_date: date,
        holding_period_type: str,
        holding_period_value: int,
        exit_trade_date: date | None,
        benchmark_code: str,
    ) -> float | None:
        try:
            benchmark_history = self.market_service.fetch_benchmark_history(
                benchmark_code,
                buy_trade_date - timedelta(days=30),
                calendar_today() + timedelta(days=5),
            )
        except Exception:
            return None
        if benchmark_history is None or benchmark_history.empty or "日期" not in benchmark_history.columns:
            return None
        benchmark_buy_row = benchmark_history[benchmark_history["日期"].dt.date >= buy_trade_date].head(1)
        if benchmark_buy_row.empty:
            return None
        benchmark_buy_idx = benchmark_buy_row.index[0]
        benchmark_exit_bar = self._resolve_exit_bar(
            benchmark_history,
            benchmark_buy_idx,
            holding_period_type,
            holding_period_value,
            exit_trade_date=exit_trade_date,
        )
        if not benchmark_exit_bar:
            return None
        _, benchmark_exit_price = benchmark_exit_bar
        try:
            benchmark_buy_price = self._finite_positive_price(
                benchmark_buy_row.iloc[0]["开盘"], "基准开盘价"
            )
            bench_exit_px = self._finite_positive_price(benchmark_exit_price, "基准收盘价")
        except ValueError:
            return None
        return round((bench_exit_px / benchmark_buy_price - 1) * 100, 2)

    def fill_missing_benchmarks(self, db: Session, *, limit: int | None = None) -> int:
        """已完成、有收益、缺基准的自动 30/40/50：只补 HS300，不改 return_pct。"""
        cap = self.FILL_BENCHMARK_BATCH if limit is None else limit
        if cap <= 0:
            return 0
        now = utcnow()
        # 「最近补过但失败」的行在 SQL 里就滤掉：先 LIMIT 再在 Python 里跳过的话，
        # 一旦攒够 cap*4 条失败行，后面新完成的回测永远轮不到。
        # 显式写成 OR：error_message 为 NULL 时 NOT(LIKE) 是 NULL，会把正常行也滤掉。
        due_for_fill = or_(
            BacktestResult.error_message.is_(None),
            BacktestResult.error_message.not_like(f"{self.FILL_BENCHMARK_FAIL_PREFIX}%"),
            BacktestResult.calculated_at.is_(None),
            BacktestResult.calculated_at < now - timedelta(seconds=self.PENDING_MARKET_RETRY_SECONDS),
        )
        items = list(
            db.scalars(
                select(BacktestResult)
                .where(
                    BacktestResult.status == "completed",
                    BacktestResult.return_pct.is_not(None),
                    BacktestResult.benchmark_return_pct.is_(None),
                    BacktestResult.holding_period_type == "trading",
                    BacktestResult.holding_period_value.in_(self.DEFAULT_TRADING_PERIODS),
                    BacktestResult.buy_trade_date.is_not(None),
                    BacktestResult.exit_trade_date.is_not(None),
                    due_for_fill,
                )
                .order_by(BacktestResult.id.asc())
                .limit(cap)
            ).all()
        )
        count = 0
        for item in items:
            if self._should_defer_benchmark_fill(item, now):
                continue
            bench = self._compute_benchmark_return_pct(
                buy_trade_date=item.buy_trade_date,
                holding_period_type=item.holding_period_type,
                holding_period_value=item.holding_period_value,
                exit_trade_date=None,
                benchmark_code=self.DEFAULT_BENCHMARK_CODE,
            )
            item.calculated_at = utcnow()
            if bench is None:
                item.error_message = f"{self.FILL_BENCHMARK_FAIL_PREFIX}：沪深300 窗口不足或无效"
            else:
                item.benchmark_return_pct = bench
                if (item.error_message or "").startswith(self.FILL_BENCHMARK_FAIL_PREFIX):
                    item.error_message = None
            db.commit()
            count += 1
        return count

    @classmethod
    def _should_defer_pending_market_retry(cls, item: BacktestResult, now) -> bool:
        """pending 回测距上次尝试不够久则跳过：等未来 K 线 6 小时，拉数失败 30 分钟。"""
        msg = item.error_message or ""
        if "尚未到来" in msg or "未来行情不足" in msg:
            wait_seconds = cls.PENDING_MARKET_RETRY_SECONDS
        elif msg.startswith(cls.FETCH_FAIL_PREFIX) or msg == cls.NO_DATA_MESSAGE:
            wait_seconds = cls.PENDING_FETCH_RETRY_SECONDS
        else:
            return False
        if item.calculated_at is None:
            return False
        age = (now - item.calculated_at).total_seconds()
        return age < wait_seconds

    def _resolve_exit_bar(
        self,
        history,
        buy_idx: int,
        period_type: str,
        period_value: int,
        exit_trade_date: date | None = None,
    ):
        if period_type == "fixed":
            if exit_trade_date is None:
                return None
            future = history[history["日期"].dt.date >= exit_trade_date].head(1)
            if future.empty:
                return None
            exit_bar = future.iloc[0]
            return exit_bar["日期"].date(), float(exit_bar["收盘"])

        if period_type == "trading":
            target_idx = buy_idx + period_value - 1
            if target_idx >= len(history.index):
                return None
            exit_bar = history.iloc[target_idx]
            return exit_bar["日期"].date(), float(exit_bar["收盘"])

        buy_trade_date = history.loc[buy_idx]["日期"].date()
        if period_type == "workday":
            target_date = self._add_workdays(buy_trade_date, period_value)
        elif period_type == "calendar":
            target_date = buy_trade_date + timedelta(days=period_value)
        else:
            target_date = buy_trade_date + timedelta(days=period_value)
        future = history[history["日期"].dt.date >= target_date].head(1)
        if future.empty:
            return None
        exit_bar = future.iloc[0]
        return exit_bar["日期"].date(), float(exit_bar["收盘"])

    def _add_workdays(self, start_date: date, workdays: int) -> date:
        current = start_date
        added = 0
        while added < workdays:
            current = current + timedelta(days=1)
            if current.weekday() < 5:
                added += 1
        return current

    def _weight_slot(
        self, detail: dict, *, position: dict | None = None, score: object = None, custom_weight: object = None
    ) -> dict:
        raw = score if score is not None else detail.get("composite_score")
        return {
            "score": self._finite_weight_score(raw),
            "position": position,
            "detail": detail,
            "custom_weight": custom_weight,
        }

    @staticmethod
    def _finite_weight_score(value: object, default: float = 1.0) -> float:
        try:
            score = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return default
        if not math.isfinite(score):
            return default
        return score

    def _build_weights(self, completed_positions: list[dict], weight_mode: str) -> list[float]:
        if weight_mode == "score":
            scores = [max(self._finite_weight_score(position.get("score")), 1.0) for position in completed_positions]
            total = sum(scores) or float(len(completed_positions))
            return [score / total for score in scores]
        equal = 1 / len(completed_positions)
        return [equal for _ in completed_positions]


    def _build_benchmark_curve(
        self,
        benchmark_code: str | None,
        effective_buy_date: date,
        curve_dates: list[date],
        initial_capital: float,
    ) -> list[dict]:
        """基准在 ``curve_dates``（已抽稀）上的市值：同一笔初始资金在首个建仓日开盘买入。拉不到就返回空。"""
        if not benchmark_code or not curve_dates:
            return []
        try:
            history = self.market_service.fetch_benchmark_history(
                benchmark_code,
                effective_buy_date - timedelta(days=30),
                curve_dates[-1] + timedelta(days=5),
            )
        except Exception:
            return []
        if history is None or history.empty:
            return []
        buy_row = history[history["日期"].dt.date >= effective_buy_date].head(1)
        if buy_row.empty:
            buy_row = history[history["日期"].dt.date <= effective_buy_date].tail(1)
        if buy_row.empty:
            return []
        try:
            buy_px = self._finite_positive_price(buy_row.iloc[0]["开盘"], "基准开盘价")
        except ValueError:
            return []
        values = portfolio_curve.benchmark_values(
            history, curve_dates, buy_row.iloc[0]["日期"].date(), buy_px, initial_capital
        )
        return [
            {
                "date": d.isoformat(),
                "benchmark_value": v,
                "benchmark_return_pct": round((v / initial_capital - 1) * 100, 2),
            }
            for d, v in zip(curve_dates, values)
        ]