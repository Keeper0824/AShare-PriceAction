from __future__ import annotations

import itertools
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
OUTPUT = ROOT / "reports" / "other_strategy_entry_filter_optimization_2018_2026.json"


def objective(item):
    return (
        float(item["total_return_pct"]),
        float(item["realized_exit_win_rate_pct"]),
        -float(item["max_drawdown_pct"]),
        float(item["realized_profit_factor"]),
    )


def base_rule(name: str, filters=()):
    return ExitRule(
        name,
        breakeven_r=1.12,
        max_chase_pct=3.0,
        hot_return5_pct=24.0,
        warm_chase_pct=1.5,
        warm_return5_pct=20.0,
        entry_filters=tuple(filters),
    )


def evaluate(rules, market, dates, source, weights):
    output = []
    for index, rule in enumerate(rules, 1):
        print(f"[{index}/{len(rules)}] {rule.name}", flush=True)
        output.append(
            run_variant(
                rule,
                market=market,
                dates=dates,
                source_results=source,
                weights=weights,
            )
        )
    return output


def grid_rules():
    rules = [base_rule("current_415")]
    specs = {
        # 横盘低吸：热度门较低，计划价追价限制较严。
        "range": {
            "hot": (None, 8, 10, 12, 15, 18, 20),
            "chase": (None, 0.5, 1, 1.5, 2, 2.5, 3),
            "reference": "planned",
        },
        # 快速突破：保留强势，只限制极端热度和过大越价。
        "fast": {
            "hot": (None, 20, 25, 30, 35, 40, 50),
            "chase": (None, 2, 3, 4, 5, 6, 8),
            "reference": "planned",
        },
        # 周频组合没有计划触发价，以前收盘为隔夜追价参考。
        "small": {
            "hot": (None, 0, 2, 5, 8),
            "chase": (None, 0, 1, 2, 3, 4, 5),
            "reference": "prior_close",
        },
        # 抱团策略本来买强，只测试非常高的热度与高开保护。
        "crowd": {
            "hot": (None, 20, 30, 40, 50, 60),
            "chase": (None, 2, 3, 4, 5, 6, 8, 10),
            "reference": "prior_close",
        },
    }
    for strategy, spec in specs.items():
        for hot in spec["hot"]:
            for chase in spec["chase"]:
                if hot is None and chase is None:
                    continue
                gate = StrategyEntryFilter(
                    strategy,
                    hot_return5_pct=hot,
                    max_chase_pct=chase,
                    reference=spec["reference"],
                )
                rules.append(
                    base_rule(
                        f"{strategy}_h{hot if hot is not None else 'x'}_c{chase if chase is not None else 'x'}",
                        (gate,),
                    )
                )
    return rules


def main():
    market, dates, source, weights = load_inputs()
    first = evaluate(grid_rules(), market, dates, source, weights)
    current = first[0]
    best_by_strategy = {}
    for strategy in ("range", "fast", "small", "crowd"):
        candidates = [
            item
            for item in first[1:]
            if item["rule"]["entry_filters"][0]["strategy"] == strategy
        ]
        active = [
            item
            for item in candidates
            if sum(item["strategy_entry_skips"][strategy].values()) > 0
        ]
        best_by_strategy[strategy] = max(active or candidates, key=objective)

    combination_rules = []
    strategies = ("range", "fast", "small", "crowd")
    for mask in itertools.product((False, True), repeat=len(strategies)):
        selected = []
        labels = []
        for enabled, strategy in zip(mask, strategies):
            if not enabled:
                continue
            params = best_by_strategy[strategy]["rule"]["entry_filters"][0]
            selected.append(
                StrategyEntryFilter(
                    strategy,
                    hot_return5_pct=params["hot_return5_pct"],
                    max_chase_pct=params["max_chase_pct"],
                    reference=params["reference"],
                )
            )
            labels.append(strategy)
        combination_rules.append(
            base_rule("combo_" + ("_".join(labels) if labels else "none"), selected)
        )
    combinations = evaluate(combination_rules, market, dates, source, weights)
    all_results = first + combinations
    ranked = sorted(all_results, key=objective, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(dates[0]), "end": str(dates[-1])},
        "tested_count": len(all_results),
        "current": compact(current),
        "best_by_strategy": {
            key: compact(value) for key, value in best_by_strategy.items()
        },
        "best_combination": compact(max(combinations, key=objective)),
        "top30": [compact(item) for item in ranked[:30]],
        "all": [compact(item) for item in ranked],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "current": payload["current"],
                "best_by_strategy": payload["best_by_strategy"],
                "best_combination": payload["best_combination"],
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
