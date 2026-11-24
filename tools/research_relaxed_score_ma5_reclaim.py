from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for path in (ROOT, ROOT / "tools", ROOT / ".deps", RESTORE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from ablate_strict_score_2026 import _load_all_histories  # noqa: E402
from ablate_surgery6_bull_sideways_position_2018_2026 import (  # noqa: E402
    DEFAULT_A500,
    DEFAULT_DAILY,
    DEFAULT_MINUTE,
    DEFAULT_UNFILTERED,
    OLD_RESULT,
    START,
    END,
    DayMinuteRepository,
    Variant,
    load_a500_bars,
    run_variant as run_source_variant,
)
from research_ma5_reclaim_reentry import (  # noqa: E402
    CURRENT_CASE,
    _compact,
    build_entry_gate,
)
from stress_price_action_priority_candidate import _modern_context, _run_modern  # noqa: E402


SOURCE_ROOT = ROOT / "reports" / "experiments" / "ma5_reclaim_relaxed_score_source"
OUTPUT = ROOT / "reports" / "ma5_reclaim_relaxed_score_total.json"
REPORT = ROOT / "docs" / "评分放宽与MA5站回回补联合测试_2026-08-25.md"
THRESHOLDS = (103, 105, 106, 107)


def _source_variant(threshold: int) -> Variant:
    return Variant(
        f"strong3_q{threshold}_s100",
        f"强牛3日确认；震荡原始分≥{threshold}且100%仓位",
        "strong",
        3,
        1.0,
        1.0,
        threshold,
    )


def _load_or_build_sources() -> dict[int, dict[str, Any]]:
    previous = Path.cwd()
    os.chdir(RESTORE)
    try:
        histories = _load_all_histories(DEFAULT_DAILY)
        a500_bars = load_a500_bars(DEFAULT_A500, refresh=False)
        predictions = list(
            json.loads(DEFAULT_UNFILTERED.read_text(encoding="utf-8"))["daily_predictions"]
        )
        reference = json.loads(OLD_RESULT.read_text(encoding="utf-8"))
        repository = DayMinuteRepository(
            start=START,
            end=END,
            cache_dir=DEFAULT_MINUTE,
            seed_cache_dir=Path("cache/walkforward_ma5_15m"),
        )
        output: dict[int, dict[str, Any]] = {}
        try:
            for threshold in THRESHOLDS:
                variant = _source_variant(threshold)
                output_dir = SOURCE_ROOT / variant.key
                result_path = output_dir / "result.json"
                if result_path.exists():
                    print(f"复用评分源：震荡≥{threshold}", flush=True)
                    result = json.loads(result_path.read_text(encoding="utf-8"))
                else:
                    print(f"重建评分源：震荡≥{threshold}", flush=True)
                    result = run_source_variant(
                        variant,
                        predictions=predictions,
                        histories=histories,
                        repository=repository,
                        a500_bars=a500_bars,
                        reference=reference,
                        initial_cash=200_000.0,
                        max_positions=8,
                        output_dir=output_dir,
                    )
                output[threshold] = result
        finally:
            repository.close()
        return output
    finally:
        os.chdir(previous)


def _run_total(
    base_context: tuple[Any, ...],
    trend_source: dict[str, Any],
    *,
    threshold: int,
    capital: float,
    entry_mode: str,
    window: int,
) -> dict[str, Any]:
    market, dates, sources, weights, state, features, activity, peers = base_context
    updated_sources = dict(sources)
    updated_sources["trend"] = trend_source
    context = (market, dates, updated_sources, weights, state, features, activity, peers)
    if entry_mode == "none":
        label = f"评分{threshold}，不加MA5"
        gate = None
        target = ()
    else:
        lookback = {"recent3": 3, "above": 0}[entry_mode]
        label = (
            f"评分{threshold}＋"
            f"{'近3日上穿' if entry_mode == 'recent3' else 'MA5上方'}＋{window}日站回"
        )
        gate = build_entry_gate(market, ("trend",), lookback)
        target = ("trend",)
    row = _run_modern(
        context,
        label=label,
        candidate=True,
        capital=capital,
        slippage=0.0,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
        ma_scale_strategies=target,
        ma_scale_fast_period=5,
        ma_scale_slow_period=10,
        ma_scale_reentry=False,
        ma_scale_fast_full_exit=bool(target),
        ma_fast_reentry_window_days=window if target else 0,
        ma_fast_reentry_max_chase_pct=1.5 if target else None,
        extra_entry_gate=gate,
        include_replay=True,
    )
    replay = row.pop("replay")
    return {
        "key": f"q{threshold}_{entry_mode}_x{window}",
        "description": label,
        "threshold": threshold,
        "entry_mode": entry_mode,
        "window": window,
        "capital": capital,
        "metrics": _compact(row["metrics"]),
        "ma_stats": replay.get("ma_scale_stats", {}),
        "source_trend_buys": sum(
            str(item.get("side") or "").upper() == "BUY"
            for item in trend_source.get("transactions") or ()
        ),
        "source_trend_signals": sum(
            len(item.get("signals") or ())
            for item in trend_source.get("daily_predictions") or ()
        ),
    }


def _baseline(context: tuple[Any, ...], capital: float) -> dict[str, Any]:
    row = _run_modern(
        context,
        label="现行评分108",
        candidate=True,
        capital=capital,
        slippage=0.0,
        candidate_case=CURRENT_CASE,
        trend_profit_trail_activate_pct=25.0,
        trend_profit_trail_giveback_pct=15.0,
    )
    return {"capital": capital, "metrics": _compact(row["metrics"])}


def _rank(row: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = row["metrics"]
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


def _write_report(payload: dict[str, Any]) -> None:
    base = payload["baseline_500k"]["metrics"]
    lines = [
        "# 震荡期评分放宽＋MA5站回回补联合测试",
        "",
        f"生成时间：{payload['generated_at']}。生产策略未覆盖。",
        "",
        "本测试从上游未过滤时点候选重新生成趋势回调订单，不是对已筛结果改标签。只把正常震荡期的原始分门槛由108放宽到107/106/105/103；强牛门槛、三态路由、硬止损、T+1、费用、滑点、现有过热/追价保护均不变。",
        "",
        f"现行50万元基线：收益{base['total_return_pct']:+.2f}%，胜率{base['win_rate_pct']:.2f}%，回撤{base['max_drawdown_pct']:.3f}%，PF {base['profit_factor']:.3f}。",
        "",
        "|方案|趋势源买入|趋势源信号|收益|胜率|回撤|PF|留出|重点期|平均仓位|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in sorted(payload["results_500k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['description']}|{row['source_trend_buys']}|{row['source_trend_signals']}|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.3f}%|{metric['profit_factor']:.3f}|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['average_exposure_pct']:.2f}%|"
        )
    lines.extend(("", "## 5万元优胜复核", "", "|方案|收益|胜率|回撤|PF|重点期|", "|---|---:|---:|---:|---:|---:|"))
    for row in sorted(payload["finalists_50k"], key=_rank, reverse=True):
        metric = row["metrics"]
        lines.append(
            f"|{row['description']}|{metric['total_return_pct']:+.2f}%|"
            f"{metric['win_rate_pct']:.2f}%|{metric['max_drawdown_pct']:.3f}%|"
            f"{metric['profit_factor']:.3f}|{metric['focus']['return_pct']:+.2f}%|"
        )
    lines.extend(("", "## 结论", "", payload["decision"], ""))
    REPORT.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    score_sources = _load_or_build_sources()
    context = _modern_context()
    baseline_500 = _baseline(context, 500_000.0)
    baseline_50 = _baseline(context, 50_000.0)
    cases = (("none", 0), ("recent3", 3), ("recent3", 10), ("above", 3), ("above", 10))
    rows: list[dict[str, Any]] = []
    for threshold in THRESHOLDS:
        for entry_mode, window in cases:
            row = _run_total(
                context,
                score_sources[threshold],
                threshold=threshold,
                capital=500_000.0,
                entry_mode=entry_mode,
                window=window,
            )
            rows.append(row)
            metric = row["metrics"]
            print(
                f"{row['description']}：{metric['total_return_pct']:+.2f}% "
                f"DD{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )
    eligible = [row for row in rows if row["metrics"]["max_drawdown_pct"] < 12.0]
    finalists = sorted(eligible or rows, key=_rank, reverse=True)[:4]
    rows_50 = [
        _run_total(
            context,
            score_sources[int(row["threshold"])],
            threshold=int(row["threshold"]),
            capital=50_000.0,
            entry_mode=str(row["entry_mode"]),
            window=int(row["window"]),
        )
        for row in finalists
    ]
    best = max(rows, key=_rank)
    best_metric = best["metrics"]
    if (
        best_metric["total_return_pct"] > baseline_500["metrics"]["total_return_pct"]
        and best_metric["max_drawdown_pct"] < 12.0
    ):
        decision = f"候选优于现行：{best['description']}；仅保留为候选，尚未应用。"
    else:
        decision = f"最优为{best['description']}，但未同时超过现行收益并守住12%回撤，不应用。"
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": context[1][0].isoformat(), "end": context[1][-1].isoformat()},
        "baseline_500k": baseline_500,
        "baseline_50k": baseline_50,
        "results_500k": rows,
        "finalists_50k": rows_50,
        "decision": decision,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(json.dumps({"best": best, "decision": decision}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
