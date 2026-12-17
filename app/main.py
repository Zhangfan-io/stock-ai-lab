from __future__ import annotations

import logging
import re
import socket
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path

socket.setdefaulttimeout(8)  # AkShare SSL 挂死时最多等 8 秒

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, defer, joinedload

from app.branding import DISCLAIMER
from app.config import get_settings
from app.database import SessionLocal, get_db, init_schema
from app.models import BatchJob as BatchJobModel
from app.models import PromptVersion as PromptVersionModel
from app.models import Report as ReportModel
from app.models import Stock as StockModel
from app.models import StockList as StockListModel
from app.models import StockListItem
from app.schemas import (
    BatchAnalyzeRequest,
    FilterListRequest,
    ManualBacktestRequest,
    PromptVersionCreate,
    ReportIdsPayload,
    ReportNotePatch,
    StockIdsPayload,
    StockImportText,
    StockListCreate,
    StockListUpdate,
)
from app.services.ai_provider import AIProvider, skip_ai_api_enabled
from app.services.analysis_service import AnalysisService, BatchBusyError, ai_configured
from app.services.backtest_service import BacktestService
from app.services.csv_backtest import (
    csv_job_init,
    csv_job_request_cancel,
    csv_job_snapshot,
    resolve_csv_portfolio_line_items,
    run_csv_backtest_job,
)
from app.services.market_service import MarketDataService
from app.services.prompt_service import PromptService
from app.services.prompt_stats import scorecard_from_reports
from app.services.report_export import batch_result_csv_row, batch_results_dir, render_unified_result_csv, REPORT_CSV_TAIL_FIELDNAMES
from app.services.stock_service import StockService
from app.utils import (
    PROMPT_PLACEHOLDERS,
    is_signal_score_mismatch,
    report_calendar_days_to_utc_naive_range,
    template_warnings,
)


logger = logging.getLogger(__name__)
settings = get_settings()
# 模板/静态文件按本文件定位：从别的目录启动 uvicorn 也能找到
APP_DIR = Path(__file__).resolve().parent
# 与前端 `app/static/app.js` 中 `REPORTS_LIST_LIMIT_MAX` 对齐；过小会导致列表/回测拉全量报告时 422
REPORTS_LIST_QUERY_MAX = 1_000_000
_BATCH_RESULT_CSV_NAME_RE = re.compile(r"^[\w\-\.]+\.csv$")
templates = Jinja2Templates(directory=APP_DIR / "templates")
prompt_service = PromptService()
stock_service = StockService()
market_service = MarketDataService()
backtest_service = BacktestService(market_service)
analysis_service = AnalysisService(AIProvider(), backtest_service)


@asynccontextmanager
async def lifespan(_: FastAPI):
    added = init_schema()
    if added:
        logger.info("旧库补列：%s", "、".join(added))
    with SessionLocal() as db:
        prompt_service.ensure_default_prompt(db)
    analysis_service.start()
    yield
    analysis_service.stop()


