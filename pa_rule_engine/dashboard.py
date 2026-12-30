from __future__ import annotations

import copy
import hashlib
import inspect
import json
import math
import mimetypes
import socket
import os
import sqlite3
import threading
import time
import traceback
import unicodedata
import webbrowser
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, is_dataclass, replace
from datetime import date, datetime, time as dt_time, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from urllib.parse import parse_qs, unquote, urlparse

from .activity_overlay import (
    ACTIVITY_ANNUAL_LIMIT_UPS,
    ACTIVITY_BASE_MULTIPLIER,
    ACTIVITY_HEAT_TOP_N,
    ACTIVITY_HOT_MULTIPLIER,
    ACTIVITY_MAX_MULTIPLIER,
    ACTIVITY_PEER_CONFIRMED_MULTIPLIER,
    ACTIVITY_RECENT_LIMIT_UPS,
    ACTIVITY_STRONG_BULL_MULTIPLIER,
    COMBINED_SIZING_MAX_MULTIPLIER,
    VOLUME_SURGE_BASELINE_DAYS,
    VOLUME_SURGE_MINIMUM_DAYS,
    VOLUME_SURGE_MULTIPLE,
    VOLUME_SURGE_RECENT_DAYS,
    VOLUME_SURGE_SIZING_MULTIPLIER,
    compute_activity_overlays,
    compute_peer_strength,
    needs_extended_annual_history,
)
from .bear_cash_sleeve import (
    BearCashSleeveConfig,
    BearSleeveDecision,
    evaluate_bear_cash_sleeve,
    get_bear_sleeve_preset,
)
from .bear_defensive_etf import (
    BearDefensiveEtfConfig,
    DEFENSIVE_ETF_SUB_SLEEVE,
    compute_defensive_etf_weights,
    plan_defensive_etf_rebalance,
)
from .cash_sweep import compute_cash_sweep_daily_rate
from .config import AppConfig
from .background_checks import BackgroundChecks, readable_error
from .data import DataError, normalize_symbol
from .execution_guards import price_band, price_tick
from .dragon_ultrashort import (
    DEFAULT_DRAGON_CONFIG,
    DragonDecision,
    DragonUltrashortConfig,
    evaluate_dragon_ultrashort,
)
from .exit_overlays import (
    TREND_PROFIT_TRAIL_ACTIVATE_PCT,
    TREND_PROFIT_TRAIL_GIVEBACK_PCT,
    VOLUME_STAGNATION_BASELINE_DAYS,
    VOLUME_STAGNATION_MAX_CLOSE_LOCATION,
    VOLUME_STAGNATION_MAX_RETURN_PCT,
    VOLUME_STAGNATION_MIN_GAIN_PCT,
    VOLUME_STAGNATION_MIN_HIGH_RETURN_PCT,
    VOLUME_STAGNATION_MIN_RETURN_PCT,
    VOLUME_STAGNATION_MULTIPLE,
)
from .concept_archive import archive_daily_concepts
from . import corporate_actions as _corporate_actions_mod
from .corporate_actions import sync_broker_corporate_actions
from .live_audit import LiveAuditRecorder, _sanitize_audit_json, reconcile_live_day, seal_close_inputs

_DEFAULT_SYNC_BROKER_CORPORATE_ACTIONS = sync_broker_corporate_actions
_REAL_RECONCILE_LIVE_DAY = reconcile_live_day
_SUPPORTED_ANALYZE_TIMEFRAMES = frozenset({"1d", "60m", "30m", "15m", "5m"})


def _to_cn_naive_dt(dt_val: datetime) -> datetime:
    return (
        dt_val.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        if dt_val.tzinfo is not None
        else dt_val
    )


def _parse_cn_naive_dt(raw: Any) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return _to_cn_naive_dt(raw)
    try:
        s = str(raw).strip().replace(" ", "T")
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return _to_cn_naive_dt(dt)
    except ValueError:
        return None


def _safe_finite_float(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool):
        return default
    try:
        out = float(val)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _is_st_name(name: Any) -> bool:
    return "ST" in "".join(unicodedata.normalize("NFKC", str(name or "")).upper().split())


def _crossed_postclose_cn(dt_val: datetime, trading_day: date) -> bool:
    dt_cn = _to_cn_naive_dt(dt_val)
    return bool(
        dt_cn.date() > trading_day
        or (dt_cn.date() == trading_day and dt_cn.hour >= 15)
    )


def _is_cn_midday_lunch_break(dt_val: datetime) -> bool:
    """F17: Microsecond-accurate CN midday lunch break `(11:30:00.000000, 13:00:00.000000)`
    matching `realtime.order_matching_session_open` and `open_sentiment_window_open`."""
    dt_cn = _to_cn_naive_dt(dt_val)
    return bool(
        is_cn_trading_day(dt_cn.date())
        and (11, 30, 0, 0)
        < (dt_cn.hour, dt_cn.minute, dt_cn.second, dt_cn.microsecond)
        < (13, 0, 0, 0)
    )


def _dash_cn_now() -> datetime:
    """Host-TZ-independent Asia/Shanghai naive clock (honors test monkeypatches on `dashboard.datetime`)."""
    return cn_now_naive(datetime)


@contextmanager
def _pinned_audit_clock() -> Iterator[tuple[datetime, datetime]]:
    """R9-C6: Sample execution clock INSIDE `_live_audit_lock` and pin `replay_time` when unset.

    Ensures SQLite timestamps (`created_at`/`order_admitted_at`/`cancelled_at`) and recorded
    `external_action.occurred_at` match identically even across `14:59:59 -> 15:00:00`, while
    preserving any caller/test-controlled `replay_time` verbatim.
    """
    existing_rt = replay_time.get()
    now_exec = existing_rt if existing_rt is not None else _dash_cn_now()
    now_exec_cn = _to_cn_naive_dt(now_exec)
    tok = replay_time.set(now_exec) if existing_rt is None else None
    try:
        yield now_exec, now_exec_cn
    finally:
        if tok is not None:
            replay_time.reset(tok)


_IN_REALTIME_TICK_F8: ContextVar[bool] = ContextVar("pa_in_realtime_tick_f8", default=False)
_RT_F8_MUTATIONS: ContextVar[list[dict[str, Any]] | None] = ContextVar("pa_rt_f8_mutations", default=None)


def _supports_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False
from .market import (
    MarketScanResult,
    MarketWideScanner,
    RankedOpportunity,
    TREND_MIN_MARKET_CAP_CNY,
    _fresh_snapshot_from_fetch,
)
from .market_feeds import (
    ResilientKlineProvider,
    ResilientRealtimeProvider,
    ResilientUniverseProvider,
    _is_quote_offhours_sane,
    _quote_fields_within_band,
    is_quote_matching_valid,
    is_quote_postclose_valid,
    cumulative_vwap,
    valid_close_mark,
    qualified_symbol,
    validate_bars,
)
from .market_regime import A500SlowRegime, order_policy, unknown_state
from .open_sentiment_brake import (
    DEFAULT_F8_CONFIG,
    OpenSentimentBrakeConfig,
    breadth_rows_consistent_with_top7,
    combine_open_sentiment_snapshot,
    evaluate_top7_open,
    extract_top7_turnover_watchlist,
    fetch_mainboard_open_breadth,
    is_valid_f8_timestamp,
    watchlist_fingerprint,
)
from .paper_broker import (
    CROWDING_MAX_POSITIONS,
    SMALL_CAP_EQUAL_SLOT_ALLOC_PCT,
    TREND_EQUAL_SLOT_ALLOC_PCT,
    PaperBroker,
    PaperTradingError,
    _broker_symbol,
    _trading_days_between,
    is_t0_etf_symbol,
    replay_time,
)
from .regulatory_guard import evaluate_regulatory_guard
from .portfolio_router import (
    CASH,
    CROWDING,
    FROZEN_PARAMETERS,
    NEW_BOARD_TREND_POSITION_SCALE,
    ROUTER_HISTORY_REPLAY_DAYS,
    ROUTER_HISTORY_STATE_VERSION,
    ROUTED_STRATEGIES,
    SMALL_REVERSAL,
    STRICT_CASH_GATE_PROFILE,
    CrossSectionMetrics,
    StrictSingleCashGateRouter,
    compute_cross_section_metrics,
    new_board_trend_overlay_allowed,
    select_portfolio_symbols,
    crowding_liquidity_top50,
)
from .realtime import (
    EastMoneyRealtimeProvider,
    RealtimeQuote,
    cn_now_naive,
    is_cn_trading_day,
    is_stock_closing_call_auction,
    market_status,
    next_cn_trading_day,
    open_sentiment_window_open,
    order_matching_session_open,
    prev_cn_trading_day,
)
from .report import write_market_scan_report
from .service import AnalysisService
from .strategy_router import (
    ACTIVE_MANUAL_STRATEGIES,
    BEAR_CASH_SLEEVE,
    COMPONENT_STRATEGY_SPECS,
    DRAGON_ULTRASHORT,
    FAST_BREAKOUT,
    MANUAL_STRATEGIES,
    RANGE_ROTATION,
    SELECTABLE_STRATEGIES,
    STRICT_SINGLE_CASH_GATE,
    STRATEGY_SPECS,
    TREND,
    classify_strategy_environment,
    public_market_state,
    strategy_config,
    trend_public_style_gate,
)
from .models import StrategyCandidate, TradePlan
from .universe import (
    EquitySnapshot,
    _bare_symbol_code,
    is_chinext_symbol,
    is_main_board_symbol,
    is_star_market_symbol,
)


def _serialize_audit_bar(bar: Any) -> dict[str, Any]:
    return {
        "time": bar.time.isoformat(timespec="seconds"),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "volume": float(bar.volume),
        "amount": float(bar.amount),
        "closed": bool(getattr(bar, "closed", True)),
    }


def _compact_audit_histories(
    bars_map: Mapping[str, Sequence[Any]],
    held_symbols: Iterable[str],
    *,
    max_bars: int = 260,
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for sym in sorted({str(s) for s in held_symbols if str(s).strip()}):
        bars = bars_map.get(sym) or bars_map.get(normalize_symbol(sym)) or ()
        out[sym] = [_serialize_audit_bar(b) for b in tuple(bars)[-max_bars:]]
    return out


def _compact_audit_fetches(
    fetches_map: Mapping[str, Any],
    held_symbols: Iterable[str],
    *,
    max_bars: int = 260,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for sym in sorted({str(s) for s in held_symbols if str(s).strip()}):
        fr = fetches_map.get(sym) or fetches_map.get(normalize_symbol(sym))
        if fr is None:
            continue
        bars = tuple(getattr(fr, "bars", ()) or ())
        out[sym] = {
            "name": str(getattr(fr, "name", None) or sym),
            "timeframe": str(getattr(fr, "timeframe", None) or "1d"),
            "source": str(getattr(fr, "source", None) or "audit"),
            "qualified_symbol": str(getattr(fr, "qualified_symbol", None) or ""),
            "bars": [_serialize_audit_bar(b) for b in bars[-max_bars:]],
        }
    return out


def _serialize_audit_config(cfg: Any) -> dict[str, Any] | None:
    if cfg is not None and is_dataclass(cfg) and not isinstance(cfg, type):
        try:
            return asdict(cfg)
        except Exception:
            return None
    return None


def _scan_payload_digest(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


class DashboardApplication:
    def __init__(self, config: AppConfig, *, project_root: Path | None = None) -> None:
        self.base_config = config
        self.root = project_root or Path.cwd()
        self.web_root = self.root / "web"
        self.broker = PaperBroker(config.paper_trading, run_startup_reconcile=False)
        self._strategy_lock = threading.RLock()
        default_strategy = (
            STRICT_SINGLE_CASH_GATE
            if config.paper_trading.strategy_profile == STRICT_CASH_GATE_PROFILE
            else config.rules.strategies[0]
            if config.rules.strategies
            and config.rules.strategies[0] in SELECTABLE_STRATEGIES
            else TREND
        )
        stored_strategy = self.broker.get_metadata("active_strategy_key")
        installed_profile = self.broker.get_metadata("installed_router_profile")
        self.active_strategy = (
            default_strategy
            if installed_profile != STRICT_CASH_GATE_PROFILE
            and default_strategy == STRICT_SINGLE_CASH_GATE
            else stored_strategy
            if stored_strategy in SELECTABLE_STRATEGIES
            else default_strategy
        )
        raw_router_state = self.broker.get_metadata("strict_router_state")
        try:
            router_state = json.loads(raw_router_state) if raw_router_state else {}
        except json.JSONDecodeError:
            router_state = {}
        saved_route_result = router_state.get("last_result")
        if isinstance(saved_route_result, dict):
            router_state.setdefault(
                "current_route", str(saved_route_result.get("route") or CASH)
            )
            saved_route_result["parameters"] = FROZEN_PARAMETERS.__dict__
        self._portfolio_router = StrictSingleCashGateRouter(router_state)
        self._portfolio_route: dict[str, Any] = (
            dict(saved_route_result)
            if isinstance(saved_route_result, dict)
            else {
                "profile": STRICT_CASH_GATE_PROFILE,
                "available": False,
                "route": str(router_state.get("current_route") or CASH),
                "cash": str(router_state.get("current_route") or CASH) == CASH,
                "reason": str(
                    router_state.get("last_reason") or "等待全市场日K计算"
                ),
                "parameters": FROZEN_PARAMETERS.__dict__,
                "metrics": {},
            }
        )
        self.execution_strategy = (
            _effective_execution_strategy(self._portfolio_route)
            if self.active_strategy == STRICT_SINGLE_CASH_GATE
            else self.active_strategy
        )
        initial_config_key = (
            self.execution_strategy
            if self.execution_strategy in ROUTED_STRATEGIES
            or self.execution_strategy == BEAR_CASH_SLEEVE
            else TREND
        )
        self.config = strategy_config(config, initial_config_key)
        self.broker.set_metadata("active_strategy_key", self.active_strategy)
        if (
            self.active_strategy != STRICT_SINGLE_CASH_GATE
            and self.broker.get_metadata("last_manual_strategy_key") is None
        ):
            self.broker.set_metadata("last_manual_strategy_key", self.active_strategy)
        self.broker.set_metadata("installed_router_profile", STRICT_CASH_GATE_PROFILE)
        if self.broker.get_metadata("last_scan_strategy_key") is None:
            self.broker.set_metadata("last_scan_strategy_key", self.active_strategy)
        # Trading feed strictly mirrors broker 60s / non-future matching validity so stale
        # or future Tencent quotes immediately trigger Eastmoney fallback instead of being
        # accepted by the feed and silently discarded by the matcher.
        self.realtime_provider = ResilientRealtimeProvider(strict_matching=True)
        # Strictly isolated UI display provider (keeps lenient 120s/limit-lock UI rules)
        # so web page refreshes can NEVER populate or pollute the trading engine's cache.
        self.display_realtime_provider = ResilientRealtimeProvider(strict_matching=False)
        self._last_tick_symbol_warnings: list[str] = []
        self._symbol_warning_last_logged: dict[str, float] = {}
        self._live_audit = LiveAuditRecorder(
            Path(self.config.paper_trading.database_path).resolve().parent / "live_audit"
        )
        self._concept_archive_dir = (
            Path(self.config.paper_trading.database_path).resolve().parent / "concept_archive"
        )
        self._corporate_actions_enabled = True
        self._postclose_housekeeping_enabled = True
        self.analysis_service = AnalysisService(self.config, provider=ResilientKlineProvider())
        # S07: Strictly isolated daily-bar provider for UI display overlays (`_position_ma_overlay`)
        # so browsing dashboard pages can NEVER pre-warm or pollute 14:45 MA5 trading decisions!
        self.display_kline_provider = ResilientKlineProvider()
        self.scanner = MarketWideScanner(
            self.config, self.analysis_service,
            universe_provider=ResilientUniverseProvider(
                cache_path="data/a_share_universe_multisource_v1.json",
                cache_hours=self.config.market_scan.universe_cache_hours),
        )
        self._status_lock = threading.RLock()
        self._auto_sync_lock = threading.RLock()
        self._live_audit_lock = threading.RLock()
        self._reconciling_days: dict[str, threading.Event] = {}
        self._regime_fetch_lock = threading.RLock()
        self._background_checks = BackgroundChecks()
        self._scan_retry_at = 0.
        self._scan_failures = 0
        self._regime_model: A500SlowRegime | None = None
        self._a500_bars = ()
        self._regime_refreshed_at: datetime | None = None
        self._regime_state: dict[str, Any] = unknown_state(
            config.market_regime.proxy,
            "等待读取A500日K",
        )
        self._strategy_environment: dict[str, Any] = {
            "available": False,
            "label": "读取中",
            "reason": "等待读取A500策略路由数据",
            "systemic_bear": False,
            "fast_rise": False,
            "range_rotation": False,
        }
        self._portfolio_cross = _restore_cross_section_metrics(
            self.broker.get_metadata("last_scan_portfolio_cross")
        )
        self._bear_sleeve_config: BearCashSleeveConfig = get_bear_sleeve_preset(
            self.config.paper_trading.bear_sleeve_preset
        )
        self._bear_sleeve_decision: dict[str, Any] = _json_object(
            self.broker.get_metadata("bear_cash_sleeve_last_decision")
        ) or {}
        self._defensive_etf_plan: dict[str, Any] = _json_object(
            self.broker.get_metadata("bear_defensive_etf_last_plan")
        ) or {}
        self._dragon_config: DragonUltrashortConfig = DEFAULT_DRAGON_CONFIG
        self._dragon_decision: dict[str, Any] = _json_object(
            self.broker.get_metadata("dragon_ultrashort_last_decision")
        ) or {}
        self._open_sentiment_config: OpenSentimentBrakeConfig = DEFAULT_F8_CONFIG
        self.broker.set_metadata(
            "open_sentiment_brake_enabled",
            "1" if self._open_sentiment_config.enabled else "0",
        )
        self._open_sentiment_lock = threading.Lock()
        self._strategy_or_reset_gen = 0
        self._auto_pause_generation = 0
        self._hk_retry_after = 0.0
        self._open_sentiment_retry_at = 0.0
        self._open_sentiment_retry_pre_continuous = False
        _loaded_f8_snap = _json_object(
            self.broker.get_metadata("open_sentiment_brake_last")
        ) or {}
        # A10: Discard persisted F8 snapshots with missing/truncated evaluated_at so they rebuild cleanly.
        if _loaded_f8_snap and not is_valid_f8_timestamp(_loaded_f8_snap.get("evaluated_at")):
            _loaded_f8_snap = {}
        self._open_sentiment_snapshot: dict[str, Any] = _loaded_f8_snap
        self._activity_history_cache: dict[tuple[str, str], Any] = {}
        self._position_ma_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        saved_act_meta = _json_object(
            self.broker.get_metadata("last_scan_activity_overlays")
        )
        saved_act_summary = saved_act_meta.get("summary") if isinstance(saved_act_meta, dict) else None
        self._last_activity_overlay_summary: dict[str, Any] = (
            dict(saved_act_summary)
            if isinstance(saved_act_summary, dict)
            else {
                "enabled": self.active_strategy == STRICT_SINGLE_CASH_GATE,
                "as_of": None,
                "eligible": 0,
                "hot": 0,
                "base": 0,
                "history_fetch_failures": 0,
            }
        )
        self._scan_status: dict[str, Any] = {
            "running": False,
            "stage": "idle",
            "message": "等待下一次日K扫描",
            "started_at": None,
            "finished_at": None,
            "error": None,
        }
        self._rescan_after_current = False
        self._shutdown = threading.Event()
        # A restart after the intraday audit baseline must be replayed at the same
        # instant, including a subsecond admission bound for newly unlocked shares.
        with self._live_audit_lock, _pinned_audit_clock() as (startup_ts, startup_cn):
            self._recover_previous_close_marks(startup_cn)
            startup_day = startup_cn.date().isoformat()
            if not self._in_postclose_audit_gap(startup_day, startup_ts):
                before = self._capture_live_audit_pre_external(startup_day) if startup_cn.hour < 15 else None
                if self.broker.reconcile_startup_orders(startup_cn.date()) and startup_cn.hour < 15:
                    self._record_live_audit_external_action(
                        "reconcile_startup_orders", {}, occurred_at=startup_ts, pre_state=before
                    )
        # N59: Safely recover an uncommitted published scan on startup if auto trading is ON
        # and the matching published report is already on disk (no blocking network scan in __init__).
        try:
            if self._is_auto_enabled() and self._has_uncommitted_published_scan():
                self._recover_uncommitted_published_scan(allow_rescan=False)
        except Exception:
            pass
        self._background_checks.launch("市场状态", self._checked_market_regime, interval=900.)
        self._scheduler = threading.Thread(
            target=self._scheduler_loop, name="paper-auto-scheduler", daemon=True
        )
        self._scheduler.start()

    def _is_auto_enabled(self) -> bool:
        if hasattr(self.broker, "is_auto_enabled"):
            try:
                return bool(self.broker.is_auto_enabled())
            except Exception:
                pass
        if hasattr(self.broker, "dashboard_state"):
            try:
                return bool(self.broker.dashboard_state()["account"]["auto_enabled"])
            except Exception:
                pass
        return False

    def _has_uncommitted_published_scan(self) -> bool:
        broker = getattr(self, "broker", None)
        if broker is None:
            return False
        if hasattr(broker, "has_uncommitted_published_scan"):
            try:
                return bool(broker.has_uncommitted_published_scan())
            except Exception:
                pass
        if not hasattr(broker, "get_metadata"):
            return False
        pub_b = str(broker.get_metadata("published_scan_batch") or "").strip()
        com_b = str(broker.get_metadata("last_committed_scan_batch") or "").strip()
        return bool(pub_b and pub_b != com_b)

    def _published_report_matches_batch(
        self, saved_scan: Mapping[str, Any], pub_batch: str
    ) -> bool:
        if not pub_batch or not isinstance(saved_scan, Mapping):
            return False
        if saved_scan.get("scan_status") in {"missing", "corrupted"}:
            return False
        broker = getattr(self, "broker", None)
        if (
            broker is not None
            and hasattr(broker, "get_metadata")
            and str(broker.get_metadata("last_scan_stateful_preview_only") or "").strip() == "1"
        ):
            return False
        raw_info = (
            broker.get_metadata("published_scan_batch_info")
            if broker is not None and hasattr(broker, "get_metadata")
            else None
        )
        if raw_info:
            try:
                info = json.loads(str(raw_info))
            except Exception:
                info = None
            if isinstance(info, Mapping) and str(info.get("batch_id") or "").strip() == pub_batch:
                # R8-C4: A stateful preview-only scan (`SMALL_REVERSAL`/`CROWDING`/`BEAR_CASH_SLEEVE`
                # with skipped lock/counter updates) MUST trigger a real importing rescan rather than
                # blind-committing from disk.
                if bool(info.get("stateful_preview_only")):
                    return False
                expected_digest = str(info.get("digest") or "").strip()
                if expected_digest:
                    return _scan_payload_digest(saved_scan) == expected_digest
                exp_bt = str(info.get("bar_time") or "").strip()
                exp_sc = str(info.get("scanned_at") or "").strip()
                if exp_bt and str(saved_scan.get("bar_time") or "").strip() != exp_bt:
                    return False
                if exp_sc and str(saved_scan.get("scanned_at") or "").strip() != exp_sc:
                    return False
                return bool(exp_bt or exp_sc)
        saved_bt_raw = str(saved_scan.get("bar_time") or "").strip()
        saved_bt = _parse_valid_cn_trading_bar_time(saved_bt_raw)
        if saved_bt is None:
            return False
        return bool(
            pub_batch.startswith(saved_bt.isoformat(timespec="seconds"))
            or (saved_bt_raw and pub_batch.startswith(saved_bt_raw))
        )

    def _recover_uncommitted_published_scan(self, *, allow_rescan: bool = True) -> bool:
        """Recover from a crash/lock between N59 report publish and broker order commit."""
        if not self._is_auto_enabled() or not self._has_uncommitted_published_scan():
            return False
        pub_b = (
            str(self.broker.get_metadata("published_scan_batch") or "").strip()
            if hasattr(self.broker, "get_metadata")
            else ""
        )
        saved = self._load_latest_scan()
        if self._published_report_matches_batch(saved, pub_b):
            with self._status_lock:
                regime_available = bool(self._regime_state.get("available"))
            if self.config.market_regime.enabled and not regime_available:
                # N59: Matching report is already on disk; defer fast disk recovery
                # until `_checked_market_regime` finishes loading A500 instead of
                # racing into a slow full-market rescan (quarantine remains active).
                return False
            rec_outcome: dict[str, Any] = {}
            try:
                self._sync_latest_signals_core(
                    enable_auto=False,
                    _allow_uncommitted_recovery=True,
                    _skip_post_commit_io=(not allow_rescan),
                    _recovery_outcome=rec_outcome,
                )
                if rec_outcome.get("skipped"):
                    return False
                if not self._has_uncommitted_published_scan():
                    if hasattr(self.broker, "log_event"):
                        try:
                            self.broker.log_event(
                                "INFO",
                                "ORDER",
                                "检测到未提交扫描批次，已从最新榜单自动恢复同步挂单",
                            )
                        except Exception:
                            pass
                    return True
            except Exception:
                with self._status_lock:
                    regime_available_after = bool(self._regime_state.get("available"))
                if self.config.market_regime.enabled and not regime_available_after:
                    return False
        if not self._is_auto_enabled() or not self._has_uncommitted_published_scan():
            return False
        if not allow_rescan:
            return False
        if self.active_strategy == STRICT_SINGLE_CASH_GATE and not self.broker.entry_route_ready(
            _effective_execution_strategy(self._portfolio_route),
            strict=bool(self.broker.get_settings().get("strict_switch_protection", True)),
        ):
            return False
        return bool(
            self.start_scan(
                import_signals=True,
                force_recalculate=True,
                trigger="uncommitted_batch_recovery",
            )
        )

    def dashboard_payload(self) -> dict[str, Any]:
        # R30-B6: Snapshot interdependent strategy, router, bear, dragon, F8, and overlay state
        # atomically under `_strategy_lock` + `_status_lock` so concurrent strategy switches,
        # resets, or scan commits can NEVER produce torn UI payloads!
        strat_lock_p = getattr(self, "_strategy_lock", None)
        with (strat_lock_p if strat_lock_p is not None else nullcontext()):
            with self._status_lock:
                snap_active_strategy = str(self.active_strategy)
                snap_execution_strategy = str(self.execution_strategy)
                snap_config = self.config
                snap_portfolio_route = dict(self._portfolio_route or {})
                snap_regime = dict(self._regime_state)
                snap_router_snapshot = (
                    self._portfolio_router.snapshot()
                    if hasattr(self, "_portfolio_router")
                    else {}
                )
                snap_bear_decision = dict(self._bear_sleeve_decision or {})
                snap_defensive_etf_plan = dict(self._defensive_etf_plan or {})
                snap_dragon_decision = dict(self._dragon_decision or {})
                snap_open_sentiment = dict(self._open_sentiment_snapshot or {})
                snap_activity_summary = dict(
                    getattr(self, "_last_activity_overlay_summary", None)
                    or {
                        "enabled": False,
                        "as_of": None,
                        "eligible": 0,
                        "hot": 0,
                        "base": 0,
                        "history_fetch_failures": 0,
                    }
                )
        latest_scan = self._load_latest_scan()
        last_scan_strategy = self.broker.get_metadata("last_scan_strategy_key")
        latest_scan["strategy_key"] = last_scan_strategy
        latest_scan["strategy_label"] = (
            _strategy_spec(last_scan_strategy).label
            if _strategy_spec(last_scan_strategy) is not None
            else "未知策略"
        )
        latest_scan["stale_strategy"] = last_scan_strategy != snap_active_strategy
        latest_scan["stale_permissions"] = not self._last_scan_permissions_match()
        base_state = self.broker.dashboard_state()
        symbols = {
            str(item.get("symbol") or "")
            for item in base_state["positions"]
        }
        symbols.update(
            str(item.get("symbol") or "")
            for item in base_state["orders"]
            if item.get("status") in {"NEW", "PENDING"}
        )
        symbols.update(
            str((item.get("analysis") or {}).get("symbol") or "")
            for item in latest_scan.get("opportunities") or []
        )
        quotes: dict[str, RealtimeQuote] = {}
        quote_error: str | None = None
        try:
            quotes = self.display_realtime_provider.fetch_many(symbols)
        except Exception as exc:  # noqa: BLE001
            quote_error = str(exc)

        # Strictly read-only UI query: NEVER mutate broker positions.last_price/updated_at
        # from page refreshes; compute live display valuation purely in memory below.
        state = base_state
        self._enrich_live_state(state, latest_scan, quotes, quote_error)
        feed_status = getattr(getattr(self.analysis_service, "provider", None), "status", None)
        if callable(feed_status):
            state["data_feeds"] = feed_status()
        automatic_mode = snap_active_strategy == STRICT_SINGLE_CASH_GATE
        with self._status_lock:
            state["scan_status"] = dict(self._scan_status)
            state["scan_status"]["background_checks"] = self._background_checks.snapshot()
            sym_warns = list(getattr(self, "_last_tick_symbol_warnings", []) or [])
            if sym_warns:
                state["scan_status"]["symbol_warnings"] = sym_warns
            size = int(latest_scan.get("universe_size") or 0)
            if (size and int(latest_scan.get("analyzed") or 0)/size < .95
                    and not state["scan_status"].get("running")
                    and state["scan_status"].get("stage") in {"idle", "waiting", "complete", "partial"}):
                state["scan_status"].update(stage="data_error",
                    message="上一次扫描行情覆盖不足95%，等待自动重试；旧榜单不能同步为新买单")
            state["market_regime"] = snap_regime
            state["strategy_environment"] = dict(self._strategy_environment)
            recommendation = _portfolio_recommendation(
                snap_portfolio_route,
                automatic_mode=automatic_mode,
                bear_decision=snap_bear_decision,
            )
        spec = _strategy_spec(snap_active_strategy)
        if spec is None:  # Defensive guard for metadata created by a future build.
            spec = STRATEGY_SPECS[TREND]
        active_display_label = "自动" if automatic_mode else spec.label
        strict_switch_protection = bool(
            state["settings"].get("strict_switch_protection", True)
        )
        dragon_heat_hot = bool(snap_dragon_decision.get("heat_hot"))
        display_keys = list(ACTIVE_MANUAL_STRATEGIES)
        if (
            snap_active_strategy in MANUAL_STRATEGIES
            and snap_active_strategy not in display_keys
        ):
            display_keys.append(snap_active_strategy)
        strategy_cards = []
        for key in display_keys:
            card_spec = _strategy_spec(key)
            if card_spec is None:
                continue
            is_dragon_parallel = bool(
                automatic_mode
                and key == DRAGON_ULTRASHORT
                and dragon_heat_hot
                and snap_execution_strategy != CASH
            )
            strategy_cards.append(
                {
                    **card_spec.to_dict(),
                    "active": key == snap_active_strategy,
                    "auto_selected": (
                        automatic_mode and key == snap_execution_strategy
                    )
                    or is_dragon_parallel,
                    "parallel_active": is_dragon_parallel,
                    "recommended": key == recommendation.get("key"),
                    "component": key in COMPONENT_STRATEGY_SPECS,
                    "selectable": True,
                }
            )
        state["strategy_control"] = {
            "active_key": snap_active_strategy,
            "active_label": active_display_label,
            "automatic_mode": automatic_mode,
            "automatic_key": STRICT_SINGLE_CASH_GATE,
            "automatic_label": "自动",
            "manual_fallback_key": self.broker.get_metadata(
                "last_manual_strategy_key"
            )
            or TREND,
            "recommendation": recommendation,
            "strategies": strategy_cards,
            "switch_affects": (
                (
                    "切策略时先撤旧买单并清完旧自动仓再买新仓（手动仓不受影响）"
                    if strict_switch_protection
                    else "切策略时旧自动仓挂卖，新策略用剩余资金建仓（手动仓不受影响）"
                )
                if snap_active_strategy == STRICT_SINGLE_CASH_GATE
                else "手动切换只撤旧买单，已有持仓和止损保护不变"
            ),
            "portfolio_router": _portfolio_route_for_display(
                snap_portfolio_route, snap_router_snapshot
            ),
        }
        state["engine"] = {
            "market_timeframe": snap_config.market_scan.timeframe,
            "top_n": snap_config.market_scan.top_n,
            "profile": snap_config.profile,
            "watchlist": list(snap_config.watchlist),
            "reports_dir": snap_config.reports_dir,
            "strategy_name": active_display_label,
            "strategy_key": snap_active_strategy,
            "strategy_version": (
                "strict_single_cash_gate_scheme_c_e2_f5_bond_gold_etf+cash_sweep_511880+cash4d+"
                "global_parallel_80_20_dragon_top16+c03_ma20_half+yellow002_stratified_break+"
                "trend_m3_am1040_ret20_atr_cap9+small_cap_v3_8slots_stagnation+"
                "bear_f5_bond_gold_iv_cap3d_vwap_cppi_r180+open_sentiment_f8+five_layer_reg_guard"
            ),
            "entry_selection_policy": {
                "order": [
                    "market_router_cash4d",
                    "technical_and_regulatory_gate",
                    "v9_composite_rank_ret20_low_atr",
                    "global_80_20_and_f8_sizing",
                ],
                "plain_language": "自动总控先按大盘强弱确定主策略（趋势回调/小市值反转/熊市双引擎），趋势和小市值模式下，热盘龙头基础上限20%，A500低于MA20时降至10%；趋势回调按走势强度与低波动综合排序，仅上午10:40前触发突破",
                "score_policy": "保留技术形态与监管异动防雷门槛；趋势回调按动量低波排序并采用5只等权分仓（不做放量加杠杆），早盘09:30自动根据开盘情绪调节仓位",
                "trend_raw_score": {
                    "strong_bull_min": int(self.config.market_scan.min_raw_trade_score),
                    "sideways_min": int(self.config.market_regime.sideways_trend_min_raw_score),
                },
            },
            "execution_strategy_key": snap_execution_strategy,
            "execution_strategy_label": (
                _portfolio_route_status_label(snap_portfolio_route)
                if automatic_mode
                else (_strategy_spec(snap_execution_strategy) or spec).label
            ),
            "strategy_stack": {
                "environment": spec.environment,
                "entry": "；".join(spec.entry_rules),
                "exit": "；".join(spec.exit_rules),
                "evidence": spec.evidence,
            },
            "ma_trailing": {
                "enabled": (
                    (
                        snap_active_strategy == TREND
                        or (automatic_mode and snap_execution_strategy == TREND)
                    )
                    and snap_config.paper_trading.ma_trailing_enabled
                ),
                "period": snap_config.paper_trading.ma_trailing_period,
                "checkpoint": snap_config.paper_trading.ma_trailing_checkpoint,
                "activation": snap_config.paper_trading.ma_trailing_activation,
                "replace_tp2": snap_config.paper_trading.ma_trailing_replace_tp2,
            },
            "new_board_overlay": {
                "enabled_by_permission": bool(
                    state["settings"].get("chinext_enabled")
                    or state["settings"].get("star_market_enabled")
                ),
                "strategy": TREND,
                "position_scale": NEW_BOARD_TREND_POSITION_SCALE,
                "effective_risk_cap_pct": round(
                    float(state["settings"].get("risk_per_trade_pct") or 0)
                    * NEW_BOARD_TREND_POSITION_SCALE
                    * 100,
                    4,
                ),
                "effective_position_cap_pct": round(
                    float(state["settings"].get("max_position_pct") or 0)
                    * NEW_BOARD_TREND_POSITION_SCALE
                    * 100,
                    4,
                ),
            },
            "activity_position_overlay": {
                "enabled": automatic_mode,
                "sizing_applied": False,
                "effective_multiplier": 1.0,
                "main_board_only": False,
                "small_cap_unchanged": True,
                "base_multiplier": ACTIVITY_BASE_MULTIPLIER,
                "hot_multiplier": ACTIVITY_HOT_MULTIPLIER,
                "peer_confirmed_multiplier": ACTIVITY_PEER_CONFIRMED_MULTIPLIER,
                "strong_bull_multiplier": ACTIVITY_STRONG_BULL_MULTIPLIER,
                "annual_limit_ups": ACTIVITY_ANNUAL_LIMIT_UPS,
                "recent_limit_ups": ACTIVITY_RECENT_LIMIT_UPS,
                "heat_top_n": ACTIVITY_HEAT_TOP_N,
                "volume_surge": {
                    "targets": [TREND, SMALL_REVERSAL],
                    "sizing_applied": False,
                    "baseline_days": VOLUME_SURGE_BASELINE_DAYS,
                    "recent_days": VOLUME_SURGE_RECENT_DAYS,
                    "multiple": VOLUME_SURGE_MULTIPLE,
                    "minimum_days": VOLUME_SURGE_MINIMUM_DAYS,
                    "sizing_multiplier": 1.0,
                    "combined_max_multiplier": 1.0,
                },
                "latest": snap_activity_summary,
            },
            "volume_stagnation_take_profit": {
                "enabled": True,
                "strategy": SMALL_REVERSAL,
                "plain_language": "小市值反转已有8%浮盈后，若成交明显放大但价格涨不动，收盘确认并在下一交易日开盘止盈",
                "baseline_days": VOLUME_STAGNATION_BASELINE_DAYS,
                "volume_multiple": VOLUME_STAGNATION_MULTIPLE,
                "minimum_gain_pct": VOLUME_STAGNATION_MIN_GAIN_PCT,
                "daily_return_range_pct": [
                    VOLUME_STAGNATION_MIN_RETURN_PCT,
                    VOLUME_STAGNATION_MAX_RETURN_PCT,
                ],
                "minimum_high_return_pct": VOLUME_STAGNATION_MIN_HIGH_RETURN_PCT,
                "maximum_close_location": VOLUME_STAGNATION_MAX_CLOSE_LOCATION,
                "execution": "T日收盘确认，T+1连续竞价首个有效价格卖出全部持仓",
                "latest": _json_object(
                    self.broker.get_metadata("volume_stagnation_last_scan")
                ),
            },
            "trend_profit_trail": {
                "enabled": True,
                "strategy": TREND,
                "activate_pct": TREND_PROFIT_TRAIL_ACTIVATE_PCT,
                "giveback_pct": TREND_PROFIT_TRAIL_GIVEBACK_PCT,
                "floor": "不低于持仓成本",
                "plain_language": "趋势仓浮盈达到25%后，按此前最高价回落15%设置保护价",
                "execution": "T日收盘更新保护价，T+1连续竞价触发；当日新买不使用当日最高价",
                "latest": _json_object(
                    self.broker.get_metadata("trend_profit_trail_last_scan")
                ),
            },
            "bear_cash_sleeve": {
                "enabled": True,
                "strategy": BEAR_CASH_SLEEVE,
                "preset": self._bear_sleeve_config.profile,
                "cppi_tiers": [
                    {"drawdown_pct": float(t), "cap_pct": round(float(c) * 100.0, 1)}
                    for t, c in self._bear_sleeve_config.cppi_tiers
                ],
                "cppi_smooth": (
                    {
                        "max_cap_pct": round(
                            float(self._bear_sleeve_config.total_bear_cap_pct) * 100.0, 1
                        ),
                        "floor_cap_pct": round(
                            float(self._bear_sleeve_config.cppi_smooth_floor_cap_pct) * 100.0,
                            1,
                        ),
                        "knee_dd_pct": float(self._bear_sleeve_config.cppi_smooth_knee_dd_pct),
                        "ceil_dd_pct": float(self._bear_sleeve_config.cppi_smooth_ceil_dd_pct),
                    }
                    if self._bear_sleeve_config.cppi_smooth_ceil_dd_pct > 0.0
                    else None
                ),
                "cppi_peak_window_sessions": int(
                    self._bear_sleeve_config.cppi_peak_window_sessions
                ),
                "slow_rebalance_sessions": int(
                    self._bear_sleeve_config.slow_rebalance_sessions
                ),
                "cap_hold_sessions": int(self._bear_sleeve_config.cap_hold_sessions),
                "cap_take_profit_pct": round(
                    float(self._bear_sleeve_config.cap_take_profit_pct) * 100.0, 1
                ),
                "slow_profit_trail_activate_pct": round(
                    float(self._bear_sleeve_config.slow_profit_trail_activate_pct) * 100.0, 1
                ),
                "slow_profit_trail_giveback_pct": round(
                    float(self._bear_sleeve_config.slow_profit_trail_giveback_pct) * 100.0, 1
                ),
                "stop_loss_pct": round(
                    float(self._bear_sleeve_config.slow_stop_loss_pct) * 100.0, 1
                ),
                "current_drawdown_pct": round(
                    self.broker.current_drawdown_pct(
                        window_sessions=self._bear_sleeve_config.cppi_peak_window_sessions
                    ),
                    2,
                ),
                "global_drawdown_pct": round(self.broker.current_drawdown_pct(), 2),
                "open_counts": self.broker.bear_sleeve_open_counts(),
                "latest": dict(self._bear_sleeve_decision),
                "latest_exits": _json_object(
                    self.broker.get_metadata("bear_sleeve_exits_last_scan")
                ),
                "rebalance_state": _json_object(
                    self.broker.get_metadata("bear_slow_rebal_state")
                ),
                "defensive_etf": {
                    "enabled": bool(self._bear_sleeve_config.enable_defensive_etf),
                    "symbols": list(self._bear_sleeve_config.defensive_etf_symbols),
                    "deploy_frac_pct": round(
                        float(self._bear_sleeve_config.defensive_etf_deploy_frac) * 100.0, 1
                    ),
                    "rebal_band_pct": round(
                        float(self._bear_sleeve_config.defensive_etf_rebal_band_pct) * 100.0, 1
                    ),
                    "leg_band_pct": round(
                        float(self._bear_sleeve_config.defensive_etf_leg_band_pct) * 100.0, 1
                    ),
                    "vol_window": int(self._bear_sleeve_config.defensive_etf_vol_window),
                    "slippage_bps": float(snap_config.paper_trading.etf_slippage_bps),
                    "open_positions": self.broker.defensive_etf_positions(),
                    "latest_plan": snap_defensive_etf_plan,
                },
                "heat_switch": {
                    "enabled": True,
                    "profile": "V9_GlobalParallel_LU45_LD8_S3",
                    "min_limit_up": int(self._dragon_config.bear_heat_min_lu),
                    "max_limit_down": int(self._dragon_config.bear_heat_max_ld),
                    "min_max_streak": int(self._dragon_config.bear_heat_min_streak),
                    "dragon_cap_pct": round(
                        float(self._dragon_config.bear_heat_dragon_cap) * 100.0, 1
                    ),
                    "heat_hot": bool(snap_dragon_decision.get("heat_hot")),
                    "prev_limit_up_count": snap_dragon_decision.get(
                        "prev_limit_up_count"
                    ),
                    "prev_limit_down_count": snap_dragon_decision.get(
                        "prev_limit_down_count"
                    ),
                    "prev_max_streak": snap_dragon_decision.get(
                        "prev_max_streak"
                    ),
                    "as_of": snap_dragon_decision.get("as_of"),
                },
            },
            "open_sentiment_brake": {
                "enabled": bool(self._open_sentiment_config.enabled),
                "profile": self._open_sentiment_config.profile,
                "top7_min_up": int(self._open_sentiment_config.top7_min_up),
                "top7_scale": float(self._open_sentiment_config.top7_scale),
                "open_down_threshold": float(
                    self._open_sentiment_config.open_down_threshold
                ),
                "open_down_scale": float(self._open_sentiment_config.open_down_scale),
                "watchlist": _json_object(
                    self.broker.get_metadata("open_sentiment_top7_watchlist")
                ),
                "latest": snap_open_sentiment,
            },
            "dragon_ultrashort": {
                "enabled": True,
                "strategy": DRAGON_ULTRASHORT,
                "profile": self._dragon_config.profile,
                "max_positions": int(self._dragon_config.max_positions),
                "max_candidates": int(self._dragon_config.max_candidates),
                "global_parallel_enabled": True,
                "c03_reduced": automatic_mode and _c03_reduced(
                    _effective_execution_strategy(snap_portfolio_route), snap_regime
                ),
                "global_dragon_cap_pct": round(
                    float(self._dragon_config.global_dragon_cap) * 100.0, 1
                ),
                "global_dragon_max_positions": int(
                    self._dragon_config.global_dragon_max_positions
                ),
                "global_core_reserve_pct": round(
                    float(self._dragon_config.global_core_reserve_mult) * 100.0, 1
                ),
                "stop_loss_pct": round(self._dragon_config.stop_loss_pct * 100.0, 1),
                "take_profit_pct": round(self._dragon_config.take_profit_pct * 100.0, 1),
                "max_hold_sessions": int(self._dragon_config.max_hold_sessions),
                "latest": snap_dragon_decision,
            },
            "portfolio_vol_control": self.broker.portfolio_volatility_control(
                through_date=(
                    str((state.get("market_regime") or {}).get("date") or "")[:10]
                    if str((state.get("market_regime") or {}).get("date") or "").strip()
                    else None
                )
            ),
            "idle_cash_sweep": self.broker.idle_cash_sweep_summary(),
        }
        state["capabilities"] = {
            "deferred_order_matching": True,
            "continuous_auction_only": True,
            "explicit_manual_order_types": True,
            "t1_submit_validation": True,
        }
        return state

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        """Save settings and keep the scan universe consistent with permissions."""

        # R30-A4: Serialize board-permission updates with `_scan_job` publish/commit via
        # `_auto_sync_lock` (respecting DAG `_auto_sync_lock -> _live_audit_lock`) so a stale
        # finishing scan can NEVER wipe `scan_board_permissions_stale`!
        sync_lock_u = getattr(self, "_auto_sync_lock", None)
        audit_lock_u = getattr(self, "_live_audit_lock", None)
        with (sync_lock_u if sync_lock_u is not None else nullcontext()):
            with (audit_lock_u if audit_lock_u is not None else nullcontext()):
                with _pinned_audit_clock() as (now_set, now_set_cn):
                    before = self.broker.get_settings()
                    pre_audit_u = (
                        self._capture_live_audit_pre_external(now_set_cn.date().isoformat())
                        if now_set_cn.hour < 15
                        else None
                    )
                    tx_u = (
                        self.broker.atomic_transaction()
                        if hasattr(self.broker, "atomic_transaction")
                        else nullcontext()
                    )
                    with tx_u:
                        updated = self.broker.update_settings(values)
                        changed_boards = [
                            key
                            for key in ("chinext_enabled", "star_market_enabled")
                            if key in values and bool(before.get(key)) != bool(updated.get(key))
                        ]
                        if changed_boards:
                            snapshot = self._board_permission_snapshot(updated)
                            self.broker.set_metadata(
                                "scan_board_permissions_stale",
                                json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                            )
                    changed_patch = {
                        k: updated[k]
                        for k in updated
                        if k in values and before.get(k) != updated.get(k)
                    }
                    if changed_patch and now_set_cn.hour < 15:
                        self._record_live_audit_external_action(
                            "update_settings",
                            {"values": changed_patch},
                            occurred_at=now_set,
                            pre_state=pre_audit_u,
                        )
        response = dict(updated)
        response.update(
            board_permissions_changed=changed_boards,
            scan_started=False,
            scan_queued=False,
        )
        if not changed_boards:
            return response

        with self._status_lock:
            running = bool(self._scan_status["running"])
            if running:
                self._rescan_after_current = True
                self._scan_status.update(
                    stage="permission_changed",
                    message="板块权限已保存；当前扫描完成后将按新股票池自动重扫",
                )
        if running:
            response["scan_queued"] = True
            return response

        account = self.broker.dashboard_state()["account"]
        # R13-C4: Eliminate TOCTOU race where `start_scan` returns False just before
        # `running` flips back to False (stranding `_rescan_after_current = True`).
        started = False
        queued = False
        for _ in range(5):
            started = self.start_scan(
                import_signals=bool(account["auto_enabled"]),
                force_recalculate=True,
                trigger="board_permission_changed",
            )
            if started:
                break
            with self._status_lock:
                if self._scan_status["running"]:
                    self._rescan_after_current = True
                    queued = True
                    break
        response["scan_started"] = started
        if not started and queued:
            response["scan_queued"] = True
        return response

    @staticmethod
    def _board_permission_snapshot(settings: dict[str, Any]) -> dict[str, bool]:
        return {
            "chinext_enabled": bool(settings.get("chinext_enabled")),
            "star_market_enabled": bool(settings.get("star_market_enabled")),
        }

    def _last_scan_permissions_match(self) -> bool:
        raw = self.broker.get_metadata("last_scan_board_permissions")
        if not raw:
            return False
        try:
            saved = json.loads(raw)
        except json.JSONDecodeError:
            return False
        return saved == self._board_permission_snapshot(self.broker.get_settings())

    def _restart_queued_permission_scan(self) -> bool:
        with self._status_lock:
            queued = self._rescan_after_current
            self._rescan_after_current = False
        if not queued:
            return False
        account = self.broker.dashboard_state()["account"]
        # R13-C4: Bounded retry eliminates TOCTOU race if a concurrent scan finishes
        # between `start_scan(...) -> False` and re-acquiring `_status_lock`.
        for _ in range(5):
            started = self.start_scan(
                import_signals=bool(account["auto_enabled"]),
                force_recalculate=True,
                trigger="queued_board_permission_changed",
            )
            if started:
                return True
            with self._status_lock:
                if self._scan_status["running"]:
                    self._rescan_after_current = True
                    return False
        return False

    def set_active_strategy(self, key: str) -> dict[str, Any]:
        if key not in SELECTABLE_STRATEGIES:
            raise PaperTradingError(f"不支持策略：{key}")
        sync_lock = getattr(self, "_auto_sync_lock", None)
        with (sync_lock if sync_lock is not None else nullcontext()):
            with self._strategy_lock:
                with self._status_lock:
                    if self._scan_status["running"]:
                        raise PaperTradingError("全市场扫描正在运行，请等待完成后再切换策略")
                if key == self.active_strategy:
                    active_label = (
                        "自动"
                        if key == STRICT_SINGLE_CASH_GATE
                        else (_strategy_spec(key) or STRATEGY_SPECS[TREND]).label
                    )
                    return {
                        "changed": False,
                        "active_key": key,
                        "active_label": active_label,
                        "cancelled_orders": 0,
                    }
                target_spec = _strategy_spec(key)
                if target_spec is None:
                    raise PaperTradingError(f"不支持策略：{key}")
                cancel_reason = f"切换至{target_spec.label}，只撤销旧策略尚未成交的买单"
                # R30-A9: Construct new config/service/scanner BEFORE committing SQLite so an
                # unexpected constructor error never splits SQLite vs in-memory strategy state,
                # and update `_scan_status` inside `_strategy_lock` to avoid racing `start_scan`!
                previous_provider = self.analysis_service.provider
                previous_universe = self.scanner.universe_provider
                requested_execution = (
                    _effective_execution_strategy(self._portfolio_route)
                    if key == STRICT_SINGLE_CASH_GATE
                    else key
                )
                config_key = (
                    requested_execution
                    if requested_execution in ROUTED_STRATEGIES
                    or requested_execution == BEAR_CASH_SLEEVE
                    else TREND
                )
                new_config = strategy_config(self.base_config, config_key)
                new_analysis_service = AnalysisService(
                    new_config, provider=previous_provider
                )
                new_scanner = MarketWideScanner(
                    new_config,
                    new_analysis_service,
                    universe_provider=previous_universe,
                )
                audit_lock_s = getattr(self, "_live_audit_lock", None)
                with (audit_lock_s if audit_lock_s is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_strat, now_strat_cn):
                        pre_audit_s = (
                            self._capture_live_audit_pre_external(now_strat_cn.date().isoformat())
                            if now_strat_cn.hour < 15
                            else None
                        )
                        tx_s = (
                            self.broker.atomic_transaction()
                            if hasattr(self.broker, "atomic_transaction")
                            else nullcontext()
                        )
                        with tx_s:
                            cancelled = self.broker.cancel_pending_signals(cancel_reason)
                            self.broker.set_metadata("active_strategy_key", key)
                            if key != STRICT_SINGLE_CASH_GATE:
                                self.broker.set_metadata("last_manual_strategy_key", key)
                            self.broker.set_metadata("active_strategy_changed_at", _now())
                        if cancelled > 0 and now_strat_cn.hour < 15:
                            self._record_live_audit_external_action(
                                "cancel_pending_signals",
                                {"reason": cancel_reason, "active_strategy": key},
                                occurred_at=now_strat,
                                pre_state=pre_audit_s,
                            )
                with self._status_lock:
                    self.config = new_config
                    self.analysis_service = new_analysis_service
                    self.scanner = new_scanner
                    self.active_strategy = key
                    self.execution_strategy = requested_execution
                    self._strategy_or_reset_gen = int(getattr(self, "_strategy_or_reset_gen", 0)) + 1
                    self._scan_status.update(
                        stage="waiting",
                        message=f"已切换至{target_spec.label}；请重新扫描生成该策略候选",
                    )
        return {
            "changed": True,
            "active_key": key,
            "active_label": (
                "自动" if key == STRICT_SINGLE_CASH_GATE else target_spec.label
            ),
            "cancelled_orders": cancelled,
        }

    def set_automatic_strategy(self, enabled: bool) -> dict[str, Any]:
        target = STRICT_SINGLE_CASH_GATE
        if not enabled:
            remembered = self.broker.get_metadata("last_manual_strategy_key")
            target = remembered if remembered in MANUAL_STRATEGIES else TREND
        result = self.set_active_strategy(target)
        result["automatic_mode"] = enabled
        return result

    def start_scan(
        self,
        *,
        import_signals: bool | None = None,
        force_recalculate: bool = True,
        trigger: str = "manual",
        schedule_key: str | None = None,
        resume_token: tuple[int, int] | None = None,
    ) -> bool:
        with self._strategy_lock:
            with self._status_lock:
                if self._scan_status["running"]:
                    return False
                scan_seq = int(getattr(self, "_scan_seq", 0)) + 1
                self._scan_seq = scan_seq
                self._scan_status.update(
                    running=True,
                    stage="starting",
                    message="正在强制更新市场状态、运行策略并准备全主板日线扫描",
                    started_at=_now(),
                    finished_at=None,
                    error=None,
                )
        thread = threading.Thread(
            target=self._scan_job,
            args=(import_signals, force_recalculate, trigger, schedule_key, scan_seq),
            kwargs={"resume_token": resume_token} if trigger == "resume_auto" else {},
            name="dashboard-market-scan",
            daemon=True,
        )
        try:
            thread.start()
        except Exception as exc:
            with self._status_lock:
                if int(getattr(self, "_scan_seq", 0)) == int(scan_seq):
                    self._scan_status.update(
                        running=False,
                        stage="error",
                        message=f"扫描线程启动失败：{readable_error(exc)}",
                        finished_at=_now(),
                        error=str(exc),
                    )
            raise
        return True

    def _sync_latest_signals_core(
        self,
        *,
        enable_auto: bool = False,
        _allow_uncommitted_recovery: bool = False,
        _skip_post_commit_io: bool = False,
        _recovery_outcome: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        sync_lock = getattr(self, "_auto_sync_lock", None)
        with (sync_lock if sync_lock is not None else nullcontext()):
            if _allow_uncommitted_recovery and not enable_auto:
                if not self._is_auto_enabled() or not self._has_uncommitted_published_scan():
                    if _recovery_outcome is not None:
                        _recovery_outcome["skipped"] = True
                    return [], False
            with self._status_lock:
                bad_stages = {"data_error"} if _allow_uncommitted_recovery else {"data_error", "error"}
                if self._scan_status.get("running") or self._scan_status.get("stage") in bad_stages:
                    raise PaperTradingError("本轮扫描未完成或行情不完整，请等待扫描恢复后再同步挂单")

            scan_file_path = Path(self.config.reports_dir) / "market_top_latest.json"
            raw_bytes_before: bytes | None = None
            try:
                if scan_file_path.exists():
                    raw_bytes_before = scan_file_path.read_bytes()
            except OSError:
                raw_bytes_before = None
            def _current_published_batch() -> str:
                broker = getattr(self, "broker", None)
                if broker is None:
                    return ""
                if hasattr(broker, "get_published_scan_batch"):
                    try:
                        return str(broker.get_published_scan_batch() or "").strip()
                    except Exception:
                        pass
                if hasattr(broker, "get_metadata"):
                    return str(broker.get_metadata("published_scan_batch") or "").strip()
                return ""

            latest = self._load_latest_scan()
            if not isinstance(latest, dict) or latest.get("scan_status") == "corrupted":
                raise PaperTradingError("最新扫描榜单文件已损坏或截断，请重新扫描后再同步或开启自动交易")
            if latest.get("scan_status") == "missing":
                raise PaperTradingError("尚未生成有效扫描榜单，请先完成一次全市场扫描后再同步或开启自动交易")
            # C4-1: Verify on-disk report matches the active uncommitted/published scan batch
            # UNDER `_auto_sync_lock` so a mismatched/preview `market_top_latest.json` can NEVER
            # commit stale signals or disarm N59 quarantine!
            pub_b_lock = _current_published_batch()
            _broker_lock = getattr(self, "broker", None)
            has_pub_info_lock = bool(
                _broker_lock is not None
                and hasattr(_broker_lock, "get_metadata")
                and _broker_lock.get_metadata("published_scan_batch_info")
            )
            uncommitted_lock = self._has_uncommitted_published_scan()
            def _is_stateful_preview_batch(pub_batch_id: str) -> bool:
                if not pub_batch_id or _broker_lock is None or not hasattr(_broker_lock, "get_metadata"):
                    return False
                raw_pi = _broker_lock.get_metadata("published_scan_batch_info")
                if not raw_pi:
                    return False
                try:
                    pi_obj = json.loads(str(raw_pi))
                except Exception:
                    return False
                return bool(
                    isinstance(pi_obj, Mapping)
                    and str(pi_obj.get("batch_id") or "").strip() == pub_batch_id
                    and bool(pi_obj.get("stateful_preview_only"))
                )

            def _is_last_scan_stateful_preview() -> bool:
                return bool(
                    _broker_lock is not None
                    and hasattr(_broker_lock, "get_metadata")
                    and str(_broker_lock.get_metadata("last_scan_stateful_preview_only") or "").strip()
                    == "1"
                )

            if _is_last_scan_stateful_preview():
                if _allow_uncommitted_recovery and not enable_auto:
                    if _recovery_outcome is not None:
                        _recovery_outcome["skipped"] = True
                    return [], False
                raise PaperTradingError(
                    "当前最新榜单属于有状态策略的仅预览扫描，尚未推进周锁或调仓计数，请先重新执行完整扫描后再同步挂单"
                )

            if _allow_uncommitted_recovery or uncommitted_lock or (pub_b_lock and has_pub_info_lock):
                if pub_b_lock and _is_stateful_preview_batch(pub_b_lock):
                    if _allow_uncommitted_recovery and not enable_auto:
                        if _recovery_outcome is not None:
                            _recovery_outcome["skipped"] = True
                        return [], False
                    raise PaperTradingError(
                        "当前待提交榜单属于有状态策略的仅预览扫描，尚未推进周锁或调仓计数，请先重新执行完整扫描后再同步挂单"
                    )
                if not pub_b_lock or not self._published_report_matches_batch(latest, pub_b_lock):
                    if _allow_uncommitted_recovery and not enable_auto:
                        if _recovery_outcome is not None:
                            _recovery_outcome["skipped"] = True
                        return [], False
                    raise PaperTradingError(
                        "最新扫描榜单文件与待提交的已发布扫描批次不一致，已拒绝同步以保持批次隔离，请先重新执行有效扫描"
                    )
            latest_digest_before = _scan_payload_digest(latest)
            size = int(latest.get("universe_size") or 0)
            analyzed = int(latest.get("analyzed") or 0)
            if size and analyzed / size < .95:
                raise PaperTradingError("保存的榜单行情覆盖不足95%，请完成一次有效扫描后再同步挂单")
            bar_time_raw = str(latest.get("bar_time") or "").strip()
            bar_dt_parsed = _parse_valid_cn_trading_bar_time(bar_time_raw)
            if size <= 0 or bar_dt_parsed is None or not isinstance(latest.get("opportunities"), list):
                raise PaperTradingError("最新扫描榜单缺少有效收盘时间或股票池数据，请重新扫描后再同步挂单")
            bar_time_norm = bar_dt_parsed.isoformat(timespec="seconds")
            bar_day_sync = bar_dt_parsed.date()
            # N04 + G02: Reject future scan dates AND same-day future timestamps (e.g. 15:00 scan
            # loaded pre-open at 09:15) AND backward date regression BEFORE mutating auto_enabled or orders!
            now_ref_sync = (replay_time.get() or _dash_cn_now())
            now_ref_naive = (
                now_ref_sync.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                if now_ref_sync.tzinfo is not None
                else now_ref_sync
            )
            if bar_day_sync > now_ref_naive.date() or bar_dt_parsed > now_ref_naive:
                raise PaperTradingError(
                    f"最新扫描榜单时间({bar_time_norm})晚于当前时刻({now_ref_naive.isoformat(timespec='seconds')})，拒绝预支同步挂单"
                )
            committed_sync_dates: list[date] = []
            raw_last_auto = (
                self.broker.get_metadata("last_auto_scan_bar")
                if hasattr(self.broker, "get_metadata")
                else None
            )
            last_auto_dt = _parse_valid_cn_trading_bar_time(raw_last_auto)
            if last_auto_dt is not None:
                committed_sync_dates.append(last_auto_dt.date())
            router_snap_s = self._portfolio_router.snapshot() if hasattr(self, "_portfolio_router") else {}
            raw_reval_s = str(router_snap_s.get("last_evaluation_date") or "")[:10]
            if raw_reval_s:
                try:
                    committed_sync_dates.append(date.fromisoformat(raw_reval_s))
                except ValueError:
                    pass
            if committed_sync_dates and bar_day_sync < max(committed_sync_dates):
                raise PaperTradingError(
                    f"最新扫描榜单日期({bar_day_sync.isoformat()})早于系统已提交最新日期"
                    f"({max(committed_sync_dates).isoformat()})，拒绝倒退同步旧信号"
                )
            # R29-A6: Enforce staleness check on weekends/holidays (min_bar_day = prev_cn_trading_day)
            # AND on trading days once post-close expiry has passed (>= 15:05 or housekeeping done -> today)!
            if now_ref_naive.date().year >= 2025:
                ref_d_sync = now_ref_naive.date()
                if not is_cn_trading_day(ref_d_sync):
                    min_bar_day_sync = prev_cn_trading_day(ref_d_sync)
                elif (
                    (now_ref_naive.hour, now_ref_naive.minute) >= (15, 5)
                    or (
                        hasattr(self.broker, "get_metadata")
                        and self.broker.get_metadata(f"postclose_housekeeping:{ref_d_sync.isoformat()}") is not None
                    )
                ):
                    min_bar_day_sync = ref_d_sync
                else:
                    min_bar_day_sync = prev_cn_trading_day(ref_d_sync)
                if bar_day_sync < min_bar_day_sync:
                    raise PaperTradingError(
                        f"最新扫描榜单日期({bar_day_sync.isoformat()})已落后于有效交易日"
                        f"({min_bar_day_sync.isoformat()})，拒绝加载过期信号"
                    )
            # A06 + N16: Strictly validate EVERY opportunity item (never skip null/corrupt rows into an
            # empty list that would wipe valid existing orders!) and normalize timestamps to CN naive ISO.
            normalized_opps: list[dict[str, Any]] = []
            for opp_chk in latest.get("opportunities") or ():
                if not isinstance(opp_chk, Mapping):
                    raise PaperTradingError("最新扫描榜单包含损坏或非对象格式的候选条目，拒绝同步挂单")
                ana_chk = opp_chk.get("analysis")
                if not isinstance(ana_chk, Mapping):
                    raise PaperTradingError("最新扫描榜单候选条目缺少有效的 analysis 对象，拒绝同步挂单")
                sym_chk = str(ana_chk.get("symbol") or "").strip()
                if not sym_chk:
                    raise PaperTradingError("最新扫描榜单候选条目缺少股票代码，拒绝同步挂单")
                prim_chk = ana_chk.get("primary")
                if not isinstance(prim_chk, Mapping) or not str(prim_chk.get("strategy") or "").strip():
                    raise PaperTradingError(f"最新扫描榜单标的 {sym_chk} 缺少有效的策略计划，拒绝同步挂单")
                plan_chk = prim_chk.get("plan")
                if not isinstance(plan_chk, Mapping):
                    raise PaperTradingError(f"最新扫描榜单标的 {sym_chk} 缺少有效的交易计划字段，拒绝同步挂单")
                try:
                    entry_chk = float(plan_chk.get("entry") or 0.0)
                except (TypeError, ValueError):
                    entry_chk = 0.0
                if not math.isfinite(entry_chk) or entry_chk <= 0:
                    raise PaperTradingError(f"最新扫描榜单标的 {sym_chk} 触发/入场价无效，拒绝同步挂单")
                opp_bt_raw = str(ana_chk.get("bar_time") or "").strip()
                opp_bt_dt = _parse_valid_cn_trading_bar_time(opp_bt_raw)
                if opp_bt_dt is None or opp_bt_dt.date() != bar_day_sync:
                    raise PaperTradingError("最新扫描榜单包含缺失、非交易日或与榜单日期不一致的标的条目，请重新扫描后再同步挂单")
                opp_copy = dict(opp_chk)
                ana_copy = dict(ana_chk)
                ana_copy["bar_time"] = opp_bt_dt.isoformat(timespec="seconds")
                opp_copy["analysis"] = ana_copy
                normalized_opps.append(opp_copy)
            if self.config.market_regime.enabled and not self._regime_state.get("available"):
                raise PaperTradingError("A500市场状态暂不可用，暂不从榜单创建新买单")
            if self.broker.get_metadata("last_scan_strategy_key") != self.active_strategy:
                raise PaperTradingError("最新榜单属于旧策略，请先按当前策略重新扫描")
            if not self._last_scan_permissions_match():
                raise PaperTradingError("板块权限已经变化，最新榜单正在按新股票池重算")
            if self.active_strategy == STRICT_SINGLE_CASH_GATE and not self.broker.entry_route_ready(
                _effective_execution_strategy(self._portfolio_route),
                strict=bool(self.broker.get_settings().get("strict_switch_protection", True)),
            ):
                raise PaperTradingError("当前为空仓路由或旧策略尚未退出，禁止从榜单补挂买单")
            with self._status_lock:
                if (self.config.market_regime.enabled and self.config.market_scan.timeframe == "1d"
                        and str(self._regime_state.get("date") or "")[:10] != bar_day_sync.isoformat()):
                    raise PaperTradingError("市场状态与榜单收盘日不一致，保留已有委托，请在行情更新后重试")
                adjusted = self._regime_adjusted_opportunities(normalized_opps)
            if self.scanner.last_fetches:
                adjusted = self._activity_adjusted_opportunities(adjusted)
            else:
                adjusted = self._restore_persisted_activity_overlays(
                    adjusted, bar_time=bar_time_norm
                )
            now_sync = now_ref_sync
            audit_lock_sync = getattr(self, "_live_audit_lock", None)
            with (audit_lock_sync if audit_lock_sync is not None else nullcontext()):
                with _pinned_audit_clock() as (now_sync, now_sync_cn):
                    audit_day_iso = now_sync_cn.date().isoformat()
                    pre_audit_sync = (
                        self._capture_live_audit_pre_external(audit_day_iso)
                        if now_sync_cn.hour < 15
                        else None
                    )
                    pub_b_sync = (
                        str(self.broker.get_metadata("published_scan_batch") or "").strip()
                        if hasattr(self.broker, "get_metadata")
                        else ""
                    )
                    com_b_sync = (
                        str(self.broker.get_metadata("last_committed_scan_batch") or "").strip()
                        if hasattr(self.broker, "get_metadata")
                        else ""
                    )
                    had_uncommitted_sync = bool(pub_b_sync and pub_b_sync != com_b_sync)
                    replace_pending_sync = (not order_matching_session_open(now_sync)) or had_uncommitted_sync
                    committed_batch_val = pub_b_sync or bar_time_norm
                    tx_ctx = (
                        self.broker.atomic_transaction()
                        if hasattr(self.broker, "atomic_transaction")
                        else nullcontext()
                    )
                    applied_f8_sync: dict[str, Any] | None = None
                    recovered_top7_fp = ""
                    recovered_top7_as_of = ""
                    live_f8_wl_sync: dict[str, Any] | None = None
                    cleared_stale_f8_sync = False
                    last_auto_scan_bar_sync: str | None = None
                    need_fresh_f8_sync = False
                    with tx_ctx:
                        # A08: Re-verify scan status, strategy, board permissions, AND exact file/content digest
                        # right before atomic commit so ANY concurrent replacement (same timestamp, older timestamp,
                        # missing timestamp, lower coverage, or empty list) aborts cleanly!
                        with self._status_lock:
                            bad_stages_tx = (
                                {"data_error"}
                                if _allow_uncommitted_recovery
                                else {"data_error", "error"}
                            )
                            if self._scan_status.get("running") or self._scan_status.get("stage") in bad_stages_tx:
                                raise PaperTradingError("扫描状态已变化，旧同步请求已取消，请等待扫描完成后重试")
                        if self.broker.get_metadata("last_scan_strategy_key") != self.active_strategy:
                            raise PaperTradingError("策略已切换，旧同步请求已取消，请重新扫描后再开启")
                        if not self._last_scan_permissions_match():
                            raise PaperTradingError("板块权限已变更，旧同步请求已取消，请等待新股票池重扫完成")
                        if raw_bytes_before is not None:
                            try:
                                raw_bytes_after = scan_file_path.read_bytes() if scan_file_path.exists() else None
                            except OSError:
                                raw_bytes_after = None
                            if raw_bytes_after is None or raw_bytes_after != raw_bytes_before:
                                raise PaperTradingError("扫描榜单文件在提交过程中已发生变化，旧同步请求已取消，请刷新后重试")
                        fresh_check = self._load_latest_scan()
                        if not isinstance(fresh_check, dict) or fresh_check.get("scan_status") in {"corrupted", "missing"}:
                            raise PaperTradingError("最新扫描榜单文件已失效或缺失，旧同步请求已取消")
                        if _scan_payload_digest(fresh_check) != latest_digest_before:
                            raise PaperTradingError("最新扫描榜单内容已变化，旧同步请求已取消，请刷新后重试")
                        if _allow_uncommitted_recovery and not enable_auto:
                            if not self._is_auto_enabled() or not self._has_uncommitted_published_scan():
                                if _recovery_outcome is not None:
                                    _recovery_outcome["skipped"] = True
                                return [], False
                        if _is_last_scan_stateful_preview():
                            if _allow_uncommitted_recovery and not enable_auto:
                                if _recovery_outcome is not None:
                                    _recovery_outcome["skipped"] = True
                                return [], False
                            raise PaperTradingError(
                                "当前最新榜单属于有状态策略的仅预览扫描，尚未推进周锁或调仓计数，请先重新执行完整扫描后再同步挂单"
                            )
                        # C4-1: Re-verify `_published_report_matches_batch` inside `tx_ctx` right before
                        # `sync_signals` / `set_committed_scan_batch` so a mismatched/preview report can
                        # NEVER disarm N59 quarantine or clear `published_scan_batch_info`!
                        pub_b_cur = _current_published_batch()
                        has_pub_info_tx = bool(
                            hasattr(self.broker, "get_metadata")
                            and self.broker.get_metadata("published_scan_batch_info")
                        )
                        uncommitted_tx = self._has_uncommitted_published_scan()
                        report_matches_pub = bool(
                            pub_b_cur and self._published_report_matches_batch(fresh_check, pub_b_cur)
                        )
                        if _allow_uncommitted_recovery or uncommitted_tx or (pub_b_cur and has_pub_info_tx):
                            if pub_b_cur and _is_stateful_preview_batch(pub_b_cur):
                                if _allow_uncommitted_recovery and not enable_auto:
                                    if _recovery_outcome is not None:
                                        _recovery_outcome["skipped"] = True
                                    return [], False
                                raise PaperTradingError(
                                    "当前待提交榜单属于有状态策略的仅预览扫描，尚未推进周锁或调仓计数，请先重新执行完整扫描后再同步挂单"
                                )
                            if not report_matches_pub:
                                if _allow_uncommitted_recovery and not enable_auto:
                                    if _recovery_outcome is not None:
                                        _recovery_outcome["skipped"] = True
                                    return [], False
                                raise PaperTradingError(
                                    "最新扫描榜单文件在提交前与待提交的已发布扫描批次不一致，已取消同步以保持批次隔离"
                                )
                        replace_pending_sync = (not order_matching_session_open(now_sync)) or uncommitted_tx
                        # Restore new batch's Top-7 watchlist atomically BEFORE applying F8 scaling
                        # so recovery after a crash between report write and watchlist persistence
                        # never evaluates F8 against an obsolete Top-7 watchlist!
                        if report_matches_pub and has_pub_info_tx:
                            pi_tx_obj = _json_object(
                                self.broker.get_metadata("published_scan_batch_info")
                            )
                            rec_top7 = (
                                pi_tx_obj.get("top7_watchlist")
                                if isinstance(pi_tx_obj, Mapping)
                                else None
                            )
                            if isinstance(rec_top7, Mapping) and rec_top7.get("items"):
                                self.broker.set_metadata(
                                    "open_sentiment_top7_watchlist",
                                    json.dumps(rec_top7, ensure_ascii=False),
                                )
                                recovered_top7_fp = watchlist_fingerprint(rec_top7)
                                recovered_top7_as_of = str(rec_top7.get("as_of") or "")[:10]
                                live_f8_wl_sync = dict(rec_top7)
                        if live_f8_wl_sync is None and hasattr(self.broker, "get_metadata"):
                            wl_cur_sync = _json_object(
                                self.broker.get_metadata("open_sentiment_top7_watchlist")
                            )
                            if isinstance(wl_cur_sync, Mapping) and wl_cur_sync:
                                live_f8_wl_sync = dict(wl_cur_sync)
                        created = self.broker.sync_signals(
                            adjusted,
                            replace_pending_buys=replace_pending_sync,
                        )
                        # C4-3 + R9-C6: If today's F8 snapshot is already cached (and live execution clock
                        # inside `_live_audit_lock` is strictly <15:00), immediately scale newly synced
                        # orders inside the same atomic tx (matching `_scan_job`) and record it in audit.
                        if now_sync_cn.hour < 15 and hasattr(self.broker, "apply_open_sentiment_scale"):
                            f8_cfg_sync = getattr(self, "_open_sentiment_config", None)
                            if f8_cfg_sync is None or bool(getattr(f8_cfg_sync, "enabled", True)):
                                raw_snap_ref = getattr(self, "_open_sentiment_snapshot", None)
                                snap_sync = dict(raw_snap_ref) if isinstance(raw_snap_ref, Mapping) else {}
                                if snap_sync.get("trading_date") != audit_day_iso and hasattr(
                                    self.broker, "get_metadata"
                                ):
                                    snap_meta = _json_object(
                                        self.broker.get_metadata("open_sentiment_brake_last")
                                    ) or {}
                                    if snap_meta.get("trading_date") == audit_day_iso:
                                        snap_sync = snap_meta
                                wl_live_s = (
                                    _json_object(
                                        self.broker.get_metadata("open_sentiment_top7_watchlist")
                                    )
                                    if hasattr(self.broker, "get_metadata")
                                    else None
                                )
                                has_wl_items_s = isinstance(wl_live_s, Mapping) and bool(wl_live_s.get("items"))
                                wl_live_fp_s = watchlist_fingerprint(wl_live_s) if has_wl_items_s else ""
                                wl_live_as_s = str(wl_live_s.get("as_of") or "")[:10] if has_wl_items_s else ""
                                snap_t7_s = snap_sync.get("top7") or {}
                                snap_fp_s = str(
                                    snap_sync.get("watchlist_fingerprint")
                                    or (
                                        snap_t7_s.get("watchlist_fingerprint")
                                        if isinstance(snap_t7_s, Mapping)
                                        else ""
                                    )
                                    or ""
                                )
                                snap_as_s = str(
                                    snap_sync.get("watchlist_as_of")
                                    or (
                                        snap_t7_s.get("watchlist_as_of")
                                        if isinstance(snap_t7_s, Mapping)
                                        else ""
                                    )
                                    or ""
                                )[:10]
                                # R31-B3: Align watchlist fingerprint & as_of matching with `_apply_f8_scale_with_optional_audit`
                                snap_fp_ok_s = not (
                                    (wl_live_fp_s and snap_fp_s != wl_live_fp_s)
                                    or (wl_live_as_s and snap_as_s != wl_live_as_s)
                                    or (not wl_live_fp_s and bool(snap_fp_s))
                                )
                                if (
                                    snap_sync.get("trading_date") == audit_day_iso
                                    and snap_fp_ok_s
                                    and is_valid_f8_timestamp(snap_sync.get("evaluated_at"))
                                ):
                                    self.broker.apply_open_sentiment_scale(
                                        now_sync_cn.date(),
                                        snap_sync,
                                        config=f8_cfg_sync,
                                        now_time=now_sync,
                                    )
                                    applied_f8_sync = snap_sync
                                elif order_matching_session_open(now_sync):
                                    need_fresh_f8_sync = True
                                if recovered_top7_fp or recovered_top7_as_of:
                                    cur_sm_s = (
                                        _json_object(
                                            self.broker.get_metadata("open_sentiment_brake_last")
                                        )
                                        if hasattr(self.broker, "get_metadata")
                                        else None
                                    ) or {}
                                    cur_sm_t7 = cur_sm_s.get("top7") or {}
                                    cur_sm_fp = str(
                                        cur_sm_s.get("watchlist_fingerprint")
                                        or (
                                            cur_sm_t7.get("watchlist_fingerprint")
                                            if isinstance(cur_sm_t7, Mapping)
                                            else ""
                                        )
                                        or ""
                                    )
                                    cur_sm_as = str(
                                        cur_sm_s.get("watchlist_as_of")
                                        or (
                                            cur_sm_t7.get("watchlist_as_of")
                                            if isinstance(cur_sm_t7, Mapping)
                                            else ""
                                        )
                                        or ""
                                    )[:10]
                                    if cur_sm_s and (
                                        (recovered_top7_fp and cur_sm_fp != recovered_top7_fp)
                                        or (recovered_top7_as_of and cur_sm_as != recovered_top7_as_of)
                                    ):
                                        if hasattr(self.broker, "delete_metadata"):
                                            self.broker.delete_metadata("open_sentiment_brake_last")
                                            cleared_stale_f8_sync = True
                        # N59 + C4-1: Only advance `last_committed_scan_batch` and clear
                        # `published_scan_batch_info` when the on-disk report matches `pub_b_cur`
                        # (or no uncommitted batch / batch_info quarantine is active).
                        if hasattr(self.broker, "set_committed_scan_batch"):
                            if not pub_b_cur:
                                committed_batch_val = bar_time_norm
                                self.broker.set_committed_scan_batch(committed_batch_val)
                            elif report_matches_pub or not uncommitted_tx:
                                committed_batch_val = pub_b_cur
                                self.broker.set_committed_scan_batch(committed_batch_val)
                            else:
                                committed_batch_val = ""
                        if hasattr(self.broker, "delete_metadata") and (
                            not pub_b_cur or report_matches_pub or (not uncommitted_tx and not has_pub_info_tx)
                        ):
                            self.broker.delete_metadata("published_scan_batch_info")
                            self.broker.delete_metadata("last_scan_stateful_preview_only")
                        enabled = False
                        if enable_auto:
                            enabled = self.broker.set_auto_enabled(True)
                        if bar_time_norm and (
                            enable_auto or (_allow_uncommitted_recovery and self._is_auto_enabled())
                        ):
                            if hasattr(self.broker, "set_metadata"):
                                self.broker.set_metadata("last_auto_scan_bar", bar_time_norm)
                                last_auto_scan_bar_sync = bar_time_norm
                        sync_gen = int(getattr(self, "_strategy_or_reset_gen", 0))
                    if _allow_uncommitted_recovery:
                        with self._status_lock:
                            self._scan_failures = 0
                            self._scan_retry_at = 0.0
                            if self._scan_status.get("stage") == "error":
                                self._scan_status.update(
                                    running=False,
                                    stage="complete",
                                    message="已自动恢复未提交扫描批次的自动挂单",
                                    finished_at=_now(),
                                    error=None,
                                )
                    # N26 + N59 + C4-3 + R9-C6 + R13-C1/C3: Record live-audit external action(s) after atomic commit
                    # using the exact pinned `now_sync` sampled inside `_live_audit_lock`.
                    if now_sync_cn.hour < 15:
                        sync_audit_payload: dict[str, Any] = {
                            "opportunities": adjusted,
                            "replace_pending_buys": replace_pending_sync,
                            "committed_scan_batch": committed_batch_val,
                        }
                        if last_auto_scan_bar_sync:
                            sync_audit_payload["last_auto_scan_bar"] = last_auto_scan_bar_sync
                        if live_f8_wl_sync is not None:
                            sync_audit_payload["f8_watchlist"] = live_f8_wl_sync
                        if cleared_stale_f8_sync:
                            sync_audit_payload["clear_stale_f8_snapshot"] = True
                        if applied_f8_sync is not None:
                            sync_audit_payload["f8_snapshot"] = applied_f8_sync
                        self._record_live_audit_external_action(
                            "sync_signals",
                            sync_audit_payload,
                            occurred_at=now_sync,
                            pre_state=pre_audit_sync,
                        )
                        if enable_auto:
                            self._record_live_audit_external_action(
                                "set_auto_enabled",
                                {"enabled": True},
                                occurred_at=now_sync,
                            )
        # R29-A3: Acquire `_open_sentiment_lock` AFTER releasing `sync_lock` (`_auto_sync_lock`)
        # so emergency `/api/auto {enabled: false}` never stalls behind F8 checks!
        if recovered_top7_fp or recovered_top7_as_of:
            with self._open_sentiment_lock:
                cur_s_r = dict(self._open_sentiment_snapshot or {})
                cur_t7_r = cur_s_r.get("top7") or {}
                cur_fp_r = str(
                    cur_s_r.get("watchlist_fingerprint")
                    or (cur_t7_r.get("watchlist_fingerprint") if isinstance(cur_t7_r, Mapping) else "")
                    or ""
                )
                cur_as_r = str(
                    cur_s_r.get("watchlist_as_of")
                    or (cur_t7_r.get("watchlist_as_of") if isinstance(cur_t7_r, Mapping) else "")
                    or ""
                )[:10]
                if cur_s_r and (
                    (recovered_top7_fp and cur_fp_r != recovered_top7_fp)
                    or (recovered_top7_as_of and cur_as_r != recovered_top7_as_of)
                ):
                    self._open_sentiment_snapshot = {}
                    self._open_sentiment_retry_at = 0.0
                    self._open_sentiment_retry_pre_continuous = False
        if _skip_post_commit_io:
            if created and getattr(self, "_corporate_actions_enabled", False):
                try:
                    new_syms_io = sorted(
                        {normalize_symbol(str(o["symbol"]))[-6:] for o in created if o.get("symbol")}
                    )
                    if new_syms_io:
                        d_iso_io = now_sync.date().isoformat()
                        cur_r_io = set(self._load_ca_retry_symbols(d_iso_io))
                        cur_r_io.update(new_syms_io)
                        self._save_ca_retry_symbols(d_iso_io, sorted(cur_r_io))
                except Exception:
                    pass
            # R14-C4: When uncommitted startup recovery skips slow post-commit HTTP I/O inside a
            # bear window with F5 defensive ETF enabled, schedule the deferred rebalance retry so
            # `_market_check_tick` runs it asynchronously right after startup.
            if bar_day_sync is not None and hasattr(self.broker, "set_metadata"):
                effective_route_io = _effective_execution_strategy(
                    getattr(self, "_portfolio_route", None) or {}
                )
                in_bear_window_io = (
                    (
                        self.active_strategy == STRICT_SINGLE_CASH_GATE
                        and effective_route_io == BEAR_CASH_SLEEVE
                    )
                    or self.active_strategy == BEAR_CASH_SLEEVE
                )
                if in_bear_window_io and getattr(
                    getattr(self, "_bear_sleeve_config", None), "enable_defensive_etf", False
                ):
                    try:
                        self.broker.set_metadata(
                            f"bear_defensive_etf_plan_retry:{bar_day_sync.isoformat()}",
                            json.dumps(
                                {
                                    "reason": "uncommitted_recovery_deferred",
                                    "require_live_auto": True,
                                },
                                ensure_ascii=False,
                            ),
                        )
                    except Exception:
                        pass
            return created, enabled
        # Release `_auto_sync_lock` BEFORE slow HTTP I/O (CA lookup & ETF daily bar downloads)
        # so an emergency `/api/auto {enabled: false}` pause NEVER blocks behind network timeouts!
        # Post-commit follow-up tasks are strictly best-effort and never roll back committed orders.
        if need_fresh_f8_sync:
            try:
                self._run_open_sentiment_guard(
                    replay_time.get() or _dash_cn_now(),
                    live_clock=(replay_time.get() is None),
                )
            except Exception:
                pass
        try:
            self._sync_ca_for_new_orders(created, adjusted, now_sync)
        except Exception as exc:  # noqa: BLE001
            if hasattr(self.broker, "log_event"):
                try:
                    self.broker.log_event(
                        "WARNING",
                        "CORP_ACTION",
                        f"同步挂单后权息核验异常，已转入重试队列：{readable_error(exc)}",
                    )
                except Exception:
                    pass
        closed_date = bar_day_sync
        if closed_date is not None:
            effective_route = _effective_execution_strategy(self._portfolio_route)
            in_bear_window = (
                (
                    self.active_strategy == STRICT_SINGLE_CASH_GATE
                    and effective_route == BEAR_CASH_SLEEVE
                )
                or self.active_strategy == BEAR_CASH_SLEEVE
            )
            if in_bear_window and self._bear_sleeve_config.enable_defensive_etf:
                try:
                    self._run_bear_defensive_etf_rebalance(
                        closed_date,
                        in_bear_window=True,
                        should_queue=True,
                        require_live_auto=bool(enable_auto or _allow_uncommitted_recovery),
                        expected_gen=sync_gen,
                    )
                except Exception as exc:  # noqa: BLE001
                    if hasattr(self.broker, "log_event"):
                        try:
                            self.broker.log_event(
                                "WARNING",
                                "ORDER",
                                f"同步挂单后防守ETF调仓检查异常，将在下次扫描重试：{readable_error(exc)}",
                            )
                        except Exception:
                            pass
        return created, enabled

    def sync_latest_signals(self) -> list[dict[str, Any]]:
        created, _ = self._sync_latest_signals_core(enable_auto=False)
        return created

    def analyze_symbol(self, symbol: str, timeframe: str) -> dict[str, Any]:
        if not normalize_symbol(str(symbol or "")):
            raise ValueError("股票代码无效")
        if str(timeframe or "") not in _SUPPORTED_ANALYZE_TIMEFRAMES:
            raise ValueError(f"不支持周期：{timeframe!r}")
        # R30-B1 (S07): Run read-only UI `/api/analyze` against the isolated `display_kline_provider`
        # so browsing symbols NEVER warms/pollutes live trading K-line cache, `_expected_closed_day`,
        # rate limiters, or circuit breakers! (Preserves test-injected stub `analysis_service`.)
        disp_kline = getattr(self, "display_kline_provider", None)
        if isinstance(self.analysis_service, AnalysisService) and disp_kline is not None:
            result = AnalysisService(
                self.analysis_service.config, provider=disp_kline
            ).analyze_symbol(symbol, timeframe=timeframe)
        else:
            result = self.analysis_service.analyze_symbol(symbol, timeframe=timeframe)
        payload = result.to_dict()
        try:
            payload["realtime_quote"] = self.display_realtime_provider.fetch(
                symbol, force=True
            ).to_dict()
        except Exception as exc:  # noqa: BLE001
            payload["realtime_quote"] = {
                "quote_available": False,
                "error": str(exc),
            }
        return payload

    def quote(self, symbol: str) -> dict[str, Any]:
        if not normalize_symbol(str(symbol or "")):
            raise ValueError("股票代码无效")
        return self.display_realtime_provider.fetch(symbol, force=True).to_dict()

    def _manual_immediate_quote_time(
        self,
        quote: RealtimeQuote,
        submitted_dt: datetime,
        post_fetch_dt: datetime,
    ) -> str | None:
        """Return `quote.last_trade_time` ONLY when strictly valid and newer than order acceptance."""
        if not (
            order_matching_session_open(submitted_dt)
            and order_matching_session_open(post_fetch_dt)
            and not is_stock_closing_call_auction(submitted_dt, quote.symbol)
            and not is_stock_closing_call_auction(post_fetch_dt, quote.symbol)
        ):
            return None
        if not is_quote_matching_valid(quote, post_fetch_dt, max_age_seconds=60.0):
            return None
        raw_ltt = getattr(quote, "last_trade_time", None)
        if not raw_ltt:
            return None
        q_naive = _parse_cn_naive_dt(raw_ltt)
        if q_naive is None:
            return None
        sub_naive = _to_cn_naive_dt(submitted_dt)
        if q_naive.date() != sub_naive.date() or q_naive <= sub_naive:
            return None
        if is_stock_closing_call_auction(q_naive, quote.symbol):
            return None
        return str(raw_ltt)

    @staticmethod
    def _quote_is_for_date(raw_ltt: Any, target_date: date) -> bool:
        dt = _parse_cn_naive_dt(raw_ltt)
        return dt is not None and dt.date() == target_date

    def _load_ca_retry_symbols(self, day_iso: str) -> list[str]:
        if not hasattr(self.broker, "get_metadata"):
            return []
        raw = self.broker.get_metadata(f"corp_action_retry_symbols:{day_iso}")
        if not raw:
            return []
        try:
            items = json.loads(str(raw))
        except Exception:
            return []
        if not isinstance(items, list):
            return []
        return sorted({normalize_symbol(str(s))[-6:] for s in items if str(s).strip()})

    def _save_ca_retry_symbols(self, day_iso: str, symbols: list[str]) -> None:
        key = f"corp_action_retry_symbols:{day_iso}"
        clean = sorted({normalize_symbol(str(s))[-6:] for s in symbols if str(s).strip()})
        if clean:
            if hasattr(self.broker, "set_metadata"):
                self.broker.set_metadata(key, json.dumps(clean, ensure_ascii=False))
        elif hasattr(self.broker, "delete_metadata"):
            self.broker.delete_metadata(key)

    def _fetch_same_day_ex_ref_map(
        self, symbols: Iterable[str], sync_date: date
    ) -> dict[str, float]:
        """Fetch verified same-day exchange `previous_close` (`ex_ref_price`) for `symbols` (C18)."""
        clean = sorted({normalize_symbol(str(s))[-6:] for s in symbols if str(s).strip()})
        if not clean or not hasattr(self, "realtime_provider"):
            return {}
        out: dict[str, float] = {}
        try:
            fetch_many = self.realtime_provider.fetch_many
            try:
                live_qs = fetch_many(clean, force=True)
            except TypeError:
                live_qs = fetch_many(clean)
            for q_sym, q_obj in (live_qs or {}).items():
                pc = float(getattr(q_obj, "previous_close", 0.0) or 0.0)
                ltt = getattr(q_obj, "last_trade_time", None)
                c6 = normalize_symbol(str(q_sym))[-6:]
                if c6 and pc > 0 and self._quote_is_for_date(ltt, sync_date):
                    out[c6] = pc
        except Exception:
            pass
        return out

    def _prefetch_corporate_actions_for_sync(
        self,
        trading_date: date,
        *,
        symbols: Iterable[str] | None = None,
        lookback_days: int = 45,
    ) -> tuple[Callable[[str], list[Any]], list[str]] | None:
        """R8-C2 + R9-C4: Fetch corporate actions over HTTP OUTSIDE `_live_audit_lock`.

        Returns `(cached_fetcher, prefetched_symbols)` to pass into `sync_broker_corporate_actions`,
        or `None` when `sync_broker_corporate_actions` has been monkeypatched by tests so patched
        spies still observe their original invocation signature under `_live_audit_lock`.
        """
        if sync_broker_corporate_actions is not _DEFAULT_SYNC_BROKER_CORPORATE_ACTIONS:
            return None
        if symbols is not None:
            candidate_syms = sorted(
                {normalize_symbol(str(s))[-6:] for s in symbols if normalize_symbol(str(s))}
            )
        elif hasattr(self.broker, "recent_corporate_action_symbols"):
            candidate_syms = sorted(
                {
                    normalize_symbol(str(s))[-6:]
                    for s in (
                        self.broker.recent_corporate_action_symbols(
                            trading_date, lookback_days=lookback_days
                        )
                        or ()
                    )
                    if normalize_symbol(str(s))
                }
            )
        else:
            st_pre = self.broker.dashboard_state() if hasattr(self.broker, "dashboard_state") else {}
            candidate_syms = sorted(
                {
                    normalize_symbol(str(p.get("symbol") or ""))[-6:]
                    for p in (st_pre.get("positions") or ())
                    if normalize_symbol(str(p.get("symbol") or ""))
                }
            )
        day_iso = trading_date.isoformat()
        prefetched: dict[str, list[Any] | BaseException] = {}
        fetch_stock_fn = _corporate_actions_mod.fetch_stock_corporate_actions
        for sym in candidate_syms:
            prior_fail_raw = (
                str(self.broker.get_metadata(f"corp_action_sync_failed:{sym}:{day_iso}") or "")
                if hasattr(self.broker, "get_metadata")
                else ""
            )
            has_exchange_conflict = prior_fail_raw.startswith(
                (
                    "exchange_prev_close_conflict:",
                    "buy_signal_prev_close_conflict:",
                    "applied_ca_prev_close_conflict:",
                    "applied_ca_buy_prev_close_conflict:",
                )
            )
            extra_yrs_pre: set[int] = set()
            if hasattr(self.broker, "pending_corporate_action_ex_dates"):
                try:
                    extra_yrs_pre = {d.year for d in self.broker.pending_corporate_action_ex_dates(sym)}
                except Exception:
                    extra_yrs_pre = set()
            try:
                fetch_kw: dict[str, Any] = {
                    "year": trading_date.year,
                    "trading_date": trading_date,
                    "lookback_days": lookback_days,
                }
                if has_exchange_conflict:
                    fetch_kw["cross_check_missing_date"] = True
                if extra_yrs_pre:
                    fetch_kw["extra_years"] = extra_yrs_pre
                try:
                    acts = fetch_stock_fn(sym, **fetch_kw)
                except TypeError:
                    fetch_kw.pop("extra_years", None)
                    acts = fetch_stock_fn(sym, **fetch_kw)
                prefetched[sym] = list(acts)
            except Exception as exc:  # noqa: BLE001
                prefetched[sym] = exc

        def _cached_fetcher(sym_req: str) -> list[Any]:
            c6 = normalize_symbol(str(sym_req))[-6:]
            if c6 in prefetched:
                val = prefetched[c6]
                if isinstance(val, BaseException):
                    raise val
                return list(val)
            raise _corporate_actions_mod.CorporateActionFetchError(
                f"{c6}: 并发新增标的未在预拉取快照中，将在下轮重试"
            )

        return _cached_fetcher, list(candidate_syms)

    def _sync_ca_for_new_orders(
        self,
        created: list[dict[str, Any]],
        opportunities: list[dict[str, Any]],
        now_sync: datetime,
    ) -> None:
        """Run immediate CA verification for newly created candidate orders using SAME-DAY exchange `previous_close`.

        NEVER passes qfq-adjusted `last_close` as `prior_close_map` and NEVER trusts a prior-day
        closing snapshot's `previous_close` (which is T-2's close!) as today's ex-rights reference.
        Persists any failed symbols into `corp_action_retry_symbols:{day}` so `_market_check_tick`
        retries even after the daily `corp_actions_checked` marker is set or across restarts.
        """
        if not created or not getattr(self, "_corporate_actions_enabled", False):
            return
        new_syms = sorted(
            {normalize_symbol(str(o["symbol"]))[-6:] for o in created if o.get("symbol")}
        )
        if not new_syms:
            return
        sync_date = now_sync.date()
        day_iso = sync_date.isoformat()
        ex_ref_map: dict[str, float] = {}
        for opp in opportunities or ():
            ana = opp.get("analysis") or {}
            s_code = normalize_symbol(str(ana.get("symbol") or ""))[-6:]
            rq = ana.get("realtime_quote") or {}
            if not isinstance(rq, Mapping):
                continue
            raw_pc = rq.get("previous_close")
            try:
                pc = float(raw_pc) if raw_pc not in (None, "", "-") else 0.0
                if not math.isfinite(pc):
                    pc = 0.0
            except (TypeError, ValueError):
                pc = 0.0
            if s_code and pc > 0 and self._quote_is_for_date(rq.get("last_trade_time"), sync_date):
                ex_ref_map[s_code] = pc
        missing_ref = [s for s in new_syms if s not in ex_ref_map]
        if missing_ref:
            try:
                fetch_many = self.realtime_provider.fetch_many
                try:
                    live_qs = fetch_many(missing_ref, force=True)
                except TypeError:
                    live_qs = fetch_many(missing_ref)
                for q_sym, q_obj in (live_qs or {}).items():
                    pc = float(getattr(q_obj, "previous_close", 0.0) or 0.0)
                    ltt = getattr(q_obj, "last_trade_time", None)
                    c6 = normalize_symbol(str(q_sym))[-6:]
                    if c6 and pc > 0 and self._quote_is_for_date(ltt, sync_date):
                        ex_ref_map[c6] = pc
            except Exception:
                pass
        pre_sync_vers = (
            self.broker.ca_retry_versions_snapshot(day_iso)
            if hasattr(self.broker, "ca_retry_versions_snapshot")
            else None
        )
        # R32-A7: Record whether caller was on live wall-clock BEFORE slow CA HTTP prefetch
        # so prefetches taking >300s STILL use current wall-clock (never backdating into <15:00)!
        live_clock_ca = replay_time.get() is None
        eff_ca_now_start = self._effective_ca_clock(now_sync, live_clock=live_clock_ca)
        if self._in_postclose_audit_gap(day_iso, eff_ca_now_start):
            existing_retries = set(self._load_ca_retry_symbols(day_iso))
            existing_retries.update(new_syms)
            self._save_ca_retry_symbols(day_iso, sorted(existing_retries))
            return
        # R8-C2: Perform slow HTTP corporate-action fetches OUTSIDE `_live_audit_lock`, then
        # acquire `_live_audit_lock` and re-check `_in_postclose_audit_gap` right before mutating SQLite!
        prefetched_ca = self._prefetch_corporate_actions_for_sync(
            sync_date, symbols=new_syms
        )
        # R7-C6 + R9-C3: Serialize broker-mutating CA sync under `_live_audit_lock` (respecting lock DAG:
        # called after `_auto_sync_lock` is released), pin `replay_time` to `eff_ca_now_cn` when <15:00
        # so live SQLite timestamps match `ticks.jsonl`, and flush intraday CA diffs without dropping them!
        audit_lock_ca = getattr(self, "_live_audit_lock", None)
        with (audit_lock_ca if audit_lock_ca is not None else nullcontext()):
            eff_ca_now = self._effective_ca_clock(now_sync, live_clock=live_clock_ca)
            eff_ca_now_cn = _to_cn_naive_dt(eff_ca_now)
            if self._in_postclose_audit_gap(day_iso, eff_ca_now):
                existing_retries = set(self._load_ca_retry_symbols(day_iso))
                existing_retries.update(new_syms)
                self._save_ca_retry_symbols(day_iso, sorted(existing_retries))
                return
            pre_audit_ca = (
                self._capture_live_audit_pre_external(day_iso)
                if (eff_ca_now_cn.date().isoformat() == day_iso and eff_ca_now_cn.hour < 15)
                else None
            )
            pin_tok_ca = (
                replay_time.set(eff_ca_now_cn)
                if (
                    replay_time.get() is None
                    and eff_ca_now_cn.date().isoformat() == day_iso
                    and eff_ca_now_cn.hour < 15
                )
                else None
            )
            try:
                ca_sync_kwargs: dict[str, Any] = {
                    "snapshot_phase": "preopen",
                    "symbols": new_syms,
                    "ex_ref_price_map": ex_ref_map,
                    "retry_versions_snapshot": pre_sync_vers,
                }
                if prefetched_ca is not None:
                    ca_sync_kwargs["fetcher"] = prefetched_ca[0]
                try:
                    ca_res = sync_broker_corporate_actions(
                        self.broker,
                        sync_date,
                        **ca_sync_kwargs,
                    )
                except TypeError:
                    ca_sync_kwargs.pop("retry_versions_snapshot", None)
                    ca_res = sync_broker_corporate_actions(
                        self.broker,
                        sync_date,
                        **ca_sync_kwargs,
                    )
                existing_retries = set(self._load_ca_retry_symbols(day_iso))
                keep_unconf_new = set(ca_res.get("unconfirmed_date_symbols") or []) | set(
                    ca_res.get("unverified_due_symbols") or []
                ) | set(ca_res.get("retry_version_advanced_symbols") or [])
                if ca_res.get("errors"):
                    failed_syms: set[str] = set()
                    for err in ca_res["errors"]:
                        prefix = str(err).split(":", 1)[0].split("(", 1)[0].strip()
                        if prefix and len(prefix) >= 6 and prefix[-6:].isdigit():
                            failed_syms.add(prefix[-6:])
                    if not failed_syms:
                        failed_syms.update(new_syms)
                    existing_retries.update(failed_syms | keep_unconf_new)
                    self._save_ca_retry_symbols(day_iso, sorted(existing_retries))
                    self._ca_retry_after = time.monotonic() + 60.0
                    err_txt = "；".join(str(e) for e in ca_res["errors"][:3])
                    self.broker.log_event(
                        "WARNING",
                        "CORP_ACTION",
                        f"新挂单除权核验存在异常，将于60秒后重试：{err_txt}",
                    )
                else:
                    removable_new = [s for s in new_syms if s not in keep_unconf_new]
                    if keep_unconf_new:
                        existing_retries.update(keep_unconf_new)
                        self._save_ca_retry_symbols(day_iso, sorted(existing_retries))
                        urgent_new_ret = bool(
                            ca_res.get("unverified_due_symbols")
                            or ca_res.get("retry_version_advanced_symbols")
                        )
                        self._ca_retry_after = time.monotonic() + (60.0 if urgent_new_ret else 300.0)
                        self._ca_retry_armed_pre_0925 = (now_sync.hour, now_sync.minute) < (9, 25)
                        self._ca_retry_seen_day = day_iso
                        self._ca_retry_seen_syms = set(self._load_ca_retry_symbols(day_iso))
                        self._ca_retry_seen_vers = (
                            self.broker.ca_retry_versions_snapshot(day_iso)
                            if hasattr(self.broker, "ca_retry_versions_snapshot")
                            else {}
                        )
                    if removable_new:
                        if hasattr(self.broker, "remove_ca_retry_symbols"):
                            try:
                                self.broker.remove_ca_retry_symbols(
                                    day_iso, removable_new, snapshot_versions=pre_sync_vers
                                )
                            except TypeError:
                                self.broker.remove_ca_retry_symbols(day_iso, removable_new)
                        else:
                            remaining = sorted(existing_retries - set(removable_new))
                            self._save_ca_retry_symbols(day_iso, remaining)
            except Exception as exc:  # noqa: BLE001
                existing_retries = set(self._load_ca_retry_symbols(day_iso))
                existing_retries.update(new_syms)
                self._save_ca_retry_symbols(day_iso, sorted(existing_retries))
                for sym in new_syms:
                    if hasattr(self.broker, "delete_metadata"):
                        self.broker.delete_metadata(f"corp_action_checked_ok:{sym}:{day_iso}")
                    if hasattr(self.broker, "set_metadata"):
                        self.broker.set_metadata(
                            f"corp_action_sync_failed:{sym}:{day_iso}",
                            str(exc)[:200],
                        )
                self._ca_retry_after = time.monotonic() + 60.0
                try:
                    self.broker.log_event(
                        "WARNING",
                        "CORP_ACTION",
                        f"新挂单除权核验失败，将于60秒后重试：{readable_error(exc)}",
                    )
                except Exception:
                    pass
            finally:
                if pin_tok_ca is not None:
                    replay_time.reset(pin_tok_ca)
                self._flush_live_audit_ca_sync(
                    day_iso,
                    occurred_at=eff_ca_now_cn,
                    pre_state=pre_audit_ca,
                )

    @staticmethod
    def _effective_ca_clock(
        ref_dt: datetime | None = None, *, live_clock: bool | None = None
    ) -> datetime:
        rt = replay_time.get()
        if rt is not None:
            return rt
        wall = _dash_cn_now()
        if ref_dt is None:
            return wall
        ref_naive = (
            ref_dt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            if ref_dt.tzinfo is not None
            else ref_dt
        )
        # R32-A7: On live wall-clock calls, NEVER backdate to stale `ref_dt` after a >300s HTTP prefetch!
        if live_clock is True and ref_naive.date() == wall.date():
            return wall
        if ref_naive.date() == wall.date() and abs((wall - ref_naive).total_seconds()) < 300.0:
            return wall
        return ref_dt

    def _seal_close_inputs(self, day_iso: str, now: datetime) -> None:
        audit = getattr(self, "_live_audit", None)
        if now.hour < 15 or now.date().isoformat() != day_iso or audit is None:
            return
        guard = getattr(self, "_live_audit_lock", None)
        with (guard if guard is not None else nullcontext()):
            if isinstance(self.broker, PaperBroker) and (Path(audit.base_dir) / day_iso / "ticks.jsonl").is_file():
                seal_close_inputs(self.broker, day_iso, now)

    def _postclose_writes_pending(self, day_iso: str) -> bool:
        return hasattr(self.broker, "get_metadata") and any(
            self.broker.get_metadata(f"{prefix}:{day_iso}") is not None
            for prefix in ("postclose_ledger_pending", "postclose_marks_pending")
        )

    def _in_postclose_audit_gap(self, day_iso: str, now_dt: datetime) -> bool:
        """Return True during [day_iso 15:00:00, postclose_housekeeping_done) on trading days,
        including when a slow HTTP fetch crosses midnight into D+1 before housekeeping completes."""
        now_cn = _to_cn_naive_dt(now_dt)
        now_day_iso = now_cn.date().isoformat()
        if now_day_iso < day_iso or (now_day_iso == day_iso and now_cn.hour < 15):
            return False
        try:
            target_day = date.fromisoformat(day_iso)
        except ValueError:
            target_day = now_cn.date()
        if not is_cn_trading_day(target_day):
            return False
        if not getattr(self, "_postclose_housekeeping_enabled", True):
            return False
        if hasattr(self.broker, "get_metadata"):
            if self._postclose_writes_pending(day_iso):
                return True
            audit_obj = getattr(self, "_live_audit", None)
            if audit_obj is not None and (Path(audit_obj.base_dir) / day_iso / "ticks.jsonl").exists():
                rev, reconciled, stamped, report = self._postclose_reconciliation_state(day_iso, audit_obj)
                if not (stamped and reconciled >= rev and report):
                    return True
            if self.broker.get_metadata(f"postclose_housekeeping:{day_iso}") is not None:
                return False
            # R13-C5: Once post-close reconciliation has completed OR the >=15:25 suspended-stock
            # fallback EOD equity snapshot is sealed, close the audit gap so a single all-day
            # suspended stock never blocks evening CA syncs/retries or unlocked-intent reconciliation.
            if self.broker.get_metadata(f"postclose_reconciled:{day_iso}") is not None:
                return False
            past_late_fallback = bool(
                now_day_iso > day_iso or (now_cn.hour, now_cn.minute) >= (15, 25)
            )
            if (
                past_late_fallback
                and self.broker.get_metadata(f"postclose_fallback_eod_equity:{day_iso}") is not None
            ):
                # R14-C2: Only let `postclose_fallback_eod_equity` close the gap when no `ticks.jsonl`
                # awaits reconciliation; otherwise keep the gap open until `postclose_reconciled` is set.
                audit_gap = getattr(self, "_live_audit", None)
                ticks_awaiting_reconcile = bool(
                    audit_gap is not None
                    and getattr(audit_gap, "base_dir", None) is not None
                    and (Path(audit_gap.base_dir) / day_iso / "ticks.jsonl").exists()
                )
                if not ticks_awaiting_reconcile:
                    return False
        return True

    def _flush_live_audit_ca_sync(
        self,
        day_iso: str,
        *,
        occurred_at: datetime | None = None,
        pre_state: Mapping[str, Any] | None = None,
        max_event_ts: str | None = None,
    ) -> None:
        """Flush intraday (<15:00) CA sync diffs to LiveAuditRecorder (caller holds `_live_audit_lock`)."""
        audit = getattr(self, "_live_audit", None)
        if audit is None or not hasattr(audit, "record_corporate_action_sync"):
            return
        ts = occurred_at or replay_time.get() or _dash_cn_now()
        ts_cn = _to_cn_naive_dt(ts)
        ts_day_iso = ts_cn.date().isoformat()
        if ts_day_iso > day_iso or (ts_day_iso == day_iso and ts_cn.hour >= 15):
            return
        try:
            if hasattr(audit, "has_pre_open_snapshot") and not audit.has_pre_open_snapshot(day_iso):
                return
            try:
                audit.record_corporate_action_sync(
                    broker=self.broker,
                    day_iso=day_iso,
                    occurred_at=ts_cn,
                    pre_state=pre_state,
                    max_event_ts=max_event_ts,
                )
            except TypeError:
                audit.record_corporate_action_sync(
                    broker=self.broker,
                    day_iso=day_iso,
                    occurred_at=ts_cn,
                    pre_state=pre_state,
                )
        except Exception:
            pass

    def _held_exit_mutation_fingerprint(self) -> tuple[Any, ...]:
        """Lightweight fingerprint of live orders & position stop/hold fields for R11-C7 audit gating."""
        try:
            st = self.broker.dashboard_state()
        except Exception:
            return ()
        ords = tuple(
            (
                int(o.get("id") or 0),
                str(o.get("status") or ""),
                int(o.get("quantity") or 0),
                round(float(o.get("requested_price") or 0.0), 6),
                round(float(o.get("trigger_price") or 0.0), 6),
                str(o.get("source") or ""),
            )
            for o in (st.get("orders") or ())
            if isinstance(o, Mapping)
        )
        poss = tuple(
            (
                str(p.get("symbol") or ""),
                round(float(p.get("stop_loss") or 0.0), 6),
                round(float(p.get("hard_stop") or 0.0), 6),
                int(p.get("breakeven_armed") or 0),
                int(p.get("trend_trail_active") or 0),
                round(float(p.get("trend_trail_stop") or 0.0), 6),
                round(float(p.get("trend_trail_high") or 0.0), 6),
                str(p.get("trend_trail_as_of") or ""),
                int(p.get("bear_hold_sessions") or 0),
                str(p.get("bear_hold_as_of") or ""),
                round(float(p.get("bear_trail_high") or 0.0), 6),
                str(p.get("bear_trail_as_of") or ""),
                int(p.get("dragon_hold_sessions") or 0),
                str(p.get("dragon_hold_as_of") or ""),
            )
            for p in (st.get("positions") or ())
            if isinstance(p, Mapping)
        )
        meta_rows: tuple[tuple[str, str], ...] = ()
        if hasattr(self.broker, "_connect"):
            try:
                broker_lk = getattr(self.broker, "_lock", None)
                with (broker_lk if broker_lk is not None else nullcontext()):
                    with self.broker._connect() as conn_fp:
                        meta_rows = tuple(
                            (str(r[0]), str(r[1] if r[1] is not None else ""))
                            for r in conn_fp.execute(
                                "SELECT key, value FROM metadata "
                                "WHERE key LIKE 'pending_auto_exit_intent:%' "
                                "OR key LIKE 'crowd_exit_state:%' "
                                "OR key LIKE 'trend_trail_high_meta:%' "
                                "OR key LIKE 'bear_trail_high_meta:%' "
                                "ORDER BY key"
                            ).fetchall()
                        )
            except Exception:
                meta_rows = ()
        return (ords, poss, meta_rows)

    def _broker_strategy_symbols(self, strategy: str) -> set[str]:
        fn = getattr(self.broker, "strategy_position_symbols", None)
        if callable(fn):
            try:
                return {str(s) for s in fn(strategy)}
            except Exception:
                return set()
        return set()

    def _capture_live_audit_pre_external(self, day_iso: str) -> dict[str, Any] | None:
        audit = getattr(self, "_live_audit", None)
        if audit is None or not hasattr(audit, "has_pre_open_snapshot"):
            return None
        try:
            if not audit.has_pre_open_snapshot(day_iso):
                return None
            return audit.capture_pre_tick(self.broker, day_iso)
        except Exception:
            return None

    def _record_live_audit_external_action(
        self,
        action: str,
        payload: Mapping[str, Any],
        *,
        occurred_at: datetime | None = None,
        pre_state: Mapping[str, Any] | None = None,
    ) -> None:
        """Record an out-of-tick account/order mutation into LiveAuditRecorder (N26)."""
        audit = getattr(self, "_live_audit", None)
        if audit is None or not hasattr(audit, "record_external_action"):
            return
        ts = occurred_at or replay_time.get() or _dash_cn_now()
        ts_cn = (
            ts.astimezone(timezone(timedelta(hours=8)))
            if ts.tzinfo is not None
            else ts
        )
        # C4-2: Never append post-close (>=15:00) external actions (e.g. 15:12 F5 rebalance or
        # post-close operator clicks) into today's intraday `ticks.jsonl`, which would stretch
        # `order_cutoff_iso` past 15:05 order expiry and next-day signal creation!
        if ts_cn.hour >= 15:
            return
        day_iso = ts_cn.date().isoformat()
        audit_lock = getattr(self, "_live_audit_lock", None)
        try:
            with (audit_lock if audit_lock is not None else nullcontext()):
                if hasattr(audit, "has_pre_open_snapshot") and not audit.has_pre_open_snapshot(day_iso):
                    return
                audit.record_external_action(
                    broker=self.broker,
                    day_iso=day_iso,
                    action=action,
                    payload=dict(payload),
                    occurred_at=ts,
                    pre_state=pre_state,
                )
        except Exception:
            pass

    def submit_manual_order(
        self,
        *,
        symbol: str,
        name: str | None,
        side: str,
        quantity: int,
        price: float,
        order_type: str = "LIMIT",
        stop_loss: float | None = None,
        target1: float | None = None,
        target2: float | None = None,
    ) -> dict[str, Any]:
        if not _broker_symbol(str(symbol or "")):
            raise ValueError("股票代码无效")
        if name is not None and not isinstance(name, str):
            raise ValueError("股票名称必须是字符串")
        # R30-A6: Validate side, order_type, quantity ceiling, and positive stop/target bounds
        # BEFORE hitting network `realtime_provider.fetch` so bad requests return HTTP 400!
        if not isinstance(side, str) or side.strip().upper() not in {"BUY", "SELL"}:
            raise _InvalidApiParamError("买卖方向必须是 BUY 或 SELL")
        if not isinstance(order_type, str) or order_type.strip().upper() not in {
            "LIMIT",
            "CONDITION_UP",
            "CONDITION_DOWN",
        }:
            raise _InvalidApiParamError("手动委托类型必须是普通限价、上涨触发或下跌触发")
        if (
            isinstance(price, bool)
            or isinstance(quantity, bool)
            or not isinstance(price, (int, float))
            or not isinstance(quantity, int)
            or not math.isfinite(float(price))
        ):
            raise _InvalidApiParamError("委托价格或数量参数无效")
        if int(quantity) <= 0 or int(quantity) > 10**12:
            raise _InvalidApiParamError("委托数量必须是合理范围内的正整数")
        if float(price) <= 0:
            raise _InvalidApiParamError("委托价格必须是有限正数")
        for field_label, opt_val in (
            ("止损价", stop_loss),
            ("第一目标价", target1),
            ("第二目标价", target2),
        ):
            if opt_val is not None:
                if (
                    isinstance(opt_val, bool)
                    or not isinstance(opt_val, (int, float))
                    or not math.isfinite(float(opt_val))
                ):
                    raise _InvalidApiParamError(f"{field_label}必须是有限数字")
                if float(opt_val) <= 0 or float(opt_val) > 1e6:
                    raise _InvalidApiParamError(f"{field_label}必须是合理范围内的正数")
        try:
            notional_check = float(price) * int(quantity)
        except OverflowError as exc:
            raise ValueError("委托金额超出合理范围") from exc
        if float(price) > 1e6 or not math.isfinite(notional_check):
            raise ValueError("委托金额超出合理范围")
        submitted_dt = replay_time.get() or _dash_cn_now()
        reset_gen_start = int(getattr(self.broker, "_reset_gen", 0))
        try:
            quote = self.realtime_provider.fetch(symbol, force=True)
        except DataError:
            display_prov = getattr(self, "display_realtime_provider", None)
            if display_prov is None or display_prov is self.realtime_provider:
                raise
            quote = display_prov.fetch(symbol, force=True)
        post_fetch_dt = replay_time.get() or _dash_cn_now()
        imm_qt = self._manual_immediate_quote_time(quote, submitted_dt, post_fetch_dt)
        vwap_m = _quote_intraday_vwap(quote)
        quote_source = str(getattr(quote, "source", "") or "")
        audit_lock_m = getattr(self, "_live_audit_lock", None)
        sub_day_iso_m = _to_cn_naive_dt(submitted_dt).date().isoformat()
        caller_rt_m = replay_time.get()
        decision_clock_m = (
            (lambda _rt=caller_rt_m: _rt) if caller_rt_m is not None else (lambda: _dash_cn_now())
        )
        with (audit_lock_m if audit_lock_m is not None else nullcontext()):
            with _pinned_audit_clock() as (lock_now_m, lock_now_m_cn):
                can_audit_m = bool(
                    lock_now_m_cn.date().isoformat() == sub_day_iso_m
                    and lock_now_m_cn.hour < 15
                )
                eff_sub_m = submitted_dt if can_audit_m else lock_now_m
                eff_qt_m = imm_qt if can_audit_m else None
                # R30-A5: Ensure `pre_open_db.sqlite` exists BEFORE an immediate intraday manual
                # fill mutates SQLite so late startup never poisons the day as `UNVERIFIABLE`!
                audit_obj_m = getattr(self, "_live_audit", None)
                if (
                    can_audit_m
                    and eff_qt_m is not None
                    and audit_obj_m is not None
                    and open_sentiment_window_open(lock_now_m)
                    and hasattr(audit_obj_m, "ensure_pre_open_snapshot")
                ):
                    audit_obj_m.ensure_pre_open_snapshot(self.broker, sub_day_iso_m)
                pre_audit_m = (
                    self._capture_live_audit_pre_external(sub_day_iso_m)
                    if can_audit_m
                    else None
                )
                res_ord = self.broker.submit_manual_order(
                    symbol=quote.symbol,
                    name=quote.name or name,
                    side=side,
                    quantity=quantity,
                    price=price,
                    current_price=quote.price,
                    previous_close=getattr(quote, "previous_close", None),
                    open_price=getattr(quote, "open", None),
                    high_price=getattr(quote, "high", None),
                    low_price=getattr(quote, "low", None),
                    volume=getattr(quote, "volume", None),
                    amount=getattr(quote, "amount", None),
                    quote_source=quote_source,
                    vwap=vwap_m,
                    order_type=order_type,
                    quoted_at=eff_qt_m,
                    submitted_at=eff_sub_m,
                    stop_loss=stop_loss,
                    target1=target1,
                    target2=target2,
                    expected_reset_gen=reset_gen_start,
                    enforce_live_decision_clock=bool(eff_qt_m is not None),
                    decision_clock=decision_clock_m,
                )
                dec_at_m = (
                    self.broker.last_decision_at()
                    if (eff_qt_m is not None and hasattr(self.broker, "last_decision_at"))
                    else None
                )
                if can_audit_m:
                    audit_payload_m: dict[str, Any] = {
                        "symbol": quote.symbol,
                        "name": quote.name or name,
                        "side": side,
                        "quantity": quantity,
                        "price": price,
                        "current_price": quote.price,
                        "previous_close": getattr(quote, "previous_close", None),
                        "open_price": getattr(quote, "open", None),
                        "high_price": getattr(quote, "high", None),
                        "low_price": getattr(quote, "low", None),
                        "volume": getattr(quote, "volume", None),
                        "amount": getattr(quote, "amount", None),
                        "quote_source": quote_source,
                        "vwap": vwap_m,
                        "order_type": order_type,
                        "quoted_at": imm_qt,
                        "submitted_at": submitted_dt.isoformat(),
                        "stop_loss": stop_loss,
                        "target1": target1,
                        "target2": target2,
                    }
                    if dec_at_m is not None:
                        audit_payload_m["decision_at"] = dec_at_m.isoformat()
                        audit_payload_m["enforce_live_decision_clock"] = True
                    self._record_live_audit_external_action(
                        "submit_manual_order",
                        audit_payload_m,
                        occurred_at=lock_now_m,
                        pre_state=pre_audit_m,
                    )
        return res_ord

    def close_position(
        self, symbol: str, price: float | None = None
    ) -> dict[str, Any]:
        # R14-C5 + R19-A1: Validate canonical tradable symbol (rejecting indices & cross-market
        # mismatches like `sh000001`/`sh000510`) and reject bool/invalid prices early.
        canon_sym = _broker_symbol(str(symbol or ""))
        if not canon_sym:
            raise _InvalidApiParamError("股票代码无效")
        if price is not None:
            if isinstance(price, bool):
                raise _InvalidApiParamError("平仓限价必须是有限正数")
            try:
                price_val = float(price)
            except (TypeError, ValueError, OverflowError) as exc:
                raise _InvalidApiParamError("平仓限价必须是有限正数") from exc
            if not math.isfinite(price_val) or price_val <= 0 or price_val > 1e6:
                raise _InvalidApiParamError("平仓限价必须大于0且在合理范围内")
            price = price_val
        reset_gen_start = int(getattr(self.broker, "_reset_gen", 0))
        state = self.broker.dashboard_state()

        def _canon_pos_sym(raw_s: Any) -> str:
            ns = normalize_symbol(str(raw_s or ""))
            if len(ns) == 8 and ns.startswith(("sh", "sz", "bj")) and ns[2:].isdigit():
                return ns[2:]
            return ns or str(raw_s or "").strip()

        position = next(
            (
                item
                for item in state["positions"]
                if _canon_pos_sym(item["symbol"]) == canon_sym
            ),
            None,
        )
        if position is None:
            raise PaperTradingError("没有该股票的持仓")
        sellable = int(position.get("available_sell_quantity") or 0)
        if sellable <= 0:
            raise PaperTradingError("T+1限制：当前没有可卖数量")
        fetch_sym = str(position["symbol"])
        submitted_dt = replay_time.get() or _dash_cn_now()
        try:
            quote = self.realtime_provider.fetch(fetch_sym, force=True)
        except DataError:
            display_prov = getattr(self, "display_realtime_provider", None)
            if display_prov is None or display_prov is self.realtime_provider:
                raise
            quote = display_prov.fetch(fetch_sym, force=True)
        post_fetch_dt = replay_time.get() or _dash_cn_now()
        if price is None:
            if not _is_quote_offhours_sane(quote, submitted_dt.date()):
                raise DataError(
                    "实时行情价格异常（超出当日涨跌停范围或高低价矛盾），已拦截本次平仓委托，请稍后重试"
                )
            # F05: Also verify quote.price against broker's verified session_prev_close band
            # so a glitchy previous_close on close_position(price=None) cannot submit out-of-band LIMIT!
            ver_spc_close_raw = (
                self.broker.get_metadata(
                    f"session_prev_close_verified:{canon_sym}:{submitted_dt.date().isoformat()}"
                )
                if hasattr(self.broker, "get_metadata")
                else None
            )
            if ver_spc_close_raw:
                try:
                    ver_spc_close_v = float(ver_spc_close_raw)
                except (TypeError, ValueError):
                    ver_spc_close_v = 0.0
                if math.isfinite(ver_spc_close_v) and ver_spc_close_v > 0:
                    c_lo_v, c_hi_v = price_band(
                        canon_sym,
                        ver_spc_close_v,
                        submitted_dt.date(),
                        is_st=_is_st_name(getattr(quote, "name", "")),
                    )
                    if (c_lo_v > 0 and float(quote.price) < c_lo_v - 1e-6) or (
                        math.isfinite(c_hi_v) and float(quote.price) > c_hi_v + 1e-6
                    ):
                        raise DataError(
                            "实时行情价格超出当日已核验涨跌停价格带，已拦截本次平仓委托，请稍后重试"
                        )
        imm_qt = self._manual_immediate_quote_time(quote, submitted_dt, post_fetch_dt)
        trigger_price = float(price if price is not None else quote.price)
        vwap_c = _quote_intraday_vwap(quote)
        quote_source = str(getattr(quote, "source", "") or "")
        audit_lock_c = getattr(self, "_live_audit_lock", None)
        sub_day_iso_c = _to_cn_naive_dt(submitted_dt).date().isoformat()
        caller_rt_c = replay_time.get()
        decision_clock_c = (
            (lambda _rt=caller_rt_c: _rt) if caller_rt_c is not None else (lambda: _dash_cn_now())
        )
        with (audit_lock_c if audit_lock_c is not None else nullcontext()):
            with _pinned_audit_clock() as (lock_now_c, lock_now_c_cn):
                can_audit_c = bool(
                    lock_now_c_cn.date().isoformat() == sub_day_iso_c
                    and lock_now_c_cn.hour < 15
                )
                eff_sub_c = submitted_dt if can_audit_c else lock_now_c
                eff_qt_c = imm_qt if can_audit_c else None
                # R30-A5: Ensure `pre_open_db.sqlite` exists BEFORE an immediate intraday close fill!
                audit_obj_c = getattr(self, "_live_audit", None)
                if (
                    can_audit_c
                    and eff_qt_c is not None
                    and audit_obj_c is not None
                    and open_sentiment_window_open(lock_now_c)
                    and hasattr(audit_obj_c, "ensure_pre_open_snapshot")
                ):
                    audit_obj_c.ensure_pre_open_snapshot(self.broker, sub_day_iso_c)
                pre_audit_c = (
                    self._capture_live_audit_pre_external(sub_day_iso_c)
                    if can_audit_c
                    else None
                )
                res_close = self.broker.submit_manual_order(
                    symbol=quote.symbol,
                    name=quote.name or str(position.get("name") or symbol),
                    side="SELL",
                    quantity=sellable,
                    price=trigger_price,
                    current_price=quote.price,
                    previous_close=getattr(quote, "previous_close", None),
                    open_price=getattr(quote, "open", None),
                    high_price=getattr(quote, "high", None),
                    low_price=getattr(quote, "low", None),
                    volume=getattr(quote, "volume", None),
                    amount=getattr(quote, "amount", None),
                    quote_source=quote_source,
                    vwap=vwap_c,
                    order_type="LIMIT",
                    quoted_at=eff_qt_c,
                    submitted_at=eff_sub_c,
                    expected_reset_gen=reset_gen_start,
                    expected_position=(
                        str(position["opened_at"]), int(position["quantity"]), int(position["last_position_trade_id"])
                    ) if "last_position_trade_id" in position else None,
                    enforce_live_decision_clock=bool(eff_qt_c is not None),
                    decision_clock=decision_clock_c,
                )
                dec_at_c = (
                    self.broker.last_decision_at()
                    if (eff_qt_c is not None and hasattr(self.broker, "last_decision_at"))
                    else None
                )
                if can_audit_c:
                    audit_payload_c: dict[str, Any] = {
                        "symbol": quote.symbol,
                        "name": quote.name or str(position.get("name") or symbol),
                        "side": "SELL",
                        "quantity": sellable,
                        "price": trigger_price,
                        "current_price": quote.price,
                        "previous_close": getattr(quote, "previous_close", None),
                        "open_price": getattr(quote, "open", None),
                        "high_price": getattr(quote, "high", None),
                        "low_price": getattr(quote, "low", None),
                        "volume": getattr(quote, "volume", None),
                        "amount": getattr(quote, "amount", None),
                        "quote_source": quote_source,
                        "vwap": vwap_c,
                        "order_type": "LIMIT",
                        "quoted_at": imm_qt,
                        "submitted_at": submitted_dt.isoformat(),
                    }
                    if dec_at_c is not None:
                        audit_payload_c["decision_at"] = dec_at_c.isoformat()
                        audit_payload_c["enforce_live_decision_clock"] = True
                    self._record_live_audit_external_action(
                        "submit_manual_order",
                        audit_payload_c,
                        occurred_at=lock_now_c,
                        pre_state=pre_audit_c,
                    )
        return res_close

    def _position_ma_overlay(self, symbol: str) -> dict[str, Any]:
        code = str(symbol or "").strip()
        if not code:
            return {}
        fetched = self.scanner.last_fetches.get(code)
        bars = [b for b in (fetched.bars if fetched is not None else ()) if b.closed]
        if len(bars) < 20:
            now_mono = time.monotonic()
            cached = self._position_ma_cache.get(code)
            if cached is not None and (now_mono - cached[0]) < 600.0:
                return dict(cached[1])
            if self._shutdown.is_set():
                return {}
            try:
                disp_kprov = getattr(self, "display_kline_provider", None) or self.analysis_service.provider
                res = disp_kprov.fetch(code, "1d")
                bars = [b for b in res.bars if b.closed]
            except Exception:  # noqa: BLE001
                self._position_ma_cache[code] = (now_mono, {})
                return {}
            if len(bars) < 20:
                self._position_ma_cache[code] = (now_mono, {})
                return {}
            ordered = sorted(bars, key=lambda b: b.time)
            dedup = {b.time.date(): b for b in ordered}
            closed_list = list(dedup.values())
            if len(closed_list) < 20:
                self._position_ma_cache[code] = (now_mono, {})
                return {}
            ma20 = sum(float(b.close) for b in closed_list[-20:]) / 20.0
            break20 = sum(float(b.close) for b in closed_list[-19:]) / 19.0
            ma5 = sum(float(b.close) for b in closed_list[-5:]) / 5.0
            payload = {
                "ma_as_of": closed_list[-1].time.date().isoformat(),
                "ma20_last_closed": round(ma20, 3),
                "ma20_break_close_today": round(break20, 3),
                "ma5_last_closed": round(ma5, 3),
            }
            self._position_ma_cache[code] = (now_mono, payload)
            return dict(payload)

        ordered = sorted(bars, key=lambda b: b.time)
        dedup = {b.time.date(): b for b in ordered}
        closed_list = list(dedup.values())
        if len(closed_list) < 20:
            return {}
        ma20 = sum(float(b.close) for b in closed_list[-20:]) / 20.0
        break20 = sum(float(b.close) for b in closed_list[-19:]) / 19.0
        ma5 = sum(float(b.close) for b in closed_list[-5:]) / 5.0
        return {
            "ma_as_of": closed_list[-1].time.date().isoformat(),
            "ma20_last_closed": round(ma20, 3),
            "ma20_break_close_today": round(break20, 3),
            "ma5_last_closed": round(ma5, 3),
        }

    def _enrich_live_state(
        self,
        state: dict[str, Any],
        latest_scan: dict[str, Any],
        quotes: dict[str, RealtimeQuote],
        quote_error: str | None,
    ) -> None:
        any_position_quoted = False
        for position in state["positions"]:
            sym = str(position["symbol"])
            quote = quotes.get(sym)
            if quote:
                position.update(_quote_overlay(quote))
                if float(quote.price or 0.0) > 0.0:
                    qty = int(position.get("quantity") or 0)
                    cost_val = float(
                        position.get("cost_value")
                        if position.get("cost_value") is not None
                        else float(position.get("avg_cost") or 0.0) * qty
                    )
                    live_mv = float(quote.price) * qty
                    live_pnl = live_mv - cost_val
                    position["market_value"] = live_mv
                    position["cost_value"] = cost_val
                    position["unrealized_pnl"] = live_pnl
                    position["pnl_pct"] = (live_pnl / cost_val * 100.0) if cost_val else 0.0
                    any_position_quoted = True
            else:
                position["quote_available"] = False
            ma_info = self._position_ma_overlay(sym)
            if ma_info:
                position.update(ma_info)
        if any_position_quoted and state["positions"]:
            state["positions"].sort(
                key=lambda item: float(item.get("unrealized_pnl") or 0.0), reverse=True
            )
            display_mv = sum(
                float(item.get("market_value") or 0.0) for item in state["positions"]
            )
            display_cost = sum(
                float(
                    item.get("cost_value")
                    if item.get("cost_value") is not None
                    else float(item.get("avg_cost") or 0.0) * int(item.get("quantity") or 0)
                )
                for item in state["positions"]
            )
            account_view = state["account"]
            display_cash = float(account_view.get("cash") or 0.0)
            display_receivable = float(account_view.get("dividend_receivable") or 0.0)
            display_equity = display_cash + display_receivable + display_mv
            initial_cash = float(account_view.get("initial_cash") or 0.0)
            account_view["market_value"] = display_mv
            account_view["equity"] = display_equity
            account_view["unrealized_pnl"] = display_mv - display_cost
            account_view["total_pnl"] = display_equity - initial_cash
            account_view["return_pct"] = (
                (display_equity / initial_cash - 1.0) * 100.0 if initial_cash else 0.0
            )
            # R33-B7: Keep performance `cash_ratio` and `bear_sleeve_vs_cash` synchronized
            # with live display quotes so Overview KPI & Analytics never contradict Positions!
            perf_view = state.get("performance")
            if isinstance(perf_view, dict):
                perf_view["cash_ratio"] = (
                    (display_cash / display_equity * 100.0) if display_equity else 0.0
                )
                bear_vs = perf_view.get("bear_sleeve_vs_cash")
                if isinstance(bear_vs, dict):
                    bear_live_pos = [
                        item
                        for item in state["positions"]
                        if str(item.get("strategy") or "") == BEAR_CASH_SLEEVE
                    ]
                    if bear_live_pos:
                        bear_open_mv = sum(
                            float(item.get("market_value") or 0.0) for item in bear_live_pos
                        )
                        bear_unrealized = sum(
                            float(item.get("unrealized_pnl") or 0.0) for item in bear_live_pos
                        )
                        bear_realized = float(bear_vs.get("realized_pnl") or 0.0)
                        bear_net_pnl = bear_realized + bear_unrealized
                        bear_net_ret = (
                            (bear_net_pnl / initial_cash * 100.0) if initial_cash > 0 else 0.0
                        )
                        bear_vs["open_market_value"] = round(bear_open_mv, 2)
                        bear_vs["unrealized_pnl"] = round(bear_unrealized, 2)
                        bear_vs["net_pnl_vs_cash"] = round(bear_net_pnl, 2)
                        bear_vs["net_return_vs_cash_pct"] = round(bear_net_ret, 4)

        for order in state["orders"]:
            quote = quotes.get(str(order["symbol"]))
            if quote:
                order.update(
                    live_price=quote.price,
                    live_pct_change=quote.pct_change,
                    quote_time=quote.last_trade_time,
                    quote_received_at=quote.received_at,
                    quote_available=True,
                )
            else:
                order["quote_available"] = False

        for item in latest_scan.get("opportunities") or []:
            analysis = item.get("analysis") or {}
            quote = quotes.get(str(analysis.get("symbol") or ""))
            if not quote:
                continue
            analysis["realtime_quote"] = quote.to_dict()
            snapshot = item.setdefault("snapshot", {})
            snapshot.update(
                price=quote.price,
                pct_change=quote.pct_change,
                volume=quote.volume,
                amount=quote.amount,
                quote_time=quote.last_trade_time,
                quote_source=quote.source,
            )
        state["latest_scan"] = latest_scan

        received_at = max(
            (quote.received_at for quote in quotes.values()), default=None
        )
        latest_trade = max(
            (
                quote.last_trade_time
                for quote in quotes.values()
                if quote.last_trade_time
            ),
            default=None,
        )
        requested = len(
            {
                item["symbol"] for item in state["positions"]
            }
            | {
                item["symbol"]
                for item in state["orders"]
                if item.get("status") in {"NEW", "PENDING"}
            }
            | {
                str((item.get("analysis") or {}).get("symbol") or "")
                for item in latest_scan.get("opportunities") or []
            }
            - {""}
        )
        received = len(quotes)
        current_status = market_status()
        state["realtime"] = {
            "available": bool(quotes),
            "complete": requested == received if requested else True,
            "requested": requested,
            "received": received,
            "source": " / ".join(sorted({
                {"tencent-realtime": "腾讯行情快照", "eastmoney-realtime": "东方财富行情快照"}.get(q.source, q.source)
                for q in quotes.values()
            })) or "腾讯主用 / 东方财富备用",
            "source_code": ",".join(sorted({q.source for q in quotes.values()})) or "multi-source",
            "received_at": received_at,
            "latest_trade_time": latest_trade,
            "market_status": current_status,
            "error": quote_error or self.display_realtime_provider.last_error,
        }

        # Add a non-persistent endpoint only during continuous trading.  The
        # scheduler persists one real point per minute; outside market hours
        # the chart must remain stationary instead of moving with quote-cache
        # refresh timestamps.
        account = state["account"]
        if (
            received_at
            and state["equity_curve"]
            and order_matching_session_open(_dash_cn_now())
            and _has_fresh_session_quote(quotes, _dash_cn_now())
        ):
            state["equity_curve"].append(
                {
                    "recorded_at": received_at,
                    "cash": account["cash"],
                    "market_value": account["market_value"],
                    "equity": account["equity"],
                    "realized_pnl": account["realized_pnl"],
                    "unrealized_pnl": account["unrealized_pnl"],
                    "live": True,
                }
            )
            # U02: Preserve full-history `max_drawdown_pct` from PaperBroker (NEVER shrink it down
            # to the minute-collapsed or 5,000-row truncated UI equity curve!).
            prev_mdd = float(state["performance"].get("max_drawdown_pct") or 0.0)
            peak = 0.0
            max_drawdown = 0.0
            for point in state["equity_curve"]:
                equity = float(point["equity"])
                peak = max(peak, equity)
                if peak:
                    max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
            state["performance"]["max_drawdown_pct"] = max(prev_mdd, max_drawdown)

    def _scan_job(
        self,
        import_signals: bool | None,
        force_recalculate: bool,
        trigger: str,
        schedule_key: str | None,
        scan_seq: int | None = None,
        resume_token: tuple[int, int] | None = None,
    ) -> None:
        if scan_seq is None:
            with self._status_lock:
                if self._scan_status.get("running"):
                    scan_seq = int(getattr(self, "_scan_seq", 0))
                else:
                    scan_seq = int(getattr(self, "_scan_seq", 0)) + 1
                    self._scan_seq = scan_seq

        def _is_current_scan() -> bool:
            return int(getattr(self, "_scan_seq", 0)) == int(scan_seq)

        def _set_scan_status(stage: str, message: str) -> None:
            with self._status_lock:
                if _is_current_scan():
                    self._scan_status.update(stage=stage, message=message)

        try:
            auto_at_start = (
                bool(self.broker.dashboard_state()["account"]["auto_enabled"])
                if hasattr(self.broker, "dashboard_state")
                else False
            )
            _set_scan_status(
                "market_state",
                "正在强制计算A500市场状态和本轮应运行的策略",
            )
            # G03 + R14-C6: Fetch & inspect A500 regime WITHOUT flipping/cancelling existing trend BUY
            # orders until `_validate_scan_data` confirms date alignment and >=95% breadth!
            # Use thread-safe per-call `sync_gate=False` instead of mutating shared `_defer_regime_gate_sync`.
            if _supports_kwarg(self._checked_market_regime, "sync_gate"):
                self._checked_market_regime(sync_gate=False)
            else:
                self._checked_market_regime()
            # R29-A5: Snapshot `(regime_state, a500_bars)` atomically right after refresh so a
            # concurrent background `"市场状态"` tick can NEVER introduce mixed-date routing or
            # transient-failure aborts mid-scan!
            with self._status_lock:
                scan_regime_state = dict(self._regime_state)
                scan_a500_bars = tuple(getattr(self, "_a500_bars", ()) or ())
            _set_scan_status(
                "positions",
                "只更新信号与挂单；成交必须等待连续竞价时段的实时价格",
            )

            board_permissions = self.broker.get_settings()
            board_names = ["沪深主板"]
            if board_permissions.get("chinext_enabled"):
                board_names.append("创业板")
            if board_permissions.get("star_market_enabled"):
                board_names.append("科创板")
            _set_scan_status(
                "scanning", f"正在扫描全部符合条件的{'、'.join(board_names)}股票"
            )
            scan_min_raw = (
                int(self.config.market_regime.sideways_trend_min_raw_score)
                if (
                    self.execution_strategy == TREND
                    and str(scan_regime_state.get("state") or "") == "normal"
                    and str(scan_regime_state.get("public_state") or "") == "sideways"
                )
                else None
            )
            result = self.scanner.scan(
                timeframe=self.config.market_scan.timeframe,
                top_n=self.config.market_scan.top_n,
                workers=self.config.market_scan.workers,
                include_chinext=bool(board_permissions.get("chinext_enabled")),
                include_star_market=bool(
                    board_permissions.get("star_market_enabled")
                ),
                main_board_first=self.active_strategy == STRICT_SINGLE_CASH_GATE,
                priority_strategy=self.execution_strategy,
                index_bars=scan_a500_bars,
                min_raw_trade_score=scan_min_raw,
                progress=False,
            )
            if not _is_current_scan():
                return
            scanned_permissions = self._board_permission_snapshot(board_permissions)
            current_permissions = self._board_permission_snapshot(
                self.broker.get_settings()
            )
            if scanned_permissions != current_permissions:
                with self._status_lock:
                    if _is_current_scan():
                        self._rescan_after_current = True
                        self._scan_status.update(
                            running=False,
                            stage="permission_changed",
                            message="扫描期间板块权限发生变化，正在按新股票池重新扫描",
                            finished_at=_now(),
                            error=None,
                        )
                return
            # Incomplete breadth must not switch strategies, advance counters,
            # cancel existing orders or produce new automatic buys.
            if _supports_kwarg(self._validate_scan_data, "regime_state"):
                self._validate_scan_data(result, trigger=trigger, regime_state=scan_regime_state)
            else:
                self._validate_scan_data(result, trigger=trigger)
            if not _is_current_scan():
                return
            # G03: Only commit the A500 trend entry gate (which may cancel pending trend BUYs)
            # AFTER full scan date alignment, freshness, and >=95% coverage have been validated!
            if result.bar_time:
                now_scan = _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
                self._seal_close_inputs(result.bar_time.date().isoformat(), now_scan)
            self._sync_automatic_trend_entry_gate(scan_regime_state)
            expired_auto_orders = 0
            stagnation_exit_orders: list[dict[str, Any]] = []
            trend_trail_orders: list[dict[str, Any]] = []
            bear_exit_orders: list[dict[str, Any]] = []
            dragon_exit_orders: list[dict[str, Any]] = []
            crowd_exit_orders: list[dict[str, Any]] = []
            bear_target_slow_symbols: set[str] | None = None
            bear_rebalance_due = False
            if result.bar_time:
                # The daily scan is the market-wide lifecycle checkpoint.  An
                # automatic signal made from T close is valid through the next
                # trading session only; it must not survive after that session
                # has produced a closed daily bar.  Manual orders are excluded
                # inside the broker method and remain valid until cancelled.
                audit_lock_exp = getattr(self, "_live_audit_lock", None)
                with (audit_lock_exp if audit_lock_exp is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_exp, now_exp_cn):
                        pre_exp = (
                            self._capture_live_audit_pre_external(now_exp_cn.date().isoformat())
                            if now_exp_cn.hour < 15
                            else None
                        )
                        expired_auto_orders = self.broker.expire_pending_auto_signals(
                            result.bar_time
                        )
                        if now_exp_cn.hour < 15 and expired_auto_orders > 0:
                            self._record_live_audit_external_action(
                                "expire_pending_auto_signals",
                                {
                                    "latest_closed_bar": result.bar_time.isoformat(timespec="seconds"),
                                    "expired_count": int(expired_auto_orders),
                                },
                                occurred_at=now_exp,
                                pre_state=pre_exp,
                            )
                # Settle T's cash income once before computing T+1 budgets,
                # including both the stock sleeves and the defensive ETFs.
                # Never apply a delayed catch-up sweep during continuous trading (or >=09:30 on a
                # later trading day, which would corrupt Day T's cash basis and Day T+1's audit);
                # on same-day post-close scans, ensure a strictly earlier pre-sweep snapshot exists.
                now_sweep = _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
                bar_d_sweep = result.bar_time.date()
                if (
                    bar_d_sweep == now_sweep.date()
                    and not order_matching_session_open(now_sweep)
                    and (now_sweep.hour, now_sweep.minute) >= (15, 0)
                ):
                    all_close_ok_sw = DashboardApplication._all_held_positions_marked_at_close(
                        self, bar_d_sweep
                    )
                    if all_close_ok_sw or (now_sweep.hour, now_sweep.minute) >= (15, 25):
                        pre_sweep_dt = now_sweep.replace(microsecond=0)
                        sweep_dt = pre_sweep_dt + timedelta(seconds=1)
                        if hasattr(self.broker, "record_intraday_equity"):
                            try:
                                self.broker.record_intraday_equity(
                                    pre_sweep_dt, min_interval_seconds=0, allow_off_hours=True
                                )
                            except Exception:
                                pass
                        try:
                            self._apply_post_close_cash_sweep(bar_d_sweep, now=sweep_dt)
                        except TypeError:
                            self._apply_post_close_cash_sweep(bar_d_sweep)
                elif (
                    bar_d_sweep < now_sweep.date()
                    and (
                        not is_cn_trading_day(now_sweep.date())
                        or (
                            not order_matching_session_open(now_sweep)
                            and (now_sweep.hour, now_sweep.minute) < (9, 26)
                            and (
                                getattr(self, "_live_audit", None) is None
                                or not (
                                    self._live_audit.day_dir(now_sweep.date().isoformat())
                                    / "pre_open_db.sqlite"
                                ).exists()
                            )
                        )
                    )
                ):
                    self._apply_post_close_cash_sweep(bar_d_sweep, pre_open_catchup=True)
                # Persist T-close holding snapshot ONLY from verified >=15:00:00 official closing marks;
                # never let `_run_scan` prematurely seal an intraday 14:55 mark as official `close`!
                if hasattr(self.broker, "record_holding_snapshot"):
                    try:
                        now_snap = _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
                        if result.bar_time.date() == now_snap.date():
                            all_close_verified = DashboardApplication._all_held_positions_marked_at_close(
                                self, result.bar_time.date()
                            )
                            self.broker.record_holding_snapshot(
                                result.bar_time.date(),
                                phase=("close" if all_close_verified else "preopen"),
                                recorded_at=now_snap,
                                allow_same_day_refresh=True,
                            )
                    except Exception as exc:  # noqa: BLE001
                        try:
                            self.broker.log_event(
                                "WARNING",
                                "CORP_ACTION",
                                f"收盘持仓快照写入失败：{readable_error(exc)}",
                            )
                        except Exception:
                            pass
                # Best-effort post-close 3-way reconciliation ONLY on bar_time's own trading day
                # AND ONLY when canonical 15:05 post-close housekeeping has NOT already finalized
                # reconciliation (R9-C5 + R32-A8: share `_live_audit_lock` + `_reconciling_days`
                # single-flight + SQLite backup snapshot so `_scan_job` can NEVER clobber 15:05 output!).
                now_audit = replay_time.get() or _dash_cn_now()
                audit = getattr(self, "_live_audit", None)
                if audit is not None and result.bar_time.date() == now_audit.date():
                    day_iso_rec = result.bar_time.date().isoformat()
                    self._run_singleflight_reconciliation(day_iso_rec, stamp_reconciled=False)
                # Best-effort post-close concept/industry board + ZT pool archival (today only).
                concept_dir = getattr(self, "_concept_archive_dir", None)
                if concept_dir is not None and result.bar_time.date() == now_audit.date():
                    try:
                        archive_daily_concepts(
                            result.bar_time.date().isoformat(),
                            archive_dir=concept_dir,
                        )
                    except Exception:
                        pass
            route_changed = False
            strict_switch_protection = bool(
                self.broker.get_settings().get("strict_switch_protection", True)
            )
            auto = auto_at_start
            should_import = bool(auto_at_start if import_signals is None else import_signals)
            if not _is_current_scan():
                return
            # Keep the frozen total-strategy brain current even in manual mode.
            # The automatic switch decides whether this recommendation is
            # executed; it must not decide which recommendation engine is used.
            if _supports_kwarg(self._update_portfolio_route, "a500_bars"):
                updated_route = self._update_portfolio_route(
                    force=force_recalculate,
                    a500_bars=scan_a500_bars,
                    regime_state=scan_regime_state,
                )
            else:
                updated_route = self._update_portfolio_route(force=force_recalculate)
            # N52: If strict router reports data unavailable (e.g. missing market caps / <250 A500 bars),
            # abort cleanly WITHOUT mutating route state, cancelling orders, or queueing ROUTE_EXIT!
            if (
                self.active_strategy == STRICT_SINGLE_CASH_GATE
                and isinstance(updated_route, Mapping)
                and not updated_route.get("available")
            ):
                raise DataError(
                    f"策略路由横截面数据不可用（{updated_route.get('reason') or '数据不足'}），"
                    "保留上次有效路由，不触发换仓退出"
                )
            scan_date = (
                result.bar_time.date()
                if result.bar_time
                else _to_cn_naive_dt(replay_time.get() or _dash_cn_now()).date()
            )
            effective_route = _effective_execution_strategy(self._portfolio_route)
            strict_exit_allowed_symbols: set[str] | None = None
            stateful_preview_skipped = False
            emptied_by_route_not_ready = False
            pending_stateful_commit: dict[str, Any] | None = None
            held_fetches_scan: dict[str, Any] = {}
            bear_router_route_scan = CASH
            if self.active_strategy == STRICT_SINGLE_CASH_GATE:
                previous_route = self.execution_strategy
                target_route = effective_route
                route_changed = target_route != previous_route
                if route_changed:
                    cancel_label = (
                        "过热保护·纯空仓停开"
                        if target_route == CASH
                        and _route_overlay(self._portfolio_route) in PURE_CASH_PAUSE_OVERLAYS
                        else _strategy_display_label(target_route)
                    )
                    cancel_msg_r = f"自动切换至{cancel_label}，撤销旧策略尚未成交的买单"
                    audit_lock_rc = getattr(self, "_live_audit_lock", None)
                    with (audit_lock_rc if audit_lock_rc is not None else nullcontext()):
                        with _pinned_audit_clock() as (now_rc, now_rc_cn):
                            pre_rc = (
                                self._capture_live_audit_pre_external(now_rc_cn.date().isoformat())
                                if now_rc_cn.hour < 15
                                else None
                            )
                            cancelled_rc = self.broker.cancel_pending_signals(cancel_msg_r)
                            if now_rc_cn.hour < 15 and cancelled_rc > 0:
                                self._record_live_audit_external_action(
                                    "cancel_pending_signals",
                                    {"reason": cancel_msg_r},
                                    occurred_at=now_rc,
                                    pre_state=pre_rc,
                                )
                    self._rebuild_execution_strategy(target_route)
                # v7 Option A (`soft_bear`): switching INTO BEAR_CASH_SLEEVE is never deadlocked by a
                # suspended/pending old non-bear position (old positions still get immediate open exit
                # orders queued, while bear entries deploy strictly within settled cash & CPPI budget).
                switch_blocked_by_old_positions = not self.broker.entry_route_ready(
                    target_route, strict=strict_switch_protection
                )
                # Reset every sleeve state that is not the routed one.
                if target_route != SMALL_REVERSAL:
                    self._resolve_small_weekly_targets(scan_date, in_small_route=False)
                if target_route != CROWDING:
                    self._resolve_crowding_weekly_targets(scan_date, active=False)
                if target_route != BEAR_CASH_SLEEVE:
                    self._resolve_bear_rebalance_state(scan_date, in_bear_window=False)
                if target_route == SMALL_REVERSAL:
                    small_ready = not switch_blocked_by_old_positions
                    main_u, main_f = self._main_board_scan_inputs()
                    # R9-C8: Always resolve read-only (`advance_lock=False`) before `_auto_sync_lock`;
                    # commit weekly lock atomically ONLY when `eff_should_import and route_ready` is True!
                    locked_small, small_rebal_due = self._resolve_small_weekly_targets(
                        scan_date,
                        in_small_route=True,
                        main_universe=main_u,
                        main_fetches=main_f,
                        advance_lock=False,
                    )
                    # R29-A4: Never prematurely queue within-`SMALL_REVERSAL` weekly rotation exits
                    # or overwrite `strict_target_symbols` for an uncommitted new ISO week during
                    # preview / mid-scan-paused runs! Preserve existing small-cap holdings until
                    # `eff_should_import and route_ready` commits `small_cap_weekly_state` atomically!
                    small_iso = _next_weekday(scan_date).isocalendar() if scan_date is not None else None
                    small_wk_key = f"{small_iso.year}-W{small_iso.week:02d}" if small_iso is not None else ""
                    saved_small_st = _json_object(self.broker.get_metadata("small_cap_weekly_state")) or {}
                    small_week_already_committed = bool(
                        small_wk_key and str(saved_small_st.get("iso_week") or "") == small_wk_key
                    )
                    if small_ready:
                        pending_stateful_commit = {
                            "kind": "small_weekly",
                            "scan_date": scan_date,
                            "main_universe": main_u,
                            "main_fetches": main_f,
                            "locked_symbols": list(locked_small),
                            "defer_small_rotation_exit": not small_week_already_committed,
                        }
                        if not should_import:
                            stateful_preview_skipped = True
                    if small_week_already_committed:
                        strict_exit_allowed_symbols = set(locked_small)
                        self.broker.set_metadata(
                            "strict_target_symbols",
                            json.dumps(locked_small, ensure_ascii=False),
                        )
                    else:
                        strict_exit_allowed_symbols = set(locked_small) | self._broker_strategy_symbols(
                            SMALL_REVERSAL
                        )
                    if small_ready and small_rebal_due:
                        result = self._portfolio_level_result(
                            result, SMALL_REVERSAL, override_symbols=locked_small
                        )
                    else:
                        if not small_ready:
                            emptied_by_route_not_ready = True
                        result = replace(result, opportunities=(), confirmed=0)
                elif target_route == CROWDING:
                    crowd_active = bool(
                        (self._portfolio_route.get("metrics") or {}).get(
                            "crowd_signal_active"
                        )
                    )
                    if not crowd_active:
                        # run_crowding_momentum: unconfirmed / collapsed signal
                        # holds 100% cash and liquidates existing leaders.
                        self._resolve_crowding_weekly_targets(scan_date, active=False)
                        self.broker.set_metadata("strict_target_symbols", "[]")
                        strict_exit_allowed_symbols = set()
                        result = replace(result, opportunities=(), confirmed=0)
                    else:
                        crowd_ready = not switch_blocked_by_old_positions
                        main_u, main_f = self._main_board_scan_inputs()
                        # R9-C8: Resolve read-only before `_auto_sync_lock`!
                        locked_crowd = self._resolve_crowding_weekly_targets(
                            scan_date,
                            active=True,
                            main_universe=main_u,
                            main_fetches=main_f,
                            advance_lock=False,
                        )
                        if not crowd_ready:
                            emptied_by_route_not_ready = True
                        else:
                            pending_stateful_commit = {
                                "kind": "crowding_weekly",
                                "scan_date": scan_date,
                                "main_universe": main_u,
                                "main_fetches": main_f,
                            }
                            if not should_import:
                                stateful_preview_skipped = True
                        self.broker.set_metadata(
                            "strict_target_symbols",
                            json.dumps(locked_crowd, ensure_ascii=False),
                        )
                        # Holdings that left the weekly list are kept; they exit
                        # only by the frozen trail / liquidity / collapse rules.
                        strict_exit_allowed_symbols = set(locked_crowd) | (
                            self.broker.strategy_position_symbols(CROWDING)
                        )
                        result = self._crowding_entry_result(
                            result, locked_crowd, ready=crowd_ready
                        )
                elif target_route == BEAR_CASH_SLEEVE:
                    bear_ready = not switch_blocked_by_old_positions
                    if not bear_ready:
                        emptied_by_route_not_ready = True
                    dragon_result, dragon_decision = self._dragon_ultrashort_result(
                        result
                    )
                    if dragon_decision.heat_hot:
                        # M3b Hot Bear Soft-Switch: pause new slow_bull/cap buys (existing
                        # slow_bull positions keep holding peacefully) and switch remaining
                        # CPPI budget (capped at 45% * CPPI/85%) to Popularity Dragon H2.
                        _bear_res, bear_decision = self._bear_cash_sleeve_result(
                            result, allow_slow_entry=False
                        )
                        bear_rebalance_due = False
                        result = (
                            dragon_result
                            if bear_ready
                            else replace(result, opportunities=(), confirmed=0)
                        )
                        bear_target_slow_symbols = {
                            c.symbol for c in bear_decision.slow_bull_candidates
                        }
                    else:
                        if bear_ready:
                            pending_stateful_commit = {
                                "kind": "bear_rebal",
                                "scan_date": scan_date,
                            }
                            if not should_import:
                                stateful_preview_skipped = True
                        # R9-C8: Resolve read-only before `_auto_sync_lock`!
                        bear_rebalance_due, allow_slow_entry = (
                            self._resolve_bear_rebalance_state(
                                scan_date,
                                in_bear_window=True,
                                advance_counter=False,
                            )
                        )
                        result, bear_decision = self._bear_cash_sleeve_result(
                            result, allow_slow_entry=allow_slow_entry
                        )
                        if not bear_ready:
                            result = replace(result, opportunities=(), confirmed=0)
                        bear_target_slow_symbols = {
                            c.symbol for c in bear_decision.slow_bull_candidates
                        }
                elif target_route == CASH:
                    emptied_by_route_not_ready = True
                    result = replace(result, opportunities=(), confirmed=0)
                elif switch_blocked_by_old_positions:
                    emptied_by_route_not_ready = True
                    result = replace(result, opportunities=(), confirmed=0)
                elif route_changed:
                    _set_scan_status(
                        "route_rescore",
                        "已切换运行策略；使用已获取行情重算新策略候选",
                    )
                    rescore_min_raw = (
                        int(self.config.market_regime.sideways_trend_min_raw_score)
                        if (
                            target_route == TREND
                            and str(self._regime_state.get("state") or "") == "normal"
                            and str(self._regime_state.get("public_state") or "") == "sideways"
                        )
                        else None
                    )
                    result = self.scanner.reanalyze_cached(
                        result,
                        top_n=self.config.market_scan.top_n,
                        workers=self.config.market_scan.workers,
                        main_board_first=True,
                        priority_strategy=target_route,
                        index_bars=getattr(self, "_a500_bars", ()),
                        min_raw_trade_score=rescore_min_raw,
                    )
                # V9 Global Parallel Reserve (80% Core + 20% Hot Dragon):
                # On any active non-bear route (TREND / SMALL_REVERSAL), when market heat is hot,
                # evaluate Popularity Dragon H2 (Top-16 waitlist) alongside core opportunities.
                if (
                    target_route == TREND
                    and bool(self._regime_state.get("entry_ma_blocked"))
                ):
                    result = replace(result, opportunities=(), confirmed=0)
                if (
                    target_route not in {BEAR_CASH_SLEEVE, CASH}
                    and not switch_blocked_by_old_positions
                ):
                    dragon_res_g, dragon_dec_g = self._dragon_ultrashort_result(result)
                    if dragon_dec_g.heat_hot and dragon_res_g.opportunities:
                        surviving_core = self._regime_adjusted_opportunities(
                            [item.to_dict() for item in result.opportunities]
                        )
                        core_syms = {
                            str(((o.get("analysis") or {}).get("symbol")) or "")
                            for o in surviving_core
                            if isinstance(o, Mapping)
                        }
                        extra_dragon = [
                            item
                            for item in dragon_res_g.opportunities
                            if item.result.symbol not in core_syms
                        ]
                        if extra_dragon:
                            kept_core = [
                                item
                                for item in result.opportunities
                                if item.result.symbol in core_syms
                            ]
                            merged_opps = tuple([*kept_core, *extra_dragon])
                            result = replace(
                                result,
                                opportunities=merged_opps,
                                confirmed=len(merged_opps),
                            )
            elif self.active_strategy == SMALL_REVERSAL:
                result = self._portfolio_level_result(result, self.active_strategy)
            elif self.active_strategy == CROWDING:
                pending_stateful_commit = {
                    "kind": "crowding_weekly",
                    "scan_date": scan_date,
                    "main_universe": self.scanner.last_universe,
                    "main_fetches": self.scanner.last_fetches,
                }
                if not should_import:
                    stateful_preview_skipped = True
                locked_crowd = self._resolve_crowding_weekly_targets(
                    scan_date,
                    active=True,
                    main_universe=self.scanner.last_universe,
                    main_fetches=self.scanner.last_fetches,
                    advance_lock=False,
                )
                result = self._crowding_entry_result(result, locked_crowd, ready=True)
            elif self.active_strategy == BEAR_CASH_SLEEVE:
                pending_stateful_commit = {
                    "kind": "bear_rebal",
                    "scan_date": scan_date,
                }
                if not should_import:
                    stateful_preview_skipped = True
                bear_rebalance_due, allow_slow_entry = (
                    self._resolve_bear_rebalance_state(
                        scan_date,
                        in_bear_window=True,
                        advance_counter=False,
                    )
                )
                result, bear_decision = self._bear_cash_sleeve_result(
                    result, allow_slow_entry=allow_slow_entry
                )
                bear_target_slow_symbols = {
                    c.symbol for c in bear_decision.slow_bull_candidates
                }
            elif self.active_strategy == DRAGON_ULTRASHORT:
                result, _dragon_decision = self._dragon_ultrashort_result(result)
            adjusted_opportunities = self._regime_adjusted_opportunities(
                [item.to_dict() for item in result.opportunities]
            )
            adjusted_opportunities = self._activity_adjusted_opportunities(
                adjusted_opportunities
            )
            allowed_pairs = {
                (
                    str((item.get("analysis") or {}).get("symbol") or ""),
                    str((((item.get("analysis") or {}).get("primary") or {}).get("strategy")) or ""),
                )
                for item in adjusted_opportunities
            }
            allowed_symbols = {sym for sym, _ in allowed_pairs}
            kept_opps = tuple(
                item
                for item in result.opportunities
                if (
                    (item.result.symbol, str(getattr(getattr(item.result, "primary", None), "strategy", "") or "")) in allowed_pairs
                    if getattr(item.result, "primary", None) is not None
                    else item.result.symbol in allowed_symbols
                )
            )
            result = replace(
                result,
                opportunities=kept_opps,
                confirmed=len(kept_opps),
            )
            if not _is_current_scan():
                return
            if self.active_strategy == STRICT_SINGLE_CASH_GATE:
                eff_route_allowed = (
                    strict_exit_allowed_symbols
                    if strict_exit_allowed_symbols is not None
                    else allowed_symbols
                )
                # N53 + R9-C6: When valid data confirms the current route, revoke any stale ROUTE_EXIT
                # left behind by an earlier invalid/interrupted scan while preserving hard stops & manual orders!
                audit_lock_re = getattr(self, "_live_audit_lock", None)
                with (audit_lock_re if audit_lock_re is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_re, now_re_cn):
                        if hasattr(self.broker, "revoke_stale_route_exits"):
                            pre_rev_re = (
                                self._capture_live_audit_pre_external(now_re_cn.date().isoformat())
                                if now_re_cn.hour < 15
                                else None
                            )
                            fp_rev_before = (
                                self._held_exit_mutation_fingerprint()
                                if now_re_cn.hour < 15
                                else ()
                            )
                            revoked_re = self.broker.revoke_stale_route_exits(
                                effective_route,
                                allowed_symbols=eff_route_allowed,
                            )
                            if now_re_cn.hour < 15 and (
                                bool(revoked_re)
                                or self._held_exit_mutation_fingerprint() != fp_rev_before
                            ):
                                self._record_live_audit_external_action(
                                    "revoke_stale_route_exits",
                                    {
                                        "target_strategy": effective_route,
                                        "allowed_symbols": sorted(eff_route_allowed),
                                    },
                                    occurred_at=now_re,
                                    pre_state=pre_rev_re,
                                )
                        pre_q_re = (
                            self._capture_live_audit_pre_external(now_re_cn.date().isoformat())
                            if now_re_cn.hour < 15
                            else None
                        )
                        fp_re_before = (
                            self._held_exit_mutation_fingerprint()
                            if now_re_cn.hour < 15
                            else ()
                        )
                        queued_re = self.broker.queue_strict_route_exits(
                            effective_route,
                            allowed_symbols=eff_route_allowed,
                        )
                        if now_re_cn.hour < 15 and (
                            bool(queued_re)
                            or self._held_exit_mutation_fingerprint() != fp_re_before
                        ):
                            self._record_live_audit_external_action(
                                "queue_strict_route_exits",
                                {
                                    "target_strategy": effective_route,
                                    "allowed_symbols": sorted(eff_route_allowed),
                                },
                                occurred_at=now_re,
                                pre_state=pre_q_re,
                            )
            if result.bar_time:
                held_fetches = self._ensure_held_position_daily_fetches(
                    result.bar_time.date()
                )
                held_fetches_scan = held_fetches
                scan_day_iso = result.bar_time.date().isoformat()
                unverified_held_syms = {
                    normalize_symbol(str(s))
                    for s in self.broker.position_symbols()
                    if hasattr(self.broker, "get_metadata")
                    and self.broker.get_metadata(
                        f"held_daily_review_pending:{normalize_symbol(str(s))}:{scan_day_iso}"
                    )
                    is not None
                }
                held_bars_map = {
                    str(symbol): tuple(fetched.bars)
                    for symbol, fetched in held_fetches.items()
                }
                bear_router_route = (
                    (
                        CASH
                        if effective_route == BEAR_CASH_SLEEVE
                        else (
                            "fast_pause_cash"
                            if effective_route == CASH
                            else effective_route
                        )
                    )
                    if self.active_strategy == STRICT_SINGLE_CASH_GATE
                    else CASH
                )
                bear_router_route_scan = bear_router_route
                crowd_top50_scan: set[str] | None = None
                if self._broker_strategy_symbols(CROWDING):
                    # N54: Compute crowding liquidity top-50 on the SAME supplemented `held_fetches`
                    # dataset used by `queue_crowding_exits` so supplemented holdings are never falsely
                    # ranked outside top-50! Compute outside `_live_audit_lock`.
                    crowd_u_raw, crowd_f_raw = (
                        self._main_board_scan_inputs()
                        if self.active_strategy == STRICT_SINGLE_CASH_GATE
                        else (self.scanner.last_universe, self.scanner.last_fetches)
                    )
                    crowd_f_merged = dict(crowd_f_raw)
                    crowd_u_merged = list(crowd_u_raw)
                    crowd_u_syms = {
                        normalize_symbol(str(getattr(item, "symbol", "")))
                        for item in crowd_u_merged
                    }
                    for h_sym, h_fetch in held_fetches.items():
                        h_norm = normalize_symbol(str(h_sym))
                        if not h_norm:
                            continue
                        if (
                            self.active_strategy == STRICT_SINGLE_CASH_GATE
                            and not is_main_board_symbol(h_norm)
                        ):
                            continue
                        crowd_f_merged[h_norm] = h_fetch
                        if h_norm not in crowd_u_syms and getattr(h_fetch, "bars", None):
                            h_last = h_fetch.bars[-1]
                            h_prev_c = float(h_fetch.bars[-2].close) if len(h_fetch.bars) >= 2 else float(h_last.open)
                            h_pct = ((float(h_last.close) / h_prev_c - 1.0) * 100.0) if h_prev_c > 0 else 0.0
                            crowd_u_merged.append(
                                EquitySnapshot(
                                    symbol=h_norm,
                                    name=str(getattr(h_fetch, "name", None) or h_norm),
                                    price=float(h_last.close),
                                    pct_change=h_pct,
                                    volume=float(getattr(h_last, "volume", 0.0) or 0.0),
                                    amount=float(getattr(h_last, "amount", 0.0) or 0.0),
                                    market_cap=0.0,
                                    float_market_cap=0.0,
                                )
                            )
                            crowd_u_syms.add(h_norm)
                    crowd_top50_scan = crowding_liquidity_top50(crowd_u_merged, crowd_f_merged)

                # R11-C7 + R13-C2: Sample whether wall-clock is live BEFORE `_pinned_audit_clock()`
                # sets `replay_time`, so `queue_dragon_ultrashort_exits` preserves S04 calendar
                # reconciliation on live skipped-scan days and records the exact boolean for replay!
                is_live_clock_dr = replay_time.get() is None
                # R11-C7: Serialize held-exit & trail mutations under `_live_audit_lock` +
                # `_pinned_audit_clock()` and emit replayable compact `external_action` entries
                # whenever an intraday (<15:00) rescan creates/updates/cancels orders or stops.
                audit_lock_he = getattr(self, "_live_audit_lock", None)
                with (audit_lock_he if audit_lock_he is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_he, now_he_cn):
                        he_day_iso = now_he_cn.date().isoformat()
                        he_intraday = now_he_cn.hour < 15
                        as_of_d_he = result.bar_time.date()
                        as_of_iso_he = as_of_d_he.isoformat()

                        # 1. Trend profit trails
                        trend_syms_he = self._broker_strategy_symbols(TREND)
                        pre_tr_he = (
                            self._capture_live_audit_pre_external(he_day_iso)
                            if he_intraday
                            else None
                        )
                        fp_tr_before = self._held_exit_mutation_fingerprint() if he_intraday else ()
                        qfq_as_of_he: dict[str, str] | None = None
                        if str(getattr(self.config, "adjust", "") or "").strip().lower() == "qfq":
                            qfq_as_of_he = {}
                            for _sym_q, _bars_q in held_bars_map.items():
                                _closed_q = [b.time.date() for b in _bars_q if getattr(b, "closed", True)]
                                if _closed_q:
                                    qfq_as_of_he[str(_sym_q)] = max(_closed_q).isoformat()
                        try:
                            trend_trail_orders = self.broker.refresh_trend_profit_trails(
                                held_bars_map,
                                unverified_symbols=unverified_held_syms,
                                qfq_as_of_by_symbol=qfq_as_of_he,
                            )
                        except TypeError:
                            try:
                                trend_trail_orders = self.broker.refresh_trend_profit_trails(
                                    held_bars_map,
                                    unverified_symbols=unverified_held_syms,
                                )
                            except TypeError:
                                trend_trail_orders = self.broker.refresh_trend_profit_trails(held_bars_map)
                        if he_intraday and (
                            bool(trend_trail_orders)
                            or self._held_exit_mutation_fingerprint() != fp_tr_before
                        ):
                            tr_syms_rec = trend_syms_he | {
                                str(o.get("symbol") or "")
                                for o in (trend_trail_orders or ())
                                if isinstance(o, Mapping) and o.get("symbol")
                            }
                            self._record_live_audit_external_action(
                                "refresh_trend_profit_trails",
                                {
                                    "histories": _compact_audit_histories(
                                        held_bars_map, tr_syms_rec, max_bars=260
                                    ),
                                    "unverified_symbols": sorted(
                                        {
                                            normalize_symbol(s)
                                            for s in unverified_held_syms
                                            if normalize_symbol(s) in {normalize_symbol(x) for x in tr_syms_rec}
                                        }
                                    ),
                                    **(
                                        {
                                            "qfq_as_of_by_symbol": {
                                                normalize_symbol(k): v
                                                for k, v in qfq_as_of_he.items()
                                                if normalize_symbol(k) in {normalize_symbol(x) for x in tr_syms_rec}
                                            }
                                        }
                                        if qfq_as_of_he
                                        else {}
                                    ),
                                },
                                occurred_at=now_he,
                                pre_state=pre_tr_he,
                            )

                        # 2. Small-cap volume stagnation exits
                        small_syms_he = self._broker_strategy_symbols(SMALL_REVERSAL)
                        pre_sc_he = (
                            self._capture_live_audit_pre_external(he_day_iso)
                            if he_intraday
                            else None
                        )
                        fp_sc_before = self._held_exit_mutation_fingerprint() if he_intraday else ()
                        try:
                            stagnation_exit_orders = (
                                self.broker.queue_small_cap_volume_stagnation_exits(
                                    held_bars_map,
                                    unverified_symbols=unverified_held_syms,
                                )
                            )
                        except TypeError:
                            stagnation_exit_orders = (
                                self.broker.queue_small_cap_volume_stagnation_exits(held_bars_map)
                            )
                        if he_intraday and (
                            bool(stagnation_exit_orders)
                            or self._held_exit_mutation_fingerprint() != fp_sc_before
                        ):
                            sc_syms_rec = small_syms_he | {
                                str(o.get("symbol") or "")
                                for o in (stagnation_exit_orders or ())
                                if isinstance(o, Mapping) and o.get("symbol")
                            }
                            self._record_live_audit_external_action(
                                "queue_small_cap_volume_stagnation_exits",
                                {
                                    "histories": _compact_audit_histories(
                                        held_bars_map, sc_syms_rec, max_bars=120
                                    ),
                                    "unverified_symbols": sorted(
                                        {
                                            normalize_symbol(s)
                                            for s in unverified_held_syms
                                            if normalize_symbol(s) in {normalize_symbol(x) for x in sc_syms_rec}
                                        }
                                    ),
                                },
                                occurred_at=now_he,
                                pre_state=pre_sc_he,
                            )

                        # 3. Bear cash-sleeve exits
                        bear_syms_he = self._broker_strategy_symbols(BEAR_CASH_SLEEVE)
                        pre_br_he = (
                            self._capture_live_audit_pre_external(he_day_iso)
                            if he_intraday
                            else None
                        )
                        fp_br_before = self._held_exit_mutation_fingerprint() if he_intraday else ()
                        br_call_kwargs: dict[str, Any] = {
                            "router_route": bear_router_route,
                            "as_of": as_of_d_he,
                            "target_slow_symbols": bear_target_slow_symbols,
                            "rebalance_due": bear_rebalance_due,
                            "config": self._bear_sleeve_config,
                        }
                        if _supports_kwarg(
                            self.broker.queue_bear_cash_sleeve_exits,
                            "reconcile_calendar_on_skipped_scan",
                        ):
                            br_call_kwargs["reconcile_calendar_on_skipped_scan"] = is_live_clock_dr
                        bear_exit_orders = self.broker.queue_bear_cash_sleeve_exits(
                            held_fetches,
                            **br_call_kwargs,
                        )
                        if he_intraday and (
                            bool(bear_exit_orders)
                            or self._held_exit_mutation_fingerprint() != fp_br_before
                        ):
                            br_syms_rec = bear_syms_he | {
                                str(o.get("symbol") or "")
                                for o in (bear_exit_orders or ())
                                if isinstance(o, Mapping) and o.get("symbol")
                            }
                            br_rev_pend = sorted(
                                {
                                    normalize_symbol(s)
                                    for s in br_syms_rec
                                    if hasattr(self.broker, "get_metadata")
                                    and self.broker.get_metadata(
                                        f"held_daily_review_pending:{normalize_symbol(s)}:{as_of_iso_he}"
                                    )
                                    is not None
                                }
                            )
                            br_susp = sorted(
                                {
                                    normalize_symbol(s)
                                    for s in br_syms_rec
                                    if hasattr(self.broker, "get_metadata")
                                    and self.broker.get_metadata(
                                        f"held_daily_suspension_confirmed:{normalize_symbol(s)}:{as_of_iso_he}"
                                    )
                                    is not None
                                }
                            )
                            br_cfg_dict = _serialize_audit_config(self._bear_sleeve_config)
                            self._record_live_audit_external_action(
                                "queue_bear_cash_sleeve_exits",
                                {
                                    "fetches": _compact_audit_fetches(
                                        held_fetches, br_syms_rec, max_bars=260
                                    ),
                                    "router_route": str(bear_router_route),
                                    "as_of": as_of_iso_he,
                                    "target_slow_symbols": (
                                        sorted(bear_target_slow_symbols)
                                        if bear_target_slow_symbols is not None
                                        else None
                                    ),
                                    "rebalance_due": bool(bear_rebalance_due),
                                    "review_pending_symbols": br_rev_pend,
                                    "suspension_confirmed_symbols": br_susp,
                                    "reconcile_calendar_on_skipped_scan": is_live_clock_dr,
                                    **({"config": br_cfg_dict} if br_cfg_dict is not None else {}),
                                },
                                occurred_at=now_he,
                                pre_state=pre_br_he,
                            )

                        # 4. Dragon ultrashort exits
                        dragon_syms_he = self._broker_strategy_symbols(DRAGON_ULTRASHORT)
                        pre_dr_he = (
                            self._capture_live_audit_pre_external(he_day_iso)
                            if he_intraday
                            else None
                        )
                        fp_dr_before = self._held_exit_mutation_fingerprint() if he_intraday else ()
                        dr_call_kwargs: dict[str, Any] = {
                            "as_of": as_of_d_he,
                            "config": self._dragon_config,
                        }
                        if _supports_kwarg(
                            self.broker.queue_dragon_ultrashort_exits,
                            "reconcile_calendar_on_skipped_scan",
                        ):
                            dr_call_kwargs["reconcile_calendar_on_skipped_scan"] = is_live_clock_dr
                        dragon_exit_orders = self.broker.queue_dragon_ultrashort_exits(
                            held_fetches,
                            **dr_call_kwargs,
                        )
                        if he_intraday and (
                            bool(dragon_exit_orders)
                            or self._held_exit_mutation_fingerprint() != fp_dr_before
                        ):
                            dr_syms_rec = dragon_syms_he | {
                                str(o.get("symbol") or "")
                                for o in (dragon_exit_orders or ())
                                if isinstance(o, Mapping) and o.get("symbol")
                            }
                            dr_rev_pend = sorted(
                                {
                                    normalize_symbol(s)
                                    for s in dr_syms_rec
                                    if hasattr(self.broker, "get_metadata")
                                    and self.broker.get_metadata(
                                        f"held_daily_review_pending:{normalize_symbol(s)}:{as_of_iso_he}"
                                    )
                                    is not None
                                }
                            )
                            dr_susp = sorted(
                                {
                                    normalize_symbol(s)
                                    for s in dr_syms_rec
                                    if hasattr(self.broker, "get_metadata")
                                    and self.broker.get_metadata(
                                        f"held_daily_suspension_confirmed:{normalize_symbol(s)}:{as_of_iso_he}"
                                    )
                                    is not None
                                }
                            )
                            dr_cfg_dict = _serialize_audit_config(self._dragon_config)
                            self._record_live_audit_external_action(
                                "queue_dragon_ultrashort_exits",
                                {
                                    "fetches": _compact_audit_fetches(
                                        held_fetches, dr_syms_rec, max_bars=120
                                    ),
                                    "as_of": as_of_iso_he,
                                    "review_pending_symbols": dr_rev_pend,
                                    "suspension_confirmed_symbols": dr_susp,
                                    "reconcile_calendar_on_skipped_scan": is_live_clock_dr,
                                    **({"config": dr_cfg_dict} if dr_cfg_dict is not None else {}),
                                },
                                occurred_at=now_he,
                                pre_state=pre_dr_he,
                            )

                        # 5. Crowding momentum exits
                        if crowd_top50_scan is not None and self._broker_strategy_symbols(CROWDING):
                            crowd_syms_he = self._broker_strategy_symbols(CROWDING)
                            pre_cr_he = (
                                self._capture_live_audit_pre_external(he_day_iso)
                                if he_intraday
                                else None
                            )
                            fp_cr_before = self._held_exit_mutation_fingerprint() if he_intraday else ()
                            try:
                                crowd_exit_orders = self.broker.queue_crowding_exits(
                                    held_bars_map,
                                    top50_symbols=crowd_top50_scan,
                                    as_of=as_of_d_he,
                                    unverified_symbols=unverified_held_syms,
                                )
                            except TypeError:
                                crowd_exit_orders = self.broker.queue_crowding_exits(
                                    held_bars_map,
                                    top50_symbols=crowd_top50_scan,
                                    as_of=as_of_d_he,
                                )
                            if he_intraday and (
                                bool(crowd_exit_orders)
                                or self._held_exit_mutation_fingerprint() != fp_cr_before
                            ):
                                cr_syms_rec = crowd_syms_he | {
                                    str(o.get("symbol") or "")
                                    for o in (crowd_exit_orders or ())
                                    if isinstance(o, Mapping) and o.get("symbol")
                                }
                                cr_norm_set = {normalize_symbol(x) for x in cr_syms_rec}
                                self._record_live_audit_external_action(
                                    "queue_crowding_exits",
                                    {
                                        "histories": _compact_audit_histories(
                                            held_bars_map, cr_syms_rec, max_bars=260
                                        ),
                                        "top50_symbols": sorted(
                                            {
                                                str(s)
                                                for s in crowd_top50_scan
                                                if normalize_symbol(str(s)) in cr_norm_set
                                            }
                                        ),
                                        "as_of": as_of_iso_he,
                                        "unverified_symbols": sorted(
                                            {
                                                normalize_symbol(s)
                                                for s in unverified_held_syms
                                                if normalize_symbol(s) in cr_norm_set
                                            }
                                        ),
                                    },
                                    occurred_at=now_he,
                                    pre_state=pre_cr_he,
                                )
                # R9-C8: Defer `_mark_bear_pending_slow_replenish` & slow_bull deferral into
                # `_auto_sync_lock` ONLY after `eff_should_import and route_ready` is verified True!
                if (not should_import) and bear_rebalance_due and self.broker.has_pending_bear_slow_exit():
                    stateful_preview_skipped = True
            scan_batch_id = f"{result.bar_time.isoformat() if result.bar_time else _now()}:{time.time_ns()}"
            top7_watch = None
            updated_top7_fp = ""
            updated_top7_as_of = ""
            if self.scanner.last_fetches:
                main_u_top7, main_f_top7 = self._main_board_scan_inputs()
                top7_watch = extract_top7_turnover_watchlist(
                    main_f_top7,
                    universe=main_u_top7,
                    as_of=result.bar_time.date() if result.bar_time else None,
                    top_n=self._open_sentiment_config.top7_count,
                )
            created: list[dict[str, Any]] = []
            # Serialize report publication + final order commit with /api/auto pause/enable AND
            # re-read live `auto_enabled` BEFORE stamping `published_scan_batch` so preview-only
            # or `route_ready=False` scans NEVER poison `published_scan_batch`, and without holding
            # `_auto_sync_lock` across slow HTTP I/O or `_open_sentiment_lock`!
            sync_lock = getattr(self, "_auto_sync_lock", None)
            now_sync = replay_time.get() or _dash_cn_now()
            eff_should_import = False
            route_ready = False
            need_fresh_f8_after_scan = False
            require_live_auto_f5 = bool(
                trigger != "manual" or import_signals is None or auto_at_start
            )
            with (sync_lock if sync_lock is not None else nullcontext()):
                if not _is_current_scan():
                    return
                if (
                    self._board_permission_snapshot(self.broker.get_settings())
                    != scanned_permissions
                ):
                    with self._status_lock:
                        if _is_current_scan():
                            self._rescan_after_current = True
                            self._scan_status.update(
                                running=False,
                                stage="permission_changed",
                                message="扫描期间板块权限发生变化，正在按新股票池重新扫描",
                                finished_at=_now(),
                                error=None,
                            )
                    return
                route_ready = (
                    not emptied_by_route_not_ready
                    and (
                        self.active_strategy != STRICT_SINGLE_CASH_GATE
                        or self.broker.entry_route_ready(effective_route, strict=strict_switch_protection)
                    )
                )
                live_auto_on = bool(self.broker.dashboard_state()["account"]["auto_enabled"])
                if trigger == "resume_auto":
                    if (resume_token is None or resume_token != (
                        getattr(self, "_auto_pause_generation", 0), getattr(self, "_strategy_or_reset_gen", 0)
                    ) or not route_ready or not should_import):
                        raise PaperTradingError("恢复期间账户、开关或路由已变化，本次不启用自动交易")
                    eff_should_import = True
                elif trigger != "manual" or import_signals is None:
                    eff_should_import = bool(should_import and live_auto_on)
                else:
                    eff_should_import = bool(should_import and (not auto_at_start or live_auto_on))
                # R9-C7 + R9-C8: Recompute `stateful_preview_skipped` from live `eff_should_import`
                # and `route_ready` inside `_auto_sync_lock` so mid-scan auto pauses NEVER burn
                # stateful locks/counters AND always mark preview-only stateful reports!
                if pending_stateful_commit is not None and not (eff_should_import and route_ready):
                    stateful_preview_skipped = True
                bear_needs_slow_replenish_mark = False
                if (
                    eff_should_import
                    and route_ready
                    and pending_stateful_commit is not None
                    and pending_stateful_commit.get("kind") == "bear_rebal"
                ):
                    saved_br_c = _json_object(self.broker.get_metadata("bear_slow_rebal_state")) or {}
                    last_eval_br_c = saved_br_c.get("last_eval_date")
                    last_rebal_br_c = saved_br_c.get("last_rebal_date")
                    sessions_br_c = int(saved_br_c.get("sessions_since_rebal", 999))
                    rebal_period_br_c = max(1, int(self._bear_sleeve_config.slow_rebalance_sessions))
                    scan_iso_br_c = scan_date.isoformat()
                    eff_sess_br_c = (
                        min(999, sessions_br_c + 1)
                        if (last_eval_br_c is None or scan_iso_br_c > str(last_eval_br_c))
                        and last_eval_br_c != scan_iso_br_c
                        else sessions_br_c
                    )
                    will_rebal_due_c = bool(
                        (last_rebal_br_c == scan_iso_br_c) or (eff_sess_br_c >= rebal_period_br_c)
                    )
                    if will_rebal_due_c and not bear_rebalance_due and result.bar_time:
                        audit_lock_br2 = getattr(self, "_live_audit_lock", None)
                        with (audit_lock_br2 if audit_lock_br2 is not None else nullcontext()):
                            with _pinned_audit_clock() as (now_br2, now_br2_cn):
                                br2_intraday = now_br2_cn.hour < 15
                                br2_syms = self._broker_strategy_symbols(BEAR_CASH_SLEEVE)
                                pre_br2 = (
                                    self._capture_live_audit_pre_external(
                                        now_br2_cn.date().isoformat()
                                    )
                                    if br2_intraday
                                    else None
                                )
                                fp_br2_before = (
                                    self._held_exit_mutation_fingerprint() if br2_intraday else ()
                                )
                                as_of_br2 = result.bar_time.date()
                                as_of_br2_iso = as_of_br2.isoformat()
                                br2_call_kwargs: dict[str, Any] = {
                                    "router_route": bear_router_route_scan,
                                    "as_of": as_of_br2,
                                    "target_slow_symbols": bear_target_slow_symbols,
                                    "rebalance_due": True,
                                    "config": self._bear_sleeve_config,
                                }
                                if _supports_kwarg(
                                    self.broker.queue_bear_cash_sleeve_exits,
                                    "reconcile_calendar_on_skipped_scan",
                                ):
                                    br2_call_kwargs["reconcile_calendar_on_skipped_scan"] = is_live_clock_dr
                                bear_exit_orders = self.broker.queue_bear_cash_sleeve_exits(
                                    held_fetches_scan,
                                    **br2_call_kwargs,
                                )
                                if br2_intraday and (
                                    bool(bear_exit_orders)
                                    or self._held_exit_mutation_fingerprint() != fp_br2_before
                                ):
                                    br2_syms_rec = br2_syms | {
                                        str(o.get("symbol") or "")
                                        for o in (bear_exit_orders or ())
                                        if isinstance(o, Mapping) and o.get("symbol")
                                    }
                                    br2_rev_pend = sorted(
                                        {
                                            normalize_symbol(s)
                                            for s in br2_syms_rec
                                            if hasattr(self.broker, "get_metadata")
                                            and self.broker.get_metadata(
                                                f"held_daily_review_pending:{normalize_symbol(s)}:{as_of_br2_iso}"
                                            )
                                            is not None
                                        }
                                    )
                                    br2_susp = sorted(
                                        {
                                            normalize_symbol(s)
                                            for s in br2_syms_rec
                                            if hasattr(self.broker, "get_metadata")
                                            and self.broker.get_metadata(
                                                f"held_daily_suspension_confirmed:{normalize_symbol(s)}:{as_of_br2_iso}"
                                            )
                                            is not None
                                        }
                                    )
                                    br2_cfg_dict = _serialize_audit_config(self._bear_sleeve_config)
                                    self._record_live_audit_external_action(
                                        "queue_bear_cash_sleeve_exits",
                                        {
                                            "fetches": _compact_audit_fetches(
                                                held_fetches_scan, br2_syms_rec, max_bars=260
                                            ),
                                            "router_route": str(bear_router_route_scan),
                                            "as_of": as_of_br2_iso,
                                            "target_slow_symbols": (
                                                sorted(bear_target_slow_symbols)
                                                if bear_target_slow_symbols is not None
                                                else None
                                            ),
                                            "rebalance_due": True,
                                            "review_pending_symbols": br2_rev_pend,
                                            "suspension_confirmed_symbols": br2_susp,
                                            "reconcile_calendar_on_skipped_scan": is_live_clock_dr,
                                            **(
                                                {"config": br2_cfg_dict}
                                                if br2_cfg_dict is not None
                                                else {}
                                            ),
                                        },
                                        occurred_at=now_br2,
                                        pre_state=pre_br2,
                                    )
                        bear_rebalance_due = True
                    if bear_rebalance_due and self.broker.has_pending_bear_slow_exit():
                        bear_needs_slow_replenish_mark = True
                        adjusted_opportunities = [
                            item
                            for item in adjusted_opportunities
                            if not (
                                str(
                                    ((item.get("analysis") or {}).get("primary") or {}).get(
                                        "strategy"
                                    )
                                    or ""
                                )
                                == BEAR_CASH_SLEEVE
                                and str(item.get("_bear_sub_sleeve") or "slow_bull")
                                == "slow_bull"
                            )
                        ]
                        kept_syms_br = {
                            str((item.get("analysis") or {}).get("symbol") or "")
                            for item in adjusted_opportunities
                        }
                        result = replace(
                            result,
                            opportunities=tuple(
                                item
                                for item in result.opportunities
                                if item.result.symbol in kept_syms_br
                            ),
                            confirmed=len(kept_syms_br),
                        )
                pub_prev_b = (
                    str(self.broker.get_metadata("published_scan_batch") or "").strip()
                    if hasattr(self.broker, "get_metadata")
                    else ""
                )
                pub_info_prev = (
                    self.broker.get_metadata("published_scan_batch_info")
                    if hasattr(self.broker, "get_metadata")
                    else None
                )
                com_prev_b = (
                    str(self.broker.get_metadata("last_committed_scan_batch") or "").strip()
                    if hasattr(self.broker, "get_metadata")
                    else ""
                )
                had_prior_uncommitted_publish = bool(pub_prev_b and pub_prev_b != com_prev_b)
                if had_prior_uncommitted_publish and scan_batch_id == com_prev_b:
                    scan_batch_id = f"{scan_batch_id}:r"
                # N59 Window A + R7-C5 + R8-C4 + R9-C7/C8:
                # - When `had_prior_uncommitted_publish and not route_ready`: NEVER enter Window A
                #   or overwrite `market_top_latest.json` with an emptied `opportunities=()` report;
                #   leave the existing quarantine intact so `_recover_uncommitted_published_scan` runs
                #   a real full scan once `route_ready` flips to `True`!
                # - When `route_ready` is `True` and (`eff_should_import` or `had_prior_uncommitted_publish`):
                #   persist `published_scan_batch` / `published_scan_batch_info` BEFORE replacing the
                #   report file, and stamp `stateful_preview_only=True` whenever stateful lock/counter
                #   commits are pending or skipped (cleared atomically inside `tx_scan` on commit!).
                skip_report_overwrite = bool(had_prior_uncommitted_publish and not route_ready)
                published_stamped = False
                preview_prev_meta = (
                    self.broker.get_metadata("last_scan_stateful_preview_only")
                    if hasattr(self.broker, "get_metadata")
                    else None
                )
                preview_pre_stamped = False
                batch_digest = ""
                try:
                    if not skip_report_overwrite:
                        need_pub_stamp = bool(
                            ((eff_should_import and route_ready) or (had_prior_uncommitted_publish and route_ready))
                            and hasattr(self.broker, "set_published_scan_batch")
                        )
                        need_preview_pre_stamp = bool(
                            pending_stateful_commit is not None or stateful_preview_skipped
                        )
                        if need_pub_stamp or need_preview_pre_stamp:
                            # R32-A1: Serialize `set_published_scan_batch` under `_live_audit_lock`
                            # and record intraday `set_published_scan_batch` external action so a
                            # concurrent `_realtime_tick` or mid-scan abort never desyncs replay!
                            audit_lock_pub = getattr(self, "_live_audit_lock", None)
                            with (audit_lock_pub if audit_lock_pub is not None else nullcontext()):
                                with _pinned_audit_clock() as (now_pub, now_pub_cn):
                                    pre_audit_pub = (
                                        self._capture_live_audit_pre_external(now_pub_cn.date().isoformat())
                                        if (need_pub_stamp and now_pub_cn.hour < 15)
                                        else None
                                    )
                                    pub_tx = (
                                        self.broker.atomic_transaction()
                                        if hasattr(self.broker, "atomic_transaction")
                                        else nullcontext()
                                    )
                                    with pub_tx:
                                        if need_pub_stamp:
                                            batch_digest = _scan_payload_digest(result.to_dict())
                                            pub_info_payload: dict[str, Any] = {
                                                "batch_id": scan_batch_id,
                                                "bar_time": result.bar_time.isoformat() if result.bar_time else None,
                                                "scanned_at": result.scanned_at.isoformat() if result.scanned_at else None,
                                                "digest": batch_digest,
                                            }
                                            if top7_watch and top7_watch.get("items"):
                                                pub_info_payload["top7_watchlist"] = top7_watch
                                            if pending_stateful_commit is not None or (
                                                stateful_preview_skipped and not eff_should_import
                                            ):
                                                pub_info_payload["stateful_preview_only"] = True
                                            self.broker.set_published_scan_batch(scan_batch_id)
                                            published_stamped = True
                                            if hasattr(self.broker, "set_metadata"):
                                                self.broker.set_metadata(
                                                    "published_scan_batch_info",
                                                    json.dumps(
                                                        pub_info_payload,
                                                        ensure_ascii=False,
                                                    ),
                                                )
                                        if need_preview_pre_stamp and hasattr(self.broker, "set_metadata"):
                                            self.broker.set_metadata("last_scan_stateful_preview_only", "1")
                                            preview_pre_stamped = True
                                    if need_pub_stamp and published_stamped and now_pub_cn.hour < 15:
                                        self._record_live_audit_external_action(
                                            "set_published_scan_batch",
                                            {"batch_id": scan_batch_id},
                                            occurred_at=now_pub,
                                            pre_state=pre_audit_pub,
                                        )
                        write_market_scan_report(result, self.config.reports_dir)
                except Exception:
                    if (published_stamped and hasattr(self.broker, "set_published_scan_batch")) or preview_pre_stamped:
                        disk_already_published = False
                        try:
                            latest_json_path = Path(self.config.reports_dir) / "market_top_latest.json"
                            if latest_json_path.exists():
                                disk_payload = json.loads(latest_json_path.read_text(encoding="utf-8"))
                                if (
                                    isinstance(disk_payload, Mapping)
                                    and batch_digest
                                    and _scan_payload_digest(disk_payload) == batch_digest
                                ):
                                    disk_already_published = True
                        except Exception:
                            disk_already_published = False
                        if not disk_already_published:
                            audit_lock_rb = getattr(self, "_live_audit_lock", None)
                            with (audit_lock_rb if audit_lock_rb is not None else nullcontext()):
                                with _pinned_audit_clock() as (now_rb, now_rb_cn):
                                    pre_audit_rb = (
                                        self._capture_live_audit_pre_external(now_rb_cn.date().isoformat())
                                        if (published_stamped and now_rb_cn.hour < 15)
                                        else None
                                    )
                                    rb_tx = (
                                        self.broker.atomic_transaction()
                                        if hasattr(self.broker, "atomic_transaction")
                                        else nullcontext()
                                    )
                                    try:
                                        with rb_tx:
                                            if published_stamped and hasattr(self.broker, "set_published_scan_batch"):
                                                self.broker.set_published_scan_batch(pub_prev_b or None)
                                                if pub_info_prev is not None and hasattr(self.broker, "set_metadata"):
                                                    self.broker.set_metadata("published_scan_batch_info", str(pub_info_prev))
                                                elif hasattr(self.broker, "delete_metadata"):
                                                    self.broker.delete_metadata("published_scan_batch_info")
                                            if preview_pre_stamped:
                                                if preview_prev_meta is not None and hasattr(self.broker, "set_metadata"):
                                                    self.broker.set_metadata("last_scan_stateful_preview_only", str(preview_prev_meta))
                                                elif hasattr(self.broker, "delete_metadata"):
                                                    self.broker.delete_metadata("last_scan_stateful_preview_only")
                                    except Exception:
                                        if published_stamped and hasattr(self.broker, "set_published_scan_batch"):
                                            try:
                                                self.broker.set_published_scan_batch(pub_prev_b or None)
                                            except Exception:
                                                pass
                                            try:
                                                if pub_info_prev is not None and hasattr(self.broker, "set_metadata"):
                                                    self.broker.set_metadata("published_scan_batch_info", str(pub_info_prev))
                                                elif hasattr(self.broker, "delete_metadata"):
                                                    self.broker.delete_metadata("published_scan_batch_info")
                                            except Exception:
                                                pass
                                        if preview_pre_stamped:
                                            try:
                                                if preview_prev_meta is not None and hasattr(self.broker, "set_metadata"):
                                                    self.broker.set_metadata("last_scan_stateful_preview_only", str(preview_prev_meta))
                                                elif hasattr(self.broker, "delete_metadata"):
                                                    self.broker.delete_metadata("last_scan_stateful_preview_only")
                                            except Exception:
                                                pass
                                    if published_stamped and now_rb_cn.hour < 15:
                                        self._record_live_audit_external_action(
                                            "set_published_scan_batch",
                                            {"batch_id": pub_prev_b or None},
                                            occurred_at=now_rb,
                                            pre_state=pre_audit_rb,
                                        )
                    raise
                if top7_watch and top7_watch.get("items"):
                    audit_lock_wl = getattr(self, "_live_audit_lock", None)
                    with (audit_lock_wl if audit_lock_wl is not None else nullcontext()):
                        self.broker.set_metadata(
                            "open_sentiment_top7_watchlist",
                            json.dumps(top7_watch, ensure_ascii=False),
                        )
                    updated_top7_fp = watchlist_fingerprint(top7_watch)
                    updated_top7_as_of = str(top7_watch.get("as_of") or "")[:10]
                if not skip_report_overwrite:
                    meta_tx = (
                        self.broker.atomic_transaction()
                        if hasattr(self.broker, "atomic_transaction")
                        else nullcontext()
                    )
                    with meta_tx:
                        # R29-A9: Persist `last_scan_activity_overlays` ONLY when overwriting the report
                        # (never wipe C2 F1 isolated-hot flags on quarantined `skip_report_overwrite` runs!).
                        self._persist_scan_activity_overlays(
                            adjusted_opportunities,
                            bar_time=result.bar_time.isoformat(timespec="minutes") if result.bar_time else "",
                        )
                        self.broker.set_metadata("last_scan_strategy_key", self.active_strategy)
                        self.broker.set_metadata(
                            "last_scan_board_permissions",
                            json.dumps(scanned_permissions, ensure_ascii=False, sort_keys=True),
                        )
                        self.broker.delete_metadata("scan_board_permissions_stale")
                        # R9-C7 + R21-3: Persist `last_scan_stateful_preview_only` whenever a stateful report is
                        # written without committed locks/counters, and clear it atomically when a non-stateful
                        # scan overwrites `market_top_latest.json` (or inside `tx_scan` on commit).
                        if pending_stateful_commit is not None or stateful_preview_skipped:
                            self.broker.set_metadata("last_scan_stateful_preview_only", "1")
                        elif hasattr(self.broker, "delete_metadata"):
                            self.broker.delete_metadata("last_scan_stateful_preview_only")
                if eff_should_import and route_ready:
                    _set_scan_status("orders", "正在按风控参数创建条件单")
                    tx_scan = (
                        self.broker.atomic_transaction()
                        if hasattr(self.broker, "atomic_transaction")
                        else nullcontext()
                    )
                    audit_lock_sc = getattr(self, "_live_audit_lock", None)
                    applied_f8_in_scan: dict[str, Any] | None = None
                    live_f8_wl_in_scan: dict[str, Any] | None = None
                    cleared_stale_f8_in_scan = False
                    with (audit_lock_sc if audit_lock_sc is not None else nullcontext()):
                        with _pinned_audit_clock() as (now_sync, now_sync_cn):
                            replace_buys_scan = (
                                (not order_matching_session_open(now_sync))
                                or had_prior_uncommitted_publish
                            )
                            pre_audit_sc = (
                                self._capture_live_audit_pre_external(now_sync_cn.date().isoformat())
                                if now_sync_cn.hour < 15
                                else None
                            )
                            # N59 Window B + R9-C7/C8: Atomically commit stateful weekly lock/counter,
                            # `sync_signals`, same-day F8 scaling, `last_committed_scan_batch`, and
                            # `last_auto_scan_bar` in ONE SQLite tx!
                            # Preview-only or paused-mid-scan runs MUST NEVER advance locks/counters
                            # or `last_committed_scan_batch`!
                            # R30-A1: Track deferred SMALL_REVERSAL weekly rotation exits inside
                            # `tx_scan` so intraday `live_audit` replays them BEFORE `sync_signals`!
                            sm_rot_revoked_audit: list[str] | None = None
                            sm_rot_queued_audit: list[str] | None = None
                            with tx_scan:
                                if pending_stateful_commit is not None:
                                    st_kind = pending_stateful_commit.get("kind")
                                    if st_kind == "small_weekly":
                                        self._resolve_small_weekly_targets(
                                            pending_stateful_commit["scan_date"],
                                            in_small_route=True,
                                            main_universe=pending_stateful_commit["main_universe"],
                                            main_fetches=pending_stateful_commit["main_fetches"],
                                            advance_lock=True,
                                        )
                                        locked_sm_commit = list(
                                            pending_stateful_commit.get("locked_symbols") or []
                                        )
                                        self.broker.set_metadata(
                                            "strict_target_symbols",
                                            json.dumps(locked_sm_commit, ensure_ascii=False),
                                        )
                                        if pending_stateful_commit.get("defer_small_rotation_exit"):
                                            sm_allowed_set = set(locked_sm_commit)
                                            if hasattr(self.broker, "revoke_stale_route_exits"):
                                                fp_sm_rev = (
                                                    self._held_exit_mutation_fingerprint()
                                                    if now_sync_cn.hour < 15
                                                    else ()
                                                )
                                                rev_sm_rot = self.broker.revoke_stale_route_exits(
                                                    SMALL_REVERSAL,
                                                    allowed_symbols=sm_allowed_set,
                                                )
                                                if now_sync_cn.hour < 15 and (
                                                    bool(rev_sm_rot)
                                                    or self._held_exit_mutation_fingerprint() != fp_sm_rev
                                                ):
                                                    sm_rot_revoked_audit = sorted(sm_allowed_set)
                                            fp_sm_q = (
                                                self._held_exit_mutation_fingerprint()
                                                if now_sync_cn.hour < 15
                                                else ()
                                            )
                                            q_sm_rot = self.broker.queue_strict_route_exits(
                                                SMALL_REVERSAL,
                                                allowed_symbols=sm_allowed_set,
                                            )
                                            if now_sync_cn.hour < 15 and (
                                                bool(q_sm_rot)
                                                or self._held_exit_mutation_fingerprint() != fp_sm_q
                                            ):
                                                sm_rot_queued_audit = sorted(sm_allowed_set)
                                    elif st_kind == "crowding_weekly":
                                        self._resolve_crowding_weekly_targets(
                                            pending_stateful_commit["scan_date"],
                                            active=True,
                                            main_universe=pending_stateful_commit["main_universe"],
                                            main_fetches=pending_stateful_commit["main_fetches"],
                                            advance_lock=True,
                                        )
                                    elif st_kind == "bear_rebal":
                                        self._resolve_bear_rebalance_state(
                                            pending_stateful_commit["scan_date"],
                                            in_bear_window=True,
                                            advance_counter=True,
                                        )
                                        if bear_needs_slow_replenish_mark:
                                            self._mark_bear_pending_slow_replenish()
                                created = self.broker.sync_signals(
                                    adjusted_opportunities,
                                    replace_pending_buys=replace_buys_scan,
                                )
                                wl_live_sc = (
                                    dict(top7_watch)
                                    if (top7_watch and top7_watch.get("items"))
                                    else (
                                        _json_object(
                                            self.broker.get_metadata("open_sentiment_top7_watchlist")
                                        )
                                        if hasattr(self.broker, "get_metadata")
                                        else None
                                    )
                                )
                                if isinstance(wl_live_sc, Mapping) and wl_live_sc:
                                    live_f8_wl_in_scan = dict(wl_live_sc)
                                if order_matching_session_open(now_sync):
                                    snap = dict(self._open_sentiment_snapshot)
                                    wl_live = wl_live_sc
                                    has_wl_items_sc = isinstance(wl_live, Mapping) and bool(wl_live.get("items"))
                                    wl_live_fp = watchlist_fingerprint(wl_live) if has_wl_items_sc else ""
                                    wl_live_as = str(wl_live.get("as_of") or "")[:10] if has_wl_items_sc else ""
                                    snap_t7 = snap.get("top7") or {}
                                    snap_fp = str(
                                        snap.get("watchlist_fingerprint")
                                        or (snap_t7.get("watchlist_fingerprint") if isinstance(snap_t7, Mapping) else "")
                                        or ""
                                    )
                                    snap_as = str(
                                        snap.get("watchlist_as_of")
                                        or (snap_t7.get("watchlist_as_of") if isinstance(snap_t7, Mapping) else "")
                                        or ""
                                    )[:10]
                                    # R31-B3: Align watchlist fingerprint & as_of matching with `_apply_f8_scale_with_optional_audit`
                                    snap_fp_ok = not (
                                        (wl_live_fp and snap_fp != wl_live_fp)
                                        or (wl_live_as and snap_as != wl_live_as)
                                        or (not wl_live_fp and bool(snap_fp))
                                    )
                                    if (
                                        snap.get("trading_date") == now_sync_cn.date().isoformat()
                                        and snap_fp_ok
                                        and is_valid_f8_timestamp(snap.get("evaluated_at"))
                                    ):
                                        self.broker.apply_open_sentiment_scale(
                                            now_sync_cn.date(),
                                            snap,
                                            config=self._open_sentiment_config,
                                            now_time=now_sync,
                                        )
                                        applied_f8_in_scan = snap
                                    else:
                                        need_fresh_f8_after_scan = True
                                if (updated_top7_fp or updated_top7_as_of) and hasattr(
                                    self.broker, "get_metadata"
                                ):
                                    cur_sm_sc = (
                                        _json_object(
                                            self.broker.get_metadata("open_sentiment_brake_last")
                                        )
                                        or {}
                                    )
                                    cur_sm_t7_sc = cur_sm_sc.get("top7") or {}
                                    cur_sm_fp_sc = str(
                                        cur_sm_sc.get("watchlist_fingerprint")
                                        or (
                                            cur_sm_t7_sc.get("watchlist_fingerprint")
                                            if isinstance(cur_sm_t7_sc, Mapping)
                                            else ""
                                        )
                                        or ""
                                    )
                                    cur_sm_as_sc = str(
                                        cur_sm_sc.get("watchlist_as_of")
                                        or (
                                            cur_sm_t7_sc.get("watchlist_as_of")
                                            if isinstance(cur_sm_t7_sc, Mapping)
                                            else ""
                                        )
                                        or ""
                                    )[:10]
                                    if cur_sm_sc and (
                                        (updated_top7_fp and cur_sm_fp_sc != updated_top7_fp)
                                        or (updated_top7_as_of and cur_sm_as_sc != updated_top7_as_of)
                                    ):
                                        if hasattr(self.broker, "delete_metadata"):
                                            self.broker.delete_metadata("open_sentiment_brake_last")
                                            cleared_stale_f8_in_scan = True
                                if hasattr(self.broker, "set_committed_scan_batch"):
                                    self.broker.set_committed_scan_batch(scan_batch_id)
                                if hasattr(self.broker, "delete_metadata"):
                                    self.broker.delete_metadata("published_scan_batch_info")
                                    self.broker.delete_metadata("last_scan_stateful_preview_only")
                                if result.bar_time:
                                    self.broker.set_metadata("last_auto_scan_bar", result.bar_time.isoformat())
                                if trigger == "resume_auto":
                                    self.broker.set_auto_enabled(True)
                            if now_sync_cn.hour < 15:
                                first_pre_sc = pre_audit_sc
                                if sm_rot_revoked_audit is not None:
                                    self._record_live_audit_external_action(
                                        "revoke_stale_route_exits",
                                        {
                                            "target_strategy": SMALL_REVERSAL,
                                            "allowed_symbols": sm_rot_revoked_audit,
                                        },
                                        occurred_at=now_sync,
                                        pre_state=first_pre_sc,
                                    )
                                    first_pre_sc = None
                                if sm_rot_queued_audit is not None:
                                    self._record_live_audit_external_action(
                                        "queue_strict_route_exits",
                                        {
                                            "target_strategy": SMALL_REVERSAL,
                                            "allowed_symbols": sm_rot_queued_audit,
                                        },
                                        occurred_at=now_sync,
                                        pre_state=first_pre_sc,
                                    )
                                    first_pre_sc = None
                                scan_sync_payload: dict[str, Any] = {
                                    "opportunities": adjusted_opportunities,
                                    "replace_pending_buys": replace_buys_scan,
                                    "published_scan_batch": scan_batch_id,
                                    "committed_scan_batch": scan_batch_id,
                                }
                                if result.bar_time:
                                    scan_sync_payload["last_auto_scan_bar"] = result.bar_time.isoformat()
                                if live_f8_wl_in_scan is not None:
                                    scan_sync_payload["f8_watchlist"] = live_f8_wl_in_scan
                                if cleared_stale_f8_in_scan:
                                    scan_sync_payload["clear_stale_f8_snapshot"] = True
                                if applied_f8_in_scan is not None:
                                    scan_sync_payload["f8_snapshot"] = applied_f8_in_scan
                                self._record_live_audit_external_action(
                                    "sync_signals",
                                    scan_sync_payload,
                                    occurred_at=now_sync,
                                    pre_state=first_pre_sc,
                                )
                                if trigger == "resume_auto":
                                    self._record_live_audit_external_action(
                                        "set_auto_enabled", {"enabled": True}, occurred_at=now_sync
                                    )
                elif eff_should_import and result.bar_time and not had_prior_uncommitted_publish:
                    audit_lock_lasb = getattr(self, "_live_audit_lock", None)
                    with (audit_lock_lasb if audit_lock_lasb is not None else nullcontext()):
                        with _pinned_audit_clock() as (now_lasb, now_lasb_cn):
                            pre_lasb = (
                                self._capture_live_audit_pre_external(now_lasb_cn.date().isoformat())
                                if now_lasb_cn.hour < 15
                                else None
                            )
                            lasb_iso = result.bar_time.isoformat()
                            self.broker.set_metadata("last_auto_scan_bar", lasb_iso)
                            if now_lasb_cn.hour < 15:
                                self._record_live_audit_external_action(
                                    "set_last_auto_scan_bar",
                                    {"bar_time": lasb_iso},
                                    occurred_at=now_lasb,
                                    pre_state=pre_lasb,
                                )
                scan_commit_gen = int(getattr(self, "_strategy_or_reset_gen", 0))
            if not _is_current_scan():
                return
            if updated_top7_fp or updated_top7_as_of:
                # N56: Immediately invalidate any cached F8 snapshot tied to a previous watchlist
                # fingerprint so pre-open rescans crossing 09:30 NEVER void new orders with stale F8!
                with self._open_sentiment_lock:
                    cur_s = dict(self._open_sentiment_snapshot or {})
                    cur_t7 = cur_s.get("top7") or {}
                    cur_fp = str(
                        cur_s.get("watchlist_fingerprint")
                        or cur_t7.get("watchlist_fingerprint")
                        or ""
                    )
                    cur_as = str(
                        cur_s.get("watchlist_as_of")
                        or cur_t7.get("watchlist_as_of")
                        or ""
                    )[:10]
                    if cur_s and (
                        (updated_top7_fp and cur_fp != updated_top7_fp)
                        or (updated_top7_as_of and cur_as != updated_top7_as_of)
                    ):
                        audit_lock_inv = getattr(self, "_live_audit_lock", None)
                        with (audit_lock_inv if audit_lock_inv is not None else nullcontext()):
                            with _pinned_audit_clock() as (now_inv, now_inv_cn):
                                pre_inv = (
                                    self._capture_live_audit_pre_external(now_inv_cn.date().isoformat())
                                    if now_inv_cn.hour < 15
                                    else None
                                )
                                had_db_brake_inv = bool(
                                    hasattr(self.broker, "get_metadata")
                                    and self.broker.get_metadata("open_sentiment_brake_last") is not None
                                )
                                self._open_sentiment_snapshot = {}
                                self._open_sentiment_retry_at = 0.0
                                self._open_sentiment_retry_pre_continuous = False
                                if hasattr(self.broker, "delete_metadata"):
                                    self.broker.delete_metadata("open_sentiment_brake_last")
                                # R32-A2/B2: Record explicit `clear_open_sentiment_brake` external action
                                # whenever an intraday scan clears `open_sentiment_brake_last` outside `sync_signals`!
                                if had_db_brake_inv and now_inv_cn.hour < 15:
                                    clr_pl: dict[str, Any] = {}
                                    if top7_watch and top7_watch.get("items"):
                                        clr_pl["f8_watchlist"] = dict(top7_watch)
                                    self._record_live_audit_external_action(
                                        "clear_open_sentiment_brake",
                                        clr_pl,
                                        occurred_at=now_inv,
                                        pre_state=pre_inv,
                                    )
            # R29-A8: Post-commit follow-ups are strictly best-effort and MUST NEVER roll back
            # committed `schedule_key` or flip `_scan_status["stage"]` to `"error"`!
            if need_fresh_f8_after_scan:
                try:
                    self._run_open_sentiment_guard(
                        replay_time.get() or _dash_cn_now(),
                        live_clock=(replay_time.get() is None),
                    )
                except Exception as exc:  # noqa: BLE001
                    if hasattr(self.broker, "log_event"):
                        try:
                            self.broker.log_event(
                                "WARNING",
                                "DATA",
                                f"扫描提交后开盘情绪保护复查异常：{readable_error(exc)}",
                            )
                        except Exception:
                            pass
            if created:
                # Run CA HTTP verification OUTSIDE `_auto_sync_lock` so pause never blocks on HTTP!
                try:
                    self._sync_ca_for_new_orders(created, adjusted_opportunities, now_sync)
                except Exception as exc:  # noqa: BLE001
                    try:
                        new_syms_f = sorted(
                            {normalize_symbol(str(o["symbol"]))[-6:] for o in created if o.get("symbol")}
                        )
                        if new_syms_f:
                            d_iso_f = now_sync.date().isoformat()
                            cur_rf = set(self._load_ca_retry_symbols(d_iso_f))
                            cur_rf.update(new_syms_f)
                            self._save_ca_retry_symbols(d_iso_f, sorted(cur_rf))
                    except Exception:
                        pass
                    if hasattr(self.broker, "log_event"):
                        try:
                            self.broker.log_event(
                                "WARNING",
                                "CORP_ACTION",
                                f"扫描提交后新挂单权息核验异常，已转入重试队列：{readable_error(exc)}",
                            )
                        except Exception:
                            pass
            if result.bar_time:
                in_bear_window = (
                    (
                        self.active_strategy == STRICT_SINGLE_CASH_GATE
                        and effective_route == BEAR_CASH_SLEEVE
                    )
                    or self.active_strategy == BEAR_CASH_SLEEVE
                )
                try:
                    self._run_bear_defensive_etf_rebalance(
                        result.bar_time.date(),
                        in_bear_window=in_bear_window,
                        should_queue=bool(eff_should_import and route_ready and in_bear_window),
                        require_live_auto=require_live_auto_f5,
                        expected_gen=scan_commit_gen,
                    )
                except Exception as exc:  # noqa: BLE001
                    if in_bear_window and eff_should_import and route_ready and hasattr(self.broker, "set_metadata"):
                        try:
                            self.broker.set_metadata(
                                f"bear_defensive_etf_plan_retry:{result.bar_time.date().isoformat()}",
                                json.dumps(
                                    {
                                        "reason": f"post_scan_followup_error:{readable_error(exc)}",
                                        "require_live_auto": bool(require_live_auto_f5),
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                        except Exception:
                            pass
                    if hasattr(self.broker, "log_event"):
                        try:
                            self.broker.log_event(
                                "WARNING",
                                "ORDER",
                                f"扫描提交后防守ETF调仓检查异常，将在下次检查重试：{readable_error(exc)}",
                            )
                        except Exception:
                            pass
            if schedule_key and _is_current_scan():
                self.broker.set_metadata(schedule_key, _now())
            decision_label = (
                _portfolio_route_status_label(self._portfolio_route)
                if self.active_strategy == STRICT_SINGLE_CASH_GATE
                else (_strategy_spec(self.active_strategy) or STRATEGY_SPECS[TREND]).label
            )
            with self._status_lock:
                if _is_current_scan():
                    self._scan_failures = 0
                    self._scan_retry_at = 0.
                    self._scan_status.update(
                        running=False,
                        stage="partial" if result.error_count else "complete",
                        message=(
                            f"扫描完成：{result.analyzed}/{result.universe_size}只成功，"
                            f"市场状态为{self._regime_state.get('public_label') or '待确认'}，"
                            f"本轮运行{decision_label}；Top {len(result.opportunities)}，"
                            f"新增挂单 {len(created)} 笔"
                            + (f"；{result.error_count}只未分析成功，榜单仅基于本轮有效数据" if result.error_count else "")
                            + (
                                f"；已清理过期自动挂单 {expired_auto_orders} 笔"
                                if expired_auto_orders
                                else ""
                            )
                            + (
                                f"；更新趋势盈利保护单 {len(trend_trail_orders)} 笔"
                                if trend_trail_orders
                                else ""
                            )
                            + (
                                f"；新增小市值放量滞涨止盈单 {len(stagnation_exit_orders)} 笔"
                                if stagnation_exit_orders
                                else ""
                            )
                            + (
                                f"；新增熊市空窗退出单 {len(bear_exit_orders)} 笔"
                                if bear_exit_orders
                                else ""
                            )
                            + (
                                f"；新增人气龙头到期退出单 {len(dragon_exit_orders)} 笔"
                                if dragon_exit_orders
                                else ""
                            )
                            + (
                                f"；新增抱团龙头退出单 {len(crowd_exit_orders)} 笔"
                                if crowd_exit_orders
                                else ""
                            )
                            + (
                                "；严格换仓保护开启，旧自动仓未清完前暂不创建新单"
                                if should_import
                                and not route_ready
                                and strict_switch_protection
                                else ""
                            )
                            + (
                                "；受控边退边换只使用动态剩余预算"
                                if should_import
                                and route_changed
                                and not strict_switch_protection
                                and route_ready
                                else ""
                            )
                        ),
                        finished_at=_now(),
                        error=None,
                    )
        except Exception as exc:  # noqa: BLE001
            # Post-R24 #7: Complete `schedule_key` rollback cleanup BEFORE clearing `running=False`
            # (wrapped in try/except + `finally:` backstop so a SQLite error still NEVER wedges
            # `running=True`, while preventing concurrent `start_scan` re-entry during cleanup!).
            if schedule_key and _is_current_scan():
                try:
                    self.broker.delete_metadata(schedule_key)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
            with self._status_lock:
                if _is_current_scan():
                    self._scan_failures = getattr(self, "_scan_failures", 0)+1
                    retry_seconds = min(300., 30.*2**min(self._scan_failures-1, 4))
                    self._scan_retry_at = time.monotonic()+retry_seconds
                    self._scan_status.update(
                        running=False,
                        stage="data_error" if isinstance(exc, DataError) else "error",
                        message=f"扫描未完成：{readable_error(exc)}；自动检查将在约{int(retry_seconds)}秒后重试",
                        finished_at=_now(),
                        error=str(exc),
                    )
            traceback.print_exc()
        finally:
            # Guarantee `running=False` before any queued permission rescan starts (or on BaseException).
            should_restart_perm = False
            with self._status_lock:
                if _is_current_scan():
                    should_restart_perm = True
                    if self._scan_status.get("running"):
                        self._scan_status.update(
                            running=False,
                            finished_at=_now(),
                        )
            if should_restart_perm:
                try:
                    self._restart_queued_permission_scan()
                except Exception:  # noqa: BLE001
                    traceback.print_exc()

    def _validate_scan_data(
        self,
        result: MarketScanResult,
        *,
        trigger: str = "manual",
        now: datetime | None = None,
        regime_state: Mapping[str, Any] | None = None,
    ) -> None:
        # N50: Reject incomplete / truncated upstream universe snapshots explicitly reported by provider.
        u_prov = getattr(getattr(self, "scanner", None), "universe_provider", None)
        u_comp = getattr(u_prov, "last_completeness", None) if u_prov is not None else None
        if isinstance(u_comp, Mapping) and u_comp.get("complete") is False:
            raise DataError(
                f"股票池抓取不完整（{u_comp.get('reason') or 'incomplete_universe'}）；"
                "本轮不更新策略、不触发换仓退出、不创建新买单"
            )
        if not result.bar_time or result.analyzed == 0:
            raise DataError("未取得可用日K，本轮不更新策略、不创建新买单")
        if result.analyzed/max(1, result.universe_size) < .95:
            raise DataError(
                f"行情不完整：仅取得{result.analyzed}/{result.universe_size}只股票数据（不足95%）；"
                "本轮不更新策略、不创建新买单，保留已有卖出与保护单"
            )
        fetches = getattr(getattr(self, "scanner", None), "last_fetches", {})
        if fetches:
            aligned = sum(bool(item.bars) and item.bars[-1].time.date() == result.bar_time.date()
                          for item in fetches.values())
            if aligned/max(1, result.universe_size) < .95:
                raise DataError("同一收盘日期的股票数据不足95%，不混用旧日K推进策略")
        if self.config.market_regime.enabled:
            state = dict(regime_state) if regime_state is not None else self._regime_state
            if not state.get("available") or str(state.get("date") or "")[:10] != result.bar_time.date().isoformat():
                raise DataError("A500与股票池的已收盘日期不一致，本轮不更新策略、不创建新买单")
        # G02: Prevent ANY scan entrypoint (including manual `/api/scan` after restart) from
        # regressing strategy/route/order state backward to an older closing bar date!
        bar_day_val = result.bar_time.date()
        committed_dates: list[date] = []
        broker_obj = getattr(self, "broker", None)
        raw_last_bar = (
            broker_obj.get_metadata("last_auto_scan_bar")
            if broker_obj is not None and hasattr(broker_obj, "get_metadata")
            else None
        )
        last_bar_dt = _parse_valid_cn_trading_bar_time(raw_last_bar)
        if last_bar_dt is not None:
            committed_dates.append(last_bar_dt.date())
        router_snap = self._portfolio_router.snapshot() if hasattr(self, "_portfolio_router") else {}
        raw_eval_d = str(router_snap.get("last_evaluation_date") or "")[:10]
        if raw_eval_d:
            try:
                committed_dates.append(date.fromisoformat(raw_eval_d))
            except ValueError:
                pass
        if committed_dates and bar_day_val < max(committed_dates):
            raise DataError(
                f"扫描返回的收盘日期({bar_day_val.isoformat()})早于系统已提交最新日期"
                f"({max(committed_dates).isoformat()})，拒绝倒退推进策略或变更挂单"
            )
        # P0-4 Scheduled checkpoint freshness check against independent CN exchange calendar:
        # prevents cold-start stale-together A500 + stock-pool feeds from passing off prior day as today.
        if trigger in ("preopen", "postclose") or self.config.market_scan.timeframe == "1d":
            ref_now = _to_cn_naive_dt(
                now or result.scanned_at or replay_time.get() or _dash_cn_now()
            )
            ref_day = ref_now.date()
            if ref_day.year >= 2025:
                bar_day = result.bar_time.date()
                if (trigger == "postclose" or (trigger != "preopen" and (ref_now.hour, ref_now.minute) >= (15, 5))) and is_cn_trading_day(ref_day) and bar_day < ref_day:
                    raise DataError(
                        f"盘后收盘日K尚未更新至当日({ref_day.isoformat()})，"
                        f"当前仍为{bar_day.isoformat()}，暂缓推进策略"
                    )
                expected_prev = prev_cn_trading_day(ref_day)
                if bar_day < expected_prev:
                    raise DataError(
                        f"日K尚未更新至上一交易日({expected_prev.isoformat()})，"
                        f"当前仍为{bar_day.isoformat()}，暂缓推进策略"
                    )

    def _checked_market_regime(self, *, sync_gate: bool | None = None) -> bool:
        if sync_gate is None or not _supports_kwarg(self._refresh_market_regime, "sync_gate"):
            state = self._refresh_market_regime()
        else:
            state = self._refresh_market_regime(sync_gate=sync_gate)
        if self.config.market_regime.enabled and not state.get("available"):
            raise DataError(str(state.get("reason") or "A500行情暂不可用"))
        eff_sync_gate = (
            not bool(getattr(self, "_defer_regime_gate_sync", False))
            if sync_gate is None
            else bool(sync_gate)
        )
        if eff_sync_gate and ((not self.config.market_regime.enabled) or state.get("available")):
            try:
                if self._is_auto_enabled() and self._has_uncommitted_published_scan():
                    self._recover_uncommitted_published_scan(allow_rescan=False)
            except Exception:
                pass
        return True

    def _refresh_market_regime(self, *, sync_gate: bool | None = None) -> dict[str, Any]:
        with self._regime_fetch_lock:
            return self._refresh_market_regime_unlocked(sync_gate=sync_gate)

    def _refresh_market_regime_unlocked(self, *, sync_gate: bool | None = None) -> dict[str, Any]:
        eff_sync_gate = (
            not bool(getattr(self, "_defer_regime_gate_sync", False))
            if sync_gate is None
            else bool(sync_gate)
        )
        settings = self.config.market_regime
        if not settings.enabled:
            state = unknown_state(settings.proxy, "A500慢速市场状态控制未启用")
            state.update(enabled=False, state="normal", label="正常", color="green")
            state.update(
                public_state="unknown",
                public_label="市场状态关闭",
                public_color="gray",
                public_reason="A500状态控制未启用",
                internal_state="normal",
                transition_active=False,
            )
            refreshed_at = _dash_cn_now()
            state["refreshed_at"] = refreshed_at.isoformat(timespec="seconds")
            with self._status_lock:
                self._regime_state = state
                self._regime_refreshed_at = refreshed_at
                self._strategy_environment = {
                    "available": False,
                    "label": "市场状态关闭",
                    "reason": "A500状态控制未启用，无法生成可靠策略推荐",
                    "systemic_bear": False,
                    "fast_rise": False,
                    "range_rotation": False,
                }
            self._sync_automatic_trend_entry_gate(state)
            return state
        try:
            fetched = self.analysis_service.provider.fetch(
                settings.proxy,
                "1d",
                # Preserve multi-year bear/transition history across service restarts.
                bars=max(
                    1_000,
                    settings.drawdown_lookback
                    + settings.long_ma_period
                    + settings.fragile_recovery_window_days
                    + 50,
                ),
                adjust="none",
                closed_only=True,
            )
            model = A500SlowRegime(fetched.bars, settings)
            state = model.state()
            new_a500_bars = tuple(fetched.bars)
            strategy_environment = classify_strategy_environment(fetched.bars, settings)
        except Exception as exc:  # noqa: BLE001
            model = None
            new_a500_bars = None
            state = unknown_state(settings.proxy, f"A500状态读取失败：{exc}")
            strategy_environment = {
                "available": False,
                "label": "读取失败",
                "reason": f"A500策略路由读取失败：{exc}",
                "systemic_bear": False,
                "fast_rise": False,
                "range_rotation": False,
            }
        state.update(public_market_state(strategy_environment, state))
        strategy_environment.update(
            public_state=state["public_state"],
            public_label=state["public_label"],
            transition_active=state["transition_active"],
        )
        refreshed_at = _dash_cn_now()
        state["refreshed_at"] = refreshed_at.isoformat(timespec="seconds")
        with self._status_lock:
            # A scheduled refresh may finish while a scan is ranking stocks.
            # The scan owns the regime, environment and index bars it validated;
            # a late background result must not turn that batch into an empty one.
            if sync_gate is None and self._scan_status.get("running"):
                return state
            self._regime_model = model
            if new_a500_bars is not None:
                self._a500_bars = new_a500_bars
            self._regime_state = state
            self._regime_refreshed_at = refreshed_at
            self._strategy_environment = strategy_environment
        if eff_sync_gate:
            # G03: Refuse to flip/cancel trend BUY orders on stale/regressing A500 background reads.
            gate_date_ok = True
            st_d_str = str(state.get("date") or "")[:10]
            if st_d_str:
                try:
                    st_d = date.fromisoformat(st_d_str)
                    raw_lb = (
                        self.broker.get_metadata("last_auto_scan_bar")
                        if hasattr(self.broker, "get_metadata")
                        else None
                    )
                    lb_dt = _parse_valid_cn_trading_bar_time(raw_lb)
                    if lb_dt is not None and st_d < lb_dt.date():
                        gate_date_ok = False
                except ValueError:
                    pass
            if gate_date_ok:
                self._sync_automatic_trend_entry_gate(state)
        return state

    def _sync_automatic_trend_entry_gate(
        self, state: dict[str, Any]
    ) -> dict[str, Any]:
        """Make the displayed A500 trend-entry gate executable and persistent."""

        enabled = bool(self.config.market_regime.enabled)
        if enabled and (state.get("available") is False or state.get("state") == "unknown"):
            # Missing data is not permission to unlock a previously blocked gate.
            return self.broker.get_auto_entry_gate(TREND)
        internal_state = str(state.get("state") or "unknown")
        ma20_blocked = bool(state.get("entry_ma_blocked"))
        blocked = bool(
            enabled
            and (
                ma20_blocked
                or internal_state in {"systemic_bear", "transition"}
            )
        )
        if ma20_blocked:
            reason = "A500前收低于MA20，禁止趋势策略自动新仓"
        elif internal_state == "systemic_bear":
            reason = "A500慢速系统性熊市，禁止趋势策略自动新仓"
        elif internal_state == "transition":
            reason = "A500处于熊市恢复缓冲期，趋势策略自动新仓暂缓"
        elif not enabled:
            reason = "A500市场状态控制已关闭，趋势自动新仓门不生效"
        else:
            reason = "A500趋势自动新仓风险门允许"
        eval_at = str(state.get("refreshed_at") or _now())
        audit_lock_g = getattr(self, "_live_audit_lock", None)
        with (audit_lock_g if audit_lock_g is not None else nullcontext()):
            with _pinned_audit_clock() as (now_gate, now_gate_cn):
                prev_gate = (
                    self.broker.get_auto_entry_gate(TREND)
                    if hasattr(self.broker, "get_auto_entry_gate")
                    else {}
                )
                capture_pre_fn = getattr(self, "_capture_live_audit_pre_external", None)
                pre_state_g = (
                    capture_pre_fn(now_gate_cn.date().isoformat())
                    if callable(capture_pre_fn) and now_gate_cn.hour < 15
                    else None
                )
                gate_res = self.broker.set_auto_entry_gate(
                    TREND,
                    blocked=blocked,
                    reason=reason,
                    evaluated_at=eval_at,
                )
                gate_changed = bool(
                    bool((prev_gate or {}).get("blocked")) != bool(blocked)
                    or int((gate_res or {}).get("cancelled_orders") or 0) > 0
                )
                record_ext_fn = getattr(self, "_record_live_audit_external_action", None)
                if gate_changed and now_gate_cn.hour < 15 and callable(record_ext_fn):
                    record_ext_fn(
                        "set_auto_entry_gate",
                        {
                            "strategy": TREND,
                            "blocked": blocked,
                            "reason": reason,
                            "evaluated_at": eval_at,
                        },
                        occurred_at=now_gate,
                        pre_state=pre_state_g,
                    )
        return gate_res

    def _opportunity_blocked_by_regulatory_guard(
        self, opportunity: Mapping[str, Any]
    ) -> bool:
        """R31-B4: Safe regulatory guard check handling prefixed symbols, non-numeric
        snapshot prices, and NFKC ST names across routed and standalone offensive strategies."""
        analysis = opportunity.get("analysis") or {}
        raw_sym = str(analysis.get("symbol") or "").strip()
        if not raw_sym:
            return False
        bare_sym = _bare_symbol_code(raw_sym) or raw_sym
        last_fetches = getattr(getattr(self, "scanner", None), "last_fetches", None) or {}
        fetched_sym = last_fetches.get(raw_sym) or last_fetches.get(bare_sym)
        if fetched_sym is None or not getattr(fetched_sym, "bars", None):
            return False
        snap_for_reg = opportunity.get("snapshot") or {}
        nom_close: float | None = None
        for k_px in ("nominal_price", "price"):
            raw_v = snap_for_reg.get(k_px)
            if raw_v is None or isinstance(raw_v, bool):
                continue
            try:
                f_v = float(raw_v)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(f_v) and f_v > 0.0:
                nom_close = f_v
                break
        cand_name = str(
            snap_for_reg.get("name")
            or analysis.get("name")
            or getattr(fetched_sym, "name", "")
            or ""
        )
        norm_nm = "".join(unicodedata.normalize("NFKC", cand_name).upper().split())
        is_st_flag = "ST" in norm_nm
        return bool(
            evaluate_regulatory_guard(
                fetched_sym.bars,
                getattr(self, "_a500_bars", ()),
                symbol=bare_sym,
                is_st=is_st_flag,
                nominal_close=nom_close,
            ).blocked
        )

    def _regime_adjusted_opportunities(
        self, opportunities: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        with self._status_lock:
            state = dict(self._regime_state)
            strategy_environment = dict(self._strategy_environment)
        if self.active_strategy == STRICT_SINGLE_CASH_GATE:
            route = _effective_execution_strategy(self._portfolio_route)
            if route == CASH:
                return []
            if route == BEAR_CASH_SLEEVE:
                if bool((self._dragon_decision or {}).get("heat_hot")):
                    eff_cppi = float(
                        (self._bear_sleeve_decision or {}).get(
                            "effective_total_cap_pct"
                        )
                        or self._bear_sleeve_config.total_bear_cap_pct
                    )
                    return self._enrich_dragon_opportunities(
                        opportunities, shared_bear_cppi_cap=eff_cppi
                    )
                return self._enrich_bear_opportunities(opportunities)
            # Low-DD Upgrade (PV12_TP00_TR5): strictly T-1 20-day portfolio realized volatility
            # position scaling (12% ann-vol target, 35% floor) applied uniformly to non-bear core
            # & parallel dragon sleeves (bear window keeps its dedicated smooth CPPI control).
            vol_through = (
                str(state.get("date") or "")[:10]
                if str(state.get("date") or "").strip()
                else None
            )
            pvol_ctrl = self.broker.portfolio_volatility_control(through_date=vol_through)
            pvol_scale = float(pvol_ctrl.get("scale", 1.0))

            # Global Parallel Reserve: enrich hot-market DRAGON_ULTRASHORT candidates
            # (20% reserve * pvol_scale, max 2 positions) before the C03 adjustment.
            dragon_raw = [
                opp
                for opp in opportunities
                if str(((opp.get("analysis") or {}).get("primary") or {}).get("strategy") or "")
                == DRAGON_ULTRASHORT
            ]
            routed_dragon = (
                self._enrich_dragon_opportunities(
                    dragon_raw, global_parallel=True, vol_scale=pvol_scale
                )
                if dragon_raw and bool((self._dragon_decision or {}).get("heat_hot"))
                else []
            )
            if _c03_reduced(route, state):
                # C03 halves the already rounded, volatility-scaled budgets.
                # Leave the core reserve, shared cap and position count intact.
                for candidate in routed_dragon:
                    for key in ("_target_allocation_pct", "_dragon_cap_pct"):
                        candidate[key] = round(candidate[key] * 0.5, 6)
            if route == TREND and bool(state.get("entry_ma_blocked")):
                return routed_dragon
            routed: list[dict[str, Any]] = []
            core_reserve_mult = float(self._dragon_config.global_core_reserve_mult)
            settings = self.broker.get_settings()
            chinext_enabled = bool(settings.get("chinext_enabled"))
            star_market_enabled = bool(settings.get("star_market_enabled"))
            new_board_overlay_allowed_flag = bool(
                route == TREND
                and new_board_trend_overlay_allowed(self._portfolio_cross)
            )
            for opportunity in opportunities:
                primary = (opportunity.get("analysis") or {}).get("primary") or {}
                if str(primary.get("strategy") or "") != route:
                    continue
                if route == TREND:
                    raw_score = (
                        int(primary["raw_score"])
                        if primary.get("raw_score") is not None
                        else None
                    )
                    style_allowed, _style_reason = trend_public_style_gate(
                        public_state=str(state.get("public_state") or "unknown"),
                        internal_state=str(state.get("state") or "unknown"),
                        raw_score=raw_score,
                        settings=self.config.market_regime,
                    )
                    if not style_allowed:
                        continue
                    snap_dict = opportunity.get("snapshot") or {}
                    mcap_v = float(
                        snap_dict.get("float_market_cap")
                        or snap_dict.get("market_cap")
                        or 0.0
                    )
                    if mcap_v > 0 and mcap_v < TREND_MIN_MARKET_CAP_CNY:
                        continue
                symbol = str((opportunity.get("analysis") or {}).get("symbol") or "")
                if self._opportunity_blocked_by_regulatory_guard(opportunity):
                    continue
                is_chinext = is_chinext_symbol(symbol)
                is_star = is_star_market_symbol(symbol)
                is_new_board = is_chinext or is_star
                if is_chinext and not (chinext_enabled and new_board_overlay_allowed_flag):
                    continue
                if is_star and not (star_market_enabled and new_board_overlay_allowed_flag):
                    continue
                enriched = dict(opportunity)
                # 80% Core Sleeve + 20% Global Parallel Dragon Reserve, scaled smoothly by 20d portfolio volatility.
                base_scale = (NEW_BOARD_TREND_POSITION_SCALE if is_new_board else 1.0) * pvol_scale
                enriched["_position_scale"] = round(base_scale, 4)
                regime_reason = str(
                    self._portfolio_route.get("reason") or "严格单策略路由放行"
                )
                enriched["_market_regime_reason"] = regime_reason
                if route == TREND:
                    enriched["_target_allocation_pct"] = round(
                        TREND_EQUAL_SLOT_ALLOC_PCT * core_reserve_mult, 6
                    )
                elif route == SMALL_REVERSAL:
                    enriched["_target_allocation_pct"] = round(
                        SMALL_CAP_EQUAL_SLOT_ALLOC_PCT * core_reserve_mult, 6
                    )
                elif route == CROWDING:
                    enriched["_target_allocation_pct"] = round(
                        (0.95 / 8) * core_reserve_mult, 6
                    )
                if route in {TREND, SMALL_REVERSAL, CROWDING}:
                    enriched["_combined_cap_pct"] = round(0.98 * pvol_scale, 4)
                routed.append(enriched)
            return [*routed_dragon, *routed]
        if self.active_strategy == BEAR_CASH_SLEEVE:
            return self._enrich_bear_opportunities(opportunities)
        if self.active_strategy == DRAGON_ULTRASHORT:
            return self._enrich_dragon_opportunities(opportunities)
        if self.active_strategy == TREND and bool(state.get("entry_ma_blocked")):
            return []
        if (
            self.active_strategy == RANGE_ROTATION
            and not strategy_environment.get("range_rotation")
        ):
            return []
        if (
            self.active_strategy == FAST_BREAKOUT
            and not strategy_environment.get("fast_rise")
        ):
            return []
        output: list[dict[str, Any]] = []
        for opportunity in opportunities:
            primary = (opportunity.get("analysis") or {}).get("primary") or {}
            raw_score = (
                int(primary["raw_score"])
                if primary.get("raw_score") is not None
                else None
            )
            if self.active_strategy == TREND:
                style_allowed, _style_reason = trend_public_style_gate(
                    public_state=str(state.get("public_state") or "unknown"),
                    internal_state=str(state.get("state") or "unknown"),
                    raw_score=raw_score,
                    settings=self.config.market_regime,
                )
                if not style_allowed:
                    continue
                snap_dict = opportunity.get("snapshot") or {}
                mcap_v = float(
                    snap_dict.get("float_market_cap")
                    or snap_dict.get("market_cap")
                    or 0.0
                )
                if mcap_v > 0 and mcap_v < TREND_MIN_MARKET_CAP_CNY:
                    continue
            # R31-B4: Enforce regulatory guard across ALL standalone offensive strategies
            # (including RANGE_ROTATION and FAST_BREAKOUT), normalizing prefixed symbols & safe nominal prices!
            if self._opportunity_blocked_by_regulatory_guard(opportunity):
                continue
            allowed, scale, reason = order_policy(
                str(state.get("state") or "unknown"),
                str(primary.get("strategy") or ""),
                int(primary.get("score") or 0),
                raw_score,
                self.config.market_regime,
                available=bool(state.get("available", True)),
            )
            if not allowed:
                continue
            enriched = dict(opportunity)
            strategy = str(primary.get("strategy") or "")
            enriched["_position_scale"] = round(scale, 4)
            enriched["_market_regime_reason"] = reason
            if strategy == TREND:
                enriched["_target_allocation_pct"] = TREND_EQUAL_SLOT_ALLOC_PCT
            elif strategy == SMALL_REVERSAL:
                enriched["_target_allocation_pct"] = SMALL_CAP_EQUAL_SLOT_ALLOC_PCT
            elif strategy == CROWDING:
                enriched["_target_allocation_pct"] = 0.95 / 8
            output.append(enriched)
        return output

    def _activity_adjusted_opportunities(
        self, opportunities: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Apply the validated activity/peer/state sizing overlay to automatic orders.

        The scanner's latest *closed* daily bar is the signal date.  Any order
        produced here can only fill in a later session, preserving the T-1
        execution rule.  Activity never changes the frozen technical ranking.
        """

        if self.active_strategy != STRICT_SINGLE_CASH_GATE or not opportunities:
            return opportunities
        activity_supported = {TREND, RANGE_ROTATION, FAST_BREAKOUT, CROWDING}
        volume_supported = {TREND, SMALL_REVERSAL}
        supported = activity_supported | volume_supported
        eligible_symbols: list[str] = []
        activity_symbols: set[str] = set()
        signal_dates = []
        for opportunity in opportunities:
            analysis = opportunity.get("analysis") or {}
            primary = analysis.get("primary") or {}
            symbol = str(analysis.get("symbol") or "")
            strategy = str(primary.get("strategy") or "")
            if strategy not in supported:
                continue
            eligible_symbols.append(symbol)
            if strategy in activity_supported:
                activity_symbols.add(symbol)
            raw_time = str(analysis.get("bar_time") or "")
            try:
                signal_dates.append(datetime.fromisoformat(raw_time).date())
            except ValueError:
                continue
        if not eligible_symbols:
            return opportunities
        as_of = max(signal_dates) if signal_dates else None
        scan_universe = self.scanner.last_universe
        scan_fetches = self.scanner.last_fetches
        working_fetches = dict(scan_fetches)
        overlays = compute_activity_overlays(
            scan_universe,
            working_fetches,
            as_of=as_of,
        )

        # A market-wide scan normally holds 180 bars.  Six observed limit-ups
        # already prove the annual condition; fetch older history only for the
        # few candidates where the missing 72 days could alter the 2-of-3 vote.
        history_failures = 0
        cache_date = as_of.isoformat() if as_of else "latest"
        activity_history_cache = getattr(self, "_activity_history_cache", {})
        self._activity_history_cache = {
            key: value
            for key, value in activity_history_cache.items()
            if key[1] == cache_date
        }
        provider_fetch = getattr(self.analysis_service.provider, "fetch", None)
        for symbol in eligible_symbols:
            overlay = overlays.get(symbol)
            if (
                symbol not in activity_symbols
                or overlay is None
                or not needs_extended_annual_history(overlay)
            ):
                continue
            cache_key = (symbol, cache_date)
            extended = self._activity_history_cache.get(cache_key)
            if extended is None and provider_fetch is not None:
                try:
                    extended = provider_fetch(
                        symbol,
                        "1d",
                        bars=270,
                        adjust=self.config.adjust,
                        closed_only=True,
                    )
                    self._activity_history_cache[cache_key] = extended
                except Exception:  # noqa: BLE001 - base sizing remains safe fallback
                    history_failures += 1
            if extended is not None:
                working_fetches[symbol] = extended
        if len(working_fetches) != len(scan_fetches) or any(
            working_fetches.get(symbol) is not scan_fetches.get(symbol)
            for symbol in eligible_symbols
        ):
            overlays = compute_activity_overlays(
                scan_universe,
                working_fetches,
                as_of=as_of,
            )

        peer_strength = compute_peer_strength(
            working_fetches,
            sorted(activity_symbols),
            as_of=as_of,
        )
        strong_bull = bool(self._portfolio_router.snapshot().get("bull_latched"))

        adjusted: list[dict[str, Any]] = []
        hot_count = 0
        base_count = 0
        confirmed_count = 0
        volume_eligible_count = 0
        volume_surge_count = 0
        for opportunity in opportunities:
            analysis = opportunity.get("analysis") or {}
            primary = analysis.get("primary") or {}
            symbol = str(analysis.get("symbol") or "")
            strategy = str(primary.get("strategy") or "")
            if strategy not in supported:
                adjusted.append(opportunity)
                continue
            overlay = overlays.get(symbol)
            peer = peer_strength.get(symbol)
            enriched = dict(opportunity)
            if strategy in activity_supported and overlay is None:
                multiplier = ACTIVITY_BASE_MULTIPLIER
                peer_confirmed = False
                label = "普通技术信号（活跃数据不足）"
                overlay_payload: dict[str, Any] = {
                    "symbol": symbol,
                    "as_of": cache_date,
                    "hot": False,
                    "peer_confirmed": False,
                    "volume_surge": False,
                }
                base_count += 1
            elif strategy in activity_supported:
                assert overlay is not None
                peer_confirmed = bool(overlay.hot and peer and peer.confirmed)
                multiplier = (
                    ACTIVITY_PEER_CONFIRMED_MULTIPLIER
                    if peer_confirmed
                    else overlay.sizing_multiplier
                )
                label = (
                    "活跃且同群走强"
                    if peer_confirmed
                    else ("活跃但同群未确认" if overlay.hot else "普通技术信号")
                )
                overlay_payload = overlay.to_dict()
                overlay_payload.update(
                    {
                        "peer_confirmed": peer_confirmed,
                        "peer_count": peer.peer_count if peer else 0,
                        "peer_median_return20_pct": (
                            peer.median_return20_pct if peer else None
                        ),
                        "peer_breadth": peer.breadth_above_ma20 if peer else None,
                    }
                )
                if overlay.hot:
                    hot_count += 1
                else:
                    base_count += 1
                if peer_confirmed:
                    confirmed_count += 1
            else:
                multiplier = 1.0
                peer_confirmed = False
                label = "小市值原仓位"
                overlay_payload = (
                    overlay.to_dict()
                    if overlay is not None
                    else {
                        "symbol": symbol,
                        "as_of": cache_date,
                        "hot": False,
                        "volume_surge": False,
                    }
                )

            if strategy == TREND:
                # Low-DD Upgrade (PV12_TP00_TR5): keep `hot`/`peer_confirmed` in overlay_payload for isolated-hot
                # block, and use clean equal-slot 5-position sizing (1.0x uniform, 15.36% per slot, no 1.25x overweight).
                volume_surge = bool(overlay is not None and overlay.volume_surge)
                volume_eligible_count += 1
                multiplier = 1.0
                if volume_surge:
                    label += "（主仓等权15.4%·放量仅观察）"
                    volume_surge_count += 1
                else:
                    label += "（主仓等权15.4%）"
                overlay_payload.update(
                    {
                        "label": label,
                        "sizing_multiplier": multiplier,
                        "peer_confirmed": peer_confirmed,
                        "strong_bull_boosted": False,
                        "volume_surge": volume_surge,
                        "volume_sizing_applied": False,
                        "volume_sizing_multiplier": 1.0,
                    }
                )
                enriched["_sizing_multiplier"] = multiplier
                enriched["_activity_overlay"] = overlay_payload
                if enriched.get("_target_allocation_pct") is None:
                    enriched["_target_allocation_pct"] = TREND_EQUAL_SLOT_ALLOC_PCT
                adjusted.append(enriched)
                continue

            if strategy == SMALL_REVERSAL:
                # Purified small_cap_reversal v3.0: clean 10-slot equal weight (9.5%/slot, no 1.75x vol-surge leverage).
                volume_surge = bool(overlay is not None and overlay.volume_surge)
                volume_eligible_count += 1
                if volume_surge:
                    label = "小市值原仓位（最多8只·9.5%仓·放量仅观察）"
                    volume_surge_count += 1
                else:
                    label = "小市值原仓位（最多8只·9.5%仓）"
                overlay_payload.update(
                    {
                        "label": label,
                        "sizing_multiplier": 1.0,
                        "peer_confirmed": False,
                        "strong_bull_boosted": False,
                        "volume_surge": volume_surge,
                        "volume_sizing_applied": False,
                        "volume_sizing_multiplier": 1.0,
                    }
                )
                enriched["_sizing_multiplier"] = 1.0
                enriched["_activity_overlay"] = overlay_payload
                if enriched.get("_target_allocation_pct") is None:
                    enriched["_target_allocation_pct"] = SMALL_CAP_EQUAL_SLOT_ALLOC_PCT
                adjusted.append(enriched)
                continue

            if strategy in activity_supported and strong_bull:
                multiplier *= ACTIVITY_STRONG_BULL_MULTIPLIER
                label += "＋强牛"
            volume_surge = bool(
                strategy in volume_supported
                and overlay is not None
                and overlay.volume_surge
            )
            if strategy in volume_supported:
                volume_eligible_count += 1
            if volume_surge:
                multiplier *= VOLUME_SURGE_SIZING_MULTIPLIER
                label += "＋倍量异动"
                volume_surge_count += 1
            multiplier = min(COMBINED_SIZING_MAX_MULTIPLIER, multiplier)
            overlay_payload.update(
                {
                    "label": label,
                    "sizing_multiplier": multiplier,
                    "peer_confirmed": peer_confirmed,
                    "strong_bull_boosted": bool(
                        strategy in activity_supported and strong_bull
                    ),
                    "volume_surge": volume_surge,
                    "volume_sizing_applied": volume_surge,
                }
            )
            enriched["_sizing_multiplier"] = multiplier
            enriched["_activity_overlay"] = overlay_payload
            adjusted.append(enriched)
        self._last_activity_overlay_summary = {
            "enabled": True,
            "as_of": cache_date,
            "eligible": hot_count + base_count,
            "hot": hot_count,
            "base": base_count,
            "peer_confirmed": confirmed_count,
            "strong_bull": strong_bull,
            "volume_eligible": volume_eligible_count,
            "volume_surge": volume_surge_count,
            "history_fetch_failures": history_failures,
        }
        return adjusted

    def _persist_scan_activity_overlays(
        self,
        opportunities: list[dict[str, Any]],
        *,
        bar_time: str,
    ) -> None:
        """Persist C2 F1 isolated-hot flags and activity sizing multipliers across restarts."""
        items: dict[str, dict[str, Any]] = {}
        for item in opportunities:
            symbol = str((item.get("analysis") or {}).get("symbol") or "")
            if not symbol:
                continue
            entry_meta: dict[str, Any] = {}
            if item.get("_sizing_multiplier") is not None:
                entry_meta["_sizing_multiplier"] = float(item["_sizing_multiplier"])
            if isinstance(item.get("_activity_overlay"), dict):
                entry_meta["_activity_overlay"] = dict(item["_activity_overlay"])
            if entry_meta:
                items[symbol] = entry_meta
        payload = {
            "bar_time": str(bar_time or ""),
            "items": items,
            "summary": dict(getattr(self, "_last_activity_overlay_summary", {}) or {}),
        }
        self.broker.set_metadata(
            "last_scan_activity_overlays",
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
        )

    def _restore_persisted_activity_overlays(
        self,
        opportunities: list[dict[str, Any]],
        *,
        bar_time: str,
    ) -> list[dict[str, Any]]:
        """Restore persisted activity sizing & C2 F1 isolated-hot metadata when in-memory fetches are empty."""
        if self.active_strategy != STRICT_SINGLE_CASH_GATE or not opportunities:
            return opportunities
        saved = _json_object(self.broker.get_metadata("last_scan_activity_overlays"))
        if not saved:
            return opportunities
        saved_bar_time = str(saved.get("bar_time") or "")
        if bar_time and saved_bar_time and saved_bar_time[:10] != bar_time[:10]:
            return opportunities
        items = saved.get("items")
        if not isinstance(items, dict) or not items:
            return opportunities
        restored: list[dict[str, Any]] = []
        for opp in opportunities:
            symbol = str((opp.get("analysis") or {}).get("symbol") or "")
            meta = items.get(symbol)
            if not isinstance(meta, dict):
                restored.append(opp)
                continue
            enriched = dict(opp)
            if meta.get("_sizing_multiplier") is not None:
                enriched["_sizing_multiplier"] = float(meta["_sizing_multiplier"])
            if isinstance(meta.get("_activity_overlay"), dict):
                enriched["_activity_overlay"] = dict(meta["_activity_overlay"])
            restored.append(enriched)
        return restored

    def _update_portfolio_route(
        self,
        *,
        force: bool = False,
        a500_bars: tuple[Any, ...] | None = None,
        regime_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        router_state = self._portfolio_router.snapshot()
        if int(router_state.get("history_state_version") or 0) < ROUTER_HISTORY_STATE_VERSION:
            self._bootstrap_portfolio_router_history()
        cross = compute_cross_section_metrics(
            self.scanner.last_universe,
            self.scanner.last_fetches,
        )
        main_universe, main_fetches = self._main_board_scan_inputs()
        # G01 + R29-A5: Use per-scan snapshotted `a500_bars` when provided so concurrent background
        # regime refreshes never mix Day T A500 bars with Day T-1 cross-section breadth!
        eff_a500_bars = a500_bars if a500_bars is not None else getattr(self, "_a500_bars", ())
        a500_closed = tuple(
            sorted(
                (b for b in eff_a500_bars if getattr(b, "closed", True)),
                key=lambda b: b.time,
            )
        )
        dedup_a500: dict[date, Any] = {}
        for b in a500_closed:
            dedup_a500[b.time.date()] = b
        a500_seq = tuple(dedup_a500.values())
        # Evaluate G01 backfill + today on a cloned router so an unavailable/failed evaluation
        # NEVER mutates `self._portfolio_router` partially!
        candidate_router = copy.deepcopy(self._portfolio_router)
        cur_last_eval_str = str(candidate_router.snapshot().get("last_evaluation_date") or "")[:10]
        if cur_last_eval_str and len(a500_seq) >= 250:
            try:
                cur_last_eval_d = date.fromisoformat(cur_last_eval_str)
            except ValueError:
                cur_last_eval_d = None
            latest_a500_d = a500_seq[-1].time.date()
            if cur_last_eval_d is not None and cur_last_eval_d < latest_a500_d:
                for idx in range(249, len(a500_seq) - 1):
                    mid_d = a500_seq[idx].time.date()
                    if cur_last_eval_d < mid_d < latest_a500_d:
                        mid_bars = a500_seq[: idx + 1]
                        mid_cross = compute_cross_section_metrics(
                            main_universe, main_fetches, as_of=mid_d
                        )
                        if not mid_cross.available:
                            continue
                        mid_slow = A500SlowRegime(
                            mid_bars, self.config.market_regime
                        ).state()
                        candidate_router.evaluate(mid_bars, mid_slow, mid_cross)
        router_cross = compute_cross_section_metrics(main_universe, main_fetches)
        eff_regime_state = (
            dict(regime_state) if regime_state is not None else self._regime_state
        )
        evaluated_route = candidate_router.evaluate(
            eff_a500_bars,
            eff_regime_state,
            router_cross,
            force=force,
        )
        # N52: NEVER persist an unavailable fallback route or overwrite `strict_router_state` /
        # `strict_target_symbols` when A500 bars or cross-section market-cap data are insufficient!
        if not evaluated_route.get("available"):
            raise DataError(
                f"路由横截面或指数数据不可用（{evaluated_route.get('reason') or '数据不足'}），"
                "保留上次有效路由，不触发换仓退出"
            )
        route = str(evaluated_route.get("route") or CASH)
        eval_date_str = str(evaluated_route.get("evaluation_date") or "")
        eval_date = None
        if eval_date_str:
            try:
                eval_date = date.fromisoformat(eval_date_str[:10])
            except ValueError:
                eval_date = None
        small_skip_target_write = False
        if route == SMALL_REVERSAL:
            targets, _ = self._resolve_small_weekly_targets(
                eval_date,
                in_small_route=True,
                main_universe=main_universe,
                main_fetches=main_fetches,
                advance_lock=False,
            )
            if eval_date is not None:
                sm_iso_u = _next_weekday(eval_date).isocalendar()
                sm_wk_u = f"{sm_iso_u.year}-W{sm_iso_u.week:02d}"
                saved_sm_u = _json_object(self.broker.get_metadata("small_cap_weekly_state")) or {}
                if str(saved_sm_u.get("iso_week") or "") != sm_wk_u:
                    small_skip_target_write = True
        elif route == CROWDING:
            crowd_active = bool(
                (evaluated_route.get("metrics") or {}).get("crowd_signal_active")
            )
            targets = self._resolve_crowding_weekly_targets(
                eval_date,
                active=crowd_active,
                main_universe=main_universe,
                main_fetches=main_fetches,
                advance_lock=False,
            )
        else:
            targets = []
        route_tx = (
            self.broker.atomic_transaction()
            if hasattr(self.broker, "atomic_transaction")
            else nullcontext()
        )
        with route_tx:
            if cross.available:
                self.broker.set_metadata(
                    "last_scan_portfolio_cross",
                    json.dumps(cross.to_dict(), ensure_ascii=False, sort_keys=True),
                )
            self.broker.set_metadata(
                "strict_router_state",
                json.dumps(candidate_router.snapshot(), ensure_ascii=False),
            )
            if not small_skip_target_write:
                self.broker.set_metadata(
                    "strict_target_symbols", json.dumps(targets, ensure_ascii=False)
                )
        with self._status_lock:
            self._portfolio_cross = cross
            self._portfolio_router = candidate_router
            self._portfolio_route = evaluated_route
        return evaluated_route

    def _has_obsolete_routed_positions(
        self,
        target_strategy: str,
        allowed_symbols: list[str] | set[str],
    ) -> bool:
        """Return whether automatic positions outside the target strategy/pool still hold slots."""
        routed = set(ROUTED_STRATEGIES) | {BEAR_CASH_SLEEVE}
        allowed = set(allowed_symbols)
        for symbol, held_strat in self.broker.routed_positions():
            if held_strat not in routed:
                continue
            if held_strat != target_strategy or symbol not in allowed:
                return True
        return False

    def _resolve_small_weekly_targets(
        self,
        scan_date: date | None,
        *,
        in_small_route: bool,
        main_universe: Any = None,
        main_fetches: Any = None,
        advance_lock: bool = True,
    ) -> tuple[list[str], bool]:
        """Weekly `small_cap_reversal` pool (rotation + one-time replenishment)."""
        return self._resolve_weekly_pool(
            SMALL_REVERSAL,
            "small_cap_weekly_state",
            scan_date,
            active=in_small_route,
            main_universe=main_universe,
            main_fetches=main_fetches,
            advance_lock=advance_lock,
            track_rotation=True,
        )

    def _resolve_crowding_weekly_targets(
        self,
        scan_date: date | None,
        *,
        active: bool,
        main_universe: Any = None,
        main_fetches: Any = None,
        advance_lock: bool = True,
    ) -> list[str]:
        """Weekly crowding leader list (`selected` in run_crowding_momentum).

        The list is refreshed only for a new execution week.  Holdings are not
        rotated when they leave it; they exit only by the frozen exit rules.
        """
        symbols, _due = self._resolve_weekly_pool(
            CROWDING,
            "crowding_weekly_state",
            scan_date,
            active=active,
            main_universe=main_universe,
            main_fetches=main_fetches,
            advance_lock=advance_lock,
            track_rotation=False,
        )
        return symbols

    def _resolve_weekly_pool(
        self,
        strategy: str,
        state_key: str,
        scan_date: date | None,
        *,
        active: bool,
        main_universe: Any = None,
        main_fetches: Any = None,
        advance_lock: bool = True,
        track_rotation: bool = True,
    ) -> tuple[list[str], bool]:
        """Lock a portfolio target pool to the ISO week of the *execution* session.

        The frozen backtests pick the weekly pool from the T-1 close and trade
        it at the first open of the new ISO week.  A scan made on T close
        therefore belongs to the week of the next weekday (Friday close ->
        Monday open).  Holidays only delay a refresh by one session.
        """
        if not active:
            if advance_lock:
                self.broker.delete_metadata(state_key)
            return [], False

        def _fresh() -> list[str]:
            if main_universe is None or main_fetches is None:
                u, f = self._main_board_scan_inputs()
            else:
                u, f = main_universe, main_fetches
            try:
                return select_portfolio_symbols(strategy, u, f, index_bars=getattr(self, "_a500_bars", ()))
            except TypeError:
                return select_portfolio_symbols(strategy, u, f)

        if scan_date is None:
            return _fresh(), True

        iso = _next_weekday(scan_date).isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"
        date_str = scan_date.isoformat()
        saved = _json_object(self.broker.get_metadata(state_key)) or {}
        saved_week = str(saved.get("iso_week") or "")
        saved_date = str(saved.get("rebalance_date") or "")
        replenished_date = str(saved.get("replenished_date") or "")
        pending_rotation_fill = bool(saved.get("pending_rotation_fill", False))
        saved_symbols = (
            [str(s) for s in saved.get("symbols") or []]
            if isinstance(saved.get("symbols"), list)
            else []
        )

        cur_u_src = str(
            getattr(getattr(self.scanner, "universe_provider", None), "last_source", "") or ""
        )
        saved_u_src = str(saved.get("universe_source") or "")
        # D10: If a same-signal-day weekly lock was built from stale/cached universe caps, allow
        # one pre-execution refresh once live universe data is fetched (before any fills occur)!
        can_refresh_stale_weekly = bool(
            saved_week == week_key
            and saved_date == date_str
            and saved_u_src in {"stale_cache", "cache"}
            and cur_u_src == "live"
            and not any(
                str(t.get("strategy") or "") == strategy
                and str(t.get("traded_at") or "")[:10] > saved_date
                for t in (self.broker.dashboard_state().get("trades") or [])
            )
        )
        if saved_week == week_key and saved_symbols and not can_refresh_stale_weekly:
            if saved_date == date_str or replenished_date == date_str:
                # Same-day rescan on rebalance/replenishment day stays idempotent
                return saved_symbols, True
            if track_rotation and pending_rotation_fill and date_str > saved_date:
                still_obsolete = self._has_obsolete_routed_positions(
                    strategy, saved_symbols
                )
                if advance_lock:
                    self.broker.set_metadata(
                        state_key,
                        json.dumps(
                            {
                                "iso_week": week_key,
                                "rebalance_date": saved_date,
                                "replenished_date": date_str,
                                "pending_rotation_fill": still_obsolete,
                                "universe_source": saved_u_src or cur_u_src,
                                "symbols": saved_symbols,
                            },
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                    )
                return saved_symbols, True
            # Later trading day in the same ISO week: keep weekly pool locked
            return saved_symbols, False

        fresh_symbols = _fresh()
        if advance_lock and fresh_symbols:
            has_obsolete = bool(
                track_rotation
                and self._has_obsolete_routed_positions(strategy, fresh_symbols)
            )
            self.broker.set_metadata(
                state_key,
                json.dumps(
                    {
                        "iso_week": week_key,
                        "rebalance_date": date_str,
                        "pending_rotation_fill": has_obsolete,
                        "universe_source": cur_u_src,
                        "symbols": fresh_symbols,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
        return fresh_symbols, bool(fresh_symbols)

    def _main_board_scan_inputs(self):
        main_universe = tuple(
            item
            for item in self.scanner.last_universe
            if is_main_board_symbol(str(getattr(item, "symbol", "")))
        )
        if not main_universe:
            # Small dummy providers in tests and diagnostics may not expose a
            # symbol attribute. Falling back preserves their compatibility.
            return self.scanner.last_universe, self.scanner.last_fetches
        main_symbols = {item.symbol for item in main_universe}
        return main_universe, {
            symbol: fetched
            for symbol, fetched in self.scanner.last_fetches.items()
            if symbol in main_symbols
        }

    def _bootstrap_portfolio_router_history(self) -> bool:
        """Rebuild live confirmation counters from recent closed trading dates.

        A newly installed router must not label the current date as day 1 merely
        because its database has no prior counter.  The full-market scan already
        holds aligned daily histories, so replaying the recent dates produces the
        same 1/3, 2/3 or completed state that a continuously running process would
        have reached.  The live source has no daily capitalisation series, so
        current capitalisation is scaled by each replay date's price ratio.
        """

        bars = tuple(
            sorted(
                (bar for bar in self._a500_bars if bar.closed),
                key=lambda bar: bar.time,
            )
        )
        if (
            len(bars) < 250
            or not self.scanner.last_universe
            or not self.scanner.last_fetches
        ):
            return False
        start_index = max(249, len(bars) - ROUTER_HISTORY_REPLAY_DAYS)
        rebuilt = StrictSingleCashGateRouter(
            {"history_state_version": ROUTER_HISTORY_STATE_VERSION}
        )
        evaluated = 0
        latest_result: dict[str, Any] | None = None
        for index in range(start_index, len(bars)):
            replay_bars = bars[: index + 1]
            replay_date = replay_bars[-1].time.date()
            main_universe, main_fetches = self._main_board_scan_inputs()
            cross = compute_cross_section_metrics(
                main_universe,
                main_fetches,
                as_of=replay_date,
            )
            if not cross.available:
                continue
            slow_state = A500SlowRegime(
                replay_bars,
                self.config.market_regime,
            ).state()
            latest_result = rebuilt.evaluate(
                replay_bars,
                slow_state,
                cross,
            )
            evaluated += 1
        if evaluated == 0 or latest_result is None:
            return False
        self._portfolio_router = rebuilt
        self._portfolio_route = latest_result
        return True

    def _portfolio_level_result(
        self,
        result: MarketScanResult,
        strategy: str,
        *,
        override_symbols: list[str] | None = None,
    ) -> MarketScanResult:
        if override_symbols is not None:
            selected = list(override_symbols)
        else:
            u_sel, f_sel = (
                self._main_board_scan_inputs()
                if self.active_strategy == STRICT_SINGLE_CASH_GATE
                else (self.scanner.last_universe, self.scanner.last_fetches)
            )
            try:
                selected = select_portfolio_symbols(
                    strategy, u_sel, f_sel, index_bars=getattr(self, "_a500_bars", ())
                )
            except TypeError:
                selected = select_portfolio_symbols(strategy, u_sel, f_sel)
        snapshot_map = {item.symbol: item for item in self.scanner.last_universe}
        opportunities: list[RankedOpportunity] = []
        for rank, symbol in enumerate(selected, 1):
            fetched = self.scanner.last_fetches.get(symbol)
            snapshot = snapshot_map.get(symbol)
            if (fetched is None or snapshot is None
                    or sum(bar.closed for bar in fetched.bars) < self.config.rules.min_bars):
                continue
            base = self.analysis_service.analyze_fetch(fetched, use_confirmation=False)
            entry = float(fetched.bars[-1].close)
            atr14 = max(float(base.features.atr14), entry * 0.01)
            # Both portfolio sleeves exit by portfolio rules (small: weekly pool;
            # crowding: close-based 8% trail / top-50 liquidity / signal collapse,
            # see PaperBroker.queue_crowding_exits).  The very remote technical
            # stop is only a broker-schema sentinel, never an intraday stop.
            stop = entry * 0.01
            candidate = StrategyCandidate(
                strategy=strategy,
                action="buy",
                score=max(75, 101 - rank),
                title=("抱团龙头周频组合" if strategy == CROWDING else "小市值周频反转组合"),
                reasons=(
                    "组合级环境信号已确认",
                    (
                        "成交额前100中20日动量前8"
                        if strategy == CROWDING
                        else "流通市值2%–12%（剔底2%壳股）中5日跌幅最大的15只，最多持8仓"
                    ),
                ),
                risks=("严格路由变化会在下一可交易日退出",),
                watch_for=("只按周频目标池换仓，不追临时盘中排名",),
                plan=TradePlan(
                    # Frozen source backtests buy at the next session's open
                    # (`_tradable_open(side="buy")`, skipped at limit-up).  F_D
                    # upgrades small_cap_reversal to an intraday anti-knife
                    # reclaim trigger (`>= -1%`, gap-up cap `+5%`).
                    order_type="stop" if strategy == SMALL_REVERSAL else "market",
                    direction="long",
                    entry=entry,
                    stop=stop,
                    target1=entry * 10,
                    target2=entry * 20,
                    risk=entry - stop,
                    reward_r1=9 * entry / (entry - stop),
                    reward_r2=19 * entry / (entry - stop),
                    invalidation="离开周频目标池或严格路由切换",
                ),
                raw_score=max(75, 101 - rank),
                strict_score=max(75, 101 - rank),
            )
            analyzed = replace(
                base,
                candidates=(candidate,),
                primary=candidate,
                opportunity=True,
                explanation=("该信号来自组合级横截面排序，不是单票形态打分。",),
            )
            opportunities.append(
                RankedOpportunity(_fresh_snapshot_from_fetch(snapshot, fetched), analyzed)
            )
        return replace(
            result,
            opportunities=tuple(opportunities),
            preliminary_candidates=len(selected),
            confirmed=len(opportunities),
        )

    def _crowding_entry_result(
        self,
        result: MarketScanResult,
        locked: list[str],
        *,
        ready: bool,
    ) -> MarketScanResult:
        """Buy only weekly-list leaders that fit the frozen 8-position cap."""
        if not ready or not locked:
            return replace(result, opportunities=(), confirmed=0)
        occupied = self.broker.strategy_position_symbols(CROWDING)
        free_slots = max(0, CROWDING_MAX_POSITIONS - len(occupied))
        candidates = [symbol for symbol in locked if symbol not in occupied][:free_slots]
        if not candidates:
            return replace(result, opportunities=(), confirmed=0)
        return self._portfolio_level_result(
            result, CROWDING, override_symbols=candidates
        )

    def _has_pending_bear_slow_exits(self) -> bool:
        """Return whether any slow_bull position still has an unexecuted SELL order."""
        return self.broker.has_pending_bear_slow_exit()

    def _mark_bear_pending_slow_replenish(self) -> None:
        """Record a deferred slow-bull refill for the session after the exits fill."""
        key = "bear_slow_rebal_state"
        saved = _json_object(self.broker.get_metadata(key)) or {}
        if not saved or saved.get("pending_slow_replenish"):
            return
        saved["pending_slow_replenish"] = True
        self.broker.set_metadata(
            key, json.dumps(saved, ensure_ascii=False, sort_keys=True)
        )

    def _resolve_bear_rebalance_state(
        self,
        as_of: date,
        *,
        in_bear_window: bool,
        advance_counter: bool = True,
    ) -> tuple[bool, bool]:
        """Track bi-weekly 10-session slow-bull rebalance idempotently per trading date."""
        key = "bear_slow_rebal_state"
        saved = _json_object(self.broker.get_metadata(key)) or {}
        iso_date = as_of.isoformat()
        if not in_bear_window:
            if advance_counter:
                self.broker.set_metadata(
                    key,
                    json.dumps(
                        {
                            "last_eval_date": iso_date,
                            "last_rebal_date": None,
                            "last_replenish_date": None,
                            "pending_slow_replenish": False,
                            "sessions_since_rebal": 999,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
            return False, False

        last_eval = saved.get("last_eval_date")
        last_rebal = saved.get("last_rebal_date")
        last_replenish = saved.get("last_replenish_date")
        pending_slow_replenish = bool(saved.get("pending_slow_replenish", False))
        sessions = int(saved.get("sessions_since_rebal", 999))
        rebal_period = max(1, int(self._bear_sleeve_config.slow_rebalance_sessions))
        if not advance_counter:
            preview_sessions = (
                min(999, sessions + 1)
                if (last_eval is None or iso_date > str(last_eval)) and last_eval != iso_date
                else sessions
            )
            preview_due = (last_rebal == iso_date) or (preview_sessions >= rebal_period)
            slow_open = self.broker.bear_sleeve_open_counts()["slow_bull"]
            # S08: If `iso_date` was ALREADY committed as a rebalance date (`last_rebal == iso_date`),
            # preserve `rebalance_due=True` during paused/preview rescans so existing rebalance exits
            # (#341) are NEVER wiped; on a brand-new uncommitted day with auto OFF, keep
            # `rebalance_due=False` so preview does not trigger/burn a new rebalance!
            return bool(last_rebal == iso_date), bool(
                preview_due
                or slow_open == 0
                or pending_slow_replenish
                or last_replenish == iso_date
            )

        if last_eval != iso_date:
            if last_eval is None or iso_date > str(last_eval):
                sessions = min(999, sessions + 1)

        rebalance_due = (last_rebal == iso_date) or (sessions >= rebal_period)
        if rebalance_due and last_rebal != iso_date:
            sessions = 0
            last_rebal = iso_date

        replenish_today = False
        if (
            pending_slow_replenish
            and last_rebal is not None
            and iso_date > str(last_rebal)
        ):
            replenish_today = True
            pending_slow_replenish = self._has_pending_bear_slow_exits()
            last_replenish = iso_date
        elif last_replenish == iso_date:
            replenish_today = True

        slow_open = self.broker.bear_sleeve_open_counts()["slow_bull"]
        allow_slow_entry = bool(rebalance_due or slow_open == 0 or replenish_today)
        self.broker.set_metadata(
            key,
            json.dumps(
                {
                    "last_eval_date": iso_date,
                    "last_rebal_date": last_rebal,
                    "last_replenish_date": last_replenish,
                    "pending_slow_replenish": pending_slow_replenish,
                    "sessions_since_rebal": sessions,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
        )
        return rebalance_due, allow_slow_entry

    def _bear_cash_sleeve_result(
        self,
        result: MarketScanResult,
        *,
        allow_slow_entry: bool,
    ) -> tuple[MarketScanResult, BearSleeveDecision]:
        """Evaluate Scheme 3 v2 (dual_cppi_v2) on mainboard universe and build ranked opportunities."""
        main_universe, main_fetches = self._main_board_scan_inputs()
        as_of = result.bar_time.date() if result.bar_time else None
        decision = evaluate_bear_cash_sleeve(
            main_universe,
            main_fetches,
            self._a500_bars,
            as_of=as_of,
            account_drawdown_pct=self.broker.current_drawdown_pct(
                window_sessions=self._bear_sleeve_config.cppi_peak_window_sessions,
                through_date=as_of,
            ),
            config=self._bear_sleeve_config,
        )
        decision_dict = decision.to_dict()
        decision_dict["allow_slow_entry"] = bool(allow_slow_entry)
        self._bear_sleeve_decision = decision_dict
        self.broker.set_metadata(
            "bear_cash_sleeve_last_decision",
            json.dumps(decision_dict, ensure_ascii=False, sort_keys=True),
        )

        snapshot_map = {item.symbol: item for item in main_universe}
        ordered_candidates = []
        if allow_slow_entry:
            ordered_candidates.extend(decision.slow_bull_candidates)
        ordered_candidates.extend(decision.capitulation_candidates)

        opportunities: list[RankedOpportunity] = []
        seen_symbols: set[str] = set()
        for rank, cand in enumerate(ordered_candidates, 1):
            if cand.symbol in seen_symbols:
                continue
            fetched = main_fetches.get(cand.symbol)
            snapshot = snapshot_map.get(cand.symbol)
            if (fetched is None or snapshot is None
                    or sum(bar.closed for bar in fetched.bars) < self.config.rules.min_bars):
                continue
            seen_symbols.add(cand.symbol)
            base = self.analysis_service.analyze_fetch(fetched, use_confirmation=False)
            entry = float(cand.close)
            stop = float(cand.stop_price)
            risk = max(0.01, entry - stop)
            is_cap = cand.sleeve == "capitulation"
            title = "熊市冰点超跌3日" if is_cap else "熊市慢牛低波"
            invalidation = (
                "成交价-6%硬止损 / 满3个交易日次日开盘平仓 / 总策略切回主策略"
                if is_cap
                else "成交价-6%硬止损 / +8%成本保本 / +12%启动回撤5%止盈 / 跌破MA20 / 双周调仓离池"
            )
            open_lo_txt = f"{self._bear_sleeve_config.cap_open_min_pct * 100:+.0f}%"
            open_hi_txt = f"{self._bear_sleeve_config.cap_open_max_pct * 100:+.0f}%"
            watch_note = (
                f"09:35–10:30 站稳均价且不超+4%触发；开盘超出[{open_lo_txt},{open_hi_txt}]或涨停附近自动放弃"
                if is_cap
                else "次日开盘按市价执行；开盘涨幅达到+9.5%自动放弃"
            )
            score_val = max(75, min(100, 101 - rank))
            candidate = StrategyCandidate(
                strategy=BEAR_CASH_SLEEVE,
                action="buy",
                score=score_val,
                title=title,
                reasons=cand.reasons,
                risks=(
                    f"熊市总仓位上限{decision.effective_total_cap_pct * 100:.0f}%，"
                    f"目标单票仓位{cand.target_weight * 100:.1f}%",
                    "总策略切回进攻策略时次日开盘立即清仓交接",
                ),
                watch_for=(watch_note,),
                plan=TradePlan(
                    order_type="market",
                    direction="long",
                    entry=entry,
                    stop=stop,
                    target1=0.0,
                    target2=0.0,
                    risk=risk,
                    reward_r1=0.0,
                    reward_r2=0.0,
                    invalidation=invalidation,
                ),
                raw_score=score_val,
                strict_score=score_val,
            )
            analyzed = replace(
                base,
                candidates=(candidate,),
                primary=candidate,
                opportunity=True,
                explanation=(
                    f"熊市空窗双引擎（{decision.profile}）：{decision.reason}",
                ),
            )
            opportunities.append(
                RankedOpportunity(_fresh_snapshot_from_fetch(snapshot, fetched), analyzed)
            )

        total_cands = len(decision.slow_bull_candidates) + len(
            decision.capitulation_candidates
        )
        return (
            replace(
                result,
                opportunities=tuple(opportunities),
                preliminary_candidates=total_cands,
                confirmed=len(opportunities),
            ),
            decision,
        )

    def _enrich_bear_opportunities(
        self, opportunities: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Attach CPPI cap, sub-sleeve and inverse-vol target weights onto bear opportunities."""
        decision = dict(self._bear_sleeve_decision or {})
        eff_cap = float(
            decision.get("effective_total_cap_pct")
            or self._bear_sleeve_config.total_bear_cap_pct
        )
        cand_map: dict[tuple[str, str], dict[str, Any]] = {}
        for item in decision.get("slow_bull_candidates") or []:
            if isinstance(item, dict) and item.get("symbol"):
                cand_map[(str(item["symbol"]), "slow_bull")] = item
        for item in decision.get("capitulation_candidates") or []:
            if isinstance(item, dict) and item.get("symbol"):
                cand_map[(str(item["symbol"]), "capitulation")] = item

        enriched_list: list[dict[str, Any]] = []
        for opportunity in opportunities:
            analysis = opportunity.get("analysis") or {}
            primary = analysis.get("primary") or {}
            if str(primary.get("strategy") or "") != BEAR_CASH_SLEEVE:
                continue
            symbol = str(analysis.get("symbol") or "")
            if not is_main_board_symbol(symbol):
                continue
            title = str(primary.get("title") or "")
            inferred_sleeve = "capitulation" if "冰点" in title else "slow_bull"
            meta = (
                cand_map.get((symbol, inferred_sleeve))
                or cand_map.get((symbol, "slow_bull"))
                or cand_map.get((symbol, "capitulation"))
                or {}
            )
            sub_sleeve = str(meta.get("sleeve") or inferred_sleeve)
            default_w = (
                self._bear_sleeve_config.cap_max_single_pct
                if sub_sleeve == "capitulation"
                else self._bear_sleeve_config.slow_max_single_pct
            )
            target_w = float(meta.get("target_weight") or default_w)
            sub_budget_ratio = float(
                decision.get(
                    "cap_budget_ratio" if sub_sleeve == "capitulation" else "slow_budget_ratio"
                )
                or (
                    self._bear_sleeve_config.cap_budget_pct
                    if sub_sleeve == "capitulation"
                    else self._bear_sleeve_config.slow_budget_pct
                )
            )
            enriched = dict(opportunity)
            enriched["_position_scale"] = 1.0
            enriched["_target_allocation_pct"] = target_w
            enriched["_bear_sub_sleeve"] = sub_sleeve
            enriched["_bear_total_cap_pct"] = eff_cap
            enriched["_bear_sub_budget_ratio"] = sub_budget_ratio
            enriched["_market_regime_reason"] = str(
                decision.get("reason") or "熊市空窗双引擎放行"
            )
            enriched_list.append(enriched)
        return enriched_list

    def _dragon_ultrashort_result(
        self,
        result: MarketScanResult,
    ) -> tuple[MarketScanResult, DragonDecision]:
        """Evaluate Popularity Dragon Ultra-Short (H2) on mainboard universe."""
        main_universe, main_fetches = self._main_board_scan_inputs()
        as_of = result.bar_time.date() if result.bar_time else None
        decision = evaluate_dragon_ultrashort(
            main_universe,
            main_fetches,
            as_of=as_of,
            index_bars=getattr(self, "_a500_bars", ()),
            config=self._dragon_config,
        )
        decision_dict = decision.to_dict()
        self._dragon_decision = decision_dict
        self.broker.set_metadata(
            "dragon_ultrashort_last_decision",
            json.dumps(decision_dict, ensure_ascii=False, sort_keys=True),
        )

        snapshot_map = {item.symbol: item for item in main_universe}
        ordered_candidates = [
            *decision.ice_candidates,
            *decision.first_yin_candidates,
        ]
        opportunities: list[RankedOpportunity] = []
        seen_symbols: set[str] = set()
        for rank, cand in enumerate(ordered_candidates, 1):
            if cand.symbol in seen_symbols:
                continue
            fetched = main_fetches.get(cand.symbol)
            snapshot = snapshot_map.get(cand.symbol)
            if (fetched is None or snapshot is None
                    or sum(bar.closed for bar in fetched.bars) < self.config.rules.min_bars):
                continue
            seen_symbols.add(cand.symbol)
            base = self.analysis_service.analyze_fetch(fetched, use_confirmation=False)
            entry = float(cand.close)
            stop = float(cand.stop_price)
            target1 = float(cand.target1_price)
            risk = max(0.01, entry - stop)
            is_ice = cand.sub_engine == "ice_turn_dragon"
            title = "冰点转温人气龙头" if is_ice else "人气龙头首阴弱转强"
            band_txt = (
                f"[{cand.open_min_pct * 100:+.1f}%,{cand.open_max_pct * 100:+.1f}%]"
            )
            score_val = max(75, min(100, 101 - rank))
            candidate = StrategyCandidate(
                strategy=DRAGON_ULTRASHORT,
                action="buy",
                score=score_val,
                title=title,
                reasons=cand.reasons,
                risks=(
                    "趋势或小市值模式下热盘龙头共享20%基础上限，A500低于MA20时降至10%（最多2只），熊市热盘最高45%（最多3只），情绪一般时自动减半轻仓试错",
                    "次日开盘/盘中超出有效区间，或早盘热门股普遍走弱时自动撤单",
                ),
                watch_for=(f"仅在{band_txt}区间内成交；封死涨停继续拿，上午深炸或15分钟未回封、下午炸板立刻卖",),
                plan=TradePlan(
                    order_type="market",
                    direction="long",
                    entry=entry,
                    stop=stop,
                    target1=target1,
                    target2=0.0,
                    risk=risk,
                    reward_r1=round((target1 - entry) / risk, 2) if target1 > entry else 0.0,
                    reward_r2=0.0,
                    invalidation="-7%硬止损 / 不设固定8%抢跑 / 封板续持 / 早午盘炸板与满3天时间点退出",
                ),
                raw_score=score_val,
                strict_score=score_val,
            )
            analyzed = replace(
                base,
                candidates=(candidate,),
                primary=candidate,
                opportunity=True,
                explanation=(f"人气龙头超短（{decision.profile}）：{decision.reason}",),
            )
            opportunities.append(
                RankedOpportunity(_fresh_snapshot_from_fetch(snapshot, fetched), analyzed)
            )

        total_cands = len(decision.ice_candidates) + len(decision.first_yin_candidates)
        return (
            replace(
                result,
                opportunities=tuple(opportunities),
                preliminary_candidates=total_cands,
                confirmed=len(opportunities),
            ),
            decision,
        )

    def _enrich_dragon_opportunities(
        self,
        opportunities: list[dict[str, Any]],
        *,
        shared_bear_cppi_cap: float | None = None,
        global_parallel: bool = False,
        vol_scale: float = 1.0,
    ) -> list[dict[str, Any]]:
        decision = self._dragon_decision or {}
        cand_map: dict[str, dict[str, Any]] = {}
        for item in decision.get("first_yin_candidates") or ():
            cand_map[str(item.get("symbol") or "")] = dict(item)
        for item in decision.get("ice_candidates") or ():
            cand_map[str(item.get("symbol") or "")] = dict(item)
        cppi_ratio = (
            max(0.0, min(1.0, float(shared_bear_cppi_cap) / 0.85))
            if shared_bear_cppi_cap is not None
            else 1.0
        )
        eff_vol_scale = max(0.05, min(1.0, float(vol_scale)))
        enriched_list: list[dict[str, Any]] = []
        for opportunity in opportunities:
            analysis = opportunity.get("analysis") or {}
            primary = analysis.get("primary") or {}
            if str(primary.get("strategy") or "") != DRAGON_ULTRASHORT:
                continue
            sym = str(analysis.get("symbol") or "")
            meta = cand_map.get(sym) or {}
            sub_engine = str(meta.get("sub_engine") or "first_yin_w2s")
            dragon_max_pos: int | None = None
            if global_parallel:
                dragon_cap = round(
                    float(self._dragon_config.global_dragon_cap) * eff_vol_scale, 4
                )
                target_w = round(
                    min(
                        dragon_cap,
                        float(self._dragon_config.bear_heat_slot_weight) * eff_vol_scale,
                    ),
                    4,
                )
                dragon_max_pos = int(self._dragon_config.global_dragon_max_positions)
            elif shared_bear_cppi_cap is not None:
                target_w = round(
                    float(self._dragon_config.bear_heat_slot_weight) * cppi_ratio, 4
                )
                dragon_cap = round(
                    float(self._dragon_config.bear_heat_dragon_cap) * cppi_ratio, 4
                )
                dragon_max_pos = int(self._dragon_config.bear_heat_max_positions)
            else:
                target_w = float(
                    meta.get("target_weight") or self._dragon_config.full_pos_weight
                )
                dragon_cap = None
                dragon_max_pos = int(self._dragon_config.max_positions)
            enriched = dict(opportunity)
            enriched["_position_scale"] = 1.0
            enriched["_target_allocation_pct"] = target_w
            enriched["_dragon_sub_engine"] = sub_engine
            if dragon_max_pos is not None:
                enriched["_dragon_max_positions"] = dragon_max_pos
            if dragon_cap is not None:
                enriched["_dragon_cap_pct"] = dragon_cap
                if shared_bear_cppi_cap is not None:
                    enriched["_dragon_shared_bear_cap_pct"] = round(
                        float(shared_bear_cppi_cap), 4
                    )
                elif global_parallel:
                    # D2 live parity: cap combined automatic core + parallel dragon exposure at 98% * pvol_scale.
                    enriched["_dragon_shared_bear_cap_pct"] = round(
                        0.98 * eff_vol_scale, 4
                    )
            enriched["_market_regime_reason"] = str(
                decision.get("reason") or "人气龙头超短策略候选"
            )
            enriched_list.append(enriched)
        return enriched_list

    def _rebuild_execution_strategy(self, target: str) -> None:
        previous_provider = self.analysis_service.provider
        previous_universe = self.scanner.universe_provider
        cached_universe = self.scanner.last_universe
        cached_fetches = dict(self.scanner.last_fetches)
        config_key = (
            target
            if target in ROUTED_STRATEGIES or target in {BEAR_CASH_SLEEVE, DRAGON_ULTRASHORT}
            else TREND
        )
        # The portfolio-level strategies create their own ranked candidates;
        # the trend engine is retained only to compute shared technical features.
        engine_key = config_key if config_key in STRATEGY_SPECS else TREND
        self.config = strategy_config(self.base_config, engine_key)
        self.analysis_service = AnalysisService(self.config, provider=previous_provider)
        self.scanner = MarketWideScanner(
            self.config,
            self.analysis_service,
            universe_provider=previous_universe,
        )
        self.scanner.last_universe = cached_universe
        self.scanner.last_fetches = cached_fetches
        self.execution_strategy = target
        self._strategy_or_reset_gen = int(getattr(self, "_strategy_or_reset_gen", 0)) + 1

    def _set_status(self, stage: str, message: str) -> None:
        with self._status_lock:
            self._scan_status.update(stage=stage, message=message)

    @staticmethod
    def _scheduler_sleep_seconds(now: datetime) -> float:
        now_cn = _to_cn_naive_dt(now)
        if open_sentiment_window_open(now_cn):
            return 1.0
        if now_cn.weekday() < 5:
            for hh, mm in ((9, 26), (13, 0)):
                boundary = now_cn.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if now_cn < boundary:
                    return max(0.2, min(10.0, (boundary - now_cn).total_seconds()))
        return 10.0

    def _scheduler_loop(self) -> None:
        # Each task is single-flight. Slow daily K-lines never sit in front
        # of live quote matching, and one failed check cannot end the others.
        # During continuous trading hours, poll live quotes every 10s so exact
        # intraday windows (09:30/09:35/10:00/11:30/13:00/14:00/14:45 & board
        # breaks) execute crisply with minimal API load (1 batched request).
        init_now = _dash_cn_now()
        prev_in_session = open_sentiment_window_open(init_now)
        prev_matching_open = order_matching_session_open(init_now)
        while True:
            sleep_s = self._scheduler_sleep_seconds(_dash_cn_now())
            if self._shutdown.wait(sleep_s):
                break
            # Re-evaluate session state AFTER waking so 09:26/09:30/13:00 boundary
            # transitions immediately drop any leftover 30s off-session cooldown
            # (while keeping single-flight mutex and error backoff intact).
            now_sched = _dash_cn_now()
            in_session = open_sentiment_window_open(now_sched)
            matching_open = order_matching_session_open(now_sched)
            if (in_session and not prev_in_session) or (matching_open and not prev_matching_open):
                self._background_checks.reset_normal_due("实时行情与挂单")
            prev_in_session = in_session
            prev_matching_open = matching_open
            self._background_checks.launch(
                "实时行情与挂单",
                self._realtime_tick,
                interval=10. if in_session else 30.,
            )
            self._background_checks.launch("市场状态", self._checked_market_regime, interval=900.)
            # R29-B4: Decouple account/CA/unlocked-exit/housekeeping maintenance from A500/scan backoff!
            self._background_checks.launch("账户与权息维护", self._account_maintenance_tick, interval=30.)
            if getattr(self, "_prior_close_report", None):
                self._background_checks.launch("上日收盘复核", self._check_prior_close_report, interval=60.)
            self._background_checks.launch(
                "日K检查",
                lambda: self._market_check_tick(run_maintenance=False),
                interval=30.,
            )
            self._background_checks.launch(
                "尾盘保护",
                self._trailing_check_tick,
                interval=15.,
                max_backoff_seconds=30.,
                retry_deadline_clocks=((14, 56, 30), (14, 56, 45), (14, 56, 55)),
            )

    def _trailing_check_tick(self):
        now = _dash_cn_now()
        settings = self.config.paper_trading
        if not settings.ma_trailing_enabled or not is_cn_trading_day(now.date()):
            return False
        checkpoint = datetime.strptime(settings.ma_trailing_checkpoint, "%H:%M").time()
        if not (checkpoint <= now.time() < datetime.strptime("15:00", "%H:%M").time()):
            return False
        res = self._maybe_process_ma_trailing(now, live_clock=True)
        # R29-B2: If a late 14:45 retry (e.g. 14:56:55) just queued an MA_CHECKPOINT MARKET SELL,
        # immediately wake `_realtime_tick` so it executes BEFORE the 14:57:00 closing call auction!
        if isinstance(res, list) and any(
            isinstance(item, Mapping) and str(item.get("status") or "") == "queued"
            for item in res
        ):
            self._background_checks.reset_normal_due("实时行情与挂单")
        return res

    def _apply_post_close_cash_sweep(
        self,
        closed_date: date,
        *,
        now: datetime | None = None,
        pre_open_catchup: bool = False,
    ) -> dict[str, Any]:
        """Accrue Scheme C idle-cash 511880 yield once per closed trading date."""

        if not self.broker.get_settings().get("idle_cash_sweep_enabled"):
            return {"applied": False, "reason": "disabled"}
        symbol = str(self.base_config.paper_trading.idle_cash_sweep_symbol or "511880")
        bars = ()
        fetched = None
        try:
            fetched = self.analysis_service.provider.fetch(
                symbol, "1d", bars=10, adjust="none", closed_only=True
            )
            bars = tuple(fetched.bars or ())
        except Exception:
            fetched = None
            bars = ()
        def _is_real_sweep_feed(res_obj: Any) -> bool:
            if res_obj is None:
                return False
            src_s = str(getattr(res_obj, "source", "") or "").strip().lower()
            return bool(src_s) and src_s not in ("test", "mock", "fake", "fixture")

        rate_info = compute_cash_sweep_daily_rate(
            bars,
            as_of=closed_date,
            symbol=symbol,
            friction_bps_ann=float(self.base_config.paper_trading.idle_cash_sweep_friction_bps),
            fallback_ann_pct=float(self.base_config.paper_trading.idle_cash_sweep_fallback_ann_pct),
            require_positive_volume=_is_real_sweep_feed(fetched),
        )
        # D11 + N43: If primary `511880` feed lacked the exact previous trading day (or returned
        # corrupt/zero-vol placeholder bars) and fell back to fixed estimate, query the independent
        # backup provider before accepting `fallback_fixed`!
        if str(rate_info.get("source") or "") != "511880_real":
            prov = getattr(self.analysis_service, "provider", None)
            if prov is not None:
                inv_fn = getattr(prov, "invalidate", None)
                if callable(inv_fn):
                    try:
                        inv_fn(symbol, adjust="none")
                    except Exception:
                        pass
                prim_src = str(getattr(fetched, "source", "") or "").lower()
                alt_fn = (
                    getattr(prov, "_daily", None)
                    if "eastmoney" in prim_src
                    else getattr(prov, "_east", None)
                )
                if callable(alt_fn):
                    try:
                        qual_s = qualified_symbol(symbol)
                        alt_res = alt_fn(qual_s, "1d", 10, "none", True)
                        if alt_res is not None and getattr(alt_res, "bars", None):
                            validate_bars(list(alt_res.bars))
                            alt_rate = compute_cash_sweep_daily_rate(
                                tuple(alt_res.bars),
                                as_of=closed_date,
                                symbol=symbol,
                                friction_bps_ann=float(self.base_config.paper_trading.idle_cash_sweep_friction_bps),
                                fallback_ann_pct=float(self.base_config.paper_trading.idle_cash_sweep_fallback_ann_pct),
                                require_positive_volume=_is_real_sweep_feed(alt_res),
                            )
                            if str(alt_rate.get("source") or "") == "511880_real":
                                rate_info = alt_rate
                    except Exception:
                        pass
        # R32-A3: Serialize pre-open catch-up cash sweep under `_live_audit_lock` and re-check
        # `< 09:26` + `not has_pre_open_snapshot(today)` AFTER slow `511880` HTTP completes so it
        # can NEVER race with `09:26:00` `ensure_pre_open_snapshot` and create an unrecorded cash delta!
        # Serialize only the commit with close corrections and report stamping.
        audit_lock_sw = getattr(self, "_live_audit_lock", None)
        with (audit_lock_sw if audit_lock_sw is not None else nullcontext()):
            if pre_open_catchup:
                now_sw_chk = _to_cn_naive_dt(now or replay_time.get() or _dash_cn_now())
                today_sw_iso = now_sw_chk.date().isoformat()
                audit_sw = getattr(self, "_live_audit", None)
                if is_cn_trading_day(now_sw_chk.date()):
                    if (
                        order_matching_session_open(now_sw_chk)
                        or (now_sw_chk.hour, now_sw_chk.minute) >= (9, 26)
                        or (
                            audit_sw is not None
                            and (audit_sw.day_dir(today_sw_iso) / "pre_open_db.sqlite").exists()
                        )
                    ):
                        return {"applied": False, "reason": "pre_open_audit_started"}
            elif now is not None:
                # A slow daily-bar fetch may finish after another close or sweep.
                # Respect explicit historical clocks and never move across a date boundary.
                commit_time = _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
                requested = _to_cn_naive_dt(now)
                if requested.date() == closed_date == commit_time.date() and requested.hour >= 15:
                    now = max(requested, commit_time)
            return self.broker.apply_idle_cash_sweep(
                closed_date,
                daily_net_rate=float(rate_info["net_daily_rate"]),
                source=str(rate_info["source"]),
                symbol=symbol,
                annualized_pct=float(rate_info["annualized_pct"]),
                now=now,
            )

    def _run_bear_defensive_etf_rebalance(
        self,
        closed_date: date,
        *,
        in_bear_window: bool,
        should_queue: bool,
        require_live_auto: bool = False,
        expected_gen: int | None = None,
        is_prev_day_retry: bool = False,
        expected_retry: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate and optionally queue F5 Bear-Window T+0 Treasury+Gold Inv-Vol ETF rebalance."""
        gen_start = (
            int(expected_gen)
            if expected_gen is not None
            else int(getattr(self, "_strategy_or_reset_gen", 0))
        )
        closed_iso = closed_date.isoformat()

        # Capture before fetching either ETF. Metadata is checked again by the broker
        # in the transaction which replaces the orders, including same-day rescans.
        retry_state = None
        if is_prev_day_retry and hasattr(self.broker, "get_metadata"):
            retry_key = f"bear_defensive_etf_plan_retry:{closed_iso}"
            retry_state = {key: self.broker.get_metadata(key) for key in (
                retry_key, "strict_router_state", "published_scan_batch", "last_committed_scan_batch",
            )}
            if expected_retry is not None:
                retry_state[retry_key] = expected_retry

        def _retry_current() -> bool:
            if retry_state is None:
                return True
            if expected_retry is not None:
                mode = self.active_strategy
                if mode == STRICT_SINGLE_CASH_GATE:
                    mode = _effective_execution_strategy(self._portfolio_route)
                    # _update_portfolio_route commits SQLite before updating the
                    # status view. A retry may have started in that brief gap.
                    saved = retry_state.get("strict_router_state")
                    if saved:
                        route = (_json_object(saved) or {}).get("last_result")
                        if not isinstance(route, dict) or _effective_execution_strategy(route) != BEAR_CASH_SLEEVE:
                            return False
                if mode != BEAR_CASH_SLEEVE:
                    return False
                published = retry_state.get("published_scan_batch")
                if published and published != retry_state.get("last_committed_scan_batch"):
                    return False
            return all(self.broker.get_metadata(k) == v for k, v in retry_state.items())

        def _is_stale_f5_as_of(now_cn_chk: datetime | None = None) -> bool:
            """Post-R24 #8: Reject stale previous-day F5 retries that cross 15:00 post-close
            or trail an already-committed newer trading day's scan/F5 plan.
            """
            chk_cn = _to_cn_naive_dt(now_cn_chk or replay_time.get() or _dash_cn_now())
            if is_prev_day_retry:
                if (
                    is_cn_trading_day(chk_cn.date())
                    and chk_cn.date() > closed_date
                    and (chk_cn.hour, chk_cn.minute) >= (15, 0)
                ):
                    return True
                try:
                    next_td_c = next_cn_trading_day(closed_date)
                    if chk_cn.date() > next_td_c:
                        return True
                except Exception:
                    pass
            if hasattr(self.broker, "get_metadata"):
                c_as = str(self.broker.get_metadata("bear_defensive_etf_committed_as_of") or "").strip()[:10]
                if c_as:
                    try:
                        if date.fromisoformat(c_as) > closed_date:
                            return True
                    except ValueError:
                        pass
                raw_lasb = str(self.broker.get_metadata("last_auto_scan_bar") or "").strip()
                if raw_lasb:
                    lasb_dt = _parse_cn_naive_dt(raw_lasb)
                    lasb_d: date | None = lasb_dt.date() if lasb_dt is not None else None
                    if lasb_d is None and len(raw_lasb) == 10:
                        try:
                            lasb_d = date.fromisoformat(raw_lasb)
                        except ValueError:
                            lasb_d = None
                    is_daily_closed = bool(
                        lasb_d is not None
                        and (
                            len(raw_lasb) == 10
                            or (
                                lasb_dt is not None
                                and (
                                    (lasb_dt.hour, lasb_dt.minute) >= (15, 0)
                                    or (lasb_dt.hour, lasb_dt.minute, lasb_dt.second) == (0, 0, 0)
                                )
                            )
                        )
                    )
                    if is_daily_closed and lasb_d is not None and lasb_d > closed_date:
                        return True
            if hasattr(self.broker, "dashboard_state"):
                for o_chk in (self.broker.dashboard_state().get("orders") or ()):
                    if (
                        str(o_chk.get("strategy") or "") == BEAR_CASH_SLEEVE
                        and str(o_chk.get("bear_sub_sleeve") or "") == DEFENSIVE_ETF_SUB_SLEEVE
                        and str(o_chk.get("source") or "").upper() == "AUTO_SIGNAL"
                        and str(o_chk.get("status") or "").upper() in ("NEW", "PENDING")
                    ):
                        sig_d_str = str(o_chk.get("signal_bar_time") or "").strip()[:10]
                        if sig_d_str:
                            try:
                                if date.fromisoformat(sig_d_str) > closed_date:
                                    return True
                            except ValueError:
                                pass
            return False
        bear_cfg = self._bear_sleeve_config
        etf_cfg = BearDefensiveEtfConfig(
            enabled=bool(bear_cfg.enable_defensive_etf),
            symbols=tuple(bear_cfg.defensive_etf_symbols),
            deploy_frac=float(bear_cfg.defensive_etf_deploy_frac),
            rebal_band_pct=float(bear_cfg.defensive_etf_rebal_band_pct),
            init_min_pct=float(bear_cfg.defensive_etf_init_min_pct),
            leg_band_pct=float(bear_cfg.defensive_etf_leg_band_pct),
            vol_window=int(bear_cfg.defensive_etf_vol_window),
            etf_slippage_bps=float(self.base_config.paper_trading.etf_slippage_bps),
            etf_commission_rate=float(self.base_config.paper_trading.etf_commission_rate),
        )
        if not etf_cfg.enabled:
            plan = {
                "enabled": False,
                "as_of": closed_date.isoformat(),
                "in_bear_window": bool(in_bear_window),
                "triggered": False,
                "orders": [],
                "reason": f"当前熊市预设 {bear_cfg.profile} 未启用 F5 防守ETF",
            }
            self._defensive_etf_plan = plan
            return plan
        bars_by_sym: dict[str, tuple[Any, ...]] = {}
        failed_symbols: list[str] = []
        fetch_bars = max(90, int(etf_cfg.vol_window) + 30)
        min_etf_bars = max(
            int(etf_cfg.vol_window) + 1,
            int(etf_cfg.momentum_ma_window) if etf_cfg.momentum_tilt_enabled else 0,
        )
        prov = getattr(self.analysis_service, "provider", None)
        watched = etf_cfg.symbols if in_bear_window else self.broker.defensive_etf_positions().keys()
        exp_etf_win = self._expected_closed_trading_window(
            closed_date, min_etf_bars, include_end=True
        )
        for sym in watched:
            bars_tuple: tuple[Any, ...] = ()
            fetched = None
            try:
                fetched = self.analysis_service.provider.fetch(
                    sym, "1d", bars=fetch_bars, adjust="none", closed_only=True
                )
                bars_tuple = tuple(
                    b for b in (fetched.bars or ()) if b.closed and b.time.date() <= closed_date
                )
            except Exception:
                fetched = None
                bars_tuple = ()

            def _is_real_etf_feed(res_obj: Any) -> bool:
                src_s = str(getattr(res_obj, "source", "") or "").lower()
                return any(k in src_s for k in ("tencent", "eastmoney", "sina"))

            def _etf_bar_valid_for_f5(bt: tuple[Any, ...], res_obj: Any = None) -> bool:
                if not bt or bt[-1].time.date() != closed_date:
                    return False
                # B02: Validate EVERY bar inside the F5 rolling window — reject duplicate dates,
                # weekend bars (on real feeds), zero-volume+positive-amount placeholders, and
                # real-feed interior zero-volume/zero-amount rows!
                is_real = _is_real_etf_feed(res_obj)
                seen_dates: set[date] = set()
                for b_item in bt:
                    bd = b_item.time.date()
                    if bd in seen_dates:
                        return False
                    seen_dates.add(bd)
                tail_chk = bt[-min_etf_bars:] if len(bt) >= min_etf_bars else bt
                for b_item in tail_chk:
                    bd = b_item.time.date()
                    if is_real and bd.weekday() >= 5:
                        return False
                    bv = float(getattr(b_item, "volume", 0.0) or 0.0)
                    ba = float(getattr(b_item, "amount", 0.0) or 0.0)
                    if bv <= 0.0 and ba > 0.0:
                        return False
                    if is_real and (bv <= 0.0 or ba <= 0.0):
                        return False
                return True

            def _etf_has_gap(bt: tuple[Any, ...], res_obj: Any = None) -> bool:
                if not _etf_bar_valid_for_f5(bt, res_obj) or len(bt) < min_etf_bars:
                    return True
                all_dates = {b.time.date() for b in bt}
                if exp_etf_win:
                    return any(d not in all_dates for d in exp_etf_win)
                tail_dates = [b.time.date() for b in bt[-min_etf_bars:]]
                return self._has_interior_weekday_gap(tail_dates)

            active_res = fetched
            need_etf_backup = _etf_has_gap(bars_tuple, active_res)
            if need_etf_backup and prov is not None:
                inv_fn = getattr(prov, "invalidate", None)
                if callable(inv_fn):
                    try:
                        inv_fn(sym, adjust="none")
                    except Exception:
                        pass
                prim_src = str(getattr(fetched, "source", "") or "").lower()
                alt_fn = (
                    getattr(prov, "_daily", None)
                    if "eastmoney" in prim_src
                    else getattr(prov, "_east", None)
                )
                if callable(alt_fn):
                    try:
                        qual_sym = qualified_symbol(sym)
                        alt_res = alt_fn(qual_sym, "1d", fetch_bars, "none", True)
                        if alt_res is not None and getattr(alt_res, "bars", None):
                            validate_bars(list(alt_res.bars))
                            alt_tuple = tuple(
                                b for b in alt_res.bars if b.closed and b.time.date() <= closed_date
                            )
                            alt_ok = _etf_bar_valid_for_f5(alt_tuple, alt_res)
                            prim_ok = _etf_bar_valid_for_f5(bars_tuple, active_res)
                            alt_gap = _etf_has_gap(alt_tuple, alt_res)
                            prim_gap = _etf_has_gap(bars_tuple, active_res)
                            if alt_ok and (
                                not prim_ok
                                or (prim_gap and not alt_gap)
                                or (
                                    prim_gap
                                    and alt_gap
                                    and len(alt_tuple) >= min_etf_bars
                                    and len(bars_tuple) >= min_etf_bars
                                    and alt_tuple[-min_etf_bars].time.date() > bars_tuple[-min_etf_bars].time.date()
                                )
                            ):
                                bars_tuple = alt_tuple
                                active_res = alt_res
                    except Exception:
                        pass
            if _etf_has_gap(bars_tuple, active_res):
                failed_symbols.append(sym)
            bars_by_sym[sym] = bars_tuple

        ref_amounts: dict[str, float] = {}
        for sym, rows in bars_by_sym.items():
            if not rows or rows[-1].time.date() != closed_date:
                continue
            lv = float(getattr(rows[-1], "volume", 0.0) or 0.0)
            la = float(getattr(rows[-1], "amount", 0.0) or 0.0)
            if lv <= 0.0 and la > 0.0:
                continue
            if la > 0.0:
                ref_amounts[sym] = la
        if not _retry_current():
            return {"aborted_due_to_concurrent_change": True, "orders": [], "queued_order_count": 0}
        if ref_amounts:
            audit_lock_ref = getattr(self, "_live_audit_lock", None)
            with (audit_lock_ref if audit_lock_ref is not None else nullcontext()):
                with _pinned_audit_clock() as (now_ref, now_ref_cn):
                    if not _is_stale_f5_as_of(now_ref_cn):
                        pre_ref = (
                            self._capture_live_audit_pre_external(now_ref_cn.date().isoformat())
                            if now_ref_cn.hour < 15
                            else None
                        )
                        self.broker.set_defensive_etf_reference(closed_date, ref_amounts)
                        if now_ref_cn.hour < 15:
                            self._record_live_audit_external_action(
                                "set_defensive_etf_reference",
                                {
                                    "as_of": closed_date.isoformat(),
                                    "amounts": dict(ref_amounts),
                                },
                                occurred_at=now_ref,
                                pre_state=pre_ref,
                            )
        if not in_bear_window:
            plan = {
                "enabled": True,
                "as_of": closed_date.isoformat(),
                "in_bear_window": False,
                "triggered": False,
                "orders": [],
                "reason": "当前非熊市防守窗口，暂停防守ETF配置（既有ETF持仓由路由切出单自动清仓）",
            }
            sync_lock = getattr(self, "_auto_sync_lock", None)
            with (sync_lock if sync_lock is not None else nullcontext()):
                if int(getattr(self, "_strategy_or_reset_gen", 0)) != gen_start:
                    plan["aborted_due_to_concurrent_change"] = True
                else:
                    cancel_etf_reason = "已离开熊市防守窗口，自动撤销未成交防守ETF调仓单"
                    audit_lock_etf = getattr(self, "_live_audit_lock", None)
                    with (audit_lock_etf if audit_lock_etf is not None else nullcontext()):
                        with _pinned_audit_clock() as (now_etf_c, now_etf_c_cn):
                            if _is_stale_f5_as_of(now_etf_c_cn):
                                if hasattr(self.broker, "delete_metadata"):
                                    self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
                                plan["aborted_due_to_stale_as_of"] = True
                            else:
                                pre_etf_c = (
                                    self._capture_live_audit_pre_external(
                                        now_etf_c_cn.date().isoformat()
                                    )
                                    if now_etf_c_cn.hour < 15
                                    else None
                                )
                                cancelled_etf_c = self.broker.cancel_defensive_etf_pending_orders(
                                    cancel_etf_reason
                                )
                                if now_etf_c_cn.hour < 15 and cancelled_etf_c > 0:
                                    self._record_live_audit_external_action(
                                        "cancel_defensive_etf_pending_orders",
                                        {
                                            "reason": cancel_etf_reason,
                                            "cancelled_count": int(cancelled_etf_c),
                                        },
                                        occurred_at=now_etf_c,
                                        pre_state=pre_etf_c,
                                    )
                                self._defensive_etf_plan = plan
                                self.broker.set_metadata(
                                    "bear_defensive_etf_last_plan",
                                    json.dumps(plan, ensure_ascii=False, sort_keys=True),
                                )
                                if hasattr(self.broker, "delete_metadata"):
                                    self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_date.isoformat()}")
            return plan

        # Fail-Closed on partial ETF data outage: NEVER misclassify a fetch-failed ETF as
        # "stray" (which would liquidate it and concentrate 100% into the surviving ETF) and
        # NEVER cancel existing valid orders on transient morning fetch failures!
        if failed_symbols:
            plan = {
                "enabled": True,
                "as_of": closed_date.isoformat(),
                "in_bear_window": True,
                "triggered": False,
                "failed_symbols": failed_symbols,
                "orders": [],
                "queued_order_count": 0,
                "reason": (
                    f"防守ETF数据缺失({','.join(failed_symbols)})，按安全原则保持现有仓位与挂单不变"
                ),
            }
            if _is_stale_f5_as_of():
                if hasattr(self.broker, "delete_metadata"):
                    self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
                plan["aborted_due_to_stale_as_of"] = True
            elif int(getattr(self, "_strategy_or_reset_gen", 0)) == gen_start:
                self._defensive_etf_plan = plan
                self.broker.set_metadata(
                    "bear_defensive_etf_last_plan",
                    json.dumps(plan, ensure_ascii=False, sort_keys=True),
                )
                if should_queue and hasattr(self.broker, "set_metadata"):
                    self.broker.set_metadata(
                        f"bear_defensive_etf_plan_retry:{closed_date.isoformat()}",
                        json.dumps(
                            {"failed_symbols": failed_symbols, "require_live_auto": bool(require_live_auto)},
                            ensure_ascii=False,
                        ),
                    )
            else:
                plan["aborted_due_to_concurrent_change"] = True
            return plan

        weights_info = compute_defensive_etf_weights(
            bars_by_sym, as_of=closed_date, config=etf_cfg
        )
        missing_w = [s for s in etf_cfg.symbols if s not in (weights_info.get("weights") or {})]
        if missing_w:
            plan = {
                "enabled": True,
                "as_of": closed_date.isoformat(),
                "in_bear_window": True,
                "triggered": False,
                "failed_symbols": missing_w,
                "weights": dict(weights_info.get("weights") or {}),
                "orders": [],
                "queued_order_count": 0,
                "reason": (
                    f"防守ETF有效波动样本不足({','.join(missing_w)})，按安全原则暂不调仓"
                ),
            }
            if _is_stale_f5_as_of():
                if hasattr(self.broker, "delete_metadata"):
                    self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
                plan["aborted_due_to_stale_as_of"] = True
            elif int(getattr(self, "_strategy_or_reset_gen", 0)) == gen_start:
                self._defensive_etf_plan = plan
                self.broker.set_metadata(
                    "bear_defensive_etf_last_plan",
                    json.dumps(plan, ensure_ascii=False, sort_keys=True),
                )
                if should_queue and hasattr(self.broker, "set_metadata"):
                    self.broker.set_metadata(
                        f"bear_defensive_etf_plan_retry:{closed_date.isoformat()}",
                        json.dumps(
                            {"failed_symbols": missing_w, "require_live_auto": bool(require_live_auto)},
                            ensure_ascii=False,
                        ),
                    )
            else:
                plan["aborted_due_to_concurrent_change"] = True
            return plan
        f5_actually_committed = False
        retry_consumed = False
        if should_queue and hasattr(self.broker, "commit_defensive_etf_rebalance_atomic"):
            # N25: Read live cash/equity/positions/pending stock notional, compute F5 rebalance plan,
            # cancel superseded ETF orders, and queue new ETF orders INSIDE ONE single broker lock +
            # SQLite transaction so concurrent realtime fills of #343 can NEVER cause duplicate buys/sells!
            sync_lock = getattr(self, "_auto_sync_lock", None)
            audit_lock_f5 = getattr(self, "_live_audit_lock", None)
            with (sync_lock if sync_lock is not None else nullcontext()):
                with (audit_lock_f5 if audit_lock_f5 is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_f5, now_f5_cn):
                        if not _retry_current():
                            return {"aborted_due_to_concurrent_change": True, "orders": [], "queued_order_count": 0}
                        if _is_stale_f5_as_of(now_f5_cn):
                            if hasattr(self.broker, "delete_metadata"):
                                self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
                            return {
                                "in_bear_window": True,
                                "triggered": False,
                                "orders": [],
                                "queued_order_count": 0,
                                "aborted_due_to_stale_as_of": True,
                            }
                        pre_audit_f5 = (
                            self._capture_live_audit_pre_external(now_f5_cn.date().isoformat())
                            if now_f5_cn.hour < 15
                            else None
                        )

                        def _build_f5_plan(live_state: Mapping[str, Any]) -> dict[str, Any]:
                            live_acct = live_state.get("account") or {}
                            live_etf_pos: dict[str, dict[str, Any]] = {}
                            for p in live_state.get("positions") or ():
                                if (
                                    str(p.get("strategy") or "") == BEAR_CASH_SLEEVE
                                    and str(p.get("bear_sub_sleeve") or "") == "defensive_etf"
                                    and int(p.get("quantity") or 0) > 0
                                ):
                                    p_qty = int(p.get("quantity") or 0)
                                    p_px = float(p.get("last_price") or p.get("avg_cost") or 0.0)
                                    live_etf_pos[str(p["symbol"])] = {
                                        "symbol": str(p["symbol"]),
                                        "name": str(p.get("name") or p["symbol"]),
                                        "quantity": p_qty,
                                        "avg_cost": float(p.get("avg_cost") or 0.0),
                                        "last_price": p_px,
                                        "market_value": round(p_qty * p_px, 2),
                                        "opened_at": p.get("opened_at"),
                                    }
                            live_pending_stock = 0.0
                            for o in live_state.get("orders") or ():
                                if (
                                    str(o.get("side") or "").upper() == "BUY"
                                    and str(o.get("status") or "").upper() in ("NEW", "PENDING")
                                    and str(o.get("bear_sub_sleeve") or "") != "defensive_etf"
                                    and str(o.get("strategy") or "") != DRAGON_ULTRASHORT
                                ):
                                    live_pending_stock += float(o.get("requested_price") or 0.0) * int(
                                        o.get("quantity") or 0
                                    )
                            built = plan_defensive_etf_rebalance(
                                weights_info,
                                equity=float(live_acct.get("equity") or 0.0),
                                free_cash=float(live_acct.get("cash") or 0.0),
                                pending_stock_buy_notional=live_pending_stock,
                                current_positions=live_etf_pos,
                                config=etf_cfg,
                            )
                            built["in_bear_window"] = True
                            return built

                        commit = self.broker.commit_defensive_etf_rebalance_atomic
                        extra = {}
                        if _supports_kwarg(commit, "reject_after_close_for_prev_day"):
                            extra["reject_after_close_for_prev_day"] = bool(is_prev_day_retry)
                        if retry_state is not None and _supports_kwarg(commit, "expected_retry_state"):
                            extra["expected_retry_state"] = retry_state
                        res_atomic = commit(
                            _build_f5_plan,
                            as_of=closed_date,
                            expected_strategy_gen=gen_start,
                            strategy_gen_getter=lambda: int(getattr(self, "_strategy_or_reset_gen", 0)),
                            require_auto_enabled=bool(require_live_auto),
                            **extra,
                        )
                        reason_a = str((res_atomic or {}).get("reason") or "")
                        if reason_a in ("strategy_gen_changed", "stale_retry"):
                            return {
                                "in_bear_window": True,
                                "triggered": False,
                                "orders": [],
                                "queued_order_count": 0,
                                "aborted_due_to_concurrent_change": True,
                            }
                        if reason_a == "stale_as_of":
                            if hasattr(self.broker, "delete_metadata"):
                                self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
                            return {
                                "in_bear_window": True,
                                "triggered": False,
                                "orders": [],
                                "queued_order_count": 0,
                                "aborted_due_to_stale_as_of": True,
                            }
                        if res_atomic.get("plan") is not None:
                            plan = dict(res_atomic["plan"])
                        else:
                            # Auto disabled inside lock: compute display-only plan without queuing orders.
                            acct_ro = self.broker.dashboard_state()["account"]
                            plan = plan_defensive_etf_rebalance(
                                weights_info,
                                equity=float(acct_ro.get("equity") or 0.0),
                                free_cash=float(acct_ro.get("cash") or 0.0),
                                pending_stock_buy_notional=self.broker.pending_stock_buy_notional(),
                                current_positions=self.broker.defensive_etf_positions(),
                                config=etf_cfg,
                            )
                        plan["in_bear_window"] = True
                        queued = list(res_atomic.get("orders") or [])
                        cancelled_f5 = int(res_atomic.get("cancelled_count") or 0)
                        plan["queued_order_count"] = len(queued)
                        plan["cancelled_order_count"] = cancelled_f5
                        f5_actually_committed = bool(res_atomic.get("committed"))
                        retry_consumed = bool(res_atomic.get("retry_consumed"))
                        if f5_actually_committed and (queued or cancelled_f5 > 0) and now_f5_cn.hour < 15:
                            self._record_live_audit_external_action(
                                "queue_defensive_etf_rebalance",
                                {"plan": plan, "as_of": closed_date.isoformat()},
                                occurred_at=now_f5,
                                pre_state=pre_audit_f5,
                            )
        else:
            account = self.broker.dashboard_state()["account"]
            current_etfs = self.broker.defensive_etf_positions()
            pending_stock_need = self.broker.pending_stock_buy_notional()
            plan = plan_defensive_etf_rebalance(
                weights_info,
                equity=float(account.get("equity") or 0.0),
                free_cash=float(account.get("cash") or 0.0),
                pending_stock_buy_notional=pending_stock_need,
                current_positions=current_etfs,
                config=etf_cfg,
            )
            plan["in_bear_window"] = True
            if should_queue:
                sync_lock = getattr(self, "_auto_sync_lock", None)
                with (sync_lock if sync_lock is not None else nullcontext()):
                    gen_unchanged = int(getattr(self, "_strategy_or_reset_gen", 0)) == gen_start
                    if not gen_unchanged:
                        plan["queued_order_count"] = 0
                        plan["aborted_due_to_concurrent_change"] = True
                        return plan
                    st_fb = self.broker.dashboard_state()
                    can_queue = (
                        True
                        if not require_live_auto
                        else bool(st_fb["account"]["auto_enabled"])
                    )
                    if can_queue:
                        had_prev_f5 = any(
                            str(o.get("strategy") or "") == BEAR_CASH_SLEEVE
                            and str(o.get("bear_sub_sleeve") or "") == DEFENSIVE_ETF_SUB_SLEEVE
                            and str(o.get("source") or "").upper() == "AUTO_SIGNAL"
                            and str(o.get("status") or "").upper() in ("NEW", "PENDING")
                            for o in (st_fb.get("orders") or [])
                        )
                        audit_lock_f5_fb = getattr(self, "_live_audit_lock", None)
                        with (audit_lock_f5_fb if audit_lock_f5_fb is not None else nullcontext()):
                            with _pinned_audit_clock() as (now_f5_fb, now_f5_fb_cn):
                                if _is_stale_f5_as_of(now_f5_fb_cn):
                                    if hasattr(self.broker, "delete_metadata"):
                                        self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
                                    plan["queued_order_count"] = 0
                                    plan["aborted_due_to_stale_as_of"] = True
                                    return plan
                                pre_audit_f5_fb = (
                                    self._capture_live_audit_pre_external(now_f5_fb_cn.date().isoformat())
                                    if now_f5_fb_cn.hour < 15
                                    else None
                                )
                                queued = self.broker.queue_defensive_etf_rebalance(plan, as_of=closed_date)
                                plan["queued_order_count"] = len(queued)
                                f5_actually_committed = True
                                if (queued or had_prev_f5) and now_f5_fb_cn.hour < 15:
                                    self._record_live_audit_external_action(
                                        "queue_defensive_etf_rebalance",
                                        {"plan": plan, "as_of": closed_date.isoformat()},
                                        occurred_at=now_f5_fb,
                                        pre_state=pre_audit_f5_fb,
                                    )
                    else:
                        plan["queued_order_count"] = 0
            else:
                plan["queued_order_count"] = 0
        if f5_actually_committed:
            if int(getattr(self, "_strategy_or_reset_gen", 0)) == gen_start:
                self._defensive_etf_plan = plan
                self.broker.set_metadata(
                    "bear_defensive_etf_last_plan",
                    json.dumps(plan, ensure_ascii=False, sort_keys=True),
                )
                # Older brokers need explicit cleanup. Never remove a newer
                # ticket created after the atomic order commit.
                if not retry_consumed and hasattr(self.broker, "delete_metadata"):
                    self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_date.isoformat()}")
        elif _is_stale_f5_as_of():
            if hasattr(self.broker, "delete_metadata"):
                self.broker.delete_metadata(f"bear_defensive_etf_plan_retry:{closed_iso}")
            plan["aborted_due_to_stale_as_of"] = True
        elif int(getattr(self, "_strategy_or_reset_gen", 0)) == gen_start:
            self._defensive_etf_plan = plan
            self.broker.set_metadata(
                "bear_defensive_etf_last_plan",
                json.dumps(plan, ensure_ascii=False, sort_keys=True),
            )
        return plan

    def _refresh_defensive_etf_reference_only(self, closed_date: date) -> dict[str, Any]:
        """Pure, side-effect-free refresh of `f5_reference` daily turnover for defensive ETFs.

        Never cancels or queues orders, never overwrites `_defensive_etf_plan`, and merges
        newly fetched symbols into existing same-date entries so partial 1-of-2 failures retry cleanly.
        """
        etf_syms = tuple(self._bear_sleeve_config.defensive_etf_symbols)
        target_iso = closed_date.isoformat()
        existing_amounts: dict[str, float] = {}
        raw_ref = self.broker.get_metadata("f5_reference")
        if raw_ref:
            try:
                parsed = json.loads(raw_ref)
                if str(parsed.get("date") or "") == target_iso and isinstance(parsed.get("amounts"), dict):
                    for k, v in parsed["amounts"].items():
                        fv = float(v or 0.0)
                        if math.isfinite(fv) and fv > 0.0:
                            existing_amounts[str(k)] = fv
            except Exception:
                existing_amounts = {}
        needed = [s for s in etf_syms if s not in existing_amounts]
        if not needed:
            return {"date": target_iso, "amounts": existing_amounts, "missing_symbols": []}
        prov = getattr(self.analysis_service, "provider", None)
        merged = dict(existing_amounts)
        missing: list[str] = []
        for sym in needed:
            bt: tuple[Any, ...] = ()
            res_obj = None
            try:
                res_obj = self.analysis_service.provider.fetch(
                    sym, "1d", bars=10, adjust="none", closed_only=True
                )
                bt = tuple(b for b in (res_obj.bars or ()) if b.closed and b.time.date() <= closed_date)
            except Exception:
                res_obj = None
                bt = ()

            def _ref_bar_ok(rows: tuple[Any, ...], res_item: Any) -> bool:
                if not rows or rows[-1].time.date() != closed_date:
                    return False
                lv = float(getattr(rows[-1], "volume", 0.0) or 0.0)
                la = float(getattr(rows[-1], "amount", 0.0) or 0.0)
                if lv <= 0.0 and la > 0.0:
                    return False
                src_s = str(getattr(res_item, "source", "") or "").lower()
                if any(k in src_s for k in ("tencent", "eastmoney", "sina")) and (lv <= 0.0 or la <= 0.0):
                    return False
                return la > 0.0

            if not _ref_bar_ok(bt, res_obj) and prov is not None:
                inv_fn = getattr(prov, "invalidate", None)
                if callable(inv_fn):
                    try:
                        inv_fn(sym, adjust="none")
                    except Exception:
                        pass
                prim_src = str(getattr(res_obj, "source", "") or "").lower()
                alt_fn = (
                    getattr(prov, "_daily", None)
                    if "eastmoney" in prim_src
                    else getattr(prov, "_east", None)
                )
                if callable(alt_fn):
                    try:
                        qual_sym = qualified_symbol(sym)
                        alt_res = alt_fn(qual_sym, "1d", 10, "none", True)
                        if alt_res is not None and getattr(alt_res, "bars", None):
                            validate_bars(list(alt_res.bars))
                            alt_bt = tuple(
                                b for b in alt_res.bars if b.closed and b.time.date() <= closed_date
                            )
                            if _ref_bar_ok(alt_bt, alt_res):
                                bt = alt_bt
                                res_obj = alt_res
                    except Exception:
                        pass
            if _ref_bar_ok(bt, res_obj):
                merged[sym] = float(bt[-1].amount)
            else:
                missing.append(sym)
        if merged:
            had_new_ref = merged != existing_amounts
            audit_lock_ref = getattr(self, "_live_audit_lock", None)
            with (audit_lock_ref if audit_lock_ref is not None else nullcontext()):
                with _pinned_audit_clock() as (now_ref, now_ref_cn):
                    pre_ref = (
                        self._capture_live_audit_pre_external(now_ref_cn.date().isoformat())
                        if (now_ref_cn.hour < 15 and had_new_ref)
                        else None
                    )
                    self.broker.set_defensive_etf_reference(closed_date, merged)
                    if now_ref_cn.hour < 15 and had_new_ref:
                        self._record_live_audit_external_action(
                            "set_defensive_etf_reference",
                            {
                                "as_of": closed_date.isoformat(),
                                "amounts": dict(merged),
                            },
                            occurred_at=now_ref,
                            pre_state=pre_ref,
                        )
        return {"date": target_iso, "amounts": merged, "missing_symbols": missing}

    def _apply_f8_scale_with_optional_audit(
        self,
        *,
        trading_date: date,
        snapshot: dict[str, Any] | None,
        snapshot_builder: Callable[[datetime, datetime], dict[str, Any]] | None = None,
        watchlist: Mapping[str, Any] | None,
        config: Any,
        ref_now: datetime,
        live_clock: bool,
        persist_snapshot: bool,
        record_external_audit: bool,
        after_persist_cb: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """R13-C3: Apply F8 snapshot/scale inside `_live_audit_lock` + pinned clock.

        When `record_external_audit=True` (standalone outside `_realtime_tick`) and `<15:00` CN,
        atomically records `"apply_open_sentiment_scale"` whenever `open_sentiment_brake_last`
        is updated or pending orders are scaled/cancelled/modified.
        """
        audit_lock = getattr(self, "_live_audit_lock", None)
        with (audit_lock if audit_lock is not None else nullcontext()):
            if record_external_audit:
                if live_clock:
                    clock_ctx = _pinned_audit_clock()
                else:
                    @contextmanager
                    def _explicit_pin() -> Iterator[tuple[datetime, datetime]]:
                        existing_rt = replay_time.get()
                        tok = replay_time.set(ref_now) if existing_rt is None else None
                        try:
                            yield ref_now, _to_cn_naive_dt(ref_now)
                        finally:
                            if tok is not None:
                                replay_time.reset(tok)

                    clock_ctx = _explicit_pin()
            else:
                @contextmanager
                def _unpinned_clock() -> Iterator[tuple[datetime, datetime]]:
                    ev = _dash_cn_now() if live_clock else ref_now
                    yield ev, _to_cn_naive_dt(ev)

                clock_ctx = _unpinned_clock()

            with clock_ctx as (eval_now, eval_now_cn):
                if live_clock and _crossed_postclose_cn(eval_now, trading_date):
                    return False, None
                eff_snap = (
                    snapshot_builder(eval_now, eval_now_cn)
                    if snapshot_builder is not None
                    else snapshot
                )
                if not isinstance(eff_snap, dict):
                    return True, None
                # R29-A3: Re-verify live `open_sentiment_top7_watchlist` inside `_live_audit_lock`
                # before persisting or auditing so a stale-watchlist F8 fetch NEVER overwrites a
                # newer scan's watchlist state or appends stale entries to `ticks.jsonl`!
                if persist_snapshot and hasattr(self.broker, "get_metadata"):
                    live_wl_chk = _json_object(
                        self.broker.get_metadata("open_sentiment_top7_watchlist")
                    )
                    has_live_wl_chk = isinstance(live_wl_chk, Mapping) and bool(live_wl_chk.get("items"))
                    live_wl_fp_chk = watchlist_fingerprint(live_wl_chk) if has_live_wl_chk else ""
                    live_wl_as_chk = str(live_wl_chk.get("as_of") or "")[:10] if has_live_wl_chk else ""
                    snap_t7_chk = eff_snap.get("top7") or {}
                    snap_fp_chk = str(
                        eff_snap.get("watchlist_fingerprint")
                        or (snap_t7_chk.get("watchlist_fingerprint") if isinstance(snap_t7_chk, Mapping) else "")
                        or ""
                    )
                    snap_as_chk = str(
                        eff_snap.get("watchlist_as_of")
                        or (snap_t7_chk.get("watchlist_as_of") if isinstance(snap_t7_chk, Mapping) else "")
                        or ""
                    )[:10]
                    if (
                        (live_wl_fp_chk and snap_fp_chk != live_wl_fp_chk)
                        or (live_wl_as_chk and snap_as_chk != live_wl_as_chk)
                        or (not live_wl_fp_chk and bool(snap_fp_chk))
                    ):
                        return False, None
                should_audit = bool(record_external_audit and eval_now_cn.hour < 15)
                pre_audit = (
                    self._capture_live_audit_pre_external(eval_now_cn.date().isoformat())
                    if should_audit
                    else None
                )
                rt_f8_log = _RT_F8_MUTATIONS.get()
                need_order_diff = bool(
                    (should_audit or (rt_f8_log is not None and eval_now_cn.hour < 15))
                    and not persist_snapshot
                )
                before_orders_fp: tuple[Any, ...] = ()
                if need_order_diff and hasattr(self.broker, "dashboard_state"):
                    try:
                        st_b = self.broker.dashboard_state()
                        before_orders_fp = tuple(
                            (
                                int(o.get("id") or 0),
                                str(o.get("status") or ""),
                                int(o.get("quantity") or 0),
                                str(o.get("open_sentiment_as_of") or ""),
                                round(float(o.get("open_sentiment_scale") or 0.0), 6),
                                str(o.get("message") or ""),
                            )
                            for o in (st_b.get("orders") or ())
                            if isinstance(o, Mapping)
                        )
                    except Exception:
                        before_orders_fp = ()
                tx_f8 = (
                    self.broker.atomic_transaction()
                    if (persist_snapshot or should_audit) and hasattr(self.broker, "atomic_transaction")
                    else nullcontext()
                )
                msgs: list[Any] = []
                with tx_f8:
                    if persist_snapshot:
                        if hasattr(self.broker, "set_metadata"):
                            self.broker.set_metadata(
                                "open_sentiment_brake_last",
                                json.dumps(eff_snap, ensure_ascii=False),
                            )
                    if hasattr(self.broker, "apply_open_sentiment_scale"):
                        msgs = list(
                            self.broker.apply_open_sentiment_scale(
                                trading_date, eff_snap, config=config, now_time=eval_now
                            )
                            or ()
                        )
                if persist_snapshot:
                    self._open_sentiment_snapshot = eff_snap
                    if callable(after_persist_cb):
                        after_persist_cb(eff_snap)
                if should_audit or (rt_f8_log is not None and eval_now_cn.hour < 15):
                    orders_mutated = bool(msgs)
                    if need_order_diff and not orders_mutated and hasattr(self.broker, "dashboard_state"):
                        try:
                            st_a = self.broker.dashboard_state()
                            after_orders_fp = tuple(
                                (
                                    int(o.get("id") or 0),
                                    str(o.get("status") or ""),
                                    int(o.get("quantity") or 0),
                                    str(o.get("open_sentiment_as_of") or ""),
                                    round(float(o.get("open_sentiment_scale") or 0.0), 6),
                                    str(o.get("message") or ""),
                                )
                                for o in (st_a.get("orders") or ())
                                if isinstance(o, Mapping)
                            )
                            orders_mutated = after_orders_fp != before_orders_fp
                        except Exception:
                            orders_mutated = False
                    if persist_snapshot or orders_mutated:
                        wl_rec = (
                            dict(watchlist)
                            if isinstance(watchlist, Mapping) and watchlist
                            else (
                                _json_object(
                                    self.broker.get_metadata("open_sentiment_top7_watchlist")
                                )
                                if hasattr(self.broker, "get_metadata")
                                else None
                            )
                        )
                        f8_act_payload: dict[str, Any] = {
                            "f8_snapshot": dict(eff_snap),
                            "trading_date": trading_date.isoformat(),
                            "now_time": eval_now.isoformat(timespec="seconds"),
                        }
                        if isinstance(wl_rec, Mapping) and wl_rec:
                            f8_act_payload["f8_watchlist"] = dict(wl_rec)
                        if should_audit:
                            self._record_live_audit_external_action(
                                "apply_open_sentiment_scale",
                                f8_act_payload,
                                occurred_at=eval_now,
                                pre_state=pre_audit,
                            )
                        elif rt_f8_log is not None:
                            # R32-A4: Capture exact `(payload, eval_now)` for `_realtime_tick`
                            # exception-path flush (zero dup on healthy ticks, exact clock & unchanged-timeout coverage on error!).
                            rt_f8_log.append(
                                {
                                    "payload": f8_act_payload,
                                    "occurred_at": eval_now,
                                }
                            )
                return True, eff_snap

    def _ensure_open_sentiment_brake(
        self,
        now: datetime,
        *,
        live_clock: bool = False,
        record_external_audit: bool = False,
    ) -> dict[str, Any] | None:
        """Evaluate F8 (Principle 5 Top-7 + Principle 1 open breadth) once per session >= 09:26.

        Between 09:26 and 09:29:59 (after 09:25 call auction finalizes official opening prices),
        we first require timestamp-verified Top-7 quotes (`q_date == today`) to prove today is
        a live trading day before fetching full mainboard breadth, and cross-check date-less
        feeds (Sina) against Top-7 so stale yesterday rows can never pass. Order matching itself
        still strictly waits for `order_matching_session_open` (>= 09:30:00).
        """
        cfg = self._open_sentiment_config
        now = _to_cn_naive_dt(now)
        if not cfg.enabled or not open_sentiment_window_open(now):
            return None
        pre_continuous = not order_matching_session_open(now)
        today = now.date()
        day_iso = today.isoformat()
        # R29-A3 + R29-B1 + R29-B6:
        # 1) Never hold `_open_sentiment_lock` across slow multi-page HTTP I/O (`fetch_many` /
        #    `fetch_mainboard_open_breadth`) so concurrent resets/syncs never stall.
        # 2) Never overwrite `open_sentiment_brake_last.evaluated_at` on unchanged incomplete
        #    retries (which otherwise starves 09:35 degraded buys via `pre_decision`).
        # 3) Always pass explicit `evaluated_at=(_ev_cn if live_clock else now)` so `15:00`
        #    clock skew cannot happen inside `combine_open_sentiment_snapshot`.
        with self._open_sentiment_lock:
            cached = dict(self._open_sentiment_snapshot)
            watchlist = _json_object(
                self.broker.get_metadata("open_sentiment_top7_watchlist")
            )
            has_wl_items = isinstance(watchlist, Mapping) and bool(watchlist.get("items"))
            wl_as_of = str(watchlist.get("as_of") or "")[:10] if has_wl_items else ""
            wl_fp = watchlist_fingerprint(watchlist) if has_wl_items else ""
            cached_top7 = cached.get("top7") or {}
            cached_wl_as_of = str(
                cached.get("watchlist_as_of") or cached_top7.get("watchlist_as_of") or ""
            )[:10]
            cached_wl_fp = str(
                cached.get("watchlist_fingerprint")
                or cached_top7.get("watchlist_fingerprint")
                or ""
            )
            watchlist_changed = bool(
                (
                    watchlist
                    and watchlist.get("items")
                    and (
                        (wl_as_of and cached_wl_as_of != wl_as_of)
                        or (wl_fp and cached_wl_fp != wl_fp)
                    )
                )
                or (
                    (not watchlist or not watchlist.get("items"))
                    and bool(
                        cached_wl_as_of
                        or cached_wl_fp
                        or cached.get("complete")
                        or (cached_top7 and cached_top7.get("available"))
                    )
                )
            )
            if watchlist_changed or (
                cached.get("trading_date") == day_iso
                and not is_valid_f8_timestamp(cached.get("evaluated_at"))
            ):
                cached = {}
                self._open_sentiment_retry_at = 0.0
                self._open_sentiment_retry_pre_continuous = False
            if (
                cached.get("trading_date") == day_iso
                and cached.get("complete")
                and is_valid_f8_timestamp(cached.get("evaluated_at"))
            ):
                self._apply_f8_scale_with_optional_audit(
                    trading_date=today,
                    snapshot=cached,
                    watchlist=watchlist,
                    config=cfg,
                    ref_now=now,
                    live_clock=live_clock,
                    persist_snapshot=False,
                    record_external_audit=record_external_audit,
                )
                return cached
            if time.monotonic() < self._open_sentiment_retry_at and (
                pre_continuous or not self._open_sentiment_retry_pre_continuous
            ):
                if cached.get("trading_date") == day_iso:
                    self._apply_f8_scale_with_optional_audit(
                        trading_date=today,
                        snapshot=cached,
                        watchlist=watchlist,
                        config=cfg,
                        ref_now=now,
                        live_clock=live_clock,
                        persist_snapshot=False,
                        record_external_audit=record_external_audit,
                    )
                    return cached
                if not pre_continuous:
                    ok_p, pending_snap = self._apply_f8_scale_with_optional_audit(
                        trading_date=today,
                        snapshot=None,
                        snapshot_builder=lambda _ev, _ev_cn: combine_open_sentiment_snapshot(
                            trading_date=today,
                            top7_result=None,
                            breadth_result=None,
                            config=cfg,
                            evaluated_at=(_ev_cn if live_clock else now),
                            watchlist_as_of=wl_as_of or None,
                            watchlist_fingerprint=wl_fp or None,
                        ),
                        watchlist=watchlist,
                        config=cfg,
                        ref_now=now,
                        live_clock=live_clock,
                        persist_snapshot=True,
                        record_external_audit=record_external_audit,
                    )
                    if not ok_p:
                        return cached or None
                    return pending_snap
                return cached or None

            if getattr(self, "_open_sentiment_fetching", False):
                return cached or None
            self._open_sentiment_fetching = True
            f8_gen_start = int(getattr(self, "_strategy_or_reset_gen", 0))
            top7_result = (
                dict(cached.get("top7") or {})
                if cached.get("trading_date") == day_iso
                and (cached.get("top7") or {}).get("available")
                else None
            )
            breadth_result = (
                dict(cached.get("breadth") or {})
                if cached.get("trading_date") == day_iso
                and (cached.get("breadth") or {}).get("available")
                else None
            )
            cached_b_info = getattr(self, "_cached_breadth_rows", None)
            t7_ready_key = (
                f"open_sentiment_top7_ready:{day_iso}:{wl_fp}"
                if wl_fp
                else f"open_sentiment_top7_ready:{day_iso}"
            )
            t7_first_ready_iso = (
                str(self.broker.get_metadata(t7_ready_key) or "").strip()
                if hasattr(self.broker, "get_metadata")
                else ""
            )

        # Perform slow HTTP fetches OUTSIDE `_open_sentiment_lock`!
        new_cached_breadth_rows: tuple[Any, ...] | None = None
        new_t7_first_ready_iso = ""
        try:
            if top7_result is None and watchlist and watchlist.get("items"):
                watch_codes = [
                    str(item.get("symbol") or "")
                    for item in watchlist.get("items") or ()
                    if item.get("symbol")
                ]
                if watch_codes:
                    try:
                        fetch_many = self.realtime_provider.fetch_many
                        try:
                            watch_quotes = fetch_many(watch_codes, force=True)
                        except TypeError:
                            watch_quotes = fetch_many(watch_codes)
                        top7_result = evaluate_top7_open(
                            watchlist,
                            watch_quotes,
                            trading_date=today,
                            config=cfg,
                            as_of_time=(_dash_cn_now() if live_clock else now),
                        )
                    except Exception:  # noqa: BLE001
                        top7_result = None

            if pre_continuous and not (top7_result and top7_result.get("available")):
                with self._open_sentiment_lock:
                    self._open_sentiment_retry_at = time.monotonic() + 15.0
                    self._open_sentiment_retry_pre_continuous = True
                return None

            if top7_result and top7_result.get("available") and not t7_first_ready_iso:
                t7_first_ready_dt = _dash_cn_now() if live_clock else now
                t7_first_ready_iso = t7_first_ready_dt.isoformat(timespec="seconds")
                new_t7_first_ready_iso = t7_first_ready_iso

            def _call_breadth_top7_consistent(
                b_rows_arg: Any,
                t7_arg: Any,
                *,
                src_arg: str,
                as_of_arg: datetime | None,
            ) -> bool:
                try:
                    return bool(
                        breadth_rows_consistent_with_top7(
                            b_rows_arg,
                            t7_arg,
                            trading_date=today,
                            source=src_arg,
                            as_of_time=as_of_arg,
                        )
                    )
                except TypeError:
                    return bool(
                        breadth_rows_consistent_with_top7(
                            b_rows_arg,
                            t7_arg,
                            trading_date=today,
                            source=src_arg,
                        )
                    )

            if (
                breadth_result is not None
                and top7_result is not None
                and top7_result.get("available")
                and not breadth_result.get("top7_verified")
            ):
                b_src_c = str(breadth_result.get("source") or "")
                b_rows_c = None
                b_as_of_c: datetime | None = _dash_cn_now() if live_clock else now
                if (
                    isinstance(cached_b_info, tuple)
                    and len(cached_b_info) in (3, 4)
                    and cached_b_info[0] == day_iso
                    and cached_b_info[1] == b_src_c
                ):
                    b_rows_c = cached_b_info[2]
                    if len(cached_b_info) == 4 and isinstance(cached_b_info[3], datetime):
                        b_as_of_c = cached_b_info[3]
                if b_rows_c and _call_breadth_top7_consistent(
                    b_rows_c, top7_result, src_arg=b_src_c, as_of_arg=b_as_of_c
                ):
                    breadth_result["top7_verified"] = True
                else:
                    breadth_result = None

            if breadth_result is None:
                try:
                    is_live_b = bool(live_clock and replay_time.get() is None)
                    req_as_of_b = None if is_live_b else (replay_time.get() or now)
                    try:
                        cand_breadth, breadth_rows = fetch_mainboard_open_breadth(
                            timeout=4.0,
                            workers=4,
                            trading_date=today,
                            config=cfg,
                            top7_result=top7_result,
                            as_of_time=req_as_of_b,
                            allow_unverified_sina=False,
                        )
                    except TypeError:
                        try:
                            cand_breadth, breadth_rows = fetch_mainboard_open_breadth(
                                timeout=4.0,
                                workers=4,
                                trading_date=today,
                                config=cfg,
                                top7_result=top7_result,
                            )
                        except TypeError:
                            cand_breadth, breadth_rows = fetch_mainboard_open_breadth(
                                timeout=4.0, workers=4, trading_date=today, config=cfg
                            )
                    eff_eval_as_of: datetime | None = None
                    raw_sum_as_of = (
                        cand_breadth.get("as_of_time")
                        if isinstance(cand_breadth, Mapping)
                        else None
                    )
                    if isinstance(raw_sum_as_of, datetime):
                        eff_eval_as_of = raw_sum_as_of
                    elif isinstance(raw_sum_as_of, str) and raw_sum_as_of.strip():
                        try:
                            eff_eval_as_of = datetime.fromisoformat(
                                raw_sum_as_of.strip().replace("Z", "+00:00")
                            )
                        except ValueError:
                            eff_eval_as_of = None
                    if eff_eval_as_of is None:
                        eff_eval_as_of = _dash_cn_now() if is_live_b else req_as_of_b
                    cand_src = str(cand_breadth.get("source") or "")
                    if cand_src == "sina-breadth" and not (
                        top7_result
                        and top7_result.get("available")
                        and _call_breadth_top7_consistent(
                            breadth_rows, top7_result, src_arg=cand_src, as_of_arg=eff_eval_as_of
                        )
                    ):
                        breadth_result = None
                    elif (
                        cand_src == "eastmoney-breadth"
                        and breadth_rows
                        and top7_result
                        and top7_result.get("available")
                        and not _call_breadth_top7_consistent(
                            breadth_rows, top7_result, src_arg=cand_src, as_of_arg=eff_eval_as_of
                        )
                    ):
                        breadth_result = None
                    else:
                        breadth_result = dict(cand_breadth)
                        if top7_result and top7_result.get("available"):
                            breadth_result["top7_verified"] = True
                        else:
                            breadth_result["top7_verified"] = False
                            if breadth_rows:
                                new_cached_breadth_rows = (
                                    day_iso,
                                    cand_src,
                                    list(breadth_rows),
                                    eff_eval_as_of,
                                )
                except Exception:  # noqa: BLE001
                    breadth_result = None

            with self._open_sentiment_lock:
                # R30-A8: If account reset or strategy switch ran while F8 HTTP was in flight,
                # abort immediately without leaking stale `open_sentiment_top7_ready`,
                # `_cached_breadth_rows`, or `open_sentiment_brake_last` into the fresh account!
                if int(getattr(self, "_strategy_or_reset_gen", 0)) != f8_gen_start:
                    return None
                if new_t7_first_ready_iso and hasattr(self.broker, "set_metadata"):
                    if not str(self.broker.get_metadata(t7_ready_key) or "").strip():
                        self.broker.set_metadata(t7_ready_key, new_t7_first_ready_iso)
                if new_cached_breadth_rows is not None:
                    self._cached_breadth_rows = new_cached_breadth_rows

                def _build_fresh_snap(_ev: datetime, _ev_cn: datetime) -> dict[str, Any]:
                    snap_obj = combine_open_sentiment_snapshot(
                        trading_date=today,
                        top7_result=top7_result,
                        breadth_result=breadth_result,
                        config=cfg,
                        evaluated_at=(_ev_cn if live_clock else now),
                        watchlist_as_of=wl_as_of or None,
                        watchlist_fingerprint=wl_fp or None,
                    )
                    if t7_first_ready_iso:
                        snap_obj["top7_first_ready_at"] = t7_first_ready_iso
                    return snap_obj

                def _update_retry_state(snap_obj: dict[str, Any]) -> None:
                    if not snap_obj.get("complete"):
                        self._open_sentiment_retry_at = time.monotonic() + (
                            15.0 if pre_continuous else 30.0
                        )
                        self._open_sentiment_retry_pre_continuous = pre_continuous
                    else:
                        self._open_sentiment_retry_at = 0.0
                        self._open_sentiment_retry_pre_continuous = False

                # R29-B1: If retry gained NO new dimension availability vs `cached` (still incomplete),
                # preserve `cached.evaluated_at` instead of overwriting `open_sentiment_brake_last`
                # every 30s (which would keep advancing `ev_cn` past quotes and starving 09:35 buys!).
                probe_snap = _build_fresh_snap(now, now)
                unchanged_incomplete = bool(
                    not probe_snap.get("complete")
                    and cached.get("trading_date") == day_iso
                    and not watchlist_changed
                    and not cached.get("complete")
                    and is_valid_f8_timestamp(cached.get("evaluated_at"))
                    and (
                        bool((cached.get("top7") or {}).get("available")),
                        bool((cached.get("breadth") or {}).get("available")),
                        bool((cached.get("breadth") or {}).get("top7_verified")),
                    )
                    == (
                        bool((probe_snap.get("top7") or {}).get("available")),
                        bool((probe_snap.get("breadth") or {}).get("available")),
                        bool((probe_snap.get("breadth") or {}).get("top7_verified")),
                    )
                )
                if unchanged_incomplete:
                    ok_u, snap_u = self._apply_f8_scale_with_optional_audit(
                        trading_date=today,
                        snapshot=cached,
                        watchlist=watchlist,
                        config=cfg,
                        ref_now=now,
                        live_clock=live_clock,
                        persist_snapshot=False,
                        record_external_audit=record_external_audit,
                    )
                    _update_retry_state(cached)
                    return (snap_u or cached) if ok_u else (cached or None)

                ok_s, snapshot = self._apply_f8_scale_with_optional_audit(
                    trading_date=today,
                    snapshot=None,
                    snapshot_builder=_build_fresh_snap,
                    watchlist=watchlist,
                    config=cfg,
                    ref_now=now,
                    live_clock=live_clock,
                    persist_snapshot=True,
                    record_external_audit=record_external_audit,
                    after_persist_cb=_update_retry_state,
                )
                if not ok_s:
                    return cached or None
                return snapshot
        finally:
            with self._open_sentiment_lock:
                self._open_sentiment_fetching = False

    def _run_open_sentiment_guard(
        self,
        ref_now: datetime,
        *,
        live_clock: bool,
        record_external_audit: bool | None = None,
    ) -> None:
        if not open_sentiment_window_open(ref_now):
            return
        eff_record_audit = (
            (not bool(_IN_REALTIME_TICK_F8.get()))
            if record_external_audit is None
            else bool(record_external_audit)
        )
        try:
            ensure_fn = self._ensure_open_sentiment_brake
            if (
                getattr(ensure_fn, "__func__", None)
                is DashboardApplication._ensure_open_sentiment_brake
            ):
                ensure_fn(
                    ref_now,
                    live_clock=live_clock,
                    record_external_audit=eff_record_audit,
                )
            else:
                ensure_fn(ref_now)
        except Exception:  # noqa: BLE001
            # Ensure a Fail-Closed incomplete marker exists once continuous session starts (>= 09:30).
            os_lock_fb = getattr(self, "_open_sentiment_lock", None)
            with (os_lock_fb if os_lock_fb is not None else nullcontext()):
                err_now_chk = _to_cn_naive_dt(_dash_cn_now() if live_clock else ref_now)
                if order_matching_session_open(err_now_chk):
                    snap_cur = getattr(self, "_open_sentiment_snapshot", None)
                    cfg_cur = getattr(self, "_open_sentiment_config", None)
                    day_iso_fb = err_now_chk.date().isoformat()
                    if (
                        cfg_cur is not None
                        and isinstance(snap_cur, dict)
                        and str(snap_cur.get("trading_date") or "") != day_iso_fb
                    ):
                        wl_fb = _json_object(
                            self.broker.get_metadata("open_sentiment_top7_watchlist")
                        )
                        self._apply_f8_scale_with_optional_audit(
                            trading_date=err_now_chk.date(),
                            snapshot=None,
                            snapshot_builder=lambda _ev, _ev_cn: combine_open_sentiment_snapshot(
                                trading_date=_ev_cn.date(),
                                top7_result=None,
                                breadth_result=None,
                                config=cfg_cur,
                                evaluated_at=(_ev_cn if live_clock else _ev),
                                watchlist_as_of=(
                                    (str(wl_fb.get("as_of") or "")[:10] or None)
                                    if wl_fb
                                    else None
                                ),
                                watchlist_fingerprint=(
                                    (watchlist_fingerprint(wl_fb) or None)
                                    if wl_fb
                                    else None
                                ),
                            ),
                            watchlist=wl_fb,
                            config=cfg_cur,
                            ref_now=ref_now,
                            live_clock=live_clock,
                            persist_snapshot=True,
                            record_external_audit=eff_record_audit,
                        )

    def _record_isolated_symbol_error(self, symbol: str, msg: str) -> None:
        """Log single-symbol runtime/data fault without stalling the 10s matching cadence."""
        throttle = getattr(self, "_symbol_warning_last_logged", None)
        if not isinstance(throttle, dict):
            throttle = {}
            self._symbol_warning_last_logged = throttle
        now_m = time.monotonic()
        if now_m - throttle.get(symbol, -1e9) < 60.0:
            return
        throttle[symbol] = now_m
        log_fn = getattr(self.broker, "log_event", None)
        if callable(log_fn):
            try:
                log_fn("WARNING", "QUOTE_ISOLATED", f"单标的撮合异常已隔离（不影响其他股票10秒轮询）：{msg}")
            except Exception:
                pass

    def _realtime_tick(self, *, now: datetime | None = None) -> None:
        explicit_now = now is not None
        start_now = now if explicit_now else _dash_cn_now()
        audit = getattr(self, "_live_audit", None)
        audit_lock_rt = getattr(self, "_live_audit_lock", None)
        start_naive_cn = _to_cn_naive_dt(start_now)
        start_day_cn = start_naive_cn.date()
        day_iso_start = start_day_cn.isoformat()
        # R5-C1: Keep `audit_active` strictly `< 15:00` (matching C4-2's `>= 15:00` external-action
        # drop cutoff) so `15:00:01-15:00:59` ticks flow through `rt_need_close_mark` with
        # `close_mark_only=True` instead of stretching `order_cutoff_iso` past 15:00:00!
        audit_active = (
            audit is not None
            and open_sentiment_window_open(start_now)
            and start_naive_cn.hour < 15
        )
        start_audit_state: dict[str, Any] = {}
        if audit_active and audit is not None:
            with (audit_lock_rt if audit_lock_rt is not None else nullcontext()):
                # R11-C6: Re-sample wall clock inside `_live_audit_lock`; if lock contention
                # pushed us past 15:00 / midnight, do NOT freeze a post-close `start_audit_state`.
                cap_now_start = start_now if explicit_now else _dash_cn_now()
                if not _crossed_postclose_cn(cap_now_start, start_day_cn):
                    audit.ensure_pre_open_snapshot(self.broker, day_iso_start)
                    if hasattr(audit, "capture_pre_tick"):
                        start_audit_state = audit.capture_pre_tick(self.broker, day_iso_start)
        rt_f8_mutations: list[dict[str, Any]] = []
        tok_rt_f8_1 = _IN_REALTIME_TICK_F8.set(True)
        tok_rt_f8_log = _RT_F8_MUTATIONS.set(rt_f8_mutations)
        try:
            DashboardApplication._run_open_sentiment_guard(
                self, start_now, live_clock=not explicit_now
            )
        finally:
            _RT_F8_MUTATIONS.reset(tok_rt_f8_log)
            _IN_REALTIME_TICK_F8.reset(tok_rt_f8_1)
        open_syms_fn = getattr(self.broker, "open_symbols", None)
        had_open_symbols = bool(open_syms_fn()) if callable(open_syms_fn) else True
        refresh_fn = self._refresh_realtime_open_marks
        try:
            if (
                getattr(refresh_fn, "__func__", None)
                is DashboardApplication._refresh_realtime_open_marks
            ):
                quotes = refresh_fn(now=start_now if explicit_now else None, apply_marks=False)
            else:
                quotes = refresh_fn()
        except Exception:
            # R29-B6 + R32-A4: If quote refresh fails AFTER `_run_open_sentiment_guard` mutated
            # SQLite (either snapshot persistence OR unchanged-incomplete 09:35/09:40 order scaling/cancel),
            # flush EVERY captured F8 mutation with its exact `eval_now` before re-raising!
            if audit_active and audit is not None and rt_f8_mutations:
                try:
                    with (audit_lock_rt if audit_lock_rt is not None else nullcontext()):
                        first_pre_fl = start_audit_state or None
                        for m_item in rt_f8_mutations:
                            self._record_live_audit_external_action(
                                "apply_open_sentiment_scale",
                                dict(m_item["payload"]),
                                occurred_at=m_item["occurred_at"],
                                pre_state=first_pre_fl,
                            )
                            first_pre_fl = None
                except Exception:
                    pass
            raise
        # Capture thread-local fetch status IMMEDIATELY before `_run_open_sentiment_guard`
        # (which may call `realtime_provider.fetch_many(top7)` on the same thread!).
        tick_boundary_wait = bool(getattr(self.realtime_provider, "last_boundary_wait", False))
        tick_quote_error = getattr(self.realtime_provider, "last_error", None)
        consume_trace = getattr(self.realtime_provider, "consume_last_trace", None)
        provider_trace = consume_trace() if callable(consume_trace) else None
        # Re-sample wall-clock AFTER network fetch completes so valid quotes timestamped during
        # the HTTP round-trip are NEVER misclassified as future quotes and stale 61s+ quotes
        # cannot sneak past the 60s freshness window.
        post_now = start_now if explicit_now else _dash_cn_now()
        post_naive_cn = _to_cn_naive_dt(post_now)
        post_day_cn = post_naive_cn.date()
        crossed_day = post_day_cn > start_day_cn
        # R11-C1 + R20-5: If an active Day `D` tick stalled across midnight into Day `D+1`
        # OR reached exact `15:00:00` post-close, force `matching_open = False` so `audit_active`
        # never activates at `>= 15:00:00` and Day `D` rolls cleanly into `close_mark_only=True`.
        at_exact_1500 = (
            post_naive_cn.hour == 15
            and post_naive_cn.minute == 0
            and post_naive_cn.second == 0
            and post_naive_cn.microsecond == 0
        )
        matching_open = (
            False
            if ((audit_active and crossed_day) or at_exact_1500)
            else order_matching_session_open(post_now)
        )
        if audit is not None and not audit_active and matching_open and post_naive_cn.hour < 15:
            audit_active = True
            start_day_cn = post_day_cn
            day_iso_start = start_day_cn.isoformat()
            crossed_day = False
            with (audit_lock_rt if audit_lock_rt is not None else nullcontext()):
                audit.ensure_pre_open_snapshot(self.broker, day_iso_start)
                if hasattr(audit, "capture_pre_tick"):
                    start_audit_state = audit.capture_pre_tick(self.broker, day_iso_start)
        # P0 09:30 boundary crossing guard: if the HTTP fetch crossed from pre-open (<09:30)
        # into continuous trading (>=09:30) — or today's F8 snapshot still does not exist yet —
        # run the open-sentiment guard BEFORE matching any order so trend/small_cap cannot slip
        # past F8 on the first tick after 09:30:00.
        if matching_open:
            day_iso_post = post_day_cn.isoformat()
            snap_cur = getattr(self, "_open_sentiment_snapshot", None)
            today_snap_missing = not (
                isinstance(snap_cur, dict)
                and str(snap_cur.get("trading_date") or "") == day_iso_post
            )
            if not order_matching_session_open(start_now) or today_snap_missing:
                tok_rt_f8_2 = _IN_REALTIME_TICK_F8.set(True)
                try:
                    DashboardApplication._run_open_sentiment_guard(
                        self, post_now, live_clock=not explicit_now
                    )
                finally:
                    _IN_REALTIME_TICK_F8.reset(tok_rt_f8_2)
                if not explicit_now:
                    post_now = _dash_cn_now()
                    post_naive_cn = _to_cn_naive_dt(post_now)
                    post_day_cn = post_naive_cn.date()
                    crossed_day = post_day_cn > start_day_cn
                    at_exact_1500_2 = (
                        post_naive_cn.hour == 15
                        and post_naive_cn.minute == 0
                        and post_naive_cn.second == 0
                        and post_naive_cn.microsecond == 0
                    )
                    matching_open = (
                        False
                        if ((audit_active and crossed_day) or at_exact_1500_2)
                        else order_matching_session_open(post_now)
                    )
        isolated_errors: list[str] = []
        systemic_failures: list[str] = []
        ordered_symbols: list[str] = []
        boundary_skipped_symbols: set[str] = set()
        etf_preregistered_symbols: set[str] = set()
        symbol_decision_at: dict[str, str] = {}
        need_post_close_re_reconcile = False
        re_reconcile_day_iso = ""
        re_reconcile_ts: datetime | None = None
        # Serialize local matching + audit capture/record against concurrent manual orders and
        # external actions so trade IDs are never double-recorded and `pre_state.cash` stays exact.
        with (audit_lock_rt if audit_lock_rt is not None else nullcontext()):
            if audit_active and not explicit_now:
                cap_now_pre = _dash_cn_now()
                if _crossed_postclose_cn(cap_now_pre, start_day_cn):
                    post_now = cap_now_pre
                    post_day_cn = _to_cn_naive_dt(post_now).date()
                    crossed_day = post_day_cn > start_day_cn
                    matching_open = False
            is_post_close_rollover_pre = bool(
                audit_active
                and (not matching_open)
                and _crossed_postclose_cn(post_now, start_day_cn)
            )
            # R11-C1 + R11-C6: Never call `capture_pre_tick` on post-close rollover or midnight-
            # crossing ticks (avoiding premature `D+1/pre_open_db.sqlite` freeze and post-close
            # `pre_audit_state` contamination).
            pre_audit_state = (
                audit.capture_pre_tick(self.broker, day_iso_start)
                if (
                    audit_active
                    and audit is not None
                    and not is_post_close_rollover_pre
                    and not crossed_day
                )
                else {}
            )
            if matching_open:
                sort_map_fn = getattr(self.broker, "realtime_symbol_sort_key_map", None)
                if callable(sort_map_fn):
                    sort_map = sort_map_fn()
                    ordered_quotes = sorted(
                        quotes.items(),
                        key=lambda item: sort_map.get(normalize_symbol(item[0]), (2, 0)),
                    )
                else:
                    sell_fn = getattr(self.broker, "sell_priority_symbols", None)
                    sell_first = sell_fn() if callable(sell_fn) else set()
                    ordered_quotes = sorted(
                        quotes.items(),
                        key=lambda item: 0 if normalize_symbol(item[0]) in sell_first else 1,
                    )
                ordered_symbols = [str(sym) for sym, _ in ordered_quotes]
                # Pre-register valid causal same-batch T+0 ETF quotes BEFORE stock buy liquidation
                # while keeping ETF add-on BUY order execution at lowest priority (group 3).
                reg_etf_fn = getattr(self.broker, "register_realtime_etf_quote", None)
                if callable(reg_etf_fn):
                    for symbol, quote in ordered_quotes:
                        try:
                            if not is_t0_etf_symbol(symbol):
                                continue
                            now_etf = start_now if explicit_now else _dash_cn_now()
                            if not order_matching_session_open(now_etf):
                                break
                            if not is_quote_matching_valid(
                                quote, now_etf, max_age_seconds=60.0, require_open=False
                            ):
                                continue
                            quote_time = datetime.fromisoformat(str(quote.last_trade_time))
                            if is_stock_closing_call_auction(now_etf, symbol) or is_stock_closing_call_auction(
                                quote_time, symbol
                            ):
                                continue
                            open_px = getattr(quote, "open", None)
                            high_etf = getattr(quote, "high", None)
                            low_etf = getattr(quote, "low", None)
                            vol_etf = getattr(quote, "volume", None)
                            amt_etf = getattr(quote, "amount", None)
                            reg_kwargs_e: dict[str, Any] = {
                                "name": getattr(quote, "name", None),
                                "quote_source": str(getattr(quote, "source", "") or ""),
                                "quoted_at": quote_time,
                                "previous_close": getattr(quote, "previous_close", None),
                                "open_price": open_px if (open_px and float(open_px) > 0) else None,
                                "high_price": high_etf if (high_etf and float(high_etf) > 0) else None,
                                "low_price": low_etf if (low_etf and float(low_etf) > 0) else None,
                                "volume": vol_etf if (vol_etf is not None and float(vol_etf) > 0) else None,
                                "amount": amt_etf if (amt_etf is not None and float(amt_etf) > 0) else None,
                                "is_st": _is_st_name(getattr(quote, "name", "")),
                            }
                            try:
                                reg_ok_e = reg_etf_fn(symbol, quote.price, **reg_kwargs_e)
                            except TypeError:
                                for _ek in ("high_price", "low_price", "volume", "amount", "quote_source", "name"):
                                    reg_kwargs_e.pop(_ek, None)
                                reg_ok_e = reg_etf_fn(symbol, quote.price, **reg_kwargs_e)
                            if reg_ok_e is not False:
                                etf_preregistered_symbols.add(str(symbol))
                        except Exception:
                            continue
                processed_symbols: set[str] = set()
                attempted_symbols = 0
                for idx_q, (symbol, quote) in enumerate(ordered_quotes):
                    try:
                        # N27 + R6-C1: Advance per-symbol decision clock to the actual moment this symbol is
                        # processed (and enforce inside the broker lock via `enforce_live_decision_clock`)
                        # so sorting/ETF-registration/lock delays past 11:30, 14:57, or 60s never fill,
                        # and record boundary-skipped symbols so `poll_replay` stays bit-for-bit identical!
                        now_sym = start_now if explicit_now else _dash_cn_now()
                        if not explicit_now and not order_matching_session_open(now_sym):
                            for rem_sym, _ in ordered_quotes[idx_q:]:
                                boundary_skipped_symbols.add(str(rem_sym))
                            break
                        if not is_quote_matching_valid(
                            quote, now_sym, max_age_seconds=60.0, require_open=False
                        ):
                            if not explicit_now:
                                boundary_skipped_symbols.add(str(symbol))
                            continue
                        quote_time = datetime.fromisoformat(str(quote.last_trade_time))
                        if is_stock_closing_call_auction(now_sym, symbol) or is_stock_closing_call_auction(quote_time, symbol):
                            if not explicit_now and is_stock_closing_call_auction(now_sym, symbol):
                                boundary_skipped_symbols.add(str(symbol))
                            continue
                        attempted_symbols += 1
                        open_px = getattr(quote, "open", None)
                        high_px = getattr(quote, "high", None)
                        low_px = getattr(quote, "low", None)
                        vwap_px = _quote_intraday_vwap(quote)
                        proc_kwargs: dict[str, Any] = {
                            "quote_source": str(getattr(quote, "source", "") or ""),
                            "quoted_at": quote_time,
                            "previous_close": getattr(quote, "previous_close", None),
                            "open_price": (float(open_px) if open_px is not None else None),
                            "high_price": high_px if (high_px and float(high_px) > 0) else None,
                            "low_price": low_px if (low_px and float(low_px) > 0) else None,
                            "volume": getattr(quote, "volume", None),
                            "amount": getattr(quote, "amount", None),
                            "vwap": vwap_px,
                            "is_st": _is_st_name(getattr(quote, "name", "")),
                            "is_delisting": "退" in str(getattr(quote, "name", "")),
                            "name": getattr(quote, "name", None),
                            "decision_at": now_sym,
                        }
                        tx_local_rt = getattr(self.broker, "_tx_local", None)
                        if not explicit_now and tx_local_rt is not None:
                            tx_local_rt.last_decision_at = None
                        try:
                            self.broker.process_realtime_quote(
                                symbol,
                                quote.price,
                                enforce_live_decision_clock=(not explicit_now),
                                decision_clock=(None if explicit_now else _dash_cn_now),
                                **proc_kwargs,
                            )
                        except TypeError:
                            proc_kwargs.pop("quote_source", None)
                            self.broker.process_realtime_quote(
                                symbol,
                                quote.price,
                                **proc_kwargs,
                            )
                        eff_dec_rt: datetime = now_sym
                        if not explicit_now and tx_local_rt is not None:
                            now_dec_rt = getattr(tx_local_rt, "last_decision_at", None)
                            if isinstance(now_dec_rt, date) and hasattr(now_dec_rt, "hour"):
                                eff_dec_rt = now_dec_rt
                                qt_naive_rt = (
                                    quote_time.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                                    if quote_time.tzinfo is not None
                                    else quote_time
                                )
                                if (
                                    not order_matching_session_open(now_dec_rt)
                                    or is_stock_closing_call_auction(now_dec_rt, symbol)
                                    or (now_dec_rt - qt_naive_rt).total_seconds() > 60.0
                                    or qt_naive_rt > now_dec_rt + timedelta(seconds=1.0)
                                ):
                                    boundary_skipped_symbols.add(str(symbol))
                                    continue
                        eff_dec_naive = (
                            eff_dec_rt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                            if eff_dec_rt.tzinfo is not None
                            else eff_dec_rt
                        )
                        symbol_decision_at[str(symbol)] = eff_dec_naive.isoformat()
                        processed_symbols.add(symbol)
                    except (sqlite3.Error, OSError) as exc:
                        # Systemic DB / account-integrity error: stop immediately & trigger safe backoff.
                        systemic_failures.append(f"{symbol}系统异常：{readable_error(exc)}")
                        break
                    except Exception as exc:  # Isolate single-symbol errors; keep healthy symbols on 10s cadence.
                        msg = f"{symbol}：{readable_error(exc)}"
                        isolated_errors.append(msg)
                        DashboardApplication._record_isolated_symbol_error(self, str(symbol), msg)
                self._last_tick_symbol_warnings = list(isolated_errors)
                # If EVERY attempted symbol failed across a multi-symbol batch, treat as systemic outage.
                if attempted_symbols > 1 and len(isolated_errors) == attempted_symbols and not processed_symbols:
                    systemic_failures.extend(isolated_errors)
                if not systemic_failures and _has_fresh_session_quote(quotes, post_now):
                    self.broker.record_intraday_equity(post_now, min_interval_seconds=60)
                # Refresh display marks AFTER matching using strictly non-future quotes (<= post_now)
                # only for symbols not already marked during matching.
                if not systemic_failures:
                    DashboardApplication._apply_causal_display_marks(
                        self, quotes, now=post_now, skip_symbols=processed_symbols
                    )
                # Only escalate to BackgroundChecks exponential backoff on TOTAL quote outage
                # or systemic DB/account failures; isolated per-symbol faults must NOT delay
                # healthy orders into 30s-300s backoff.
                if had_open_symbols and not quotes and not tick_boundary_wait:
                    if tick_quote_error:
                        systemic_failures.append(str(tick_quote_error))
            else:
                ordered_symbols = [str(sym) for sym in quotes.keys()]
                post_naive_close = _to_cn_naive_dt(post_now)
                post_close_day_iso = post_naive_close.date().isoformat()
                rt_postclose_reconciled = bool(
                    hasattr(self.broker, "get_metadata")
                    and self.broker.get_metadata(f"postclose_reconciled:{post_close_day_iso}") is not None
                )
                # R37-A6: Keep post-close mark change detection active EVEN AFTER
                # `postclose_reconciled` is stamped so secondary official close-price updates
                # append a `close_mark_only=True` tick, update `equity_snapshots` & close holding
                # snapshot, and re-run reconciliation to keep `reconciliation.json` synchronized!
                rt_postclose_audit_ready = bool(
                    (not audit_active)
                    and audit is not None
                    and quotes
                    and (post_naive_close.hour, post_naive_close.minute) >= (15, 0)
                    and (audit.day_dir(post_close_day_iso) / "pre_open_db.sqlite").exists()
                )
                if rt_postclose_audit_ready:
                    published = self._apply_audited_close_marks(
                        post_close_day_iso, quotes, start_now=start_now, post_now=post_now,
                        realtime=True, provider_trace=provider_trace, isolated_errors=isolated_errors,
                    )
                    if published and (
                        rt_postclose_reconciled
                        or self.broker.get_metadata(f"postclose_housekeeping:{post_close_day_iso}") is not None
                        or post_close_day_iso in getattr(self, "_reconciling_days", {})
                    ):
                        need_post_close_re_reconcile = True
                        re_reconcile_day_iso = post_close_day_iso
                        re_reconcile_ts = post_naive_close
                elif not is_post_close_rollover_pre and not _is_cn_midday_lunch_break(post_naive_close):
                    DashboardApplication._apply_causal_display_marks(self, quotes, now=post_now)
            if audit_active and audit is not None:
                # R5-C1 + R6-C2: Even if a tick started at 14:59:59 (`audit_active=True`) and finished its
                # network fetch at `>= 15:00:00` with `matching_open=False`, record it as
                # `close_mark_only=True` (using only verified post-close quotes) so `order_cutoff_iso`
                # never stretches past C4-2's `>= 15:00:00` external-action cutoff — while STILL preserving
                # `pre_audit_state` so pre-close CA diffs and order transitions are flushed even when
                # `post_close_qs_ro` is empty!
                is_post_close_rollover = bool(
                    (not matching_open) and _crossed_postclose_cn(post_now, start_day_cn)
                )
                if is_post_close_rollover:
                    post_close_qs_ro = (
                        {}
                        if crossed_day
                        else {
                            str(s): q
                            for s, q in quotes.items()
                            if valid_close_mark(self.broker, q, post_now)
                        }
                    )
                    # R7-C6: Preserve pre-close F8 snapshot (only if evaluated strictly `< 15:00:00`)
                    # and use `start_audit_state` captured BEFORE `_run_open_sentiment_guard` / quote fetch!
                    f8_ro: dict[str, Any] | None = None
                    raw_f8_ro = getattr(self, "_open_sentiment_snapshot", None)
                    if (
                        isinstance(raw_f8_ro, Mapping)
                        and str(raw_f8_ro.get("trading_date") or "") == day_iso_start
                    ):
                        eval_at_ro = str(raw_f8_ro.get("evaluated_at") or "").strip()
                        eval_dt_ro: datetime | None = None
                        if eval_at_ro:
                            try:
                                eval_dt_ro = datetime.fromisoformat(eval_at_ro.replace("Z", "+00:00"))
                                if eval_dt_ro.tzinfo is not None:
                                    eval_dt_ro = eval_dt_ro.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                            except ValueError:
                                eval_dt_ro = None
                        if (
                            eval_dt_ro is not None
                            and eval_dt_ro.date().isoformat() == day_iso_start
                            and eval_dt_ro.hour < 15
                        ):
                            f8_ro = dict(raw_f8_ro)
                    # R11-C6: Never fall back `ro_pre_state` to a post-close `pre_audit_state`.
                    ro_pre_state = dict(start_audit_state) if start_audit_state else {}
                    if post_close_qs_ro and audit.has_pre_open_snapshot(day_iso_start):
                        published = self._apply_audited_close_marks(
                            day_iso_start, post_close_qs_ro, start_now=start_now, post_now=post_now,
                            realtime=True, provider_trace=provider_trace, isolated_errors=isolated_errors,
                            rollover_state=ro_pre_state, f8_snapshot=f8_ro,
                        )
                        if published and (
                            rt_postclose_reconciled
                            or self.broker.get_metadata(f"postclose_housekeeping:{day_iso_start}") is not None
                            or day_iso_start in getattr(self, "_reconciling_days", {})
                        ):
                            need_post_close_re_reconcile = True
                            re_reconcile_day_iso = day_iso_start
                            re_reconcile_ts = post_naive_close
                    else:
                        if post_close_qs_ro:
                            DashboardApplication._apply_causal_display_marks(self, post_close_qs_ro, now=post_now)
                        # Even a rollover with no closing quote must flush
                        # pre-close order and corporate-action changes.
                        audit.record_tick(
                            broker=self.broker, day_iso=day_iso_start,
                            start_now=start_now, post_now=post_now, matching_open=False,
                            quotes=post_close_qs_ro, ordered_symbols=list(post_close_qs_ro),
                            f8_snapshot=f8_ro, provider_trace=provider_trace,
                            pre_state=ro_pre_state, isolated_errors=isolated_errors, close_mark_only=True,
                        )
                else:
                    extra_audit_kwargs: dict[str, Any] = {}
                    if boundary_skipped_symbols:
                        extra_audit_kwargs["boundary_skipped_symbols"] = boundary_skipped_symbols
                    if etf_preregistered_symbols:
                        extra_audit_kwargs["etf_preregistered_symbols"] = etf_preregistered_symbols
                    if symbol_decision_at:
                        extra_audit_kwargs["symbol_decision_at"] = symbol_decision_at
                    audit.record_tick(
                        broker=self.broker,
                        day_iso=day_iso_start,
                        start_now=start_now,
                        post_now=post_now,
                        matching_open=matching_open,
                        quotes=quotes,
                        ordered_symbols=ordered_symbols,
                        f8_snapshot=getattr(self, "_open_sentiment_snapshot", None),
                        provider_trace=provider_trace,
                        pre_state=pre_audit_state,
                        isolated_errors=isolated_errors,
                        **extra_audit_kwargs,
                    )
        if need_post_close_re_reconcile and re_reconcile_day_iso:
            try:
                self._run_singleflight_reconciliation(
                    re_reconcile_day_iso,
                    stamp_reconciled=True,
                    stamp_ts=re_reconcile_ts,
                    force=True,
                )
            except Exception:
                pass
        if systemic_failures:
            raise DataError("；".join(systemic_failures))

    def _recover_previous_close_marks(self, now: datetime) -> None:
        """Drain a sealed prior close before startup orders, CA sync or today's audit baseline."""
        today = now.date()
        if ((now.hour, now.minute) >= (9, 25) or getattr(self, "_checked_prior_close", None) == today
                or not is_cn_trading_day(today) or getattr(self, "_live_audit", None) is None
                or not hasattr(self.broker, "resume_sealed_close")):
            return
        audit_lock = getattr(self, "_live_audit_lock", None)
        if audit_lock is None:
            # Never replay a pending close unlocked or mark the day checked before initialization.
            return
        day_iso = prev_cn_trading_day(today).isoformat()
        try:
            with audit_lock:
                audit = self._live_audit
                done_key = f"postclose_eod_ledger_done:{day_iso}"
                pending_key = f"postclose_ledger_pending:{day_iso}"
                ledger_done = self.broker.get_metadata(done_key)
                pending = self.broker.get_metadata(pending_key) or ""
                # Steps 2-5 can finish while the first closing receipt still
                # awaits disk space. A failed sweep or partial ledger never
                # receives this seal, even if a holdings snapshot exists.
                sealed = pending.removeprefix("awaiting_receipts:") if pending.startswith("awaiting_receipts:") else ""
                if not audit or not ledger_done and not (
                    sealed and self.broker.get_metadata(f"holding_snapshot_meta:{day_iso}:close")
                    and self.broker.get_metadata(f"audit_close_inputs:{day_iso}")
                ):
                    self._checked_prior_close = today
                    return
                if sealed or self.broker.get_metadata(f"postclose_marks_pending:{day_iso}"):
                    if audit.has_pre_open_snapshot(today.isoformat()) or not audit.has_pre_open_snapshot(day_iso):
                        self._checked_prior_close = today
                        return
                    with self.broker.resume_sealed_close(day_iso) as unchanged:
                        if not unchanged:
                            self._checked_prior_close = today
                            return
                        if not self._flush_close_marks(day_iso):
                            return
                        if sealed:
                            with self.broker.atomic_transaction():
                                self.broker.set_metadata(done_key, sealed)
                                self.broker.delete_metadata(pending_key)
                # An unchanged close still needs its first report (revision 0).
                # Require the sealed inputs so legacy or reset accounts cannot
                # start a replay against a different book. Only enqueue here.
                revision, published, stamped, report = self._postclose_reconciliation_state(day_iso, audit)
                if (
                    not (stamped and report and published >= revision)
                    and not self._postclose_writes_pending(day_iso)
                    and self.broker.get_metadata(f"audit_close_inputs:{day_iso}")
                    and audit.has_pre_open_snapshot(day_iso)
                    and (Path(audit.base_dir) / day_iso / "ticks.jsonl").is_file()
                ):
                    self._prior_close_report = day_iso
                self._checked_prior_close = today
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            # Retain the queue for a retry. Today's ordinary startup must still run.
            return

    def _check_prior_close_report(self) -> bool:
        day_iso = getattr(self, "_prior_close_report", None)
        if not day_iso:
            return False
        self._run_singleflight_reconciliation(day_iso, stamp_reconciled=True, fetch_external_minutes=False)
        rev, published, stamped, report = self._postclose_reconciliation_state(day_iso, self._live_audit)
        if not (stamped and report and published >= rev):
            raise DataError(f"{day_iso} 上日收盘复核尚未完成")
        if self._prior_close_report == day_iso:
            self._prior_close_report = None
        return True

    @staticmethod
    def _needs_close_evidence(symbol: str, previous: str | None, current: str | None) -> bool:
        """Retain same-price inputs that affect validation of the next closing mark."""
        if not current or current == previous:
            return False
        old = json.loads(previous) if previous else {}
        new = json.loads(current)
        # A one-tick settlement correction can reduce a price-derived
        # turnover below the preceding print. Replay then needs the exact
        # intervening lot count to distinguish a correction from a reversal.
        shares = new["last_volume"] * 100.
        previous_peak = max(
            old.get(key, 0.) for key in ("last_amount", "amount", "max_exact_amt", "max_tencent_amt", "peak_amount")
        )
        derived_correction = (
            abs(new["last_amount"] - new["price"] * shares) <= 1e-3
            and new["last_amount"] - price_tick(symbol) * shares < previous_peak - 1e-3
        )
        return (
            derived_correction or new.get("at_floor", False)
            or new.get("last_source") != old.get("last_source")
            or new.get("amount_source") != old.get("amount_source")
            or new.get("volume") == old.get("volume")
        )

    def _flush_close_marks(self, day_iso: str, *, incoming: dict[str, Any] | None = None) -> bool:
        """Flush the durable close-mark outbox. Caller holds the day audit lock.

        The quote and its original clock survive write failures and process restarts.
        The receipt token also handles a crash between the append and SQLite commit.
        """
        key = f"postclose_marks_pending:{day_iso}"
        broker = self.broker
        raw = broker.get_metadata(key) if hasattr(broker, "get_metadata") else None
        if raw is None and not incoming:
            return True
        # A damaged or unreadable receipt queue is still outstanding. Never
        # overwrite it with a later close or mark the day complete.
        try:
            pending = json.loads(raw) if raw is not None else []
        except (TypeError, ValueError):
            return False
        if not isinstance(pending, list) or any(
            not isinstance(item, dict) or not item.get("token")
            or not isinstance(item.get("quotes"), dict)
            or not item.get("post_now") or not item.get("start_now")
            for item in pending
        ):
            return False
        audit = getattr(self, "_live_audit", None)
        if audit is None and (pending or incoming):
            return False
        if incoming:
            pending.append(incoming)
            if raw:
                # An older mark still needs its own snapshot or tick. Save the
                # next quote before retrying, but do not let it change the NAV.
                broker.set_metadata(key, json.dumps(pending, ensure_ascii=False, allow_nan=False))
        while pending:
            item = pending[0]
            rollover = "rollover_state" in item or item.get("f8_snapshot") is not None
            try:
                stamp = datetime.fromisoformat(item["post_now"])
                datetime.fromisoformat(item["start_now"])
                quotes = {s: RealtimeQuote(**q) for s, q in item["quotes"].items()}
            except (TypeError, ValueError):
                return False
            if _to_cn_naive_dt(stamp).date().isoformat() != day_iso:
                return False
            # The caller may be starting tomorrow's session. All three writes
            # belong to the original close, including retries after restart.
            clock = replay_time.set(stamp)
            try:
                if item.get("awaiting_mark"):
                    with broker.atomic_transaction():
                        # Only the head of the queue sees all earlier refinements.
                        # Exclude stale symbols from both the update and its receipt.
                        quotes = {s: q for s, q in quotes.items() if valid_close_mark(broker, q, stamp)}
                        item["quotes"] = {s: item["quotes"][s] for s in quotes}
                        before = self._held_close_mark_snapshot()
                        totals = {
                            s: broker.get_metadata(f"close_quote_totals:{s}:{day_iso}")
                            for s in quotes if s in before
                        }
                        self._apply_causal_display_marks(quotes, now=stamp)
                        after = self._held_close_mark_snapshot()
                        changed = any(
                            s in quotes and abs(px - before.get(s, (0.0, ""))[0]) > 1e-6
                            for s, (px, _) in after.items()
                        )
                        close_boundary = day_iso + "T15:00:00"
                        first_mark = any(
                            s in quotes and before.get(s, (0., ""))[1].replace(" ", "T") < close_boundary
                            <= marked_at.replace(" ", "T")
                            for s, (_, marked_at) in after.items()
                        )
                        # Pre-close evidence survives even if a queued update
                        # made every quote in this rollover stale.
                        record_mark = first_mark or changed or rollover or any(
                            self._needs_close_evidence(s, value, broker.get_metadata(f"close_quote_totals:{s}:{day_iso}"))
                            for s, value in totals.items()
                        )
                        if record_mark:
                            item.pop("awaiting_mark")
                            item["changed"] = changed
                            item["refresh_snapshots"] = bool(changed and item["realtime"])
                        else:
                            pending.pop(0)
                        if pending:
                            broker.set_metadata(key, json.dumps(pending, ensure_ascii=False, allow_nan=False))
                        elif raw:
                            broker.delete_metadata(key)
                    if not record_mark:
                        continue
                if item.get("refresh_snapshots"):
                    try:
                        with broker.atomic_transaction():
                            if not broker.record_intraday_equity(sampled_at=stamp, min_interval_seconds=0, allow_off_hours=True):
                                return False
                            if broker.get_metadata(f"holding_snapshot_meta:{day_iso}:close") is not None:
                                broker.record_holding_snapshot(
                                    date.fromisoformat(day_iso), phase="close", recorded_at=_to_cn_naive_dt(stamp),
                                    allow_same_day_refresh=True, verify_close_marks=True,
                                )
                            item["refresh_snapshots"] = False
                            broker.set_metadata(key, json.dumps(pending, ensure_ascii=False, allow_nan=False))
                    except Exception:
                        return False  # Both snapshots roll back. Keep the SQLite outbox for maintenance.
                try:
                    acknowledged = audit.has_close_receipt(day_iso, item["token"])
                except OSError:
                    return False
                if not acknowledged:
                    try:
                        pre_state = dict(item.get("rollover_state") or {})
                        if "ca_snapshot" in item:
                            applied, settled, pending_pay, locked = item["ca_snapshot"]
                            pre_state["_ca_state_snap"] = (
                                applied, {tuple(k): v for k, v in settled},
                                {tuple(k): tuple(v) for k, v in pending_pay},
                                {tuple(k): tuple(v) for k, v in locked},
                            )
                        receipt = audit.record_tick(
                            broker=broker, day_iso=day_iso,
                            start_now=datetime.fromisoformat(item["start_now"]), post_now=stamp,
                            matching_open=False, quotes=quotes,
                            ordered_symbols=list(item["quotes"]), f8_snapshot=item.get("f8_snapshot"),
                            provider_trace=item["provider_trace"], pre_state=pre_state,
                            isolated_errors=item["isolated_errors"], close_mark_only=True,
                            close_receipt=item["token"],
                        )
                    except Exception:
                        return False
                    if not isinstance(receipt, Mapping) or receipt.get("close_receipt") != item["token"]:
                        return False
                pending.pop(0)
                with broker.atomic_transaction():
                    if item["changed"] or rollover:
                        rev_key = f"postclose_audit_rev:{day_iso}"
                        broker.set_metadata(rev_key, str(int(broker.get_metadata(rev_key) or 0) + 1))
                    if pending:
                        broker.set_metadata(key, json.dumps(pending, ensure_ascii=False, allow_nan=False))
                    else:
                        broker.delete_metadata(key)
            finally:
                replay_time.reset(clock)
        return True

    def _apply_audited_close_marks(
        self, day_iso: str, quotes: Mapping[str, RealtimeQuote], *,
        start_now: datetime, post_now: datetime, realtime: bool,
        provider_trace: Mapping[str, Any] | None = None, isolated_errors: Sequence[str] = (),
        rollover_state: Mapping[str, Any] | None = None, f8_snapshot: Mapping[str, Any] | None = None,
    ) -> bool:
        """Commit the mark and its retry evidence together. Return True on a new durable revision."""
        broker = self.broker
        rev_key = f"postclose_audit_rev:{day_iso}"
        before_rev = int(broker.get_metadata(rev_key) or 0)
        # Validate the quote itself now. Compare cumulative totals in queue order
        # inside the mark transaction, including after an interrupted append.
        valid = {s: q for s, q in quotes.items() if is_quote_postclose_valid(q, post_now)}
        incoming = None
        if valid or rollover_state is not None or f8_snapshot is not None:
            rollover: dict[str, Any] = {}
            if rollover_state is not None:
                pre = dict(rollover_state)
                # Preserve tuple-keyed (symbol, ex_date) maps through JSON.
                snapshot = pre.pop("_ca_state_snap", None)
                if snapshot:
                    rollover["ca_snapshot"] = [snapshot[0], *(list(m.items()) for m in snapshot[1:])]
                rollover["rollover_state"] = pre
            if f8_snapshot is not None:
                rollover["f8_snapshot"] = f8_snapshot
            incoming = _sanitize_audit_json({
                **rollover,
                "token": os.urandom(16).hex(), "awaiting_mark": True, "realtime": realtime,
                "start_now": start_now.isoformat(), "post_now": post_now.isoformat(),
                "quotes": {s: asdict(q) for s, q in valid.items()},
                "provider_trace": dict(provider_trace) if isinstance(provider_trace, Mapping) else None,
                "isolated_errors": list(isolated_errors),
            })
        flushed = self._flush_close_marks(day_iso, incoming=incoming)
        return flushed and int(broker.get_metadata(rev_key) or 0) > before_rev

    def _held_close_mark_snapshot(self) -> dict[str, tuple[float, str]]:
        """Post-R24 #9: Snapshot each held position's `(last_price, price_marked_at)` so
        secondary official post-close settlement updates (e.g. 15:00:04 -> 15:05:01) are
        detected and recorded as `close_mark_only=True` ticks in `ticks.jsonl`.
        """
        if not hasattr(self.broker, "dashboard_state"):
            return {}
        out_snap: dict[str, tuple[float, str]] = {}
        for p_row in (self.broker.dashboard_state().get("positions") or ()):
            sym = str(p_row.get("symbol") or "")
            if not sym:
                continue
            out_snap[sym] = (
                round(float(p_row.get("last_price") or 0.0), 6),
                str(p_row.get("price_marked_at") or p_row.get("updated_at") or ""),
            )
        return out_snap

    def _all_held_positions_marked_at_close(self, trading_date: date) -> bool:
        """Return True iff EVERY held position has a verified >=15:00:00 `price_marked_at` on `trading_date`."""
        if not hasattr(self.broker, "dashboard_state"):
            return False
        positions = list(self.broker.dashboard_state().get("positions") or [])
        if not positions:
            return True
        for p_row in positions:
            mark_src = str(p_row.get("price_mark_source") or "").strip().lower()
            if mark_src == "legacy_backfill":
                return False
            mark_raw = str(p_row.get("price_marked_at") or p_row.get("updated_at") or "")
            if not mark_raw:
                return False
            u_dt = _parse_cn_naive_dt(mark_raw)
            if u_dt is None:
                return False
            if not (u_dt.date() == trading_date and (u_dt.hour, u_dt.minute, u_dt.second) >= (15, 0, 0)):
                return False
        return True

    def _postclose_reconciliation_state(
        self, day_iso: str, audit: Any
    ) -> tuple[int, int, bool, bool]:
        """F18: Return `(audit_rev, reconciled_rev, rec_stamped, report_file_ok)` for `day_iso`."""
        audit_rev = 0
        rec_stamped = False
        reconciled_rev = -1
        if hasattr(self.broker, "get_metadata"):
            try:
                audit_rev = int(self.broker.get_metadata(f"postclose_audit_rev:{day_iso}") or 0)
            except (TypeError, ValueError):
                audit_rev = 0
            rec_stamped = self.broker.get_metadata(f"postclose_reconciled:{day_iso}") is not None
            raw_rr = self.broker.get_metadata(f"postclose_reconciled_rev:{day_iso}")
            if raw_rr is not None:
                try:
                    reconciled_rev = int(raw_rr)
                except (TypeError, ValueError):
                    reconciled_rev = -1
            elif rec_stamped and audit_rev == 0:
                # Backwards-compatible legacy stamp written before `postclose_audit_rev` existed.
                reconciled_rev = 0
        pre_open_exists = bool(
            audit is not None and (Path(audit.base_dir) / day_iso / "pre_open_db.sqlite").exists()
        )
        rec_file_exists = bool(
            audit is not None and (Path(audit.base_dir) / day_iso / "reconciliation.json").is_file()
        )
        report_file_ok = (not pre_open_exists) or rec_file_exists
        return audit_rev, reconciled_rev, rec_stamped, report_file_ok

    def _run_singleflight_reconciliation(
        self,
        day_iso: str,
        *,
        stamp_reconciled: bool,
        stamp_ts: datetime | None = None,
        force: bool = False,
        fetch_external_minutes: bool = True,
    ) -> bool:
        """R29-A2 + R32-A8 + F18: Run `reconcile_live_day` single-flight per day with monotonic
        close-mark revision tracking (`postclose_audit_rev` -> `postclose_reconciled_rev`),
        consistent SQLite backup snapshots under `_live_audit_lock`, strict `ok=True` & report-file
        validation, and automatic re-run when a revised closing mark arrives mid-reconciliation!"""
        audit = getattr(self, "_live_audit", None)
        if audit is None:
            return False
        audit_lock_rec = getattr(self, "_live_audit_lock", None)
        rec_key = f"postclose_reconciled:{day_iso}"
        rec_rev_key = f"postclose_reconciled_rev:{day_iso}"
        rec_verdict_key = f"postclose_reconciled_verdict:{day_iso}"
        rec_fail_key = f"postclose_reconcile_failed:{day_iso}"
        hk_key = f"postclose_housekeeping:{day_iso}"
        do_reconcile = False
        my_ev: threading.Event | None = None
        my_slot: dict[str, Any] | None = None
        raw_live_db = (
            getattr(self.broker, "database_path", None)
            or getattr(self.broker, "db_path", None)
        )
        waited_canonical = False
        waited_failed_rev: int | None = None
        # R35-B1 + R36-B2 + F18: Coordinate single-flight ownership strictly under `_live_audit_lock`.
        for _wait_attempt in range(3):
            inflight_slot: dict[str, Any] | None = None
            with (audit_lock_rec if audit_lock_rec is not None else nullcontext()):
                reconciling_map = getattr(self, "_reconciling_days", None)
                if not isinstance(reconciling_map, dict):
                    reconciling_map = {}
                    self._reconciling_days = reconciling_map
                audit_rev, rec_rev, rec_stamped, report_file_ok = self._postclose_reconciliation_state(
                    day_iso, audit
                )
                hk_stamped = bool(
                    hasattr(self.broker, "get_metadata")
                    and self.broker.get_metadata(hk_key) is not None
                )
                if self._postclose_writes_pending(day_iso):
                    return False
                # A post-close scan can replace a fallback sweep after the canonical
                # report. Only an existing stale stamp can promote a best-effort scan.
                if rec_stamped and rec_rev < audit_rev:
                    stamp_reconciled = True
                up_to_date = bool(rec_stamped and rec_rev >= audit_rev and report_file_ok)
                if waited_canonical and up_to_date:
                    return True
                if waited_canonical and waited_failed_rev is not None and waited_failed_rev == audit_rev:
                    return False
                already_done = (
                    False
                    if force
                    else bool(
                        up_to_date
                        or ((not stamp_reconciled) and hk_stamped and rec_rev >= audit_rev and report_file_ok)
                    )
                )
                ticks_path = Path(audit.base_dir) / day_iso / "ticks.jsonl"
                if already_done or not ticks_path.exists():
                    break
                existing_entry = reconciling_map.get(day_iso)
                if existing_entry is not None:
                    if not stamp_reconciled or _wait_attempt >= 2:
                        break
                    inflight_slot = (
                        existing_entry
                        if isinstance(existing_entry, dict)
                        else {"event": existing_entry, "canonical": True, "failed_rev": None}
                    )
                else:
                    my_ev = threading.Event()
                    my_slot = {
                        "event": my_ev,
                        "canonical": bool(stamp_reconciled),
                        "failed_rev": None,
                    }
                    reconciling_map[day_iso] = my_slot
                    do_reconcile = True
                    break
            if inflight_slot is not None:
                inflight_slot["event"].wait(timeout=180.0)
                waited_canonical = bool(inflight_slot.get("canonical"))
                waited_failed_rev = inflight_slot.get("failed_rev")
        if not do_reconcile:
            return False

        def _snapshot_live_db_under_lock(rev_tag: int) -> Path | None:
            if not (raw_live_db and str(raw_live_db) != ":memory:" and Path(str(raw_live_db)).exists()):
                return None
            try:
                cand_tmp = (
                    Path(audit.base_dir)
                    / day_iso
                    / f".reconcile_live_snap_{os.getpid()}_{id(self)}_{rev_tag}.sqlite"
                )
                cand_tmp.parent.mkdir(parents=True, exist_ok=True)
                src_c = sqlite3.connect(str(raw_live_db), timeout=5.0)
                dst_c = sqlite3.connect(str(cand_tmp), timeout=5.0)
                try:
                    src_c.backup(dst_c)
                    try:
                        dst_c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        dst_c.execute("PRAGMA journal_mode=DELETE")
                    except sqlite3.Error:
                        pass
                finally:
                    dst_c.close()
                    src_c.close()
                return cand_tmp
            except Exception:
                return None

        def _cleanup_tmp_db(tmp_p: Path | None) -> None:
            if tmp_p is None:
                return
            for suf in ("", "-wal", "-shm"):
                try:
                    Path(f"{tmp_p}{suf}").unlink(missing_ok=True)
                except Exception:
                    pass

        final_ok = False
        try:
            for _rev_iter in range(5):
                with (audit_lock_rec if audit_lock_rec is not None else nullcontext()):
                    run_rev, _, _, _ = self._postclose_reconciliation_state(day_iso, audit)
                    tmp_rec_db_path = _snapshot_live_db_under_lock(_rev_iter)
                rep: Any = None
                rec_ok = False
                fail_reason = ""
                try:
                    rep = reconcile_live_day(
                        day_iso,
                        audit_dir=audit.base_dir,
                        live_db_path=(tmp_rec_db_path if tmp_rec_db_path is not None else raw_live_db),
                        fetch_external_minutes=fetch_external_minutes,
                    )
                    rec_file = Path(audit.base_dir) / day_iso / "reconciliation.json"
                    pre_open_exists = (Path(audit.base_dir) / day_iso / "pre_open_db.sqlite").exists()
                    if not isinstance(rep, Mapping):
                        rec_ok = False
                        fail_reason = "invalid_report_return"
                    elif "ok" in rep and rep.get("ok") is not True:
                        rec_ok = False
                        fail_reason = str(rep.get("reason") or "reconcile_returned_ok_false")
                    elif (reconcile_live_day is _REAL_RECONCILE_LIVE_DAY or pre_open_exists) and not rec_file.is_file():
                        rec_ok = False
                        fail_reason = "missing_reconciliation_json"
                    else:
                        rec_ok = True
                except Exception as exc:  # noqa: BLE001
                    rec_ok = False
                    fail_reason = f"exception:{type(exc).__name__}:{exc}"
                finally:
                    _cleanup_tmp_db(tmp_rec_db_path)

                with (audit_lock_rec if audit_lock_rec is not None else nullcontext()):
                    latest_rev, _, _, _ = self._postclose_reconciliation_state(day_iso, audit)
                    if self._postclose_writes_pending(day_iso):
                        return False
                    if latest_rev > run_rev and (stamp_reconciled or rec_ok):
                        # Never stamp a superseded snapshot, even at the retry limit.
                        if _rev_iter < 4:
                            continue
                        rec_ok = False
                        fail_reason = "close_revision_superseded"
                    if rec_ok:
                        if stamp_reconciled and hasattr(self.broker, "set_metadata"):
                            ts_mark = stamp_ts or _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
                            self.broker.set_metadata(rec_key, ts_mark.isoformat(timespec="seconds"))
                            self.broker.set_metadata(rec_rev_key, str(run_rev))
                            poll_verdict_s = ""
                            if isinstance(rep, Mapping):
                                replays_m = rep.get("replays")
                                if isinstance(replays_m, Mapping) and isinstance(replays_m.get("live_poll_replay"), Mapping):
                                    poll_verdict_s = str(replays_m["live_poll_replay"].get("verdict") or "")
                                elif rep.get("verdict"):
                                    poll_verdict_s = str(rep.get("verdict") or "")
                            if poll_verdict_s:
                                self.broker.set_metadata(rec_verdict_key, poll_verdict_s)
                            if hasattr(self.broker, "delete_metadata"):
                                self.broker.delete_metadata(rec_fail_key)
                        final_ok = True
                    else:
                        if stamp_reconciled:
                            if hasattr(self.broker, "delete_metadata"):
                                self.broker.delete_metadata(rec_key)
                                self.broker.delete_metadata(rec_rev_key)
                                self.broker.delete_metadata(hk_key)
                            if hasattr(self.broker, "set_metadata"):
                                ts_fail = _to_cn_naive_dt(replay_time.get() or _dash_cn_now()).isoformat(timespec="seconds")
                                self.broker.set_metadata(
                                    rec_fail_key,
                                    json.dumps(
                                        {"rev": run_rev, "reason": fail_reason, "failed_at": ts_fail},
                                        ensure_ascii=False,
                                    ),
                                )
                        if my_slot is not None:
                            my_slot["failed_rev"] = run_rev
                        final_ok = False
                    break
        finally:
            try:
                with (audit_lock_rec if audit_lock_rec is not None else nullcontext()):
                    reconciling_map = getattr(self, "_reconciling_days", None)
                    if isinstance(reconciling_map, dict) and my_slot is not None and reconciling_map.get(day_iso) is my_slot:
                        reconciling_map.pop(day_iso, None)
            finally:
                if my_ev is not None:
                    my_ev.set()
        return final_ok

    def _run_postclose_account_housekeeping(
        self, trading_date: date, now: datetime
    ) -> dict[str, Any]:
        """Run idempotent post-close account housekeeping decoupled from the 3,053-stock scan.

        Never lowers the 95% scan gate or fabricates signals; ensures expired intraday auto buys,
        official close holding snapshot, EOD equity mark, cash sweep, and live-day reconciliation
        still complete cleanly even if full-market daily K-line feeds are temporarily down.
        """
        day_iso = trading_date.isoformat()
        hk_key = f"postclose_housekeeping:{day_iso}"
        if not is_cn_trading_day(trading_date):
            return {"ran": False, "reason": "non_trading_day"}
        base_now = _to_cn_naive_dt(now)
        if base_now.date() < trading_date or (
            base_now.date() == trading_date and (base_now.hour, base_now.minute) < (15, 5)
        ):
            return {"ran": False, "reason": "before_close_buffer"}
        audit_early = getattr(self, "_live_audit", None)
        audit_lock_hk = getattr(self, "_live_audit_lock", None)
        pending_key = f"postclose_ledger_pending:{day_iso}"
        ledger_done_key = f"postclose_eod_ledger_done:{day_iso}"
        resumed_seal = False
        with (audit_lock_hk if audit_lock_hk is not None else nullcontext()):
            if not self._flush_close_marks(day_iso):
                return {"ran": True, "completed": False, "reconciled": False, "errors": ["close_mark_record_pending"]}
            if hasattr(self.broker, "get_metadata"):
                pending = self.broker.get_metadata(pending_key) or ""
                if pending.startswith("awaiting_receipts:"):
                    # The ledger already includes both equity samples and the
                    # sweep. An interrupted receipt append only needs Step 6.
                    with self.broker.atomic_transaction():
                        self.broker.set_metadata(ledger_done_key, pending.removeprefix("awaiting_receipts:"))
                        self.broker.delete_metadata(pending_key)
                    resumed_seal = True
        reconcile_req_early = bool(
            audit_early is not None and (Path(audit_early.base_dir) / day_iso / "ticks.jsonl").exists()
        )
        _a_rev_e, _r_rev_e, _r_st_e, _r_file_e = self._postclose_reconciliation_state(day_iso, audit_early)
        reconcile_up_to_date_early = bool(
            (not reconcile_req_early) or (_r_st_e and _r_rev_e >= _a_rev_e and _r_file_e)
        )
        if (
            hasattr(self.broker, "get_metadata")
            and self.broker.get_metadata(hk_key) is not None
            and reconcile_up_to_date_early and not self._postclose_writes_pending(day_iso)
        ):
            return {"ran": False, "reason": "already_done"}

        out: dict[str, Any] = {
            "ran": True,
            "trading_date": day_iso,
            "expired_orders": 0,
            "marks_ok": True,
            "expired_ok": False,
            "sweep_ok": False,
            "snapshot_ok": False,
            "equity_ok": False,
            "reconciled": False,
            "errors": [],
        }
        # 1. Refresh official closing display marks across ALL providers until every held symbol
        #    has an actual verified >=15:00:00 post-close quote landed in the ledger.
        live_wall_now = _to_cn_naive_dt(_dash_cn_now())
        is_live_clock = (
            base_now.date() == live_wall_now.date()
            and abs((live_wall_now - base_now).total_seconds()) < 180.0
        )

        def _next_hk_ts(prev_ts: datetime) -> datetime:
            min_ts = prev_ts.replace(microsecond=0) + timedelta(seconds=1)
            if is_live_clock:
                return max(min_ts, _dash_cn_now().replace(tzinfo=None, microsecond=0))
            return min_ts

        ledger_already_done = bool(
            hasattr(self.broker, "get_metadata")
            and self.broker.get_metadata(ledger_done_key) is not None
        )
        # A suspended holding still lacks an official close. Finish the
        # interrupted report first, then allow later polls to fetch its mark.
        suspended_seal = bool(
            ledger_already_done and self.broker.get_metadata(f"postclose_fallback_eod_equity:{day_iso}")
            and not self._all_held_positions_marked_at_close(trading_date)
        )
        if suspended_seal and not resumed_seal:
            ledger_already_done = False
        if not ledger_already_done and hasattr(self.broker, "set_metadata"):
            with (audit_lock_hk if audit_lock_hk is not None else nullcontext()):
                self.broker.set_metadata(pending_key, base_now.isoformat())
                if (
                    _r_st_e and hasattr(self.broker, "delete_metadata")
                    and self.broker.get_metadata(f"postclose_fallback_eod_equity:{day_iso}") is None
                ):
                    # A pre-existing report from an interrupted, incomplete ledger
                    # cannot certify this run's first successful accrual.
                    self.broker.delete_metadata(f"postclose_reconciled:{day_iso}")
                    self.broker.delete_metadata(f"postclose_reconciled_rev:{day_iso}")
            self._seal_close_inputs(day_iso, base_now)
        mark_now = base_now
        collected_qs: dict[str, RealtimeQuote] = {}
        if ledger_already_done:
            out["marks_ok"] = not suspended_seal
            out["expired_ok"] = True
            out["sweep_ok"] = True
            out["snapshot_ok"] = True
            out["equity_ok"] = True
            eod_ts = _next_hk_ts(base_now)
            late_suspended_fallback = suspended_seal
        else:
            if base_now.date() == trading_date and hasattr(self.broker, "position_symbols"):
                pos_syms = list(self.broker.position_symbols())
                if pos_syms:
                    remaining = list(pos_syms)
                    for prov in (
                        getattr(self, "realtime_provider", None),
                        getattr(self, "display_realtime_provider", None),
                    ):
                        if prov is None or not hasattr(prov, "fetch_many") or not remaining:
                            continue
                        try:
                            try:
                                qs = prov.fetch_many(remaining, force=True)
                            except TypeError:
                                qs = prov.fetch_many(remaining)
                            if is_live_clock:
                                mark_now = max(mark_now, _dash_cn_now().replace(tzinfo=None))
                            if qs:
                                for k, v in qs.items():
                                    if k not in collected_qs and valid_close_mark(self.broker, v, mark_now):
                                        collected_qs[k] = v
                                remaining = [s for s in pos_syms if s not in collected_qs]
                        except Exception:
                            continue
                    if collected_qs:
                        hk_audit = getattr(self, "_live_audit", None)
                        audit_lock_hk = getattr(self, "_live_audit_lock", None)
                        with (audit_lock_hk if audit_lock_hk is not None else nullcontext()):
                            hk_audit_ready = bool(
                                hk_audit is not None
                                and (hk_audit.day_dir(day_iso) / "pre_open_db.sqlite").exists()
                            )
                            if hk_audit_ready:
                                self._apply_audited_close_marks(
                                    day_iso, collected_qs, start_now=base_now, post_now=mark_now,
                                    realtime=False,
                                )
                            else:
                                DashboardApplication._apply_causal_display_marks(self, collected_qs, now=mark_now)
                    # Verify from persisted positions table that EVERY held symbol truly landed an official
                    # >=15:00:00 `price_marked_at` (NEVER strategy metadata `updated_at`) on `trading_date`!
                    unverified: list[str] = []
                    if hasattr(self.broker, "dashboard_state"):
                        pos_by_sym = {
                            str(p["symbol"]): p
                            for p in (self.broker.dashboard_state().get("positions") or [])
                        }
                        for sym in pos_syms:
                            p_row = pos_by_sym.get(sym)
                            mark_src_p = str((p_row or {}).get("price_mark_source") or "").strip().lower()
                            upd_raw = str(
                                (p_row or {}).get("price_marked_at")
                                or (p_row or {}).get("updated_at")
                                or ""
                            )
                            upd_ok = False
                            if upd_raw and mark_src_p != "legacy_backfill":
                                u_dt = _parse_cn_naive_dt(upd_raw)
                                upd_ok = bool(
                                    u_dt is not None
                                    and u_dt.date() == trading_date
                                    and (u_dt.hour, u_dt.minute, u_dt.second) >= (15, 0, 0)
                                )
                            if not upd_ok:
                                unverified.append(sym)
                    else:
                        unverified = list(remaining)
                    if unverified:
                        out["marks_ok"] = False
                        out["errors"].append(f"missing_close_marks:{','.join(unverified)}")
            elif base_now.date() > trading_date and hasattr(self.broker, "position_symbols"):
                if (
                    list(self.broker.position_symbols())
                    and not DashboardApplication._all_held_positions_marked_at_close(self, trading_date)
                ):
                    out["marks_ok"] = False
                    out["errors"].append("missing_close_marks:after_midnight")
            # 2. Expire intraday AUTO_SIGNAL orders at 15:00 cutoff (manual orders untouched).
            try:
                if hasattr(self.broker, "expire_pending_auto_signals"):
                    out["expired_orders"] = int(
                        self.broker.expire_pending_auto_signals(
                            datetime.combine(trading_date, dt_time(15, 0))
                        )
                        or 0
                    )
                out["expired_ok"] = True
            except Exception as exc:  # noqa: BLE001
                out["errors"].append(f"expire_orders:{readable_error(exc)}")
            # 2b. Record pre-sweep closing equity snapshot ONLY once closing marks are verified,
            #     with strictly monotonic timestamps: pre_sweep_ts < sweep_ts < eod_ts!
            pre_sweep_ts = (
                max(mark_now.replace(microsecond=0), _dash_cn_now().replace(tzinfo=None, microsecond=0))
                if is_live_clock
                else mark_now.replace(microsecond=0)
            )
            late_suspended_fallback = bool(
                (not out["marks_ok"])
                and (base_now.date() > trading_date or (base_now.hour, base_now.minute) >= (15, 25))
            )
            fb_eq_key = f"postclose_fallback_eod_equity:{day_iso}"
            fb_not_done = (
                not hasattr(self.broker, "get_metadata")
                or self.broker.get_metadata(fb_eq_key) is None
            )
            if out["marks_ok"] or (late_suspended_fallback and fb_not_done):
                try:
                    if hasattr(self.broker, "record_intraday_equity"):
                        if self.broker.record_intraday_equity(
                            pre_sweep_ts, min_interval_seconds=0, allow_off_hours=True
                        ) is False:
                            out["errors"].append("pre_sweep_equity:not_recorded")
                            out["completed"] = False
                            return out
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append(f"pre_sweep_equity:{readable_error(exc)}")
                    out["completed"] = False
                    return out
            # 3. Idempotent cash sweep accrual for trading_date (wait for verified close marks during
            #    15:05-15:24 so transient mark delays don't precede Step 2b; fall through >=15:25 for suspended stocks).
            sweep_ts = _next_hk_ts(pre_sweep_ts)
            if out["marks_ok"] or late_suspended_fallback:
                try:
                    try:
                        self._apply_post_close_cash_sweep(trading_date, now=sweep_ts)
                    except TypeError:
                        self._apply_post_close_cash_sweep(trading_date)
                    out["sweep_ok"] = True
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append(f"cash_sweep:{readable_error(exc)}")
            # 4. Official close holding snapshot (required for record-date dividends & ex-div stop checks).
            # R13-C5: Once `late_suspended_fallback` (>= 15:25) is active, seal `phase="close"` so active
            # holdings retain their >=15:00 official marks and genuinely all-day suspended holdings carry
            # forward prior close cleanly (`holding_snapshot_meta:{day_iso}:close` + `snapshot_ok=True`).
            if hasattr(self.broker, "record_holding_snapshot"):
                try:
                    close_snap_meta_key = f"holding_snapshot_meta:{day_iso}:close"
                    already_has_close_snap = bool(
                        hasattr(self.broker, "get_metadata")
                        and self.broker.get_metadata(close_snap_meta_key) is not None
                    )
                    seal_close_eod = bool(out["marks_ok"] or late_suspended_fallback)
                    snap_phase_eod = "close" if seal_close_eod else "preopen"
                    if out["marks_ok"] or (not late_suspended_fallback) or (not already_has_close_snap) or bool(collected_qs):
                        try:
                            self.broker.record_holding_snapshot(
                                trading_date,
                                phase=snap_phase_eod,
                                recorded_at=sweep_ts,
                                allow_same_day_refresh=True,
                                verify_close_marks=bool(snap_phase_eod == "close"),
                            )
                        except TypeError:
                            self.broker.record_holding_snapshot(
                                trading_date,
                                phase=snap_phase_eod,
                                recorded_at=sweep_ts,
                                allow_same_day_refresh=True,
                            )
                    if hasattr(self.broker, "get_metadata"):
                        out["snapshot_ok"] = bool(
                            seal_close_eod
                            and self.broker.get_metadata(close_snap_meta_key) is not None
                        )
                    else:
                        out["snapshot_ok"] = bool(seal_close_eod and base_now.date() == trading_date)
                except Exception as exc:  # noqa: BLE001
                    err_msg = f"收盘持仓快照写入失败：{readable_error(exc)}"
                    out["errors"].append(err_msg)
                    try:
                        self.broker.log_event("WARNING", "CORP_ACTION", err_msg)
                    except Exception:
                        pass
            else:
                out["snapshot_ok"] = True
            # 5. Record post-close equity snapshot ONLY once close marks are verified (or ONCE after 15:25
            #    for genuinely all-day suspended holdings, preventing unbounded 30s equity_snapshots pollution).
            eod_ts = _next_hk_ts(sweep_ts)
            fb_eq_key = f"postclose_fallback_eod_equity:{day_iso}"
            if out["marks_ok"] or (
                late_suspended_fallback
                and (not hasattr(self.broker, "get_metadata") or self.broker.get_metadata(fb_eq_key) is None)
            ):
                try:
                    if hasattr(self.broker, "record_intraday_equity"):
                        out["equity_ok"] = bool(
                            self.broker.record_intraday_equity(
                                eod_ts, min_interval_seconds=0, allow_off_hours=True
                            )
                        )
                        if late_suspended_fallback and out["equity_ok"] and hasattr(self.broker, "set_metadata"):
                            self.broker.set_metadata(fb_eq_key, eod_ts.isoformat(timespec="seconds"))
                    else:
                        out["equity_ok"] = True
                except Exception as exc:  # noqa: BLE001
                    out["errors"].append(f"eod_equity:{readable_error(exc)}")
            elif late_suspended_fallback and not fb_not_done:
                out["equity_ok"] = True
            # G03/G04: never publish/reuse a report before the ledger and its close
            # receipts are ready. Mark the incomplete phase durably across restarts.
            with (audit_lock_hk if audit_lock_hk is not None else nullcontext()):
                if not (
                    (out["marks_ok"] or late_suspended_fallback)
                    and out["expired_ok"] and out["sweep_ok"] and out["snapshot_ok"] and out["equity_ok"]
                ):
                    out["completed"] = False
                    return out
                if (hasattr(self.broker, "get_metadata")
                        and self.broker.get_metadata(f"postclose_marks_pending:{day_iso}") is not None):
                    self.broker.set_metadata(pending_key, "awaiting_receipts:" + eod_ts.isoformat(timespec="seconds"))
                    out["completed"] = False
                    return out
                with (self.broker.atomic_transaction() if hasattr(self.broker, "atomic_transaction") else nullcontext()):
                    if out["marks_ok"] and hasattr(self.broker, "set_metadata"):
                        self.broker.set_metadata(ledger_done_key, eod_ts.isoformat(timespec="seconds"))
                    if hasattr(self.broker, "delete_metadata"):
                        self.broker.delete_metadata(pending_key)
        # 6. Canonical 3-way live reconciliation ONLY once marks_ok (or once >=15:25).
        # R14-C2 + R37-A7 + F18: When `ticks.jsonl` exists for `day_iso`, do NOT mark housekeeping
        # `completed=True` or stamp `postclose_housekeeping:{day_iso}` if reconciliation failed,
        # returned `ok=False`, left no `reconciliation.json`, or lags `postclose_audit_rev` —
        # subsequent maintenance ticks skip idempotent Steps 1-5 (via `postclose_eod_ledger_done`)
        # and retry ONLY reconciliation until it succeeds on the latest close-mark revision!
        audit = getattr(self, "_live_audit", None)
        reconcile_required = bool(
            audit is not None and (Path(audit.base_dir) / day_iso / "ticks.jsonl").exists()
        )
        _a_rev_s6, _r_rev_s6, _r_st_s6, _r_file_s6 = self._postclose_reconciliation_state(day_iso, audit)
        rec_up_to_date = bool(_r_st_s6 and _r_rev_s6 >= _a_rev_s6 and _r_file_s6)
        reconcile_satisfied = bool((not reconcile_required) or rec_up_to_date)
        if audit is not None and (not rec_up_to_date) and (out["marks_ok"] or late_suspended_fallback):
            if self._run_singleflight_reconciliation(
                day_iso,
                stamp_reconciled=True,
                stamp_ts=eod_ts,
                force=bool(_r_st_s6 and (_r_rev_s6 < _a_rev_s6 or not _r_file_s6)),
            ):
                out["reconciled"] = True
                reconcile_satisfied = True
                if hasattr(self.broker, "get_metadata"):
                    out["reconcile_verdict"] = self.broker.get_metadata(
                        f"postclose_reconciled_verdict:{day_iso}"
                    )
            elif reconcile_required:
                out["errors"].append("postclose_reconciliation_pending")
        ledger_ok = bool(
            out["marks_ok"]
            and out["expired_ok"]
            and out["sweep_ok"]
            and out["snapshot_ok"]
            and out["equity_ok"]
        )
        all_critical_ok = bool(ledger_ok and reconcile_satisfied and not self._postclose_writes_pending(day_iso))
        out["completed"] = all_critical_ok
        if all_critical_ok and hasattr(self.broker, "set_metadata"):
            self.broker.set_metadata(hk_key, eod_ts.isoformat(timespec="seconds"))
            try:
                self.broker.log_event(
                    "INFO",
                    "ACCOUNT",
                    f"{day_iso} 盘后独立账户收尾完成（清理过期自动单 {out['expired_orders']} 笔、"
                    f"收盘持仓快照与日末净值已归档，与全市场扫描解耦）",
                )
            except Exception:
                pass
        return out

    def _account_maintenance_tick(self, now: datetime | None = None) -> bool:
        """Decoupled account/CA/unlocked-exit/F5-ref/postclose maintenance tick (R29-B4).

        Scheduled independently from `"日K检查"` so A500 outages or full-market scan backoff
        can NEVER throttle corporate-action syncs, 09:25 ex-date reconciliation, unlocked
        bonus exits, or 15:05 post-close account housekeeping!
        """
        if now is None:
            now = _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
        else:
            now = _to_cn_naive_dt(now)
        day_iso = now.date().isoformat()
        trading_today = is_cn_trading_day(now.date())
        checkpoint = _scheduled_strategy_checkpoint(now)
        DashboardApplication._recover_previous_close_marks(self, now)
        # N20 + R7-C6: Before/during trading sessions, materialize any prior-day unlocked auto-exit intents
        # (e.g. bonus shares that unlocked today) into PENDING MARKET sell orders ahead of first tick,
        # skipping the [15:00:00, postclose_housekeeping_done) audit gap!
        in_pc_audit_gap = self._in_postclose_audit_gap(day_iso, now)
        if trading_today and not in_pc_audit_gap and hasattr(self.broker, "reconcile_unlocked_exit_intents"):
            try:
                audit_lock_mc = getattr(self, "_live_audit_lock", None)
                with (audit_lock_mc if audit_lock_mc is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_mc_rec, now_mc_rec_cn):
                        mc_rec_day_iso = now_mc_rec_cn.date().isoformat()
                        if not self._in_postclose_audit_gap(mc_rec_day_iso, now_mc_rec):
                            pre_audit_mc = (
                                self._capture_live_audit_pre_external(mc_rec_day_iso)
                                if now_mc_rec_cn.hour < 15
                                else None
                            )
                            reconciled_mc = self.broker.reconcile_unlocked_exit_intents(now_mc_rec_cn.date())
                            if reconciled_mc and now_mc_rec_cn.hour < 15:
                                self._record_live_audit_external_action(
                                    "reconcile_unlocked_exit_intents",
                                    {"trading_date": mc_rec_day_iso},
                                    occurred_at=now_mc_rec,
                                    pre_state=pre_audit_mc,
                                )
            except Exception:
                pass
        # Run corporate-action sync/retry and post-close account housekeeping BEFORE scan running/backoff
        # checks so full-market scan retries NEVER starve dividend verification or EOD account closure!
        # R7-C6: Gate intraday CA retries out of the [15:00:00, postclose_housekeeping_done) gap so CA
        # mutations never alter cash/orders between 15:00:00 and `close_snap`, and serialize ALL
        # broker-mutating CA syncs / order adjustments under `_live_audit_lock` with atomic CA flush!
        if (
            getattr(self, "_corporate_actions_enabled", False)
            and trading_today
            and not in_pc_audit_gap
            and (checkpoint in ("preopen", "postclose") or (now.hour, now.minute) >= (9, 10))
        ):
            ca_check_key = f"corp_actions_checked:{day_iso}"
            pending_retry_syms = self._load_ca_retry_symbols(day_iso)
            audit_lock_ca_mc = getattr(self, "_live_audit_lock", None)
            # R29-B5: Bypass global `_ca_retry_after` cooldown immediately when an urgent new
            # symbol or bumped `corp_action_retry_ver` arrives (e.g. intraday `exchange_prev_close_conflict`),
            # OR when crossing `09:25` after a pre-09:25 cooldown!
            cur_retry_vers_chk = (
                self.broker.ca_retry_versions_snapshot(day_iso)
                if hasattr(self.broker, "ca_retry_versions_snapshot")
                else {}
            )
            last_seen_day = getattr(self, "_ca_retry_seen_day", None)
            last_seen_syms = set(getattr(self, "_ca_retry_seen_syms", ()) or ()) if last_seen_day == day_iso else set()
            last_seen_vers = dict(getattr(self, "_ca_retry_seen_vers", {}) or {}) if last_seen_day == day_iso else {}
            urgent_new_ca_retry = bool(
                any(s not in last_seen_syms for s in pending_retry_syms)
                or any(
                    int(cur_retry_vers_chk.get(s, 0)) > int(last_seen_vers.get(s, 0))
                    for s in pending_retry_syms
                )
            )
            crossed_0925_after_cooldown = bool(
                (now.hour, now.minute) >= (9, 25)
                and bool(getattr(self, "_ca_retry_armed_pre_0925", False))
            )
            if (
                time.monotonic() >= float(getattr(self, "_ca_retry_after", 0.0))
                or urgent_new_ca_retry
                or crossed_0925_after_cooldown
            ):
                self._ca_retry_seen_day = day_iso
                self._ca_retry_seen_syms = set(pending_retry_syms)
                self._ca_retry_seen_vers = dict(cur_retry_vers_chk)
                self._ca_retry_armed_pre_0925 = False
                # Never seal an official 'close' holding snapshot inside CA sync; official 'close'
                # snapshots are exclusively sealed after finalized 15:00 closing marks!
                snap_phase = "preopen"
                if self.broker.get_metadata(ca_check_key) is None:
                    pre_sync_vers = (
                        self.broker.ca_retry_versions_snapshot(day_iso)
                        if hasattr(self.broker, "ca_retry_versions_snapshot")
                        else None
                    )
                    try:
                        # C18: Supply same-day exchange `previous_close` whenever >= 09:25 so
                        # ex-date orders are reconciled with real exchange reference immediately.
                        ex_ref_full: dict[str, float] = {}
                        if (now.hour, now.minute) >= (9, 25) and hasattr(self.broker, "dashboard_state"):
                            st_ca = self.broker.dashboard_state()
                            cand_syms_ca = {
                                str(o.get("symbol") or "")
                                for o in (st_ca.get("orders") or [])
                                if str(o.get("status") or "") in ("NEW", "PENDING")
                            } | {str(p.get("symbol") or "") for p in (st_ca.get("positions") or [])}
                            ex_ref_full = self._fetch_same_day_ex_ref_map(cand_syms_ca, now.date())
                        # R8-C2 + R9-C4: Prefetch corporate actions over HTTP OUTSIDE `_live_audit_lock`,
                        # capturing the exact snapshotted `prefetched_syms_full` so concurrently added
                        # symbols never trigger synthetic fetch errors or poison metadata!
                        prefetched_full_ca = self._prefetch_corporate_actions_for_sync(now.date())
                        with (audit_lock_ca_mc if audit_lock_ca_mc is not None else nullcontext()):
                            now_ca_full = replay_time.get() or _dash_cn_now()
                            now_ca_full_cn = _to_cn_naive_dt(now_ca_full)
                            if not self._in_postclose_audit_gap(day_iso, now_ca_full):
                                pre_ca_full = (
                                    self._capture_live_audit_pre_external(day_iso)
                                    if (
                                        now_ca_full_cn.date().isoformat() == day_iso
                                        and now_ca_full_cn.hour < 15
                                    )
                                    else None
                                )
                                pin_tok_full = (
                                    replay_time.set(now_ca_full_cn)
                                    if (
                                        replay_time.get() is None
                                        and now_ca_full_cn.date().isoformat() == day_iso
                                        and now_ca_full_cn.hour < 15
                                    )
                                    else None
                                )
                                try:
                                    ca_full_kwargs: dict[str, Any] = {
                                        "snapshot_phase": snap_phase,
                                        "ex_ref_price_map": ex_ref_full or None,
                                        "retry_versions_snapshot": pre_sync_vers,
                                    }
                                    prefetched_syms_full: list[str] | None = None
                                    if prefetched_full_ca is not None:
                                        ca_full_kwargs["fetcher"] = prefetched_full_ca[0]
                                        prefetched_syms_full = prefetched_full_ca[1]
                                        ca_full_kwargs["symbols"] = prefetched_syms_full
                                    try:
                                        ca_res = sync_broker_corporate_actions(
                                            self.broker,
                                            now.date(),
                                            **ca_full_kwargs,
                                        )
                                    except TypeError:
                                        ca_full_kwargs.pop("retry_versions_snapshot", None)
                                        ca_res = sync_broker_corporate_actions(
                                            self.broker,
                                            now.date(),
                                            **ca_full_kwargs,
                                        )
                                    unchecked_new_syms: list[str] = []
                                    if prefetched_syms_full is not None:
                                        prefetched_set = set(prefetched_syms_full)
                                        if hasattr(self.broker, "recent_corporate_action_symbols"):
                                            cur_all_syms = {
                                                normalize_symbol(str(s))[-6:]
                                                for s in (
                                                    self.broker.recent_corporate_action_symbols(now.date())
                                                    or ()
                                                )
                                                if normalize_symbol(str(s))
                                            }
                                        else:
                                            st_post_ca = (
                                                self.broker.dashboard_state()
                                                if hasattr(self.broker, "dashboard_state")
                                                else {}
                                            )
                                            cur_all_syms = {
                                                normalize_symbol(str(p.get("symbol") or ""))[-6:]
                                                for p in (st_post_ca.get("positions") or ())
                                                if normalize_symbol(str(p.get("symbol") or ""))
                                            }
                                        for s_new in sorted(cur_all_syms - prefetched_set):
                                            checked_ok_v = (
                                                self.broker.get_metadata(
                                                    f"corp_action_checked_ok:{s_new}:{day_iso}"
                                                )
                                                if hasattr(self.broker, "get_metadata")
                                                else None
                                            )
                                            if not checked_ok_v:
                                                unchecked_new_syms.append(s_new)
                                    unverified_due = list(ca_res.get("unverified_due_symbols") or [])
                                    ver_adv_full = list(ca_res.get("retry_version_advanced_symbols") or [])
                                    no_sync_issues = bool(
                                        not ca_res.get("errors")
                                        and not int(ca_res.get("unconfirmed_dates_count") or 0)
                                        and not unverified_due
                                        and not ver_adv_full
                                    )
                                    if no_sync_issues:
                                        # C03: Atomically subtract ONLY symbols verified whose retry version did not advance!
                                        checked_ok_syms = list(ca_res.get("checked_symbols") or [])
                                        if checked_ok_syms:
                                            if hasattr(self.broker, "remove_ca_retry_symbols"):
                                                try:
                                                    self.broker.remove_ca_retry_symbols(
                                                        day_iso, checked_ok_syms, snapshot_versions=pre_sync_vers
                                                    )
                                                except TypeError:
                                                    self.broker.remove_ca_retry_symbols(day_iso, checked_ok_syms)
                                            elif pending_retry_syms:
                                                cur_r = set(self._load_ca_retry_symbols(day_iso))
                                                self._save_ca_retry_symbols(day_iso, sorted(cur_r - set(checked_ok_syms)))
                                        if unchecked_new_syms:
                                            cur_new_r = set(self._load_ca_retry_symbols(day_iso))
                                            cur_new_r.update(unchecked_new_syms)
                                            self._save_ca_retry_symbols(day_iso, sorted(cur_new_r))
                                        else:
                                            self.broker.set_metadata(
                                                ca_check_key, now_ca_full_cn.isoformat(timespec="seconds")
                                            )
                                    else:
                                        cur_u = set(self._load_ca_retry_symbols(day_iso))
                                        if unverified_due:
                                            cur_u.update(normalize_symbol(str(s))[-6:] for s in unverified_due if str(s).strip())
                                        if unchecked_new_syms:
                                            cur_u.update(unchecked_new_syms)
                                        if unverified_due or unchecked_new_syms:
                                            self._save_ca_retry_symbols(day_iso, sorted(cur_u))
                                        # R29-B5: Use 60s retry (not 300s) for errors/unverified_due/version-advance!
                                        urgent_full_retry = bool(
                                            ca_res.get("errors") or unverified_due or ver_adv_full
                                        )
                                        self._ca_retry_after = time.monotonic() + (
                                            60.0 if urgent_full_retry else 300.0
                                        )
                                        self._ca_retry_armed_pre_0925 = (now.hour, now.minute) < (9, 25)
                                        self._ca_retry_seen_day = day_iso
                                        self._ca_retry_seen_syms = set(self._load_ca_retry_symbols(day_iso))
                                        self._ca_retry_seen_vers = (
                                            self.broker.ca_retry_versions_snapshot(day_iso)
                                            if hasattr(self.broker, "ca_retry_versions_snapshot")
                                            else {}
                                        )
                                finally:
                                    if pin_tok_full is not None:
                                        replay_time.reset(pin_tok_full)
                                    self._flush_live_audit_ca_sync(
                                        day_iso,
                                        occurred_at=now_ca_full_cn,
                                        pre_state=pre_ca_full,
                                    )
                    except Exception:
                        self._ca_retry_after = time.monotonic() + 300.0
                elif pending_retry_syms:
                    pre_sync_vers = (
                        self.broker.ca_retry_versions_snapshot(day_iso)
                        if hasattr(self.broker, "ca_retry_versions_snapshot")
                        else None
                    )
                    try:
                        ex_ref_retry = (
                            self._fetch_same_day_ex_ref_map(pending_retry_syms, now.date())
                            if (now.hour, now.minute) >= (9, 25)
                            else {}
                        )
                        # R8-C2: Prefetch retry symbols over HTTP OUTSIDE `_live_audit_lock`.
                        prefetched_retry_ca = self._prefetch_corporate_actions_for_sync(
                            now.date(), symbols=pending_retry_syms
                        )
                        with (audit_lock_ca_mc if audit_lock_ca_mc is not None else nullcontext()):
                            now_ca_ret = replay_time.get() or _dash_cn_now()
                            now_ca_ret_cn = _to_cn_naive_dt(now_ca_ret)
                            if not self._in_postclose_audit_gap(day_iso, now_ca_ret):
                                pre_ca_ret = (
                                    self._capture_live_audit_pre_external(day_iso)
                                    if (
                                        now_ca_ret_cn.date().isoformat() == day_iso
                                        and now_ca_ret_cn.hour < 15
                                    )
                                    else None
                                )
                                pin_tok_ret = (
                                    replay_time.set(now_ca_ret_cn)
                                    if (
                                        replay_time.get() is None
                                        and now_ca_ret_cn.date().isoformat() == day_iso
                                        and now_ca_ret_cn.hour < 15
                                    )
                                    else None
                                )
                                try:
                                    ca_ret_kwargs: dict[str, Any] = {
                                        "snapshot_phase": snap_phase,
                                        "symbols": pending_retry_syms,
                                        "ex_ref_price_map": ex_ref_retry or None,
                                        "retry_versions_snapshot": pre_sync_vers,
                                    }
                                    if prefetched_retry_ca is not None:
                                        ca_ret_kwargs["fetcher"] = prefetched_retry_ca[0]
                                    try:
                                        ca_res = sync_broker_corporate_actions(
                                            self.broker,
                                            now.date(),
                                            **ca_ret_kwargs,
                                        )
                                    except TypeError:
                                        ca_ret_kwargs.pop("retry_versions_snapshot", None)
                                        ca_res = sync_broker_corporate_actions(
                                            self.broker,
                                            now.date(),
                                            **ca_ret_kwargs,
                                        )
                                    unverified_due_r = list(ca_res.get("unverified_due_symbols") or [])
                                    unconf_r = list(ca_res.get("unconfirmed_date_symbols") or [])
                                    ver_adv_r = list(ca_res.get("retry_version_advanced_symbols") or [])
                                    keep_retry_r = set(unverified_due_r) | set(unconf_r) | set(ver_adv_r)
                                    if not ca_res.get("errors") and not keep_retry_r:
                                        if hasattr(self.broker, "remove_ca_retry_symbols"):
                                            try:
                                                self.broker.remove_ca_retry_symbols(
                                                    day_iso, pending_retry_syms, snapshot_versions=pre_sync_vers
                                                )
                                            except TypeError:
                                                self.broker.remove_ca_retry_symbols(day_iso, pending_retry_syms)
                                        else:
                                            cur_retries = set(self._load_ca_retry_symbols(day_iso))
                                            self._save_ca_retry_symbols(day_iso, sorted(cur_retries - set(pending_retry_syms)))
                                    else:
                                        if not ca_res.get("errors") and keep_retry_r:
                                            removable_r = [s for s in pending_retry_syms if s not in keep_retry_r]
                                            if removable_r and hasattr(self.broker, "remove_ca_retry_symbols"):
                                                try:
                                                    self.broker.remove_ca_retry_symbols(
                                                        day_iso, removable_r, snapshot_versions=pre_sync_vers
                                                    )
                                                except TypeError:
                                                    self.broker.remove_ca_retry_symbols(day_iso, removable_r)
                                            self._ca_retry_after = time.monotonic() + (
                                                60.0 if (unverified_due_r or ver_adv_r) else 300.0
                                            )
                                        else:
                                            self._ca_retry_after = time.monotonic() + 60.0
                                        self._ca_retry_armed_pre_0925 = (now.hour, now.minute) < (9, 25)
                                        self._ca_retry_seen_day = day_iso
                                        self._ca_retry_seen_syms = set(self._load_ca_retry_symbols(day_iso))
                                        self._ca_retry_seen_vers = (
                                            self.broker.ca_retry_versions_snapshot(day_iso)
                                            if hasattr(self.broker, "ca_retry_versions_snapshot")
                                            else {}
                                        )
                                finally:
                                    if pin_tok_ret is not None:
                                        replay_time.reset(pin_tok_ret)
                                    self._flush_live_audit_ca_sync(
                                        day_iso,
                                        occurred_at=now_ca_ret_cn,
                                        pre_state=pre_ca_ret,
                                    )
                    except Exception:
                        self._ca_retry_after = time.monotonic() + 60.0
            # C18: At >= 09:25, proactively reconcile any provisionally adjusted ex-date auto orders
            # as soon as same-day exchange `previous_close` arrives, even if `corp_actions_checked` is set!
            if (
                (now.hour, now.minute) >= (9, 25)
                and hasattr(self.broker, "unverified_provisional_ex_date_order_symbols")
            ):
                prov_syms = self.broker.unverified_provisional_ex_date_order_symbols(now.date())
                if prov_syms:
                    ex_ref_prov = self._fetch_same_day_ex_ref_map(prov_syms, now.date())
                    if ex_ref_prov:
                        with (audit_lock_ca_mc if audit_lock_ca_mc is not None else nullcontext()):
                            now_ca_prov = replay_time.get() or _dash_cn_now()
                            now_ca_prov_cn = _to_cn_naive_dt(now_ca_prov)
                            if not self._in_postclose_audit_gap(day_iso, now_ca_prov):
                                pre_ca_prov = (
                                    self._capture_live_audit_pre_external(day_iso)
                                    if (
                                        now_ca_prov_cn.date().isoformat() == day_iso
                                        and now_ca_prov_cn.hour < 15
                                    )
                                    else None
                                )
                                pin_tok_prov = (
                                    replay_time.set(now_ca_prov_cn)
                                    if (
                                        replay_time.get() is None
                                        and now_ca_prov_cn.date().isoformat() == day_iso
                                        and now_ca_prov_cn.hour < 15
                                    )
                                    else None
                                )
                                try:
                                    self.broker.adjust_pending_orders_for_applied_corporate_actions(
                                        now.date(), symbols=list(ex_ref_prov.keys()), ex_ref_price_map=ex_ref_prov
                                    )
                                except Exception:
                                    pass
                                finally:
                                    if pin_tok_prov is not None:
                                        replay_time.reset(pin_tok_prov)
                                    self._flush_live_audit_ca_sync(
                                        day_iso,
                                        occurred_at=now_ca_prov_cn,
                                        pre_state=pre_ca_prov,
                                    )
        # Decoupled lightweight 2-ETF preopen f5_reference refresh: ONLY updates daily turnover
        # reference metadata without ever cancelling/queuing orders or overwriting `_defensive_etf_plan`.
        # R15-C2: Guard D-1 (`prev_td_f5`) F5 reference refresh & retry with `not in_pc_audit_gap`
        # and `(now.hour, now.minute) < (15, 0)`; once `>= 15:00` and `not in_pc_audit_gap`, clean up
        # any stale `bear_defensive_etf_plan_retry:{prev_td_iso}` without touching Day D's own key.
        bear_cfg_f5 = getattr(self, "_bear_sleeve_config", None)
        if (
            trading_today
            and bear_cfg_f5 is not None
            and bear_cfg_f5.enable_defensive_etf
            and not in_pc_audit_gap
            and (now.hour, now.minute) >= (9, 5)
            and (now.hour, now.minute) < (15, 0)
            and time.monotonic() >= float(getattr(self, "_f5_ref_retry_after", 0.0))
        ):
            prev_td_f5 = prev_cn_trading_day(now.date())
            prev_td_iso = prev_td_f5.isoformat()
            raw_f5_ref = self.broker.get_metadata("f5_reference")
            cur_f5_date = ""
            cur_f5_amounts: dict[str, Any] = {}
            if raw_f5_ref:
                try:
                    parsed_f5 = json.loads(raw_f5_ref)
                    cur_f5_date = str(parsed_f5.get("date") or "")
                    if isinstance(parsed_f5.get("amounts"), dict):
                        cur_f5_amounts = parsed_f5["amounts"]
                except Exception:
                    cur_f5_date = ""
                    cur_f5_amounts = {}
            etf_syms_f5 = tuple(self._bear_sleeve_config.defensive_etf_symbols)
            needs_f5_ref = cur_f5_date < prev_td_iso or (
                cur_f5_date == prev_td_iso
                and any(
                    float(cur_f5_amounts.get(s) or 0.0) <= 0.0 for s in etf_syms_f5
                )
            )
            if needs_f5_ref:
                try:
                    ref_res = self._refresh_defensive_etf_reference_only(prev_td_f5)
                    if ref_res.get("missing_symbols"):
                        self._f5_ref_retry_after = time.monotonic() + 120.0
                    else:
                        self._f5_ref_retry_after = 0.0
                except Exception:
                    self._f5_ref_retry_after = time.monotonic() + 120.0
            # B03: When the earlier scan failed to form an F5 rebalance plan due to missing/short
            # ETF daily bars, recompute & queue it once ETF data recovers (even after preopen done)!
            f5_retry_key = f"bear_defensive_etf_plan_retry:{prev_td_iso}"
            raw_f5_retry = (
                self.broker.get_metadata(f5_retry_key)
                if hasattr(self.broker, "get_metadata")
                else None
            )
            if raw_f5_retry and time.monotonic() >= float(getattr(self, "_f5_ref_retry_after", 0.0)):
                eff_r_f5 = _effective_execution_strategy(self._portfolio_route)
                in_bear_f5 = (
                    (
                        self.active_strategy == STRICT_SINGLE_CASH_GATE
                        and eff_r_f5 == BEAR_CASH_SLEEVE
                    )
                    or self.active_strategy == BEAR_CASH_SLEEVE
                )
                acct_f5 = self.broker.dashboard_state()["account"]
                strict_sw_f5 = bool(self.broker.get_settings().get("strict_switch_protection", True))
                route_ok_f5 = (
                    self.active_strategy != STRICT_SINGLE_CASH_GATE
                    or self.broker.entry_route_ready(eff_r_f5, strict=strict_sw_f5)
                )
                if in_bear_f5 and bool(acct_f5.get("auto_enabled")) and route_ok_f5:
                    try:
                        retry_plan = self._run_bear_defensive_etf_rebalance(
                            prev_td_f5,
                            in_bear_window=True,
                            should_queue=True,
                            require_live_auto=True,
                            is_prev_day_retry=True,
                            expected_retry=raw_f5_retry,
                        )
                        if retry_plan.get("failed_symbols"):
                            self._f5_ref_retry_after = time.monotonic() + 120.0
                    except Exception:
                        self._f5_ref_retry_after = time.monotonic() + 120.0
                elif not in_bear_f5 and hasattr(self.broker, "delete_metadata"):
                    self.broker.delete_metadata(f5_retry_key)
        elif (
            trading_today
            and not in_pc_audit_gap
            and (now.hour, now.minute) >= (15, 0)
            and hasattr(self.broker, "get_metadata")
            and hasattr(self.broker, "delete_metadata")
        ):
            stale_prev_f5_key = (
                f"bear_defensive_etf_plan_retry:{prev_cn_trading_day(now.date()).isoformat()}"
            )
            if self.broker.get_metadata(stale_prev_f5_key) is not None:
                self.broker.delete_metadata(stale_prev_f5_key)
        # Decouple post-close account housekeeping from full-market scan / A500 outages & backoff,
        # while throttling incomplete retries so all-day suspended stocks never spin every 30s!
        if (
            getattr(self, "_postclose_housekeeping_enabled", True)
            and trading_today
            and (now.hour, now.minute) >= (15, 5)
            and time.monotonic() >= float(getattr(self, "_hk_retry_after", 0.0))
        ):
            hk_res = self._run_postclose_account_housekeeping(now.date(), now)
            if isinstance(hk_res, dict) and hk_res.get("ran") and not hk_res.get("completed"):
                retry_sec = 60.0 if (now.hour, now.minute) < (15, 25) else 900.0
                self._hk_retry_after = time.monotonic() + retry_sec
            elif isinstance(hk_res, dict) and hk_res.get("completed"):
                self._hk_retry_after = 0.0
        return True

    def _market_check_tick(self, *, run_maintenance: bool = True) -> bool:
        now = _to_cn_naive_dt(replay_time.get() or _dash_cn_now())
        checkpoint = _scheduled_strategy_checkpoint(now)
        if run_maintenance:
            self._account_maintenance_tick(now)
        with self._status_lock:
            if self._scan_status["running"] or time.monotonic() < self._scan_retry_at:
                return False
        account = self.broker.dashboard_state()["account"]
        raw_stale_bp = (
            self.broker.get_metadata("scan_board_permissions_stale")
            if hasattr(self.broker, "get_metadata")
            else None
        )
        stale_bp_obj = _json_object(raw_stale_bp) if raw_stale_bp is not None else None
        if isinstance(stale_bp_obj, dict) and (
            "chinext_enabled" in stale_bp_obj or "star_market_enabled" in stale_bp_obj
        ):
            return self.start_scan(
                import_signals=bool(account["auto_enabled"]),
                force_recalculate=True,
                trigger="board_permission_recovery",
            )
        if checkpoint is not None:
            checkpoint_key = f"strategy_scan:{now.date().isoformat()}:{checkpoint}"
            if self.broker.get_metadata(checkpoint_key) is None:
                # Do not mark a checkpoint covered by an unfinished/failed scan.
                return self.start_scan(import_signals=bool(account["auto_enabled"]),
                                       force_recalculate=True, trigger=checkpoint,
                                       schedule_key=checkpoint_key)
        if not account["auto_enabled"]:
            return False
        if self._has_uncommitted_published_scan():
            return self._recover_uncommitted_published_scan(allow_rescan=True)
        saved_scan = self._load_latest_scan()
        saved_size = int(saved_scan.get("universe_size") or 0)
        if saved_size and int(saved_scan.get("analyzed") or 0)/saved_size < .95:
            # Older versions marked partial scans as done. Retry the same
            # session after upgrading rather than waiting for tomorrow's bar.
            return self.start_scan(import_signals=True, force_recalculate=True, trigger="incomplete_retry")
        if self.config.market_regime.enabled and self.config.market_scan.timeframe == "1d":
            with self._status_lock:
                state = dict(self._regime_state)
                refreshed = self._regime_refreshed_at
            if (not state.get("available") or not state.get("date") or refreshed is None
                    or (now-refreshed).total_seconds() > 960):
                raise DataError("A500已收盘行情暂不可用，等待市场状态检查恢复；不会用旧日期生成新信号")
            # The index supplies the same closed-session date. Do not poll an
            # unrelated stock every 30s just to rediscover that unchanged date.
            latest = datetime.fromisoformat(str(state["date"]))
        else:
            latest = self.scanner.latest_closed_bar_time(self.config.market_scan.timeframe)
        previous = self.broker.get_metadata("last_auto_scan_bar")
        prev_dt = _parse_valid_cn_trading_bar_time(previous)
        if previous is not None and prev_dt is None and hasattr(self.broker, "log_event"):
            try:
                self.broker.log_event(
                    "WARNING",
                    "DATA",
                    f"持久化扫描日期元数据损坏({previous!r})，已触发自动修复重扫",
                )
            except Exception:
                pass
        latest_naive = (
            latest.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
            if getattr(latest, "tzinfo", None) is not None
            else latest
        )
        if prev_dt is None or prev_dt < latest_naive:
            self.start_scan(import_signals=True, force_recalculate=True, trigger="new_closed_bar")
        return True

    def _apply_causal_display_marks(
        self,
        quotes: Mapping[str, RealtimeQuote],
        *,
        now: datetime | None = None,
        skip_symbols: set[str] | None = None,
    ) -> None:
        if (
            not quotes
            or not hasattr(self.broker, "position_symbols")
            or not hasattr(self.broker, "mark_to_market")
        ):
            return
        ref_now = _to_cn_naive_dt(now or replay_time.get() or _dash_cn_now())
        # F17: Never mutate live `positions.last_price` during microsecond midday lunch break
        # `(11:30:00.000000, 13:00:00.000000)`, matching `realtime.py` & `live_audit.py`!
        if _is_cn_midday_lunch_break(ref_now):
            return
        # R29-B3: Treat exact `>= 15:00:00.000` as post-close (`matching_open = False`), matching
        # `_realtime_tick` and `live_audit._apply_replay_causal_display_marks`!
        ref_hmsu = (ref_now.hour, ref_now.minute, ref_now.second, ref_now.microsecond)
        matching_open = False if ref_hmsu >= (15, 0, 0, 0) else order_matching_session_open(ref_now)
        trading_ref_day = is_cn_trading_day(ref_now.date())
        position_symbols = set(self.broker.position_symbols())
        skip = skip_symbols or set()
        buckets: dict[str, dict[str, float]] = {}
        src_buckets: dict[str, dict[str, str]] = {}
        for symbol, quote in quotes.items():
            if symbol not in position_symbols or symbol in skip:
                continue
            q_px = _safe_finite_float(getattr(quote, "price", 0.0))
            q_hi = _safe_finite_float(getattr(quote, "high", 0.0))
            q_lo = _safe_finite_float(getattr(quote, "low", 0.0))
            q_prev = _safe_finite_float(getattr(quote, "previous_close", 0.0))
            q_open = _safe_finite_float(getattr(quote, "open", 0.0))
            if not (q_px > 0):
                continue
            if q_hi > 0 and q_lo > 0 and q_hi + 1e-4 < q_lo:
                continue
            if (q_hi > 0 and q_px > q_hi + 1e-4) or (q_lo > 0 and q_px < q_lo - 1e-4):
                continue
            if q_prev > 0 and not _quote_fields_within_band(quote, ref_now.date()):
                continue
            # B04 & Q04: Require positive `previous_close` on Treasury ETF (511010) AND on all
            # post-close official marks so missing-prev_close anomalies can never bypass limits!
            if symbol == "511010":
                if q_prev <= 0:
                    continue
                if abs(q_px / q_prev - 1.0) > 0.025 or (
                    matching_open and q_open > 0 and abs(q_open / q_prev - 1.0) > 0.025
                ):
                    continue
            if (
                not matching_open
                and is_cn_trading_day(ref_now.date())
                and (ref_now.hour, ref_now.minute) >= (15, 0)
                and q_prev <= 0
            ):
                continue
            mark_ts: str | None = None
            raw_recv = getattr(quote, "received_at", None)
            recv_dt = _parse_cn_naive_dt(raw_recv)
            q_vol = _safe_finite_float(getattr(quote, "volume", 0.0))
            if quote.last_trade_time:
                q_dt = _parse_cn_naive_dt(quote.last_trade_time)
                if q_dt is None:
                    continue
                if q_dt > ref_now:
                    continue
                if recv_dt is not None and recv_dt.date() == ref_now.date() and q_dt > recv_dt:
                    continue
                q_hmsu = (q_dt.hour, q_dt.minute, q_dt.second, q_dt.microsecond)
                # R29-B3: Unconditionally reject stale prior-day quotes, zero-volume pre-open
                # virtual ticks, and un-uncrossed closing-auction quotes on CN trading days even
                # when `matching_open` flipped True during a session-open HTTP straddle!
                if trading_ref_day:
                    if q_hmsu < (9, 25, 0, 0) or q_prev <= 0:
                        continue
                    if ref_now.hour >= 15 and not valid_close_mark(self.broker, quote, ref_now):
                        continue
                    if q_dt.date() < ref_now.date() or q_vol <= 0.0:
                        continue
                    if (
                        (14, 57, 0, 0) < q_hmsu < (15, 0, 0, 0)
                        and is_stock_closing_call_auction(q_dt, symbol)
                    ):
                        continue
                if not matching_open:
                    if q_dt.date() < ref_now.date() or q_vol <= 0.0:
                        continue
                    if (
                        trading_ref_day
                        and (ref_now.hour, ref_now.minute) >= (15, 0)
                        and q_hmsu < (15, 0, 0, 0)
                    ):
                        continue
                    if (
                        (14, 57, 0, 0) < q_hmsu < (15, 0, 0, 0)
                        and is_stock_closing_call_auction(q_dt, symbol)
                    ):
                        continue
                mark_ts = q_dt.isoformat(timespec="seconds")
            elif trading_ref_day or not matching_open:
                # R29-B3: Reject undated quotes on CN trading days (and off-hours) so a missing
                # `last_trade_time` never stamps wall-clock `price_marked_at` ahead of real ticks!
                continue
            elif recv_dt is not None:
                mark_ts = min(recv_dt, ref_now).isoformat(timespec="seconds")
            else:
                mark_ts = ref_now.isoformat(timespec="seconds")
            buckets.setdefault(mark_ts, {})[symbol] = q_px
            src_buckets.setdefault(mark_ts, {})[symbol] = str(
                getattr(quote, "source", None) or "realtime_display"
            )
        for mark_ts, valid_prices in sorted(buckets.items()):
            try:
                self.broker.mark_to_market(
                    valid_prices, marked_at=mark_ts, sources=src_buckets.get(mark_ts),
                    **({"close_quotes": quotes} if trading_ref_day and ref_now.hour >= 15 else {}),
                )
            except TypeError:
                self.broker.mark_to_market(valid_prices, marked_at=mark_ts)

    def _expected_closed_trading_window(
        self,
        end_date: date,
        count: int,
        *,
        include_end: bool = True,
        reference_fetches: Mapping[str, Any] | None = None,
        exclude_symbol: str | None = None,
    ) -> list[date]:
        """Derive the exact expected A-share trading-day sequence for daily-MA window verification."""
        if count <= 0:
            return []

        def _cn_calendar_window() -> list[date] | None:
            if not (2024 <= end_date.year <= 2027 and is_cn_trading_day(end_date)):
                return None
            out_cn: list[date] = []
            cur_cn = end_date
            if include_end:
                out_cn.append(cur_cn)
                for _ in range(count - 1):
                    cur_cn = prev_cn_trading_day(cur_cn)
                    out_cn.append(cur_cn)
            else:
                for _ in range(count):
                    cur_cn = prev_cn_trading_day(cur_cn)
                    out_cn.append(cur_cn)
            out_cn.reverse()
            # Only trust CN statutory calendar when the ENTIRE window stays within covered years (2024..2027)
            if out_cn and out_cn[0].year < 2024:
                return None
            return out_cn

        # 1. Check official A500 benchmark bars when loaded and fresh.
        #    For 2024-2027 real CN trading-day feeds (no synthetic weekend dates), defer to the
        #    authoritative CN statutory calendar so a dropped day inside `_a500_bars` can NEVER
        #    trick held-position validation into discarding a complete stock daily series!
        a500_bars = getattr(self, "_a500_bars", ()) or ()
        if a500_bars:
            idx_dates = sorted(
                {
                    b.time.date()
                    for b in a500_bars
                    if getattr(b, "closed", True)
                    and (b.time.date() <= end_date if include_end else b.time.date() < end_date)
                }
            )
            if idx_dates and len(idx_dates) >= count and (not include_end or idx_dates[-1] == end_date):
                window_idx = idx_dates[-count:]
                if all(is_cn_trading_day(d) for d in window_idx):
                    cn_win = _cn_calendar_window()
                    if cn_win is not None:
                        return cn_win
                return window_idx
        # 2. Next check consensus trading dates from other fresh symbols in the scan batch.
        if reference_fetches:
            date_counts: dict[date, int] = {}
            fresh_syms = 0
            excl = normalize_symbol(str(exclude_symbol)) if exclude_symbol else ""
            for raw_s, res_obj in reference_fetches.items():
                if excl and normalize_symbol(str(raw_s)) == excl:
                    continue
                bars = getattr(res_obj, "bars", None) or ()
                if not bars:
                    continue
                s_dates = sorted(
                    {
                        b.time.date()
                        for b in bars
                        if getattr(b, "closed", True)
                        and (b.time.date() <= end_date if include_end else b.time.date() < end_date)
                    }
                )
                if not s_dates or (include_end and s_dates[-1] != end_date):
                    continue
                fresh_syms += 1
                for d in s_dates[-(count + 10):]:
                    date_counts[d] = date_counts.get(d, 0) + 1
            if fresh_syms >= 3:
                thresh = max(2, int(math.ceil(fresh_syms * 0.5)))
                cons_dates = sorted(d for d, c in date_counts.items() if c >= thresh)
                if len(cons_dates) >= count and (not include_end or cons_dates[-1] == end_date):
                    window_cons = cons_dates[-count:]
                    if all(is_cn_trading_day(d) for d in window_cons):
                        cn_win = _cn_calendar_window()
                        if cn_win is not None:
                            return cn_win
                    return window_cons
        # 3. When neither A500 nor consensus bars are loaded, use authoritative CN calendar if covered.
        cn_win_fb = _cn_calendar_window()
        if cn_win_fb is not None:
            return cn_win_fb
        return []

    @staticmethod
    def _has_interior_weekday_gap(dates_asc: list[date], *, end_before: date | None = None) -> bool:
        """Return True if a date slice skips at least one Mon-Fri weekday (prompts backup cross-check)."""
        if len(dates_asc) < 2:
            return False
        for i in range(1, len(dates_asc)):
            cur = dates_asc[i - 1] + timedelta(days=1)
            while cur < dates_asc[i]:
                if cur.weekday() < 5:
                    return True
                cur += timedelta(days=1)
        if end_before is not None and dates_asc[-1] < end_before:
            cur = dates_asc[-1] + timedelta(days=1)
            while cur < end_before:
                if cur.weekday() < 5:
                    return True
                cur += timedelta(days=1)
        return False

    def _ensure_held_position_daily_fetches(
        self, scan_date: date | None
    ) -> dict[str, Any]:
        """Ensure every open non-ETF holding has a fresh, validated, contiguous daily-bar window.

        Checks not only latest bar date (`>= scan_date`), but also required strategy window length
        (e.g. `>= 20` closed bars for `bear_cash_sleeve/slow_bull` MA20) and interior trading-day
        continuity, explicitly cross-checking independent backup sources on any gap or truncation.
        """
        merged = dict(self.scanner.last_fetches or {})
        if scan_date is None or not hasattr(self.broker, "position_symbols"):
            return merged
        prov = getattr(self.analysis_service, "provider", None)
        if prov is None or not hasattr(prov, "fetch"):
            return merged

        pos_meta_by_sym: dict[str, dict[str, Any]] = {}
        if hasattr(self.broker, "dashboard_state"):
            try:
                for pos in self.broker.dashboard_state().get("positions") or []:
                    ps = normalize_symbol(str(pos.get("symbol") or ""))
                    if ps:
                        pos_meta_by_sym[ps] = dict(pos)
            except Exception:
                pos_meta_by_sym = {}

        def _is_real_feed(res_obj: Any) -> bool:
            src_lbl = str(getattr(res_obj, "source", "") or "").strip().lower()
            return src_lbl not in {"", "fixture", "test", "mock"}

        def _clean_closed_bars(res_obj: Any) -> list[Any] | None:
            raw_all = list(getattr(res_obj, "bars", ()) or ())
            if not raw_all:
                return None
            if _is_real_feed(res_obj):
                try:
                    validate_bars(raw_all)
                except Exception:
                    return None
            seen_d: dict[date, Any] = {}
            for b in raw_all:
                if not getattr(b, "closed", True):
                    continue
                bd = b.time.date()
                if bd > scan_date:
                    continue
                vals = (float(b.open), float(b.high), float(b.low), float(b.close))
                if any((not math.isfinite(v) or v <= 0.0) for v in vals):
                    return None
                bv_chk = float(getattr(b, "volume", 0.0) or 0.0)
                ba_chk = float(getattr(b, "amount", 0.0) or 0.0)
                if bv_chk <= 0.0 and ba_chk > 0.0:
                    return None
                if _is_real_feed(res_obj) and bd.weekday() >= 5:
                    return None
                if (
                    vals[1] + 1e-4 < vals[2]
                    or vals[3] > vals[1] + 1e-4
                    or vals[3] < vals[2] - 1e-4
                ):
                    return None
                if bd in seen_d and abs(float(seen_d[bd].close) - vals[3]) > 1e-4:
                    return None
                seen_d[bd] = b
            if not seen_d:
                return None
            return [seen_d[d] for d in sorted(seen_d.keys())]

        def _window_issue(
            clean_bars: list[Any] | None,
            req_n: int,
            exp_win: list[date],
            *,
            real_feed: bool = False,
        ) -> str | None:
            if not clean_bars:
                return "缺少有效日K"
            latest_d = clean_bars[-1].time.date()
            if latest_d < scan_date:
                return f"日K末日落后({latest_d.isoformat()}<{scan_date.isoformat()})"
            if len(clean_bars) < req_n:
                return f"日K数量不足({len(clean_bars)}<{req_n})"
            # S01: Flag zero-volume/zero-amount flat placeholder bars inside the active window
            # on real feeds so independent backup source is cross-checked before accepting!
            if real_feed:
                for wb in clean_bars[-req_n:]:
                    wb_v = float(getattr(wb, "volume", 0.0) or 0.0)
                    wb_a = float(getattr(wb, "amount", 0.0) or 0.0)
                    if (
                        wb_v <= 0.0
                        and wb_a <= 0.0
                        and abs(float(wb.high) - float(wb.low)) <= 1e-6
                        and abs(float(wb.open) - float(wb.close)) <= 1e-6
                    ):
                        return f"日K窗口包含零量零额占位行({wb.time.date().isoformat()})，向备源复核"
            if exp_win:
                act_win = [b.time.date() for b in clean_bars[-len(exp_win):]]
                if act_win != exp_win:
                    missing_ds = [
                        d.isoformat() for d in exp_win if d not in set(act_win)
                    ]
                    return f"日K窗口缺少交易日({','.join(missing_ds[:5])})"
            elif req_n >= 5 and self._has_interior_weekday_gap(
                [b.time.date() for b in clean_bars[-req_n:]]
            ):
                return "日K窗口存在内部缺口待备源复核"
            return None

        def _score_candidate(
            clean_bars: list[Any] | None,
            req_n: int,
            exp_win: list[date],
            *,
            real_feed: bool = False,
        ) -> tuple[int, int, date, int, int]:
            if not clean_bars:
                return (0, 0, date.min, 0, 0)
            iss = _window_issue(clean_bars, req_n, exp_win, real_feed=real_feed)
            latest_d = clean_bars[-1].time.date()
            reaches = 1 if latest_d >= scan_date else 0
            if exp_win:
                exp_set = set(exp_win)
                matched_exp = sum(1 for b in clean_bars if b.time.date() in exp_set)
            else:
                matched_exp = len(clean_bars[-req_n:])
            return (1 if iss is None else 0, reaches, latest_d, matched_exp, len(clean_bars))

        def _dedup_fetch_result(res_obj: Any, clean_bars: list[Any]) -> Any:
            raw_len = len(getattr(res_obj, "bars", ()) or ())
            if raw_len == len(clean_bars) and all(
                getattr(b, "closed", True) and b.time.date() <= scan_date
                for b in (getattr(res_obj, "bars", ()) or ())
            ):
                return res_obj
            try:
                return replace(res_obj, bars=tuple(clean_bars))
            except Exception:
                return res_obj

        slow_ma_n = max(20, int(self._bear_sleeve_config.slow_exit_ma_period))
        for raw_sym in self.broker.position_symbols():
            sym = normalize_symbol(str(raw_sym))
            if not sym or is_t0_etf_symbol(sym):
                continue
            p_info = pos_meta_by_sym.get(sym) or {}
            strat = str(p_info.get("strategy") or "")
            sub = str(p_info.get("bear_sub_sleeve") or "").strip().lower()
            if strat == BEAR_CASH_SLEEVE and sub == "slow_bull":
                req_n = slow_ma_n
            elif strat == SMALL_REVERSAL:
                # N49: Small-cap volume-stagnation requires 20 baseline days + 1 observation day = 21 bars!
                req_n = int(VOLUME_STAGNATION_BASELINE_DAYS) + 1
            elif strat == CROWDING:
                # N55: Crowding 8% peak drawdown requires full holding-span history from `opened_at`
                # so truncated 20-30 bar windows omitting the holding peak trigger backup fetch!
                req_n = 21
                op_raw_cr = str(p_info.get("opened_at") or "")[:10]
                if op_raw_cr:
                    try:
                        op_d_cr = date.fromisoformat(op_raw_cr)
                        if op_d_cr <= scan_date:
                            td_span_cr = 1
                            cur_cr = op_d_cr
                            while cur_cr < scan_date and td_span_cr < 250:
                                cur_cr += timedelta(days=1)
                                if cur_cr.weekday() < 5 and (cur_cr.year < 2025 or is_cn_trading_day(cur_cr)):
                                    td_span_cr += 1
                            req_n = max(21, td_span_cr)
                    except ValueError:
                        pass
            elif strat == TREND:
                # N46: Cover full span since `trend_trail_as_of` (or `opened_at`) with floor 20 bars.
                req_n = 20
                ref_raw_tr = str(p_info.get("trend_trail_as_of") or p_info.get("opened_at") or "")[:10]
                if ref_raw_tr:
                    try:
                        ref_d_tr = date.fromisoformat(ref_raw_tr)
                        if ref_d_tr <= scan_date:
                            td_span_tr = 1
                            cur_tr = ref_d_tr
                            while cur_tr < scan_date and td_span_tr < 120:
                                cur_tr += timedelta(days=1)
                                if cur_tr.weekday() < 5 and (cur_tr.year < 2025 or is_cn_trading_day(cur_tr)):
                                    td_span_tr += 1
                            req_n = max(20, td_span_tr)
                    except ValueError:
                        pass
            elif strat == DRAGON_ULTRASHORT:
                req_n = 5
                op_raw_dr = str(p_info.get("opened_at") or "")[:10]
                if op_raw_dr:
                    try:
                        op_d_dr = date.fromisoformat(op_raw_dr)
                        if op_d_dr <= scan_date:
                            td_span = 1
                            cur_c = op_d_dr
                            while cur_c < scan_date and td_span < 20:
                                cur_c += timedelta(days=1)
                                if cur_c.weekday() < 5 and (cur_c.year < 2025 or is_cn_trading_day(cur_c)):
                                    td_span += 1
                            req_n = max(5, td_span)
                    except ValueError:
                        pass
            else:
                req_n = 5
            exp_win = self._expected_closed_trading_window(
                scan_date,
                req_n,
                include_end=True,
                reference_fetches=merged,
                exclude_symbol=sym,
            )
            existing = merged.get(sym)
            exist_bars = _clean_closed_bars(existing) if existing is not None else None
            exist_issue = _window_issue(
                exist_bars, req_n, exp_win, real_feed=(existing is not None and _is_real_feed(existing))
            )
            review_key = f"held_daily_review_pending:{sym}:{scan_date.isoformat()}"
            if exist_issue is None:
                if existing is not None and exist_bars is not None:
                    merged[sym] = _dedup_fetch_result(existing, exist_bars)
                if hasattr(self.broker, "delete_metadata"):
                    try:
                        self.broker.delete_metadata(review_key)
                    except Exception:
                        pass
                continue

            inv_fn = getattr(prov, "invalidate", None)
            if callable(inv_fn):
                try:
                    inv_fn(sym, adjust=self.config.adjust)
                except Exception:
                    pass
            candidate = None
            cand_bars: list[Any] | None = None
            try:
                res = prov.fetch(
                    sym, "1d", bars=300, adjust=self.config.adjust, closed_only=True
                )
                cand_bars = _clean_closed_bars(res)
                if cand_bars is not None:
                    candidate = res
            except Exception:
                candidate = None
                cand_bars = None

            cand_issue = _window_issue(
                cand_bars, req_n, exp_win, real_feed=(candidate is not None and _is_real_feed(candidate))
            )
            alt_res = None
            alt_bars: list[Any] | None = None
            # Whenever primary STILL fails completeness/freshness/continuity, cross-check independent backup.
            if cand_issue is not None:
                prim_src = str(
                    getattr(candidate, "source", None)
                    or getattr(existing, "source", "")
                    or ""
                ).lower()
                alt_fn = (
                    getattr(prov, "_daily", None)
                    if "eastmoney" in prim_src
                    else getattr(prov, "_east", None)
                )
                if callable(alt_fn):
                    try:
                        qual_sym = qualified_symbol(sym)
                        alt_obj = alt_fn(qual_sym, "1d", 300, self.config.adjust, True)
                        alt_bars = _clean_closed_bars(alt_obj)
                        if alt_bars is not None:
                            alt_res = alt_obj
                    except Exception:
                        alt_res = None
                        alt_bars = None

            pool: list[tuple[tuple[int, int, date, int, int], Any, list[Any]]] = []
            for obj, cb in ((existing, exist_bars), (candidate, cand_bars), (alt_res, alt_bars)):
                if obj is not None and cb is not None:
                    pool.append((_score_candidate(cb, req_n, exp_win, real_feed=_is_real_feed(obj)), obj, cb))
            chosen_obj = None
            chosen_bars: list[Any] | None = None
            if pool:
                pool.sort(key=lambda item: item[0], reverse=True)
                _, chosen_obj, chosen_bars = pool[0]
                merged[sym] = _dedup_fetch_result(chosen_obj, chosen_bars)

            final_issue = _window_issue(
                chosen_bars, req_n, exp_win, real_feed=(chosen_obj is not None and _is_real_feed(chosen_obj))
            )
            # S02 + S04: NEVER auto-certify dual-source omitted trading days or zero-volume/zero-amount
            # placeholder rows as confirmed suspensions without explicit independent suspension evidence!
            # Keep `held_daily_review_pending` set so downstream trail/stagnation/MA5 overlays stay safe.
            susp_key = f"held_daily_suspension_confirmed:{sym}:{scan_date.isoformat()}"
            has_explicit_susp = False
            if final_issue is not None and exp_win and chosen_bars is not None and hasattr(self.broker, "get_metadata"):
                chosen_d_set = {b.time.date() for b in chosen_bars[-req_n:]}
                missing_d_isos = [d.isoformat() for d in exp_win if d not in chosen_d_set]
                if (
                    "零量零额占位" not in str(final_issue)
                    and missing_d_isos
                    and all(
                        bool(
                            self.broker.get_metadata(f"confirmed_suspension:{sym}:{md}")
                            or self.broker.get_metadata(f"confirmed_no_trade:{sym}:{md}")
                        )
                        for md in missing_d_isos
                    )
                ):
                    has_explicit_susp = True
            if final_issue is not None and not has_explicit_susp:
                if hasattr(self.broker, "set_metadata"):
                    try:
                        self.broker.set_metadata(review_key, final_issue)
                    except Exception:
                        pass
                if hasattr(self.broker, "delete_metadata"):
                    try:
                        self.broker.delete_metadata(susp_key)
                    except Exception:
                        pass
                if hasattr(self.broker, "log_event"):
                    try:
                        self.broker.log_event(
                            "WARNING",
                            "DATA",
                            f"持仓{sym}日K窗口未能核实完整({final_issue})，已标记待复查",
                        )
                    except Exception:
                        pass
            else:
                if hasattr(self.broker, "delete_metadata"):
                    try:
                        self.broker.delete_metadata(review_key)
                    except Exception:
                        pass
                if final_issue is not None and has_explicit_susp and hasattr(self.broker, "set_metadata"):
                    try:
                        self.broker.set_metadata(susp_key, "1")
                    except Exception:
                        pass
                elif hasattr(self.broker, "delete_metadata"):
                    try:
                        self.broker.delete_metadata(susp_key)
                    except Exception:
                        pass
        return merged

    def _refresh_realtime_open_marks(
        self, *, now: datetime | None = None, apply_marks: bool = True
    ) -> dict[str, RealtimeQuote]:
        symbols = self.broker.open_symbols()
        if not symbols:
            if hasattr(self.realtime_provider, "last_error"):
                self.realtime_provider.last_error = None
            return {}
        fetch_many = self.realtime_provider.fetch_many
        min_ts_fn = getattr(self.broker, "last_accepted_quote_times", None)
        min_ts = min_ts_fn(symbols) if callable(min_ts_fn) else None
        try:
            quotes = fetch_many(symbols, force=True, min_trade_times=min_ts)
        except TypeError:
            try:
                quotes = fetch_many(symbols, force=True)
            except TypeError:
                quotes = fetch_many(symbols)
        if apply_marks:
            self._apply_causal_display_marks(
                quotes, now=now if now is not None else (replay_time.get() or _dash_cn_now())
            )
        return quotes

    def _maybe_process_ma_trailing(
        self, now: datetime, *, live_clock: bool = False
    ) -> list[dict[str, Any]]:
        now = _to_cn_naive_dt(now)
        settings = self.config.paper_trading
        if not settings.ma_trailing_enabled or not is_cn_trading_day(now.date()):
            return []
        checkpoint = datetime.strptime(settings.ma_trailing_checkpoint, "%H:%M").time()
        if now.time() < checkpoint or now.time() >= datetime.strptime("15:00", "%H:%M").time():
            return []

        results: list[dict[str, Any]] = []
        failures = []
        trading_date = now.date()
        # Only fetch 15m+1d bars at 14:45 for held `trend_pullback` positions (skipping F5 ETFs,
        # dragon/small/bear positions, and pending buy waitlists that never use 14:45 MA5 trailing).
        ma_target_symbols = [
            str(pos["symbol"])
            for pos in (self.broker.dashboard_state().get("positions") or [])
            if str(pos.get("strategy") or "") == TREND
        ]
        for symbol in ma_target_symbols:
            metadata_key = f"ma_trailing:{symbol}:{trading_date.isoformat()}"
            needs_eval_fn = getattr(self.broker, "needs_ma_trailing_evaluation", None)
            if callable(needs_eval_fn):
                if not needs_eval_fn(symbol, trading_date):
                    continue
            elif self.broker.get_metadata(metadata_key) is not None:
                continue
            try:
                prov = self.analysis_service.provider
                qual_sym = qualified_symbol(symbol)

                def _is_real_feed(res_obj: Any) -> bool:
                    src_lbl = str(getattr(res_obj, "source", "") or "").strip().lower()
                    return src_lbl not in {"", "fixture", "test", "mock"}

                def _valid_15m_checkpoint(res_obj: Any) -> tuple[list[Any], list[Any]]:
                    ordered_m = list(getattr(res_obj, "bars", ()) or ())
                    if not ordered_m:
                        return [], []
                    if _is_real_feed(res_obj):
                        validate_bars(ordered_m)
                    else:
                        prev_t = None
                        for b in ordered_m:
                            vals = (float(b.open), float(b.high), float(b.low), float(b.close))
                            if any((not math.isfinite(v) or v <= 0.0) for v in vals):
                                raise DataError("分钟K存在无效价格")
                            if vals[1] + 1e-4 < vals[2] or vals[3] > vals[1] + 1e-4 or vals[3] < vals[2] - 1e-4:
                                raise DataError("分钟K价格区间矛盾")
                            if prev_t is not None and b.time <= prev_t:
                                raise DataError("分钟K时间顺序无效")
                            prev_t = b.time
                    m_hits = [
                        b
                        for b in ordered_m
                        if b.time.date() == trading_date
                        and b.time.time() == checkpoint
                        and math.isfinite(float(b.close))
                        and float(b.close) > 0
                    ]
                    return ordered_m, m_hits

                # closed_only=False is intentional.  During the session the
                # generic provider marks its newest row as forming; at/after
                # 14:45 we know the exact 14:45 end-labelled row is complete.
                minute = prov.fetch(
                    symbol,
                    "15m",
                    bars=80,
                    adjust=self.config.adjust,
                    closed_only=False,
                )
                try:
                    m_bars_valid, matches = _valid_15m_checkpoint(minute)
                except Exception:
                    m_bars_valid, matches = [], []
                # P0-4 & P1-16: Detect missing 14:45 bar OR zero-volume placeholder (even when
                # corrupt feed populates positive amount alongside volume==0!) on real feeds and query backup!
                has_prior_today_vol = any(
                    b.time.date() == trading_date
                    and b.time.time() < checkpoint
                    and float(getattr(b, "volume", 0.0) or 0.0) > 0.0
                    for b in m_bars_valid
                )
                is_zero_placeholder = bool(
                    matches
                    and float(getattr(matches[-1], "volume", 0.0) or 0.0) <= 0.0
                    and (_is_real_feed(minute) or has_prior_today_vol)
                )
                if not matches or is_zero_placeholder:
                    m_src = str(getattr(minute, "source", "") or "").lower()
                    alt_m_fn = (
                        getattr(prov, "_minute", None)
                        if "eastmoney" in m_src
                        else getattr(prov, "_east", None)
                    )
                    if callable(alt_m_fn):
                        try:
                            alt_m = alt_m_fn(
                                qual_sym,
                                "15m",
                                80,
                                self.config.adjust,
                                False,
                            )
                            alt_bars_v, alt_hits = _valid_15m_checkpoint(alt_m)
                            alt_non_zero = bool(
                                alt_hits
                                and float(getattr(alt_hits[-1], "volume", 0.0) or 0.0) > 0.0
                            )
                            prim_corrupt_vol0_amt = bool(
                                matches
                                and float(getattr(matches[-1], "volume", 0.0) or 0.0) <= 0.0
                                and float(getattr(matches[-1], "amount", 0.0) or 0.0) > 0.0
                                and _is_real_feed(minute)
                            )
                            alt_corrupt_vol0_amt = bool(
                                alt_hits
                                and float(getattr(alt_hits[-1], "volume", 0.0) or 0.0) <= 0.0
                                and float(getattr(alt_hits[-1], "amount", 0.0) or 0.0) > 0.0
                                and _is_real_feed(alt_m)
                            )
                            if (
                                alt_hits
                                and not alt_corrupt_vol0_amt
                                and (not matches or alt_non_zero or prim_corrupt_vol0_amt)
                            ):
                                minute = alt_m
                                m_bars_valid, matches = alt_bars_v, alt_hits
                                is_zero_placeholder = not alt_non_zero
                        except Exception:
                            pass
                if not matches:
                    # Do not create the idempotency marker: the feed can lag a
                    # minute or two and the scheduler should retry.
                    failures.append(f"{symbol}的{settings.ma_trailing_checkpoint}分钟K线尚未到达")
                    continue
                is_corrupt_vol0_amt = bool(
                    matches
                    and float(getattr(matches[-1], "volume", 0.0) or 0.0) <= 0.0
                    and float(getattr(matches[-1], "amount", 0.0) or 0.0) > 0.0
                    and _is_real_feed(minute)
                )
                if is_corrupt_vol0_amt:
                    failures.append(f"{symbol}的{settings.ma_trailing_checkpoint}分钟K线出现零量正额矛盾数据，拒绝锁定")
                    continue
                def _has_confirmed_suspension(sym_s: str, day_s: str) -> bool:
                    if not hasattr(self.broker, "get_metadata"):
                        return False
                    return bool(
                        self.broker.get_metadata(f"confirmed_suspension:{sym_s}:{day_s}")
                        or self.broker.get_metadata(f"confirmed_no_trade:{sym_s}:{day_s}")
                    )

                def _record_ma_uncertain(sym_s: str, day_s: str, reason_s: str) -> None:
                    if hasattr(self.broker, "set_metadata"):
                        try:
                            self.broker.set_metadata(
                                f"ma_trailing_uncertain:{sym_s}:{day_s}",
                                json.dumps(
                                    {
                                        "symbol": sym_s,
                                        "trading_date": day_s,
                                        "reason": reason_s,
                                        "observed_at": (_dash_cn_now() if live_clock else now).isoformat(timespec="seconds"),
                                    },
                                    ensure_ascii=False,
                                ),
                            )
                        except Exception:
                            pass

                if is_zero_placeholder and not _has_confirmed_suspension(symbol, trading_date.isoformat()):
                    # S02: NEVER silently accept a zero-volume/zero-amount 14:45 placeholder bar
                    # (single-source or dual-source, even >= 14:55:30) without independent suspension
                    # or confirmed no-trade evidence — persist explicit uncertain status instead!
                    _record_ma_uncertain(symbol, trading_date.isoformat(), "zero_volume_1445_placeholder")
                    failures.append(f"{symbol}的{settings.ma_trailing_checkpoint}分钟K线量额均为零且无独立停牌证据，已记不确定状态暂缓锁定")
                    continue
                checkpoint_bar = replace(
                    matches[-1],
                    open=matches[-1].close,
                    high=matches[-1].close,
                    low=matches[-1].close,
                    closed=True,
                )
                # Align 14:45 MA5 checkpoint with minute replay (`paper_replay.py`): use observed
                # bar closes rather than un-polled 15m intrabar wicks when deciding hard-stop deferral.
                day_bars = [
                    replace(
                        bar,
                        open=bar.close,
                        high=bar.close,
                        low=bar.close,
                        closed=True,
                    )
                    for bar in m_bars_valid
                    if bar.time.date() == trading_date and bar.time <= checkpoint_bar.time
                ]

                def _invalidate_daily_cache(sym_code: str) -> None:
                    inv_fn = getattr(prov, "invalidate", None)
                    if callable(inv_fn):
                        inv_fn(sym_code, adjust=self.config.adjust)

                def _validated_prior_daily(res_obj: Any) -> list[Any] | None:
                    raw_all = list(getattr(res_obj, "bars", ()) or ())
                    if not raw_all:
                        return None
                    if _is_real_feed(res_obj):
                        try:
                            validate_bars(raw_all)
                        except Exception:
                            return None
                    seen_d: dict[date, Any] = {}
                    for b in raw_all:
                        bd = b.time.date()
                        if bd >= trading_date:
                            continue
                        vals = (float(b.open), float(b.high), float(b.low), float(b.close))
                        if any((not math.isfinite(v) or v <= 0.0) for v in vals):
                            return None
                        bv_p = float(getattr(b, "volume", 0.0) or 0.0)
                        ba_p = float(getattr(b, "amount", 0.0) or 0.0)
                        if bv_p <= 0.0 and ba_p > 0.0:
                            return None
                        if _is_real_feed(res_obj) and bd.weekday() >= 5:
                            return None
                        if vals[1] + 1e-4 < vals[2] or vals[3] > vals[1] + 1e-4 or vals[3] < vals[2] - 1e-4:
                            return None
                        if bd in seen_d and abs(float(seen_d[bd].close) - vals[3]) > 1e-4:
                            return None
                        seen_d[bd] = b
                    return [seen_d[d] for d in sorted(seen_d.keys())]

                need_prior = max(1, int(settings.ma_trailing_period) - 1)
                # S07: Evict any pre-warmed daily-bar cache entry right before the 14:45 MA5
                # decision so upstream revisions are fetched fresh and UI views cannot influence exits!
                _invalidate_daily_cache(symbol)
                daily = prov.fetch(
                    symbol,
                    "1d",
                    bars=max(20, settings.ma_trailing_period + 5),
                    adjust=self.config.adjust,
                    closed_only=True,
                )
                prior_bars = _validated_prior_daily(daily) or []
                last_scan_raw = (
                    self.broker.get_metadata("last_auto_scan_bar")
                    if hasattr(self.broker, "get_metadata")
                    else None
                )
                last_scan_d: date | None = None
                if last_scan_raw:
                    try:
                        last_scan_d = datetime.fromisoformat(str(last_scan_raw)[:10]).date()
                    except ValueError:
                        last_scan_d = None
                expected_window = self._expected_closed_trading_window(
                    trading_date,
                    need_prior,
                    include_end=False,
                    reference_fetches=getattr(getattr(self, "scanner", None), "last_fetches", None),
                    exclude_symbol=symbol,
                )

                # R37-#12: Resolve today's authoritative exchange `previous_close` (or applied CA
                # `ex_ref_price`) so stale un-adjusted (`old`) or double-adjusted (`double`) qfq
                # daily bars with fresh date `T-1` NEVER compute a corrupt 14:45 MA5!
                expected_prev_close_ma = 0.0
                has_ca_today_ma = False
                if hasattr(self.broker, "get_metadata"):
                    td_iso_ma = trading_date.isoformat()
                    raw_spc_ma = self.broker.get_metadata(f"session_prev_close:{symbol}:{td_iso_ma}")
                    if raw_spc_ma:
                        try:
                            _v_spc_ma = float(raw_spc_ma)
                            if math.isfinite(_v_spc_ma) and _v_spc_ma > 0:
                                expected_prev_close_ma = _v_spc_ma
                        except (TypeError, ValueError):
                            pass
                    raw_ca_ma = self.broker.get_metadata(f"corp_action_applied:{symbol}:{td_iso_ma}")
                    if raw_ca_ma:
                        try:
                            _ca_ma_o = json.loads(str(raw_ca_ma))
                            if isinstance(_ca_ma_o, Mapping):
                                _ca_d = float(_ca_ma_o.get("cash_per_share") or 0.0)
                                _ca_s = float(_ca_ma_o.get("split_per_share") or 0.0)
                                if _ca_d > 0 or _ca_s > 0:
                                    has_ca_today_ma = True
                                _ca_ref_ma = float(_ca_ma_o.get("ex_ref_price") or 0.0)
                                if expected_prev_close_ma <= 0 and math.isfinite(_ca_ref_ma) and _ca_ref_ma > 0:
                                    expected_prev_close_ma = _ca_ref_ma
                        except Exception:
                            pass

                # Today's previous close checks only the latest bar. At each earlier
                # ex-date in the MA window its exchange reference belongs to the bar
                # immediately before it, after applying any subsequent adjustments.
                def _ma_qfq_boundary_issue(window: list[Any]) -> str | None:
                    if (
                        str(self.config.adjust or "qfq").lower() not in {"qfq", ""}
                        or not hasattr(self.broker, "get_metadata")
                    ):
                        return None
                    subsequent = 1.0
                    for i in range(len(window) - 1, -1, -1):
                        ex_day = trading_date if i == len(window) - 1 else window[i + 1].time.date()
                        raw = self.broker.get_metadata(f"corp_action_applied:{symbol}:{ex_day.isoformat()}")
                        if not raw:
                            continue
                        try:
                            action = json.loads(raw)
                            cash = float(action.get("cash_per_share") or 0.)
                            split = float(action.get("split_per_share") or 0.)
                            if not (cash or split):
                                continue
                            reference = float(action.get("verified_ex_ref_price") or action.get("ex_ref_price") or 0.)
                            if ex_day == trading_date and expected_prev_close_ma > 0:
                                reference = expected_prev_close_ma
                            prior = float(action.get("prior_close") or (reference * (1 + split) + cash))
                            if not (math.isfinite(reference) and math.isfinite(prior) and 0 < reference <= prior):
                                raise ValueError
                        except (AttributeError, TypeError, ValueError):
                            return f"{symbol}除权日{ex_day}基准不全（疑似前复权未更新或重复除权）"
                        expected = reference * subsequent
                        if abs(float(window[i].close) - expected) > max(0.015, 0.0005 * expected):
                            return (
                                f"{symbol}除权日{ex_day}前收盘与窗口复权基准({expected:.3f})不符"
                                f"（疑似前复权未更新或重复除权），向备源复核MA{settings.ma_trailing_period}输入"
                            )
                        subsequent *= reference / prior
                    return None

                def _daily_window_issue(p_bars: list[Any], *, real_feed: bool = False) -> str | None:
                    if len(p_bars) < need_prior:
                        return f"{symbol}日K历史不足({len(p_bars)}根)，等待重试"
                    latest_d = p_bars[-1].time.date()
                    if last_scan_d is not None and last_scan_d < trading_date and latest_d < last_scan_d:
                        return f"{symbol}日K尚未更新至上一交易日({last_scan_d.isoformat()})，暂缓MA{settings.ma_trailing_period}检查"
                    # S01: Detect zero-volume/zero-amount flat placeholder bars in the MA5 prior window
                    # on real feeds and cross-check independent backup source before accepting!
                    if real_feed:
                        for pb in p_bars[-need_prior:]:
                            pb_v = float(getattr(pb, "volume", 0.0) or 0.0)
                            pb_a = float(getattr(pb, "amount", 0.0) or 0.0)
                            if (
                                pb_v <= 0.0
                                and pb_a <= 0.0
                                and abs(float(pb.high) - float(pb.low)) <= 1e-6
                                and abs(float(pb.open) - float(pb.close)) <= 1e-6
                            ):
                                return f"{symbol}日K窗口包含零量零额占位行({pb.time.date().isoformat()})，向备源复核MA{settings.ma_trailing_period}输入"
                    if expected_window:
                        if latest_d < expected_window[-1]:
                            return f"{symbol}日K缺少上一交易日收盘({expected_window[-1].isoformat()})，暂缓MA{settings.ma_trailing_period}检查"
                        act_win = [b.time.date() for b in p_bars[-need_prior:]]
                        if act_win != expected_window:
                            missing_ds = [d.isoformat() for d in expected_window if d not in set(act_win)]
                            return f"{symbol}日K窗口缺少交易日({','.join(missing_ds)})，暂缓MA{settings.ma_trailing_period}检查等待补齐"
                    elif self._has_interior_weekday_gap(
                        [b.time.date() for b in p_bars[-need_prior:]],
                        end_before=trading_date,
                    ):
                        return f"{symbol}日K窗口存在内部缺口，向备源复核MA{settings.ma_trailing_period}输入"
                    # R37-#12: Cross-check `qfq` daily `T-1` close against today's exchange
                    # `previous_close` / CA `ex_ref_price` to catch un-adjusted or double-adjusted
                    # ex-dividend daily K-lines before triggering 14:45 MA5!
                    if (
                        str(self.config.adjust or "qfq").lower() in {"qfq", ""}
                        and expected_prev_close_ma > 0.0
                    ):
                        tol_qfq = (
                            max(0.015, 0.0005 * expected_prev_close_ma)
                            if has_ca_today_ma
                            else max(0.02, 0.001 * expected_prev_close_ma)
                        )
                        if abs(float(p_bars[-1].close) - expected_prev_close_ma) > tol_qfq:
                            return (
                                f"{symbol}日K末日收盘({float(p_bars[-1].close):.3f})与当日交易所昨收"
                                f"({expected_prev_close_ma:.3f})不一致（疑似前复权未更新或重复除权），"
                                f"向备源复核MA{settings.ma_trailing_period}输入"
                            )
                    return _ma_qfq_boundary_issue(p_bars[-need_prior:])

                issue = _daily_window_issue(prior_bars, real_feed=_is_real_feed(daily))
                if issue is not None:
                    # P0-3 & P1-16: Unified independent backup daily fetch for ANY failure
                    # (too few bars, stale last date, internal gap, zero-vol placeholder, or invalid OHLC)!
                    prim_src = str(getattr(daily, "source", "") or "").lower()
                    alt_d_fn = (
                        getattr(prov, "_daily", None)
                        if "eastmoney" in prim_src
                        else getattr(prov, "_east", None)
                    )
                    backup_prior: list[Any] | None = None
                    alt_res_ma: Any = None
                    if callable(alt_d_fn):
                        try:
                            alt_res_ma = alt_d_fn(
                                qual_sym,
                                "1d",
                                max(20, settings.ma_trailing_period + 5),
                                self.config.adjust,
                                True,
                            )
                            backup_prior = _validated_prior_daily(alt_res_ma)
                        except Exception:
                            backup_prior = None

                    resolved = False
                    if backup_prior is not None:
                        backup_issue = _daily_window_issue(
                            backup_prior, real_feed=(alt_res_ma is not None and _is_real_feed(alt_res_ma))
                        )
                        if backup_issue is None:
                            prior_bars = backup_prior
                            _invalidate_daily_cache(symbol)
                            resolved = True
                        elif (
                            not expected_window
                            and "零量零额占位行" not in str(issue or "")
                            and "零量零额占位行" not in str(backup_issue or "")
                            and "疑似前复权未更新或重复除权" not in str(issue or "")
                            and "疑似前复权未更新或重复除权" not in str(backup_issue or "")
                            and len(prior_bars) >= need_prior
                            and len(backup_prior) >= need_prior
                        ):
                            # Pre-2025 without benchmark/calendar: compare span density between primary & backup.
                            p_tail = [b.time.date() for b in prior_bars[-need_prior:]]
                            b_tail = [b.time.date() for b in backup_prior[-need_prior:]]
                            span_start = min(p_tail[0], b_tail[0])
                            p_in_span = {b.time.date() for b in prior_bars if b.time.date() >= span_start}
                            b_in_span = {b.time.date() for b in backup_prior if b.time.date() >= span_start}
                            if b_tail[-1] > p_tail[-1] or len(b_in_span) > len(p_in_span):
                                prior_bars = backup_prior
                                _invalidate_daily_cache(symbol)
                                resolved = True
                            elif p_tail == b_tail:
                                # Both independent sources agree on exact dates (pre-2025 holiday).
                                resolved = True
                        elif (
                            expected_window
                            and "零量零额占位行" not in str(issue or "")
                            and "零量零额占位行" not in str(backup_issue or "")
                            and "疑似前复权未更新或重复除权" not in str(issue or "")
                            and "疑似前复权未更新或重复除权" not in str(backup_issue or "")
                            and len(prior_bars) >= need_prior
                            and len(backup_prior) >= need_prior
                            and prior_bars[-1].time.date() == expected_window[-1]
                            and backup_prior[-1].time.date() == expected_window[-1]
                            and [b.time.date() for b in prior_bars[-need_prior:]]
                            == [b.time.date() for b in backup_prior[-need_prior:]]
                        ):
                            # S02: NEVER treat dual-source omitted trading day as confirmed suspension
                            # solely because clock >= 14:55:30! Require independent suspension evidence
                            # for every missing date in `expected_window`; otherwise record uncertain state.
                            p_dates_set = {b.time.date() for b in prior_bars[-need_prior:]}
                            missing_exp_ds = [d.isoformat() for d in expected_window if d not in p_dates_set]
                            if missing_exp_ds and all(
                                _has_confirmed_suspension(symbol, md) for md in missing_exp_ds
                            ):
                                resolved = True
                            else:
                                _record_ma_uncertain(
                                    symbol,
                                    trading_date.isoformat(),
                                    f"dual_source_missing_day:{','.join(missing_exp_ds) if missing_exp_ds else 'gap'}",
                                )
                        elif "零量零额占位行" in str(issue or "") or "零量零额占位行" in str(backup_issue or ""):
                            _record_ma_uncertain(
                                symbol,
                                trading_date.isoformat(),
                                "dual_source_zero_vol_daily_placeholder",
                            )
                        elif "疑似前复权未更新或重复除权" in str(issue or "") or "疑似前复权未更新或重复除权" in str(backup_issue or ""):
                            _record_ma_uncertain(
                                symbol,
                                trading_date.isoformat(),
                                "dual_source_ex_div_qfq_mismatch",
                            )
                    elif (
                        not expected_window
                        and "零量零额占位行" not in str(issue or "")
                        and "疑似前复权未更新或重复除权" not in str(issue or "")
                        and len(prior_bars) >= need_prior
                        and not (
                            last_scan_d is not None and last_scan_d < trading_date and prior_bars[-1].time.date() < last_scan_d
                        )
                    ):
                        # Pre-2025 isolated call with no backup source available: accept valid bars
                        # rather than blocking indefinitely on historical statutory holidays.
                        resolved = True
                    if not resolved:
                        _invalidate_daily_cache(symbol)
                        failures.append(issue)
                        continue
                prior_closes = [bar.close for bar in prior_bars]
                audit = getattr(self, "_live_audit", None)
                audit_lock_ma = getattr(self, "_live_audit_lock", None)
                crossed_postclose_ma = False
                with (audit_lock_ma if audit_lock_ma is not None else nullcontext()):
                    # R11-C4: Pin `replay_time` across the MA checkpoint and audit recording
                    # so G04 `order_admitted_at` matches live & replay to the microsecond.
                    if live_clock:
                        ma_clock_cm: Any = _pinned_audit_clock()
                    else:
                        @contextmanager
                        def _fixed_ma_clock() -> Iterator[tuple[datetime, datetime]]:
                            fixed_cn = _to_cn_naive_dt(now)
                            existing_rt = replay_time.get()
                            tok_ma = replay_time.set(fixed_cn) if existing_rt is None else None
                            try:
                                yield fixed_cn, fixed_cn
                            finally:
                                if tok_ma is not None:
                                    replay_time.reset(tok_ma)

                        ma_clock_cm = _fixed_ma_clock()
                    with ma_clock_cm as (_obs_raw, observed_dt):
                        # R8-C3: If bar HTTP fetches crossed >= 15:00:00 CN time, do NOT mutate
                        # orders or append a post-close MA checkpoint into intraday `ticks.jsonl`!
                        if _crossed_postclose_cn(observed_dt, trading_date):
                            crossed_postclose_ma = True
                        else:
                            day_iso_ma = trading_date.isoformat()
                            pre_state_ma: dict[str, Any] | None = None
                            if audit is not None:
                                if hasattr(audit, "ensure_pre_open_snapshot"):
                                    try:
                                        audit.ensure_pre_open_snapshot(self.broker, day_iso_ma)
                                    except Exception:
                                        pass
                                if hasattr(audit, "capture_pre_tick"):
                                    try:
                                        pre_state_ma = audit.capture_pre_tick(
                                            self.broker, day_iso_ma
                                        )
                                    except Exception:
                                        pre_state_ma = None
                            result = self.broker.process_projected_ma_checkpoint(
                                symbol,
                                checkpoint_bar,
                                day_bars,
                                prior_closes,
                                period=settings.ma_trailing_period,
                                observed_at=observed_dt,
                            )
                            if audit is not None and hasattr(audit, "record_ma_checkpoint"):
                                try:
                                    audit.record_ma_checkpoint(
                                        broker=self.broker,
                                        day_iso=day_iso_ma,
                                        symbol=symbol,
                                        period=settings.ma_trailing_period,
                                        observed_at=observed_dt,
                                        checkpoint_bar=checkpoint_bar,
                                        day_bars=day_bars,
                                        prior_closes=prior_closes,
                                        result=result,
                                        pre_state=pre_state_ma,
                                    )
                                except TypeError:
                                    audit.record_ma_checkpoint(
                                        broker=self.broker,
                                        day_iso=day_iso_ma,
                                        symbol=symbol,
                                        period=settings.ma_trailing_period,
                                        observed_at=observed_dt,
                                        checkpoint_bar=checkpoint_bar,
                                        day_bars=day_bars,
                                        prior_closes=prior_closes,
                                        result=result,
                                    )
                if crossed_postclose_ma:
                    break
                results.append(result)
                if isinstance(result, Mapping) and str(result.get("status") or "") == "queued":
                    if hasattr(self, "_background_checks") and self._background_checks is not None:
                        self._background_checks.reset_normal_due("实时行情与挂单")
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{symbol}：{readable_error(exc)}")
        if failures:
            raise DataError("尾盘保护检查未完成："+"；".join(failures[:3]))
        return results

    def _load_latest_scan(self) -> dict[str, Any]:
        path = Path(self.config.reports_dir) / "market_top_latest.json"
        if not path.exists():
            return {
                "scanned_at": None,
                "timeframe": self.config.market_scan.timeframe,
                "universe_size": 0,
                "analyzed": 0,
                "confirmed": 0,
                "error_count": 0,
                "opportunities": [],
                "scan_status": "missing",
            }
        corrupted = {
            "scanned_at": None,
            "timeframe": self.config.market_scan.timeframe,
            "universe_size": 0,
            "analyzed": 0,
            "confirmed": 0,
            "error_count": 1,
            "opportunities": [],
            "scan_status": "corrupted",
        }
        try:
            parsed = json.loads(
                path.read_text(encoding="utf-8"),
                parse_constant=_reject_non_finite_json,
            )
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            return corrupted
        if not isinstance(parsed, dict) or not isinstance(parsed.get("opportunities"), list):
            return corrupted
        return parsed


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "PA-Paper-Dashboard/1.0"
    timeout = 15.0

    @property
    def app(self) -> DashboardApplication:
        return self.server.app  # type: ignore[attr-defined]

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/dashboard":
                self._json(self.app.dashboard_payload())
                return
            if parsed.path == "/api/analyze":
                query = parse_qs(parsed.query)
                symbol = _first(query, "symbol")
                timeframe = _first(query, "timeframe", "1d")
                if timeframe not in _SUPPORTED_ANALYZE_TIMEFRAMES:
                    raise ValueError(f"不支持周期：{timeframe!r}")
                self._json(self.app.analyze_symbol(symbol, timeframe))
                return
            if parsed.path == "/api/quote":
                query = parse_qs(parsed.query)
                self._json(self.app.quote(_first(query, "symbol")))
                return
            self._static(parsed.path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            body = self._body()
            if parsed.path == "/api/scan":
                raw_import_signals = body.get("import_signals")
                import_signals_val = (
                    _parse_strict_bool(
                        raw_import_signals,
                        "import_signals 参数无效，请传入布尔值 true 或 false",
                    )
                    if raw_import_signals is not None
                    else None
                )
                started = self.app.start_scan(
                    import_signals=import_signals_val,
                    force_recalculate=True,
                    trigger="manual",
                )
                self._json({"started": started}, HTTPStatus.ACCEPTED if started else HTTPStatus.OK)
                return
            if parsed.path == "/api/signals/sync":
                created = self.app.sync_latest_signals()
                self._json({"created": len(created), "orders": created})
                return
            if parsed.path == "/api/auto":
                target_enabled = _parse_strict_bool(
                    body.get("enabled"), "自动交易开关参数无效，请传入布尔值 true 或 false"
                )
                created = []
                if target_enabled:
                    # Explicit UI request only. Never import a preview as a committed scan.
                    token = (getattr(self.app, "_auto_pause_generation", 0),
                             getattr(self.app, "_strategy_or_reset_gen", 0))
                    if (_parse_strict_bool(body.get("resume_preview", False), "恢复选项须为布尔值")
                            and self.app.broker.get_metadata("last_scan_stateful_preview_only") == "1"
                            and not self.app._is_auto_enabled()):
                        if not self.app.start_scan(import_signals=True, force_recalculate=True, trigger="resume_auto", resume_token=token):
                            raise PaperTradingError("已有扫描运行中，请待其完成后重新启用自动交易")
                        self._json({"enabled": False, "resuming": True}, HTTPStatus.ACCEPTED)
                        return
                    # P0-6: Validate scan integrity, rebuild/sync orders, enable auto_enabled=1,
                    # and update last_auto_scan_bar inside ONE rollback-safe SQLite transaction!
                    created, enabled = self.app._sync_latest_signals_core(enable_auto=True)
                else:
                    sync_lock = getattr(self.app, "_auto_sync_lock", None)
                    audit_lock_off = getattr(self.app, "_live_audit_lock", None)
                    with (sync_lock if sync_lock is not None else nullcontext()):
                        with (audit_lock_off if audit_lock_off is not None else nullcontext()):
                            with _pinned_audit_clock() as (now_auto_off, now_auto_off_cn):
                                pre_a_off = (
                                    self.app._capture_live_audit_pre_external(
                                        now_auto_off_cn.date().isoformat()
                                    )
                                    if now_auto_off_cn.hour < 15
                                    else None
                                )
                                self.app._auto_pause_generation = getattr(self.app, "_auto_pause_generation", 0) + 1
                                enabled = self.app.broker.set_auto_enabled(False)
                                if now_auto_off_cn.hour < 15:
                                    self.app._record_live_audit_external_action(
                                        "set_auto_enabled",
                                        {"enabled": False},
                                        occurred_at=now_auto_off,
                                        pre_state=pre_a_off,
                                    )
                self._json({"enabled": enabled, "created": len(created)})
                return
            if parsed.path == "/api/strategy":
                self._json(
                    self.app.set_active_strategy(str(body.get("key") or ""))
                )
                return
            if parsed.path == "/api/strategy/automatic":
                auto_strat_en = _parse_strict_bool(
                    body.get("enabled"), "自动策略开关参数无效，请传入布尔值 true 或 false"
                )
                result = self.app.set_automatic_strategy(auto_strat_en)
                account = self.app.broker.dashboard_state()["account"]
                result["scan_started"] = self.app.start_scan(
                    import_signals=bool(account["auto_enabled"]),
                    force_recalculate=True,
                    trigger="automatic_toggle",
                )
                self._json(result)
                return
            if parsed.path == "/api/orders":
                order_qty = _strict_int(body.get("quantity"), "委托数量必须是正整数")
                if order_qty <= 0 or order_qty > 10**12:
                    raise _InvalidApiParamError("委托数量必须是合理范围内的正整数")
                order_px = _strict_finite_float(body.get("price"), "委托价格必须是有限正数")
                if order_px <= 0:
                    raise _InvalidApiParamError("委托价格必须是有限正数")
                raw_name = body.get("name")
                if raw_name is not None and not isinstance(raw_name, str):
                    raise ValueError("股票名称必须是字符串")
                # R30-A6: Reject non-string falsy `order_type` (e.g. false/0/[]/{}) and invalid
                # side / non-positive stop/targets BEFORE hitting quote network!
                raw_side = body.get("side")
                if not isinstance(raw_side, str) or raw_side.strip().upper() not in {"BUY", "SELL"}:
                    raise _InvalidApiParamError("买卖方向必须是 BUY 或 SELL")
                raw_otype = body.get("order_type")
                if raw_otype is None or raw_otype == "":
                    order_type_val = "LIMIT"
                elif isinstance(raw_otype, str):
                    order_type_val = raw_otype.strip().upper()
                else:
                    raise _InvalidApiParamError("手动委托类型必须是字符串")
                if order_type_val not in {"LIMIT", "CONDITION_UP", "CONDITION_DOWN"}:
                    raise _InvalidApiParamError("手动委托类型必须是普通限价、上涨触发或下跌触发")
                stop_loss_val = _optional_float(body.get("stop_loss"))
                target1_val = _optional_float(body.get("target1"))
                target2_val = _optional_float(body.get("target2"))
                if stop_loss_val is not None and (stop_loss_val <= 0 or stop_loss_val > 1e6):
                    raise _InvalidApiParamError("止损价必须是合理范围内的正数")
                if target1_val is not None and (target1_val <= 0 or target1_val > 1e6):
                    raise _InvalidApiParamError("第一目标价必须是合理范围内的正数")
                if target2_val is not None and (target2_val <= 0 or target2_val > 1e6):
                    raise _InvalidApiParamError("第二目标价必须是合理范围内的正数")
                try:
                    order_notional = order_px * order_qty
                except OverflowError as exc:
                    raise ValueError("委托金额超出合理范围") from exc
                if order_px > 1e6 or not math.isfinite(order_notional):
                    raise ValueError("委托金额超出合理范围")
                order = self.app.submit_manual_order(
                    symbol=str(body.get("symbol") or ""),
                    name=raw_name,
                    side=raw_side.strip().upper(),
                    quantity=order_qty,
                    price=order_px,
                    order_type=order_type_val,
                    stop_loss=stop_loss_val,
                    target1=target1_val,
                    target2=target2_val,
                )
                self._json(order, HTTPStatus.CREATED)
                return
            if parsed.path.startswith("/api/orders/") and parsed.path.endswith("/cancel"):
                parts = parsed.path.split("/")
                if len(parts) != 5:
                    raise ValueError("无效的订单编号")
                try:
                    order_id = int(parts[3])
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError("无效的订单编号") from exc
                if not (0 < order_id <= _SQLITE_INT64_MAX):
                    raise ValueError("无效的订单编号")
                exp_ver_raw = body.get("expected_version")
                exp_qty_raw = body.get("expected_quantity")
                exp_upd_raw = body.get("expected_updated_at")
                exp_ver = _strict_int(exp_ver_raw, "委托版本号必须是正整数") if exp_ver_raw is not None else None
                if exp_ver is not None and exp_ver <= 0:
                    raise _InvalidApiParamError("委托版本号必须是正整数")
                exp_qty = _strict_int(exp_qty_raw, "委托数量必须是正整数") if exp_qty_raw is not None else None
                if exp_qty is not None and exp_qty <= 0:
                    raise _InvalidApiParamError("委托数量必须是正整数")
                exp_upd = str(exp_upd_raw) if exp_upd_raw is not None else None
                audit_lock_can = getattr(self.app, "_live_audit_lock", None)
                with (audit_lock_can if audit_lock_can is not None else nullcontext()):
                    with _pinned_audit_clock() as (now_can, now_can_cn):
                        pre_a_can = (
                            self.app._capture_live_audit_pre_external(
                                now_can_cn.date().isoformat()
                            )
                            if now_can_cn.hour < 15
                            else None
                        )
                        cancelled_ord = self.app.broker.cancel_order(
                            order_id,
                            expected_version=exp_ver,
                            expected_quantity=exp_qty,
                            expected_updated_at=exp_upd,
                            require_cas_if_modified=True,
                        )
                        if now_can_cn.hour < 15:
                            self.app._record_live_audit_external_action(
                                "cancel_order",
                                {"order_id": order_id},
                                occurred_at=now_can,
                                pre_state=pre_a_can,
                            )
                self._json(cancelled_ord)
                return
            if parsed.path.startswith("/api/positions/") and parsed.path.endswith("/close"):
                parts = parsed.path.split("/")
                if len(parts) != 5:
                    raise ValueError("无效的股票代码")
                symbol = unquote(parts[3])
                if not symbol.strip():
                    raise ValueError("无效的股票代码")
                order = self.app.close_position(
                    symbol, _optional_float(body.get("price"))
                )
                self._json(order, HTTPStatus.CREATED)
                return
            if parsed.path == "/api/account/reset":
                raw_init_cash = body.get("initial_cash")
                init_cash_val: float | None = None
                if raw_init_cash is not None and raw_init_cash != "":
                    init_cash_val = _optional_float(raw_init_cash)
                    if (
                        init_cash_val is None
                        or not math.isfinite(init_cash_val)
                        or init_cash_val < 10_000.0
                        or init_cash_val > 1e12
                    ):
                        raise PaperTradingError(
                            "初始资金必须是 10,000 至 1,000,000,000,000（1万亿）元之间的有限数字"
                        )
                sync_lock = getattr(self.app, "_auto_sync_lock", None)
                with (sync_lock if sync_lock is not None else nullcontext()):
                    with self.app._strategy_lock:
                        with self.app._status_lock:
                            if self.app._scan_status.get("running"):
                                raise PaperTradingError("全市场扫描正在运行，请等待完成后再重置模拟账户")
                        os_lock_rst = getattr(self.app, "_open_sentiment_lock", None)
                        audit_lock_rst = getattr(self.app, "_live_audit_lock", None)
                        with (os_lock_rst if os_lock_rst is not None else nullcontext()):
                            with (audit_lock_rst if audit_lock_rst is not None else nullcontext()):
                                with _pinned_audit_clock() as (now_rst, now_rst_cn):
                                    rst_day_iso = now_rst_cn.date().isoformat()
                                    rst_intraday = now_rst_cn.hour < 15
                                    # R30-A2: Block reset during [15:00, postclose_housekeeping) audit gap,
                                    # and preserve/stamp post-close housekeeping, reconciliation & sweep
                                    # boundaries when resetting >= 15:00 on a trading day so Day-0 reset
                                    # cash is never spuriously swept and `reconciliation.json` stays intact!
                                    if (
                                        not rst_intraday
                                        and is_cn_trading_day(now_rst_cn.date())
                                        and self.app._in_postclose_audit_gap(rst_day_iso, now_rst)
                                    ):
                                        raise PaperTradingError(
                                            "盘后收尾与日终对账尚未完成，请等待15:05完成后再重置模拟账户"
                                        )
                                    postclose_preserve_rst: dict[str, str] = {}
                                    if not rst_intraday and is_cn_trading_day(now_rst_cn.date()):
                                        rst_stamp_pc = now_rst_cn.isoformat(timespec="seconds")
                                        for pc_k in (
                                            f"postclose_housekeeping:{rst_day_iso}",
                                            f"postclose_eod_ledger_done:{rst_day_iso}",
                                            f"postclose_reconciled:{rst_day_iso}",
                                            f"postclose_fallback_eod_equity:{rst_day_iso}",
                                            f"idle_cash_sweep:{rst_day_iso}",
                                        ):
                                            prev_pc_v = (
                                                self.app.broker.get_metadata(pc_k)
                                                if hasattr(self.app.broker, "get_metadata")
                                                else None
                                            )
                                            postclose_preserve_rst[pc_k] = (
                                                str(prev_pc_v) if prev_pc_v is not None else rst_stamp_pc
                                            )
                                    pre_audit_rst = (
                                        self.app._capture_live_audit_pre_external(rst_day_iso)
                                        if rst_intraday
                                        else None
                                    )
                                    os_enabled_val = bool(self.app._open_sentiment_config.enabled)
                                    active_strat_val = str(self.app.active_strategy)
                                    router_snap_rst = (
                                        self.app._portfolio_router.snapshot()
                                        if hasattr(self.app, "_portfolio_router")
                                        else None
                                    )
                                    cross_rst = getattr(self.app, "_portfolio_cross", None)
                                    tx_rst = (
                                        self.app.broker.atomic_transaction()
                                        if hasattr(self.app.broker, "atomic_transaction")
                                        else nullcontext()
                                    )
                                    with tx_rst:
                                        self.app.broker.reset(init_cash_val)
                                        # Re-persist essential runtime & market-level metadata wiped by `DELETE FROM metadata`!
                                        self.app.broker.set_metadata(
                                            "open_sentiment_brake_enabled",
                                            "1" if os_enabled_val else "0",
                                        )
                                        self.app.broker.set_metadata("active_strategy_key", active_strat_val)
                                        self.app.broker.set_metadata(
                                            "installed_router_profile", STRICT_CASH_GATE_PROFILE
                                        )
                                        if active_strat_val != STRICT_SINGLE_CASH_GATE:
                                            self.app.broker.set_metadata(
                                                "last_manual_strategy_key", active_strat_val
                                            )
                                        if isinstance(router_snap_rst, Mapping) and router_snap_rst:
                                            self.app.broker.set_metadata(
                                                "strict_router_state",
                                                json.dumps(router_snap_rst, ensure_ascii=False),
                                            )
                                        if cross_rst is not None and getattr(cross_rst, "available", False):
                                            self.app.broker.set_metadata(
                                                "last_scan_portfolio_cross",
                                                json.dumps(cross_rst.to_dict(), ensure_ascii=False, sort_keys=True),
                                            )
                                        for pc_k, pc_v in postclose_preserve_rst.items():
                                            self.app.broker.set_metadata(pc_k, pc_v)
                                    self.app._strategy_or_reset_gen = (
                                        int(getattr(self.app, "_strategy_or_reset_gen", 0)) + 1
                                    )
                                    self.app._open_sentiment_snapshot = {}
                                    self.app._open_sentiment_retry_at = 0.0
                                    self.app._open_sentiment_retry_pre_continuous = False
                                    self.app._cached_breadth_rows = None
                                    self.app._defensive_etf_plan = {}
                                    self.app._bear_sleeve_decision = {}
                                    self.app._dragon_decision = {}
                                    if hasattr(self.app, "_position_ma_cache") and isinstance(
                                        self.app._position_ma_cache, dict
                                    ):
                                        self.app._position_ma_cache.clear()
                                    if hasattr(self.app, "_last_activity_overlay_summary"):
                                        self.app._last_activity_overlay_summary = {
                                            "enabled": active_strat_val == STRICT_SINGLE_CASH_GATE,
                                            "as_of": None,
                                            "eligible": 0,
                                            "hot": 0,
                                            "base": 0,
                                            "history_fetch_failures": 0,
                                        }
                                    self.app._hk_retry_after = 0.0
                                    self.app._ca_retry_after = 0.0
                                    self.app._f5_ref_retry_after = 0.0
                                    if rst_intraday:
                                        audit_obj_rst = getattr(self.app, "_live_audit", None)
                                        if (
                                            audit_obj_rst is not None
                                            and hasattr(audit_obj_rst, "has_pre_open_snapshot")
                                            and audit_obj_rst.has_pre_open_snapshot(rst_day_iso)
                                        ):
                                            eff_init_cash = (
                                                float(init_cash_val)
                                                if init_cash_val is not None
                                                else (
                                                    float(self.app.broker.settings_seed.initial_cash)
                                                    if hasattr(self.app.broker, "settings_seed")
                                                    else None
                                                )
                                            )
                                            self.app._record_live_audit_external_action(
                                                "reset_account",
                                                {
                                                    "initial_cash": eff_init_cash,
                                                    "active_strategy": active_strat_val,
                                                    "open_sentiment_brake_enabled": os_enabled_val,
                                                },
                                                occurred_at=now_rst,
                                                pre_state=pre_audit_rst,
                                            )
                                    # R21-4: Immediately re-sync bear-market trend entry gate AFTER reset
                                    # (and after recording `reset_account` so live_audit replays both in order!).
                                    status_lock_rst = getattr(self.app, "_status_lock", None)
                                    raw_reg_rst = getattr(self.app, "_regime_state", None)
                                    if isinstance(raw_reg_rst, Mapping):
                                        with (status_lock_rst if status_lock_rst is not None else nullcontext()):
                                            reg_rst = dict(self.app._regime_state)
                                        if reg_rst.get("available") and hasattr(self.app, "_sync_automatic_trend_entry_gate"):
                                            try:
                                                self.app._sync_automatic_trend_entry_gate(reg_rst)
                                            except Exception:
                                                pass
                self._json(
                    {
                        "reset": True,
                        "account": self.app.broker.dashboard_state()["account"],
                    }
                )
                return
            self._json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def do_PUT(self) -> None:  # noqa: N802
        try:
            if urlparse(self.path).path == "/api/settings":
                self._json(self.app.update_settings(self._body()))
                return
            self._json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def _static(self, path: str) -> None:
        decoded = unquote(path)
        # R30-B2: Blacklist backslash `\` (`%5c`) and anchored/absolute paths BEFORE `.resolve()`
        # so Windows UNC paths (`\\host\share\x`) can NEVER trigger outbound SMB / NTLM / hang!
        if any(ord(ch) < 32 or ord(ch) == 127 or ch in '<>:"|?*\\' for ch in decoded):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        relative = "index.html" if decoded in {"", "/"} else decoded.lstrip("/")
        if Path(relative).is_absolute():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        try:
            web_root_resolved = self.app.web_root.resolve()
            target = (self.app.web_root / relative).resolve()
            if web_root_resolved not in target.parents and target != web_root_resolved:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if not target.exists() or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            content = target.read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _body(self) -> dict[str, Any]:
        if self.headers.get("Transfer-Encoding") is not None:
            raise ValueError("不支持分块传输，请提供 Content-Length")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not str(raw_len).strip():
            return {}
        try:
            length = int(str(raw_len).strip())
        except ValueError as exc:
            raise ValueError("无效的 Content-Length 请求头") from exc
        if length < 0:
            raise ValueError("Content-Length 不能为负数")
        max_body_bytes = 10 * 1024 * 1024
        if length > max_body_bytes:
            raise ValueError(f"请求体过大（超过 {max_body_bytes} 字节限制）")
        if length == 0:
            return {}
        try:
            parsed = json.loads(
                self.rfile.read(length).decode("utf-8"),
                parse_constant=_reject_non_finite_json,
            )
        except RecursionError as exc:
            raise ValueError("请求体 JSON 嵌套过深") from exc
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return parsed

    def _json(self, value: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        # R30-B3: Recursively convert non-finite floats (e.g. `portfolio_router` `dispersion_80th=nan`)
        # to `None` before strict RFC 8259 `allow_nan=False` serialization so `GET /api/dashboard`
        # never crashes with HTTP 400!
        safe_value = _sanitize_json_value(value)
        content = json.dumps(safe_value, ensure_ascii=False, default=str, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _error(self, exc: Exception) -> None:
        is_bad_request = isinstance(exc, (ValueError, PaperTradingError, OverflowError)) or (
            isinstance(exc, DataError)
            and ("股票代码无效" in str(exc) or "不支持周期" in str(exc))
        )
        status = HTTPStatus.BAD_REQUEST if is_bad_request else HTTPStatus.INTERNAL_SERVER_ERROR
        try:
            self._json({"error": str(exc), "type": exc.__class__.__name__}, status)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return

    def log_message(self, format: str, *args: Any) -> None:
        # Keep the terminal readable; errors still surface through API responses.
        return


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self) -> None:
        # Windows may otherwise allow two processes to bind the same address
        # with SO_REUSEADDR semantics and distribute requests between them.
        # A trading dashboard must have exactly one state-owning backend.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_EXCLUSIVEADDRUSE,
                1,
            )
        super().server_bind()

    def __init__(self, address: tuple[str, int], app: DashboardApplication | None = None) -> None:
        super().__init__(address, DashboardHandler)
        self.app = app


def run_dashboard(
    config: AppConfig,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    # R30-B4: Bind the exclusive port FIRST before constructing `DashboardApplication` (which
    # writes SQLite, runs uncommitted-scan recovery, and spawns live trading scheduler threads)!
    server = DashboardServer((host, port), None)
    app: DashboardApplication | None = None
    try:
        app = DashboardApplication(config, project_root=Path.cwd())
        server.app = app
        browser_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
        url = f"http://{browser_host}:{port}"
        print(f"PA 模拟交易看板已启动：{url}")
        if browser_host != host:
            print(f"虚拟局域网监听：{host}:{port}")
        print("当前为完全模拟交易，不连接任何真实券商；按 Ctrl+C 停止。")
        if open_browser:
            threading.Timer(0.8, lambda: webbrowser.open(url)).start()
        try:
            server.serve_forever(poll_interval=0.4)
        except KeyboardInterrupt:
            print("\n模拟交易看板已停止。")
    finally:
        if app is not None:
            app._shutdown.set()
        server.server_close()


def _sanitize_json_value(value: Any) -> Any:
    """Recursively convert non-finite floats (`NaN`/`Inf`/`-Inf`) to `None` for strict JSON output (R30-B3)."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_value(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json_value(v) for v in value]
    return value


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"不支持非有限数值: {token}")


def _first(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    return values[0] if values else default


def _parse_strict_bool(raw: Any, error_msg: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str) and raw.strip().lower() in ("true", "1", "false", "0"):
        return raw.strip().lower() in ("true", "1")
    raise _InvalidApiParamError(error_msg)


_SQLITE_INT64_MIN = -(1 << 63)
_SQLITE_INT64_MAX = (1 << 63) - 1


class _InvalidApiParamError(PaperTradingError, ValueError):
    """Invalid HTTP/API parameter error compatible with both ValueError and PaperTradingError."""


def _strict_finite_float(value: Any, error_msg: str) -> float:
    if isinstance(value, bool) or value in (None, ""):
        raise _InvalidApiParamError(error_msg)
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _InvalidApiParamError(error_msg) from exc
    if not math.isfinite(fv):
        raise _InvalidApiParamError(error_msg)
    return fv


def _strict_int(value: Any, error_msg: str) -> int:
    if isinstance(value, bool) or value in (None, ""):
        raise _InvalidApiParamError(error_msg)
    if isinstance(value, int):
        if not (_SQLITE_INT64_MIN <= value <= _SQLITE_INT64_MAX):
            raise _InvalidApiParamError(error_msg)
        return value
    if isinstance(value, str):
        s_clean = value.strip()
        s_body = s_clean[1:] if s_clean[:1] in "+-" else s_clean
        if s_body and s_body.isascii() and s_body.isdigit():
            try:
                iv_s = int(s_clean)
            except (ValueError, OverflowError) as exc:
                raise _InvalidApiParamError(error_msg) from exc
            if not (_SQLITE_INT64_MIN <= iv_s <= _SQLITE_INT64_MAX):
                raise _InvalidApiParamError(error_msg)
            return iv_s
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _InvalidApiParamError(error_msg) from exc
    if not math.isfinite(fv) or not fv.is_integer():
        raise _InvalidApiParamError(error_msg)
    iv = int(fv)
    if not (_SQLITE_INT64_MIN <= iv <= _SQLITE_INT64_MAX):
        raise _InvalidApiParamError(error_msg)
    return iv


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise _InvalidApiParamError("数值参数必须是有限数字")
    try:
        fv = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise _InvalidApiParamError("数值参数必须是有限数字") from exc
    if not math.isfinite(fv):
        raise _InvalidApiParamError("数值参数必须是有限数字")
    return fv


def _now() -> str:
    return _dash_cn_now().isoformat(timespec="seconds")


def _strategy_spec(key: str | None):
    if not key:
        return None
    return STRATEGY_SPECS.get(key) or COMPONENT_STRATEGY_SPECS.get(key)


def _next_weekday(value: date) -> date:
    """Next Monday-Friday date (exchange holidays are not modelled here)."""
    following = value + timedelta(days=1)
    while following.weekday() >= 5:
        following += timedelta(days=1)
    return following


PURE_CASH_PAUSE_OVERLAYS = frozenset({"fast_exhaustion_cash", "fast_fade_cash"})


def _route_overlay(route: Mapping[str, Any]) -> str:
    return str(route.get("environment_overlay") or route.get("overlay") or "")


def _c03_reduced(route: str, regime: Mapping[str, Any]) -> bool:
    """Apply the MA entry signal only to the parallel sleeve of these two routes."""
    return route in (TREND, SMALL_REVERSAL) and bool(regime.get("entry_ma_blocked"))


def _effective_execution_strategy(route: dict[str, Any]) -> str:
    """Resolve the active execution strategy for automatic STRICT_SINGLE_CASH_GATE mode.

    Before market data is available (`available=False`), stays `"cash"` so the
    dashboard reports "等待市场数据".  Overheat / breadth-fade protection
    overlays (`fast_exhaustion_cash`, `fast_fade_cash`) also stay pure `"cash"`
    (genuine pause on new entries instead of handing off to the bear sleeve).
    Genuine bear/weak-market `cash` windows delegate execution to
    `BEAR_CASH_SLEEVE`.
    """
    route_key = str(route.get("route") or CASH)
    if (
        route_key == CASH
        and bool(route.get("available"))
        and _route_overlay(route) not in PURE_CASH_PAUSE_OVERLAYS
    ):
        return BEAR_CASH_SLEEVE
    return route_key


def _strategy_display_label(key: str) -> str:
    if key == CASH:
        return "存在熊市风险"
    spec = _strategy_spec(key)
    return spec.label if spec is not None else key


def _risk_language(value: str) -> str:
    return (
        value.replace("保持现金", "暂停新开仓")
        .replace("弱势横盘现金", "弱势横盘熊市风险防御")
        .replace("隐藏过渡：现金", "熊市恢复缓冲期（防御）")
        .replace("：现金", "：存在熊市风险")
    )


def _portfolio_route_status_label(route: dict[str, Any]) -> str:
    route_key = str(route.get("route") or CASH)
    pending_key = str(route.get("pending_route") or "")
    pending_days = int(route.get("pending_days") or 0)
    parameters = route.get("parameters") or {}
    required_days = int(
        parameters.get(
            "switch_confirmation_days",
            FROZEN_PARAMETERS.switch_confirmation_days,
        )
    )
    if pending_key:
        pending_label = _strategy_display_label(pending_key)
        progress = f"{max(1, pending_days)}/{required_days}"
        if route_key == CASH:
            if _route_overlay(route) in PURE_CASH_PAUSE_OVERLAYS:
                return f"过热保护·纯空仓停开；等待{pending_label}确认（{progress}）"
            return f"等待{pending_label}确认（{progress}）"
        return (
            f"当前{_strategy_display_label(route_key)}；"
            f"等待{pending_label}确认（{progress}）"
        )
    if route_key == CASH:
        if not bool(route.get("available", True)):
            return "等待市场数据"
        if _route_overlay(route) in PURE_CASH_PAUSE_OVERLAYS:
            return "过热保护·纯空仓停开"
        return "熊市空窗双引擎（存在熊市风险）"
    return _strategy_display_label(route_key)


def _portfolio_recommendation(
    route: dict[str, Any],
    *,
    automatic_mode: bool,
    bear_decision: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Describe the frozen total-strategy decision without changing its brain.

    The automatic switch controls execution only.  Manual mode must continue to
    show the same portfolio-router decision instead of falling back to the old
    one-layer A500 environment hint.
    """

    route_key = str(route.get("route") or CASH)
    pending_key = str(route.get("pending_route") or "")
    available = bool(route.get("available", True))
    status = _portfolio_route_status_label(route)
    manual_suffix = "（自动未接管，仅供手动参考）"
    if route_key in ROUTED_STRATEGIES:
        rec_key: str | None = route_key
    elif (
        route_key == CASH
        and available
        and not pending_key
        and _route_overlay(route) not in PURE_CASH_PAUSE_OVERLAYS
    ):
        rec_key = BEAR_CASH_SLEEVE
    else:
        rec_key = None
    reason = _risk_language(
        str(route.get("reason") or "等待总策略完成市场计算")
    )
    if rec_key == BEAR_CASH_SLEEVE and isinstance(bear_decision, dict) and bear_decision.get("reason"):
        reason = f"{reason}；{bear_decision['reason']}"
    elif rec_key == CROWDING and not bool((route.get("metrics") or {}).get("crowd_signal_active")):
        reason = f"{reason}；强牛分化避雷期未触发3日抱团确认，自动保持空仓防御、不盲目追高"
    return {
        "key": rec_key,
        "label": status if automatic_mode else f"{status}{manual_suffix}",
        "title": (
            f"总策略正在运行：{status}"
            if automatic_mode
            else f"总策略建议：{status}{manual_suffix}"
        ),
        "reason": reason,
        "source": "strict_single_cash_gate_405",
        "automatic_applied": automatic_mode,
    }


def _portfolio_route_for_display(
    route: dict[str, Any], router_state: dict[str, Any] | None = None
) -> dict[str, Any]:
    output = dict(route)
    route_key = str(output.get("route") or CASH)
    pending_key = str(output.get("pending_route") or "")
    output["route_label"] = (
        "过热保护·纯空仓停开"
        if route_key == CASH and _route_overlay(output) in PURE_CASH_PAUSE_OVERLAYS
        else _strategy_display_label(route_key)
    )
    output["pending_route_label"] = (
        _strategy_display_label(pending_key) if pending_key else None
    )
    output["status_label"] = _portfolio_route_status_label(output)
    raw_reason = str(output.get("reason") or "")
    output["risk_active"] = bool(
        route_key == CASH
        and not pending_key
        and bool(output.get("available", True))
        and any(
            marker in raw_reason
            for marker in ("熊市", "弱势", "过渡", "风险")
        )
    )
    confirmations: list[dict[str, Any]] = []
    if pending_key:
        confirmations.append(
            {
                "key": "route",
                "label": f"等待{_strategy_display_label(pending_key)}确认",
                "days": int(output.get("pending_days") or 0),
                "required_days": int(
                    (output.get("parameters") or {}).get(
                        "switch_confirmation_days",
                        FROZEN_PARAMETERS.switch_confirmation_days,
                    )
                ),
            }
        )
    state = router_state or {}
    confirmation_specs = (
        ("bull", "牛市信号形成", "牛市信号解除", 3),
        (
            "small",
            "小盘优势形成",
            "小盘优势解除",
            FROZEN_PARAMETERS.small_confirmation_days,
        ),
        (
            "cash_gate",
            "存在熊市风险",
            "熊市风险解除",
            FROZEN_PARAMETERS.cash_confirmation_days,
        ),
    )
    for key, forming_label, clearing_label, required in confirmation_specs:
        pending_value = state.get(f"{key}_pending")
        days = int(state.get(f"{key}_pending_days") or 0)
        if pending_value is None or days <= 0:
            continue
        confirmations.append(
            {
                "key": key,
                "label": forming_label if bool(pending_value) else clearing_label,
                "days": days,
                "required_days": required,
            }
        )
    output["confirmations"] = confirmations
    output["reason"] = _risk_language(str(output.get("reason") or ""))
    return output


def _parse_valid_cn_trading_bar_time(raw: Any) -> datetime | None:
    """Parse an ISO scan/bar timestamp into tz-naive CN local datetime on a valid CN trading date."""
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        dt = datetime.fromisoformat(txt.replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
    d = dt.date()
    if d.weekday() >= 5:
        return None
    if d.year >= 2025 and not is_cn_trading_day(d):
        return None
    return dt


def _json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _restore_cross_section_metrics(raw: str | None) -> CrossSectionMetrics:
    data = _json_object(raw)
    if not data or not bool(data.get("available")):
        return compute_cross_section_metrics((), {})
    try:
        known = {
            k: data[k]
            for k in CrossSectionMetrics.__dataclass_fields__
            if k in data
        }
        return CrossSectionMetrics(**known)
    except (TypeError, ValueError):
        return compute_cross_section_metrics((), {})


def _scheduled_strategy_checkpoint(now: datetime) -> str | None:
    now_cn = _to_cn_naive_dt(now)
    if not is_cn_trading_day(now_cn.date()):
        return None
    minute = now_cn.hour * 60 + now_cn.minute
    if 9 * 60 + 10 <= minute < 9 * 60 + 30:
        return "preopen"
    if minute >= 15 * 60 + 10:
        return "postclose"
    return None


def _has_fresh_session_quote(
    quotes: dict[str, RealtimeQuote],
    now: datetime,
    *,
    max_age_seconds: int = 300,
) -> bool:
    """Prove that today is genuinely trading before advancing the curve.

    A weekday/time check alone mistakes exchange holidays for open sessions.
    Requiring a recent exchange trade timestamp also freezes sampling during
    provider outages instead of manufacturing flat points from stale quotes.
    """

    comparable_now = _to_cn_naive_dt(now)
    for quote in quotes.values():
        traded_at = _parse_cn_naive_dt(getattr(quote, "last_trade_time", None))
        if traded_at is None:
            continue
        raw_recv = getattr(quote, "received_at", None)
        if raw_recv:
            recv_dt = _parse_cn_naive_dt(raw_recv)
            if recv_dt is not None and recv_dt.date() == comparable_now.date() and traded_at > recv_dt:
                continue
        age = (comparable_now - traded_at).total_seconds()
        if (
            traded_at.date() == comparable_now.date()
            and order_matching_session_open(traded_at)
            and 0 <= age <= max(1, int(max_age_seconds))
        ):
            return True
    return False


def _quote_intraday_vwap(quote: Any) -> float | None:
    """Compute unit-safe intraday VWAP from a RealtimeQuote (handles volume in lots OR shares)."""
    price = _safe_finite_float(getattr(quote, "price", 0.0))
    volume = _safe_finite_float(getattr(quote, "volume", 0.0))
    amount = _safe_finite_float(getattr(quote, "amount", 0.0))
    return cumulative_vwap(price, volume, amount, _safe_finite_float(getattr(quote, "low", 0.0)),
                           _safe_finite_float(getattr(quote, "high", 0.0)))


def _quote_overlay(quote: RealtimeQuote) -> dict[str, Any]:
    return {
        "last_price": quote.price,
        "pct_change": quote.pct_change,
        "previous_close": quote.previous_close,
        "day_open": quote.open,
        "day_high": quote.high,
        "day_low": quote.low,
        "volume": quote.volume,
        "amount": quote.amount,
        "turnover_rate": quote.turnover_rate,
        "quote_time": quote.last_trade_time,
        "quote_received_at": quote.received_at,
        "quote_source": quote.source,
        "quote_available": True,
    }
