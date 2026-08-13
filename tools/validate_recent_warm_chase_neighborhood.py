from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import numpy as np

from backtest_total_trend_exit_2018_2026 import ExitRule, _build_state_timeline, load_inputs, run_variant
from optimize_portfolio_stability_2018_2026 import stability_metrics
from optimize_recent_priority_route_overlays import Candidate, apply, recent_trade_metrics, summary
from validate_dual_confirmation_general_repair import apply as apply_general_guards


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "recent_warm_chase_neighborhood_validation.json"
RECENT_START = date(2024, 10, 10)


def main() -> int:
    market, dates, sources, original = load_inputs()
    state = _build_state_timeline(dates, sources, market=market)
    guarded, _ = apply_general_guards(original, state, 2, 1)
    fade = Candidate("selected_fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    weights, _ = apply(fade, guarded, state)
    recent_idx = np.asarray([i for i, value in enumerate(dates) if value >= RECENT_START], dtype=int)
    recent_dates = tuple(dates[i] for i in recent_idx)
    results = []
    for chase in (1.5, 1.65, 1.8, 1.9, 2.0, 2.1, 2.2, 2.35, 2.5):
        rule = ExitRule(
            f"warm_chase_{chase:g}",
            breakeven_r=1.12,
            max_chase_pct=3.0,
            hot_return5_pct=24.0,
            warm_chase_pct=chase,
            warm_return5_pct=20.0,
        )
        full = run_variant(rule, market=market, dates=dates, source_results=sources, weights=weights, max_positions=18)
        recent = run_variant(rule, market=market, dates=recent_dates, source_results=sources, weights=weights[recent_idx], max_positions=18)
        results.append(
            {
                "rule": asdict(rule),
                "full": summary(full),
                "recent_continuous": stability_metrics(full["equity_curve"], start=RECENT_START),
                "recent_trades": recent_trade_metrics(full, RECENT_START),
                "development": stability_metrics(full["equity_curve"], start=RECENT_START, end=date(2025, 9, 30)),
                "holdout": stability_metrics(full["equity_curve"], start=date(2025, 10, 1)),
                "recent_from_cash": summary(recent),
            }
        )
        print(chase, results[-1]["full"], results[-1]["recent_continuous"]["return_pct"], flush=True)
    OUTPUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
