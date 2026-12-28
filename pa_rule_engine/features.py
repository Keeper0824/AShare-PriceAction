from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
import math
from zoneinfo import ZoneInfo

from .config import RuleSettings
from .indicators import atr, ema, overlap_ratio, safe_mean
from .models import Bar, Direction, MarketFeatures, Swing

_CN_TZ = ZoneInfo("Asia/Shanghai")


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def compute_features(bars: Sequence[Bar], settings: RuleSettings) -> MarketFeatures:
    ordered = sorted(
        (bar for bar in bars if bar.closed),
        key=lambda bar: _to_cn_naive(bar.time),
    )
    by_ts: dict[datetime, Bar] = {}
    for bar in ordered:
        by_ts[_to_cn_naive(bar.time)] = bar
    clean = list(by_ts.values())
    if clean:
        distinct_dates = {_to_cn_naive(bar.time).date() for bar in clean}
        if len(distinct_dates) >= 10 and len(distinct_dates) / len(clean) >= 0.50:
            by_day: dict[date, Bar] = {}
            for bar in clean:
                by_day[_to_cn_naive(bar.time).date()] = bar
            clean = list(by_day.values())
    if len(clean) < settings.min_bars:
        raise ValueError(f"至少需要 {settings.min_bars} 根已收盘K线，当前只有 {len(clean)} 根")
    for bar in clean:
        bar.validate()

    closes = [bar.close for bar in clean]
    ema20_values = ema(closes, 20)
    ema50_values = ema(closes, 50)
    atr_values = atr(clean, 14)
    atr_now = atr_values[-1]
    if not math.isfinite(atr_now) or atr_now <= 0:
        raise ValueError("ATR 无法计算或为零")

    last = clean[-1]
    ema20_now = ema20_values[-1]
    ema50_now = ema50_values[-1]
    if not (math.isfinite(ema20_now) and math.isfinite(ema50_now)):
        raise ValueError("均线包含非有限数值")
    slope_span = min(6, len(clean) - 1)
    ema20_slope = (ema20_now - ema20_values[-1 - slope_span]) / atr_now
    ema50_slope = (ema50_now - ema50_values[-1 - slope_span]) / atr_now

    swings = _find_swings(clean, left=2, right=2)
    bull_bars, bear_bars = _trend_bar_counts(clean[-8:])
    above_ratio = safe_mean([1.0 if b.close > e else 0.0 for b, e in zip(clean[-10:], ema20_values[-10:])])
    below_ratio = safe_mean([1.0 if b.close < e else 0.0 for b, e in zip(clean[-10:], ema20_values[-10:])])
    same_side_ratio = max(above_ratio, below_ratio)

    direction_score = _direction_score(
        last=last,
        atr_now=atr_now,
        ema20_now=ema20_now,
        ema50_now=ema50_now,
        ema20_slope=ema20_slope,
        ema50_slope=ema50_slope,
        bull_bars=bull_bars,
        bear_bars=bear_bars,
        swings=swings,
    )
    if direction_score >= settings.trend_score_threshold:
        direction: Direction = "bullish"
    elif direction_score <= -settings.trend_score_threshold:
        direction = "bearish"
    else:
        direction = "neutral"

    prior_window = clean[-(settings.range_lookback + 1) : -1]
    if not prior_window:
        prior_window = clean[:-1]
    range_high = max(bar.high for bar in prior_window)
    range_low = min(bar.low for bar in prior_window)
    width = max(range_high - range_low, atr_now * 0.01)
    range_position = (last.close - range_low) / width
    range_width_atr = width / atr_now

    recent = clean[-10:]
    overlaps = [overlap_ratio(a, b) for a, b in zip(recent, recent[1:])]
    overlap_mean = safe_mean(overlaps)
    doji_inside_ratio = safe_mean(
        [
            1.0
            if (bar.range > 0 and bar.body / bar.range <= 0.28)
            or (i > 0 and bar.high <= recent[i - 1].high and bar.low >= recent[i - 1].low)
            else 0.0
            for i, bar in enumerate(recent)
        ]
    )
    recent_width_atr = (max(b.high for b in recent) - min(b.low for b in recent)) / atr_now
    barbwire = (
        overlap_mean >= 0.62
        and doji_inside_ratio >= 0.50
        and recent_width_atr <= 4.5
        and abs(direction_score) < settings.strong_trend_score
    )

    latest_range_atr = last.range / atr_now
    latest_body_ratio = last.body / last.range if last.range > 0 else 0.0
    latest_close_location = (last.close - last.low) / last.range if last.range > 0 else 0.5
    return_5d = _period_return_pct(clean, 5)
    return_20d = _period_return_pct(clean, 20)
    high_60 = max(bar.high for bar in clean[-60:])
    distance_from_60d_high = (last.close / high_60 - 1.0) * 100 if high_60 else 0.0
    ema20_extension_atr = (last.close - ema20_now) / atr_now
    recent_peak = max(bar.high for bar in clean[-6:-1])
    recent_drawdown_atr = max(0.0, recent_peak - last.low) / atr_now
    breakout_base = clean[-11:-1]
    breakout_base_width_atr = (
        (max(bar.high for bar in breakout_base) - min(bar.low for bar in breakout_base))
        / atr_now
    )
    # Compare the signal bar with the *previous* 20 closed bars.  Excluding the
    # current amount avoids muting the very expansion that the factor is meant
    # to detect.  CSV fixtures without amount data stay neutral.
    prior_amounts = [bar.amount for bar in clean[-21:-1] if bar.amount > 0]
    if last.amount > 0 and prior_amounts:
        amount_ma20 = safe_mean(prior_amounts)
        volume_ratio = last.amount / amount_ma20 if amount_ma20 > 0 else 1.0
    else:
        volume_ratio = 1.0
    if volume_ratio >= settings.volume_expanding_ratio:
        volume_trend = "expanding"
    elif volume_ratio <= settings.volume_shrinking_ratio:
        volume_trend = "shrinking"
    else:
        volume_trend = "neutral"
    price_signal_long = _signal_quality(
        last,
        atr_now,
        side="long",
        volume_ratio=volume_ratio,
        use_volume_factor=False,
    )
    price_signal_short = _signal_quality(
        last,
        atr_now,
        side="short",
        volume_ratio=volume_ratio,
        use_volume_factor=False,
    )
    signal_long = _signal_quality(
        last,
        atr_now,
        side="long",
        volume_ratio=volume_ratio,
        use_volume_factor=settings.use_volume_factor,
    )
    signal_short = _signal_quality(
        last,
        atr_now,
        side="short",
        volume_ratio=volume_ratio,
        use_volume_factor=settings.use_volume_factor,
    )

    touched_ema20 = any(
        bar.low <= e <= bar.high
        for bar, e in zip(clean[-4:], ema20_values[-4:])
    )
    if direction == "bullish":
        recent_peak = max(bar.high for bar in clean[-12:])
        pullback_depth = max(0.0, recent_peak - last.low) / atr_now
    elif direction == "bearish":
        recent_trough = min(bar.low for bar in clean[-12:])
        pullback_depth = max(0.0, last.high - recent_trough) / atr_now
    else:
        pullback_depth = 0.0
    pullback_legs, second_entry_label = _pullback_entry_count(clean[-14:], direction)

    breakout_buffer = settings.breakout_atr_buffer * atr_now
    breakout_up = last.close > range_high + breakout_buffer
    breakout_down = last.close < range_low - breakout_buffer
    follow_up, follow_down, failed_up, failed_down = _breakout_context(
        clean, atr_now, settings.range_lookback, settings.breakout_atr_buffer
    )

    regime, regime_confidence = _classify_regime(
        direction_score=direction_score,
        same_side_ratio=same_side_ratio,
        overlap_mean=overlap_mean,
        doji_inside_ratio=doji_inside_ratio,
        latest_range_atr=latest_range_atr,
        latest_body_ratio=latest_body_ratio,
        pullback_depth=pullback_depth,
        barbwire=barbwire,
        strong_threshold=settings.strong_trend_score,
        trend_threshold=settings.trend_score_threshold,
    )
    supports, resistances = _structure_levels(
        swings=swings,
        current=last.close,
        range_low=range_low,
        range_high=range_high,
        atr_now=atr_now,
    )

    notes: list[str] = []
    if barbwire:
        notes.append("近10根K线重叠和十字/内包比例偏高，属于铁丝网候选")
    if latest_range_atr > settings.max_signal_bar_atr:
        notes.append(f"最新K线长度为 {latest_range_atr:.2f} ATR，追价风险较高")
    if breakout_up or breakout_down:
        notes.append("最新收盘已离开前序结构区间")
    if failed_up or failed_down:
        notes.append("检测到突破后重新收回区间的失败突破")
    if settings.use_volume_factor:
        notes.append(f"当前成交额为前20根均值的 {volume_ratio:.2f} 倍（{volume_trend}）")

    return MarketFeatures(
        bar_count=len(clean),
        last_time=last.time,
        last_close=last.close,
        atr14=atr_now,
        ema20=ema20_now,
        ema50=ema50_now,
        ema20_slope_atr=ema20_slope,
        ema50_slope_atr=ema50_slope,
        direction=direction,
        direction_score=direction_score,
        regime=regime,
        regime_confidence=regime_confidence,
        range_high=range_high,
        range_low=range_low,
        range_position=range_position,
        range_width_atr=range_width_atr,
        overlap_mean_10=overlap_mean,
        doji_inside_ratio_10=doji_inside_ratio,
        same_side_ratio_10=same_side_ratio,
        bull_trend_bars_8=bull_bars,
        bear_trend_bars_8=bear_bars,
        latest_range_atr=latest_range_atr,
        latest_body_ratio=latest_body_ratio,
        latest_close_location=latest_close_location,
        signal_quality_long=signal_long,
        signal_quality_short=signal_short,
        touched_ema20_recently=touched_ema20,
        pullback_depth_atr=pullback_depth,
        pullback_legs=pullback_legs,
        second_entry_label=second_entry_label,
        breakout_up=breakout_up,
        breakout_down=breakout_down,
        follow_through_up=follow_up,
        follow_through_down=follow_down,
        failed_breakout_up=failed_up,
        failed_breakout_down=failed_down,
        barbwire=barbwire,
        volume_ratio_20=round(volume_ratio, 4),
        volume_trend=volume_trend,
        price_signal_quality_long=price_signal_long,
        price_signal_quality_short=price_signal_short,
        swings=tuple(swings),
        support_levels=tuple(supports),
        resistance_levels=tuple(resistances),
        notes=tuple(notes),
        return_5d_pct=round(return_5d, 4),
        return_20d_pct=round(return_20d, 4),
        distance_from_60d_high_pct=round(distance_from_60d_high, 4),
        ema20_extension_atr=round(ema20_extension_atr, 4),
        recent_drawdown_atr=round(recent_drawdown_atr, 4),
        breakout_base_width_atr=round(breakout_base_width_atr, 4),
    )


