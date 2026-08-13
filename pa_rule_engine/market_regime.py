from __future__ import annotations

import bisect
from collections import deque
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Iterable

from .config import MarketRegimeSettings
from .models import Bar

NORMAL = "normal"
TRANSITION = "transition"
SYSTEMIC_BEAR = "systemic_bear"
UNKNOWN = "unknown"

_LABELS = {
    NORMAL: "正常",
    TRANSITION: "过渡",
    SYSTEMIC_BEAR: "系统性熊市",
    UNKNOWN: "数据不足",
}
_COLORS = {
    NORMAL: "green",
    TRANSITION: "yellow",
    SYSTEMIC_BEAR: "red",
    UNKNOWN: "gray",
}


@dataclass(frozen=True)
class RegimePoint:
    date: date
    state: str
    state_started: date
    available: bool
    close: float
    entry_ma: float | None
    entry_ma_slope_pct: float | None
    entry_ma_blocked: bool
    ma120: float | None
    ma120_slope_pct: float | None
    drawdown_250_pct: float | None
    ma60: float | None
    ma60_slope_pct: float | None
    bear_condition: bool
    bear_confirmation_count: int
    recovery_condition: bool
    recovery_confirmation_count: int
    relapse_condition: bool
    relapse_confirmation_count: int
    fragile_recovery_active: bool
    fragile_bear_condition: bool
    above_long_ma_streak: int
    transition_exit_ready: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["date"] = self.date.isoformat()
        value["state_started"] = self.state_started.isoformat()
        value["label"] = _LABELS[self.state]
        value["color"] = _COLORS[self.state]
        return value


