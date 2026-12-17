/* ═══════════════════════════════════════════════════════════════════════════
   AI Stock Lab — app.js  (redesigned)
   ══════════════════════════════════════════════════════════════════════════ */

// ─── State ──────────────────────────────────────────────────────────────────
const S = {
  page: 'lists',
  stocks: [],
  stockLists: [],
  prompts: [],
  reports: [],
  activeReport: null,
  activeListId: 'all',
  selectedStocks: new Set(),
  selectedReports: new Set(),
  sortCol: 'generated_at',
  sortDir: 'desc',
  filters: {},
  btSource: 'db',
  btReports: [],
  btSelectedKeys: new Set(),
  btResults: null,
  btRunning: false,
  btActiveJobId: null,
  btPollTimer: null,
  btWeightMode: 'equal',
  btCapital: 100000,
  btSortCol: 'composite_score',
  btSortDir: 'desc',
  btResultTableSort: { col: 'return_pct', dir: 'desc' },
  activeBatchId: null,
  compareBatchIds: [],
  scorecardBatchIds: [],
  scorecardRefPromptId: null,
  activeBatchStatus: null,
  batchReports: [],
  batchComparePacks: null,
  retryableBatchIds: [],
  batchPoller: null,
  batchPollBusy: false,
  btChart: null,
  promptScorecard: [],
  analysisStocks: [],
  analysisSelectedStocks: new Set(),
  importLocalFile: null,
  readerView: 'report',
  maxBatchAnalyzeStocks: null,
  appSettings: {},
  // 自定义仓位：bt_key → 百分比（用户填的原值；没填的按等分给默认值）
  btWeights: new Map(),
  btChartMode: 'value',
  // 批量监视器手动钉住的历史批次（null = 跟随最新 / 运行中）
  pinnedBatchId: null,
};

const DEFAULT_REPORT_STATUS_FILTER = 'completed';
const DEFAULT_PROMPT_MODEL = 'deepseek-v4-pro';
const DEFAULT_PROMPT_TEMPERATURE = 0.1;
const DEFAULT_PROMPT_MAX_TOKENS = 128000;

const CSV_SYM_KEYS = new Set(['symbol', 'stock_code', 'code', '代码', '股票代码', '证券代码']);
const CSV_NAME_KEYS = new Set(['name', 'stock_name', '名称', '股票名称', '证券名称']);
const CSV_SCORE_KEYS = new Set(['composite_score', 'score', '评分']);
const CSV_RID_KEYS = new Set(['report_id', '报告编号']);
const CSV_SIGNAL_KEYS = new Set(['signal', '信号']);
const CSV_CONF_KEYS = new Set(['confidence', '置信', '置信度']);
const CSV_VER_KEYS = new Set(['prompt_version', '版本', '提示词版本']);
const CSV_TIME_KEYS = new Set(['generated_at', '时间', '生成时间']);
const CSV_STATUS_KEYS = new Set(['status', '状态']);
const CSV_NOTE_KEYS = new Set(['user_note', '备注', 'note']);
const CSV_MISMATCH_KEYS = new Set(['档差', 'signal_score_mismatch']);

/** 与 app.utils.SIGNAL_BUY_MIN_SCORE / SIGNAL_HOLD_MIN_SCORE 同一套档。 */
const SIGNAL_BUY_MIN_SCORE = 65;
const SIGNAL_HOLD_MIN_SCORE = 45;

// ─── API helpers ─────────────────────────────────────────────────────────────
const BASE = '/api';

/** 与后端 `app/main.py` 中 `REPORTS_LIST_QUERY_MAX` 一致；列表与回测「从报告库选取」会一次拉大量报告 */
const REPORTS_LIST_LIMIT_MAX = 1_000_000;

/** FastAPI 422 的 detail 常为 {loc,msg,type}[]，直接塞进 Error 会变成 “[object Object]”。 */
function formatHttpErrorDetail(detail, status) {
  if (detail == null || detail === '') return `HTTP ${status}`;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map((item) => {
      if (typeof item === 'string') return item;
      if (item && typeof item === 'object') {
        const msg = item.msg != null ? String(item.msg) : '';
        const loc = Array.isArray(item.loc) ? item.loc.filter(Boolean).join('.') : '';
        if (msg && loc) return `${loc}: ${msg}`;
        if (msg) return msg;
      }
      try {
        return JSON.stringify(item);
      } catch {
        return String(item);
      }
    });
    return parts.join('；') || `HTTP ${status}`;
  }
  if (typeof detail === 'object') {
    if (detail.msg != null) return String(detail.msg);
    try {
      return JSON.stringify(detail);
    } catch {
      return String(detail);
    }
  }
  return String(detail);
}

async function api(method, path, body, opts = {}) {
  const cfg = { method, headers: {} };
  if (body) { cfg.headers['Content-Type'] = 'application/json'; cfg.body = JSON.stringify(body); }
  if (opts.signal) cfg.signal = opts.signal;
  const res = await fetch(BASE + path, cfg);
  if (opts.blob) return res.ok ? res.blob() : null;
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new Error(formatHttpErrorDetail(data?.detail, res.status));
  return data;
}
const GET = (p, opts) => api('GET', p, undefined, opts || {});
const POST = (p, b, opts) => api('POST', p, b, opts || {});
const PATCH = (p, b) => api('PATCH', p, b);
const DEL = (p) => api('DELETE', p);

// ─── Toast ───────────────────────────────────────────────────────────────────
function toast(msg, type = 'info') {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast show' + (type === 'error' ? ' error' : '');
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.className = 'toast'; }, 3000);
}

// ─── Router ──────────────────────────────────────────────────────────────────
function navigate(page) {
  S.page = page;
  document.querySelectorAll('.page').forEach(p => p.classList.remove('active'));
  const target = document.getElementById('page-' + page);
  if (target) target.classList.add('active');
  document.querySelectorAll('.page-tabs .tab-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.page === page);
  });
  if (page === 'backtest') renderBtPage();
}

// ─── Data loaders ─────────────────────────────────────────────────────────────
async function loadReports() {
  const f = S.filters || {};
  const p = new URLSearchParams({ limit: String(REPORTS_LIST_LIMIT_MAX) });
  if (f.status) p.set('status', f.status);
  if (f.signal) p.set('signal', f.signal);
  if (f.prompt_version_id) p.set('prompt_version_id', f.prompt_version_id);
  if (f.batch_id) p.set('batch_id', f.batch_id);
  if (f.min_score !== '' && f.min_score != null && !Number.isNaN(Number(f.min_score))) {
    p.set('min_score', String(f.min_score));
  }
  if (f.date_from) p.set('generated_from', f.date_from);
  if (f.date_to) p.set('generated_to', f.date_to);
  // 搜索框同时匹配代码/名称/备注；备注只能前端过滤，因此不传 stock_search
  try {
    S.reports = await GET('/reports?' + p.toString()) || [];
  } catch (e) {
    S.reports = [];
    throw e;
  }
  renderReportTable();
}

async function loadPromptScorecard() {
  const f = S.filters || {};
  const p = new URLSearchParams();
  if (f.date_from) p.set('generated_from', f.date_from);
  if (f.date_to) p.set('generated_to', f.date_to);
  const listId = document.getElementById('analysis-list-select')?.value;
  if (listId) p.set('list_id', listId);
  (S.scorecardBatchIds || []).forEach((id) => { p.append('batch_id', String(id)); });
  if (S.scorecardRefPromptId) p.set('ref_prompt_id', String(S.scorecardRefPromptId));
  const q = p.toString();
  try {
    S.promptScorecard = await GET('/prompt-scorecard' + (q ? '?' + q : '')) || [];
  } catch (e) {
    S.promptScorecard = S.promptScorecard || [];
  }
  renderPromptScorecard();
  if (document.getElementById('prompt-manager-list')) renderPromptManagerList();
}

function _fmtScorecardPct(v) {
  if (v == null || Number.isNaN(Number(v))) return '—';
  const n = Number(v);
  const sign = n > 0 ? '+' : '';
  return sign + n.toFixed(2) + '%';
}

