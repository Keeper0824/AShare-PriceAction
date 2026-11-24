from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs as load_main_inputs, run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_capital_capacity_stress import _compact  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "capital_50k_position_count_sensitivity.json"
CAPITAL = 50_000.0
POSITION_COUNTS = (6, 8, 10, 12, 15, 18)


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, weights = load_main_inputs()
    state = _build_state_timeline(dates, main_sources, market=main_market)
    weights, _ = apply_general_guards(weights, state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    weights, _ = apply_fade(fade, weights, state)
    sources, _ = optimized_sources(
        main_sources,
        full_sources,
        dates,
        state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2018-01-01",
    )
    periods = {
        "normal_2018_now": (date(2018, 1, 1), dates[-1]),
        "focus_2024_10_10_now": (date(2024, 10, 10), dates[-1]),
    }
    results = {}
    for period, (start, end) in periods.items():
        indices = np.asarray(
            [index for index, current in enumerate(dates) if start <= current <= end],
            dtype=int,
        )
        run_dates = tuple(dates[index] for index in indices)
        results[period] = {}
        for positions in POSITION_COUNTS:
            print(f"5万元/{period}/严格/{positions}只", flush=True)
            replay = run_variant(
                FINAL_RULE,
                market=full_market,
                dates=run_dates,
                source_results=sources,
                weights=weights[indices],
                max_positions=positions,
                switch_mode="strict",
                initial_cash=CAPITAL,
            )
            metric = _compact(replay, full_market, CAPITAL)
            results[period][str(positions)] = metric
            print(
                f"  收益{metric['total_return_pct']:+.2f}% 胜率{metric['win_rate_pct']:.2f}% "
                f"回撤{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f} "
                f"平均仓位{metric['average_exposure_pct']:.2f}%",
                flush=True,
            )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "capital": CAPITAL,
        "selection_policy": "只做5万元执行敏感性诊断；不改变冻结策略",
        "results": results,
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
