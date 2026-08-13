from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import product
from pathlib import Path

import numpy as np

from attribute_old_market_losses_2013_2017 import load_old
from backtest_total_trend_exit_2018_2026 import KEYS, _build_state_timeline, load_inputs, run_variant
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "fast_exhaustion_confirmed_guard_validation.json"


@dataclass(frozen=True)
class Guard:
    name: str
    return20_min: float
    breadth_min: float
    small_edge_max: float
    enter_days: int
    exit_days: int


def guards() -> list[Guard]:
    values = []
    # Focused neighbourhood after the coarse pass.  Keep one dimension around
    # each side of the candidate and verify 1/2/3-day confirmation.
    for ret20, breadth, edge, enter, exit_ in product(
        (9.0, 10.0, 11.0),
        (0.65, 0.70),
        (-5.0, -6.0),
        (1, 2, 3),
        (1,),
    ):
        values.append(Guard(f"r{ret20:g}_b{breadth:g}_e{edge:g}_in{enter}_out{exit_}", ret20, breadth, edge, enter, exit_))
    return values


def apply(guard: Guard, weights: np.ndarray, state) -> tuple[np.ndarray, dict]:
    output = np.array(weights, copy=True)
    active = False
    pending = None
    pending_days = 0
    active_days = 0
    episodes = 0
    years: dict[int, int] = {}
    for index in range(len(output)):
        cutoff = max(0, index - 1)
        current = np.flatnonzero(weights[index] > 1e-9)
        route = KEYS[int(current[0])] if len(current) else "cash"
        raw = bool(
            route == "fast"
            and float(state.a500_return20[cutoff]) >= guard.return20_min
            and float(state.breadth[cutoff]) >= guard.breadth_min
            and float(state.small_edge_pct[cutoff]) <= guard.small_edge_max
        )
        required = guard.enter_days if raw else guard.exit_days
        if raw == active:
            pending = None
            pending_days = 0
        elif pending == raw:
            pending_days += 1
        else:
            pending = raw
            pending_days = 1
        if pending_days >= required:
            active = raw
            pending = None
            pending_days = 0
            if active:
                episodes += 1
        # The guard never spills into another strategy.  It protects only the
        # fast route and resets once the normal router leaves fast.
        if route != "fast":
            active = False
            pending = None
            pending_days = 0
        elif active:
            output[index] = 0.0
            active_days += 1
            year = state.dates[index].year
            years[year] = years.get(year, 0) + 1
    return output, {"active_days": active_days, "episodes": episodes, "days_by_year": years}


def compact(replay):
    return {
        **{key: replay[key] for key in ("total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe", "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct")},
        "stability": stability_metrics(replay["equity_curve"]),
        "year_breakdown": replay["year_breakdown"],
    }


def main() -> int:
    old_market, old_dates_all, old_sources, old_state, _, old_weights = load_old()
    old_idx = np.asarray([i for i, value in enumerate(old_dates_all) if 2013 <= value.year <= 2017], dtype=int)
    old_dates = tuple(old_dates_all[i] for i in old_idx)
    modern_market, modern_dates, modern_sources, modern_weights = load_inputs()
    modern_state = _build_state_timeline(modern_dates, modern_sources, market=modern_market)
    results = []
    for number, guard in enumerate(guards(), start=1):
        old_guarded, old_activation = apply(guard, old_weights, old_state)
        modern_guarded, modern_activation = apply(guard, modern_weights, modern_state)
        old_replay = run_variant(CURRENT_RULE, market=old_market, dates=old_dates, source_results=old_sources, weights=old_guarded[old_idx], max_positions=18)
        modern_replay = run_variant(CURRENT_RULE, market=modern_market, dates=modern_dates, source_results=modern_sources, weights=modern_guarded, max_positions=18)
        results.append({"name": guard.name, "guard": asdict(guard), "activation": {"old": old_activation, "modern": modern_activation}, "old": compact(old_replay), "modern": compact(modern_replay)})
        if number % 20 == 0:
            print(number, guard.name, old_replay["total_return_pct"], modern_replay["total_return_pct"], flush=True)
    OUTPUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "tested_count": len(results), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
