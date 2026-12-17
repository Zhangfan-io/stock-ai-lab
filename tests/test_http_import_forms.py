"""HTTP：导入/导出、清单、提示词表单字段与错误码。独立临时库，避免动真实 data/app.db。"""

from __future__ import annotations

import io
import sys
import warnings
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _reload_app_modules() -> None:
    for key in list(sys.modules):
        if key != "app" and key.startswith("app."):
            sys.modules.pop(key, None)


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_url = "sqlite:///" + str((tmp_path / "http_flow.db").resolve()).replace("\\", "/")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("SKIP_AI_API", "1")
    monkeypatch.chdir(PROJECT_ROOT)

    _reload_app_modules()
    from app.config import get_settings

    get_settings.cache_clear()

    from fastapi.testclient import TestClient

    from app.main import analysis_service, app

    # 维护环会拿真实行情跑自动回测：测试里关掉，保持不出网。
    monkeypatch.setattr(analysis_service, "_maintenance_loop", lambda: None)

    with TestClient(app) as c:
        yield c

    from app.config import get_settings as live_settings

    live_settings.cache_clear()


def test_http_index_and_settings(client):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert "股票列表管理台" in html
    assert "股票批量分析台" in html
    assert "收益回测台" in html
    assert 'id="import-list-fields"' in html
    assert 'accept=".csv,.txt,.xlsx,.xls"' in html
    assert 'id="bt-f-status"' in html
    s = client.get("/api/app-settings")
    assert s.status_code == 200
    assert "max_batch_analyze_stocks" in s.json()
    tmpl = [
        str(w.message)
        for w in caught
        if issubclass(w.category, DeprecationWarning) and "TemplateResponse" in str(w.message)
    ]
    assert not tmpl, tmpl


def test_http_prompt_scorecard_empty(client):
    r = client.get("/api/prompt-scorecard")
    assert r.status_code == 200
    assert r.json() == []
    home = client.get("/")
    assert 'id="prompt-scorecard"' in home.text
    assert 'data-sort="ret30"' in home.text
    bad = client.get("/api/prompt-scorecard", params={"generated_from": "2026-09-18", "generated_to": "2026-09-01"})
    assert bad.status_code == 400
    missing = client.get("/api/prompt-scorecard", params={"list_id": 99999})
    assert missing.status_code == 404
    missing_ref = client.get("/api/prompt-scorecard", params={"ref_prompt_id": 99999})
    assert missing_ref.status_code == 404
    prompts = client.get("/api/prompts").json()
    assert prompts
    ok_ref = client.get("/api/prompt-scorecard", params={"ref_prompt_id": prompts[0]["id"]})
    assert ok_ref.status_code == 200
    pinned = client.get("/api/prompt-scorecard", params=[("batch_id", 1), ("batch_id", 2)])
    assert pinned.status_code == 200
    assert pinned.json() == []


def test_prompt_scorecard_query_defers_blobs_and_loads_stock():
    src = (PROJECT_ROOT / "app" / "main.py").read_text(encoding="utf-8")
    fn = src.split("def get_prompt_scorecard", 1)[1].split("\n@app.", 1)[0]
    opts = src.split("_REPORT_LIST_OPTIONS = (", 1)[1].split("\n)", 1)[0]
    assert "_REPORT_LIST_OPTIONS" in fn
    assert "defer(ReportModel.raw_report)" in opts
    assert "defer(ReportModel.market_snapshot)" in opts
    assert "joinedload(ReportModel.stock)" in opts
    assert "StockListItem.stock_list_id" in fn
    assert "ref_prompt_id" in fn
    assert "batch_job_id" in fn


