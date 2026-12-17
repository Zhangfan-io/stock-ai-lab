from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field, field_validator


class PromptVersionCreate(BaseModel):
    version: str
    name: str
    template: str
    model_name: str = "deepseek-v4-pro"
    temperature: float = Field(default=0.1, ge=0, le=2)
    top_p: float = Field(default=1.0, ge=0, le=1)
    max_tokens: int = Field(default=128000)
    web_search: bool = False
    deep_think: bool = True
    status: str = Field(default="draft", pattern="^(draft|active|archived)$")
    is_active: bool = False


class StockImportText(BaseModel):
    content: str
    list_name: str | None = None
    description: str | None = None
    list_id: int | None = None
    append_to_list: bool = False


class StockListCreate(BaseModel):
    name: str = Field(min_length=1)
    description: str | None = None
    stock_ids: list[int] = []
    source: str = "manual"

    @field_validator("name")
    @classmethod
    def strip_list_name(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("列表名称不能为空")
        return s


class StockListUpdate(BaseModel):
    """只改给了的字段。"""

    name: str | None = None
    description: str | None = None

    @field_validator("name")
    @classmethod
    def strip_list_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("列表名称不能为空")
        return s


class BatchAnalyzeRequest(BaseModel):
    prompt_version_id: int
    stock_ids: list[int] = Field(min_length=1)
    analysis_cutoff: datetime | None = None

    @field_validator("stock_ids")
    @classmethod
    def validate_batch_stock_limit(cls, v: list[int]) -> list[int]:
        from app.config import get_settings

        unique = list(dict.fromkeys(v))
        max_n = get_settings().max_batch_analyze_stocks
        if max_n is not None and len(unique) > max_n:
            raise ValueError(f"批量分析最多允许 {max_n} 只股票（AI token 成本控制）")
        return unique


class FilterListRequest(BaseModel):
    name: str = Field(min_length=1)
    signal: str | None = None
    min_confidence: float | None = Field(default=None, ge=0, le=1)
    min_score: float | None = None
    prompt_version_id: int | None = None
    result_filename: str | None = None

    @field_validator("name")
    @classmethod
    def strip_filter_list_name(cls, v: str) -> str:
        s = (v or "").strip()
        if not s:
            raise ValueError("列表名称不能为空")
        return s


class ReportNotePatch(BaseModel):
    user_note: str | None = None


class StockIdsPayload(BaseModel):
    stock_ids: list[int] = []


class ReportIdsPayload(BaseModel):
    report_ids: list[int] = []


class ManualBacktestRequest(BaseModel):
    report_id: int
    holding_period_type: str = Field(pattern="^(trading|workday|fixed|calendar)$")
    holding_period_value: int = Field(ge=1, le=365)
    buy_trade_date: date | None = None
    exit_trade_date: date | None = None
    benchmark_code: str | None = None
