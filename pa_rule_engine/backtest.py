from __future__ import annotations

from collections.abc import Sequence

from .engine import RuleEngine
from .models import BacktestResult, BacktestTrade, Bar


def run_backtest(
    *,
    symbol: str,
    timeframe: str,
    bars: Sequence[Bar],
    engine: RuleEngine,
    max_hold_bars: int = 32,
    cost_r: float = 0.0,
    cost_bps: float = 12.0,
    partial_exit: float = 0.5,
    breakeven_trigger_r: float = 1.5,
    enforce_t1: bool = True,
) -> BacktestResult:
    if not 0 <= partial_exit < 1:
        raise ValueError("partial_exit 必须在0（含）和1之间")
    if breakeven_trigger_r <= 0:
        raise ValueError("breakeven_trigger_r 必须大于0")
    ordered = sorted([bar for bar in bars if bar.closed], key=lambda item: item.time)
    trades: list[BacktestTrade] = []
    minimum = engine.settings.min_bars
    index = minimum - 1
    while index < len(ordered) - 1:
        try:
            result = engine.analyze(
                symbol=symbol,
                name=symbol,
                timeframe=timeframe,
                bars=ordered[: index + 1],
                source="backtest",
            )
        except ValueError:
            index += 1
            continue
        if not result.opportunity or not result.primary.plan:
            index += 1
            continue
        simulated = _simulate_trade(
            ordered,
            signal_index=index,
            strategy=result.primary.strategy,
            plan=result.primary.plan,
            max_hold_bars=max_hold_bars,
            cost_r=cost_r,
            cost_bps=cost_bps,
            partial_exit=partial_exit,
            breakeven_trigger_r=breakeven_trigger_r,
            enforce_t1=enforce_t1,
        )
        if simulated is None:
            index += 1
            continue
        trade, exit_index = simulated
        trades.append(trade)
        index = max(index + 1, exit_index + 1)

    wins = sum(t.r_multiple > 0 for t in trades)
    losses = sum(t.r_multiple < 0 for t in trades)
    timeouts = sum(t.outcome == "timeout" for t in trades)
    total_r = sum(t.r_multiple for t in trades)
    average_r = total_r / len(trades) if trades else 0.0
    win_rate = wins / len(trades) * 100.0 if trades else 0.0
    gross_win = sum(t.r_multiple for t in trades if t.r_multiple > 0)
    gross_loss = abs(sum(t.r_multiple for t in trades if t.r_multiple < 0))
    profit_factor = gross_win / gross_loss if gross_loss > 0 else (None if gross_win == 0 else float("inf"))
    equity = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for trade in trades:
        equity += trade.r_multiple
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    return BacktestResult(
        symbol=symbol,
        timeframe=timeframe,
        bars=len(ordered),
        trades=tuple(trades),
        wins=wins,
        losses=losses,
        timeouts=timeouts,
        win_rate=round(win_rate, 2),
        total_r=round(total_r, 3),
        average_r=round(average_r, 3),
        max_drawdown_r=round(max_drawdown, 3),
        profit_factor=None if profit_factor is None else round(profit_factor, 3),
    )


