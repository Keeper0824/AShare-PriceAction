from __future__ import annotations

import json
from datetime import date, datetime
from itertools import product
from pathlib import Path

import numpy as np

from backtest_total_trend_exit_2018_2026 import _build_state_timeline, load_inputs, run_variant
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics
from optimize_recent_priority_route_overlays import Candidate, apply, recent_trade_metrics, summary
from validate_dual_confirmation_general_repair import apply as apply_general_guards


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "recent_fast_fade_neighborhood_validation.json"
RECENT_START = date(2024, 10, 10)
HOLDOUT_START = date(2025, 10, 1)


def main() -> int:
    market, dates, sources, original = load_inputs()
    state = _build_state_timeline(dates, sources, market=market)
    base, _ = apply_general_guards(original, state, 2, 1)
    recent_idx = np.asarray([i for i, value in enumerate(dates) if value >= RECENT_START], dtype=int)
    recent_dates = tuple(dates[i] for i in recent_idx)
    results = []
    values = list(product((3.0, 4.0, 5.0, 6.0, 7.0), (0.40, 0.45, 0.50, 0.55), (-3.0, -4.0, -5.0), (1, 2)))
    for number, (ret20, breadth, edge, confirmation) in enumerate(values, 1):
        candidate = Candidate(
            f"r{ret20:g}_b{breadth:g}_e{edge:g}_c{confirmation}",
            "fast_fade",
            ret20,
            breadth,
            edge,
            confirmation,
            "cash",
        )
        weights, activation = apply(candidate, base, state)
        full = run_variant(CURRENT_RULE, market=market, dates=dates, source_results=sources, weights=weights, max_positions=18)
        recent = run_variant(CURRENT_RULE, market=market, dates=recent_dates, source_results=sources, weights=weights[recent_idx], max_positions=18)
        results.append(
            {
                "candidate": candidate.__dict__,
                "activation": activation,
                "full": summary(full),
                "recent_continuous": stability_metrics(full["equity_curve"], start=RECENT_START),
                "recent_trades": recent_trade_metrics(full, RECENT_START),
                "development": stability_metrics(full["equity_curve"], start=RECENT_START, end=date(2025, 9, 30)),
                "holdout": stability_metrics(full["equity_curve"], start=HOLDOUT_START),
                "recent_from_cash": summary(recent),
            }
        )
        if number % 20 == 0:
            print(number, results[-1]["full"]["total_return_pct"], results[-1]["recent_continuous"]["return_pct"], flush=True)
    OUTPUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "tested_count": len(results), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