function renderPromptScorecard() {
  const el = document.getElementById('prompt-scorecard');
  if (!el) return;
  const rows = S.promptScorecard || [];
  if (!rows.length) {
    el.innerHTML = '';
    return;
  }
  const refVer = rows.find((r) => r.is_overlap_ref)?.overlap_ref_version || rows[0]?.overlap_ref_version || '';
  const capBits = [];
  const pin = S.scorecardBatchIds || [];
  if (refVer) capBits.push(pin.length ? `对照主版本 ${escHtml(refVer)}` : `对照启用版 ${escHtml(refVer)}`);
  capBits.push('收益只计同一股票+同一截止日的最新一份');
  capBits.push('交集=同一考试上的买入30日');
  const listName = document.getElementById('analysis-list-select')?.selectedOptions?.[0]?.textContent;
  const listId = document.getElementById('analysis-list-select')?.value;
  if (listId && listName) capBits.push(`清单 ${escHtml(listName)}`);
  if (pin.length) capBits.push(`仅批次 ${pin.map((id) => '#' + id).join('+')}`);
  if (rows.some((r) => r.buy_n30 > 0 && r.buy_n30 < 5)) capBits.push('买入n<5，排序仅供参考');
  if (rows.some((r) => r.buy_ci95_pct != null)) capBits.push('±为买入30日均值的95%置信半宽，区间跨0即未见显著');
  const cap = `<div class="sc-cap">${capBits.join(' · ')}</div>`;
  const body = rows.map((r) => {
    const cls = (v) => (v > 0 ? 'pos' : v < 0 ? 'neg' : '');
    const active = r.is_active ? ' ·启用' : '';
    const ci = r.buy_ci95_pct != null ? ` <span class="muted">±${Number(r.buy_ci95_pct).toFixed(2)}</span>` : '';
    const win = r.buy_win_rate_pct != null ? ` <span class="muted">胜${Number(r.buy_win_rate_pct).toFixed(0)}%</span>` : '';
    const p40 = r.buy_n40 ? ` ·40 ${_fmtScorecardPct(r.buy_mean_return_40_pct)}` : '';
    const p50 = r.buy_n50 ? ` ·50 ${_fmtScorecardPct(r.buy_mean_return_50_pct)}` : '';
    const dup = (r.exam_n && r.completed_n && r.exam_n !== r.completed_n) ? ` ·试${r.exam_n}` : '';
    let delta = '—';
    if (r.is_overlap_ref) delta = '对照';
    else if (r.overlap_n) delta = `${_fmtScorecardPct(r.overlap_delta_pct)}${r.overlap_buy_n30 ? ` <span class="muted">(n=${r.overlap_buy_n30}/${r.overlap_n})</span>` : ` <span class="muted">(n=${r.overlap_n})</span>`}`;
    return `<tr>
      <td><b>${escHtml(r.prompt_version || '')}</b>${escHtml(active)}</td>
      <td>${r.completed_n || 0} / ${r.failed_n || 0}${r.pending30_n ? ` ·待30 ${r.pending30_n}` : ''}${r.stock_n ? ` ·${r.stock_n}只` : ''}${dup}</td>
      <td>${r.buy_n || 0}/${r.hold_n || 0}/${r.sell_n || 0}${r.mismatch_n ? ` ·档差${r.mismatch_n}` : ''}</td>
      <td>${r.mean_score != null ? r.mean_score : '—'}</td>
      <td class="${cls(r.buy_mean_return_pct)}">${_fmtScorecardPct(r.buy_mean_return_pct)}${ci}${r.buy_n30 ? ` <span class="muted">(n=${r.buy_n30})</span>` : ''}${win}${p40}${p50}</td>
      <td class="${cls(r.buy_skip_delta_pct)}" title="买入30日均减非买入30日均">${_fmtScorecardPct(r.buy_skip_delta_pct)}${r.skip_n30 ? ` <span class="muted">(非买n=${r.skip_n30})</span>` : ''}</td>
      <td class="${cls(r.buy_mean_excess_pct)}">${_fmtScorecardPct(r.buy_mean_excess_pct)}</td>
      <td class="${r.is_overlap_ref ? '' : cls(r.overlap_delta_pct)}">${delta}</td>
    </tr>`;
  }).join('');
  el.innerHTML = `${cap}<table>
    <thead><tr>
      <th>提示词</th><th>完成/失败</th><th>买/持/卖</th><th>均分</th>
      <th title="去重后：信号=买入且分数档也是买入；±为95%置信半宽，胜=30日收益为正的占比">买入收益</th>
      <th title="同一提示词去重后：买入30日均 − 非买入30日均">选股差</th>
      <th title="买入30日收益减同期沪深300">相对HS300</th>
      <th title="同一股票+同一截止日上，本版买入30日均收益减对照版">相对对照</th>
    </tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

function reportTrading30Return(r) {
  const rows = r && r.backtests ? r.backtests : [];
  const hit = rows.find((b) => b.holding_period_type === 'trading' && Number(b.holding_period_value) === 30);
  if (!hit || hit.status !== 'completed' || hit.return_pct == null || Number.isNaN(Number(hit.return_pct))) return null;
  return Number(hit.return_pct);
}

/** 与 app.utils.signal_from_composite_score 同一规则：空值/布尔不算分（Number(null) 是 0，不能直接转）。 */
function signalFromCompositeScore(score) {
  if (score == null || typeof score === 'boolean') return null;
  const raw = typeof score === 'string' ? score.trim().replace(/%$/, '').trim() : score;
  if (raw === '') return null;
  const n = Number(raw);
  if (!Number.isFinite(n)) return null;
  if (n >= SIGNAL_BUY_MIN_SCORE) return '买入';
  if (n >= SIGNAL_HOLD_MIN_SCORE) return '持有';
  return '卖出';
}

/** 排序用：无分数排在所有有分数之后（升序时在前），不能被 Number(null) 当成 0。 */
function scoreSortValue(score) {
  if (score == null || score === '') return -1;
  const n = Number(score);
  return Number.isFinite(n) ? n : -1;
}

function isSignalScoreMismatch(signal, score) {
  const sig = signal == null || signal === '' || signal === '—' ? '' : String(signal);
  const scored = signalFromCompositeScore(score);
  if (!sig || !scored) return false;
  return sig !== scored;
}

function isScorecardBuy(signal, score) {
  if (signal !== '买入') return false;
  const scored = signalFromCompositeScore(score);
  if (scored == null) return true;
  return scored === '买入';
}

function truthyMismatchFlag(v) {
  return v === true || v === 1 || v === '1';
}

function reportHasMismatch(r) {
  if (!r) return false;
  return truthyMismatchFlag(r.signal_score_mismatch) || isSignalScoreMismatch(r.signal, r.composite_score);
}

/** 状态统一显示中文；class 仍用英文状态名（样式、筛选都按它）。 */
const STATUS_LABELS = {
  completed: '完成', failed: '失败', pending: '排队', running: '运行中', cancelled: '已取消',
  stopped: '已停止', stopping: '停止中', draft: '草稿', active: '启用', archived: '归档',
  csv: 'CSV', list: '清单', resolved: '已匹配',
};

function statusLabel(status) {
  return STATUS_LABELS[status] || status || '—';
}

function statusBadgeHtml(status, title = '') {
  const t = title ? ` title="${attrTitle(title)}"` : '';
  return `<span class="badge ${escHtml(status || '')}"${t}>${escHtml(statusLabel(status))}</span>`;
}

function signalBadgeHtml(signal, mismatch, score) {
  const raw = signal == null || signal === '' ? '' : String(signal);
  const cls = raw || 'na';
  const label = raw || '—';
  const mm = truthyMismatchFlag(mismatch) || isSignalScoreMismatch(signal, score);
  const title = mm ? ' title="分数档与信号不一致"' : '';
  return `<span class="badge signal-${escHtml(cls)}"${title}>${escHtml(label)}</span>`;
}

async function loadAll() {
  try {
    const [cfg, stocks, lists, prompts] = await Promise.all([
      GET('/app-settings'),
      GET('/stocks'),
      GET('/stock-lists'),
      GET('/prompts'),
    ]);
    S.maxBatchAnalyzeStocks = cfg && 'max_batch_analyze_stocks' in cfg ? cfg.max_batch_analyze_stocks : null;
    S.appSettings = cfg || {};
    document.getElementById('ai-warning')?.classList.toggle('hidden', !cfg || cfg.ai_configured !== false);
    S.stocks = stocks || [];
    S.stockLists = lists || [];
    S.prompts = prompts || [];
    if (!S.sortCol) { S.sortCol = 'generated_at'; S.sortDir = 'desc'; }
    if (!S.sortDir) { S.sortDir = 'desc'; }
    renderStockListNav();
    renderStocksTable();
    populatePromptSelects();

    const activePrompt = S.prompts.find(p => p.is_active);
    const fpEl = document.getElementById('f-prompt');
    const statusEl = document.getElementById('f-status');
    const btFpEl = document.getElementById('bt-f-prompt');
    const btStatusEl = document.getElementById('bt-f-status');
    if (fpEl && !fpEl.value && activePrompt) {
      fpEl.value = String(activePrompt.id);
    }
    if (statusEl && !statusEl.value) {
      statusEl.value = DEFAULT_REPORT_STATUS_FILTER;
    }
    if (btFpEl && !btFpEl.value && activePrompt) {
      btFpEl.value = String(activePrompt.id);
    }
    if (btStatusEl && !btStatusEl.value) {
      btStatusEl.value = DEFAULT_REPORT_STATUS_FILTER;
    }
    if (!Object.keys(S.filters || {}).length) {
      S.filters = {
        prompt_version_id: fpEl?.value || '',
        status: statusEl?.value || DEFAULT_REPORT_STATUS_FILTER,
      };
    }

    await loadReports();
    loadPromptScorecard().catch(() => {});
    populateAnalysisListSelect();
    await refreshBatchMonitor();
  } catch (e) { toast('加载数据失败：' + e.message, 'error'); }
}

// ─── PAGE 1: Stock Lists ──────────────────────────────────────────────────────

function renderStockListNav() {
  const nav = document.getElementById('list-nav');
  const allCount = S.stocks.length;
  document.getElementById('all-count').textContent = allCount;

  // Remove non-"all" items
  nav.querySelectorAll('[data-list-id]:not([data-list-id="all"])').forEach(el => el.remove());

  S.stockLists.forEach(l => {
    const div = document.createElement('div');
    div.className = 'list-nav-item' + (String(l.id) === String(S.activeListId) ? ' active' : '');
    div.dataset.listId = l.id;
    div.innerHTML = `<span class="list-nav-name">${escHtml(l.name)}</span>
      <span class="list-nav-count">${(l.stocks || []).length}</span>`;
    nav.appendChild(div);
  });

  // Update "all" active state
  const allItem = nav.querySelector('[data-list-id="all"]');
  allItem.classList.toggle('active', S.activeListId === 'all');

  nav.querySelectorAll('.list-nav-item').forEach(item => {
    item.addEventListener('click', () => {
      S.activeListId = item.dataset.listId;
      S.selectedStocks.clear();
      document.querySelectorAll('.list-nav-item').forEach(x => x.classList.remove('active'));
      item.classList.add('active');
      const lst = S.stockLists.find(l => String(l.id) === String(S.activeListId));
      document.getElementById('list-current-title').textContent =
        S.activeListId === 'all' ? '全部股票' : (lst?.name || '');
      updateListToolbar();
      renderStocksTable();
    });
  });
}

function updateListToolbar() {
  const named = S.activeListId !== 'all';
  ['delete-list-btn', 'export-list-btn', 'rename-list-btn'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.style.display = named ? '' : 'none';
  });
  const desc = document.getElementById('list-current-desc');
  if (desc) {
    const lst = named ? S.stockLists.find(l => String(l.id) === String(S.activeListId)) : null;
    desc.textContent = lst?.description || '';
  }
}

async function renameActiveList() {
  if (S.activeListId === 'all') return;
  const lst = S.stockLists.find(l => String(l.id) === String(S.activeListId));
  const name = (prompt('清单新名称', lst?.name || '') || '').trim();
  if (!name || name === lst?.name) return;
  try {
    const updated = await PATCH('/stock-lists/' + S.activeListId, { name });
    S.stockLists = S.stockLists.map(l => (String(l.id) === String(updated.id) ? updated : l));
    document.getElementById('list-current-title').textContent = updated.name;
    renderStockListNav();
    populateAnalysisListSelect();
    populateBtListSelect();
    toast('清单已改名为「' + updated.name + '」');
  } catch (e) { toast('改名失败：' + e.message, 'error'); }
}

function filteredStocksForList() {
  const q = (document.getElementById('stock-search')?.value || '').toLowerCase();
  let list = S.stocks;
  if (S.activeListId !== 'all') {
    const lst = S.stockLists.find(l => String(l.id) === String(S.activeListId));
    if (lst) {
      const codes = new Set((lst.stocks || []).map(i => i.code || i.stock_code || i));
      list = list.filter(s => codes.has(s.code));
    }
  }
  if (q) list = list.filter(s => s.code.includes(q) || (s.name || '').toLowerCase().includes(q));
  return list;
}

function renderStocksTable() {
  const stocks = filteredStocksForList();
  const tbody = document.getElementById('stocks-tbody');
  const empty = document.getElementById('stocks-empty');
  if (!stocks.length) {
    tbody.innerHTML = '';
    empty.style.display = '';
    updateBulkBar();
    return;
  }
  empty.style.display = 'none';
  // 每只附最近一份已完成报告：一眼看出哪些分析过、结论和 30 日结果；删除/移出统一走勾选 + 底部操作栏
  tbody.innerHTML = stocks.map(s => {
    const lr = s.latest_report;
    const ret = lr && lr.return_30d_pct != null ? Number(lr.return_30d_pct) : null;
    const retCls = ret > 0 ? 'pos' : ret < 0 ? 'neg' : '';
    return `
    <tr data-code="${escHtml(s.code)}" class="${S.selectedStocks.has(s.code) ? 'selected' : ''}">
      <td><input type="checkbox" class="stk-chk" data-code="${escHtml(s.code)}" ${S.selectedStocks.has(s.code) ? 'checked' : ''}></td>
      <td class="mono"><b>${escHtml(s.code)}</b></td>
      <td>${escHtml(s.name || '—')}</td>
      <td>${lr ? signalBadgeHtml(lr.signal, false, lr.composite_score) : '<span class="muted small">未分析</span>'}</td>
      <td class="num">${lr && lr.composite_score != null ? escHtml(lr.composite_score) : '—'}</td>
      <td class="num ${retCls}">${ret == null ? '—' : `${ret > 0 ? '+' : ''}${ret.toFixed(2)}%`}</td>
      <td class="muted">${escHtml(lr?.prompt_version || '—')}</td>
      <td class="muted num-left">${lr ? fmtDate(lr.generated_at) : '—'}</td>
    </tr>`;
  }).join('');
  const foot = document.getElementById('stocks-foot');
  if (foot) {
    const analysed = stocks.filter(s => s.latest_report).length;
    foot.textContent = `共 ${stocks.length} 只 · 已分析 ${analysed} 只 · 勾选后可在底部加入清单 / 去分析 / ${S.activeListId === 'all' ? '删除' : '移出清单'}`;
  }

  tbody.querySelectorAll('.stk-chk').forEach(chk => {
    chk.addEventListener('change', () => {
      chk.checked ? S.selectedStocks.add(chk.dataset.code) : S.selectedStocks.delete(chk.dataset.code);
      chk.closest('tr')?.classList.toggle('selected', chk.checked);
      updateBulkBar();
      // sync header checkbox
      const all = document.getElementById('stocks-select-all');
      if (all) all.checked = stocks.every(s => S.selectedStocks.has(s.code));
    });
  });

  // 点行任意位置等于点勾选框（表格只负责选择，操作在底部操作栏）
  tbody.querySelectorAll('tr[data-code]').forEach(row => {
    row.addEventListener('click', (e) => {
      if (e.target.closest('input,button,a')) return;
      const chk = row.querySelector('.stk-chk');
      if (!chk) return;
      chk.checked = !chk.checked;
      chk.dispatchEvent(new Event('change'));
    });
  });
  updateBulkBar();
}

function updateBulkBar() {
  const n = S.selectedStocks.size;
  const bar = document.getElementById('bulk-bar');
  if (bar) { bar.style.display = n ? 'flex' : 'none'; }
  const cnt = document.getElementById('bulk-count');
  if (cnt) cnt.textContent = n + ' 已选';
  const rm = document.getElementById('remove-selected-btn');
  if (rm) rm.textContent = S.activeListId === 'all' ? '删除' : '移出清单';
}

// ─── PAGE 2: Analysis ─────────────────────────────────────────────────────────

/** 重建选项但保留当前所选清单（成绩单按它收窄，重建时丢掉会悄悄换口径）。 */
function populateAnalysisListSelect() {
  const sel = document.getElementById('analysis-list-select');
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = '<option value="">-- 选择清单 --</option>' +
    S.stockLists.map(l => `<option value="${escHtml(l.id)}">${escHtml(l.name)} (${(l.stocks||[]).length})</option>`).join('');
  if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
  populateBtListSelect();
}

/** 回测台「从股票清单」的下拉，保留当前选择。 */
function populateBtListSelect() {
  const sel = document.getElementById('bt-list-select');
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = '<option value="">-- 选择股票清单 --</option>' +
    S.stockLists.map(l => `<option value="${escHtml(l.id)}">${escHtml(l.name)} (${(l.stocks || []).length})</option>`).join('');
  if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
}

function loadAnalysisStocksFromList(listId) {
  if (!listId) { S.analysisStocks = []; renderAnalysisStockList(); return; }
  const lst = S.stockLists.find(l => String(l.id) === String(listId));
  if (!lst) return;
  const listStocks = (lst.stocks || []).map(item => {
    if (item && typeof item === 'object') {
      const fallback = S.stocks.find(s => s.code === (item.code || item.stock_code));
      return {
        id: item.id || fallback?.id || null,
        code: item.code || item.stock_code || '',
        name: item.name || fallback?.name || '',
      };
    }
    const fallback = S.stocks.find(s => s.code === item);
    return fallback || { id: null, code: String(item || ''), name: '' };
  }).filter(item => item.code);
  S.analysisStocks = listStocks;
  S.analysisSelectedStocks = new Set(S.analysisStocks.map(s => s.code));
  renderAnalysisStockList();
}

function renderAnalysisStockList() {
  const container = document.getElementById('analysis-stock-list');
  const countEl = document.getElementById('analysis-stock-count');
  const q = (document.getElementById('analysis-stock-search')?.value || '').toLowerCase();
  let stocks = S.analysisStocks;
  if (q) stocks = stocks.filter(s => s.code.includes(q) || (s.name || '').toLowerCase().includes(q));

  if (countEl) {
    countEl.textContent = S.analysisStocks.length
      ? `${S.analysisSelectedStocks.size}/${S.analysisStocks.length} 只`
      : '未加载';
  }

  if (!stocks.length) {
    container.innerHTML = '<div class="empty-state">请选择股票清单或导入CSV</div>';
    return;
  }
  container.innerHTML = stocks.map(s => `
    <div class="analysis-stock-row ${S.analysisSelectedStocks.has(s.code) ? 'selected' : ''}" data-code="${escHtml(s.code)}">
      <input type="checkbox" ${S.analysisSelectedStocks.has(s.code) ? 'checked' : ''} class="astk-chk" data-code="${escHtml(s.code)}">
      <span class="stock-code-badge">${escHtml(s.code)}</span>
      <span class="stock-name-sm">${escHtml(s.name || '')}</span>
    </div>`).join('');

  container.querySelectorAll('.astk-chk').forEach(chk => {
    chk.addEventListener('change', () => {
      chk.checked
        ? S.analysisSelectedStocks.add(chk.dataset.code)
        : S.analysisSelectedStocks.delete(chk.dataset.code);
      const row = chk.closest('.analysis-stock-row');
      if (row) row.classList.toggle('selected', chk.checked);
      if (countEl) countEl.textContent = `${S.analysisSelectedStocks.size}/${S.analysisStocks.length} 只`;
    });
  });
}

// ─── Prompt Selects ───────────────────────────────────────────────────────────
function populatePromptSelects() {
  const launchOpts = '<option value="">请选择</option>' + S.prompts.map(p =>
    `<option value="${p.id}">${escHtml(p.version)} ${escHtml(p.name || '')}</option>`).join('');
  const versionOpts = '<option value="">全部版本</option>' + S.prompts.map(p =>
    `<option value="${p.id}">${escHtml(p.version)}</option>`).join('');
  const restoreSelect = (el, html, fallbackActive) => {
    if (!el) return;
    const prev = el.value;
    el.innerHTML = html;
    if (prev && [...el.options].some(o => o.value === prev)) {
      el.value = prev;
      return;
    }
    if (fallbackActive) {
      const active = S.prompts.find(p => p.is_active);
      if (active && [...el.options].some(o => o.value === String(active.id))) {
        el.value = String(active.id);
      }
    }
  };
  restoreSelect(document.getElementById('launch-prompt'), launchOpts, true);
  restoreSelect(document.getElementById('launch-prompt-b'), launchOpts, false);
  const launchB = document.getElementById('launch-prompt-b');
  const launchA = document.getElementById('launch-prompt');
  if (launchB && !launchB.value) {
    const other = S.prompts.find(p => String(p.id) !== (launchA?.value || ''));
    if (other) launchB.value = String(other.id);
  }
  restoreSelect(document.getElementById('f-prompt'), versionOpts, false);
  restoreSelect(document.getElementById('bt-f-prompt'), versionOpts, false);
}

// ─── Report Table ─────────────────────────────────────────────────────────────
function updateDeleteSelBtn() {
  const btn = document.getElementById('delete-selected-reports-btn');
  const cnt = document.getElementById('delete-sel-count');
  if (!btn) return;
  const n = S.selectedReports.size;
  btn.style.display = n > 0 ? '' : 'none';
  if (cnt) cnt.textContent = n;
}

/** 全选框只代表当前看得见的行；筛选后勾选不得残留在隐藏行上。 */
function syncReportSelectAll(filtered) {
  const el = document.getElementById('report-select-all');
  if (!el) return;
  const n = filtered.length;
  const selectedVis = n ? filtered.filter(r => S.selectedReports.has(r.id)).length : 0;
  el.checked = n > 0 && selectedVis === n;
  el.indeterminate = selectedVis > 0 && selectedVis < n;
}

function pruneSelectedReportsToVisible(filtered) {
  const vis = new Set(filtered.map(r => r.id));
  S.selectedReports = new Set([...S.selectedReports].filter(id => vis.has(id)));
  updateDeleteSelBtn();
  syncReportSelectAll(filtered);
}

function selectedVisibleReportIds() {
  const vis = new Set(filterReports(S.reports).map(r => r.id));
  return [...S.selectedReports].filter(id => vis.has(id));
}

function applyFilters() {
  const get = id => document.getElementById(id)?.value || '';
  const rawMin = get('f-min-score').trim();
  let minScore = '';
  if (rawMin !== '') {
    minScore = Number(rawMin);
    if (!Number.isFinite(minScore)) {
      toast('最低评分必须是数字', 'error');
      return;
    }
  }
  S.filters = {
    search: get('f-search'),
    signal: get('f-signal'),
    min_score: minScore,
    prompt_version_id: get('f-prompt'),
    batch_id: get('f-batch'),
    status: get('f-status'),
    date_from: get('f-date-from'),
    date_to: get('f-date-to'),
  };

  if (S.filters.date_from && S.filters.date_to && S.filters.date_from > S.filters.date_to) {
    toast('「报告日起」不能晚于「日止」', 'error');
    return;
  }

  loadReports().catch(e => toast('筛选失败：' + e.message, 'error'));
  loadPromptScorecard().catch(() => {});
}

function resetFilters() {
  ['f-search','f-signal','f-min-score','f-date-from','f-date-to','f-batch']
    .forEach(id => { const el = document.getElementById(id); if (el) el.value = ''; });
  const statusEl = document.getElementById('f-status');
  const fpEl = document.getElementById('f-prompt');
  if (statusEl) statusEl.value = DEFAULT_REPORT_STATUS_FILTER;
  const activePrompt = S.prompts.find(p => p.is_active);
  if (fpEl) fpEl.value = activePrompt ? String(activePrompt.id) : '';
  S.filters = {
    search: '',
    signal: '',
    min_score: '',
    prompt_version_id: fpEl?.value || '',
    batch_id: '',
    status: statusEl?.value || DEFAULT_REPORT_STATUS_FILTER,
    date_from: '',
    date_to: '',
  };
  S.scorecardBatchIds = [];
  S.scorecardRefPromptId = null;
  loadReports().catch(e => toast('加载报告失败：' + e.message, 'error'));
  loadPromptScorecard().catch(() => {});
}

/** API ``generated_at`` 为 naive UTC；无时区后缀时按 UTC 解析，避免被当成浏览器本地时间。 */
function parseNaiveUtcMs(iso) {
  if (!iso) return NaN;
  let s = String(iso).trim().replace(' ', 'T');
  if (!s) return NaN;
  if (!/[zZ]|[+-]\d{2}:?\d{2}$/.test(s)) s += 'Z';
  return Date.parse(s);
}

/** 转为 Asia/Shanghai 日历日 YYYY-MM-DD，与后端 list_reports 日期筛选用同一口径 */
function reportGeneratedDayKeyShanghai(iso) {
  const t = parseNaiveUtcMs(iso);
  if (Number.isNaN(t)) {
    const m = String(iso || '').trim().match(/^(\d{4}-\d{2}-\d{2})/);
    return m ? m[1] : '';
  }
  try {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(new Date(t)).replace(/\//g, '-');
  } catch {
    const m = String(iso || '').trim().match(/^(\d{4}-\d{2}-\d{2})/);
    return m ? m[1] : '';
  }
}

function filterReports(reports) {
  const f = S.filters;
  return reports.filter(r => {
    if (f.search) {
      const q = f.search.toLowerCase();
      const hay = `${r.stock_code || ''} ${r.stock_name || ''} ${r.user_note || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    if (f.signal && r.signal !== f.signal) return false;
    if (f.min_score !== '' && f.min_score != null && Number.isFinite(Number(f.min_score))) {
      if (r.composite_score == null || r.composite_score < Number(f.min_score)) return false;
    }
    if (f.prompt_version_id && String(r.prompt_version_id) !== f.prompt_version_id) return false;
    if (f.batch_id && String(r.batch_job_id) !== String(f.batch_id)) return false;
    if (f.status && r.status !== f.status) return false;
    if (f.date_from || f.date_to) {
      const day = reportGeneratedDayKeyShanghai(r.generated_at);
      if (!day) return false;
      if (f.date_from && day < f.date_from) return false;
      if (f.date_to && day > f.date_to) return false;
    }
    return true;
  });
}

function sortReports(reports) {
  const col = S.sortCol;
  const dir = S.sortDir === 'asc' ? 1 : -1;
  return [...reports].sort((a, b) => {
    if (col === 'generated_at') {
      const va = Date.parse(a.generated_at || '') || 0;
      const vb = Date.parse(b.generated_at || '') || 0;
      return va < vb ? -dir : va > vb ? dir : 0;
    }
    if (col === 'composite_score') {
      const va = scoreSortValue(a.composite_score);
      const vb = scoreSortValue(b.composite_score);
      return va < vb ? -dir : va > vb ? dir : 0;
    }
    if (col === 'ret30') {
      const empty = dir === 1 ? Infinity : -Infinity;
      const va = reportTrading30Return(a);
      const vb = reportTrading30Return(b);
      const na = va == null ? empty : va;
      const nb = vb == null ? empty : vb;
      return na < nb ? -dir : na > nb ? dir : 0;
    }
    const va = (a[col] ?? '').toString();
    const vb = (b[col] ?? '').toString();
    return va.localeCompare(vb, 'zh-Hans-CN') * dir;
  });
}

function renderReportTable() {
  const filtered = sortReports(filterReports(S.reports));
  pruneSelectedReportsToVisible(filtered);
  const tbody = document.getElementById('report-tbody');
  const empty = document.getElementById('report-empty');
  if (!tbody) return;
  const cntEl = document.getElementById('report-count');
  if (cntEl) cntEl.textContent = filtered.length;
  if (!filtered.length) {
    tbody.innerHTML = '';
    if (empty) empty.style.display = '';
    return;
  }
  if (empty) empty.style.display = 'none';
  tbody.innerHTML = filtered.map(r => {
    const sc = r.composite_score != null ? r.composite_score : null;
    const conf = r.confidence != null ? Math.round(r.confidence * 100) + '%' : null;
    const ver = S.prompts.find(p => p.id === r.prompt_version_id);
    const isActive = S.activeReport?.id === r.id;
    const ret30 = reportTrading30Return(r);
    const ret30Txt = ret30 == null ? '—' : `${ret30 > 0 ? '+' : ''}${ret30.toFixed(2)}%`;
    const ret30Color = ret30 > 0 ? 'var(--up)' : ret30 < 0 ? 'var(--down)' : '';
    return `<tr data-id="${escHtml(r.id)}" class="clickable ${isActive ? 'active-row' : ''} ${S.selectedReports.has(r.id) ? 'selected' : ''}" title="点击查看报告">
      <td><input type="checkbox" class="rep-chk" data-rid="${escHtml(r.id)}" ${S.selectedReports.has(r.id) ? 'checked' : ''}></td>
      <td class="mono"><b>${escHtml(r.stock_code)}</b></td>
      <td>${escHtml(r.stock_name || '—')}</td>
      <td>${signalBadgeHtml(r.signal, r.signal_score_mismatch, sc)}</td>
      <td class="num">${sc != null ? sc : '—'}</td>
      <td class="num">${conf != null ? conf : '—'}</td>
      <td>${escHtml(ver?.version || '—')}</td>
      <td class="num" style="font-weight:600;color:${ret30Color}">${ret30Txt}</td>
      <td class="num">${fmtDate(r.generated_at)}</td>
      <td>${statusBadgeHtml(r.status, r.error_message)}</td>
    </tr>`;
  }).join('');

  // 统一操作：点整行打开阅读器（报告 / 行情在阅读器里切换）；勾选框负责批量删除、导出等
  tbody.querySelectorAll('tr[data-id]').forEach(row => {
    row.addEventListener('click', async (e) => {
      if (e.target.closest('input,button')) return;
      const rep = await fullReport(parseInt(row.dataset.id, 10));
      if (rep) openReportReader(rep);
    });
  });

  tbody.querySelectorAll('.rep-chk').forEach(chk => {
    chk.addEventListener('change', () => {
      const rid = parseInt(chk.dataset.rid);
      chk.checked ? S.selectedReports.add(rid) : S.selectedReports.delete(rid);
      updateDeleteSelBtn();
    });
  });

  document.querySelectorAll('#report-table th.sortable').forEach(th => {
    th.onclick = () => {
      if (S.sortCol === th.dataset.sort) S.sortDir = S.sortDir === 'asc' ? 'desc' : 'asc';
      else { S.sortCol = th.dataset.sort; S.sortDir = 'desc'; }
      renderReportTable();
    };
  });
}

// ─── Report Reader ────────────────────────────────────────────────────────────
/** 列表只带摘要字段；要看全文/行情时拉整份报告，并并回列表行，之后再开不必重拉。 */
async function fullReport(rid) {
  const listed = S.reports.find(r => r.id === rid);
  if (listed && listed.raw_report != null && listed.market_snapshot != null) return listed;
  try {
    const full = await GET('/reports/' + rid);
    if (!full) return listed || null;
    if (listed) return Object.assign(listed, full);
    return full;
  } catch (e) {
    toast('读取报告失败：' + e.message, 'error');
    return null;
  }
}

function formatMarketSnapshot(snapshot) {
  if (!snapshot) return '暂无行情归档（AkShare 日线及分析附属字段）';
  try {
    const lines = [];
    lines.push(`股票: ${snapshot.stock_code || '—'} ${snapshot.stock_name || ''}`.trim());
    lines.push(`截止: ${snapshot.cutoff || '—'}`);
    lines.push(`数据源: ${snapshot.data_source || 'unknown'}`);
    if (snapshot.warning) lines.push(`警告: ${snapshot.warning}`);
    const io = snapshot.market_io_paths;
    if (io && (io.raw || io.processed)) {
      lines.push('');
      lines.push('本地落盘（项目根目录下相对路径见绝对路径字段）:');
      if (io.raw) lines.push(`  raw（处理前）: ${io.raw}`);
      if (io.processed) lines.push(`  processed（处理后）: ${io.processed}`);
    }
    if (snapshot.analysis_report_file) {
      lines.push(`AI 全文 txt: ${snapshot.analysis_report_file}`);
    }
    lines.push('');
    if (snapshot.info_fetcher_processed_text) {
      lines.push('─── InfoFetcher 处理后正文（与送入模型的 data_text 一致，对齐 stock_think_ds info.py processed）───');
      lines.push(snapshot.info_fetcher_processed_text);
      lines.push('');
      lines.push('─── 以下为基于 AkShare 日线整理的技术指标与近10日 K 线 ───');
    }
    lines.push('技术指标:');
    lines.push(JSON.stringify(snapshot.technical || {}, null, 2));
    lines.push('');
    lines.push(`基础信息字段数: ${Object.keys(snapshot.basic_info || {}).length}`);
    lines.push(`近10日数据条数: ${(snapshot.recent_prices || []).length}`);
    if ((snapshot.recent_prices || []).length) {
      lines.push('');
      lines.push('近10日样本:');
      lines.push(JSON.stringify(snapshot.recent_prices || [], null, 2));
    }
    if (snapshot.info_fetcher_raw_text) {
      lines.push('');
      lines.push('─── InfoFetcher raw（估值原始表、筹码原始等，对齐 info.py raw）───');
      lines.push(snapshot.info_fetcher_raw_text);
    }
    return lines.join('\n');
  } catch {
    return String(snapshot);
  }
}

