from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

SUPPORTED_TIMEFRAMES = ("5m", "15m", "30m", "60m", "1d")


@dataclass(frozen=True)
class RuleSettings:
    min_bars: int = 60
    range_lookback: int = 40
    min_trade_score: int = 72
    watch_score: int = 58
    min_rr: float = 1.8
    stop_atr_buffer: float = 0.15
    breakout_atr_buffer: float = 0.08
    max_signal_bar_atr: float = 1.8
    range_edge_fraction: float = 0.24
    trend_score_threshold: float = 3.0
    strong_trend_score: float = 5.0
    trend_target1_r: float = 2.0
    trend_target2_r: float = 3.0
    breakout_target1_r: float = 2.0
    breakout_target2_r: float = 3.2
    use_volume_factor: bool = False
    volume_expanding_ratio: float = 1.25
    volume_shrinking_ratio: float = 0.75
    dynamic_targets_by_quality: bool = False
    dynamic_target_high_quality: int = 75
    dynamic_target_mid_quality: int = 60
    target_r_base: float = 2.5
    target_r_boost: float = 3.8
    trend_stop_mode: str = "recent_extreme"
    structure_stop_atr_buffer: float = 0.5
    trade_score_mode: str = "legacy"
    # Parameters for the two executable short-horizon child strategies.
    range_rotation_min_rr: float = 1.15
    range_rotation_min_signal_quality: int = 58
    range_rotation_max_signal_quality: int = 94
    range_rotation_min_drawdown_atr: float = 0.8
    range_rotation_max_drawdown_atr: float = 4.5
    range_rotation_min_volume_ratio: float = 1.0
    range_rotation_max_volume_ratio: float = 2.2
    range_rotation_min_reversal_pct: float = 3.0
    range_rotation_max_reversal_pct: float = 8.0
    leader_breakout_min_signal_quality: int = 90
    leader_breakout_min_volume_ratio: float = 1.3
    leader_breakout_max_volume_ratio: float = 2.6
    leader_breakout_min_signal_pct: float = 4.0
    leader_breakout_max_signal_pct: float = 8.0
    leader_breakout_min_return_5d_pct: float = 2.0
    leader_breakout_min_return_20d_pct: float = 6.0
    leader_breakout_max_extension_atr: float = 3.5
    strategies: tuple[str, ...] = ("trend_pullback",)


@dataclass(frozen=True)
class MarketScanSettings:
    timeframe: str = "1d"
    top_n: int = 10
    interval_seconds: int = 900
    workers: int = 12
    exclude_st: bool = True
    exclude_new: bool = True
    min_amount: float = 30_000_000.0
    long_only: bool = True
    exclude_price_limits: bool = True
    confirmation_limit: int = 0
    rescan_same_bar: bool = False
    universe_cache_hours: float = 18.0
    min_raw_trade_score: int = 0


@dataclass(frozen=True)
class MarketRegimeSettings:
    """Slow A500 regime control used by paper trading and historical replay."""

    enabled: bool = False
    proxy: str = "sh.000510"
    entry_ma_filter_enabled: bool = False
    entry_ma_period: int = 20
    long_ma_period: int = 120
    long_ma_slope_lookback: int = 20
    drawdown_lookback: int = 250
    bear_drawdown_pct: float = 12.0
    bear_confirmation_window: int = 5
    bear_confirmation_days: int = 3
    transition_above_ma_days: int = 3
    normal_ma_period: int = 60
    normal_ma_slope_lookback: int = 10
    short_ma_slope_lookback: int = 5
    fragile_recovery_window_days: int = 60
    transition_trend_min_score: int = 80
    transition_trend_min_raw_score: int = 110
    transition_trend_position_scale: float = 0.5
    transition_range_position_scale: float = 0.25
    bear_range_position_scale: float = 0.0
    bear_stop_atr_multiple: float = 2.0
    bear_exit_profitable_positions: bool = True
    public_bull_confirmation_days: int = 3
    public_bull_min_ma20_slope5_pct: float = 0.5
    public_bull_min_return20_pct: float = 4.0
    public_bull_require_ma60_up: bool = True
    sideways_trend_min_raw_score: int = 108


