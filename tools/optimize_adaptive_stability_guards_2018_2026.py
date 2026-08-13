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
OUTPUT = ROOT / "reports" / "adaptive_stability_guard_optimization_2018_2026.json"


def guards() -> list[tuple[str, dict]]:
    output: list[tuple[str, dict]] = [("baseline", {})]
    for threshold in (2.0, 3.0, 4.0, 5.0, 6.0, 8.0):
        for scale in (0.0, 0.3, 0.5, 0.7, 0.85):
            output.append((
                f"dd{threshold:g}_scale{scale:g}",
                {"drawdown_threshold_pct": threshold, "drawdown_entry_scale": scale},
            ))
    for streak in (2, 3, 4):
        for days in (3, 5, 10, 15):
            output.append((
                f"loss{streak}_pause{days}",
                {
                    "loss_streak_trigger": streak,
                    "loss_cooldown_days": days,
                    "cooldown_entry_scale": 0.0,
                },
            ))
    for threshold, scale in ((3.0, 0.7), (4.0, 0.7), (5.0, 0.7), (4.0, 0.85)):
        for streak, days in ((2, 3), (3, 5), (3, 10)):
            output.append((
                f"dd{threshold:g}_{scale:g}_loss{streak}_{days}",
                {
                    "drawdown_threshold_pct": threshold,
                    "drawdown_entry_scale": scale,
                    "loss_streak_trigger": streak,
                    "loss_cooldown_days": days,
                    "cooldown_entry_scale": 0.0,
                },
            ))
    return output


def main() -> int:
    market, dates, source_results, weights = load_inputs()
    results = []
    for number, (name, guard) in enumerate(guards(), start=1):
        replay = run_variant(
            CURRENT_RULE,
            market=market,
            dates=dates,
            source_results=source_results,
            weights=weights,
            portfolio_guard=guard,
        )
        curve = replay["equity_curve"]
        result = {
            "name": name,
            "guard": guard,
            "activation": {
                "reduced_days": replay["portfolio_guard_reduced_days"],
                "cooldown_days": replay["portfolio_guard_cooldown_days"],
                "triggers": replay["portfolio_guard_triggers"],
            },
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
        results.append(result)
        print(number, name, replay["total_return_pct"], replay["max_drawdown_pct"], flush=True)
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