def _period_return_pct(bars: Sequence[Bar], sessions: int) -> float:
    if sessions < 1 or len(bars) <= sessions:
        return 0.0
    base = bars[-1 - sessions].close
    return (bars[-1].close / base - 1.0) * 100 if base else 0.0


def _direction_score(
    *,
    last: Bar,
    atr_now: float,
    ema20_now: float,
    ema50_now: float,
    ema20_slope: float,
    ema50_slope: float,
    bull_bars: int,
    bear_bars: int,
    swings: Sequence[Swing],
) -> float:
    score = 0.0
    if last.close > ema20_now + 0.10 * atr_now:
        score += 1.0
    elif last.close < ema20_now - 0.10 * atr_now:
        score -= 1.0
    if ema20_now > ema50_now + 0.10 * atr_now:
        score += 1.4
    elif ema20_now < ema50_now - 0.10 * atr_now:
        score -= 1.4
    if ema20_slope > 0.18:
        score += 1.3
    elif ema20_slope < -0.18:
        score -= 1.3
    if ema50_slope > 0.08:
        score += 0.8
    elif ema50_slope < -0.08:
        score -= 0.8
    score += max(-1.2, min(1.2, (bull_bars - bear_bars) * 0.30))

    highs = [s.price for s in swings if s.kind == "high"][-2:]
    lows = [s.price for s in swings if s.kind == "low"][-2:]
    if len(highs) == 2 and len(lows) == 2:
        if highs[-1] > highs[-2] and lows[-1] > lows[-2]:
            score += 1.0
        elif highs[-1] < highs[-2] and lows[-1] < lows[-2]:
            score -= 1.0
    return round(score, 3)


