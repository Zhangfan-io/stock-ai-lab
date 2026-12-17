"""默认提示词与解析器、无未来信息约束对齐。"""

from __future__ import annotations

from app.services.ai_provider import AI_SYSTEM_PROMPT
from app.services.prompt_templates import (
    DEFAULT_PROMPT_TEMPLATE,
    is_factory_prompt_due_upgrade,
    is_legacy_unaligned_default_prompt,
)
from app.utils import parse_signal_payload, substitute_prompt_template_placeholders


def test_default_prompt_has_parser_contract_and_no_web_search_fiction():
    t = DEFAULT_PROMPT_TEMPLATE
    assert "{symbol}" in t
    assert "{data_text}" in t
    assert "END_OF_REPORT" in t
    assert '"signal"' in t
    assert '"confidence"' in t
    assert '"composite_score"' in t
    assert "无未来信息" in t
    assert "季报截面" in t
    assert "【数据缺失】" in t
    assert "行情结构化摘要" in t
    assert "四维独立" not in t
    assert '"signal": "买入|持有|卖出"' not in t
    assert "严禁雪球" not in t
    assert "九链并行" not in t
    assert "搜索范围" not in t
    assert "必须改写为本股理由" in t


def test_default_prompt_substitution_keeps_json_schema():
    out = substitute_prompt_template_placeholders(
        DEFAULT_PROMPT_TEMPLATE,
        {
            "symbol": "600000 浦发银行",
            "data_text": "PE(TTM)=5",
            "stock_code": "600000",
            "stock_name": "浦发银行",
            "latest_data": "PE(TTM)=5",
        },
    )
    assert "600000 浦发银行" in out
    assert "PE(TTM)=5" in out
    assert "{{" not in out
    assert "END_OF_REPORT" in out
    assert '"composite_score"' in out
    assert "0.55" in out


def test_filled_default_schema_is_parseable():
    text = """分析正文
```json
{"symbol": "600000 浦发银行", "signal": "持有", "confidence": 0.61, "composite_score": 58, "reason": "安全边际一般"}
```
END_OF_REPORT
"""
    sig, conf, pay = parse_signal_payload(text)
    assert sig == "持有"
    assert conf == 0.61
    assert pay.get("composite_score") == 58


def test_legacy_detector_true_only_for_old_default():
    old = "严禁雪球\n九链并行\n" + '{"ai_confidence": "高"}'
    assert is_legacy_unaligned_default_prompt(old) is True
    assert is_legacy_unaligned_default_prompt(DEFAULT_PROMPT_TEMPLATE) is False
    assert is_legacy_unaligned_default_prompt("自定义模板 {stock_code}") is False
    assert is_factory_prompt_due_upgrade(old) is True
    assert is_factory_prompt_due_upgrade(DEFAULT_PROMPT_TEMPLATE) is False
    dual = '四维独立 0-100\n"signal": "买入|持有|卖出"\n"confidence": 0-1'
    assert is_factory_prompt_due_upgrade(dual) is True
    assert is_legacy_unaligned_default_prompt(dual) is False


def test_system_prompt_requires_signal_fields():
    assert "无未来信息" in AI_SYSTEM_PROMPT
    assert "signal" in AI_SYSTEM_PROMPT
    assert "confidence" in AI_SYSTEM_PROMPT
    assert "composite_score" in AI_SYSTEM_PROMPT
    assert "END_OF_REPORT" in AI_SYSTEM_PROMPT
