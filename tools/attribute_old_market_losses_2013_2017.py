from __future__ import annotations

import json
import pickle
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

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
OUTPUT = ROOT / "reports" / "old_market_loss_attribution_2013_2017.json"
SOURCE_PATHS = {
    "trend": SOURCE_ROOT / "trend8/full_winner/result.json",
    "fast": SOURCE_ROOT / "fast_range/runs/fast_breakout/result.json",
    "range": SOURCE_ROOT / "fast_range/runs/range_rotation/result.json",
    "small": SOURCE_ROOT / "small/result.json",
    "crowd": SOURCE_ROOT / "crowd/result.json",
    "box": SOURCE_ROOT / "box/result.json",
}
TARGET_YEARS = {2013, 2015, 2017}


def load_old() -> tuple[Any, tuple[date, ...], dict[str, dict[str, Any]], Any, Any, np.ndarray]:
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
    state = _build_state_timeline(dates, source_results, market=market)
    timeline = build_market_timeline(market)
    integration = json.loads(BOX_INTEGRATION.read_text(encoding="utf-8"))
    variant = HierVariant(**integration["reference"]["variant_parameters"])
    base_weights, _, reasons = route_weights(variant, state, timeline)
    params = BoxOverlayParams(
        ma_days=250,
        ma_gap_max_pct=-2.0,
        return20_max_pct=8.0,
        breadth_max=1.0,
        eligible_base="all_side",
        confirmation_days=5,
        box_scale=1.0,
    )
    weights, _, _, _ = _overlay_weights(
        params,
        dates=dates,
        base_weights=base_weights,
        base_reasons=reasons,
        state=state,
        market_timeline=timeline,
        market=market,
    )
    cash_rows = weights[:, KEYS.index("box")] > 1e-9
    weights[cash_rows] = 0.0
    return market, dates, source_results, state, timeline, weights


def regime_at(state: Any, index: int) -> str:
    cutoff = max(0, index - 1)
    if bool(state.systemic_bear[cutoff]):
        return "systemic_bear"
    if bool(state.transition[cutoff]):
        return "transition"
    if bool(state.bull_current[cutoff]):
        return "strong_bull"
    if bool(state.range_market[cutoff]):
        return "range_market"
    if bool(state.fast_block[cutoff]):
        return "fragile_or_fast_block"
    return "ordinary_sideways"


def active_route(row: np.ndarray) -> str:
    active = np.flatnonzero(row > 1e-9)
    return KEYS[int(active[0])] if len(active) else "cash"


def add_bucket(bucket: dict[str, dict[str, float]], key: str, pnl: float) -> None:
    item = bucket.setdefault(key, {"sell_batches": 0, "wins": 0, "losses": 0, "realized_pnl": 0.0, "profit": 0.0, "loss": 0.0})
    item["sell_batches"] += 1
    item["wins"] += int(pnl > 0)
    item["losses"] += int(pnl < 0)
    item["realized_pnl"] += pnl
    item["profit"] += max(0.0, pnl)
    item["loss"] += max(0.0, -pnl)


def finish_bucket(bucket: dict[str, dict[str, float]]) -> dict[str, dict[str, Any]]:
    output = {}
    for key, item in bucket.items():
        batches = int(item["sell_batches"])
        loss = float(item["loss"])
        output[key] = {
            "sell_batches": batches,
            "win_rate_pct": round(float(item["wins"]) / batches * 100.0, 3) if batches else 0.0,
            "realized_pnl": round(float(item["realized_pnl"]), 2),
            "profit_factor": round(float(item["profit"]) / loss, 4) if loss else 0.0,
            "gross_profit": round(float(item["profit"]), 2),
            "gross_loss": round(loss, 2),
        }
    return dict(sorted(output.items(), key=lambda pair: pair[1]["realized_pnl"]))