def _find_swings(bars: Sequence[Bar], *, left: int, right: int) -> list[Swing]:
    out: list[Swing] = []
    for i in range(left, len(bars) - right):
        window = bars[i - left : i + right + 1]
        bar = bars[i]
        if bar.high == max(x.high for x in window) and sum(x.high == bar.high for x in window) == 1:
            out.append(Swing(i, bar.time, "high", bar.high))
        if bar.low == min(x.low for x in window) and sum(x.low == bar.low for x in window) == 1:
            out.append(Swing(i, bar.time, "low", bar.low))
    return out[-12:]


def _trend_bar_counts(bars: Sequence[Bar]) -> tuple[int, int]:
    bull = 0
    bear = 0
    for bar in bars:
        ratio = bar.body / bar.range if bar.range > 0 else 0.0
        close_loc = (bar.close - bar.low) / bar.range if bar.range > 0 else 0.5
        if bar.is_bull and ratio >= 0.5 and close_loc >= 0.70:
            bull += 1
        if bar.is_bear and ratio >= 0.5 and close_loc <= 0.30:
            bear += 1
    return bull, bear


def _pullback_entry_count(bars: Sequence[Bar], direction: Direction) -> tuple[int, str | None]:
    """Approximate Brooks H1/H2/L1/L2 from discrete pullback legs.

    A new adverse leg starts when price makes a fresh adverse extreme after an
    intervening counter move.  The latest bar must then trigger back with trend.
    This deliberately avoids labelling every one-bar fluctuation as H2/L2.
    """
    if direction == "neutral" or len(bars) < 5:
        return 0, None
    legs = 0
    adverse_active = False
    for previous, current in zip(bars[:-2], bars[1:-1]):
        if direction == "bullish":
            adverse = current.low < previous.low and current.close <= previous.close
            reset = current.high > previous.high and current.close > previous.close
        else:
            adverse = current.high > previous.high and current.close >= previous.close
            reset = current.low < previous.low and current.close < previous.close
        if adverse and not adverse_active:
            legs += 1
            adverse_active = True
        elif reset:
            adverse_active = False
    previous, latest = bars[-2], bars[-1]
    if direction == "bullish":
        triggered = latest.is_bull and latest.high > previous.high and latest.close > previous.close
        prefix = "H"
    else:
        triggered = latest.is_bear and latest.low < previous.low and latest.close < previous.close
        prefix = "L"
    if not triggered or legs <= 0:
        return legs, None
    return legs, f"{prefix}{min(legs, 2)}"