function renderReaderContent() {
  const rep = S.activeReport;
  const body = document.getElementById('reader-body');
  if (!body || !rep) return;
  if (S.readerView === 'market') {
    let prefix = '';
    if (rep.status === 'failed' && rep.error_message) {
      prefix =
        '【说明】该条在 AI 或落库阶段失败时，库内可能未写入完整 market_snapshot；若 data 目录下已有对应 *_RAW / *_POST 文本，说明行情拉取阶段曾成功。\n\n';
    }
    body.textContent = prefix + formatMarketSnapshot(rep.market_snapshot);
    return;
  }
  if (rep.raw_report) {
    body.textContent = rep.raw_report;
  } else if (rep.status === 'failed') {
    const detail = rep.error_message
      ? escHtml(rep.error_message)
      : '未记录具体原因（可查看运行 uvicorn 的终端日志）。';
    body.innerHTML = `<div class="report-failed-wrap">
      <p style="color:var(--danger);font-weight:600;margin:0 0 10px">分析失败</p>
      <pre class="report-failed-detail" style="white-space:pre-wrap;word-break:break-word;margin:0;font-size:13px;line-height:1.45">${detail}</pre>
    </div>`;
  } else {
    body.innerHTML = `<span class="reader-placeholder">报告内容为空</span>`;
  }
}

function openReportReader(rep, view = 'report') {
  S.activeReport = rep;
  S.readerView = view;
  const reader = document.getElementById('report-reader');
  if (reader) reader.classList.remove('hidden');

  document.getElementById('reader-title').textContent = `${rep.stock_code} ${rep.stock_name || ''}`;
  const ver = S.prompts.find(p => p.id === rep.prompt_version_id);
  let meta = `${fmtDate(rep.generated_at)} · ${ver?.version || '未知版本'} · ${statusLabel(rep.status)}`;
  if (rep.status === 'failed' && rep.error_message) {
    const oneLine = String(rep.error_message).replace(/\s+/g, ' ').trim().slice(0, 120);
    meta += oneLine.length < String(rep.error_message).length ? ` · ${oneLine}…` : ` · ${oneLine}`;
  }
  document.getElementById('reader-meta').textContent = meta;

  const badges = document.getElementById('reader-badges');
  const sc = rep.composite_score;
  const conf = rep.confidence != null ? Math.round(rep.confidence * 100) + '%' : null;
  badges.innerHTML = `
    ${signalBadgeHtml(rep.signal, rep.signal_score_mismatch, sc)}
    ${sc != null ? `<span class="badge" style="background:#0d9488;color:#fff">评分 ${escHtml(sc)}</span>` : ''}
    ${conf ? `<span class="badge" style="background:#6366f1;color:#fff">置信 ${escHtml(conf)}</span>` : ''}
    ${reportHasMismatch(rep) ? `<span class="badge" style="background:#b45309;color:#fff" title="分数档与信号不一致">档差</span>` : ''}
    ${rep.user_note ? `<span class="badge" style="background:#f59e0b;color:#fff">有备注</span>` : ''}
  `;

  renderReaderContent();

  document.getElementById('report-note').value = rep.user_note || '';
  // 留空 = 标准口径（截止日次一交易日开盘）；预填截止日会在分析出炉前的开盘价买入
  const readerBuyDateEl = document.getElementById('rbt-buy-date');
  if (readerBuyDateEl) readerBuyDateEl.value = '';
  const readerExitDateEl = document.getElementById('rbt-exit-date');
  if (readerExitDateEl) readerExitDateEl.value = '';
  // 列表行已带回测，不必再拉一次整份报告
  if (Array.isArray(rep.backtests)) renderReaderBacktests(rep.backtests);
  else loadReaderBacktests(rep.id);

  document.querySelectorAll('#report-tbody tr').forEach(tr => {
    tr.classList.toggle('active-row', parseInt(tr.dataset.id) === rep.id);
  });
}

function closeReportReader() {
  S.activeReport = null;
  S.readerView = 'report';
  const reader = document.getElementById('report-reader');
  if (reader) reader.classList.add('hidden');
  document.querySelectorAll('#report-tbody tr').forEach(tr => tr.classList.remove('active-row'));
}

function renderReaderBacktests(rows) {
  const el = document.getElementById('reader-backtests');
  if (!el) return;
  if (!rows || !rows.length) { el.innerHTML = '<div class="muted">暂无回测记录</div>'; return; }
  el.innerHTML = rows.map(r => {
    const ret = r.return_pct != null ? _fmtScorecardPct(r.return_pct) : '—';
    const color = r.return_pct > 0 ? 'var(--up)' : r.return_pct < 0 ? 'var(--down)' : '';
    const bench = r.benchmark_return_pct != null ? `基准 ${_fmtScorecardPct(r.benchmark_return_pct)}` : '';
    const span = r.buy_trade_date ? `${escHtml(r.buy_trade_date)} → ${escHtml(r.exit_trade_date || '…')}` : '';
    return `<div class="bt-row" style="display:flex;flex-wrap:wrap;gap:10px;padding:4px 0;font-size:13px">
      <span>${holdingPeriodTypeLabel(r.holding_period_type)}</span>
      <span>${r.holding_period_type === 'fixed' ? escHtml(r.exit_trade_date || '指定日') : `${escHtml(r.holding_period_value)}天`}</span>
      <span style="font-weight:600;color:${color}">${ret}</span>
      <span class="muted">${bench}</span>
      <span class="muted">${span}</span>
      <span class="muted"${r.error_message ? ` title="${attrTitle(r.error_message)}"` : ''}>${escHtml(statusLabel(r.status))}</span>
    </div>`;
  }).join('');
}

/** 手动回测后刷新：同步回写到当前报告与列表行（「30日」列跟着更新）。 */
async function loadReaderBacktests(reportId) {
  try {
    const report = await GET('/reports/' + reportId);
    const rows = (report && report.backtests) || [];
    if (S.activeReport?.id === reportId) S.activeReport.backtests = rows;
    const listed = S.reports.find(r => r.id === reportId);
    if (listed) listed.backtests = rows;
    renderReaderBacktests(rows);
    renderReportTable();
  } catch (e) {
    const el = document.getElementById('reader-backtests');
    if (el) el.innerHTML = '<div class="muted">加载回测失败</div>';
  }
}

// ─── Batch Analysis ───────────────────────────────────────────────────────────
function sharedAnalysisCutoff() {
  const el = document.getElementById('launch-cutoff');
  if (el?.value) return el.value;
  const d = new Date();
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function collectBatchLaunchPayload() {
  const selectedCodes = [...S.analysisSelectedStocks];
  if (!selectedCodes.length) { toast('请先选中至少一只股票', 'error'); return null; }
  const promptId = document.getElementById('launch-prompt')?.value;
  if (!promptId) { toast('请选择提示词版本', 'error'); return null; }
  const stockIds = S.stocks.filter(s => selectedCodes.includes(s.code)).map(s => s.id);
  const extra = S.analysisStocks.filter(s => selectedCodes.includes(s.code) && s.id);
  const allIds = [...new Set([...stockIds, ...extra.map(s => s.id)])];
  if (!allIds.length) { toast('所选股票未找到可分析的 stock_id，请先导入到股票库或从已有清单加载', 'error'); return null; }
  const cap = S.maxBatchAnalyzeStocks;
  if (cap != null && allIds.length > cap) {
    toast(`批量分析最多允许 ${cap} 只股票（可在 .env 中调整 MAX_BATCH_ANALYZE_STOCKS；留空为不限制）`, 'error');
    return null;
  }
  return { promptId, allIds, cutoff: sharedAnalysisCutoff() };
}

async function postAnalyzeBatch(promptId, allIds, cutoff) {
  return POST('/analyze/batch', {
    prompt_version_id: parseInt(promptId, 10),
    stock_ids: allIds,
    analysis_cutoff: cutoff || null,
  });
}

function setLaunchButtonsDisabled(disabled) {
  const runBtn = document.getElementById('run-batch-btn');
  const cmpBtn = document.getElementById('compare-batch-btn');
  if (runBtn) runBtn.disabled = disabled;
  if (cmpBtn) cmpBtn.disabled = disabled;
}

async function runBatchAnalysis() {
  const spec = collectBatchLaunchPayload();
  if (!spec) return;
  setLaunchButtonsDisabled(true);
  try {
    const batch = await postAnalyzeBatch(spec.promptId, spec.allIds, spec.cutoff);
    S.pinnedBatchId = null;
    S.activeBatchId = batch.id;
    S.compareBatchIds = [batch.id];
    S.scorecardBatchIds = [];
    S.scorecardRefPromptId = null;
    S.activeBatchStatus = batch.status;
    toast(`批量任务已启动 #${batch.id}`);
    if (batch.batch_hint) toast(batch.batch_hint);
    updateBatchStopButtons(batch);
    startBatchPolling();
    await refreshBatchMonitor();
  } catch (e) {
    toast('批量启动失败：' + e.message, 'error');
  } finally {
    setLaunchButtonsDisabled(false);
  }
}

async function runCompareAnalysis() {
  const spec = collectBatchLaunchPayload();
  if (!spec) return;
  const otherId = document.getElementById('launch-prompt-b')?.value;
  if (!otherId) { toast('请选择对照提示词', 'error'); return; }
  if (String(otherId) === String(spec.promptId)) { toast('对照提示词须与主版本不同', 'error'); return; }
  if ((S.prompts || []).length < 2) { toast('需要至少两个提示词版本才能对照', 'error'); return; }
  if (!confirm(`将对 ${spec.allIds.length} 只股票用两个提示词各分析一遍（同一截止日）。调用次数约两倍。继续？`)) return;
  setLaunchButtonsDisabled(true);
  try {
    const first = await postAnalyzeBatch(spec.promptId, spec.allIds, spec.cutoff);
    let second = null;
    try {
      second = await postAnalyzeBatch(otherId, spec.allIds, spec.cutoff);
    } catch (e2) {
      toast('对照批次启动失败：' + e2.message + '（主批次已在跑）', 'error');
    }
    S.pinnedBatchId = null;
    S.activeBatchId = first.id;
    S.compareBatchIds = second ? [first.id, second.id] : [first.id];
    S.scorecardBatchIds = (S.compareBatchIds || []).slice();
    S.scorecardRefPromptId = spec.promptId;
    S.activeBatchStatus = first.status;
    toast(second
      ? `对照已启动 #${first.id} 与 #${second.id}（同一截止日）`
      : `批量任务已启动 #${first.id}`);
    if (first.batch_hint) toast(first.batch_hint);
    updateBatchStopButtons(first);
    startBatchPolling();
    await refreshBatchMonitor();
  } catch (e) {
    toast('对照启动失败：' + e.message, 'error');
  } finally {
    setLaunchButtonsDisabled(false);
  }
}

function trackedBatchIdsForStop() {
  const ids = [];
  const seen = new Set();
  for (const id of [S.activeBatchId, ...(S.compareBatchIds || [])]) {
    if (id == null || seen.has(id)) continue;
    seen.add(id);
    ids.push(id);
  }
  return ids;
}

function startBatchPolling() {
  if (S.batchPoller) clearInterval(S.batchPoller);
  S.batchPoller = setInterval(() => { refreshBatchMonitor(); }, 3000);
}

/** 运行中 / 排队 / 正在停止 时显示停止按钮（与 HTML 初始 hidden 配合）。 */
function updateBatchStopButtons(active) {
  const liveBtn = document.getElementById('batch-live-stop-btn');
  if (!liveBtn) return;
  const canStop = active && ['pending', 'running', 'stopping'].includes(active.status);
  if (canStop) {
    liveBtn.classList.remove('hidden');
    const stopping = active.status === 'stopping' || active.stop_requested;
    liveBtn.disabled = stopping;
    liveBtn.textContent = stopping ? '停止中…' : '停止';
  } else {
    liveBtn.classList.add('hidden');
    liveBtn.disabled = false;
    liveBtn.textContent = '停止';
  }
}

function stopBatchPolling() {
  if (!S.batchPoller) return;
  clearInterval(S.batchPoller);
  S.batchPoller = null;
}

const RETRYABLE_REPORT_STATUSES = ['failed', 'cancelled'];

/** 已结束且含失败/已取消报告的批次才显示「重跑失败」。 */
function updateBatchRetryButton() {
  const btn = document.getElementById('batch-live-retry-btn');
  if (!btn) return;
  const n = (S.batchReports || []).filter(r => RETRYABLE_REPORT_STATUSES.includes(r.status)).length;
  const show = (S.retryableBatchIds || []).length > 0 && n > 0;
  btn.classList.toggle('hidden', !show);
  btn.textContent = show ? `重跑失败(${n})` : '重跑失败';
}

async function onRetryBatchClick() {
  const ids = S.retryableBatchIds || [];
  const n = (S.batchReports || []).filter(r => RETRYABLE_REPORT_STATUSES.includes(r.status)).length;
  if (!ids.length || !n) { toast('当前批次没有失败或已取消的报告', 'error'); return; }
  if (!confirm(`按原提示词、原截止日重跑 ${n} 条失败/已取消的报告？`)) return;
  let requeued = 0;
  for (const id of ids) {
    try {
      const res = await POST('/batches/' + id + '/retry', {});
      requeued += res?.requeued || 0;
    } catch (e) {
      toast(`重跑 #${id} 失败：` + e.message, 'error');
    }
  }
  if (!requeued) return;
  toast(`已重新排队 ${requeued} 条`);
  S.retryableBatchIds = [];
  updateBatchRetryButton();
  startBatchPolling();
  await refreshBatchMonitor();
}


/** 历史批次下拉：最近 50 个，保留当前钉住的那一个。 */
function renderBatchHistorySelect(batches) {
  const sel = document.getElementById('batch-history-select');
  if (!sel) return;
  const want = S.pinnedBatchId ? String(S.pinnedBatchId) : '';
  const opts = ['<option value="">最新批次</option>'].concat(
    batches.slice(0, 50).map((b) => {
      const when = fmtDate(b.created_at).slice(5);
      const st = statusLabel(b.status);
      return `<option value="${b.id}">#${b.id} ${escHtml(b.prompt_version || '')} · ${b.completed_count}/${b.total_count} · ${escHtml(st)} · ${escHtml(when)}</option>`;
    }),
  ).join('');
  if (sel.dataset.sig !== opts) {
    sel.innerHTML = opts;
    sel.dataset.sig = opts;
  }
  sel.value = [...sel.options].some(o => o.value === want) ? want : '';
  // 报告筛选的「批次」用同一份列表
  const fb = document.getElementById('f-batch');
  if (fb) {
    const prev = fb.value;
    const fbOpts = '<option value="">全部批次</option>' + batches.slice(0, 50).map(b =>
      `<option value="${b.id}">#${b.id} ${escHtml(b.prompt_version || '')} · ${escHtml(fmtDate(b.created_at).slice(5))}</option>`).join('');
    if (fb.dataset.sig !== fbOpts) { fb.innerHTML = fbOpts; fb.dataset.sig = fbOpts; }
    fb.value = [...fb.options].some(o => o.value === prev) ? prev : '';
  }
}

async function onBatchHistoryChange(e) {
  const id = parseInt(e.target.value, 10);
  if (Number.isInteger(id)) {
    S.pinnedBatchId = id;
    S.activeBatchId = id;
    S.compareBatchIds = [id];
  } else {
    S.pinnedBatchId = null;
    S.activeBatchId = null;
    S.compareBatchIds = [];
  }
  await refreshBatchMonitor();
  if (S.activeBatchStatus && ['pending', 'running', 'stopping'].includes(S.activeBatchStatus)) startBatchPolling();
}

async function refreshBatchMonitor() {
  const statusEl = document.getElementById('batch-status');
  const metaEl = document.getElementById('batch-live-meta');
  const bodyEl = document.getElementById('batch-live-body');
  if (!metaEl || !bodyEl) return;

  if (S.batchPollBusy) return;
  S.batchPollBusy = true;
  try {
    const batches = await GET('/batches');
    renderBatchHistorySelect(batches || []);
    const liveSt = ['pending', 'running', 'stopping'];
    const doneSt = ['completed', 'failed', 'stopped'];
    const liveAll = (batches || []).filter(b => liveSt.includes(b.status));
    // 手动选了历史批次就只看它（它跑完就停轮询）；选回「最新批次」恢复跟随
    const pinned = S.pinnedBatchId ? (batches || []).find(b => b.id === S.pinnedBatchId) : null;
    if (S.pinnedBatchId && !pinned) S.pinnedBatchId = null;
    const pairIds = S.compareBatchIds || [];
    const live = pinned
      ? (liveSt.includes(pinned.status) ? [pinned] : [])
      : (pairIds.length ? liveAll.filter(b => pairIds.includes(b.id)) : liveAll);
    const tracked = S.activeBatchId ? (batches || []).find(b => b.id === S.activeBatchId) : null;
    const active = pinned || live.find(b => b.id === S.activeBatchId) || live[0] || tracked
      || (batches || []).find(b => doneSt.includes(b.status));
    if (!active) {
      if (statusEl) statusEl.classList.add('hidden');
      metaEl.textContent = '无运行中任务';
      S.activeBatchId = null;
      S.batchReports = [];
      S.batchComparePacks = null;
      S.retryableBatchIds = [];
      renderBatchLiveTable();
      updateBatchStopButtons(null);
      updateBatchRetryButton();
      stopBatchPolling();
      return;
    }

    S.activeBatchId = active.id;
    S.activeBatchStatus = active.status;
    updateBatchStopButtons(active);
    if (statusEl) {
      statusEl.classList.remove('hidden');
      statusEl.textContent = `批量#${active.id} ${active.completed_count}/${active.total_count}`;
    }
    const running = ['pending', 'running', 'stopping'].includes(active.status);
    let meta = `#${active.id} ${statusLabel(active.status)} ${active.completed_count}/${active.total_count}`
      + ` · 成功 ${active.success_count} · 失败 ${active.failed_count}`
      + (running && active.current_stock_code ? ` · 当前 ${active.current_stock_code}` : '');
    const pair = (S.compareBatchIds || []).map(id => (batches || []).find(b => b.id === id)).filter(Boolean);
    if (pair.length > 1) {
      const nDone = pair.filter(b => doneSt.includes(b.status)).length;
      meta = `对照 ${nDone}/${pair.length}  ` + meta;
    }
    metaEl.textContent = meta;

    const fetchIds = pair.length > 1 ? pair.map(b => b.id) : [active.id];
    const packs = [];
    for (const id of fetchIds) {
      const rows = await GET('/batches/' + id + '/reports') || [];
      const b = (batches || []).find(x => x.id === id) || {};
      packs.push({ id, version: b.prompt_version || ('#' + id), rows });
    }
    S.batchComparePacks = packs.length > 1 ? packs : null;
    S.batchReports = packs.flatMap(p => p.rows || []);
    S.retryableBatchIds = packs
      .filter(p => {
        const b = (batches || []).find(x => x.id === p.id);
        return b && doneSt.includes(b.status) && (p.rows || []).some(r => RETRYABLE_REPORT_STATUSES.includes(r.status));
      })
      .map(p => p.id);
    if (S.batchComparePacks) {
      const disagreeN = buildCompareLiveRows(S.batchComparePacks).filter(x => x.disagree).length;
      metaEl.textContent = meta + ` · 分歧 ${disagreeN}`;
    }
    renderBatchLiveTable();
    updateBatchRetryButton();

    const finished = doneSt.includes(active.status);
    if (live.length) {
      if (finished) S.activeBatchId = live[0].id;
      return;
    }
    if (finished) {
      stopBatchPolling();
      updateBatchStopButtons(null);
      await loadReports().catch(() => {});
      loadPromptScorecard().catch(() => {});
      if (statusEl) statusEl.textContent = `批量#${active.id} 已完成 ${active.completed_count}/${active.total_count}`;
    }
  } catch (e) {
    metaEl.textContent = '进度同步中…';
  } finally {
    S.batchPollBusy = false;
  }
}

function compareLiveStockKey(r) {
  if (r && r.stock_id != null) return 'id:' + r.stock_id;
  return 'code:' + String((r && r.stock_code) || '');
}

function buildCompareLiveRows(packs) {
  if (!packs || packs.length < 2) return [];
  const a = packs[0];
  const b = packs[1];
  const mapA = new Map();
  for (const r of a.rows || []) mapA.set(compareLiveStockKey(r), r);
  const mapB = new Map();
  for (const r of b.rows || []) mapB.set(compareLiveStockKey(r), r);
  const keys = [...new Set([...mapA.keys(), ...mapB.keys()])];
  const rows = keys.map((k) => {
    const ra = mapA.get(k);
    const rb = mapB.get(k);
    const bothDone = !!(ra && rb && ra.status === 'completed' && rb.status === 'completed');
    const sa = ra && ra.status === 'completed' ? String(ra.signal || '') : '';
    const sb = rb && rb.status === 'completed' ? String(rb.signal || '') : '';
    const disagree = bothDone && sa !== sb;
    const src = ra || rb || {};
    return { ra, rb, disagree, bothDone, code: src.stock_code, name: src.stock_name };
  });
  rows.sort((x, y) => Number(y.disagree) - Number(x.disagree) || String(x.code || '').localeCompare(String(y.code || ''), 'zh'));
  return rows;
}

function setBatchLiveHead(pairMode) {
  const tr = document.querySelector('#batch-live-table thead tr');
  if (!tr) return;
  tr.innerHTML = pairMode
    ? '<th>代码</th><th>名称</th><th>主信号</th><th>对照信号</th><th>主30日</th><th>对照30日</th><th>分歧</th><th>查看</th>'
    : '<th>代码</th><th>名称</th><th>状态</th><th>信号</th><th>评分</th>';
}

function renderBatchLiveTable() {
  const tbody = document.getElementById('batch-live-body');
  if (!tbody) return;
  const packs = S.batchComparePacks;
  if (packs && packs.length > 1) {
    setBatchLiveHead(true);
    const rows = buildCompareLiveRows(packs);
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="muted center">暂无明细</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((row) => {
      const ra = row.ra;
      const rb = row.rb;
      const disc = row.disagree ? '<span class="neg">是</span>' : (row.bothDone ? '—' : '未齐');
      const btnA = ra ? `<button class="sm-btn batch-open-report" data-rid="${ra.id}">主</button>` : '';
      const btnB = rb ? `<button class="sm-btn batch-open-report" data-rid="${rb.id}">对照</button>` : '';
      const retA = ra ? reportTrading30Return(ra) : null;
      const retB = rb ? reportTrading30Return(rb) : null;
      const retCls = (v) => (v > 0 ? 'pos' : v < 0 ? 'neg' : '');
      return `<tr>
      <td>${escHtml(row.code || '-')}</td>
      <td>${escHtml(row.name || '-')}</td>
      <td>${ra ? signalBadgeHtml(ra.signal, ra.signal_score_mismatch, ra.composite_score) : '—'}</td>
      <td>${rb ? signalBadgeHtml(rb.signal, rb.signal_score_mismatch, rb.composite_score) : '—'}</td>
      <td class="${retCls(retA)}">${_fmtScorecardPct(retA)}</td>
      <td class="${retCls(retB)}">${_fmtScorecardPct(retB)}</td>
      <td>${disc}</td>
      <td style="white-space:nowrap">${btnA}${btnB}</td>
    </tr>`;
    }).join('');
    tbody.querySelectorAll('.batch-open-report').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.stopPropagation();
        await openBatchLiveReport(parseInt(btn.dataset.rid, 10), 'report');
      });
    });
    return;
  }
  setBatchLiveHead(false);
  if (!S.batchReports.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="muted center">暂无明细</td></tr>';
    return;
  }
  // 与报告表同一操作：点整行打开阅读器
  tbody.innerHTML = S.batchReports.map(r => `
    <tr data-rid="${escHtml(r.id)}" class="clickable" title="点击查看报告">
      <td class="mono">${escHtml(r.stock_code || '-')}</td>
      <td>${escHtml(r.stock_name || '-')}</td>
      <td>${statusBadgeHtml(r.status, r.error_message)}</td>
      <td>${signalBadgeHtml(r.signal, r.signal_score_mismatch, r.composite_score)}</td>
      <td class="num">${r.composite_score != null ? escHtml(r.composite_score) : '—'}</td>
    </tr>
  `).join('');

  tbody.querySelectorAll('tr[data-rid]').forEach(row => {
    row.addEventListener('click', () => openBatchLiveReport(parseInt(row.dataset.rid, 10), 'report'));
  });
}

