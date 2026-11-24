from __future__ import annotations

import math
from datetime import date
from typing import Any, Iterable

from .models import Bar


SMALL_CAP_REVERSAL = "small_cap_reversal"
VOLUME_STAGNATION_BASELINE_DAYS = 20
VOLUME_STAGNATION_MULTIPLE = 1.50
VOLUME_STAGNATION_MIN_GAIN_PCT = 8.0
VOLUME_STAGNATION_MIN_RETURN_PCT = -2.0
VOLUME_STAGNATION_MAX_RETURN_PCT = 2.5
VOLUME_STAGNATION_MIN_HIGH_RETURN_PCT = 1.0
VOLUME_STAGNATION_MAX_CLOSE_LOCATION = 0.65

# Frozen from the 2018-2026 point-in-time replay.  This overlay belongs only
# to trend-pullback positions; it is deliberately not a universal stop.
TREND_PROFIT_TRAIL_ACTIVATE_PCT = 25.0
TREND_PROFIT_TRAIL_GIVEBACK_PCT = 15.0


def next_trend_profit_trail(
    *,
    avg_cost: float,
    previous_high: float,
    observed_high: float,
    was_active: bool,
) -> dict[str, float | bool]:
    """Update the stop after a daily bar closes for later sessions only."""

    cost = float(avg_cost)
    high_water = max(cost, float(previous_high or 0), float(observed_high or 0))
    active = bool(
        was_active
        or high_water >= cost * (1.0 + TREND_PROFIT_TRAIL_ACTIVATE_PCT / 100.0)
    )
    stop = (
        max(
            cost,
            high_water * (1.0 - TREND_PROFIT_TRAIL_GIVEBACK_PCT / 100.0),
        )
        if active
        else 0.0
    )
    return {"high_water": high_water, "active": active, "stop": stop}


def small_cap_volume_stagnation_signal(
    bars: Iterable[Bar],
    *,
    avg_cost: float,
) -> dict[str, Any]:
    """Evaluate the frozen small-cap profit-taking overlay at a daily close.

    The latest closed bar is the observation day T.  This function only
    decides whether an exit should be queued; matching is deliberately left to
    a later trading session so the observed T close can never become its own
    execution price.
    """

    closed = tuple(sorted((bar for bar in bars if bar.closed), key=lambda bar: bar.time))
    result: dict[str, Any] = {
        "available": False,
        "triggered": False,
        "as_of": closed[-1].time.date().isoformat() if closed else None,
        "baseline_days": VOLUME_STAGNATION_BASELINE_DAYS,
        "volume_multiple": VOLUME_STAGNATION_MULTIPLE,
        "minimum_gain_pct": VOLUME_STAGNATION_MIN_GAIN_PCT,
    }
    if len(closed) < VOLUME_STAGNATION_BASELINE_DAYS + 1 or avg_cost <= 0:
        result["reason"] = "至少需要21根已收盘日K和有效持仓成本"
        return result

    latest = closed[-1]
    previous = closed[-2]
    prior = closed[-(VOLUME_STAGNATION_BASELINE_DAYS + 1) : -1]
    prior_volumes = [
        float(bar.volume)
        for bar in prior
        if math.isfinite(float(bar.volume)) and float(bar.volume) > 0
    ]
    minimum_valid = math.ceil(VOLUME_STAGNATION_BASELINE_DAYS * 0.80)
    prices = (previous.close, latest.high, latest.low, latest.close)
    if len(prior_volumes) < minimum_valid or not all(
        math.isfinite(float(value)) and float(value) > 0 for value in prices
    ):
        result["reason"] = "历史成交量或价格数据不足"
        return result
    if not math.isfinite(float(latest.volume)) or float(latest.volume) <= 0:
        result["reason"] = "当日成交量无效"
        return result

    average_volume = sum(prior_volumes) / len(prior_volumes)
    volume_ratio = float(latest.volume) / average_volume
    close_return_pct = (float(latest.close) / float(previous.close) - 1.0) * 100.0
    high_return_pct = (float(latest.high) / float(previous.close) - 1.0) * 100.0
    gain_pct = (float(latest.close) / float(avg_cost) - 1.0) * 100.0
    day_range = max(0.0, float(latest.high) - float(latest.low))
    close_location = (
        (float(latest.close) - float(latest.low)) / day_range
        if day_range > 1e-12
        else 1.0
    )
    triggered = bool(
        volume_ratio >= VOLUME_STAGNATION_MULTIPLE
        and gain_pct >= VOLUME_STAGNATION_MIN_GAIN_PCT
        and close_return_pct >= VOLUME_STAGNATION_MIN_RETURN_PCT
        and close_return_pct <= VOLUME_STAGNATION_MAX_RETURN_PCT
        and high_return_pct >= VOLUME_STAGNATION_MIN_HIGH_RETURN_PCT
        and close_location <= VOLUME_STAGNATION_MAX_CLOSE_LOCATION
    )
    result.update(
        available=True,
        triggered=triggered,
        as_of=latest.time.date().isoformat(),
        average_volume=round(average_volume, 4),
        volume_ratio=round(volume_ratio, 4),
        gain_pct=round(gain_pct, 4),
        close_return_pct=round(close_return_pct, 4),
        high_return_pct=round(high_return_pct, 4),
        close_location=round(close_location, 4),
        latest_close=round(float(latest.close), 4),
        reason=(
            "满足小市值放量滞涨止盈，等待下一交易日开盘"
            if triggered
            else "未同时满足量比、已有浮盈和价格走弱条件"
        ),
    )
    return result


def signal_date(value: dict[str, Any]) -> date | None:
    raw = value.get("as_of")
    try:
        return date.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None
