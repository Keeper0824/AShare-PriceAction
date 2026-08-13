from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from backtest_total_trend_exit_2018_2026 import (
    ExitRule,
    StrategyEntryFilter,
    compact,
    load_inputs,
    run_variant,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "other_strategy_dynamic_entry_filter_validation_2018_2026.json"


def objective(item):
    return (
        float(item["total_return_pct"]),
        float(item["realized_exit_win_rate_pct"]),
        -float(item["max_drawdown_pct"]),
        float(item["realized_profit_factor"]),
    )


def rule(name, gate=None):
    return ExitRule(
        name,
        breakeven_r=1.12,
        max_chase_pct=3.0,
        hot_return5_pct=24.0,
        warm_chase_pct=1.5,
        warm_return5_pct=20.0,
        entry_filters=(() if gate is None else (gate,)),
    )


def main():
    market, dates, source, weights = load_inputs()
    rules = [rule("current")]
    rules += [
        rule(
            f"range_reward_{value:g}",
            StrategyEntryFilter("range", max_reward_consumed_pct=value),
        )
        for value in (2.5, 5, 7.5, 10, 15, 20, 25)
    ]
    rules += [
        rule(
            f"range_r_{value:g}",
            StrategyEntryFilter("range", max_chase_r=value),
        )
        for value in (0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5)
    ]
    rules += [
        rule(
            f"fast_r_{value:g}",
            StrategyEntryFilter("fast", max_chase_r=value),
        )
        for value in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.75, 1.0)
    ]
    rules += [
        rule(
            f"{strategy}_gapatr_{value:g}",
            StrategyEntryFilter(strategy, max_gap_atr=value, reference="prior_close"),
        )
        for strategy in ("small", "crowd")
        for value in (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0)
    ]
    rules += [
        rule(
            f"{strategy}_gap_{value:g}",
            StrategyEntryFilter(
                strategy, max_chase_pct=value, reference="prior_close"
            ),
        )
        for strategy, values in (
            ("small", (1, 2, 3, 4, 5, 6, 7, 8, 9)),
            ("crowd", (2, 3, 4, 5, 6, 7, 8, 9)),
        )
        for value in values
    ]
    results = []
    for index, item in enumerate(rules, 1):
        print(f"[{index}/{len(rules)}] {item.name}", flush=True)
        results.append(
            run_variant(
                item,
                market=market,
                dates=dates,
                source_results=source,
                weights=weights,
            )
        )
    ranked = sorted(results, key=objective, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(dates[0]), "end": str(dates[-1])},
        "tested_count": len(results),
        "current": compact(results[0]),
        "top30": [compact(item) for item in ranked[:30]],
        "all": [compact(item) for item in ranked],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"current": payload["current"], "best": payload["top30"][0]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
