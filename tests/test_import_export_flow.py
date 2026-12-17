"""统一清单 CSV / 股票导入 / 导出往返 / 前端 naive 解析对照。"""

from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import Base
from app.models import BatchJob, PromptVersion, Report, Stock, StockList  # noqa: F401
from app.services.csv_backtest import resolve_csv_portfolio_line_items
from app.services.report_export import (
    BATCH_RESULT_CSV_FIELDNAMES,
    batch_result_csv_row,
    render_unified_result_csv,
    rewrite_import_delimiters,
    unified_csv_row_stock_only,
    unified_result_csv_header_row,
)
from app.services.stock_service import StockService
from app.utils import normalize_zh_a_stock_code_6digit


@pytest.fixture
def db():
    import app.models  # noqa: F401  — 确保 BatchJob 等关系类已注册

    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    with Session() as s:
        yield s


@pytest.fixture
def svc():
    return StockService()


def _js_trim(s: str) -> str:
    """接近 JS String.trim：去 ASCII 空白，并去掉 BOM（Python strip 不会去掉 U+FEFF）。"""
    return (s or "").replace("\ufeff", "").strip()


def _js_rewrite_import_delimiters(text: str) -> str:
    if not text:
        return ""
    out = []
    for line in (text or "").splitlines():
        if "," in line:
            out.append(line)
        else:
            out.append(line.replace("\t", ",").replace("，", ","))
    return "\n".join(out)


def _js_parse_csv_records(text: str) -> list[list[str]]:
    """复刻 app.js parseCsvRecords（RFC4180 引号）。"""
    s = (text or "").replace("\ufeff", "", 1).replace("\r\n", "\n").replace("\r", "\n")
    records: list[list[str]] = []
    row: list[str] = []
    field = ""
    i = 0
    in_quotes = False
    while i < len(s):
        c = s[i]
        if in_quotes:
            if c == '"':
                if i + 1 < len(s) and s[i + 1] == '"':
                    field += '"'
                    i += 2
                    continue
                in_quotes = False
                i += 1
                continue
            field += c
            i += 1
            continue
        if c == '"':
            in_quotes = True
            i += 1
            continue
        if c == ",":
            row.append(field)
            field = ""
            i += 1
            continue
        if c == "\n":
            row.append(field)
            records.append(row)
            row = []
            field = ""
            i += 1
            continue
        field += c
        i += 1
    if in_quotes or field or row:
        row.append(field)
        records.append(row)
    return [r for r in records if any(str(cell or "").strip() for cell in r)]


def _js_normalize_code(raw: str) -> str:
    s = str(raw or "").strip().lower()
    for pref in ("sh", "sz", "bj"):
        if s.startswith(pref) and len(s) > len(pref):
            s = s[len(pref) :]
            break
    if __import__("re").fullmatch(r"\d+\.0+", s):
        s = s.split(".", 1)[0]
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return ""
    core = digits[-6:] if len(digits) > 6 else digits
    return core.zfill(6)


def _js_parse_result_csv_rows(text: str) -> list[dict]:
    """复刻修复后的 app.js parseResultCsvRows。"""
    records = _js_parse_csv_records(_js_rewrite_import_delimiters(text))
    if not records:
        return []
    header = [_js_trim(x).lower().replace('"', "") for x in records[0]]
    sym_keys = {"symbol", "stock_code", "code", "代码", "股票代码", "证券代码"}
    name_keys = {"name", "stock_name", "名称", "股票名称", "证券名称"}
    score_keys = {"composite_score", "score", "评分"}
    try:
        sym_idx = next(i for i, h in enumerate(header) if h in sym_keys)
    except StopIteration:
        return []
    name_idx = next((i for i, h in enumerate(header) if h in name_keys), -1)
    score_idx = next((i for i, h in enumerate(header) if h in score_keys), -1)
    rows = []
    for cols in records[1:]:
        raw = _js_trim(cols[sym_idx] if sym_idx < len(cols) else "")
        code = _js_normalize_code(raw)
        if not code:
            continue
        name = _js_trim(cols[name_idx] if name_idx >= 0 and name_idx < len(cols) else "")
        score = None
        if score_idx >= 0 and score_idx < len(cols):
            try:
                score = float(cols[score_idx])
            except ValueError:
                score = None
        rows.append({"symbol": code, "name": name, "composite_score": score})
    seen: set[str] = set()
    out = []
    for r in rows:
        if r["symbol"] in seen:
            continue
        seen.add(r["symbol"])
        out.append(r)
    return out


