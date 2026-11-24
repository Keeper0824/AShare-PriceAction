from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs as load_main_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import TARGETS, ActivityFeatures, metrics  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from run_full_a_share_strict_controlled_validation import load_inputs as load_full_inputs  # noqa: E402
from run_optimized_board_overlay_matrix import finalized_weights, optimized_sources  # noqa: E402
from validate_joint_return_expansion import BASELINE, WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "return_expansion_joint_full_boards_validation.json"


def main() -> int:
    full_market, full_dates, full_sources, _full_weights, full_context = load_full_inputs()
    main_market, dates, main_sources, main_weights = load_main_inputs()
    main_weights, main_state = finalized_weights(main_market, dates, main_sources, main_weights)
    sources, permitted = optimized_sources(
        main_sources,
        full_sources,
        dates,
        main_state,
        full_context["state"],
        full_offset=len(full_dates) - len(dates),
        min_date="2018-01-01",
    )
    activity = ActivityFeatures(full_market, dates)
    events = _prepared_events(sources, dates)
    pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    peers = PeerStrengthFeatures(full_market, dates)
    peers.precompute(pairs)
    date_index = {current: index for index, current in enumerate(dates)}
    density = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1
    rows = []
    for variant in (BASELINE, WINNER):
        for hot_mode in ("vote2_proxy", "no_heat"):
            for capital in (50_000.0, 500_000.0):
                result = run_variant(
                    FINAL_RULE,
                    market=full_market,
                    dates=dates,
                    source_results=sources,
                    weights=main_weights,
                    max_positions=18,
                    switch_mode="strict",
                    initial_cash=capital,
                    entry_fraction=build_callback(
                        variant,
                        activity=activity,
                        peers=peers,
                        state=main_state,
                        date_index=date_index,
                        density=density,
                        hot_mode=hot_mode,
                    ),
                    max_position_fraction=variant.cap,
                    new_board_risk_cap_pct=0.25,
                    new_board_max_allocation_pct=3.75,
                )
                metric = metrics(result, dates)
                rows.append(
                    {
                        "variant": variant.name,
                        "hot_mode": hot_mode,
                        "capital": capital,
                        "metrics": metric,
                    }
                )
                print(
                    f"{variant.name}/{hot_mode}/{capital/10000:g}万："
                    f"{metric['total_return_pct']:+.2f}% train{metric['train']['return_pct']:+.2f}% "
                    f"hold{metric['holdout']['return_pct']:+.2f}% DD{metric['max_drawdown_pct']:.2f}%",
                    flush=True,
                )
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "period": [dates[0].isoformat(), dates[-1].isoformat()],
                "new_board_permitted_days": len(permitted),
                "results": rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
