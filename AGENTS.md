# AGENTS.md

Guidance for AI coding agents and contributors working inside this repository.

## Project in one line

AI Stock Lab is a local single-page FastAPI workbench for evaluating LLM stock-picking prompts: prompt versioning, batch AI research reports, look-ahead-free A-share market data, forward-adjusted single-stock / portfolio backtests and a prompt scorecard. Backend lives in `app/`, frontend in `app/static/app.js` + `app/templates/index.html`, tests in `tests/`.

## Commands

```powershell
# install
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt

# tests (offline, no network, no real AI calls)
pytest tests/ -q

# offline demo data
python scripts/seed_demo.py --data-dir data/demo
$env:APP_DATA_DIR = "data/demo"
$env:DATABASE_URL = "sqlite:///./data/demo/app.db"
python -m app
```

## Rules for changes

- **Never commit secrets**: real API keys belong only in local `config.local.json` (gitignored) or `DEEPSEEK_API_KEY` env var. Never place a real key in `.env.example`, tests, README, screenshots or fixtures. Tests must run offline (`SKIP_AI_API=1`, isolated `APP_DATA_DIR`).
- **Keep frontend and backend rules in sync**: signal inference (`signalFromCompositeScore` / `isScorecardBuy` / `btNormalizeCode`) is duplicated in `app/utils.py` and `app/static/app.js` and cross-checked by `tests/test_frontend_logic.py` (requires `node`, auto-skipped if absent).
- **Unified CSV contract**: the first 10 columns (`BATCH_RESULT_CSV_FIELDNAMES`) are fixed; extension columns are append-only. Do not reorder or rename them.
- **No look-ahead**: data sent to AI is truncated at `analysis_cutoff`; historical replays filter financial metrics by statutory disclosure deadlines. Keep this behaviour when touching `stock_think_info_fetcher.py`.
- **Scorecard integrity**: only standard backtests (next-open entry after cutoff, CSI 300 benchmark) may write back automatic 30/40/50 trading-day rows. Custom runs stay display-only.
- **Attribution**: all exported archive texts append the standard block from `app/branding.py` (`AI Stock Lab v1.0.0`, repo URL, `Copyright (c) 2026 zhangfan · SPDX-License-Identifier: MIT`). Use `with_attribution()`; do not hardcode new author strings.
- **Never commit runtime data**: `data/app.db`, `data/demo/`, `data/YYYY-MM-DD/`, `batch_results/`, `.env`, `config.local.json` are ignored.
- Keep `README.md` (English) and `README.zh-CN.md` (Chinese) section structures mirrored when editing user-facing docs.
- Run `pytest tests/ -q` (388 cases) before finishing; keep `.github/workflows/ci.yml` green.

## Where things live

- `app/main.py` — FastAPI routes and OpenAPI metadata
- `app/services/analysis_service.py` — batch analysis, stop / retry, maintenance loop
- `app/services/backtest_service.py` + `portfolio_curve.py` — single-stock and portfolio backtest engine
- `app/services/market_service.py` — forward-adjusted bars and benchmark data with cache
- `app/services/stock_think_info_fetcher.py` — cutoff-aware market text sent to AI
- `app/services/report_export.py` — unified CSV and attributed archive text export
- `app/services/prompt_stats.py` — prompt scorecard
- `app/branding.py` — author / repository / attribution block
- `app/config.py` — env vars + local `config.local.json`
- `tests/` — 388 offline pytest cases
