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


OUTPUT = ROOT / "reports" / "capital_positions_1_to_50.json"
CAPITALS = (10_000.0, 20_000.0, 30_000.0, 50_000.0, 200_000.0, 500_000.0, 2_000_000.0)
POSITION_COUNTS = tuple(range(1, 51))


def _segment(
    dates: tuple[date, ...], weights: np.ndarray, start: date, end: date
) -> tuple[tuple[date, ...], np.ndarray]:
    indices = np.asarray(
        [index for index, current in enumerate(dates) if start <= current <= end],
        dtype=int,
    )
    return tuple(dates[index] for index in indices), weights[indices]


def _priority(metric: dict[str, Any], positions: int) -> tuple[float, float, float, float, int]:
    return (
        float(metric["total_return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
        -positions,
    )


def _write(payload: dict[str, Any]) -> None:
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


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
    normal_dates, normal_weights = _segment(dates, weights, date(2018, 1, 1), dates[-1])
    payload: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_end": dates[-1].isoformat(),
        "strategy": "current optimized all-board total strategy",
        "switch_mode": "strict",
        "sizing": {
            "new_board_risk_cap_pct_equity": 0.25,
            "new_board_max_allocation_pct_equity": 3.75,
        },
        "capital_levels": CAPITALS,
        "position_counts": POSITION_COUNTS,
        "new_board_permitted_days": len(permitted_dates),
        "selection_priority": [
            "total_return_pct",
            "win_rate_pct",
            "lower_max_drawdown_pct",
            "profit_factor",
        ],
        "normal_2018_now": {},
        "best_by_capital": {},
        "top5_by_capital": {},
        "validation": {},
    }
    total = len(CAPITALS) * len(POSITION_COUNTS)
    run_number = 0
    for capital in CAPITALS:
        capital_key = str(int(capital))
        by_positions: dict[str, Any] = {}
        payload["normal_2018_now"][capital_key] = by_positions
        for positions in POSITION_COUNTS:
            run_number += 1
            replay = run_variant(
                FINAL_RULE,
                market=full_market,
                dates=normal_dates,
                source_results=sources,
                weights=normal_weights,
                max_positions=positions,
                switch_mode="strict",
                initial_cash=capital,
                new_board_risk_cap_pct=0.25,
                new_board_max_allocation_pct=3.75,
            )
            metric = _compact(replay, full_market, capital)
            by_positions[str(positions)] = metric
            print(
                f"[{run_number:03d}/{total}] {capital / 10_000:g}万元 / 最多{positions}只: "
                f"收益{metric['total_return_pct']:+.2f}% 胜率{metric['win_rate_pct']:.2f}% "
                f"回撤{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f} "
                f"实际峰值{metric['execution']['max_active_positions']}只",
                flush=True,
            )
        ranking = sorted(
            ((positions, by_positions[str(positions)]) for positions in POSITION_COUNTS),
            key=lambda item: _priority(item[1], item[0]),
            reverse=True,
        )
        payload["best_by_capital"][capital_key] = {
            "max_positions": ranking[0][0],
            "metrics": ranking[0][1],
        }
        payload["top5_by_capital"][capital_key] = [
            {"max_positions": positions, "metrics": metric}
            for positions, metric in ranking[:5]
        ]
        _write(payload)

    # Validate the five normal-period leaders. Deduplicating avoids wasting
    # time where adjacent limits produce identical results.
    periods = {
        "focus_2024_10_10_now": (date(2024, 10, 10), dates[-1]),
        "holdout_2025_10_01_now": (date(2025, 10, 1), dates[-1]),
    }
    for capital in CAPITALS:
        capital_key = str(int(capital))
        finalists = sorted(
            {int(item["max_positions"]) for item in payload["top5_by_capital"][capital_key]}
        )
        payload["validation"][capital_key] = {}
        for period, (start, end) in periods.items():
            run_dates, run_weights = _segment(dates, weights, start, end)
            payload["validation"][capital_key][period] = {}
            for positions in finalists:
                replay = run_variant(
                    FINAL_RULE,
                    market=full_market,
                    dates=run_dates,
                    source_results=sources,
                    weights=run_weights,
                    max_positions=positions,
                    switch_mode="strict",
                    initial_cash=capital,
                    new_board_risk_cap_pct=0.25,
                    new_board_max_allocation_pct=3.75,
                )
                payload["validation"][capital_key][period][str(positions)] = _compact(
                    replay, full_market, capital
                )
        _write(payload)
    payload["generated_at"] = datetime.now().isoformat(timespec="seconds")
    _write(payload)
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
