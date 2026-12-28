"""Causal 09:30 open-session market sentiment brake (F8: Principle 5 + Principle 1).

Validated by 5-layer anti-overfitting audit (2018-2026 continuous + 2013-2017 crash):
  - Principle 5 (Top-7 turnover leaders open check):
      Of yesterday's (T-1) Top-7 highest-turnover mainboard non-ST stocks,
      if fewer than 3 open higher on T (`open > prev_close`), scale all
      offensive automatic buy orders (`trend`, `range`, `fast`, `small`, `crowd`)
      by `0.70x`.
  - Principle 1 (Mainboard open breadth check):
      If >= 60% of mainboard non-ST stocks open lower on T (`open < prev_close`,
      corresponding to ~3,000 stocks down across A-shares), scale momentum
      automatic buy orders (`trend`, `fast`, `crowd`) by `0.50x`.
  - Combined F8 scale: `min(top7_scale, open_down_scale)`.
  - Never applies to `bear_cash_sleeve` or manual orders, and never liquidates
    existing positions at the open.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

try:
    from curl_cffi import requests as _http  # type: ignore[import-not-found]

    _CURL_CFFI = True
except ImportError:  # pragma: no cover
    import requests as _http

    _CURL_CFFI = False

import requests as _requests

from .data import DataError, FetchResult
from .realtime import RealtimeQuote, is_cn_trading_day, prev_cn_trading_day
from .strategy_router import (
    CROWDING_MOMENTUM,
    FAST_BREAKOUT,
    RANGE_ROTATION,
    SMALL_CAP_REVERSAL,
    TREND,
)
from .universe import EquitySnapshot, _bare_symbol_code, _expected_market_for_code, is_main_board_symbol

_CN_TZ = ZoneInfo("Asia/Shanghai")
_STRICT_HMS_DT_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
)


def _to_cn_naive_f8(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(_CN_TZ).replace(tzinfo=None)
    return dt


def is_valid_f8_timestamp(raw: Any) -> bool:
    """Return True only when `raw` has an explicit date and HH:MM:SS time (A10)."""
    s = str(raw or "").strip()
    if not s or not _STRICT_HMS_DT_RE.match(s):
        return False
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00").replace(" ", "T"))
        return True
    except ValueError:
        return False
_EM_HOSTS = (
    "push2.eastmoney.com",
    "push2delay.eastmoney.com",
    "82.push2.eastmoney.com",
)


@dataclass(frozen=True)
class OpenSentimentBrakeConfig:
    enabled: bool = True
    profile: str = "F8_Top7S07All_OD60Mom"
    top7_count: int = 7
    top7_min_up: int = 3
    top7_min_valid: int = 5
    top7_scale: float = 0.70
    open_down_threshold: float = 0.60
    open_down_min_valid: int = 1200
    open_down_scale: float = 0.50
    offensive_strategies: tuple[str, ...] = (
        TREND,
        RANGE_ROTATION,
        FAST_BREAKOUT,
        SMALL_CAP_REVERSAL,
        CROWDING_MOMENTUM,
    )
    momentum_strategies: tuple[str, ...] = (
        TREND,
        FAST_BREAKOUT,
        CROWDING_MOMENTUM,
    )


DEFAULT_F8_CONFIG = OpenSentimentBrakeConfig()


def _is_valid_mainboard_name(name: str) -> bool:
    upper = "".join(unicodedata.normalize("NFKC", str(name or "")).upper().split())
    if not upper:
        return True
    return "ST" not in upper and "退" not in upper


def watchlist_fingerprint(watchlist: Mapping[str, Any] | None) -> str:
    """Return deterministic 16-char SHA-256 fingerprint of a non-empty Top-7 watchlist (`as_of` + sorted unique items)."""
    if not isinstance(watchlist, Mapping):
        return ""
    raw_as_of = watchlist.get("as_of")
    if raw_as_of is None or str(raw_as_of).strip() == "":
        as_of = ""
    else:
        try:
            as_of = _parse_trade_date_cn(raw_as_of).isoformat()
        except (TypeError, ValueError):
            as_of = str(raw_as_of).strip()
    raw_items = watchlist.get("items")
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return ""
    dedup_items: dict[str, float] = {}
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        raw_sym = str(item.get("symbol") or "").strip()
        if not raw_sym:
            continue
        norm_sym = _bare_symbol_code(raw_sym) or raw_sym
        if not norm_sym:
            continue
        pc = round(_safe_float(item.get("prev_close"), 0.0), 4)
        # Deterministic canonicalization across duplicate/alias items
        if norm_sym not in dedup_items or (dedup_items[norm_sym] <= 0.0 and pc > 0.0):
            dedup_items[norm_sym] = pc
    # R31-B1: An empty-items watchlist (e.g. `{"as_of": "2026-03-09", "items": []}`) MUST return
    # empty fingerprint `""` so it never deadlocks `_open_sentiment_causality_block`!
    if not dedup_items:
        return ""
    items = sorted((sym, pc) for sym, pc in dedup_items.items())
    payload = json.dumps({"as_of": as_of, "items": items}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_top7_turnover_watchlist(
    fetches: Mapping[str, FetchResult],
    *,
    universe: Iterable[EquitySnapshot] | None = None,
    as_of: date | None = None,
    top_n: int = 7,
) -> dict[str, Any]:
    """Extract T-1 Top-N highest-turnover mainboard non-ST stocks from closed daily bars."""
    norm_as_of = _parse_trade_date_cn(as_of) if as_of is not None else None
    name_map: dict[str, str] = {}
    if universe is not None:
        for item in universe:
            raw_u = str(item.symbol or "").strip()
            norm_u = _bare_symbol_code(raw_u) or raw_u
            if not norm_u:
                continue
            u_name = str(item.name or "").strip()
            if not u_name:
                continue
            prev_u = name_map.get(norm_u)
            if prev_u is None:
                name_map[norm_u] = u_name
            elif not _is_valid_mainboard_name(u_name):
                name_map[norm_u] = u_name
            elif _is_valid_mainboard_name(prev_u) and u_name < prev_u:
                name_map[norm_u] = u_name

    grouped_fetches: dict[str, list[tuple[str, FetchResult]]] = {}
    for raw_sym, fetched in sorted(
        fetches.items(), key=lambda kv: (str(kv[0] or "").strip(), str(kv[0] or ""))
    ):
        raw_s = str(raw_sym or "").strip()
        if not is_main_board_symbol(raw_s):
            continue
        symbol = _bare_symbol_code(raw_s) or raw_s
        if not symbol:
            continue
        grouped_fetches.setdefault(symbol, []).append((raw_s, fetched))

    latest_per_symbol: list[tuple[date, str, str, float, float]] = []
    # R31-B2: Keep each symbol's best closed bar indexed by `b_date` so falling back to
    # `dominant_closed_date` (T-1) NEVER drops mega-cap leaders whose feed already has a T bar!
    per_symbol_by_date: dict[str, dict[date, tuple[datetime, str, str, float, float]]] = {}

    for symbol in sorted(grouped_fetches):
        entries = grouped_fetches[symbol]
        mapped_name = name_map.get(symbol)
        if mapped_name and not _is_valid_mainboard_name(mapped_name):
            continue
        rejected_name = False
        fallback_alias_name = ""
        for _raw_s, fetched in entries:
            f_name = str(getattr(fetched, "name", "") or "").strip()
            if f_name:
                if not _is_valid_mainboard_name(f_name):
                    rejected_name = True
                    break
                if not fallback_alias_name:
                    fallback_alias_name = f_name
        if rejected_name:
            continue

        best: tuple[datetime, str, date, str, float, float] | None = None
        sym_by_d: dict[date, tuple[datetime, str, str, float, float]] = {}
        for raw_s, fetched in entries:
            bars = getattr(fetched, "bars", ()) or ()
            cand_name = (
                mapped_name
                or str(getattr(fetched, "name", "") or "").strip()
                or fallback_alias_name
                or symbol
            )
            chosen: tuple[datetime, date, Any] | None = None
            for bar in bars:
                if not getattr(bar, "closed", True):
                    continue
                b_dt = _to_cn_naive_f8(bar.time)
                b_date = b_dt.date()
                if norm_as_of is not None and b_date > norm_as_of:
                    continue
                b_amt = _safe_float(getattr(bar, "amount", 0.0), 0.0)
                b_close = _safe_float(getattr(bar, "close", 0.0), 0.0)
                if b_amt > 0 and b_close > 0:
                    prev_d = sym_by_d.get(b_date)
                    if prev_d is None or b_dt > prev_d[0]:
                        sym_by_d[b_date] = (b_dt, raw_s, cand_name, b_amt, b_close)
                if chosen is None or b_dt >= chosen[0]:
                    chosen = (b_dt, b_date, bar)
            if chosen is None:
                continue
            b_dt, b_date, bar = chosen
            amt = _safe_float(getattr(bar, "amount", 0.0), 0.0)
            close = _safe_float(getattr(bar, "close", 0.0), 0.0)
            if amt <= 0 or close <= 0:
                continue
            if best is None or b_dt > best[0]:
                # Entries are sorted deterministically by raw_s, so strict `>`
                # picks the freshest closed bar and breaks ties by smallest raw_s.
                best = (b_dt, raw_s, b_date, cand_name, amt, close)

        if sym_by_d:
            per_symbol_by_date[symbol] = sym_by_d
        if best is None:
            continue
        _b_dt, _raw_s, b_date, name, amt, close = best
        latest_per_symbol.append((b_date, symbol, name, amt, close))

    if not latest_per_symbol:
        return {"as_of": norm_as_of.isoformat() if norm_as_of else None, "items": []}

    date_counts = Counter(row[0] for row in latest_per_symbol)
    dominant_closed_date = max(date_counts.items(), key=lambda pair: (pair[1], pair[0]))[0]

    def _rows_for_date(d: date) -> list[tuple[date, str, str, float, float]]:
        out_r: list[tuple[date, str, str, float, float]] = []
        for sym_k, by_d in per_symbol_by_date.items():
            rec = by_d.get(d)
            if rec is not None:
                _dt_r, _rs_r, nm_r, amt_r, cl_r = rec
                out_r.append((d, sym_k, nm_r, amt_r, cl_r))
        return out_r

    target_date = norm_as_of or dominant_closed_date
    same_day = _rows_for_date(target_date)
    if len(same_day) < top_n:
        same_day = _rows_for_date(dominant_closed_date)
        target_date = dominant_closed_date
    same_day.sort(key=lambda row: (-row[3], row[1]))

    items = [
        {
            "symbol": sym,
            "name": name,
            "amount": round(amt, 2),
            "prev_close": round(close, 4),
        }
        for _d, sym, name, amt, close in same_day[: max(1, int(top_n))]
    ]
    return {"as_of": target_date.isoformat(), "items": items}


def evaluate_top7_open(
    watchlist: Mapping[str, Any] | None,
    quotes: Mapping[str, RealtimeQuote],
    *,
    trading_date: date | datetime,
    config: OpenSentimentBrakeConfig = DEFAULT_F8_CONFIG,
    as_of_time: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate Principle 5: how many of T-1 Top-7 turnover stocks opened higher today."""
    try:
        norm_trading_date = (
            _parse_trade_date_cn(trading_date) if trading_date is not None else None
        )
    except (TypeError, ValueError):
        norm_trading_date = None
    if norm_trading_date is None:
        return {
            "available": False,
            "watchlist_as_of": None,
            "watchlist_fingerprint": watchlist_fingerprint(watchlist),
            "evaluated": 0,
            "total": 0,
            "open_up": 0,
            "min_up": config.top7_min_up,
            "triggered": False,
            "scale": 1.0,
            "details": [],
            "reason": "invalid_trading_date",
        }
    trading_date = norm_trading_date
    raw_items = list((watchlist or {}).get("items") or ())
    dedup_items: list[tuple[str, str, Mapping[str, Any]]] = []
    seen_item_symbols: set[str] = set()
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        raw_sym = str(item.get("symbol") or "").strip()
        symbol = _bare_symbol_code(raw_sym) or raw_sym
        if not symbol or symbol in seen_item_symbols:
            continue
        seen_item_symbols.add(symbol)
        dedup_items.append((raw_sym, symbol, item))
    dedup_items = dedup_items[: max(0, int(config.top7_count))]

    watch_as_of = (watchlist or {}).get("as_of")
    watch_as_of_empty = watch_as_of is None or str(watch_as_of).strip() == ""
    watch_as_of_out: str | None = None if watch_as_of_empty else str(watch_as_of)
    watch_fp = watchlist_fingerprint(watchlist)
    details: list[dict[str, Any]] = []
    open_up = 0
    evaluated = 0

    if watch_as_of_empty and trading_date.year >= 2025:
        return {
            "available": False,
            "watchlist_as_of": watch_as_of_out,
            "watchlist_fingerprint": watch_fp,
            "evaluated": 0,
            "total": len(dedup_items),
            "open_up": 0,
            "min_up": config.top7_min_up,
            "triggered": False,
            "scale": 1.0,
            "details": details,
            "reason": "watchlist_missing_as_of",
        }

    if not watch_as_of_empty:
        try:
            watch_date = _parse_trade_date_cn(watch_as_of)
            watch_as_of_out = watch_date.isoformat()
            if watch_date >= trading_date:
                return {
                    "available": False,
                    "watchlist_as_of": watch_as_of_out,
                    "watchlist_fingerprint": watch_fp,
                    "evaluated": 0,
                    "total": len(dedup_items),
                    "open_up": 0,
                    "min_up": config.top7_min_up,
                    "triggered": False,
                    "scale": 1.0,
                    "details": details,
                    "reason": "watchlist_not_causal_t_minus_1",
                }
            if (
                trading_date.year >= 2025
                and is_cn_trading_day(trading_date)
                and watch_date != prev_cn_trading_day(trading_date)
            ):
                return {
                    "available": False,
                    "watchlist_as_of": watch_as_of_out,
                    "watchlist_fingerprint": watch_fp,
                    "evaluated": 0,
                    "total": len(dedup_items),
                    "open_up": 0,
                    "min_up": config.top7_min_up,
                    "triggered": False,
                    "scale": 1.0,
                    "details": details,
                    "reason": "watchlist_stale_not_prev_trading_day",
                }
        except (TypeError, ValueError):
            return {
                "available": False,
                "watchlist_as_of": watch_as_of_out,
                "watchlist_fingerprint": watch_fp,
                "evaluated": 0,
                "total": len(dedup_items),
                "open_up": 0,
                "min_up": config.top7_min_up,
                "triggered": False,
                "scale": 1.0,
                "details": details,
                "reason": "watchlist_invalid_as_of",
            }

    max_quote_dt: datetime | None = None
    as_of_naive = _to_cn_naive_f8(as_of_time) if as_of_time is not None else None
    target_symbols = {symbol for _raw_sym, symbol, _item in dedup_items}
    matching_quotes: list[tuple[str, str, RealtimeQuote]] = []
    for q_key, q_val in (quotes or {}).items():
        raw_k = str(q_key or "").strip()
        if not raw_k or q_val is None:
            continue
        norm_k = _bare_symbol_code(raw_k) or raw_k
        if norm_k in target_symbols:
            matching_quotes.append((raw_k, norm_k, q_val))
    matching_quotes.sort(key=lambda entry: entry[0])

    valid_by_symbol: dict[str, list[tuple[str, datetime, float, float, RealtimeQuote]]] = {}
    for raw_k, norm_k, q_val in matching_quotes:
        raw_trade_time = str(getattr(q_val, "last_trade_time", None) or "").strip()
        if not is_valid_f8_timestamp(raw_trade_time):
            continue
        try:
            q_dt = datetime.fromisoformat(
                raw_trade_time.replace("Z", "+00:00").replace(" ", "T")
            )
        except ValueError:
            continue
        q_naive = _to_cn_naive_f8(q_dt)
        if q_naive.date() != trading_date or q_naive.time() < time(9, 25):
            continue
        # N23: Enforce strict causal non-future bound (`q_time <= as_of_time`, zero +15s future slack)
        # so a future-timestamped quote at 09:29:58 can never alter an earlier 09:30:02 fill!
        if as_of_naive is not None and q_naive > as_of_naive:
            continue
        open_px = _safe_float(getattr(q_val, "open", None))
        # A07: Require exchange-supplied `previous_close` on live quotes; never fall back to
        # yesterday's watchlist close (which can be stale on ex-dividend days).
        prev_close = _safe_float(getattr(q_val, "previous_close", None))
        ok_hi, high_px = _parse_optional_nonneg_float(getattr(q_val, "high", None))
        ok_lo, low_px = _parse_optional_nonneg_float(getattr(q_val, "low", None))
        if (
            open_px <= 0
            or prev_close <= 0
            or not ok_hi
            or not ok_lo
            or (high_px > 0 and low_px > 0 and high_px + 1e-4 < low_px)
            or (high_px > 0 and open_px > high_px + 1e-4)
            or (low_px > 0 and open_px < low_px - 1e-4)
        ):
            continue
        valid_by_symbol.setdefault(norm_k, []).append(
            (raw_k, q_naive, open_px, prev_close, q_val)
        )

    resolved_quotes: dict[str, tuple[datetime, float, float, RealtimeQuote]] = {}
    for norm_k, entries in valid_by_symbol.items():
        if len(entries) == 1:
            _raw_k, q_naive, open_px, prev_close, q_val = entries[0]
            resolved_quotes[norm_k] = (q_naive, open_px, prev_close, q_val)
            continue
        ops = [e[2] for e in entries]
        pcs = [e[3] for e in entries]
        ups = {e[2] > e[3] for e in entries}
        if (
            len(ups) > 1
            or (max(ops) - min(ops)) > max(0.02, 0.005 * max(ops))
            or (max(pcs) - min(pcs)) > max(0.02, 0.005 * max(pcs))
        ):
            # Conflicting open or previous_close across aliases -> drop deterministically.
            continue
        max_dt = max(e[1] for e in entries)
        freshest = [e for e in entries if e[1] == max_dt]
        _raw_k, q_naive, open_px, prev_close, q_val = min(
            freshest, key=lambda e: (e[2], e[3], e[0])
        )
        resolved_quotes[norm_k] = (q_naive, open_px, prev_close, q_val)

    for _raw_sym, symbol, item in dedup_items:
        name = str(item.get("name") or symbol)
        resolved = resolved_quotes.get(symbol)
        if resolved is None:
            details.append({"symbol": symbol, "name": name, "available": False})
            continue
        q_naive, open_px, prev_close, quote = resolved
        evaluated += 1
        if max_quote_dt is None or q_naive > max_quote_dt:
            max_quote_dt = q_naive
        open_pct = (open_px / prev_close - 1.0) * 100.0
        is_up = open_px > prev_close
        if is_up:
            open_up += 1
        details.append(
            {
                "symbol": symbol,
                "name": quote.name or name,
                "available": True,
                "open": round(open_px, 3),
                "prev_close": round(prev_close, 3),
                "open_pct": round(open_pct, 2),
                "is_up": is_up,
                "quote_time": q_naive.isoformat(timespec="seconds"),
                "received_at": getattr(quote, "received_at", None),
            }
        )

    available = evaluated >= config.top7_min_valid
    triggered = bool(available and open_up < config.top7_min_up)
    return {
        "available": available,
        "watchlist_as_of": watch_as_of_out,
        "watchlist_fingerprint": watch_fp,
        "evaluated": evaluated,
        "total": len(dedup_items),
        "open_up": open_up,
        "min_up": config.top7_min_up,
        "triggered": triggered,
        "scale": config.top7_scale if triggered else 1.0,
        "max_quote_time": max_quote_dt.isoformat(timespec="seconds") if max_quote_dt is not None else None,
        "details": details,
    }


