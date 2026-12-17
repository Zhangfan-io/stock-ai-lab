"""报告落盘、批量快照、清单创建、默认提示词：清洗后的逻辑回归（不调用真实 AI）。"""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import Base
from app.models import BatchJob, PromptVersion, Report, Stock
from app.services.ai_provider import AIProvider, SKIP_AI_STUB_REPORT, skip_ai_api_enabled
from app.services.backtest_service import BacktestService
from app.services.market_service import MarketDataService
from app.services.prompt_service import PromptService
from app.services.stock_service import StockService
from app.utils import utcnow


def _fake_ai_report() -> str:
    return """## 分析过程（测试桩）

```json
{"signal": "持有", "confidence": 0.71, "composite_score": 56, "note": "stub"}
```
END_OF_REPORT"""


@pytest.fixture
def engine(tmp_path):
    db_file = tmp_path / "save.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture
def db_session(engine):
    S = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with S() as s:
        yield s


def _seed(session: Session, n: int = 2) -> tuple[int, list[int]]:
    pv = PromptVersion(
        version="save-v1",
        name="save",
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
        st = Stock(code=f"60110{i}", name=f"测{i}", market="SH", industry=None)
        session.add(st)
        session.flush()
        ids.append(st.id)
    session.commit()
    return pv.id, ids


@pytest.fixture
def analysis_service(monkeypatch, engine, tmp_path):
    # 与 test_batch_analysis_persistence 相同：fixture 内导入，避免 HTTP E2E unload 后绑到陈旧类
    from app.services.analysis_service import AnalysisService
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    monkeypatch.chdir(tmp_path)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    monkeypatch.setattr("app.services.analysis_service.SessionLocal", TestSession)

    import app.services.report_export as rp

    monkeypatch.setattr(rp, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(rp, "_batch_results_db_namespace", lambda: None)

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

    def fake_generate_report(prompt, market_context, **kwargs):
        return _fake_ai_report()

    monkeypatch.setattr(ai, "generate_report", fake_generate_report)
    svc = AnalysisService(ai, BacktestService(MarketDataService()))
    return svc


def test_skip_ai_api_default_on_in_pytest():
    assert skip_ai_api_enabled() is True


def test_skip_ai_stub_does_not_construct_openai(monkeypatch):
    monkeypatch.setenv("SKIP_AI_API", "1")
    from app.services import ai_provider as ap

    class Boom:
        def __init__(self, **kwargs):
            raise AssertionError("不应构造 OpenAI 客户端")

    monkeypatch.setattr(ap, "OpenAI", Boom)
    text = AIProvider().generate_report(
        "x",
        {"stock_code": "000001"},
        model_name="deepseek-chat",
        temperature=0.1,
        top_p=1.0,
        max_tokens=16,
        web_search=False,
        deep_think=False,
    )
    assert text == SKIP_AI_STUB_REPORT
    assert "SKIP_AI_API" in text


def test_archive_day_uses_shanghai_not_utc(tmp_path, monkeypatch):
    from app.services import report_export as re

    monkeypatch.setattr(re, "_project_root", lambda: tmp_path)
    # UTC 5/7 16:30 = 上海 5/8 00:30，归档日应为 5/8
    monkeypatch.setattr(re, "utcnow", lambda: datetime(2026, 5, 7, 16, 30, 0))
    paths = re.write_market_io_files(1, "600000", "测", "R", "P")
    assert Path(paths["raw"]).parent.parent.name == "2026-05-08"


def test_ai_txt_stays_with_raw_even_if_day_would_change(tmp_path, monkeypatch):
    from app.services import report_export as re

    monkeypatch.setattr(re, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(re, "utcnow", lambda: datetime(2026, 5, 8, 12, 0, 0))
    paths = re.write_market_io_files(3, "000001", "平安", "RAW", "POST")
    monkeypatch.setattr(re, "utcnow", lambda: datetime(2026, 5, 8, 16, 30, 0))
    ai = re.write_analysis_result_txt(
        3, "000001", "平安", 88, "AI", out_dir=re.dir_from_market_io_paths(paths)
    )
    assert Path(ai).parent == Path(paths["raw"]).parent
    assert Path(ai).parent.parent.name == "2026-05-08"


def test_batch_results_dir_uses_project_root_not_cwd(tmp_path, monkeypatch):
    from app.services import report_export as re

    other = tmp_path / "cwd"
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.delenv("APP_DATA_DIR", raising=False)
    monkeypatch.setattr(re, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(re, "_batch_results_db_namespace", lambda: None)
    d = re.batch_results_dir()
    assert d == tmp_path / "data" / "batch_results"
    assert d.is_dir()
    assert not (other / "data" / "batch_results").exists()


def test_app_data_dir_env_overrides_project_data(tmp_path, monkeypatch):
    from app.services import report_export as re

    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("APP_DATA_DIR", str(elsewhere))
    monkeypatch.setattr(re, "_batch_results_db_namespace", lambda: None)
    assert re.batch_results_dir() == elsewhere / "batch_results"
    paths = re.write_market_io_files(7, "600000", "测", "R", "P")
    assert Path(paths["raw"]).parent.parent.parent == elsewhere


def test_requeue_orphaned_running_reports(analysis_service, db_session, monkeypatch):
    pid, stock_ids = _seed(db_session, 2)
    monkeypatch.setattr(analysis_service, "resume_batch", lambda batch_id: None)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    rid = db_session.scalar(select(Report.id).where(Report.batch_job_id == batch.id).order_by(Report.id.asc()))
    r = db_session.get(Report, rid)
    r.status = "running"
    db_session.commit()
    n = analysis_service._requeue_orphaned_running_reports(db_session, batch.id)
    assert n == 1
    db_session.refresh(r)
    assert r.status == "pending"


def test_stop_after_inflight_ai_saves_final_snapshot(analysis_service, db_session, tmp_path, monkeypatch):
    pid, stock_ids = _seed(db_session, 2)
    started = threading.Event()

    def slow_ai(prompt, market_context, **kwargs):
        started.set()
        time.sleep(0.35)
        return _fake_ai_report()

    monkeypatch.setattr(analysis_service.ai_provider, "generate_report", slow_ai)

    started_threads: list[threading.Thread] = []

    def worker_start(batch_id: int) -> None:
        def run() -> None:
            with analysis_service._lock:
                analysis_service._active_batches.add(batch_id)
            try:
                analysis_service._run_batch(batch_id)
            finally:
                with analysis_service._lock:
                    analysis_service._active_batches.discard(batch_id)

        t = threading.Thread(target=run, daemon=True)
        started_threads.append(t)
        t.start()

    monkeypatch.setattr(analysis_service, "resume_batch", worker_start)
    batch, _ = analysis_service.create_batch(db_session, pid, stock_ids, None)
    assert started.wait(timeout=8)
    analysis_service.stop_batch(db_session, batch.id)

    deadline = time.time() + 20
    final = None
    while time.time() < deadline:
        db_session.expire_all()
        final = db_session.get(BatchJob, batch.id)
        if final and final.status == "stopped":
            break
        time.sleep(0.05)
    assert final is not None and final.status == "stopped"
    for t in started_threads:
        t.join(timeout=10)

    reports = list(db_session.scalars(select(Report).where(Report.batch_job_id == batch.id)).all())
    statuses = {r.status for r in reports}
    assert "cancelled" in statuses
    assert "pending" not in statuses
    assert "running" not in statuses

    csv_files = list((tmp_path / "data" / "batch_results").glob(f"results_*_batch{batch.id}.csv"))
    assert csv_files, "停止后应在 inflight 收尾后再写快照"
    assert len(csv_files) == 1, "同一 batch 应覆盖写同一个快照文件，而不是堆时间戳副本"
    text = csv_files[0].read_text(encoding="utf-8-sig")
    completed = [r for r in reports if r.status == "completed"]
    if completed:
        assert str(completed[0].id) in text
        assert "56" in text


def test_create_list_rejects_duplicate_name(db_session):
    svc = StockService()
    a = svc.create_list(db_session, "甲清单", [], "d", "manual")
    assert a.id
    with pytest.raises(ValueError, match="已存在"):
        svc.create_list(db_session, "甲清单", [], "d2", "manual")


def test_ensure_default_prompt_does_not_overwrite_user_edits(db_session):
    pv = PromptVersion(
        version="v1.0.0",
        name="我改过的名字",
        template="自定义模板 {stock_code}",
        model_name="custom-model",
        temperature=0.9,
        top_p=0.5,
        max_tokens=100,
        web_search=False,
        deep_think=False,
        status="active",
        is_active=True,
    )
    db_session.add(pv)
    db_session.commit()
    PromptService().ensure_default_prompt(db_session)
    db_session.refresh(pv)
    assert pv.template == "自定义模板 {stock_code}"
    assert pv.name == "我改过的名字"
    assert pv.model_name == "custom-model"
    v11 = db_session.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0"))
    assert v11 is not None
    assert v11.is_active is False
    assert v11.web_search is False
    assert "composite_score" in v11.template
    assert '"signal"' in v11.template


def test_ensure_default_prompt_upgrades_legacy_unaligned_v1(db_session):
    from app.services.prompt_templates import (
        DEFAULT_PROMPT_TEMPLATE,
        _LEGACY_UNALIGNED_MARKERS,
        is_legacy_unaligned_default_prompt,
    )

    legacy = "prefix\n" + "\n".join(_LEGACY_UNALIGNED_MARKERS) + "\nsuffix"
    assert is_legacy_unaligned_default_prompt(legacy)
    assert not is_legacy_unaligned_default_prompt(DEFAULT_PROMPT_TEMPLATE)
    assert not is_legacy_unaligned_default_prompt("custom {stock_code}")

    pv = PromptVersion(
        version="v1.0.0",
        name="legacy-factory",
        template=legacy,
        model_name="deepseek-v4-pro",
        temperature=0.1,
        top_p=1.0,
        max_tokens=128000,
        web_search=True,
        deep_think=True,
        status="active",
        is_active=True,
    )
    db_session.add(pv)
    db_session.commit()
    out = PromptService().ensure_default_prompt(db_session)
    db_session.refresh(pv)
    assert out.id == pv.id
    assert pv.template == DEFAULT_PROMPT_TEMPLATE
    assert pv.web_search is False
    assert db_session.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0")) is None


def test_ensure_default_prompt_upgrades_dual_score_factory_v1(db_session):
    from app.services.prompt_templates import DEFAULT_PROMPT_TEMPLATE, is_factory_prompt_due_upgrade

    dual = (
        "无未来信息\n"
        "四维独立 0-100：企业质量\n"
        '"signal": "买入|持有|卖出"\n'
        '"confidence": 0-1\n'
        '"composite_score": 0-100\n'
    )
    assert is_factory_prompt_due_upgrade(dual)
    pv = PromptVersion(
        version="v1.0.0",
        name="dual-score-factory",
        template=dual,
        model_name="deepseek-v4-pro",
        temperature=0.1,
        top_p=1.0,
        max_tokens=128000,
        web_search=True,
        deep_think=True,
        status="active",
        is_active=True,
    )
    db_session.add(pv)
    db_session.commit()
    out = PromptService().ensure_default_prompt(db_session)
    db_session.refresh(pv)
    assert out.id == pv.id
    assert pv.template == DEFAULT_PROMPT_TEMPLATE
    assert pv.web_search is False
    assert "四维独立" not in pv.template
    assert db_session.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0")) is None


def test_ensure_default_prompt_new_db_disables_web_search(db_session):
    from app.services.prompt_templates import DEFAULT_PROMPT_TEMPLATE

    pv = PromptService().ensure_default_prompt(db_session)
    assert pv.version == "v1.0.0"
    assert pv.template == DEFAULT_PROMPT_TEMPLATE
    assert '"signal"' in pv.template
    assert '"confidence"' in pv.template
    assert "无未来信息" in pv.template
    assert pv.web_search is False
    assert pv.is_active is True
    assert db_session.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0")) is None


def test_ensure_default_prompt_idempotent_on_fresh_db(db_session):
    svc = PromptService()
    first = svc.ensure_default_prompt(db_session)
    second = svc.ensure_default_prompt(db_session)
    assert first.id == second.id
    assert first.template == second.template
    assert db_session.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0")) is None


def test_ensure_default_prompt_keeps_partial_custom_and_seeds_v11(db_session):
    custom = "用户改过：只提四维独立，没有竖线 JSON 占位"
    pv = PromptVersion(
        version="v1.0.0",
        name="partial-custom",
        template=custom,
        model_name="custom-model",
        temperature=0.2,
        top_p=1.0,
        max_tokens=1000,
        web_search=True,
        deep_think=True,
        status="active",
        is_active=True,
    )
    db_session.add(pv)
    db_session.commit()
    PromptService().ensure_default_prompt(db_session)
    db_session.refresh(pv)
    assert pv.template == custom
    assert pv.web_search is True
    v11 = db_session.scalar(select(PromptVersion).where(PromptVersion.version == "v1.1.0"))
    assert v11 is not None
    assert v11.is_active is False
    assert v11.web_search is False


def test_import_from_text_returns_stock_ids(db_session):
    out = StockService().import_from_text(db_session, "sh600519,贵州茅台\n601318,中国平安", None, None)
    assert out["created"] == 2
    assert out["total"] == 2
    codes = [s["code"] for s in out["stocks"]]
    assert codes == ["600519", "601318"]
    assert out["stock_ids"] == [s["id"] for s in out["stocks"]]
    assert all(isinstance(i, int) and i > 0 for i in out["stock_ids"])


def test_composite_score_sql_min_filter(db_session):
    pid, ids = _seed(db_session, 2)
    now = utcnow()
    db_session.add(
        Report(
            stock_id=ids[0],
            prompt_version_id=pid,
            status="completed",
            signal="持有",
            parsed_payload={"composite_score": 40},
            market_data_cutoff=now,
        )
    )
    db_session.add(
        Report(
            stock_id=ids[1],
            prompt_version_id=pid,
            status="completed",
            signal="买入",
            parsed_payload={"composite_score": 80},
            market_data_cutoff=now,
        )
    )
    db_session.commit()
    score_expr = Report.parsed_payload["composite_score"].as_float()
    rows = list(db_session.scalars(select(Report).where(score_expr >= 60)).all())
    assert len(rows) == 1
    assert rows[0].parsed_payload["composite_score"] == 80


def test_batch_snapshot_csv_path_stable_per_batch(tmp_path, monkeypatch):
    monkeypatch.setattr("app.services.report_export._project_root", lambda: tmp_path)
    monkeypatch.setattr("app.services.report_export._batch_results_db_namespace", lambda: None)
    from app.services.report_export import batch_snapshot_csv_path

    a = batch_snapshot_csv_path("v1.0.0", 7)
    b = batch_snapshot_csv_path("v1.0.0", 7)
    c = batch_snapshot_csv_path("v1.0.0", 8)
    assert a == b
    assert a.name == "results_v1.0.0_batch7.csv"
    assert c.name == "results_v1.0.0_batch8.csv"
    assert a.parent == tmp_path / "data" / "batch_results"
