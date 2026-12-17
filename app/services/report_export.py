"""落盘：行情 raw/processed 文本 + AI 完整回复 txt。

目录（默认项目根下 ``data``，不依赖进程 cwd；环境变量 ``APP_DATA_DIR`` 可改到别处，测试即靠它隔离）：
- 同一 **Asia/Shanghai** 日历日目录 ``data/{YYYY-MM-DD}/``，其下仅 ``info/``：
  - 行情：``{代码}_{简称}_rid{id}_01_RAW.txt`` / ``…_02_POST.txt``（前缀一致且带序号，便于按文件名排序时同报告聚在一起）；
  - AI 全文：``{代码}_{简称}_rid{id}_03_AI_{得分}.txt``（与 RAW/POST 同一文件夹；得分段与清单「评分」一致，如 ``088分`` / ``无得分``）。
- 批量结果 CSV：仅写入 ``data/batch_results/*.csv``（与清单导出、报告导出、回测导入共用同一套列；表头为中文，与前端报告表一致）。
"""

from __future__ import annotations

import csv
import io
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from app.branding import with_attribution
from app.models import Report
from app.utils import is_signal_score_mismatch, utcnow

# 统一结果清单 CSV（批量落盘、快照 API、报告导出、清单导出、回测/筛选解析）
# 前 10 列顺序与前端「分析报告」主列一致；扩展只能追加。
BATCH_RESULT_CSV_FIELDNAMES = [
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
# 报告导出/批量快照追加：与分析页「30日」列、成绩单档差同一口径。
REPORT_CSV_TAIL_FIELDNAMES = ("30日", "档差")

# 读入时：新表头（中文）→ 旧英文键，兼容历史英文表头 CSV。
UNIFIED_CSV_CN_TO_EN: tuple[tuple[str, str], ...] = (
    ("代码", "symbol"),
    ("股票代码", "symbol"),
    ("证券代码", "symbol"),
    ("名称", "name"),
    ("股票名称", "name"),
    ("证券名称", "name"),
    ("信号", "signal"),
    ("评分", "composite_score"),
    ("置信", "confidence"),
    ("版本", "prompt_version"),
    ("时间", "generated_at"),
    ("状态", "status"),
    ("报告编号", "report_id"),
    ("备注", "user_note"),
    # 回测台「自定义仓位」追加在 10 列之后
    ("仓位", "weight"),
    ("仓位%", "weight"),
)

_UNIFIED_CSV_HEADER_KEYS = frozenset(
    {
        "symbol",
        "stock_code",
        "code",
        "代码",
        "股票代码",
        "证券代码",
    }
)


def normalize_csv_row_keys(row: dict[str, str | None]) -> dict[str, str]:
    """DictReader 行：统一键名（小写、去 BOM），便于多来源 CSV 互操作。"""
    out: dict[str, str] = {}
    for k, v in row.items():
        if k is None:
            continue
        nk = str(k).strip().lower().lstrip("\ufeff").strip('"')
        out[nk] = ("" if v is None else str(v)).strip()
    return out


def unify_csv_row_for_read(row: dict[str, str | None]) -> dict[str, str]:
    """normalize 后回填英文键，便于解析逻辑同时支持中文表头与历史英文表头。"""
    r = normalize_csv_row_keys(row)
    for cn, en in UNIFIED_CSV_CN_TO_EN:
        cv = (r.get(cn) or "").strip()
        if cv and not (r.get(en) or "").strip():
            r[en] = cv
    return r


def rewrite_import_delimiters(text: str) -> str:
    """无英文逗号时把 Tab / 中文逗号当成分隔符，便于粘贴和 TSV。"""
    if not text:
        return ""
    out: list[str] = []
    for line in text.splitlines():
        if "," in line:
            out.append(line)
        else:
            out.append(line.replace("\t", ",").replace("，", ","))
    return "\n".join(out)


def unified_result_csv_header_row(first_row_cells: list[str]) -> bool:
    """首行是否为统一清单表头（英文 symbol/stock_code/code 或中文 代码/股票代码/证券代码）。"""
    n = [c.strip().lower().lstrip("\ufeff").strip('"') for c in first_row_cells]
    return any(cell in _UNIFIED_CSV_HEADER_KEYS for cell in n)


def render_unified_result_csv(
    rows: list[dict[str, object]],
    *,
    extra_fieldnames: tuple[str, ...] = (),
) -> str:
    """UTF-8 BOM + 表头，与批量结果文件一致。``extra_fieldnames`` 只能追加在 10 列之后。"""
    buf = io.StringIO()
    fieldnames = list(BATCH_RESULT_CSV_FIELDNAMES) + list(extra_fieldnames)
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return "\ufeff" + buf.getvalue()


def _naive_utc_to_shanghai_text(dt) -> str:
    """清单 CSV「时间」与界面报告表同一口径：naive UTC → Asia/Shanghai。"""
    if dt is None:
        return ""
    if getattr(dt, "tzinfo", None) is None:
        aware = dt.replace(tzinfo=ZoneInfo("UTC"))
    else:
        aware = dt
    local = aware.astimezone(ZoneInfo("Asia/Shanghai"))
    return local.strftime("%Y-%m-%d %H:%M:%S")


def _trading_n_day_return(report: Report, period: int = 30) -> float | str:
    for bt in getattr(report, "backtests", None) or []:
        try:
            if bt.holding_period_type != "trading" or int(bt.holding_period_value or 0) != period:
                continue
        except (TypeError, ValueError):
            continue
        if getattr(bt, "status", None) != "completed":
            continue
        ret = getattr(bt, "return_pct", None)
        if ret is None:
            continue
        try:
            return round(float(ret), 2)
        except (TypeError, ValueError):
            continue
    return ""


def batch_result_csv_row(report: Report) -> dict[str, object]:
    """单条 Report 对应一行批量结果 CSV（与前端分析报告列顺序、中文表头一致）。"""
    score = None
    payload = report.parsed_payload if isinstance(getattr(report, "parsed_payload", None), dict) else None
    if payload:
        score = payload.get("composite_score")
    mismatch = is_signal_score_mismatch(getattr(report, "signal", None), score, payload=payload)
    return {
        "代码": report.stock.code if report.stock else "",
        "名称": report.stock.name if report.stock else "",
        "信号": report.signal or "",
        "评分": score if score is not None else "",
        "置信": report.confidence if report.confidence is not None else "",
        "版本": report.prompt_version.version if report.prompt_version else "",
        "时间": _naive_utc_to_shanghai_text(report.generated_at),
        "状态": report.status,
        "报告编号": report.id,
        "备注": report.user_note or "",
        "30日": _trading_n_day_return(report, 30),
        "档差": "1" if mismatch else "",
    }


def unified_csv_row_stock_only(code: str, name: str) -> dict[str, object]:
    """清单中尚无报告时的占位行（回测按代码匹配同信号的最新已完成报告，否则按代码回测）。"""
    return {
        "代码": code,
        "名称": name or "",
        "信号": "",
        "评分": "",
        "置信": "",
        "版本": "",
        "时间": "",
        "状态": "",
        "报告编号": "",
        "备注": "",
    }


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _data_root() -> Path:
    """落盘根目录：``APP_DATA_DIR``，否则项目根下 ``data``。"""
    override = (os.getenv("APP_DATA_DIR") or "").strip()
    return Path(override) if override else _project_root() / "data"


def _batch_results_db_namespace() -> str | None:
    """非默认库写入子目录，避免测试/多库共用 ``batch_id=1`` 覆盖生产 ``results_*_batch1.csv``。"""
    try:
        from app.config import get_settings

        url = (get_settings().database_url or "").replace("\\", "/")
    except Exception:
        url = (os.getenv("DATABASE_URL") or "").replace("\\", "/")
    if not url.startswith("sqlite:///"):
        return None
    rest = url[len("sqlite:///") :]
    if not rest or rest == ":memory:" or rest.startswith("file:"):
        return None
    stem = Path(rest).stem.strip()
    if not stem or stem.lower() in {"app", "app.db"}:
        return None
    return _safe_name_segment(stem, 40)


def batch_results_dir() -> Path:
    """批量结果 CSV 目录：始终相对落盘根，避免 uvicorn 从其它 cwd 启动时写到别处。"""
    p = _data_root() / "batch_results"
    ns = _batch_results_db_namespace()
    if ns:
        p = p / ns
    p.mkdir(parents=True, exist_ok=True)
    return p


def _shanghai_now():
    """``utcnow()``（naive UTC）转到 Asia/Shanghai，与报告日期筛选口径一致。"""
    naive = utcnow()
    return naive.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Asia/Shanghai"))


def archive_calendar_day() -> str:
    """归档目录用的日历日 ``YYYY-MM-DD``（上海时区，不是 UTC 自然日）。"""
    return _shanghai_now().strftime("%Y-%m-%d")


def batch_snapshot_csv_path(prompt_version: str, batch_id: int) -> Path:
    """同一 batch 覆盖写同一文件，避免每次收尾都堆一份带时间戳的 CSV。"""
    ver = _safe_name_segment(prompt_version or "unknown", 40)
    return batch_results_dir() / f"results_{ver}_batch{int(batch_id)}.csv"


def _safe_name_segment(name: str, max_len: int = 48) -> str:
    """文件名用：去掉路径非法字符，保留中文等可读字符。"""
    t = re.sub(r'[/\\:*?"<>|]', "_", (name or "").strip())
    t = re.sub(r"\s+", "_", t)
    return (t[:max_len] or "未命名").strip("_") or "未命名"


def _archive_info_dir() -> Path:
    """当日归档根：``data/{上海日历日}/info/``（行情与 AI 文本共用同一日期、同一 info 目录）。"""
    p = _data_root() / archive_calendar_day() / "info"
    p.mkdir(parents=True, exist_ok=True)
    return p


def dir_from_market_io_paths(market_io_paths: dict | None) -> Path | None:
    """已写入的 RAW/POST 所在目录，供 AI txt 落在同一文件夹（避免跨日各写各的）。"""
    raw = (market_io_paths or {}).get("raw")
    if not raw:
        return None
    return Path(str(raw)).parent


def _stock_file_basename(stock_code: str, stock_name: str, report_id: int) -> str:
    """与 AI 报告文件名共用前缀：``{代码}_{简称}_rid{id}``。"""
    code_seg = str(stock_code or "").strip()
    slug = _safe_name_segment(stock_name, 48)
    return f"{code_seg}_{slug}_rid{int(report_id)}"


def _score_segment_for_filename(composite_score: int | float | None) -> str:
    """得分片段，写入文件名（含「分」便于肉眼识别）。"""
    if composite_score is None:
        return "无得分"
    try:
        v = float(composite_score)
        if abs(v - round(v)) < 1e-9:
            return f"{int(round(v)):03d}分"
        s = str(v).strip().replace(".", "点")[:12]
        return f"{s}分" if s else "无得分"
    except (TypeError, ValueError):
        return "无得分"


def write_market_io_files(
    report_id: int,
    stock_code: str,
    stock_name: str,
    raw_text: str,
    processed_text: str,
) -> dict[str, str]:
    """写入处理前（RAW）、处理后（POST）行情文本（路径键仍为 raw / processed 供 API 兼容）。"""
    d = _archive_info_dir()
    base = _stock_file_basename(stock_code, stock_name, report_id)
    raw_path = d / f"{base}_01_RAW.txt"
    proc_path = d / f"{base}_02_POST.txt"
    raw_path.write_text(with_attribution(raw_text), encoding="utf-8")
    proc_path.write_text(with_attribution(processed_text), encoding="utf-8")
    return {"raw": str(raw_path), "processed": str(proc_path)}


def write_analysis_result_txt(
    report_id: int,
    stock_code: str,
    stock_name: str,
    composite_score: int | float | None,
    full_response: str,
    *,
    out_dir: str | Path | None = None,
) -> str:
    """AI 完整回复 txt。默认与行情同目录；若传入 ``out_dir``（通常为 RAW/POST 父目录）则写入该处。"""
    dest = Path(out_dir) if out_dir else _archive_info_dir()
    dest.mkdir(parents=True, exist_ok=True)
    base = _stock_file_basename(stock_code, stock_name, report_id)
    score_part = _score_segment_for_filename(composite_score)
    fn = f"{base}_03_AI_{score_part}.txt"
    out_path = dest / fn
    out_path.write_text(with_attribution(full_response), encoding="utf-8")
    return str(out_path)
