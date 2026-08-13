from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime
from itertools import product
from pathlib import Path

import numpy as np

from backtest_total_trend_exit_2018_2026 import ExitRule, _build_state_timeline, load_inputs, run_variant
from optimize_portfolio_stability_2018_2026 import stability_metrics
from optimize_recent_priority_route_overlays import Candidate, apply, recent_trade_metrics, summary
from validate_dual_confirmation_general_repair import apply as apply_general_guards


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "recent_priority_trade_rule_search.json"
RECENT_START = date(2024, 10, 10)
HOLDOUT_START = date(2025, 10, 1)


def rules() -> list[ExitRule]:
    output = []
    for breakeven, hot, warm, chase in product(
        (1.08, 1.12, 1.16),
        (22.0, 24.0, 26.0),
        (15.0, 20.0),
        (1.0, 1.5, 2.0),
    ):
        output.append(
            ExitRule(
                f"be{breakeven:g}_hot{hot:g}_warm{warm:g}_chase{chase:g}",
                breakeven_r=breakeven,
                max_chase_pct=3.0,
                hot_return5_pct=hot,
                warm_chase_pct=chase,
                warm_return5_pct=warm,
            )
        )
    return output


def main() -> int:
    market, dates, sources, original = load_inputs()
    state = _build_state_timeline(dates, sources, market=market)
    guarded, _ = apply_general_guards(original, state, 2, 1)
    fade = Candidate("selected_fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    weights, activation = apply(fade, guarded, state)
    recent_idx = np.asarray([i for i, value in enumerate(dates) if value >= RECENT_START], dtype=int)
    recent_dates = tuple(dates[i] for i in recent_idx)
    results = []
    all_rules = rules()
    for number, rule in enumerate(all_rules, 1):
        full = run_variant(rule, market=market, dates=dates, source_results=sources, weights=weights, max_positions=18)
        recent = run_variant(rule, market=market, dates=recent_dates, source_results=sources, weights=weights[recent_idx], max_positions=18)
        results.append(
            {
                "rule": asdict(rule),
                "full": summary(full),
                "recent_continuous": stability_metrics(full["equity_curve"], start=RECENT_START),
                "recent_trades": recent_trade_metrics(full, RECENT_START),
                "development": stability_metrics(full["equity_curve"], start=RECENT_START, end=date(2025, 9, 30)),
                "holdout": stability_metrics(full["equity_curve"], start=HOLDOUT_START),
                "recent_from_cash": summary(recent),
            }
        )
        if number % 10 == 0:
            item = results[-1]
            print(number, item["full"]["total_return_pct"], item["recent_continuous"]["return_pct"], flush=True)
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "fast_fade_activation": activation,
                "tested_count": len(results),
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