def test_unified_header_constant_matches_export():
    text = render_unified_result_csv([unified_csv_row_stock_only("600000", "浦发银行")])
    assert text.startswith("\ufeff")
    header = text.lstrip("\ufeff").splitlines()[0]
    assert header.split(",") == list(BATCH_RESULT_CSV_FIELDNAMES)
    assert BATCH_RESULT_CSV_FIELDNAMES == [
        "代码",
        "名称",
        "信号",
        "评分",
        "置信",
        "版本",
        "时间",
        "状态",
        "报告编号",
        "备注",
    ]


def test_header_detector_cn_en_bom():
    assert unified_result_csv_header_row(["代码", "名称"])
    assert unified_result_csv_header_row(["symbol", "name"])
    assert unified_result_csv_header_row(["stock_code", "stock_name"])
    assert unified_result_csv_header_row(["\ufeff代码", "名称"])
    assert unified_result_csv_header_row(["股票代码", "股票名称"])
    assert unified_result_csv_header_row(["证券代码", "证券名称"])
    assert not unified_result_csv_header_row(["foo", "bar"])


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("600519", "600519"),
        ("000858", "000858"),
        ("858", "000858"),
        ("sh600519", "600519"),
        ("sz000858", "000858"),
        ("bj430047", "430047"),
        ("SH600519", "600519"),
        ("  601318  ", "601318"),
    ],
)
def test_normalize_codes(raw, expected):
    assert normalize_zh_a_stock_code_6digit(raw) == expected


def test_normalize_excel_float_string():
    assert normalize_zh_a_stock_code_6digit("600519.0") == "600519"
    assert normalize_zh_a_stock_code_6digit("858.0") == "000858"
    assert normalize_zh_a_stock_code_6digit("600519.00") == "600519"


def test_parse_readme_paste(svc):
    text = "600519,贵州茅台\n000858,五粮液\n300750,宁德时代\n"
    assert svc._parse_stock_import_rows(text) == [
        ("600519", "贵州茅台"),
        ("000858", "五粮液"),
        ("300750", "宁德时代"),
    ]


def test_parse_name_omitted_and_blank_and_dupes(svc):
    text = "600519\n600519,贵州茅台\n\nnot-a-code\n000001,平安银行\n"
    assert svc._parse_stock_import_rows(text) == [("600519", "600519"), ("000001", "平安银行")]


def test_parse_chinese_comma_and_tsv(svc):
    assert svc._parse_stock_import_rows("600519，贵州茅台\n") == [("600519", "贵州茅台")]
    assert svc._parse_stock_import_rows("代码\t名称\n600519\t贵州茅台\n") == [("600519", "贵州茅台")]
    assert rewrite_import_delimiters("600519，贵州茅台") == "600519,贵州茅台"


def test_parse_unified_and_legacy_and_bom(svc):
    unified = render_unified_result_csv(
        [
            {
                **unified_csv_row_stock_only("600000", "浦发银行"),
                "信号": "买入",
                "评分": 80,
                "报告编号": 12,
            }
        ]
    )
    assert svc._parse_stock_import_rows(unified) == [("600000", "浦发银行")]
    bom_only = "\ufeff代码,名称\n000858,五粮液\n"
    assert svc._parse_stock_import_rows(bom_only) == [("000858", "五粮液")]


