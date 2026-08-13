from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np

from backtest_total_trend_exit_2018_2026 import (
    _build_state_timeline,
    load_inputs,
    run_variant,
)
from optimize_portfolio_stability_2018_2026 import CURRENT_RULE, stability_metrics
from validate_dual_confirmation_general_repair import apply as apply_general_guards


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "reports" / "recent_priority_period_attribution.json"
RECENT_START = date(2024, 10, 10)


def compact(replay: dict[str, Any]) -> dict[str, Any]:
    return {
        key: replay[key]
        for key in (
            "total_return_pct",
            "annualized_pct",
            "max_drawdown_pct",
            "sharpe",
            "realized_exit_win_rate_pct",
            "realized_profit_factor",
            "average_exposure_pct",
            "year_breakdown",
        )
    }


def transaction_attribution(replay: dict[str, Any], start: date) -> dict[str, Any]:
    output: dict[str, dict[str, float | int]] = defaultdict(
        lambda: {
            "sell_batches": 0,
            "wins": 0,
            "realized_pnl": 0.0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
        }
    )
    for item in replay.get("transaction_details", []):
        if item.get("side") != "SELL":
            continue
        traded = date.fromisoformat(str(item["date"])[:10])
        if traded < start:
            continue
        strategy = str(item.get("strategy") or "unknown")
        pnl = float(item.get("realized_pnl") or 0.0)
        bucket = output[strategy]
        bucket["sell_batches"] = int(bucket["sell_batches"]) + 1
        bucket["wins"] = int(bucket["wins"]) + int(pnl > 0)
        bucket["realized_pnl"] = float(bucket["realized_pnl"]) + pnl
        if pnl > 0:
            bucket["gross_profit"] = float(bucket["gross_profit"]) + pnl
        elif pnl < 0:
            bucket["gross_loss"] = float(bucket["gross_loss"]) - pnl
    result = {}
    for strategy, values in output.items():
        batches = int(values["sell_batches"])
        loss = float(values["gross_loss"])
        result[strategy] = {
            "sell_batches": batches,
            "win_rate_pct": round(int(values["wins"]) / batches * 100.0, 3) if batches else 0.0,
            "realized_pnl": round(float(values["realized_pnl"]), 2),
            "profit_factor": round(float(values["gross_profit"]) / loss, 4) if loss > 0 else 0.0,
        }
    return result


def monthly(curve: list[dict[str, Any]], start: date) -> list[dict[str, Any]]:
    selected = [item for item in curve if date.fromisoformat(item["date"]) >= start]
    if not selected:
        return []
    first_index = curve.index(selected[0])
    prior = float(curve[first_index - 1]["equity"]) if first_index else 200_000.0
    month_end: dict[str, float] = {}
    for item in selected:
        month_end[item["date"][:7]] = float(item["equity"])
    result = []
    for key, equity in month_end.items():
        result.append({"month": key, "return_pct": round((equity / prior - 1.0) * 100.0, 4)})
        prior = equity
    return result


def monthly_environment(dates, weights, state, replay, start: date) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "route_days": defaultdict(int),
            "ret20": [],
            "breadth": [],
            "small_edge": [],
            "realized_pnl": defaultdict(float),
        }
    )
    strategy_keys = ("trend", "fast", "range", "small", "crowd", "box")
    for index, trading_date in enumerate(dates):
        if trading_date < start:
            continue
        key = trading_date.isoformat()[:7]
        active = np.flatnonzero(weights[index] > 1e-9)
        route = strategy_keys[int(active[0])] if len(active) else "cash"
        bucket = buckets[key]
        bucket["route_days"][route] += 1
        cutoff = max(0, index - 1)
        bucket["ret20"].append(float(state.a500_return20[cutoff]))
        bucket["breadth"].append(float(state.breadth[cutoff]))
        bucket["small_edge"].append(float(state.small_edge_pct[cutoff]))
    for item in replay.get("transaction_details", []):
        if item.get("side") != "SELL":
            continue
        traded = date.fromisoformat(str(item["date"])[:10])
        if traded < start:
            continue
        buckets[traded.isoformat()[:7]]["realized_pnl"][str(item.get("strategy"))] += float(item.get("realized_pnl") or 0.0)
    output = []
    for month, bucket in sorted(buckets.items()):
        output.append(
            {
                "month": month,
                "route_days": dict(bucket["route_days"]),
                "average_a500_return20_pct": round(float(np.mean(bucket["ret20"])), 3),
                "average_breadth": round(float(np.mean(bucket["breadth"])), 4),
                "average_small_edge_pct": round(float(np.mean(bucket["small_edge"])), 3),
                "realized_pnl": {key: round(value, 2) for key, value in bucket["realized_pnl"].items()},
            }
        )
    return output


def main() -> int:
    market, dates, sources, base_weights = load_inputs()
    state = _build_state_timeline(dates, sources, market=market)
    guarded_weights, counts = apply_general_guards(base_weights, state, 2, 1)

    baseline = run_variant(
        CURRENT_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=base_weights,
        max_positions=18,
    )
    guarded = run_variant(
        CURRENT_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=guarded_weights,
        max_positions=18,
    )
    recent_idx = np.asarray([i for i, trading_date in enumerate(dates) if trading_date >= RECENT_START], dtype=int)
    recent_dates = tuple(dates[i] for i in recent_idx)
    recent_from_cash = run_variant(
        CURRENT_RULE,
        market=market,
        dates=recent_dates,
        source_results=sources,
        weights=guarded_weights[recent_idx],
        max_positions=18,
    )
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "recent_start": RECENT_START.isoformat(),
        "baseline_full": compact(baseline),
        "guarded_full": compact(guarded),
        "guard_activation": counts,
        "baseline_recent_continuous": stability_metrics(baseline["equity_curve"], start=RECENT_START),
        "guarded_recent_continuous": stability_metrics(guarded["equity_curve"], start=RECENT_START),
        "guarded_recent_from_cash": compact(recent_from_cash),
        "guarded_recent_transactions_by_strategy": transaction_attribution(guarded, RECENT_START),
        "guarded_recent_monthly": monthly(guarded["equity_curve"], RECENT_START),
        "guarded_recent_monthly_environment": monthly_environment(
            dates, guarded_weights, state, guarded, RECENT_START
        ),
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
