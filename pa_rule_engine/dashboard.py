from __future__ import annotations

import json
import mimetypes
import threading
import traceback
import webbrowser
from dataclasses import replace
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import AppConfig
from .market import MarketScanResult, MarketWideScanner, RankedOpportunity
from .market_regime import A500SlowRegime, order_policy, unknown_state
from .paper_broker import PaperBroker, PaperTradingError
from .portfolio_router import (
    CASH,
    CROWDING,
    FROZEN_PARAMETERS,
    ROUTER_HISTORY_REPLAY_DAYS,
    ROUTER_HISTORY_STATE_VERSION,
    ROUTED_STRATEGIES,
    SMALL_REVERSAL,
    STRICT_CASH_GATE_PROFILE,
    StrictSingleCashGateRouter,
    compute_cross_section_metrics,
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
        self.realtime_provider = EastMoneyRealtimeProvider()
        self.analysis_service = AnalysisService(self.config)
        self.scanner = MarketWideScanner(self.config, self.analysis_service)
        self._status_lock = threading.RLock()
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
        self._scan_status: dict[str, Any] = {
            "running": False,
            "stage": "idle",
            "message": "等待下一次日K扫描",
            "started_at": None,
            "finished_at": None,
            "error": None,
        }
        self._shutdown = threading.Event()
        threading.Thread(
            target=self._refresh_market_regime,
            name="a500-regime-bootstrap",
            daemon=True,
        ).start()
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
        automatic_mode = self.active_strategy == STRICT_SINGLE_CASH_GATE
        with self._status_lock:
            state["scan_status"] = dict(self._scan_status)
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
        }
        state["capabilities"] = {
            "deferred_order_matching": True,
            "continuous_auction_only": True,
            "explicit_manual_order_types": True,
            "t1_submit_validation": True,
        }
        return state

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
        latest = self._load_latest_scan()
        if self.broker.get_metadata("last_scan_strategy_key") != self.active_strategy:
            raise PaperTradingError("最新榜单属于旧策略，请先按当前策略重新扫描")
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
            "source": "东方财富 Level-1 秒级快照",
            "source_code": "eastmoney-realtime",
            "received_at": received_at,
            "latest_trade_time": latest_trade,
            "market_status": current_status,
            "error": quote_error or self.realtime_provider.last_error,
        }

        # Add a non-persistent live endpoint to both equity charts. Historical
        # equity snapshots remain event-based and the database is not spammed
        # every three seconds.
        account = state["account"]
        if received_at and state["equity_curve"]:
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
            self._refresh_market_regime()
            self._set_status(
                "positions",
                "只更新信号与挂单；成交必须等待连续竞价时段的实时价格",
            )

            self._set_status("scanning", "正在扫描全部符合条件的沪深主板股票")
            result = self.scanner.scan(
                timeframe=self.config.market_scan.timeframe,
                top_n=self.config.market_scan.top_n,
                workers=self.config.market_scan.workers,
                progress=False,
            )
            expired_auto_orders = 0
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
                        )
            elif self.active_strategy in {SMALL_REVERSAL, CROWDING}:
                result = self._portfolio_level_result(result, self.active_strategy)
            adjusted_opportunities = self._regime_adjusted_opportunities(
                [item.to_dict() for item in result.opportunities]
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
            write_market_scan_report(result, self.config.reports_dir)
            self.broker.set_metadata("last_scan_strategy_key", self.active_strategy)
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
                created = self.broker.sync_signals(
                    self._regime_adjusted_opportunities(
                        [item.to_dict() for item in result.opportunities]
                    )
                )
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
                self._scan_status.update(
                    running=False,
                    stage="complete",
                    message=(
                        f"扫描完成：{result.analyzed}/{result.universe_size}只成功，"
                        f"市场状态为{self._regime_state.get('public_label') or '待确认'}，"
                        f"本轮运行{decision_label}；Top {len(result.opportunities)}，"
                        f"新增模拟挂单 {len(created)} 笔"
                        + (
                            f"；已清理过期自动挂单 {expired_auto_orders} 笔"
                            if expired_auto_orders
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
            if schedule_key:
                self.broker.delete_metadata(schedule_key)
            with self._status_lock:
                self._scan_status.update(
                    running=False,
                    stage="error",
                    message=f"扫描失败：{exc}",
                    finished_at=_now(),
                    error=str(exc),
                )
            traceback.print_exc()

    def _refresh_market_regime(self) -> dict[str, Any]:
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
        return state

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
            routed: list[dict[str, Any]] = []
            for opportunity in opportunities:
                primary = (opportunity.get("analysis") or {}).get("primary") or {}
                if str(primary.get("strategy") or "") != route:
                    continue
                enriched = dict(opportunity)
                enriched["_position_scale"] = 1.0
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

    def _update_portfolio_route(self, *, force: bool = False) -> dict[str, Any]:
        router_state = self._portfolio_router.snapshot()
        if int(router_state.get("history_state_version") or 0) < ROUTER_HISTORY_STATE_VERSION:
            self._bootstrap_portfolio_router_history()
        cross = compute_cross_section_metrics(
            self.scanner.last_universe,
            self.scanner.last_fetches,
        )
        self._portfolio_route = self._portfolio_router.evaluate(
            self._a500_bars,
            self._regime_state,
            cross,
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
                self.scanner.last_universe,
                self.scanner.last_fetches,
            )
            if route in {SMALL_REVERSAL, CROWDING}
            else []
        )
        self.broker.set_metadata(
            "strict_target_symbols", json.dumps(targets, ensure_ascii=False)
        )
        return self._portfolio_route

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
            cross = compute_cross_section_metrics(
                self.scanner.last_universe,
                self.scanner.last_fetches,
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
            self.scanner.last_universe,
            self.scanner.last_fetches,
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
        # A short wake-up does not trigger a full scan: the cheap probe below
        # must first observe a new closed daily bar.
        while not self._shutdown.wait(30):
            try:
                with self._status_lock:
                    regime_refreshed = self._regime_refreshed_at
                if (
                    regime_refreshed is None
                    or (datetime.now() - regime_refreshed).total_seconds() >= 900
                ):
                    self._refresh_market_regime()
                quotes = self._refresh_realtime_open_marks()
                account = self.broker.dashboard_state()["account"]
                now = datetime.now()
                checkpoint = _scheduled_strategy_checkpoint(now)
                if checkpoint is not None:
                    checkpoint_key = (
                        f"strategy_scan:{now.date().isoformat()}:{checkpoint}"
                    )
                    if self.broker.get_metadata(checkpoint_key) is None:
                        with self._status_lock:
                            already_running = bool(self._scan_status["running"])
                        if already_running:
                            # Any active full scan also force-refreshes the
                            # market state and automatic route, so it covers
                            # this checkpoint without launching a duplicate.
                            self.broker.set_metadata(
                                checkpoint_key, f"covered:{_now()}"
                            )
                        elif self.start_scan(
                            import_signals=bool(account["auto_enabled"]),
                            force_recalculate=True,
                            trigger=checkpoint,
                            schedule_key=checkpoint_key,
                        ):
                            continue
                if order_matching_session_open(now):
                    for symbol, quote in quotes.items():
                        if not quote.last_trade_time:
                            continue
                        quote_time = datetime.fromisoformat(quote.last_trade_time)
                        if quote_time.date() != now.date():
                            continue
                        self.broker.process_realtime_quote(
                            symbol,
                            quote.price,
                            quoted_at=quote_time,
                        )
                # The daily scanner cannot execute a 14:45 rule.  Probe only
                # current positions here and leave the full-market scan on its
                # existing once-per-closed-daily-bar cadence.
                self._maybe_process_ma_trailing(datetime.now())
                if not account["auto_enabled"]:
                    continue
                with self._status_lock:
                    if self._scan_status["running"]:
                        continue
                latest = self.scanner.latest_closed_bar_time(
                    self.config.market_scan.timeframe
                )
                previous = self.broker.get_metadata("last_auto_scan_bar")
                if previous is None or datetime.fromisoformat(previous) < latest:
                    self.start_scan(
                        import_signals=True,
                        force_recalculate=True,
                        trigger="new_closed_bar",
                    )
            except Exception as exc:  # noqa: BLE001
                with self._status_lock:
                    self._scan_status.update(
                        stage="waiting",
                        message=f"自动检查暂时失败，稍后重试：{exc}",
                        error=str(exc),
                    )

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
                self._set_status("ma_trailing", f"{symbol} 盘尾MA检查失败，稍后重试：{exc}")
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
                self._json({"reset": True})
                return
            self._json({"error": "接口不存在"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:  # noqa: BLE001
            self._error(exc)

    def do_PUT(self) -> None:  # noqa: N802
        try:
            if urlparse(self.path).path == "/api/settings":
                self._json(self.app.broker.update_settings(self._body()))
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


def _scheduled_strategy_checkpoint(now: datetime) -> str | None:
    if now.weekday() >= 5:
        return None
    minute = now.hour * 60 + now.minute
    if 9 * 60 + 10 <= minute < 9 * 60 + 30:
        return "preopen"
    if minute >= 15 * 60 + 10:
        return "postclose"
    return None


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
