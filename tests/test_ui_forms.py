"""页面表单契约：三台筛选字段、无障碍名称、导入/回测/提示词默认值对齐。"""

from __future__ import annotations

import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HTML = (PROJECT_ROOT / "app" / "templates" / "index.html").read_text(encoding="utf-8")
JS = (PROJECT_ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")

SIGNAL_OPTIONS = {"", "买入", "持有", "卖出"}
STATUS_VALUES = {"", "completed", "failed", "pending", "running"}
HOLDING_TYPES = {"trading", "workday", "calendar", "fixed"}


def _ids() -> set[str]:
    return set(re.findall(r'\bid="([^"]+)"', HTML))


def _select_option_values(select_id: str) -> list[str]:
    m = re.search(rf'<select[^>]*\bid="{re.escape(select_id)}"[^>]*>(.*?)</select>', HTML, re.S)
    assert m, f"missing select #{select_id}"
    vals: list[str] = []
    for om in re.finditer(r"<option([^>]*)>([^<]*)", m.group(1)):
        attrs, text = om.group(1), om.group(2).strip()
        vm = re.search(r'value="([^"]*)"', attrs)
        vals.append(vm.group(1) if vm else text)
    return vals


def _has_attr(element_id: str, attr: str, expected: str | None = None) -> bool:
    """匹配含该 id 的开标签；属性值里可能含 '>'，所以按 id= 定位后再读到下一个标签结束。"""
    idx = HTML.find(f'id="{element_id}"')
    if idx < 0:
        return False
    start = HTML.rfind("<", 0, idx)
    if start < 0:
        return False
    end = HTML.find(">", idx)
    if end < 0:
        return False
    # 若 '>' 落在属性值内，继续找到引号外的 '>'
    tag = HTML[start : end + 1]
    if tag.count('"') % 2 == 1:
        end2 = HTML.find(">", end + 1)
        if end2 > 0:
            tag = HTML[start : end2 + 1]
    if expected is None:
        return f"{attr}=" in tag
    return f'{attr}="{expected}"' in tag or f"{attr}='{expected}'" in tag


def test_core_form_ids_exist():
    ids = _ids()
    required = {
        "launch-prompt",
        "launch-cutoff",
        "analysis-list-select",
        "f-batch",
        "bt-granularity",
        "bt-list-select",
        "bt-weight-panel",
        "stock-search",
        "f-search",
        "f-signal",
        "f-min-score",
        "f-prompt",
        "f-status",
        "f-date-from",
        "f-date-to",
        "bt-f-signal",
        "bt-f-min-score",
        "bt-f-prompt",
        "bt-f-status",
        "bt-f-date-from",
        "bt-f-date-to",
        "bt-search",
        "bt-mode",
        "bt-buy-date",
        "bt-exit-date",
        "bt-n-days",
        "bt-capital",
        "bt-weight-mode",
        "bt-benchmark-code",
        "bt-csv-text",
        "report-note",
        "rbt-type",
        "rbt-buy-date",
        "rbt-exit-date",
        "rbt-days",
        "import-list-fields",
        "import-list-select",
        "import-list-name",
        "import-text",
        "import-excel-hint",
        "save-list-name",
        "new-list-name",
        "new-list-desc",
        "prompt-scorecard",
        "launch-prompt-b",
        "compare-batch-btn",
    }
    missing_html = required - ids
    assert not missing_html, missing_html
    # 去掉的重复入口不能回来：分析台导入、「从报告筛选」弹窗、导入弹窗的「系统文件」页签
    removed = {"analysis-import-btn", "filter-from-reports-btn", "modal-filter-reports", "fr-signal", "import-tab-files"}
    assert not (removed & ids), removed & ids
    assert 'id="pe-model"' in JS
    assert 'id="pe-temp"' in JS
    assert 'id="pe-tokens"' in JS
    assert 'id="pe-topp"' in JS
    assert 'id="pe-template"' in JS
    assert ">📂 导入<" in HTML


def test_filter_selects_share_signal_and_status_values():
    for sid in ("f-signal", "bt-f-signal"):
        vals = _select_option_values(sid)
        assert SIGNAL_OPTIONS <= set(vals), sid
        assert vals[0] == ""
    for sid in ("f-status", "bt-f-status"):
        assert STATUS_VALUES <= set(_select_option_values(sid)), sid
    assert 'option value="">全部信号</option>' in HTML
    assert HTML.count("全部信号") >= 2
    assert HTML.count("全部状态") >= 2
    assert HTML.count("全部版本") >= 2
    assert 'aria-label="信号"' in HTML
    assert HTML.count('aria-label="信号"') >= 2


def test_holding_period_forms_share_type_values():
    assert HOLDING_TYPES <= set(_select_option_values("bt-mode"))
    assert HOLDING_TYPES <= set(_select_option_values("rbt-type"))


def test_date_inputs_have_accessible_names_and_zh_lang():
    date_ids = [
        "f-date-from",
        "f-date-to",
        "bt-f-date-from",
        "bt-f-date-to",
        "bt-buy-date",
        "bt-exit-date",
        "rbt-buy-date",
        "rbt-exit-date",
        "launch-cutoff",
    ]
    for eid in date_ids:
        assert _has_attr(eid, "aria-label"), eid
        assert _has_attr(eid, "lang", "zh-CN"), eid
    for eid in ("f-date-from", "bt-f-date-from"):
        assert _has_attr(eid, "aria-label", "报告日起"), eid
    for eid in ("f-date-to", "bt-f-date-to"):
        assert _has_attr(eid, "aria-label", "报告日止"), eid
    assert HTML.count("filter-date-label") >= 4
    assert HTML.count(">日起<") >= 2
    assert HTML.count(">日止<") >= 2


def test_shared_filter_fields_have_aria_labels():
    for eid in (
        "stock-search",
        "f-search",
        "f-signal",
        "f-min-score",
        "f-prompt",
        "f-status",
        "bt-f-signal",
        "bt-f-min-score",
        "bt-f-prompt",
        "bt-f-status",
        "bt-search",
        "f-batch",
        "bt-granularity",
        "bt-list-select",
        "rbt-type",
        "rbt-days",
        "bt-mode",
        "bt-n-days",
        "bt-capital",
        "bt-benchmark-code",
        "import-text",
        "bt-csv-text",
        "report-note",
        "new-list-name",
        "save-list-name",
        "analysis-list-select",
        "launch-prompt",
    ):
        assert _has_attr(eid, "aria-label"), eid


def test_import_accepts_excel_and_hides_list_fields_in_markup():
    assert 'id="import-file-input"' in HTML
    assert 'accept=".csv,.txt,.xlsx,.xls"' in HTML
    assert 'id="import-list-fields"' in HTML
    # 导入只有一个入口：股票列表管理台；不再区分「导入到分析台」
    assert "S.importTarget" not in JS
    assert 'id="bt-file-input"' in HTML
    assert 'accept=".csv,.txt"' in HTML
    assert "fetch('/api/files/batch-results')" not in JS


def test_min_score_placeholders_aligned():
    assert 'id="f-min-score"' in HTML
    assert 'id="bt-f-min-score"' in HTML
    for eid in ("f-min-score", "bt-f-min-score"):
        tag = re.search(rf'<input[^>]*id="{eid}"[^>]*>', HTML)
        assert tag, eid
        assert 'placeholder="最低评分"' in tag.group(0)
        assert 'aria-label="最低评分"' in tag.group(0)


def test_prompt_js_defaults_match_builtin_v1():
    assert "DEFAULT_PROMPT_MODEL = 'deepseek-v4-pro'" in JS
    assert "DEFAULT_PROMPT_TEMPERATURE = 0.1" in JS
    assert "DEFAULT_PROMPT_MAX_TOKENS = 128000" in JS
    assert "DEFAULT_REPORT_STATUS_FILTER = 'completed'" in JS
    assert "fpEl && !fpEl.value && activePrompt" in JS
    assert "btFpEl && !btFpEl.value && activePrompt" in JS
    assert "aria-label=\"temperature\"" in JS
    assert "for=\"pe-model\"" in JS
    assert "for=\"pe-template\"" in JS
    assert "p?.web_search === true" in JS
    assert "web_search: Boolean(document.getElementById('pe-web-search')?.checked)" in JS


def test_list_name_inputs_have_for_labels():
    for eid in (
        "new-list-name",
        "new-list-desc",
        "save-list-name",
        "import-list-select",
        "analysis-list-select",
        "launch-prompt",
        "report-note",
        "bt-mode",
        "bt-capital",
        "bt-n-days",
        "bt-benchmark-code",
    ):
        assert f'for="{eid}"' in HTML or f'for="{eid}"' in JS, eid


def test_bt_parse_stays_on_csv_tab_and_selects_rows():
    start = JS.find("function btParseCsvCandidates")
    end = JS.find("async function runBatchBacktest")
    assert start >= 0 and end > start
    body = JS[start:end]
    assert "S.btSource = 'csv'" in body
    assert "classList.add('active')" not in body
    assert "S.btSelectedKeys.clear()" not in body
    assert "renderBtCsvPreview()" in body
    assert "bt-csv-chk" in body
    assert "切到「从报告库选取」可微调勾选" not in JS
    assert "请在 CSV 解析表中勾选至少一行" in JS
    assert "买入标的由当前数据源勾选决定" in HTML
    assert "syncBtSelectionUi()" in body


def test_sync_bt_selection_and_batch_poll_busy():
    assert "function syncBtSelectionUi" in JS
    assert "S.batchPollBusy" in JS
    start = JS.find("async function refreshBatchMonitor")
    end = JS.find("function renderBatchLiveTable", start)
    body = JS[start:end]
    assert "if (S.batchPollBusy) return" in body
    assert "S.batchPollBusy = true" in body
    assert "S.batchPollBusy = false" in body
    assert "finally" in body
    live_end = JS.find("async function openBatchLiveReport", end)
    live = JS[end:live_end if live_end > end else end + 4000]
    assert "escHtml(r.stock_code" in live
    assert "escHtml(row.code" in live
    assert "停止请求失败" in JS


def test_bt_csv_builder_fills_signal_version_time():
    start = JS.find("function btBuildUnifiedCsvFromRows")
    end = JS.find("function btNormalizeCandidate", start)
    body = JS[start:end]
    assert "btBlankCell(r.signal)" in body
    assert "btBlankCell(r.prompt_version)" in body
    assert "btBlankCell(r.generated_at)" in body
    assert "'', '', '', ''" not in body
    exp = _export_bt_handler_js()
    assert "['置信', 'confidence']" in exp
    assert "['版本', 'prompt_version']" in exp
    assert "srcByRid" in exp


def test_bt_dropzone_rejects_excel_and_decodes_local_text():
    assert "async function readLocalTextFile" in JS
    assert "gb18030" in JS
    assert "回测台请使用 CSV/TXT" in JS
    assert "document.getElementById('bt-csv-text').value = await file.text()" not in JS


def test_save_as_list_rejects_empty_filter():
    assert "当前筛选结果为空，未创建清单" in JS


def test_numeric_and_holding_form_defaults():
    assert _has_attr("bt-n-days", "value", "30")
    assert _has_attr("rbt-days", "value", "30")
    assert _has_attr("bt-capital", "value", "100000")
    assert _has_attr("bt-benchmark-code", "value", "HS300")
    assert _has_attr("bt-n-days", "min", "1")
    assert _has_attr("bt-n-days", "max", "365")
    assert _has_attr("rbt-days", "min", "1")
    assert _has_attr("rbt-days", "max", "365")
    assert _select_option_values("bt-weight-mode") == ["equal", "score", "custom"]
    assert _select_option_values("bt-mode")[0] == "trading"
    assert _select_option_values("rbt-type")[0] == "trading"


def test_min_score_and_confidence_client_validation_copy():
    assert "最低评分必须是数字" in JS
    assert "最低得分必须是数字" not in JS
    assert "「报告日起」不能晚于「日止」" in JS
    assert JS.count("「报告日起」不能晚于「日止」") >= 2


def test_search_placeholders_aligned():
    assert _has_attr("stock-search", "placeholder", "搜索代码/名称…")
    assert _has_attr("analysis-stock-search", "placeholder", "过滤代码/名称…")
    assert _has_attr("bt-search", "placeholder", "过滤已加载的代码/名称…")
    assert _has_attr("f-search", "placeholder", "代码/名称/关键词")


def test_js_parsers_drop_invalid_codes():
    assert "btNormalizeCode(raw) || raw" not in JS
    start = JS.find("function btParseCsvCandidates")
    end = JS.find("async function runBatchBacktest")
    body = JS[start:end]
    assert "if (!code) return;" in body
    assert "CSV 中没有可识别的股票代码" in body


def _export_bt_handler_js() -> str:
    start = JS.find("document.getElementById('export-bt-btn')")
    end = JS.find("const dz = document.getElementById('bt-dropzone')", start)
    assert start >= 0 and end > start
    return JS[start:end]


def _export_bt_col_pairs() -> list[tuple[str, str]]:
    body = _export_bt_handler_js()
    m = re.search(r"const cols = \[(.*?)\];", body, re.S)
    assert m, "export-bt-btn 缺少 cols 定义"
    return re.findall(r"\['([^']+)',\s*'([^']*)'\s*\]", m.group(1))


def test_export_bt_csv_starts_with_unified_headers():
    from app.services.report_export import BATCH_RESULT_CSV_FIELDNAMES

    pairs = _export_bt_col_pairs()
    headers = [h for h, _ in pairs]
    assert headers[:10] == list(BATCH_RESULT_CSV_FIELDNAMES)
    assert headers[10:] == [
        "权重百分比",
        "分配资金",
        "买入日",
        "卖出日",
        "收益率",
        "期末资金",
        "基准收益率",
    ]
    body = _export_bt_handler_js()
    assert "btCsvEscape" in body
    assert "backtest_results.csv" in body


def test_bt_run_csv_builder_stays_unified_ten_columns():
    from app.services.report_export import BATCH_RESULT_CSV_FIELDNAMES

    start = JS.find("function btBuildUnifiedCsvFromRows")
    end = JS.find("function btNormalizeCandidate", start)
    assert start >= 0 and end > start
    body = JS[start:end]
    m = re.search(r"const h = \[(.*?)\];", body, re.S)
    assert m
    headers = re.findall(r"'([^']+)'", m.group(1))
    assert headers == list(BATCH_RESULT_CSV_FIELDNAMES)
    assert "权重百分比" not in body


def test_bt_stop_deletes_job_and_renders_partial():
    stop_start = JS.find("async function requestCsvBacktestStop")
    run_start = JS.find("async function runBatchBacktest")
    run_end = JS.find("function renderBtResults", run_start)
    assert stop_start >= 0 and run_start > stop_start and run_end > run_start
    stop_fn = JS[stop_start:run_start]
    assert "/backtests/run-csv/jobs/" in stop_fn
    assert "DEL(" in stop_fn
    assert "if (!jid) return" in stop_fn
    assert "abort()" not in stop_fn

    click_start = JS.find("document.getElementById('bt-stop-btn')")
    click_end = JS.find("document.getElementById('bt-mode')", click_start)
    assert click_start >= 0 and click_end > click_start
    click = JS[click_start:click_end]
    assert "requestCsvBacktestStop" in click
    assert "abort()" not in click

    run = JS[run_start:run_end]
    assert "j.status === 'stopped'" in run
    assert "renderBtResults(j.result)" in run
    assert "GET('/backtests/run-csv/jobs/' + S.btActiveJobId)" in run
    assert "{ signal:" not in run
    assert "S.btAbortController.abort()" not in run
    assert "textEl.textContent = '已停止'" in run
    assert "回测已停止，已展示完成部分" in run
    assert "AbortError" not in run
    assert "{ signal:" not in run
    assert "POST('/backtests/run-csv/async', payload)" in run
    assert "pollFails" in run
    assert "pollFails < 3" in run
    assert "进度同步中…" in run


def test_bt_poll_retries_transient_get_errors():
    start = JS.find("async function runBatchBacktest")
    end = JS.find("function renderBtResults", start)
    body = JS[start:end]
    assert "let pollFails = 0" in body
    assert "pollFails = 0" in body
    assert "pollFails += 1" in body
    assert "if (pollFails < 3)" in body
    fail_idx = body.find("pollFails += 1")
    end_idx = body.find("endBtRun()", fail_idx)
    assert fail_idx >= 0 and end_idx > fail_idx
    assert "if (pollFails < 3)" in body[fail_idx:end_idx]


def test_reset_filters_restores_default_status_and_active_prompt():
    start = JS.find("function resetFilters()")
    end = JS.find("function parseNaiveUtcMs", start)
    assert start >= 0 and end > start
    body = JS[start:end]
    cleared = re.search(r"\[([^\]]+)\]\s*\.forEach", body)
    assert cleared
    assert "f-status" not in cleared.group(1)
    assert "f-prompt" not in cleared.group(1)
    assert "DEFAULT_REPORT_STATUS_FILTER" in body
    assert "p.is_active" in body
    assert "S.filters =" in body
    assert "S.filters = {}" not in body
    assert "loadReports()" in body
    assert "S.scorecardBatchIds = []" in body
    assert "S.scorecardRefPromptId = null" in body
    assert "prompt_version_id: fpEl?.value" in body
    assert "statusEl.value = DEFAULT_REPORT_STATUS_FILTER" in body


def test_batch_monitor_keeps_polling_on_get_error():
    start = JS.find("async function refreshBatchMonitor")
    end = JS.find("function renderBatchLiveTable", start)
    assert start >= 0 and end > start
    body = JS[start:end]
    assert "try {" in body
    catch_idx = body.find("} catch (e)")
    assert catch_idx >= 0
    catch = body[catch_idx:]
    assert "进度同步中…" in catch
    assert "stopBatchPolling()" not in catch
    assert "S.activeBatchId = null" not in catch
    assert "stopBatchPolling()" in body[:catch_idx]


def test_prompt_scorecard_and_ret30_column():
    assert 'id="prompt-scorecard"' in HTML
    assert 'data-sort="ret30"' in HTML
    assert "function loadPromptScorecard" in JS
    assert "GET('/prompt-scorecard'" in JS or "/prompt-scorecard" in JS
    assert "function reportTrading30Return" in JS
    assert "function renderPromptScorecard" in JS
    assert "买入收益" in JS
    assert "相对对照" in JS
    assert "同一股票+同一截止日" in JS
    assert "col === 'ret30'" in JS
    assert "loadPromptScorecard().catch" in JS
    assert "待30" in JS
    assert "mismatch_n" in JS
    assert "档差" in JS
    assert "function signalBadgeHtml" in JS
    assert "generated_from" in JS
    start = JS.find("async function loadPromptScorecard")
    chunk = JS[start:start + 900]
    assert "generated_from" in chunk
    assert "f.date_from" in chunk
    assert "list_id" in chunk
    assert "batch_id" in chunk
    assert "ref_prompt_id" in chunk
    assert "选股差" in JS
    assert "最新一份" in JS


def test_bt_parse_reads_unified_signal_and_buy_only():
    start = JS.find("function btParseCsvCandidates")
    end = JS.find("async function runBatchBacktest")
    assert start >= 0 and end > start
    body = JS[start:end]
    assert "CSV_SIGNAL_KEYS.has(h)" in body
    assert "CSV_CONF_KEYS.has(h)" in body
    assert "CSV_VER_KEYS.has(h)" in body
    assert "CSV_TIME_KEYS.has(h)" in body
    assert "CSV_NOTE_KEYS.has(h)" in body
    assert "signal: '—'," not in body
    assert "prompt_version: '—'," not in body
    assert "<th>信号</th>" in body
    assert "bt-csv-buy-only-btn" in body
    assert "btSelectBuyOnlyFromRows" in body
    assert "function btSelectBuyOnlyFromRows" in JS
    assert "isScorecardBuy(" in JS
    assert "档差未计入" in JS
    assert "CSV_MISMATCH_KEYS.has(h)" in body
    assert 'id="bt-buy-only-btn"' in HTML
    assert 'data-bt-sort="signal"' in HTML
    assert "当前表没有「买入」信号，未改勾选" in JS
    assert "统一清单的「名称」「信号」" in HTML
    assert "同信号的最新已完成报告" in HTML
    assert "function btParseConfidenceCell" in JS


def test_delete_selected_only_visible_and_refreshes_scorecard():
    assert "function pruneSelectedReportsToVisible" in JS
    assert "function selectedVisibleReportIds" in JS
    render_start = JS.find("function renderReportTable()")
    render_end = JS.find("// ─── Report Reader", render_start)
    assert render_start >= 0 and render_end > render_start
    render = JS[render_start:render_end]
    assert "pruneSelectedReportsToVisible(filtered)" in render
    # 行内删除已去掉：删除只走勾选批量删与阅读器，两处都要刷新成绩单
    assert "rep-del" not in render

    del_start = JS.find("document.getElementById('delete-selected-reports-btn')?.addEventListener")
    del_end = JS.find("document.getElementById('prompt-search')?.addEventListener", del_start)
    assert del_start >= 0 and del_end > del_start
    delete_body = JS[del_start:del_end]
    assert "selectedVisibleReportIds()" in delete_body
    assert "const ids = [...S.selectedReports]" not in delete_body
    assert "当前列表中选中的" in delete_body
    assert "loadPromptScorecard().catch" in delete_body

    reader_start = JS.find("document.getElementById('delete-report-btn')")
    reader_end = JS.find("document.getElementById('reader-run-bt-btn')", reader_start)
    assert reader_start >= 0 and reader_end > reader_start
    assert "loadPromptScorecard().catch" in JS[reader_start:reader_end]


def test_batch_retry_button_posts_retry_for_finished_batches():
    assert 'id="batch-live-retry-btn"' in HTML
    assert "function onRetryBatchClick" in JS
    assert "POST('/batches/' + id + '/retry'" in JS
    assert "getElementById('batch-live-retry-btn')?.addEventListener('click', onRetryBatchClick)" in JS
    start = JS.find("async function refreshBatchMonitor")
    end = JS.find("function renderBatchLiveTable", start)
    body = JS[start:end]
    assert "S.retryableBatchIds" in body
    assert "doneSt.includes(b.status)" in body
    assert "updateBatchRetryButton()" in body


def test_bulk_delete_reports_uses_single_request():
    start = JS.find("document.getElementById('delete-selected-reports-btn')?.addEventListener")
    end = JS.find("document.getElementById('prompt-search')?.addEventListener", start)
    body = JS[start:end]
    assert "POST('/reports/bulk-delete', { report_ids: ids })" in body
    assert "DEL('/reports/' + rid)" not in body


def test_analysis_list_select_survives_rebuild():
    start = JS.find("function populateAnalysisListSelect")
    end = JS.find("function loadAnalysisStocksFromList", start)
    body = JS[start:end]
    assert "const prev = sel.value" in body
    assert "sel.value = prev" in body


def test_scorecard_shows_ci_and_win_rate():
    start = JS.find("function renderPromptScorecard")
    end = JS.find("function reportTrading30Return", start)
    body = JS[start:end]
    assert "buy_ci95_pct" in body
    assert "buy_win_rate_pct" in body
    assert "95%置信半宽" in body


def test_prompt_editor_locks_versions_with_reports_and_offers_clone():
    start = JS.find("function renderPromptEditorPanel")
    end = JS.find("async function savePrompt", start)
    body = JS[start:end]
    assert "p.report_count" in body
    assert "lockAttr" in body
    for field in ("pe-version", "pe-model", "pe-temp", "pe-topp", "pe-tokens", "pe-web-search", "pe-deep-think", "pe-template"):
        chunk = body[body.find(f'id="{field}"'):]
        assert "${lockAttr}" in chunk[: chunk.find(">") + 1] or "${lockAttr}>" in chunk[:400], field
    assert 'id="pe-name"' in body and "pe-clone-btn" in body
    assert "nextPromptVersion(p.version)" in body
    save = JS[end: JS.find("// ─── Smart Import Modal", end)]
    assert "renderPromptEditorPanel(savedPrompt.id)" in save


def test_reader_fetches_full_report_once_and_reuses_row_backtests():
    assert "async function fullReport" in JS
    start = JS.find("function renderReportTable()")
    end = JS.find("// ─── Report Reader", start)
    body = JS[start:end]
    # 统一操作：只有「点整行」一个入口，走 fullReport（列表行不带全文）
    assert body.count("await fullReport(") == 1
    assert "rep-open-report" not in body
    assert "openReportReader(rep)" in body
    opener = JS[JS.find("function openReportReader"): JS.find("function closeReportReader")]
    assert "Array.isArray(rep.backtests)" in opener
    assert "renderReaderBacktests(rep.backtests)" in opener
    assert "await fullReport(rid)" in JS[JS.find("async function openBatchLiveReport"):]


def test_exports_share_download_helper():
    assert "function downloadBlob" in JS
    assert JS.count("downloadBlob(") >= 5  # 定义 + 4 处导出
    assert "URL.revokeObjectURL(url);" not in JS.replace("setTimeout(() => URL.revokeObjectURL(url), 1000)", "")


def test_compare_batch_same_cutoff_keeps_polling_until_all_live_done():
    assert 'id="launch-prompt-b"' in HTML
    assert 'id="compare-batch-btn"' in HTML
    assert "function runCompareAnalysis" in JS
    assert "function sharedAnalysisCutoff" in JS
    assert "function collectBatchLaunchPayload" in JS
    assert "对照提示词须与主版本不同" in JS
    assert "同一截止日" in JS
    assert "买入n<5" in JS
    start = JS.find("async function refreshBatchMonitor")
    end = JS.find("function renderBatchLiveTable", start)
    assert start >= 0 and end > start
    body = JS[start:end]
    assert "const live =" in body
    assert "if (live.length)" in body
    assert "S.compareBatchIds" in body
    assert "function trackedBatchIdsForStop" in JS
    assert "个对照批次发送停止" in JS
    assert "pairIds.length" in body
    assert "S.scorecardBatchIds = (S.compareBatchIds || []).slice()" in JS
    assert "S.scorecardRefPromptId = spec.promptId" in JS
    assert "p.append('batch_id'" in JS
    assert "对照主版本" in JS
    assert "仅批次" in JS
    assert "function buildCompareLiveRows" in JS
    assert "主信号" in JS
    assert "对照信号" in JS
    assert "主30日" in JS
    assert "对照30日" in JS
    assert "reportTrading30Return" in JS
    assert "已导出" in JS
    assert "个对照批次 CSV" in JS
    catch_idx = body.find("} catch (e)")
    assert catch_idx >= 0
    assert "stopBatchPolling()" in body[:catch_idx]
    assert "stopBatchPolling()" not in body[catch_idx:]
