from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import numpy as np

from backtest_total_trend_exit_2018_2026 import ExitRule, _build_state_timeline, load_inputs, run_variant
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics
from optimize_recent_priority_route_overlays import Candidate, apply, recent_trade_metrics, summary
from validate_dual_confirmation_general_repair import apply as apply_general_guards


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "final_recent_priority_validation.json"
RECENT_START = date(2024, 10, 10)


def evaluate(label, rule, market, dates, sources, weights):
    recent_idx = np.asarray([i for i, value in enumerate(dates) if value >= RECENT_START], dtype=int)
    recent_dates = tuple(dates[i] for i in recent_idx)
    full = run_variant(rule, market=market, dates=dates, source_results=sources, weights=weights, max_positions=18)
    recent = run_variant(rule, market=market, dates=recent_dates, source_results=sources, weights=weights[recent_idx], max_positions=18)
    return {
        "label": label,
        "rule": asdict(rule),
        "full": summary(full),
        "full_years": full["year_breakdown"],
        "recent_continuous": stability_metrics(full["equity_curve"], start=RECENT_START),
        "recent_trades": recent_trade_metrics(full, RECENT_START),
        "recent_development": stability_metrics(full["equity_curve"], start=RECENT_START, end=date(2025, 9, 30)),
        "recent_holdout": stability_metrics(full["equity_curve"], start=date(2025, 10, 1)),
        "recent_from_cash": {
            **summary(recent),
            "year_breakdown": recent["year_breakdown"],
        },
    }


def main() -> int:
    market, dates, sources, original = load_inputs()
    state = _build_state_timeline(dates, sources, market=market)
    guarded, guard_counts = apply_general_guards(original, state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    final_weights, fade_counts = apply(fade, guarded, state)
    final_rule = ExitRule(
        "final_recent_priority",
        breakeven_r=1.12,
        max_chase_pct=3.0,
        hot_return5_pct=24.0,
        warm_chase_pct=2.0,
        warm_return5_pct=20.0,
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
        "recent_start": RECENT_START.isoformat(),
        "guard_counts": guard_counts,
        "fast_fade_counts": fade_counts,
        "comparisons": [
            evaluate("original_before_two_guards", CURRENT_RULE, market, dates, sources, original),
            evaluate("two_guard_baseline", CURRENT_RULE, market, dates, sources, guarded),
            evaluate("final_three_guards_and_trade_tuning", final_rule, market, dates, sources, final_weights),
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
