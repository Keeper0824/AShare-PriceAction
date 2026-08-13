from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant
from optimize_portfolio_stability_2018_2026 import (
    CURRENT_RULE,
    RECENT_TEST_START,
    TRAIN_END,
    stability_metrics,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "position_limit_stability_validation_2018_2026.json"


def main() -> int:
    market, dates, source_results, weights = load_inputs()
    results = []
    for limit in (12, 15, 18, 20, 24):
        replay = run_variant(
            CURRENT_RULE,
            market=market,
            dates=dates,
            source_results=source_results,
            weights=weights,
            max_positions=limit,
        )
        curve = replay["equity_curve"]
        results.append(
            {
                "max_positions": limit,
                "headline": {
                    key: replay[key]
                    for key in (
                        "total_return_pct", "annualized_pct", "max_drawdown_pct", "sharpe",
                        "realized_exit_win_rate_pct", "realized_profit_factor", "average_exposure_pct",
                        "skipped_buys",
                    )
                },
                "full": stability_metrics(curve),
                "train": stability_metrics(curve, end=TRAIN_END),
                "recent_test": stability_metrics(curve, start=RECENT_TEST_START),
                "year_breakdown": replay["year_breakdown"],
            }
        )
        print(limit, replay["total_return_pct"], replay["max_drawdown_pct"], flush=True)
    OUTPUT.write_text(
        json.dumps(
            {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "period": {"start": dates[0].isoformat(), "end": dates[-1].isoformat()},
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
