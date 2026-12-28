from __future__ import annotations

import math
import unicodedata
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

from .data import FetchResult
from .models import Bar
from .regulatory_guard import evaluate_regulatory_guard
from .universe import EquitySnapshot, _bare_symbol_code, _to_cn_naive, is_main_board_symbol


STRICT_CASH_GATE_PROFILE = "strict_single_cash_gate_405"
CASH = "cash"
BEAR_CASH_SLEEVE = "bear_cash_sleeve"
CROWDING = "crowding_momentum"
SMALL_REVERSAL = "small_cap_reversal"
TREND = "trend_pullback"
RANGE = "range_rotation_sentiment"
FAST = "leader_breakout_sentiment"
ROUTED_STRATEGIES = (CROWDING, SMALL_REVERSAL, TREND, RANGE, FAST)
ROUTER_HISTORY_STATE_VERSION = 1
ROUTER_HISTORY_REPLAY_DAYS = 20
NEW_BOARD_TREND_POSITION_SCALE = 0.25
NEW_BOARD_TREND_MAIN_BREADTH_MIN = 0.30
NEW_BOARD_TREND_BREADTH_DELTA_MIN = 0.0

# Purified small_cap_reversal v3.0 (358-delisted-verified, zero survivorship bias):
SMALL_CAP_MIN_PRICE = 3.0
SMALL_CAP_MAX_PRICE = 100.0
SMALL_CAP_MIN_AMOUNT20 = 50_000_000.0
SMALL_CAP_RET5_MIN = -0.25
SMALL_CAP_BAND_LO_PCT = 0.02
SMALL_CAP_BAND_HI_PCT = 0.12
SMALL_CAP_POOL_SIZE = 15


@dataclass(frozen=True)
class FrozenRouterParameters:
    """The selected stable max-18 variant; do not tune at runtime."""

    max_positions: int = 18
    switch_confirmation_days: int = 3
    crowd_confirmation_days: int = 2
    small_confirmation_days: int = 3
    acceleration_return20_pct: float = 6.0
    acceleration_breadth: float = 0.50
    cash_ma_days: int = 250
    cash_ma_gap_max_pct: float = -2.0
    cash_return20_max_pct: float = 8.0
    cash_breadth_max: float = 1.0
    cash_confirmation_days: int = 4
    fast_exhaustion_return20_min_pct: float = 9.0
    fast_exhaustion_breadth_min: float = 0.65
    fast_exhaustion_small_edge_max_pct: float = -5.0
    fast_exhaustion_confirmation_days: int = 2
    fast_fade_return20_min_pct: float = 4.0
    fast_fade_breadth_max: float = 0.50
    fast_fade_small_edge_max_pct: float = -4.0
    trend_mismatch_enabled: bool = False
    trend_mismatch_return20_max_pct: float = -2.0
    trend_mismatch_breadth_max: float = 0.40
    trend_mismatch_small_edge_min_pct: float = 2.0


FROZEN_PARAMETERS = FrozenRouterParameters()


