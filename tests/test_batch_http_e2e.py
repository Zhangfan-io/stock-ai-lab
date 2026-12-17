"""
HTTP 级批量分析 E2E：同一 app 实例内顺序验证「正常完成」与「中途停止」。

会临时卸载全部 app.* 子模块并设置独立 DATABASE_URL（避免与先加载的 ORM Base 混用）。
推荐单独执行：  pytest tests/test_batch_http_e2e.py -v
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pandas as pd
import pytest


def _reload_app_modules() -> None:
    """卸载所有 app.* 子模块，避免与其它测试已加载的 Base/Engine 混用。"""
    for key in list(sys.modules):
        if key != "app" and key.startswith("app."):
            sys.modules.pop(key, None)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_batch_http_complete_then_stop_mid_run(tmp_path, monkeypatch):
    dbf = tmp_path / "batch_e2e.db"
    db_url = "sqlite:///" + str(dbf.resolve()).replace("\\", "/")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("MAX_CONCURRENT_ANALYSIS", "1")
    monkeypatch.chdir(PROJECT_ROOT)
    (tmp_path / "data" / "batch_results").mkdir(parents=True, exist_ok=True)

    from app.config import get_settings

    get_settings.cache_clear()
    _reload_app_modules()

    from fastapi.testclient import TestClient

    from app.main import analysis_service, app

    def async_resume(batch_id: int) -> None:
        """与生产一致：后台跑 _run_batch，否则 Starlette 会在同一请求线程里跑完全部股票，无法中途 POST stop。"""

        def run() -> None:
            with analysis_service._lock:
                if batch_id in analysis_service._active_batches:
                    return
                analysis_service._active_batches.add(batch_id)
            try:
                analysis_service._run_batch(batch_id)
            finally:
                with analysis_service._lock:
                    analysis_service._active_batches.discard(batch_id)

        threading.Thread(target=run, name=f"batch-{batch_id}", daemon=True).start()

    monkeypatch.setattr(analysis_service, "resume_batch", async_resume)
    # 维护环会拿真实行情跑自动回测：测试里关掉，保持不出网。
    monkeypatch.setattr(analysis_service, "_maintenance_loop", lambda: None)

    ai = analysis_service.ai_provider

    def fast_ai(prompt, market_context, **kwargs):
        return (
            "过程\n```json\n"
            '{"signal":"持有","confidence":0.66,"composite_score":52}\n'
            "```\n"
        )

    monkeypatch.setattr(ai, "generate_report", fast_ai)

    from app.services import report_export as rp
    from app.services.stock_think_info_fetcher import StockThinkInfoFetcher

    monkeypatch.setattr(rp, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(rp, "_batch_results_db_namespace", lambda: None)

    def fake_collect(self, symbol, cname, ref_end=None, **kwargs):
        df = pd.DataFrame(
            {
                "日期": pd.to_datetime(["2026-01-02", "2026-01-03"]),
                "开盘": [10.0, 10.1],
                "收盘": [10.05, 10.2],
                "最高": [10.1, 10.25],
                "最低": [9.95, 10.0],
                "成交量": [1_000_000, 1_100_000],
            }
        )
        basic = {
            "股票代码": symbol,
            "股票简称": cname,
            "总市值": 1e9,
            "市盈率-动态": 10.0,
            "市净率": 1.2,
            "行业": "测",
        }
        return f"# 处理后 {symbol}\n", f"# RAW {symbol}\n", {"daily": df, "basic_info": basic}

    monkeypatch.setattr(StockThinkInfoFetcher, "collect_raw_and_processed_text", fake_collect)

    with TestClient(app) as c:
        # ── A) 正常跑完 2 只 ─────────────────────────────────────
        r = c.post("/api/stocks/import-text", json={"content": "601101,E2E甲\n601102,E2E乙"})
        assert r.status_code == 200, r.text
        stocks = c.get("/api/stocks").json()
        ids2 = [s["id"] for s in stocks if s["code"] in ("601101", "601102")]
        assert len(ids2) == 2
        plist = c.get("/api/prompts").json()
        active = [p for p in plist if p.get("is_active")]
        pid = active[0]["id"] if active else plist[0]["id"]

        br = c.post("/api/analyze/batch", json={"prompt_version_id": pid, "stock_ids": ids2})
        assert br.status_code == 200, br.text
        bid_a = br.json()["id"]
        deadline = time.time() + 60
        final_a = None
        while time.time() < deadline:
            bl = c.get("/api/batches").json()
            cur = next((x for x in bl if x["id"] == bid_a), None)
            assert cur is not None
            if cur["status"] == "completed":
                final_a = cur
                break
            time.sleep(0.05)
        assert final_a is not None
        assert final_a["success_count"] == 2
        reps_a = c.get(f"/api/batches/{bid_a}/reports").json()
        assert len(reps_a) == 2
        assert all(x.get("status") == "completed" for x in reps_a)

        # ── B) 慢 AI + 中途停止 3 只 ─────────────────────────────
        import app.main as mainmod

        def slow_ai(prompt, market_context, **kwargs):
            time.sleep(2.0)
            return (
                "慢速\n```json\n"
                '{"signal":"持有","confidence":0.5,"composite_score":50}\n'
                "```\n"
            )

        monkeypatch.setattr(mainmod.analysis_service.ai_provider, "generate_report", slow_ai)

        r2 = c.post(
            "/api/stocks/import-text",
            json={"content": "601201,停甲\n601202,停乙\n601203,停丙"},
        )
        assert r2.status_code == 200, r2.text
        stocks2 = c.get("/api/stocks").json()
        ids3 = [s["id"] for s in stocks2 if s["code"] in ("601201", "601202", "601203")]
        assert len(ids3) == 3

        br2 = c.post("/api/analyze/batch", json={"prompt_version_id": pid, "stock_ids": ids3})
        assert br2.status_code == 200, br2.text
        bid_b = br2.json()["id"]
        time.sleep(0.08)
        sr = c.post(f"/api/batches/{bid_b}/stop", json={})
        assert sr.status_code == 200, sr.text

        deadline_b = time.time() + 90
        final_b = None
        while time.time() < deadline_b:
            bl = c.get("/api/batches").json()
            cur = next((x for x in bl if x["id"] == bid_b), None)
            assert cur is not None
            if cur["status"] in ("stopped", "completed"):
                final_b = cur
                break
            time.sleep(0.1)
        assert final_b is not None
        assert final_b["status"] == "stopped", final_b

        reps_b = c.get(f"/api/batches/{bid_b}/reports").json()
        cancelled = [x for x in reps_b if x.get("status") == "cancelled"]
        completed = [x for x in reps_b if x.get("status") == "completed"]
        assert len(completed) + len(cancelled) == 3
        assert len(cancelled) >= 1

        # ── C) 重跑被取消的报告：原批次续跑到全部完成 ─────────────
        assert c.post("/api/batches/999999/retry").status_code == 404
        rr = c.post(f"/api/batches/{bid_b}/retry")
        assert rr.status_code == 200, rr.text
        assert rr.json()["requeued"] == len(cancelled)
        busy = c.post(f"/api/batches/{bid_b}/retry")
        assert busy.status_code == 409, busy.text

        deadline_c = time.time() + 90
        final_c = None
        while time.time() < deadline_c:
            cur = next(x for x in c.get("/api/batches").json() if x["id"] == bid_b)
            if cur["status"] in ("completed", "stopped", "failed"):
                final_c = cur
                break
            time.sleep(0.1)
        assert final_c is not None and final_c["status"] == "completed", final_c
        assert final_c["completed_count"] == final_c["success_count"] == 3
        reps_c = c.get(f"/api/batches/{bid_b}/reports").json()
        assert all(x["status"] == "completed" for x in reps_c)
