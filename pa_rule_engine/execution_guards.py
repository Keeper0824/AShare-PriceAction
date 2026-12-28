"""Shared quote constraints for the paper broker and historical quote replay."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math

from .universe import (
    _bare_symbol_code,
    _to_cn_naive,
    is_bse_symbol,
    is_chinext_symbol,
    is_etf_symbol,
    is_star_market_symbol,
)

PRICE_BAND_EPSILON = 1e-6


def price_tick(symbol: str) -> float:
    """Return exchange minimum price increment: 0.001 for ETFs, 0.01 for stocks."""
    return 0.001 if is_etf_symbol(symbol) else 0.01


def price_band(symbol: str, previous_close: float | None, day: date | datetime, *,
               is_st: bool = False, exempt: bool = False) -> tuple[float, float]:
    """Estimate regular-session bands. Prefer exchange-supplied bounds when available."""
    if exempt or previous_close is None or isinstance(previous_close, bool):
        return 0.0, math.inf
    try:
        pc_f = float(previous_close)
    except (TypeError, ValueError, OverflowError):
        return 0.0, math.inf
    if not math.isfinite(pc_f) or pc_f <= 0:
        return 0.0, math.inf
    day = _to_cn_naive(day).date() if isinstance(day, datetime) else day
    code6 = _bare_symbol_code(symbol)
    if is_bse_symbol(symbol):
        # BSE stocks carry a ±30% daily limit (rounded half-up to 0.01), regardless of ST flag.
        pct = 30
    else:
        # M06: Align ±20% STAR/ChiNext ETF band (588xxx / 589xxx / 159xxx) with `market_feeds._quote_daily_price_band`
        # while leaving 51xxxx Treasury/Gold defensive ETFs and mainboard stocks at ±10%.
        wide = (
            is_star_market_symbol(symbol)
            or (is_chinext_symbol(symbol) and day >= date(2020, 8, 24))
            or code6.startswith(("588", "589"))
            or (code6.startswith("159") and day >= date(2020, 8, 24))
        )
        pct = 20 if wide else 5 if (is_st and not is_etf_symbol(symbol) and day < date(2026, 7, 6)) else 10
    tick_f = 0.001 if is_etf_symbol(symbol) else 0.01
    if pc_f >= 1e12:
        lo_f = max(tick_f, pc_f * (1.0 - pct / 100.0))
        hi_f = pc_f * (1.0 + pct / 100.0)
        return lo_f, (hi_f if math.isfinite(hi_f) else math.inf)
    tick = Decimal("0.001" if is_etf_symbol(symbol) else "0.01")
    try:
        ref = Decimal(str(previous_close))
        ref_q = ref.quantize(tick, ROUND_HALF_UP)
        delta = ref * pct / 100
        # R31-B12: Quantize fallback `ref_q ± tick` to exchange tick so sub-tick previous_close
        # never yields off-tick bounds!
        lo = min((ref - delta).quantize(tick, ROUND_HALF_UP), ref_q - tick)
        hi = max((ref + delta).quantize(tick, ROUND_HALF_UP), ref_q + tick)
        return float(max(tick, lo)), float(hi)
    except (InvalidOperation, ValueError, OverflowError):
        lo_f = max(tick_f, pc_f * (1.0 - pct / 100.0))
        hi_f = pc_f * (1.0 + pct / 100.0)
        return lo_f, (hi_f if math.isfinite(hi_f) else math.inf)


def is_price_within_band(
    symbol: str,
    price: float,
    previous_close: float | None,
    day: date | datetime,
    *,
    is_st: bool = False,
    exempt: bool = False,
) -> bool:
    """Validate `price` strictly against the security's exchange-rounded daily price band."""
    if isinstance(price, bool) or isinstance(previous_close, bool):
        return False
    try:
        px = float(price)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(px) or px <= 0:
        return False
    # R31-B8: Fail CLOSED on corrupt non-numeric / non-finite / negative `previous_close`
    # instead of collapsing to `(0.0, inf)` and returning True!
    if not exempt and previous_close is not None:
        try:
            pc_chk = float(previous_close)
        except (TypeError, ValueError, OverflowError):
            return False
        if not math.isfinite(pc_chk) or pc_chk < 0.0:
            return False
    lo, hi = price_band(symbol, previous_close, day, is_st=is_st, exempt=exempt)
    if lo > 0 and px < lo - PRICE_BAND_EPSILON:
        return False
    if math.isfinite(hi) and px > hi + PRICE_BAND_EPSILON:
        return False
    return True


def etf_remaining_quantity(previous_amount: float, traded_gross: float, price: float) -> int:
    """All F5 directions and forced sales consume the same 5% daily allowance."""
    if any(isinstance(x, bool) for x in (previous_amount, traded_gross, price)):
        return 0
    try:
        prev_amt = float(previous_amount)
        traded = float(traded_gross)
        px = float(price)
    except (TypeError, ValueError, OverflowError):
        return 0
    if (
        not all(math.isfinite(x) for x in (prev_amt, traded, px))
        or prev_amt <= 0.0
        or traded < 0.0
        or px <= 0.0
    ):
        return 0
    remaining = prev_amt * 0.05 - traded
    if not math.isfinite(remaining) or remaining <= 0.0:
        return 0
    denom = px * 100.0
    if not math.isfinite(denom) or denom <= 0.0:
        return 0
    try:
        lots = (remaining + 1e-8) / denom
    except (OverflowError, ZeroDivisionError):
        return 0
    if not math.isfinite(lots) or lots <= 0.0:
        return 0
    return math.floor(lots) * 100
