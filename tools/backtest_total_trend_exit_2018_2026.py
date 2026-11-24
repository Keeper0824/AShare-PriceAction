from __future__ import annotations

import argparse
import json
import pickle
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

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
from ma_scale_exit_helpers import (  # noqa: E402
    is_profit_taking_exit as _is_profit_taking_exit,
    ma_partial_quantity as _ma_partial_quantity,
    ma_reentry_day_number as _ma_reentry_day_number,
    ma_reentry_expiry_index as _ma_reentry_expiry_index,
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
    volume_stagnation_ratio: float | None = None
    volume_stagnation_baseline_days: int = 20
    volume_stagnation_min_return_pct: float = -2.0
    volume_stagnation_max_return_pct: float = 2.0
    volume_stagnation_min_high_return_pct: float | None = None
    volume_stagnation_max_close_location: float | None = 0.65
    volume_stagnation_min_gain_pct: float = 5.0
    volume_stagnation_confirmation_days: int = 1
    volume_stagnation_sell_fraction: float = 1.0
    volume_stagnation_strategies: tuple[str, ...] = ("trend",)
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
    switch_mode: str = "strict",
    initial_cash: float = 200_000.0,
    new_board_risk_cap_pct: float | None = None,
    new_board_max_allocation_pct: float | None = None,
    adverse_slippage_bps: float = 0.0,
    entry_gate: Callable[[str, date, str], bool] | None = None,
    entry_priority: Callable[[str, date, str], float] | None = None,
    entry_fraction: Callable[[str, date, str, float], float] | None = None,
    strategy_max_positions: dict[str, int] | None = None,
    max_position_fraction: float | None = None,
    trend_tail_ma_period: int | None = None,
    trend_tail_partial_pct: float = 0.0,
    trend_profit_trail_activate_pct: float | None = None,
    trend_profit_trail_giveback_pct: float | None = None,
    ma_scale_strategies: tuple[str, ...] = (),
    ma_scale_fast_period: int = 5,
    ma_scale_slow_period: int = 10,
    ma_scale_partial_fraction: float = 0.5,
    ma_scale_reentry: bool = True,
    ma_scale_replace_profit_exits: bool = False,
    ma_scale_fast_full_exit: bool = False,
    ma_fast_reentry_window_days: int = 0,
    ma_fast_reentry_max_chase_pct: float | None = None,
) -> dict[str, Any]:
    events = _prepared_events(source_results, dates)
    signals = _trend_signal_map(source_results)
    signal_maps = _strategy_signal_maps(source_results)
    portfolio = ReplayPortfolio(
        max_positions=max_positions,
        switch_mode=switch_mode,
        initial_cash=initial_cash,
    )
    market_rows = {value: market.date_index[value] for value in dates}
    protection: dict[tuple[str, str], dict[str, Any]] = {}
    early_exit_count = 0
    turnover_exit_count = 0
    turnover_pending: set[tuple[str, str]] = set()
    turnover_streak: dict[tuple[str, str], int] = {}
    stagnation_pending: dict[tuple[str, str], float] = {}
    stagnation_streak: dict[tuple[str, str], int] = {}
    stagnation_exit_count = 0
    stagnation_partial_count = 0
    tail_state: dict[tuple[str, str], dict[str, Any]] = {}
    tail_pending: dict[tuple[str, str], dict[str, Any]] = {}
    tail_exit_count = 0
    tail_partial_count = 0
    profit_trail_state: dict[tuple[str, str], dict[str, Any]] = {}
    profit_trail_exits = 0
    ma_scale_targets = set(ma_scale_strategies)
    ma_scale_state: dict[tuple[str, str], dict[str, Any]] = {}
    ma_scale_pending: dict[tuple[str, str], dict[str, Any]] = {}
    # A full MA5 exit deliberately removes the live position, so its reclaim
    # context must survive outside ``ma_scale_state``.  The expiry is expressed
    # in timeline indexes (trading sessions), never in scans or wall-clock days.
    ma_fast_reentry_watch: dict[tuple[str, str], dict[str, Any]] = {}
    ma_fast_reentry_pending: dict[tuple[str, str], dict[str, Any]] = {}
    ma_scale_stats: dict[str, dict[str, int]] = {
        strategy: {
            "ma5_half_sells": 0,
            "ma10_full_sells": 0,
            "ma_fast_full_sells": 0,
            "ma5_rebuys": 0,
            "partial_unavailable": 0,
            "rebuy_skipped_budget": 0,
            "fast_reentry_signals": 0,
            "fast_reentry_buys": 0,
            "fast_reentry_expired": 0,
            "fast_reentry_cancelled_route": 0,
            "fast_reentry_cancelled_source": 0,
            "fast_reentry_skipped_chase": 0,
            "fast_reentry_skipped_budget": 0,
        }
        for strategy in sorted(ma_scale_targets)
    }
    skipped_chase = 0
    skipped_hot = 0
    new_board_risk_reduced = 0
    new_board_risk_skipped = 0
    entry_gate_skips = 0
    entry_gate_strategy_skips: dict[str, int] = {}
    strategy_position_limit_skips: dict[str, int] = {}
    skipped_hot_details = {"return5": 0, "volume": 0, "ema_extension": 0}
    strategy_entry_skips: dict[str, dict[str, int]] = {
        item.strategy: {"hot": 0, "chase": 0} for item in rule.entry_filters
    }
    guard = dict(portfolio_guard or {})
    guard_peak = initial_cash
    guard_loss_streak = 0
    guard_cooldown_until = -1
    guard_reduced_days = 0
    guard_cooldown_days = 0
    guard_triggers = 0

    for index, trading_date in enumerate(dates):
        prior_equity = (
            float(portfolio.equity_curve[-1]["equity"])
            if portfolio.equity_curve
            else initial_cash
        )
        guard_peak = max(guard_peak, prior_equity)
        prior_drawdown_pct = (
            (1.0 - prior_equity / guard_peak) * 100.0 if guard_peak > 0 else 0.0
        )
        transaction_start = len(portfolio.transactions)
        row = market_rows[trading_date]
        day_events = events.get(trading_date, [])
        source_sell_keys = {
            (str(event["strategy"]), str(event["symbol"]))
            for event in day_events
            if event["side"] == "SELL"
        }
        held_symbols = portfolio.unique_symbols()
        opens = _prices_for_row(market, row, held_symbols, "open")
        if adverse_slippage_bps > 0:
            opens = {
                symbol: price * (1.0 - float(adverse_slippage_bps) / 10_000.0)
                for symbol, price in opens.items()
            }
        prior_prices = _prices_for_row(market, max(0, row - 1), held_symbols, "close")
        portfolio.rebalance_down(weights[index], prior_prices, opens, trading_date)
        protection = {key: value for key, value in protection.items() if key in portfolio.positions}
        turnover_pending.intersection_update(portfolio.positions)
        turnover_streak = {
            key: value for key, value in turnover_streak.items() if key in portfolio.positions
        }
        stagnation_pending = {
            key: value for key, value in stagnation_pending.items() if key in portfolio.positions
        }
        stagnation_streak = {
            key: value for key, value in stagnation_streak.items() if key in portfolio.positions
        }
        tail_state = {
            key: value for key, value in tail_state.items() if key in portfolio.positions
        }
        tail_pending = {
            key: value for key, value in tail_pending.items() if key in portfolio.positions
        }
        profit_trail_state = {
            key: value for key, value in profit_trail_state.items() if key in portfolio.positions
        }
        ma_scale_state = {
            key: value for key, value in ma_scale_state.items() if key in portfolio.positions
        }
        ma_scale_pending = {
            key: value for key, value in ma_scale_pending.items() if key in portfolio.positions
        }

        # A frozen source exit invalidates the old trade thesis.  It must also
        # cancel a no-position MA5 reclaim watch; otherwise a later reclaim
        # could resurrect a trade after its source strategy had already exited.
        for key in source_sell_keys:
            watch = ma_fast_reentry_watch.pop(key, None)
            pending = ma_fast_reentry_pending.pop(key, None)
            if (watch is not None or pending is not None) and key[0] in ma_scale_stats:
                ma_scale_stats[key[0]]["fast_reentry_cancelled_source"] += 1

        # Reclaim orders are also T-close decisions executing from T+1 open.
        # They bypass a *fresh* full score only because the original trade had
        # already passed it; routing, position count, cash and sleeve budget
        # are rechecked at execution time.
        for key, pending_reentry in list(ma_fast_reentry_pending.items()):
            strategy, symbol = key
            stats = ma_scale_stats[strategy]
            watch = ma_fast_reentry_watch.get(key)
            strategy_column = REPLAY_KEYS.index(strategy)
            if (
                watch is None
                or key in portfolio.positions
                or float(weights[index, strategy_column]) <= 1e-9
            ):
                if watch is not None and float(weights[index, strategy_column]) <= 1e-9:
                    stats["fast_reentry_cancelled_route"] += 1
                ma_fast_reentry_pending.pop(key, None)
                ma_fast_reentry_watch.pop(key, None)
                continue
            column = market.symbol_index.get(symbol)
            if column is None:
                continue
            raw_open = float(market.open[row, column])
            signal_close = float(pending_reentry.get("signal_close") or 0.0)
            if not np.isfinite(raw_open) or raw_open <= 0:
                continue
            chase_pct = (
                (raw_open / signal_close - 1.0) * 100.0
                if signal_close > 0
                else 0.0
            )
            if (
                ma_fast_reentry_max_chase_pct is not None
                and chase_pct > float(ma_fast_reentry_max_chase_pct)
            ):
                stats["fast_reentry_skipped_chase"] += 1
                ma_fast_reentry_pending.pop(key, None)
                ma_fast_reentry_watch.pop(key, None)
                continue
            held_strategies = {
                position.strategy for position in portfolio.positions.values()
            }
            desired = {
                REPLAY_KEYS[column_index]
                for column_index in range(len(REPLAY_KEYS))
                if float(weights[index, column_index]) > 1e-9
            }
            if _single_strategy_entry_blocked(switch_mode, desired, held_strategies):
                stats["fast_reentry_skipped_budget"] += 1
                # Keep the order pending only within the original reclaim
                # window; strict cleanup may finish on a following session.
                if index > int(watch["expires_index"]):
                    ma_fast_reentry_pending.pop(key, None)
                    ma_fast_reentry_watch.pop(key, None)
                continue
            buy_price = (
                raw_open
                * 1.0005
                * (1.0 + max(0.0, float(adverse_slippage_bps)) / 10_000.0)
            )
            prior_value_prices = _prices_for_row(
                market, max(0, row - 1), portfolio.unique_symbols(), "close"
            )
            equity_now = portfolio.equity(prior_value_prices)
            strategy_budget = equity_now * float(weights[index, strategy_column])
            strategy_room = max(
                0.0,
                strategy_budget - portfolio.strategy_value(strategy, prior_value_prices),
            )
            requested_value = max(0, int(watch.get("sold_quantity") or 0)) * buy_price
            target = min(requested_value, strategy_room)
            if max_position_fraction is not None:
                target = min(target, equity_now * float(max_position_fraction))
            before_transactions = len(portfolio.transactions)
            if target > 0:
                portfolio.buy(
                    strategy,
                    symbol,
                    str(watch.get("name") or symbol),
                    buy_price,
                    target,
                    trading_date,
                    f"MA{max(2, int(ma_scale_fast_period))}清仓后"
                    f"{int(watch.get('days_after_exit') or 0)}日内重新站回，回补原仓",
                )
            position = portfolio.positions.get(key)
            if len(portfolio.transactions) > before_transactions and position is not None:
                portfolio.transactions[-1]["overlay"] = "ma_fast_reclaim"
                portfolio.transactions[-1]["signal_date"] = str(
                    pending_reentry.get("signal_date") or ""
                )
                portfolio.transactions[-1]["score_policy"] = "reuse_original_qualified_context"
                portfolio.transactions[-1]["reentry_days_after_exit"] = int(
                    watch.get("days_after_exit") or 0
                )
                portfolio.transactions[-1]["reentry_window_days"] = int(
                    ma_fast_reentry_window_days
                )
                stats["fast_reentry_buys"] += 1
                ma_scale_state[key] = {
                    "half_out": False,
                    "sold_quantity": 0,
                    "above_fast": True,
                    "stop": float(watch.get("stop") or 0.0),
                    "target1": float(watch.get("target1") or 0.0),
                }
                if strategy == "trend":
                    stop = float(watch.get("stop") or 0.0)
                    initial_risk = float(position.avg_cost) - stop
                    if rule.breakeven_r is not None and initial_risk > 0:
                        protection[key] = {
                            "trigger": float(position.avg_cost)
                            + float(rule.breakeven_r) * initial_risk,
                            "armed": False,
                        }
                    if trend_tail_ma_period is not None and stop > 0:
                        tail_state[key] = {
                            "target1": float(watch.get("target1") or 0.0),
                            "stop": stop,
                            "armed": False,
                            "partial_done": False,
                        }
                    if (
                        trend_profit_trail_activate_pct is not None
                        and trend_profit_trail_giveback_pct is not None
                    ):
                        profit_trail_state[key] = {
                            "avg_cost": float(position.avg_cost),
                            "high_water": float(position.avg_cost),
                            "active": False,
                            "stop": 0.0,
                        }
            else:
                stats["fast_reentry_skipped_budget"] += 1
            ma_fast_reentry_pending.pop(key, None)
            ma_fast_reentry_watch.pop(key, None)

        # MA decisions are made from T's completed close and execute from the
        # next tradable open.  Rebalancing/state exits remain higher priority.
        ma_sold_today: set[tuple[str, str]] = set()
        for key, pending_ma in list(ma_scale_pending.items()):
            position = portfolio.positions.get(key)
            state_item = ma_scale_state.get(key)
            if position is None or state_item is None or position.entry_date >= trading_date:
                ma_scale_pending.pop(key, None)
                continue
            column = market.symbol_index.get(position.symbol)
            if column is None:
                continue
            raw_open = float(market.open[row, column])
            if not np.isfinite(raw_open) or raw_open <= 0:
                continue
            kind = str(pending_ma.get("kind") or "full")
            signal_date = str(pending_ma.get("signal_date") or "")
            stats = ma_scale_stats[position.strategy]
            if kind == "rebuy":
                if not bool(state_item.get("half_out")):
                    ma_scale_pending.pop(key, None)
                    continue
                strategy_column = REPLAY_KEYS.index(position.strategy)
                if float(weights[index, strategy_column]) <= 1e-9:
                    stats["rebuy_skipped_budget"] += 1
                    ma_scale_pending.pop(key, None)
                    continue
                buy_price = (
                    raw_open
                    * 1.0005
                    * (1.0 + max(0.0, float(adverse_slippage_bps)) / 10_000.0)
                )
                requested_quantity = max(0, int(state_item.get("sold_quantity") or 0))
                requested_value = requested_quantity * buy_price
                prior_value_prices = _prices_for_row(
                    market, max(0, row - 1), portfolio.unique_symbols(), "close"
                )
                equity_now = portfolio.equity(prior_value_prices)
                strategy_budget = equity_now * float(weights[index, strategy_column])
                strategy_room = max(
                    0.0,
                    strategy_budget
                    - portfolio.strategy_value(position.strategy, prior_value_prices),
                )
                target = min(requested_value, strategy_room)
                if max_position_fraction is not None:
                    existing_value = position.quantity * prior_value_prices.get(
                        position.symbol, position.last_price
                    )
                    target = min(
                        target,
                        max(
                            0.0,
                            equity_now * float(max_position_fraction) - existing_value,
                        ),
                    )
                before_quantity = int(position.quantity)
                if requested_quantity > 0 and target > 0:
                    portfolio.buy(
                        position.strategy,
                        position.symbol,
                        position.name,
                        buy_price,
                        target,
                        trading_date,
                        f"前日重新站上MA{max(2, int(ma_scale_fast_period))}，回补减仓部分",
                    )
                after = portfolio.positions.get(key)
                bought_quantity = (
                    max(0, int(after.quantity) - before_quantity) if after is not None else 0
                )
                if bought_quantity > 0:
                    portfolio.transactions[-1]["overlay"] = "ma5_ma10_scale"
                    portfolio.transactions[-1]["signal_date"] = signal_date
                    stats["ma5_rebuys"] += 1
                    remaining = max(0, requested_quantity - bought_quantity)
                    state_item["sold_quantity"] = remaining
                    state_item["half_out"] = remaining > 0
                else:
                    stats["rebuy_skipped_budget"] += 1
                ma_scale_pending.pop(key, None)
                continue

            day_open = opens.get(position.symbol)
            if day_open is None or day_open <= 0:
                continue
            original_quantity = int(position.quantity)
            if kind == "partial":
                quantity = _ma_partial_quantity(
                    position.symbol, original_quantity, ma_scale_partial_fraction
                )
                if quantity <= 0:
                    stats["partial_unavailable"] += 1
                    ma_scale_pending.pop(key, None)
                    continue
                reason = f"前日收盘跌破MA{max(2, int(ma_scale_fast_period))}，减仓一半"
            elif kind == "fast_full":
                quantity = original_quantity
                reason = f"前日收盘跌破MA{max(2, int(ma_scale_fast_period))}，清仓"
            else:
                quantity = original_quantity
                reason = f"前日收盘跌破MA{max(3, int(ma_scale_slow_period))}，清仓"
            before_transactions = len(portfolio.transactions)
            portfolio.sell(
                key,
                float(day_open) * 0.9995,
                quantity,
                trading_date,
                reason,
            )
            sold_quantity = 0
            if len(portfolio.transactions) > before_transactions:
                sold_quantity = int(portfolio.transactions[-1].get("quantity") or 0)
                portfolio.transactions[-1]["overlay"] = "ma5_ma10_scale"
                portfolio.transactions[-1]["signal_date"] = signal_date
            ma_scale_pending.pop(key, None)
            if sold_quantity <= 0:
                continue
            ma_sold_today.add(key)
            if kind == "partial" and key in portfolio.positions:
                stats["ma5_half_sells"] += 1
                state_item["half_out"] = True
                state_item["sold_quantity"] = int(state_item.get("sold_quantity") or 0) + sold_quantity
                state_item["above_fast"] = False
            elif kind == "fast_full":
                stats["ma_fast_full_sells"] += 1
                if int(ma_fast_reentry_window_days) > 0:
                    ma_fast_reentry_watch[key] = {
                        "strategy": position.strategy,
                        "symbol": position.symbol,
                        "name": position.name,
                        "sold_quantity": sold_quantity,
                        "exit_index": index,
                        "expires_index": _ma_reentry_expiry_index(
                            index, ma_fast_reentry_window_days
                        ),
                        "stop": float(state_item.get("stop") or 0.0),
                        "target1": float(state_item.get("target1") or 0.0),
                        "above_fast": False,
                    }
                ma_scale_state.pop(key, None)
            else:
                stats["ma10_full_sells"] += 1
                ma_scale_state.pop(key, None)

        # A TP1/MA tail decision observed after T closes can only execute at
        # T+1 open.  Processing it before same-day source events keeps the
        # delayed daily version free of close-to-open look-ahead.
        for key, pending_tail in list(tail_pending.items()):
            position = portfolio.positions.get(key)
            if position is None or position.entry_date >= trading_date:
                continue
            day_open = opens.get(position.symbol)
            if day_open is None or day_open <= 0:
                continue
            kind = str(pending_tail.get("kind") or "full")
            if kind == "partial":
                fraction = min(0.95, max(0.0, float(pending_tail.get("fraction") or 0.0)))
                quantity = int(position.quantity * fraction / 100) * 100
                if quantity < 100 or quantity >= position.quantity:
                    tail_pending.pop(key, None)
                    continue
                reason = f"趋势达到TP1后分段兑现{fraction:.0%}"
            else:
                quantity = position.quantity
                reason = f"TP1后前日收盘跌破MA{int(trend_tail_ma_period or 0)}"
            portfolio.sell(
                key,
                float(day_open)
                * 0.9995
                * (1.0 - max(0.0, float(adverse_slippage_bps)) / 10_000.0),
                quantity,
                trading_date,
                reason,
            )
            tail_pending.pop(key, None)
            if kind == "partial":
                tail_partial_count += 1
                state_item = tail_state.get(key)
                if state_item is not None:
                    state_item["partial_done"] = True
            else:
                tail_exit_count += 1
                tail_state.pop(key, None)

        # The stop used today was frozen from T-1 or earlier highs.  Today's
        # low may trigger it like an ordinary resting stop order, without
        # inspecting today's close or a future bar.
        if (
            trend_profit_trail_activate_pct is not None
            and trend_profit_trail_giveback_pct is not None
            and not (
                ma_scale_replace_profit_exits and "trend" in ma_scale_targets
            )
        ):
            for key, trail in list(profit_trail_state.items()):
                position = portfolio.positions.get(key)
                if position is None or position.entry_date >= trading_date:
                    continue
                stop = float(trail.get("stop") or 0.0)
                if stop <= 0:
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None:
                    continue
                day_open = float(market.open[row, column])
                day_low = float(market.low[row, column])
                if not np.isfinite(day_open) or not np.isfinite(day_low) or day_low > stop:
                    continue
                reference = day_open if day_open <= stop else stop
                portfolio.sell(
                    key,
                    reference
                    * 0.9995
                    * (1.0 - max(0.0, float(adverse_slippage_bps)) / 10_000.0),
                    position.quantity,
                    trading_date,
                    f"趋势盈利回撤超过{float(trend_profit_trail_giveback_pct):g}%",
                )
                profit_trail_state.pop(key, None)
                profit_trail_exits += 1

        # Once the source MA5 exit is deliberately replaced, its later source
        # portfolio no longer owns the trade and cannot emit a subsequent stop.
        # Preserve the original signal stop locally for every later session.
        if trend_tail_ma_period is not None:
            for key, state_item in list(tail_state.items()):
                position = portfolio.positions.get(key)
                if position is None or position.entry_date >= trading_date:
                    continue
                column = market.symbol_index.get(position.symbol)
                stop = float(state_item.get("stop") or 0.0)
                if column is None or stop <= 0:
                    continue
                day_open = float(market.open[row, column])
                day_low = float(market.low[row, column])
                if not np.isfinite(day_open) or not np.isfinite(day_low) or day_low > stop:
                    continue
                reference = day_open if day_open <= stop else stop
                portfolio.sell(
                    key,
                    reference
                    * 0.9995
                    * (1.0 - max(0.0, float(adverse_slippage_bps)) / 10_000.0),
                    position.quantity,
                    trading_date,
                    "趋势尾部持仓触及原始硬止损",
                )
                tail_pending.pop(key, None)
                tail_state.pop(key, None)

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
                # ``opens`` was already adjusted once for the requested
                # adverse-slippage stress at the start of the session.
                float(day_open) * 0.9995,
                position.quantity,
                trading_date,
                f"前日换手率超过{float(rule.turnover_threshold or 0):g}%",
            )
            turnover_exit_count += 1
            turnover_pending.discard(key)
            protection.pop(key, None)

        # A daily volume/price-stagnation pattern is known only after T closes.
        # Execute from T+1 open so this research path cannot sell at a close it
        # had to observe in order to make the decision.
        stagnation_exited_today: set[tuple[str, str]] = set()
        for key, requested_fraction in list(stagnation_pending.items()):
            position = portfolio.positions.get(key)
            if position is None or position.entry_date >= trading_date:
                stagnation_pending.pop(key, None)
                continue
            day_open = opens.get(position.symbol)
            if day_open is None or day_open <= 0:
                continue
            fraction = min(1.0, max(0.0, float(requested_fraction)))
            original_quantity = int(position.quantity)
            quantity = (
                original_quantity
                if fraction >= 0.999
                else int(original_quantity * fraction / 100) * 100
            )
            if quantity < 100:
                stagnation_pending.pop(key, None)
                continue
            quantity = min(original_quantity, quantity)
            portfolio.sell(
                key,
                float(day_open) * 0.9995,
                quantity,
                trading_date,
                "前日放量滞涨止盈",
            )
            stagnation_exited_today.add(key)
            stagnation_exit_count += 1
            if quantity < original_quantity:
                stagnation_partial_count += 1
            stagnation_pending.pop(key, None)
            stagnation_streak.pop(key, None)
            if key not in portfolio.positions:
                protection.pop(key, None)
                turnover_pending.discard(key)
                tail_pending.pop(key, None)
                tail_state.pop(key, None)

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
                    portfolio.sell(
                        key,
                        reference * 0.9995 * (1.0 - max(0.0, float(adverse_slippage_bps)) / 10_000.0),
                        position.quantity,
                        trading_date,
                        "趋势1R后成本保护",
                    )
                    early_exit_count += 1
                    protection.pop(key, None)

        for event in day_events:
            if event["side"] != "SELL":
                continue
            key = (event["strategy"], event["symbol"])
            position = portfolio.positions.get(key)
            if position is None:
                continue
            if (
                trend_tail_ma_period is not None
                and str(event["strategy"]) == "trend"
                and "TP1后" in str(event.get("source_reason") or "")
            ):
                # Replace only the old profit-tail exit.  Hard stops and
                # market-state exits from the frozen source remain intact.
                continue
            if (
                ma_scale_replace_profit_exits
                and str(event["strategy"]) in ma_scale_targets
                and _is_profit_taking_exit(
                    str(event["strategy"]), str(event.get("source_reason") or "")
                )
            ):
                continue
            fraction = float(event["sell_fraction"])
            quantity = position.quantity if fraction >= 0.999 else int(position.quantity * fraction / 100) * 100
            stressed_sell_price = float(event["price"]) * (
                1.0 - max(0.0, float(adverse_slippage_bps)) / 10_000.0
            )
            portfolio.sell(
                key,
                stressed_sell_price,
                quantity,
                trading_date,
                f"源策略退出：{event['source_reason']}",
            )
            if key not in portfolio.positions:
                protection.pop(key, None)
                turnover_pending.discard(key)
                turnover_streak.pop(key, None)
                stagnation_pending.pop(key, None)
                stagnation_streak.pop(key, None)
                tail_pending.pop(key, None)
                tail_state.pop(key, None)
                ma_scale_pending.pop(key, None)
                ma_scale_state.pop(key, None)

        held_symbols = portfolio.unique_symbols()
        prices = _prices_for_row(market, max(0, row - 1), held_symbols, "close")
        equity = portfolio.equity(prices)
        desired = {
            REPLAY_KEYS[column]
            for column in range(len(REPLAY_KEYS))
            if float(weights[index, column]) > 1e-9
        }
        held_strategies = {position.strategy for position in portfolio.positions.values()}
        blocked = _single_strategy_entry_blocked(
            switch_mode, desired, held_strategies
        )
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
        entry_events = [event for event in day_events if event["side"] == "BUY"]
        if entry_priority is not None:
            # Stable sorting preserves the frozen source order when two
            # candidates receive the same overlay score.  The callback only
            # sees the execution date and point-in-time features chosen by the
            # caller; it cannot inspect subsequent bars.
            entry_events.sort(
                key=lambda item: entry_priority(
                    str(item["strategy"]), trading_date, str(item["symbol"])
                ),
                reverse=True,
            )
        for event in entry_events:
            if blocked:
                continue
            strategy = str(event["strategy"])
            key = (strategy, str(event["symbol"]))
            if key in stagnation_exited_today or key in ma_sold_today:
                # Do not sell from a T-1 distribution signal at the open and
                # then immediately buy the same sleeve back later that day.
                continue
            column = REPLAY_KEYS.index(strategy)
            weight = float(weights[index, column])
            if weight <= 1e-9:
                continue
            if entry_gate is not None and not entry_gate(
                strategy, trading_date, str(event["symbol"])
            ):
                entry_gate_skips += 1
                entry_gate_strategy_skips[strategy] = (
                    entry_gate_strategy_skips.get(strategy, 0) + 1
                )
                continue
            current_value = portfolio.strategy_value(strategy, prices)
            entry_scale = (
                float(entry_scales[index]) if entry_scales is not None else 1.0
            )
            entry_scale = min(entry_scale, guard_scale)
            budget = equity * weight * entry_scale
            source_fraction = float(event["buy_fraction"])
            allocation_fraction = (
                float(
                    entry_fraction(
                        strategy,
                        trading_date,
                        str(event["symbol"]),
                        source_fraction,
                    )
                )
                if entry_fraction is not None
                else source_fraction
            )
            # Preserve the existing long-only strategy budget.  The callback
            # can concentrate eligible candidates, but cannot manufacture
            # leverage by returning a fraction above 100%.
            allocation_fraction = min(1.0, max(0.0, allocation_fraction))
            target = min(
                max(0.0, budget - current_value),
                equity * weight * entry_scale * allocation_fraction,
            )
            if target <= 0:
                continue
            before = portfolio.positions.get(key)
            if max_position_fraction is not None:
                existing_value = (
                    float(before.quantity)
                    * prices.get(str(event["symbol"]), float(before.last_price))
                    if before is not None
                    else 0.0
                )
                target = min(
                    target,
                    max(
                        0.0,
                        equity * float(max_position_fraction) - existing_value,
                    ),
                )
                if target <= 0:
                    continue
            strategy_limit = (strategy_max_positions or {}).get(strategy)
            if (
                before is None
                and strategy_limit is not None
                and sum(
                    position.strategy == strategy
                    for position in portfolio.positions.values()
                ) >= max(1, int(strategy_limit))
            ):
                strategy_position_limit_skips[strategy] = (
                    strategy_position_limit_skips.get(strategy, 0) + 1
                )
                continue
            signal = (
                signal_maps.get(strategy, {}).get(
                    (trading_date, str(event["symbol"]))
                )
            )
            stressed_buy_price = float(event["price"]) * (
                1.0 + max(0.0, float(adverse_slippage_bps)) / 10_000.0
            )
            if strategy == "trend" and signal is not None:
                planned_entry = float(signal.get("entry") or 0.0)
                chase_pct = (
                    (stressed_buy_price / planned_entry - 1.0) * 100.0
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
                            (stressed_buy_price / reference_price - 1.0) * 100.0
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
                            (stressed_buy_price - planned) / initial_risk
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
                            (stressed_buy_price - planned) / reward * 100.0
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
                            (stressed_buy_price - close_now) / atr
                            if atr > 0
                            else 0.0
                        )
                        if gap_atr > float(entry_filter.max_gap_atr):
                            strategy_entry_skips[strategy]["chase"] += 1
                            continue
            if (
                (new_board_risk_cap_pct is not None or new_board_max_allocation_pct is not None)
                and strategy == "trend"
                and str(event["symbol"]).startswith(("300", "301", "688", "689"))
                and signal is not None
            ):
                execution_price = stressed_buy_price
                stop_price = float(signal.get("stop") or 0.0)
                if new_board_max_allocation_pct is not None:
                    target = min(
                        target,
                        equity * float(new_board_max_allocation_pct) / 100.0,
                    )
                if execution_price > 0 and 0 < stop_price < execution_price:
                    if new_board_risk_cap_pct is not None:
                        loss_fraction = (execution_price - stop_price) / execution_price
                        risk_budget = equity * float(new_board_risk_cap_pct) / 100.0
                        risk_limited_target = risk_budget / loss_fraction
                        if risk_limited_target < target:
                            target = max(0.0, risk_limited_target)
                            new_board_risk_reduced += 1
                elif new_board_risk_cap_pct is not None:
                    # A new-board trade without a valid known stop cannot be
                    # proven to respect the requested risk budget.
                    target = 0.0
                    new_board_risk_skipped += 1
            if target <= 0:
                continue
            portfolio.buy(
                strategy,
                str(event["symbol"]),
                str(event["name"]),
                stressed_buy_price,
                target,
                trading_date,
                f"源策略新信号：{event['source_reason']}",
            )
            after = portfolio.positions.get(key)
            if before is None and after is not None and strategy in ma_scale_targets:
                ma_fast_reentry_watch.pop(key, None)
                ma_fast_reentry_pending.pop(key, None)
                ma_scale_state[key] = {
                    "half_out": False,
                    "sold_quantity": 0,
                    "above_fast": None,
                    "stop": float(signal.get("stop") or 0.0) if signal is not None else 0.0,
                    "target1": float(signal.get("target1") or 0.0) if signal is not None else 0.0,
                }
            if strategy == "trend" and before is None and after is not None:
                signal = signals.get((trading_date, after.symbol))
                if signal is not None:
                    initial_risk = float(after.avg_cost) - float(signal["stop"])
                    if initial_risk > 0:
                        protection[key] = {
                            "trigger": float(after.avg_cost) + float(rule.breakeven_r or 0) * initial_risk,
                            "armed": False,
                        }
                    if trend_tail_ma_period is not None:
                        tail_state[key] = {
                            "target1": float(signal.get("target1") or 0.0),
                            "stop": float(signal.get("stop") or 0.0),
                            "armed": False,
                            "partial_done": False,
                        }
                    if (
                        trend_profit_trail_activate_pct is not None
                        and trend_profit_trail_giveback_pct is not None
                    ):
                        profit_trail_state[key] = {
                            "avg_cost": float(after.avg_cost),
                            "high_water": float(after.avg_cost),
                            "active": False,
                            "stop": 0.0,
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

        # End-of-day update only affects the resting stop from the next
        # session onward.  Skip positions opened today because the daily high
        # may have occurred before their intraday fill.
        if (
            trend_profit_trail_activate_pct is not None
            and trend_profit_trail_giveback_pct is not None
            and not (
                ma_scale_replace_profit_exits and "trend" in ma_scale_targets
            )
        ):
            activate = max(0.0, float(trend_profit_trail_activate_pct)) / 100.0
            giveback = min(0.95, max(0.0, float(trend_profit_trail_giveback_pct)) / 100.0)
            for key, trail in list(profit_trail_state.items()):
                position = portfolio.positions.get(key)
                if position is None or position.entry_date >= trading_date:
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None:
                    continue
                high = float(market.high[row, column])
                if not np.isfinite(high) or high <= 0:
                    continue
                trail["high_water"] = max(float(trail["high_water"]), high)
                avg_cost = float(trail["avg_cost"])
                if float(trail["high_water"]) >= avg_cost * (1.0 + activate):
                    trail["active"] = True
                if bool(trail["active"]):
                    trail["stop"] = max(
                        avg_cost,
                        float(trail["high_water"]) * (1.0 - giveback),
                    )

        if ma_scale_targets:
            fast_period = max(2, int(ma_scale_fast_period))
            slow_period = max(fast_period + 1, int(ma_scale_slow_period))
            for key, state_item in list(ma_scale_state.items()):
                position = portfolio.positions.get(key)
                if (
                    position is None
                    or position.strategy not in ma_scale_targets
                    or position.entry_date >= trading_date
                ):
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None or row + 1 < slow_period:
                    continue
                sample = np.asarray(
                    market.close[row - slow_period + 1 : row + 1, column],
                    dtype=float,
                )
                if sample.size != slow_period or not np.all(np.isfinite(sample) & (sample > 0)):
                    continue
                close = float(sample[-1])
                fast_ma = float(sample[-fast_period:].mean())
                slow_ma = float(sample.mean())
                above_fast = close >= fast_ma
                above_slow = close >= slow_ma
                previous_above_fast = state_item.get("above_fast")
                if ma_scale_fast_full_exit:
                    # This mode is a separate MA5-only experiment.  MA10 must
                    # not remain active in the background when price is above
                    # MA5 but below MA10.
                    if not above_fast:
                        ma_scale_pending[key] = {
                            "kind": "fast_full",
                            "signal_date": trading_date.isoformat(),
                        }
                else:
                    if not above_slow:
                        ma_scale_pending[key] = {
                            "kind": "full",
                            "signal_date": trading_date.isoformat(),
                        }
                    elif (
                        ma_scale_reentry
                        and bool(state_item.get("half_out"))
                        and above_fast
                        and previous_above_fast is False
                    ):
                        ma_scale_pending[key] = {
                            "kind": "rebuy",
                            "signal_date": trading_date.isoformat(),
                        }
                    elif not bool(state_item.get("half_out")) and not above_fast:
                        ma_scale_pending[key] = {
                            "kind": "partial",
                            "signal_date": trading_date.isoformat(),
                        }
                state_item["above_fast"] = above_fast

            # A full-exit watch is evaluated only after the completed close.
            # ``exit_index`` is day 1 of the X-session reclaim window because
            # the exit itself executed at that session's open from a prior
            # close signal.  Repeated scans cannot advance this counter.
            for key, watch in list(ma_fast_reentry_watch.items()):
                strategy, symbol = key
                stats = ma_scale_stats[strategy]
                strategy_column = REPLAY_KEYS.index(strategy)
                if float(weights[index, strategy_column]) <= 1e-9:
                    stats["fast_reentry_cancelled_route"] += 1
                    ma_fast_reentry_watch.pop(key, None)
                    ma_fast_reentry_pending.pop(key, None)
                    continue
                if index > int(watch["expires_index"]):
                    stats["fast_reentry_expired"] += 1
                    ma_fast_reentry_watch.pop(key, None)
                    ma_fast_reentry_pending.pop(key, None)
                    continue
                if key in portfolio.positions or key in ma_fast_reentry_pending:
                    continue
                column = market.symbol_index.get(symbol)
                if column is None or row + 1 < fast_period:
                    continue
                sample = np.asarray(
                    market.close[row - fast_period + 1 : row + 1, column],
                    dtype=float,
                )
                if sample.size != fast_period or not np.all(
                    np.isfinite(sample) & (sample > 0)
                ):
                    continue
                close = float(sample[-1])
                above_fast = close >= float(sample.mean())
                if above_fast and not bool(watch.get("above_fast")):
                    days_after_exit = _ma_reentry_day_number(
                        int(watch["exit_index"]), index, ma_fast_reentry_window_days
                    )
                    if days_after_exit is None:
                        continue
                    watch["days_after_exit"] = days_after_exit
                    ma_fast_reentry_pending[key] = {
                        "signal_date": trading_date.isoformat(),
                        "signal_close": close,
                    }
                    stats["fast_reentry_signals"] += 1
                watch["above_fast"] = above_fast

        if trend_tail_ma_period is not None:
            period = max(2, int(trend_tail_ma_period))
            partial_fraction = min(0.95, max(0.0, float(trend_tail_partial_pct)))
            for key, state_item in list(tail_state.items()):
                position = portfolio.positions.get(key)
                if position is None or position.entry_date >= trading_date:
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None:
                    continue
                high = float(market.high[row, column])
                close = float(market.close[row, column])
                target1 = float(state_item.get("target1") or 0.0)
                if (
                    not bool(state_item.get("armed"))
                    and target1 > 0
                    and np.isfinite(high)
                    and high >= target1
                ):
                    state_item["armed"] = True
                    if partial_fraction > 0 and not bool(state_item.get("partial_done")):
                        tail_pending[key] = {
                            "kind": "partial",
                            "fraction": partial_fraction,
                        }
                if not bool(state_item.get("armed")) or not np.isfinite(close):
                    continue
                sample = np.asarray(
                    market.close[max(0, row - period + 1) : row + 1, column],
                    dtype=float,
                )
                sample = sample[np.isfinite(sample) & (sample > 0)]
                if sample.size >= period and close < float(sample.mean()):
                    # A full tail exit overrides a partial TP1 order scheduled
                    # from the same close.
                    tail_pending[key] = {"kind": "full"}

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

        if rule.volume_stagnation_ratio is not None:
            target_strategies = set(rule.volume_stagnation_strategies)
            baseline_days = max(3, int(rule.volume_stagnation_baseline_days))
            for key, position in portfolio.positions.items():
                if (
                    position.strategy not in target_strategies
                    or position.entry_date >= trading_date
                    or (
                        ma_scale_replace_profit_exits
                        and position.strategy in ma_scale_targets
                    )
                ):
                    continue
                column = market.symbol_index.get(position.symbol)
                if column is None or row <= 0:
                    continue
                start = max(0, row - baseline_days)
                prior_volume = np.asarray(market.volume[start:row, column], dtype=float)
                prior_volume = prior_volume[np.isfinite(prior_volume) & (prior_volume > 0)]
                current_volume = float(market.volume[row, column])
                if (
                    prior_volume.size < max(3, int(np.ceil(baseline_days * 0.80)))
                    or not np.isfinite(current_volume)
                    or current_volume <= 0
                ):
                    stagnation_streak[key] = 0
                    continue
                volume_ratio = current_volume / float(prior_volume.mean())
                previous_close = float(market.close[row - 1, column])
                day_high = float(market.high[row, column])
                day_low = float(market.low[row, column])
                day_close = float(market.close[row, column])
                if not all(
                    np.isfinite(value) and value > 0
                    for value in (previous_close, day_high, day_low, day_close)
                ):
                    stagnation_streak[key] = 0
                    continue
                close_return_pct = (day_close / previous_close - 1.0) * 100.0
                high_return_pct = (day_high / previous_close - 1.0) * 100.0
                day_range = max(0.0, day_high - day_low)
                close_location = (
                    (day_close - day_low) / day_range if day_range > 1e-12 else 1.0
                )
                gain_pct = (
                    (day_close / float(position.avg_cost) - 1.0) * 100.0
                    if float(position.avg_cost) > 0
                    else -999.0
                )
                qualifies = (
                    volume_ratio >= float(rule.volume_stagnation_ratio)
                    and close_return_pct >= float(rule.volume_stagnation_min_return_pct)
                    and close_return_pct <= float(rule.volume_stagnation_max_return_pct)
                    and gain_pct >= float(rule.volume_stagnation_min_gain_pct)
                    and (
                        rule.volume_stagnation_min_high_return_pct is None
                        or high_return_pct >= float(rule.volume_stagnation_min_high_return_pct)
                    )
                    and (
                        rule.volume_stagnation_max_close_location is None
                        or close_location <= float(rule.volume_stagnation_max_close_location)
                    )
                )
                if qualifies:
                    stagnation_streak[key] = stagnation_streak.get(key, 0) + 1
                else:
                    stagnation_streak[key] = 0
                if stagnation_streak[key] >= max(
                    1, int(rule.volume_stagnation_confirmation_days)
                ):
                    stagnation_pending[key] = float(rule.volume_stagnation_sell_fraction)
                    stagnation_streak[key] = 0

        portfolio.mark(trading_date, _prices_for_row(market, row, portfolio.unique_symbols(), "close"))

    metrics = _metrics(portfolio.equity_curve, initial_cash=initial_cash)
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
        "volume_stagnation_exits": stagnation_exit_count,
        "volume_stagnation_partials": stagnation_partial_count,
        "trend_tail_exits": tail_exit_count,
        "trend_tail_partials": tail_partial_count,
        "trend_profit_trail_exits": profit_trail_exits,
        "ma_scale_stats": ma_scale_stats,
        "trend_skipped_chase": skipped_chase,
        "trend_skipped_hot": skipped_hot,
        "trend_new_board_risk_reduced": new_board_risk_reduced,
        "trend_new_board_risk_skipped": new_board_risk_skipped,
        "trend_hot_flag_counts": skipped_hot_details,
        "strategy_entry_skips": strategy_entry_skips,
        "entry_gate_skips": entry_gate_skips,
        "entry_gate_strategy_skips": entry_gate_strategy_skips,
        "strategy_position_limit_skips": strategy_position_limit_skips,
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
            "volume_stagnation_ratio": rule.volume_stagnation_ratio,
            "volume_stagnation_baseline_days": rule.volume_stagnation_baseline_days,
            "volume_stagnation_min_return_pct": rule.volume_stagnation_min_return_pct,
            "volume_stagnation_max_return_pct": rule.volume_stagnation_max_return_pct,
            "volume_stagnation_min_high_return_pct": rule.volume_stagnation_min_high_return_pct,
            "volume_stagnation_max_close_location": rule.volume_stagnation_max_close_location,
            "volume_stagnation_min_gain_pct": rule.volume_stagnation_min_gain_pct,
            "volume_stagnation_confirmation_days": rule.volume_stagnation_confirmation_days,
            "volume_stagnation_sell_fraction": rule.volume_stagnation_sell_fraction,
            "volume_stagnation_strategies": list(rule.volume_stagnation_strategies),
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
            "trend_tail_ma_period": trend_tail_ma_period,
            "trend_tail_partial_pct": trend_tail_partial_pct,
            "trend_profit_trail_activate_pct": trend_profit_trail_activate_pct,
            "trend_profit_trail_giveback_pct": trend_profit_trail_giveback_pct,
            "ma_scale_strategies": sorted(ma_scale_targets),
            "ma_scale_fast_period": max(2, int(ma_scale_fast_period)),
            "ma_scale_slow_period": max(
                max(2, int(ma_scale_fast_period)) + 1,
                int(ma_scale_slow_period),
            ),
            "ma_scale_partial_fraction": ma_scale_partial_fraction,
            "ma_scale_reentry": ma_scale_reentry,
            "ma_scale_replace_profit_exits": ma_scale_replace_profit_exits,
            "ma_scale_fast_full_exit": ma_scale_fast_full_exit,
            "ma_fast_reentry_window_days": max(0, int(ma_fast_reentry_window_days)),
            "ma_fast_reentry_max_chase_pct": ma_fast_reentry_max_chase_pct,
        },
        "year_breakdown": _year_breakdown(
            portfolio.equity_curve, initial_cash=initial_cash
        ),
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