class A500SlowRegime:
    """Three-state, close-only A500 slow bear state machine.

    Red can turn yellow after a confirmed MA60/short-slope repair, but yellow
    remains blocked for new positions.  Green keeps the original long-term
    confirmation.  After green, a configurable fragile-recovery window can
    return to red before MA120 itself turns down.

    A state observed at a daily close is intended to control the *next*
    trading day.  ``state(cutoff)`` therefore contains no future bars, while
    ``effective_state(trade_date)`` returns the last state strictly before the
    requested trading date.
    """

    def __init__(
        self,
        bars: Iterable[Bar],
        settings: MarketRegimeSettings,
    ) -> None:
        self.settings = settings
        self.bars = tuple(
            sorted((bar for bar in bars if bar.closed), key=lambda item: item.time)
        )
        self._dates = tuple(bar.time.date() for bar in self.bars)
        self._points = self._build_timeline()

    @property
    def points(self) -> tuple[RegimePoint, ...]:
        return self._points

    def state(self, cutoff: date | None = None) -> dict[str, Any]:
        if not self._points:
            return unknown_state(self.settings.proxy, "A500没有可用的已收盘日K")
        index = len(self._points) - 1
        if cutoff is not None:
            index = bisect.bisect_right(self._dates, cutoff) - 1
        if index < 0:
            return unknown_state(self.settings.proxy, "信息截止日前没有A500日K")
        return self._payload(self._points[index])

    def effective_state(self, trade_date: date) -> dict[str, Any]:
        index = bisect.bisect_left(self._dates, trade_date) - 1
        if index < 0:
            return unknown_state(self.settings.proxy, "交易日前没有A500状态")
        payload = self._payload(self._points[index])
        payload["effective_trade_date"] = trade_date.isoformat()
        return payload

    def _payload(self, point: RegimePoint) -> dict[str, Any]:
        payload = point.to_dict()
        payload.update(
            enabled=self.settings.enabled,
            proxy=self.settings.proxy,
            timeframe="1d",
            model=f"fragile_recovery_{self.settings.fragile_recovery_window_days}",
            policy=policy_description(point.state, self.settings),
        )
        return payload

    def _build_timeline(self) -> tuple[RegimePoint, ...]:
        if not self.bars:
            return ()
        s = self.settings
        closes = [float(bar.close) for bar in self.bars]
        long_ma = _rolling_mean(closes, s.long_ma_period)
        normal_ma = _rolling_mean(closes, s.normal_ma_period)
        entry_ma = _rolling_mean(closes, s.entry_ma_period)
        drawdowns = _rolling_drawdown(closes, s.drawdown_lookback)
        raw_bear: list[bool] = []
        raw_recovery: list[bool] = []
        raw_relapse: list[bool] = []
        points: list[RegimePoint] = []
        state = NORMAL
        state_started = self._dates[0]
        above_streak = 0
        previous_long_ready = False
        last_bear_normal_index: int | None = None

        for index, trading_date in enumerate(self._dates):
            ma_long = long_ma[index]
            ma_normal = normal_ma[index]
            ma_entry = entry_ma[index]
            long_slope = _slope_pct(
                long_ma, index, s.long_ma_slope_lookback
            )
            normal_slope = _slope_pct(
                normal_ma, index, s.normal_ma_slope_lookback
            )
            short_slope = _slope_pct(
                entry_ma, index, s.short_ma_slope_lookback
            )
            drawdown = drawdowns[index]
            available = all(
                value is not None
                for value in (
                    ma_long,
                    ma_normal,
                    ma_entry,
                    long_slope,
                    normal_slope,
                    short_slope,
                    drawdown,
                )
            )
            baseline_bear = bool(
                available
                and closes[index] < float(ma_long)
                and float(long_slope) < 0
                and float(drawdown) <= -s.bear_drawdown_pct
            )
            fragile_recovery_active = bool(
                last_bear_normal_index is not None
                and index - last_bear_normal_index
                <= s.fragile_recovery_window_days
            )
            fragile_bear = bool(
                available
                and fragile_recovery_active
                and closes[index] < float(ma_long)
                and closes[index] < float(ma_normal)
                and float(ma_entry) < float(ma_normal)
                and float(normal_slope) < 0
                and float(drawdown) <= -s.bear_drawdown_pct
            )
            condition = baseline_bear or fragile_bear
            recovery_condition = bool(
                available
                and closes[index] > float(ma_normal)
                and float(short_slope) > 0
            )
            relapse_condition = bool(
                available
                and closes[index] < float(ma_normal)
                and float(ma_entry) < float(ma_normal)
                and float(short_slope) < 0
            )
            raw_bear.append(condition)
            raw_recovery.append(recovery_condition)
            raw_relapse.append(relapse_condition)
            confirmation = sum(raw_bear[-s.bear_confirmation_window :])
            recovery_confirmation = sum(
                raw_recovery[-s.bear_confirmation_window :]
            )
            relapse_confirmation = sum(
                raw_relapse[-s.bear_confirmation_window :]
            )
            confirmed = (
                len(raw_bear) >= s.bear_confirmation_window
                and confirmation >= s.bear_confirmation_days
            )
            recovery_confirmed = (
                len(raw_recovery) >= s.bear_confirmation_window
                and recovery_confirmation >= s.bear_confirmation_days
            )
            relapse_confirmed = (
                len(raw_relapse) >= s.bear_confirmation_window
                and relapse_confirmation >= s.bear_confirmation_days
            )
            if available and closes[index] > float(ma_long):
                above_streak += 1
            else:
                above_streak = 0
            transition_ready = bool(
                available
                and above_streak >= s.transition_above_ma_days
                and float(long_slope) >= 0
            )

            previous = state
            if state == SYSTEMIC_BEAR:
                if recovery_confirmed:
                    state = TRANSITION
            elif state == TRANSITION:
                if previous_long_ready and available and float(normal_slope) > 0:
                    state = NORMAL
                elif transition_ready:
                    # Keep one session of confirmation, matching the old green-light date.
                    pass
                elif relapse_confirmed:
                    state = SYSTEMIC_BEAR
            elif confirmed:
                state = SYSTEMIC_BEAR
            if state != previous:
                state_started = trading_date
                if previous == TRANSITION and state == NORMAL:
                    last_bear_normal_index = index

            reason = _reason(
                state,
                available=available,
                close=closes[index],
                ma_long=ma_long,
                long_slope=long_slope,
                drawdown=drawdown,
                confirmation=confirmation,
                recovery_confirmation=recovery_confirmation,
                relapse_confirmation=relapse_confirmation,
                fragile_bear=fragile_bear,
                settings=s,
            )
            points.append(
                RegimePoint(
                    date=trading_date,
                    state=state if available else (state if points else UNKNOWN),
                    state_started=state_started,
                    available=available,
                    close=round(closes[index], 6),
                    entry_ma=_rounded(ma_entry),
                    entry_ma_slope_pct=_rounded(short_slope, 4),
                    entry_ma_blocked=bool(
                        s.enabled
                        and s.entry_ma_filter_enabled
                        and ma_entry is not None
                        and closes[index] < float(ma_entry)
                    ),
                    ma120=_rounded(ma_long),
                    ma120_slope_pct=_rounded(long_slope, 4),
                    drawdown_250_pct=_rounded(drawdown, 4),
                    ma60=_rounded(ma_normal),
                    ma60_slope_pct=_rounded(normal_slope, 4),
                    bear_condition=condition,
                    bear_confirmation_count=confirmation,
                    recovery_condition=recovery_condition,
                    recovery_confirmation_count=recovery_confirmation,
                    relapse_condition=relapse_condition,
                    relapse_confirmation_count=relapse_confirmation,
                    fragile_recovery_active=fragile_recovery_active,
                    fragile_bear_condition=fragile_bear,
                    above_long_ma_streak=above_streak,
                    transition_exit_ready=transition_ready,
                    reason=reason,
                )
            )
            previous_long_ready = transition_ready
        return tuple(points)


