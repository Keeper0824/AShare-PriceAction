from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from backtest_total_trend_exit_2018_2026 import (
    ExitRule,
    compact,
    load_inputs,
    run_variant,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "trend_exit_three_route_optimization_2018_2026.json"


def score(result: dict[str, Any]) -> tuple[float, float, float, float]:
    # 用户冻结的比较顺序：收益率 > 胜率 > 回撤 > PF。
    return (
        float(result["total_return_pct"]),
        float(result["realized_exit_win_rate_pct"]),
        -float(result["max_drawdown_pct"]),
        float(result["realized_profit_factor"]),
    )


def unique(rules: list[ExitRule]) -> list[ExitRule]:
    seen: set[tuple[Any, ...]] = set()
    output: list[ExitRule] = []
    for rule in rules:
        key = (
            rule.breakeven_r,
            rule.turnover_threshold,
            rule.turnover_filter,
            rule.turnover_confirmation_days,
            rule.turnover_min_gain_pct,
        )
        if key not in seen:
            seen.add(key)
            output.append(rule)
    return output


def evaluate(
    rules: list[ExitRule],
    *,
    market: Any,
    dates: tuple,
    source_results: dict[str, dict[str, Any]],
    weights: Any,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for index, rule in enumerate(unique(rules), 1):
        print(f"[{index}/{len(unique(rules))}] {rule.name}", flush=True)
        results.append(
            run_variant(
                rule,
                market=market,
                dates=dates,
                source_results=source_results,
                weights=weights,
            )
        )
    return results


def main() -> int:
    market, dates, source_results, weights = load_inputs()

    # 第一阶段：分别在原保本路线和高换手路线附近做宽网格。
    breakeven_rules = [
        ExitRule(f"be_{value:g}R", breakeven_r=value)
        for value in (0.75, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5, 1.75, 2.0, 2.5)
    ]
    turnover_rules = [
        ExitRule(
            f"turn_{threshold:g}_{filter_name}_c{confirm}_g{gain if gain is not None else 'any'}",
            turnover_threshold=threshold,
            turnover_filter=filter_name,
            turnover_confirmation_days=confirm,
            turnover_min_gain_pct=gain,
        )
        for threshold in (27.5, 30.0, 32.5, 35.0, 37.5, 40.0)
        for filter_name in (
            "plain",
            "close_down",
            "weak_close",
            "below_ma5",
            "down_and_below_ma5",
        )
        for confirm, gain in ((1, None), (1, 0.0), (2, None))
    ]
    stage1 = evaluate(
        breakeven_rules + turnover_rules,
        market=market,
        dates=dates,
        source_results=source_results,
        weights=weights,
    )
    best_be = sorted(
        (item for item in stage1 if item["rule"]["breakeven_r"] is not None),
        key=score,
        reverse=True,
    )[:4]
    best_turn = sorted(
        (item for item in stage1 if item["rule"]["turnover_threshold"] is not None),
        key=score,
        reverse=True,
    )[:8]

    # 第二阶段：只组合第一阶段相对稳定的邻域，避免无边界穷举。
    combo_rules: list[ExitRule] = []
    for be in best_be:
        for turn in best_turn:
            turn_rule = turn["rule"]
            combo_rules.append(
                ExitRule(
                    (
                        f"combo_be{float(be['rule']['breakeven_r']):g}_"
                        f"turn{float(turn_rule['turnover_threshold']):g}_"
                        f"{turn_rule['turnover_filter']}_"
                        f"c{int(turn_rule['turnover_confirmation_days'])}_"
                        f"g{turn_rule['turnover_min_gain_pct']}"
                    ),
                    breakeven_r=float(be["rule"]["breakeven_r"]),
                    turnover_threshold=float(turn_rule["turnover_threshold"]),
                    turnover_filter=str(turn_rule["turnover_filter"]),
                    turnover_confirmation_days=int(
                        turn_rule["turnover_confirmation_days"]
                    ),
                    turnover_min_gain_pct=turn_rule["turnover_min_gain_pct"],
                )
            )
    stage2 = evaluate(
        combo_rules,
        market=market,
        dates=dates,
        source_results=source_results,
        weights=weights,
    )
    all_results = stage1 + stage2
    ranked = sorted(all_results, key=score, reverse=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": str(dates[0]), "end": str(dates[-1])},
        "objective_priority": [
            "total_return_pct",
            "realized_exit_win_rate_pct",
            "max_drawdown_pct",
            "realized_profit_factor",
        ],
        "tested_count": len(all_results),
        "best": compact(ranked[0]),
        "top20": [compact(item) for item in ranked[:20]],
        "breakeven_top10": [
            compact(item)
            for item in sorted(
                (item for item in all_results if item["rule"]["breakeven_r"] is not None and item["rule"]["turnover_threshold"] is None),
                key=score,
                reverse=True,
            )[:10]
        ],
        "turnover_top10": [
            compact(item)
            for item in sorted(
                (item for item in all_results if item["rule"]["breakeven_r"] is None and item["rule"]["turnover_threshold"] is not None),
                key=score,
                reverse=True,
            )[:10]
        ],
        "combo_top10": [
            compact(item)
            for item in sorted(
                (item for item in all_results if item["rule"]["breakeven_r"] is not None and item["rule"]["turnover_threshold"] is not None),
                key=score,
                reverse=True,
            )[:10]
        ],
    }
    OUTPUT.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(payload["best"], ensure_ascii=False, indent=2), flush=True)
    print(f"saved: {OUTPUT}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
