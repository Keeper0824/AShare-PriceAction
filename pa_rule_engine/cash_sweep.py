"""Idle-cash money-market sweep helper (Scheme C · 511880 银华日利 / Overnight Repo).

Strictly T-day EOD causal valuation:
- Computes net daily return from real closed daily bars of `511880` (银华日利货币ETF)
  minus realistic annual friction (default 20 bps/yr, matching the 2018-2026 zero-illusion
  audit `LIVE_DEPLOYED_SCHEME_C_E2_MMF511880`).
- Rejects anomalous daily returns outside `[-0.20%, +0.50%]` and falls back conservatively
  to `fallback_ann_pct` (default 1.50%/yr) when live `511880` data is unavailable.
"""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any, Sequence

from .data import _CN_TZ
from .models import Bar
from .realtime import is_cn_trading_day, prev_cn_trading_day

CASH_SWEEP_SYMBOL = "511880"
CASH_SWEEP_NAME = "银华日利(货币ETF)"
CASH_SWEEP_FRICTION_BPS_ANN = 20.0
CASH_SWEEP_FALLBACK_ANN_PCT = 1.50
CASH_SWEEP_TRADING_DAYS_PER_YEAR = 242.0
CASH_SWEEP_MIN_RAW_DAILY = -0.0020
CASH_SWEEP_MAX_RAW_DAILY = 0.0050


def _validate_nonneg_finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为非负有限数值，收到：{value!r}")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} 必须为非负有限数值，收到：{value!r}") from exc
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{name} 必须为非负有限数值，收到：{value!r}")
    return num


def _is_valid_sweep_bar(
    bar: Bar,
    *,
    require_positive_volume: bool,
) -> bool:
    if not getattr(bar, "closed", True):
        return False
    raw_vol = getattr(bar, "volume", 0.0)
    raw_amt = getattr(bar, "amount", 0.0)
    if any(isinstance(v, bool) for v in (bar.open, bar.high, bar.low, bar.close, raw_vol, raw_amt)):
        return False
    try:
        op = float(bar.open)
        hi = float(bar.high)
        lo = float(bar.low)
        cl = float(bar.close)
        vol = float(0.0 if raw_vol is None else raw_vol)
        amt = float(0.0 if raw_amt is None else raw_amt)
    except (TypeError, ValueError, OverflowError):
        return False
    if not all(math.isfinite(v) for v in (op, hi, lo, cl, vol, amt)):
        return False
    if min(op, hi, lo, cl) <= 0.0:
        return False
    if lo > min(op, cl) or hi < max(op, cl):
        return False
    if vol < 0.0 or amt < 0.0:
        return False
    if vol == 0.0 and amt > 0.0:
        return False
    if vol > 0.0 and amt == 0.0:
        return False
    if require_positive_volume:
        return vol > 0.0 and amt > 0.0
    # Even on legacy synthetic bar tests without volume metadata, reject flat zero-vol/zero-amt
    # placeholder bars (O == H == L == C and volume == 0 and amount == 0).
    if vol == 0.0 and amt == 0.0:
        if abs(hi - lo) <= 1e-9 and abs(op - cl) <= 1e-9:
            return False
    return True


