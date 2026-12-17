"""
批量分析：终止(stop)、重跑未完成(retry) 的单元测试。

设计意图简述（与实现对读）：
- 并行：全局 `_executor` 调度各 `_run_batch`（容量 MAX_CONCURRENT_BATCH_WORKERS）；共享 `_ai_executor` 跑 DeepSeek（容量 MAX_CONCURRENT_ANALYSIS）；同一 batch 内 Info 串行准备。
- 数据流：InfoFetcher（含日线）→ build_market_context_dict → 写 raw/processed txt → 拼模板 → AI → raw_report + market_snapshot 入库 + 分析结果 txt。
- 终止：POST /api/batches/{id}/stop 置 stop_requested；数据准备各步骤间检查；循环顶取消剩余 pending 并导出部分 CSV。
- 重跑：POST /api/batches/{id}/retry 把已结束批量里的 failed / cancelled 改回 pending，沿用原提示词与截止日。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import Base
from app.models import BatchJob, PromptVersion, Report, Stock
from app.services.analysis_service import AnalysisService
from app.services.ai_provider import AIProvider
from app.services.backtest_service import BacktestService
from app.services.market_service import MarketDataService


@pytest.fixture
def engine():
    eng = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture
def db_session(engine):
    S = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with S() as s:
        yield s


@pytest.fixture
def analysis_service(monkeypatch, engine):
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    monkeypatch.setattr("app.services.analysis_service.SessionLocal", TestSession)
    # 避免 create_batch 触发真实 _run_batch 与测试竞争
    monkeypatch.setattr(AnalysisService, "resume_batch", lambda self, batch_id: None)
    svc = AnalysisService(AIProvider(), BacktestService(MarketDataService()))
    return svc


def _seed_prompt_and_stocks(session: Session, n: int = 3) -> tuple[int, list[int]]:
    pv = PromptVersion(
        version="t-batch",
        name="test",
        template="分析 {data_text}",
        model_name="deepseek-chat",
        temperature=0.1,
        top_p=1.0,
        max_tokens=256,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    session.add(pv)
    session.flush()
    ids = []
    for i in range(n):
        st = Stock(code=f"{600000 + i}", name=f"N{i}", market="SH", industry=None)
        session.add(st)
        session.flush()
        ids.append(st.id)
    session.commit()
    return pv.id, ids


def test_stop_batch_sets_flag_and_stopping(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids[:2], None)
    bid = batch.id
    db_session.expunge_all()
    b = db_session.get(BatchJob, bid)
    assert b.stop_requested is False
    analysis_service.stop_batch(db_session, bid)
    db_session.refresh(b)
    assert b.stop_requested is True
    assert b.status == "stopping"


def test_run_batch_after_stop_cancels_pending(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session, 3)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    bid = batch.id
    analysis_service.stop_batch(db_session, bid)
    db_session.commit()

    analysis_service._run_batch(bid)

    db_session.expire_all()
    reps = list(db_session.scalars(select(Report).where(Report.batch_job_id == bid)).all())
    assert len(reps) == 3
    assert all(r.status == "cancelled" for r in reps)
    b = db_session.get(BatchJob, bid)
    assert b.status == "stopped"
    assert b.completed_count == 3


def test_retry_unfinished_requeues_cancelled_and_failed(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session, 3)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, datetime(2026, 5, 6, 10, 0))
    bid = batch.id
    analysis_service.stop_batch(db_session, bid)
    analysis_service._run_batch(bid)
    db_session.expire_all()
    first = db_session.scalar(select(Report).where(Report.batch_job_id == bid).order_by(Report.id))
    first.status = "failed"
    first.error_message = "RemoteDisconnected"
    b = db_session.get(BatchJob, bid)
    b.failed_count = 1
    db_session.commit()

    resumed: list[int] = []
    analysis_service.resume_batch = lambda batch_id: resumed.append(batch_id)
    out, n = analysis_service.retry_unfinished(db_session, bid)

    assert n == 3
    assert resumed == [bid]
    assert out.status == "pending" and out.stop_requested is False
    assert out.completed_count == 0 and out.failed_count == 0
    reps = list(db_session.scalars(select(Report).where(Report.batch_job_id == bid)).all())
    assert all(r.status == "pending" and r.error_message is None for r in reps)
    # 重跑沿用原截止日，成绩单按批次/截止日对齐仍成立
    assert all(r.market_data_cutoff == datetime(2026, 5, 6, 10, 0) for r in reps)


def test_retry_unfinished_rejects_live_batch(analysis_service, db_session):
    from app.services.analysis_service import BatchBusyError

    pid, stock_ids = _seed_prompt_and_stocks(db_session, 1)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    with pytest.raises(BatchBusyError):
        analysis_service.retry_unfinished(db_session, batch.id)
    with pytest.raises(ValueError, match="不存在"):
        analysis_service.retry_unfinished(db_session, 99999)


def test_retry_unfinished_noop_when_all_completed(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session, 1)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    rep = db_session.scalar(select(Report).where(Report.batch_job_id == batch.id))
    rep.status = "completed"
    batch.status = "completed"
    db_session.commit()
    out, n = analysis_service.retry_unfinished(db_session, batch.id)
    assert n == 0 and out.status == "completed"


def test_batch_stop_requested(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session, 1)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    rid = db_session.scalar(select(Report.id).where(Report.batch_job_id == batch.id))
    assert analysis_service._batch_stop_requested(db_session, rid) is False
    analysis_service.stop_batch(db_session, batch.id)
    db_session.commit()
    assert analysis_service._batch_stop_requested(db_session, rid) is True


def test_cancel_running_report_ticks_batch(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session, 1)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    rid = db_session.scalar(select(Report.id).where(Report.batch_job_id == batch.id))
    r = db_session.get(Report, rid)
    r.status = "running"
    db_session.commit()
    analysis_service._cancel_running_report_for_stop(db_session, rid, "test stop")
    r = db_session.get(Report, rid)
    assert r.status == "cancelled"
    db_session.refresh(db_session.get(BatchJob, batch.id))
    assert db_session.get(BatchJob, batch.id).completed_count == 1


def test_prepare_does_not_resurrect_cancelled(analysis_service, db_session):
    pid, stock_ids = _seed_prompt_and_stocks(db_session, 1)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    rid = db_session.scalar(select(Report.id).where(Report.batch_job_id == batch.id))
    report = db_session.get(Report, rid)
    report.status = "cancelled"
    db_session.commit()
    assert analysis_service._prepare_report_bundle(rid) is None
    db_session.expire_all()
    assert db_session.get(Report, rid).status == "cancelled"


def test_create_batch_requires_api_key_when_ai_enabled(analysis_service, db_session, monkeypatch):
    monkeypatch.delenv("SKIP_AI_API", raising=False)
    monkeypatch.delenv("ANALYSIS_SKIP_AI", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    pid, ids = _seed_prompt_and_stocks(db_session, 1)
    with pytest.raises(ValueError, match="DEEPSEEK_API_KEY"):
        analysis_service.create_batch(db_session, pid, ids, None)