app = FastAPI(
    title=settings.app_name,
    description=(
        f"{settings.app_name} — AI 股票分析提示词回测与股票筛选系统。\n\n"
        f"Author: {settings.app_author}  \n"
        f"Repository: {settings.app_repo_url}  \n"
        f"{DISCLAIMER}"
    ),
    version="1.0.0",
    contact={"name": settings.app_author, "url": settings.app_repo_url},
    license_info={
        "name": "MIT",
        "url": f"{settings.app_repo_url}/blob/main/LICENSE",
    },
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


def prompt_to_dict(prompt, report_count: int = 0) -> dict:
    return {
        "id": prompt.id,
        "version": prompt.version,
        "name": prompt.name,
        "template": prompt.template,
        "model_name": prompt.model_name,
        "temperature": prompt.temperature,
        "top_p": prompt.top_p,
        "max_tokens": prompt.max_tokens,
        "web_search": prompt.web_search,
        "deep_think": prompt.deep_think,
        "status": prompt.status,
        "is_active": prompt.is_active,
        # >0 时模板与模型参数锁定（见 PromptService.LOCKED_FIELDS）
        "report_count": report_count,
        "template_warnings": template_warnings(prompt.template),
        "created_at": prompt.created_at.isoformat(sep=" "),
        "updated_at": prompt.updated_at.isoformat(sep=" "),
    }


def stock_brief(s) -> dict:
    return {"id": s.id, "code": s.code, "name": s.name, "market": s.market, "industry": s.industry}


def stock_list_to_dict(item) -> dict:
    stocks = []
    for link in item.items:
        st = getattr(link, "stock", None)
        if st is None:
            continue
        stocks.append({"id": st.id, "code": st.code, "name": st.name})
    return {
        "id": item.id,
        "name": item.name,
        "description": item.description,
        "source": item.source,
        "created_at": item.created_at.isoformat(sep=" ") if item.created_at else None,
        "updated_at": item.updated_at.isoformat(sep=" ") if item.updated_at else None,
        "stocks": stocks,
    }


def report_to_dict(report, *, for_list: bool = False):
    """序列化报告。``for_list=True`` 时省略大字段，供列表接口批量返回。"""
    composite_score = None
    payload = report.parsed_payload if isinstance(report.parsed_payload, dict) else None
    if payload:
        composite_score = payload.get("composite_score")
    mismatch = is_signal_score_mismatch(report.signal, composite_score, payload=payload)
    return {
        "id": report.id,
        "stock_id": report.stock_id,
        "stock_code": report.stock.code,
        "stock_name": report.stock.name,
        "prompt_version_id": report.prompt_version_id,
        "prompt_version": report.prompt_version.version,
        "batch_job_id": report.batch_job_id,
        "status": report.status,
        "signal": report.signal,
        "confidence": report.confidence,
        "composite_score": composite_score,
        "signal_score_mismatch": mismatch,
        "raw_report": None if for_list else report.raw_report,
        "market_snapshot": None if for_list else report.market_snapshot,
        "user_note": report.user_note,
        "error_message": report.error_message,
        "generated_at": report.generated_at.isoformat(sep=" "),
        "market_data_cutoff": report.market_data_cutoff.isoformat(sep=" "),
        "buy_trade_date": report.buy_trade_date.isoformat() if report.buy_trade_date else None,
        "buy_price": report.buy_price,
        "backtests": [
            {
                "id": item.id,
                "holding_period_type": item.holding_period_type,
                "holding_period_value": item.holding_period_value,
                "status": item.status,
                "exit_trade_date": item.exit_trade_date.isoformat() if item.exit_trade_date else None,
                "return_pct": item.return_pct,
                "benchmark_return_pct": item.benchmark_return_pct,
                "buy_trade_date": item.buy_trade_date.isoformat() if item.buy_trade_date else None,
                "buy_price": item.buy_price,
            }
            for item in sorted(report.backtests, key=lambda x: (x.holding_period_type, x.holding_period_value))
        ],
    }


def batch_to_dict(batch):
    return {
        "id": batch.id,
        "prompt_version_id": batch.prompt_version_id,
        "prompt_version": batch.prompt_version.version if getattr(batch, "prompt_version", None) else str(batch.prompt_version_id),
        "status": batch.status,
        "total_count": batch.total_count,
        "completed_count": batch.completed_count,
        "success_count": batch.success_count,
        "failed_count": batch.failed_count,
        "stop_requested": batch.stop_requested,
        "current_stock_code": batch.current_stock_code,
        "analysis_cutoff": batch.analysis_cutoff.isoformat(sep=" ") if batch.analysis_cutoff else None,
        "created_at": batch.created_at.isoformat(sep=" "),
        "updated_at": batch.updated_at.isoformat(sep=" "),
    }


# 列表 / CSV / 成绩单只用摘要字段：不加载 AI 全文与行情归档（单条可达几十 KB），关联一次 JOIN 带出。
_REPORT_LIST_OPTIONS = (
    defer(ReportModel.raw_report),
    defer(ReportModel.market_snapshot),
    joinedload(ReportModel.stock),
    joinedload(ReportModel.prompt_version),
    joinedload(ReportModel.backtests),
)
# 批量还在处理的报告：删掉会让批次计数永远凑不齐 total。
_BUSY_REPORT_STATUSES = ("pending", "running")


def _http_error(exc: ValueError, *, not_found_marker: str = "不存在") -> HTTPException:
    """服务层的 ValueError → HTTP：文案含「不存在」给 404，其余 400。"""
    message = str(exc)
    return HTTPException(status_code=404 if not_found_marker in message else 400, detail=message)


def _generated_at_window(generated_from: date | None, generated_to: date | None) -> list:
    """报告生成日起止（上海自然日，含首尾）→ SQL 条件；起晚于止给 400。"""
    if generated_from is not None and generated_to is not None and generated_from > generated_to:
        raise HTTPException(status_code=400, detail="generated_from 不能晚于 generated_to")
    if generated_from is None and generated_to is None:
        return []
    lo, hi = report_calendar_days_to_utc_naive_range(generated_from, generated_to)
    conds = []
    if lo is not None:
        conds.append(ReportModel.generated_at >= lo)
    if hi is not None:
        conds.append(ReportModel.generated_at < hi)
    return conds


def _reports_for_csv(db: Session, *conds) -> list:
    """统一清单 CSV 只用列表字段：不加载 raw_report / market_snapshot 大字段。"""
    stmt = select(ReportModel).options(*_REPORT_LIST_OPTIONS).where(*conds).order_by(ReportModel.id.asc())
    return list(db.scalars(stmt).unique().all())


def _safe_batch_result_csv_path(filename: str):
    if not _BATCH_RESULT_CSV_NAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    file_path = batch_results_dir() / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="结果文件不存在")
    return file_path


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "app_name": settings.app_name,
            "app_author": settings.app_author,
            "app_repo_url": settings.app_repo_url,
        },
    )


