from __future__ import annotations

import math
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Mapping, Sequence

from .data import FetchResult
from .models import Bar
from .universe import (
    EquitySnapshot,
    _to_cn_naive,
    is_bse_symbol,
    is_chinext_symbol,
    is_star_market_symbol,
)


ACTIVITY_ANNUAL_WINDOW = 252
ACTIVITY_RECENT_WINDOW = 22
ACTIVITY_ANNUAL_LIMIT_UPS = 6
ACTIVITY_RECENT_LIMIT_UPS = 1
ACTIVITY_HEAT_TOP_N = 400
ACTIVITY_BASE_MULTIPLIER = 1.75
ACTIVITY_HOT_MULTIPLIER = 1.60
ACTIVITY_PEER_CONFIRMED_MULTIPLIER = 2.00
ACTIVITY_STRONG_BULL_MULTIPLIER = 1.10
ACTIVITY_MAX_MULTIPLIER = 2.20
ACTIVITY_PEER_LOOKBACK = 60
ACTIVITY_PEER_MIN_OVERLAP = 40
ACTIVITY_PEER_COUNT = 30
ACTIVITY_PEER_CONFIRM_MIN = 10
ACTIVITY_PEER_MIN_CORRELATION = 0.25
ACTIVITY_PEER_MIN_MEDIAN_RETURN20_PCT = 0.0
ACTIVITY_PEER_MIN_BREADTH = 0.70
VOLUME_SURGE_BASELINE_DAYS = 20
VOLUME_SURGE_RECENT_DAYS = 7
VOLUME_SURGE_MULTIPLE = 1.75
VOLUME_SURGE_MINIMUM_DAYS = 1
VOLUME_SURGE_SIZING_MULTIPLIER = 1.75
COMBINED_SIZING_MAX_MULTIPLIER = (
    ACTIVITY_MAX_MULTIPLIER * VOLUME_SURGE_SIZING_MULTIPLIER
)


@dataclass(frozen=True)
class ActivityOverlay:
    symbol: str
    as_of: str
    annual_limit_ups: int
    recent_limit_ups: int
    heat_rank: int
    history_days: int
    annual_history_complete: bool
    matched_conditions: int
    hot: bool
    sizing_multiplier: float
    volume_surge: bool
    volume_surge_max_ratio: float
    volume_surge_days: int
    volume_baseline_days: int
    volume_recent_days: int
    volume_surge_threshold: float
    volume_sizing_multiplier: float
    label: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class PeerStrength:
    symbol: str
    as_of: str
    peer_count: int
    median_return20_pct: float
    breadth_above_ma20: float
    confirmed: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _dominant_latest_closed_date(fetches: Mapping[str, FetchResult]) -> date:
    """Resolve the majority (mode) latest closed bar date across fetched symbols, tie-breaking to newest."""
    counts: Counter[date] = Counter()
    for fetched in fetches.values():
        closed_dates = [
            _to_cn_naive(bar.time).date()
            for bar in fetched.bars
            if bar.closed
        ]
        if closed_dates:
            counts[max(closed_dates)] += 1
    if not counts:
        return date.min
    return max(counts.items(), key=lambda pair: (pair[1], pair[0]))[0]


