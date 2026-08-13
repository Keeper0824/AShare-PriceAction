from __future__ import annotations

import argparse
import json
import pickle
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for path in (ROOT, RESTORE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from audit_dynamic_router_transaction_replay import (  # noqa: E402
    KEYS as REPLAY_KEYS,
    ReplayPortfolio,
    _metrics,
    _prepared_events,
    _prices_for_row,
    _single_strategy_entry_blocked,
    _year_breakdown,
    run_replay,
)
from backtest_alternative_strategies_2018_2026 import build_market_timeline  # noqa: E402
from backtest_depressed_range_box_overlay_2018_2026 import (  # noqa: E402
    BoxOverlayParams,
    _overlay_weights,
)
from backtest_dynamic_strategy_router_2018_2026 import (  # noqa: E402
    KEYS,
    _build_state_timeline,
    _load_results,
)
from backtest_hierarchical_single_strategy_router_2018_2026 import (  # noqa: E402
    HierVariant,
    route_weights,
)


DENSE = RESTORE / "cache" / "hierarchical_router_dense_market_2012_2026.pkl"
STRICT = (
    RESTORE
    / "reports/experiments/hierarchical_single_strategy_router_2018_2026/"
    "strict_single_audit/strict_compliance/result.json"
)
BOX_INTEGRATION = (
    RESTORE
    / "reports/experiments/hierarchical_single_strategy_router_2018_2026/"
    "strict_single_audit/six_strategy_box_integration/result.json"
)
AUDIT = (
    RESTORE
    / "reports/experiments/hierarchical_single_strategy_router_2018_2026/"
    "strict_single_audit/six_strategy_box_integration/depressed_range_cash_gate/"
    "final_audit.json"
)
OUTPUT = ROOT / "reports" / "trend_exit_total_2018_2026.json"


@dataclass(frozen=True)
class ExitRule:
    name: str
    breakeven_r: float | None = None
    turnover_threshold: float | None = None
    turnover_filter: str = "plain"
    turnover_confirmation_days: int = 1
    turnover_min_gain_pct: float | None = None
    max_chase_pct: float | None = None
    hot_return5_pct: float | None = None
    hot_volume_ratio: float | None = None
    hot_ema_extension_atr: float | None = None
    hot_min_conditions: int = 1
    warm_chase_pct: float | None = None
    warm_return5_pct: float | None = None
    warm_volume_ratio: float | None = None
    warm_ema_extension_atr: float | None = None
    warm_min_conditions: int = 1
    entry_filters: tuple["StrategyEntryFilter", ...] = ()


@dataclass(frozen=True)
class StrategyEntryFilter:
    strategy: str
    hot_return5_pct: float | None = None
    max_chase_pct: float | None = None
    reference: str = "planned"
    max_chase_r: float | None = None
    max_reward_consumed_pct: float | None = None
    max_gap_atr: float | None = None


RULES = (
    ExitRule("baseline"),
    ExitRule("breakeven_1R", breakeven_r=1.0),
    ExitRule("turnover_20", turnover_threshold=20.0),
    ExitRule("turnover_25", turnover_threshold=25.0),
    ExitRule("turnover_30", turnover_threshold=30.0),
    ExitRule("breakeven_1R_turnover_20", breakeven_r=1.0, turnover_threshold=20.0),
    ExitRule("breakeven_1R_turnover_25", breakeven_r=1.0, turnover_threshold=25.0),
    ExitRule("breakeven_1R_turnover_30", breakeven_r=1.0, turnover_threshold=30.0),
)


def load_router_inputs() -> tuple[
    Any,
    tuple[date, ...],
    dict[str, dict[str, Any]],
    np.ndarray,
    list[str],
    Any,
    Any,
]:
    with DENSE.open("rb") as handle:
        payload = pickle.load(handle)
    market = payload.get("market") if isinstance(payload, dict) else payload
    integration = json.loads(BOX_INTEGRATION.read_text(encoding="utf-8"))
    variant = HierVariant(**integration["reference"]["variant_parameters"])

    previous = Path.cwd()
    try:
        # Archived research modules use paths relative to their original root.
        import os

        os.chdir(RESTORE)
        dates, source_results, _ = _load_results()
    finally:
        os.chdir(previous)

    state = _build_state_timeline(dates, source_results, market=market)
    timeline = build_market_timeline(market)
    base_weights, _switches, base_reasons = route_weights(variant, state, timeline)
    return market, dates, source_results, base_weights, base_reasons, state, timeline


def load_inputs() -> tuple[Any, tuple[date, ...], dict[str, dict[str, Any]], np.ndarray]:
    market, dates, source_results, base_weights, base_reasons, state, timeline = (
        load_router_inputs()
    )
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    params = BoxOverlayParams(**audit["gate_parameters"])
    gate_weights, _reasons, _switches, _signal_days = _overlay_weights(
        params,
        dates=dates,
        base_weights=base_weights,
        base_reasons=base_reasons,
        state=state,
        market_timeline=timeline,
        market=market,
    )
    cash_rows = gate_weights[:, KEYS.index("box")] > 1e-9
    gate_weights[cash_rows] = 0.0
    return market, dates, source_results, gate_weights


def baseline() -> dict[str, Any]:
    market, dates, source_results, weights = load_inputs()
    events = _prepared_events(source_results, dates)
    replay = run_replay(
        "baseline_405",
        type("Variant", (), {"key": "baseline_405"})(),
        max_positions=20,
        switch_mode="strict",
        dates=dates,
        weights=weights,
        events=events,
        market=market,
    )
    return replay


def _trend_signal_map(source_results: dict[str, dict[str, Any]]) -> dict[tuple[date, str], dict[str, Any]]:
    output: dict[tuple[date, str], dict[str, Any]] = {}
    for prediction in source_results["trend"].get("daily_predictions") or ():
        trading_date = date.fromisoformat(str(prediction["trade_date"]))
        for signal in prediction.get("signals") or ():
            output[(trading_date, str(signal["symbol"]))] = signal
    return output


def _strategy_signal_maps(
    source_results: dict[str, dict[str, Any]]
) -> dict[str, dict[tuple[date, str], dict[str, Any]]]:
    output: dict[str, dict[tuple[date, str], dict[str, Any]]] = {}
    for key in ("trend", "range", "fast"):
        mapped: dict[tuple[date, str], dict[str, Any]] = {}
        for prediction in source_results[key].get("daily_predictions") or ():
            trading_date = date.fromisoformat(str(prediction["trade_date"]))
            for signal in prediction.get("signals") or ():
                mapped[(trading_date, str(signal["symbol"]))] = signal
        output[key] = mapped
    return output


def _ema_at(values: np.ndarray, row: int, period: int = 20) -> float:
    start = max(0, row - 199)
    sample = np.asarray(values[start : row + 1], dtype=float)
    sample = sample[np.isfinite(sample) & (sample > 0)]
    if sample.size == 0:
        return 0.0
    alpha = 2.0 / (period + 1.0)
    value = float(sample[0])
    for current in sample[1:]:
        value = alpha * float(current) + (1.0 - alpha) * value
    return value


def _atr_at(market: Any, row: int, column: int, period: int = 14) -> float:
    start = max(1, row - period + 1)
    values: list[float] = []
    for current in range(start, row + 1):
        high = float(market.high[current, column])
        low = float(market.low[current, column])
        previous_close = float(market.close[current - 1, column])
        if all(np.isfinite(value) for value in (high, low, previous_close)):
            values.append(
                max(high - low, abs(high - previous_close), abs(low - previous_close))
            )
    return float(np.mean(values)) if values else 0.0


def _trend_entry_heat(
    signal: dict[str, Any], market: Any
) -> dict[str, float]:
    symbol = str(signal["symbol"])
    column = market.symbol_index.get(symbol)
    signal_date = date.fromisoformat(str(signal["signal_date"]))
    row = market.date_index.get(signal_date)
    if column is None or row is None:
        return {"return5_pct": 0.0, "volume_ratio": 0.0, "ema_extension_atr": 0.0}
    close = float(market.close[row, column])
    prior5 = float(market.close[max(0, row - 5), column])
    return5 = (close / prior5 - 1.0) * 100.0 if prior5 > 0 else 0.0
    ema20 = _ema_at(market.close[:, column], row, 20)
    atr14 = float(signal.get("atr14") or 0.0)
    extension = (close - ema20) / atr14 if atr14 > 0 and ema20 > 0 else 0.0
    return {
        "return5_pct": return5,
        "volume_ratio": float(signal.get("volume_ratio_20") or 0.0),
        "ema_extension_atr": extension,
    }


def run_variant(
    rule: ExitRule,
    *,
    market: Any,
    dates: tuple[date, ...],
    source_results: dict[str, dict[str, Any]],
    weights: np.ndarray,
    entry_scales: np.ndarray | None = None,
    portfolio_guard: dict[str, Any] | None = None,
    max_positions: int = 20,
) -> dict[str, Any]:
    events = _prepared_events(source_results, dates)
    signals = _trend_signal_map(source_results)
    signal_maps = _strategy_signal_maps(source_results)
    portfolio = ReplayPortfolio(max_positions=max_positions, switch_mode="strict")
    market_rows = {value: market.date_index[value] for value in dates}
    protection: dict[tuple[str, str], dict[str, Any]] = {}
    early_exit_count = 0
    turnover_exit_count = 0
    turnover_pending: set[tuple[str, str]] = set()
    turnover_streak: dict[tuple[str, str], int] = {}
    skipped_chase = 0
    skipped_hot = 0
    skipped_hot_details = {"return5": 0, "volume": 0, "ema_extension": 0}
    strategy_entry_skips: dict[str, dict[str, int]] = {
        item.strategy: {"hot": 0, "chase": 0} for item in rule.entry_filters
    }
    guard = dict(portfolio_guard or {})
    guard_peak = 200_000.0
    guard_loss_streak = 0
    guard_cooldown_until = -1
    guard_reduced_days = 0
    guard_cooldown_days = 0
    guard_triggers = 0

    for index, trading_date in enumerate(dates):
        prior_equity = (
            float(portfolio.equity_curve[-1]["equity"])
            if portfolio.equity_curve
            else 200_000.0
        )
        guard_peak = max(guard_peak, prior_equity)
        prior_drawdown_pct = (
            (1.0 - prior_equity / guard_peak) * 100.0 if guard_peak > 0 else 0.0
        )
        transaction_start = len(portfolio.transactions)
        row = market_rows[trading_date]
        held_symbols = portfolio.unique_symbols()
        opens = _prices_for_row(market, row, held_symbols, "open")
        prior_prices = _prices_for_row(market, max(0, row - 1), held_symbols, "close")
        portfolio.rebalance_down(weights[index], prior_prices, opens, trading_date)
        protection = {key: value for key, value in protection.items() if key in portfolio.positions}
        turnover_pending.intersection_update(portfolio.positions)
        turnover_streak = {
            key: value for key, value in turnover_streak.items() if key in portfolio.positions
        }

        # Turnover is confirmed only after T closes, so execute at T+1 open.
        for key in list(turnover_pending):
            position = portfolio.positions.get(key)
            if position is None or position.entry_date >= trading_date:
                turnover_pending.discard(key)
                continue
            day_open = opens.get(position.symbol)
            if day_open is None or day_open <= 0:
                continue
            portfolio.sell(
                key,
                float(day_open) * 0.9995,
                position.quantity,
                trading_date,
                f"前日换手率超过{float(rule.turnover_threshold or 0):g}%",
            )
            turnover_exit_count += 1
            turnover_pending.discard(key)
            protection.pop(key, None)

        # A protection signal observed at a prior close can execute from today's
        # open onward.  It never uses today's high to sell earlier on the same day.
        if rule.breakeven_r is not None:
            for key, state in list(protection.items()):
                position = portfolio.positions.get(key)
                if position is None or not state.get("armed") or position.entry_date >= trading_date:
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None:
                    continue
                low = float(market.low[row, column])
                day_open = float(market.open[row, column])
                stop = float(position.avg_cost)
                if np.isfinite(low) and low <= stop and np.isfinite(day_open) and day_open > 0:
                    reference = min(stop, day_open)
                    portfolio.sell(key, reference * 0.9995, position.quantity, trading_date, "趋势1R后成本保护")
                    early_exit_count += 1
                    protection.pop(key, None)

        day_events = events.get(trading_date, [])
        for event in day_events:
            if event["side"] != "SELL":
                continue
            key = (event["strategy"], event["symbol"])
            position = portfolio.positions.get(key)
            if position is None:
                continue
            fraction = float(event["sell_fraction"])
            quantity = position.quantity if fraction >= 0.999 else int(position.quantity * fraction / 100) * 100
            portfolio.sell(
                key,
                float(event["price"]),
                quantity,
                trading_date,
                f"源策略退出：{event['source_reason']}",
            )
            if key not in portfolio.positions:
                protection.pop(key, None)
                turnover_pending.discard(key)
                turnover_streak.pop(key, None)

        held_symbols = portfolio.unique_symbols()
        prices = _prices_for_row(market, max(0, row - 1), held_symbols, "close")
        equity = portfolio.equity(prices)
        desired = {
            REPLAY_KEYS[column]
            for column in range(len(REPLAY_KEYS))
            if float(weights[index, column]) > 1e-9
        }
        held_strategies = {position.strategy for position in portfolio.positions.values()}
        blocked = _single_strategy_entry_blocked("strict", desired, held_strategies)
        if blocked:
            portfolio.strict_entry_blocked_days += 1

        realized_today = [
            float(item["realized_pnl"])
            for item in portfolio.transactions[transaction_start:]
            if item.get("side") == "SELL" and item.get("realized_pnl") is not None
        ]
        if realized_today and guard.get("loss_streak_trigger"):
            if sum(realized_today) < 0:
                guard_loss_streak += 1
            else:
                guard_loss_streak = 0
            if guard_loss_streak >= int(guard["loss_streak_trigger"]):
                guard_cooldown_until = max(
                    guard_cooldown_until,
                    index + int(guard.get("loss_cooldown_days") or 0),
                )
                guard_loss_streak = 0
                guard_triggers += 1

        guard_scale = 1.0
        dd_threshold = guard.get("drawdown_threshold_pct")
        if dd_threshold is not None and prior_drawdown_pct >= float(dd_threshold):
            guard_scale = min(
                guard_scale, float(guard.get("drawdown_entry_scale", 1.0))
            )
            guard_reduced_days += 1
        if index <= guard_cooldown_until:
            guard_scale = min(
                guard_scale, float(guard.get("cooldown_entry_scale", 0.0))
            )
            guard_cooldown_days += 1
        for event in day_events:
            if event["side"] != "BUY" or blocked:
                continue
            strategy = str(event["strategy"])
            column = REPLAY_KEYS.index(strategy)
            weight = float(weights[index, column])
            if weight <= 1e-9:
                continue
            current_value = portfolio.strategy_value(strategy, prices)
            entry_scale = (
                float(entry_scales[index]) if entry_scales is not None else 1.0
            )
            entry_scale = min(entry_scale, guard_scale)
            budget = equity * weight * entry_scale
            target = min(
                max(0.0, budget - current_value),
                equity * weight * entry_scale * float(event["buy_fraction"]),
            )
            if target <= 0:
                continue
            key = (strategy, str(event["symbol"]))
            before = portfolio.positions.get(key)
            signal = (
                signal_maps.get(strategy, {}).get(
                    (trading_date, str(event["symbol"]))
                )
            )
            if strategy == "trend" and signal is not None:
                planned_entry = float(signal.get("entry") or 0.0)
                chase_pct = (
                    (float(event["price"]) / planned_entry - 1.0) * 100.0
                    if planned_entry > 0
                    else 0.0
                )
                heat = _trend_entry_heat(signal, market)
                warm_flags = []
                if rule.warm_return5_pct is not None:
                    warm_flags.append(
                        heat["return5_pct"] >= float(rule.warm_return5_pct)
                    )
                if rule.warm_volume_ratio is not None:
                    warm_flags.append(
                        heat["volume_ratio"] >= float(rule.warm_volume_ratio)
                    )
                if rule.warm_ema_extension_atr is not None:
                    warm_flags.append(
                        heat["ema_extension_atr"]
                        >= float(rule.warm_ema_extension_atr)
                    )
                warm = bool(warm_flags) and sum(warm_flags) >= min(
                    max(1, int(rule.warm_min_conditions)), len(warm_flags)
                )
                chase_limit = (
                    float(rule.warm_chase_pct)
                    if warm and rule.warm_chase_pct is not None
                    else rule.max_chase_pct
                )
                if (
                    chase_limit is not None
                    and chase_pct > float(chase_limit)
                ):
                    skipped_chase += 1
                    continue
                hot_flags = []
                if rule.hot_return5_pct is not None:
                    flag = heat["return5_pct"] >= float(rule.hot_return5_pct)
                    hot_flags.append(flag)
                    skipped_hot_details["return5"] += int(flag)
                if rule.hot_volume_ratio is not None:
                    flag = heat["volume_ratio"] >= float(rule.hot_volume_ratio)
                    hot_flags.append(flag)
                    skipped_hot_details["volume"] += int(flag)
                if rule.hot_ema_extension_atr is not None:
                    flag = heat["ema_extension_atr"] >= float(
                        rule.hot_ema_extension_atr
                    )
                    hot_flags.append(flag)
                    skipped_hot_details["ema_extension"] += int(flag)
                if hot_flags and sum(hot_flags) >= min(
                    max(1, int(rule.hot_min_conditions)), len(hot_flags)
                ):
                    skipped_hot += 1
                    continue
            entry_filter = next(
                (
                    item
                    for item in rule.entry_filters
                    if item.strategy == strategy
                ),
                None,
            )
            if entry_filter is not None:
                market_row = market_rows[trading_date]
                column_index = market.symbol_index.get(str(event["symbol"]))
                if column_index is not None:
                    feature_row = max(0, market_row - 1)
                    close_now = float(market.close[feature_row, column_index])
                    close_5 = float(
                        market.close[max(0, feature_row - 5), column_index]
                    )
                    return5_pct = (
                        (close_now / close_5 - 1.0) * 100.0
                        if close_5 > 0 and np.isfinite(close_5)
                        else 0.0
                    )
                    if (
                        entry_filter.hot_return5_pct is not None
                        and return5_pct >= float(entry_filter.hot_return5_pct)
                    ):
                        strategy_entry_skips[strategy]["hot"] += 1
                        continue
                    if entry_filter.max_chase_pct is not None:
                        if entry_filter.reference == "planned" and signal is not None:
                            reference_price = float(signal.get("entry") or 0.0)
                        else:
                            reference_price = close_now
                        chase_pct = (
                            (float(event["price"]) / reference_price - 1.0) * 100.0
                            if reference_price > 0
                            else 0.0
                        )
                        if chase_pct > float(entry_filter.max_chase_pct):
                            strategy_entry_skips[strategy]["chase"] += 1
                            continue
                    if signal is not None and entry_filter.max_chase_r is not None:
                        planned = float(signal.get("entry") or 0.0)
                        stop = float(signal.get("stop") or 0.0)
                        initial_risk = planned - stop
                        chase_r = (
                            (float(event["price"]) - planned) / initial_risk
                            if initial_risk > 0
                            else 0.0
                        )
                        if chase_r > float(entry_filter.max_chase_r):
                            strategy_entry_skips[strategy]["chase"] += 1
                            continue
                    if (
                        signal is not None
                        and entry_filter.max_reward_consumed_pct is not None
                    ):
                        planned = float(signal.get("entry") or 0.0)
                        target1 = float(signal.get("target1") or 0.0)
                        reward = target1 - planned
                        consumed = (
                            (float(event["price"]) - planned) / reward * 100.0
                            if reward > 0
                            else 0.0
                        )
                        if consumed > float(entry_filter.max_reward_consumed_pct):
                            strategy_entry_skips[strategy]["chase"] += 1
                            continue
                    if entry_filter.max_gap_atr is not None:
                        atr = (
                            float(signal.get("atr14") or 0.0)
                            if signal is not None
                            else _atr_at(market, feature_row, column_index)
                        )
                        gap_atr = (
                            (float(event["price"]) - close_now) / atr
                            if atr > 0
                            else 0.0
                        )
                        if gap_atr > float(entry_filter.max_gap_atr):
                            strategy_entry_skips[strategy]["chase"] += 1
                            continue
            portfolio.buy(
                strategy,
                str(event["symbol"]),
                str(event["name"]),
                float(event["price"]),
                target,
                trading_date,
                f"源策略新信号：{event['source_reason']}",
            )
            after = portfolio.positions.get(key)
            if strategy == "trend" and before is None and after is not None:
                signal = signals.get((trading_date, after.symbol))
                if signal is not None:
                    initial_risk = float(after.avg_cost) - float(signal["stop"])
                    if initial_risk > 0:
                        protection[key] = {
                            "trigger": float(after.avg_cost) + float(rule.breakeven_r or 0) * initial_risk,
                            "armed": False,
                        }

        # End-of-day observation: activate protection for subsequent sessions.
        if rule.breakeven_r is not None:
            for key, state in protection.items():
                position = portfolio.positions.get(key)
                if position is None or state.get("armed"):
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None:
                    continue
                high = float(market.high[row, column])
                if np.isfinite(high) and high >= float(state["trigger"]):
                    state["armed"] = True

        if rule.turnover_threshold is not None:
            for key, position in portfolio.positions.items():
                if position.strategy != "trend" or position.entry_date >= trading_date:
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None:
                    continue
                amount = float(market.amount[row, column])
                cap = float(market.cap[row, column])
                turnover = amount / cap * 100.0 if np.isfinite(amount) and np.isfinite(cap) and cap > 0 else 0.0
                day_open = float(market.open[row, column])
                day_high = float(market.high[row, column])
                day_low = float(market.low[row, column])
                day_close = float(market.close[row, column])
                previous_close = (
                    float(market.close[row - 1, column]) if row > 0 else day_close
                )
                recent = np.asarray(market.close[max(0, row - 4) : row + 1, column], dtype=float)
                finite_recent = recent[np.isfinite(recent) & (recent > 0)]
                ma5 = float(finite_recent.mean()) if finite_recent.size else day_close
                day_range = max(0.0, day_high - day_low)
                upper_shadow = max(0.0, day_high - max(day_open, day_close))
                filter_pass = {
                    "plain": True,
                    "close_down": day_close <= previous_close,
                    "bear_candle": day_close <= day_open,
                    "weak_close": day_close <= day_low + 0.5 * max(0.0, day_high - day_low),
                    "below_ma5": day_close < ma5,
                    "down_and_below_ma5": day_close <= previous_close and day_close < ma5,
                    "upper_shadow": day_range > 0 and upper_shadow >= 0.35 * day_range,
                    "distribution": (
                        day_range > 0
                        and day_close <= previous_close
                        and day_close <= day_low + 0.6 * day_range
                    ),
                }.get(rule.turnover_filter, False)
                gain_pct = (
                    (day_close / float(position.avg_cost) - 1.0) * 100.0
                    if float(position.avg_cost) > 0
                    else -999.0
                )
                gain_pass = (
                    rule.turnover_min_gain_pct is None
                    or gain_pct >= float(rule.turnover_min_gain_pct)
                )
                qualifies = (
                    turnover >= float(rule.turnover_threshold)
                    and filter_pass
                    and gain_pass
                )
                if qualifies:
                    turnover_streak[key] = turnover_streak.get(key, 0) + 1
                else:
                    turnover_streak[key] = 0
                if turnover_streak[key] >= max(1, int(rule.turnover_confirmation_days)):
                    turnover_pending.add(key)
                    turnover_streak[key] = 0

        portfolio.mark(trading_date, _prices_for_row(market, row, portfolio.unique_symbols(), "close"))

    metrics = _metrics(portfolio.equity_curve)
    realized = [
        float(item["realized_pnl"])
        for item in portfolio.transactions
        if item.get("side") == "SELL" and item.get("realized_pnl") is not None
    ]
    profit = sum(value for value in realized if value > 0)
    loss = -sum(value for value in realized if value < 0)
    return {
        "name": rule.name,
        **metrics,
        "transactions": len(portfolio.transactions),
        "realized_sell_batches": len(realized),
        "realized_exit_win_rate_pct": round(sum(value > 0 for value in realized) / len(realized) * 100, 3),
        "realized_profit_factor": round(profit / loss, 4) if loss else 0.0,
        "forced_sells": portfolio.forced_sells,
        "strict_entry_blocked_days": portfolio.strict_entry_blocked_days,
        "skipped_buys": portfolio.skipped_buys,
        "trend_early_exits": early_exit_count,
        "trend_turnover_exits": turnover_exit_count,
        "trend_skipped_chase": skipped_chase,
        "trend_skipped_hot": skipped_hot,
        "trend_hot_flag_counts": skipped_hot_details,
        "strategy_entry_skips": strategy_entry_skips,
        "portfolio_guard": guard,
        "portfolio_guard_reduced_days": guard_reduced_days,
        "portfolio_guard_cooldown_days": guard_cooldown_days,
        "portfolio_guard_triggers": guard_triggers,
        "rule": {
            "breakeven_r": rule.breakeven_r,
            "turnover_threshold": rule.turnover_threshold,
            "turnover_filter": rule.turnover_filter,
            "turnover_confirmation_days": rule.turnover_confirmation_days,
            "turnover_min_gain_pct": rule.turnover_min_gain_pct,
            "max_chase_pct": rule.max_chase_pct,
            "hot_return5_pct": rule.hot_return5_pct,
            "hot_volume_ratio": rule.hot_volume_ratio,
            "hot_ema_extension_atr": rule.hot_ema_extension_atr,
            "hot_min_conditions": rule.hot_min_conditions,
            "warm_chase_pct": rule.warm_chase_pct,
            "warm_return5_pct": rule.warm_return5_pct,
            "warm_volume_ratio": rule.warm_volume_ratio,
            "warm_ema_extension_atr": rule.warm_ema_extension_atr,
            "warm_min_conditions": rule.warm_min_conditions,
            "entry_filters": [
                {
                    "strategy": item.strategy,
                    "hot_return5_pct": item.hot_return5_pct,
                    "max_chase_pct": item.max_chase_pct,
                    "reference": item.reference,
                    "max_chase_r": item.max_chase_r,
                    "max_reward_consumed_pct": item.max_reward_consumed_pct,
                    "max_gap_atr": item.max_gap_atr,
                }
                for item in rule.entry_filters
            ],
        },
        "year_breakdown": _year_breakdown(portfolio.equity_curve),
        "equity_curve": portfolio.equity_curve,
        "transaction_details": portfolio.transactions,
    }


def compact(replay: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in replay.items()
        if key not in {"equity_curve", "transaction_details"}
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()
    market, dates, source_results, weights = load_inputs()
    events = _prepared_events(source_results, dates)
    replay = run_replay(
        "baseline_405",
        type("Variant", (), {"key": "baseline_405"})(),
        max_positions=20,
        switch_mode="strict",
        dates=dates,
        weights=weights,
        events=events,
        market=market,
    )
    results = [] if args.baseline_only else [run_variant(rule, market=market, dates=dates, source_results=source_results, weights=weights) for rule in RULES[1:]]
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "period": {"start": replay["equity_curve"][0]["date"], "end": replay["equity_curve"][-1]["date"]},
        "baseline": compact(replay),
        "variants": [compact(item) for item in results],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