def test_http_prompt_crud_and_default_fields(client):
    prompts = client.get("/api/prompts").json()
    assert prompts, "应有默认 v1.0.0"
    v1 = next(p for p in prompts if p["version"] == "v1.0.0")
    assert v1["temperature"] == 0.1
    assert v1["max_tokens"] == 128000
    assert v1["model_name"] == "deepseek-v4-pro"
    omitted = client.post(
        "/api/prompts",
        json={
            "version": "qa-defaults",
            "name": "默认参数",
            "template": "分析 {stock_code}",
        },
    )
    assert omitted.status_code == 200, omitted.text
    body = omitted.json()
    assert body["temperature"] == 0.1
    assert body["max_tokens"] == 128000
    assert body["model_name"] == "deepseek-v4-pro"
    assert body["web_search"] is False
    client.delete(f"/api/prompts/{body['id']}")
    created = client.post(
        "/api/prompts",
        json={
            "version": "qa-form-1",
            "name": "表单测试",
            "template": "分析 {stock_code} {stock_name}\n{data_text}",
            "model_name": "deepseek-chat",
            "temperature": 0.2,
            "top_p": 1.0,
            "max_tokens": 8192,
            "web_search": True,
            "deep_think": True,
            "status": "draft",
            "is_active": False,
        },
    )
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    bad = client.post(
        "/api/prompts",
        json={
            "version": "qa-form-2",
            "name": "坏温度",
            "template": "x",
            "model_name": "m",
            "temperature": 9,
        },
    )
    assert bad.status_code == 422
    upd = client.put(
        f"/api/prompts/{pid}",
        json={
            "version": "qa-form-1",
            "name": "表单测试改",
            "template": "分析 {stock_code}",
            "model_name": "deepseek-chat",
            "temperature": 0.3,
            "top_p": 0.9,
            "max_tokens": 4096,
            "web_search": False,
            "deep_think": False,
            "status": "active",
            "is_active": False,
        },
    )
    assert upd.status_code == 200
    assert upd.json()["name"] == "表单测试改"
    assert upd.json()["report_count"] == 0
    listed = {p["id"]: p for p in client.get("/api/prompts").json()}
    assert listed[pid]["report_count"] == 0
    assert " " in listed[pid]["created_at"]  # 与列表一致的时间格式
    bad_status = client.put(f"/api/prompts/{pid}", json={**upd.json(), "template": "x", "status": "weird"})
    assert bad_status.status_code == 422
    arch = client.post(f"/api/prompts/{pid}/archive")
    assert arch.status_code == 200
    assert arch.json()["status"] == "archived"
    deleted = client.delete(f"/api/prompts/{pid}")
    assert deleted.status_code == 200


def test_http_duplicate_prompt_version_is_400(client):
    first = client.post(
        "/api/prompts",
        json={"version": "dup-v", "name": "a", "template": "x"},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/api/prompts",
        json={"version": "dup-v", "name": "b", "template": "y"},
    )
    assert second.status_code == 400
    assert "已存在" in second.text


