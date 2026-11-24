from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs as load_main_inputs  # noqa: E402
from backtest_total_trend_exit_2018_2026 import run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_capital_capacity_stress import _compact  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "capital_position_count_matrix_10k_2m.json"
CAPITALS = (10_000.0, 20_000.0, 30_000.0, 50_000.0, 200_000.0, 500_000.0, 2_000_000.0)
POSITION_COUNTS = (2, 3, 4, 6, 8, 10, 12, 15, 18)


def _segment(
    dates: tuple[date, ...], weights: np.ndarray, start: date, end: date
) -> tuple[tuple[date, ...], np.ndarray]:
    indices = np.asarray(
        [index for index, current in enumerate(dates) if start <= current <= end],
        dtype=int,
    )
    return tuple(dates[index] for index in indices), weights[indices]


def _priority_row(positions: int, metric: dict[str, Any]) -> tuple[float, float, float, float, int]:
    """User's fixed priority: return, win rate, lower drawdown, PF."""
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
        -positions,
    )


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, weights = load_main_inputs()
    main_state = _build_state_timeline(dates, main_sources, market=main_market)
    weights, _ = apply_general_guards(weights, main_state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"),
        weights,
        main_state,
    )
    sources, permitted_dates = optimized_sources(
        main_sources,
        full_sources,
        dates,
        main_state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2018-01-01",
    )
    periods = {
        "normal_2018_now": (date(2018, 1, 1), dates[-1]),
        "focus_2024_10_10_now": (date(2024, 10, 10), dates[-1]),
    }
    results: dict[str, Any] = {}
    winners: dict[str, Any] = {}
    total = len(periods) * len(CAPITALS) * len(POSITION_COUNTS)
    current = 0
    for period, (start, end) in periods.items():
        run_dates, run_weights = _segment(dates, weights, start, end)
        results[period] = {}
        winners[period] = {}
        for capital in CAPITALS:
            key = str(int(capital))
            results[period][key] = {}
            for positions in POSITION_COUNTS:
                current += 1
                print(
                    f"[{current:03d}/{total}] {period} / {capital / 10_000:g}万元 / 最多{positions}只",
                    flush=True,
                )
                replay = run_variant(
                    FINAL_RULE,
                    market=full_market,
                    dates=run_dates,
                    source_results=sources,
                    weights=run_weights,
                    max_positions=positions,
                    switch_mode="strict",
                    initial_cash=capital,
                )
                metric = _compact(replay, full_market, capital)
                results[period][key][str(positions)] = metric
                liquidity = metric["liquidity"]
                print(
                    f"  收益{metric['total_return_pct']:+.2f}% 胜率{metric['win_rate_pct']:.2f}% "
                    f"回撤{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f} "
                    f"实际最多{metric['execution']['max_active_positions']}只 "
                    f">1%成交额{liquidity['orders_over_1pct_daily_amount']}笔",
                    flush=True,
                )
            winner_positions, winner_metric = max(
                (
                    (positions, results[period][key][str(positions)])
                    for positions in POSITION_COUNTS
                ),
                key=lambda item: _priority_row(item[0], item[1]),
            )
            winners[period][key] = {
                "max_positions": winner_positions,
                "metrics": winner_metric,
            }
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_end": dates[-1].isoformat(),
        "strategy": "current optimized all-board total strategy",
        "switch_mode": "strict",
        "capital_levels": CAPITALS,
        "position_counts": POSITION_COUNTS,
        "new_board_permitted_days": len(permitted_dates),
        "selection_priority": ["total_return_pct", "win_rate_pct", "lower_max_drawdown_pct", "profit_factor"],
        "best_by_priority": winners,
        "results": results,
        "limitations": [
            "Only capital and maximum position count change; router, child strategies, fees and board overlay stay frozen.",
            "Liquidity ratios are audits. The replay price does not add endogenous market-impact slippage.",
            "Results use data through 2026-08-07.",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
