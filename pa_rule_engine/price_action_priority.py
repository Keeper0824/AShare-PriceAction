from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from statistics import median
from typing import Iterable
from zoneinfo import ZoneInfo

from .models import Bar

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


PRICE_ACTION_PRIORITY_STRATEGIES = frozenset(
    {"trend_pullback", "leader_breakout_sentiment"}
)


@dataclass(frozen=True)
class PriceActionPriority:
    """Auditable daily-bar priority used only after the normal entry gate."""

    available: bool
    score: float
    positive_signals: tuple[str, ...] = ()
    risk_signals: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "available": self.available,
            "score": round(self.score, 4),
            "positive_signals": list(self.positive_signals),
            "risk_signals": list(self.risk_signals),
            "role": "只重排已经通过原技术条件的候选，不放宽买入门槛",
        }


def price_action_priority(bars: Iterable[Bar]) -> PriceActionPriority:
    """Translate the tested 29-document price-action ranking to closed bars.

    The newest closed daily bar is the signal bar T.  Its score is only used
    to order T+1 candidates, so no T+1 price can enter the calculation.
    """

    ordered = sorted(
        (bar for bar in bars if bar.closed),
        key=lambda bar: _to_cn_naive(bar.time),
    )
    by_date: dict[date, Bar] = {}
    for bar in ordered:
        by_date[_to_cn_naive(bar.time).date()] = bar
    usable = tuple(by_date.values())
    if len(usable) < 66:
        return PriceActionPriority(False, -999.0)
    usable = usable[-130:]
    close = [float(bar.close) for bar in usable]
    open_ = [float(bar.open) for bar in usable]
    high = [float(bar.high) for bar in usable]
    low = [float(bar.low) for bar in usable]
    volume = [float(bar.volume) for bar in usable]
    if any(
        not math.isfinite(value) or value <= 0
        for series in (open_, high, low, close)
        for value in series
    ) or any(not math.isfinite(value) or value < 0 for value in volume):
        return PriceActionPriority(False, -999.0)

    current = close[-1]
    ema20 = _ema(close, 20)
    ema20_5 = _ema(close[:-5], 20)
    ema60 = _ema(close, 60)
    true_ranges = [
        max(
            high[index] - low[index],
            abs(high[index] - close[index - 1]),
            abs(low[index] - close[index - 1]),
        )
        for index in range(len(close) - 14, len(close))
    ]
    atr14 = _mean(true_ranges)
    day_range = high[-1] - low[-1]
    body = abs(close[-1] - open_[-1])
    body_ratio = body / day_range if day_range > 0 else 0.0
    close_location = (close[-1] - low[-1]) / day_range if day_range > 0 else 0.5
    avg_body = _mean([abs(close[index] - open_[index]) for index in range(-11, -1)])
    upper_wick = high[-1] - max(open_[-1], close[-1])
    ret5 = (current / close[-6] - 1.0) * 100.0
    ret20 = (current / close[-21] - 1.0) * 100.0
    ret60 = (current / close[-61] - 1.0) * 100.0

    above8 = sum(value > ema20 for value in close[-8:])
    always_in_long = bool(
        current > ema20
        and ema20 > ema20_5
        and ema20 > ema60
        and above8 >= 6
        and ret20 > 0
    )
    hhhl = bool(
        max(high[-10:]) > max(high[-20:-10])
        and min(low[-10:]) > min(low[-20:-10])
    )
    trend_bar = bool(
        close[-1] > open_[-1]
        and body_ratio >= 0.50
        and close_location >= 0.70
        and atr14 > 0
        and 0.45 <= day_range / atr14 <= 2.0
    )
    prior_range = high[-2] - low[-2]
    prior_body_ratio = (
        abs(close[-2] - open_[-2]) / prior_range if prior_range > 0 else 0.0
    )
    followthrough = bool(
        close[-1] > high[-2]
        and close[-2] > open_[-2]
        and prior_body_ratio >= 0.45
        and close[-1] > open_[-1]
    )

    movement = sum(
        abs(close[index] - close[index - 1])
        for index in range(len(close) - 9, len(close))
    )
    efficiency = abs(close[-1] - close[-10]) / movement if movement > 0 else 0.0
    crossings = sum(
        _sign(close[index - 1] - ema20) * _sign(close[index] - ema20) < 0
        for index in range(len(close) - 9, len(close))
    )
    body_ratios = [
        abs(close[index] - open_[index]) / (high[index] - low[index])
        if high[index] > low[index]
        else 0.0
        for index in range(-10, 0)
    ]
    overlaps: list[float] = []
    for index in range(len(close) - 9, len(close)):
        overlap = max(
            0.0,
            min(high[index], high[index - 1]) - max(low[index], low[index - 1]),
        )
        denominator = min(high[index] - low[index], high[index - 1] - low[index - 1])
        overlaps.append(overlap / denominator if denominator > 0 else 0.0)
    barbwire = bool(
        efficiency < 0.22
        and crossings >= 3
        and median(body_ratios) < 0.45
        and _mean(overlaps) >= 0.50
    )

    strong_bars = 0
    for index in range(len(close) - 6, len(close)):
        local_range = high[index] - low[index]
        if local_range <= 0:
            continue
        local_body = close[index] - open_[index]
        local_location = (close[index] - low[index]) / local_range
        strong_bars += int(
            local_body > 0
            and local_body / local_range >= 0.55
            and local_location >= 0.70
        )
    extension_atr = (current - ema20) / atr14 if atr14 > 0 else 0.0
    exhaustion = bool(
        (body > 0 and upper_wick > body * 0.50)
        or (avg_body > 0 and body < avg_body * 0.30)
        or close[-1] < open_[-1]
    )
    climax = bool(
        ret5 >= 24.0 or extension_atr >= 6.5 or (strong_bars >= 5 and exhaustion)
    )
    high60 = max(high[-60:])
    width10 = max(high[-10:]) - min(low[-10:])
    final_flag = bool(
        ret60 >= 20.0
        and current >= high60 * 0.95
        and atr14 > 0
        and width10 <= atr14 * 3.0
        and efficiency < 0.25
        and crossings >= 2
    )

    local_lows: list[float] = []
    for index in range(len(low) - 12, len(low) - 1):
        if low[index] <= low[index - 1] and low[index] < low[index + 1]:
            local_lows.append(low[index])
    h2_like = bool(
        always_in_long
        and len(local_lows) >= 2
        and local_lows[-1] >= local_lows[-2] * 0.95
        and close[-1] > high[-2]
        and close[-1] > open_[-1]
        and atr14 > 0
        and abs(local_lows[-1] - ema20) <= atr14 * 1.75
    )

    breakout_retest = False
    for lag in range(1, 6):
        position = len(close) - 1 - lag
        if position - 20 < 0:
            continue
        level = max(high[position - 20 : position])
        if close[position] <= level:
            continue
        volume_base = _mean(volume[position - 20 : position])
        breakout_volume = volume[position] / volume_base if volume_base > 0 else 0.0
        if (
            low[-1] <= level * 1.025
            and current >= level * 0.995
            and close[-1] > open_[-1]
            and breakout_volume >= 1.20
        ):
            breakout_retest = True
            break

    volume_base = _mean(volume[-21:-1])
    volume_ratio = volume[-1] / volume_base if volume_base > 0 else 0.0
    score = (
        2.0 * int(always_in_long)
        + 1.5 * int(hhhl)
        + 1.0 * int(trend_bar)
        + 1.2 * int(followthrough)
        + 1.5 * int(h2_like)
        + 1.2 * int(breakout_retest)
        + min(2.0, max(0.0, ret20) / 10.0)
        + min(1.0, max(0.0, volume_ratio - 1.0))
        - 2.0 * int(barbwire)
        - 2.0 * int(climax)
        - 1.5 * int(final_flag)
    )
    positives = tuple(
        label
        for active, label in (
            (always_in_long, "持续上涨结构"),
            (hhhl, "高低点同步抬高"),
            (trend_bar, "强势上涨K线"),
            (followthrough, "连续确认"),
            (h2_like, "二次转强"),
            (breakout_retest, "突破回踩守住"),
        )
        if active
    )
    risks = tuple(
        label
        for active, label in (
            (barbwire, "来回交叉、方向混乱"),
            (climax, "短期过热"),
            (final_flag, "趋势末端收窄"),
        )
        if active
    )
    if not math.isfinite(score):
        return PriceActionPriority(False, -999.0)
    return PriceActionPriority(True, score, positives, risks)


def _ema(values: list[float], period: int) -> float:
    alpha = 2.0 / (period + 1.0)
    output = float(values[0])
    for value in values[1:]:
        output = alpha * float(value) + (1.0 - alpha) * output
    return output


def _mean(values: Iterable[float]) -> float:
    sample = tuple(float(value) for value in values if math.isfinite(float(value)))
    return sum(sample) / len(sample) if sample else 0.0


def _sign(value: float) -> int:
    return 1 if value > 0 else (-1 if value < 0 else 0)
