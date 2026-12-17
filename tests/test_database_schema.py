"""建表与旧库补列：只补真正缺的列、可重复执行。"""

from __future__ import annotations

from sqlalchemy import create_engine, inspect, text

import app.models  # noqa: F401  — 注册全部表
from app.database import init_schema


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns(table)}


def test_init_schema_fresh_db_needs_no_alter(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}", future=True)
    assert init_schema(engine) == []
    assert {"user_note", "market_snapshot"} <= _columns(engine, "reports")


def test_init_schema_adds_missing_columns_to_old_db_once(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}", future=True)
    with engine.begin() as conn:
        # 老版本的表：缺 user_note / web_search / deep_think / 基准与买入列
        conn.execute(text(
            "CREATE TABLE prompt_versions (id INTEGER PRIMARY KEY, version VARCHAR(50) UNIQUE NOT NULL, "
            "name VARCHAR(200) NOT NULL, template TEXT NOT NULL, model_name VARCHAR(100) NOT NULL, "
            "temperature FLOAT NOT NULL, top_p FLOAT NOT NULL, max_tokens INTEGER NOT NULL, status VARCHAR(20) NOT NULL, "
            "is_active BOOLEAN NOT NULL, created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "INSERT INTO prompt_versions VALUES (1, 'v0', 'old', 't', 'm', 0.1, 1.0, 100, 'draft', 0, "
            "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        ))
        conn.execute(text(
            "CREATE TABLE reports (id INTEGER PRIMARY KEY, stock_id INTEGER NOT NULL, prompt_version_id INTEGER NOT NULL, "
            "batch_job_id INTEGER, status VARCHAR(20) NOT NULL, raw_report TEXT, parsed_payload JSON, signal VARCHAR(20), "
            "confidence FLOAT, error_message TEXT, generated_at DATETIME NOT NULL, market_data_cutoff DATETIME NOT NULL, "
            "buy_trade_date DATE, buy_price FLOAT, market_snapshot JSON)"
        ))
        conn.execute(text(
            "CREATE TABLE backtest_results (id INTEGER PRIMARY KEY, report_id INTEGER NOT NULL, "
            "holding_period_type VARCHAR(20) NOT NULL, holding_period_value INTEGER NOT NULL, status VARCHAR(20) NOT NULL, "
            "exit_trade_date DATE, exit_price FLOAT, return_pct FLOAT, calculated_at DATETIME, error_message TEXT)"
        ))

    added = init_schema(engine)
    assert sorted(added) == sorted([
        "reports.user_note",
        "prompt_versions.web_search",
        "prompt_versions.deep_think",
        "backtest_results.benchmark_return_pct",
        "backtest_results.buy_trade_date",
        "backtest_results.buy_price",
    ])
    with engine.connect() as conn:
        row = conn.execute(text("SELECT web_search, deep_think FROM prompt_versions WHERE id = 1")).one()
    assert tuple(row) == (0, 1)  # 老数据按默认值补齐
    assert init_schema(engine) == []  # 再跑一次什么也不做
