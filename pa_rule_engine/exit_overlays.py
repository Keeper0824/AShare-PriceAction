from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .models import Bar

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def _sanitize_positive(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return val if (math.isfinite(val) and val > 0.0) else 0.0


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

    cost = _sanitize_positive(avg_cost)
    prev_high = _sanitize_positive(previous_high)
    obs_high = _sanitize_positive(observed_high)
    if cost <= 0.0:
        return {
            "high_water": max(0.0, prev_high, obs_high),
            "active": False,
            "stop": 0.0,
        }
    high_water = max(cost, prev_high, obs_high)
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

    ordered = sorted(
        (bar for bar in bars if bar.closed),
        key=lambda bar: _to_cn_naive(bar.time),
    )
    by_date: dict[date, Bar] = {}
    for bar in ordered:
        by_date[_to_cn_naive(bar.time).date()] = bar
    closed = tuple(by_date.values())
    result: dict[str, Any] = {
        "available": False,
        "triggered": False,
        "as_of": _to_cn_naive(closed[-1].time).date().isoformat() if closed else None,
        "baseline_days": VOLUME_STAGNATION_BASELINE_DAYS,
        "volume_multiple": VOLUME_STAGNATION_MULTIPLE,
        "minimum_gain_pct": VOLUME_STAGNATION_MIN_GAIN_PCT,
    }
    cost = _sanitize_positive(avg_cost)
    if len(closed) < VOLUME_STAGNATION_BASELINE_DAYS + 1 or cost <= 0.0:
        result["reason"] = "至少需要21根已收盘日K和有效持仓成本"
        return result

    latest = closed[-1]
    previous = closed[-2]
    prior = closed[-(VOLUME_STAGNATION_BASELINE_DAYS + 1) : -1]
    prior_volumes = [
        vol
        for bar in prior
        for vol in (_sanitize_positive(getattr(bar, "volume", None)),)
        if vol > 0.0
    ]
    minimum_valid = math.ceil(VOLUME_STAGNATION_BASELINE_DAYS * 0.80)
    prev_close = _sanitize_positive(getattr(previous, "close", None))
    latest_high = _sanitize_positive(getattr(latest, "high", None))
    latest_low = _sanitize_positive(getattr(latest, "low", None))
    latest_close = _sanitize_positive(getattr(latest, "close", None))
    latest_volume = _sanitize_positive(getattr(latest, "volume", None))
    if len(prior_volumes) < minimum_valid or min(prev_close, latest_high, latest_low, latest_close) <= 0.0:
        result["reason"] = "历史成交量或价格数据不足"
        return result
    if (
        latest_high + 1e-9 < latest_low
        or latest_close < latest_low - 1e-9
        or latest_close > latest_high + 1e-9
    ):
        result["reason"] = "当日高低收盘价结构异常"
        return result
    if latest_volume <= 0.0:
        result["reason"] = "当日成交量无效"
        return result

    average_volume = sum(prior_volumes) / len(prior_volumes)
    if not (math.isfinite(average_volume) and average_volume > 0.0):
        result["reason"] = "历史均量计算异常"
        return result
    volume_ratio = latest_volume / average_volume
    close_return_pct = (latest_close / prev_close - 1.0) * 100.0
    high_return_pct = (latest_high / prev_close - 1.0) * 100.0
    gain_pct = (latest_close / cost - 1.0) * 100.0
    day_range = max(0.0, latest_high - latest_low)
    close_location = (
        (latest_close - latest_low) / day_range
        if day_range > 1e-12
        else 1.0
    )
    if not all(
        math.isfinite(v)
        for v in (average_volume, volume_ratio, close_return_pct, high_return_pct, gain_pct, close_location)
    ):
        result["reason"] = "指标计算包含非有限值"
        return result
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
        as_of=_to_cn_naive(latest.time).date().isoformat(),
        average_volume=round(average_volume, 4),
        volume_ratio=round(volume_ratio, 4),
        gain_pct=round(gain_pct, 4),
        close_return_pct=round(close_return_pct, 4),
        high_return_pct=round(high_return_pct, 4),
        close_location=round(close_location, 4),
        latest_close=round(latest_close, 4),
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