@app.get("/api/app-settings")
def app_settings():
    """前端运行时配置（与 .env 一致；不暴露密钥）。"""
    return {
        "max_batch_analyze_stocks": settings.max_batch_analyze_stocks,
        # 前端据此在顶栏提示「未配置密钥」，不必等点了批量分析才报错
        "ai_configured": ai_configured(),
        "skip_ai_api": skip_ai_api_enabled(),
        "prompt_placeholders": PROMPT_PLACEHOLDERS,
    }


@app.get("/api/prompts")
def list_prompts(db: Session = Depends(get_db)):
    counts = prompt_service.report_counts(db)
    return [prompt_to_dict(prompt, counts.get(prompt.id, 0)) for prompt in prompt_service.list_prompts(db)]


@app.get("/api/prompt-scorecard")
def get_prompt_scorecard(
    generated_from: date | None = Query(default=None, description="报告生成日期起（含当日，上海自然日）"),
    generated_to: date | None = Query(default=None, description="报告生成日期止（含当日）"),
    list_id: int | None = Query(default=None, description="只统计该清单内的股票"),
    batch_id: list[int] = Query(default=[], description="只统计这些批量任务的报告（可重复，最多 8 个）"),
    ref_prompt_id: int | None = Query(default=None, description="相对对照的提示词 id；缺省则用启用版"),
    db: Session = Depends(get_db),
):
    """各提示词：完成报告数、买入占比、自动 30 交易日收益（相对基准）。可按报告日起止、清单、批次收窄。"""
    conds = [ReportModel.status.in_(("completed", "failed")), *_generated_at_window(generated_from, generated_to)]
    if list_id is not None:
        stock_list = db.get(StockListModel, list_id)
        if stock_list is None:
            raise HTTPException(status_code=404, detail="清单不存在")
        stock_ids = list(
            db.scalars(select(StockListItem.stock_id).where(StockListItem.stock_list_id == list_id)).all()
        )
        if not stock_ids:
            return []
        conds.append(ReportModel.stock_id.in_(stock_ids))
    if batch_id:
        ids = list(dict.fromkeys(int(x) for x in batch_id))[:8]
        conds.append(ReportModel.batch_job_id.in_(ids))
    if ref_prompt_id is not None:
        if db.get(PromptVersionModel, ref_prompt_id) is None:
            raise HTTPException(status_code=404, detail="对照提示词不存在")
    stmt = select(ReportModel).options(*_REPORT_LIST_OPTIONS).where(and_(*conds))
    reports = list(db.scalars(stmt).unique().all())
    return scorecard_from_reports(reports, ref_prompt_id=ref_prompt_id)