async function openBatchLiveReport(rid, view) {
  const rep = await fullReport(rid);
  if (rep) openReportReader(rep, view);
}

// ─── Prompt Manager Modal ─────────────────────────────────────────────────────
function openPromptManager() {
  if (!(S.promptScorecard || []).length) loadPromptScorecard().catch(() => {});
  renderPromptManagerList();
  openModal('modal-prompts');
}

function renderPromptManagerList() {
  const el = document.getElementById('prompt-manager-list');
  if (!el) return;
  const q = (document.getElementById('prompt-search')?.value || '').toLowerCase();
  const statusFilter = document.getElementById('prompt-status-filter')?.value || '';
  let prompts = S.prompts;
  if (q) prompts = prompts.filter(p =>
    (p.version || '').toLowerCase().includes(q) || (p.name || '').toLowerCase().includes(q));
  if (statusFilter) prompts = prompts.filter(p => p.status === statusFilter);

  if (!prompts.length) { el.innerHTML = '<div class="empty-state">无匹配提示词</div>'; return; }
  el.innerHTML = prompts.map(p => {
    const sc = (S.promptScorecard || []).find(x => x.prompt_version_id === p.id);
    let sub = escHtml(p.name || '—');
    if (sc && sc.buy_n30) {
      sub += ` · 买入30日 ${_fmtScorecardPct(sc.buy_mean_return_pct)} (n=${sc.buy_n30})`;
    } else if (sc && sc.completed_n) {
      sub += ` · 完成 ${sc.completed_n}`;
    }
    return `
    <div class="prompt-item" data-pid="${escHtml(p.id)}">
      <div class="prompt-item-left">
        <div class="prompt-item-version">${escHtml(p.version)}${p.is_active ? ' ⭐' : ''}${p.report_count ? ' 🔒' : ''}</div>
        <div class="prompt-item-name">${sub}</div>
      </div>
      <span class="badge ${escHtml(p.status || '')} prompt-item-badge">${escHtml(p.status || '')}</span>
    </div>`;
  }).join('');

  el.querySelectorAll('.prompt-item').forEach(item => {
    item.addEventListener('click', () => {
      el.querySelectorAll('.prompt-item').forEach(x => x.classList.remove('selected'));
      item.classList.add('selected');
      renderPromptEditorPanel(parseInt(item.dataset.pid));
    });
  });
}

/** 复制版本时建议的新版本号：末尾数字 +1，避开已有版本号。 */
function nextPromptVersion(version) {
  const taken = new Set((S.prompts || []).map(p => p.version));
  const base = String(version || 'v1');
  const m = base.match(/^(.*?)(\d+)$/);
  for (let i = 1; i < 1000; i++) {
    const candidate = m ? `${m[1]}${Number(m[2]) + i}` : `${base}-${i + 1}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `${base}-copy`;
}

/** 模板编辑器下方的可用占位符（来自 /api/app-settings，与后端校验同一张表）。 */
function placeholderHelpHtml(locked) {
  const ph = S.appSettings?.prompt_placeholders || {};
  const names = Object.keys(ph);
  if (!names.length) return '';
  return `<div class="placeholder-help">可用占位符${locked ? '' : '（点击插入）'}：${names.map(n =>
    `<code data-ph="${escHtml(n)}" title="${attrTitle(ph[n])}" style="cursor:${locked ? 'default' : 'pointer'}">{${escHtml(n)}}</code>`).join(' ')}
    <span class="muted">· 其它 {名字} 会被拒绝保存</span></div>`;
}

/** ``draft``：预填的新版本（复制时用），没有 id。 */
function renderPromptEditorPanel(id, draft = null) {
  const p = draft || (id ? S.prompts.find(x => x.id === id) : null);
  const saved = Boolean(p && p.id);
  const panel = document.getElementById('prompt-editor-panel');
  if (!panel) return;
  // 已出报告的版本：模板与模型参数锁定，否则成绩单会把新旧提示词算成同一版本（服务端同样拒绝）。
  const locked = saved && (p.report_count || 0) > 0;
  const lockAttr = locked ? ' disabled' : '';

  panel.innerHTML = `
    ${locked ? `<div class="muted small" style="margin-bottom:8px">该版本已有 ${escHtml(p.report_count)} 份报告：版本号、模板与模型参数已锁定，只能改名称、状态、启用。要改提示词请「复制为新版本」。</div>` : ''}
    ${draft ? `<div class="muted small" style="margin-bottom:8px">复制自 ${escHtml(draft.copied_from || '')}，改好后保存为新版本。</div>` : ''}
    <div class="prompt-form-grid">
      <div>
        <label for="pe-version">版本号</label><input id="pe-version" aria-label="版本号" value="${escHtml(p?.version || '')}"${lockAttr}>
        <label for="pe-name">名称</label><input id="pe-name" aria-label="提示词名称" value="${escHtml(p?.name || '')}">
        <label for="pe-model">模型</label><input id="pe-model" aria-label="模型" value="${escHtml(p?.model_name || DEFAULT_PROMPT_MODEL)}"${lockAttr}>
        <label for="pe-temp">temperature</label><input id="pe-temp" type="number" step="0.1" min="0" max="2" aria-label="temperature" value="${p?.temperature ?? DEFAULT_PROMPT_TEMPERATURE}"${lockAttr}>
        <label for="pe-topp">top_p</label><input id="pe-topp" type="number" step="0.1" min="0" max="1" aria-label="top_p" value="${p?.top_p ?? 1}"${lockAttr}>
        <div class="muted small" style="margin:-4px 0 8px">top_p 表示抽样范围。1 代表基本不裁剪候选词，越低越保守；通常与 temperature 二选一微调，默认保持 1 即可。</div>
        <label for="pe-tokens">max_tokens</label><input id="pe-tokens" type="number" step="1" aria-label="max_tokens" value="${p?.max_tokens ?? DEFAULT_PROMPT_MAX_TOKENS}"${lockAttr}>
        <label style="display:flex;align-items:center;gap:6px;margin-top:8px">
          <input type="checkbox" id="pe-web-search" ${p?.web_search === true ? 'checked' : ''}${lockAttr}> 开启 web_search
        </label>
        <label style="display:flex;align-items:center;gap:6px;margin-top:8px">
          <input type="checkbox" id="pe-deep-think" ${p?.deep_think !== false ? 'checked' : ''}${lockAttr}> 开启 deep_think
        </label>
        <label for="pe-status">状态</label>
        <select id="pe-status" aria-label="提示词状态">
          <option value="draft" ${p?.status==='draft'?'selected':''}>draft</option>
          <option value="active" ${p?.status==='active'?'selected':''}>active</option>
          <option value="archived" ${p?.status==='archived'?'selected':''}>archived</option>
        </select>
        <label style="display:flex;align-items:center;gap:6px;margin-top:8px">
          <input type="checkbox" id="pe-active" ${p?.is_active?'checked':''}> 设为当前启用版本
        </label>
        <input type="hidden" id="pe-id" value="${saved ? p.id : ''}">
      </div>
      <div>
        <label for="pe-template">提示词模板</label>
        <textarea id="pe-template" aria-label="提示词模板" rows="22" style="width:100%;padding:8px;border:1px solid var(--border);border-radius:6px;resize:vertical;font-family:monospace;font-size:12px"${lockAttr}>${escHtml(p?.template || '')}</textarea>
        ${placeholderHelpHtml(locked)}
        ${(p?.template_warnings || []).map(w => `<div class="chip warn" style="margin-top:6px">⚠ ${escHtml(w)}</div>`).join('')}
      </div>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px">
      ${saved ? `<button class="btn danger sm-btn" id="pe-archive-btn" style="margin-right:auto">归档</button>` : ''}
      ${saved ? `<button class="btn danger sm-btn" id="pe-delete-btn">删除</button>` : ''}
      ${saved ? `<button class="btn sm-btn" id="pe-clone-btn">复制为新版本</button>` : ''}
      <button class="btn primary" id="save-prompt-btn">保存</button>
    </div>`;

  document.getElementById('save-prompt-btn').addEventListener('click', savePrompt);
  // 点占位符就插到光标处
  panel.querySelectorAll('.placeholder-help [data-ph]').forEach((chip) => {
    chip.addEventListener('click', () => {
      const ta = document.getElementById('pe-template');
      if (!ta || ta.disabled) return;
      const token = '{' + chip.dataset.ph + '}';
      const at = ta.selectionStart ?? ta.value.length;
      ta.value = ta.value.slice(0, at) + token + ta.value.slice(ta.selectionEnd ?? at);
      ta.focus();
      ta.selectionStart = ta.selectionEnd = at + token.length;
    });
  });
  if (saved) {
    document.getElementById('pe-clone-btn').addEventListener('click', () => {
      document.querySelectorAll('#prompt-manager-list .prompt-item').forEach(x => x.classList.remove('selected'));
      renderPromptEditorPanel(null, {
        ...p,
        id: null,
        version: nextPromptVersion(p.version),
        status: 'draft',
        is_active: false,
        report_count: 0,
        copied_from: p.version,
      });
    });
    document.getElementById('pe-archive-btn').addEventListener('click', async () => {
      if (!confirm('确认归档此版本？')) return;
      try {
        await POST('/prompts/' + p.id + '/archive');
        S.prompts = await GET('/prompts') || [];
        renderPromptManagerList();
        panel.innerHTML = '<div class="empty-state" style="padding:40px 0">版本已归档，请选择其他版本</div>';
        populatePromptSelects();
        toast('已归档');
      } catch(e) { toast('归档失败：' + e.message, 'error'); }
    });
    document.getElementById('pe-delete-btn').addEventListener('click', async () => {
      if (!confirm('确认删除此提示词版本？已绑定报告/批次的版本不可删除。')) return;
      try {
        await DEL('/prompts/' + p.id);
        S.prompts = await GET('/prompts') || [];
        renderPromptManagerList();
        panel.innerHTML = '<div class="empty-state" style="padding:40px 0">版本已删除，请选择其他版本</div>';
        populatePromptSelects();
        toast('提示词已删除');
      } catch (e) {
        toast('删除失败：' + e.message, 'error');
      }
    });
  }
}

async function savePrompt() {
  const id = document.getElementById('pe-id')?.value;
  const tempRaw = parseFloat(String(document.getElementById('pe-temp')?.value ?? '').trim());
  const topPRaw = parseFloat(String(document.getElementById('pe-topp')?.value ?? '').trim());
  const tokensRaw = parseInt(String(document.getElementById('pe-tokens')?.value ?? '').trim(), 10);
  const body = {
    version: document.getElementById('pe-version')?.value || '',
    name: document.getElementById('pe-name')?.value || '',
    model_name: document.getElementById('pe-model')?.value || DEFAULT_PROMPT_MODEL,
    temperature: Number.isFinite(tempRaw) ? tempRaw : DEFAULT_PROMPT_TEMPERATURE,
    top_p: Number.isFinite(topPRaw) ? topPRaw : 1,
    max_tokens: Number.isFinite(tokensRaw) ? tokensRaw : DEFAULT_PROMPT_MAX_TOKENS,
    web_search: Boolean(document.getElementById('pe-web-search')?.checked),
    deep_think: document.getElementById('pe-deep-think')?.checked ?? true,
    status: document.getElementById('pe-status')?.value || 'draft',
    is_active: document.getElementById('pe-active')?.checked || false,
    template: document.getElementById('pe-template')?.value || '',
  };
  try {
    const savedPrompt = id ? await api('PUT', '/prompts/' + id, body) : await POST('/prompts', body);
    S.prompts = await GET('/prompts') || [];
    renderPromptManagerList();
    populatePromptSelects();
    // 新建后继续编辑刚存下的这一版，再点保存是更新而不是重复新建
    if (savedPrompt?.id) {
      renderPromptEditorPanel(savedPrompt.id);
      document.querySelector(`#prompt-manager-list .prompt-item[data-pid="${savedPrompt.id}"]`)?.classList.add('selected');
    }
    const warn = (savedPrompt?.template_warnings || [])[0];
    toast(warn ? '已保存，但：' + warn : '提示词已保存', warn ? 'error' : 'info');
  } catch (e) { toast('保存失败：' + e.message, 'error'); }
}

// ─── Import Modal ─────────────────────────────────────────────────────────────
// 导入只有一个入口（股票列表管理台）；结果文件 / 已有清单 CSV 直接拖进来即可，不再单设「系统文件」页签。
function openImportModal() {
  S.importLocalFile = null;
  const listSel = document.getElementById('import-list-select');
  if (listSel) {
    listSel.innerHTML = '<option value="">-- 不加入清单 --</option>' +
      S.stockLists.map(l => `<option value="${l.id}">${escHtml(l.name)}</option>`).join('');
    // 当前正在看某个清单时默认加进去，少一步
    if (S.activeListId !== 'all') listSel.value = String(S.activeListId);
  }
  const nameEl = document.getElementById('import-list-name');
  if (nameEl) nameEl.value = '';
  setImportExcelHint('');
  document.getElementById('import-text').value = '';
  updateImportParseHint();
  openModal('modal-import');
  setTimeout(() => document.getElementById('import-text')?.focus(), 50);
}

/** 文本框实时提示能识别几只，导入前就知道格式对不对。 */
function updateImportParseHint() {
  const el = document.getElementById('import-parse-hint');
  if (!el) return;
  const text = document.getElementById('import-text')?.value.trim() || '';
  if (S.importLocalFile && !text) { el.textContent = ''; return; }
  const n = text ? parseTextToStocks(text).length : 0;
  el.textContent = text ? (n ? `识别到 ${n} 只股票` : '没有识别到股票代码') : '';
  el.classList.toggle('warn-text', Boolean(text) && !n);
}
function setImportExcelHint(text) {
  const el = document.getElementById('import-excel-hint');
  if (!el) return;
  if (text) {
    el.textContent = text;
    el.classList.remove('hidden');
  } else {
    el.textContent = '';
    el.classList.add('hidden');
  }
}

function isExcelImportFile(file) {
  const name = (file?.name || '').toLowerCase();
  return name.endsWith('.xlsx') || name.endsWith('.xls');
}

async function readLocalTextFile(file) {
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  for (const enc of ['utf-8', 'gb18030']) {
    try {
      return new TextDecoder(enc, { fatal: true }).decode(bytes);
    } catch {
      /* 下一编码 */
    }
  }
  return new TextDecoder('utf-8').decode(bytes);
}

async function ingestImportFile(file) {
  if (!file) return;
  if (isExcelImportFile(file)) {
    S.importLocalFile = file;
    document.getElementById('import-text').value = '';
    setImportExcelHint(`已选择 Excel「${file.name}」，导入时由服务端解析（请勿用文本框粘贴二进制）。`);
    toast('已选择 Excel，导入时由服务端解析');
    return;
  }
  S.importLocalFile = null;
  setImportExcelHint('');
  document.getElementById('import-text').value = await readLocalTextFile(file);
  updateImportParseHint();
}

async function postImportFile(file, listName, listId) {
  const fd = new FormData();
  fd.append('file', file);
  if (listName) fd.append('list_name', listName);
  if (listId) fd.append('list_id', String(listId));
  const res = await fetch(BASE + '/stocks/import-file', { method: 'POST', body: fd });
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new Error(formatHttpErrorDetail(data?.detail, res.status));
  return data;
}

async function doImport() {
  const listId = document.getElementById('import-list-select')?.value || '';
  const listName = document.getElementById('import-list-name')?.value.trim() || '';
  const text = document.getElementById('import-text')?.value.trim() || '';
  const useExcelFile = S.importLocalFile && isExcelImportFile(S.importLocalFile) && !text;
  const stocksToAdd = useExcelFile ? [] : parseTextToStocks(text);
  if (!useExcelFile && !stocksToAdd.length) { toast('未解析到有效股票', 'error'); return; }

  const btn = document.getElementById('do-import-btn');
  if (btn) { btn.disabled = true; btn.textContent = '导入中…'; }
  try {
    const result = useExcelFile
      ? await postImportFile(S.importLocalFile, listName || null, listId ? parseInt(listId, 10) : null)
      : await POST('/stocks/import-text', {
        content: stocksToImportText(stocksToAdd),
        list_name: listName || null,
        list_id: listId ? parseInt(listId, 10) : null,
        append_to_list: !!listId && !listName,
      });
    mergeImportedStocksIntoState(Array.isArray(result.stocks) ? result.stocks : []);
    const [freshStocks, freshLists] = await Promise.all([GET('/stocks'), GET('/stock-lists')]);
    S.stocks = freshStocks || [];
    S.stockLists = freshLists || [];
    renderStockListNav();
    renderStocksTable();
    populateAnalysisListSelect();
    closeModal('modal-import');
    const listMsg = result.added_to_list != null ? `，清单新增 ${result.added_to_list} 只` : '';
    toast(`导入完成：${result.created || 0} 新增, ${result.total} 总计${listMsg}`);
  } catch (e) {
    toast('导入失败：' + e.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '导入'; }
  }
}
function mergeImportedStocksIntoState(imported) {
  if (!imported?.length) return;
  const byId = new Map((S.stocks || []).map(s => [s.id, s]));
  for (const s of imported) {
    if (!s || s.id == null) continue;
    byId.set(s.id, { ...(byId.get(s.id) || {}), id: s.id, code: s.code, name: s.name || '' });
  }
  S.stocks = [...byId.values()];
}