def order_policy(
    state: str,
    strategy: str,
    score: int,
    raw_score: int | None,
    settings: MarketRegimeSettings,
) -> tuple[bool, float, str]:
    """Return whether a new order is allowed and its position-size scale."""

    if not settings.enabled:
        return True, 1.0, "市场状态控制未启用"
    if state == NORMAL:
        return True, 1.0, "正常市场，执行原策略"
    if state == SYSTEMIC_BEAR:
        if strategy == "range_rotation_sentiment" and settings.bear_range_position_scale > 0:
            return True, settings.bear_range_position_scale, "存在熊市风险，仅保留极小横盘轮动仓位"
        return False, 0.0, "系统性熊市禁止创建新仓"
    if state == TRANSITION:
        if (
            settings.transition_trend_position_scale <= 0
            and settings.transition_range_position_scale <= 0
        ):
            return False, 0.0, "过渡状态禁止创建新仓"
        if strategy == "leader_breakout_sentiment":
            return False, 0.0, "过渡状态暂停快速突破"
        if strategy == "range_rotation_sentiment":
            scale = settings.transition_range_position_scale
            return (
                scale > 0,
                scale,
                "过渡状态横盘轮动使用小仓" if scale > 0 else "过渡状态暂停横盘轮动",
            )
        if strategy == "trend_pullback":
            high_score = (
                raw_score is not None
                and raw_score >= settings.transition_trend_min_raw_score
            ) or (
                raw_score is None and score >= settings.transition_trend_min_score
            )
            if not high_score:
                return False, 0.0, "过渡状态只放行高分趋势回调"
            scale = settings.transition_trend_position_scale
            return (
                scale > 0,
                scale,
                (
                    f"过渡状态高分趋势回调使用{scale:.0%}仓位"
                    if scale > 0
                    else "过渡状态暂停趋势回调"
                ),
            )
        return False, 0.0, "过渡状态不放行未知策略"
    return False, 0.0, "A500状态数据不足，自动开仓保持关闭"