@dataclass(frozen=True)
class PaperTradingSettings:
    initial_cash: float = 500_000.0
    database_path: str = "data/paper_trading.db"
    risk_per_trade_pct: float = 0.01
    max_position_pct: float = 0.20
    max_positions: int = 8
    strict_switch_protection: bool = True
    chinext_enabled: bool = False
    star_market_enabled: bool = False
    commission_rate: float = 0.00025
    min_commission: float = 5.0
    stamp_duty_rate: float = 0.0005
    slippage_bps: float = 5.0
    enforce_t1: bool = True
    tp1_exit_pct: float = 0.5
    breakeven_trigger_r: float = 1.5
    hard_stop_loss_pct: float = 0.0
    hard_stop_atr_multiple: float = 0.0
    ma_trailing_enabled: bool = False
    ma_trailing_period: int = 5
    ma_trailing_checkpoint: str = "14:45"
    ma_trailing_activation: str = "tp1"
    ma_trailing_replace_tp2: bool = False
    strategy_profile: str = "default"


@dataclass(frozen=True)
class AppConfig:
    watchlist: tuple[str, ...] = ("002436", "600552")
    timeframe: str = "15m"
    confirmation_timeframe: str | None = "60m"
    bars: int = 180
    poll_seconds: int = 20
    request_delay_seconds: float = 0.2
    adjust: str = "qfq"
    closed_bars_only: bool = True
    beep_on_opportunity: bool = True
    reports_dir: str = "reports"
    profile: str = "balanced"
    rules: RuleSettings = field(default_factory=RuleSettings)
    market_scan: MarketScanSettings = field(default_factory=MarketScanSettings)
    market_regime: MarketRegimeSettings = field(default_factory=MarketRegimeSettings)
    paper_trading: PaperTradingSettings = field(default_factory=PaperTradingSettings)


def load_config(path: str | Path | None = None) -> AppConfig:
    config_path = Path(path) if path else Path("config.json")
    if not config_path.exists():
        return AppConfig()
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    return config_from_dict(raw)


def config_from_dict(raw: dict[str, Any]) -> AppConfig:
    rule_raw = dict(raw.get("rules") or {})
    if "strategies" in rule_raw:
        rule_raw["strategies"] = tuple(str(x) for x in rule_raw["strategies"])
    rules = RuleSettings(**_known_kwargs(RuleSettings, rule_raw))
    market_raw = dict(raw.get("market_scan") or {})
    market_scan = MarketScanSettings(**_known_kwargs(MarketScanSettings, market_raw))
    regime_raw = dict(raw.get("market_regime") or {})
    market_regime = MarketRegimeSettings(
        **_known_kwargs(MarketRegimeSettings, regime_raw)
    )
    paper_raw = dict(raw.get("paper_trading") or {})
    paper_trading = PaperTradingSettings(**_known_kwargs(PaperTradingSettings, paper_raw))
    app_raw = dict(raw)
    app_raw.pop("rules", None)
    app_raw.pop("market_scan", None)
    app_raw.pop("market_regime", None)
    app_raw.pop("paper_trading", None)
    if "watchlist" in app_raw:
        app_raw["watchlist"] = tuple(str(x) for x in app_raw["watchlist"])
    cfg = AppConfig(
        rules=rules,
        market_scan=market_scan,
        market_regime=market_regime,
        paper_trading=paper_trading,
        **_known_kwargs(
            AppConfig,
            app_raw,
            exclude={"rules", "market_scan", "market_regime", "paper_trading"},
        ),
    )
    validate_config(cfg)
    return cfg