def _signal_quality(
    bar: Bar,
    atr_now: float,
    *,
    side: str,
    volume_ratio: float = 1.0,
    use_volume_factor: bool = False,
) -> int:
    if not all(
        math.isfinite(v)
        for v in (bar.open, bar.high, bar.low, bar.close, atr_now)
    ):
        return 0
    if atr_now <= 0:
        return 0
    bar_range = bar.range
    if not math.isfinite(bar_range) or bar_range <= 0:
        return 0
    body_ratio = bar.body / bar_range
    close_loc = (bar.close - bar.low) / bar_range
    range_atr = bar_range / atr_now
    if not (
        math.isfinite(body_ratio)
        and math.isfinite(close_loc)
        and math.isfinite(range_atr)
    ):
        return 0
    direction_ok = bar.is_bull if side == "long" else bar.is_bear
    extreme_close = close_loc if side == "long" else 1.0 - close_loc
    score = 20
    score += int(30 * body_ratio)
    score += int(30 * extreme_close)
    score += 15 if direction_ok else -20
    if 0.45 <= range_atr <= 1.35:
        score += 10
    elif range_atr > 1.8:
        score -= 20
    if use_volume_factor and math.isfinite(volume_ratio):
        if direction_ok:
            if volume_ratio >= 1.3:
                score += 18
            elif volume_ratio >= 1.0:
                score += 8
            elif volume_ratio < 0.7:
                score -= 15
        else:
            if volume_ratio >= 1.3:
                score -= 15
            elif volume_ratio <= 0.7:
                score += 10
    return max(0, min(100, score))


