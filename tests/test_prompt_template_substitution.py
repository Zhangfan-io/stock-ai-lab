"""substitute_prompt_template_placeholders：与 str.format 解耦，避免 JSON 示例中的花括号触发解析。"""

from app.utils import substitute_prompt_template_placeholders


def test_substitutes_known_placeholders() -> None:
    t = "股票 {symbol}，数据：{data_text}"
    out = substitute_prompt_template_placeholders(
        t,
        {"symbol": "600000 浦发银行", "data_text": "K线摘要"},
    )
    assert out == "股票 600000 浦发银行，数据：K线摘要"


def test_json_block_with_braces_and_embedded_placeholder() -> None:
    t = """正文 {symbol}
```json
{
  "symbol": "{symbol}",
  "composite_score": 0-100,
  "ai_confidence": "高/中/低",
  "reason": ""
}
```
"""
    out = substitute_prompt_template_placeholders(
        t,
        {"symbol": "600018 上港集团", "data_text": ""},
    )
    assert "600018 上港集团" in out
    assert '"composite_score": 0-100' in out
    assert "{symbol:" not in out  # 不应被误解析为 format spec


def test_unknown_placeholder_becomes_empty() -> None:
    t = "{symbol}{not_a_key}"
    out = substitute_prompt_template_placeholders(t, {"symbol": "X"})
    assert out == "X"


def test_collapses_double_braces_like_legacy_format() -> None:
    """仓库内默认提示词用 ``{{``/``}}`` 包住 JSON，折叠后占位符仍生效。"""
    t = '{{\n  "symbol": "{symbol}",\n  "composite_score": 0-100,\n}}'
    out = substitute_prompt_template_placeholders(t, {"symbol": "600000 X"})
    assert out.startswith('{\n  "symbol": "600000 X"')
    assert "{{" not in out


def test_brace_with_colon_not_treated_as_format_spec() -> None:
    """旧版 str.format 会把 ``{symbol: "x"}`` 中冒号后当作 format spec 并报错。"""
    t = '{symbol: "literal example"} and real {symbol}'
    out = substitute_prompt_template_placeholders(
        t,
        {"symbol": "600030 中信证券"},
    )
    assert '{symbol: "literal example"}' in out
    assert out.endswith("real 600030 中信证券")


def test_default_prompt_substitutes_and_keeps_json_contract() -> None:
    from app.services.prompt_templates import DEFAULT_PROMPT_TEMPLATE

    out = substitute_prompt_template_placeholders(
        DEFAULT_PROMPT_TEMPLATE,
        {"symbol": "600519 贵州茅台", "data_text": "估值截面"},
    )
    assert "600519 贵州茅台" in out
    assert "估值截面" in out
    assert "{{" not in out
    assert '"signal"' in out
    assert '"confidence"' in out
    assert '"composite_score"' in out
    assert "END_OF_REPORT" in out
    assert "无未来信息" in out
    assert "买入" in out
    assert "持有" in out
    assert "卖出" in out
    assert "四维独立" not in out