def test_parse_quoted_comma_in_name_backend_ok(svc):
    text = render_unified_result_csv([unified_csv_row_stock_only("600000", "测试,股份")])
    assert svc._parse_stock_import_rows(text) == [("600000", "测试,股份")]


def test_js_parse_quoted_comma_in_name_matches_backend(svc):
    text = render_unified_result_csv([unified_csv_row_stock_only("600000", "测试,股份")])
    backend = svc._parse_stock_import_rows(text)
    js_rows = _js_parse_result_csv_rows(text)
    assert backend == [("600000", "测试,股份")]
    assert js_rows[0]["name"] == "测试,股份"
    assert js_rows[0]["symbol"] == "600000"


def test_js_and_backend_accept_stock_code_header(svc):
    text = "股票代码,股票名称\n600519,贵州茅台\n"
    assert unified_result_csv_header_row(next(csv.reader(io.StringIO(text)))) is True
    js_rows = _js_parse_result_csv_rows(text)
    assert js_rows == [{"symbol": "600519", "name": "贵州茅台", "composite_score": None}]
    assert svc._parse_stock_import_rows(text) == [("600519", "贵州茅台")]

    sec = "证券代码,证券名称\n600519,贵州茅台\n"
    assert unified_result_csv_header_row(next(csv.reader(io.StringIO(sec)))) is True
    assert svc._parse_stock_import_rows(sec) == [("600519", "贵州茅台")]


def test_js_parse_skips_non_numeric_codes(svc):
    text = "代码,名称\nnot-a-code,假货\n600519,贵州茅台\n"
    assert svc._parse_stock_import_rows(text) == [("600519", "贵州茅台")]
    js_rows = _js_parse_result_csv_rows(text)
    assert js_rows == [{"symbol": "600519", "name": "贵州茅台", "composite_score": None}]


def test_import_from_text_creates_and_appends(db, svc):
    r1 = svc.import_from_text(db, "600519,贵州茅台\n000858,五粮液\n", "候选A", "d1")
    assert r1["created"] == 2
    assert r1["total"] == 2
    assert r1.get("list_id")
    lst = db.scalar(select(StockList).where(StockList.name == "候选A"))
    assert lst is not None
    assert lst.id == r1["list_id"]
    assert len(lst.items) == 2

    r2 = svc.import_from_text(
        db,
        "300750,宁德时代\n600519,茅台改名\n",
        "候选A",
        None,
        append_to_list=True,
    )
    db.expire_all()
    lst = db.scalar(select(StockList).where(StockList.name == "候选A"))
    assert r2["created"] == 1
    assert r2["added_to_list"] == 1
    maotai = db.scalar(select(Stock).where(Stock.code == "600519"))
    assert maotai.name == "茅台改名"
    assert len(lst.items) == 3


def test_import_duplicate_list_name_without_append_raises(db, svc):
    svc.import_from_text(db, "600000,浦发\n", "同名", None)
    with pytest.raises(ValueError, match="列表名称已存在"):
        svc.import_from_text(db, "600001,邯郸\n", "同名", None, append_to_list=False)


def test_import_from_csv_file_leading_zeros(db, svc):
    raw = "代码,名称\n000858,五粮液\n300750,宁德时代\n".encode("utf-8-sig")
    out = svc.import_from_file(db, "stocks.csv", raw, None)
    codes = {s["code"] for s in out["stocks"]}
    assert codes == {"000858", "300750"}


def test_import_from_csv_file_without_header(db, svc):
    out = svc.import_from_file(db, "bare.csv", "600001,邯郸钢铁\n".encode("utf-8-sig"), "无表头文件")
    assert [s["code"] for s in out["stocks"]] == ["600001"]
    assert [s["name"] for s in out["stocks"]] == ["邯郸钢铁"]
    assert out.get("list_id")
    assert out.get("added_to_list") == 1
    lst = db.scalar(select(StockList).where(StockList.name == "无表头文件"))
    assert lst is not None
    assert lst.id == out["list_id"]
    assert len(lst.items) == 1


