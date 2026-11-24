from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Iterable, Mapping, Sequence

from .data import FetchResult
from .models import Bar
from .universe import EquitySnapshot


STRICT_CASH_GATE_PROFILE = "strict_single_cash_gate_405"
CASH = "cash"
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
    cash_confirmation_days: int = 5
    fast_exhaustion_return20_min_pct: float = 9.0
    fast_exhaustion_breadth_min: float = 0.65
    fast_exhaustion_small_edge_max_pct: float = -5.0
    fast_exhaustion_confirmation_days: int = 2
    fast_fade_return20_min_pct: float = 4.0
    fast_fade_breadth_max: float = 0.50
    fast_fade_small_edge_max_pct: float = -4.0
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

    cutoff = as_of.date() if isinstance(as_of, datetime) else as_of
    snapshot_map = {item.symbol: item for item in snapshots}
    rows: list[dict[str, Any]] = []
    for symbol, fetched in fetches.items():
        all_bars = tuple(
            sorted((bar for bar in fetched.bars if bar.closed), key=lambda bar: bar.time)
        )
        bars = tuple(
            bar
            for bar in all_bars
            if cutoff is None or bar.time.date() <= cutoff
        )
        latest_reference_close = (
            float(all_bars[-1].close) if all_bars else 0.0
        )
        snapshot = snapshot_map.get(symbol)
        if snapshot is None or len(bars) < 60:
            continue
        latest = bars[-1]
        closes = [float(bar.close) for bar in bars]
        if min(closes[-60:]) <= 0:
            continue
        current_cap = float(snapshot.market_cap or snapshot.float_market_cap)
        historical_cap = current_cap
        if cutoff is not None and latest_reference_close > 0:
            # The live universe exposes current capitalisation, not a daily
            # point-in-time series.  Scaling it by the historical/current price
            # ratio reconstructs the short replay without treating today's rank
            # as if it had been identical on every prior date.
            historical_cap *= closes[-1] / latest_reference_close
        rows.append(
            {
                "symbol": symbol,
                "close": closes[-1],
                "ma20": sum(closes[-20:]) / 20,
                "high60": max(closes[-60:]),
                "return20": closes[-1] / closes[-21] - 1.0,
                "cap": historical_cap,
                "amount": float(latest.amount or snapshot.amount),
                "closes": closes,
            }
        )
    if len(rows) < 300:
        return CrossSectionMetrics(available=False, sample_size=len(rows))

    caps = sorted((row for row in rows if row["cap"] > 0), key=lambda row: row["cap"])
    if len(caps) < 300:
        return CrossSectionMetrics(available=False, sample_size=len(caps))
    top100_symbols = {row["symbol"] for row in caps[-100:]}
    new_highs = [row for row in caps if row["close"] >= row["high60"] * 0.995]
    new_high_fraction = len(new_highs) / len(caps)
    new_high_cap = sum(row["cap"] for row in new_highs)
    large_high_cap = sum(row["cap"] for row in new_highs if row["symbol"] in top100_symbols)
    large_share = large_high_cap / new_high_cap if new_high_cap > 0 else 0.0
    breadth = sum(row["close"] > row["ma20"] for row in caps) / len(caps)
    main_rows = [
        row
        for row in caps
        if str(row["symbol"]).startswith(("000", "001", "002", "003", "600", "601", "603", "605"))
    ]
    main_breadth = (
        sum(row["close"] > row["ma20"] for row in main_rows) / len(main_rows)
        if main_rows
        else math.nan
    )
    total_amount = sum(max(0.0, row["amount"]) for row in caps)
    top10_amount = sum(sorted((max(0.0, row["amount"]) for row in caps), reverse=True)[:10])
    amount_share = top10_amount / total_amount if total_amount > 0 else 0.0

    top300 = caps[-300:]
    dispersion = _std([row["return20"] for row in top300])
    historical_dispersion: list[float] = []
    common_depth = min(min(len(row["closes"]) for row in top300), 270)
    for lag in range(common_depth - 21, -1, -1):
        values = []
        for row in top300:
            closes = row["closes"]
            end = len(closes) - 1 - lag
            start = end - 20
            if start >= 0 and closes[start] > 0:
                values.append(closes[end] / closes[start] - 1.0)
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


