# AI Stock Lab · AI 股票分析提示词回测与股票筛选系统

[![CI](https://github.com/Zhangfan-io/stock-ai-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/Zhangfan-io/stock-ai-lab/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-teal.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115-009688.svg)](https://fastapi.tiangolo.com/)
[![Author](https://img.shields.io/badge/Author-zhangfan-0f766e.svg)](https://github.com/Zhangfan-io)

> **用回测检验 AI 选股：管理提示词版本 → 批量生成 AI 研报 → 按统一口径做收益回测 → 比较哪个提示词更会选股。**
>
> 一套本地运行的单体 Web 工作台：FastAPI + SQLite + 原生 JavaScript + Chart.js + AkShare + DeepSeek（OpenAI 兼容接口）。
>
> **关键词**：`A股` · `AI选股` · `DeepSeek` · `提示词回测` · `Prompt Backtesting` · `LLM Stock Analysis` · `量化回测` · `组合回测` · `Stock Screener` · `FastAPI` · `AkShare` · `前复权` · `涨停` · `沪深300` · `无未来信息` · `股票分析` · `投资研究`

**English overview** — AI Stock Lab is a local single-page web workbench for evaluating LLM stock-picking prompts: version-controlled prompt templates, batch AI research reports via DeepSeek (OpenAI-compatible API), look-ahead-free market data snapshots, forward-adjusted single-stock and portfolio backtests with benchmark comparison, and a prompt scorecard with confidence intervals. Built with FastAPI, SQLite, vanilla JavaScript, Chart.js and AkShare.

<p align="center">
  <img src="docs/images/architecture.svg" alt="AI Stock Lab architecture" width="100%">
</p>

## 📸 界面截图

### ① 股票列表管理台
导入股票、维护清单，一眼看到每只股票最近一份报告的信号 / 评分 / 30 日收益。

<img src="docs/images/screenshot-lists.png" alt="股票列表管理台" width="88%">

### ② 股票批量分析台
选清单 + 提示词批量出研报；两个提示词可在同一截止日对照；内置「提示词回测对照」成绩单（买入 30 日收益、95% 置信区间、相对沪深 300、相对对照提示词）。

<img src="docs/images/screenshot-analysis.png" alt="股票批量分析台与提示词成绩单" width="88%">

### ③ 收益回测台
支持报告库 / 股票清单 / CSV 三种选股来源；等权、评分加权、自定义仓位；逐日计算净值与回撤，自动按跨度抽稀，基准对照一目了然。

<img src="docs/images/screenshot-backtest.png" alt="收益回测台净值曲线与指标" width="88%">

> 截图使用 `scripts/seed_demo.py` 生成的离线演示数据（示例股票与合成收益仅用于展示界面，不代表真实投资结果）。

## ✨ 核心特性

| 模块 | 能力 |
|------|------|
| 🧪 **提示词版本管理** | 版本号 / 模板 / 模型参数锁定，出过报告不可改模板，只能复制新版本；占位符校验拒绝未知 `{xxx}` |
| 📊 **批量 AI 分析** | 选清单 + 提示词批量生成；支持停止、重跑失败/取消项；监视器可切换历史批次；失败单只不影响整批 |
| ⚖️ **对照实验** | 同一批股票 + 同一分析截止日，用两个提示词版本各跑一批，先看对照再决定是否启用新版 |
| 🏆 **提示词成绩单** | 买入 30 日收益均值、95% 置信半宽、胜率、选股差、相对 HS300、相对对照；样本少时明确提示仅供参考 |
| 🚫 **无未来信息** | 送 AI 的日线 / 估值截断到 `analysis_cutoff`；历史回放时财务指标按法定披露期过滤、十大股东取已披露最近一期 |
| 📈 **前复权回测** | 个股用前复权日线，截止日次一交易日**开盘价**买入、第 N 个交易日**收盘价**卖出；新浪 → 腾讯 → 东财兜底；进程内 + 按日磁盘缓存 |
| 💼 **组合回测** | 等权 / 评分加权 / 自定义仓位（合计不足留现金、超过按比例缩放、填 0 只列不持有）；逐日净值、最大回撤、年化、胜率、最佳/最差个股、基准与超额收益 |
| 🧾 **统一 CSV 契约** | 10 列统一清单（代码/名称/信号/评分/置信/版本/时间/状态/报告编号/备注），扩展列只追加；导入支持中文/英文表头与粘贴 TSV |
| 🔐 **本地配置** | 真实 API Key 只放在本地 `config.local.json`（已 `.gitignore`），不随仓库分发 |
| ✍️ **标准署名** | 归档文本（RAW / POST / AI 全文）末尾自动带项目版本、仓库地址、`Copyright (c) 2026 zhangfan` 与 `SPDX-License-Identifier: MIT`；页面页脚 / OpenAPI 文档同步展示 |

## 🚀 快速开始

### 环境要求

- Python 3.10+（推荐 3.11/3.12）
- Windows / macOS / Linux 均可运行
- 真实 AI 分析需要可用的 DeepSeek API Key（不配置也可以浏览界面与运行离线演示数据）

### 1. 安装依赖

```powershell
git clone https://github.com/Zhangfan-io/stock-ai-lab.git
cd stock-ai-lab
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. 配置 API Key（推荐本地 `config.local.json`）

```powershell
Copy-Item config.example.json config.local.json
# 编辑 config.local.json，填入 deepseek_api_key
```

`config.local.json` 已在 `.gitignore` 中，**不会被提交到 GitHub**；也可以继续用环境变量 `DEEPSEEK_API_KEY`（环境变量优先级更高）。

```json
{
  "deepseek_api_key": "sk-your-deepseek-api-key",
  "deepseek_base_url": "https://api.deepseek.com",
  "deepseek_model": "deepseek-v4-pro",
  "request_timeout_seconds": 300,
  "max_concurrent_analysis": 4,
  "max_concurrent_batch_workers": 2
}
```

> ⚠️ 不要把真实 Key 写进 `.env.example`、README、截图或任何会提交的文件。仓库只提供 `config.example.json` 与 `.env.example` 空模板。

### 3. （可选）生成离线演示数据，先看界面

```powershell
python scripts/seed_demo.py --data-dir data/demo
$env:APP_DATA_DIR = "data/demo"
$env:DATABASE_URL = "sqlite:///./data/demo/app.db"
python -m app
```

演示数据完全离线，不访问外网、不调用 AI，接口与真实运行一致。

### 4. 启动

```powershell
python -m app
```

按 `.env` 的 `APP_HOST` / `APP_PORT`（默认 `127.0.0.1:8000`）启动；开发时可加 `--reload`。也可以：

```powershell
uvicorn app.main:app --reload --port 8000
```

浏览器访问 <http://127.0.0.1:8000>。

### 5. 第一次使用路径

1. **股票列表管理台**：点「导入」，粘贴股票代码与名称，例如：

   ```text
   600519,贵州茅台
   000858,五粮液
   300750,宁德时代
   ```

2. **股票批量分析台**：选清单 + 提示词版本 → 「批量分析」；在「分析报告」查看报告、评分与信号，可按评分/信号筛选后「保存为清单」或导出 CSV。
3. **收益回测台**：从报告库 / 股票清单 / CSV 勾选标的 → 选仓位模式与持有期 → 「执行回测」查看净值曲线、回撤与基准对照。

## 🧭 功能说明

### 三种页面

- **股票列表管理台**：导入股票、维护清单；每只显示最近一份已完成报告的信号 / 评分 / 30 日收益。表格操作约定：点行查看、勾选后在底部批量操作。
- **股票批量分析台**：选清单 + 提示词批量分析；失败/取消可「重跑失败」；监视器可切换查看历史批次；对照分析并排比较两版提示词；成绩单按版本汇总收益。
- **收益回测台**：
  - 选股来源：报告库 / 股票清单 / CSV（自动匹配同信号最新报告）
  - 权重：等权 / 评分加权 / 自定义仓位
  - 持有期：N 个交易日 / 工作日 / 自然日 / 指定日期卖出
  - 净值曲线：逐日计算，按时间跨度自动抽稀（半年内逐日、两年内每周、更长按月），可切资金 / 收益率 %
  - 指标：组合收益、年化、基准收益、超额收益、最大回撤及低点日期、胜率、现金占比、最佳/最差个股、持仓明细

### 关键口径

- **买入价**：分析截止日之后第一个交易日的开盘价；**卖出价**：第 N 个交易日收盘价。
- **前复权**：个股使用前复权日线（分红送转已调整），避免除权日被算成暴跌；新浪/腾讯都拿不到时才退回东财不复权收盘价兜底并标注。
- **历史回放无未来信息**：截止日早于昨天时，财务指标只保留法定披露期已过的报告期（一季报 4/30、半年报 8/31、三季报 10/31、年报次年 4/30）；十大股东取披露期已过的最近一期；被剔除内容写入「警告」段。
- **成绩单不被覆盖**：自动 30/40/50 交易日行只接受标准口径（截止日次一交易日开盘买入、对照沪深 300）；自定义买入日/基准的结果仍正常展示但不写回成绩单。
- **提示词版本**：一旦出过报告，版本号、模板和模型参数锁定；只可改名称/状态/启用。要改模板请「复制为新版本」。
- **占位符**：`{symbol}` `{stock_code}` `{stock_name}` `{data_text}`（=`{latest_data}`）`{cutoff_date}`；其它未知 `{xxx}` 保存时拒绝。
- **删除保护**：排队/分析中的报告及其股票不可删；批量删除跳过并返回 `skipped_busy`。
- **分析截止时间**：不能晚于今天（上海自然日）。

## 🗂 项目结构

```text
app/
  main.py                 FastAPI 路由与 OpenAPI 元数据
  branding.py             作者 / 仓库 / 导出署名块（可用 APP_AUTHOR / APP_REPO_URL 覆盖）
  config.py               配置加载：环境变量 + 本地 config.local.json
  database.py             SQLite 初始化与增量补列
  models.py               持久化模型（Prompt / Stock / StockList / BatchJob / Report / BacktestResult）
  schemas.py              请求体模型
  utils.py                解析、信号推断、指标、占位符
  services/
    prompt_service.py     提示词版本与锁定
    stock_service.py      股票导入与清单
    market_service.py     前复权日线 / 基准指数（多源回退 + 内存/磁盘缓存）
    stock_think_info_fetcher.py  送 AI 的行情文本（按截止日取数）
    ai_provider.py        DeepSeek（OpenAI 兼容）调用
    analysis_service.py   批量分析、停止、重跑失败、维护环
    backtest_service.py   单报告 / 组合回测计算
    portfolio_curve.py    逐日净值、回撤、抽稀、仓位归一、年化纯函数
    csv_backtest.py       清单 CSV 解析与异步组合回测任务
    report_export.py      统计口径落盘、统一 CSV、带署名的归档文本
    prompt_stats.py       提示词成绩单
    prompt_templates.py   默认提示词
    batch_analysis_prescreen.py  送 AI 前初筛
  templates/index.html    单页界面
  static/app.js           前端逻辑
  static/styles.css       样式
  static/vendor/chart.js-4.4.0/  Chart.js 本地副本（MIT）
scripts/
  seed_demo.py            离线演示数据生成器
  test_market_akshare_integration.py  外网冒烟（真实 AkShare 接口）
tests/                    380+ pytest 用例（不出网、不调真实 AI）
docs/                     数据库说明与界面截图
config.example.json       本地配置模板（不含真实 Key）
.env.example              环境变量模板
```

## 🧪 测试

```powershell
pip install -r requirements-dev.txt
pytest tests/ -q
```

测试不出网、不调用真实 DeepSeek，每个用例使用独立临时目录（`APP_DATA_DIR`），不会碰 `data/` 与 `config.local.json`。
`tests/test_frontend_logic.py` 需要本机有 `node`（没有则自动跳过），用于核对前端与后端的解析/信号口径一致。

外网冒烟（会访问 AkShare）：

```powershell
python scripts/test_market_akshare_integration.py --quick     # 回测行情 + 基准
python scripts/test_market_akshare_integration.py --fetcher   # 全部接口 + InfoFetcher 全链路
```

## 🔐 安全与隐私

- **API Key 只放本地**：优先 `config.local.json`（不入库）；`.env` 已在 `.gitignore`；`config.local.json`、`config.*.local.json`、`.env.*` 均已忽略，仅保留 `config.example.json` / `.env.example` 空模板。
- **数据库与归档不入库**：`data/app.db`、`data/demo/`、`data/YYYY-MM-DD/`、`batch_results/` 均已忽略。
- **发布前自检**：确认 `git status` 中没有 `.env`、`config.local.json`、`data/`、`*.db` 或任何 `sk-` 开头的真实 Key。

## 🔗 署名与仓库

- **作者**：zhangfan（张凡）
- **仓库**：<https://github.com/Zhangfan-io/stock-ai-lab>
- **许可**：MIT（见 [`LICENSE`](LICENSE)）

归档文本（`data/YYYY-MM-DD/info/*_01_RAW.txt` / `*_02_POST.txt` / `*_03_AI_*.txt`）末尾会自动附加：

```text
---
AI Stock Lab v1.0.0 · https://github.com/Zhangfan-io/stock-ai-lab
Copyright (c) 2026 zhangfan · SPDX-License-Identifier: MIT
仅供研究与学习，不构成任何投资建议。
```

作者与仓库地址集中在 `app/branding.py`，页面页脚、`<meta name="author">`、OpenAPI 文档与导出文本共用同一来源；仓库改名/迁移后可通过环境变量 `APP_AUTHOR` / `APP_REPO_URL` 覆盖，无需改代码。

## ⚠️ 免责声明

本项目仅用于技术研究与学习交流，**不构成任何投资建议**。AI 生成的报告与回测结果可能包含错误或偏差，历史收益不代表未来表现，据此操作风险自负。

## 🙏 致谢

- [FastAPI](https://fastapi.tiangolo.com/) · [SQLAlchemy](https://www.sqlalchemy.org/) · [AkShare](https://akshare.akfamily.xyz/) · [Chart.js](https://www.chartjs.org/) · [DeepSeek](https://www.deepseek.com/)

---

<p align="center">
  <sub>Made with ❤️ by <a href="https://github.com/Zhangfan-io">zhangfan</a> · AI Stock Lab</sub>
</p>
