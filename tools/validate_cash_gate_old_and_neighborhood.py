from __future__ import annotations

import json
import pickle
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import numpy as np

from backtest_total_trend_exit_2018_2026 import (
    BOX_INTEGRATION,
    DENSE,
    KEYS,
    BoxOverlayParams,
    HierVariant,
    _build_state_timeline,
    _overlay_weights,
    build_market_timeline,
    route_weights,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
SOURCE_ROOT = RESTORE / "reports" / "optimization_2013_2026" / "source_results"
OUTPUT = ROOT / "reports" / "cash_gate_old_neighborhood_validation.json"
SOURCE_PATHS = {
    "trend": SOURCE_ROOT / "trend8/full_winner/result.json",
    "fast": SOURCE_ROOT / "fast_range/runs/fast_breakout/result.json",
    "range": SOURCE_ROOT / "fast_range/runs/range_rotation/result.json",
    "small": SOURCE_ROOT / "small/result.json",
    "crowd": SOURCE_ROOT / "crowd/result.json",
    "box": SOURCE_ROOT / "box/result.json",
}


def params_list() -> list[BoxOverlayParams]:
    output = []
    for gap in (-2.0, -1.5, -1.0, -0.5):
        for confirm in (2, 3, 4, 5):
            output.append(
                BoxOverlayParams(
                    ma_days=250,
                    ma_gap_max_pct=gap,
                    return20_max_pct=8.0,
                    breadth_max=1.0,
                    eligible_base="all_side",
                    confirmation_days=confirm,
                    box_scale=1.0,
                )
            )
    return output


def main() -> int:
    with DENSE.open("rb") as handle:
        payload = pickle.load(handle)
    market = payload.get("market") if isinstance(payload, dict) else payload
    source_results = {
        key: json.loads(path.read_text(encoding="utf-8"))
        for key, path in SOURCE_PATHS.items()
    }
    dates = tuple(
        date.fromisoformat(str(item["date"])[:10])
        for item in source_results["trend"]["equity_curve"]
    )
    if any(
        tuple(date.fromisoformat(str(item["date"])[:10]) for item in source_results[key]["equity_curve"])
        != dates
        for key in KEYS
    ):
        raise ValueError("old validation source dates are not aligned")
    state = _build_state_timeline(dates, source_results, market=market)
    timeline = build_market_timeline(market)
    integration = json.loads(BOX_INTEGRATION.read_text(encoding="utf-8"))
    variant = HierVariant(**integration["reference"]["variant_parameters"])
    base_weights, _, reasons = route_weights(variant, state, timeline)
    old_indices = np.asarray(
        [index for index, value in enumerate(dates) if date(2013, 1, 1) <= value <= date(2017, 12, 31)],
        dtype=int,
    )
    old_dates = tuple(dates[index] for index in old_indices)
    results = []
    box_column = KEYS.index("box")
    for params in params_list():
        weights, _, _, signal_days = _overlay_weights(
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
        for max_positions in (18, 20):
            replay = run_variant(
                CURRENT_RULE,
                market=market,
                dates=old_dates,
                source_results=source_results,
                weights=weights[old_indices],
                max_positions=max_positions,
            )
            result = {
                "name": f"gap{params.ma_gap_max_pct:g}_c{params.confirmation_days}_p{max_positions}",
                "parameters": asdict(params),
                "max_positions": max_positions,
                "cash_days_2013_2017": int(np.sum(cash_rows[old_indices])),
                "signal_days": {str(key): int(value) for key, value in signal_days.items() if key <= 2017},
                "headline": {
                    key: replay[key]
                    for key in (
                        "total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe",
                        "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct",
                    )
                },
                "stability": stability_metrics(replay["equity_curve"]),
                "year_breakdown": replay["year_breakdown"],
            }
            results.append(result)
            print(result["name"], replay["total_return_pct"], replay["max_drawdown_pct"], flush=True)
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "period": {"start": old_dates[0].isoformat(), "end": old_dates[-1].isoformat()},
                "warning": "Old-window sources are the archived 2013-2026 validation sources; use as robustness evidence, not as a directly combinable return series.",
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
