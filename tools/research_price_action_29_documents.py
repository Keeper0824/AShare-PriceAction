from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RESTORE = ROOT / "cache" / "backtest_restore_tmp"
for item in (ROOT, ROOT / "tools", RESTORE):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from audit_dynamic_router_transaction_replay import _prepared_events  # noqa: E402
from backtest_dynamic_strategy_router_2018_2026 import _build_state_timeline  # noqa: E402
from backtest_total_trend_exit_2018_2026 import load_inputs, run_variant  # noqa: E402
from optimize_activity_position_tilts import (  # noqa: E402
    ActivityFeatures,
    finalized_weights,
    metrics,
)
from optimize_recent_full_board_overlay import FINAL_RULE, INITIAL_CASH  # noqa: E402
from research_return_expansion_all_directions import PeerStrengthFeatures  # noqa: E402
from research_volume_surge_selection_overlay import (  # noqa: E402
    VolumeSpec,
    VolumeSurgeFeatures,
)
from validate_joint_return_expansion import WINNER, build_callback  # noqa: E402


OUTPUT = ROOT / "reports" / "price_action_29_documents_research.json"
REPORT = ROOT / "docs" / "价格行为29文档量化迁移与回测_2026-08-23.md"
STRESS_OUTPUT = ROOT / "reports" / "price_action_priority_stress.json"
MOMENTUM_STRESS_OUTPUT = ROOT / "reports" / "price_action_momentum_priority_stress.json"
VOLUME_ENTRY_SPEC = VolumeSpec(20, 7, 1.75, 1, "inclusive")
VOLUME_ENTRY_TARGETS = {"trend", "small"}
CURRENT_RULE = replace(
    FINAL_RULE,
    name="current_956_volume_stagnation_small",
    volume_stagnation_ratio=1.5,
    volume_stagnation_baseline_days=30,
    volume_stagnation_min_return_pct=-2.0,
    volume_stagnation_max_return_pct=1.5,
    volume_stagnation_min_high_return_pct=1.0,
    volume_stagnation_max_close_location=0.65,
    volume_stagnation_min_gain_pct=8.0,
    volume_stagnation_confirmation_days=1,
    volume_stagnation_sell_fraction=1.0,
    volume_stagnation_strategies=("small",),
)


@dataclass(frozen=True)
class OverlayCase:
    name: str
    description: str
    rule: str
    priority: bool = False
    priority_strategies: tuple[str, ...] = ()
    size_tilt: float = 1.0


@dataclass(frozen=True)
class PureTrendSpec:
    name: str
    description: str
    require_hhhl: bool
    require_trigger_bar: bool
    require_volume: bool
    exit_ma: int
    exit_confirm_days: int
    daily_top_n: int = 8


OVERLAY_CASES = (
    OverlayCase("baseline", "当前956.68%生产口径", "baseline"),
    OverlayCase(
        "trend_ail_context",
        "趋势回调只在Always-In多头且非铁丝网时入场",
        "trend_ail_context",
    ),
    OverlayCase(
        "trend_bar_followthrough",
        "趋势回调增加趋势棒或跟随确认，并排除高潮/最终旗形",
        "trend_bar_followthrough",
    ),
    OverlayCase(
        "trend_h2_second_entry",
        "趋势回调只接受H2式两腿回撤后的第二次向上触发",
        "trend_h2_second_entry",
    ),
    OverlayCase(
        "trend_terminal_guard",
        "趋势回调仅增加高潮、最终旗形和铁丝网禁入",
        "trend_terminal_guard",
    ),
    OverlayCase(
        "fast_breakout_retest",
        "快速突破必须先突破、再回踩测试成功",
        "fast_breakout_retest",
    ),
    OverlayCase(
        "range_boundary_h2",
        "横盘轮动只接受区间下部的H2式第二次触发",
        "range_boundary_h2",
    ),
    OverlayCase(
        "momentum_context_guard",
        "趋势/快速/抱团统一排除铁丝网、高潮和最终旗形",
        "momentum_context_guard",
    ),
    OverlayCase(
        "brooks_combined",
        "趋势用Always-In与确认棒，快速用突破回踩，横盘用边界H2",
        "brooks_combined",
    ),
    OverlayCase(
        "price_action_priority",
        "不硬过滤，只让结构质量影响同日候选顺序",
        "baseline",
        priority=True,
    ),
    OverlayCase(
        "price_action_priority_trend",
        "价格行为只重排趋势回调的同日候选",
        "baseline",
        priority=True,
        priority_strategies=("trend",),
    ),
    OverlayCase(
        "price_action_priority_fast",
        "价格行为只重排快速突破的同日候选",
        "baseline",
        priority=True,
        priority_strategies=("fast",),
    ),
    OverlayCase(
        "price_action_priority_range",
        "价格行为只重排横盘轮动的同日候选",
        "baseline",
        priority=True,
        priority_strategies=("range",),
    ),
    OverlayCase(
        "price_action_priority_small",
        "价格行为只重排小市值反转的同日候选",
        "baseline",
        priority=True,
        priority_strategies=("small",),
    ),
    OverlayCase(
        "price_action_priority_crowd",
        "价格行为只重排抱团龙头的同日候选",
        "baseline",
        priority=True,
        priority_strategies=("crowd",),
    ),
    OverlayCase(
        "price_action_priority_momentum",
        "价格行为只重排趋势回调、快速突破和抱团龙头",
        "baseline",
        priority=True,
        priority_strategies=("trend", "fast", "crowd"),
    ),
    OverlayCase(
        "price_action_size_110",
        "不硬过滤，高结构质量信号的原份额再乘1.10",
        "baseline",
        size_tilt=1.10,
    ),
)


