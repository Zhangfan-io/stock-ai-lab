"""前端纯函数行为测试：在 Node 里执行 app.js（桩掉 DOM），并与后端同名规则对拍。无 node 时跳过。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.utils import normalize_zh_a_stock_code_6digit, signal_from_composite_score

APP_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 才能执行前端脚本")

_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const stubEl = () => ({ value: '', textContent: '', innerHTML: '', style: {}, classList: { add() {}, remove() {}, toggle() {} },
  addEventListener() {}, querySelectorAll: () => [], querySelector: () => null, options: [] });
const document = { addEventListener() {}, getElementById: () => null, querySelectorAll: () => [], querySelector: () => null,
  createElement: stubEl };
const ctx = vm.createContext({ document, window: {}, console, setTimeout, clearTimeout, setInterval, clearInterval,
  URLSearchParams, Intl, Date, Map, Set, Number, String, Math, JSON, Array, Object, RegExp, TextDecoder });
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);  // node -e 时首个额外参数在 argv[1]
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const out = {};
for (const [name, expr] of Object.entries(cases)) {
  try { out[name] = vm.runInContext(expr, ctx); } catch (e) { out[name] = { error: String(e) }; }
}
process.stdout.write(JSON.stringify(out));
"""


def _run(cases: dict[str, str]) -> dict:
    proc = subprocess.run(
        [NODE, "-e", _HARNESS, str(APP_JS)],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


CODES = ["600519", "sh600519", "SZ000001", "2594", "600519.0", "bj830799", "  000858 ", "1234567"]


def test_js_code_normalizer_matches_backend():
    out = _run({c: f"btNormalizeCode({json.dumps(c)})" for c in CODES})
    for c in CODES:
        assert out[c] == normalize_zh_a_stock_code_6digit(c), c
    assert _run({"x": "btNormalizeCode('abc')"})["x"] == ""


SCORES = [0, 44.9, 45, 64.9, 65, 100, None, "", "  ", "70%", " 50 ", "abc", True, False]


def test_js_signal_bands_match_backend():
    out = _run({str(i): f"signalFromCompositeScore({json.dumps(s)})" for i, s in enumerate(SCORES)})
    for i, s in enumerate(SCORES):
        assert out[str(i)] == signal_from_composite_score(s), repr(s)


def test_js_buy_and_mismatch_rules_match_backend():
    from app.utils import is_scorecard_buy, is_signal_score_mismatch

    pairs = [("买入", 70), ("买入", 60), ("买入", None), ("买入", ""), ("持有", 50), ("持有", None), ("卖出", 30), (None, 70)]
    out = _run(
        {
            f"{i}": f"[isScorecardBuy({json.dumps(sig)}, {json.dumps(sc)}), isSignalScoreMismatch({json.dumps(sig)}, {json.dumps(sc)})]"
            for i, (sig, sc) in enumerate(pairs)
        }
    )
    for i, (sig, sc) in enumerate(pairs):
        assert out[str(i)] == [is_scorecard_buy(sig, sc), is_signal_score_mismatch(sig, sc)], (sig, sc)


def test_js_csv_parsing_quotes_bom_and_delimiters():
    out = _run(
        {
            "quoted": 'parseCsvRecords(\'\\ufeff代码,名称\\n600519,"贵州,茅台"\\n\')',
            "tab": "parseTextToStocks('600519\\t贵州茅台\\n000858\\t五粮液')",
            "header": "parseTextToStocks('股票代码,股票名称\\nsh600519,茅台\\n600519,重复')",
            "result_rows": "parseResultCsvRows('代码,名称,评分\\n600519,茅台,88\\n000858,五粮液,')",
        }
    )
    assert out["quoted"] == [["代码", "名称"], ["600519", "贵州,茅台"]]
    assert out["tab"] == [{"code": "600519", "name": "贵州茅台"}, {"code": "000858", "name": "五粮液"}]
    assert out["header"] == [{"code": "600519", "name": "茅台"}]
    assert out["result_rows"] == [
        {"symbol": "600519", "name": "茅台", "composite_score": 88},
        {"symbol": "000858", "name": "五粮液", "composite_score": None},
    ]


def test_js_unified_csv_builder_roundtrips_through_parser():
    expr = """(() => {
      const rows = [{ stock_code: '600519', stock_name: '贵州,茅台', signal: '买入', composite_score: 88,
        confidence: 0.7, prompt_version: 'v1', generated_at: '2026-01-02 10:00:00', status: 'completed',
        report_id: 5, user_note: '含"引号"' }];
      return parseCsvRecords(btBuildUnifiedCsvFromRows(rows));
    })()"""
    out = _run({"rt": expr})["rt"]
    assert out[0][:3] == ["代码", "名称", "信号"]
    assert out[1] == ["600519", "贵州,茅台", "买入", "88", "0.7", "v1", "2026-01-02 10:00:00", "completed", "5", '含"引号"']


def test_js_compare_rows_flag_disagreement_first():
    expr = """buildCompareLiveRows([
      { rows: [ { stock_id: 1, stock_code: '600001', status: 'completed', signal: '买入' },
                { stock_id: 2, stock_code: '600002', status: 'completed', signal: '持有' } ] },
      { rows: [ { stock_id: 1, stock_code: '600001', status: 'completed', signal: '买入' },
                { stock_id: 2, stock_code: '600002', status: 'completed', signal: '卖出' } ] },
    ]).map(r => [r.code, r.disagree])"""
    assert _run({"rows": expr})["rows"] == [["600002", True], ["600001", False]]


def test_js_next_prompt_version_skips_taken():
    expr = """(() => {
      S.prompts = [{ version: 'v1.0.0' }, { version: 'v1.0.1' }, { version: 'exp' }];
      return [nextPromptVersion('v1.0.0'), nextPromptVersion('v2'), nextPromptVersion('exp'), nextPromptVersion('')];
    })()"""
    assert _run({"v": expr})["v"] == ["v1.0.2", "v3", "exp-2", "v2"]


def test_js_custom_weights_fill_unset_rows_with_remaining_share():
    expr = """(() => {
      S.btWeights = new Map([['a', 50], ['b', 20]]);
      const rows = [{ bt_key: 'a' }, { bt_key: 'b' }, { bt_key: 'c' }, { bt_key: 'd' }];
      const w = btEffectiveWeights(rows);
      S.btWeights = new Map([['a', 80], ['b', 40]]);
      const over = btEffectiveWeights(rows);
      return [[...w.values()], [...over.values()]];
    })()"""
    assert _run({"w": expr})["w"] == [[50, 20, 15, 15], [80, 40, 0, 0]]


def test_js_weight_column_is_appended_after_unified_columns():
    expr = """(() => {
      const rows = [{ bt_key: 'x', stock_code: '600519', stock_name: '茅台' }, { bt_key: 'y', stock_code: '000858', stock_name: '五粮液' }];
      const csv = btAppendWeightColumn(btBuildUnifiedCsvFromRows(rows), rows, new Map([['x', 60], ['y', 40]]));
      return parseCsvRecords(csv).map(r => [r[0], r[r.length - 1], r.length]);
    })()"""
    assert _run({"c": expr})["c"] == [["代码", "仓位", 11], ["600519", "60", 11], ["000858", "40", 11]]


def test_js_shanghai_day_key_uses_naive_utc():
    out = _run(
        {
            "late_utc": "reportGeneratedDayKeyShanghai('2026-05-07 16:30:00')",
            "early_utc": "reportGeneratedDayKeyShanghai('2026-05-07 15:59:00')",
            "fmt": "fmtDate('2026-05-07 16:30:00')",
        }
    )
    assert out == {"late_utc": "2026-05-08", "early_utc": "2026-05-07", "fmt": "2026-05-08 00:30"}