def _safe_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        if val in (None, "", "-"):
            return default
        f = float(val)
        if not math.isfinite(f):
            return default
        return 0.0 if f == 0.0 else f
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_optional_nonneg_float(val: Any) -> tuple[bool, float]:
    """Strictly parse optional non-negative float (high/low bounds).

    Returns ``(True, 0.0)`` only for missing placeholders (``None``/``""``/``"-"``/``"--"``)
    and ``(False, 0.0)`` for ``bool``, ``NaN``/``Inf``, negative, or unparseable values.
    """
    if isinstance(val, bool):
        return False, 0.0
    if val is None:
        return True, 0.0
    if isinstance(val, str):
        txt = val.strip()
        if txt in ("", "-", "--"):
            return True, 0.0
        try:
            f = float(txt)
        except (TypeError, ValueError, OverflowError):
            return False, 0.0
    else:
        try:
            f = float(val)
        except (TypeError, ValueError, OverflowError):
            return False, 0.0
    if not math.isfinite(f) or f < 0.0:
        return False, 0.0
    return True, (0.0 if f == 0.0 else f)


def _parse_feed_optional_bound(val: Any) -> float:
    ok, num = _parse_optional_nonneg_float(val)
    return num if ok else math.nan


def _parse_strict_nonneg_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, float):
        if not math.isfinite(val) or val < 0 or not val.is_integer():
            return None
        return int(val)
    if isinstance(val, str):
        txt = val.strip()
        if not txt:
            return None
        try:
            f = float(txt)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(f) or f < 0 or not f.is_integer():
            return None
        return int(f)
    return None