def test_import_quoted_name_csv_file(db, svc):
    raw = '代码,名称\n600000,"测试,股份"\n'.encode("utf-8-sig")
    out = svc.import_from_file(db, "quoted.csv", raw, None)
    assert out["stocks"][0]["code"] == "600000"
    assert out["stocks"][0]["name"] == "测试,股份"


def test_import_gbk_csv_file(db, svc):
    raw = "代码,名称\n000001,平安银行\n".encode("gbk")
    out = svc.import_from_file(db, "gbk.csv", raw, None)
    assert out["stocks"][0]["code"] == "000001"
    assert out["stocks"][0]["name"] == "平安银行"


def test_filter_from_reports_rejects_empty(db, svc):
    with pytest.raises(ValueError, match="筛选结果为空"):
        svc.filter_from_reports(db, "空筛", "买入", None, None, None)


def test_filter_from_reports_includes_stock_only_codes(db, svc):
    st = Stock(code="000001", name="平安银行", market="SZ", industry=None)
    db.add(st)
    db.commit()
    lst = svc.filter_from_reports(
        db,
        "仅代码",
        None,
        None,
        None,
        None,
        extra_stock_ids=[st.id],
        restrict_to_ids=True,
    )
    assert [item.stock_id for item in lst.items] == [st.id]


def test_import_from_xlsx_integer_codes(db, svc):
    buf = io.BytesIO()
    pd.DataFrame({"代码": [858, 600519], "名称": ["五粮液", "贵州茅台"]}).to_excel(buf, index=False)
    out = svc.import_from_file(db, "stocks.xlsx", buf.getvalue(), "xlsx清单")
    codes = [s["code"] for s in out["stocks"]]
    assert codes == ["000858", "600519"]


def test_import_from_xlsx_and_csv_float_codes(db, svc):
    buf = io.BytesIO()
    pd.DataFrame({"代码": [600519.0, 858.0], "名称": ["贵州茅台", "五粮液"]}).to_excel(buf, index=False)
    out = svc.import_from_file(db, "floats.xlsx", buf.getvalue(), None)
    codes = [s["code"] for s in out["stocks"]]
    assert codes == ["600519", "000858"]

    raw = "代码,名称\n600519.0,贵州茅台\n858.0,五粮液\n".encode("utf-8-sig")
    out_csv = svc.import_from_file(db, "floats.csv", raw, None)
    csv_codes = [s["code"] for s in out_csv["stocks"]]
    assert csv_codes == ["600519", "000858"]


def test_export_list_roundtrip_unified_headers(db, svc):
    svc.import_from_text(db, "600519,贵州茅台\n000001,平安银行\n", "导出清单", None)
    lst = db.scalar(select(StockList).where(StockList.name == "导出清单"))
    csv_text = svc.export_list_csv(db, lst.id)
    header = csv_text.lstrip("\ufeff").splitlines()[0]
    cols = header.split(",")
    assert cols[:10] == list(BATCH_RESULT_CSV_FIELDNAMES)
    assert cols[10:] == ["30日", "档差"]
    again = svc._parse_stock_import_rows(csv_text)
    assert again == [("600519", "贵州茅台"), ("000001", "平安银行")]


def test_csv_backtest_resolves_report_id_and_code(db):
    pv = PromptVersion(
        version="t1",
        name="t",
        template="x",
        model_name="m",
        temperature=0.1,
        top_p=1.0,
        max_tokens=16,
        status="active",
        is_active=True,
    )
    db.add(pv)
    db.flush()
    st = Stock(code="600519", name="贵州茅台")
    db.add(st)
    db.flush()
    rep = Report(
        stock_id=st.id,
        prompt_version_id=pv.id,
        status="completed",
        signal="买入",
        confidence=0.8,
        parsed_payload={"composite_score": 88},
        market_data_cutoff=__import__("datetime").datetime(2026, 1, 1),
    )
    db.add(rep)
    db.commit()
    db.refresh(rep)

    unified = render_unified_result_csv([batch_result_csv_row(rep)])
    items, scores = resolve_csv_portfolio_line_items(db, unified)
    assert items == [{"kind": "report", "report_id": rep.id}]
    assert scores[rep.id] == 88.0

    orphan = render_unified_result_csv([unified_csv_row_stock_only("300750", "宁德时代")])
    items2, _ = resolve_csv_portfolio_line_items(db, orphan)
    assert items2[0]["kind"] == "stock"
    assert items2[0]["stock_code"] == "300750"


