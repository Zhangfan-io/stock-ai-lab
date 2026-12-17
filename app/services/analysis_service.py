from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session, defer, joinedload

from app.config import get_settings
from app.database import SessionLocal
from app.models import BatchJob, PromptVersion, Report, Stock
from app.services.ai_provider import AIProvider, skip_ai_api_enabled
from app.services.batch_analysis_prescreen import extract_pe_pb, prescreen_batch_stock
from app.services.backtest_service import BacktestService
from app.services.report_export import (
    REPORT_CSV_TAIL_FIELDNAMES,
    batch_result_csv_row,
    batch_snapshot_csv_path,
    dir_from_market_io_paths,
    render_unified_result_csv,
    write_analysis_result_txt,
    write_market_io_files,
)
from app.services.stock_think_info_fetcher import StockThinkInfoFetcher
from app.utils import (
    build_market_context_dict,
    calendar_today,
    parse_signal_payload,
    substitute_prompt_template_placeholders,
    utcnow,
)

logger = logging.getLogger(__name__)


def prompt_placeholder_values(code: str, name: str, data_text: str, cutoff: datetime) -> dict[str, str]:
    """``PROMPT_PLACEHOLDERS`` 每个键的实际取值；两边的键必须一致（有单测锁）。"""
    return {
        "symbol": f"{code} {name}",
        "stock_code": code,
        "stock_name": name,
        "data_text": data_text,
        "latest_data": data_text,
        "cutoff_date": cutoff.date().isoformat() if isinstance(cutoff, datetime) else str(cutoff or ""),
    }


def ai_configured() -> bool:
    """能否发起分析：配了密钥，或开了 SKIP_AI_API 本地桩。"""
    return skip_ai_api_enabled() or bool((os.getenv("DEEPSEEK_API_KEY") or "").strip())


def _ensure_ai_configured() -> None:
    """创建/重跑批量任务前检查密钥；SKIP_AI_API 测试桩除外。"""
    if not ai_configured():
        raise ValueError("未配置 DEEPSEEK_API_KEY，无法调用 DeepSeek。请在 .env 中设置有效密钥。")


class BatchBusyError(RuntimeError):
    """批量任务仍在跑，不能重排。"""


_LIVE_BATCH_STATUSES = ("pending", "running", "stopping")
_RETRYABLE_REPORT_STATUSES = ("failed", "cancelled")


@dataclass
class _ReportAiBundle:
    """单条报告：AkShare/Info 阶段完成后，供 DeepSeek 与落库复用的数据包。"""

    report_id: int
    code: str
    name: str
    market_context: dict
    prompt_text: str
    info_raw_text: str
    info_processed_text: str
    market_io_paths: dict
    model_name: str
    temperature: float
    top_p: float
    max_tokens: int
    web_search: bool
    deep_think: bool