@app.post("/api/prompts")
def create_prompt(payload: PromptVersionCreate, db: Session = Depends(get_db)):
    try:
        prompt = prompt_service.create_prompt(db, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return prompt_to_dict(prompt)


@app.put("/api/prompts/{prompt_id}")
def update_prompt(prompt_id: int, payload: PromptVersionCreate, db: Session = Depends(get_db)):
    try:
        prompt = prompt_service.update_prompt(db, prompt_id, payload)
    except ValueError as exc:
        raise _http_error(exc) from exc
    return prompt_to_dict(prompt, prompt_service.report_count(db, prompt.id))


@app.post("/api/prompts/{prompt_id}/archive")
def archive_prompt(prompt_id: int, db: Session = Depends(get_db)):
    try:
        prompt = prompt_service.archive_prompt(db, prompt_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return prompt_to_dict(prompt, prompt_service.report_count(db, prompt.id))


@app.delete("/api/prompts/{prompt_id}")
def delete_prompt(prompt_id: int, db: Session = Depends(get_db)):
    try:
        prompt_service.delete_prompt(db, prompt_id)
    except ValueError as exc:
        raise _http_error(exc) from exc
    return {"ok": True}


@app.get("/api/stocks")
def list_stocks(search: str | None = None, db: Session = Depends(get_db)):
    """股票池；每只附最近一份已完成报告的摘要（信号 / 评分 / 时间 / 自动 30 日收益），供清单页一眼看出分析状况。"""
    stocks = stock_service.list_stocks(db, search)
    latest = _latest_completed_report_by_stock(db, [s.id for s in stocks])
    return [{**stock_brief(s), "latest_report": latest.get(s.id)} for s in stocks]


def _latest_completed_report_by_stock(db: Session, stock_ids: list[int]) -> dict[int, dict]:
    if not stock_ids:
        return {}
    stmt = (
        select(ReportModel)
        .options(*_REPORT_LIST_OPTIONS)
        .where(ReportModel.status == "completed", ReportModel.stock_id.in_(stock_ids))
        .order_by(ReportModel.generated_at.desc(), ReportModel.id.desc())
    )
    out: dict[int, dict] = {}
    for r in db.scalars(stmt).unique():
        if r.stock_id in out:
            continue
        payload = r.parsed_payload if isinstance(r.parsed_payload, dict) else {}
        ret30 = next(
            (
                bt.return_pct
                for bt in r.backtests
                if bt.holding_period_type == "trading" and bt.holding_period_value == 30 and bt.status == "completed"
            ),
            None,
        )
        out[r.stock_id] = {
            "id": r.id,
            "signal": r.signal,
            "composite_score": payload.get("composite_score"),
            "prompt_version": r.prompt_version.version if r.prompt_version else None,
            "generated_at": r.generated_at.isoformat(sep=" ") if r.generated_at else None,
            "return_30d_pct": ret30,
        }
    return out


@app.post("/api/stocks/import-text")
def import_stocks_text(payload: StockImportText, db: Session = Depends(get_db)):
    try:
        return stock_service.import_from_text(
            db,
            payload.content,
            payload.list_name,
            payload.description,
            list_id=payload.list_id,
            append_to_list=payload.append_to_list,
        )
    except ValueError as exc:
        raise _http_error(exc) from exc


@app.post("/api/stocks/import-file")
async def import_stocks_file(
    file: UploadFile = File(...),
    list_name: str | None = Form(default=None),
    list_id: int | None = Form(default=None),
    db: Session = Depends(get_db),
):
    content = await file.read()
    try:
        return stock_service.import_from_file(
            db,
            file.filename or "stocks.csv",
            content,
            list_name,
            list_id=list_id,
            append_to_list=bool(list_id) and not list_name,
        )
    except ValueError as exc:
        raise _http_error(exc) from exc


@app.get("/api/stock-lists")
def list_stock_lists(db: Session = Depends(get_db)):
    return [stock_list_to_dict(item) for item in stock_service.list_lists(db)]


@app.post("/api/stock-lists")
def create_stock_list(payload: StockListCreate, db: Session = Depends(get_db)):
    try:
        created = stock_service.create_list(db, payload.name, payload.stock_ids, payload.description, payload.source)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    loaded = db.scalars(
        select(StockListModel)
        .options(joinedload(StockListModel.items).joinedload(StockListItem.stock))
        .where(StockListModel.id == created.id)
    ).unique().one_or_none()
    return stock_list_to_dict(loaded or created)


@app.patch("/api/stock-lists/{list_id}")
def update_stock_list(list_id: int, payload: StockListUpdate, db: Session = Depends(get_db)):
    """改清单名称 / 描述。"""
    try:
        stock_service.update_list(db, list_id, name=payload.name, description=payload.description)
    except ValueError as exc:
        raise _http_error(exc) from exc
    loaded = db.scalars(
        select(StockListModel)
        .options(joinedload(StockListModel.items).joinedload(StockListItem.stock))
        .where(StockListModel.id == list_id)
    ).unique().one()
    return stock_list_to_dict(loaded)


@app.get("/api/stock-lists/{stock_list_id}/export")
def export_stock_list(stock_list_id: int, db: Session = Depends(get_db)):
    try:
        return PlainTextResponse(stock_service.export_list_csv(db, stock_list_id), media_type="text/csv")
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/stock-lists/filter-from-reports")
def filter_stock_list(payload: FilterListRequest, db: Session = Depends(get_db)):
    report_ids: list[int] | None = None
    extra_stock_ids: list[int] = []
    if payload.result_filename:
        file_path = _safe_batch_result_csv_path(payload.result_filename)
        csv_text = file_path.read_text(encoding="utf-8-sig")
        items, _ = resolve_csv_portfolio_line_items(db, csv_text)
        report_ids = []
        extra_codes: list[str] = []
        for item in items:
            if item.get("kind") == "report" and item.get("report_id") is not None:
                report_ids.append(int(item["report_id"]))
            elif item.get("kind") == "stock" and item.get("stock_code"):
                csv_sig = (item.get("signal") or "").strip()
                if payload.signal and csv_sig and csv_sig != payload.signal:
                    continue
                extra_codes.append(str(item["stock_code"]))
        extra_stock_ids = []
        if extra_codes:
            found = list(db.scalars(select(StockModel).where(StockModel.code.in_(extra_codes))).all())
            by_code = {s.code: s.id for s in found}
            extra_stock_ids = [by_code[c] for c in extra_codes if c in by_code]
        if not report_ids and not extra_stock_ids:
            raise HTTPException(status_code=400, detail="该结果文件未解析到 report_id 或可映射的股票代码")

    try:
        stock_list = stock_service.filter_from_reports(
            db,
            name=payload.name,
            signal=payload.signal,
            min_confidence=payload.min_confidence,
            min_score=payload.min_score,
            prompt_version_id=payload.prompt_version_id,
            report_ids=report_ids,
            extra_stock_ids=extra_stock_ids or None,
            restrict_to_ids=bool(payload.result_filename),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.refresh(stock_list)
    return {
        "id": stock_list.id,
        "name": stock_list.name,
        "stock_count": len(stock_list.items),
        "result_filename": payload.result_filename,
    }


@app.post("/api/analyze/batch")
def analyze_batch(payload: BatchAnalyzeRequest, db: Session = Depends(get_db)):
    unique_ids = list(payload.stock_ids)
    try:
        batch, missing_stock_ids = analysis_service.create_batch(
            db, payload.prompt_version_id, unique_ids, payload.analysis_cutoff
        )
    except ValueError as exc:
        # 「没有可分析的股票：…均不存在」是请求本身无效（400），只有提示词版本不存在才是 404
        raise _http_error(exc, not_found_marker="提示词版本不存在") from exc
    out = batch_to_dict(batch)
    if missing_stock_ids:
        out["missing_stock_ids"] = missing_stock_ids
        out["batch_hint"] = (
            "以下 stock_id 在数据库中不存在（不是「未加入某个自选列表」），已跳过、未为其生成分析记录："
            + ", ".join(str(x) for x in missing_stock_ids)
        )
    return out


@app.post("/api/batches/{batch_id}/stop")
def stop_batch(batch_id: int, db: Session = Depends(get_db)):
    try:
        batch = analysis_service.stop_batch(db, batch_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return batch_to_dict(batch)


@app.post("/api/batches/{batch_id}/retry")
def retry_batch(batch_id: int, db: Session = Depends(get_db)):
    """已结束批量里失败 / 已取消的报告按原提示词、原截止日重跑。"""
    try:
        batch, requeued = analysis_service.retry_unfinished(db, batch_id)
    except BatchBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        status_code = 404 if "不存在" in str(exc) else 400
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    return {**batch_to_dict(batch), "requeued": requeued}


@app.get("/api/batches")
def list_batches(db: Session = Depends(get_db)):
    return [batch_to_dict(item) for item in analysis_service.list_batches(db)]


@app.get("/api/batches/{batch_id}/reports")
def list_batch_reports(batch_id: int, db: Session = Depends(get_db)):
    batch = db.get(BatchJobModel, batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="批量任务不存在")
    reports = _reports_for_csv(db, ReportModel.batch_job_id == batch_id)
    return [report_to_dict(r, for_list=True) for r in reports]


@app.get("/api/batches/{batch_id}/snapshot-csv")
def export_batch_snapshot_csv(batch_id: int, db: Session = Depends(get_db)):
    reports = _reports_for_csv(db, ReportModel.batch_job_id == batch_id)
    if not reports:
        raise HTTPException(status_code=404, detail="该批量任务暂无报告")

    prompt_version = reports[0].prompt_version.version if reports[0].prompt_version else "unknown"
    ts = reports[0].generated_at.strftime("%Y%m%d") if reports[0].generated_at else "unknown"
    filename = f"results_{prompt_version}_{ts}_batch{batch_id}.csv"

    body = render_unified_result_csv(
        [batch_result_csv_row(r) for r in reports],
        extra_fieldnames=REPORT_CSV_TAIL_FIELDNAMES,
    )
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Generator": f"{settings.app_name} ({settings.app_repo_url})",
        "X-Author": settings.app_author,
    }
    return PlainTextResponse(body, media_type="text/csv; charset=utf-8", headers=headers)


@app.get("/api/reports")
def list_reports(
    limit: int = Query(
        default=200,
        ge=1,
        le=REPORTS_LIST_QUERY_MAX,
        description="单次最多返回条数（本地库可设大以取尽筛选结果）",
    ),
    signal: str | None = Query(default=None),
    min_score: float | None = Query(default=None),
    max_score: float | None = Query(default=None),
    prompt_version_id: int | None = Query(default=None),
    batch_id: int | None = Query(default=None, description="只看某个批量任务的报告"),
    stock_search: str | None = Query(default=None),
    status: str | None = Query(default=None),
    generated_from: date | None = Query(default=None, description="报告生成日期起（含当日）"),
    generated_to: date | None = Query(default=None, description="报告生成日期止（含当日）"),
    db: Session = Depends(get_db),
):
    q = (
        select(ReportModel)
        .join(ReportModel.stock)
        .options(*_REPORT_LIST_OPTIONS)
        .order_by(ReportModel.generated_at.desc())
    )
    conds = _generated_at_window(generated_from, generated_to)
    if signal:
        conds.append(ReportModel.signal == signal)
    if status:
        conds.append(ReportModel.status == status)
    if prompt_version_id:
        conds.append(ReportModel.prompt_version_id == prompt_version_id)
    if batch_id is not None:
        conds.append(ReportModel.batch_job_id == batch_id)
    if stock_search:
        conds.append(or_(StockModel.code.contains(stock_search), StockModel.name.contains(stock_search)))
    if conds:
        q = q.where(and_(*conds))
    if min_score is not None or max_score is not None:
        score_expr = ReportModel.parsed_payload["composite_score"].as_float()
        score_conds = []
        if min_score is not None:
            score_conds.append(score_expr >= min_score)
        if max_score is not None:
            score_conds.append(score_expr <= max_score)
        q = q.where(and_(*score_conds))
    reports = list(db.scalars(q.limit(limit)).unique().all())
    return [report_to_dict(item, for_list=True) for item in reports]


@app.get("/api/reports/{report_id}")
def get_report(report_id: int, db: Session = Depends(get_db)):
    report = analysis_service.get_report(db, report_id)
    if report is None:
        raise HTTPException(status_code=404, detail="报告不存在")
    return report_to_dict(report)


@app.patch("/api/reports/{report_id}")
def patch_report(report_id: int, payload: ReportNotePatch, db: Session = Depends(get_db)):
    report = db.get(ReportModel, report_id)
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    if "user_note" in payload.model_fields_set:
        report.user_note = payload.user_note
    db.commit()
    detailed = analysis_service.get_report(db, report_id)
    return report_to_dict(detailed)


@app.delete("/api/reports/{report_id}")
def delete_report(report_id: int, db: Session = Depends(get_db)):
    report = db.get(ReportModel, report_id)
    if not report:
        raise HTTPException(status_code=404, detail="报告不存在")
    if report.status in _BUSY_REPORT_STATUSES:
        raise HTTPException(status_code=409, detail="报告还在批量任务里排队/分析中，先停止批量或等它结束再删")
    db.delete(report)
    db.commit()
    return {"ok": True}


@app.post("/api/reports/bulk-delete")
def bulk_delete_reports(payload: ReportIdsPayload, db: Session = Depends(get_db)):
    """一次删多条报告（连带其回测）；不存在的 id 忽略，排队/分析中的跳过并计入 ``skipped_busy``。"""
    ids = list(dict.fromkeys(payload.report_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="report_ids 不能为空")
    reports = list(db.scalars(select(ReportModel).where(ReportModel.id.in_(ids))).all())
    deletable = [r for r in reports if r.status not in _BUSY_REPORT_STATUSES]
    for report in deletable:
        db.delete(report)
    db.commit()
    return {
        "deleted": len(deletable),
        "deleted_ids": [r.id for r in deletable],
        "skipped_busy": len(reports) - len(deletable),
    }


@app.post("/api/backtests/run")
def run_manual_backtest(payload: ManualBacktestRequest, db: Session = Depends(get_db)):
    if payload.holding_period_type == "fixed" and payload.exit_trade_date is None:
        raise HTTPException(status_code=400, detail="holding_period_type=fixed 时必须提供 exit_trade_date")

    if db.get(ReportModel, payload.report_id) is None:
        raise HTTPException(status_code=404, detail="报告不存在")
    benchmark_code = payload.benchmark_code or backtest_service.DEFAULT_BENCHMARK_CODE
    standard = backtest_service.is_standard_run(
        buy_trade_date=payload.buy_trade_date,
        exit_trade_date=payload.exit_trade_date,
        benchmark_code=benchmark_code,
    )
    # 与自动 30/40/50 撞行且参数不同口径时，算一份临时结果返回，不覆盖成绩单用的那一行
    backtest = backtest_service.backtest_slot(
        db, payload.report_id, payload.holding_period_type, payload.holding_period_value, standard=standard
    )
    db.commit()
    backtest = backtest_service.run_backtest(
        db,
        backtest,
        benchmark_code=benchmark_code,
        buy_trade_date=payload.buy_trade_date,
        exit_trade_date=payload.exit_trade_date,
    )
    return {
        "id": backtest.id,
        "persisted": backtest.id is not None,
        "status": backtest.status,
        "error": backtest.error_message,
        "buy_trade_date": backtest.buy_trade_date.isoformat() if backtest.buy_trade_date else None,
        "return_pct": backtest.return_pct,
        "benchmark_return_pct": backtest.benchmark_return_pct,
        "exit_trade_date": backtest.exit_trade_date.isoformat() if backtest.exit_trade_date else None,
    }


@app.delete("/api/stocks/{stock_id}")
def delete_stock(stock_id: int, db: Session = Depends(get_db)):
    stock = db.get(StockModel, stock_id)
    if not stock:
        raise HTTPException(status_code=404, detail="股票不存在")
    reports = list(db.scalars(select(ReportModel).where(ReportModel.stock_id == stock_id)).all())
    if any(r.status in _BUSY_REPORT_STATUSES for r in reports):
        raise HTTPException(status_code=409, detail=f"{stock.code} 还有报告在批量任务里排队/分析中，结束后再删")
    for report in reports:
        db.delete(report)
    item_stmt = select(StockListItem).where(StockListItem.stock_id == stock_id)
    for item in db.scalars(item_stmt).all():
        db.delete(item)
    db.delete(stock)
    db.commit()
    return {"ok": True}


@app.delete("/api/stock-lists/{list_id}")
def delete_stock_list(list_id: int, db: Session = Depends(get_db)):
    sl = db.get(StockListModel, list_id)
    if not sl:
        raise HTTPException(status_code=404, detail="列表不存在")
    db.delete(sl)
    db.commit()
    return {"ok": True}


@app.post("/api/stock-lists/{list_id}/stocks")
def add_stocks_to_list(list_id: int, payload: StockIdsPayload, db: Session = Depends(get_db)):
    try:
        added = stock_service.add_stocks_to_list(db, list_id, payload.stock_ids)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    db.commit()
    return {"added": added}


@app.delete("/api/stock-lists/{list_id}/stocks/{stock_id}")
def remove_stock_from_list(list_id: int, stock_id: int, db: Session = Depends(get_db)):
    item = db.scalar(
        select(StockListItem).where(
            StockListItem.stock_list_id == list_id,
            StockListItem.stock_id == stock_id,
        )
    )
    if not item:
        raise HTTPException(status_code=404, detail="不在该列表中")
    db.delete(item)
    db.commit()
    return {"ok": True}


@app.post("/api/backtests/run-csv/async")
def run_csv_backtests_async(payload: dict, background_tasks: BackgroundTasks):
    job_id = csv_job_init()
    background_tasks.add_task(run_csv_backtest_job, job_id, dict(payload), backtest_service)
    return {"job_id": job_id}


@app.get("/api/backtests/run-csv/jobs/{job_id}")
def get_csv_backtest_job(job_id: str):
    row = csv_job_snapshot(job_id)
    if not row:
        raise HTTPException(status_code=404, detail="任务不存在")
    out: dict = {
        "status": row["status"],
        "processed_count": row["processed_count"],
        "total_count": row["total_count"],
        "current_stock_code": row["current_stock_code"],
        "current_stock_name": row["current_stock_name"],
        "phase": row["phase"],
    }
    if row["status"] in ("completed", "stopped") and row.get("result") is not None:
        out["result"] = row["result"]
    if row["status"] == "failed" and row.get("error"):
        out["error"] = row["error"]
    if row["status"] == "stopped" and row.get("error"):
        out["error"] = row["error"]
    return out


@app.delete("/api/backtests/run-csv/jobs/{job_id}")
def cancel_csv_backtest_job(job_id: str):
    if not csv_job_request_cancel(job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@app.get("/api/files/batch-results")
def list_batch_result_files():
    out_dir = batch_results_dir()
    files = sorted(out_dir.glob("results_*.csv"), key=lambda f: f.stat().st_mtime, reverse=True)
    return [
        {
            "filename": f.name,
            "size_kb": round(f.stat().st_size / 1024, 1),
            "modified": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        for f in files[:100]
    ]


@app.get("/api/files/batch-results/{filename}")
def get_batch_result_file_content(filename: str):
    file_path = _safe_batch_result_csv_path(filename)
    return Response(
        content=file_path.read_text(encoding="utf-8-sig"),
        media_type="text/plain; charset=utf-8",
    )


@app.post("/api/reports/export-csv")
def export_reports_csv(payload: ReportIdsPayload, db: Session = Depends(get_db)):
    """导出与批量结果一致的清单 CSV（不含 raw_report 正文），行序与请求 id 顺序一致。"""
    report_ids = list(dict.fromkeys(payload.report_ids))
    if not report_ids:
        raise HTTPException(status_code=400, detail="report_ids 不能为空")
    by_id = {r.id: r for r in _reports_for_csv(db, ReportModel.id.in_(report_ids))}
    reports = [by_id[rid] for rid in report_ids if rid in by_id]
    if not reports:
        raise HTTPException(status_code=400, detail="未找到有效报告")
    body = render_unified_result_csv(
        [batch_result_csv_row(r) for r in reports],
        extra_fieldnames=REPORT_CSV_TAIL_FIELDNAMES,
    )
    return PlainTextResponse(body, media_type="text/csv; charset=utf-8")
