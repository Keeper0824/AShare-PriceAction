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

from attribute_old_market_losses_2013_2017 import load_old  # noqa: E402
from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_total_trend_exit_2018_2026 import run_variant  # noqa: E402
from optimize_activity_position_tilts import TARGETS, ActivityFeatures  # noqa: E402
from optimize_recent_full_board_overlay import FINAL_RULE  # noqa: E402
from optimize_recent_priority_route_overlays import Candidate, apply as apply_fade  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from validate_dual_confirmation_general_repair import apply as apply_general_guards  # noqa: E402
from validate_joint_return_expansion import BASELINE, WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "return_expansion_joint_old_market_stress.json"


def compact(result):
    return {
        "total_return_pct": result["total_return_pct"],
        "win_rate_pct": result["realized_exit_win_rate_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "profit_factor": result["realized_profit_factor"],
        "average_exposure_pct": result["average_exposure_pct"],
        "transactions": result["transactions"],
        "year_breakdown": result["year_breakdown"],
    }


def main() -> int:
    market, all_dates, sources, state, _timeline, weights = load_old()
    weights, _ = apply_general_guards(weights, state, 2, 1)
    weights, _ = apply_fade(
        Candidate("fast_fade", "fast_fade", 4.0, 0.50, -4.0, 1, "cash"), weights, state
    )
    dates = tuple(current for current in all_dates if date(2013, 1, 1) <= current <= date(2017, 12, 31))
    start = all_dates.index(dates[0])
    stop = all_dates.index(dates[-1]) + 1
    weights = weights[start:stop]
    activity = ActivityFeatures(market, dates)
    events = _prepared_events(sources, dates)
    pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in events.items()
        for event in rows
        if event["side"] == "BUY" and str(event["strategy"]) in TARGETS
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(pairs)
    # The old frozen router state aligns to all_dates; slice every field used by
    # the callback without recalculating it from future observations.
    class StateSlice:
        pass

    sliced = StateSlice()
    sliced.bull_current = state.bull_current[start:stop]
    sliced.bull_breadth = state.bull_breadth[start:stop]
    date_index = {current: index for index, current in enumerate(dates)}
    density = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1
    rows = []
    for variant in (BASELINE, WINNER):
        for capital in (50_000.0, 500_000.0):
            result = run_variant(
                FINAL_RULE,
                market=market,
                dates=dates,
                source_results=sources,
                weights=weights,
                max_positions=18,
                switch_mode="strict",
                initial_cash=capital,
                entry_fraction=build_callback(
                    variant,
                    activity=activity,
                    peers=peers,
                    state=sliced,
                    date_index=date_index,
                    density=density,
                ),
                max_position_fraction=variant.cap,
            )
            metric = compact(result)
            rows.append({"variant": variant.name, "capital": capital, "metrics": metric})
            print(
                f"{variant.name} {capital/10000:g}万：{metric['total_return_pct']:+.2f}% "
                f"DD{metric['max_drawdown_pct']:.2f}% PF{metric['profit_factor']:.3f}",
                flush=True,
            )
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "period": [dates[0].isoformat(), dates[-1].isoformat()],
                "role": "pressure test only; never used for parameter selection",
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