@dataclass(frozen=True)
class CrossSectionMetrics:
    available: bool
    sample_size: int = 0
    breadth_above_ma20: float = math.nan
    new_high_fraction: float = math.nan
    large_new_high_cap_share: float = math.nan
    top10_amount_share: float = math.nan
    top300_return_dispersion: float = math.nan
    dispersion_80th: float = math.nan
    crowd_raw: bool = False
    small_edge_pct: float = math.nan
    main_sample_size: int = 0
    main_breadth_above_ma20: float = math.nan

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finite_pos(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return val if (math.isfinite(val) and val > 0.0) else 0.0


def _safe_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        val = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None or value == "":
        return default
    try:
        if isinstance(value, int):
            return max(0, value)
        fv = float(value)
        if not math.isfinite(fv):
            return default
        return max(0, int(fv))
    except (TypeError, ValueError, OverflowError):
        return default


def _norm_symbol(symbol: Any) -> str:
    text = str(symbol or "").strip()
    if not text:
        return ""
    return _bare_symbol_code(text) or text


def compute_cross_section_metrics(
    snapshots: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
    *,
    as_of: date | datetime | None = None,
) -> CrossSectionMetrics:
    """Compute the same cross-sectional concepts used by the research router.

    Live histories are aligned by their latest closed trading date. Symbols that
    do not have enough aligned history are excluded instead of forward-filled.
    """

    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    snapshot_map: dict[str, EquitySnapshot] = {}
    for item in snapshots:
        raw_s = str(item.symbol or "").strip()
        if raw_s:
            snapshot_map[raw_s] = item
            ns = _norm_symbol(raw_s)
            if ns and ns not in snapshot_map:
                snapshot_map[ns] = item
    prepared: list[tuple[str, EquitySnapshot, tuple[Bar, ...], float]] = []
    latest_dates: Counter[date] = Counter()
    seen_norm_syms: set[str] = set()
    for symbol, fetched in fetches.items():
        norm_s = _norm_symbol(symbol)
        if not norm_s or norm_s in seen_norm_syms:
            continue
        snapshot = snapshot_map.get(str(symbol).strip()) or snapshot_map.get(norm_s)
        if snapshot is None:
            continue
        seen_norm_syms.add(norm_s)
        ordered_all = sorted(
            (bar for bar in fetched.bars if bar.closed),
            key=lambda bar: _to_cn_naive(bar.time),
        )
        dedup_all: dict[date, Bar] = {}
        for bar in ordered_all:
            dedup_all[_to_cn_naive(bar.time).date()] = bar
        all_bars = tuple(dedup_all.values())
        bars = tuple(
            bar
            for bar in all_bars
            if cutoff is None or _to_cn_naive(bar.time).date() <= cutoff
        )
        if len(bars) < 60:
            continue
        latest_reference_close = _finite_pos(all_bars[-1].close) if all_bars else 0.0
        latest_dates[_to_cn_naive(bars[-1].time).date()] += 1
        prepared.append((norm_s, snapshot, bars, latest_reference_close))

    if not latest_dates:
        return CrossSectionMetrics(available=False, sample_size=0)
    # Use the dominant latest closed trading date (tie-break by most recent date) so
    # suspended symbols carrying stale prices from prior weeks are excluded from today's cross-section.
    target_date = max(latest_dates.items(), key=lambda pair: (pair[1], pair[0]))[0]

    rows: list[dict[str, Any]] = []
    for symbol, snapshot, bars, latest_reference_close in prepared:
        latest = bars[-1]
        if _to_cn_naive(latest.time).date() != target_date:
            continue
        closes = [(_safe_finite_float(bar.close) if _safe_finite_float(bar.close) is not None else math.nan) for bar in bars]
        if not all(math.isfinite(c) and c > 0.0 for c in closes[-60:]):
            continue
        highs60_raw = [_safe_finite_float(b.high) for b in bars[-60:]]
        if any(h is None or h <= 0.0 for h in highs60_raw):
            continue
        highs60 = [float(h) for h in highs60_raw if h is not None]
        current_cap = _finite_pos(snapshot.market_cap) or _finite_pos(snapshot.float_market_cap)
        historical_cap = current_cap
        if cutoff is not None and latest_reference_close > 0.0 and historical_cap > 0.0:
            # The live universe exposes current capitalisation, not a daily
            # point-in-time series.  Scaling it by the historical/current price
            # ratio reconstructs the short replay without treating today's rank
            # as if it had been identical on every prior date.
            scaled_cap = historical_cap * (closes[-1] / latest_reference_close)
            historical_cap = (
                scaled_cap if (math.isfinite(scaled_cap) and scaled_cap > 0.0) else 0.0
            )
        # Never leak current-day snapshot.amount into historical cutoff replays.
        latest_amt = _finite_pos(latest.amount)
        day_amount = latest_amt if cutoff is not None else (latest_amt or _finite_pos(snapshot.amount))
        ret20_by_date: dict[date, float] = {}
        start_idx = max(20, len(closes) - 270)
        for idx in range(start_idx, len(closes)):
            prev_c = closes[idx - 20]
            cur_c = closes[idx]
            if math.isfinite(prev_c) and math.isfinite(cur_c) and prev_c > 0.0 and cur_c > 0.0:
                ret = cur_c / prev_c - 1.0
                if math.isfinite(ret):
                    ret20_by_date[_to_cn_naive(bars[idx].time).date()] = ret
        ma20 = sum(closes[-20:]) / 20.0
        ret20 = closes[-1] / closes[-21] - 1.0
        if not (math.isfinite(ma20) and math.isfinite(ret20)):
            continue
        rows.append(
            {
                "symbol": symbol,
                "close": closes[-1],
                "ma20": ma20,
                "high60": max(highs60),
                "return20": ret20,
                "cap": historical_cap,
                "amount": day_amount,
                "ret20_by_date": ret20_by_date,
            }
        )
    if len(rows) < 300:
        return CrossSectionMetrics(available=False, sample_size=len(rows))

    caps = sorted(
        (row for row in rows if math.isfinite(row["cap"]) and row["cap"] > 0.0),
        key=lambda row: (row["cap"], str(row["symbol"])),
    )
    if len(caps) < 300:
        return CrossSectionMetrics(available=False, sample_size=len(caps))
    top100_symbols = {row["symbol"] for row in caps[-100:]}
    new_highs = [row for row in caps if row["close"] >= row["high60"] * 0.995]
    new_high_fraction = len(new_highs) / len(caps)
    new_high_cap = sum(row["cap"] for row in new_highs)
    large_high_cap = sum(row["cap"] for row in new_highs if row["symbol"] in top100_symbols)
    large_share = (
        large_high_cap / new_high_cap
        if (math.isfinite(new_high_cap) and new_high_cap > 0.0 and math.isfinite(large_high_cap))
        else 0.0
    )
    breadth = sum(row["close"] > row["ma20"] for row in caps) / len(caps)
    main_rows = [
        row
        for row in caps
        if is_main_board_symbol(str(row["symbol"]))
    ]
    main_breadth = (
        sum(row["close"] > row["ma20"] for row in main_rows) / len(main_rows)
        if main_rows
        else math.nan
    )
    valid_amounts = [row["amount"] for row in caps if math.isfinite(row["amount"]) and row["amount"] > 0.0]
    total_amount = sum(valid_amounts)
    top10_amount = sum(sorted(valid_amounts, reverse=True)[:10])
    amount_share = (
        top10_amount / total_amount
        if (math.isfinite(total_amount) and total_amount > 0.0 and math.isfinite(top10_amount))
        else 0.0
    )

    top300 = caps[-300:]
    dispersion = _std([row["return20"] for row in top300])
    historical_dispersion: list[float] = []
    # Align historical Top-300 return dispersion strictly by calendar trading date
    # so suspensions never misalign lags and a newly listed stock cannot collapse history depth.
    date_counts: Counter[date] = Counter()
    for row in top300:
        for bar_date in row["ret20_by_date"]:
            date_counts[bar_date] += 1
    eligible_dates = sorted(d for d, cnt in date_counts.items() if cnt >= 250)[-250:]
    for d in eligible_dates:
        values = [row["ret20_by_date"][d] for row in top300 if d in row["ret20_by_date"]]
        if len(values) >= 250:
            historical_dispersion.append(_std(values))
    dispersion_80th = _percentile(historical_dispersion, 0.80)
    dispersion_high = bool(
        len(historical_dispersion) >= 120
        and math.isfinite(dispersion_80th)
        and dispersion >= dispersion_80th
    )
    new_high_concentrated = 0.002 <= new_high_fraction <= 0.05 and large_share >= 0.50
    checks = sum((new_high_concentrated, breadth < 0.30, amount_share >= 0.08, dispersion_high))
    crowd_raw = bool(new_high_concentrated and checks >= 3)

    lower_index = max(0, int(len(caps) * 0.20) - 1)
    upper_index = min(len(caps) - 1, int(len(caps) * 0.80))
    lower_cap = caps[lower_index]["cap"]
    upper_cap = caps[upper_index]["cap"]
    small_returns = [row["return20"] for row in caps if row["cap"] <= lower_cap]
    large_returns = [row["return20"] for row in caps if row["cap"] >= upper_cap]
    small_edge = (_median(small_returns) - _median(large_returns)) * 100
    return CrossSectionMetrics(
        available=True,
        sample_size=len(caps),
        breadth_above_ma20=breadth,
        new_high_fraction=new_high_fraction,
        large_new_high_cap_share=large_share,
        top10_amount_share=amount_share,
        top300_return_dispersion=dispersion,
        dispersion_80th=dispersion_80th,
        crowd_raw=crowd_raw,
        small_edge_pct=small_edge,
        main_sample_size=len(main_rows),
        main_breadth_above_ma20=main_breadth,
    )


def new_board_trend_overlay_allowed(cross: CrossSectionMetrics) -> bool:
    """T-1 breadth gate selected by development data and checked on holdout data."""

    main_breadth = float(cross.main_breadth_above_ma20)
    full_breadth = float(cross.breadth_above_ma20)
    return bool(
        cross.available
        and cross.main_sample_size >= 300
        and math.isfinite(main_breadth)
        and math.isfinite(full_breadth)
        and main_breadth >= NEW_BOARD_TREND_MAIN_BREADTH_MIN
        and full_breadth - main_breadth >= NEW_BOARD_TREND_BREADTH_DELTA_MIN
    )


def _portfolio_records(
    snapshots: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
) -> list[dict[str, float | str]]:
    prepared: list[tuple[str, EquitySnapshot, tuple[Bar, ...]]] = []
    latest_dates: Counter[date] = Counter()
    fetches_by_norm: dict[str, FetchResult] = {}
    for fk, fv in fetches.items():
        nf = _norm_symbol(fk)
        if nf and nf not in fetches_by_norm:
            fetches_by_norm[nf] = fv
    seen_syms: set[str] = set()
    for snapshot in snapshots:
        raw_sym = str(snapshot.symbol or "").strip()
        norm_sym = _norm_symbol(raw_sym)
        if not norm_sym or norm_sym in seen_syms:
            continue
        fetched = fetches.get(raw_sym) or fetches_by_norm.get(norm_sym)
        if fetched is None:
            continue
        seen_syms.add(norm_sym)
        ordered_bars = sorted(
            (bar for bar in fetched.bars if bar.closed),
            key=lambda bar: _to_cn_naive(bar.time),
        )
        dedup_bars: dict[date, Bar] = {}
        for bar in ordered_bars:
            dedup_bars[_to_cn_naive(bar.time).date()] = bar
        bars = tuple(dedup_bars.values())
        if len(bars) < 21:
            continue
        latest_dates[_to_cn_naive(bars[-1].time).date()] += 1
        prepared.append((raw_sym, snapshot, bars))

    if not latest_dates:
        return []
    target_date = max(latest_dates.items(), key=lambda pair: (pair[1], pair[0]))[0]

    records: list[dict[str, float | str]] = []
    for raw_sym, snapshot, bars in prepared:
        if _to_cn_naive(bars[-1].time).date() != target_date:
            continue
        closes21_raw = [_safe_finite_float(bar.close) for bar in bars[-21:]]
        amounts20_raw = [_safe_finite_float(bar.amount) for bar in bars[-20:]]
        if any(c is None or c <= 0.0 for c in closes21_raw):
            continue
        if any(a is None or a < 0.0 for a in amounts20_raw):
            continue
        closes21 = [float(c) for c in closes21_raw if c is not None]
        amounts20 = [float(a) for a in amounts20_raw if a is not None]
        raw_px = _safe_finite_float(getattr(snapshot, "nominal_price", None))
        snap_px = raw_px if (raw_px is not None and raw_px > 0.0) else (_safe_finite_float(getattr(snapshot, "price", None)) or 0.0)
        nom_px = snap_px if (math.isfinite(snap_px) and snap_px > 0.0) else closes21[-1]
        cap_val = _finite_pos(snapshot.float_market_cap) or _finite_pos(snapshot.market_cap)
        amt_val = _finite_pos(bars[-1].amount) or _finite_pos(snapshot.amount)
        ma20 = sum(closes21[-20:]) / 20.0
        amt20 = sum(amounts20) / len(amounts20)
        ret1 = closes21[-1] / closes21[-2] - 1.0
        ret5 = closes21[-1] / closes21[-6] - 1.0
        ret20 = closes21[-1] / closes21[-21] - 1.0
        if not all(math.isfinite(v) for v in (ma20, amt20, ret1, ret5, ret20)):
            continue
        records.append(
            {
                "symbol": raw_sym,
                "price": closes21[-1],
                "nominal_price": nom_px,
                "ma20": ma20,
                "cap": cap_val,
                "amount": amt_val,
                "amount20": amt20,
                "return1": ret1,
                "return5": ret5,
                "return20": ret20,
            }
        )
    return records


def _crowding_liquid_rows(
    records: list[dict[str, float | str]],
) -> list[dict[str, float | str]]:
    """Backtest `_crowding_leaders` universe: close>MA20, amount>=5e7, sorted by amount."""
    valid = [
        row
        for row in records
        if float(row["amount"]) >= 50_000_000
        and float(row["return20"]) > -1.0
        and float(row["price"]) > float(row["ma20"])
    ]
    return sorted(valid, key=lambda row: (-float(row["amount"]), str(row["symbol"])))


def crowding_liquidity_top50(
    snapshots: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
) -> set[str]:
    """Return the amount top-50 set used by the frozen 3-day liquidity exit."""
    liquid = _crowding_liquid_rows(_portfolio_records(snapshots, fetches))
    return {str(row["symbol"]) for row in liquid[:50]}


def _is_st_or_delist_name(name: Any) -> bool:
    norm = "".join(unicodedata.normalize("NFKC", str(name or "")).upper().split())
    return bool(norm) and ("ST" in norm or "退" in norm)


def select_portfolio_symbols(
    strategy: str,
    snapshots: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
    *,
    index_bars: Sequence[Bar] | None = None,
    enable_regulatory_guard: bool = True,
) -> list[str]:
    """Return the portfolio-level weekly target list for live paper orders.

    Applies the Five-Layer A-Share Regulatory & Delisting Shield:
      - Rule 5 (`small_cap_reversal`): skips bottom 2% extreme micro-cap delisting shells
        (uses the 2%–12% float-cap percentile band when universe >= 50 stocks).
      - Rules 1–4: excludes stocks blocked by `evaluate_regulatory_guard` (upward/downward
        abnormal deviations, high-freq abnormal, 10d severe cooldown, >=2 limit-downs, <2.0 CNY).
    """

    # R35-A2: Match `_portfolio_records` canonical symbol resolution so prefixed `fetches` keys
    # (`sh601000`) or whitespace-padded snapshot symbols NEVER bypass regulatory guard or ST filters!
    fetches_by_norm: dict[str, FetchResult] = {}
    for fk, fv in fetches.items():
        nf = _norm_symbol(fk)
        if nf and nf not in fetches_by_norm:
            fetches_by_norm[nf] = fv

    def _lookup_fetch(sym_val: str) -> FetchResult | None:
        raw_k = str(sym_val or "").strip()
        if not raw_k:
            return None
        return fetches.get(raw_k) or fetches_by_norm.get(_norm_symbol(raw_k))

    def _reg_ok(symbol: str, nominal_close: float | None = None) -> bool:
        if not enable_regulatory_guard:
            return True
        fetched = _lookup_fetch(symbol)
        if fetched is None or not fetched.bars:
            return True
        return not evaluate_regulatory_guard(
            fetched.bars,
            index_bars,
            symbol=_norm_symbol(symbol) or symbol,
            is_st=False,
            nominal_close=nominal_close,
        ).blocked

    blocked_symbols: set[str] = set()
    for snap in snapshots:
        sym = str(snap.symbol or "").strip()
        norm_s = _norm_symbol(sym)
        fetched = _lookup_fetch(sym)
        if _is_st_or_delist_name(getattr(snap, "name", "")) or (
            fetched is not None and _is_st_or_delist_name(getattr(fetched, "name", ""))
        ):
            if norm_s:
                blocked_symbols.add(norm_s)
            if sym:
                blocked_symbols.add(sym)

    records = [
        row
        for row in _portfolio_records(snapshots, fetches)
        if str(row["symbol"]) not in blocked_symbols
        and _norm_symbol(row["symbol"]) not in blocked_symbols
    ]
    if strategy == SMALL_REVERSAL:
        valid = [
            row
            for row in records
            if SMALL_CAP_MIN_PRICE <= float(row["nominal_price"]) <= SMALL_CAP_MAX_PRICE
            and float(row["cap"]) > 0
            and float(row["amount20"]) >= SMALL_CAP_MIN_AMOUNT20
            and SMALL_CAP_RET5_MIN <= float(row["return5"]) < 0
            and abs(float(row["return1"])) < 0.095
            and _reg_ok(str(row["symbol"]), float(row["nominal_price"]))
        ]
        if len(valid) < 20:
            return []
        sorted_caps = sorted(float(row["cap"]) for row in valid)
        lo_idx = max(1, int(len(sorted_caps) * SMALL_CAP_BAND_LO_PCT)) if len(sorted_caps) >= 20 else 0
        hi_idx = min(
            len(sorted_caps) - 1,
            max(lo_idx, int(len(sorted_caps) * SMALL_CAP_BAND_HI_PCT) - 1),
        )
        lo_cap = sorted_caps[lo_idx]
        hi_cap = sorted_caps[hi_idx]
        small = [row for row in valid if lo_cap <= float(row["cap"]) <= hi_cap]
        small.sort(key=lambda row: (float(row["return5"]), str(row["symbol"])))
        return [str(row["symbol"]) for row in small[:SMALL_CAP_POOL_SIZE]]
    if strategy == CROWDING:
        liquid = [
            row for row in _crowding_liquid_rows(records)[:100]
            if _reg_ok(str(row["symbol"]), float(row["nominal_price"]))
        ]
        liquid.sort(key=lambda row: (-float(row["return20"]), str(row["symbol"])))
        return [str(row["symbol"]) for row in liquid[:8]]
    return []


class StrictSingleCashGateRouter:
    """Stateful live form of the frozen hierarchical single-strategy router."""

    def __init__(self, state: Mapping[str, Any] | None = None) -> None:
        self.state = deepcopy(dict(state or {}))

    def evaluate(
        self,
        a500_bars: Iterable[Bar],
        slow_state: Mapping[str, Any],
        cross: CrossSectionMetrics,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        ordered_bars = sorted(
            (bar for bar in a500_bars if bar.closed),
            key=lambda bar: _to_cn_naive(bar.time),
        )
        dedup_a500: dict[date, Bar] = {}
        for bar in ordered_bars:
            dedup_a500[_to_cn_naive(bar.time).date()] = bar
        bars = tuple(dedup_a500.values())
        slow_map = slow_state if isinstance(slow_state, Mapping) else {}
        internal = str(slow_map.get("state") or "unknown")
        slow_valid = (
            slow_map.get("available") is not False
            and internal in {"normal", "systemic_bear", "transition"}
        )
        closes_tail_raw = [_safe_finite_float(bar.close) for bar in bars[-250:]] if len(bars) >= 250 else []
        closes_valid = (
            len(closes_tail_raw) == 250
            and all(c is not None and c > 0.0 for c in closes_tail_raw)
            and math.isfinite(sum(float(c) for c in closes_tail_raw if c is not None))
        )
        closes = [float(c) for c in closes_tail_raw if c is not None] if closes_valid else []
        cross_breadth = _safe_finite_float(getattr(cross, "breadth_above_ma20", None))
        cross_small_edge = _safe_finite_float(getattr(cross, "small_edge_pct", None))
        cross_valid = (
            bool(getattr(cross, "available", False))
            and cross_breadth is not None
            and cross_small_edge is not None
        )
        if not (closes_valid and slow_valid and cross_valid):
            # N52 + R15-B3: Data unavailability or corrupt inputs MUST NEVER overwrite `current_route`
            # to CASH, mutate `evaluation_day_start`/`last_evaluation_date`, or wipe `route_pending`!
            prev_route = str(self.state.get("current_route") or CASH)
            reason_txt = (
                "数据预热不足，保留上次有效路由"
                if (len(bars) < 250 or not getattr(cross, "available", False))
                else "输入行情或市场状态异常，保留上次有效路由"
            )
            return {
                "profile": STRICT_CASH_GATE_PROFILE,
                "available": False,
                "evaluation_date": self.state.get("last_evaluation_date"),
                "route": prev_route,
                "cash": prev_route == CASH,
                "reason": reason_txt,
                "pending_route": self.state.get("route_pending"),
                "pending_days": _safe_nonneg_int(self.state.get("route_pending_days", 0)),
                "parameters": asdict(FROZEN_PARAMETERS),
                "metrics": {},
            }
        evaluation_date = _to_cn_naive(bars[-1].time).date().isoformat()
        last_eval_raw = self.state.get("last_evaluation_date")
        last_eval_date = ""
        if last_eval_raw:
            cand_eval_d = str(last_eval_raw).strip()[:10]
            try:
                last_eval_date = date.fromisoformat(cand_eval_d).isoformat()
            except ValueError:
                last_eval_date = ""
        if last_eval_date and evaluation_date < last_eval_date:
            if isinstance(self.state.get("last_result"), dict):
                return deepcopy(self.state["last_result"])
            prev_route = str(self.state.get("current_route") or CASH)
            return {
                "profile": STRICT_CASH_GATE_PROFILE,
                "available": False,
                "evaluation_date": last_eval_date,
                "route": prev_route,
                "cash": prev_route == CASH,
                "reason": "滞后行情日期，保留上次有效路由",
                "pending_route": self.state.get("route_pending"),
                "pending_days": _safe_nonneg_int(self.state.get("route_pending_days", 0)),
                "parameters": asdict(FROZEN_PARAMETERS),
                "metrics": {},
            }
        same_date = last_eval_date == evaluation_date
        if same_date and not force:
            if isinstance(self.state.get("last_result"), dict):
                return deepcopy(self.state["last_result"])
            prev_route = str(self.state.get("current_route") or CASH)
            return {
                "profile": STRICT_CASH_GATE_PROFILE,
                "available": False,
                "evaluation_date": last_eval_date,
                "route": prev_route,
                "cash": prev_route == CASH,
                "reason": "同日已评估，保留当前有效路由",
                "pending_route": self.state.get("route_pending"),
                "pending_days": _safe_nonneg_int(self.state.get("route_pending_days", 0)),
                "parameters": asdict(FROZEN_PARAMETERS),
                "metrics": {},
            }
        if same_date and force:
            if isinstance(self.state.get("evaluation_day_start"), dict):
                baseline = deepcopy(self.state["evaluation_day_start"])
                self.state.clear()
                self.state.update(baseline)
                self.state["evaluation_day_start"] = deepcopy(baseline)
            elif isinstance(self.state.get("last_result"), dict):
                # States written by builds before the per-date baseline existed
                # cannot be safely recomputed in place.  Reusing the saved result
                # prevents repeated manual scans from pretending to be new days;
                # DashboardApplication replaces this legacy state by replaying
                # recent closed daily bars once full-market history is available.
                return deepcopy(self.state["last_result"])
            else:
                prev_route = str(self.state.get("current_route") or CASH)
                return {
                    "profile": STRICT_CASH_GATE_PROFILE,
                    "available": False,
                    "evaluation_date": last_eval_date,
                    "route": prev_route,
                    "cash": prev_route == CASH,
                    "reason": "同日缺少基线快照，保留当前有效路由",
                    "pending_route": self.state.get("route_pending"),
                    "pending_days": _safe_nonneg_int(self.state.get("route_pending_days", 0)),
                    "parameters": asdict(FROZEN_PARAMETERS),
                    "metrics": {},
                }
        elif not same_date:
            baseline = {
                key: deepcopy(value)
                for key, value in self.state.items()
                if key
                not in {
                    "last_evaluation_date",
                    "last_result",
                    "evaluation_day_start",
                }
            }
            self.state["evaluation_day_start"] = baseline
        self.state["last_evaluation_date"] = evaluation_date
        close = closes[-1]
        ma20 = sum(closes[-20:]) / 20
        ma60 = sum(closes[-60:]) / 60
        ma250 = sum(closes[-250:]) / 250
        ma20_old = sum(closes[-25:-5]) / 20
        ma60_old = sum(closes[-80:-20]) / 60
        ret20 = (close / closes[-21] - 1) * 100
        bull_raw = bool(
            close > ma20 > ma60
            and (ma20 / ma20_old - 1) * 100 >= 0.5
            and ret20 >= 4.0
            and ma60 >= ma60_old
        )
        bull = self._confirmed("bull", bull_raw, 3)
        crowd_raw = bool(cross.crowd_raw and ret20 >= -2.0 and close >= ma20)
        crowd = self._confirmed("crowd", crowd_raw, FROZEN_PARAMETERS.crowd_confirmation_days)
        internal = str(slow_state.get("state") or "unknown")
        # Matches backtest run_crowding_momentum(..., confirmation_days=3) strictly so
        # automatic CROWDING stays cash during unconfirmed bull-top risk windows.
        crowd_source_raw = bool(crowd_raw and internal != "systemic_bear")
        crowd_source_active = self._confirmed("crowd_source", crowd_source_raw, 3)
        small = self._confirmed(
            "small", cross.small_edge_pct >= 0.0, FROZEN_PARAMETERS.small_confirmation_days
        )
        range_market = bool(
            not bull_raw
            and abs(ret20) <= 8.0
            and abs((close / ma20 - 1) * 100) <= 6.0
            and abs((ma20 / ma60 - 1) * 100) <= 8.0
            and abs((ma20 / ma20_old - 1) * 100) <= 4.0
        )
        metrics_payload = self._metrics(
            close,
            ma250,
            ret20,
            cross,
            crowd_signal_active=crowd_source_active,
            range_market=range_market,
        )
        if internal == "systemic_bear":
            # Reset pre-bear cash_gate / fast_exhaustion latches so stale latches
            # never ghost-trigger after bear exit is confirmed.
            self._reset_confirmed("cash_gate")
            self._reset_confirmed("fast_exhaustion")
            return self._forced(CASH, "慢速系统性熊市", metrics=metrics_payload)
        if internal == "transition":
            self._reset_confirmed("cash_gate")
            self._reset_confirmed("fast_exhaustion")
            return self._forced(CASH, "隐藏过渡：现金", metrics=metrics_payload)

        weak = bool(slow_state.get("entry_ma_blocked"))

        if bull:
            desired, reason = TREND, "强牛主力：趋势回调"
            side = False
        else:
            # Validated Scheme C (E2) routing rule (zero-illusion 2018-2026 audit):
            # Route to purified small-cap reversal whenever A500 is deeply weak
            # (below 20d/60d trend gate) AND outside crowding or narrow range chop,
            # including weak sessions where small caps lead large caps (`small=True`).
            # Note: improves 2018-2026 MaxDD 11.77% -> 9.27% (Calmar 2.71 -> 3.93 with
            # 511880 cash sweep), with higher 2015 leverage-crash DD tradeoff (22.39%).
            if weak and (not crowd) and (not range_market):
                desired, reason = SMALL_REVERSAL, "深弱破位震荡：小市值反转(8槽)"
            else:
                desired, reason = TREND, "常态震荡主力：趋势回调"
            side = True

        ma_gap = (close / ma250 - 1) * 100
        cash_raw = bool(
            side
            and ma_gap <= FROZEN_PARAMETERS.cash_ma_gap_max_pct
            and ret20 <= FROZEN_PARAMETERS.cash_return20_max_pct
            and cross.breadth_above_ma20 <= FROZEN_PARAMETERS.cash_breadth_max
        )
        cash_gate = self._confirmed("cash_gate", cash_raw, FROZEN_PARAMETERS.cash_confirmation_days)
        if cash_gate:
            return self._forced(
                CASH,
                f"弱势横盘现金：A500/MA250={ma_gap:+.2f}%，替代{desired}",
                metrics=metrics_payload,
            )
        base_result = self._switch_confirmed(
            desired,
            reason,
            metrics=metrics_payload,
        )
        base_route = str(base_result.get("route") or CASH)

        # General environment-mismatch guards validated on both the old-market
        # stress sample and 2018-2026. They are overlays: the normal router
        # keeps its confirmed route underneath while a guard is active.
        fast_exhaustion_raw = bool(
            base_route == FAST
            and ret20 >= FROZEN_PARAMETERS.fast_exhaustion_return20_min_pct
            and cross.breadth_above_ma20 >= FROZEN_PARAMETERS.fast_exhaustion_breadth_min
            and cross.small_edge_pct <= FROZEN_PARAMETERS.fast_exhaustion_small_edge_max_pct
        )
        fast_exhaustion = self._confirmed(
            "fast_exhaustion",
            fast_exhaustion_raw,
            (
                FROZEN_PARAMETERS.fast_exhaustion_confirmation_days
                if fast_exhaustion_raw
                else 1
            ),
        )
        if fast_exhaustion:
            return self._overlay_result(
                base_result,
                CASH,
                (
                    "快速策略过热保护：A500近20日涨幅、上涨覆盖面与小盘相对弱势"
                    "同时达到保护条件，暂停新开仓"
                ),
                overlay="fast_exhaustion_cash",
            )

        fast_fade = bool(
            base_route == FAST
            and ret20 >= FROZEN_PARAMETERS.fast_fade_return20_min_pct
            and cross.breadth_above_ma20 <= FROZEN_PARAMETERS.fast_fade_breadth_max
            and cross.small_edge_pct <= FROZEN_PARAMETERS.fast_fade_small_edge_max_pct
        )
        if fast_fade:
            return self._overlay_result(
                base_result,
                CASH,
                (
                    "快速策略扩散转弱保护：指数仍强，但上涨面收窄且小盘明显落后，"
                    "本交易日暂停快速突破新开仓"
                ),
                overlay="fast_fade_cash",
            )

        trend_mismatch = bool(
            FROZEN_PARAMETERS.trend_mismatch_enabled
            and base_route == TREND
            and range_market
            and ret20 <= FROZEN_PARAMETERS.trend_mismatch_return20_max_pct
            and cross.breadth_above_ma20 <= FROZEN_PARAMETERS.trend_mismatch_breadth_max
            and cross.small_edge_pct >= FROZEN_PARAMETERS.trend_mismatch_small_edge_min_pct
        )
        if trend_mismatch:
            return self._overlay_result(
                base_result,
                SMALL_REVERSAL,
                (
                    "弱震荡风格切换：指数偏弱且上涨面较窄，但小盘相对占优，"
                    "暂用小市值反转"
                ),
                overlay="trend_mismatch_small",
            )
        return base_result

    def snapshot(self) -> dict[str, Any]:
        return deepcopy(self.state)

    def _reset_confirmed(self, key: str) -> None:
        self.state[f"{key}_latched"] = False
        self.state[f"{key}_pending"] = None
        self.state[f"{key}_pending_days"] = 0

    def _confirmed(self, key: str, raw: bool, days: int) -> bool:
        latched = bool(self.state.get(f"{key}_latched", False))
        pending_value = self.state.get(f"{key}_pending")
        pending_days = _safe_nonneg_int(self.state.get(f"{key}_pending_days", 0))
        if raw == latched:
            pending_value, pending_days = None, 0
        elif pending_value == raw:
            pending_days += 1
        else:
            pending_value, pending_days = raw, 1
        if pending_days >= days:
            latched, pending_value, pending_days = raw, None, 0
        self.state[f"{key}_latched"] = latched
        self.state[f"{key}_pending"] = pending_value
        self.state[f"{key}_pending_days"] = pending_days
        return latched

    def _switch_confirmed(self, desired: str, reason: str, *, metrics: dict[str, Any]) -> dict[str, Any]:
        current = str(self.state.get("current_route") or CASH)
        if desired == current:
            self.state["route_pending"] = None
            self.state["route_pending_days"] = 0
        elif self.state.get("route_pending") == desired:
            days = _safe_nonneg_int(self.state.get("route_pending_days", 0)) + 1
            self.state["route_pending_days"] = days
            if days >= FROZEN_PARAMETERS.switch_confirmation_days:
                current = desired
                self.state["current_route"] = current
                self.state["route_pending"] = None
                self.state["route_pending_days"] = 0
        else:
            self.state["route_pending"] = desired
            self.state["route_pending_days"] = 1
        self.state["current_route"] = current
        return self._result(current, reason, metrics=metrics)

    def _forced(
        self,
        route: str,
        reason: str,
        *,
        available: bool = True,
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.state["current_route"] = route
        self.state["route_pending"] = None
        self.state["route_pending_days"] = 0
        return self._result(route, reason, available=available, metrics=metrics or {})

    def _overlay_result(
        self,
        base_result: Mapping[str, Any],
        route: str,
        reason: str,
        *,
        overlay: str,
    ) -> dict[str, Any]:
        result = dict(base_result)
        result.update(
            {
                "route": route,
                "cash": route == CASH,
                "reason": reason,
                "base_route": base_result.get("route"),
                "environment_overlay": overlay,
            }
        )
        self.state["last_reason"] = reason
        self.state["last_result"] = result
        return result

    def _result(
        self,
        route: str,
        reason: str,
        *,
        available: bool = True,
        metrics: dict[str, Any],
    ) -> dict[str, Any]:
        self.state["last_reason"] = reason
        result = {
            "profile": STRICT_CASH_GATE_PROFILE,
            "available": available,
            "evaluation_date": self.state.get("last_evaluation_date"),
            "route": route,
            "cash": route == CASH,
            "reason": reason,
            "pending_route": self.state.get("route_pending"),
            "pending_days": _safe_nonneg_int(self.state.get("route_pending_days", 0)),
            "parameters": asdict(FROZEN_PARAMETERS),
            "metrics": metrics,
        }
        self.state["last_result"] = deepcopy(result)
        return result

    @staticmethod
    def _metrics(
        close: float,
        ma250: float,
        ret20: float,
        cross: CrossSectionMetrics,
        *,
        crowd_signal_active: bool = False,
        range_market: bool = False,
    ) -> dict[str, Any]:
        return {
            "a500_close": round(close, 4),
            "a500_ma250": round(ma250, 4),
            "a500_ma250_gap_pct": round((close / ma250 - 1) * 100, 3),
            "a500_return20_pct": round(ret20, 3),
            "crowd_signal_active": bool(crowd_signal_active),
            "range_market": bool(range_market),
            **cross.to_dict(),
        }


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(value) for value in values if math.isfinite(float(value)))
    if not ordered:
        return math.nan
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _std(values: Sequence[float]) -> float:
    clean = [float(value) for value in values if math.isfinite(float(value))]
    if not clean:
        return math.nan
    mean = sum(clean) / len(clean)
    return math.sqrt(sum((value - mean) ** 2 for value in clean) / len(clean))


def _percentile(values: Sequence[float], quantile: float) -> float:
    ordered = sorted(float(value) for value in values if math.isfinite(float(value)))
    if not ordered:
        return math.nan
    position = (len(ordered) - 1) * quantile
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