def main() -> int:
    market, dates, source_results, state, timeline, weights = load_old()
    indices = np.asarray([i for i, value in enumerate(dates) if 2013 <= value.year <= 2017], dtype=int)
    segment_dates = tuple(dates[i] for i in indices)
    replay = run_variant(
        CURRENT_RULE,
        market=market,
        dates=segment_dates,
        source_results=source_results,
        weights=weights[indices],
        max_positions=18,
    )
    global_index = {value: index for index, value in enumerate(dates)}
    by_year_strategy: dict[int, dict[str, dict[str, float]]] = defaultdict(dict)
    by_year_regime: dict[int, dict[str, dict[str, float]]] = defaultdict(dict)
    by_year_strategy_regime: dict[int, dict[str, dict[str, float]]] = defaultdict(dict)
    by_year_reason: dict[int, dict[str, dict[str, float]]] = defaultdict(dict)
    buys: dict[tuple[str, str], list[tuple[date, int]]] = defaultdict(list)
    sell_details = []
    for txn in replay["transaction_details"]:
        trading_date = date.fromisoformat(str(txn["date"])[:10])
        key = (str(txn["strategy"]), str(txn["symbol"]))
        if txn["side"] == "BUY":
            buys[key].append((trading_date, int(txn["quantity"])))
            continue
        pnl = float(txn.get("realized_pnl") or 0.0)
        quantity = int(txn["quantity"])
        remaining = quantity
        origins = buys[key]
        weighted_index = 0.0
        matched = 0
        while remaining > 0 and origins:
            entry_date, entry_quantity = origins[0]
            used = min(remaining, entry_quantity)
            weighted_index += global_index[entry_date] * used
            matched += used
            remaining -= used
            entry_quantity -= used
            if entry_quantity <= 0:
                origins.pop(0)
            else:
                origins[0] = (entry_date, entry_quantity)
        entry_index = int(round(weighted_index / matched)) if matched else global_index[trading_date]
        entry_regime = regime_at(state, entry_index)
        strategy = str(txn["strategy"])
        reason = str(txn.get("reason") or "unknown")
        if "TP1" in reason:
            reason_group = "TP1"
        elif "TP2" in reason:
            reason_group = "TP2"
        elif "绛栫暐鍒囨崲" in reason:
            reason_group = "route_switch_forced"
        elif "1R" in reason:
            reason_group = "trend_cost_protection"
        else:
            reason_group = reason[-24:]
        year = trading_date.year
        add_bucket(by_year_strategy[year], strategy, pnl)
        add_bucket(by_year_regime[year], entry_regime, pnl)
        add_bucket(by_year_strategy_regime[year], f"{strategy}|{entry_regime}", pnl)
        add_bucket(by_year_reason[year], reason_group, pnl)
        if year in TARGET_YEARS:
            sell_details.append(
                {
                    "date": trading_date.isoformat(),
                    "strategy": strategy,
                    "entry_regime": entry_regime,
                    "quantity": quantity,
                    "realized_pnl": round(pnl, 2),
                    "reason_group": reason_group,
                }
            )

    curve = replay["equity_curve"]
    daily_by_year_regime: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    daily_by_year_route: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    previous = 200_000.0
    for local_index, point in enumerate(curve):
        trading_date = date.fromisoformat(point["date"])
        equity = float(point["equity"])
        pnl = equity - previous
        global_row = indices[local_index]
        daily_by_year_regime[trading_date.year][regime_at(state, global_row)] += pnl
        daily_by_year_route[trading_date.year][active_route(weights[global_row])] += pnl
        previous = equity

    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": segment_dates[0].isoformat(), "end": segment_dates[-1].isoformat()},
        "headline": {key: replay[key] for key in ("total_return_pct", "annualized_pct", "max_drawdown_pct", "realized_exit_win_rate_pct", "realized_profit_factor")},
        "stability": stability_metrics(curve),
        "year_breakdown": replay["year_breakdown"],
        "realized_by_year_strategy": {str(y): finish_bucket(v) for y, v in by_year_strategy.items()},
        "realized_by_year_entry_regime": {str(y): finish_bucket(v) for y, v in by_year_regime.items()},
        "realized_by_year_strategy_and_entry_regime": {str(y): finish_bucket(v) for y, v in by_year_strategy_regime.items()},
        "realized_by_year_exit_reason": {str(y): finish_bucket(v) for y, v in by_year_reason.items()},
        "mark_to_market_pnl_by_year_regime": {str(y): {k: round(v, 2) for k, v in sorted(items.items(), key=lambda pair: pair[1])} for y, items in daily_by_year_regime.items()},
        "mark_to_market_pnl_by_year_active_route": {str(y): {k: round(v, 2) for k, v in sorted(items.items(), key=lambda pair: pair[1])} for y, items in daily_by_year_route.items()},
        "worst_sell_batches": sorted(sell_details, key=lambda item: item["realized_pnl"])[:100],
    }
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("headline", "year_breakdown", "realized_by_year_strategy", "realized_by_year_entry_regime", "mark_to_market_pnl_by_year_active_route")}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