def _parse_strict_ratio_01(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or f < 0.0 or f > 1.0:
        return None
    return 0.0 if f == 0.0 else f


def _fmt_nonneg_int(val: Any, fallback: str = "?") -> str:
    parsed = _parse_strict_nonneg_int(val)
    return str(parsed) if parsed is not None else fallback


def _fmt_ratio_pct(val: Any, fallback: str = "?%") -> str:
    parsed = _parse_strict_ratio_01(val)
    return f"{parsed * 100:.0f}%" if parsed is not None else fallback


def _limit_up_price(prev_close: float, pct: float = 0.10) -> float:
    # R31-B9: Exchange-exact Decimal ROUND_HALF_UP matching execution_guards.price_band
    try:
        ref = Decimal(str(prev_close))
        rate = Decimal("1") + Decimal(str(pct))
        return float((ref * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        return math.floor(prev_close * (1.0 + pct) * 100.0 + 0.5) / 100.0


def _limit_down_price(prev_close: float, pct: float = 0.10) -> float:
    # R31-B9: Exchange-exact Decimal ROUND_HALF_UP matching execution_guards.price_band
    try:
        ref = Decimal(str(prev_close))
        rate = Decimal("1") - Decimal(str(pct))
        return float(max(Decimal("0.01"), (ref * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)))
    except (InvalidOperation, ValueError, OverflowError):
        return math.floor(prev_close * (1.0 - pct) * 100.0 + 0.5) / 100.0


def _parse_trade_date_cn(raw_td: Any) -> date:
    if isinstance(raw_td, datetime):
        return _to_cn_naive_f8(raw_td).date()
    if isinstance(raw_td, date):
        return raw_td
    s = str(raw_td).strip()
    if not s:
        raise ValueError("empty trade_date")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return date.fromisoformat(s)
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    dt = datetime.fromisoformat(iso.replace(" ", "T"))
    return _to_cn_naive_f8(dt).date()


def _row_open_valid(r: Mapping[str, Any]) -> bool:
    pc = _safe_float(r.get("prev_close"))
    op = _safe_float(r.get("open"))
    ok_hi, hi = _parse_optional_nonneg_float(r.get("high"))
    ok_lo, lo = _parse_optional_nonneg_float(r.get("low"))
    if pc <= 0 or op <= 0:
        return False
    if not ok_hi or not ok_lo:
        return False
    if hi > 0 and lo > 0 and hi + 1e-4 < lo:
        return False
    if (hi > 0 and op > hi + 1e-4) or (lo > 0 and op < lo - 1e-4):
        return False
    return True


def _deduplicate_market_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    source: str = "",
    trading_date: date | None = None,
    filter_mainboard_name: bool = True,
    as_of_time: datetime | None = None,
) -> tuple[dict[str, Mapping[str, Any]], int, set[str]]:
    """Build ONE deterministic, date-filtered, conflict-free table keyed by 6-digit symbol (A09 + N61).

    Used identically by BOTH `summarize_market_rows` and `breadth_rows_consistent_with_top7`
    so duplicate conflicting rows can never flip breadth direction by row order or pass Top-7
    cross-checks using a stale/different row than the breadth calculation!
    N61: When `as_of_time` is supplied, excludes rows carrying a full timestamp later than `as_of_time`.
    """
    stale_date_skipped = 0
    norm_td = _parse_trade_date_cn(trading_date) if trading_date is not None else None
    require_explicit_date = bool(str(source or "").lower().startswith("eastmoney"))
    as_of_naive = _to_cn_naive_f8(as_of_time) if as_of_time is not None else None
    by_sym: dict[str, Mapping[str, Any]] = {}
    conflicting: set[str] = set()

    def _tie_ts_key(r: Mapping[str, Any]) -> str:
        for field in ("trade_time", "last_trade_time", "trade_date"):
            raw_v = r.get(field)
            if raw_v is None:
                continue
            if isinstance(raw_v, datetime):
                return _to_cn_naive_f8(raw_v).isoformat()
            if isinstance(raw_v, date):
                return raw_v.isoformat()
            raw_k = str(raw_v).strip()
            if not raw_k:
                continue
            if is_valid_f8_timestamp(raw_k):
                try:
                    return _to_cn_naive_f8(
                        datetime.fromisoformat(raw_k.replace("Z", "+00:00").replace(" ", "T"))
                    ).isoformat()
                except ValueError:
                    pass
            return raw_k
        return ""

    # Group ALL candidate rows by canonical code6 BEFORE dropping ST/delist names so an ST/delist
    # alias row excludes the entire code6 group and conflict detection is 100% order-independent.
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        sym = str(row.get("symbol") or "").strip()
        if not sym:
            continue
        if filter_mainboard_name and not is_main_board_symbol(sym):
            continue
        code6 = _bare_symbol_code(sym) or sym
        grouped.setdefault(code6, []).append(row)

    for code6 in sorted(grouped):
        group_rows = grouped[code6]
        if filter_mainboard_name and any(
            not _is_valid_mainboard_name(str(r.get("name") or "")) for r in group_rows
        ):
            continue

        valid_date_rows: list[Mapping[str, Any]] = []
        for row in group_rows:
            raw_tt_val = row.get("trade_time")
            raw_ltt_val = row.get("last_trade_time")
            ts_candidates = [
                str(v).strip()
                for v in (raw_tt_val, raw_ltt_val)
                if v is not None and str(v).strip() != ""
            ]
            row_dt: datetime | None = None
            if ts_candidates:
                ts_bad = False
                for raw_tt_s in ts_candidates:
                    if not is_valid_f8_timestamp(raw_tt_s):
                        ts_bad = True
                        break
                    try:
                        cand_dt = _to_cn_naive_f8(
                            datetime.fromisoformat(raw_tt_s.replace("Z", "+00:00").replace(" ", "T"))
                        )
                    except ValueError:
                        ts_bad = True
                        break
                    # R31-B5: Always reject pre-09:25 indicative auction rows regardless of `norm_td`!
                    if cand_dt.time() < time(9, 25):
                        ts_bad = True
                        break
                    if norm_td is not None and cand_dt.date() != norm_td:
                        ts_bad = True
                        break
                    if as_of_naive is not None and cand_dt > as_of_naive:
                        ts_bad = True
                        break
                    if row_dt is None:
                        row_dt = cand_dt
                if ts_bad:
                    stale_date_skipped += 1
                    continue
            if norm_td is not None and ("trade_date" in row or (require_explicit_date and row_dt is None)):
                raw_td = row.get("trade_date")
                if raw_td is not None and str(raw_td).strip() != "":
                    try:
                        row_date = _parse_trade_date_cn(raw_td)
                        if row_date != norm_td:
                            stale_date_skipped += 1
                            continue
                    except ValueError:
                        stale_date_skipped += 1
                        continue
                elif require_explicit_date and row_dt is None:
                    stale_date_skipped += 1
                    continue
            valid_date_rows.append(row)

        if not valid_date_rows:
            continue

        open_valid_rows = [r for r in valid_date_rows if _row_open_valid(r)]
        if open_valid_rows:
            if len(open_valid_rows) >= 2:
                ops = [_safe_float(r.get("open")) for r in open_valid_rows]
                pcs = [_safe_float(r.get("prev_close")) for r in open_valid_rows]
                dirs = {
                    1 if op > pc else (-1 if op < pc else 0)
                    for op, pc in zip(ops, pcs)
                }
                # Group-wide symmetric conflict check: 100% invariant to input row order.
                if (
                    len(dirs) > 1
                    or (max(ops) - min(ops)) > max(0.01, max(ops) * 0.001)
                    or (max(pcs) - min(pcs)) > max(0.01, max(pcs) * 0.001)
                ):
                    conflicting.add(code6)
                    continue
            max_ts = max(_tie_ts_key(r) for r in open_valid_rows)
            freshest = [r for r in open_valid_rows if _tie_ts_key(r) == max_ts]
            by_sym[code6] = min(
                freshest,
                key=lambda r: (
                    _safe_float(r.get("open")),
                    _safe_float(r.get("prev_close")),
                    _safe_float(r.get("price")),
                    str(r.get("symbol") or "").strip(),
                    str(r.get("name") or "").strip(),
                ),
            )
        else:
            pos_price = [r for r in valid_date_rows if _safe_float(r.get("price")) > 0]
            pool = pos_price or valid_date_rows
            max_ts = max(_tie_ts_key(r) for r in pool)
            freshest = [r for r in pool if _tie_ts_key(r) == max_ts]
            by_sym[code6] = min(
                freshest,
                key=lambda r: (
                    _safe_float(r.get("price")),
                    _safe_float(r.get("prev_close")),
                    str(r.get("symbol") or "").strip(),
                    str(r.get("name") or "").strip(),
                ),
            )
    return by_sym, stale_date_skipped, conflicting


def summarize_market_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    source: str,
    trading_date: date | None = None,
    config: OpenSentimentBrakeConfig = DEFAULT_F8_CONFIG,
    as_of_time: datetime | None = None,
) -> dict[str, Any]:
    """Summarize mainboard open breadth (for F8) and live intraday emotion counts."""
    open_total = 0
    open_up = 0
    open_down = 0
    open_flat = 0
    live_total = 0
    live_up = 0
    live_down = 0
    live_limit_up = 0
    live_limit_down = 0
    live_touched_lu = 0
    clean_by_sym, stale_date_skipped, conflicting_syms = _deduplicate_market_rows(
        rows,
        source=source,
        trading_date=trading_date,
        filter_mainboard_name=True,
        as_of_time=as_of_time,
    )

    max_open_quote_dt: datetime | None = None
    for code6 in sorted(clean_by_sym):
        row = clean_by_sym[code6]
        prev_close = _safe_float(row.get("prev_close"))
        open_px = _safe_float(row.get("open"))
        price = _safe_float(row.get("price"))
        ok_hi, high = _parse_optional_nonneg_float(row.get("high"))
        ok_lo, low = _parse_optional_nonneg_float(row.get("low"))
        if prev_close <= 0:
            continue
        bounds_contradictory = (
            not ok_hi
            or not ok_lo
            or (high > 0 and low > 0 and high + 1e-4 < low)
        )
        open_valid = (
            open_px > 0
            and not bounds_contradictory
            and (high <= 0 or open_px <= high + 1e-4)
            and (low <= 0 or open_px >= low - 1e-4)
        )
        price_valid = (
            price > 0
            and not bounds_contradictory
            and (high <= 0 or price <= high + 1e-4)
            and (low <= 0 or price >= low - 1e-4)
        )
        if open_valid:
            open_total += 1
            for ts_k in ("trade_time", "last_trade_time"):
                raw_ts_v = row.get(ts_k)
                if raw_ts_v and is_valid_f8_timestamp(raw_ts_v):
                    try:
                        ts_d = _to_cn_naive_f8(
                            datetime.fromisoformat(str(raw_ts_v).strip().replace("Z", "+00:00").replace(" ", "T"))
                        )
                        if max_open_quote_dt is None or ts_d > max_open_quote_dt:
                            max_open_quote_dt = ts_d
                    except ValueError:
                        pass
            if open_px > prev_close:
                open_up += 1
            elif open_px < prev_close:
                open_down += 1
            else:
                open_flat += 1
        if price_valid:
            live_total += 1
            if price > prev_close:
                live_up += 1
            elif price < prev_close:
                live_down += 1
            lu_px = _limit_up_price(prev_close, 0.10)
            ld_px = _limit_down_price(prev_close, 0.10)
            if price >= lu_px - 0.005:
                live_limit_up += 1
                live_touched_lu += 1
            elif high > 0 and high >= lu_px - 0.005:
                live_touched_lu += 1
            if price <= ld_px + 0.005:
                live_limit_down += 1

    open_down_pct = (open_down / open_total) if open_total > 0 else 0.0
    available = open_total >= config.open_down_min_valid
    triggered = bool(available and open_down_pct >= config.open_down_threshold)
    seal_rate = (live_limit_up / live_touched_lu) if live_touched_lu > 0 else 0.0
    return {
        "available": available,
        "source": source,
        "fetched_at": datetime.now(tz=_CN_TZ).isoformat(timespec="seconds"),
        "max_quote_time": (
            max_open_quote_dt.replace(tzinfo=_CN_TZ).isoformat(timespec="seconds")
            if max_open_quote_dt is not None
            else None
        ),
        "open_total": open_total,
        "open_up": open_up,
        "open_down": open_down,
        "open_flat": open_flat,
        "open_down_pct": round(open_down_pct, 4),
        "threshold": config.open_down_threshold,
        "triggered": triggered,
        "scale": config.open_down_scale if triggered else 1.0,
        "live_total": live_total,
        "live_up": live_up,
        "live_down": live_down,
        "live_limit_up": live_limit_up,
        "live_limit_down": live_limit_down,
        "live_touched_limit_up": live_touched_lu,
        "live_seal_rate": round(seal_rate, 4),
        "stale_date_skipped": stale_date_skipped,
        "conflicting_symbols": len(conflicting_syms),
    }


def _fetch_eastmoney_mainboard_rows(
    *, timeout: float = 4.0, workers: int = 4
) -> list[dict[str, Any]]:
    page_size = 100
    headers = {
        "User-Agent": "Mozilla/5.0 PA-Rule-Engine/1.0",
        "Referer": "https://quote.eastmoney.com/",
        "Accept": "application/json,text/plain,*/*",
    }

    def fetch_page(page: int) -> dict[str, Any]:
        params = {
            "pn": str(page),
            "pz": str(page_size),
            "po": "1",
            "np": "1",
            "fltt": "2",
            "invt": "2",
            "fid": "f12",
            "fs": "m:1+t:2,m:0+t:6",
            "fields": "f12,f13,f14,f2,f3,f6,f15,f16,f17,f18,f20,f21,f124",
        }
        last_exc: Exception | None = None
        for host in _EM_HOSTS:
            try:
                kwargs: dict[str, Any] = {
                    "params": params,
                    "headers": headers,
                    "timeout": timeout,
                }
                if _CURL_CFFI:
                    kwargs["impersonate"] = "chrome"
                resp = _http.get(f"https://{host}/api/qt/clist/get", **kwargs)
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("data") is not None:
                    return payload
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        raise DataError(f"东财主板开盘宽度第{page}页失败：{last_exc}")

    first = fetch_page(1)
    data = first.get("data") or {}
    total = int(data.get("total") or 0)
    if not 1200 <= total <= 15000:
        raise DataError(f"东财主板开盘宽度总数异常：{total}")
    first_diff = list(data.get("diff") or ())
    num_pages = max(1, math.ceil(total / page_size))
    page_payloads: dict[int, list[dict[str, Any]]] = {1: first_diff}
    pages = range(2, num_pages + 1)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pa-breadth") as pool:
        fut_map = {pool.submit(fetch_page, p): p for p in pages}
        for fut in as_completed(fut_map):
            p_no = fut_map[fut]
            p_data = fut.result().get("data") or {}
            p_total = int(p_data.get("total") or 0)
            if p_total > 0 and abs(p_total - total) > max(20, int(total * 0.01)):
                raise DataError(f"东财主板开盘宽度第{p_no}页声明总数跳变({p_total} vs {total})")
            p_diff = p_data.get("diff")
            if not isinstance(p_diff, list):
                raise DataError(f"东财主板开盘宽度第{p_no}页返回非列表结构")
            page_payloads[p_no] = list(p_diff)

    # N60: Verify deterministic full-page coverage BEFORE filtering (reject dropped 100-row pages
    # or duplicated pages so upstream pagination faults fail over to backup cleanly!).
    raw_rows: list[dict[str, Any]] = []
    seen_page_sigs: set[tuple[str, ...]] = set()
    unique_raw_syms: set[str] = set()
    for p_no in range(1, num_pages + 1):
        p_rows = page_payloads.get(p_no)
        if p_rows is None:
            raise DataError(f"东财主板开盘宽度缺少第{p_no}页")
        expected_exact = page_size if p_no < num_pages else (total - (num_pages - 1) * page_size)
        if len(p_rows) < expected_exact:
            raise DataError(f"东财主板开盘宽度第{p_no}页行数不足({len(p_rows)}<{expected_exact})")
        p_sig = tuple(
            str(it.get("f12") or "").strip()
            for it in p_rows
            if isinstance(it, dict) and str(it.get("f12") or "").strip()
        )
        if len(p_sig) < expected_exact or len(set(p_sig)) < len(p_sig) or p_sig in seen_page_sigs:
            raise DataError(f"东财主板开盘宽度第{p_no}页存在空码、重复码或重复页")
        seen_page_sigs.add(p_sig)
        unique_raw_syms.update(p_sig)
        raw_rows.extend(p_rows)
    if len(unique_raw_syms) < total:
        raise DataError(f"东财主板开盘宽度唯一代码不足({len(unique_raw_syms)}/{total})，疑似漏行或重码补位")

    parsed: list[dict[str, Any]] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        sym_em = str(item.get("f12") or "").strip()
        # R31-B12: Validate EastMoney `f13` market ID when present so cross-market index rows
        # (e.g. SH 000510) cannot pollute Shenzhen mainboard breadth!
        if "f13" in item and re.fullmatch(r"[0-9]{6}", sym_em):
            raw_f13_b = item.get("f13")
            if isinstance(raw_f13_b, bool) or raw_f13_b is None:
                continue
            mkt_b = (
                raw_f13_b
                if isinstance(raw_f13_b, int) and raw_f13_b in (0, 1)
                else (
                    int(raw_f13_b.strip())
                    if isinstance(raw_f13_b, str) and raw_f13_b.strip() in ("0", "1")
                    else None
                )
            )
            if mkt_b is None or mkt_b != _expected_market_for_code(sym_em):
                continue
        trade_date_iso: str | None = None
        trade_time_iso: str | None = None
        raw_ts = item.get("f124")
        if not isinstance(raw_ts, bool) and raw_ts not in (None, "", "-"):
            try:
                ts_num = float(raw_ts)
                if math.isfinite(ts_num) and 946_684_800 <= ts_num <= 4_102_444_800:
                    ts_val = int(ts_num)
                    ts_dt = datetime.fromtimestamp(ts_val, tz=_CN_TZ)
                    # R31-B5: Preserve timestamp even when < 09:25 so `_deduplicate_market_rows`
                    # deterministically rejects pre-auction rows and counts `stale_date_skipped`!
                    trade_date_iso = ts_dt.date().isoformat()
                    trade_time_iso = ts_dt.isoformat(timespec="seconds")
            except (TypeError, ValueError, OSError, OverflowError):
                trade_date_iso = None
                trade_time_iso = None
        parsed.append(
            {
                "symbol": sym_em,
                "name": str(item.get("f14") or "").strip(),
                "price": _safe_float(item.get("f2")),
                "pct_change": _safe_float(item.get("f3")),
                "amount": _safe_float(item.get("f6")),
                "high": _parse_feed_optional_bound(item.get("f15")),
                "low": _parse_feed_optional_bound(item.get("f16")),
                "open": _safe_float(item.get("f17")),
                "prev_close": _safe_float(item.get("f18")),
                "market_cap": _safe_float(item.get("f20")),
                "float_market_cap": _safe_float(item.get("f21")),
                "trade_date": trade_date_iso,
                "trade_time": trade_time_iso,
            }
        )
    return parsed


def _fetch_sina_mainboard_rows(
    *, timeout: float = 5.0, workers: int = 3
) -> list[dict[str, Any]]:
    base = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://finance.sina.com.cn/",
    }
    with _requests.Session() as sess:
        count_resp = sess.get(
            base + "Market_Center.getHQNodeStockCount",
            params={"node": "hs_a"},
            headers=headers,
            timeout=timeout,
        )
        count_resp.raise_for_status()
        total = int(count_resp.json())
    if not 3000 <= total <= 15000:
        raise DataError("新浪股票总数异常")

    def fetch_page(n: int) -> list[dict[str, Any]]:
        resp = _requests.get(
            base + "Market_Center.getHQNodeData",
            params={"node": "hs_a", "page": n, "num": 80, "sort": "symbol", "asc": 1},
            headers=headers,
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        # N60: Non-list Sina page payload is an upstream failure, NEVER a silent empty page!
        if not isinstance(data, list):
            raise DataError(f"新浪主板开盘宽度第{n}页返回非列表结构")
        return data

    num_pages = math.ceil(total / 80)
    pages = range(1, num_pages + 1)
    parsed: list[dict[str, Any]] = []
    seen_sina_sigs: set[tuple[str, ...]] = set()
    unique_sina_syms: set[str] = set()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pa-sina-breadth") as pool:
        for p_no, batch in zip(pages, pool.map(fetch_page, pages)):
            expected_exact = 80 if p_no < num_pages else (total - (num_pages - 1) * 80)
            if len(batch) < expected_exact:
                raise DataError(f"新浪主板开盘宽度第{p_no}页行数不足({len(batch)}<{expected_exact})")
            p_sig = tuple(
                str(r.get("symbol") or r.get("code") or "").strip().lower()
                for r in batch
                if isinstance(r, dict) and str(r.get("symbol") or r.get("code") or "").strip()
            )
            if len(p_sig) < expected_exact or len(set(p_sig)) < len(p_sig) or p_sig in seen_sina_sigs:
                raise DataError(f"新浪主板开盘宽度第{p_no}页存在空码、重复码或重复页")
            seen_sina_sigs.add(p_sig)
            unique_sina_syms.update(p_sig)
            for row in batch:
                raw_sym_s = str(row.get("symbol") or row.get("code") or "").strip()
                if not is_main_board_symbol(raw_sym_s):
                    continue
                code = _bare_symbol_code(raw_sym_s) or str(row.get("code") or "").strip()
                if not code:
                    continue
                parsed.append(
                    {
                        "symbol": code,
                        "name": str(row.get("name") or "").strip(),
                        "price": _safe_float(row.get("trade")),
                        "pct_change": _safe_float(row.get("changepercent")),
                        "amount": _safe_float(row.get("amount")),
                        "high": _parse_feed_optional_bound(row.get("high")),
                        "low": _parse_feed_optional_bound(row.get("low")),
                        "open": _safe_float(row.get("open")),
                        "prev_close": _safe_float(row.get("settlement")),
                        "market_cap": _safe_float(row.get("mktcap")) * 10_000.0,
                        "float_market_cap": _safe_float(row.get("nmc")) * 10_000.0,
                    }
                )
    if len(unique_sina_syms) < total:
        raise DataError(f"新浪主板开盘宽度唯一代码不足({len(unique_sina_syms)}/{total})，疑似漏行或重码补位")
    return parsed


def fetch_mainboard_open_breadth(
    *,
    timeout: float = 4.0,
    workers: int = 4,
    trading_date: date | None = None,
    config: OpenSentimentBrakeConfig = DEFAULT_F8_CONFIG,
    top7_result: Mapping[str, Any] | None = None,
    as_of_time: datetime | None = None,
    allow_unverified_sina: bool | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fetch mainboard open breadth & intraday snapshot with Sina/EastMoney redundancy.

    When `top7_result` is provided, cross-checks each candidate feed against today's
    timestamp-verified Top-7 opening quotes so a stale/corrupt EastMoney response
    automatically falls through to Sina backup instead of starving F8 all session.
    When `as_of_time` is None (live wall-clock fetch), samples `datetime.now(tz=_CN_TZ)` right
    AFTER each multi-page HTTP fetch completes so rows arriving during the 2-6s fetch
    window are not falsely dropped as future timestamps while keeping `summarize_market_rows`
    and `breadth_rows_consistent_with_top7` on the exact same causal cutoff.
    """
    eff_allow_unverified_sina = (
        bool(allow_unverified_sina)
        if allow_unverified_sina is not None
        else (top7_result is None)
    )
    errors: list[str] = []
    for source, fn in (
        ("eastmoney-breadth", lambda: _fetch_eastmoney_mainboard_rows(timeout=timeout, workers=workers)),
        ("sina-breadth", lambda: _fetch_sina_mainboard_rows(timeout=max(timeout, 5.0), workers=min(workers, 3))),
    ):
        try:
            if (
                source == "sina-breadth"
                and not eff_allow_unverified_sina
                and not (top7_result is not None and top7_result.get("available"))
            ):
                errors.append(f"{source}缺少今日Top-7交叉核验，拒绝使用无日期备用源")
                continue
            rows = fn()
            eff_as_of = as_of_time if as_of_time is not None else datetime.now(tz=_CN_TZ)
            # R31-B5: Derive `eff_trading_date` from `eff_as_of` when `trading_date=None` so
            # stale yesterday EastMoney rows can never leak through direct callers!
            eff_trading_date = (
                trading_date if trading_date is not None else _to_cn_naive_f8(eff_as_of).date()
            )
            summary = summarize_market_rows(
                rows,
                source=source,
                trading_date=eff_trading_date,
                config=config,
                as_of_time=eff_as_of,
            )
            summary["as_of_time"] = eff_as_of.isoformat()
            if not summary["available"]:
                errors.append(f"{source}有效开盘样本不足({summary['open_total']})")
                continue
            if source == "sina-breadth" and not eff_allow_unverified_sina:
                if not (
                    top7_result is not None
                    and top7_result.get("available")
                    and breadth_rows_consistent_with_top7(
                        rows,
                        top7_result,
                        trading_date=eff_trading_date,
                        source=source,
                        as_of_time=eff_as_of,
                    )
                ):
                    errors.append(f"{source}与Top-7今日开盘价不一致，跳过")
                    continue
            elif (
                source == "eastmoney-breadth"
                and rows
                and top7_result is not None
                and top7_result.get("available")
                and not breadth_rows_consistent_with_top7(
                    rows,
                    top7_result,
                    trading_date=eff_trading_date,
                    source=source,
                    as_of_time=eff_as_of,
                )
            ):
                errors.append(f"{source}与Top-7今日开盘价不一致，切换备用源")
                continue
            return summary, rows
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{source}：{exc}")
    raise DataError("主板块开盘情绪快照获取失败：" + "；".join(errors))


def breadth_rows_consistent_with_top7(
    rows: Sequence[Mapping[str, Any]],
    top7_result: Mapping[str, Any] | None,
    *,
    trading_date: date | None = None,
    source: str = "",
    as_of_time: datetime | None = None,
) -> bool:
    """Verify breadth feed rows match today's timestamped Top-7 quotes using the SAME deduplicated & causally filtered table (A09 + N61b).

    Prevents a stale yesterday snapshot, conflicting duplicate rows, or future-timestamped
    rows (`last_trade_time > as_of_time`) from passing cross-check while excluded from
    `summarize_market_rows`.
    """
    if not top7_result or not top7_result.get("available"):
        return False
    by_sym, _stale_cnt, _conflict_syms = _deduplicate_market_rows(
        rows,
        source=source,
        trading_date=trading_date,
        filter_mainboard_name=False,
        as_of_time=as_of_time,
    )
    norm_td = _parse_trade_date_cn(trading_date) if trading_date is not None else None
    as_of_naive = _to_cn_naive_f8(as_of_time) if as_of_time is not None else None
    compared = 0
    matched = 0
    seen_top7_syms: set[str] = set()
    for item in top7_result.get("details") or ():
        if not isinstance(item, Mapping) or not item.get("available"):
            continue
        raw_sym = str(item.get("symbol") or "").strip()
        sym = _bare_symbol_code(raw_sym) or raw_sym
        if not sym or sym in seen_top7_syms:
            continue
        seen_top7_syms.add(sym)
        # R31-B6: Validate Top-7 reference item's `quote_time` against `trading_date` and
        # `as_of_time` so a stale yesterday Top-7 + yesterday Sina pair can NEVER pass for today!
        raw_qt_ref = item.get("quote_time")
        if raw_qt_ref is not None and str(raw_qt_ref).strip() != "":
            if not is_valid_f8_timestamp(raw_qt_ref):
                continue
            try:
                qt_ref_dt = _to_cn_naive_f8(
                    datetime.fromisoformat(str(raw_qt_ref).strip().replace("Z", "+00:00").replace(" ", "T"))
                )
            except ValueError:
                continue
            if qt_ref_dt.time() < time(9, 25):
                continue
            if norm_td is not None and qt_ref_dt.date() != norm_td:
                continue
            if as_of_naive is not None and qt_ref_dt > as_of_naive:
                continue
        row = by_sym.get(sym)
        if row is None or not _row_open_valid(row):
            continue
        ref_open = _safe_float(item.get("open"))
        ref_prev = _safe_float(item.get("prev_close"))
        row_open = _safe_float(row.get("open"))
        row_prev = _safe_float(row.get("prev_close"))
        if ref_open <= 0 or ref_prev <= 0 or row_open <= 0 or row_prev <= 0:
            continue
        compared += 1
        # R31-B6: Require open-direction sign agreement alongside tight price tolerance
        # so opposite-direction 50-tick mismatches never pass cross-check!
        ref_dir = 1 if ref_open > ref_prev else (-1 if ref_open < ref_prev else 0)
        row_dir = 1 if row_open > row_prev else (-1 if row_open < row_prev else 0)
        open_ok = abs(row_open - ref_open) <= max(0.02, ref_open * 0.002)
        prev_ok = abs(row_prev - ref_prev) <= max(0.02, ref_prev * 0.002)
        if open_ok and prev_ok and (row_dir == ref_dir):
            matched += 1
    if compared < 3:
        return False
    return matched >= math.ceil(compared * 0.70)


def combine_open_sentiment_snapshot(
    *,
    trading_date: date | datetime,
    top7_result: Mapping[str, Any] | None,
    breadth_result: Mapping[str, Any] | None,
    config: OpenSentimentBrakeConfig = DEFAULT_F8_CONFIG,
    evaluated_at: datetime | None = None,
    watchlist_as_of: str | None = None,
    watchlist_fingerprint: str | None = None,
) -> dict[str, Any]:
    try:
        norm_trading_date = (
            _parse_trade_date_cn(trading_date) if trading_date is not None else None
        )
    except (TypeError, ValueError):
        norm_trading_date = None
    top7 = dict(top7_result) if isinstance(top7_result, Mapping) else {}
    breadth = dict(breadth_result) if isinstance(breadth_result, Mapping) else {}
    top7_avail = bool(top7.get("available"))
    breadth_avail = bool(breadth.get("available"))
    # R31-B7: Never propagate `triggered=True` from an unavailable dimension!
    top7_trig = bool(top7_avail and top7.get("triggered"))
    breadth_trig = bool(breadth_avail and breadth.get("triggered"))

    parts: list[str] = []
    if top7_avail:
        open_up_str = _fmt_nonneg_int(top7.get("open_up"), "?")
        eval_parsed = _parse_strict_nonneg_int(top7.get("evaluated"))
        eval_str = str(eval_parsed) if (eval_parsed is not None and eval_parsed > 0) else "7"
        parts.append(f"前7高开 {open_up_str}/{eval_str}")
    if breadth_avail:
        parts.append(f"低开 {_fmt_ratio_pct(breadth.get('open_down_pct'), '?%')}")

    if not top7_avail and not breadth_avail:
        status = "pending"
        summary_text = "待开盘检测"
    elif top7_trig and breadth_trig:
        status = "triggered"
        summary_text = f"双重减仓（动量×{config.open_down_scale:g} / 其他进攻×{config.top7_scale:g}）· " + " · ".join(parts)
    elif breadth_trig:
        status = "triggered"
        summary_text = f"普跌减仓（动量×{config.open_down_scale:g}）· " + " · ".join(parts)
    elif top7_trig:
        status = "triggered"
        summary_text = f"龙头走弱减仓（进攻×{config.top7_scale:g}）· " + " · ".join(parts)
    else:
        status = "normal"
        summary_text = "正常放行 · " + " · ".join(parts)

    eval_stamp = (
        evaluated_at.replace(tzinfo=_CN_TZ)
        if evaluated_at is not None and evaluated_at.tzinfo is None
        else (
            evaluated_at.astimezone(_CN_TZ)
            if evaluated_at is not None
            else datetime.now(tz=_CN_TZ)
        )
    )
    # N23 + R31-B7: Guarantee snapshot `evaluated_at` is never earlier than ANY Top-7 or breadth
    # quote/as-of timestamp it depends on!
    for raw_dep_ts in (
        top7.get("max_quote_time"),
        breadth.get("max_quote_time"),
        breadth.get("as_of_time"),
    ):
        if raw_dep_ts and is_valid_f8_timestamp(raw_dep_ts):
            try:
                mq_dt = datetime.fromisoformat(str(raw_dep_ts).strip().replace("Z", "+00:00").replace(" ", "T"))
                mq_cn = mq_dt.astimezone(_CN_TZ) if mq_dt.tzinfo is not None else mq_dt.replace(tzinfo=_CN_TZ)
                if mq_cn > eval_stamp:
                    eval_stamp = mq_cn
            except ValueError:
                pass
    raw_wl_as_of = top7.get("watchlist_as_of")
    if raw_wl_as_of is None or str(raw_wl_as_of).strip() == "":
        raw_wl_as_of = watchlist_as_of
    norm_wl_as_of: str | None = None
    if raw_wl_as_of is not None and str(raw_wl_as_of).strip() != "":
        try:
            norm_wl_as_of = _parse_trade_date_cn(raw_wl_as_of).isoformat()
        except (TypeError, ValueError):
            norm_wl_as_of = str(raw_wl_as_of).strip() or None
    if "watchlist_as_of" in top7 and top7.get("watchlist_as_of") is not None:
        raw_t7_as_of = top7.get("watchlist_as_of")
        if str(raw_t7_as_of).strip() == "":
            top7["watchlist_as_of"] = None
        else:
            try:
                top7["watchlist_as_of"] = _parse_trade_date_cn(raw_t7_as_of).isoformat()
            except (TypeError, ValueError):
                top7["watchlist_as_of"] = str(raw_t7_as_of).strip() or None
    return {
        "trading_date": (
            norm_trading_date.isoformat()
            if norm_trading_date is not None
            else (str(trading_date).strip() if trading_date is not None else None)
        ),
        "profile": config.profile,
        "evaluated_at": eval_stamp.isoformat(timespec="seconds"),
        "status": status,
        "complete": bool(top7_avail and breadth_avail),
        "summary": summary_text,
        "watchlist_as_of": norm_wl_as_of,
        "watchlist_fingerprint": top7.get("watchlist_fingerprint") or watchlist_fingerprint or "",
        "top7": top7,
        "breadth": breadth,
        "top7_triggered": top7_trig,
        "open_down_triggered": breadth_trig,
    }


def f8_scale_for_strategy(
    strategy: str | None,
    snapshot: Mapping[str, Any] | None,
    *,
    config: OpenSentimentBrakeConfig = DEFAULT_F8_CONFIG,
) -> tuple[float, list[str]]:
    """Return exact F8 sizing scale `(scale, reasons)` for a given automatic strategy."""
    if not config.enabled or not isinstance(snapshot, Mapping) or not snapshot:
        return 1.0, []
    strat = str(strategy or "")
    scale = 1.0
    reasons: list[str] = []
    raw_top7 = snapshot.get("top7")
    top7: Mapping[str, Any] = raw_top7 if isinstance(raw_top7, Mapping) else {}
    raw_breadth = snapshot.get("breadth")
    breadth: Mapping[str, Any] = raw_breadth if isinstance(raw_breadth, Mapping) else {}
    if "top7_triggered" in snapshot and snapshot.get("top7_triggered") is not None:
        top7_trig = bool(snapshot.get("top7_triggered"))
    elif "triggered" in top7 and top7.get("triggered") is not None:
        top7_trig = bool(top7.get("triggered"))
    elif bool(top7.get("available")):
        open_up_val = _parse_strict_nonneg_int(top7.get("open_up"))
        top7_trig = open_up_val is not None and open_up_val < int(config.top7_min_up)
    else:
        top7_trig = False
    if "open_down_triggered" in snapshot and snapshot.get("open_down_triggered") is not None:
        od_trig = bool(snapshot.get("open_down_triggered"))
    elif "triggered" in breadth and breadth.get("triggered") is not None:
        od_trig = bool(breadth.get("triggered"))
    elif bool(breadth.get("available")):
        od_pct_val = _parse_strict_ratio_01(breadth.get("open_down_pct"))
        od_trig = od_pct_val is not None and od_pct_val >= float(config.open_down_threshold) - 1e-12
    else:
        od_trig = False
    if top7_trig and strat in config.offensive_strategies:
        scale = min(scale, float(config.top7_scale))
        open_up_str = _fmt_nonneg_int(top7.get("open_up"), "?")
        eval_parsed = _parse_strict_nonneg_int(top7.get("evaluated"))
        eval_str = str(eval_parsed) if (eval_parsed is not None and eval_parsed > 0) else "7"
        reasons.append(
            f"原则五前7高开{open_up_str}/{eval_str}<{int(config.top7_min_up)}(×{config.top7_scale:g})"
        )
    if od_trig and strat in config.momentum_strategies:
        scale = min(scale, float(config.open_down_scale))
        reasons.append(
            f"原则一开盘低开{_fmt_ratio_pct(breadth.get('open_down_pct'), '?%')}≥{config.open_down_threshold * 100:.0f}%(×{config.open_down_scale:g})"
        )
    return round(scale, 4), reasons
