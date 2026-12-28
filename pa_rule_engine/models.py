from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import math
from typing import Any, Literal

Direction = Literal["bullish", "bearish", "neutral"]
Action = Literal["buy", "sell", "watch", "avoid"]


@dataclass(frozen=True)
class Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    amount: float = 0.0
    closed: bool = True
    turnover_rate: float = 0.0

    @property
    def range(self) -> float:
        return max(0.0, self.high - self.low)

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def is_bull(self) -> bool:
        return self.close > self.open

    @property
    def is_bear(self) -> bool:
        return self.close < self.open

    def validate(self) -> None:
        if not all(
            math.isfinite(v)
            for v in (
                self.open,
                self.high,
                self.low,
                self.close,
                self.volume,
                self.amount,
                self.turnover_rate,
            )
        ):
            raise ValueError("Bar contains non-finite numeric values")
        if min(self.open, self.high, self.low, self.close) <= 0:
            raise ValueError(f"{self.time.isoformat()} 包含非正价格")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError(f"{self.time.isoformat()} OHLC 关系无效")


@dataclass(frozen=True)
class Swing:
    index: int
    time: datetime
    kind: Literal["high", "low"]
    price: float


@dataclass(frozen=True)
class MarketFeatures:
    bar_count: int
    last_time: datetime
    last_close: float
    atr14: float
    ema20: float
    ema50: float
    ema20_slope_atr: float
    ema50_slope_atr: float
    direction: Direction
    direction_score: float
    regime: str
    regime_confidence: int
    range_high: float
    range_low: float
    range_position: float
    range_width_atr: float
    overlap_mean_10: float
    doji_inside_ratio_10: float
    same_side_ratio_10: float
    bull_trend_bars_8: int
    bear_trend_bars_8: int
    latest_range_atr: float
    latest_body_ratio: float
    latest_close_location: float
    signal_quality_long: int
    signal_quality_short: int
    touched_ema20_recently: bool
    pullback_depth_atr: float
    pullback_legs: int
    second_entry_label: str | None
    breakout_up: bool
    breakout_down: bool
    follow_through_up: bool
    follow_through_down: bool
    failed_breakout_up: bool
    failed_breakout_down: bool
    barbwire: bool
    volume_ratio_20: float = 1.0
    volume_trend: str = "neutral"
    price_signal_quality_long: int = 0
    price_signal_quality_short: int = 0
    swings: tuple[Swing, ...] = ()
    support_levels: tuple[float, ...] = ()
    resistance_levels: tuple[float, ...] = ()
    notes: tuple[str, ...] = ()
    return_5d_pct: float = 0.0
    return_20d_pct: float = 0.0
    distance_from_60d_high_pct: float = 0.0
    ema20_extension_atr: float = 0.0
    recent_drawdown_atr: float = 0.0
    breakout_base_width_atr: float = 0.0


@dataclass(frozen=True)
class TradePlan:
    order_type: Literal["stop", "limit", "market"]
    direction: Literal["long", "short"]
    entry: float
    stop: float
    target1: float
    target2: float
    risk: float
    reward_r1: float
    reward_r2: float
    invalidation: str


@dataclass(frozen=True)
class StrategyCandidate:
    strategy: str
    action: Action
    score: int
    title: str
    reasons: tuple[str, ...]
    risks: tuple[str, ...]
    watch_for: tuple[str, ...]
    plan: TradePlan | None = None
    blockers: tuple[str, ...] = ()
    raw_score: int | None = None
    strict_score: int | None = None

    @property
    def is_trade(self) -> bool:
        return self.action in ("buy", "sell") and self.plan is not None


@dataclass(frozen=True)
class AnalysisResult:
    symbol: str
    name: str
    timeframe: str
    analyzed_at: datetime
    bar_time: datetime
    features: MarketFeatures
    candidates: tuple[StrategyCandidate, ...]
    primary: StrategyCandidate
    opportunity: bool
    explanation: tuple[str, ...]
    data_warnings: tuple[str, ...] = ()
    source: str = "eastmoney"

    def to_dict(self) -> dict[str, Any]:
        payload = _json_ready(asdict(self))
        pf = payload.get("profit_factor")
        if isinstance(pf, float) and math.isinf(pf):
            payload["profit_factor"] = None
        return payload


@dataclass(frozen=True)
class BacktestTrade:
    strategy: str
    direction: str
    signal_time: datetime
    entry_time: datetime
    exit_time: datetime
    entry: float
    exit: float
    initial_stop: float
    target: float
    r_multiple: float
    outcome: str
    order_type: str = "stop"
    target2: float = 0.0
    partial_exit: float = 0.5
    breakeven_trigger_r: float = 1.5
    gross_r: float = 0.0
    cost_r: float = 0.0
    exit_legs: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class BacktestResult:
    symbol: str
    timeframe: str
    bars: int
    trades: tuple[BacktestTrade, ...]
    wins: int
    losses: int
    timeouts: int
    win_rate: float
    total_r: float
    average_r: float
    max_drawdown_r: float
    profit_factor: float | None

    def to_dict(self) -> dict[str, Any]:
        payload = _json_ready(asdict(self))
        pf = payload.get("profit_factor")
        if isinstance(pf, float) and math.isinf(pf):
            payload["profit_factor"] = None
        return payload


def _json_ready(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, dict):
        return {str(k): _json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(v) for v in value]
    return value