PURE_TREND_SPECS = (
    PureTrendSpec(
        "pure_ail_channel_ma20",
        "取消EMA回踩条件；只看Always-In、通道方向和结构趋势，双收盘跌破MA20退出",
        True,
        False,
        False,
        20,
        2,
    ),
    PureTrendSpec(
        "pure_ail_trigger_ma20",
        "取消EMA回踩条件；Always-In后仍要求趋势棒或跟随棒触发",
        True,
        True,
        False,
        20,
        2,
    ),
    PureTrendSpec(
        "pure_ail_trigger_volume_ma20",
        "在纯价格趋势触发上增加至少1.20倍量确认",
        True,
        True,
        True,
        20,
        2,
    ),
    PureTrendSpec(
        "pure_ail_trigger_ma10",
        "同纯趋势确认，但用单收盘跌破MA10更快退出",
        True,
        True,
        False,
        10,
        1,
    ),
    PureTrendSpec(
        "pure_ail_loose_ma20",
        "只要求Always-In和确认棒，不强制完整HH/HL通道",
        False,
        True,
        False,
        20,
        2,
    ),
)


def _ema(values: np.ndarray, period: int) -> float:
    sample = np.asarray(values, dtype=float)
    sample = sample[np.isfinite(sample) & (sample > 0)]
    if sample.size == 0:
        return math.nan
    alpha = 2.0 / (period + 1.0)
    output = float(sample[0])
    for value in sample[1:]:
        output = alpha * float(value) + (1.0 - alpha) * output
    return output


def _safe(values: np.ndarray) -> np.ndarray:
    output = np.asarray(values, dtype=float)
    return np.where(np.isfinite(output) & (output > 0), output, np.nan)


def _finite_mean(values: np.ndarray, axis: int = 0) -> np.ndarray:
    with np.errstate(all="ignore"):
        return np.nanmean(_safe(values), axis=axis)