def compute_activity_overlays(
    snapshots: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
    *,
    as_of: date | datetime | None = None,
) -> dict[str, ActivityOverlay]:
    """Compute the frozen T-1 activity sizing rule from closed daily bars.

    ``as_of`` is the signal bar date.  Orders created from that close can only
    execute in a later session, so no execution-day data enters the score.
    Missing annual history is handled conservatively: six observed limit-ups
    are sufficient proof, while fewer than six remain unknown rather than being
    treated as a complete 252-day sample.
    """

    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    snapshot_map = {item.symbol: item for item in snapshots}
    rows: dict[str, dict[str, object]] = {}
    reference_date = cutoff
    if reference_date is None:
        matched_fetches = {sym: f for sym, f in fetches.items() if sym in snapshot_map}
        reference_date = _dominant_latest_closed_date(matched_fetches)

    for symbol, fetched in fetches.items():
        snapshot = snapshot_map.get(symbol)
        if snapshot is None:
            continue
        ordered = sorted(
            (
                bar
                for bar in fetched.bars
                if bar.closed and _to_cn_naive(bar.time).date() <= reference_date
            ),
            key=lambda bar: _to_cn_naive(bar.time),
        )
        by_date: dict[date, Bar] = {}
        for bar in ordered:
            by_date[_to_cn_naive(bar.time).date()] = bar
        bars = tuple(by_date.values())
        if len(bars) < 22 or _to_cn_naive(bars[-1].time).date() != reference_date:
            continue
        flags = [
            _is_limit_up(symbol, previous.close, current.close, _to_cn_naive(current.time).date())
            for previous, current in zip(bars, bars[1:])
        ]
        annual_flags = flags[-ACTIVITY_ANNUAL_WINDOW:]
        recent_flags = flags[-ACTIVITY_RECENT_WINDOW:]
        raw_amounts = [float(bar.amount) for bar in bars[-20:]]
        amounts = [
            val if (math.isfinite(val) and val > 0.0) else 0.0
            for val in raw_amounts
        ]
        mean_amount = sum(amounts) / len(amounts) if amounts else 0.0
        if not math.isfinite(mean_amount) or mean_amount <= 0.0:
            mean_amount = 0.0
        raw_latest_amount = float(bars[-1].amount)
        latest_amount = (
            raw_latest_amount
            if (math.isfinite(raw_latest_amount) and raw_latest_amount > 0.0)
            else 0.0
        )
        raw_volumes = [float(bar.volume) for bar in bars[-VOLUME_SURGE_BASELINE_DAYS:]]
        volumes = [
            val if (math.isfinite(val) and val > 0.0) else 0.0
            for val in raw_volumes
        ]
        valid_volumes = [value for value in volumes if value > 0.0]
        volume_average = (
            sum(valid_volumes) / len(valid_volumes)
            if len(valid_volumes) >= math.ceil(VOLUME_SURGE_BASELINE_DAYS * 0.80)
            else 0.0
        )
        if not math.isfinite(volume_average) or volume_average <= 0.0:
            volume_average = 0.0
        recent_volumes = volumes[-VOLUME_SURGE_RECENT_DAYS:]
        volume_ratios = (
            [
                ratio
                for value in recent_volumes
                if math.isfinite(ratio := value / volume_average)
            ]
            if volume_average > 0 and len(recent_volumes) == VOLUME_SURGE_RECENT_DAYS
            else []
        )
        volume_surge_days = sum(
            ratio >= VOLUME_SURGE_MULTIPLE for ratio in volume_ratios
        )
        raw_fcap = float(snapshot.float_market_cap or 0.0)
        raw_mcap = float(snapshot.market_cap or 0.0)
        cap = (
            raw_fcap
            if (math.isfinite(raw_fcap) and raw_fcap > 0)
            else (raw_mcap if (math.isfinite(raw_mcap) and raw_mcap > 0) else 0.0)
        )
        c_last = float(bars[-1].close)
        c_prev5 = float(bars[-6].close) if len(bars) >= 6 else 0.0
        move5 = (
            abs(c_last / c_prev5 - 1.0)
            if len(bars) >= 6
            and math.isfinite(c_last)
            and math.isfinite(c_prev5)
            and c_last > 0
            and c_prev5 > 0
            else 0.0
        )
        if not math.isfinite(move5):
            move5 = 0.0
        turnover = latest_amount / cap if cap > 0 else 0.0
        if not math.isfinite(turnover):
            turnover = 0.0
        amount_ratio = latest_amount / mean_amount if mean_amount > 0 else 0.0
        if not math.isfinite(amount_ratio):
            amount_ratio = 0.0
        rows[symbol] = {
            "annual": sum(annual_flags),
            "recent": sum(recent_flags),
            "history_days": len(flags),
            "amount": latest_amount,
            "turnover": turnover,
            "amount_ratio": amount_ratio,
            "move5": move5,
            "volume_surge": volume_surge_days >= VOLUME_SURGE_MINIMUM_DAYS,
            "volume_surge_days": volume_surge_days,
            "volume_surge_max_ratio": max(volume_ratios, default=0.0),
        }

    if not rows:
        return {}
    valid_symbols = list(rows)
    amount_pct = _percentiles(
        valid_symbols,
        {symbol: math.log1p(float(rows[symbol]["amount"])) for symbol in valid_symbols},
    )
    turnover_pct = _percentiles(
        valid_symbols,
        {symbol: float(rows[symbol]["turnover"]) for symbol in valid_symbols},
    )
    ratio_pct = _percentiles(
        valid_symbols,
        {symbol: float(rows[symbol]["amount_ratio"]) for symbol in valid_symbols},
    )
    move_pct = _percentiles(
        valid_symbols,
        {symbol: float(rows[symbol]["move5"]) for symbol in valid_symbols},
    )
    recent_pct = _percentiles(
        valid_symbols,
        {symbol: float(rows[symbol]["recent"]) for symbol in valid_symbols},
    )
    heat_scores = {
        symbol: (
            0.35 * amount_pct[symbol]
            + 0.25 * turnover_pct[symbol]
            + 0.20 * ratio_pct[symbol]
            + 0.10 * move_pct[symbol]
            + 0.10 * recent_pct[symbol]
        )
        for symbol in valid_symbols
    }
    ranked = sorted(valid_symbols, key=lambda symbol: heat_scores[symbol], reverse=True)
    heat_ranks = {symbol: index for index, symbol in enumerate(ranked, 1)}

    output: dict[str, ActivityOverlay] = {}
    for symbol, row in rows.items():
        annual = int(row["annual"])
        recent = int(row["recent"])
        history_days = int(row["history_days"])
        rank = int(heat_ranks[symbol])
        annual_ok = annual >= ACTIVITY_ANNUAL_LIMIT_UPS
        recent_ok = recent >= ACTIVITY_RECENT_LIMIT_UPS
        heat_ok = rank <= ACTIVITY_HEAT_TOP_N
        # The validated production candidate deliberately does not use the
        # synthetic heat rank as a historical truth.  A stock is persistently
        # active only when both the annual and recent limit-up conditions hold.
        matched = sum((annual_ok, recent_ok))
        hot = annual_ok and recent_ok
        multiplier = ACTIVITY_HOT_MULTIPLIER if hot else ACTIVITY_BASE_MULTIPLIER
        output[symbol] = ActivityOverlay(
            symbol=symbol,
            as_of=reference_date.isoformat(),
            annual_limit_ups=annual,
            recent_limit_ups=recent,
            heat_rank=rank,
            history_days=history_days,
            annual_history_complete=history_days >= ACTIVITY_ANNUAL_WINDOW,
            matched_conditions=matched,
            hot=hot,
            sizing_multiplier=multiplier,
            volume_surge=bool(row["volume_surge"]),
            volume_surge_max_ratio=round(float(row["volume_surge_max_ratio"]), 4),
            volume_surge_days=int(row["volume_surge_days"]),
            volume_baseline_days=VOLUME_SURGE_BASELINE_DAYS,
            volume_recent_days=VOLUME_SURGE_RECENT_DAYS,
            volume_surge_threshold=VOLUME_SURGE_MULTIPLE,
            volume_sizing_multiplier=(
                VOLUME_SURGE_SIZING_MULTIPLIER if bool(row["volume_surge"]) else 1.0
            ),
            label=(
                f"持续活跃（{matched}/2）"
                if hot
                else f"普通信号（{matched}/2）"
            ),
        )
    return output


