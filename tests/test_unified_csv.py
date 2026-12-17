"""统一清单 CSV：解析与渲染（与批量/导出/导入一致）。"""

from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.report_export import BATCH_RESULT_CSV_FIELDNAMES, render_unified_result_csv, unified_csv_row_stock_only, unify_csv_row_for_read
from app.services.stock_service import StockService

BACKTEST_EXPORT_TAIL_HEADERS = [
    "权重百分比",
    "分配资金",
    "买入日",
    "卖出日",
    "收益率",
    "期末资金",
    "基准收益率",
]


def build_backtest_detail_csv_text(
    *,
    code: str = "600000",
    name: str = "测试,股份",
    signal: str = "买入",
    score: str = "88",
    report_id: str = "12",
    extra: list[str] | None = None,
) -> str:
    """统一 10 列 + 回测明细列，名称按 RFC4180 引号。"""
    header = list(BATCH_RESULT_CSV_FIELDNAMES) + BACKTEST_EXPORT_TAIL_HEADERS
    row = [
        code,
        name,
        signal,
        score,
        "",
        "",
        "",
        "",
        report_id,
        "",
        *(extra or ["10", "10000", "2026-01-05", "2026-02-20", "5.5", "10550", "1.2"]),
    ]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerow(row)
    return "\ufeff" + buf.getvalue()


def test_render_unified_csv_field_order():
    row = unified_csv_row_stock_only("600000", "浦发银行")
    text = render_unified_result_csv([row])
    header = text.lstrip("\ufeff").splitlines()[0]
    assert header == ",".join(BATCH_RESULT_CSV_FIELDNAMES)


def test_report_csv_tail_appends_ret30_and_mismatch():
    from types import SimpleNamespace

    from app.services.report_export import REPORT_CSV_TAIL_FIELDNAMES, batch_result_csv_row, render_unified_result_csv

    bt = SimpleNamespace(
        holding_period_type="trading",
        holding_period_value=30,
        status="completed",
        return_pct=12.34,
    )
    stock = SimpleNamespace(code="600000", name="浦发")
    pv = SimpleNamespace(version="v1")
    rep = SimpleNamespace(
        stock=stock,
        signal="买入",
        parsed_payload={"composite_score": 40},
        confidence=0.2,
        prompt_version=pv,
        generated_at=None,
        status="completed",
        id=9,
        user_note="",
        backtests=[bt],
    )
    row = batch_result_csv_row(rep)
    assert row["30日"] == 12.34
    assert row["档差"] == "1"
    text = render_unified_result_csv([row], extra_fieldnames=REPORT_CSV_TAIL_FIELDNAMES)
    header = text.lstrip("\ufeff").splitlines()[0].split(",")
    assert header[:10] == list(BATCH_RESULT_CSV_FIELDNAMES)
    assert header[10:] == ["30日", "档差"]
    assert "12.34" in text
    from app.services.stock_service import StockService

    assert StockService()._parse_stock_import_rows(text) == [("600000", "浦发")]


def test_unify_csv_row_fills_legacy_keys_from_chinese_headers():
    row = unify_csv_row_for_read({"代码": "600000", "名称": "浦发银行", "报告编号": "42"})
    assert row["symbol"] == "600000"
    assert row["name"] == "浦发银行"
    assert row["report_id"] == "42"


def test_parse_stock_rows_unified_then_legacy():
    svc = StockService()
    unified = (
        "代码,名称,信号,评分,置信,版本,时间,状态,报告编号,备注\n"
        "600000,浦发银行,持有,50,0.5,v1,2026-01-01,completed,1,\n"
    )
    assert svc._parse_stock_import_rows(unified) == [("600000", "浦发银行")]
    legacy_unified = (
        "symbol,name,composite_score,signal,confidence,status,report_id,"
        "prompt_version,generated_at,user_note\n"
        "600000,浦发银行,50,持有,0.5,completed,1,v1,2026-01-01,\n"
    )
    assert svc._parse_stock_import_rows(legacy_unified) == [("600000", "浦发银行")]
    legacy = "600001,甲公司\n600002,乙公司\n"
    assert svc._parse_stock_import_rows(legacy) == [("600001", "甲公司"), ("600002", "乙公司")]
    prefixed = "sh600519,贵州茅台\nsz000858,五粮液\n"
    assert svc._parse_stock_import_rows(prefixed) == [("600519", "贵州茅台"), ("000858", "五粮液")]


def test_parse_stock_rows_from_backtest_detail_csv():
    svc = StockService()
    text = build_backtest_detail_csv_text()
    header = text.lstrip("\ufeff").splitlines()[0]
    assert header.split(",")[:10] == list(BATCH_RESULT_CSV_FIELDNAMES)
    assert header.split(",")[10:] == BACKTEST_EXPORT_TAIL_HEADERS
    assert svc._parse_stock_import_rows(text) == [("600000", "测试,股份")]
    row = unify_csv_row_for_read(next(csv.DictReader(io.StringIO(text.lstrip("\ufeff")))))
    assert row["report_id"] == "12"
    assert row["composite_score"] == "88"
