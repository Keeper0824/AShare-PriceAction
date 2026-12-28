from __future__ import annotations

from collections.abc import Iterable
import json
import math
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
    idle_cash_sweep_enabled: bool = False
    idle_cash_sweep_symbol: str = "511880"
    idle_cash_sweep_friction_bps: float = 20.0
    idle_cash_sweep_fallback_ann_pct: float = 1.5
    bear_sleeve_preset: str = "dual_cppi_v5"
    etf_slippage_bps: float = 3.0
    etf_commission_rate: float = 0.0001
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


def _require_finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限数值，收到：{value!r}")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} 必须为有限数值，收到：{value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} 必须为有限数值，收到：{value!r}")
    return num


def _require_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} 必须为布尔值，收到：{value!r}")
    return value


def _require_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须为整数，收到：{value!r}")
    return value


def _require_str(name: str, value: Any, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} 必须为字符串，收到：{value!r}")
    if non_empty and not value.strip():
        raise ValueError(f"{name} 不能为空")
    return value


def _require_path_str(name: str, value: Any, *, non_empty: bool = False) -> str:
    if isinstance(value, Path):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"{name} 必须为字符串或路径，收到：{value!r}")
    if non_empty and not text.strip():
        raise ValueError(f"{name} 不能为空")
    return text


def _coerce_str_sequence(name: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray, dict)) or not isinstance(value, Iterable):
        raise ValueError(f"{name} 必须为字符串列表或元组，收到：{value!r}")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"{name} 的元素必须为字符串，收到：{item!r}")
        out.append(item)
    return tuple(out)


def _require_optional_dict(name: str, value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} 必须为字典或 null，收到：{value!r}")
    return dict(value)


