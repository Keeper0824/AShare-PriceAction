from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from attribute_old_market_losses_2013_2017 import load_old  # noqa: E402
from backtest_total_trend_exit_2018_2026 import run_variant  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from run_capital_capacity_stress import CAPITALS, _compact  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_optimized_board_overlay_matrix import optimized_sources  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402


OUTPUT = ROOT / "reports" / "capital_capacity_stress_2013_2017.json"


def main() -> int:
    full_market, full_dates, full_sources, _weights, full_context = load_full_inputs()
    main_market, dates, main_sources, main_state, _timeline, main_weights = load_old()
    main_weights, _ = apply_general_guards(main_weights, main_state, 2, 1)
    fade = Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash")
    main_weights, _ = apply_fade(fade, main_weights, main_state)
    all_sources, permitted = optimized_sources(
        main_sources,
        full_sources,
        dates,
        main_state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2013-01-01",
    )
    configurations = {
        "main_board": (main_market, main_sources),
        "optimized_all_boards": (full_market, all_sources),
    }
    run_dates = tuple(
        current for current in dates if date(2013, 1, 1) <= current <= date(2017, 12, 31)
    )
    start_index = dates.index(run_dates[0])
    end_index = dates.index(run_dates[-1]) + 1
    run_weights = main_weights[start_index:end_index]
    results = {}
    for configuration, (market, sources) in configurations.items():
        results[configuration] = {}
        for mode in ("strict", "controlled"):
            results[configuration][mode] = {}
            for capital in CAPITALS:
                print(f"压力回放 {configuration}/{mode}/{capital / 10_000:g}万", flush=True)
                replay = run_variant(
                    FINAL_RULE,
                    market=market,
                    dates=run_dates,
                    source_results=sources,
                    weights=run_weights,
                    max_positions=18,
                    switch_mode=mode,
                    initial_cash=capital,
                )
                metric = _compact(replay, market, capital)
                results[configuration][mode][str(int(capital))] = metric
                print(
                    f"  收益{metric['total_return_pct']:+.2f}% 胜率{metric['win_rate_pct']:.2f}% "
                    f"回撤{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                    flush=True,
                )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": [run_dates[0].isoformat(), run_dates[-1].isoformat()],
        "capital_levels": CAPITALS,
        "new_board_permitted_days": len(permitted),
        "results": results,
        "limitations": [
            "旧市场只作压力测试，不参与近期规则调参。",
            "股票池存在幸存者偏差，结果不作为收益目标。",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"结果: {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
