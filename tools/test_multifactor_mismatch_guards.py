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
OUTPUT = ROOT / "reports" / "multifactor_mismatch_guard_validation.json"


@dataclass(frozen=True)
class MultiGuard:
    name: str
    family: str
    ret20: float | None = None
    breadth: float | None = None
    small_edge: float | None = None
    fallback: str = "cash"


def candidates() -> list[MultiGuard]:
    values = [MultiGuard("baseline", "none")]
    # Strong-bull acceleration that is simultaneously very extended, broad and
    # hostile to small caps: a generic late-acceleration mismatch signature.
    for ret20, breadth, edge in product((8.0, 10.0, 12.0, 15.0), (0.70, 0.75, 0.80), (0.0, -2.0, -5.0)):
        values.append(MultiGuard(f"fast_r{ret20:g}_b{breadth:g}_e{edge:g}", "fast_overheat", ret20, breadth, edge, "cash"))
    # Small reversal should not be used when both breadth and its own relative
    # style edge are deeply negative.
    for ret20, breadth, edge in product((0.0, -2.0, -5.0), (0.20, 0.25, 0.30), (-5.0, -8.0, -10.0)):
        values.append(MultiGuard(f"small_r{ret20:g}_b{breadth:g}_e{edge:g}", "small_weak", ret20, breadth, edge, "cash"))
    # In a range state, redirect trend to small only when the index is weak but
    # the small-cap cross-section has a positive relative edge.
    for ret20, breadth, edge in product((-1.0, -2.0, -3.0), (0.40, 0.50, 0.60), (0.0, 2.0, 5.0)):
        values.append(MultiGuard(f"trend_r{ret20:g}_b{breadth:g}_e{edge:g}", "trend_to_small", ret20, breadth, edge, "small"))
    return values


def vector(strategy: str, source: np.ndarray) -> np.ndarray:
    result = np.zeros_like(source)
    if strategy != "cash":
        result[KEYS.index(strategy)] = float(source.sum()) or 1.0
    return result


def apply(guard: MultiGuard, weights: np.ndarray, state) -> tuple[np.ndarray, dict[str, int]]:
    output = np.array(weights, copy=True)
    counts: dict[str, int] = {}
    for index in range(len(output)):
        active = np.flatnonzero(output[index] > 1e-9)
        if not len(active) or guard.family == "none":
            continue
        route = KEYS[int(active[0])]
        cutoff = max(0, index - 1)
        ret20 = float(state.a500_return20[cutoff])
        breadth = float(state.breadth[cutoff])
        edge = float(state.small_edge_pct[cutoff])
        matched = False
        if guard.family == "fast_overheat" and route == "fast":
            matched = ret20 >= float(guard.ret20) and breadth >= float(guard.breadth) and edge <= float(guard.small_edge)
        elif guard.family == "small_weak" and route == "small":
            matched = ret20 <= float(guard.ret20) and breadth <= float(guard.breadth) and edge <= float(guard.small_edge)
        elif guard.family == "trend_to_small" and route == "trend" and bool(state.range_market[cutoff]):
            matched = ret20 <= float(guard.ret20) and breadth <= float(guard.breadth) and edge >= float(guard.small_edge)
        if matched:
            output[index] = vector(guard.fallback, output[index])
            counts[str(index)] = 1
    return output, {"days": len(counts)}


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
    for number, guard in enumerate(candidates(), start=1):
        old_guarded, old_count = apply(guard, old_weights, old_state)
        modern_guarded, modern_count = apply(guard, modern_weights, modern_state)
        old_replay = run_variant(CURRENT_RULE, market=old_market, dates=old_dates, source_results=old_sources, weights=old_guarded[old_idx], max_positions=18)
        modern_replay = run_variant(CURRENT_RULE, market=modern_market, dates=modern_dates, source_results=modern_sources, weights=modern_guarded, max_positions=18)
        item = {"name": guard.name, "guard": asdict(guard), "activation": {"old": old_count, "modern": modern_count}, "old": compact(old_replay), "modern": compact(modern_replay)}
        results.append(item)
        print(number, guard.name, old_replay["total_return_pct"], old_replay["max_drawdown_pct"], modern_replay["total_return_pct"], modern_replay["max_drawdown_pct"], flush=True)
    OUTPUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "tested_count": len(results), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