def needs_extended_annual_history(overlay: ActivityOverlay) -> bool:
    """Whether older bars could still change this symbol from base to hot."""

    if overlay.hot or overlay.annual_history_complete:
        return False
    return bool(
        overlay.recent_limit_ups >= ACTIVITY_RECENT_LIMIT_UPS
        and overlay.annual_limit_ups < ACTIVITY_ANNUAL_LIMIT_UPS
    )


def compute_peer_strength(
    fetches: Mapping[str, FetchResult],
    candidate_symbols: Sequence[str],
    *,
    as_of: date | datetime | None = None,
) -> dict[str, PeerStrength]:
    """Confirm activity with a point-in-time co-moving industry/theme proxy.

    For an order generated after T closes, only bars through T are used.  Each
    candidate's up to ``ACTIVITY_PEER_COUNT`` (30) most-correlated peers over the
    preceding ``ACTIVITY_PEER_LOOKBACK`` (60) returns (requiring at least
    ``ACTIVITY_PEER_MIN_OVERLAP`` = 40 overlapping trading days and at least
    ``ACTIVITY_PEER_CONFIRM_MIN`` = 10 valid peers) are treated as its
    contemporaneous industry/theme group.  This is the same leakage-safe proxy
    validated by the research backtest; it is not presented as an official
    industry classification.
    """

    cutoff = _to_cn_naive(as_of).date() if isinstance(as_of, datetime) else as_of
    reference_date = cutoff
    if reference_date is None:
        reference_date = _dominant_latest_closed_date(fetches)

    rows: dict[str, dict[str, object]] = {}
    for symbol, fetched in fetches.items():
        ordered = sorted(
            (
                bar
                for bar in fetched.bars
                if bar.closed and (cutoff is None or _to_cn_naive(bar.time).date() <= cutoff)
            ),
            key=lambda bar: _to_cn_naive(bar.time),
        )
        by_date: dict[date, Bar] = {}
        for bar in ordered:
            by_date[_to_cn_naive(bar.time).date()] = bar
        bars = tuple(by_date.values())
        if len(bars) < ACTIVITY_PEER_LOOKBACK + 1:
            continue
        if reference_date != date.min and _to_cn_naive(bars[-1].time).date() != reference_date:
            continue
        sample = bars[-(ACTIVITY_PEER_LOOKBACK + 1) :]
        returns: dict[date, float] = {}
        for previous, current in zip(sample, sample[1:]):
            prev_c = float(previous.close)
            cur_c = float(current.close)
            if math.isfinite(prev_c) and math.isfinite(cur_c) and prev_c > 0.0 and cur_c > 0.0:
                ret = cur_c / prev_c - 1.0
                if math.isfinite(ret):
                    returns[_to_cn_naive(current.time).date()] = ret
        closes = [float(bar.close) for bar in bars]
        tail21 = closes[-21:]
        if (
            len(returns) < ACTIVITY_PEER_MIN_OVERLAP
            or len(tail21) < 21
            or not all(math.isfinite(c) and c > 0.0 for c in tail21)
        ):
            continue
        ma20 = sum(tail21[1:]) / 20.0
        ret20_pct = (tail21[-1] / tail21[0] - 1.0) * 100.0
        if not (math.isfinite(ma20) and math.isfinite(ret20_pct)):
            continue
        rows[str(symbol)] = {
            "returns": returns,
            "return20_pct": ret20_pct,
            "above_ma20": tail21[-1] >= ma20,
        }

    output: dict[str, PeerStrength] = {}
    for symbol in dict.fromkeys(str(item) for item in candidate_symbols):
        candidate = rows.get(symbol)
        correlations: list[tuple[float, str]] = []
        if candidate is not None:
            candidate_returns = candidate["returns"]
            for peer_symbol, peer in rows.items():
                if peer_symbol == symbol:
                    continue
                peer_returns = peer["returns"]
                common = sorted(set(candidate_returns) & set(peer_returns))  # type: ignore[arg-type]
                if len(common) < ACTIVITY_PEER_MIN_OVERLAP:
                    continue
                correlation = _correlation(
                    [candidate_returns[current] for current in common],  # type: ignore[index]
                    [peer_returns[current] for current in common],  # type: ignore[index]
                )
                if math.isfinite(correlation) and correlation >= ACTIVITY_PEER_MIN_CORRELATION:
                    correlations.append((correlation, peer_symbol))
        correlations.sort(reverse=True)
        peers = [rows[item] for _correlation_value, item in correlations[:ACTIVITY_PEER_COUNT]]
        peer_returns20 = [float(item["return20_pct"]) for item in peers]
        raw_median20 = _median(peer_returns20)
        median20 = raw_median20 if math.isfinite(raw_median20) else 0.0
        breadth = (
            sum(bool(item["above_ma20"]) for item in peers) / len(peers)
            if peers
            else 0.0
        )
        confirmed = bool(
            len(peers) >= ACTIVITY_PEER_CONFIRM_MIN
            and math.isfinite(raw_median20)
            and median20 >= ACTIVITY_PEER_MIN_MEDIAN_RETURN20_PCT
            and breadth >= ACTIVITY_PEER_MIN_BREADTH
        )
        output[symbol] = PeerStrength(
            symbol=symbol,
            as_of=reference_date.isoformat(),
            peer_count=len(peers),
            median_return20_pct=round(median20, 4),
            breadth_above_ma20=round(breadth, 4),
            confirmed=confirmed,
        )
    return output