def _breakout_context(
    bars: Sequence[Bar], atr_now: float, lookback: int, buffer_atr: float
) -> tuple[bool, bool, bool, bool]:
    if len(bars) < 24:
        return False, False, False, False
    base = bars[-min(lookback + 2, len(bars)) : -2]
    previous, current = bars[-2], bars[-1]
    high = max(b.high for b in base)
    low = min(b.low for b in base)
    buffer = buffer_atr * atr_now
    prev_up = previous.close > high + buffer
    prev_down = previous.close < low - buffer
    follow_up = prev_up and current.close > high and current.close >= previous.close - 0.15 * atr_now
    follow_down = prev_down and current.close < low and current.close <= previous.close + 0.15 * atr_now
    failed_up = previous.high > high + buffer and current.close < high
    failed_down = previous.low < low - buffer and current.close > low
    return follow_up, follow_down, failed_up, failed_down


def _classify_regime(
    *,
    direction_score: float,
    same_side_ratio: float,
    overlap_mean: float,
    doji_inside_ratio: float,
    latest_range_atr: float,
    latest_body_ratio: float,
    pullback_depth: float,
    barbwire: bool,
    strong_threshold: float,
    trend_threshold: float,
) -> tuple[str, int]:
    if latest_range_atr >= 2.2 and latest_body_ratio >= 0.65:
        return "spike", 82
    if barbwire:
        return "barbwire", 86
    strength = abs(direction_score)
    if strength >= strong_threshold and same_side_ratio >= 0.80 and overlap_mean < 0.48:
        return "tight_channel", min(95, int(70 + strength * 4))
    if strength >= trend_threshold and same_side_ratio >= 0.65:
        if pullback_depth >= 2.2 or overlap_mean >= 0.58:
            return "broad_channel", 72
        return "normal_channel", min(90, int(65 + strength * 4))
    if strength >= trend_threshold and overlap_mean >= 0.52:
        return "trending_range", 68
    if overlap_mean >= 0.48 or doji_inside_ratio >= 0.40 or strength < trend_threshold:
        return "trading_range", 74 if overlap_mean >= 0.55 else 64
    return "unknown", 45


def _structure_levels(
    *,
    swings: Sequence[Swing],
    current: float,
    range_low: float,
    range_high: float,
    atr_now: float,
) -> tuple[list[float], list[float]]:
    supports = [range_low] + [s.price for s in swings if s.kind == "low" and s.price < current]
    resistances = [range_high] + [s.price for s in swings if s.kind == "high" and s.price > current]
    supports = _dedupe_levels(sorted(supports, reverse=True), atr_now)[:4]
    resistances = _dedupe_levels(sorted(resistances), atr_now)[:4]
    return supports, resistances


def _dedupe_levels(levels: Sequence[float], atr_now: float) -> list[float]:
    out: list[float] = []
    tolerance = max(atr_now * 0.18, 1e-8)
    for level in levels:
        if not any(abs(level - existing) <= tolerance for existing in out):
            out.append(round(level, 4))
    return out
