"""
批量分析持久化：验证「处理前行情 / 处理后行情 / 分析全文与 JSON」
同时落盘与写入 reports 表（含 market_snapshot JSON：AkShare 行情整理 + InfoFetcher 等路径）。

- 使用内存 SQLite + 替换 SessionLocal，避免污染项目 data/app.db。
- Mock InfoFetcher（含 sidecar 日线）、AI，无需外网与密钥。
- resume_batch 改为同步执行 _run_batch，避免线程池竞态。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import Base
from app.models import BatchJob, PromptVersion, Report, Stock
from app.services.ai_provider import AIProvider
from app.services.backtest_service import BacktestService
from app.services.market_service import MarketDataService


def _fake_ai_report() -> str:
    return """## 分析过程（测试桩）

根据结构化行情与摘要，给出结论。

```json
{"signal": "持有", "confidence": 0.71, "composite_score": 56, "note": "stub"}
```
END_OF_REPORT"""


@pytest.fixture
def engine(tmp_path):
    db_file = tmp_path / "t.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture
def db_session(engine):
    S = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with S() as s:
        yield s


@pytest.fixture
def analysis_service(monkeypatch, engine, tmp_path):
    # 必须在 fixture 内导入：若同会话中先跑过 test_batch_http_e2e，会 unload app.*，
    # 模块顶层的 AnalysisService 会变成陈旧类，导致 SessionLocal 等绑定错乱、批量永远 pending。
    from app.services.analysis_service import AnalysisService
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "batch_results").mkdir(parents=True, exist_ok=True)

    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    monkeypatch.setattr("app.services.analysis_service.SessionLocal", TestSession)

    import app.services.report_export as rp

    monkeypatch.setattr(rp, "_project_root", lambda: tmp_path)

    ms = MarketDataService()

    def fake_collect(self, code: str, name: str, cutoff, **kwargs):
        daily = pd.DataFrame(
            {
                "日期": pd.to_datetime(["2026-01-02", "2026-01-03"]),
                "开盘": [10.0, 10.1],
                "收盘": [10.05, 10.2],
                "最高": [10.1, 10.25],
                "最低": [9.95, 10.0],
                "成交量": [1_000_000, 1_100_000],
            }
        )
        basic = {"股票代码": code, "股票简称": name, "总市值": 1e9, "市盈率-动态": 10.0, "市净率": 1.2}
        return (
            f"# 处理后摘要 {code}\n结构化段落\n",
            f"# RAW原始 {code}\n原始行情片段\n",
            {"daily": daily, "basic_info": basic},
        )

    monkeypatch.setattr(StockThinkInfoFetcher, "collect_raw_and_processed_text", fake_collect)

    ai = AIProvider()

    # 注意：挂在实例上的普通函数不会自动绑定 self，故不能写 (self, prompt, ...)
    def fake_generate_report(prompt, market_context, **kwargs):
        code = market_context.get("stock_code") or ""
        assert code in prompt or (market_context.get("stock_name") or "") in prompt
        return _fake_ai_report()

    monkeypatch.setattr(ai, "generate_report", fake_generate_report)

    svc = AnalysisService(ai, BacktestService(ms))

    def sync_resume(batch_id: int) -> None:
        with svc._lock:
            if batch_id in svc._active_batches:
                return
            svc._active_batches.add(batch_id)
        try:
            svc._run_batch(batch_id)
        finally:
            with svc._lock:
                svc._active_batches.discard(batch_id)

    monkeypatch.setattr(svc, "resume_batch", sync_resume)
    return svc


def _seed(session: Session, n: int = 2) -> tuple[int, list[int]]:
    pv = PromptVersion(
        version="persist-v1",
        name="persist",
        template="请分析 {stock_code} {stock_name}：\n{data_text}",
        model_name="deepseek-chat",
        temperature=0.1,
        top_p=1.0,
        max_tokens=512,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    session.add(pv)
    session.flush()
    ids: list[int] = []
    for i in range(n):
        st = Stock(code=f"68800{i}", name=f"测{i}", market="SH", industry=None)
        session.add(st)
        session.flush()
        ids.append(st.id)
    session.commit()
    return pv.id, ids


def test_batch_persists_market_io_analysis_files_and_db(analysis_service, db_session, tmp_path):
    pid, stock_ids = _seed(db_session, 2)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    assert batch.status == "completed"
    assert batch.success_count == 2

    reports = list(
        db_session.scalars(select(Report).where(Report.batch_job_id == batch.id).order_by(Report.id.asc())).all()
    )
    assert len(reports) == 2
    for r in reports:
        assert r.status == "completed"
        assert r.raw_report and "分析过程" in r.raw_report
        assert r.parsed_payload and r.parsed_payload.get("composite_score") == 56
        snap = r.market_snapshot or {}
        raw_txt = snap.get("info_fetcher_raw_text") or ""
        proc_txt = snap.get("info_fetcher_processed_text") or ""
        assert "RAW原始" in raw_txt
        assert "处理后摘要" in proc_txt

        paths = snap.get("market_io_paths") or {}
        ar_path = snap.get("analysis_report_file")
        assert paths.get("raw") and paths.get("processed") and ar_path

        raw_p = Path(paths["raw"])
        proc_p = Path(paths["processed"])
        ana_p = Path(ar_path)
        assert raw_p.is_file() and proc_p.is_file() and ana_p.is_file()
        assert raw_p.parent == proc_p.parent == ana_p.parent
        assert raw_p.parent.name == "info"
        from app.branding import with_attribution

        assert raw_p.read_text(encoding="utf-8") == with_attribution(raw_txt)
        assert proc_p.read_text(encoding="utf-8") == with_attribution(proc_txt)
        assert ana_p.read_text(encoding="utf-8") == with_attribution(r.raw_report or "")
        for p in (raw_p, proc_p, ana_p):
            txt = p.read_text(encoding="utf-8")
            assert "Copyright (c) 2026 zhangfan" in txt
            assert "https://github.com/Zhangfan-io/stock-ai-lab" in txt

        # JSON 与库中 parsed_payload 一致（ fenced 块）
        assert "```json" in (r.raw_report or "")
        start = (r.raw_report or "").find("```json")
        end = (r.raw_report or "").find("```", start + 7)
        chunk = (r.raw_report or "")[start + 7 : end].strip()
        assert json.loads(chunk) == r.parsed_payload

    csv_files = list((tmp_path / "data" / "batch_results").glob(f"results_*_batch{batch.id}.csv"))
    assert csv_files, "批量完成后应写入 data/batch_results/*.csv"
    csv_text = csv_files[0].read_text(encoding="utf-8-sig")
    header = csv_text.splitlines()[0]
    assert "代码" in header and "评分" in header and "报告编号" in header


def test_retry_reruns_failed_report_and_persists(analysis_service, db_session, monkeypatch):
    """一只股票 AI 断连失败 → 批量结束 → 重跑后该报告完整落库，计数回正。"""
    pid, stock_ids = _seed(db_session, 2)
    calls = {"n": 0}

    def flaky(prompt, market_context, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("RemoteDisconnected")
        return _fake_ai_report()

    monkeypatch.setattr(analysis_service.ai_provider, "generate_report", flaky)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    db_session.expire_all()
    batch = db_session.get(BatchJob, batch.id)
    assert batch.status == "completed"
    assert (batch.success_count, batch.failed_count) == (1, 1)

    batch, n = analysis_service.retry_unfinished(db_session, batch.id)
    assert n == 1
    db_session.expire_all()
    batch = db_session.get(BatchJob, batch.id)
    assert batch.status == "completed"
    assert (batch.completed_count, batch.success_count, batch.failed_count) == (2, 2, 0)
    reports = list(db_session.scalars(select(Report).where(Report.batch_job_id == batch.id)).all())
    assert all(r.status == "completed" and r.parsed_payload for r in reports)
    snap = reports[0].market_snapshot or {}
    raw_p = Path(snap["market_io_paths"]["raw"])
    from app.branding import with_attribution

    assert raw_p.read_text(encoding="utf-8") == with_attribution(snap["info_fetcher_raw_text"])
