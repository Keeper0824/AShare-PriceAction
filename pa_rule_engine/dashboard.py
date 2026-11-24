from __future__ import annotations

import json
import mimetypes
import socket
import threading
import time
import traceback
import webbrowser
from dataclasses import replace
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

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
from .config import AppConfig
from .background_checks import BackgroundChecks, readable_error
from .data import DataError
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
from .market import MarketScanResult, MarketWideScanner, RankedOpportunity
from .market_feeds import ResilientKlineProvider, ResilientRealtimeProvider, ResilientUniverseProvider
from .market_regime import A500SlowRegime, order_policy, unknown_state
from .paper_broker import PaperBroker, PaperTradingError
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
    StrictSingleCashGateRouter,
    compute_cross_section_metrics,
    new_board_trend_overlay_allowed,
    select_portfolio_symbols,
)
from .realtime import (
    EastMoneyRealtimeProvider,
    RealtimeQuote,
    market_status,
    order_matching_session_open,
)
from .report import write_market_scan_report
from .service import AnalysisService
from .strategy_router import (
    COMPONENT_STRATEGY_SPECS,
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
from .universe import is_main_board_symbol


class DashboardApplication:
    def __init__(self, config: AppConfig, *, project_root: Path | None = None) -> None:
        self.base_config = config
        self.root = project_root or Path.cwd()
        self.web_root = self.root / "web"
        self.broker = PaperBroker(config.paper_trading)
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
            str(self._portfolio_route["route"])
            if self.active_strategy == STRICT_SINGLE_CASH_GATE
            else self.active_strategy
        )
        initial_config_key = (
            self.execution_strategy
            if self.execution_strategy in ROUTED_STRATEGIES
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
        self.realtime_provider = ResilientRealtimeProvider()
        self.analysis_service = AnalysisService(self.config, provider=ResilientKlineProvider())
        self.scanner = MarketWideScanner(
            self.config, self.analysis_service,
            universe_provider=ResilientUniverseProvider(
                cache_path="cache/a_share_universe_multisource_v1.json",
                cache_hours=self.config.market_scan.universe_cache_hours),
        )
        self._status_lock = threading.RLock()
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
        self._portfolio_cross = compute_cross_section_metrics((), {})
        self._activity_history_cache: dict[tuple[str, str], Any] = {}
        self._last_activity_overlay_summary: dict[str, Any] = {
            "enabled": self.active_strategy == STRICT_SINGLE_CASH_GATE,
            "as_of": None,
            "eligible": 0,
            "hot": 0,
            "base": 0,
            "history_fetch_failures": 0,
        }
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
        self._background_checks.launch("市场状态", self._checked_market_regime, interval=900.)
        self._scheduler = threading.Thread(
            target=self._scheduler_loop, name="paper-auto-scheduler", daemon=True
        )
        self._scheduler.start()

    def dashboard_payload(self) -> dict[str, Any]:
        latest_scan = self._load_latest_scan()
        last_scan_strategy = self.broker.get_metadata("last_scan_strategy_key")
        latest_scan["strategy_key"] = last_scan_strategy
        latest_scan["strategy_label"] = (
            _strategy_spec(last_scan_strategy).label
            if _strategy_spec(last_scan_strategy) is not None
            else "未知策略"
        )
        latest_scan["stale_strategy"] = last_scan_strategy != self.active_strategy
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
            quotes = self.realtime_provider.fetch_many(symbols)
            self.broker.mark_to_market(
                {
                    symbol: quote.price
                    for symbol, quote in quotes.items()
                    if symbol in {item["symbol"] for item in base_state["positions"]}
                },
                marked_at=max(
                    (quote.received_at for quote in quotes.values()), default=_now()
                ),
            )
        except Exception as exc:  # noqa: BLE001
            quote_error = str(exc)

        state = self.broker.dashboard_state()
        self._enrich_live_state(state, latest_scan, quotes, quote_error)
        feed_status = getattr(getattr(self.analysis_service, "provider", None), "status", None)
        if callable(feed_status):
            state["data_feeds"] = feed_status()
        automatic_mode = self.active_strategy == STRICT_SINGLE_CASH_GATE
        with self._status_lock:
            state["scan_status"] = dict(self._scan_status)
            state["scan_status"]["background_checks"] = self._background_checks.snapshot()
            size = int(latest_scan.get("universe_size") or 0)
            if (size and int(latest_scan.get("analyzed") or 0)/size < .95
                    and not state["scan_status"].get("running")
                    and state["scan_status"].get("stage") in {"idle", "waiting", "complete", "partial"}):
                state["scan_status"].update(stage="data_error",
                    message="上一次扫描行情覆盖不足95%，等待自动重试；旧榜单不能同步为新买单")
            state["market_regime"] = dict(self._regime_state)
            state["strategy_environment"] = dict(self._strategy_environment)
            recommendation = _portfolio_recommendation(
                self._portfolio_route,
                automatic_mode=automatic_mode,
            )
        spec = _strategy_spec(self.active_strategy)
        if spec is None:  # Defensive guard for metadata created by a future build.
            spec = STRATEGY_SPECS[TREND]
        active_display_label = "自动" if automatic_mode else spec.label
        strict_switch_protection = bool(
            state["settings"].get("strict_switch_protection", True)
        )
        strategy_cards = []
        for key in MANUAL_STRATEGIES:
            card_spec = _strategy_spec(key)
            if card_spec is None:
                continue
            strategy_cards.append(
                {
                    **card_spec.to_dict(),
                    "active": key == self.active_strategy,
                    "auto_selected": automatic_mode
                    and key == self.execution_strategy,
                    "recommended": key == recommendation.get("key"),
                    "component": key in COMPONENT_STRATEGY_SPECS,
                    "selectable": True,
                }
            )
        state["strategy_control"] = {
            "active_key": self.active_strategy,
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
                    "自动切换只撤销旧策略未成交买单，并给旧自动仓挂卖单；"
                    "严格换仓保护开启，旧自动仓清完后新策略才买。手动仓不受影响"
                    if strict_switch_protection
                    else "自动切换只撤销旧策略未成交买单，并给旧自动仓挂卖单；"
                    "严格换仓保护关闭，新策略会使用动态剩余预算同步建仓。手动仓不受影响"
                )
                if self.active_strategy == STRICT_SINGLE_CASH_GATE
                else "手动切换只撤销旧策略未成交买单；已有持仓及其卖出、保护条件全部保留"
            ),
            "portfolio_router": _portfolio_route_for_display(
                self._portfolio_route, self._portfolio_router.snapshot()
            ),
        }
        state["engine"] = {
            "market_timeframe": self.config.market_scan.timeframe,
            "top_n": self.config.market_scan.top_n,
            "profile": self.config.profile,
            "watchlist": list(self.config.watchlist),
            "reports_dir": self.config.reports_dir,
            "strategy_name": active_display_label,
            "strategy_key": self.active_strategy,
            "strategy_version": (
                "strict_single_cash_gate_405+dual_guard+fast_fade+"
                "new_board_q25_main30_delta0+activity_peer_sizing_175_160_200_bull110+"
                "volume_surge_b20_r7_x175_n1_size175_trend_small+"
                "small_volume_stagnation_tp_b20_x150_gain8+"
                "pa_priority_trend_fast+trend_profit_trail_a25_g15"
            ),
            "entry_selection_policy": {
                "order": [
                    "market_router",
                    "technical_gate",
                    "price_action_priority_for_trend_and_fast",
                    "position_overlays",
                ],
                "plain_language": "市场先选唯一子策略，原技术条件决定能不能买；趋势回调和快速突破再按走势结构质量排先后，活跃与倍量最后只调整买入份额",
                "score_policy": "不放宽冻结技术门槛；价格行为只重排已合格候选，涨停活跃度与倍量仍不重复混入技术分",
                "trend_raw_score": {
                    "strong_bull_min": int(self.config.market_scan.min_raw_trade_score),
                    "sideways_min": int(self.config.market_regime.sideways_trend_min_raw_score),
                },
            },
            "execution_strategy_key": self.execution_strategy,
            "execution_strategy_label": (
                _portfolio_route_status_label(self._portfolio_route)
                if automatic_mode
                else (_strategy_spec(self.execution_strategy) or spec).label
            ),
            "strategy_stack": {
                "environment": spec.environment,
                "entry": "；".join(spec.entry_rules),
                "exit": "；".join(spec.exit_rules),
                "evidence": spec.evidence,
            },
            "ma_trailing": {
                "enabled": (
                    self.active_strategy == TREND
                    and self.config.paper_trading.ma_trailing_enabled
                ),
                "period": self.config.paper_trading.ma_trailing_period,
                "checkpoint": self.config.paper_trading.ma_trailing_checkpoint,
                "activation": self.config.paper_trading.ma_trailing_activation,
                "replace_tp2": self.config.paper_trading.ma_trailing_replace_tp2,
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
                "main_board_only": False,
                "small_cap_unchanged": False,
                "base_multiplier": ACTIVITY_BASE_MULTIPLIER,
                "hot_multiplier": ACTIVITY_HOT_MULTIPLIER,
                "peer_confirmed_multiplier": ACTIVITY_PEER_CONFIRMED_MULTIPLIER,
                "strong_bull_multiplier": ACTIVITY_STRONG_BULL_MULTIPLIER,
                "annual_limit_ups": ACTIVITY_ANNUAL_LIMIT_UPS,
                "recent_limit_ups": ACTIVITY_RECENT_LIMIT_UPS,
                "heat_top_n": ACTIVITY_HEAT_TOP_N,
                "volume_surge": {
                    "targets": [TREND, SMALL_REVERSAL],
                    "baseline_days": VOLUME_SURGE_BASELINE_DAYS,
                    "recent_days": VOLUME_SURGE_RECENT_DAYS,
                    "multiple": VOLUME_SURGE_MULTIPLE,
                    "minimum_days": VOLUME_SURGE_MINIMUM_DAYS,
                    "sizing_multiplier": VOLUME_SURGE_SIZING_MULTIPLIER,
                    "combined_max_multiplier": COMBINED_SIZING_MAX_MULTIPLIER,
                },
                "latest": dict(
                    getattr(
                        self,
                        "_last_activity_overlay_summary",
                        {
                            "enabled": False,
                            "as_of": None,
                            "eligible": 0,
                            "hot": 0,
                            "base": 0,
                            "history_fetch_failures": 0,
                        },
                    )
                ),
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

        before = self.broker.get_settings()
        updated = self.broker.update_settings(values)
        changed_boards = [
            key
            for key in ("chinext_enabled", "star_market_enabled")
            if key in values and bool(before.get(key)) != bool(updated.get(key))
        ]
        response = dict(updated)
        response.update(
            board_permissions_changed=changed_boards,
            scan_started=False,
            scan_queued=False,
        )
        if not changed_boards:
            return response

        snapshot = self._board_permission_snapshot(updated)
        self.broker.set_metadata(
            "scan_board_permissions_stale",
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
        )
        with self._status_lock:
            running = bool(self._scan_status["running"])
            if running:
                self._rescan_after_current = True
        if running:
            response["scan_queued"] = True
            self._set_status(
                "permission_changed",
                "板块权限已保存；当前扫描完成后将按新股票池自动重扫",
            )
            return response

        account = self.broker.dashboard_state()["account"]
        started = self.start_scan(
            import_signals=bool(account["auto_enabled"]),
            force_recalculate=True,
            trigger="board_permission_changed",
        )
        response["scan_started"] = started
        if not started:
            with self._status_lock:
                self._rescan_after_current = True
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
        started = self.start_scan(
            import_signals=bool(account["auto_enabled"]),
            force_recalculate=True,
            trigger="queued_board_permission_changed",
        )
        if not started:
            with self._status_lock:
                self._rescan_after_current = True
        return started

    def set_active_strategy(self, key: str) -> dict[str, Any]:
        if key not in SELECTABLE_STRATEGIES:
            raise PaperTradingError(f"不支持策略：{key}")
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
        with self._strategy_lock:
            target_spec = _strategy_spec(key)
            if target_spec is None:
                raise PaperTradingError(f"不支持策略：{key}")
            cancelled = self.broker.cancel_pending_signals(
                f"切换至{target_spec.label}，只撤销旧策略尚未成交的买单"
            )
            previous_provider = self.analysis_service.provider
            previous_universe = self.scanner.universe_provider
            requested_execution = (
                str(self._portfolio_route.get("route") or CASH)
                if key == STRICT_SINGLE_CASH_GATE
                else key
            )
            config_key = (
                requested_execution
                if requested_execution in ROUTED_STRATEGIES
                else TREND
            )
            self.config = strategy_config(self.base_config, config_key)
            self.analysis_service = AnalysisService(
                self.config, provider=previous_provider
            )
            self.scanner = MarketWideScanner(
                self.config,
                self.analysis_service,
                universe_provider=previous_universe,
            )
            self.active_strategy = key
            self.execution_strategy = requested_execution
            self.broker.set_metadata("active_strategy_key", key)
            if key != STRICT_SINGLE_CASH_GATE:
                self.broker.set_metadata("last_manual_strategy_key", key)
            self.broker.set_metadata("active_strategy_changed_at", _now())
        self._set_status(
            "waiting",
            f"已切换至{target_spec.label}；请重新扫描生成该策略候选",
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
    ) -> bool:
        with self._status_lock:
            if self._scan_status["running"]:
                return False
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
            args=(import_signals, force_recalculate, trigger, schedule_key),
            name="dashboard-market-scan",
            daemon=True,
        )
        thread.start()
        return True

    def sync_latest_signals(self) -> list[dict[str, Any]]:
        with self._status_lock:
            if self._scan_status.get("running") or self._scan_status.get("stage") in {"data_error", "error"}:
                raise PaperTradingError("本轮扫描未完成或行情不完整，请等待扫描恢复后再同步挂单")
        latest = self._load_latest_scan()
        size = int(latest.get("universe_size") or 0)
        if size and int(latest.get("analyzed") or 0)/size < .95:
            raise PaperTradingError("保存的榜单行情覆盖不足95%，请完成一次有效扫描后再同步挂单")
        if self.config.market_regime.enabled and not self._regime_state.get("available"):
            raise PaperTradingError("A500市场状态暂不可用，暂不从榜单创建新买单")
        if self.broker.get_metadata("last_scan_strategy_key") != self.active_strategy:
            raise PaperTradingError("最新榜单属于旧策略，请先按当前策略重新扫描")
        if not self._last_scan_permissions_match():
            raise PaperTradingError("板块权限已经变化，最新榜单正在按新股票池重算")
        return self.broker.sync_signals(
            self._regime_adjusted_opportunities(latest.get("opportunities") or [])
        )

    def analyze_symbol(self, symbol: str, timeframe: str) -> dict[str, Any]:
        result = self.analysis_service.analyze_symbol(symbol, timeframe=timeframe)
        payload = result.to_dict()
        try:
            payload["realtime_quote"] = self.realtime_provider.fetch(
                result.symbol, force=True
            ).to_dict()
        except Exception as exc:  # noqa: BLE001
            payload["realtime_quote"] = {
                "quote_available": False,
                "error": str(exc),
            }
        return payload

    def quote(self, symbol: str) -> dict[str, Any]:
        return self.realtime_provider.fetch(symbol, force=True).to_dict()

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
        quote = self.realtime_provider.fetch(symbol, force=True)
        return self.broker.submit_manual_order(
            symbol=quote.symbol,
            name=quote.name or name,
            side=side,
            quantity=quantity,
            price=price,
            current_price=quote.price,
            order_type=order_type,
            quoted_at=quote.last_trade_time,
            stop_loss=stop_loss,
            target1=target1,
            target2=target2,
        )

    def close_position(
        self, symbol: str, price: float | None = None
    ) -> dict[str, Any]:
        state = self.broker.dashboard_state()
        position = next(
            (
                item
                for item in state["positions"]
                if str(item["symbol"]) == str(symbol)
            ),
            None,
        )
        if position is None:
            raise PaperTradingError("没有该股票的模拟持仓")
        sellable = int(position.get("available_sell_quantity") or 0)
        if sellable <= 0:
            raise PaperTradingError("T+1限制：当前没有可卖数量")
        quote = self.realtime_provider.fetch(str(symbol), force=True)
        trigger_price = float(price or quote.price)
        return self.broker.submit_manual_order(
            symbol=quote.symbol,
            name=quote.name or str(position.get("name") or symbol),
            side="SELL",
            quantity=sellable,
            price=trigger_price,
            current_price=quote.price,
            order_type="LIMIT",
            quoted_at=quote.last_trade_time,
        )

    def _enrich_live_state(
        self,
        state: dict[str, Any],
        latest_scan: dict[str, Any],
        quotes: dict[str, RealtimeQuote],
        quote_error: str | None,
    ) -> None:
        for position in state["positions"]:
            quote = quotes.get(str(position["symbol"]))
            if quote:
                position.update(_quote_overlay(quote))
            else:
                position["quote_available"] = False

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
            "error": quote_error or self.realtime_provider.last_error,
        }

        # Add a non-persistent endpoint only during continuous trading.  The
        # scheduler persists one real point per minute; outside market hours
        # the chart must remain stationary instead of moving with quote-cache
        # refresh timestamps.
        account = state["account"]
        if (
            received_at
            and state["equity_curve"]
            and order_matching_session_open(datetime.now())
            and _has_fresh_session_quote(quotes, datetime.now())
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
            peak = 0.0
            max_drawdown = 0.0
            for point in state["equity_curve"]:
                equity = float(point["equity"])
                peak = max(peak, equity)
                if peak:
                    max_drawdown = max(max_drawdown, (peak - equity) / peak * 100)
            state["performance"]["max_drawdown_pct"] = max_drawdown

    def _scan_job(
        self,
        import_signals: bool | None,
        force_recalculate: bool,
        trigger: str,
        schedule_key: str | None,
    ) -> None:
        try:
            self._set_status(
                "market_state",
                "正在强制计算A500市场状态和本轮应运行的策略",
            )
            self._checked_market_regime()
            self._set_status(
                "positions",
                "只更新信号与挂单；成交必须等待连续竞价时段的实时价格",
            )

            board_permissions = self.broker.get_settings()
            board_names = ["沪深主板"]
            if board_permissions.get("chinext_enabled"):
                board_names.append("创业板")
            if board_permissions.get("star_market_enabled"):
                board_names.append("科创板")
            self._set_status(
                "scanning", f"正在扫描全部符合条件的{'、'.join(board_names)}股票"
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
                progress=False,
            )
            scanned_permissions = self._board_permission_snapshot(board_permissions)
            current_permissions = self._board_permission_snapshot(
                self.broker.get_settings()
            )
            if scanned_permissions != current_permissions:
                with self._status_lock:
                    self._rescan_after_current = True
                    self._scan_status.update(
                        running=False,
                        stage="permission_changed",
                        message="扫描期间板块权限发生变化，正在按新股票池重新扫描",
                        finished_at=_now(),
                        error=None,
                    )
                self._restart_queued_permission_scan()
                return
            # Incomplete breadth must not switch strategies, advance counters,
            # cancel existing orders or produce new automatic buys.
            self._validate_scan_data(result)
            expired_auto_orders = 0
            stagnation_exit_orders: list[dict[str, Any]] = []
            trend_trail_orders: list[dict[str, Any]] = []
            if result.bar_time:
                # The daily scan is the market-wide lifecycle checkpoint.  An
                # automatic signal made from T close is valid through the next
                # trading session only; it must not survive after that session
                # has produced a closed daily bar.  Manual orders are excluded
                # inside the broker method and remain valid until cancelled.
                expired_auto_orders = self.broker.expire_pending_auto_signals(
                    result.bar_time
                )
            route_changed = False
            strict_switch_protection = bool(
                self.broker.get_settings().get("strict_switch_protection", True)
            )
            # Keep the frozen total-strategy brain current even in manual mode.
            # The automatic switch decides whether this recommendation is
            # executed; it must not decide which recommendation engine is used.
            self._update_portfolio_route(force=force_recalculate)
            if self.active_strategy == STRICT_SINGLE_CASH_GATE:
                previous_route = self.execution_strategy
                target_route = str(self._portfolio_route.get("route") or CASH)
                route_changed = target_route != previous_route
                if route_changed:
                    self.broker.cancel_pending_signals(
                        f"自动切换至{_strategy_display_label(target_route)}，"
                        "撤销旧策略尚未成交的买单"
                    )
                    self._rebuild_execution_strategy(target_route)
                if target_route in {SMALL_REVERSAL, CROWDING}:
                    result = self._portfolio_level_result(result, target_route)
                elif target_route == CASH:
                    result = replace(result, opportunities=(), confirmed=0)
                elif route_changed:
                    if strict_switch_protection:
                        result = replace(result, opportunities=(), confirmed=0)
                    else:
                        self._set_status(
                            "route_rescore",
                            "旧仓正在挂卖；使用已获取行情计算新策略候选",
                        )
                        result = self.scanner.reanalyze_cached(
                            result,
                            top_n=self.config.market_scan.top_n,
                            workers=self.config.market_scan.workers,
                            main_board_first=True,
                            priority_strategy=target_route,
                        )
            elif self.active_strategy in {SMALL_REVERSAL, CROWDING}:
                result = self._portfolio_level_result(result, self.active_strategy)
            adjusted_opportunities = self._regime_adjusted_opportunities(
                [item.to_dict() for item in result.opportunities]
            )
            adjusted_opportunities = self._activity_adjusted_opportunities(
                adjusted_opportunities
            )
            allowed_symbols = {
                str((item.get("analysis") or {}).get("symbol") or "")
                for item in adjusted_opportunities
            }
            result = replace(
                result,
                opportunities=tuple(
                    item
                    for item in result.opportunities
                    if item.result.symbol in allowed_symbols
                ),
                confirmed=len(allowed_symbols),
            )
            if self.active_strategy == STRICT_SINGLE_CASH_GATE:
                self.broker.queue_strict_route_exits(
                    str(self._portfolio_route.get("route") or CASH),
                    allowed_symbols=allowed_symbols,
                )
            if result.bar_time:
                trend_trail_orders = self.broker.refresh_trend_profit_trails(
                    {
                        str(symbol): tuple(fetched.bars)
                        for symbol, fetched in self.scanner.last_fetches.items()
                    }
                )
                stagnation_exit_orders = (
                    self.broker.queue_small_cap_volume_stagnation_exits(
                        {
                            str(symbol): tuple(fetched.bars)
                            for symbol, fetched in self.scanner.last_fetches.items()
                        }
                    )
                )
            write_market_scan_report(result, self.config.reports_dir)
            self.broker.set_metadata("last_scan_strategy_key", self.active_strategy)
            self.broker.set_metadata(
                "last_scan_board_permissions",
                json.dumps(scanned_permissions, ensure_ascii=False, sort_keys=True),
            )
            self.broker.delete_metadata("scan_board_permissions_stale")
            auto = self.broker.dashboard_state()["account"]["auto_enabled"]
            should_import = auto if import_signals is None else import_signals
            created = []
            route_ready = (
                self.active_strategy != STRICT_SINGLE_CASH_GATE
                or (
                    str(self._portfolio_route.get("route") or CASH) != CASH
                    and (
                        not strict_switch_protection
                        or self.broker.strict_route_ready(
                            str(self._portfolio_route.get("route") or CASH)
                        )
                    )
                )
            )
            can_import_after_change = (
                not route_changed or not strict_switch_protection
            )
            if should_import and route_ready and can_import_after_change:
                self._set_status("orders", "正在按风控参数创建模拟条件单")
                created = self.broker.sync_signals(adjusted_opportunities)
            if result.bar_time:
                self.broker.set_metadata("last_auto_scan_bar", result.bar_time.isoformat())
            if schedule_key:
                self.broker.set_metadata(schedule_key, _now())
            decision_label = (
                _portfolio_route_status_label(self._portfolio_route)
                if self.active_strategy == STRICT_SINGLE_CASH_GATE
                else (_strategy_spec(self.active_strategy) or STRATEGY_SPECS[TREND]).label
            )
            with self._status_lock:
                self._scan_failures = 0
                self._scan_retry_at = 0.
                self._scan_status.update(
                    running=False,
                    stage="partial" if result.error_count else "complete",
                    message=(
                        f"扫描完成：{result.analyzed}/{result.universe_size}只成功，"
                        f"市场状态为{self._regime_state.get('public_label') or '待确认'}，"
                        f"本轮运行{decision_label}；Top {len(result.opportunities)}，"
                        f"新增模拟挂单 {len(created)} 笔"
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
            self._restart_queued_permission_scan()
        except Exception as exc:  # noqa: BLE001
            if schedule_key:
                self.broker.delete_metadata(schedule_key)
            with self._status_lock:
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
            self._restart_queued_permission_scan()

    def _validate_scan_data(self, result: MarketScanResult) -> None:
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
            state = self._regime_state
            if not state.get("available") or str(state.get("date") or "")[:10] != result.bar_time.date().isoformat():
                raise DataError("A500与股票池的已收盘日期不一致，本轮不更新策略、不创建新买单")

    def _checked_market_regime(self) -> bool:
        state = self._refresh_market_regime()
        if self.config.market_regime.enabled and not state.get("available"):
            raise DataError(str(state.get("reason") or "A500行情暂不可用"))
        return True

    def _refresh_market_regime(self) -> dict[str, Any]:
        with self._regime_fetch_lock:
            return self._refresh_market_regime_unlocked()

    def _refresh_market_regime_unlocked(self) -> dict[str, Any]:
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
            refreshed_at = datetime.now()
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
            self._regime_model = model
            self._a500_bars = tuple(fetched.bars)
            strategy_environment = classify_strategy_environment(fetched.bars, settings)
        except Exception as exc:  # noqa: BLE001
            self._regime_model = None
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
        refreshed_at = datetime.now()
        state["refreshed_at"] = refreshed_at.isoformat(timespec="seconds")
        with self._status_lock:
            self._regime_state = state
            self._regime_refreshed_at = refreshed_at
            self._strategy_environment = strategy_environment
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
        return self.broker.set_auto_entry_gate(
            TREND,
            blocked=blocked,
            reason=reason,
            evaluated_at=str(state.get("refreshed_at") or _now()),
        )

    def _regime_adjusted_opportunities(
        self, opportunities: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        with self._status_lock:
            state = dict(self._regime_state)
            strategy_environment = dict(self._strategy_environment)
        if self.active_strategy == STRICT_SINGLE_CASH_GATE:
            route = str(self._portfolio_route.get("route") or CASH)
            if route == CASH:
                return []
            if route == TREND and bool(state.get("entry_ma_blocked")):
                return []
            routed: list[dict[str, Any]] = []
            settings = self.broker.get_settings()
            new_board_overlay_enabled = bool(
                route == TREND
                and (
                    settings.get("chinext_enabled")
                    or settings.get("star_market_enabled")
                )
                and new_board_trend_overlay_allowed(self._portfolio_cross)
            )
            for opportunity in opportunities:
                primary = (opportunity.get("analysis") or {}).get("primary") or {}
                if str(primary.get("strategy") or "") != route:
                    continue
                symbol = str((opportunity.get("analysis") or {}).get("symbol") or "")
                is_new_board = symbol.startswith(("300", "301", "688", "689"))
                if is_new_board and not new_board_overlay_enabled:
                    continue
                enriched = dict(opportunity)
                enriched["_position_scale"] = (
                    NEW_BOARD_TREND_POSITION_SCALE if is_new_board else 1.0
                )
                enriched["_market_regime_reason"] = str(
                    self._portfolio_route.get("reason") or "严格单策略路由放行"
                )
                if route == SMALL_REVERSAL:
                    enriched["_target_allocation_pct"] = 0.95 / 20
                elif route == CROWDING:
                    enriched["_target_allocation_pct"] = 0.95 / 8
                routed.append(enriched)
            return routed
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
            allowed, scale, reason = order_policy(
                str(state.get("state") or "unknown"),
                str(primary.get("strategy") or ""),
                int(primary.get("score") or 0),
                raw_score,
                self.config.market_regime,
            )
            if not allowed:
                continue
            enriched = dict(opportunity)
            enriched["_position_scale"] = scale
            enriched["_market_regime_reason"] = reason
            strategy = str(primary.get("strategy") or "")
            if strategy == SMALL_REVERSAL:
                enriched["_target_allocation_pct"] = 0.95 / 20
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
                label = "普通提仓（活跃数据不足）"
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

    def _update_portfolio_route(self, *, force: bool = False) -> dict[str, Any]:
        router_state = self._portfolio_router.snapshot()
        if int(router_state.get("history_state_version") or 0) < ROUTER_HISTORY_STATE_VERSION:
            self._bootstrap_portfolio_router_history()
        cross = compute_cross_section_metrics(
            self.scanner.last_universe,
            self.scanner.last_fetches,
        )
        self._portfolio_cross = cross
        main_universe, main_fetches = self._main_board_scan_inputs()
        router_cross = compute_cross_section_metrics(main_universe, main_fetches)
        self._portfolio_route = self._portfolio_router.evaluate(
            self._a500_bars,
            self._regime_state,
            router_cross,
            force=force,
        )
        self.broker.set_metadata(
            "strict_router_state",
            json.dumps(self._portfolio_router.snapshot(), ensure_ascii=False),
        )
        route = str(self._portfolio_route.get("route") or CASH)
        targets = (
            select_portfolio_symbols(
                route,
                main_universe,
                main_fetches,
            )
            if route in {SMALL_REVERSAL, CROWDING}
            else []
        )
        self.broker.set_metadata(
            "strict_target_symbols", json.dumps(targets, ensure_ascii=False)
        )
        return self._portfolio_route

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
        self, result: MarketScanResult, strategy: str
    ) -> MarketScanResult:
        selected = select_portfolio_symbols(
            strategy,
            *(
                self._main_board_scan_inputs()
                if self.active_strategy == STRICT_SINGLE_CASH_GATE
                else (self.scanner.last_universe, self.scanner.last_fetches)
            ),
        )
        snapshot_map = {item.symbol: item for item in self.scanner.last_universe}
        opportunities: list[RankedOpportunity] = []
        for rank, symbol in enumerate(selected, 1):
            fetched = self.scanner.last_fetches.get(symbol)
            snapshot = snapshot_map.get(symbol)
            if fetched is None or snapshot is None or not fetched.bars:
                continue
            base = self.analysis_service.analyze_fetch(fetched, use_confirmation=False)
            entry = float(fetched.bars[-1].close)
            atr14 = max(float(base.features.atr14), entry * 0.01)
            # Crowding has an explicit 8% high-water trailing exit.  The
            # research small-cap source exits on weekly rebalance, so its very
            # remote technical stop is only a broker-schema sentinel and does
            # not replace the weekly target-pool exit.
            stop = entry * (0.92 if strategy == CROWDING else 0.01)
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
                        else "流通市值后10%中5日跌幅最大的20只"
                    ),
                ),
                risks=("严格路由变化会在下一可交易日退出",),
                watch_for=("只按周频目标池换仓，不追临时盘中排名",),
                plan=TradePlan(
                    # Weekly portfolio selection creates a condition order at
                    # the completed daily close.  It may fill only if a later
                    # live session trades at or below that price.
                    order_type="limit",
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
            opportunities.append(RankedOpportunity(snapshot, analyzed))
        return replace(
            result,
            opportunities=tuple(opportunities),
            preliminary_candidates=len(selected),
            confirmed=len(opportunities),
        )

    def _rebuild_execution_strategy(self, target: str) -> None:
        previous_provider = self.analysis_service.provider
        previous_universe = self.scanner.universe_provider
        cached_universe = self.scanner.last_universe
        cached_fetches = dict(self.scanner.last_fetches)
        config_key = target if target in ROUTED_STRATEGIES else TREND
        # The two portfolio-level strategies create their own ranked candidates;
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

    def _set_status(self, stage: str, message: str) -> None:
        with self._status_lock:
            self._scan_status.update(stage=stage, message=message)

    def _scheduler_loop(self) -> None:
        # Each task is single-flight. Slow daily K-lines never sit in front
        # of live quote matching, and one failed check cannot end the others.
        while not self._shutdown.wait(30):
            self._background_checks.launch("实时行情与挂单", self._realtime_tick)
            self._background_checks.launch("市场状态", self._checked_market_regime, interval=900.)
            self._background_checks.launch("日K检查", self._market_check_tick)
            self._background_checks.launch("尾盘保护", self._trailing_check_tick)

    def _trailing_check_tick(self):
        now = datetime.now()
        settings = self.config.paper_trading
        if not settings.ma_trailing_enabled or now.weekday() >= 5:
            return False
        checkpoint = datetime.strptime(settings.ma_trailing_checkpoint, "%H:%M").time()
        if not (checkpoint <= now.time() < datetime.strptime("15:00", "%H:%M").time()):
            return False
        return self._maybe_process_ma_trailing(now)

    def _realtime_tick(self) -> None:
        quotes = self._refresh_realtime_open_marks()
        now = datetime.now()
        failures = []
        if order_matching_session_open(now):
            for symbol, quote in quotes.items():
                try:
                    if not quote.last_trade_time:
                        continue
                    quote_time = datetime.fromisoformat(quote.last_trade_time)
                    if quote_time.date() != now.date():
                        continue
                    self.broker.process_realtime_quote(symbol, quote.price, quoted_at=quote_time)
                except Exception as exc:  # Process the remaining symbols as well.
                    failures.append(f"{symbol}：{readable_error(exc)}")
            if _has_fresh_session_quote(quotes, now):
                self.broker.record_intraday_equity(now, min_interval_seconds=60)
        quote_error = self.realtime_provider.last_error
        if quote_error:
            failures.append(str(quote_error))
        if failures:
            raise DataError("；".join(failures))

    def _market_check_tick(self) -> bool:
        with self._status_lock:
            if self._scan_status["running"] or time.monotonic() < self._scan_retry_at:
                return False
        account = self.broker.dashboard_state()["account"]
        now = datetime.now()
        checkpoint = _scheduled_strategy_checkpoint(now)
        if checkpoint is not None:
            checkpoint_key = f"strategy_scan:{now.date().isoformat()}:{checkpoint}"
            if self.broker.get_metadata(checkpoint_key) is None:
                # Do not mark a checkpoint covered by an unfinished/failed scan.
                return self.start_scan(import_signals=bool(account["auto_enabled"]),
                                       force_recalculate=True, trigger=checkpoint,
                                       schedule_key=checkpoint_key)
        if not account["auto_enabled"]:
            return False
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
                    or (now-refreshed).total_seconds() > 900):
                raise DataError("A500已收盘行情暂不可用，等待市场状态检查恢复；不会用旧日期生成新信号")
            # The index supplies the same closed-session date. Do not poll an
            # unrelated stock every 30s just to rediscover that unchanged date.
            latest = datetime.fromisoformat(str(state["date"]))
        else:
            latest = self.scanner.latest_closed_bar_time(self.config.market_scan.timeframe)
        previous = self.broker.get_metadata("last_auto_scan_bar")
        if previous is None or datetime.fromisoformat(previous) < latest:
            self.start_scan(import_signals=True, force_recalculate=True, trigger="new_closed_bar")
        return True

    def _refresh_realtime_open_marks(self) -> dict[str, RealtimeQuote]:
        symbols = self.broker.open_symbols()
        if not symbols:
            return {}
        quotes = self.realtime_provider.fetch_many(symbols)
        position_symbols = set(self.broker.position_symbols())
        self.broker.mark_to_market(
            {
                symbol: quote.price
                for symbol, quote in quotes.items()
                if symbol in position_symbols
            },
            marked_at=max(
                (quote.received_at for quote in quotes.values()), default=_now()
            ),
        )
        return quotes

    def _maybe_process_ma_trailing(self, now: datetime) -> list[dict[str, Any]]:
        settings = self.config.paper_trading
        if not settings.ma_trailing_enabled or now.weekday() >= 5:
            return []
        checkpoint = datetime.strptime(settings.ma_trailing_checkpoint, "%H:%M").time()
        if now.time() < checkpoint or now.time() >= datetime.strptime("15:00", "%H:%M").time():
            return []

        results: list[dict[str, Any]] = []
        failures = []
        trading_date = now.date()
        for symbol in self.broker.open_symbols():
            metadata_key = f"ma_trailing:{symbol}:{trading_date.isoformat()}"
            if self.broker.get_metadata(metadata_key) is not None:
                continue
            try:
                # closed_only=False is intentional.  During the session the
                # generic provider marks its newest row as forming; at/after
                # 14:45 we know the exact 14:45 end-labelled row is complete.
                minute = self.analysis_service.provider.fetch(
                    symbol,
                    "15m",
                    bars=80,
                    adjust=self.config.adjust,
                    closed_only=False,
                )
                matches = [
                    bar
                    for bar in minute.bars
                    if bar.time.date() == trading_date and bar.time.time() == checkpoint
                ]
                if not matches:
                    # Do not create the idempotency marker: the feed can lag a
                    # minute or two and the scheduler should retry.
                    failures.append(f"{symbol}的{settings.ma_trailing_checkpoint}分钟K线尚未到达")
                    continue
                checkpoint_bar = replace(matches[-1], closed=True)
                day_bars = [
                    replace(bar, closed=True)
                    for bar in minute.bars
                    if bar.time.date() == trading_date and bar.time <= checkpoint_bar.time
                ]
                daily = self.analysis_service.provider.fetch(
                    symbol,
                    "1d",
                    bars=max(20, settings.ma_trailing_period + 5),
                    adjust=self.config.adjust,
                    closed_only=False,
                )
                prior_closes = [
                    bar.close for bar in daily.bars if bar.time.date() < trading_date
                ]
                result = self.broker.process_projected_ma_checkpoint(
                    symbol,
                    checkpoint_bar,
                    day_bars,
                    prior_closes,
                    period=settings.ma_trailing_period,
                )
                results.append(result)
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
            }
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"opportunities": [], "error_count": 1}


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "PA-Paper-Dashboard/1.0"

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
                self._json(self.app.analyze_symbol(symbol, timeframe))
                return
            if parsed.path == "/api/quote":
                query = parse_qs(parsed.query)
                self._json(self.app.quote(_first(query, "symbol")))
                return
            self._static(parsed.path)
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            body = self._body()
            if parsed.path == "/api/scan":
                started = self.app.start_scan(
                    import_signals=body.get("import_signals"),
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
                enabled = self.app.broker.set_auto_enabled(bool(body.get("enabled")))
                created = []
                if enabled:
                    created = self.app.sync_latest_signals()
                    latest = self.app._load_latest_scan()
                    if latest.get("bar_time"):
                        self.app.broker.set_metadata("last_auto_scan_bar", latest["bar_time"])
                self._json({"enabled": enabled, "created": len(created)})
                return
            if parsed.path == "/api/strategy":
                self._json(
                    self.app.set_active_strategy(str(body.get("key") or ""))
                )
                return
            if parsed.path == "/api/strategy/automatic":
                result = self.app.set_automatic_strategy(
                    bool(body.get("enabled"))
                )
                account = self.app.broker.dashboard_state()["account"]
                result["scan_started"] = self.app.start_scan(
                    import_signals=bool(account["auto_enabled"]),
                    force_recalculate=True,
                    trigger="automatic_toggle",
                )
                self._json(result)
                return
            if parsed.path == "/api/orders":
                order = self.app.submit_manual_order(
                    symbol=str(body.get("symbol") or ""),
                    name=body.get("name"),
                    side=str(body.get("side") or ""),
                    quantity=int(body.get("quantity") or 0),
                    price=float(body.get("price") or 0),
                    order_type=str(body.get("order_type") or "LIMIT"),
                    stop_loss=_optional_float(body.get("stop_loss")),
                    target1=_optional_float(body.get("target1")),
                    target2=_optional_float(body.get("target2")),
                )
                self._json(order, HTTPStatus.CREATED)
                return
            if parsed.path.startswith("/api/orders/") and parsed.path.endswith("/cancel"):
                order_id = int(parsed.path.split("/")[3])
                self._json(self.app.broker.cancel_order(order_id))
                return
            if parsed.path.startswith("/api/positions/") and parsed.path.endswith("/close"):
                symbol = parsed.path.split("/")[3]
                order = self.app.close_position(
                    symbol, _optional_float(body.get("price"))
                )
                self._json(order, HTTPStatus.CREATED)
                return
            if parsed.path == "/api/account/reset":
                self.app.broker.reset(_optional_float(body.get("initial_cash")))
                self._json(
                    {
                        "reset": True,
                        "account": self.app.broker.dashboard_state()["account"],
                    }
                )
                return
            self._json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def do_PUT(self) -> None:  # noqa: N802
        try:
            if urlparse(self.path).path == "/api/settings":
                self._json(self.app.update_settings(self._body()))
                return
            self._json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def _static(self, path: str) -> None:
        relative = "index.html" if path in {"", "/"} else path.lstrip("/")
        target = (self.app.web_root / relative).resolve()
        if self.app.web_root.resolve() not in target.parents and target != self.app.web_root.resolve():
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        if not target.exists() or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        content = target.read_bytes()
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{mime}; charset=utf-8" if mime.startswith("text/") else mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _json(self, value: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        content = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _error(self, exc: Exception) -> None:
        status = HTTPStatus.BAD_REQUEST if isinstance(exc, (ValueError, PaperTradingError)) else HTTPStatus.INTERNAL_SERVER_ERROR
        self._json({"error": str(exc), "type": exc.__class__.__name__}, status)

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

    def __init__(self, address: tuple[str, int], app: DashboardApplication) -> None:
        super().__init__(address, DashboardHandler)
        self.app = app


def run_dashboard(
    config: AppConfig,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    app = DashboardApplication(config, project_root=Path.cwd())
    server = DashboardServer((host, port), app)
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
        app._shutdown.set()
        server.server_close()


def _first(query: dict[str, list[str]], key: str, default: str = "") -> str:
    values = query.get(key)
    return values[0] if values else default


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _strategy_spec(key: str | None):
    if not key:
        return None
    return STRATEGY_SPECS.get(key) or COMPONENT_STRATEGY_SPECS.get(key)


def _strategy_display_label(key: str) -> str:
    if key == CASH:
        return "存在熊市风险"
    spec = _strategy_spec(key)
    return spec.label if spec is not None else key


def _risk_language(value: str) -> str:
    return value.replace("保持现金", "暂停新开仓").replace(
        "现金", "存在熊市风险"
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
            return f"等待{pending_label}确认（{progress}）"
        return (
            f"当前{_strategy_display_label(route_key)}；"
            f"等待{pending_label}确认（{progress}）"
        )
    if route_key == CASH:
        if not bool(route.get("available", True)):
            return "等待市场数据"
        return "存在熊市风险"
    return _strategy_display_label(route_key)


def _portfolio_recommendation(
    route: dict[str, Any], *, automatic_mode: bool
) -> dict[str, Any]:
    """Describe the frozen total-strategy decision without changing its brain.

    The automatic switch controls execution only.  Manual mode must continue to
    show the same portfolio-router decision instead of falling back to the old
    one-layer A500 environment hint.
    """

    route_key = str(route.get("route") or CASH)
    status = _portfolio_route_status_label(route)
    manual_suffix = "（自动未接管，仅供手动参考）"
    return {
        "key": route_key if route_key in ROUTED_STRATEGIES else None,
        "label": status if automatic_mode else f"{status}{manual_suffix}",
        "title": (
            f"总策略正在运行：{status}"
            if automatic_mode
            else f"总策略建议：{status}{manual_suffix}"
        ),
        "reason": _risk_language(
            str(route.get("reason") or "等待总策略完成市场计算")
        ),
        "source": "strict_single_cash_gate_405",
        "automatic_applied": automatic_mode,
    }


def _portfolio_route_for_display(
    route: dict[str, Any], router_state: dict[str, Any] | None = None
) -> dict[str, Any]:
    output = dict(route)
    route_key = str(output.get("route") or CASH)
    pending_key = str(output.get("pending_route") or "")
    output["route_label"] = _strategy_display_label(route_key)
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
            "crowd",
            "抱团信号形成",
            "抱团信号解除",
            FROZEN_PARAMETERS.crowd_confirmation_days,
        ),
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
        (
            "fast_exhaustion",
            "快速策略过热保护",
            "快速策略过热保护解除",
            FROZEN_PARAMETERS.fast_exhaustion_confirmation_days,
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


def _json_object(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _scheduled_strategy_checkpoint(now: datetime) -> str | None:
    if now.weekday() >= 5:
        return None
    minute = now.hour * 60 + now.minute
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

    comparable_now = now.replace(tzinfo=None)
    for quote in quotes.values():
        try:
            traded_at = datetime.fromisoformat(str(quote.last_trade_time))
        except (TypeError, ValueError):
            continue
        traded_at = traded_at.replace(tzinfo=None)
        age = (comparable_now - traded_at).total_seconds()
        if (
            traded_at.date() == comparable_now.date()
            and order_matching_session_open(traded_at)
            and 0 <= age <= max(1, int(max_age_seconds))
        ):
            return True
    return False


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