function rewriteImportDelimiters(text) {
  if (!text) return '';
  return String(text).split(/\r?\n/).map((line) => {
    if (line.includes(',')) return line;
    return line.replace(/\t/g, ',').replace(/，/g, ',');
  }).join('\n');
}

function parseCsvRecords(text) {
  const s = String(text || '').replace(/^\ufeff/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const records = [];
  let row = [];
  let field = '';
  let i = 0;
  let inQuotes = false;
  while (i < s.length) {
    const c = s[i];
    if (inQuotes) {
      if (c === '"') {
        if (s[i + 1] === '"') { field += '"'; i += 2; continue; }
        inQuotes = false;
        i += 1;
        continue;
      }
      field += c;
      i += 1;
      continue;
    }
    if (c === '"') { inQuotes = true; i += 1; continue; }
    if (c === ',') { row.push(field); field = ''; i += 1; continue; }
    if (c === '\n') {
      row.push(field);
      records.push(row);
      row = [];
      field = '';
      i += 1;
      continue;
    }
    field += c;
    i += 1;
  }
  if (inQuotes || field.length || row.length) {
    row.push(field);
    records.push(row);
  }
  return records.filter((r) => r.some((cell) => String(cell || '').trim() !== ''));
}

function normalizeCsvHeaderCell(h) {
  return String(h || '').trim().toLowerCase().replace(/^\ufeff/, '').replace(/"/g, '');
}

function stocksToImportText(stocks) {
  return (stocks || []).map((s) => {
    const code = s.code || '';
    const name = s.name || '';
    if (!name) return code;
    return `${code},${btCsvEscape(name)}`;
  }).join('\n');
}

function parseTextToStocks(text) {
  if (!text) return [];
  const records = parseCsvRecords(rewriteImportDelimiters(text));
  if (!records.length) return [];
  const header = records[0].map(normalizeCsvHeaderCell);
  const hasHeader = header.some((h) => CSV_SYM_KEYS.has(h));
  const symIdx = hasHeader ? header.findIndex((h) => CSV_SYM_KEYS.has(h)) : 0;
  const nameIdx = hasHeader ? header.findIndex((h) => CSV_NAME_KEYS.has(h)) : 1;
  const start = hasHeader ? 1 : 0;
  const rows = [];
  const seen = new Set();
  for (const cols of records.slice(start)) {
    const raw = String(cols[symIdx] || '').trim();
    const code = btNormalizeCode(raw);
    if (!code) continue;
    if (seen.has(code)) continue;
    seen.add(code);
    const name = nameIdx >= 0 ? String(cols[nameIdx] || '').trim() : '';
    rows.push({ code, name: name || null });
  }
  return rows;
}

function parseResultCsvRows(text) {
  const records = parseCsvRecords(rewriteImportDelimiters(text));
  if (!records.length) return [];
  const header = records[0].map(normalizeCsvHeaderCell);
  const symIdx = header.findIndex((h) => CSV_SYM_KEYS.has(h));
  const nameIdx = header.findIndex((h) => CSV_NAME_KEYS.has(h));
  const scoreIdx = header.findIndex((h) => CSV_SCORE_KEYS.has(h));
  if (symIdx < 0) return [];
  const rows = [];
  for (const cols of records.slice(1)) {
    const raw = String(cols[symIdx] || '').trim();
    const code = btNormalizeCode(raw);
    if (!code) continue;
    const scoreRaw = scoreIdx >= 0 ? String(cols[scoreIdx] ?? '').trim() : '';
    let score = null;
    if (scoreRaw !== '') {
      const n = Number(scoreRaw);
      score = Number.isFinite(n) ? n : null;
    }
    rows.push({
      symbol: code,
      name: nameIdx >= 0 ? String(cols[nameIdx] || '').trim() : '',
      composite_score: score,
    });
  }
  const seen = new Set();
  return rows.filter((r) => { if (seen.has(r.symbol)) return false; seen.add(r.symbol); return true; });
}

// ─── New List / Add to List / Save as List ────────────────────────────────────
async function doNewList() {
  const name = document.getElementById('new-list-name').value.trim();
  const desc = document.getElementById('new-list-desc').value.trim();
  if (!name) { toast('请输入列表名称', 'error'); return; }
  try {
    const lst = await POST('/stock-lists', { name, description: desc });
    S.stockLists.push(lst);
    renderStockListNav();
    populateAnalysisListSelect();
    closeModal('modal-new-list');
    toast('列表已创建');
  } catch (e) { toast('创建失败：' + e.message, 'error'); }
}

function openAddToListModal() {
  if (!S.selectedStocks.size) { toast('请先选中股票', 'error'); return; }
  if (!S.stockLists.length) { toast('请先创建清单', 'error'); return; }
  const opts = document.getElementById('add-list-options');
  opts.innerHTML = S.stockLists.map(l => `
    <div style="padding:8px 4px;display:flex;align-items:center;gap:8px">
      <input type="radio" name="add-lst" value="${l.id}" id="alo-${l.id}" ${String(S.activeListId) === String(l.id) ? 'checked' : ''}>
      <label for="alo-${l.id}" style="cursor:pointer;margin:0">${escHtml(l.name)}</label>
    </div>`).join('');
  openModal('modal-add-list');
}

async function doAddToList() {
  const sel = document.querySelector('#add-list-options input[name=add-lst]:checked');
  if (!sel) { toast('请选择列表', 'error'); return; }
  const lstId = sel.value;
  const ids = [...new Set(
    S.stocks
      .filter(s => S.selectedStocks.has(s.code))
      .map(s => s.id)
      .filter(id => Number.isInteger(id) && id > 0)
  )];
  if (!ids.length) { toast('未找到可加入清单的股票', 'error'); return; }

  const btn = document.getElementById('do-add-list-btn');
  if (btn) { btn.disabled = true; btn.textContent = '加入中…'; }
  try {
    const result = await POST('/stock-lists/' + lstId + '/stocks', { stock_ids: ids });
    const lists = await GET('/stock-lists');
    S.stockLists = lists || [];
    S.selectedStocks.clear();
    renderStockListNav();
    renderStocksTable();
    populateAnalysisListSelect();
    closeModal('modal-add-list');
    toast(`已加入清单（新增 ${result?.added ?? 0} 只）`);
  } catch (e) { toast('操作失败：' + e.message, 'error'); }
  finally {
    if (btn) { btn.disabled = false; btn.textContent = '确认加入'; }
  }
}

async function doSaveAsList() {
  const name = document.getElementById('save-list-name').value.trim();
  if (!name) { toast('请输入列表名称', 'error'); return; }
  const filtered = filterReports(S.reports);
  const codes = [...new Set(filtered.map(r => r.stock_code).filter(Boolean))];
  if (!codes.length) { toast('当前筛选结果为空，未创建清单', 'error'); return; }
  const ids = S.stocks.filter(s => codes.includes(s.code)).map(s => s.id);
  if (!ids.length) { toast('筛选到的股票不在股票库中，未创建清单', 'error'); return; }
  try {
    await POST('/stock-lists', { name, stock_ids: ids });
    S.stockLists = await GET('/stock-lists') || [];
    renderStockListNav();
    populateAnalysisListSelect();
    closeModal('modal-save-list');
    toast('已保存为列表：' + name + `（${ids.length} 只）`);
  } catch (e) { toast('保存失败：' + e.message, 'error'); }
}

// ─── Export ───────────────────────────────────────────────────────────────────
async function exportReports() {
  const filtered = filterReports(S.reports);
  const ids = filtered.map(r => r.id);
  if (!ids.length) { toast('无可导出报告', 'error'); return; }
  try {
    const blob = await api('POST', '/reports/export-csv', { report_ids: ids }, { blob: true });
    if (!blob) { toast('导出失败', 'error'); return; }
    downloadBlob(blob, 'reports.csv');
  } catch (e) { toast('导出失败：' + e.message, 'error'); }
}

// ─── Backtest Page ─────────────────────────────────────────────────────────────
function renderBtPage() {
  populatePromptSelects();
}

function btNormalizeCode(raw) {
  if (raw == null || raw === '') return '';
  let s = String(raw).trim().toLowerCase();
  for (const pref of ['sh', 'sz', 'bj']) {
    if (s.startsWith(pref) && s.length > pref.length) {
      s = s.slice(pref.length);
      break;
    }
  }
  if (/^\d+\.0+$/.test(s)) s = s.split('.', 1)[0];
  const digits = [...s].filter(c => c >= '0' && c <= '9').join('');
  if (!digits) return '';
  const core = digits.length > 6 ? digits.slice(-6) : digits;
  return core.padStart(6, '0');
}

function btCsvEscape(s) {
  const t = String(s ?? '');
  if (/[,"\r\n]/.test(t)) return '"' + t.replace(/"/g, '""') + '"';
  return t;
}

/** 与后端统一清单列一致，供 run-csv 解析（含 BOM） */
function btBuildUnifiedCsvFromRows(rows) {
  const h = ['代码', '名称', '信号', '评分', '置信', '版本', '时间', '状态', '报告编号', '备注'];
  const lines = ['\ufeff' + h.join(',')];
  for (const r of rows) {
    const code = r.stock_code && r.stock_code !== '—' ? r.stock_code : '';
    const name = r.stock_name && r.stock_name !== '—' ? r.stock_name : '';
    const score = r.composite_score != null && r.composite_score !== '' ? r.composite_score : '';
    const rid = r.report_id != null ? r.report_id : '';
    lines.push([
      btCsvEscape(code),
      btCsvEscape(name),
      btCsvEscape(btBlankCell(r.signal)),
      score === '' ? '' : btCsvEscape(score),
      btCsvEscape(btBlankCell(r.confidence)),
      btCsvEscape(btBlankCell(r.prompt_version)),
      btCsvEscape(btBlankCell(r.generated_at)),
      btCsvEscape(r.status === 'csv' ? '' : btBlankCell(r.status)),
      rid === '' ? '' : btCsvEscape(rid),
      btCsvEscape(btBlankCell(r.user_note)),
    ].join(','));
  }
  return lines.join('\n');
}

function btNormalizeCandidate(report, sourceTag = 'db') {
  const signal = report?.signal || '—';
  const score = report?.composite_score;
  return {
    bt_key: `rid:${report.id}`,
    report_id: report?.id ?? null,
    stock_code: report?.stock_code || '—',
    stock_name: report?.stock_name || report?.name || '—',
    signal,
    composite_score: score,
    confidence: report?.confidence,
    prompt_version: report?.prompt_version || '—',
    generated_at: report?.generated_at || '',
    status: report?.status || 'resolved',
    user_note: report?.user_note || '',
    signal_score_mismatch: truthyMismatchFlag(report?.signal_score_mismatch) || isSignalScoreMismatch(signal, score),
    source_tag: sourceTag,
  };
}

function btSetCandidates(candidates, append = false) {
  const merged = append ? [...S.btReports, ...candidates] : [...candidates];
  const byKey = new Map();
  merged.forEach(item => {
    const key = item.bt_key || (item.report_id != null ? `rid:${item.report_id}` : `code:${item.stock_code}`);
    const old = byKey.get(key);
    if (!old) {
      byKey.set(key, item);
      return;
    }
    const oldTs = Date.parse(old.generated_at || '') || 0;
    const newTs = Date.parse(item.generated_at || '') || 0;
    if (newTs >= oldTs) byKey.set(key, item);
  });
  S.btReports = [...byKey.values()];

  const validKeys = new Set(S.btReports.map(item => item.bt_key).filter(Boolean));
  S.btSelectedKeys = new Set([...S.btSelectedKeys].filter(k => validKeys.has(k)));
  renderBtReportList();
}

function btGetFilteredSortedCandidates() {
  const q = (document.getElementById('bt-search')?.value || '').toLowerCase().trim();
  const col = S.btSortCol;
  const dir = S.btSortDir === 'asc' ? 1 : -1;

  let rows = [...S.btReports];
  if (q) {
    rows = rows.filter(r =>
      String(r.stock_code || '').toLowerCase().includes(q)
      || String(r.stock_name || '').toLowerCase().includes(q)
      || String(r.signal || '').toLowerCase().includes(q)
    );
  }

  rows.sort((a, b) => {
    if (col === 'generated_at') {
      const va = Date.parse(a.generated_at || '') || 0;
      const vb = Date.parse(b.generated_at || '') || 0;
      return va < vb ? -dir : va > vb ? dir : 0;
    }
    if (col === 'composite_score') {
      const va = scoreSortValue(a.composite_score);
      const vb = scoreSortValue(b.composite_score);
      return va < vb ? -dir : va > vb ? dir : 0;
    }
    const va = String(a[col] ?? '');
    const vb = String(b[col] ?? '');
    return va.localeCompare(vb, 'zh-Hans-CN') * dir;
  });

  return rows;
}

function btUpdateSelectionLabel(extraInfo = '') {
  const text = `${S.btSelectedKeys.size} 条已选${extraInfo ? `（${extraInfo}）` : ''}`;
  const el = document.getElementById('bt-sel-count');
  if (el) el.textContent = text;
}

function syncBtSelectionUi(extraInfo = '') {
  btUpdateSelectionLabel(extraInfo);
  renderBtReportList();
  renderBtCsvPreview();
  renderBtListPreview();
  renderBtWeightPanel();
}

// ── 回测台：从股票清单直接回测（不依赖报告） ──
function btLoadListStocks() {
  const listId = document.getElementById('bt-list-select')?.value;
  if (!listId) { toast('请先选择股票清单', 'error'); return; }
  const lst = S.stockLists.find(l => String(l.id) === String(listId));
  const stocks = (lst?.stocks || []).filter(s => s && s.code);
  if (!stocks.length) { toast('该清单没有股票', 'error'); return; }
  const candidates = stocks.map(s => ({
    bt_key: `stk:${s.code}`,
    report_id: null,
    stock_code: s.code,
    stock_name: s.name || s.code,
    signal: '—',
    composite_score: null,
    confidence: null,
    prompt_version: '—',
    generated_at: '',
    status: 'list',
    user_note: '',
    signal_score_mismatch: false,
    source_tag: 'list',
  }));
  btSetCandidates(candidates, false);
  S.btSelectedKeys = new Set(candidates.map(c => c.bt_key));
  S.btSource = 'list';
  syncBtSelectionUi();
  if (!document.getElementById('bt-buy-date')?.value) toast(`已载入 ${candidates.length} 只，请填写「买入日期」`);
}

function renderBtListPreview() {
  const box = document.getElementById('bt-list-preview');
  if (!box) return;
  const rows = (S.btReports || []).filter(r => r.source_tag === 'list');
  if (!rows.length) { box.innerHTML = ''; return; }
  const selected = rows.filter(r => S.btSelectedKeys.has(r.bt_key)).length;
  box.innerHTML = `
    <div class="bt-report-table-wrap">
      <table class="data-table">
        <thead><tr>
          <th style="width:36px"><input type="checkbox" id="bt-list-select-all" ${selected === rows.length ? 'checked' : ''} aria-label="清单全选"></th>
          <th>代码</th><th>名称</th>
        </tr></thead>
        <tbody>${rows.map(r => {
          const on = S.btSelectedKeys.has(r.bt_key);
          return `<tr class="${on ? 'bt-row-selected' : ''}">
            <td><input type="checkbox" class="bt-list-chk" data-bt-key="${escHtml(r.bt_key)}" ${on ? 'checked' : ''}></td>
            <td><b>${escHtml(r.stock_code)}</b></td><td>${escHtml(r.stock_name || '—')}</td></tr>`;
        }).join('')}</tbody>
      </table>
    </div>
    <div class="bt-sel-info"><span>${selected} / ${rows.length} 只已选</span></div>`;
  box.querySelectorAll('.bt-list-chk').forEach(chk => chk.addEventListener('change', () => {
    chk.checked ? S.btSelectedKeys.add(chk.dataset.btKey) : S.btSelectedKeys.delete(chk.dataset.btKey);
    syncBtSelectionUi();
  }));
  box.querySelector('#bt-list-select-all')?.addEventListener('change', (e) => {
    rows.forEach(r => (e.target.checked ? S.btSelectedKeys.add(r.bt_key) : S.btSelectedKeys.delete(r.bt_key)));
    syncBtSelectionUi();
  });
}

// ── 回测台：自定义仓位 ──
function btSelectedRows() {
  return (S.btReports || []).filter(r => S.btSelectedKeys.has(r.bt_key));
}

/** 每只的仓位百分比：用户填过的用原值，没填的平分剩余比例。 */
function btEffectiveWeights(rows) {
  const out = new Map();
  const unset = [];
  let used = 0;
  rows.forEach((r) => {
    const v = S.btWeights.get(r.bt_key);
    if (v == null || v === '' || !Number.isFinite(Number(v))) unset.push(r);
    else { const n = Math.max(0, Number(v)); out.set(r.bt_key, n); used += n; }
  });
  const share = unset.length ? Math.max(0, 100 - used) / unset.length : 0;
  unset.forEach(r => out.set(r.bt_key, Math.round(share * 100) / 100));
  return out;
}

function btFmtPct(n) {
  return `${(Math.round(Number(n) * 100) / 100).toString()}%`;
}

function renderBtWeightPanel() {
  const panel = document.getElementById('bt-weight-panel');
  if (!panel) return;
  const mode = document.getElementById('bt-weight-mode')?.value || 'equal';
  const custom = mode === 'custom';
  panel.classList.remove('hidden');
  const rows = btSelectedRows();
  if (!rows.length) {
    panel.innerHTML = '<div class="muted small">在上方勾选标的后，这里显示每只的仓位。</div>';
    return;
  }
  if (!custom) {
    // 等权 / 评分加权：只读展示与后端同口径的分配（评分加权：max(评分,1) 占比），回测时未完成的那几份按现金计
    const sc = rows.map(r => {
      const n = Number(r.composite_score);
      return mode === 'score' && r.composite_score !== null && r.composite_score !== '' && Number.isFinite(n) ? Math.max(n, 1) : 1;
    });
    const total = sc.reduce((a, b) => a + b, 0);
    panel.innerHTML = `
      ${rows.map((r, i) => {
        const w = (sc[i] / total) * 100;
        return `<div class="bt-weight-row">
          <span class="mono">${escHtml(r.stock_code)}</span>
          <span class="bt-weight-name" title="${attrTitle(r.stock_name || '')}">${escHtml(r.stock_name || '—')}</span>
          <span class="num">${btFmtPct(w.toFixed(2))}</span>
          <div class="bt-weight-bar"><span style="width:${Math.min(100, w)}%"></span></div>
        </div>`;
      }).join('')}
      <div class="bt-weight-foot"><span class="muted small">${mode === 'score' ? '按评分占比分配（无评分按 1 计）' : '每只均分'} · ${rows.length} 只 · 要指定比例请切到「自定义仓位」</span></div>`;
    return;
  }
  const weights = btEffectiveWeights(rows);
  const sum = [...weights.values()].reduce((a, b) => a + b, 0);
  const over = sum > 100.0001;
  const cash = Math.max(0, 100 - sum);
  panel.innerHTML = `
    <div class="muted small" style="margin-bottom:4px">按初始资金 %；合计不足 100% 留现金，超出按比例缩放；空着的平分剩余。</div>
    ${rows.map((r) => {
      const w = weights.get(r.bt_key) || 0;
      const typed = S.btWeights.has(r.bt_key);
      return `<div class="bt-weight-row">
        <span class="mono">${escHtml(r.stock_code)}</span>
        <span class="bt-weight-name" title="${attrTitle(r.stock_name || '')}">${escHtml(r.stock_name || '—')}</span>
        <input type="number" class="bt-weight-input" data-bt-key="${escHtml(r.bt_key)}" min="0" max="100" step="1"
          value="${typed ? escHtml(S.btWeights.get(r.bt_key)) : ''}" placeholder="${escHtml(w)}" aria-label="${escHtml(r.stock_code)} 仓位%">
        <div class="bt-weight-bar" title="${btFmtPct(w)}"><span style="width:${Math.min(100, over ? (w / sum) * 100 : w)}%"></span></div>
      </div>`;
    }).join('')}
    <div class="bt-weight-foot">
      <span class="bt-weight-sum ${over ? 'over' : 'ok'}">合计 ${btFmtPct(sum)}${over ? '（超过 100%，将按比例缩放）' : ` · 现金 ${btFmtPct(cash)}`}</span>
      <span style="flex:1"></span>
      <button type="button" class="sm-btn" id="bt-weight-equal-btn">等分</button>
      <button type="button" class="sm-btn" id="bt-weight-score-btn" title="按评分占比分配（无评分按 1 计）">按评分</button>
      <button type="button" class="sm-btn" id="bt-weight-clear-btn">清空</button>
    </div>`;
  panel.querySelectorAll('.bt-weight-input').forEach((inp) => {
    inp.addEventListener('change', () => {
      const raw = inp.value.trim();
      if (raw === '') S.btWeights.delete(inp.dataset.btKey);
      else S.btWeights.set(inp.dataset.btKey, Math.max(0, Number(raw) || 0));
      renderBtWeightPanel();
    });
  });
  panel.querySelector('#bt-weight-equal-btn')?.addEventListener('click', () => {
    const each = Math.floor((10000 / rows.length)) / 100;
    rows.forEach(r => S.btWeights.set(r.bt_key, each));
    renderBtWeightPanel();
  });
  panel.querySelector('#bt-weight-score-btn')?.addEventListener('click', () => {
    const sc = rows.map(r => Math.max(1, Number.isFinite(Number(r.composite_score)) && r.composite_score !== null && r.composite_score !== '' ? Number(r.composite_score) : 1));
    const total = sc.reduce((a, b) => a + b, 0);
    rows.forEach((r, i) => S.btWeights.set(r.bt_key, Math.floor((sc[i] / total) * 10000) / 100));
    renderBtWeightPanel();
  });
  panel.querySelector('#bt-weight-clear-btn')?.addEventListener('click', () => {
    rows.forEach(r => S.btWeights.delete(r.bt_key));
    renderBtWeightPanel();
  });
}

/** CSV 页签自定义仓位：在统一 10 列之后追加「仓位」列（后端按列名读）。 */
function btAppendWeightColumn(csvText, rows, weights) {
  const lines = csvText.split('\n');
  return [lines[0] + ',仓位', ...lines.slice(1).map((line, i) => `${line},${weights.get(rows[i].bt_key) ?? ''}`)].join('\n');
}

function btBlankCell(v) {
  if (v == null || v === '' || v === '—') return '';
  return String(v);
}

async function btLoadReports() {
  const signal = document.getElementById('bt-f-signal').value;
  const minScore = String(document.getElementById('bt-f-min-score').value || '').trim();
  if (minScore !== '' && !Number.isFinite(Number(minScore))) {
    toast('最低评分必须是数字', 'error');
    return;
  }
  const promptId = document.getElementById('bt-f-prompt').value;
  const status = document.getElementById('bt-f-status')?.value || '';
  const dateFrom = String(document.getElementById('bt-f-date-from')?.value || '').trim();
  const dateTo = String(document.getElementById('bt-f-date-to')?.value || '').trim();
  const isoDay = /^\d{4}-\d{2}-\d{2}$/;
  if ((dateFrom && !isoDay.test(dateFrom)) || (dateTo && !isoDay.test(dateTo))) {
    toast('日期无效，请用日期控件选择「报告日」范围', 'error');
    return;
  }
  if (dateFrom && dateTo && dateFrom > dateTo) {
    toast('「报告日起」不能晚于「日止」', 'error');
    return;
  }
  const qs = new URLSearchParams();
  qs.set('limit', String(REPORTS_LIST_LIMIT_MAX));
  if (signal) qs.set('signal', signal);
  if (minScore !== '' && !Number.isNaN(Number(minScore))) qs.set('min_score', minScore);
  if (promptId) qs.set('prompt_version_id', String(promptId));
  if (status) qs.set('status', status);
  if (dateFrom) qs.set('generated_from', dateFrom);
  if (dateTo) qs.set('generated_to', dateTo);
  const params = '/reports?' + qs.toString();
  try {
    const data = await GET(params);
    let rows = Array.isArray(data) ? data : [];
    // 与「分析报告」页 filterReports 一致；防止请求未带参、缓存旧 JS、或代理丢 query 时误展示全库
    if (dateFrom || dateTo) {
      rows = rows.filter((r) => {
        const day = reportGeneratedDayKeyShanghai(r.generated_at);
        if (!day) return false;
        if (dateFrom && day < dateFrom) return false;
        if (dateTo && day > dateTo) return false;
        return true;
      });
    }
    const candidates = rows.map(item => btNormalizeCandidate(item, 'db'));
    btSetCandidates(candidates, false);
    S.btSelectedKeys.clear();
    const total = rows.length;
    const deduped = S.btReports.length;
    syncBtSelectionUi(deduped < total ? `已对同一股票取最新报告，${total} -> ${deduped} 只` : '');
  } catch (e) { toast('加载失败：' + e.message, 'error'); }
}

function btSelectBuyOnlyFromRows(rows) {
  const actionable = rows.filter(r => r.bt_key && r.stock_code && r.stock_code !== '—');
  const buyKeys = actionable.filter(r => isScorecardBuy(r.signal, r.composite_score)).map(r => r.bt_key);
  if (!buyKeys.length) {
    const verbal = actionable.filter(r => r.signal === '买入').length;
    toast(verbal ? '当前表的「买入」都与分数档不一致，未改勾选' : '当前表没有「买入」信号，未改勾选', 'error');
    return;
  }
  const skipped = actionable.filter(r => r.signal === '买入' && !isScorecardBuy(r.signal, r.composite_score)).length;
  actionable.forEach(r => {
    if (isScorecardBuy(r.signal, r.composite_score)) S.btSelectedKeys.add(r.bt_key);
    else S.btSelectedKeys.delete(r.bt_key);
  });
  syncBtSelectionUi();
  toast(`已勾选 ${buyKeys.length} 条买入${skipped ? `（${skipped} 条档差未计入）` : ''}`);
}

function renderBtReportList() {
  const tbody = document.getElementById('bt-report-tbody');
  if (!tbody) return;
  const rows = btGetFilteredSortedCandidates();
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="5" class="muted center">无匹配报告</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map(r => {
    const noCode = !r.stock_code || r.stock_code === '—';
    const checked = !noCode && S.btSelectedKeys.has(r.bt_key);
    return `<tr class="${checked ? 'bt-row-selected' : ''}">
      <td><input type="checkbox" class="bt-rep-chk" data-bt-key="${escHtml(r.bt_key || '')}" ${checked ? 'checked' : ''} ${noCode ? 'disabled' : ''}></td>
      <td><b>${escHtml(r.stock_code || '—')}</b></td>
      <td>${escHtml(r.stock_name || '—')}</td>
      <td>${signalBadgeHtml(r.signal, r.signal_score_mismatch, r.composite_score)}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums">${r.composite_score != null && r.composite_score !== '' ? r.composite_score : '—'}</td>
    </tr>`;
  }).join('');

  tbody.querySelectorAll('.bt-rep-chk').forEach(chk => {
    chk.addEventListener('change', () => {
      const key = chk.dataset.btKey;
      if (!key) return;
      chk.checked ? S.btSelectedKeys.add(key) : S.btSelectedKeys.delete(key);
      syncBtSelectionUi();
    });
  });
}

function btParseScoreCell(v) {
  if (v == null || String(v).trim() === '') return null;
  const n = parseFloat(String(v).trim().replace(/,/g, ''));
  return Number.isFinite(n) ? n : null;
}

function btParseConfidenceCell(v) {
  if (v == null) return null;
  const s = String(v).trim();
  if (!s || s === '—') return null;
  if (s.endsWith('%')) {
    const n = parseFloat(s.slice(0, -1).replace(/,/g, ''));
    return Number.isFinite(n) ? n / 100 : null;
  }
  const n = parseFloat(s.replace(/,/g, ''));
  return Number.isFinite(n) ? n : null;
}

function btCsvTrimCell(cols, idx) {
  if (idx < 0 || cols[idx] === undefined) return '';
  const s = String(cols[idx] || '').trim();
  return s === '—' ? '' : s;
}

function btParseCsvCandidates() {
  const text = document.getElementById('bt-csv-text').value.trim();
  const preview = document.getElementById('bt-csv-preview');
  if (!text) {
    preview.innerHTML = '<p class="muted">请先粘贴 CSV 内容</p>';
    return;
  }

  const records = parseCsvRecords(rewriteImportDelimiters(text));
  if (!records.length) {
    preview.innerHTML = '<p class="muted">CSV 至少需要表头 + 1 行数据</p>';
    return;
  }

  const header = records[0].map(normalizeCsvHeaderCell);
  let ridIdx = header.findIndex(h => CSV_RID_KEYS.has(h));
  let codeIdx = header.findIndex(h => CSV_SYM_KEYS.has(h));
  let nameIdx = header.findIndex(h => CSV_NAME_KEYS.has(h));
  let scoreIdx = header.findIndex(h => CSV_SCORE_KEYS.has(h));
  let signalIdx = header.findIndex(h => CSV_SIGNAL_KEYS.has(h));
  let confIdx = header.findIndex(h => CSV_CONF_KEYS.has(h));
  let verIdx = header.findIndex(h => CSV_VER_KEYS.has(h));
  let timeIdx = header.findIndex(h => CSV_TIME_KEYS.has(h));
  let statusIdx = header.findIndex(h => CSV_STATUS_KEYS.has(h));
  let noteIdx = header.findIndex(h => CSV_NOTE_KEYS.has(h));
  let mismatchIdx = header.findIndex(h => CSV_MISMATCH_KEYS.has(h));
  let dataRows = records.slice(1);
  if (codeIdx < 0) {
    codeIdx = 0;
    if (nameIdx < 0) nameIdx = 1;
    dataRows = records;
  }
  if (!dataRows.length) {
    preview.innerHTML = '<p class="muted">CSV 至少需要 1 行数据</p>';
    return;
  }

  const candidates = [];
  dataRows.forEach((cols, lineIdx) => {
    const rawCode = codeIdx >= 0 ? (cols[codeIdx] || '') : '';
    const code = btNormalizeCode(rawCode);
    if (!code) return;
    const csvName = nameIdx >= 0 ? String(cols[nameIdx] || '').trim() : '';
    const sc = scoreIdx >= 0 ? btParseScoreCell(cols[scoreIdx]) : null;
    let reportId = null;
    if (ridIdx >= 0 && cols[ridIdx] !== undefined && String(cols[ridIdx]).trim() !== '') {
      const pr = parseInt(String(cols[ridIdx]).trim(), 10);
      if (!Number.isNaN(pr)) reportId = pr;
    }
    const sigRaw = btCsvTrimCell(cols, signalIdx);
    const stRaw = btCsvTrimCell(cols, statusIdx);
    const verRaw = btCsvTrimCell(cols, verIdx);
    const csvMismatch = truthyMismatchFlag(btCsvTrimCell(cols, mismatchIdx));
    const signal = sigRaw || '—';
    candidates.push({
      bt_key: `csv:${lineIdx}`,
      report_id: reportId,
      stock_code: code,
      stock_name: csvName || '—',
      signal,
      composite_score: sc,
      confidence: confIdx >= 0 ? btParseConfidenceCell(cols[confIdx]) : null,
      prompt_version: verRaw || '—',
      generated_at: btCsvTrimCell(cols, timeIdx),
      status: stRaw || 'csv',
      user_note: btCsvTrimCell(cols, noteIdx),
      signal_score_mismatch: csvMismatch || isSignalScoreMismatch(signal, sc),
      source_tag: 'csv',
    });
  });

  if (!candidates.length) {
    preview.innerHTML = '<p class="muted">CSV 中没有可识别的股票代码</p>';
    return;
  }

  btSetCandidates(candidates, false);
  S.btSelectedKeys = new Set(
    candidates.filter((r) => r.stock_code && r.stock_code !== '—' && r.bt_key).map((r) => r.bt_key)
  );
  S.btSource = 'csv';
  syncBtSelectionUi();
}

function renderBtCsvPreview() {
  const preview = document.getElementById('bt-csv-preview');
  if (!preview) return;
  const rows = (S.btReports || []).filter((r) => r.source_tag === 'csv' || String(r.bt_key || '').startsWith('csv:'));
  if (!rows.length) {
    preview.innerHTML = '';
    return;
  }
  const selected = rows.filter((r) => S.btSelectedKeys.has(r.bt_key)).length;
  const allOn = selected === rows.length;
  preview.innerHTML = `
    <p class="muted">已解析 ${rows.length} 行，当前勾选 ${selected} 条。可在下表取消勾选后点「开始回测」。</p>
    <div class="bt-report-table-wrap">
      <table class="data-table" id="bt-csv-preview-table">
        <thead>
          <tr>
            <th style="width:36px"><input type="checkbox" id="bt-csv-select-all" ${allOn ? 'checked' : ''} aria-label="CSV全选"></th>
            <th>代码</th>
            <th>名称</th>
            <th>信号</th>
            <th style="text-align:right">评分</th>
            <th>报告编号</th>
          </tr>
        </thead>
        <tbody>
          ${rows.map((r) => {
            const checked = S.btSelectedKeys.has(r.bt_key);
            return `<tr class="${checked ? 'bt-row-selected' : ''}">
              <td><input type="checkbox" class="bt-csv-chk" data-bt-key="${escHtml(r.bt_key || '')}" ${checked ? 'checked' : ''}></td>
              <td><b>${escHtml(r.stock_code || '—')}</b></td>
              <td>${escHtml(r.stock_name || '—')}</td>
              <td>${signalBadgeHtml(r.signal, r.signal_score_mismatch, r.composite_score)}</td>
              <td style="text-align:right;font-variant-numeric:tabular-nums">${r.composite_score != null && r.composite_score !== '' ? r.composite_score : '—'}</td>
              <td>${r.report_id != null ? r.report_id : '—'}</td>
            </tr>`;
          }).join('')}
        </tbody>
      </table>
    </div>
    <div class="bt-sel-info">
      <span id="bt-csv-sel-count">${selected} 条已选</span>
      <button type="button" class="sm-btn" id="bt-csv-buy-only-btn">仅勾选买入</button>
      <button type="button" class="sm-btn" id="bt-csv-clear-sel-btn">取消全选</button>
    </div>`;

  const syncCsvSelection = () => {
    syncBtSelectionUi();
  };
  preview.querySelectorAll('.bt-csv-chk').forEach((chk) => {
    chk.addEventListener('change', () => {
      const key = chk.dataset.btKey;
      if (!key) return;
      chk.checked ? S.btSelectedKeys.add(key) : S.btSelectedKeys.delete(key);
      syncCsvSelection();
    });
  });
  preview.querySelector('#bt-csv-select-all')?.addEventListener('change', (e) => {
    const on = e.target.checked;
    rows.forEach((r) => {
      if (!r.bt_key) return;
      on ? S.btSelectedKeys.add(r.bt_key) : S.btSelectedKeys.delete(r.bt_key);
    });
    syncCsvSelection();
  });
  preview.querySelector('#bt-csv-buy-only-btn')?.addEventListener('click', () => {
    btSelectBuyOnlyFromRows(rows);
  });
  preview.querySelector('#bt-csv-clear-sel-btn')?.addEventListener('click', () => {
    rows.forEach((r) => {
      if (r.bt_key) S.btSelectedKeys.delete(r.bt_key);
    });
    syncCsvSelection();
  });
}

/** 回测停止：只通知服务端 cancel，不 abort 轮询 GET，以便拿到 stopped 的部分结果。 */
async function requestCsvBacktestStop() {
  const jid = S.btActiveJobId;
  if (!jid) return;
  try {
    await DEL('/backtests/run-csv/jobs/' + jid);
  } catch (e) {
    const msg = e && e.message ? String(e.message) : String(e);
    if (/404|不存在/.test(msg)) return;
    toast('停止请求失败：' + msg, 'error');
  }
}

async function runBatchBacktest() {
  if (!S.btSelectedKeys.size) {
    toast(S.btSource === 'csv' ? '请在 CSV 解析表中勾选至少一行' : '请在上方表格中勾选至少一行', 'error');
    return;
  }
  const mode = document.getElementById('bt-mode').value;
  const nDays = parseInt(document.getElementById('bt-n-days').value);
  const benchmarkCode = document.getElementById('bt-benchmark-code')?.value || '';
  const buyTradeDate = document.getElementById('bt-buy-date')?.value || null;
  const exitTradeDate = mode === 'fixed' ? (document.getElementById('bt-exit-date')?.value || null) : null;

  if (mode === 'fixed' && !exitTradeDate) {
    toast('选择“指定日期卖出”时必须填写固定卖出日', 'error');
    return;
  }

  S.btWeightMode = document.getElementById('bt-weight-mode')?.value || 'equal';
  S.btCapital = parseFloat(document.getElementById('bt-capital')?.value || '100000');

  const selectedRows = S.btReports.filter(r => S.btSelectedKeys.has(r.bt_key));
  if (!selectedRows.length) {
    toast('未找到勾选行', 'error');
    return;
  }
  const allWithoutReport = selectedRows.every(r => r.report_id == null || r.report_id === '');
  if (allWithoutReport && !buyTradeDate) {
    toast('当前勾选均为无库内报告的股票代码，请填写「买入日期」后再回测', 'error');
    return;
  }
  const customWeights = S.btWeightMode === 'custom' ? btEffectiveWeights(selectedRows) : null;
  if (customWeights && ![...customWeights.values()].some(v => v > 0)) {
    toast('自定义仓位合计为 0：请至少给一只股票填大于 0 的比例', 'error');
    return;
  }

  // 报告库 / 股票清单：直接给明细（含仓位）；CSV 页签仍走统一 CSV，让后端按代码匹配报告
  let csvText = '';
  let lineItems = null;
  if (S.btSource === 'csv') {
    csvText = btBuildUnifiedCsvFromRows(selectedRows);
    if (customWeights) csvText = btAppendWeightColumn(csvText, selectedRows, customWeights);
  } else {
    lineItems = selectedRows.map((r) => {
      const weight = customWeights ? customWeights.get(r.bt_key) : undefined;
      if (r.report_id != null && r.report_id !== '') return { kind: 'report', report_id: r.report_id, weight };
      return {
        kind: 'stock',
        stock_code: r.stock_code,
        stock_name: r.stock_name && r.stock_name !== '—' ? r.stock_name : r.stock_code,
        signal: btBlankCell(r.signal),
        composite_score: r.composite_score ?? null,
        weight,
      };
    });
  }

  const countEl = document.getElementById('bt-progress-count');
  const currentEl = document.getElementById('bt-progress-current');
  const barEl = document.getElementById('bt-progress-bar');
  const textEl = document.getElementById('bt-progress-text');

  S.btRunning = true;
  S.btActiveJobId = null;
  if (S.btPollTimer) {
    clearInterval(S.btPollTimer);
    S.btPollTimer = null;
  }

  document.getElementById('bt-progress').classList.remove('hidden');
  document.getElementById('bt-empty').style.display = 'none';
  if (barEl) barEl.style.width = '0%';
  if (textEl) textEl.textContent = '回测执行中…';
  if (countEl) countEl.textContent = '准备中…';
  if (currentEl) currentEl.textContent = '';
  document.getElementById('run-bt-btn').disabled = true;
  const stopBtn = document.getElementById('bt-stop-btn');
  if (stopBtn) stopBtn.disabled = true;

  const payload = {
    csv_text: csvText,
    line_items: lineItems,
    curve_granularity: document.getElementById('bt-granularity')?.value || 'auto',
    holding_period_type: mode,
    holding_period_value: mode === 'fixed' ? 1 : nDays,
    benchmark_code: benchmarkCode,
    buy_trade_date: buyTradeDate,
    exit_trade_date: exitTradeDate,
    weight_mode: S.btWeightMode,
    initial_capital: S.btCapital,
  };

  const applyJobToUi = (j) => {
    const t = j.total_count || 0;
    const p = j.processed_count != null ? j.processed_count : 0;
    if (countEl) countEl.textContent = t ? `已处理 ${p} / ${t} 只` : '准备中…';
    if (currentEl) {
      if (j.current_stock_code) {
        const nm = j.current_stock_name || '—';
        const phase = j.phase || '获取行情';
        currentEl.textContent = `当前：${j.current_stock_code} ${nm} · ${phase}`;
      } else {
        currentEl.textContent = '';
      }
    }
    if (barEl && t > 0) {
      barEl.style.width = `${Math.min(100, Math.round((p / t) * 100))}%`;
    }
  };

  let pollDone = false;
  let pollBusy = false;
  let runEnded = false;
  let pollFails = 0;

  const stopPolling = () => {
    if (S.btPollTimer) {
      clearInterval(S.btPollTimer);
      S.btPollTimer = null;
    }
  };

  const endBtRun = () => {
    if (runEnded) return;
    runEnded = true;
    stopPolling();
    S.btRunning = false;
    S.btActiveJobId = null;
    document.getElementById('run-bt-btn').disabled = false;
    if (stopBtn) stopBtn.disabled = true;
  };

  const finishOk = (res) => {
    pollDone = true;
    if (barEl) barEl.style.width = '100%';
    if (textEl) textEl.textContent = '完成';
    S.btResultTableSort = { col: 'return_pct', dir: 'desc' };
    // 渲染出错也必须解锁按钮（以前图表库没加载时会把「执行回测」永远锁住）
    try {
      renderBtResults(res);
      // 结果出来后收起进度条，免得「已处理 3 / 4 只」一直挂着
      setTimeout(() => { if (!S.btRunning) document.getElementById('bt-progress')?.classList.add('hidden'); }, 800);
      toast('回测完成');
    } catch (err) {
      toast('结果展示出错：' + (err && err.message ? err.message : String(err)), 'error');
    } finally {
      endBtRun();
    }
  };

  const finishFail = (msg, hideProgress) => {
    pollDone = true;
    toast(msg, 'error');
    if (hideProgress) document.getElementById('bt-progress').classList.add('hidden');
    endBtRun();
  };

  const pollOnce = async () => {
    if (pollDone || pollBusy || !S.btActiveJobId) return;
    pollBusy = true;
    try {
      const j = await GET('/backtests/run-csv/jobs/' + S.btActiveJobId);
      pollFails = 0;
      applyJobToUi(j);
      if (j.status === 'completed' && j.result) {
        finishOk(j.result);
      } else if (j.status === 'failed') {
        finishFail('回测失败：' + (j.error || '未知错误'), true);
      } else if (j.status === 'stopped') {
        pollDone = true;
        if (j.result && Array.isArray(j.result.details) && j.result.details.length) {
          if (textEl) textEl.textContent = '已停止';
          S.btResultTableSort = { col: 'return_pct', dir: 'desc' };
          renderBtResults(j.result);
          toast('回测已停止，已展示完成部分', 'info');
          endBtRun();
        } else {
          if (textEl) textEl.textContent = '已停止';
          toast('回测已停止', 'info');
          document.getElementById('bt-progress').classList.add('hidden');
          endBtRun();
        }
      }
    } catch (e) {
      pollFails += 1;
      if (pollFails < 3) {
        if (textEl) textEl.textContent = '进度同步中…';
        return;
      }
      pollDone = true;
      toast('回测失败：' + (e && e.message ? e.message : String(e)), 'error');
      document.getElementById('bt-progress').classList.add('hidden');
      endBtRun();
    } finally {
      pollBusy = false;
    }
  };

  try {
    const start = await POST('/backtests/run-csv/async', payload);
    S.btActiveJobId = start && start.job_id ? start.job_id : null;
    if (!S.btActiveJobId) {
      throw new Error('未返回任务 id');
    }
    if (stopBtn) stopBtn.disabled = false;
    await pollOnce();
    if (!pollDone) {
      S.btPollTimer = setInterval(pollOnce, 400);
    } else if (!runEnded) {
      endBtRun();
    }
  } catch (e) {
    pollDone = true;
    toast('回测失败：' + (e && e.message ? e.message : String(e)), 'error');
    document.getElementById('bt-progress').classList.add('hidden');
    endBtRun();
  }
}

function renderBtResults(res) {
  S.btResults = res;
  const summary = document.getElementById('bt-summary');
  const money = v => v != null ? Number(v).toLocaleString() : '—';
  const pct = v => v != null ? `${Number(v).toFixed(2)}%` : '—';
  const weightLabel = { score: '评分加权', custom: '自定义仓位' }[res.weight_mode] || '等权';
  const posClass = v => v > 0 ? 'pos' : v < 0 ? 'neg' : '';
  const rows = res.details || [];
  const hasBenchmarkCurve = (res.curve || []).some(point => {
    const v = point.benchmark_value;
    return v != null && v !== '' && !Number.isNaN(Number(v));
  });

  const signedPct = v => (v != null ? `${v > 0 ? '+' : ''}${Number(v).toFixed(2)}%` : '—');
  const posName = p => (p ? `${escHtml(p.stock_code || '')} ${escHtml(p.stock_name || '')}` : '');
  const card = (label, value, cls = '', note = '', extra = '') =>
    `<div class="stat-card${extra}"><div class="stat-label">${label}</div><div class="stat-value ${cls}">${value}</div>${note ? `<div class="stat-note">${note}</div>` : ''}</div>`;
  summary.innerHTML = [
    card(`组合收益 · ${weightLabel}`, signedPct(res.final_return_pct), posClass(res.final_return_pct),
      res.annualized_return_pct != null ? `年化 ${signedPct(res.annualized_return_pct)}` : '持有不足 7 天不年化', ' primary'),
    card('期末资金(元)', money(res.final_capital), posClass((res.final_capital || 0) - (res.initial_capital || 0)),
      `初始 ${money(res.initial_capital)}`),
    card('基准收益', signedPct(res.benchmark_return_pct), posClass(res.benchmark_return_pct),
      hasBenchmarkCurve ? escHtml(res.benchmark_code || '') : '基准暂无数据'),
    card('超额收益', signedPct(res.excess_return_pct), posClass(res.excess_return_pct), '组合 − 基准'),
    card('最大回撤', pct(res.max_drawdown_pct), res.max_drawdown_pct > 15 ? 'neg' : '',
      res.trough_date ? `低点 ${escHtml(res.trough_date)}` : '按逐日净值计算'),
    card('胜率', res.win_rate_pct != null ? `${Number(res.win_rate_pct).toFixed(0)}%` : '—', '',
      `${res.positions_n || 0} 只完成${res.cash_pct ? ` · 现金 ${Number(res.cash_pct).toFixed(1)}%` : ''}`),
    card('持有区间', `<span style="font-size:.9rem;line-height:1.3;display:block">${escHtml(res.buy_trade_date || '—')}<br>→ ${escHtml(res.exit_trade_date || '—')}</span>`),
    res.best_position ? card('最佳', `<span class="${posClass(res.best_position.return_pct)}">${signedPct(res.best_position.return_pct)}</span>`, '', posName(res.best_position)) : '',
    res.worst_position && res.positions_n > 1
      ? card('最差', `<span class="${posClass(res.worst_position.return_pct)}">${signedPct(res.worst_position.return_pct)}</span>`, '', posName(res.worst_position))
      : '',
  ].join('');
  summary.classList.remove('hidden');

  renderBtChart(res.curve || [], res.benchmark_code, res);

  const detail = document.getElementById('bt-detail');
  if (!rows.length) {
    detail.innerHTML = '';
    return;
  }

  const initCap = Number(res.initial_capital) || 0;
  const vmList = rows.map(r => {
    const allocated = r.allocated_capital != null ? Number(r.allocated_capital) : null;
    const finalCap = r.final_capital != null ? Number(r.final_capital) : null;
    let pnlAmount = null;
    let contributionPct = null;
    if (allocated != null && finalCap != null && !Number.isNaN(allocated) && !Number.isNaN(finalCap)) {
      pnlAmount = finalCap - allocated;
      contributionPct = initCap ? (pnlAmount / initCap) * 100 : null;
    }
    return { raw: r, allocated, finalCap, pnlAmount, contributionPct };
  });

  const { col: sortCol, dir: sortDir } = S.btResultTableSort;
  const dirMul = sortDir === 'asc' ? 1 : -1;
  const numOr = (v, emptySort) => {
    if (v == null || Number.isNaN(Number(v))) return emptySort;
    return Number(v);
  };
  vmList.sort((a, b) => {
    const rA = a.raw;
    const rB = b.raw;
    let cmp = 0;
    switch (sortCol) {
      case 'stock_code':
        cmp = String(rA.stock_code || '').localeCompare(String(rB.stock_code || ''), 'zh-Hans-CN');
        break;
      case 'stock_name':
        cmp = String(rA.stock_name || '').localeCompare(String(rB.stock_name || ''), 'zh-Hans-CN');
        break;
      case 'composite_score':
        cmp = (numOr(rA.composite_score, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(rB.composite_score, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'weight_pct':
        cmp = (numOr(rA.weight_pct, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(rB.weight_pct, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'allocated_capital':
        cmp = (numOr(a.allocated, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(b.allocated, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'final_capital':
        cmp = (numOr(a.finalCap, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(b.finalCap, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'return_pct':
        cmp = (numOr(rA.return_pct, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(rB.return_pct, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'pnl_amount':
        cmp = (numOr(a.pnlAmount, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(b.pnlAmount, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'contribution_pct':
        cmp = (numOr(a.contributionPct, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(b.contributionPct, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      case 'benchmark_return_pct':
        cmp = (numOr(rA.benchmark_return_pct, sortDir === 'asc' ? Infinity : -Infinity) -
          numOr(rB.benchmark_return_pct, sortDir === 'asc' ? Infinity : -Infinity));
        break;
      default:
        cmp = 0;
    }
    if (cmp !== 0) return cmp * dirMul;
    return String(rA.stock_code || '').localeCompare(String(rB.stock_code || ''), 'zh-Hans-CN');
  });

  const th = (key, label) => {
    const active = S.btResultTableSort.col === key;
    const arrow = active ? (S.btResultTableSort.dir === 'asc' ? ' ▲' : ' ▼') : '';
    return `<th class="sortable" data-bt-res-sort="${key}">${label}${arrow}</th>`;
  };

  const tbody = vmList.map(({ raw: r, allocated, finalCap, pnlAmount, contributionPct }) => {
    const ret = r.return_pct != null ? (r.return_pct > 0 ? '+' : '') + Number(r.return_pct).toFixed(2) + '%' : '—';
    const color = r.return_pct > 0 ? 'color:var(--up)' : r.return_pct < 0 ? 'color:var(--down)' : '';
    const wt = r.weight_pct != null ? Number(r.weight_pct).toFixed(2) + '%' : '—';
    const pnlColor = pnlAmount != null ? (pnlAmount > 0 ? 'color:var(--up)' : pnlAmount < 0 ? 'color:var(--down)' : '') : '';
    const pnlStr = pnlAmount != null ? `${pnlAmount > 0 ? '+' : ''}${money(pnlAmount)}` : '—';
    const contribStr = contributionPct != null
      ? `${contributionPct > 0 ? '+' : ''}${Number(contributionPct).toFixed(2)}%`
      : '—';
    const bench = r.benchmark_return_pct != null ? `${r.benchmark_return_pct > 0 ? '+' : ''}${Number(r.benchmark_return_pct).toFixed(2)}%` : '—';
    const benchStyle = r.benchmark_return_pct > 0 ? 'color:var(--up)' : r.benchmark_return_pct < 0 ? 'color:var(--down)' : '';
    return `<tr>
      <td>${escHtml(r.stock_code || '—')}</td>
      <td>${escHtml(r.stock_name || '—')}</td>
      <td>${signalBadgeHtml(r.signal, r.signal_score_mismatch, r.composite_score)}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums">${r.composite_score != null ? r.composite_score : '—'}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums">${wt}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums">${allocated != null ? money(allocated) : '—'}</td>
      <td>${r.buy_trade_date || '—'}</td>
      <td>${r.exit_trade_date || '—'}</td>
      <td style="${color};font-weight:600;text-align:right;font-variant-numeric:tabular-nums">${ret}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums">${money(finalCap)}</td>
      <td style="${pnlColor};font-weight:600;text-align:right;font-variant-numeric:tabular-nums">${pnlStr}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums;${contributionPct > 0 ? 'color:var(--up)' : contributionPct < 0 ? 'color:var(--down)' : ''}">${contribStr}</td>
      <td style="text-align:right;font-variant-numeric:tabular-nums;${benchStyle}">${bench}</td>
      <td>${statusBadgeHtml(r.status, r.error)}</td>
    </tr>`;
  }).join('');

  detail.innerHTML = `<div class="bt-detail-block">
    <div class="bt-table-title">持仓明细与盈亏（点击表头可排序）</div>
    <div class="bt-table-wrap"><table class="data-table" style="margin-top:6px">
    <thead><tr>
      ${th('stock_code', '代码')}
      ${th('stock_name', '名称')}
      <th>信号</th>
      ${th('composite_score', '评分')}
      ${th('weight_pct', '仓位%')}
      ${th('allocated_capital', '投入资金')}
      <th>买入日</th>
      <th>卖出日</th>
      ${th('return_pct', '收益率')}
      ${th('final_capital', '期末资金')}
      ${th('pnl_amount', '盈亏金额')}
      ${th('contribution_pct', '组合贡献')}
      ${th('benchmark_return_pct', '基准(同期)')}
      <th>状态</th>
    </tr></thead>
    <tbody>${tbody}</tbody></table></div>
  </div>`;
}

function btDetailSortClick(e) {
  const th = e.target.closest('th[data-bt-res-sort]');
  if (!th || !document.getElementById('bt-detail')?.contains(th)) return;
  const col = th.dataset.btResSort;
  if (!col || !S.btResults) return;
  if (S.btResultTableSort.col === col) {
    S.btResultTableSort = { col, dir: S.btResultTableSort.dir === 'asc' ? 'desc' : 'asc' };
  } else {
    const defDir = col === 'stock_code' || col === 'stock_name' ? 'asc' : 'desc';
    S.btResultTableSort = { col, dir: defDir };
  }
  renderBtResults(S.btResults);
}

const CURVE_GRANULARITY_LABELS = { day: '逐日', week: '每周', month: '每月' };

function renderBtChart(curve, benchmarkCode, res = null) {
  const wrap = document.getElementById('bt-chart-wrap');
  const canvas = document.getElementById('bt-chart');
  const fallback = document.getElementById('bt-chart-fallback');
  if (S.btChart) { try { S.btChart.destroy(); } catch { /* 已销毁 */ } S.btChart = null; }
  if (!curve.length) { wrap?.classList.add('hidden'); return; }
  wrap?.classList.remove('hidden');

  const meta = document.getElementById('bt-chart-meta');
  if (meta) {
    const g = CURVE_GRANULARITY_LABELS[res?.curve_granularity] || '';
    const total = res?.curve_points_total;
    meta.textContent = g
      ? `${g}取点 · ${curve.length} 个点${total && total !== curve.length ? `（共 ${total} 个交易日，回撤按逐日算）` : ''}`
      : `${curve.length} 个点`;
  }
  document.querySelectorAll('#bt-chart-mode button').forEach(b => b.classList.toggle('active', b.dataset.chartMode === S.btChartMode));
  // CDN 上的 Chart.js 没加载（离线）时只显示提示，不抛错
  const canvasBox = canvas.parentElement;
  if (typeof Chart === 'undefined') {
    canvasBox?.classList.add('hidden');
    fallback?.classList.remove('hidden');
    return;
  }
  canvasBox?.classList.remove('hidden');
  canvas.classList.remove('hidden');
  fallback?.classList.add('hidden');

  const asReturn = S.btChartMode === 'return';
  const labels = curve.map(point => point.date);
  const portfolio = curve.map(point => (asReturn ? point.portfolio_return_pct : point.portfolio_value));
  const benchmark = curve.map(point => (asReturn ? point.benchmark_return_pct : point.benchmark_value) ?? null);
  const hasBenchmark = benchmark.some(v => v != null && v !== '' && !Number.isNaN(Number(v)));

  const datasets = [
    {
      label: asReturn ? '组合收益率' : '组合资金曲线',
      data: portfolio,
      borderColor: 'rgba(13,148,136,1)',
      backgroundColor: 'rgba(13,148,136,0.10)',
      tension: 0.22,
      fill: asReturn ? 'origin' : false,
      borderWidth: 2.4,
      // 抽稀后点少：画出点，读者能看出每个点代表一周 / 一月
      pointRadius: curve.length <= 60 ? 2.5 : 0,
      pointHoverRadius: 3,
      cubicInterpolationMode: 'monotone',
    },
  ];

  if (hasBenchmark) {
    datasets.push({
      label: `${benchmarkCode ? `基准(${benchmarkCode})` : '基准'}${asReturn ? '收益率' : '曲线'}`,
      data: benchmark,
      borderColor: 'rgba(245,158,11,1)',
      backgroundColor: 'rgba(245,158,11,0.12)',
      tension: 0.22,
      fill: false,
      borderWidth: 2.1,
      pointRadius: 0,
      pointHoverRadius: 3,
      borderDash: [6, 4],
      spanGaps: true,
      cubicInterpolationMode: 'monotone',
    });
  }

  S.btChart = new Chart(canvas, {
    type: 'line',
    data: {
      labels,
      datasets,
    },
    options: {
      responsive: true,
      // 高度由外层 .bt-chart-canvas 固定；按画布默认 300×150 推宽高比会把图拉成近正方形
      maintainAspectRatio: false,
      devicePixelRatio: Math.min((window.devicePixelRatio || 1) * 1.25, 3),
      plugins: {
        legend: { display: true, labels: { usePointStyle: true, boxWidth: 8 } },
        tooltip: {
          mode: 'index',
          intersect: false,
          callbacks: {
            label: (ctx) => {
              const v = ctx.parsed.y;
              if (v == null) return `${ctx.dataset.label}: —`;
              return asReturn
                ? `${ctx.dataset.label}: ${v > 0 ? '+' : ''}${Number(v).toFixed(2)}%`
                : `${ctx.dataset.label}: ${Number(v).toLocaleString()} 元`;
            },
          },
        },
      },
      interaction: { mode: 'index', intersect: false },
      scales: {
        y: {
          ticks: { callback: v => (asReturn ? `${Number(v).toFixed(1)}%` : Number(v).toLocaleString()) },
          grid: { color: '#e2e8f0' },
        },
        x: { ticks: { font: { size: 11 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 10 } },
      },
    },
  });
}

async function readerRunBacktest() {
  if (!S.activeReport) return;
  const type = document.getElementById('rbt-type').value;
  const days = parseInt(document.getElementById('rbt-days').value);
  const buyTradeDate = document.getElementById('rbt-buy-date')?.value || null;
  const exitTradeDate = type === 'fixed' ? (document.getElementById('rbt-exit-date')?.value || null) : null;
  if (type === 'fixed' && !exitTradeDate) {
    toast('指定日期卖出模式需要填写卖出日期', 'error');
    return;
  }
  try {
    const res = await POST('/backtests/run', {
      report_id: S.activeReport.id,
      holding_period_type: type,
      holding_period_value: type === 'fixed' ? 1 : days,
      buy_trade_date: buyTradeDate,
      exit_trade_date: exitTradeDate,
    });
    if (res && res.persisted === false) {
      // 自定义买入日撞上自动 30/40/50：结果只看不存，成绩单那一行保持标准口径
      const ret = res.return_pct != null ? _fmtScorecardPct(res.return_pct) : res.status;
      const bench = res.benchmark_return_pct != null ? `，基准 ${_fmtScorecardPct(res.benchmark_return_pct)}` : '';
      toast(`自定义回测（未写入，自动 ${days} 日保持标准口径）：${res.buy_trade_date || '—'} → ${res.exit_trade_date || '—'} 收益 ${ret}${bench}`);
      return;
    }
    toast('回测已完成');
    loadReaderBacktests(S.activeReport.id);
  } catch (e) { toast('回测失败：' + e.message, 'error'); }
}

// ─── Modal helpers ─────────────────────────────────────────────────────────────
function openModal(id) { document.getElementById(id)?.classList.remove('hidden'); }
function closeModal(id) { document.getElementById(id)?.classList.add('hidden'); }

/** 触发浏览器下载；稍后再回收对象 URL（立刻回收个别浏览器会取消下载）。 */
function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ─── Misc helpers ─────────────────────────────────────────────────────────────
function escHtml(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
/** 用于 HTML title 等属性：去换行并截断，避免属性被撑破或含裸引号（先整段 escHtml）。 */
function attrTitle(s, maxLen = 2000) {
  const flat = String(s || '').replace(/\s+/g, ' ').trim();
  const t = flat.length > maxLen ? flat.slice(0, maxLen) + '…' : flat;
  return escHtml(t);
}
function fmtDate(s) {
  if (!s) return '—';
  const t = parseNaiveUtcMs(s);
  if (Number.isNaN(t)) return String(s).replace('T', ' ').substring(0, 16);
  try {
    const parts = new Intl.DateTimeFormat('zh-CN', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(new Date(t));
    const g = k => parts.find(p => p.type === k)?.value || '';
    return `${g('year')}-${g('month')}-${g('day')} ${g('hour')}:${g('minute')}`;
  } catch {
    return String(s).replace('T', ' ').substring(0, 16);
  }
}

function holdingPeriodTypeLabel(t) {
  const map = { trading: '交易日', workday: '工作日', calendar: '自然日', fixed: '指定日期' };
  return map[t] || t || '—';
}

// ─── Event Bindings ────────────────────────────────────────────────────────────
function bindEvents() {
  // Page tabs
  document.querySelectorAll('.page-tabs .tab-btn').forEach(b => {
    b.addEventListener('click', () => navigate(b.dataset.page));
  });

  // Refresh
  document.getElementById('refresh-all-btn')?.addEventListener('click', loadAll);

  // ── Stock list page ──
  document.getElementById('stock-search')?.addEventListener('input', renderStocksTable);

  document.getElementById('stocks-select-all')?.addEventListener('change', e => {
    const stocks = filteredStocksForList();
    stocks.forEach(s => e.target.checked ? S.selectedStocks.add(s.code) : S.selectedStocks.delete(s.code));
    renderStocksTable();
  });

  document.getElementById('open-import-btn')?.addEventListener('click', () => openImportModal('lists'));
  document.getElementById('new-list-btn')?.addEventListener('click', () => {
    document.getElementById('new-list-name').value = '';
    document.getElementById('new-list-desc').value = '';
    openModal('modal-new-list');
  });

  document.getElementById('export-list-btn')?.addEventListener('click', async () => {
    if (S.activeListId === 'all') return;
    try {
      const blob = await api('GET', '/stock-lists/' + S.activeListId + '/export', null, { blob: true });
      if (!blob) throw new Error('导出失败');
      const lst = S.stockLists.find(l => String(l.id) === String(S.activeListId));
      downloadBlob(blob, `${lst?.name || 'list'}.csv`);
      toast('清单已导出');
    } catch (e) { toast('导出失败：' + e.message, 'error'); }
  });
  document.getElementById('delete-list-btn')?.addEventListener('click', async () => {
    if (S.activeListId === 'all') return;
    const lst = S.stockLists.find(l => String(l.id) === String(S.activeListId));
    if (!confirm(`删除清单「${lst?.name}」？（股票不会被删除）`)) return;
    try {
      await DEL('/stock-lists/' + S.activeListId);
      S.stockLists = S.stockLists.filter(l => String(l.id) !== String(S.activeListId));
      S.activeListId = 'all';
      document.getElementById('list-current-title').textContent = '全部股票';
      updateListToolbar();
      renderStockListNav();
      renderStocksTable();
      populateAnalysisListSelect();
      toast('清单已删除');
    } catch (e) { toast('删除失败：' + e.message, 'error'); }
  });

  // Bulk bar
  document.getElementById('add-to-list-btn')?.addEventListener('click', openAddToListModal);
  document.getElementById('remove-selected-btn')?.addEventListener('click', async () => {
    if (!S.selectedStocks.size) return;
    const fromList = S.activeListId !== 'all';
    const msg = fromList
      ? `从清单移出选中的 ${S.selectedStocks.size} 只股票？（不删除股票）`
      : `删除选中的 ${S.selectedStocks.size} 只股票？`;
    if (!confirm(msg)) return;
    const toAct = S.stocks.filter(s => S.selectedStocks.has(s.code));
    let failed = 0;
    let firstErr = '';
    for (const s of toAct) {
      const path = fromList ? '/stock-lists/' + S.activeListId + '/stocks/' + s.id : '/stocks/' + s.id;
      try { await DEL(path); } catch (err) { failed++; firstErr = firstErr || err.message; }
    }
    if (fromList) S.stockLists = await GET('/stock-lists') || [];
    else S.stocks = await GET('/stocks') || [];
    const verb = fromList ? '移出清单' : '删除';
    if (failed) toast(`${verb} ${toAct.length - failed} 只，${failed} 只失败（${firstErr}）`, 'error');
    else toast(fromList ? '已移出清单' : '已删除选中股票');
    S.selectedStocks.clear();
    renderStockListNav();
    renderStocksTable();
    populateAnalysisListSelect();
  });
  document.getElementById('analyze-selected-btn')?.addEventListener('click', () => {
    // Move selection to analysis page
    const codes = [...S.selectedStocks];
    const stocks = S.stocks.filter(s => codes.includes(s.code));
    S.analysisStocks = stocks;
    S.analysisSelectedStocks = new Set(codes);
    // 临时选择不属于任何清单：把来源下拉置空，免得界面显示的清单与实际要分析的股票对不上
    const srcSel = document.getElementById('analysis-list-select');
    if (srcSel) srcSel.value = '';
    navigate('analysis');
    renderAnalysisStockList();
    loadPromptScorecard().catch(() => {});
    toast(`已加载 ${stocks.length} 只到分析台（临时选择）`);
  });
  document.getElementById('clear-sel-btn')?.addEventListener('click', () => {
    S.selectedStocks.clear();
    renderStocksTable();
  });

  // ── Analysis page ──
  document.getElementById('analysis-list-select')?.addEventListener('change', e => {
    loadAnalysisStocksFromList(e.target.value);
    loadPromptScorecard().catch(() => {});
  });
  document.getElementById('analysis-stock-search')?.addEventListener('input', renderAnalysisStockList);
  document.getElementById('select-all-analysis-btn')?.addEventListener('click', () => {
    S.analysisStocks.forEach(s => S.analysisSelectedStocks.add(s.code));
    renderAnalysisStockList();
  });
  document.getElementById('clear-analysis-selection-btn')?.addEventListener('click', () => {
    S.analysisSelectedStocks.clear();
    renderAnalysisStockList();
  });
  document.getElementById('manage-prompts-btn')?.addEventListener('click', openPromptManager);
  document.getElementById('run-batch-btn')?.addEventListener('click', runBatchAnalysis);
  document.getElementById('compare-batch-btn')?.addEventListener('click', runCompareAnalysis);
  async function onStopBatchClick() {
    const ids = trackedBatchIdsForStop();
    if (!ids.length) { toast('当前没有可停止的批量任务', 'error'); return; }
    try {
      let n = 0;
      for (const id of ids) {
        try {
          await POST('/batches/' + id + '/stop', {});
          n++;
        } catch (e) {
          toast(`停止 #${id} 失败：` + e.message, 'error');
        }
      }
      if (n) toast(n > 1 ? `已向 ${n} 个对照批次发送停止` : '已发送停止请求');
      await refreshBatchMonitor();
      if (S.batchPoller) startBatchPolling();
    } catch (e) { toast('停止失败：' + e.message, 'error'); }
  }
  document.getElementById('batch-live-stop-btn')?.addEventListener('click', onStopBatchClick);
  document.getElementById('batch-live-retry-btn')?.addEventListener('click', onRetryBatchClick);
  document.getElementById('export-last-batch-csv-btn')?.addEventListener('click', async () => {
    const ids = (S.compareBatchIds && S.compareBatchIds.length)
      ? S.compareBatchIds
      : (S.activeBatchId ? [S.activeBatchId] : []);
    if (!ids.length) { toast('当前无可导出的批量任务', 'error'); return; }
    try {
      let n = 0;
      for (const id of ids) {
        const blob = await api('GET', '/batches/' + id + '/snapshot-csv', null, { blob: true });
        if (!blob) continue;
        downloadBlob(blob, `results_batch_${id}.csv`);
        n++;
      }
      if (!n) throw new Error('导出失败');
      toast(n > 1 ? `已导出 ${n} 个对照批次 CSV` : '批次CSV已导出');
    } catch (e) { toast('导出失败：' + e.message, 'error'); }
  });

  // Report filters
  document.getElementById('filter-toggle-btn')?.addEventListener('click', () => {
    const panel = document.getElementById('report-filters');
    if (panel) panel.style.display = panel.style.display === 'none' ? '' : 'none';
  });
  document.getElementById('apply-filter-btn')?.addEventListener('click', applyFilters);
  document.getElementById('reset-filter-btn')?.addEventListener('click', resetFilters);
  document.getElementById('f-search')?.addEventListener('keydown', e => { if (e.key === 'Enter') applyFilters(); });
  document.getElementById('export-reports-btn')?.addEventListener('click', exportReports);
  document.getElementById('save-as-list-btn')?.addEventListener('click', () => {
    document.getElementById('save-list-name').value = '';
    // 说清楚存的是什么：当前筛选结果里的股票（去重）
    const codes = new Set(filterReports(S.reports).map(r => r.stock_code).filter(Boolean));
    const hint = document.getElementById('save-list-hint');
    if (hint) hint.textContent = `将保存当前筛选结果中的 ${codes.size} 只股票（同一股票多份报告只算一次）。先用「筛选」按信号 / 评分 / 版本 / 批次收窄。`;
    openModal('modal-save-list');
    setTimeout(() => document.getElementById('save-list-name')?.focus(), 50);
  });

  document.getElementById('report-select-all')?.addEventListener('change', e => {
    const checked = e.target.checked;
    document.querySelectorAll('.rep-chk').forEach(chk => {
      chk.checked = checked;
      const rid = parseInt(chk.dataset.rid);
      checked ? S.selectedReports.add(rid) : S.selectedReports.delete(rid);
    });
    updateDeleteSelBtn();
  });

  // Reader
  document.getElementById('close-reader-btn')?.addEventListener('click', closeReportReader);
  document.getElementById('reader-show-report-btn')?.addEventListener('click', () => {
    S.readerView = 'report';
    renderReaderContent();
  });
  document.getElementById('reader-show-market-btn')?.addEventListener('click', async () => {
    if (!S.activeReport) return;
    if (S.activeReport.market_snapshot == null) {
      const full = await fullReport(S.activeReport.id);
      if (!full) return;
      S.activeReport = full;
    }
    S.readerView = 'market';
    renderReaderContent();
  });
  document.getElementById('save-note-btn')?.addEventListener('click', async () => {
    if (!S.activeReport) return;
    const note = document.getElementById('report-note').value;
    try {
      await PATCH('/reports/' + S.activeReport.id, { user_note: note });
      S.activeReport.user_note = note;
      const rep = S.reports.find(r => r.id === S.activeReport.id);
      if (rep) rep.user_note = note;
      toast('备注已保存');
    } catch (e) { toast('保存失败', 'error'); }
  });
  document.getElementById('delete-report-btn')?.addEventListener('click', async () => {
    if (!S.activeReport) return;
    if (!confirm('删除此报告？')) return;
    try {
      await DEL('/reports/' + S.activeReport.id);
      S.reports = S.reports.filter(r => r.id !== S.activeReport.id);
      closeReportReader(); renderReportTable();
      loadPromptScorecard().catch(() => {});
      toast('报告已删除');
    } catch (e) { toast('删除失败', 'error'); }
  });
  document.getElementById('reader-run-bt-btn')?.addEventListener('click', () => {
    document.getElementById('reader-bt-form').classList.toggle('hidden');
  });
  document.getElementById('rbt-submit-btn')?.addEventListener('click', readerRunBacktest);

  // Bulk delete selected reports
  document.getElementById('delete-selected-reports-btn')?.addEventListener('click', async () => {
    const ids = selectedVisibleReportIds();
    if (!ids.length) return;
    if (!confirm(`确认删除当前列表中选中的 ${ids.length} 条报告？此操作不可恢复。`)) return;
    try {
      const res = await POST('/reports/bulk-delete', { report_ids: ids });
      // 排队/分析中的报告服务端会跳过：只把真删掉的从列表拿掉
      const gone = new Set(Array.isArray(res?.deleted_ids) ? res.deleted_ids : ids);
      S.reports = S.reports.filter(r => !gone.has(r.id));
      gone.forEach(id => S.selectedReports.delete(id));
      if (S.activeReport && gone.has(S.activeReport.id)) closeReportReader();
      renderReportTable();
      loadPromptScorecard().catch(() => {});
      const skipped = res?.skipped_busy ? `，${res.skipped_busy} 条仍在批量中未删` : '';
      toast(`已删除 ${res?.deleted ?? 0} 条报告${skipped}`, skipped ? 'error' : 'info');
    } catch (e) { toast('删除失败：' + e.message, 'error'); }
  });

  // ── Prompt Manager Modal ──
  document.getElementById('prompt-search')?.addEventListener('input', renderPromptManagerList);
  document.getElementById('prompt-status-filter')?.addEventListener('change', renderPromptManagerList);
  document.getElementById('new-prompt-in-modal-btn')?.addEventListener('click', () => {
    document.querySelectorAll('#prompt-manager-list .prompt-item').forEach(x => x.classList.remove('selected'));
    renderPromptEditorPanel(null);
  });

  // ── Import Modal ──
  document.getElementById('import-file-input')?.addEventListener('change', async (e) => {
    const file = e.target.files[0]; if (!file) return;
    await ingestImportFile(file);
    e.target.value = '';
  });
  document.getElementById('import-text')?.addEventListener('input', updateImportParseHint);
  document.getElementById('do-import-btn')?.addEventListener('click', doImport);

  // ── List modals ──
  document.getElementById('do-new-list-btn')?.addEventListener('click', doNewList);
  document.getElementById('do-add-list-btn')?.addEventListener('click', doAddToList);
  document.getElementById('do-save-list-btn')?.addEventListener('click', doSaveAsList);

  // ── Backtest page ──
  const btSrcTabs = document.getElementById('bt-source-tabs');
  if (btSrcTabs) {
    btSrcTabs.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-bt-src]');
      if (!btn || !btSrcTabs.contains(btn)) return;
      e.preventDefault();
      btSrcTabs.querySelectorAll('button[data-bt-src]').forEach(x => x.classList.remove('active'));
      btn.classList.add('active');
      S.btSource = btn.dataset.btSrc;
      document.getElementById('bt-src-db')?.classList.toggle('hidden', S.btSource !== 'db');
      document.getElementById('bt-src-csv')?.classList.toggle('hidden', S.btSource !== 'csv');
      document.getElementById('bt-src-list')?.classList.toggle('hidden', S.btSource !== 'list');
      if (S.btSource === 'csv') renderBtCsvPreview();
      if (S.btSource === 'list') { populateBtListSelect(); renderBtListPreview(); }
    });
  }
  document.getElementById('bt-load-btn')?.addEventListener('click', btLoadReports);
  document.getElementById('bt-list-load-btn')?.addEventListener('click', btLoadListStocks);
  document.getElementById('bt-weight-mode')?.addEventListener('change', renderBtWeightPanel);
  document.getElementById('bt-chart-mode')?.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-chart-mode]');
    if (!btn || !S.btResults) return;
    S.btChartMode = btn.dataset.chartMode;
    renderBtChart(S.btResults.curve || [], S.btResults.benchmark_code, S.btResults);
  });
  document.getElementById('bt-clear-sel-btn')?.addEventListener('click', () => {
    S.btSelectedKeys.clear();
    syncBtSelectionUi();
  });
  document.getElementById('bt-buy-only-btn')?.addEventListener('click', () => {
    btSelectBuyOnlyFromRows(btGetFilteredSortedCandidates());
  });
  document.getElementById('bt-select-all-visible')?.addEventListener('change', (e) => {
    const checked = e.target.checked;
    btGetFilteredSortedCandidates().forEach(r => {
      if (!r.stock_code || r.stock_code === '—' || !r.bt_key) return;
      if (checked) S.btSelectedKeys.add(r.bt_key);
      else S.btSelectedKeys.delete(r.bt_key);
    });
    syncBtSelectionUi();
  });
  document.getElementById('bt-search')?.addEventListener('input', () => {
    renderBtReportList();
  });
  document.querySelectorAll('#bt-report-table th.sortable').forEach(th => {
    th.addEventListener('click', () => {
      const col = th.dataset.btSort;
      if (S.btSortCol === col) S.btSortDir = S.btSortDir === 'asc' ? 'desc' : 'asc';
      else {
        S.btSortCol = col;
        S.btSortDir = 'desc';
      }
      renderBtReportList();
    });
  });
  document.getElementById('run-bt-btn')?.addEventListener('click', runBatchBacktest);
  document.getElementById('bt-detail')?.addEventListener('click', btDetailSortClick);
  document.getElementById('bt-stop-btn')?.addEventListener('click', () => {
    requestCsvBacktestStop();
  });
  document.getElementById('bt-mode')?.addEventListener('change', toggleBacktestModeFields);
  document.getElementById('rbt-type')?.addEventListener('change', toggleReaderBacktestModeFields);
  document.getElementById('export-bt-btn')?.addEventListener('click', () => {
    if (!S.btResults?.details?.length) { toast('暂无回测结果', 'error'); return; }
    const srcByRid = new Map();
    const srcByCode = new Map();
    (S.btReports || []).forEach((x) => {
      if (x.report_id != null) srcByRid.set(x.report_id, x);
      if (x.stock_code && x.stock_code !== '—') srcByCode.set(x.stock_code, x);
    });
    const rows = S.btResults.details.map((r) => {
      const s = (r.report_id != null && srcByRid.get(r.report_id)) || srcByCode.get(r.stock_code) || {};
      return {
        ...r,
        confidence: r.confidence != null && r.confidence !== '' ? r.confidence : s.confidence,
        prompt_version: r.prompt_version || s.prompt_version,
        generated_at: r.generated_at || s.generated_at,
        user_note: r.user_note || s.user_note,
      };
    });
    const cols = [
      ['代码', 'stock_code'],
      ['名称', 'stock_name'],
      ['信号', 'signal'],
      ['评分', 'composite_score'],
      ['置信', 'confidence'],
      ['版本', 'prompt_version'],
      ['时间', 'generated_at'],
      ['状态', 'status'],
      ['报告编号', 'report_id'],
      ['备注', 'user_note'],
      ['权重百分比', 'weight_pct'],
      ['分配资金', 'allocated_capital'],
      ['买入日', 'buy_trade_date'],
      ['卖出日', 'exit_trade_date'],
      ['收益率', 'return_pct'],
      ['期末资金', 'final_capital'],
      ['基准收益率', 'benchmark_return_pct'],
    ];
    const csv = [
      cols.map(([h]) => h).join(','),
      ...rows.map((r) => cols.map(([, k]) => btCsvEscape(k ? (r[k] ?? '') : '')).join(',')),
    ].join('\n');
    downloadBlob(new Blob(['\uFEFF' + csv], { type: 'text/csv;charset=utf-8' }), 'backtest_results.csv');
  });

  const dz = document.getElementById('bt-dropzone');
  if (dz) {
    dz.addEventListener('dragover', e => { e.preventDefault(); dz.classList.add('drag-over'); });
    dz.addEventListener('dragleave', () => dz.classList.remove('drag-over'));
    dz.addEventListener('drop', async e => {
      e.preventDefault(); dz.classList.remove('drag-over');
      const file = e.dataTransfer.files[0];
      if (!file) return;
      if (isExcelImportFile(file)) {
        toast('回测台请使用 CSV/TXT，Excel 请另存为 CSV 后再拖入', 'error');
        return;
      }
      document.getElementById('bt-csv-text').value = await readLocalTextFile(file);
    });
  }
  document.getElementById('bt-file-input')?.addEventListener('change', async e => {
    const file = e.target.files[0]; if (!file) return;
    if (isExcelImportFile(file)) {
      toast('回测台请使用 CSV/TXT，Excel 请另存为 CSV', 'error');
      e.target.value = '';
      return;
    }
    document.getElementById('bt-csv-text').value = await readLocalTextFile(file);
  });
  document.getElementById('bt-parse-csv-btn')?.addEventListener('click', btParseCsvCandidates);

  // Import dropzone
  const idz = document.getElementById('import-dropzone');
  if (idz) {
    idz.addEventListener('dragover', e => { e.preventDefault(); idz.classList.add('drag-over'); });
    idz.addEventListener('dragleave', () => idz.classList.remove('drag-over'));
    idz.addEventListener('drop', async e => {
      e.preventDefault(); idz.classList.remove('drag-over');
      const file = e.dataTransfer.files[0]; if (!file) return;
      await ingestImportFile(file);
    });
  }

  // Close modals
  document.querySelectorAll('[data-close-modal]').forEach(b => {
    b.addEventListener('click', () => closeModal(b.dataset.closeModal));
  });
  document.querySelectorAll('.modal-overlay').forEach(overlay => {
    overlay.addEventListener('click', e => { if (e.target === overlay) closeModal(overlay.id); });
  });
}

// ─── Init ──────────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  bindEvents();
  toggleBacktestModeFields();
  toggleReaderBacktestModeFields();
  renderBtWeightPanel();
  loadAll();
});

function toggleBacktestModeFields() {
  const mode = document.getElementById('bt-mode')?.value || 'trading';
  const exitRow = document.getElementById('bt-exit-row');
  const nDaysRow = document.getElementById('bt-n-days-row');
  const exitInput = document.getElementById('bt-exit-date');
  const nDaysInput = document.getElementById('bt-n-days');

  if (!exitRow || !nDaysRow || !exitInput || !nDaysInput) return;

  const fixedMode = mode === 'fixed';
  exitRow.style.opacity = fixedMode ? '1' : '0.55';
  exitInput.disabled = !fixedMode;
  nDaysInput.disabled = fixedMode;
}

function toggleReaderBacktestModeFields() {
  const mode = document.getElementById('rbt-type')?.value || 'trading';
  const exitInput = document.getElementById('rbt-exit-date');
  const nDaysInput = document.getElementById('rbt-days');
  if (!exitInput || !nDaysInput) return;

  const fixedMode = mode === 'fixed';
  exitInput.disabled = !fixedMode;
  nDaysInput.disabled = fixedMode;
}
