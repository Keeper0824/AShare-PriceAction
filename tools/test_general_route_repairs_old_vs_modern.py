from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

import numpy as np

from attribute_old_market_losses_2013_2017 import load_old
from backtest_total_trend_exit_2018_2026 import (
    AUDIT,
    BOX_INTEGRATION,
    KEYS,
    BoxOverlayParams,
    HierVariant,
    _overlay_weights,
    load_router_inputs,
    route_weights,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "general_route_repairs_old_vs_modern.json"


def variants(base: HierVariant) -> list[tuple[str, HierVariant]]:
    values: list[tuple[str, HierVariant]] = [("baseline", base)]
    singles = {
        "range_signal_to_range": {"side_range": "range"},
        "range_signal_to_cash": {"side_range": "cash"},
        "side_default_range": {"side_default": "range"},
        "side_default_small": {"side_default": "small"},
        "weak_to_range": {"side_weak": "range"},
        "weak_to_cash": {"side_weak": "cash"},
        "weak_to_trend": {"side_weak": "trend"},
        "bull_accel_trend": {"bull_accel": "trend"},
        "bull_accel_crowd": {"bull_accel": "crowd"},
        "bull_accel_inherit": {"bull_accel": "inherit"},
        "small_edge2": {"small_signal": "edge2"},
        "small_off": {"small_signal": "off"},
        "crowd_c3": {"crowd_signal": "c3"},
    }
    for threshold in (8.0, 10.0, 12.0, 15.0, 20.0):
        singles[f"accel_ret{threshold:g}"] = {"accel_return_pct": threshold}
    for breadth in (0.55, 0.60, 0.70, 0.80):
        singles[f"accel_breadth{breadth:g}"] = {"accel_breadth": breadth}
    for name, changes in singles.items():
        values.append((name, replace(base, **changes)))
    combinations = {
        "range_to_range__weak_range": {"side_range": "range", "side_weak": "range"},
        "range_to_range__weak_cash": {"side_range": "range", "side_weak": "cash"},
        "range_to_range__accel_trend": {"side_range": "range", "bull_accel": "trend"},
        "range_to_range__accel_ret10": {"side_range": "range", "accel_return_pct": 10.0},
        "weak_range__accel_trend": {"side_weak": "range", "bull_accel": "trend"},
        "weak_cash__accel_trend": {"side_weak": "cash", "bull_accel": "trend"},
        "range_to_range__weak_range__accel_trend": {"side_range": "range", "side_weak": "range", "bull_accel": "trend"},
        "range_to_range__weak_cash__accel_trend": {"side_range": "range", "side_weak": "cash", "bull_accel": "trend"},
        "range_to_range__weak_range__accel_ret10": {"side_range": "range", "side_weak": "range", "accel_return_pct": 10.0},
        "range_to_range__weak_cash__accel_ret10": {"side_range": "range", "side_weak": "cash", "accel_return_pct": 10.0},
    }
    for name, changes in combinations.items():
        values.append((name, replace(base, **changes)))
    return values


def gated_weights(variant, *, market, dates, state, timeline, gate_params):
    base, _, reasons = route_weights(variant, state, timeline)
    weights, _, switches, signal_days = _overlay_weights(
        gate_params,
        dates=dates,
        base_weights=base,
        base_reasons=reasons,
        state=state,
        market_timeline=timeline,
        market=market,
    )
    cash_rows = weights[:, KEYS.index("box")] > 1e-9
    weights[cash_rows] = 0.0
    return weights, len(switches), int(np.sum(cash_rows)), signal_days


def summary(replay):
    return {
        **{key: replay[key] for key in ("total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe", "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct")},
        "stability": stability_metrics(replay["equity_curve"]),
        "year_breakdown": replay["year_breakdown"],
    }


def main() -> int:
    old_market, old_dates_all, old_sources, old_state, old_timeline, _ = load_old()
    old_idx = np.asarray([i for i, value in enumerate(old_dates_all) if 2013 <= value.year <= 2017], dtype=int)
    old_dates = tuple(old_dates_all[i] for i in old_idx)
    modern_market, modern_dates, modern_sources, _, _, modern_state, modern_timeline = load_router_inputs()
    integration = json.loads(BOX_INTEGRATION.read_text(encoding="utf-8"))
    base = HierVariant(**integration["reference"]["variant_parameters"])
    gate_params = BoxOverlayParams(**json.loads(AUDIT.read_text(encoding="utf-8"))["gate_parameters"])
    results = []
    for number, (name, variant) in enumerate(variants(base), start=1):
        old_weights, _, old_cash, _ = gated_weights(variant, market=old_market, dates=old_dates_all, state=old_state, timeline=old_timeline, gate_params=gate_params)
        modern_weights, _, modern_cash, _ = gated_weights(variant, market=modern_market, dates=modern_dates, state=modern_state, timeline=modern_timeline, gate_params=gate_params)
        old_replay = run_variant(CURRENT_RULE, market=old_market, dates=old_dates, source_results=old_sources, weights=old_weights[old_idx], max_positions=18)
        modern_replay = run_variant(CURRENT_RULE, market=modern_market, dates=modern_dates, source_results=modern_sources, weights=modern_weights, max_positions=18)
        results.append({
            "name": name,
            "variant": asdict(variant),
            "old_cash_days_full_timeline": old_cash,
            "modern_cash_days": modern_cash,
            "old_2013_2017": summary(old_replay),
            "modern_2018_2026": summary(modern_replay),
        })
        print(number, name, "old", old_replay["total_return_pct"], old_replay["max_drawdown_pct"], "modern", modern_replay["total_return_pct"], modern_replay["max_drawdown_pct"], flush=True)
    OUTPUT.write_text(json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "tested_count": len(results), "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