def _is_limit_up(symbol: str, previous: float, current: float, observed: date) -> bool:
    prev_val = float(previous)
    cur_val = float(current)
    if not (math.isfinite(prev_val) and math.isfinite(cur_val)) or prev_val <= 0 or cur_val <= 0:
        return False
    if is_bse_symbol(symbol):
        lower, upper = (0.295, 0.32)
    elif is_star_market_symbol(symbol) or (
        is_chinext_symbol(symbol) and observed >= date(2020, 8, 24)
    ):
        lower, upper = (0.195, 0.22)
    else:
        lower, upper = (0.095, 0.12)
    change = cur_val / prev_val - 1.0
    return math.isfinite(change) and lower <= change <= upper


def _percentiles(symbols: Sequence[str], values: Mapping[str, float]) -> dict[str, float]:
    if len(symbols) <= 1:
        return {symbol: 0.0 for symbol in symbols}
    def _safe_val(symbol: str) -> float:
        raw = float(values.get(symbol, 0.0))
        return raw if math.isfinite(raw) else 0.0
    ordered = sorted(symbols, key=_safe_val)
    denominator = float(len(ordered) - 1)
    return {symbol: index / denominator for index, symbol in enumerate(ordered)}


def _correlation(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or len(left) < 2:
        return math.nan
    left_mean = sum(float(item) for item in left) / len(left)
    right_mean = sum(float(item) for item in right) / len(right)
    numerator = sum(
        (float(a) - left_mean) * (float(b) - right_mean)
        for a, b in zip(left, right)
    )
    left_scale = math.sqrt(sum((float(item) - left_mean) ** 2 for item in left))
    right_scale = math.sqrt(sum((float(item) - right_mean) ** 2 for item in right))
    denominator = left_scale * right_scale
    return numerator / denominator if denominator > 0 else math.nan


def _median(values: Sequence[float]) -> float:
    ordered = sorted(float(item) for item in values if math.isfinite(float(item)))
    if not ordered:
        return math.nan
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2.0
