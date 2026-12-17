from __future__ import annotations

import csv
import io
from pathlib import Path

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session, defer, joinedload

from app.models import Report, Stock, StockList, StockListItem
from app.services.report_export import (
    REPORT_CSV_TAIL_FIELDNAMES,
    batch_result_csv_row,
    render_unified_result_csv,
    rewrite_import_delimiters,
    unified_csv_row_stock_only,
    unified_result_csv_header_row,
    unify_csv_row_for_read,
)
from app.utils import normalize_zh_a_stock_code_6digit


class StockService:
    def list_stocks(self, db: Session, search: str | None = None) -> list[Stock]:
        stmt = select(Stock).order_by(Stock.code)
        if search:
            like = f"%{search.strip()}%"
            stmt = stmt.where((Stock.code.like(like)) | (Stock.name.like(like)))
        return list(db.scalars(stmt).all())

    def import_from_text(
        self,
        db: Session,
        content: str,
        list_name: str | None,
        description: str | None,
        list_id: int | None = None,
        append_to_list: bool = False,
    ) -> dict:
        rows = self._parse_stock_import_rows(content)
        return self._import_code_name_rows(
            db, rows, list_name=list_name, description=description, list_id=list_id, append_to_list=append_to_list
        )

    def _import_code_name_rows(
        self,
        db: Session,
        rows: list[tuple[str, str]],
        *,
        list_name: str | None,
        description: str | None = None,
        list_id: int | None = None,
        append_to_list: bool = False,
    ) -> dict:
        stock_ids = []
        created = 0
        imported: list[dict] = []
        for code, name in rows:
            stock = db.scalar(select(Stock).where(Stock.code == code))
            if stock is None:
                stock = Stock(code=code, name=name)
                db.add(stock)
                db.flush()
                created += 1
            else:
                stock.name = name or stock.name
            stock_ids.append(stock.id)
            imported.append({"id": stock.id, "code": stock.code, "name": stock.name})
        payload_extra = {"stocks": imported, "stock_ids": stock_ids}
        unique_n = len(list(dict.fromkeys(stock_ids)))
        if list_id and stock_ids:
            added = self.add_stocks_to_list(db, list_id, stock_ids)
            db.commit()
            return {"created": created, "total": len(stock_ids), "list_id": list_id, "added_to_list": added, **payload_extra}
        if list_name and stock_ids:
            if append_to_list:
                existing_list = db.scalar(select(StockList).where(StockList.name == list_name))
                if existing_list is not None:
                    added = self.add_stocks_to_list(db, existing_list.id, stock_ids)
                    db.commit()
                    return {
                        "created": created,
                        "total": len(stock_ids),
                        "list_id": existing_list.id,
                        "added_to_list": added,
                        **payload_extra,
                    }
            created_list = self.create_list(db, list_name, stock_ids, description=description, source="import")
            return {
                "created": created,
                "total": len(stock_ids),
                "list_id": created_list.id,
                "added_to_list": unique_n,
                **payload_extra,
            }
        db.commit()
        return {"created": created, "total": len(stock_ids), **payload_extra}

    def import_from_file(
        self,
        db: Session,
        filename: str,
        file_bytes: bytes,
        list_name: str | None,
        list_id: int | None = None,
        append_to_list: bool = False,
    ) -> dict:
        suffix = Path(filename).suffix.lower()
        if suffix in {".xlsx", ".xls"}:
            frame = pd.read_excel(io.BytesIO(file_bytes), dtype=str)
            frame = frame.fillna("")
            rows = self._dataframe_to_code_name_rows(frame)
        else:
            # CSV/TXT 走与粘贴相同的解析（引号、无表头、中文逗号），避免 pandas 把首行当列名。
            rows = self._parse_stock_import_rows(self._decode_import_bytes(file_bytes))
        return self._import_code_name_rows(
            db,
            rows,
            list_name=list_name,
            description="文件导入",
            list_id=list_id,
            append_to_list=append_to_list,
        )

    def create_list(self, db: Session, name: str, stock_ids: list[int], description: str | None, source: str) -> StockList:
        stock_list = db.scalar(select(StockList).where(StockList.name == name))
        if stock_list is not None:
            raise ValueError("列表名称已存在")
        stock_list = StockList(name=name, description=description, source=source)
        db.add(stock_list)
        db.flush()
        for stock_id in dict.fromkeys(stock_ids):
            stock_list.items.append(StockListItem(stock_id=stock_id))
        db.commit()
        db.refresh(stock_list)
        return stock_list

    def update_list(
        self, db: Session, list_id: int, *, name: str | None = None, description: str | None = None
    ) -> StockList:
        """改清单名称 / 描述（``None`` 表示不改）。重名报错。"""
        stock_list = db.get(StockList, list_id)
        if stock_list is None:
            raise ValueError("股票列表不存在")
        if name is not None and name != stock_list.name:
            clash = db.scalar(select(StockList).where(StockList.name == name, StockList.id != list_id))
            if clash is not None:
                raise ValueError("列表名称已存在")
            stock_list.name = name
        if description is not None:
            stock_list.description = description.strip() or None
        db.commit()
        db.refresh(stock_list)
        return stock_list

    def add_stocks_to_list(self, db: Session, list_id: int, stock_ids: list[int]) -> int:
        stock_list = db.get(StockList, list_id)
        if stock_list is None:
            raise ValueError("股票列表不存在")
        existing = {item.stock_id for item in stock_list.items}
        added = 0
        for stock_id in dict.fromkeys(stock_ids):
            if stock_id in existing:
                continue
            db.add(StockListItem(stock_list_id=list_id, stock_id=stock_id))
            existing.add(stock_id)
            added += 1
        db.flush()
        return added

    def list_lists(self, db: Session) -> list[StockList]:
        stmt = select(StockList).options(joinedload(StockList.items).joinedload(StockListItem.stock)).order_by(StockList.updated_at.desc())
        return list(db.scalars(stmt).unique().all())

    def filter_from_reports(
        self,
        db: Session,
        name: str,
        signal: str | None,
        min_confidence: float | None,
        min_score: float | None,
        prompt_version_id: int | None,
        report_ids: list[int] | None = None,
        extra_stock_ids: list[int] | None = None,
        restrict_to_ids: bool = False,
    ) -> StockList:
        seen_codes = set()
        stock_ids: list[int] = []
        scan_reports = (not restrict_to_ids) or bool(report_ids)
        if scan_reports:
            stmt = (
                select(Report)
                .options(joinedload(Report.stock))
                .where(Report.status == "completed")
                .order_by(Report.generated_at.desc())
            )
            if report_ids:
                stmt = stmt.where(Report.id.in_(report_ids))
            if signal:
                stmt = stmt.where(Report.signal == signal)
            if min_confidence is not None:
                stmt = stmt.where(Report.confidence >= min_confidence)
            if min_score is not None:
                stmt = stmt.where(Report.parsed_payload["composite_score"].as_float() >= min_score)
            if prompt_version_id:
                stmt = stmt.where(Report.prompt_version_id == prompt_version_id)

            for report in db.scalars(stmt).all():
                if report.stock is None or report.stock.code in seen_codes:
                    continue
                seen_codes.add(report.stock.code)
                stock_ids.append(report.stock_id)

        for sid in extra_stock_ids or []:
            stock = db.get(Stock, sid)
            if stock is None or stock.code in seen_codes:
                continue
            seen_codes.add(stock.code)
            stock_ids.append(sid)

        if not stock_ids:
            raise ValueError("筛选结果为空，未创建清单")
        return self.create_list(db, name=name, stock_ids=stock_ids, description="来自分析结果文件筛选", source="analysis_filter")

    def export_list_csv(self, db: Session, stock_list_id: int) -> str:
        stock_list = db.scalar(
            select(StockList).options(joinedload(StockList.items).joinedload(StockListItem.stock)).where(StockList.id == stock_list_id)
        )
        if stock_list is None:
            raise ValueError("股票列表不存在")
        stocks = [item.stock for item in stock_list.items if item.stock is not None]
        latest: dict[int, Report] = {}
        if stocks:
            reports = db.scalars(
                select(Report)
                .options(
                    defer(Report.raw_report),
                    defer(Report.market_snapshot),
                    joinedload(Report.stock),
                    joinedload(Report.prompt_version),
                    joinedload(Report.backtests),
                )
                .where(Report.stock_id.in_([s.id for s in stocks]))
                .order_by(Report.generated_at.desc(), Report.id.desc())
            ).unique()
            for report in reports:
                latest.setdefault(report.stock_id, report)
        out_rows: list[dict[str, object]] = []
        for stock in stocks:
            report = latest.get(stock.id)
            if report is not None:
                out_rows.append(batch_result_csv_row(report))
            else:
                out_rows.append(unified_csv_row_stock_only(stock.code, stock.name or ""))
        return render_unified_result_csv(out_rows, extra_fieldnames=REPORT_CSV_TAIL_FIELDNAMES)

    @staticmethod
    def _decode_import_bytes(file_bytes: bytes) -> str:
        if not file_bytes:
            return ""
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                return file_bytes.decode(enc)
            except UnicodeDecodeError:
                continue
        return file_bytes.decode("utf-8", errors="replace")

    @staticmethod
    def _normalize_code_name_rows(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
        normalized: list[tuple[str, str]] = []
        for code, name in rows:
            try:
                code_n = normalize_zh_a_stock_code_6digit(code)
            except ValueError:
                continue
            normalized.append((code_n, (name or "").strip() or code_n))
        return StockService._dedupe_code_name_preserve_order(normalized)

    def _parse_stock_import_rows(self, content: str) -> list[tuple[str, str]]:
        text = rewrite_import_delimiters((content or "").strip())
        if not text:
            return []
        first_r = csv.reader(io.StringIO(text.splitlines()[0].strip()))
        try:
            first_cells = next(first_r)
        except StopIteration:
            return []
        if unified_result_csv_header_row(first_cells):
            reader = csv.DictReader(io.StringIO(text))
            out: list[tuple[str, str]] = []
            for raw in reader:
                row = unify_csv_row_for_read(raw)
                code = (row.get("symbol") or row.get("stock_code") or row.get("code") or "").strip()
                if not code:
                    continue
                name = (row.get("name") or row.get("stock_name") or "").strip() or code
                out.append((code, name))
            return self._normalize_code_name_rows(out)
        return self._parse_csv_text_no_header(text)

    def _parse_csv_text_no_header(self, content: str) -> list[tuple[str, str]]:
        reader = csv.reader(io.StringIO(content.strip()))
        rows = []
        for row in reader:
            cleaned = [cell.strip() for cell in row if cell and cell.strip()]
            if not cleaned:
                continue
            code = cleaned[0]
            name = cleaned[1] if len(cleaned) > 1 else code
            rows.append((code, name))
        return self._normalize_code_name_rows(rows)

    @staticmethod
    def _dedupe_code_name_preserve_order(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
        seen: set[str] = set()
        out: list[tuple[str, str]] = []
        for code, name in rows:
            if code in seen:
                continue
            seen.add(code)
            out.append((code, name))
        return out

    def _dataframe_to_code_name_rows(self, frame: pd.DataFrame) -> list[tuple[str, str]]:
        col_map: dict[str, str] = {}
        for c in frame.columns:
            col_map[str(c).strip().lower().lstrip("\ufeff")] = str(c)
        sym_col = None
        for key in ("symbol", "stock_code", "code", "代码", "股票代码", "证券代码"):
            if key in col_map:
                sym_col = col_map[key]
                break
        name_col = None
        for key in ("name", "stock_name", "名称", "股票名称", "证券名称"):
            if key in col_map:
                name_col = col_map[key]
                break
        rows: list[tuple[str, str]] = []
        if sym_col is not None:
            for _, row in frame.iterrows():
                code = StockService._raw_code_cell(row[sym_col])
                if not code or code.lower() == "nan":
                    continue
                name = StockService._raw_code_cell(row[name_col]) if name_col else code
                if name.lower() == "nan":
                    name = code
                rows.append((code, name if name else code))
            return self._normalize_code_name_rows(rows)
        # 无识别表头：pandas 会把第一行当成列名，把列名也当作一行数据
        header_cells = [StockService._raw_code_cell(c) for c in frame.columns]
        header_cells = [c for c in header_cells if c and c.lower() != "nan"]
        if header_cells:
            try:
                normalize_zh_a_stock_code_6digit(header_cells[0])
                code = header_cells[0]
                name = header_cells[1] if len(header_cells) > 1 else code
                rows.append((code, name))
            except ValueError:
                pass
        for _, row in frame.iterrows():
            values = [
                StockService._raw_code_cell(v)
                for v in row.tolist()
                if StockService._raw_code_cell(v) and StockService._raw_code_cell(v).lower() != "nan"
            ]
            if not values:
                continue
            code = values[0]
            name = values[1] if len(values) > 1 else code
            rows.append((code, name))
        return self._normalize_code_name_rows(rows)

    @staticmethod
    def _raw_code_cell(value: object) -> str:
        if value is None:
            return ""
        try:
            if pd.isna(value):
                return ""
        except Exception:
            pass
        if isinstance(value, bool):
            return str(value).strip()
        if isinstance(value, float) and value == int(value):
            return str(int(value))
        if isinstance(value, int):
            return str(value)
        return str(value).strip()
