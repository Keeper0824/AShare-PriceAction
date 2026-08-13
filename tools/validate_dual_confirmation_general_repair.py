from __future__ import annotations

import json
from datetime import datetime
from itertools import product
from pathlib import Path

import numpy as np

from attribute_old_market_losses_2013_2017 import load_old
from backtest_total_trend_exit_2018_2026 import (
    KEYS,
    _build_state_timeline,
    load_inputs,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "dual_confirmation_general_repair.json"


def vector(strategy: str, source: np.ndarray) -> np.ndarray:
    result = np.zeros_like(source)
    if strategy != "cash":
        result[KEYS.index(strategy)] = float(source.sum()) or 1.0
    return result


def apply(weights: np.ndarray, state, fast_days: int, trend_days: int):
    """Apply two independent, T-1-only environment mismatch guards.

    The normal router remains authoritative.  Each guard resets whenever the
    normal route changes, so a temporary overlay can never leak into another
    child strategy.  Exiting an overlay takes one daily observation.
    """
    output = np.array(weights, copy=True)
    route_before: str | None = None
    active: str | None = None
    pending: str | None = None
    pending_days = 0
    counts = {"fast_cash": 0, "trend_small": 0}

    for index in range(len(output)):
        current = np.flatnonzero(weights[index] > 1e-9)
        route = KEYS[int(current[0])] if len(current) else "cash"
        if route != route_before:
            active = None
            pending = None
            pending_days = 0
            route_before = route

        cutoff = max(0, index - 1)
        ret20 = float(state.a500_return20[cutoff])
        breadth = float(state.breadth[cutoff])
        edge = float(state.small_edge_pct[cutoff])

        desired: str | None = None
        required = 1
        if route == "fast" and ret20 >= 9.0 and breadth >= 0.65 and edge <= -5.0:
            desired = "cash"
            required = fast_days
        elif (
            route == "trend"
            and bool(state.range_market[cutoff])
            and ret20 <= -2.0
            and breadth <= 0.40
            and edge >= 2.0
        ):
            desired = "small"
            required = trend_days

        if desired == active:
            pending = None
            pending_days = 0
        elif pending == desired:
            pending_days += 1
        else:
            pending = desired
            pending_days = 1

        if pending_days >= required:
            active = desired
            pending = None
            pending_days = 0

        if active is not None:
            output[index] = vector(active, output[index])
            if active == "cash":
                counts["fast_cash"] += 1
            else:
                counts["trend_small"] += 1
    return output, counts


def compact(replay):
    return {
        "total_return_pct": replay["total_return_pct"],
        "max_drawdown_pct": replay["max_drawdown_pct"],
        "realized_exit_win_rate_pct": replay["realized_exit_win_rate_pct"],
        "realized_profit_factor": replay["realized_profit_factor"],
        "year_breakdown": replay["year_breakdown"],
    }


def main() -> int:
    old_market, old_dates_all, old_sources, old_state, _, old_weights = load_old()
    old_idx = np.asarray([i for i, date in enumerate(old_dates_all) if 2013 <= date.year <= 2017], dtype=int)
    old_dates = tuple(old_dates_all[i] for i in old_idx)

    modern_market, modern_dates, modern_sources, modern_weights = load_inputs()
    modern_state = _build_state_timeline(modern_dates, modern_sources, market=modern_market)

    results = []
    for fast_days, trend_days in product((1, 2, 3), (1, 2, 3, 4)):
        old_guarded, old_counts = apply(old_weights, old_state, fast_days, trend_days)
        modern_guarded, modern_counts = apply(modern_weights, modern_state, fast_days, trend_days)
        old_replay = run_variant(
            CURRENT_RULE,
            market=old_market,
            dates=old_dates,
            source_results=old_sources,
            weights=old_guarded[old_idx],
            max_positions=18,
        )
        modern_replay = run_variant(
            CURRENT_RULE,
            market=modern_market,
            dates=modern_dates,
            source_results=modern_sources,
            weights=modern_guarded,
            max_positions=18,
        )
        item = {
            "fast_confirmation": fast_days,
            "trend_confirmation": trend_days,
            "old_counts": old_counts,
            "modern_counts": modern_counts,
            "old": compact(old_replay),
            "modern": compact(modern_replay),
        }
        results.append(item)
        print(
            fast_days,
            trend_days,
            old_replay["total_return_pct"],
            old_replay["max_drawdown_pct"],
            modern_replay["total_return_pct"],
            modern_replay["max_drawdown_pct"],
            flush=True,
        )

    OUTPUT.write_text(
        json.dumps(
            {"generated_at": datetime.now().isoformat(timespec="seconds"), "results": results},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