def select_portfolio_symbols(
    strategy: str,
    snapshots: Sequence[EquitySnapshot],
    fetches: Mapping[str, FetchResult],
) -> list[str]:
    """Return the frozen portfolio-level weekly target list for live paper orders."""

    records: list[dict[str, float | str]] = []
    for snapshot in snapshots:
        fetched = fetches.get(snapshot.symbol)
        if fetched is None:
            continue
        bars = tuple(sorted((bar for bar in fetched.bars if bar.closed), key=lambda bar: bar.time))
        if len(bars) < 21:
            continue
        closes = [float(bar.close) for bar in bars]
        amounts = [float(bar.amount) for bar in bars[-20:]]
        if closes[-6] <= 0 or closes[-21] <= 0:
            continue
        records.append(
            {
                "symbol": snapshot.symbol,
                "price": closes[-1],
                "cap": float(snapshot.float_market_cap or snapshot.market_cap),
                "amount": float(bars[-1].amount or snapshot.amount),
                "amount20": sum(amounts) / len(amounts),
                "return1": closes[-1] / closes[-2] - 1.0,
                "return5": closes[-1] / closes[-6] - 1.0,
                "return20": closes[-1] / closes[-21] - 1.0,
            }
        )
    if strategy == SMALL_REVERSAL:
        valid = [
            row
            for row in records
            if 2.0 <= float(row["price"]) <= 100.0
            and float(row["cap"]) > 0
            and float(row["amount20"]) >= 30_000_000
            and float(row["return5"]) < 0
            and abs(float(row["return1"])) < 0.095
        ]
        if len(valid) < 20:
            return []
        threshold = sorted(float(row["cap"]) for row in valid)[max(0, int(len(valid) * 0.10) - 1)]
        small = [row for row in valid if float(row["cap"]) <= threshold]
        small.sort(key=lambda row: float(row["return5"]))
        return [str(row["symbol"]) for row in small[:20]]
    if strategy == CROWDING:
        valid = [
            row
            for row in records
            if float(row["amount"]) >= 50_000_000 and float(row["return20"]) > -1.0
        ]
        liquid = sorted(valid, key=lambda row: float(row["amount"]), reverse=True)[:100]
        liquid.sort(key=lambda row: float(row["return20"]), reverse=True)
        return [str(row["symbol"]) for row in liquid[:8]]
    return []


class StrictSingleCashGateRouter:
    """Stateful live form of the frozen hierarchical single-strategy router."""

    def __init__(self, state: Mapping[str, Any] | None = None) -> None:
        self.state = dict(state or {})

    def evaluate(
        self,
        a500_bars: Iterable[Bar],
        slow_state: Mapping[str, Any],
        cross: CrossSectionMetrics,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        bars = tuple(sorted((bar for bar in a500_bars if bar.closed), key=lambda bar: bar.time))
        if len(bars) < 250 or not cross.available:
            return self._forced(CASH, "数据预热不足，保持现金", available=False)
        evaluation_date = bars[-1].time.date().isoformat()
        same_date = self.state.get("last_evaluation_date") == evaluation_date
        if same_date and not force and isinstance(
            self.state.get("last_result"), dict
        ):
            return dict(self.state["last_result"])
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
                return dict(self.state["last_result"])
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
        closes = [float(bar.close) for bar in bars]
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
        small = self._confirmed(
            "small", cross.small_edge_pct >= 0.0, FROZEN_PARAMETERS.small_confirmation_days
        )
        internal = str(slow_state.get("state") or "unknown")
        if internal == "systemic_bear":
            return self._forced(CASH, "慢速系统性熊市", metrics=self._metrics(close, ma250, ret20, cross))
        if internal == "transition":
            return self._forced(CASH, "隐藏过渡：现金", metrics=self._metrics(close, ma250, ret20, cross))

        range_market = bool(
            not bull_raw
            and abs(ret20) <= 8.0
            and abs((close / ma20 - 1) * 100) <= 6.0
            and abs((ma20 / ma60 - 1) * 100) <= 8.0
            and abs((ma20 / ma20_old - 1) * 100) <= 4.0
        )
        weak = bool(slow_state.get("entry_ma_blocked"))
        accel = ret20 >= 6.0 and cross.breadth_above_ma20 >= 0.50

        if bull:
            desired, reason = CROWDING, "强牛默认：抱团龙头动量"
            if crowd:
                desired, reason = RANGE, "强牛/crowd信号：横盘轮动"
            elif small:
                desired, reason = TREND, "强牛/small信号：趋势回调"
            elif accel:
                desired, reason = FAST, "强牛/accel信号：快速突破"
            side = False
        else:
            desired, reason = TREND, "震荡默认：趋势回调"
            if crowd:
                desired, reason = RANGE, "震荡/crowd信号：横盘轮动"
            elif small:
                desired, reason = TREND, "震荡/small信号：趋势回调"
            elif range_market:
                desired, reason = TREND, "震荡/range信号继承默认：趋势回调"
            elif weak:
                desired, reason = SMALL_REVERSAL, "震荡/weak信号：小市值反转"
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
                metrics=self._metrics(close, ma250, ret20, cross),
            )
        base_result = self._switch_confirmed(
            desired,
            reason,
            metrics=self._metrics(close, ma250, ret20, cross),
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
            base_route == TREND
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
        return dict(self.state)

    def _confirmed(self, key: str, raw: bool, days: int) -> bool:
        latched = bool(self.state.get(f"{key}_latched", False))
        pending_value = self.state.get(f"{key}_pending")
        pending_days = int(self.state.get(f"{key}_pending_days", 0))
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
            days = int(self.state.get("route_pending_days", 0)) + 1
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
            "pending_days": int(self.state.get("route_pending_days", 0)),
            "parameters": asdict(FROZEN_PARAMETERS),
            "metrics": metrics,
        }
        self.state["last_result"] = result
        return result

    @staticmethod
    def _metrics(close: float, ma250: float, ret20: float, cross: CrossSectionMetrics) -> dict[str, Any]:
        return {
            "a500_close": round(close, 4),
            "a500_ma250": round(ma250, 4),
            "a500_ma250_gap_pct": round((close / ma250 - 1) * 100, 3),
            "a500_return20_pct": round(ret20, 3),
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
