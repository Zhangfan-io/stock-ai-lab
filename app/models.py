from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.utils import utcnow


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utcnow,
        onupdate=utcnow,
        nullable=False,
    )


class PromptVersion(Base, TimestampMixin):
    __tablename__ = "prompt_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    template: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    temperature: Mapped[float] = mapped_column(Float, default=0.1, nullable=False)
    top_p: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, default=128000, nullable=False)
    web_search: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    deep_think: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    reports: Mapped[list[Report]] = relationship(back_populates="prompt_version")
    batches: Mapped[list[BatchJob]] = relationship(back_populates="prompt_version")


class Stock(Base, TimestampMixin):
    __tablename__ = "stocks"
    __table_args__ = (UniqueConstraint("code", name="uq_stock_code"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    market: Mapped[str | None] = mapped_column(String(20))
    industry: Mapped[str | None] = mapped_column(String(100))

    reports: Mapped[list[Report]] = relationship(back_populates="stock")
    list_items: Mapped[list[StockListItem]] = relationship(back_populates="stock")


class StockList(Base, TimestampMixin):
    __tablename__ = "stock_lists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(30), default="manual", nullable=False)

    items: Mapped[list[StockListItem]] = relationship(back_populates="stock_list", cascade="all, delete-orphan")


class StockListItem(Base):
    __tablename__ = "stock_list_items"
    __table_args__ = (UniqueConstraint("stock_list_id", "stock_id", name="uq_stock_list_item"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stock_list_id: Mapped[int] = mapped_column(ForeignKey("stock_lists.id"), nullable=False)
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id"), nullable=False)

    stock_list: Mapped[StockList] = relationship(back_populates="items")
    stock: Mapped[Stock] = relationship(back_populates="list_items")


class BatchJob(Base, TimestampMixin):
    __tablename__ = "batch_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    prompt_version_id: Mapped[int] = mapped_column(ForeignKey("prompt_versions.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    total_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stop_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    current_stock_code: Mapped[str | None] = mapped_column(String(20))
    analysis_cutoff: Mapped[datetime | None] = mapped_column(DateTime)

    prompt_version: Mapped[PromptVersion] = relationship(back_populates="batches")
    reports: Mapped[list[Report]] = relationship(back_populates="batch_job")


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    stock_id: Mapped[int] = mapped_column(ForeignKey("stocks.id"), nullable=False)
    prompt_version_id: Mapped[int] = mapped_column(ForeignKey("prompt_versions.id"), nullable=False)
    batch_job_id: Mapped[int | None] = mapped_column(ForeignKey("batch_jobs.id"))
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    raw_report: Mapped[str | None] = mapped_column(Text)
    parsed_payload: Mapped[dict | None] = mapped_column(JSON)
    signal: Mapped[str | None] = mapped_column(String(20))
    confidence: Mapped[float | None] = mapped_column(Float)
    error_message: Mapped[str | None] = mapped_column(Text)
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    market_data_cutoff: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    buy_trade_date: Mapped[date | None] = mapped_column(Date)
    buy_price: Mapped[float | None] = mapped_column(Float)
    # AkShare 日线派生字段 + InfoFetcher/路径等分析归档（JSON；字段名 market_snapshot 为历史兼容）
    market_snapshot: Mapped[dict | None] = mapped_column(JSON)
    user_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    stock: Mapped[Stock] = relationship(back_populates="reports")
    prompt_version: Mapped[PromptVersion] = relationship(back_populates="reports")
    batch_job: Mapped[BatchJob | None] = relationship(back_populates="reports")
    backtests: Mapped[list[BacktestResult]] = relationship(back_populates="report", cascade="all, delete-orphan")


class BacktestResult(Base):
    __tablename__ = "backtest_results"
    __table_args__ = (
        UniqueConstraint(
            "report_id",
            "holding_period_type",
            "holding_period_value",
            name="uq_backtest_period",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("reports.id"), nullable=False)
    holding_period_type: Mapped[str] = mapped_column(String(20), nullable=False)
    holding_period_value: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    exit_trade_date: Mapped[date | None] = mapped_column(Date)
    exit_price: Mapped[float | None] = mapped_column(Float)
    return_pct: Mapped[float | None] = mapped_column(Float)
    benchmark_return_pct: Mapped[float | None] = mapped_column(Float)  # 新增字段：基准线收益率
    buy_trade_date: Mapped[date | None] = mapped_column(Date)
    buy_price: Mapped[float | None] = mapped_column(Float)
    calculated_at: Mapped[datetime | None] = mapped_column(DateTime)
    error_message: Mapped[str | None] = mapped_column(Text)

    report: Mapped[Report] = relationship(back_populates="backtests")