def _simulate_trade(
    bars: Sequence[Bar],
    *,
    signal_index: int,
    strategy: str,
    plan,
    max_hold_bars: int,
    cost_r: float,
    cost_bps: float = 12.0,
    partial_exit: float = 0.5,
    breakeven_trigger_r: float = 1.5,
    enforce_t1: bool = True,
) -> tuple[BacktestTrade, int] | None:
    entry_index = None
    last_index = min(len(bars) - 1, signal_index + max_hold_bars)
    for index in range(signal_index + 1, last_index + 1):
        bar = bars[index]
        if _entry_triggered(plan.direction, plan.order_type, plan.entry, bar):
            entry_index = index
            break
    if entry_index is None:
        return None

    entry_bar = bars[entry_index]
    entry_price = _entry_fill_price(plan.direction, plan.order_type, plan.entry, entry_bar)
    exit_price = bars[last_index].close
    exit_index = last_index
    outcome = "timeout"
    remaining = 1.0
    realized_per_share = 0.0
    target1_hit = False
    breakeven_armed = False
    active_stop = plan.stop
    legs: list[dict[str, float | str]] = []
    for index in range(entry_index, last_index + 1):
        bar = bars[index]
        if enforce_t1 and bar.time.date() <= entry_bar.time.date():
            continue
        # OHLC has no intrabar path. If stop and target are both touched, use the
        # conservative assumption that the stop happened first.
        if plan.direction == "long":
            stop_hit = bar.low <= active_stop
            target1_touched = bar.high >= plan.target1
            target2_touched = bar.high >= plan.target2
        else:
            stop_hit = bar.high >= active_stop
            target1_touched = bar.low <= plan.target1
            target2_touched = bar.low <= plan.target2
        if stop_hit:
            fill = _exit_fill_price(plan.direction, "stop", active_stop, bar)
            realized_per_share += remaining * _signed_pnl(plan.direction, entry_price, fill)
            legs.append({"reason": "stop", "fraction": remaining, "price": fill})
            exit_price, exit_index = fill, index
            outcome = "breakeven_stop" if breakeven_armed else "stop"
            remaining = 0.0
            break
        if target2_touched:
            if not target1_hit and partial_exit > 0:
                first_fraction = min(partial_exit, remaining)
                first_fill = _exit_fill_price(plan.direction, "limit", plan.target1, bar)
                realized_per_share += first_fraction * _signed_pnl(
                    plan.direction, entry_price, first_fill
                )
                legs.append(
                    {"reason": "target1", "fraction": first_fraction, "price": first_fill}
                )
                remaining -= first_fraction
            second_fill = _exit_fill_price(plan.direction, "limit", plan.target2, bar)
            realized_per_share += remaining * _signed_pnl(
                plan.direction, entry_price, second_fill
            )
            legs.append({"reason": "target2", "fraction": remaining, "price": second_fill})
            exit_price, exit_index, outcome = second_fill, index, "target2"
            remaining = 0.0
            break
        if target1_touched and not target1_hit:
            if partial_exit > 0:
                first_fraction = min(partial_exit, remaining)
                first_fill = _exit_fill_price(plan.direction, "limit", plan.target1, bar)
                realized_per_share += first_fraction * _signed_pnl(
                    plan.direction, entry_price, first_fill
                )
                legs.append(
                    {"reason": "target1", "fraction": first_fraction, "price": first_fill}
                )
                remaining -= first_fraction
            target1_hit = True
            active_stop = entry_price
            breakeven_armed = True
        if not breakeven_armed:
            breakeven_price = (
                entry_price + breakeven_trigger_r * plan.risk
                if plan.direction == "long"
                else entry_price - breakeven_trigger_r * plan.risk
            )
            favorable_move = (
                bar.high >= breakeven_price
                if plan.direction == "long"
                else bar.low <= breakeven_price
            )
            if favorable_move:
                active_stop = entry_price
                breakeven_armed = True

    if remaining > 0:
        timeout_bar = bars[last_index]
        exit_price = timeout_bar.close
        exit_index = last_index
        realized_per_share += remaining * _signed_pnl(
            plan.direction, entry_price, exit_price
        )
        legs.append({"reason": "timeout", "fraction": remaining, "price": exit_price})
        outcome = "timeout"
        remaining = 0.0

    weighted_exit = sum(float(leg["fraction"]) * float(leg["price"]) for leg in legs)
    gross_r = realized_per_share / plan.risk
    proportional_cost_r = entry_price * max(0.0, cost_bps) / 10_000 / plan.risk
    total_cost_r = max(0.0, cost_r) + proportional_cost_r
    r_multiple = round(gross_r - total_cost_r, 3)
    return (
        BacktestTrade(
            strategy=strategy,
            direction=plan.direction,
            signal_time=bars[signal_index].time,
            entry_time=bars[entry_index].time,
            exit_time=bars[exit_index].time,
            entry=entry_price,
            exit=round(weighted_exit, 6),
            initial_stop=plan.stop,
            target=plan.target1,
            r_multiple=r_multiple,
            outcome=outcome,
            order_type=plan.order_type,
            target2=plan.target2,
            partial_exit=partial_exit,
            breakeven_trigger_r=breakeven_trigger_r,
            gross_r=round(gross_r, 3),
            cost_r=round(total_cost_r, 3),
            exit_legs=tuple(legs),
        ),
        exit_index,
    )


def _entry_triggered(direction: str, order_type: str, entry: float, bar: Bar) -> bool:
    if order_type == "market":
        return True
    if direction == "long":
        return bar.high >= entry if order_type == "stop" else bar.low <= entry
    return bar.low <= entry if order_type == "stop" else bar.high >= entry


def _entry_fill_price(direction: str, order_type: str, entry: float, bar: Bar) -> float:
    if order_type == "market":
        return bar.open
    if direction == "long":
        return max(entry, bar.open) if order_type == "stop" else min(entry, bar.open)
    return min(entry, bar.open) if order_type == "stop" else max(entry, bar.open)


def _exit_fill_price(direction: str, order_type: str, price: float, bar: Bar) -> float:
    if order_type == "market":
        return bar.open
    if direction == "long":
        return min(price, bar.open) if order_type == "stop" else max(price, bar.open)
    return max(price, bar.open) if order_type == "stop" else min(price, bar.open)


def _signed_pnl(direction: str, entry: float, exit_price: float) -> float:
    return exit_price - entry if direction == "long" else entry - exit_price
