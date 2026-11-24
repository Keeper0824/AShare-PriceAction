from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for path in (ROOT, ROOT / "tools", ROOT / ".deps", RESTORE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import ablate_surgery6_bull_sideways_position_2018_2026 as source_mod  # noqa: E402
from pa_rule_engine.market_master_gate import A500MasterGate  # noqa: E402
from research_ma5_reclaim_reentry import CURRENT_CASE, _compact  # noqa: E402
from stress_price_action_priority_candidate import (  # noqa: E402
    _modern_context,
    _pairs,
    _run_modern,
)


EXPERIMENT = ROOT / "reports" / "experiments" / "remove_a500_ma20_entry_gate"
OUTPUT = ROOT / "reports" / "remove_a500_ma20_entry_gate_total.json"
REPORT = ROOT / "docs" / "取消A500_MA20禁止趋势新仓测试_2026-08-27.md"
MODES = ("none", "confirmed_only")
LABELS = {
    "current": "现行：A500前收低于MA20即禁止趋势新仓",
    "none": "取消MA20快门，仅保留慢熊与总策略风险门",
    "confirmed_only": "温和替代：连续2日同时低于MA20和MA60才禁止新仓",
}


def _variant() -> Any:
    return next(item for item in source_mod.VARIANTS if item.key == "strong3_q108_s100")


def _build_source(mode: str, *, output_dir: Path) -> dict[str, Any]:
    result_path = output_dir / "result.json"
    if result_path.exists():
        print(f"复用趋势源：{LABELS[mode]}", flush=True)
        return json.loads(result_path.read_text(encoding="utf-8"))

    previous = Path.cwd()
    os.chdir(RESTORE)
    try:
        histories = source_mod._load_all_histories(source_mod.DEFAULT_DAILY)
        a500_bars = source_mod.load_a500_bars(source_mod.DEFAULT_A500, refresh=False)
        predictions = list(
            json.loads(source_mod.DEFAULT_UNFILTERED.read_text(encoding="utf-8"))[
                "daily_predictions"
            ]
        )
        reference = json.loads(source_mod.OLD_RESULT.read_text(encoding="utf-8"))
        repository = source_mod.DayMinuteRepository(
            start=source_mod.START,
            end=source_mod.END,
            cache_dir=source_mod.DEFAULT_MINUTE,
            seed_cache_dir=Path("cache/walkforward_ma5_15m"),
        )
        try:
            stream, filter_audit = source_mod._filter_stream(
                predictions, source_mod.SURGERY6, histories, None, top_n=10
            )
            trading_dates = [date.fromisoformat(str(item["trade_date"])) for item in stream]
            settings = source_mod._settings_from_reference(reference)
            config = source_mod._config(8)
            config = replace(
                config,
                market_regime=settings,
                paper_trading=replace(config.paper_trading, tp1_exit_pct=0.0),
            )
            exits = source_mod.WalkForwardExitSettings(hard_stop_atr_multiple=3.0)
            slow_regime = source_mod.FrozenSlowRegime(reference)
            fast_gate = A500MasterGate(
                a500_bars,
                ma20_slope_lookback=1,
                block_confirmation_days=2,
                ambiguous_exposure_scale=0.7,
                scale_ambiguous_enabled=True,
            )
            ma = source_mod.HybridTP1MA5(repository)
            variant = _variant()
            timeline = source_mod.MarketStyleTimeline(a500_bars, variant)
            runner = source_mod.StyleScaledReplay(
                config,
                histories,
                trading_dates,
                200_000.0,
                10,
                exit_settings=exits,
                frozen_predictions=stream,
                ma=ma,
                slow_regime=slow_regime,
                fast_gate=fast_gate,
                fast_mode=mode,
                style_timeline=timeline,
                variant=variant,
            )
            portfolio = source_mod.KeepSlowPortfolio(
                config,
                200_000.0,
                exits,
                tp1_touch_stop_r=source_mod.SURGERY6.tp1_touch_stop_r,
                tp1_stand_extra_r=source_mod.SURGERY6.tp1_stand_extra_r,
                regime_settings=settings,
                fast_mode=mode,
            )
            runner.portfolio = portfolio
            result = runner.run()
            result.update(
                method="current_q108_public_style_remove_a500_ma20_gate",
                variant=variant.__dict__,
                fast_mode=mode,
                filter_diagnostics=filter_audit,
                year_breakdown=source_mod._year_breakdown(result),
                style_audit=dict(runner.style_audit),
                slow_signal_audit=dict(runner.regime_signal_audit),
                slow_portfolio_audit=dict(portfolio.regime_audit),
                ma_trailing_summary=ma.summary(),
            )
        finally:
            repository.close()
    finally:
        os.chdir(previous)

    output_dir.mkdir(parents=True, exist_ok=True)
    result_path.write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return result


def _context_with_trend_source(
    base: tuple[Any, ...], trend_source: dict[str, Any]
) -> tuple[Any, ...]:
    market, dates, sources, weights, state, features, activity, old_peers = base
    updated_sources = dict(sources)
    updated_sources["trend"] = trend_source
    peers = old_peers.__class__(market, dates)
    peers.precompute(_pairs(updated_sources, dates))
    return market, dates, updated_sources, weights, state, features, activity, peers


def _below_ma20_trade_dates(source: dict[str, Any]) -> set[date]:
    output: set[date] = set()
    for item in source.get("daily_predictions") or ():
        gate = dict(item.get("fast_market_gate") or {})
        close = gate.get("close")
        ma20 = gate.get("ma20")
        if (
            item.get("signals")
            and close is not None
            and ma20 is not None
            and float(close) < float(ma20)
        ):
            output.add(date.fromisoformat(str(item["trade_date"])))
    return output


def _run(
    context: tuple[Any, ...],
    *,
    mode: str,
    capital: float,
    slippage: float,
    below_dates: set[date],
    include_replay: bool,
) -> dict[str, Any]:
    row = _run_modern(
        context,
        label=LABELS[mode],
        candidate=True,
        capital=capital,
        slippage=slippage,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
        include_replay=include_replay,
    )
    replay = row.pop("replay", None)
    output = {
        "mode": mode,
        "description": LABELS[mode],
        "capital": capital,
        "slippage_bps": slippage,
        "metrics": _compact(row["metrics"]),
    }
    if replay is not None:
        below_buys = [
            item
            for item in replay.get("transaction_details") or ()
            if item.get("side") == "BUY"
            and str(item.get("strategy") or "") == "trend"
            and date.fromisoformat(str(item["date"])) in below_dates
        ]
        output["audit"] = {
            "below_ma20_trade_dates": len(below_dates),
            "executed_trend_buys_on_below_ma20_dates": len(below_buys),
            "sample_buys": below_buys[:10],
        }
        output["year_breakdown"] = replay.get("year_breakdown", [])
    return output


def _source_summary(source: dict[str, Any]) -> dict[str, Any]:
    audit = dict(source.get("slow_signal_audit") or {})
    cutoff_violations = 0
    below_signal_count = 0
    below_days = set()
    for item in source.get("daily_predictions") or ():
        cutoff = date.fromisoformat(str(item["information_cutoff"]))
        trade_date = date.fromisoformat(str(item["trade_date"]))
        cutoff_violations += int(cutoff >= trade_date)
        gate = dict(item.get("fast_market_gate") or {})
        close = gate.get("close")
        ma20 = gate.get("ma20")
        if close is not None and ma20 is not None and float(close) < float(ma20):
            signals = list(item.get("signals") or ())
            if signals:
                below_days.add(trade_date)
                below_signal_count += len(signals)
    below_closed = [
        item
        for item in source.get("closed_trade_details") or ()
        if date.fromisoformat(str(item["entry_date"])) in below_days
    ]
    below_pnl = [float(item.get("realized_pnl") or 0.0) for item in below_closed]
    below_profit = sum(value for value in below_pnl if value > 0)
    below_loss = -sum(value for value in below_pnl if value < 0)
    return {
        "signals": sum(
            len(item.get("signals") or ())
            for item in source.get("daily_predictions") or ()
        ),
        "buys": sum(
            str(item.get("side") or "").upper() == "BUY"
            for item in source.get("transactions") or ()
        ),
        "old_fast_ma20_blocked": int(audit.get("old_fast_ma20_blocked") or 0),
        "enhanced_latched_blocked": int(audit.get("enhanced_latched_blocked") or 0),
        "below_ma20_signal_days": len(below_days),
        "below_ma20_signals": below_signal_count,
        "below_ma20_closed_trades": len(below_closed),
        "below_ma20_closed_win_rate_pct": round(
            (
                sum(value > 0 for value in below_pnl) / len(below_pnl) * 100
                if below_pnl
                else 0.0
            ),
            3,
        ),
        "below_ma20_closed_profit_factor": round(
            below_profit / below_loss if below_loss else 0.0, 4
        ),
        "below_ma20_closed_realized_pnl": round(sum(below_pnl), 2),
        "cutoff_violations": cutoff_violations,
    }


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = row["metrics"]
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _write_report(payload: dict[str, Any]) -> None:
    lines = [
        "# 取消A500低于MA20禁止趋势新仓：消融测试",
        "",
        f"生成时间：{payload['generated_at']}。生产策略未修改。",
        "",
        "只改变趋势回调的新仓快门。慢速系统性熊市、弱势门切现金、严格单策略路由、震荡108分、过热/追价保护、止损止盈、T+1、费用及滑点全部保留。A500的T日收盘状态仅影响下一交易日，没有未来数据。",
        "",
        "|资金/滑点|方案|收益|胜率|回撤|PF|训练|留出|重点期|平均仓位|",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in payload["results"]:
        metric = row["metrics"]
        lines.append(
            f"|{row['capital']/10000:g}万元/{row['slippage_bps']:g}bp|{row['description']}|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['train']['return_pct']:+.2f}%|{metric['holdout']['return_pct']:+.2f}%|"
            f"{metric['focus']['return_pct']:+.2f}%|{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 信号与时序审计", ""))
    for mode, summary in payload["source_summary"].items():
        lines.append(
            f"- {LABELS.get(mode, mode)}：信号{summary['signals']}个、源买入{summary['buys']}笔；"
            f"MA20下方新增信号{summary['below_ma20_signals']}个/{summary['below_ma20_signal_days']}日；"
            f"其中闭合交易{summary['below_ma20_closed_trades']}笔、"
            f"胜率{summary['below_ma20_closed_win_rate_pct']:.2f}%、"
            f"PF {summary['below_ma20_closed_profit_factor']:.3f}；"
            f"信息截止日违规{summary['cutoff_violations']}。"
        )
    lines.extend(("", "## 结论", "", payload["decision"], ""))
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    base_context = _modern_context()
    current_source = base_context[2]["trend"]
    sources = {mode: _build_source(mode, output_dir=EXPERIMENT / mode) for mode in MODES}
    contexts = {"current": base_context}
    contexts.update(
        {mode: _context_with_trend_source(base_context, source) for mode, source in sources.items()}
    )
    source_map = {"current": current_source, **sources}
    below_dates = {
        mode: _below_ma20_trade_dates(source) for mode, source in source_map.items()
    }
    results: list[dict[str, Any]] = []
    for capital, slippage in (
        (500_000.0, 0.0),
        (50_000.0, 0.0),
        (500_000.0, 10.0),
        (500_000.0, 20.0),
    ):
        for mode in ("current", "none", "confirmed_only"):
            row = _run(
                contexts[mode],
                mode=mode,
                capital=capital,
                slippage=slippage,
                below_dates=below_dates[mode],
                include_replay=(capital in {50_000.0, 500_000.0} and slippage == 0.0),
            )
            results.append(row)
            metric = row["metrics"]
            print(
                f"{capital/10000:g}万/{slippage:g}bp {LABELS[mode]}："
                f"{metric['total_return_pct']:+.2f}% 胜{metric['win_rate_pct']:.2f}% "
                f"DD{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )
    standard = [
        row for row in results if row["capital"] == 500_000.0 and row["slippage_bps"] == 0.0
    ]
    best = max(standard, key=_rank)
    current = next(row for row in standard if row["mode"] == "current")
    if best["mode"] != "current" and best["metrics"]["max_drawdown_pct"] < 12.0:
        decision = f"{best['description']}优于现行且回撤低于12%，保留为候选；本次未自动应用。"
    else:
        decision = (
            f"现行MA20快门仍为最优。取消后并未按收益＞胜率＞回撤＞PF的顺序胜出，"
            f"因此不修改看板。"
        )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {
            "start": base_context[1][0].isoformat(),
            "end": base_context[1][-1].isoformat(),
        },
        "source_summary": {mode: _source_summary(source) for mode, source in source_map.items()},
        "results": results,
        "standard_delta_vs_current": {
            row["mode"]: {
                "return_pct_points": round(
                    row["metrics"]["total_return_pct"] - current["metrics"]["total_return_pct"], 4
                ),
                "win_rate_pct_points": round(
                    row["metrics"]["win_rate_pct"] - current["metrics"]["win_rate_pct"], 4
                ),
                "drawdown_pct_points": round(
                    row["metrics"]["max_drawdown_pct"] - current["metrics"]["max_drawdown_pct"], 4
                ),
                "profit_factor": round(
                    row["metrics"]["profit_factor"] - current["metrics"]["profit_factor"], 4
                ),
            }
            for row in standard
        },
        "decision": decision,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(json.dumps({"standard": standard, "source_summary": payload["source_summary"], "decision": decision}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