def validate_config(cfg: AppConfig) -> None:
    if cfg.timeframe not in SUPPORTED_TIMEFRAMES:
        raise ValueError(f"不支持周期 {cfg.timeframe!r}，可选：{SUPPORTED_TIMEFRAMES}")
    if cfg.confirmation_timeframe and cfg.confirmation_timeframe not in SUPPORTED_TIMEFRAMES:
        raise ValueError(f"不支持确认周期 {cfg.confirmation_timeframe!r}")
    if cfg.bars < cfg.rules.min_bars:
        raise ValueError("bars 不能小于 rules.min_bars")
    if not 0 <= cfg.rules.min_trade_score <= 100:
        raise ValueError("min_trade_score 必须在 0~100")
    if cfg.rules.min_rr < 1:
        raise ValueError("min_rr 必须至少为 1")
    for prefix in ("trend", "breakout"):
        target1 = float(getattr(cfg.rules, f"{prefix}_target1_r"))
        target2 = float(getattr(cfg.rules, f"{prefix}_target2_r"))
        if target1 < cfg.rules.min_rr:
            raise ValueError(f"{prefix}_target1_r 不能小于 min_rr")
        if target2 <= target1:
            raise ValueError(f"{prefix}_target2_r 必须大于 {prefix}_target1_r")
    if cfg.rules.volume_expanding_ratio <= 1:
        raise ValueError("volume_expanding_ratio 必须大于1")
    if not 0 < cfg.rules.volume_shrinking_ratio < 1:
        raise ValueError("volume_shrinking_ratio 必须在0和1之间")
    if not 0 <= cfg.rules.dynamic_target_mid_quality < cfg.rules.dynamic_target_high_quality <= 100:
        raise ValueError("动态目标质量阈值必须满足 0<=mid<high<=100")
    if cfg.rules.target_r_base < cfg.rules.min_rr:
        raise ValueError("target_r_base 不能小于 min_rr")
    if cfg.rules.target_r_boost <= cfg.rules.target_r_base:
        raise ValueError("target_r_boost 必须大于 target_r_base")
    if cfg.rules.trend_stop_mode not in {"recent_extreme", "structure"}:
        raise ValueError("trend_stop_mode 只能是 recent_extreme 或 structure")
    if cfg.rules.trade_score_mode not in {"legacy", "raw_legacy", "strict_v2"}:
        raise ValueError("trade_score_mode 只能是 legacy、raw_legacy 或 strict_v2")
    if cfg.rules.structure_stop_atr_buffer < 0:
        raise ValueError("structure_stop_atr_buffer 不能小于0")
    if cfg.rules.range_rotation_min_rr < 1:
        raise ValueError("range_rotation_min_rr 必须至少为1")
    if not (
        0
        <= cfg.rules.range_rotation_min_signal_quality
        <= cfg.rules.range_rotation_max_signal_quality
        <= 100
    ):
        raise ValueError("区间轮动信号质量上下限无效")
    if not (
        0
        <= cfg.rules.range_rotation_min_drawdown_atr
        < cfg.rules.range_rotation_max_drawdown_atr
    ):
        raise ValueError("区间轮动回撤ATR上下限无效")
    if not (
        0 < cfg.rules.range_rotation_min_volume_ratio
        < cfg.rules.range_rotation_max_volume_ratio
    ):
        raise ValueError("区间轮动量比上下限无效")
    if not (
        0
        <= cfg.rules.range_rotation_min_reversal_pct
        < cfg.rules.range_rotation_max_reversal_pct
        < 9.7
    ):
        raise ValueError("区间轮动反转日涨幅上下限无效")
    if not 0 <= cfg.rules.leader_breakout_min_signal_quality <= 100:
        raise ValueError("leader_breakout_min_signal_quality 必须在0~100")
    if not (
        0 < cfg.rules.leader_breakout_min_volume_ratio
        < cfg.rules.leader_breakout_max_volume_ratio
    ):
        raise ValueError("龙头突破量比上下限无效")
    if not (
        0
        <= cfg.rules.leader_breakout_min_signal_pct
        < cfg.rules.leader_breakout_max_signal_pct
        < 9.7
    ):
        raise ValueError("龙头突破信号日涨幅上下限无效")
    if cfg.rules.leader_breakout_max_extension_atr <= 0:
        raise ValueError("leader_breakout_max_extension_atr 必须大于0")
    if cfg.market_scan.top_n < 1:
        raise ValueError("market_scan.top_n 必须至少为 1")
    if cfg.market_scan.timeframe not in SUPPORTED_TIMEFRAMES:
        raise ValueError(f"不支持全市场扫描周期 {cfg.market_scan.timeframe!r}")
    if cfg.market_scan.interval_seconds < 3:
        raise ValueError("market_scan.interval_seconds 不能小于 3 秒")
    if not 1 <= cfg.market_scan.workers <= 64:
        raise ValueError("market_scan.workers 必须在 1~64")
    if cfg.market_scan.min_amount < 0:
        raise ValueError("market_scan.min_amount 不能为负数")
    if cfg.market_scan.confirmation_limit < 0:
        raise ValueError("market_scan.confirmation_limit 不能为负数")
    if cfg.market_scan.universe_cache_hours < 0:
        raise ValueError("market_scan.universe_cache_hours 不能为负数")
    if cfg.market_scan.min_raw_trade_score < 0:
        raise ValueError("market_scan.min_raw_trade_score 不能为负数")
    regime = cfg.market_regime
    if regime.entry_ma_period < 2:
        raise ValueError("market_regime.entry_ma_period 必须至少为2")
    if regime.long_ma_period < 20 or regime.normal_ma_period < 20:
        raise ValueError("market_regime 的均线周期不能小于20")
    if (
        regime.long_ma_slope_lookback < 1
        or regime.normal_ma_slope_lookback < 1
        or regime.short_ma_slope_lookback < 1
    ):
        raise ValueError("market_regime 的趋势观察周期必须至少为1")
    if regime.fragile_recovery_window_days < 1:
        raise ValueError("market_regime.fragile_recovery_window_days 必须至少为1")
    if regime.drawdown_lookback < regime.long_ma_period:
        raise ValueError("market_regime.drawdown_lookback 不能短于长期均线")
    if not 0 < regime.bear_drawdown_pct < 100:
        raise ValueError("market_regime.bear_drawdown_pct 必须在0到100之间")
    if not 1 <= regime.bear_confirmation_days <= regime.bear_confirmation_window:
        raise ValueError("market_regime 熊市确认天数必须落在确认窗口内")
    if regime.transition_above_ma_days < 1:
        raise ValueError("market_regime.transition_above_ma_days 必须至少为1")
    if not 0 <= regime.transition_trend_min_score <= 100:
        raise ValueError("market_regime.transition_trend_min_score 必须在0到100之间")
    if regime.transition_trend_min_raw_score < 0:
        raise ValueError("market_regime.transition_trend_min_raw_score 不能为负数")
    if regime.public_bull_confirmation_days < 1:
        raise ValueError("market_regime.public_bull_confirmation_days 必须至少为1")
    if regime.sideways_trend_min_raw_score < 0:
        raise ValueError("market_regime.sideways_trend_min_raw_score 不能为负数")
    for field_name in (
        "transition_trend_position_scale",
        "transition_range_position_scale",
        "bear_range_position_scale",
    ):
        value = float(getattr(regime, field_name))
        if not 0 <= value <= 1:
            raise ValueError(f"market_regime.{field_name} 必须在0到1之间")
    if regime.bear_stop_atr_multiple <= 0:
        raise ValueError("market_regime.bear_stop_atr_multiple 必须大于0")
    paper = cfg.paper_trading
    if paper.initial_cash <= 0:
        raise ValueError("paper_trading.initial_cash 必须大于 0")
    if not 0 < paper.risk_per_trade_pct <= 0.1:
        raise ValueError("paper_trading.risk_per_trade_pct 必须在 0~0.1")
    if not 0 < paper.max_position_pct <= 1:
        raise ValueError("paper_trading.max_position_pct 必须在 0~1")
    if paper.max_positions < 1:
        raise ValueError("paper_trading.max_positions 必须至少为 1")
    if not 0 <= paper.tp1_exit_pct < 1:
        raise ValueError("paper_trading.tp1_exit_pct 必须在0（含）和1之间")
    if paper.breakeven_trigger_r <= 0:
        raise ValueError("paper_trading.breakeven_trigger_r 必须大于0")
    if not 0 <= paper.hard_stop_loss_pct < 100:
        raise ValueError("paper_trading.hard_stop_loss_pct 必须在0（含）到100（不含）之间")
    if paper.hard_stop_atr_multiple < 0:
        raise ValueError("paper_trading.hard_stop_atr_multiple 不能为负数")
    if not paper.strategy_profile.strip():
        raise ValueError("paper_trading.strategy_profile 不能为空")
    if paper.ma_trailing_period < 2:
        raise ValueError("paper_trading.ma_trailing_period 必须至少为2")
    try:
        datetime.strptime(paper.ma_trailing_checkpoint, "%H:%M")
    except ValueError as exc:
        raise ValueError("paper_trading.ma_trailing_checkpoint 必须是HH:MM") from exc
    if paper.ma_trailing_activation != "tp1":
        raise ValueError("paper_trading.ma_trailing_activation 当前只支持tp1")


def _known_kwargs(cls: type, raw: dict[str, Any], *, exclude: set[str] | None = None) -> dict[str, Any]:
    names = set(cls.__dataclass_fields__) - (exclude or set())
    return {k: v for k, v in raw.items() if k in names}
