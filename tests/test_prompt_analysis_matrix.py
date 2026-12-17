"""提示词 × 解析器系统性成绩单（不调真实模型）。

大项 A 提示词契约：无未来信息、数据块、分数档、禁止检索。
大项 B 解析边界：分数档、英文信号、置信度尺度、布尔陷阱。
大项 C 样例污染：填完占位的默认稿不能被当成一份「持有 55 分」结论。
大项 D 出厂升级指纹：只升级真正的出厂旧稿，半截自定义不动。
大项 E 数据块对齐：fetcher / AI 快照标题与提示词一致。
大项 F 系统默认：schema 关检索、SKIP_AI 桩可解析、系统消息与分数常数一致。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.ai_provider import AI_SYSTEM_PROMPT, SKIP_AI_STUB_REPORT
from app.services.prompt_templates import (
    APPENDED_SNAPSHOT_TITLE,
    DATA_TEXT_SECTION_TITLES,
    DEFAULT_PROMPT_TEMPLATE,
    FINANCIAL_FIELDS_NAMED_IN_PROMPT,
    is_factory_prompt_due_upgrade,
    is_legacy_unaligned_default_prompt,
)
from app.utils import (
    SIGNAL_BUY_MIN_SCORE,
    SIGNAL_HOLD_MIN_SCORE,
    is_scorecard_buy,
    is_signal_score_mismatch,
    parse_signal_payload,
    signal_from_composite_score,
    substitute_prompt_template_placeholders,
)

ROOT = Path(__file__).resolve().parents[1]
BUY = int(SIGNAL_BUY_MIN_SCORE)
HOLD = int(SIGNAL_HOLD_MIN_SCORE)


# ----- 大项 A 提示词契约 -----


def test_a_prompt_look_ahead_and_no_search_fiction():
    t = DEFAULT_PROMPT_TEMPLATE
    assert "无未来信息" in t
    assert "季报截面" in t
    assert "【数据缺失】" in t
    assert "禁止假装检索" in t or "禁止编造" in t
    for banned in ("严禁雪球", "九链并行", "搜索范围", "四维独立", "上网搜"):
        assert banned not in t


def test_a_prompt_score_bands_lock_to_parser_constants():
    t = DEFAULT_PROMPT_TEMPLATE
    assert f"≥{BUY}" in t
    assert f"{HOLD}～{BUY - 1}" in t
    assert f"<{HOLD}" in t
    assert "0-49 回避" not in t
    assert "可小仓" not in t
    assert AI_SYSTEM_PROMPT.count(f"≥{BUY}") == 1
    assert f"{HOLD}～{BUY - 1}" in AI_SYSTEM_PROMPT
    assert f"<{HOLD}" in AI_SYSTEM_PROMPT


def test_a_prompt_names_real_data_sections_and_financial_fields():
    t = DEFAULT_PROMPT_TEMPLATE
    for title in DATA_TEXT_SECTION_TITLES:
        assert title in t, title
    assert APPENDED_SNAPSHOT_TITLE in t
    for field in FINANCIAL_FIELDS_NAMED_IN_PROMPT:
        assert field in t, field


# ----- 大项 B 解析边界 -----


@pytest.mark.parametrize(
    "score, expected",
    [
        (BUY, "买入"),
        (BUY - 0.1, "持有"),
        (HOLD, "持有"),
        (HOLD - 0.1, "卖出"),
        (0, "卖出"),
        (100, "买入"),
        ("65", "买入"),
        ("44.9", "卖出"),
        (True, None),
        (False, None),
        (None, None),
        ("not-a-score", None),
    ],
)
def test_b_score_to_signal_boundaries(score, expected):
    assert signal_from_composite_score(score) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('{"signal":"buy","composite_score":40}', "买入"),
        ('{"signal":"SELL","composite_score":80}', "卖出"),
        ('{"signal":"Hold","composite_score":80}', "持有"),
        ('{"signal":"增持","composite_score":40}', "买入"),
        ('{"signal":"观望","composite_score":80}', "持有"),
    ],
)
def test_b_explicit_signal_aliases_win_over_score(raw, expected):
    sig, _c, _p = parse_signal_payload(raw)
    assert sig == expected


def test_b_boolean_composite_score_does_not_become_sell():
    sig, _c, pay = parse_signal_payload('{"signal":"whatever","composite_score": true}')
    assert pay.get("composite_score") is True
    assert sig is None


def test_b_confidence_zero_is_not_defaulted_to_half():
    _s, conf, _p = parse_signal_payload('{"signal":"卖出","confidence":0,"composite_score":10}')
    assert conf == 0.0


def test_b_confidence_percent_string_and_out_of_range():
    _s, conf, _p = parse_signal_payload('{"signal":"持有","confidence":"72%","composite_score":50}')
    assert conf == 0.72
    _s2, conf2, pay2 = parse_signal_payload('{"signal":"持有","confidence":150,"composite_score":50}')
    assert conf2 is None
    assert pay2.get("composite_score") == 50


def test_b_mismatched_explicit_signal_is_kept():
    """产品现状：显式 signal 优先。成绩单锁住，避免静默改成分数档。"""
    sig, _c, pay = parse_signal_payload('{"signal":"卖出","composite_score":80}')
    assert sig == "卖出"
    assert pay.get("composite_score") == 80


# ----- 大项 C 样例污染 -----


def _filled_default_prompt() -> str:
    return substitute_prompt_template_placeholders(
        DEFAULT_PROMPT_TEMPLATE,
        {
            "symbol": "600000 浦发银行",
            "data_text": '{"市盈率-TTM": 5.2, "净资产收益率(%)": 8.1}',
        },
    )


def test_c_substituted_default_prompt_is_not_a_fake_conclusion():
    filled = _filled_default_prompt()
    assert "600000 浦发银行" in filled
    assert "{{" not in filled
    sig, conf, pay = parse_signal_payload(filled)
    assert pay.get("composite_score") is None
    assert sig is None
    assert conf is None


def test_c_copied_example_numbers_without_reason_are_skipped():
    text = '{"symbol":"x","signal":"持有","confidence":0.55,"composite_score":55,"reason":""}'
    sig, conf, pay = parse_signal_payload(text)
    assert sig is None
    assert pay.get("composite_score") is None
    assert conf is None
    real = '{"signal":"持有","confidence":0.55,"composite_score":55,"reason":"安全边际一般"}'
    sig2, conf2, pay2 = parse_signal_payload(real)
    assert sig2 == "持有"
    assert conf2 == 0.55
    assert pay2.get("composite_score") == 55


def test_c_skip_ai_stub_parses_to_hold():
    sig, conf, pay = parse_signal_payload(SKIP_AI_STUB_REPORT)
    assert sig == "持有"
    assert conf == 0.5
    assert pay.get("composite_score") == 50


# ----- 大项 D 出厂升级指纹 -----


def test_d_partial_markers_do_not_count_as_factory():
    assert is_factory_prompt_due_upgrade("自定义：四维独立讨论，没有 JSON 占位") is False
    assert is_factory_prompt_due_upgrade('"signal": "买入|持有|卖出"\n只有这一行') is False
    assert is_legacy_unaligned_default_prompt("九链并行 但没有雪球也没有 ai_confidence") is False
    assert is_factory_prompt_due_upgrade(DEFAULT_PROMPT_TEMPLATE) is False


# ----- 大项 E 数据块对齐 -----


def test_e_fetcher_still_emits_listed_section_titles():
    src = (ROOT / "app" / "services" / "stock_think_info_fetcher.py").read_text(encoding="utf-8")
    for title in DATA_TEXT_SECTION_TITLES:
        assert f'_section("{title}"' in src, title
    keep = (ROOT / "app" / "services" / "stock_think_info_fetcher.py").read_text(encoding="utf-8")
    for field in FINANCIAL_FIELDS_NAMED_IN_PROMPT:
        assert field in keep, field


def test_e_ai_provider_appends_named_snapshot():
    src = (ROOT / "app" / "services" / "ai_provider.py").read_text(encoding="utf-8")
    assert APPENDED_SNAPSHOT_TITLE in src
    assert APPENDED_SNAPSHOT_TITLE in DEFAULT_PROMPT_TEMPLATE


# ----- 大项 F 系统默认 -----


def test_f_prompt_create_schema_disables_web_search():
    from app.schemas import PromptVersionCreate

    p = PromptVersionCreate(version="m", name="n", template="t")
    assert p.web_search is False
    assert p.deep_think is True


def test_f_persist_does_not_invent_hold_on_unparsed_signal():
    src = (ROOT / "app" / "services" / "analysis_service.py").read_text(encoding="utf-8")
    assert 'report.signal = signal or "持有"' not in src
    assert "report.signal = signal" in src


def test_f_orm_web_search_default_is_false():
    from app.models import PromptVersion

    assert PromptVersion.__table__.c.web_search.default.arg is False


# ----- 大项 G 成绩单不吃口头买入 -----


def test_g_mismatch_flag_on_conflicting_json():
    sig, _c, pay = parse_signal_payload('{"signal":"买入","composite_score":40}')
    assert sig == "买入"
    assert pay.get("_signal_score_mismatch") is True
    assert pay.get("_signal_from_score") == "卖出"


# ----- 大项 H 无未来信息快照 -----


def test_h_market_context_drops_bars_after_cutoff():
    from datetime import datetime

    import pandas as pd

    from app.utils import build_market_context_dict

    df = pd.DataFrame(
        {
            "日期": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-07"]),
            "开盘": [10.0, 11.0, 12.0],
            "收盘": [10.0, 11.0, 12.0],
            "最高": [10.0, 11.0, 12.0],
            "最低": [10.0, 11.0, 12.0],
            "成交量": [1.0, 1.0, 1.0],
        }
    )
    ctx = build_market_context_dict("000001", "测", datetime(2026, 1, 6, 15, 0), daily=df)
    blob = str(ctx.get("recent_prices") or "")
    assert "2026-01-07" not in blob
    assert ctx["technical"]["latest_close"] == 11.0


def test_h_recent_bars_are_compact_and_keep_missing_volume_null():
    """复权换算后的价带十几位小数：送模前取 3 位；日期只留日；量额取整，缺失给 null 而不是 0 或 NaN。"""
    from datetime import datetime

    import pandas as pd

    from app.utils import build_market_context_dict

    df = pd.DataFrame(
        {
            "日期": pd.to_datetime(["2026-01-05", "2026-01-06"]),
            "开盘": [41.50070221752904, 41.2],
            "收盘": [41.18842397043294, 41.3],
            "最高": [41.6, 41.3],
            "最低": [41.0, 41.3],
            "成交量": [70362967.0, float("nan")],
            "成交额": [2900310236.4, float("nan")],
        }
    )
    ctx = build_market_context_dict("000651", "测", datetime(2026, 1, 6, 15, 0), daily=df)
    first, last = ctx["recent_prices"]
    assert first == {
        "日期": "2026-01-05",
        "开盘": 41.501,
        "收盘": 41.188,
        "最高": 41.6,
        "最低": 41.0,
        "成交量": 70362967,
        "成交额": 2900310236,
    }
    assert last["成交量"] is None and last["成交额"] is None
    assert ctx["technical"]["latest_volume"] is None


def test_g_mismatch_recomputed_without_parse_stamp():
    assert is_signal_score_mismatch("买入", 40) is True
    assert is_signal_score_mismatch("买入", 40, payload={}) is True
    assert is_signal_score_mismatch("买入", 80) is False
    assert is_signal_score_mismatch("买入", None) is False
    assert is_signal_score_mismatch("买入", None, payload={"_signal_score_mismatch": True}) is True
    assert is_scorecard_buy("买入", 40) is False
    assert is_scorecard_buy("买入", 65) is True
    assert is_scorecard_buy("买入", None) is True
    assert is_scorecard_buy("持有", 80) is False


def test_g_list_api_exposes_mismatch_flag():
    src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    assert "is_signal_score_mismatch" in src
    assert "signal_score_mismatch" in src
    export_src = (ROOT / "app" / "services" / "report_export.py").read_text(encoding="utf-8")
    assert "is_signal_score_mismatch" in export_src
    js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert "signalBadgeHtml" in js
    assert "function isScorecardBuy" in js
    assert f"const SIGNAL_BUY_MIN_SCORE = {int(BUY)}" in js
    assert f"const SIGNAL_HOLD_MIN_SCORE = {int(HOLD)}" in js
    assert "分数档与信号不一致" in js
    assert "benchmark_return_pct" in src
    assert '"buy_trade_date"' in src or "buy_trade_date" in src
    analysis_src = (ROOT / "app" / "services" / "analysis_service.py").read_text(encoding="utf-8")
    assert 'report.signal = "卖出"' in analysis_src
    assert "prescreen_skip" in (ROOT / "app" / "services" / "prompt_stats.py").read_text(encoding="utf-8")
    assert "function trackedBatchIdsForStop" in js
    assert "个对照批次发送停止" in js
