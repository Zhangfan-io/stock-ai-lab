"""parse_signal_payload：稳健 JSON 与 composite_score 降级提取。"""

from __future__ import annotations

from app.utils import parse_signal_payload


def test_parse_prefers_closed_fenced_json() -> None:
    text = """前言
```json
{"symbol":"600000","composite_score":72,"signal":"持有"}
```
END_OF_REPORT"""
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 72
    assert sig == "持有"
    assert conf is None
    assert pay.get("_signal_score_mismatch") is True


def test_parse_unclosed_fence_to_end_of_report() -> None:
    text = """```json
{
  "symbol": "600584 长电科技",
  "composite_score": 41,
  "ai_confidence": "高",
  "reason": "short"
}
END_OF_REPORT"""
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 41
    assert sig == "卖出"


def test_balanced_brace_reason_with_close_brace_inside() -> None:
    """reason 内含字面 ``}`` 时旧版非贪婪正则会截断；平衡扫描应能解析。"""
    text = '{"composite_score": 55, "reason": "x}y", "symbol": "1"}'
    _sig, _conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 55


def test_smart_quotes_repair_then_loads() -> None:
    # 弯引号结束 reason，严格 json 失败，修复后应成功
    raw = '{"symbol":"x","composite_score":63,"reason":"hello\u201d}'
    _sig, _conf, pay = parse_signal_payload(raw)
    assert pay.get("composite_score") == 63
    assert pay.get("reason") == "hello"


def test_fallback_regex_when_json_broken() -> None:
    text = """胡言乱语 { not json
然后模型写了分数 composite_score： 58 分
"""
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 58
    assert sig == "持有"
    assert conf is None


def test_fallback_last_composite_score_wins() -> None:
    text = '"composite_score": 10\n...\n"composite_score": 49'
    _s, _c, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 49


def test_placeholder_zero_to_hundred_not_used_as_score() -> None:
    text = '说明 composite_score: 0-100 为占位\n```json\n{"symbol":"x","composite_score": 51}\n```'
    _s, _c, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 51


def test_placeholder_fullwidth_tilde_range_not_used_as_zero() -> None:
    text = "composite_score：0～100 整数\n不要把范围当分数"
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") is None
    assert sig is None
    assert conf is None


def test_trailing_comma_repair() -> None:
    text = '{"composite_score": 44, "symbol": "a",}'
    _s, _c, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 44


def test_parse_ai_confidence_high_not_overwritten_by_score() -> None:
    text = """```json
{"symbol":"x","composite_score":41,"ai_confidence":"高","reason":"r"}
```
END_OF_REPORT"""
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 41
    assert sig == "卖出"
    assert conf == 0.85


def test_parse_explicit_signal_and_confidence() -> None:
    text = '{"signal":"买入","confidence":0.72,"composite_score":68}'
    sig, conf, pay = parse_signal_payload(text)
    assert sig == "买入"
    assert conf == 0.72
    assert pay.get("composite_score") == 68


def test_parse_confidence_72_means_percent_not_clamped_to_one() -> None:
    text = '{"signal":"持有","confidence":72,"composite_score":58}'
    sig, conf, pay = parse_signal_payload(text)
    assert sig == "持有"
    assert conf == 0.72
    assert pay.get("composite_score") == 58


def test_parse_confidence_chinese_alias_on_confidence_field() -> None:
    text = '{"signal":"卖出","confidence":"中","composite_score":40}'
    _sig, conf, _pay = parse_signal_payload(text)
    assert conf == 0.55


def test_parse_or_placeholder_signal_falls_back_to_score() -> None:
    text = '{"signal":"买入或持有或卖出","composite_score":41}'
    sig, _conf, _pay = parse_signal_payload(text)
    assert sig == "卖出"


def test_parse_ignores_pipe_placeholder_signal() -> None:
    text = '{"signal":"买入|持有|卖出","composite_score":70}'
    sig, _conf, _pay = parse_signal_payload(text)
    assert sig == "买入"


def test_parse_garbage_signal_falls_back_to_score() -> None:
    text = '{"signal":"whatever","composite_score":41}'
    sig, _conf, _pay = parse_signal_payload(text)
    assert sig == "卖出"


def test_parse_skips_prompt_schema_example_json() -> None:
    text = '{"symbol":"x","signal":"持有","confidence":0.55,"composite_score":55,"reason":"必须改写为本股理由"}'
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") is None
    assert sig is None
    assert conf is None


def test_parse_prefers_real_json_over_prompt_schema_example() -> None:
    text = """```json
{"symbol":"x","signal":"持有","confidence":0.55,"composite_score":55,"reason":"必须改写为本股理由"}
```
```json
{"symbol":"x","signal":"买入","confidence":0.8,"composite_score":71,"reason":"估值偏低"}
```
END_OF_REPORT"""
    sig, conf, pay = parse_signal_payload(text)
    assert pay.get("composite_score") == 71
    assert sig == "买入"
    assert conf == 0.8
