from __future__ import annotations

from collections.abc import Sequence

from .models import Bar


def ema(values: Sequence[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for value in values[1:]:
        out.append(alpha * float(value) + (1.0 - alpha) * out[-1])
    return out


def true_ranges(bars: Sequence[Bar]) -> list[float]:
    if not bars:
        return []
    out = [bars[0].range]
    for previous, current in zip(bars, bars[1:]):
        out.append(
            max(
                current.high - current.low,
                abs(current.high - previous.close),
                abs(current.low - previous.close),
            )
        )
    return out


def atr(bars: Sequence[Bar], period: int = 14) -> list[float]:
    tr = true_ranges(bars)
    if not tr:
        return []
    out = [tr[0]]
    alpha = 1.0 / max(1, period)
    for value in tr[1:]:
        out.append(alpha * value + (1.0 - alpha) * out[-1])
    return out


def overlap_ratio(left: Bar, right: Bar) -> float:
    overlap = max(0.0, min(left.high, right.high) - max(left.low, right.low))
    envelope = max(left.high, right.high) - min(left.low, right.low)
    return overlap / envelope if envelope > 0 else 1.0


def safe_mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0