def _to_cn_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None and dt.utcoffset() is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def compute_cash_sweep_daily_rate(
    bars: Sequence[Bar] | None,
    *,
    as_of: date | datetime,
    symbol: str = CASH_SWEEP_SYMBOL,
    friction_bps_ann: float = CASH_SWEEP_FRICTION_BPS_ANN,
    fallback_ann_pct: float = CASH_SWEEP_FALLBACK_ANN_PCT,
    require_positive_volume: bool = False,
) -> dict[str, Any]:
    """Compute net daily cash-sweep return for `as_of` from closed daily ETF bars.

    Returns a dictionary with `net_daily_rate`, `raw_daily_rate`, `annualized_pct`,
    and `source` (`"511880_real"` or `"fallback_fixed"`).
    """
    if isinstance(as_of, datetime):
        as_of = _to_cn_naive(as_of).date()
    validated_friction = _validate_nonneg_finite("friction_bps_ann", friction_bps_ann)
    validated_fallback = _validate_nonneg_finite("fallback_ann_pct", fallback_ann_pct)
    friction_daily = validated_friction / 10_000.0 / CASH_SWEEP_TRADING_DAYS_PER_YEAR
    fallback_raw = validated_fallback / 100.0 / CASH_SWEEP_TRADING_DAYS_PER_YEAR

    raw_bars = [
        b
        for b in (bars or ())
        if getattr(b, "closed", True) and _to_cn_naive(b.time).date() <= as_of
    ]
    def _has_positive_finite_metric(raw_val: Any) -> bool:
        if raw_val is None or isinstance(raw_val, bool):
            return False
        try:
            val = float(raw_val)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(val) and val > 0.0

    # N43 + R16-B6: If caller explicitly requests positive volume OR any bar in the feed carries real
    # finite positive volume/amount telemetry, strictly require positive volume AND amount on both evaluated days.
    strict_vol = bool(
        require_positive_volume
        or any(
            _has_positive_finite_metric(getattr(b, "volume", 0.0))
            or _has_positive_finite_metric(getattr(b, "amount", 0.0))
            for b in raw_bars
        )
    )

    # R14-B9 + R16-B6: Detect conflicting or corrupt same-day duplicate bars (|c1 - c2| > 1e-6,
    # unparseable/bool/non-finite/<=0 close, or failing OHLC/sweep validity) so ambiguous or
    # corrupt bars on as_of or prev_day fail closed to fallback_fixed instead of silently overwriting.
    raw_close_by_day: dict[date, float] = {}
    conflicted_days: set[date] = set()
    for b in raw_bars:
        day = _to_cn_naive(b.time).date()
        if isinstance(b.close, bool):
            conflicted_days.add(day)
            continue
        try:
            cl = float(b.close)
        except (TypeError, ValueError, OverflowError):
            conflicted_days.add(day)
            continue
        if (
            not math.isfinite(cl)
            or cl <= 0.0
            or not _is_valid_sweep_bar(b, require_positive_volume=strict_vol)
        ):
            conflicted_days.add(day)
            continue
        prev_cl = raw_close_by_day.get(day)
        if prev_cl is None:
            raw_close_by_day[day] = cl
        elif abs(prev_cl - cl) > 1e-6:
            conflicted_days.add(day)
    ordered = sorted(
        (b for b in raw_bars if _is_valid_sweep_bar(b, require_positive_volume=strict_vol)),
        key=lambda b: _to_cn_naive(b.time),
    )
    by_day: dict[date, Bar] = {}
    for b in ordered:
        by_day[_to_cn_naive(b.time).date()] = b
    days = sorted(by_day.keys())

    # D11 + R17-B4: Require `days[-2]` to be the exact immediately preceding CN trading day on 2024+
    # (matching full CN_STATUTORY_HOLIDAYS coverage 2024–2027) so a dropped intermediate bar NEVER turns
    # a multi-day move into a fake single-day yield!
    prev_day_adjacent = True
    if len(days) >= 2 and days[-1] == as_of:
        if not is_cn_trading_day(as_of):
            prev_day_adjacent = False
        elif as_of.year >= 2024:
            prev_day_adjacent = days[-2] == prev_cn_trading_day(as_of)

    if (
        len(days) >= 2
        and days[-1] == as_of
        and prev_day_adjacent
        and days[-1] not in conflicted_days
        and days[-2] not in conflicted_days
        and not any(days[-2] < cd < days[-1] for cd in conflicted_days)
    ):
        cur_close = float(by_day[days[-1]].close)
        prev_close = float(by_day[days[-2]].close)
        if (
            math.isfinite(cur_close)
            and math.isfinite(prev_close)
            and cur_close > 0
            and prev_close > 0
        ):
            raw_r = cur_close / prev_close - 1.0
            if CASH_SWEEP_MIN_RAW_DAILY <= raw_r <= CASH_SWEEP_MAX_RAW_DAILY:
                # Honest unclamped net daily return (no max(0, ...) free-option noise bias)
                net_r = raw_r - friction_daily
                return {
                    "as_of": as_of.isoformat(),
                    "symbol": str(symbol or CASH_SWEEP_SYMBOL),
                    "name": CASH_SWEEP_NAME if str(symbol or CASH_SWEEP_SYMBOL) == CASH_SWEEP_SYMBOL else str(symbol),
                    "raw_daily_rate": round(raw_r, 8),
                    "net_daily_rate": round(net_r, 8),
                    "annualized_pct": round(net_r * CASH_SWEEP_TRADING_DAYS_PER_YEAR * 100.0, 3),
                    "source": "511880_real",
                }

    net_fb = max(0.0, fallback_raw - friction_daily)
    return {
        "as_of": as_of.isoformat(),
        "symbol": str(symbol or CASH_SWEEP_SYMBOL),
        "name": CASH_SWEEP_NAME if str(symbol or CASH_SWEEP_SYMBOL) == CASH_SWEEP_SYMBOL else str(symbol),
        "raw_daily_rate": round(fallback_raw, 8),
        "net_daily_rate": round(net_fb, 8),
        "annualized_pct": round(net_fb * CASH_SWEEP_TRADING_DAYS_PER_YEAR * 100.0, 3),
        "source": "fallback_fixed",
    }