class PriceActionFeatures:
    """Daily-bar translation of the reusable rules in the 29 documents.

    Every value requested for execution date T reads only T-1 and earlier.
    The class deliberately avoids visually fitted trend lines; it uses stable
    proxies that can be replayed on every symbol and date.
    """

    def __init__(self, market: Any) -> None:
        self.market = market
        self.cache: dict[tuple[date, str], dict[str, Any]] = {}

    def values(self, trading_date: date, symbol: str) -> dict[str, Any]:
        key = (trading_date, symbol)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        column = self.market.symbol_index.get(symbol)
        market_row = self.market.date_index.get(trading_date)
        if column is None or market_row is None or market_row < 66:
            result = {"available": False, "score": -999.0}
            self.cache[key] = result
            return result
        row = market_row - 1
        close = _safe(self.market.close[max(0, row - 129) : row + 1, column])
        open_ = _safe(self.market.open[max(0, row - 129) : row + 1, column])
        high = _safe(self.market.high[max(0, row - 129) : row + 1, column])
        low = _safe(self.market.low[max(0, row - 129) : row + 1, column])
        volume = _safe(self.market.volume[max(0, row - 129) : row + 1, column])
        if close.size < 66 or not np.isfinite(close[-1]):
            result = {"available": False, "score": -999.0}
            self.cache[key] = result
            return result
        current = float(close[-1])
        ema20 = _ema(close, 20)
        ema20_5 = _ema(close[:-5], 20)
        ema60 = _ema(close, 60)
        prior_close = close[-15:-1]
        current_high = high[-14:]
        current_low = low[-14:]
        true_ranges = np.maximum.reduce(
            (
                current_high - current_low,
                np.abs(current_high - prior_close),
                np.abs(current_low - prior_close),
            )
        )
        atr14 = float(np.nanmean(true_ranges))
        day_range = float(high[-1] - low[-1])
        body = abs(float(close[-1] - open_[-1]))
        body_ratio = body / day_range if day_range > 0 else 0.0
        close_location = (float(close[-1] - low[-1]) / day_range) if day_range > 0 else 0.5
        avg_body = float(np.nanmean(np.abs(close[-11:-1] - open_[-11:-1])))
        upper_wick = float(high[-1] - max(open_[-1], close[-1]))
        ret5 = (current / float(close[-6]) - 1.0) * 100.0 if close[-6] > 0 else 0.0
        ret20 = (current / float(close[-21]) - 1.0) * 100.0 if close[-21] > 0 else 0.0
        ret60 = (current / float(close[-61]) - 1.0) * 100.0 if close[-61] > 0 else 0.0
        above8 = int(np.sum(close[-8:] > ema20))
        ail = bool(
            np.isfinite(ema20)
            and np.isfinite(ema60)
            and current > ema20
            and ema20 > ema20_5
            and ema20 > ema60
            and above8 >= 6
            and ret20 > 0
        )
        recent_high = float(np.nanmax(high[-10:]))
        previous_high = float(np.nanmax(high[-20:-10]))
        recent_low = float(np.nanmin(low[-10:]))
        previous_low = float(np.nanmin(low[-20:-10]))
        hhhl = bool(recent_high > previous_high and recent_low > previous_low)
        trend_bar = bool(
            close[-1] > open_[-1]
            and body_ratio >= 0.50
            and close_location >= 0.70
            and atr14 > 0
            and 0.45 <= day_range / atr14 <= 2.0
        )
        prior_range = float(high[-2] - low[-2])
        prior_body_ratio = (
            abs(float(close[-2] - open_[-2])) / prior_range if prior_range > 0 else 0.0
        )
        followthrough = bool(
            close[-1] > high[-2]
            and close[-2] > open_[-2]
            and prior_body_ratio >= 0.45
            and close[-1] > open_[-1]
        )
        movement = np.abs(np.diff(close[-10:]))
        efficiency = (
            abs(float(close[-1] - close[-10])) / float(np.nansum(movement))
            if float(np.nansum(movement)) > 0
            else 0.0
        )
        crossings = int(
            np.sum(
                np.sign(close[-10:-1] - ema20)
                * np.sign(close[-9:] - ema20)
                < 0
            )
        )
        body_ratios = np.divide(
            np.abs(close[-10:] - open_[-10:]),
            high[-10:] - low[-10:],
            out=np.zeros(10, dtype=float),
            where=(high[-10:] - low[-10:]) > 0,
        )
        overlaps = []
        for offset in range(-9, 0):
            overlap = max(
                0.0,
                min(float(high[offset]), float(high[offset - 1]))
                - max(float(low[offset]), float(low[offset - 1])),
            )
            denominator = min(
                float(high[offset] - low[offset]),
                float(high[offset - 1] - low[offset - 1]),
            )
            overlaps.append(overlap / denominator if denominator > 0 else 0.0)
        barbwire = bool(
            efficiency < 0.22
            and crossings >= 3
            and float(np.nanmedian(body_ratios)) < 0.45
            and float(np.mean(overlaps)) >= 0.50
        )
        strong_bars = 0
        for offset in range(-6, 0):
            local_range = float(high[offset] - low[offset])
            if local_range <= 0:
                continue
            local_body = float(close[offset] - open_[offset])
            local_location = float(close[offset] - low[offset]) / local_range
            strong_bars += int(local_body > 0 and local_body / local_range >= 0.55 and local_location >= 0.70)
        extension_atr = (current - ema20) / atr14 if atr14 > 0 else 0.0
        exhaustion = bool(
            (body > 0 and upper_wick > body * 0.50)
            or (avg_body > 0 and body < avg_body * 0.30)
            or close[-1] < open_[-1]
        )
        climax = bool(
            ret5 >= 24.0
            or extension_atr >= 6.5
            or (strong_bars >= 5 and exhaustion)
        )
        high60 = float(np.nanmax(high[-60:]))
        width10 = float(np.nanmax(high[-10:]) - np.nanmin(low[-10:]))
        final_flag = bool(
            ret60 >= 20.0
            and current >= high60 * 0.95
            and atr14 > 0
            and width10 <= atr14 * 3.0
            and efficiency < 0.25
            and crossings >= 2
        )
        local_lows: list[float] = []
        for offset in range(-12, -1):
            if low[offset] <= low[offset - 1] and low[offset] < low[offset + 1]:
                local_lows.append(float(low[offset]))
        h2_like = bool(
            ail
            and len(local_lows) >= 2
            and local_lows[-1] >= local_lows[-2] * 0.95
            and close[-1] > high[-2]
            and close[-1] > open_[-1]
            and atr14 > 0
            and abs(local_lows[-1] - ema20) <= atr14 * 1.75
        )
        low20 = float(np.nanmin(low[-20:]))
        high20 = float(np.nanmax(high[-20:]))
        near_lower = bool(
            high20 > low20
            and current <= low20 + (high20 - low20) * 0.40
        )
        breakout_retest = False
        breakout_volume = 0.0
        for lag in range(1, 6):
            position = -1 - lag
            if abs(position) + 21 > close.size:
                continue
            level = float(np.nanmax(high[position - 20 : position]))
            breakout_close = float(close[position])
            if not np.isfinite(level) or breakout_close <= level:
                continue
            volume_base = float(np.nanmean(volume[position - 20 : position]))
            breakout_volume = (
                float(volume[position]) / volume_base if volume_base > 0 else 0.0
            )
            if (
                low[-1] <= level * 1.025
                and current >= level * 0.995
                and close[-1] > open_[-1]
                and breakout_volume >= 1.20
            ):
                breakout_retest = True
                break
        volume_base = float(np.nanmean(volume[-21:-1]))
        volume_ratio = float(volume[-1]) / volume_base if volume_base > 0 else 0.0
        score = (
            2.0 * int(ail)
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
        result = {
            "available": True,
            "ail": ail,
            "hhhl": hhhl,
            "trend_bar": trend_bar,
            "followthrough": followthrough,
            "barbwire": barbwire,
            "climax": climax,
            "final_flag": final_flag,
            "h2_like": h2_like,
            "near_lower": near_lower,
            "breakout_retest": breakout_retest,
            "volume_ratio": volume_ratio,
            "breakout_volume_ratio": breakout_volume,
            "atr14": atr14,
            "ema20": ema20,
            "ret5": ret5,
            "ret20": ret20,
            "score": score,
        }
        self.cache[key] = result
        return result


def _gate(case: OverlayCase, features: PriceActionFeatures) -> Callable[[str, date, str], bool] | None:
    if case.rule == "baseline":
        return None

    def allowed(strategy: str, trading_date: date, symbol: str) -> bool:
        value = features.values(trading_date, symbol)
        if not value.get("available"):
            return True
        safe = not (value["barbwire"] or value["climax"] or value["final_flag"])
        if case.rule == "trend_ail_context":
            return strategy != "trend" or bool(value["ail"] and not value["barbwire"])
        if case.rule == "trend_bar_followthrough":
            return strategy != "trend" or bool(
                value["ail"] and safe and (value["trend_bar"] or value["followthrough"])
            )
        if case.rule == "trend_h2_second_entry":
            return strategy != "trend" or bool(value["h2_like"] and safe)
        if case.rule == "trend_terminal_guard":
            return strategy != "trend" or safe
        if case.rule == "fast_breakout_retest":
            return strategy != "fast" or bool(value["breakout_retest"] and safe)
        if case.rule == "range_boundary_h2":
            return strategy != "range" or bool(value["near_lower"] and value["h2_like"] and not value["barbwire"])
        if case.rule == "momentum_context_guard":
            return strategy not in {"trend", "fast", "crowd"} or safe
        if case.rule == "brooks_combined":
            if strategy == "trend":
                return bool(value["ail"] and safe and (value["trend_bar"] or value["followthrough"] or value["h2_like"]))
            if strategy == "fast":
                return bool(value["breakout_retest"] and safe)
            if strategy == "range":
                return bool(value["near_lower"] and value["h2_like"] and not value["barbwire"])
            if strategy == "crowd":
                return safe
        return True

    return allowed


def _priority(case: OverlayCase, features: PriceActionFeatures) -> Callable[[str, date, str], float] | None:
    if not case.priority:
        return None

    def score(strategy: str, trading_date: date, symbol: str) -> float:
        if case.priority_strategies and strategy not in case.priority_strategies:
            return 0.0
        return float(features.values(trading_date, symbol).get("score", -999.0))

    return score


def _current_fraction(
    *,
    sources: dict[str, Any],
    market: Any,
    dates: tuple[date, ...],
    activity: ActivityFeatures,
    peers: PeerStrengthFeatures,
    state: Any,
    case: OverlayCase,
    features: PriceActionFeatures,
    sizing_state_lag_sessions: int = 1,
) -> Callable[[str, date, str, float], float]:
    events = _prepared_events(sources, dates)
    date_index = {current: index for index, current in enumerate(dates)}
    density: dict[tuple[date, str], int] = defaultdict(int)
    for trading_date, rows in events.items():
        for event in rows:
            if event["side"] == "BUY":
                density[(trading_date, str(event["strategy"]))] += 1
    base = build_callback(
        WINNER,
        activity=activity,
        peers=peers,
        state=state,
        date_index=date_index,
        density=density,
        hot_mode="no_heat",
        state_lag_sessions=sizing_state_lag_sessions,
    )
    volume = VolumeSurgeFeatures(market, dates)

    def fraction(strategy: str, trading_date: date, symbol: str, source_fraction: float) -> float:
        value = base(strategy, trading_date, symbol, source_fraction)
        if strategy in VOLUME_ENTRY_TARGETS:
            active, _maximum, _count, _valid = volume.values(
                VOLUME_ENTRY_SPEC, trading_date, symbol
            )
            if active:
                value *= 1.75
        if case.size_tilt > 1.0:
            score = float(features.values(trading_date, symbol).get("score", -999.0))
            if score >= 5.0:
                value *= case.size_tilt
        return min(1.0, max(0.0, value))

    return fraction


def _execute(
    *,
    case: OverlayCase,
    market: Any,
    dates: tuple[date, ...],
    sources: dict[str, Any],
    weights: np.ndarray,
    activity: ActivityFeatures,
    peers: PeerStrengthFeatures,
    state: Any,
    features: PriceActionFeatures,
    capital: float = INITIAL_CASH,
    slippage: float = 0.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    result = run_variant(
        CURRENT_RULE,
        market=market,
        dates=dates,
        source_results=sources,
        weights=weights,
        max_positions=18,
        switch_mode="strict",
        initial_cash=capital,
        adverse_slippage_bps=slippage,
        entry_gate=_gate(case, features),
        entry_priority=_priority(case, features),
        entry_fraction=_current_fraction(
            sources=sources,
            market=market,
            dates=dates,
            activity=activity,
            peers=peers,
            state=state,
            case=case,
            features=features,
        ),
        max_position_fraction=0.20,
    )
    return metrics(result, dates), result


def _main_board_mask(symbols: tuple[str, ...]) -> np.ndarray:
    return np.asarray(
        [symbol.startswith(("000", "001", "002", "003", "600", "601", "603", "605")) for symbol in symbols],
        dtype=bool,
    )


def _vector_candidates(
    market: Any,
    dates: tuple[date, ...],
) -> dict[date, list[dict[str, Any]]]:
    """Build a common point-in-time candidate tape for pure-trend variants."""

    main_board = _main_board_mask(market.symbols)
    output: dict[date, list[dict[str, Any]]] = {}
    close_all = np.asarray(market.close, dtype=float)
    open_all = np.asarray(market.open, dtype=float)
    high_all = np.asarray(market.high, dtype=float)
    low_all = np.asarray(market.low, dtype=float)
    volume_all = np.asarray(market.volume, dtype=float)
    amount_all = np.asarray(market.amount, dtype=float)
    for number, trading_date in enumerate(dates, 1):
        trade_row = market.date_index[trading_date]
        row = trade_row - 1
        if row < 66:
            continue
        close = _safe(close_all[row - 65 : row + 1])
        open_ = _safe(open_all[row - 10 : row + 1])
        high = _safe(high_all[row - 65 : row + 1])
        low = _safe(low_all[row - 65 : row + 1])
        volume = _safe(volume_all[row - 25 : row + 1])
        amount = _safe(amount_all[row - 19 : row + 1])
        now = close[-1]
        ma20 = _finite_mean(close[-20:])
        ma20_5 = _finite_mean(close[-25:-5])
        ma60 = _finite_mean(close[-60:])
        above8 = np.sum(close[-8:] > ma20, axis=0)
        ret5 = np.divide(now, close[-6], out=np.full_like(now, np.nan), where=close[-6] > 0) - 1.0
        ret20 = np.divide(now, close[-21], out=np.full_like(now, np.nan), where=close[-21] > 0) - 1.0
        ret60 = np.divide(now, close[-61], out=np.full_like(now, np.nan), where=close[-61] > 0) - 1.0
        recent_high = np.nanmax(high[-10:], axis=0)
        previous_high = np.nanmax(high[-20:-10], axis=0)
        recent_low = np.nanmin(low[-10:], axis=0)
        previous_low = np.nanmin(low[-20:-10], axis=0)
        hhhl = (recent_high > previous_high) & (recent_low > previous_low)
        day_range = high[-1] - low[-1]
        body = np.abs(now - open_[-1])
        body_ratio = np.divide(body, day_range, out=np.zeros_like(body), where=day_range > 0)
        close_location = np.divide(now - low[-1], day_range, out=np.zeros_like(now), where=day_range > 0)
        prior_range = high[-2] - low[-2]
        prior_body_ratio = np.divide(
            np.abs(close[-2] - open_[-2]),
            prior_range,
            out=np.zeros_like(now),
            where=prior_range > 0,
        )
        trend_bar = (now > open_[-1]) & (body_ratio >= 0.50) & (close_location >= 0.70)
        followthrough = (
            (now > high[-2])
            & (close[-2] > open_[-2])
            & (prior_body_ratio >= 0.45)
            & (now > open_[-1])
        )
        previous_close = close[-15:-1]
        atr = np.nanmean(
            np.maximum.reduce(
                (
                    high[-14:] - low[-14:],
                    np.abs(high[-14:] - previous_close),
                    np.abs(low[-14:] - previous_close),
                )
            ),
            axis=0,
        )
        extension = np.divide(now - ma20, atr, out=np.zeros_like(now), where=atr > 0)
        movement = np.nansum(np.abs(np.diff(close[-10:], axis=0)), axis=0)
        efficiency = np.divide(
            np.abs(now - close[-10]),
            movement,
            out=np.zeros_like(now),
            where=movement > 0,
        )
        crossings = np.sum(
            np.sign(close[-10:-1] - ma20) * np.sign(close[-9:] - ma20) < 0,
            axis=0,
        )
        body_ratios = np.divide(
            np.abs(close[-10:] - _safe(open_all[row - 9 : row + 1])),
            high[-10:] - low[-10:],
            out=np.zeros_like(close[-10:]),
            where=(high[-10:] - low[-10:]) > 0,
        )
        barbwire = (efficiency < 0.22) & (crossings >= 3) & (np.nanmedian(body_ratios, axis=0) < 0.45)
        strong = np.zeros(now.shape, dtype=int)
        for offset in range(-6, 0):
            local_range = high[offset] - low[offset]
            local_body = close[offset] - _safe(open_all[row + 1 + offset])
            local_location = np.divide(
                close[offset] - low[offset],
                local_range,
                out=np.zeros_like(now),
                where=local_range > 0,
            )
            local_ratio = np.divide(local_body, local_range, out=np.zeros_like(now), where=local_range > 0)
            strong += ((local_ratio >= 0.55) & (local_location >= 0.70)).astype(int)
        avg_body = np.nanmean(np.abs(close[-11:-1] - _safe(open_all[row - 10 : row])), axis=0)
        upper_wick = high[-1] - np.maximum(open_[-1], now)
        exhaustion = ((upper_wick > body * 0.50) | (body < avg_body * 0.30) | (now < open_[-1]))
        climax = (ret5 >= 0.24) | (extension >= 6.5) | ((strong >= 5) & exhaustion)
        width10 = np.nanmax(high[-10:], axis=0) - np.nanmin(low[-10:], axis=0)
        high60 = np.nanmax(high[-60:], axis=0)
        final_flag = (
            (ret60 >= 0.20)
            & (now >= high60 * 0.95)
            & (width10 <= atr * 3.0)
            & (efficiency < 0.25)
            & (crossings >= 2)
        )
        volume_base = np.nanmean(volume[-21:-1], axis=0)
        volume_ratio = np.divide(volume[-1], volume_base, out=np.zeros_like(now), where=volume_base > 0)
        amount20 = np.nanmean(amount, axis=0)
        ail = (
            (now > ma20)
            & (ma20 > ma20_5)
            & (ma20 > ma60)
            & (above8 >= 6)
            & (ret20 > 0)
        )
        swing_low = np.nanmin(low[-5:], axis=0) * 0.995
        trigger = high[-1] * 1.001
        risk = trigger - swing_low
        risk_pct = np.divide(risk, trigger, out=np.full_like(risk, np.nan), where=trigger > 0)
        valid = (
            main_board
            & np.isfinite(now)
            & (now >= 2.0)
            & (now <= 100.0)
            & (amount20 >= 30_000_000)
            & ail
            & (~barbwire)
            & (~climax)
            & (~final_flag)
            & np.isfinite(risk_pct)
            & (risk_pct >= 0.02)
            & (risk_pct <= 0.12)
            & (risk <= atr * 2.5)
        )
        score = (
            2.5 * hhhl.astype(float)
            + 1.2 * trend_bar.astype(float)
            + 1.4 * followthrough.astype(float)
            + np.clip(ret20 / 0.10, 0.0, 2.0)
            + np.clip(ret60 / 0.30, 0.0, 2.0)
            + np.clip(volume_ratio - 1.0, 0.0, 1.5) * 0.5
            + np.clip(np.log10(np.maximum(amount20, 1.0)) - 7.5, 0.0, 2.0) * 0.25
        )
        indices = np.flatnonzero(valid)
        if indices.size:
            order = indices[np.argsort(score[indices])[::-1][:80]]
            rows: list[dict[str, Any]] = []
            signal_date = market.dates[row]
            for column in order:
                rows.append(
                    {
                        "symbol": market.symbols[column],
                        "name": market.names[column],
                        "signal_date": signal_date,
                        "trade_date": trading_date,
                        "trigger": float(trigger[column]),
                        "stop": float(swing_low[column]),
                        "target1": float(trigger[column] + 2.5 * risk[column]),
                        "target2": float(trigger[column] + 4.0 * risk[column]),
                        "atr14": float(atr[column]),
                        "score": float(score[column]),
                        "hhhl": bool(hhhl[column]),
                        "trigger_bar": bool(trend_bar[column] or followthrough[column]),
                        "volume_ratio": float(volume_ratio[column]),
                    }
                )
            output[trading_date] = rows
        if number % 400 == 0 or number == len(dates):
            print(f"纯趋势候选预计算 {number}/{len(dates)}", flush=True)
    return output


def _ma_at(market: Any, row: int, column: int, period: int) -> float:
    start = max(0, row - period + 1)
    values = _safe(market.close[start : row + 1, column])
    return float(np.nanmean(values)) if values.size else math.nan


def _build_pure_trend_source(
    market: Any,
    dates: tuple[date, ...],
    candidates: dict[date, list[dict[str, Any]]],
    spec: PureTrendSpec,
) -> dict[str, Any]:
    positions: dict[str, dict[str, Any]] = {}
    exit_streak: dict[str, int] = defaultdict(int)
    pending_exit: set[str] = set()
    transactions: list[dict[str, Any]] = []
    predictions: list[dict[str, Any]] = []
    for trading_date in dates:
        row = market.date_index[trading_date]
        sold_today: set[str] = set()
        for symbol in list(pending_exit):
            position = positions.get(symbol)
            column = market.symbol_index.get(symbol)
            if position is None or column is None or position["entry_date"] >= trading_date:
                pending_exit.discard(symbol)
                continue
            day_open = float(market.open[row, column])
            if not np.isfinite(day_open) or day_open <= 0:
                continue
            transactions.append(
                {
                    "date": trading_date.isoformat(),
                    "symbol": symbol,
                    "name": position["name"],
                    "side": "SELL",
                    "quantity": position["quantity"],
                    "price": day_open * 0.9995,
                    "reason": f"前日收盘连续跌破MA{spec.exit_ma}",
                }
            )
            positions.pop(symbol, None)
            exit_streak.pop(symbol, None)
            pending_exit.discard(symbol)
            sold_today.add(symbol)
        for symbol, position in list(positions.items()):
            if position["entry_date"] >= trading_date:
                continue
            column = market.symbol_index.get(symbol)
            if column is None:
                continue
            day_open = float(market.open[row, column])
            day_low = float(market.low[row, column])
            stop = float(position["stop"])
            if not all(np.isfinite(value) for value in (day_open, day_low, stop)) or day_low > stop:
                continue
            price = day_open if day_open <= stop else stop
            transactions.append(
                {
                    "date": trading_date.isoformat(),
                    "symbol": symbol,
                    "name": position["name"],
                    "side": "SELL",
                    "quantity": position["quantity"],
                    "price": price * 0.9995,
                    "reason": "纯趋势结构止损",
                }
            )
            positions.pop(symbol, None)
            exit_streak.pop(symbol, None)
            pending_exit.discard(symbol)
            sold_today.add(symbol)
        signals: list[dict[str, Any]] = []
        eligible = []
        for item in candidates.get(trading_date, ()): 
            if spec.require_hhhl and not item["hhhl"]:
                continue
            if spec.require_trigger_bar and not item["trigger_bar"]:
                continue
            if spec.require_volume and item["volume_ratio"] < 1.20:
                continue
            eligible.append(item)
        for item in eligible[: spec.daily_top_n]:
            if len(positions) >= 18:
                break
            symbol = str(item["symbol"])
            if symbol in positions or symbol in sold_today:
                continue
            column = market.symbol_index.get(symbol)
            if column is None:
                continue
            day_open = float(market.open[row, column])
            day_high = float(market.high[row, column])
            trigger = float(item["trigger"])
            if (
                not all(np.isfinite(value) for value in (day_open, day_high, trigger))
                or day_high < trigger
                or day_open > trigger * 1.02
            ):
                continue
            fill = max(day_open, trigger) * 1.0005
            quantity = int(20_000.0 / fill / 100) * 100
            if quantity < 100:
                continue
            transactions.append(
                {
                    "date": trading_date.isoformat(),
                    "symbol": symbol,
                    "name": item["name"],
                    "side": "BUY",
                    "quantity": quantity,
                    "price": fill,
                    "reason": spec.description,
                }
            )
            positions[symbol] = {
                "name": item["name"],
                "quantity": quantity,
                "entry_date": trading_date,
                "stop": item["stop"],
            }
            signals.append(
                {
                    "symbol": symbol,
                    "name": item["name"],
                    "signal_date": item["signal_date"].isoformat(),
                    "trade_date": trading_date.isoformat(),
                    "order_type": "stop",
                    "strategy": "trend_pullback",
                    "score": round(float(item["score"]) * 10.0, 3),
                    "entry": round(trigger, 6),
                    "stop": round(float(item["stop"]), 6),
                    "target1": round(float(item["target1"]), 6),
                    "target2": round(float(item["target2"]), 6),
                    "atr14": round(float(item["atr14"]), 6),
                    "volume_ratio_20": round(float(item["volume_ratio"]), 4),
                    "raw_trade_score": round(float(item["score"]) * 10.0, 3),
                    "reasons": [spec.description, "T-1日线确认，T日止损触发成交"],
                }
            )
        predictions.append(
            {
                "information_cutoff": market.dates[row].isoformat(),
                "trade_date": trading_date.isoformat(),
                "signals": signals,
                "orders_created": len(signals),
            }
        )
        for symbol, position in positions.items():
            if position["entry_date"] >= trading_date:
                continue
            column = market.symbol_index.get(symbol)
            if column is None:
                continue
            close = float(market.close[row, column])
            ma = _ma_at(market, row, column, spec.exit_ma)
            if np.isfinite(close) and np.isfinite(ma) and close < ma:
                exit_streak[symbol] += 1
            else:
                exit_streak[symbol] = 0
            if exit_streak[symbol] >= spec.exit_confirm_days:
                pending_exit.add(symbol)
    return {
        "strategy": "trend",
        "label": spec.name,
        "equity_curve": [
            {"date": trading_date.isoformat(), "equity": 200_000.0}
            for trading_date in dates
        ],
        "daily_predictions": predictions,
        "transactions": transactions,
        "parameters": asdict(spec),
    }


def _accepts(metric: dict[str, Any], baseline: dict[str, Any]) -> bool:
    # The user explicitly ranks objectives as return > win rate > drawdown > PF.
    # Return must improve in every decision segment and total win rate may not
    # decline. Drawdown uses an absolute ceiling instead of near-equality.
    return bool(
        metric["train"]["return_pct"] > baseline["train"]["return_pct"]
        and metric["holdout"]["return_pct"] >= baseline["holdout"]["return_pct"]
        and metric["focus"]["return_pct"] >= baseline["focus"]["return_pct"]
        and metric["total_return_pct"] > baseline["total_return_pct"]
        and metric["win_rate_pct"] >= baseline["win_rate_pct"]
        and metric["max_drawdown_pct"] <= 18.0
        and metric["profit_factor"] >= baseline["profit_factor"] - 0.03
    )


def _rank(item: dict[str, Any]) -> tuple[float, float, float, float]:
    metric = item["metrics"]["train"]
    return (
        float(metric["return_pct"]),
        float(metric["win_rate_pct"]),
        -float(metric["max_drawdown_pct"]),
        float(metric["profit_factor"]),
    )


DOCUMENT_SUMMARY = (
    ("总控与诊断", "提示词大纲、市场诊断框架、二元决策、逐棒检查单", "先识别状态与Always-In，再看信号；收盘确认；看不懂、铁丝网或中部就等待。"),
    ("极速行情", "极速上涨/下跌识别与交易四份", "2根以上强趋势棒才可路由尖峰；只做回撤后的顺势SPS；6根以上仅预警，出现长尾、小实体或反向棒才确认高潮。"),
    ("通道", "上涨/下跌通道识别交易、窄宽通道", "回撤<30%为窄通道、30%至50%为常规、50%至78.6%为宽通道；顺主方向，宽通道突破后等测试。"),
    ("区间", "震荡区间识别与交易、铁丝网", "边界至少两次测试、EMA反复穿越；区间普通突破默认不追；紧凑度<25%或高度重叠属于无交易环境。"),
    ("入场结构", "楔形、二次入场、K线信号、H1/H2、突破失败、三角形、双顶底", "优先顺势H2/突破回踩/失败的失败；单棒、普通突破、逆势MTR与末端楔形只诊断，不直接下单。"),
    ("趋势方向", "Always-In与20GB", "多数收在EMA同侧、回撤浅且反向信号失败时保持顺势；20根未触EMA说明极强趋势，但同时提高均值回归风险。"),
    ("退出与目标", "止损止盈、磁力位、Measured Move、最终旗形、MTR", "结构止损优先；TP1取近端结构，TP2取测量移动；最终旗形、三推衰竭和趋势恢复失败主要用于禁追或退出。"),
)


def _write_report(payload: dict[str, Any]) -> None:
    baseline = payload["baseline"]
    overlays = sorted(payload["overlay_results"], key=_rank, reverse=True)
    pure = sorted(payload["pure_trend_results"], key=_rank, reverse=True)
    lines = [
        "# 29份价格行为文档：量化迁移、策略构建与回测",
        "",
        f"生成时间：{payload['generated_at']}。文档共{payload['document_count']}份。",
        "",
        "## 先说结论",
        "",
        payload["decision"]["summary"],
        "",
        "这些材料原本面向可做多做空、可盘中执行的Brooks价格行为体系；本研究只迁移到A股日线、T+1、只做多后仍然成立的部分。下跌通道做空、逆势MTR、双边区间刮头皮均未直接搬入。",
        "",
        "## 29份材料的七组结论",
        "",
        "|分组|覆盖材料|可迁移结论|",
        "|---|---|---|",
    ]
    for group, documents, conclusion in DOCUMENT_SUMMARY:
        lines.append(f"|{group}|{documents}|{conclusion}|")
    lines.extend(
        (
            "",
            "## 量化实现",
            "",
            "- 所有入场特征均只读取执行日T之前的T-1及更早完整日K。",
            "- Always-In代理：收盘在EMA20上方、EMA20上升且高于EMA60、最近8日至少6日位于EMA20上方、20日收益为正。",
            "- 趋势棒：实体占当日振幅至少50%，收盘位于日内上部30%；跟随棒须突破前一日高点。",
            "- 铁丝网代理：10日价格效率低、至少3次穿越EMA、实体偏小且相邻K线重叠高。",
            "- 高潮/末端禁追：5日涨幅过热、偏离EMA20过大，或连续强趋势棒后出现长上影/小实体/反向棒；最终旗形另要求长期上涨后在高位收缩重叠。",
            "- H2代理：上涨背景中出现两次局部低点，第二低点未显著下破，随后阳线突破前棒高点。",
            "- 突破测试：此前1至5日收盘突破20日高点且放量，当前回踩突破位后收回。",
            "",
            "## 公平基线",
            "",
            f"当前生产口径：完整{baseline['total_return_pct']:+.2f}%，训练{baseline['train']['return_pct']:+.2f}%，留出{baseline['holdout']['return_pct']:+.2f}%，重点期{baseline['focus']['return_pct']:+.2f}%，胜率{baseline['win_rate_pct']:.2f}%，最大回撤{baseline['max_drawdown_pct']:.2f}%，PF {baseline['profit_factor']:.3f}。",
            "",
            "## 在现有五策略上叠加价格行为规则",
            "",
            "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|验收|",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        )
    )
    for item in overlays:
        metric = item["metrics"]
        lines.append(
            f"|{item['case']['name']}|{metric['train']['return_pct']:+.2f}%|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['average_exposure_pct']:.2f}%|{'通过' if item['accepted'] else '不通过'}|"
        )
    lines.extend(
        (
            "",
            "## 取消回调条件的纯趋势源策略",
            "",
            "以下方案完全重建趋势候选，不复用原趋势回调买点。T-1确认，T日只有突破触发价才成交；当日新买不得当日卖，结构止损和收盘跌破均遵守T+1。",
            "",
            "|方案|训练|留出|重点期|完整|胜率|回撤|PF|平均仓位|验收|",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        )
    )
    for item in pure:
        metric = item["metrics"]
        lines.append(
            f"|{item['spec']['name']}|{metric['train']['return_pct']:+.2f}%|"
            f"{metric['holdout']['return_pct']:+.2f}%|{metric['focus']['return_pct']:+.2f}%|"
            f"{metric['total_return_pct']:+.2f}%|{metric['win_rate_pct']:.2f}%|"
            f"{metric['max_drawdown_pct']:.2f}%|{metric['profit_factor']:.3f}|"
            f"{metric['average_exposure_pct']:.2f}%|{'通过' if item['accepted'] else '不通过'}|"
        )
    lines.extend(
        (
            "",
            "## 判断",
            "",
            payload["decision"]["detail"],
            "",
            "## 可信度边界",
            "",
            "- 文档中的80/20、60/40等是经验锚点，不作为本回测预设胜率。",
            "- 日线无法忠实还原盘中H1/H2、1跳止损、开盘区间和逐棒跟随；这里只使用可审计的日线代理。",
            "- 当前历史股票池仍有幸存者偏差，前复权数据仍有复权因子解释风险。",
            "- 任何通过训练期的方案，还必须守住留出期、2024-10-10以后重点期、滑点和旧市场压力，才有资格进入模拟盘。",
        )
    )
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    market, dates, sources, weights = load_inputs()
    weights = finalized_weights(market, dates, sources, weights)
    state = _build_state_timeline(dates, sources, market=market)
    features = PriceActionFeatures(market)
    activity = ActivityFeatures(market, dates)
    base_events = _prepared_events(sources, dates)
    base_pairs = {
        (trading_date, str(event["symbol"]))
        for trading_date, rows in base_events.items()
        for event in rows
        if event["side"] == "BUY"
    }
    peers = PeerStrengthFeatures(market, dates)
    peers.precompute(base_pairs)

    overlay_results = []
    baseline_metric: dict[str, Any] | None = None
    for index, case in enumerate(OVERLAY_CASES, 1):
        metric, replay = _execute(
            case=case,
            market=market,
            dates=dates,
            sources=sources,
            weights=weights,
            activity=activity,
            peers=peers,
            state=state,
            features=features,
        )
        if case.name == "baseline":
            baseline_metric = metric
        accepted = False if baseline_metric is None or case.name == "baseline" else _accepts(metric, baseline_metric)
        overlay_results.append(
            {
                "case": asdict(case),
                "metrics": metric,
                "accepted": accepted,
                "entry_gate_skips": replay.get("entry_gate_skips", 0),
                "entry_gate_strategy_skips": replay.get("entry_gate_strategy_skips", {}),
            }
        )
        print(
            f"叠加 {index}/{len(OVERLAY_CASES)} {case.name}: "
            f"训练{metric['train']['return_pct']:+.2f}% 留出{metric['holdout']['return_pct']:+.2f}% "
            f"完整{metric['total_return_pct']:+.2f}%",
            flush=True,
        )
    assert baseline_metric is not None

    candidate_tape = _vector_candidates(market, dates)
    synthetic_sources: list[tuple[PureTrendSpec, dict[str, Any]]] = []
    union_pairs = set(base_pairs)
    for spec in PURE_TREND_SPECS:
        source = _build_pure_trend_source(market, dates, candidate_tape, spec)
        synthetic_sources.append((spec, source))
        for item in source["transactions"]:
            if item["side"] == "BUY":
                union_pairs.add((date.fromisoformat(item["date"]), str(item["symbol"])))
    if union_pairs != base_pairs:
        peers = PeerStrengthFeatures(market, dates)
        peers.precompute(union_pairs)

    pure_results = []
    for index, (spec, trend_source) in enumerate(synthetic_sources, 1):
        run_sources = deepcopy(sources)
        run_sources["trend"] = trend_source
        neutral_case = OVERLAY_CASES[0]
        metric, replay = _execute(
            case=neutral_case,
            market=market,
            dates=dates,
            sources=run_sources,
            weights=weights,
            activity=activity,
            peers=peers,
            state=state,
            features=features,
        )
        accepted = _accepts(metric, baseline_metric)
        pure_results.append(
            {
                "spec": asdict(spec),
                "source_transactions": len(trend_source["transactions"]),
                "source_buy_signals": sum(
                    item["side"] == "BUY" for item in trend_source["transactions"]
                ),
                "metrics": metric,
                "accepted": accepted,
                "replay_transactions": replay.get("transactions", 0),
            }
        )
        print(
            f"纯趋势 {index}/{len(synthetic_sources)} {spec.name}: "
            f"训练{metric['train']['return_pct']:+.2f}% 留出{metric['holdout']['return_pct']:+.2f}% "
            f"完整{metric['total_return_pct']:+.2f}%",
            flush=True,
        )

    accepted = [
        *(item for item in overlay_results if item["accepted"]),
        *(item for item in pure_results if item["accepted"]),
    ]
    if accepted:
        best = sorted(accepted, key=_rank, reverse=True)[0]
        name = (best.get("case") or best.get("spec"))["name"]
        stress = None
        for stress_output in (STRESS_OUTPUT, MOMENTUM_STRESS_OUTPUT):
            if not stress_output.exists():
                continue
            loaded = json.loads(stress_output.read_text(encoding="utf-8"))
            if loaded.get("candidate", {}).get("name") == name:
                stress = loaded
                break
        if stress is not None and not stress.get("acceptance", {}).get("accepted", False):
            decision = {
                "apply": False,
                "candidate": name,
                "summary": f"发现{len(accepted)}个通过初步时序验收的候选，但{name}未通过最终压力验收，因此不覆盖当前生产版。",
                "detail": "候选在50万元、10/20bp滑点和参数邻域下保持增益，旧市场不劣化；但5万元与多组随机漏单下回撤增量超过预设0.50个百分点，说明收益依赖少数成交顺序。保留为前向观察项，不接入自动交易。",
            }
        elif stress is not None:
            decision = {
                "apply": False,
                "candidate": name,
                "summary": f"发现{len(accepted)}个候选，且{name}通过了滑点、资金、漏单、参数邻域与旧市场压力；因本任务未授权应用，生产版仍保持不变。",
                "detail": f"{name}已具备进入模拟盘前向观察的资格，但本轮仅完成构建与测试。",
            }
        else:
            decision = {
                "apply": False,
                "candidate": name,
                "summary": f"发现{len(accepted)}个通过初步时序验收的候选，但本轮先保留为研究候选，不自动覆盖当前生产版。",
                "detail": f"训练期排序最优候选为{name}。它仍需旧市场、滑点、随机漏单和参数邻域压力后再决定是否接入；当前策略保持不变。",
            }
    else:
        decision = {
            "apply": False,
            "candidate": None,
            "summary": "29份材料提供了有价值的结构语言，但本轮没有方案同时超过当前生产基线并守住留出期、重点期、胜率、回撤和PF。",
            "detail": "最值得保留的是铁丝网/高潮/最终旗形风险标签和突破回踩诊断；它们可用于看板解释与后续前向采样。纯趋势替换若未通过，则继续保留原趋势回调，不为追求概念新鲜而换掉已验证基线。",
        }
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "document_count": 29,
        "period": [dates[0].isoformat(), dates[-1].isoformat()],
        "point_in_time": "所有入场特征只读执行日T之前的T-1及更早完整日K；收盘退出在T+1开盘执行；当日新买不当日卖",
        "selection_order": "训练期累计收益 > 胜率 > 回撤 > PF；留出期、重点期和完整期仅作验收",
        "baseline": baseline_metric,
        "document_summary": [
            {"group": group, "documents": documents, "conclusion": conclusion}
            for group, documents, conclusion in DOCUMENT_SUMMARY
        ],
        "overlay_results": overlay_results,
        "pure_trend_results": pure_results,
        "decision": decision,
        "limitations": [
            "日线代理无法完全重建盘中逐棒H1/H2、跳动级止损和开盘区间",
            "历史股票池存在幸存者偏差",
            "前复权数据存在复权因子解释风险",
            "Brooks经验概率未作为回测胜率输入",
        ],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_report(payload)
    print(OUTPUT, flush=True)
    print(REPORT, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