class AnalysisService:
    def __init__(self, ai_provider: AIProvider, backtest_service: BacktestService) -> None:
        self.ai_provider = ai_provider
        self.backtest_service = backtest_service
        self.settings = get_settings()
        self._executor = ThreadPoolExecutor(max_workers=self.settings.max_concurrent_batch_workers)
        self._ai_executor = ThreadPoolExecutor(max_workers=self.settings.max_concurrent_analysis)
        self._active_batches: set[int] = set()
        self._lock = threading.Lock()
        # 同一批量内多报告并行时，避免 SQLite 上 completed_count 等读改写丢失更新
        self._batch_progress_locks: dict[int, threading.Lock] = {}
        self._batch_progress_locks_guard = threading.Lock()
        self._stop_event = threading.Event()
        self._maintenance_thread: threading.Thread | None = None

    def start(self) -> None:
        if self._maintenance_thread and self._maintenance_thread.is_alive():
            return
        self._maintenance_thread = threading.Thread(target=self._maintenance_loop, daemon=True)
        self._maintenance_thread.start()
        self.resume_incomplete_batches()

    def stop(self) -> None:
        self._stop_event.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._ai_executor.shutdown(wait=False, cancel_futures=True)

    def create_batch(self, db: Session, prompt_version_id: int, stock_ids: list[int], analysis_cutoff: datetime | None) -> tuple[BatchJob, list[int]]:
        """返回 (批量任务, 在 stocks 表中不存在的 stock_id 列表，顺序与请求中去重后一致)。"""
        _ensure_ai_configured()
        # 截止日在未来没有意义：送 AI 的仍是今天的数据，自动回测却要等到那天之后才买入。
        # 前端按本机（上海）时间填写，这里按 A 股自然日比较。
        if analysis_cutoff is not None and analysis_cutoff.date() > calendar_today():
            raise ValueError(f"分析截止时间 {analysis_cutoff.date().isoformat()} 晚于今天，请留空或选今天及以前")
        prompt = db.get(PromptVersion, prompt_version_id)
        if prompt is None:
            raise ValueError("提示词版本不存在")
        batch = BatchJob(
            prompt_version_id=prompt_version_id,
            status="pending",
            total_count=0,
            analysis_cutoff=analysis_cutoff,
        )
        db.add(batch)
        db.flush()
        stocks = list(db.scalars(select(Stock).where(Stock.id.in_(stock_ids))).all())
        by_id = {s.id: s for s in stocks}
        ordered = [by_id[sid] for sid in stock_ids if sid in by_id]
        missing = [sid for sid in dict.fromkeys(stock_ids) if sid not in by_id]
        if not ordered:
            db.delete(batch)
            db.commit()
            raise ValueError("没有可分析的股票：提交的 stock_id 在系统中均不存在")
        batch.total_count = len(ordered)
        for stock in ordered:
            self._create_report(db, stock, prompt, analysis_cutoff, batch_job=batch)
        db.commit()
        self.resume_batch(batch.id)
        db.refresh(batch)
        return batch, missing

    def stop_batch(self, db: Session, batch_id: int) -> BatchJob:
        batch = db.get(BatchJob, batch_id)
        if batch is None:
            raise ValueError("批量任务不存在")
        batch.stop_requested = True
        if batch.status in ("pending", "running"):
            batch.status = "stopping"
        db.commit()
        db.refresh(batch)
        return batch

    def retry_unfinished(self, db: Session, batch_id: int) -> tuple[BatchJob, int]:
        """已结束的批量：失败 / 已取消的报告改回 pending 重跑（同一提示词、同一截止日）。返回 (批量, 重排条数)。"""
        batch = db.get(BatchJob, batch_id)
        if batch is None:
            raise ValueError("批量任务不存在")
        with self._lock:
            active = batch_id in self._active_batches
        if active or batch.status in _LIVE_BATCH_STATUSES:
            raise BatchBusyError("批量任务仍在运行，结束后再重跑")
        reports = list(
            db.scalars(
                select(Report).where(
                    Report.batch_job_id == batch_id, Report.status.in_(_RETRYABLE_REPORT_STATUSES)
                )
            ).all()
        )
        if not reports:
            return batch, 0
        _ensure_ai_configured()
        failed_n = sum(1 for r in reports if r.status == "failed")
        for rep in reports:
            rep.status = "pending"
            rep.error_message = None
            rep.raw_report = None
            rep.parsed_payload = None
            rep.signal = None
            rep.confidence = None
            rep.market_snapshot = None
            rep.generated_at = utcnow()
        batch.completed_count = max(0, batch.completed_count - len(reports))
        batch.failed_count = max(0, batch.failed_count - failed_n)
        batch.status = "pending"
        batch.stop_requested = False
        batch.current_stock_code = None
        batch.updated_at = utcnow()
        db.commit()
        self.resume_batch(batch_id)
        db.refresh(batch)
        return batch, len(reports)

    def _batch_stop_requested(self, db: Session, report_id: int) -> bool:
        report = db.get(Report, report_id)
        if report is None or report.batch_job_id is None:
            return False
        batch = db.get(BatchJob, report.batch_job_id)
        return bool(batch and batch.stop_requested)

    def _cancel_running_report_for_stop(
        self,
        db: Session,
        report_id: int,
        message: str,
        *,
        batch_progress_lock: threading.Lock | None = None,
    ) -> None:
        """单条报告在 AkShare/AI 间隙收到终止：标为 cancelled，completed_count+1。"""
        report = db.get(Report, report_id)
        if report is None or report.status not in ("pending", "running"):
            return
        report.status = "cancelled"
        report.error_message = message
        report.generated_at = utcnow()
        if report.batch_job_id:

            def _bump() -> None:
                self._bump_batch_counts(db, report.batch_job_id, completed=1)

            self._commit_with_batch_lock(db, batch_progress_lock, _bump)
        else:
            db.commit()

    def _cancel_pending_reports_for_stop(
        self, db: Session, batch_id: int, *, batch_progress_lock: threading.Lock | None = None
    ) -> None:
        """取消仍 pending 的报告并计入 completed_count；不改任务终态、不写快照。"""
        lock = batch_progress_lock if batch_progress_lock is not None else self._batch_progress_lock(batch_id)

        def _do() -> None:
            batch = db.get(BatchJob, batch_id)
            if batch is None:
                return
            n = 0
            for rep in db.scalars(
                select(Report).where(Report.batch_job_id == batch_id, Report.status == "pending")
            ).all():
                rep.status = "cancelled"
                rep.error_message = "批量任务已终止（未开始）"
                rep.generated_at = utcnow()
                n += 1
            if n:
                self._bump_batch_counts(db, batch_id, completed=n)
            else:
                batch.updated_at = utcnow()

        self._commit_with_batch_lock(db, lock, _do)

    def _requeue_orphaned_running_reports(self, db: Session, batch_id: int) -> int:
        """崩溃/重启后仍标 running 的报告改回 pending，否则恢复批量时永远不会再处理。"""
        n = 0
        for rep in db.scalars(
            select(Report).where(Report.batch_job_id == batch_id, Report.status == "running")
        ).all():
            rep.status = "pending"
            n += 1
        if n:
            db.commit()
        return n

    def list_batches(self, db: Session) -> list[BatchJob]:
        stmt = select(BatchJob).options(joinedload(BatchJob.prompt_version)).order_by(BatchJob.created_at.desc())
        return list(db.scalars(stmt).all())

    def get_report(self, db: Session, report_id: int) -> Report | None:
        stmt = (
            select(Report)
            .options(joinedload(Report.stock), joinedload(Report.prompt_version), joinedload(Report.backtests))
            .where(Report.id == report_id)
        )
        return db.scalar(stmt)

    def resume_incomplete_batches(self) -> None:
        with SessionLocal() as db:
            batches = list(db.scalars(select(BatchJob).where(BatchJob.status.in_(["pending", "running", "stopping"]))).all())
            for batch in batches:
                self.resume_batch(batch.id)

    def resume_batch(self, batch_id: int) -> None:
        with self._lock:
            if batch_id in self._active_batches:
                return
            self._active_batches.add(batch_id)
        self._executor.submit(self._run_batch, batch_id)

    def _maintenance_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                with SessionLocal() as db:
                    self.backtest_service.process_pending(db)
                    self.backtest_service.fill_missing_benchmarks(db)
            except Exception:
                logger.exception("定时回测 process_pending 失败")
            self._stop_event.wait(10)

    def _batch_progress_lock(self, batch_id: int) -> threading.Lock:
        with self._batch_progress_locks_guard:
            lk = self._batch_progress_locks.get(batch_id)
            if lk is None:
                lk = threading.Lock()
                self._batch_progress_locks[batch_id] = lk
            return lk

    def _commit_with_batch_lock(self, db: Session, lock: threading.Lock | None, mutate: Callable[[], None]) -> None:
        """批量计数与报告状态必须在同一把锁内提交，避免 SQLite 上 completed_count 丢失更新。"""
        if lock is not None:
            with lock:
                mutate()
                db.commit()
        else:
            mutate()
            db.commit()

    def _bump_batch_counts(
        self,
        db: Session,
        batch_id: int | None,
        *,
        completed: int = 0,
        success: int = 0,
        failed: int = 0,
    ) -> None:
        """锁内 refresh 后再加减，避免 joinedload 身份映射把旧 completed_count 写回去。"""
        if not batch_id:
            return
        batch = db.get(BatchJob, batch_id)
        if batch is None:
            return
        db.refresh(batch)
        if completed:
            batch.completed_count += completed
        if success:
            batch.success_count += success
        if failed:
            batch.failed_count += failed
        batch.updated_at = utcnow()

    def _run_batch(self, batch_id: int) -> None:
        """批量：在 `_executor` 工作线程中循环；每条报告 **串行** `_prepare_report_bundle`
        （AkShare 经 `_no_proxy` 全进程串行 + 约 0.8～1.2s/次）；bundle 就绪后提交到 **全进程共享** 的
        `_ai_executor`（容量由 ``MAX_CONCURRENT_ANALYSIS`` 限定，与单条分析共用）。

        同时处于数据准备阶段的批量个数由 ``MAX_CONCURRENT_BATCH_WORKERS`` 限定（`_executor`）。
        """
        progress_lock = self._batch_progress_lock(batch_id)
        max_ai = max(1, self.settings.max_concurrent_analysis)
        inflight: dict[Future, int] = {}

        def _drain_futures(*, block: bool) -> None:
            if not inflight:
                return
            timeout = None if block else 0.0
            done, _ = wait(list(inflight.keys()), timeout=timeout, return_when=FIRST_COMPLETED)
            for f in done:
                rid = inflight.pop(f, None)
                try:
                    f.result()
                except Exception as exc:
                    logger.exception("批量 AI 任务失败 report=%s", rid)
                    if rid is not None:
                        try:
                            self._persist_report_failure(rid, exc, progress_lock)
                        except Exception:
                            logger.exception("批量 AI 失败后落库仍失败 report=%s", rid)

        try:
            with SessionLocal() as db:
                batch = db.get(BatchJob, batch_id)
                if batch is None:
                    return
                self._requeue_orphaned_running_reports(db, batch_id)
                batch = db.get(BatchJob, batch_id)
                if batch is None:
                    return
                if batch.stop_requested:
                    batch.status = "stopping"
                else:
                    batch.status = "running"
                db.commit()

            stopped = False
            while True:
                _drain_futures(block=False)
                while len(inflight) >= max_ai:
                    _drain_futures(block=True)

                with SessionLocal() as db:
                    batch = db.get(BatchJob, batch_id)
                    if batch is None:
                        return
                    if batch.stop_requested:
                        self._cancel_pending_reports_for_stop(db, batch_id, batch_progress_lock=progress_lock)
                        stopped = True
                        break
                    rid = db.scalar(
                        select(Report.id)
                        .where(Report.batch_job_id == batch_id, Report.status == "pending")
                        .order_by(Report.id.asc())
                        .limit(1)
                    )
                    if rid is None:
                        break
                    rep = db.get(Report, rid)
                    batch.current_stock_code = rep.stock.code if rep and rep.stock else None
                    db.commit()

                try:
                    bundle = self._prepare_report_bundle(rid, progress_lock)
                except Exception as exc:
                    logger.warning("报告 %s 数据准备失败: %s", rid, exc, exc_info=True)
                    self._persist_report_failure(rid, exc, progress_lock)
                    continue

                if bundle is None:
                    continue

                with SessionLocal() as db:
                    if self._batch_stop_requested(db, rid):
                        self._cancel_running_report_for_stop(
                            db,
                            rid,
                            "批量任务已终止（数据就绪，未送 AI）",
                            batch_progress_lock=progress_lock,
                        )
                        continue

                fut = self._ai_executor.submit(self._ai_worker_for_batch, rid, bundle, progress_lock)
                inflight[fut] = rid

            while inflight:
                _drain_futures(block=True)

            with SessionLocal() as db:
                batch = db.get(BatchJob, batch_id)
                if batch is None:
                    return
                if stopped or batch.stop_requested:
                    self._cancel_pending_reports_for_stop(db, batch_id, batch_progress_lock=progress_lock)
                    batch = db.get(BatchJob, batch_id)
                    if batch:
                        batch.status = "stopped"
                        batch.current_stock_code = None
                        batch.updated_at = utcnow()
                        db.commit()
                elif batch.status != "failed":
                    batch.status = "completed"
                    batch.current_stock_code = None
                    batch.updated_at = utcnow()
                    db.commit()
            self._save_batch_snapshot(batch_id)
        finally:
            with self._batch_progress_locks_guard:
                self._batch_progress_locks.pop(batch_id, None)
            with self._lock:
                self._active_batches.discard(batch_id)

    def _create_report(
        self,
        db: Session,
        stock: Stock,
        prompt: PromptVersion,
        analysis_cutoff: datetime | None,
        batch_job: BatchJob | None,
    ) -> Report:
        cutoff = analysis_cutoff or utcnow()
        report = Report(
            stock_id=stock.id,
            prompt_version_id=prompt.id,
            batch_job_id=batch_job.id if batch_job else None,
            status="pending",
            generated_at=utcnow(),
            market_data_cutoff=cutoff,
        )
        db.add(report)
        return report

    def _save_batch_snapshot(self, batch_id: int) -> None:
        """批量任务结束后导出结果 CSV（``data/batch_results``，含 inflight 收尾后的最终状态）。"""
        with SessionLocal() as db:
            reports = list(
                db.scalars(
                    select(Report)
                    .options(
                        defer(Report.raw_report),
                        defer(Report.market_snapshot),
                        joinedload(Report.stock),
                        joinedload(Report.prompt_version),
                        joinedload(Report.backtests),
                    )
                    .where(Report.batch_job_id == batch_id)
                    .order_by(Report.id.asc())
                )
                .unique()
                .all()
            )
            if not reports:
                return

            prompt_version = reports[0].prompt_version.version if reports[0].prompt_version else "unknown"
            out_file = batch_snapshot_csv_path(prompt_version, batch_id)
            body = render_unified_result_csv(
                [batch_result_csv_row(r) for r in reports],
                extra_fieldnames=REPORT_CSV_TAIL_FIELDNAMES,
            )
            out_file.write_text(body, encoding="utf-8")

    def _abort_prepare_due_to_market_data(
        self,
        report_id: int,
        message: str,
        batch_progress_lock: threading.Lock | None,
    ) -> None:
        """AkShare/行情不可用：将报告标为 failed，不进入 InfoFetcher 与 AI。"""
        logger.error("报告 %s 行情阶段中止: %s", report_id, message)
        self._persist_report_failure(report_id, RuntimeError(message), batch_progress_lock)

    def _prepare_report_bundle(
        self, report_id: int, batch_progress_lock: threading.Lock | None = None
    ) -> _ReportAiBundle | None:
        """数据准备（无 DeepSeek）：仅经 ``StockThinkInfoFetcher`` 拉数并生成文本；再由其返回的日线
        调用 ``build_market_context_dict`` 生成附录 JSON。日线与回测共用 ``BacktestService`` 内的 ``MarketDataService``。

        合并后仍写入 ORM 字段 ``market_snapshot``（历史兼容）。若批量终止、报告缺失、或拉数失败则返回 None
        （失败时已标 failed，不会调用 AI）。"""
        with SessionLocal() as db:
            report = db.scalar(
                select(Report)
                .options(joinedload(Report.stock), joinedload(Report.prompt_version), joinedload(Report.batch_job))
                .where(Report.id == report_id)
            )
            if report is None:
                return None
            if self._batch_stop_requested(db, report_id):
                self._cancel_running_report_for_stop(
                    db, report_id, "批量任务已终止", batch_progress_lock=batch_progress_lock
                )
                return None
            claimed = db.execute(
                update(Report)
                .where(Report.id == report_id, Report.status == "pending")
                .values(status="running")
            )
            db.commit()
            if int(claimed.rowcount or 0) != 1:
                return None

        with SessionLocal() as db:
            if self._batch_stop_requested(db, report_id):
                self._cancel_running_report_for_stop(
                    db, report_id, "批量任务已终止", batch_progress_lock=batch_progress_lock
                )
                return None
            report = db.scalar(
                select(Report)
                .options(joinedload(Report.stock), joinedload(Report.prompt_version), joinedload(Report.batch_job))
                .where(Report.id == report_id)
            )
            if report is None:
                return None
            code, name, cutoff = report.stock.code, report.stock.name or "", report.market_data_cutoff

        name_prescreen = prescreen_batch_stock(stock_name=name, pe=None, pb=None)
        if name_prescreen.reject_reason:
            self._persist_report_prescreen_reject(
                report_id, code, name, name_prescreen.reject_reason, batch_progress_lock
            )
            return None

        with SessionLocal() as db:
            if self._batch_stop_requested(db, report_id):
                self._cancel_running_report_for_stop(
                    db, report_id, "批量任务已终止（进入行情拉取前）", batch_progress_lock=batch_progress_lock
                )
                return None

        try:
            # 与回测共用行情服务（及其进程内日线缓存）：历史截止日的自动 30/40/50 回测随后就能命中。
            fetcher = StockThinkInfoFetcher(self.backtest_service.market_service)
            info_processed_text, info_raw_text, sidecar = fetcher.collect_raw_and_processed_text(code, name, cutoff)
        except Exception as exc:
            self._abort_prepare_due_to_market_data(
                report_id,
                f"AkShare/InfoFetcher 拉取数据失败，已中止分析（未调用 AI）。原因: {exc}",
                batch_progress_lock,
            )
            return None

        daily_df = sidecar.get("daily")
        if daily_df is None or getattr(daily_df, "empty", True):
            self._abort_prepare_due_to_market_data(
                report_id,
                "InfoFetcher 返回的日线为空，已中止分析（未调用 AI）。",
                batch_progress_lock,
            )
            return None

        basic_info = sidecar.get("basic_info") if isinstance(sidecar.get("basic_info"), dict) else {}
        market_ctx = build_market_context_dict(
            code,
            name,
            cutoff,
            daily=daily_df,
            basic_info=basic_info,
        )
        pe_val, pb_val = extract_pe_pb(basic_info)
        val_prescreen = prescreen_batch_stock(
            stock_name=name,
            pe=pe_val,
            pb=pb_val,
        )
        if val_prescreen.reject_reason:
            self._persist_report_prescreen_reject(
                report_id,
                code,
                name,
                val_prescreen.reject_reason,
                batch_progress_lock,
                info_raw_text=info_raw_text,
                info_processed_text=info_processed_text,
                market_snapshot_extra=market_ctx,
            )
            return None

        with SessionLocal() as db:
            if self._batch_stop_requested(db, report_id):
                self._cancel_running_report_for_stop(
                    db, report_id, "批量任务已终止（行情文本后）", batch_progress_lock=batch_progress_lock
                )
                return None

        market_io_paths = write_market_io_files(report_id, code, name, info_raw_text, info_processed_text)

        with SessionLocal() as db:
            if self._batch_stop_requested(db, report_id):
                self._cancel_running_report_for_stop(
                    db, report_id, "批量任务已终止（落盘后）", batch_progress_lock=batch_progress_lock
                )
                return None
            report = db.scalar(
                select(Report)
                .options(joinedload(Report.stock), joinedload(Report.prompt_version), joinedload(Report.batch_job))
                .where(Report.id == report_id)
            )
            if report is None:
                return None
            pv = report.prompt_version
            model_name = pv.model_name
            temperature = pv.temperature
            top_p = pv.top_p
            max_tokens = pv.max_tokens
            web_search = pv.web_search
            deep_think = pv.deep_think
            template = pv.template

        prompt_text = substitute_prompt_template_placeholders(
            template, prompt_placeholder_values(code, name, info_processed_text, cutoff)
        )

        return _ReportAiBundle(
            report_id=report_id,
            code=code,
            name=name,
            market_context=market_ctx,
            prompt_text=prompt_text,
            info_raw_text=info_raw_text,
            info_processed_text=info_processed_text,
            market_io_paths=market_io_paths,
            model_name=model_name,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            web_search=web_search,
            deep_think=deep_think,
        )

    def _ai_worker_for_batch(
        self,
        report_id: int,
        bundle: _ReportAiBundle,
        batch_progress_lock: threading.Lock | None,
    ) -> None:
        """批量专用：仅 DeepSeek + 落库（与数据准备线程分离）。"""
        try:
            with SessionLocal() as db:
                if self._batch_stop_requested(db, report_id):
                    self._cancel_running_report_for_stop(
                        db, report_id, "批量任务已终止（送 AI 前）", batch_progress_lock=batch_progress_lock
                    )
                    return
            raw_report = self.ai_provider.generate_report(
                bundle.prompt_text,
                bundle.market_context,
                model_name=bundle.model_name,
                temperature=bundle.temperature,
                top_p=bundle.top_p,
                max_tokens=bundle.max_tokens,
                web_search=bundle.web_search,
                deep_think=bundle.deep_think,
            )
            self._persist_report_success(report_id, bundle, raw_report, batch_progress_lock)
        except Exception as exc:
            logger.exception("报告 %s DeepSeek 或落库失败", report_id)
            self._persist_report_failure(report_id, exc, batch_progress_lock)

    def _persist_report_success(
        self,
        report_id: int,
        bundle: _ReportAiBundle,
        raw_report: str,
        batch_progress_lock: threading.Lock | None,
    ) -> None:
        signal, confidence, payload = parse_signal_payload(raw_report)
        safe_payload = json.loads(json.dumps(payload or {}, ensure_ascii=False, default=str))
        analysis_report_file = write_analysis_result_txt(
            report_id,
            bundle.code,
            bundle.name,
            safe_payload.get("composite_score") if isinstance(safe_payload, dict) else None,
            raw_report or "",
            out_dir=dir_from_market_io_paths(bundle.market_io_paths),
        )
        merged = dict(bundle.market_context or {})
        merged["info_fetcher_processed_text"] = bundle.info_processed_text
        merged["info_fetcher_raw_text"] = bundle.info_raw_text
        merged["market_io_paths"] = bundle.market_io_paths
        merged["analysis_report_file"] = analysis_report_file
        safe_merged = json.loads(json.dumps(merged, ensure_ascii=False, default=str))

        with SessionLocal() as db:
            report = db.scalar(
                select(Report)
                .options(joinedload(Report.stock), joinedload(Report.prompt_version), joinedload(Report.batch_job))
                .where(Report.id == report_id)
            )
            if report is None:
                return
            if report.status in ("completed", "cancelled"):
                return
            report.raw_report = raw_report
            report.signal = signal
            report.confidence = confidence
            report.parsed_payload = safe_payload
            report.market_snapshot = safe_merged
            report.generated_at = utcnow()
            report.status = "completed"
            report.error_message = None
            self.backtest_service.ensure_default_backtests(db, report)

            def _finish() -> None:
                self._bump_batch_counts(db, report.batch_job_id, completed=1, success=1)

            self._commit_with_batch_lock(db, batch_progress_lock, _finish)

    def _persist_report_prescreen_reject(
        self,
        report_id: int,
        code: str,
        name: str,
        reason: str,
        batch_progress_lock: threading.Lock | None,
        *,
        info_raw_text: str = "",
        info_processed_text: str = "",
        market_snapshot_extra: dict | None = None,
    ) -> None:
        """初筛未通过：未调用模型。0 分对应卖出档，不假装「持有」。不创建默认回测。"""
        note_payload = {
            "signal": "卖出",
            "confidence": 0.0,
            "composite_score": 0,
            "note": reason,
            "prescreen_skip": True,
        }
        note_json = json.dumps(note_payload, ensure_ascii=False)
        raw_report = f"""## 初筛结论（未调用 AI）

{reason}

```json
{note_json}
```
"""
        raw_txt = info_raw_text or "（初筛：未拉取完整原始数据）\n"
        proc_txt = info_processed_text or "（初筛：未拉取完整处理后数据）\n"
        market_io_paths = write_market_io_files(report_id, code, name, raw_txt, proc_txt)
        analysis_report_file = write_analysis_result_txt(
            report_id,
            code,
            name,
            0,
            raw_report,
            out_dir=dir_from_market_io_paths(market_io_paths),
        )

        merged = dict(market_snapshot_extra or {})
        merged.setdefault("stock_code", code)
        merged.setdefault("stock_name", name)
        merged["prescreen_skip"] = True
        merged["prescreen_reason"] = reason
        merged["info_fetcher_processed_text"] = proc_txt
        merged["info_fetcher_raw_text"] = raw_txt
        merged["market_io_paths"] = market_io_paths
        merged["analysis_report_file"] = analysis_report_file
        safe_merged = json.loads(json.dumps(merged, ensure_ascii=False, default=str))

        with SessionLocal() as db:
            report = db.scalar(
                select(Report)
                .options(joinedload(Report.stock), joinedload(Report.prompt_version), joinedload(Report.batch_job))
                .where(Report.id == report_id)
            )
            if report is None:
                return
            if report.status in ("completed", "cancelled"):
                return
            report.raw_report = raw_report
            report.signal = "卖出"
            report.confidence = 0.0
            report.parsed_payload = note_payload
            report.market_snapshot = safe_merged
            report.generated_at = utcnow()
            report.status = "completed"
            report.error_message = None
            report.user_note = reason if len(reason) <= 2000 else reason[:1997] + "..."

            def _finish() -> None:
                self._bump_batch_counts(db, report.batch_job_id, completed=1, success=1)

            self._commit_with_batch_lock(db, batch_progress_lock, _finish)

    def _persist_report_failure(
        self,
        report_id: int,
        exc: BaseException,
        batch_progress_lock: threading.Lock | None,
    ) -> None:
        with SessionLocal() as db:
            report = db.get(Report, report_id)
            if report is None:
                return
            if report.status in ("completed", "cancelled"):
                return
            report.status = "failed"
            report.error_message = str(exc)

            def _finish() -> None:
                self._bump_batch_counts(db, report.batch_job_id, completed=1, failed=1)

            self._commit_with_batch_lock(db, batch_progress_lock, _finish)