def config_from_dict(raw: dict[str, Any]) -> AppConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"配置根对象必须为字典，收到：{raw!r}")
    rule_raw = _require_optional_dict("rules", raw.get("rules"))
    if "strategies" in rule_raw:
        rule_raw["strategies"] = _coerce_str_sequence("rules.strategies", rule_raw["strategies"])
    rules = RuleSettings(**_known_kwargs(RuleSettings, rule_raw))
    market_raw = _require_optional_dict("market_scan", raw.get("market_scan"))
    market_scan = MarketScanSettings(**_known_kwargs(MarketScanSettings, market_raw))
    regime_raw = _require_optional_dict("market_regime", raw.get("market_regime"))
    market_regime = MarketRegimeSettings(
        **_known_kwargs(MarketRegimeSettings, regime_raw)
    )
    paper_raw = _require_optional_dict("paper_trading", raw.get("paper_trading"))
    paper_trading = PaperTradingSettings(**_known_kwargs(PaperTradingSettings, paper_raw))
    app_raw = dict(raw)
    app_raw.pop("rules", None)
    app_raw.pop("market_scan", None)
    app_raw.pop("market_regime", None)
    app_raw.pop("paper_trading", None)
    if "watchlist" in app_raw:
        app_raw["watchlist"] = _coerce_str_sequence("watchlist", app_raw["watchlist"])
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
    _coerce_str_sequence("watchlist", cfg.watchlist)
    _coerce_str_sequence("rules.strategies", cfg.rules.strategies)
    _require_bool("closed_bars_only", cfg.closed_bars_only)
    _require_bool("beep_on_opportunity", cfg.beep_on_opportunity)
    _require_path_str("reports_dir", cfg.reports_dir, non_empty=True)
    _require_str("profile", cfg.profile, non_empty=True)
    _require_bool("rules.use_volume_factor", cfg.rules.use_volume_factor)
    _require_bool("rules.dynamic_targets_by_quality", cfg.rules.dynamic_targets_by_quality)
    _require_bool("market_scan.exclude_st", cfg.market_scan.exclude_st)
    _require_bool("market_scan.exclude_new", cfg.market_scan.exclude_new)
    _require_bool("market_scan.long_only", cfg.market_scan.long_only)
    _require_bool("market_scan.exclude_price_limits", cfg.market_scan.exclude_price_limits)
    _require_bool("market_scan.rescan_same_bar", cfg.market_scan.rescan_same_bar)
    _require_bool("market_regime.enabled", cfg.market_regime.enabled)
    _require_bool("market_regime.entry_ma_filter_enabled", cfg.market_regime.entry_ma_filter_enabled)
    _require_bool("market_regime.bear_exit_profitable_positions", cfg.market_regime.bear_exit_profitable_positions)
    _require_bool("market_regime.public_bull_require_ma60_up", cfg.market_regime.public_bull_require_ma60_up)
    _require_bool("paper_trading.strict_switch_protection", cfg.paper_trading.strict_switch_protection)
    _require_bool("paper_trading.chinext_enabled", cfg.paper_trading.chinext_enabled)
    _require_bool("paper_trading.star_market_enabled", cfg.paper_trading.star_market_enabled)
    _require_bool("paper_trading.enforce_t1", cfg.paper_trading.enforce_t1)
    _require_bool("paper_trading.ma_trailing_enabled", cfg.paper_trading.ma_trailing_enabled)
    _require_bool("paper_trading.ma_trailing_replace_tp2", cfg.paper_trading.ma_trailing_replace_tp2)
    _require_bool("paper_trading.idle_cash_sweep_enabled", cfg.paper_trading.idle_cash_sweep_enabled)
    if not isinstance(cfg.timeframe, str) or cfg.timeframe not in SUPPORTED_TIMEFRAMES:
        raise ValueError(f"不支持周期 {cfg.timeframe!r}，可选：{SUPPORTED_TIMEFRAMES}")
    if cfg.confirmation_timeframe is not None and (
        not isinstance(cfg.confirmation_timeframe, str)
        or cfg.confirmation_timeframe not in SUPPORTED_TIMEFRAMES
    ):
        raise ValueError(f"不支持确认周期 {cfg.confirmation_timeframe!r}")
    min_bars = _require_int("rules.min_bars", cfg.rules.min_bars)
    if min_bars < 2:
        raise ValueError("rules.min_bars 必须为不少于 2 的整数")
    range_lookback = _require_int("rules.range_lookback", cfg.rules.range_lookback)
    if range_lookback < 1:
        raise ValueError("rules.range_lookback 必须为不少于 1 的整数")
    if _require_finite("request_delay_seconds", cfg.request_delay_seconds) < 0:
        raise ValueError("request_delay_seconds 必须为非负有限数值")
    if _require_int("poll_seconds", cfg.poll_seconds) < 0:
        raise ValueError("poll_seconds 必须为非负整数")
    if not isinstance(cfg.adjust, str) or cfg.adjust not in ("qfq", "hfq", "none", ""):
        raise ValueError(
            f"不支持的复权方式 {cfg.adjust!r}，可选：('qfq', 'hfq', 'none', '')"
        )
    if _require_int("bars", cfg.bars) < min_bars:
        raise ValueError("bars 不能小于 rules.min_bars")
    if not 0 <= _require_int("rules.min_trade_score", cfg.rules.min_trade_score) <= 100:
        raise ValueError("min_trade_score 必须在 0~100")
    if not 0 <= _require_int("rules.watch_score", cfg.rules.watch_score) <= 100:
        raise ValueError("watch_score 必须在 0~100")
    min_rr = _require_finite("rules.min_rr", cfg.rules.min_rr)
    if min_rr < 1:
        raise ValueError("min_rr 必须至少为 1")
    if _require_finite("rules.stop_atr_buffer", cfg.rules.stop_atr_buffer) < 0:
        raise ValueError("rules.stop_atr_buffer 不能小于0")
    if _require_finite("rules.breakout_atr_buffer", cfg.rules.breakout_atr_buffer) < 0:
        raise ValueError("rules.breakout_atr_buffer 不能小于0")
    if _require_finite("rules.max_signal_bar_atr", cfg.rules.max_signal_bar_atr) <= 0:
        raise ValueError("rules.max_signal_bar_atr 必须大于0")
    if not 0 < _require_finite("rules.range_edge_fraction", cfg.rules.range_edge_fraction) <= 0.5:
        raise ValueError("rules.range_edge_fraction 必须在 (0, 0.5] 之间")
    trend_thresh = _require_finite("rules.trend_score_threshold", cfg.rules.trend_score_threshold)
    strong_thresh = _require_finite("rules.strong_trend_score", cfg.rules.strong_trend_score)
    if trend_thresh < 0 or strong_thresh < trend_thresh:
        raise ValueError("rules.strong_trend_score 必须不少于 rules.trend_score_threshold 且非负")
    for prefix in ("trend", "breakout"):
        target1 = _require_finite(
            f"rules.{prefix}_target1_r", getattr(cfg.rules, f"{prefix}_target1_r")
        )
        target2 = _require_finite(
            f"rules.{prefix}_target2_r", getattr(cfg.rules, f"{prefix}_target2_r")
        )
        if target1 < min_rr:
            raise ValueError(f"{prefix}_target1_r 不能小于 min_rr")
        if target2 <= target1:
            raise ValueError(f"{prefix}_target2_r 必须大于 {prefix}_target1_r")
    if _require_finite("rules.volume_expanding_ratio", cfg.rules.volume_expanding_ratio) <= 1:
        raise ValueError("volume_expanding_ratio 必须大于1")
    if not 0 < _require_finite("rules.volume_shrinking_ratio", cfg.rules.volume_shrinking_ratio) < 1:
        raise ValueError("volume_shrinking_ratio 必须在0和1之间")
    mid_q = _require_int("rules.dynamic_target_mid_quality", cfg.rules.dynamic_target_mid_quality)
    high_q = _require_int("rules.dynamic_target_high_quality", cfg.rules.dynamic_target_high_quality)
    if not 0 <= mid_q < high_q <= 100:
        raise ValueError("动态目标质量阈值必须满足 0<=mid<high<=100")
    target_r_base = _require_finite("rules.target_r_base", cfg.rules.target_r_base)
    target_r_boost = _require_finite("rules.target_r_boost", cfg.rules.target_r_boost)
    if target_r_base < min_rr:
        raise ValueError("target_r_base 不能小于 min_rr")
    if target_r_boost <= target_r_base:
        raise ValueError("target_r_boost 必须大于 target_r_base")
    if not isinstance(cfg.rules.trend_stop_mode, str) or cfg.rules.trend_stop_mode not in {
        "recent_extreme",
        "structure",
    }:
        raise ValueError("trend_stop_mode 只能是 recent_extreme 或 structure")
    if not isinstance(cfg.rules.trade_score_mode, str) or cfg.rules.trade_score_mode not in {
        "legacy",
        "raw_legacy",
        "strict_v2",
    }:
        raise ValueError("trade_score_mode 只能是 legacy、raw_legacy 或 strict_v2")
    if _require_finite("rules.structure_stop_atr_buffer", cfg.rules.structure_stop_atr_buffer) < 0:
        raise ValueError("structure_stop_atr_buffer 不能小于0")
    if _require_finite("rules.range_rotation_min_rr", cfg.rules.range_rotation_min_rr) < 1:
        raise ValueError("range_rotation_min_rr 必须至少为1")
    rr_min_q = _require_int(
        "rules.range_rotation_min_signal_quality",
        cfg.rules.range_rotation_min_signal_quality,
    )
    rr_max_q = _require_int(
        "rules.range_rotation_max_signal_quality",
        cfg.rules.range_rotation_max_signal_quality,
    )
    if not (0 <= rr_min_q <= rr_max_q <= 100):
        raise ValueError("区间轮动信号质量上下限无效")
    rr_min_dd = _require_finite(
        "rules.range_rotation_min_drawdown_atr", cfg.rules.range_rotation_min_drawdown_atr
    )
    rr_max_dd = _require_finite(
        "rules.range_rotation_max_drawdown_atr", cfg.rules.range_rotation_max_drawdown_atr
    )
    if not (0 <= rr_min_dd < rr_max_dd):
        raise ValueError("区间轮动回撤ATR上下限无效")
    rr_min_vol = _require_finite(
        "rules.range_rotation_min_volume_ratio", cfg.rules.range_rotation_min_volume_ratio
    )
    rr_max_vol = _require_finite(
        "rules.range_rotation_max_volume_ratio", cfg.rules.range_rotation_max_volume_ratio
    )
    if not (0 < rr_min_vol < rr_max_vol):
        raise ValueError("区间轮动量比上下限无效")
    rr_min_rev = _require_finite(
        "rules.range_rotation_min_reversal_pct", cfg.rules.range_rotation_min_reversal_pct
    )
    rr_max_rev = _require_finite(
        "rules.range_rotation_max_reversal_pct", cfg.rules.range_rotation_max_reversal_pct
    )
    if not (0 <= rr_min_rev < rr_max_rev < 9.7):
        raise ValueError("区间轮动反转日涨幅上下限无效")
    if not 0 <= _require_int(
        "rules.leader_breakout_min_signal_quality",
        cfg.rules.leader_breakout_min_signal_quality,
    ) <= 100:
        raise ValueError("leader_breakout_min_signal_quality 必须在0~100")
    lb_min_vol = _require_finite(
        "rules.leader_breakout_min_volume_ratio", cfg.rules.leader_breakout_min_volume_ratio
    )
    lb_max_vol = _require_finite(
        "rules.leader_breakout_max_volume_ratio", cfg.rules.leader_breakout_max_volume_ratio
    )
    if not (0 < lb_min_vol < lb_max_vol):
        raise ValueError("龙头突破量比上下限无效")
    lb_min_sig = _require_finite(
        "rules.leader_breakout_min_signal_pct", cfg.rules.leader_breakout_min_signal_pct
    )
    lb_max_sig = _require_finite(
        "rules.leader_breakout_max_signal_pct", cfg.rules.leader_breakout_max_signal_pct
    )
    if not (0 <= lb_min_sig < lb_max_sig < 9.7):
        raise ValueError("龙头突破信号日涨幅上下限无效")
    _require_finite(
        "rules.leader_breakout_min_return_5d_pct",
        cfg.rules.leader_breakout_min_return_5d_pct,
    )
    _require_finite(
        "rules.leader_breakout_min_return_20d_pct",
        cfg.rules.leader_breakout_min_return_20d_pct,
    )
    if _require_finite(
        "rules.leader_breakout_max_extension_atr",
        cfg.rules.leader_breakout_max_extension_atr,
    ) <= 0:
        raise ValueError("leader_breakout_max_extension_atr 必须大于0")

    if _require_int("market_scan.top_n", cfg.market_scan.top_n) < 1:
        raise ValueError("market_scan.top_n 必须至少为 1")
    if (
        not isinstance(cfg.market_scan.timeframe, str)
        or cfg.market_scan.timeframe not in SUPPORTED_TIMEFRAMES
    ):
        raise ValueError(f"不支持全市场扫描周期 {cfg.market_scan.timeframe!r}")
    if _require_int("market_scan.interval_seconds", cfg.market_scan.interval_seconds) < 3:
        raise ValueError("market_scan.interval_seconds 不能小于 3 秒")
    if not 1 <= _require_int("market_scan.workers", cfg.market_scan.workers) <= 64:
        raise ValueError("market_scan.workers 必须在 1~64")
    if _require_finite("market_scan.min_amount", cfg.market_scan.min_amount) < 0:
        raise ValueError("market_scan.min_amount 不能为负数")
    if _require_int("market_scan.confirmation_limit", cfg.market_scan.confirmation_limit) < 0:
        raise ValueError("market_scan.confirmation_limit 不能为负数")
    if _require_finite(
        "market_scan.universe_cache_hours", cfg.market_scan.universe_cache_hours
    ) < 0:
        raise ValueError("market_scan.universe_cache_hours 不能为负数")
    if _require_int("market_scan.min_raw_trade_score", cfg.market_scan.min_raw_trade_score) < 0:
        raise ValueError("market_scan.min_raw_trade_score 不能为负数")

    regime = cfg.market_regime
    _require_str("market_regime.proxy", regime.proxy, non_empty=True)
    if _require_int("market_regime.entry_ma_period", regime.entry_ma_period) < 2:
        raise ValueError("market_regime.entry_ma_period 必须至少为2")
    long_ma = _require_int("market_regime.long_ma_period", regime.long_ma_period)
    normal_ma = _require_int("market_regime.normal_ma_period", regime.normal_ma_period)
    if long_ma < 20 or normal_ma < 20:
        raise ValueError("market_regime 的均线周期不能小于20")
    if (
        _require_int("market_regime.long_ma_slope_lookback", regime.long_ma_slope_lookback) < 1
        or _require_int("market_regime.normal_ma_slope_lookback", regime.normal_ma_slope_lookback) < 1
        or _require_int("market_regime.short_ma_slope_lookback", regime.short_ma_slope_lookback) < 1
    ):
        raise ValueError("market_regime 的趋势观察周期必须至少为1")
    if _require_int("market_regime.fragile_recovery_window_days", regime.fragile_recovery_window_days) < 1:
        raise ValueError("market_regime.fragile_recovery_window_days 必须至少为1")
    if _require_int("market_regime.drawdown_lookback", regime.drawdown_lookback) < long_ma:
        raise ValueError("market_regime.drawdown_lookback 不能短于长期均线")
    if not 0 < _require_finite("market_regime.bear_drawdown_pct", regime.bear_drawdown_pct) < 100:
        raise ValueError("market_regime.bear_drawdown_pct 必须在0到100之间")
    bear_win = _require_int("market_regime.bear_confirmation_window", regime.bear_confirmation_window)
    bear_days = _require_int("market_regime.bear_confirmation_days", regime.bear_confirmation_days)
    if not 1 <= bear_days <= bear_win:
        raise ValueError("market_regime 熊市确认天数必须落在确认窗口内")
    if _require_int("market_regime.transition_above_ma_days", regime.transition_above_ma_days) < 1:
        raise ValueError("market_regime.transition_above_ma_days 必须至少为1")
    if not 0 <= _require_int(
        "market_regime.transition_trend_min_score", regime.transition_trend_min_score
    ) <= 100:
        raise ValueError("market_regime.transition_trend_min_score 必须在0到100之间")
    if _require_int(
        "market_regime.transition_trend_min_raw_score", regime.transition_trend_min_raw_score
    ) < 0:
        raise ValueError("market_regime.transition_trend_min_raw_score 不能为负数")
    if _require_int(
        "market_regime.public_bull_confirmation_days", regime.public_bull_confirmation_days
    ) < 1:
        raise ValueError("market_regime.public_bull_confirmation_days 必须至少为1")
    _require_finite(
        "market_regime.public_bull_min_ma20_slope5_pct",
        regime.public_bull_min_ma20_slope5_pct,
    )
    _require_finite(
        "market_regime.public_bull_min_return20_pct",
        regime.public_bull_min_return20_pct,
    )
    if _require_int(
        "market_regime.sideways_trend_min_raw_score", regime.sideways_trend_min_raw_score
    ) < 0:
        raise ValueError("market_regime.sideways_trend_min_raw_score 不能为负数")
    for field_name in (
        "transition_trend_position_scale",
        "transition_range_position_scale",
        "bear_range_position_scale",
    ):
        value = _require_finite(f"market_regime.{field_name}", getattr(regime, field_name))
        if not 0 <= value <= 1:
            raise ValueError(f"market_regime.{field_name} 必须在0到1之间")
    if _require_finite("market_regime.bear_stop_atr_multiple", regime.bear_stop_atr_multiple) <= 0:
        raise ValueError("market_regime.bear_stop_atr_multiple 必须大于0")

    paper = cfg.paper_trading
    if _require_finite("paper_trading.initial_cash", paper.initial_cash) <= 0:
        raise ValueError("paper_trading.initial_cash 必须大于 0")
    _require_str("paper_trading.database_path", paper.database_path, non_empty=True)
    if not 0 < _require_finite("paper_trading.risk_per_trade_pct", paper.risk_per_trade_pct) <= 0.1:
        raise ValueError("paper_trading.risk_per_trade_pct 必须在 0~0.1")
    if not 0 < _require_finite("paper_trading.max_position_pct", paper.max_position_pct) <= 1:
        raise ValueError("paper_trading.max_position_pct 必须在 0~1")
    if _require_int("paper_trading.max_positions", paper.max_positions) < 1:
        raise ValueError("paper_trading.max_positions 必须至少为 1")
    if not 0 <= _require_finite("paper_trading.commission_rate", paper.commission_rate) < 0.5:
        raise ValueError("paper_trading.commission_rate 必须在 [0, 0.5) 之间")
    if _require_finite("paper_trading.min_commission", paper.min_commission) < 0:
        raise ValueError("paper_trading.min_commission 不能为负数")
    if not 0 <= _require_finite("paper_trading.stamp_duty_rate", paper.stamp_duty_rate) < 0.5:
        raise ValueError("paper_trading.stamp_duty_rate 必须在 [0, 0.5) 之间")
    if not 0 <= _require_finite("paper_trading.slippage_bps", paper.slippage_bps) <= 5000:
        raise ValueError("paper_trading.slippage_bps 必须在 0~5000 之间")
    if not 0 <= _require_finite("paper_trading.tp1_exit_pct", paper.tp1_exit_pct) < 1:
        raise ValueError("paper_trading.tp1_exit_pct 必须在0（含）和1之间")
    if _require_finite("paper_trading.breakeven_trigger_r", paper.breakeven_trigger_r) <= 0:
        raise ValueError("paper_trading.breakeven_trigger_r 必须大于0")
    if not 0 <= _require_finite("paper_trading.hard_stop_loss_pct", paper.hard_stop_loss_pct) < 100:
        raise ValueError("paper_trading.hard_stop_loss_pct 必须在0（含）到100（不含）之间")
    if _require_finite("paper_trading.hard_stop_atr_multiple", paper.hard_stop_atr_multiple) < 0:
        raise ValueError("paper_trading.hard_stop_atr_multiple 不能为负数")
    _require_str("paper_trading.strategy_profile", paper.strategy_profile, non_empty=True)
    _require_str("paper_trading.bear_sleeve_preset", paper.bear_sleeve_preset, non_empty=True)
    _require_str("paper_trading.idle_cash_sweep_symbol", paper.idle_cash_sweep_symbol, non_empty=True)
    if not 0 <= _require_finite(
        "paper_trading.idle_cash_sweep_friction_bps", paper.idle_cash_sweep_friction_bps
    ) <= 5000:
        raise ValueError("paper_trading.idle_cash_sweep_friction_bps 必须在 0~5000 之间")
    if not 0 <= _require_finite(
        "paper_trading.idle_cash_sweep_fallback_ann_pct", paper.idle_cash_sweep_fallback_ann_pct
    ) <= 100:
        raise ValueError("paper_trading.idle_cash_sweep_fallback_ann_pct 必须在 0~100 之间")
    if not 0 <= _require_finite("paper_trading.etf_slippage_bps", paper.etf_slippage_bps) <= 5000:
        raise ValueError("paper_trading.etf_slippage_bps 必须在 0~5000 之间")
    if not 0 <= _require_finite("paper_trading.etf_commission_rate", paper.etf_commission_rate) <= 0.01:
        raise ValueError("paper_trading.etf_commission_rate 必须在0到0.01之间")
    if _require_int("paper_trading.ma_trailing_period", paper.ma_trailing_period) < 2:
        raise ValueError("paper_trading.ma_trailing_period 必须至少为2")
    checkpoint = _require_str(
        "paper_trading.ma_trailing_checkpoint", paper.ma_trailing_checkpoint, non_empty=True
    )
    try:
        datetime.strptime(checkpoint, "%H:%M")
    except ValueError as exc:
        raise ValueError("paper_trading.ma_trailing_checkpoint 必须是HH:MM") from exc
    if (
        not isinstance(paper.ma_trailing_activation, str)
        or paper.ma_trailing_activation != "tp1"
    ):
        raise ValueError("paper_trading.ma_trailing_activation 当前只支持tp1")


def _known_kwargs(cls: type, raw: dict[str, Any], *, exclude: set[str] | None = None) -> dict[str, Any]:
    names = set(cls.__dataclass_fields__) - (exclude or set())
    return {k: v for k, v in raw.items() if k in names}
