from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from attribute_old_market_losses_2013_2017 import load_old
from backtest_total_trend_exit_2018_2026 import (
    KEYS,
    load_inputs,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "targeted_environment_mismatch_guards.json"


@dataclass(frozen=True)
class Guard:
    name: str
    small_edge_min: float | None = None
    small_fallback: str = "cash"
    fast_overheat_return20: float | None = None
    fast_fallback: str = "trend"
    trend_range_return20_max: float | None = None
    trend_range_breadth_max: float | None = None
    trend_fallback: str = "cash"


def candidates() -> list[Guard]:
    output = [Guard("baseline")]
    for edge in (-5.0, -2.0, 0.0, 2.0):
        for fallback in ("cash", "trend", "range"):
            output.append(Guard(f"small_edge{edge:g}_to_{fallback}", small_edge_min=edge, small_fallback=fallback))
    for threshold in (10.0, 12.0, 15.0, 18.0, 20.0, 25.0):
        for fallback in ("cash", "trend", "crowd"):
            output.append(Guard(f"fast_hot{threshold:g}_to_{fallback}", fast_overheat_return20=threshold, fast_fallback=fallback))
    for threshold in (-4.0, -2.0, 0.0, 2.0):
        for fallback in ("cash", "small", "range"):
            output.append(Guard(f"trend_range_ret{threshold:g}_to_{fallback}", trend_range_return20_max=threshold, trend_fallback=fallback))
    for breadth in (0.25, 0.30, 0.35, 0.40):
        for fallback in ("cash", "small", "range"):
            output.append(Guard(f"trend_range_breadth{breadth:g}_to_{fallback}", trend_range_breadth_max=breadth, trend_fallback=fallback))
    # Only combine the conceptually independent failure guards.  Thresholds are
    # deliberately coarse so a lucky historical date cannot dictate the rule.
    for edge in (-2.0, 0.0):
        for hot in (15.0, 18.0, 20.0):
            output.append(Guard(f"small{edge:g}_cash__fast{hot:g}_trend", small_edge_min=edge, small_fallback="cash", fast_overheat_return20=hot, fast_fallback="trend"))
            for weak in (-2.0, 0.0):
                output.append(Guard(f"small{edge:g}_cash__fast{hot:g}_trend__trendret{weak:g}_cash", small_edge_min=edge, small_fallback="cash", fast_overheat_return20=hot, fast_fallback="trend", trend_range_return20_max=weak, trend_fallback="cash"))
    return output


def vector(strategy: str, source: np.ndarray) -> np.ndarray:
    result = np.zeros_like(source)
    if strategy != "cash":
        result[KEYS.index(strategy)] = float(source.sum()) or 1.0
    return result


def apply_guard(guard: Guard, weights: np.ndarray, state) -> tuple[np.ndarray, dict[str, int]]:
    output = np.array(weights, copy=True)
    counts = {"small": 0, "fast": 0, "trend": 0}
    for index in range(len(output)):
        active = np.flatnonzero(output[index] > 1e-9)
        if not len(active):
            continue
        route = KEYS[int(active[0])]
        cutoff = max(0, index - 1)
        if route == "small" and guard.small_edge_min is not None:
            edge = float(state.small_edge_pct[cutoff])
            if np.isfinite(edge) and edge < guard.small_edge_min:
                output[index] = vector(guard.small_fallback, output[index])
                counts["small"] += 1
                continue
        if route == "fast" and guard.fast_overheat_return20 is not None:
            ret20 = float(state.a500_return20[cutoff])
            if np.isfinite(ret20) and ret20 >= guard.fast_overheat_return20:
                output[index] = vector(guard.fast_fallback, output[index])
                counts["fast"] += 1
                continue
        if route == "trend" and bool(state.range_market[cutoff]):
            ret20 = float(state.a500_return20[cutoff])
            breadth = float(state.breadth[cutoff])
            weak_return = guard.trend_range_return20_max is not None and np.isfinite(ret20) and ret20 <= guard.trend_range_return20_max
            weak_breadth = guard.trend_range_breadth_max is not None and np.isfinite(breadth) and breadth <= guard.trend_range_breadth_max
            if weak_return or weak_breadth:
                fallback = guard.trend_fallback
                # Never route to small when the cross-section says small caps are
                # still losing; cash is the honest fallback in that case.
                if fallback == "small" and float(state.small_edge_pct[cutoff]) < 0:
                    fallback = "cash"
                output[index] = vector(fallback, output[index])
                counts["trend"] += 1
    return output, counts


def summary(replay):
    return {
        **{key: replay[key] for key in ("total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe", "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct")},
        "stability": stability_metrics(replay["equity_curve"]),
        "year_breakdown": replay["year_breakdown"],
    }


def main() -> int:
    old_market, old_dates_all, old_sources, old_state, _, old_weights_all = load_old()
    old_idx = np.asarray([i for i, value in enumerate(old_dates_all) if 2013 <= value.year <= 2017], dtype=int)
    old_dates = tuple(old_dates_all[i] for i in old_idx)
    modern_market, modern_dates, modern_sources, modern_weights = load_inputs()
    # load_inputs has already built the state internally; rebuild only the state
    # object used by the guards to keep the exact same date alignment.
    from backtest_total_trend_exit_2018_2026 import _build_state_timeline
    modern_state = _build_state_timeline(modern_dates, modern_sources, market=modern_market)
    results = []
    for number, guard in enumerate(candidates(), start=1):
        old_guarded, old_counts = apply_guard(guard, old_weights_all, old_state)
        modern_guarded, modern_counts = apply_guard(guard, modern_weights, modern_state)
        old_replay = run_variant(CURRENT_RULE, market=old_market, dates=old_dates, source_results=old_sources, weights=old_guarded[old_idx], max_positions=18)
        modern_replay = run_variant(CURRENT_RULE, market=modern_market, dates=modern_dates, source_results=modern_sources, weights=modern_guarded, max_positions=18)
        results.append({"name": guard.name, "guard": asdict(guard), "activations": {"old": old_counts, "modern": modern_counts}, "old_2013_2017": summary(old_replay), "modern_2018_2026": summary(modern_replay)})
        print(number, guard.name, "old", old_replay["total_return_pct"], old_replay["max_drawdown_pct"], "modern", modern_replay["total_return_pct"], modern_replay["max_drawdown_pct"], flush=True)
    OUTPUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "tested_count": len(results), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
