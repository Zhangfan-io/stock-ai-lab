"""生成一份离线演示数据，方便不配置 API Key 也能浏览完整界面。

用法（在仓库根目录执行）::

    python scripts/seed_demo.py --data-dir data/demo
    $env:APP_DATA_DIR="data/demo"; $env:DATABASE_URL="sqlite:///./data/demo/app.db"
    python -m app

脚本只写入 ``--data-dir`` 指定目录（默认 ``data/demo``），不会碰 ``data/app.db``，
也不会访问外网或调用任何 AI 接口。演示数据中的收益率仅为界面展示用样例。
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _prepare_env(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "app.db"
    if db_file.exists():
        db_file.unlink()
    os.environ["APP_DATA_DIR"] = str(data_dir)
    os.environ["DATABASE_URL"] = "sqlite:///" + db_file.resolve().as_posix()
    os.environ["SKIP_AI_API"] = "1"
    os.environ.pop("DEEPSEEK_API_KEY", None)


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed offline demo data for AI Stock Lab")
    parser.add_argument("--data-dir", default=str(ROOT / "data" / "demo"), help="output data directory")
    args = parser.parse_args()

    data_dir = Path(args.data_dir).resolve()
    _prepare_env(data_dir)

    from app.database import SessionLocal, init_schema
    from app.models import (
        BacktestResult,
        BatchJob,
        PromptVersion,
        Report,
        Stock,
        StockList,
        StockListItem,
    )
    from app.services.prompt_service import PromptService
    from app.services.report_export import (
        BATCH_RESULT_CSV_FIELDNAMES,
        batch_result_csv_row,
        batch_results_dir,
        render_unified_result_csv,
        write_analysis_result_txt,
        write_market_io_files,
    )

    init_schema()
    db = SessionLocal()
    try:
        p10 = PromptService().ensure_default_prompt(db)
        p11 = db.query(PromptVersion).filter(PromptVersion.version == "v1.1.0").first()
        if p11 is None:
            p11 = PromptVersion(
                version="v1.1.0",
                name="结构化决策（含风险清单）",
                template=(p10.template or "") + "\n\n输出前额外列出 3 条主要风险。",
                model_name=p10.model_name,
                temperature=0.1,
                top_p=1.0,
                max_tokens=128000,
                web_search=False,
                deep_think=True,
                status="active",
                is_active=False,
            )
            db.add(p11)
            db.commit()
            db.refresh(p11)

        # code, name, industry, prompt, signal, score, confidence, returns(30/40/50), note
        rows = [
            ("600519", "贵州茅台", "白酒", p10, "买入", 88, 0.86, (8.6, 12.3, 15.1), "现金流稳健，估值处于历史中位"),
            ("300750", "宁德时代", "新能源", p10, "买入", 84, 0.82, (14.2, 18.5, 22.0), "海外订单与储能放量"),
            ("688981", "中芯国际", "半导体", p10, "买入", 79, 0.78, (11.8, 9.6, 13.4), "国产替代逻辑强化"),
            ("002594", "比亚迪", "汽车", p10, "持有", 63, 0.64, (2.1, 4.0, 6.3), "销量高增但价格战压制利润率"),
            ("601318", "中国平安", "保险", p10, "持有", 58, 0.60, (1.5, 3.2, 5.4), "资产端修复仍需观察"),
            ("000858", "五粮液", "白酒", p11, "买入", 75, 0.74, (5.9, 7.8, 9.1), "批价企稳，渠道库存改善"),
            ("600036", "招商银行", "银行", p11, "买入", 73, 0.71, (4.7, 6.8, 8.9), "高股息 + 资产质量稳健"),
            ("002415", "海康威视", "电子", p11, "持有", 52, 0.55, (-1.2, 0.8, 2.5), "需求恢复偏慢"),
        ]

        cutoff10 = datetime(2026, 9, 18, 15, 0, 0)
        cutoff11 = datetime(2026, 9, 25, 15, 0, 0)
        batch10 = BatchJob(
            prompt_version_id=p10.id,
            status="completed",
            total_count=5,
            completed_count=5,
            success_count=5,
            failed_count=0,
            analysis_cutoff=cutoff10,
        )
        db.add(batch10)
        db.flush()
        batch11 = BatchJob(
            prompt_version_id=p11.id,
            status="completed",
            total_count=3,
            completed_count=3,
            success_count=3,
            failed_count=0,
            analysis_cutoff=cutoff11,
        )
        db.add(batch11)
        db.flush()

        stocks: list[Stock] = []
        created_reports: list[Report] = []
        for idx, (code, name, industry, prompt, signal, score, conf, rets, note) in enumerate(rows):
            st = Stock(code=code, name=name, market="SH" if code.startswith("6") else "SZ", industry=industry)
            db.add(st)
            db.flush()
            stocks.append(st)
            is_v10 = prompt.id == p10.id
            batch = batch10 if is_v10 else batch11
            cutoff = cutoff10 if is_v10 else cutoff11
            generated_at = cutoff + timedelta(minutes=4 + idx * 7)
            payload = {
                "signal": signal,
                "confidence": conf,
                "composite_score": score,
                "summary": note,
                "highlights": [note, "数据截至分析截止日，不使用未来信息"],
                "risks": ["宏观波动", "行业竞争加剧", "估值回落风险"],
            }
            raw_report = (
                f"## {name}（{code}）分析报告\n\n"
                f"**结论：{signal}｜综合评分：{score}｜置信度：{conf:.0%}**\n\n"
                f"- 核心逻辑：{note}\n"
                "- 分析口径：截止日之前的前复权行情与已披露财务数据\n\n"
                "```json\n"
                f'{{"signal": "{signal}", "confidence": {conf}, "composite_score": {score}}}\n'
                "```\n"
            )
            rep = Report(
                stock_id=st.id,
                prompt_version_id=prompt.id,
                batch_job_id=batch.id,
                status="completed",
                raw_report=raw_report,
                parsed_payload=payload,
                signal=signal,
                confidence=conf,
                generated_at=generated_at,
                market_data_cutoff=cutoff,
                buy_trade_date=date(2026, 9, 21) if is_v10 else date(2026, 9, 28),
                buy_price=round(20 + idx * 11.5, 2),
                user_note=None,
            )
            db.add(rep)
            db.flush()
            created_reports.append(rep)
            for period, ret in zip((30, 40, 50), rets):
                db.add(
                    BacktestResult(
                        report_id=rep.id,
                        holding_period_type="trading",
                        holding_period_value=period,
                        status="completed",
                        return_pct=ret,
                        benchmark_return_pct=round(ret * 0.42, 2),
                        buy_trade_date=rep.buy_trade_date,
                        buy_price=rep.buy_price,
                        exit_trade_date=rep.buy_trade_date + timedelta(days=period + 12),
                        exit_price=round(rep.buy_price * (1 + ret / 100), 2),
                        calculated_at=generated_at + timedelta(hours=2),
                    )
                )

            # 归档文本（带署名） + 行情快照路径，便于导出/阅读器演示
            raw_paths = write_market_io_files(
                rep.id,
                code,
                name,
                f"# {code} {name} 原始行情片段\n收盘价序列（示例）\n",
                f"# {code} {name} 处理后行情摘要\n趋势：震荡上行\n",
            )
            ai_path = write_analysis_result_txt(
                rep.id, code, name, score, raw_report, out_dir=Path(raw_paths["raw"]).parent
            )
            rep.market_snapshot = {
                "market_io_paths": raw_paths,
                "analysis_report_file": ai_path,
                "info_fetcher_raw_text": f"# {code} {name} 原始行情片段\n收盘价序列（示例）\n",
                "info_fetcher_processed_text": f"# {code} {name} 处理后行情摘要\n趋势：震荡上行\n",
            }

        db.commit()

        # 清单
        watch_list = StockList(name="核心观察", description="覆盖消费、新能源、半导体与金融的观察池", source="manual")
        db.add(watch_list)
        db.flush()
        for st in stocks:
            db.add(StockListItem(stock_list_id=watch_list.id, stock_id=st.id))
        high_list = StockList(name="高分买入候选", description="综合评分 ≥ 70 的买入候选", source="analysis_filter")
        db.add(high_list)
        db.flush()
        for rep, st in zip(created_reports, stocks):
            score = (rep.parsed_payload or {}).get("composite_score") or 0
            if rep.signal == "买入" and score >= 70:
                db.add(StockListItem(stock_list_id=high_list.id, stock_id=st.id))
        db.commit()

        # 落盘批量结果 CSV（与真实批量完成后的格式一致）
        out_dir = batch_results_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        for batch, prompt in ((batch10, p10), (batch11, p11)):
            reps = [r for r in created_reports if r.batch_job_id == batch.id]
            csv_text = render_unified_result_csv(
                [batch_result_csv_row(r) for r in reps],
                extra_fieldnames=("30日", "档差"),
            )
            (out_dir / f"results_{prompt.version}_202609{batch.id:02d}_batch{batch.id}.csv").write_text(
                csv_text, encoding="utf-8"
            )
        print(f"Demo data ready: {data_dir}")
        print(f"  stocks={len(stocks)} reports={len(created_reports)} lists=2 batches=2")
        print("Run:")
        print(f'  $env:APP_DATA_DIR="{data_dir}"')
        print(f'  $env:DATABASE_URL="sqlite:///{(data_dir / "app.db").as_posix()}"')
        print("  python -m app")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
