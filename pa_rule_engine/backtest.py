from __future__ import annotations

from collections.abc import Sequence
import math

from .engine import RuleEngine, _normalize_bars
from .models import BacktestResult, BacktestTrade, Bar
from .universe import _to_cn_naive, price_limit_filter_pct


def _validate_backtest_params(
    *,
    max_hold_bars: int,
    cost_r: float,
    cost_bps: float,
    partial_exit: float,
    breakeven_trigger_r: float,
) -> None:
    if isinstance(max_hold_bars, bool) or not isinstance(max_hold_bars, int) or max_hold_bars < 1:
        raise ValueError("max_hold_bars 必须为正整数（>= 1）")
    if (
        isinstance(cost_r, bool)
        or not isinstance(cost_r, (int, float))
        or not math.isfinite(cost_r)
        or cost_r < 0
    ):
        raise ValueError("cost_r 必须为非负有限数值")
    if (
        isinstance(cost_bps, bool)
        or not isinstance(cost_bps, (int, float))
        or not math.isfinite(cost_bps)
        or cost_bps < 0
    ):
        raise ValueError("cost_bps 必须为非负有限数值")
    if (
        isinstance(partial_exit, bool)
        or not isinstance(partial_exit, (int, float))
        or not math.isfinite(partial_exit)
        or not 0 <= partial_exit < 1
    ):
        raise ValueError("partial_exit 必须在0（含）和1之间")
    if (
        isinstance(breakeven_trigger_r, bool)
        or not isinstance(breakeven_trigger_r, (int, float))
        or not math.isfinite(breakeven_trigger_r)
        or breakeven_trigger_r <= 0
    ):
        raise ValueError("breakeven_trigger_r 必须为大于0的有限数值")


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
    _validate_backtest_params(
        max_hold_bars=max_hold_bars,
        cost_r=cost_r,
        cost_bps=cost_bps,
        partial_exit=partial_exit,
        breakeven_trigger_r=breakeven_trigger_r,
    )
    raw_closed = sorted(
        [bar for bar in bars if bar.closed],
        key=lambda item: _to_cn_naive(item.time),
    )
    for bar in raw_closed:
        bar.validate()
    ordered = list(
        _normalize_bars(
            raw_closed, daily=(str(timeframe or "").strip().lower() == "1d")
        )
    )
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
            symbol=symbol,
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
    symbol: str = "",
) -> tuple[BacktestTrade, int] | None:
    _validate_backtest_params(
        max_hold_bars=max_hold_bars,
        cost_r=cost_r,
        cost_bps=cost_bps,
        partial_exit=partial_exit,
        breakeven_trigger_r=breakeven_trigger_r,
    )
    has_volume_data = any(float(b.volume) > 0 for b in bars)
    prev_day_close: list[float | None] = [None] * len(bars)
    last_prior_close: float | None = None
    cur_day = None
    cur_day_last_close: float | None = None
    for idx_b, b in enumerate(bars):
        d = _to_cn_naive(b.time).date()
        if cur_day is None:
            cur_day = d
            cur_day_last_close = b.close
            prev_day_close[idx_b] = None
        elif d == cur_day:
            prev_day_close[idx_b] = last_prior_close
            cur_day_last_close = b.close
        elif d > cur_day:
            last_prior_close = cur_day_last_close
            cur_day = d
            cur_day_last_close = b.close
            prev_day_close[idx_b] = last_prior_close
        else:
            prior_close: float | None = None
            for prev_j in range(idx_b - 1, -1, -1):
                if _to_cn_naive(bars[prev_j].time).date() < d:
                    prior_close = bars[prev_j].close
                    break
            prev_day_close[idx_b] = prior_close

    def _bar_limit_pct(bar: Bar) -> float:
        return (
            price_limit_filter_pct(symbol, trading_date=bar.time) / 100.0
            if symbol
            else 0.095
        )

    def _is_suspended(bar: Bar) -> bool:
        return has_volume_data and float(bar.volume) <= 0 and float(bar.amount) <= 0

    def _is_one_word_limit_up(idx: int) -> bool:
        if idx < 0 or idx >= len(bars):
            return False
        prev_close = prev_day_close[idx]
        if prev_close is None or prev_close <= 0:
            return False
        b = bars[idx]
        return b.low >= b.high - 1e-6 and (b.close / prev_close - 1.0) >= _bar_limit_pct(b)

    def _is_one_word_limit_down(idx: int) -> bool:
        if idx < 0 or idx >= len(bars):
            return False
        prev_close = prev_day_close[idx]
        if prev_close is None or prev_close <= 0:
            return False
        b = bars[idx]
        return b.low >= b.high - 1e-6 and (b.close / prev_close - 1.0) <= -_bar_limit_pct(b)

    def _is_entry_blocked_by_limit(idx: int) -> bool:
        if plan.direction == "long":
            return _is_one_word_limit_up(idx)
        if plan.direction == "short":
            return _is_one_word_limit_down(idx)
        return False

    def _is_exit_blocked_by_limit(idx: int) -> bool:
        if plan.direction == "long":
            return _is_one_word_limit_down(idx)
        if plan.direction == "short":
            return _is_one_word_limit_up(idx)
        return False

    entry_index = None
    last_index = min(len(bars) - 1, signal_index + max_hold_bars)
    for index in range(signal_index + 1, last_index + 1):
        bar = bars[index]
        if _is_suspended(bar) or _is_entry_blocked_by_limit(index):
            continue
        if _entry_triggered(plan.direction, plan.order_type, plan.entry, bar):
            entry_index = index
            break
    if entry_index is None:
        return None

    entry_bar = bars[entry_index]
    entry_day = _to_cn_naive(entry_bar.time).date()
    exit_last_index = last_index
    if enforce_t1 and _to_cn_naive(bars[exit_last_index].time).date() <= entry_day:
        # Under A-share T+1, a fill on the final bar (or same date) of the holding
        # window cannot legally close on the entry date.  Extend the timeout bar to
        # the earliest bar on a subsequent trading date; if none exists, omit the
        # incomplete trade rather than fabricating a same-day T+0 close.
        next_t1_index = None
        for probe in range(entry_index + 1, len(bars)):
            if _to_cn_naive(bars[probe].time).date() > entry_day:
                next_t1_index = probe
                break
        if next_t1_index is None:
            return None
        exit_last_index = next_t1_index

    is_long = plan.direction == "long"
    filled_at_open = (
        plan.order_type == "market"
        or (
            plan.order_type == "limit"
            and (
                (is_long and entry_bar.open <= plan.entry)
                or (not is_long and entry_bar.open >= plan.entry)
            )
        )
        or (
            plan.order_type == "stop"
            and (
                (is_long and entry_bar.open >= plan.entry)
                or (not is_long and entry_bar.open <= plan.entry)
            )
        )
    )
    entry_price = _entry_fill_price(plan.direction, plan.order_type, plan.entry, entry_bar)
    exit_price = bars[exit_last_index].close
    exit_index = exit_last_index
    outcome = "timeout"
    remaining = 1.0
    realized_per_share = 0.0
    target1_hit = False
    breakeven_armed = False
    active_stop = plan.stop
    legs: list[dict[str, float | str]] = []
    for index in range(entry_index, len(bars)):
        bar = bars[index]
        if enforce_t1 and _to_cn_naive(bar.time).date() <= entry_day:
            continue
        if _is_suspended(bar) or _is_exit_blocked_by_limit(index):
            continue
        # On entry_bar with an intrabar limit/stop fill (not filled at bar.open),
        # bar.open happened strictly BEFORE entry and cannot be used for gap-through
        # exit fills, nor can pre-entry excursions on the approach side of entry_price
        # be treated as post-entry hits. Only excursions past entry_price in the
        # direction of crossing (by IVT) and bar.close are provably post-entry.
        allow_open_gap = index > entry_index or filled_at_open
        if index == entry_index and not filled_at_open:
            if entry_bar.open > entry_price:
                post_low = bar.low
                post_high = max(entry_price, bar.close)
            else:
                post_low = min(entry_price, bar.close)
                post_high = bar.high
        else:
            post_low = bar.low
            post_high = bar.high
        # OHLC has no intrabar path. If stop and target are both touched, use the
        # conservative assumption that the stop happened first.
        if is_long:
            stop_hit = post_low <= active_stop
            target1_touched = post_high >= plan.target1
            target2_touched = post_high >= plan.target2
        else:
            stop_hit = post_high >= active_stop
            target1_touched = post_low <= plan.target1
            target2_touched = post_low <= plan.target2
        if stop_hit:
            fill = _exit_fill_price(
                plan.direction, "stop", active_stop, bar, allow_open_gap=allow_open_gap
            )
            realized_per_share += remaining * _signed_pnl(plan.direction, entry_price, fill)
            legs.append({"reason": "stop", "fraction": remaining, "price": fill})
            exit_price, exit_index = fill, index
            outcome = "breakeven_stop" if breakeven_armed else "stop"
            remaining = 0.0
            break
        # R18-B1: When TP1 or `breakeven_trigger_r` fires AT the bar open (and TP2 does NOT
        # simultaneously fire at the open), `active_stop = entry_price` is strictly armed at
        # `t = bar.open` BEFORE any intraday excursion (`post_low`/`post_high`) or mid-bar TP2!
        tp2_at_open = allow_open_gap and (
            bar.open >= plan.target2 if is_long else bar.open <= plan.target2
        )
        tp1_at_open = (
            (not target1_hit)
            and allow_open_gap
            and (bar.open >= plan.target1 if is_long else bar.open <= plan.target1)
        )
        breakeven_price = (
            entry_price + breakeven_trigger_r * plan.risk
            if is_long
            else entry_price - breakeven_trigger_r * plan.risk
        )
        be_trig_at_open = (
            (not breakeven_armed)
            and allow_open_gap
            and (bar.open >= breakeven_price if is_long else bar.open <= breakeven_price)
        )
        if (not tp2_at_open) and (tp1_at_open or be_trig_at_open):
            if tp1_at_open:
                if partial_exit > 0:
                    first_fraction = min(partial_exit, remaining)
                    first_fill = _exit_fill_price(
                        plan.direction, "limit", plan.target1, bar, allow_open_gap=True
                    )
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
            open_be_hit = (
                post_low <= active_stop if is_long else post_high >= active_stop
            )
            if open_be_hit and remaining > 0:
                be_fill = (
                    active_stop
                    if (active_stop <= post_high if is_long else active_stop >= post_low)
                    else bar.close
                )
                be_fill = (
                    min(be_fill, active_stop, bar.open)
                    if is_long
                    else max(be_fill, active_stop, bar.open)
                )
                realized_per_share += remaining * _signed_pnl(
                    plan.direction, entry_price, be_fill
                )
                legs.append(
                    {
                        "reason": "breakeven_stop",
                        "fraction": remaining,
                        "price": be_fill,
                    }
                )
                exit_price, exit_index, outcome = be_fill, index, "breakeven_stop"
                remaining = 0.0
                break
        if target2_touched:
            if not target1_hit and partial_exit > 0:
                first_fraction = min(partial_exit, remaining)
                first_fill = _exit_fill_price(
                    plan.direction, "limit", plan.target1, bar, allow_open_gap=allow_open_gap
                )
                realized_per_share += first_fraction * _signed_pnl(
                    plan.direction, entry_price, first_fill
                )
                legs.append(
                    {"reason": "target1", "fraction": first_fraction, "price": first_fill}
                )
                remaining -= first_fraction
            second_fill = _exit_fill_price(
                plan.direction, "limit", plan.target2, bar, allow_open_gap=allow_open_gap
            )
            realized_per_share += remaining * _signed_pnl(
                plan.direction, entry_price, second_fill
            )
            legs.append({"reason": "target2", "fraction": remaining, "price": second_fill})
            exit_price, exit_index, outcome = second_fill, index, "target2"
            remaining = 0.0
            break
        tp1_triggered_at_open = False
        if target1_touched and not target1_hit:
            tp1_triggered_at_open = allow_open_gap and (
                bar.open >= plan.target1 if is_long else bar.open <= plan.target1
            )
            if partial_exit > 0:
                first_fraction = min(partial_exit, remaining)
                first_fill = _exit_fill_price(
                    plan.direction, "limit", plan.target1, bar, allow_open_gap=allow_open_gap
                )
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
                if is_long
                else entry_price - breakeven_trigger_r * plan.risk
            )
            favorable_move = (
                post_high >= breakeven_price
                if is_long
                else post_low <= breakeven_price
            )
            if favorable_move:
                active_stop = entry_price
                breakeven_armed = True
        if breakeven_armed and remaining > 0:
            breakeven_crossed = (
                bar.close <= active_stop if is_long else bar.close >= active_stop
            )
            if breakeven_crossed:
                be_fill = (
                    active_stop
                    if (active_stop <= post_high if is_long else active_stop >= post_low)
                    else bar.close
                )
                if tp1_triggered_at_open:
                    be_fill = (
                        min(be_fill, active_stop, bar.open)
                        if is_long
                        else max(be_fill, active_stop, bar.open)
                    )
                realized_per_share += remaining * _signed_pnl(
                    plan.direction, entry_price, be_fill
                )
                legs.append(
                    {
                        "reason": "breakeven_stop",
                        "fraction": remaining,
                        "price": be_fill,
                    }
                )
                exit_price, exit_index, outcome = be_fill, index, "breakeven_stop"
                remaining = 0.0
                break
        if index >= exit_last_index:
            exit_price = bar.close
            exit_index = index
            realized_per_share += remaining * _signed_pnl(
                plan.direction, entry_price, exit_price
            )
            legs.append({"reason": "timeout", "fraction": remaining, "price": exit_price})
            outcome = "timeout"
            remaining = 0.0
            break

    if remaining > 0:
        # No legal (non-suspended, non-limit-blocked) exit bar existed at or after
        # exit_last_index; omit the incomplete trade rather than fabricating a fill.
        return None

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


def _exit_fill_price(
    direction: str,
    order_type: str,
    price: float,
    bar: Bar,
    *,
    allow_open_gap: bool = True,
) -> float:
    if order_type == "market":
        return bar.open
    if not allow_open_gap:
        return price
    if direction == "long":
        return min(price, bar.open) if order_type == "stop" else max(price, bar.open)
    return max(price, bar.open) if order_type == "stop" else min(price, bar.open)


def _signed_pnl(direction: str, entry: float, exit_price: float) -> float:
    return exit_price - entry if direction == "long" else entry - exit_price
