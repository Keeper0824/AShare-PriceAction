from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from itertools import product
from pathlib import Path

import numpy as np

from backtest_total_trend_exit_2018_2026 import (
    BoxOverlayParams,
    KEYS,
    _overlay_weights,
    load_router_inputs,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import (
    CURRENT_RULE,
    RECENT_TEST_START,
    TRAIN_END,
    stability_metrics,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "cash_gate_stability_optimization_2018_2026.json"


def candidates() -> list[BoxOverlayParams]:
    current = BoxOverlayParams(
        ma_days=250,
        ma_gap_max_pct=-2.0,
        return20_max_pct=8.0,
        breadth_max=1.0,
        eligible_base="all_side",
        confirmation_days=5,
        box_scale=1.0,
    )
    values = [current]
    for ma_gap, ret20, confirm in product(
        (-4.0, -3.0, -2.0, -1.0, 0.0),
        (4.0, 8.0, 12.0),
        (2, 3, 5, 7),
    ):
        item = BoxOverlayParams(
            ma_days=250,
            ma_gap_max_pct=ma_gap,
            return20_max_pct=ret20,
            breadth_max=1.0,
            eligible_base="all_side",
            confirmation_days=confirm,
            box_scale=1.0,
        )
        if item not in values:
            values.append(item)
    return values


def main() -> int:
    market, dates, source_results, base_weights, reasons, state, timeline = load_router_inputs()
    results = []
    box_column = KEYS.index("box")
    for number, params in enumerate(candidates(), start=1):
        weights, _, switches, signal_days = _overlay_weights(
            params,
            dates=dates,
            base_weights=base_weights,
            base_reasons=reasons,
            state=state,
            market_timeline=timeline,
            market=market,
        )
        cash_rows = weights[:, box_column] > 1e-9
        weights[cash_rows] = 0.0
        replay = run_variant(
            CURRENT_RULE,
            market=market,
            dates=dates,
            source_results=source_results,
            weights=weights,
        )
        curve = replay["equity_curve"]
        results.append(
            {
                "name": f"gap{params.ma_gap_max_pct:g}_ret{params.return20_max_pct:g}_c{params.confirmation_days}",
                "parameters": asdict(params),
                "cash_days": int(np.sum(cash_rows)),
                "switch_count": len(switches),
                "signal_days": {str(key): int(value) for key, value in signal_days.items()},
                "headline": {
                    key: replay[key]
                    for key in (
                        "total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe",
                        "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct",
                    )
                },
                "full": stability_metrics(curve),
                "train": stability_metrics(curve, end=TRAIN_END),
                "recent_test": stability_metrics(curve, start=RECENT_TEST_START),
                "year_breakdown": replay["year_breakdown"],
            }
        )
        print(number, results[-1]["name"], replay["total_return_pct"], replay["max_drawdown_pct"], flush=True)
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
                "train_end": TRAIN_END.isoformat(),
                "recent_test_start": RECENT_TEST_START.isoformat(),
                "tested_count": len(results),
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