def policy_description(state: str, settings: MarketRegimeSettings) -> dict[str, Any]:
    if state == NORMAL:
        return {
            "trend_pullback": "允许",
            "leader_breakout_sentiment": "允许",
            "range_rotation_sentiment": "允许",
            "existing_positions": "原止损止盈",
        }
    if state == TRANSITION:
        trend_text = (
            f"高分信号{settings.transition_trend_position_scale:.0%}仓位"
            f"（原始分≥{settings.transition_trend_min_raw_score}）"
            if settings.transition_trend_position_scale > 0
            else "禁止开仓"
        )
        range_text = (
            f"{settings.transition_range_position_scale:.0%}仓位"
            if settings.transition_range_position_scale > 0
            else "暂停"
        )
        return {
            "trend_pullback": trend_text,
            "leader_breakout_sentiment": "暂停",
            "range_rotation_sentiment": range_text,
            "existing_positions": "原止损止盈",
        }
    if state == SYSTEMIC_BEAR:
        range_text = (
            f"{settings.bear_range_position_scale:.0%}极小仓"
            if settings.bear_range_position_scale > 0
            else "暂停"
        )
        return {
            "trend_pullback": "禁止开仓",
            "leader_breakout_sentiment": "禁止开仓",
            "range_rotation_sentiment": range_text,
            "existing_positions": (
                f"盈利次日开盘退出；亏损保护线收紧至前收盘-{settings.bear_stop_atr_multiple:g}ATR"
            ),
        }
    return {
        "trend_pullback": "暂停自动开仓",
        "leader_breakout_sentiment": "暂停自动开仓",
        "range_rotation_sentiment": "暂停自动开仓",
        "existing_positions": "保留原规则",
    }


def unknown_state(proxy: str, reason: str) -> dict[str, Any]:
    return {
        "enabled": True,
        "proxy": proxy,
        "timeframe": "1d",
        "available": False,
        "entry_ma": None,
        "entry_ma_blocked": False,
        "state": UNKNOWN,
        "label": _LABELS[UNKNOWN],
        "color": _COLORS[UNKNOWN],
        "reason": reason,
        "policy": policy_description(UNKNOWN, MarketRegimeSettings()),
    }


def _rolling_mean(values: list[float], period: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    window: deque[float] = deque()
    total = 0.0
    for index, value in enumerate(values):
        window.append(value)
        total += value
        if len(window) > period:
            total -= window.popleft()
        if len(window) == period:
            output[index] = total / period
    return output


def _rolling_drawdown(values: list[float], period: int) -> list[float | None]:
    output: list[float | None] = [None] * len(values)
    window: deque[tuple[int, float]] = deque()
    for index, value in enumerate(values):
        while window and window[-1][1] <= value:
            window.pop()
        window.append((index, value))
        while window and window[0][0] <= index - period:
            window.popleft()
        if index + 1 >= period and window:
            output[index] = (value / window[0][1] - 1) * 100
    return output


def _slope_pct(
    moving_average: list[float | None], index: int, lookback: int
) -> float | None:
    if index < lookback:
        return None
    current = moving_average[index]
    previous = moving_average[index - lookback]
    if current is None or previous in (None, 0):
        return None
    return (float(current) / float(previous) - 1) * 100


def _reason(
    state: str,
    *,
    available: bool,
    close: float,
    ma_long: float | None,
    long_slope: float | None,
    drawdown: float | None,
    confirmation: int,
    recovery_confirmation: int,
    relapse_confirmation: int,
    fragile_bear: bool,
    settings: MarketRegimeSettings,
) -> str:
    if not available:
        return "A500慢速状态仍在预热"
    metrics = (
        f"收盘{close:.2f}，MA{settings.long_ma_period}={float(ma_long):.2f}，"
        f"MA{settings.long_ma_period}斜率={float(long_slope):+.2f}%，"
        f"{settings.drawdown_lookback}日回撤={float(drawdown):+.2f}%"
    )
    if state == SYSTEMIC_BEAR:
        source = "脆弱恢复期中期结构再次恶化" if fragile_bear else "长期慢熊条件"
        return (
            f"{source}，慢熊确认{confirmation}/{settings.bear_confirmation_window}；{metrics}"
        )
    if state == TRANSITION:
        return (
            f"MA{settings.normal_ma_period}与短期斜率修复，"
            f"转黄确认{recovery_confirmation}/{settings.bear_confirmation_window}；"
            f"黄灯仍禁止开仓；{metrics}"
        )
    if relapse_confirmation >= settings.bear_confirmation_days:
        return f"中期结构走弱但尚未满足慢熊入口；{metrics}"
    return f"未满足慢速系统性熊市条件；{metrics}"


def _rounded(value: float | None, digits: int = 6) -> float | None:
    return round(float(value), digits) if value is not None else None