def test_csv_code_maps_to_same_signal_completed_not_newer_sell_or_failed(db):
    from datetime import datetime

    pv = PromptVersion(
        version="t-sig",
        name="t",
        template="x",
        model_name="m",
        temperature=0.1,
        top_p=1.0,
        max_tokens=16,
        status="active",
        is_active=True,
    )
    db.add(pv)
    db.flush()
    st = Stock(code="600519", name="贵州茅台")
    db.add(st)
    db.flush()
    buy = Report(
        stock_id=st.id,
        prompt_version_id=pv.id,
        status="completed",
        signal="买入",
        confidence=0.8,
        parsed_payload={"composite_score": 88},
        market_data_cutoff=datetime(2026, 1, 1),
        generated_at=datetime(2026, 1, 1, 10, 0, 0),
    )
    sell = Report(
        stock_id=st.id,
        prompt_version_id=pv.id,
        status="completed",
        signal="卖出",
        confidence=0.4,
        parsed_payload={"composite_score": 30},
        market_data_cutoff=datetime(2026, 1, 2),
        generated_at=datetime(2026, 1, 2, 10, 0, 0),
    )
    failed = Report(
        stock_id=st.id,
        prompt_version_id=pv.id,
        status="failed",
        signal="买入",
        confidence=None,
        parsed_payload=None,
        market_data_cutoff=datetime(2026, 1, 3),
        generated_at=datetime(2026, 1, 3, 10, 0, 0),
        error_message="x",
    )
    db.add_all([buy, sell, failed])
    db.commit()
    db.refresh(buy)
    db.refresh(sell)

    buy_csv = "代码,名称,信号,评分\n600519,贵州茅台,买入,91\n"
    items, scores = resolve_csv_portfolio_line_items(db, buy_csv)
    assert items == [{"kind": "report", "report_id": buy.id}]
    assert scores[buy.id] == 91.0

    sell_csv = "代码,名称,信号,评分\n600519,贵州茅台,卖出,30\n"
    items_s, _ = resolve_csv_portfolio_line_items(db, sell_csv)
    assert items_s == [{"kind": "report", "report_id": sell.id}]

    hold_csv = "代码,名称,信号,评分\n600519,贵州茅台,持有,50\n"
    items_h, _ = resolve_csv_portfolio_line_items(db, hold_csv)
    assert items_h[0]["kind"] == "stock"
    assert items_h[0]["stock_code"] == "600519"
    assert items_h[0]["signal"] == "持有"

    en_csv = "代码,名称,信号,评分\n600519,贵州茅台,buy,91\n"
    items_en, _ = resolve_csv_portfolio_line_items(db, en_csv)
    assert items_en == [{"kind": "report", "report_id": buy.id}]

    any_csv = "代码,名称,评分\n600519,贵州茅台,88\n"
    items_a, _ = resolve_csv_portfolio_line_items(db, any_csv)
    assert items_a == [{"kind": "report", "report_id": sell.id}]


def test_filter_route_skips_stock_only_rows_with_other_signal():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert "csv_sig != payload.signal" in src
    assert "payload.signal and csv_sig" in src