def test_http_import_text_file_export_roundtrip(client):
    r = client.post(
        "/api/stocks/import-text",
        json={"content": "600519,贵州茅台\n000858,五粮液\n", "list_name": "HTTP清单"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 2
    assert body["total"] == 2
    stocks = client.get("/api/stocks").json()
    codes = {s["code"] for s in stocks}
    assert {"600519", "000858"} <= codes

    lists = client.get("/api/stock-lists").json()
    lst = next(x for x in lists if x["name"] == "HTTP清单")
    exp = client.get(f"/api/stock-lists/{lst['id']}/export")
    assert exp.status_code == 200
    text = exp.text.lstrip("\ufeff")
    header = text.splitlines()[0]
    assert header.startswith("代码,名称,信号,评分,置信,版本,时间,状态,报告编号,备注")

    again = client.post(
        "/api/stocks/import-text",
        json={"content": exp.text, "list_name": "从导出再导入"},
    )
    assert again.status_code == 200
    assert again.json()["total"] >= 2

    csv_bytes = "代码,名称\n300750,宁德时代\n".encode("utf-8-sig")
    up = client.post(
        "/api/stocks/import-file",
        files={"file": ("a.csv", io.BytesIO(csv_bytes), "text/csv")},
        data={"list_name": "文件导入清单"},
    )
    assert up.status_code == 200, up.text
    assert any(s["code"] == "300750" for s in up.json()["stocks"])

    prefix = client.post(
        "/api/stocks/import-text",
        json={"content": "sh601318,中国平安\nsz000001,平安银行\n"},
    )
    assert prefix.status_code == 200
    all_codes = {s["code"] for s in client.get("/api/stocks").json()}
    assert "601318" in all_codes
    assert "000001" in all_codes

    empty = client.post("/api/stocks/import-text", json={"content": "   "})
    assert empty.status_code == 200
    assert empty.json()["total"] == 0

    dup_name = client.post(
        "/api/stocks/import-text",
        json={"content": "600000,浦发\n", "list_name": "HTTP清单"},
    )
    # 列表名称已存在 → 400（不是 404）
    assert dup_name.status_code == 400
    assert "列表名称已存在" in dup_name.json()["detail"]

    append = client.post(
        "/api/stocks/import-text",
        json={
            "content": "600000,浦发银行\n",
            "list_id": lst["id"],
            "append_to_list": True,
        },
    )
    assert append.status_code == 200
    assert append.json()["added_to_list"] == 1


def test_http_lists_crud_and_filter_validation(client):
    client.post("/api/stocks/import-text", json={"content": "600519,贵州茅台\n"})
    sid = client.get("/api/stocks").json()[0]["id"]
    created = client.post(
        "/api/stock-lists",
        json={"name": "手工清单", "description": "d", "stock_ids": [sid], "source": "manual"},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    lid = body["id"]
    assert isinstance(body.get("stocks"), list)
    assert body["stocks"][0]["id"] == sid
    assert body["stocks"][0]["code"] == "600519"
    dup = client.post("/api/stock-lists", json={"name": "手工清单", "stock_ids": []})
    assert dup.status_code == 400

    add = client.post(f"/api/stock-lists/{lid}/stocks", json={"stock_ids": [sid]})
    assert add.status_code == 200
    assert add.json()["added"] == 0

    rm = client.delete(f"/api/stock-lists/{lid}/stocks/{sid}")
    assert rm.status_code == 200
    gone = client.delete(f"/api/stock-lists/{lid}/stocks/{sid}")
    assert gone.status_code == 404

    filt = client.post(
        "/api/stock-lists/filter-from-reports",
        json={"name": "筛", "result_filename": "nope.csv"},
    )
    assert filt.status_code in (400, 404)

    bad_fn = client.get("/api/files/batch-results/../secret.csv")
    assert bad_fn.status_code in (400, 404, 422)

    client.delete(f"/api/stock-lists/{lid}")
    assert client.get("/api/stock-lists").json() == [] or all(
        x["id"] != lid for x in client.get("/api/stock-lists").json()
    )
    assert client.get("/api/stocks").json()  # 删清单不删股票


def test_http_reports_export_validation_and_backtest_schema(client):
    empty = client.post("/api/reports/export-csv", json={"report_ids": []})
    assert empty.status_code == 400
    missing = client.post("/api/reports/export-csv", json={"report_ids": [999999]})
    assert missing.status_code == 400

    bt = client.post(
        "/api/backtests/run",
        json={"report_id": 1, "holding_period_type": "fixed", "holding_period_value": 1},
    )
    assert bt.status_code == 400
    assert "exit_trade_date" in bt.json()["detail"]
    missing_report = client.post(
        "/api/backtests/run",
        json={"report_id": 999999, "holding_period_type": "trading", "holding_period_value": 30},
    )
    assert missing_report.status_code == 404

    reports = client.get("/api/reports", params={"limit": 10})
    assert reports.status_code == 200
    bad_date = client.get(
        "/api/reports",
        params={"generated_from": "2026-09-18", "generated_to": "2026-09-01"},
    )
    assert bad_date.status_code == 400

    job = client.post(
        "/api/backtests/run-csv/async",
        json={
            "csv_text": "代码,名称\n600519,贵州茅台\n",
            "holding_period_type": "trading",
            "holding_period_value": 5,
        },
    )
    assert job.status_code == 200
    jid = job.json()["job_id"]
    snap = client.get(f"/api/backtests/run-csv/jobs/{jid}")
    assert snap.status_code == 200
    assert snap.json()["status"] in ("running", "failed", "completed", "stopped")


def test_http_import_headers_delimiters_float_and_file_list_id(client):
    quoted = client.post(
        "/api/stocks/import-text",
        json={"content": '代码,名称\n600000,"测试,股份"\n', "list_name": "引号清单"},
    )
    assert quoted.status_code == 200, quoted.text
    assert any(s["code"] == "600000" and s["name"] == "测试,股份" for s in quoted.json()["stocks"])

    cn = client.post("/api/stocks/import-text", json={"content": "600519，贵州茅台\n"})
    assert cn.status_code == 200
    assert any(s["code"] == "600519" and s["name"] == "贵州茅台" for s in cn.json()["stocks"])

    header = client.post(
        "/api/stocks/import-text",
        json={"content": "股票代码,股票名称\n000858,五粮液\n"},
    )
    assert header.status_code == 200
    assert any(s["code"] == "000858" for s in header.json()["stocks"])

    floats = client.post(
        "/api/stocks/import-text",
        json={"content": "代码,名称\n858.0,五粮液\n"},
    )
    assert floats.status_code == 200
    assert any(s["code"] == "000858" for s in floats.json()["stocks"])

    lists = client.get("/api/stock-lists").json()
    lid = next(x["id"] for x in lists if x["name"] == "引号清单")
    xlsx_bytes = io.BytesIO()
    import pandas as pd

    pd.DataFrame({"代码": ["300750"], "名称": ["宁德时代"]}).to_excel(xlsx_bytes, index=False)
    up = client.post(
        "/api/stocks/import-file",
        files={"file": ("a.xlsx", io.BytesIO(xlsx_bytes.getvalue()), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        data={"list_id": str(lid)},
    )
    assert up.status_code == 200, up.text
    assert up.json()["added_to_list"] == 1
    assert any(s["code"] == "300750" for s in up.json()["stocks"])

    dup_file = client.post(
        "/api/stocks/import-file",
        files={"file": ("b.csv", io.BytesIO("600001,邯郸\n".encode("utf-8-sig")), "text/csv")},
        data={"list_name": "引号清单"},
    )
    assert dup_file.status_code == 400
    assert "列表名称已存在" in dup_file.json()["detail"]


def test_http_list_and_filter_form_validation(client):
    blank = client.post("/api/stock-lists", json={"name": "   ", "stock_ids": []})
    assert blank.status_code == 422
    empty_filter = client.post(
        "/api/stock-lists/filter-from-reports",
        json={"name": "  ", "result_filename": "nope.csv"},
    )
    assert empty_filter.status_code == 422

    batch = client.post("/api/analyze/batch", json={"prompt_version_id": 1, "stock_ids": []})
    assert batch.status_code == 422

    reports = client.get("/api/reports", params={"min_score": 0, "status": "completed"})
    assert reports.status_code == 200
    assert isinstance(reports.json(), list)

    created = client.post(
        "/api/stocks/import-text",
        json={"content": "600519,贵州茅台\n", "list_name": "带id清单"},
    )
    assert created.status_code == 200
    assert created.json().get("list_id")

    empty_match = client.post(
        "/api/stock-lists/filter-from-reports",
        json={"name": "空筛", "signal": "买入"},
    )
    assert empty_match.status_code == 400
    assert "筛选结果为空" in empty_match.json()["detail"]

    bad_conf = client.post(
        "/api/stock-lists/filter-from-reports",
        json={"name": "置信越界", "min_confidence": 1.5, "result_filename": "nope.csv"},
    )
    assert bad_conf.status_code == 422
    neg_conf = client.post(
        "/api/stock-lists/filter-from-reports",
        json={"name": "置信负数", "min_confidence": -0.1, "result_filename": "nope.csv"},
    )
    assert neg_conf.status_code == 422


def test_http_backtest_form_field_bounds(client):
    for payload in (
        {"report_id": 1, "holding_period_type": "trading", "holding_period_value": 0},
        {"report_id": 1, "holding_period_type": "trading", "holding_period_value": 366},
        {"report_id": 1, "holding_period_type": "hourly", "holding_period_value": 5},
    ):
        r = client.post("/api/backtests/run", json=payload)
        assert r.status_code == 422, payload


def test_http_filter_from_reports_matches_form_fields(client):
    from datetime import datetime

    from sqlalchemy import select
    from sqlalchemy.orm import joinedload

    from app.database import SessionLocal
    from app.models import Report, Stock
    from app.services.report_export import (
        batch_result_csv_row,
        batch_results_dir,
        render_unified_result_csv,
    )

    imported = client.post(
        "/api/stocks/import-text",
        json={"content": "600519,贵州茅台\n000858,五粮液\n"},
    )
    assert imported.status_code == 200, imported.text
    prompts = client.get("/api/prompts").json()
    pid = next(p["id"] for p in prompts if p.get("is_active"))
    csv_path = None
    try:
        with SessionLocal() as db:
            by_code = {s.code: s for s in db.scalars(select(Stock)).all()}
            r_buy = Report(
                stock_id=by_code["600519"].id,
                prompt_version_id=pid,
                status="completed",
                signal="买入",
                confidence=0.9,
                parsed_payload={"composite_score": 88},
                market_data_cutoff=datetime(2026, 1, 5),
                generated_at=datetime(2026, 1, 6, 8, 0, 0),
            )
            r_hold = Report(
                stock_id=by_code["000858"].id,
                prompt_version_id=pid,
                status="completed",
                signal="持有",
                confidence=0.2,
                parsed_payload={"composite_score": 40},
                market_data_cutoff=datetime(2026, 1, 5),
                generated_at=datetime(2026, 1, 6, 8, 0, 0),
            )
            db.add_all([r_buy, r_hold])
            db.commit()
            ids = [r_buy.id, r_hold.id]
            loaded = list(
                db.scalars(
                    select(Report)
                    .options(joinedload(Report.stock), joinedload(Report.prompt_version))
                    .where(Report.id.in_(ids))
                ).unique()
            )
            csv_text = render_unified_result_csv([batch_result_csv_row(x) for x in loaded])
            csv_path = batch_results_dir() / "results_qa_form.csv"
            csv_path.write_text(csv_text, encoding="utf-8-sig")

        listed = client.get("/api/files/batch-results")
        assert listed.status_code == 200
        names = {f["filename"] for f in listed.json()}
        assert "results_qa_form.csv" in names

        reports = client.get(
            "/api/reports",
            params={
                "signal": "买入",
                "min_score": 0,
                "status": "completed",
                "prompt_version_id": pid,
                "generated_from": "2026-01-01",
                "generated_to": "2026-12-31",
            },
        )
        assert reports.status_code == 200
        body = reports.json()
        assert any(r["stock_code"] == "600519" and r["signal"] == "买入" for r in body)

        note_id = next(r["id"] for r in body if r["stock_code"] == "600519")
        patched = client.patch(f"/api/reports/{note_id}", json={"user_note": "表单备注"})
        assert patched.status_code == 200
        assert patched.json()["user_note"] == "表单备注"

        filt = client.post(
            "/api/stock-lists/filter-from-reports",
            json={
                "name": "表单筛选清单",
                "signal": "买入",
                "min_score": 0,
                "min_confidence": 0.5,
                "prompt_version_id": pid,
                "result_filename": "results_qa_form.csv",
            },
        )
        assert filt.status_code == 200, filt.text
        assert filt.json()["stock_count"] == 1

        lists = client.get("/api/stock-lists").json()
        lst = next(x for x in lists if x["name"] == "表单筛选清单")
        exp = client.get(f"/api/stock-lists/{lst['id']}/export")
        assert exp.status_code == 200
        exp_text = exp.text.lstrip("\ufeff")
        assert "600519" in exp_text
        assert "000858" not in exp_text

        # \u62a5\u544a\u5bfc\u51fa\u6309\u8bf7\u6c42\u987a\u5e8f\u3001\u91cd\u590d id \u53ea\u51fa\u4e00\u884c
        exported = client.post("/api/reports/export-csv", json={"report_ids": [ids[1], ids[0], ids[1]]})
        assert exported.status_code == 200
        rows = exported.text.lstrip("\ufeff").strip().splitlines()[1:]
        assert [line.split(",")[0] for line in rows] == ["000858", "600519"]

        # \u6279\u91cf\u5220\u9664\uff1a\u4e00\u6b21\u8bf7\u6c42\u5220\u591a\u6761\uff0c\u4e0d\u5b58\u5728\u7684 id \u5ffd\u7565
        assert client.post("/api/reports/bulk-delete", json={"report_ids": []}).status_code == 400
        gone = client.post("/api/reports/bulk-delete", json={"report_ids": [ids[0], ids[1], 999999]})
        assert gone.status_code == 200
        assert gone.json()["deleted"] == 2
        assert client.get(f"/api/reports/{ids[0]}").status_code == 404
    finally:
        if csv_path is not None and csv_path.exists():
            csv_path.unlink()

