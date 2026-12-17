"""第二轮维护：占位符校验、清单改名、删除排队中报告、未来截止日、AI 配置提示、初筛文案、基准补全不饿死。"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _reload_app_modules() -> None:
    for key in list(sys.modules):
        if key != "app" and key.startswith("app."):
            sys.modules.pop(key, None)


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_url = "sqlite:///" + str((tmp_path / "round2.db").resolve()).replace("\\", "/")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("SKIP_AI_API", "1")
    monkeypatch.chdir(PROJECT_ROOT)
    _reload_app_modules()
    from app.config import get_settings

    get_settings.cache_clear()
    from fastapi.testclient import TestClient

    from app.main import analysis_service, app

    monkeypatch.setattr(analysis_service, "_maintenance_loop", lambda: None)
    monkeypatch.setattr(analysis_service, "resume_batch", lambda batch_id: None)  # 不真跑批量
    with TestClient(app) as c:
        yield c
    get_settings.cache_clear()


def _prompt(**over):
    base = {"version": "p-x", "name": "x", "template": "分析 {symbol}\n{data_text}"}
    base.update(over)
    return base


def test_unknown_placeholder_rejected_and_cutoff_allowed(client):
    bad = client.post("/api/prompts", json=_prompt(template="分析 {symbol}\n{data_txt}"))
    assert bad.status_code == 400
    assert "{data_txt}" in bad.json()["detail"] and "{data_text}" in bad.json()["detail"]

    ok = client.post("/api/prompts", json=_prompt(template="截止 {cutoff_date}：{symbol}\n{data_text}\n```json\n{{\"a\": 1}}\n```"))
    assert ok.status_code == 200, ok.text
    assert ok.json()["template_warnings"] == []

    no_data = client.post("/api/prompts", json=_prompt(version="p-y", template="只看 {symbol}"))
    assert no_data.status_code == 200
    assert no_data.json()["template_warnings"]


def test_app_settings_exposes_ai_flag_and_placeholders(client):
    s = client.get("/api/app-settings").json()
    assert s["ai_configured"] is True and s["skip_ai_api"] is True
    assert "cutoff_date" in s["prompt_placeholders"]


def test_placeholder_values_cover_every_documented_placeholder():
    from app.services.analysis_service import prompt_placeholder_values
    from app.utils import PROMPT_PLACEHOLDERS, substitute_prompt_template_placeholders

    vals = prompt_placeholder_values("600519", "茅台", "DATA", datetime(2026, 3, 2, 15))
    assert set(vals) == set(PROMPT_PLACEHOLDERS)
    out = substitute_prompt_template_placeholders("{symbol}|{cutoff_date}|{data_text}", vals)
    assert out == "600519 茅台|2026-03-02|DATA"


def test_rename_stock_list(client):
    a = client.post("/api/stock-lists", json={"name": "甲"}).json()
    client.post("/api/stock-lists", json={"name": "乙"})
    r = client.patch(f"/api/stock-lists/{a['id']}", json={"name": "  丙 ", "description": "说明"})
    assert r.status_code == 200 and r.json()["name"] == "丙" and r.json()["description"] == "说明"
    assert client.patch(f"/api/stock-lists/{a['id']}", json={"name": "乙"}).status_code == 400
    assert client.patch(f"/api/stock-lists/{a['id']}", json={"name": "  "}).status_code == 422
    assert client.patch("/api/stock-lists/99999", json={"name": "x"}).status_code == 404


def test_cannot_delete_reports_still_in_batch(client):
    client.post("/api/stocks/import-text", json={"content": "600519,茅台\n000858,五粮液"})
    ids = [s["id"] for s in client.get("/api/stocks").json()]
    pid = next(p["id"] for p in client.get("/api/prompts").json() if p["is_active"])
    batch = client.post("/api/analyze/batch", json={"prompt_version_id": pid, "stock_ids": ids})
    assert batch.status_code == 200, batch.text
    reps = client.get(f"/api/batches/{batch.json()['id']}/reports").json()
    assert all(r["status"] == "pending" for r in reps)

    assert client.delete(f"/api/reports/{reps[0]['id']}").status_code == 409
    bulk = client.post("/api/reports/bulk-delete", json={"report_ids": [r["id"] for r in reps]}).json()
    assert bulk["deleted"] == 0 and bulk["skipped_busy"] == 2
    assert client.delete(f"/api/stocks/{ids[0]}").status_code == 409


def test_future_cutoff_rejected(client):
    client.post("/api/stocks/import-text", json={"content": "600519,茅台"})
    sid = client.get("/api/stocks").json()[0]["id"]
    pid = next(p["id"] for p in client.get("/api/prompts").json() if p["is_active"])
    future = (date.today() + timedelta(days=3)).isoformat() + "T15:00"
    r = client.post("/api/analyze/batch", json={"prompt_version_id": pid, "stock_ids": [sid], "analysis_cutoff": future})
    assert r.status_code == 400 and "晚于今天" in r.json()["detail"]
    missing = client.post("/api/analyze/batch", json={"prompt_version_id": 99999, "stock_ids": [sid]})
    assert missing.status_code == 404
    nostock = client.post("/api/analyze/batch", json={"prompt_version_id": pid, "stock_ids": [99999]})
    assert nostock.status_code == 400


def test_prescreen_message_uses_plain_decimals():
    from app.services.batch_analysis_prescreen import prescreen_batch_stock

    reason = prescreen_batch_stock(stock_name="某科技", pe=123.456, pb=15.2).reject_reason
    assert "PE=123.5" in reason and "PB=15.2" in reason and "e+" not in reason


def test_fill_missing_benchmarks_not_starved_by_recent_failures():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.database import Base
    from app.models import BacktestResult, PromptVersion, Report, Stock
    from app.services.backtest_service import BacktestService
    from app.utils import utcnow
    from tests.synthetic_market import SyntheticMarketDataService

    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    pv = PromptVersion(version="v", name="v", template="t", model_name="m")
    st = Stock(code="600519", name="茅台")
    db.add_all([pv, st])
    db.flush()
    svc = BacktestService(SyntheticMarketDataService())
    buy = date.today() - timedelta(days=120)
    rows = []
    for i in range(svc.FILL_BENCHMARK_BATCH * 4 + 1):  # 先攒满旧逻辑的 LIMIT
        rep = Report(stock_id=st.id, prompt_version_id=pv.id, status="completed", market_data_cutoff=datetime(2026, 1, 1))
        db.add(rep)
        db.flush()
        failed = i < svc.FILL_BENCHMARK_BATCH * 4
        bt = BacktestResult(
            report_id=rep.id, holding_period_type="trading", holding_period_value=30, status="completed",
            return_pct=1.0, buy_trade_date=buy, exit_trade_date=buy + timedelta(days=45),
            error_message=f"{svc.FILL_BENCHMARK_FAIL_PREFIX}：x" if failed else None,
            calculated_at=utcnow() if failed else None,
        )
        db.add(bt)
        rows.append(bt)
    db.commit()
    assert svc.fill_missing_benchmarks(db) == 1
    db.refresh(rows[-1])
    assert rows[-1].benchmark_return_pct is not None