def test_csv_backtest_resolves_report_id_on_backtest_export_shape(db, svc):
    pv = PromptVersion(
        version="t-bt-csv",
        name="t",
        template="x",
        model_name="m",
        temperature=0.1,
        top_p=1.0,
        max_tokens=16,
        status="active",
        is_active=True,
    )
    db.add(pv)
    db.flush()
    st = Stock(code="600519", name="贵州茅台")
    db.add(st)
    db.flush()
    rep = Report(
        stock_id=st.id,
        prompt_version_id=pv.id,
        status="completed",
        signal="买入",
        confidence=0.8,
        parsed_payload={"composite_score": 70},
        market_data_cutoff=__import__("datetime").datetime(2026, 1, 1),
    )
    db.add(rep)
    db.commit()
    db.refresh(rep)

    header = list(BATCH_RESULT_CSV_FIELDNAMES) + [
        "权重百分比",
        "分配资金",
        "买入日",
        "卖出日",
        "收益率",
        "期末资金",
        "基准收益率",
    ]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerow(
        [
            "600519",
            "贵州茅台",
            "买入",
            "91",
            "",
            "",
            "",
            "",
            str(rep.id),
            "",
            "10",
            "10000",
            "2026-01-05",
            "2026-02-20",
            "5.5",
            "10550",
            "1.2",
        ]
    )
    writer.writerow(
        [
            "600000",
            "测试,股份",
            "持有",
            "50",
            "",
            "",
            "",
            "",
            "",
            "",
            "5",
            "5000",
            "2026-01-05",
            "2026-02-20",
            "1.0",
            "5050",
            "1.2",
        ]
    )
    text = "\ufeff" + buf.getvalue()
    assert svc._parse_stock_import_rows(text) == [
        ("600519", "贵州茅台"),
        ("600000", "测试,股份"),
    ]
    items, scores = resolve_csv_portfolio_line_items(db, text)
    assert items[0] == {"kind": "report", "report_id": rep.id}
    assert scores[rep.id] == 91.0
    assert items[1]["kind"] == "stock"
    assert items[1]["stock_code"] == "600000"
    assert items[1]["stock_name"] == "测试,股份"
    assert items[1]["composite_score"] == 50.0


def test_empty_import(db, svc):
    out = svc.import_from_text(db, "   \n\n", None, None)
    assert out["created"] == 0
    assert out["total"] == 0
    assert db.scalars(select(Stock)).all() == []


def test_batch_csv_time_is_shanghai():
    from datetime import datetime
    from types import SimpleNamespace

    stock = SimpleNamespace(code="600000", name="浦发")
    pv = SimpleNamespace(version="v1")
    rep = SimpleNamespace(
        stock=stock,
        signal="买入",
        parsed_payload={"composite_score": 80},
        confidence=0.9,
        prompt_version=pv,
        generated_at=datetime(2026, 9, 17, 8, 31, 19),
        status="completed",
        id=1,
        user_note="",
    )
    row = batch_result_csv_row(rep)
    assert row["时间"] == "2026-09-17 16:31:19"


def test_batch_results_dir_namespaces_non_app_sqlite(tmp_path, monkeypatch):
    from app.services import report_export as rexp

    monkeypatch.setattr(rexp, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(rexp, "_batch_results_db_namespace", lambda: "qa_tmp")
    d = rexp.batch_results_dir()
    assert d == tmp_path / "data" / "batch_results" / "qa_tmp"
    assert d.is_dir()


def test_batch_results_namespace_from_sqlite_url(monkeypatch):
    from app.services.report_export import _batch_results_db_namespace

    class _S:
        database_url = "sqlite:///C:/tmp/qa.db"

    monkeypatch.setattr("app.config.get_settings", lambda: _S())
    assert _batch_results_db_namespace() == "qa"

    class _App:
        database_url = "sqlite:///./data/app.db"

    monkeypatch.setattr("app.config.get_settings", lambda: _App())
    assert _batch_results_db_namespace() is None


def test_prompt_create_schema_defaults():
    from app.schemas import PromptVersionCreate

    p = PromptVersionCreate(version="qa-d", name="n", template="t")
    assert p.model_name == "deepseek-v4-pro"
    assert p.temperature == 0.1
    assert p.max_tokens == 128000
    assert p.web_search is False
