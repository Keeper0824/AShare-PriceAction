from __future__ import annotations

import json
import math
import sqlite3
import threading
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from .activity_overlay import COMBINED_SIZING_MAX_MULTIPLIER
from .config import MarketRegimeSettings, PaperTradingSettings
from .data import normalize_symbol
from .exit_overlays import (
    SMALL_CAP_REVERSAL,
    TREND_PROFIT_TRAIL_ACTIVATE_PCT,
    TREND_PROFIT_TRAIL_GIVEBACK_PCT,
    next_trend_profit_trail,
    small_cap_volume_stagnation_signal,
)
from .market_regime import SYSTEMIC_BEAR, TRANSITION
from .models import Bar
from .realtime import order_matching_session_open
from .universe import (
    is_chinext_symbol,
    is_star_market_symbol,
    minimum_buy_quantity,
)


class PaperTradingError(RuntimeError):
    pass


class PaperBroker:
    """SQLite-backed A-share paper broker. It has no real-broker integration by design."""

    def __init__(self, settings: PaperTradingSettings) -> None:
        self.settings_seed = settings
        self.database_path = Path(settings.database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path, timeout=20)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _initialize(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS account (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    initial_cash REAL NOT NULL,
                    cash REAL NOT NULL,
                    realized_pnl REAL NOT NULL DEFAULT 0,
                    auto_enabled INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    risk_per_trade_pct REAL NOT NULL,
                    max_position_pct REAL NOT NULL,
                    max_positions INTEGER NOT NULL,
                    strict_switch_protection INTEGER NOT NULL DEFAULT 1,
                    chinext_enabled INTEGER NOT NULL DEFAULT 0,
                    star_market_enabled INTEGER NOT NULL DEFAULT 0,
                    commission_rate REAL NOT NULL,
                    min_commission REAL NOT NULL,
                    stamp_duty_rate REAL NOT NULL,
                    slippage_bps REAL NOT NULL,
                    enforce_t1 INTEGER NOT NULL,
                    tp1_exit_pct REAL NOT NULL,
                    breakeven_trigger_r REAL NOT NULL,
                    hard_stop_loss_pct REAL NOT NULL,
                    hard_stop_atr_multiple REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    filled_quantity INTEGER NOT NULL DEFAULT 0,
                    requested_price REAL NOT NULL,
                    trigger_price REAL,
                    stop_loss REAL,
                    target1 REAL,
                    target2 REAL,
                    strategy TEXT,
                    signal_score INTEGER,
                    signal_atr14 REAL,
                    signal_return_5d_pct REAL,
                    max_chase_pct REAL,
                    signal_bar_time TEXT,
                    sizing_multiplier REAL NOT NULL DEFAULT 1,
                    activity_label TEXT,
                    activity_annual_limit_ups INTEGER,
                    activity_recent_limit_ups INTEGER,
                    activity_heat_rank INTEGER,
                    activity_as_of TEXT,
                    activity_peer_confirmed INTEGER,
                    activity_peer_count INTEGER,
                    activity_peer_median_return20_pct REAL,
                    activity_peer_breadth REAL,
                    activity_strong_bull_boosted INTEGER,
                    activity_volume_surge INTEGER,
                    activity_volume_surge_max_ratio REAL,
                    activity_volume_surge_days INTEGER,
                    activity_volume_baseline_days INTEGER,
                    activity_volume_recent_days INTEGER,
                    activity_volume_surge_threshold REAL,
                    activity_volume_sizing_multiplier REAL,
                    source TEXT NOT NULL,
                    message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    filled_at TEXT,
                    cancelled_at TEXT
                );
                CREATE TABLE IF NOT EXISTS positions (
                    symbol TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    avg_cost REAL NOT NULL,
                    last_price REAL NOT NULL,
                    stop_loss REAL,
                    target1 REAL,
                    target2 REAL,
                    target1_hit INTEGER NOT NULL DEFAULT 0,
                    initial_stop REAL,
                    hard_stop REAL,
                    hard_stop_reason TEXT,
                    highest_price REAL,
                    trend_trail_high REAL,
                    trend_trail_stop REAL,
                    trend_trail_active INTEGER NOT NULL DEFAULT 0,
                    trend_trail_as_of TEXT,
                    sellable_bars INTEGER NOT NULL DEFAULT 0,
                    breakeven_armed INTEGER NOT NULL DEFAULT 0,
                    strategy TEXT,
                    opened_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id INTEGER,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    price REAL NOT NULL,
                    gross_amount REAL NOT NULL,
                    commission REAL NOT NULL,
                    stamp_duty REAL NOT NULL,
                    realized_pnl REAL NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL,
                    traded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at TEXT NOT NULL,
                    cash REAL NOT NULL,
                    market_value REAL NOT NULL,
                    equity REAL NOT NULL,
                    realized_pnl REAL NOT NULL,
                    unrealized_pnl REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
                CREATE INDEX IF NOT EXISTS idx_trades_time ON trades(traded_at);
                """
            )
            _ensure_column(
                conn, "settings", "tp1_exit_pct", "REAL NOT NULL DEFAULT 0.5"
            )
            _ensure_column(
                conn,
                "settings",
                "breakeven_trigger_r",
                "REAL NOT NULL DEFAULT 1.5",
            )
            hard_stop_setting_added = _ensure_column(
                conn,
                "settings",
                "hard_stop_loss_pct",
                "REAL NOT NULL DEFAULT 0",
            )
            hard_stop_atr_setting_added = _ensure_column(
                conn,
                "settings",
                "hard_stop_atr_multiple",
                "REAL NOT NULL DEFAULT 0",
            )
            _ensure_column(
                conn,
                "settings",
                "strict_switch_protection",
                "INTEGER NOT NULL DEFAULT 1",
            )
            _ensure_column(
                conn, "settings", "chinext_enabled", "INTEGER NOT NULL DEFAULT 0"
            )
            _ensure_column(
                conn, "settings", "star_market_enabled", "INTEGER NOT NULL DEFAULT 0"
            )
            _ensure_column(conn, "orders", "signal_atr14", "REAL")
            _ensure_column(conn, "orders", "signal_return_5d_pct", "REAL")
            _ensure_column(conn, "orders", "max_chase_pct", "REAL")
            _ensure_column(
                conn, "orders", "sizing_multiplier", "REAL NOT NULL DEFAULT 1"
            )
            _ensure_column(conn, "orders", "activity_label", "TEXT")
            _ensure_column(conn, "orders", "activity_annual_limit_ups", "INTEGER")
            _ensure_column(conn, "orders", "activity_recent_limit_ups", "INTEGER")
            _ensure_column(conn, "orders", "activity_heat_rank", "INTEGER")
            _ensure_column(conn, "orders", "activity_as_of", "TEXT")
            _ensure_column(conn, "orders", "activity_peer_confirmed", "INTEGER")
            _ensure_column(conn, "orders", "activity_peer_count", "INTEGER")
            _ensure_column(
                conn, "orders", "activity_peer_median_return20_pct", "REAL"
            )
            _ensure_column(conn, "orders", "activity_peer_breadth", "REAL")
            _ensure_column(
                conn, "orders", "activity_strong_bull_boosted", "INTEGER"
            )
            _ensure_column(conn, "orders", "activity_volume_surge", "INTEGER")
            _ensure_column(
                conn, "orders", "activity_volume_surge_max_ratio", "REAL"
            )
            _ensure_column(conn, "orders", "activity_volume_surge_days", "INTEGER")
            _ensure_column(
                conn, "orders", "activity_volume_baseline_days", "INTEGER"
            )
            _ensure_column(
                conn, "orders", "activity_volume_recent_days", "INTEGER"
            )
            _ensure_column(
                conn, "orders", "activity_volume_surge_threshold", "REAL"
            )
            _ensure_column(
                conn, "orders", "activity_volume_sizing_multiplier", "REAL"
            )
            _ensure_column(
                conn, "orders", "manual_order_version", "INTEGER NOT NULL DEFAULT 1"
            )
            _ensure_column(conn, "positions", "initial_stop", "REAL")
            _ensure_column(conn, "positions", "hard_stop", "REAL")
            _ensure_column(conn, "positions", "hard_stop_reason", "TEXT")
            _ensure_column(conn, "positions", "highest_price", "REAL")
            _ensure_column(conn, "positions", "trend_trail_high", "REAL")
            _ensure_column(conn, "positions", "trend_trail_stop", "REAL")
            _ensure_column(
                conn,
                "positions",
                "trend_trail_active",
                "INTEGER NOT NULL DEFAULT 0",
            )
            _ensure_column(conn, "positions", "trend_trail_as_of", "TEXT")
            _ensure_column(
                conn, "positions", "sellable_bars", "INTEGER NOT NULL DEFAULT 0"
            )
            _ensure_column(
                conn,
                "positions",
                "breakeven_armed",
                "INTEGER NOT NULL DEFAULT 0",
            )
            conn.execute(
                "UPDATE positions SET initial_stop=stop_loss WHERE initial_stop IS NULL"
            )
            conn.execute(
                "UPDATE positions SET highest_price=MAX(avg_cost,last_price) "
                "WHERE highest_price IS NULL"
            )
            conn.execute(
                "UPDATE positions SET trend_trail_high=avg_cost "
                "WHERE strategy='trend_pullback' AND trend_trail_high IS NULL"
            )
            now = _now()
            conn.execute(
                "UPDATE orders SET order_type=CASE "
                "WHEN side='BUY' AND order_type='STOP' THEN 'CONDITION_UP' "
                "WHEN side='SELL' AND order_type='STOP' THEN 'CONDITION_DOWN' "
                "WHEN side='BUY' AND order_type='LIMIT' THEN 'CONDITION_DOWN' "
                "WHEN side='SELL' AND order_type='LIMIT' THEN 'CONDITION_UP' "
                "ELSE order_type END,manual_order_version=2 "
                "WHERE source='MANUAL' AND status IN ('NEW','PENDING') "
                "AND manual_order_version<2 AND order_type IN ('STOP','LIMIT')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO account(id,initial_cash,cash,created_at,updated_at) "
                "VALUES(1,?,?,?,?)",
                (self.settings_seed.initial_cash, self.settings_seed.initial_cash, now, now),
            )
            seed = self.settings_seed
            conn.execute(
                """
                INSERT OR IGNORE INTO settings(
                    id,risk_per_trade_pct,max_position_pct,max_positions,strict_switch_protection,
                    chinext_enabled,star_market_enabled,
                    commission_rate,min_commission,stamp_duty_rate,slippage_bps,enforce_t1,
                    tp1_exit_pct,breakeven_trigger_r,hard_stop_loss_pct,hard_stop_atr_multiple
                ) VALUES(1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    seed.risk_per_trade_pct,
                    seed.max_position_pct,
                    seed.max_positions,
                    int(seed.strict_switch_protection),
                    int(seed.chinext_enabled),
                    int(seed.star_market_enabled),
                    seed.commission_rate,
                    seed.min_commission,
                    seed.stamp_duty_rate,
                    seed.slippage_bps,
                    int(seed.enforce_t1),
                    seed.tp1_exit_pct,
                    seed.breakeven_trigger_r,
                    seed.hard_stop_loss_pct,
                    seed.hard_stop_atr_multiple,
                ),
            )
            if hard_stop_setting_added:
                conn.execute(
                    "UPDATE settings SET hard_stop_loss_pct=? WHERE id=1",
                    (seed.hard_stop_loss_pct,),
                )
            if hard_stop_atr_setting_added:
                conn.execute(
                    "UPDATE settings SET hard_stop_atr_multiple=? WHERE id=1",
                    (seed.hard_stop_atr_multiple,),
                )
            active_profile = conn.execute(
                "SELECT value FROM metadata WHERE key='active_strategy_profile'"
            ).fetchone()
            if (
                seed.strategy_profile != "default"
                and (active_profile is None or active_profile["value"] != seed.strategy_profile)
            ):
                conn.execute(
                    """
                    UPDATE settings SET max_positions=?,tp1_exit_pct=?,breakeven_trigger_r=?,
                        hard_stop_loss_pct=?,hard_stop_atr_multiple=? WHERE id=1
                    """,
                    (
                        seed.max_positions,
                        seed.tp1_exit_pct,
                        seed.breakeven_trigger_r,
                        seed.hard_stop_loss_pct,
                        seed.hard_stop_atr_multiple,
                    ),
                )
                if seed.ma_trailing_enabled and seed.ma_trailing_replace_tp2:
                    conn.execute(
                        "UPDATE positions SET target2=NULL WHERE strategy='trend_pullback'"
                    )
                conn.execute(
                    "INSERT INTO metadata(key,value) VALUES('active_strategy_profile',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (seed.strategy_profile,),
                )
                self._event(
                    conn,
                    "INFO",
                    "SETTINGS",
                    f"模拟交易策略已切换为 {seed.strategy_profile}",
                )
            if conn.execute("SELECT COUNT(*) FROM equity_snapshots").fetchone()[0] == 0:
                conn.execute(
                    "INSERT INTO equity_snapshots(recorded_at,cash,market_value,equity,realized_pnl,unrealized_pnl) "
                    "VALUES(?,?,?,?,?,?)",
                    (now, seed.initial_cash, 0.0, seed.initial_cash, 0.0, 0.0),
                )
            self._cancel_t1_invalid_pending_sells(conn, date.today())

    def dashboard_state(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            account = self._account_summary(conn)
            settings = self._settings(conn)
            positions = [self._position_dict(conn, row) for row in conn.execute(
                "SELECT * FROM positions ORDER BY (last_price-avg_cost)*quantity DESC"
            )]
            orders = [dict(row) for row in conn.execute(
                "SELECT * FROM orders ORDER BY id DESC LIMIT 200"
            )]
            trades = [dict(row) for row in conn.execute(
                "SELECT * FROM trades ORDER BY id DESC LIMIT 300"
            )]
            # Read the newest samples, not the oldest 1,000 rows.  Historical
            # event paths may also have written several snapshots in the same
            # second, so collapse those duplicates for charting without
            # destructively rewriting the account database.
            curve_rows = conn.execute(
                "SELECT * FROM equity_snapshots ORDER BY id DESC LIMIT 5000"
            ).fetchall()
            curve_by_time: dict[str, dict[str, Any]] = {}
            for row in reversed(curve_rows):
                point = dict(row)
                curve_by_time[str(point["recorded_at"])] = point
            raw_curve = list(curve_by_time.values())
            # The account ledger intentionally retains every event-driven
            # snapshot for audit.  A chart, however, must only advance during
            # continuous matching and should show at most one final state per
            # minute.  Keeping these two concerns separate avoids deleting
            # old evidence while preventing pre-open/after-hours writes from
            # turning the visible line into noise.
            curve = _session_chart_curve(raw_curve)
            events = [dict(row) for row in conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT 80"
            )]
            stats = self._performance_stats(conn, account, raw_curve)
            return {
                "mode": "paper",
                "account": account,
                "settings": settings,
                "positions": positions,
                "orders": orders,
                "trades": trades,
                "equity_curve": curve,
                "events": events,
                "performance": stats,
            }

    def get_settings(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            return self._settings(conn)

    def update_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "risk_per_trade_pct",
            "max_position_pct",
            "max_positions",
            "strict_switch_protection",
            "chinext_enabled",
            "star_market_enabled",
            "commission_rate",
            "min_commission",
            "stamp_duty_rate",
            "slippage_bps",
            "enforce_t1",
            "tp1_exit_pct",
            "breakeven_trigger_r",
            "hard_stop_loss_pct",
            "hard_stop_atr_multiple",
        }
        patch = {key: values[key] for key in allowed if key in values}
        if not patch:
            return self.get_settings()
        current = self.get_settings()
        current.update(patch)
        _validate_settings(current)
        assignments = ",".join(f"{key}=?" for key in patch)
        bool_keys = {
            "enforce_t1",
            "strict_switch_protection",
            "chinext_enabled",
            "star_market_enabled",
        }
        params = [int(value) if key in bool_keys else value for key, value in patch.items()]
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE settings SET {assignments} WHERE id=1", params)
            now = _now()
            disabled_patterns: list[str] = []
            if patch.get("chinext_enabled") is False:
                disabled_patterns.extend(("300*", "301*"))
            if patch.get("star_market_enabled") is False:
                disabled_patterns.extend(("688*", "689*"))
            if disabled_patterns:
                symbol_clause = " OR ".join("symbol GLOB ?" for _ in disabled_patterns)
                conn.execute(
                    "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,"
                    "message='所属板块权限已关闭，未成交买单自动撤销' "
                    "WHERE side='BUY' AND status IN ('NEW','PENDING') "
                    f"AND ({symbol_clause})",
                    (now, now, *disabled_patterns),
                )
            self._event(conn, "INFO", "SETTINGS", "模拟交易风控参数已更新")
            return self._settings(conn)

    def set_auto_enabled(self, enabled: bool) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE account SET auto_enabled=?,updated_at=? WHERE id=1",
                (int(enabled), _now()),
            )
            self._event(
                conn,
                "INFO",
                "AUTO",
                "自动模拟交易已启用" if enabled else "自动模拟交易已暂停",
            )
        return enabled

    def reset(self, initial_cash: float | None = None) -> None:
        cash = float(
            self.settings_seed.initial_cash if initial_cash is None else initial_cash
        )
        if not math.isfinite(cash) or cash < 10_000:
            raise PaperTradingError("初始资金必须是至少10,000元的有效数字")
        now = _now()
        with self._lock, self._connect() as conn:
            for table in ("orders", "positions", "trades", "equity_snapshots", "events", "metadata"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute(
                "UPDATE account SET initial_cash=?,cash=?,realized_pnl=0,auto_enabled=0,updated_at=? WHERE id=1",
                (cash, cash, now),
            )
            conn.execute(
                "INSERT INTO equity_snapshots(recorded_at,cash,market_value,equity,realized_pnl,unrealized_pnl) "
                "VALUES(?,?,?,?,?,?)",
                (now, cash, 0.0, cash, 0.0, 0.0),
            )
            self._event(conn, "INFO", "ACCOUNT", f"模拟账户已重置，初始资金 ¥{cash:,.2f}")

    def submit_manual_order(
        self,
        *,
        symbol: str,
        name: str | None,
        side: str,
        quantity: int,
        price: float,
        current_price: float | None = None,
        order_type: str = "LIMIT",
        quoted_at: datetime | str | None = None,
        stop_loss: float | None = None,
        target1: float | None = None,
        target2: float | None = None,
    ) -> dict[str, Any]:
        code = normalize_symbol(symbol)
        side = side.upper()
        quantity = int(quantity)
        price = float(price)
        if not code or side not in {"BUY", "SELL"}:
            raise PaperTradingError("股票代码或买卖方向无效")
        if side == "BUY":
            with self._lock, self._connect() as permission_conn:
                self._check_board_permission(permission_conn, code)
        if quantity <= 0:
            raise PaperTradingError("A股模拟委托数量必须大于0")
        if side == "BUY" and quantity < minimum_buy_quantity(code):
            raise PaperTradingError(
                f"{code} 模拟买入至少需要{minimum_buy_quantity(code)}股"
            )
        if not is_star_market_symbol(code) and quantity % 100:
            raise PaperTradingError("主板和创业板模拟委托数量必须是100股的整数倍")
        if price <= 0:
            raise PaperTradingError("委托价格必须大于0")
        order_type = str(order_type or "LIMIT").strip().upper()
        if order_type not in {"LIMIT", "CONDITION_UP", "CONDITION_DOWN"}:
            raise PaperTradingError("手动委托类型必须是普通限价、上涨触发或下跌触发")
        live_price = float(current_price or 0)
        if live_price <= 0:
            live_price = price
        trigger_text = _condition_text(side, order_type, price)
        quote_time = _coerce_datetime(quoted_at)
        submission_date = quote_time.date() if quote_time is not None else date.today()
        now = _now()
        with self._lock, self._connect() as conn:
            if side == "BUY":
                self._check_board_permission(conn, code)
            if side == "SELL":
                position = conn.execute(
                    "SELECT * FROM positions WHERE symbol=?", (code,)
                ).fetchone()
                if position is None:
                    raise PaperTradingError("没有该股票的模拟持仓")
                sellable = self._sellable_quantity(conn, position, submission_date)
                pending_sell = conn.execute(
                    "SELECT COALESCE(SUM(quantity),0) FROM orders "
                    "WHERE symbol=? AND side='SELL' AND status IN ('NEW','PENDING')",
                    (code,),
                ).fetchone()[0]
                remaining_sellable = max(0, sellable - int(pending_sell))
                if quantity > remaining_sellable:
                    if bool(self._settings(conn)["enforce_t1"]):
                        raise PaperTradingError(
                            f"T+1限制：当前可卖{remaining_sellable}股，"
                            f"当日买入或已挂卖的数量不能重复卖出"
                        )
                    raise PaperTradingError("卖出挂单数量超过可用模拟持仓")
            cursor = conn.execute(
                """
                INSERT INTO orders(
                    symbol,name,side,order_type,status,quantity,requested_price,
                    trigger_price,stop_loss,target1,target2,source,manual_order_version,
                    created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    code,
                    name or code,
                    side,
                    order_type,
                    "PENDING",
                    quantity,
                    price,
                    price,
                    stop_loss,
                    target1,
                    target2,
                    "MANUAL",
                    2,
                    now,
                    now,
                ),
            )
            order_id = int(cursor.lastrowid)
            conn.execute(
                "UPDATE orders SET message=? WHERE id=?",
                (f"已挂单，连续竞价时段{trigger_text}后模拟成交", order_id),
            )
            self._event(
                conn,
                "INFO",
                "ORDER",
                f"{code} 手动模拟{('买入' if side == 'BUY' else '卖出')}挂单："
                f"{quantity}股，{trigger_text}",
            )
            created = dict(
                conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            )
        # A newly submitted marketable limit order should behave like an
        # exchange limit order: during continuous auction it can fill against
        # the fresh quote immediately.  Conditional orders use the same path,
        # but only fill when their explicitly selected condition is true.
        if quote_time is not None and order_matching_session_open(quote_time):
            self.process_realtime_quote(code, live_price, quoted_at=quote_time)
            with self._lock, self._connect() as conn:
                return dict(
                    conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                )
        return created

    def submit_signal(
        self,
        opportunity: dict[str, Any],
        *,
        quantity_scale: float = 1.0,
        target_allocation_pct: float | None = None,
        sizing_multiplier: float = 1.0,
        activity_overlay: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        analysis = opportunity.get("analysis") or {}
        primary = analysis.get("primary") or {}
        plan = primary.get("plan") or {}
        if not plan or plan.get("direction") != "long":
            return None
        symbol = normalize_symbol(str(analysis.get("symbol") or ""))
        if not symbol:
            return None
        entry = float(plan.get("entry") or 0)
        stop = float(plan.get("stop") or 0)
        signal_atr14 = float((analysis.get("features") or {}).get("atr14") or 0)
        strategy_key = str(primary.get("strategy") or "rule_engine")
        signal_return_5d_pct = float(
            (analysis.get("features") or {}).get("return_5d_pct") or 0
        )
        if _trend_signal_overheated(strategy_key, signal_return_5d_pct):
            with self._lock, self._connect() as conn:
                self._event(
                    conn,
                    "INFO",
                    "RISK",
                    (
                        f"{symbol} 近5日上涨{signal_return_5d_pct:.2f}%，"
                        "达到趋势过热门24%，不创建自动买单"
                    ),
                )
            return None
        max_chase_pct = _trend_max_chase_pct(
            strategy_key, signal_return_5d_pct
        )
        order_type = str(plan.get("order_type") or "stop").strip().upper()
        if order_type not in {"STOP", "LIMIT", "MARKET"}:
            order_type = "STOP"
        if entry <= stop or stop <= 0:
            return None
        quantity_scale = max(0.0, min(1.0, float(quantity_scale)))
        if quantity_scale <= 0:
            return None
        sizing_multiplier = max(
            0.0,
            min(COMBINED_SIZING_MAX_MULTIPLIER, float(sizing_multiplier)),
        )
        if sizing_multiplier <= 0:
            return None
        activity = dict(activity_overlay or {})
        with self._lock, self._connect() as conn:
            entry_block_reason = self._auto_entry_block_reason(conn, strategy_key)
            if entry_block_reason:
                self._event(
                    conn,
                    "INFO",
                    "RISK",
                    f"{symbol} {entry_block_reason}，不创建自动买单",
                )
                return None
            if strategy_key == SMALL_CAP_REVERSAL:
                recent_exit = conn.execute(
                    "SELECT value FROM metadata WHERE key=?",
                    (f"volume_stagnation_exit_day:{symbol}",),
                ).fetchone()
                signal_bar = _coerce_datetime(analysis.get("bar_time"))
                if recent_exit is not None:
                    try:
                        exit_day = date.fromisoformat(str(recent_exit["value"]))
                    except ValueError:
                        exit_day = None
                    if exit_day is not None and (
                        (signal_bar is not None and exit_day > signal_bar.date())
                        or (signal_bar is None and exit_day >= date.today())
                    ):
                        self._event(
                            conn,
                            "INFO",
                            "RISK",
                            f"{symbol} 今日刚执行放量滞涨止盈，不在同一交易日重新买回",
                        )
                        return None
            if not self._board_permission_allowed(conn, symbol):
                self._event(
                    conn,
                    "INFO",
                    "PERMISSION",
                    f"{symbol} 所属板块交易权限未开启，不创建自动买单",
                )
                return None
            duplicate = conn.execute(
                "SELECT 1 FROM positions WHERE symbol=? UNION ALL "
                "SELECT 1 FROM orders WHERE symbol=? AND status IN ('NEW','PENDING') LIMIT 1",
                (symbol, symbol),
            ).fetchone()
            if duplicate:
                return None
            settings = self._settings(conn)
            active = conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(DISTINCT symbol) FROM orders WHERE side='BUY' "
                "AND status IN ('NEW','PENDING')"
            ).fetchone()[0]
            if active + pending >= int(settings["max_positions"]):
                return None
            account = self._account_summary(conn)
            pending_buys = conn.execute(
                "SELECT quantity,requested_price FROM orders WHERE side='BUY' "
                "AND status IN ('NEW','PENDING')"
            ).fetchall()
            reserved_buy_cash = 0.0
            for pending_order in pending_buys:
                pending_gross = float(pending_order["requested_price"]) * int(
                    pending_order["quantity"]
                )
                reserved_buy_cash += pending_gross + max(
                    float(settings["min_commission"]),
                    pending_gross * float(settings["commission_rate"]),
                )
            available_buy_cash = max(0.0, account["cash"] - reserved_buy_cash)
            per_share_risk = entry - stop
            risk_budget = (
                account["equity"]
                * float(settings["risk_per_trade_pct"])
                * sizing_multiplier
            )
            requested_allocation_pct = (
                max(0.0, min(1.0, float(target_allocation_pct)))
                if target_allocation_pct is not None
                else float(settings["max_position_pct"])
            )
            allocation_pct = min(
                float(settings["max_position_pct"]),
                requested_allocation_pct
                * (sizing_multiplier if target_allocation_pct is not None else 1.0),
            )
            allocation = account["equity"] * allocation_pct
            by_risk = risk_budget / per_share_risk
            by_alloc = allocation / entry
            by_cash = max(
                0.0, available_buy_cash - float(settings["min_commission"])
            ) / (
                entry * (1 + float(settings["commission_rate"]))
            )
            sizing_limit = min(by_alloc, by_cash)
            if target_allocation_pct is None:
                sizing_limit = min(sizing_limit, by_risk)
            raw_quantity = int(sizing_limit * quantity_scale)
            quantity = (
                raw_quantity
                if is_star_market_symbol(symbol)
                else int(raw_quantity // 100 * 100)
            )
            if quantity < minimum_buy_quantity(symbol):
                return None
            now = _now()
            cursor = conn.execute(
                """
                INSERT INTO orders(
                    symbol,name,side,order_type,status,quantity,requested_price,trigger_price,
                    stop_loss,target1,target2,strategy,signal_score,signal_atr14,
                    signal_return_5d_pct,max_chase_pct,signal_bar_time,
                    sizing_multiplier,activity_label,activity_annual_limit_ups,
                    activity_recent_limit_ups,activity_heat_rank,activity_as_of,
                    activity_peer_confirmed,activity_peer_count,
                    activity_peer_median_return20_pct,activity_peer_breadth,
                    activity_strong_bull_boosted,
                    activity_volume_surge,activity_volume_surge_max_ratio,
                    activity_volume_surge_days,activity_volume_baseline_days,
                    activity_volume_recent_days,activity_volume_surge_threshold,
                    activity_volume_sizing_multiplier,
                    source,created_at,updated_at,message
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    symbol,
                    str(analysis.get("name") or symbol),
                    "BUY",
                    order_type,
                    "PENDING",
                    quantity,
                    entry,
                    entry,
                    stop,
                    float(plan.get("target1") or 0) or None,
                    float(plan.get("target2") or 0) or None,
                    strategy_key,
                    int(primary.get("score") or 0),
                    signal_atr14 or None,
                    signal_return_5d_pct,
                    max_chase_pct,
                    str(analysis.get("bar_time") or ""),
                    sizing_multiplier,
                    str(activity.get("label") or "") or None,
                    (
                        int(activity["annual_limit_ups"])
                        if activity.get("annual_limit_ups") is not None
                        else None
                    ),
                    (
                        int(activity["recent_limit_ups"])
                        if activity.get("recent_limit_ups") is not None
                        else None
                    ),
                    (
                        int(activity["heat_rank"])
                        if activity.get("heat_rank") is not None
                        else None
                    ),
                    str(activity.get("as_of") or "") or None,
                    (
                        int(bool(activity["peer_confirmed"]))
                        if activity.get("peer_confirmed") is not None
                        else None
                    ),
                    (
                        int(activity["peer_count"])
                        if activity.get("peer_count") is not None
                        else None
                    ),
                    (
                        float(activity["peer_median_return20_pct"])
                        if activity.get("peer_median_return20_pct") is not None
                        else None
                    ),
                    (
                        float(activity["peer_breadth"])
                        if activity.get("peer_breadth") is not None
                        else None
                    ),
                    (
                        int(bool(activity["strong_bull_boosted"]))
                        if activity.get("strong_bull_boosted") is not None
                        else None
                    ),
                    (
                        int(bool(activity["volume_surge"]))
                        if activity.get("volume_surge") is not None
                        else None
                    ),
                    (
                        float(activity["volume_surge_max_ratio"])
                        if activity.get("volume_surge_max_ratio") is not None
                        else None
                    ),
                    (
                        int(activity["volume_surge_days"])
                        if activity.get("volume_surge_days") is not None
                        else None
                    ),
                    (
                        int(activity["volume_baseline_days"])
                        if activity.get("volume_baseline_days") is not None
                        else None
                    ),
                    (
                        int(activity["volume_recent_days"])
                        if activity.get("volume_recent_days") is not None
                        else None
                    ),
                    (
                        float(activity["volume_surge_threshold"])
                        if activity.get("volume_surge_threshold") is not None
                        else None
                    ),
                    (
                        float(activity["volume_sizing_multiplier"])
                        if activity.get("volume_sizing_multiplier") is not None
                        else None
                    ),
                    "AUTO_SIGNAL",
                    now,
                    now,
                    (
                        f"等待后续日K触发{order_type}入场"
                        + (f"（市场状态仓位系数{quantity_scale:.0%}）" if quantity_scale < 1 else "")
                        + (
                            f"（{str(activity.get('label') or '仓位加成')}，"
                            f"按原仓位{sizing_multiplier:.2f}倍计算）"
                            if sizing_multiplier > 1.000001
                            else ""
                        )
                    ),
                ),
            )
            order_id = int(cursor.lastrowid)
            self._event(
                conn,
                "INFO",
                "ORDER",
                f"{symbol} 自动模拟买入挂单：{quantity}股，触发价 {entry:.3f}",
            )
            return dict(conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone())

    def sync_signals(self, opportunities: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        created = []
        for item in opportunities:
            order = self.submit_signal(
                item,
                quantity_scale=float(item.get("_position_scale") or 1.0),
                sizing_multiplier=float(item.get("_sizing_multiplier") or 1.0),
                activity_overlay=(
                    dict(item["_activity_overlay"])
                    if isinstance(item.get("_activity_overlay"), dict)
                    else None
                ),
                target_allocation_pct=(
                    float(item["_target_allocation_pct"])
                    if item.get("_target_allocation_pct") is not None
                    else None
                ),
            )
            if order:
                created.append(order)
        return created

    def cancel_order(self, order_id: int) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE id=?", (int(order_id),)).fetchone()
            if not row:
                raise PaperTradingError("委托不存在")
            if row["status"] not in {"NEW", "PENDING"}:
                raise PaperTradingError("该委托已无法撤销")
            now = _now()
            conn.execute(
                "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,message=? WHERE id=?",
                (now, now, "用户撤销模拟委托", int(order_id)),
            )
            self._event(conn, "INFO", "ORDER", f"{row['symbol']} 模拟委托 #{order_id} 已撤销")
            return dict(conn.execute("SELECT * FROM orders WHERE id=?", (int(order_id),)).fetchone())

    def close_position(self, symbol: str, price: float, *, reason: str = "手动平仓") -> None:
        code = normalize_symbol(symbol)
        with self._lock, self._connect() as conn:
            position = conn.execute("SELECT * FROM positions WHERE symbol=?", (code,)).fetchone()
            if not position:
                raise PaperTradingError("没有该股票的模拟持仓")
            self._check_t1(conn, position, int(position["quantity"]))
            self._sell_position(conn, position, int(position["quantity"]), float(price), reason)
            self._record_equity(conn)

    def process_projected_ma_checkpoint(
        self,
        symbol: str,
        checkpoint_bar: Bar,
        day_bars: Iterable[Bar],
        prior_daily_closes: Iterable[float],
        *,
        period: int = 5,
    ) -> dict[str, Any]:
        """Evaluate one strict 14:45 projected daily-MA exit for a paper position."""

        code = normalize_symbol(symbol)
        trading_date = checkpoint_bar.time.date()
        metadata_key = f"ma_trailing:{code}:{trading_date.isoformat()}"
        with self._lock, self._connect() as conn:
            previous = conn.execute(
                "SELECT value FROM metadata WHERE key=?", (metadata_key,)
            ).fetchone()
            if previous:
                return json.loads(str(previous["value"]))

            position = conn.execute(
                "SELECT * FROM positions WHERE symbol=?", (code,)
            ).fetchone()
            result: dict[str, Any] = {
                "symbol": code,
                "date": trading_date.isoformat(),
                "period": period,
                "checkpoint": checkpoint_bar.time.isoformat(timespec="minutes"),
                "checkpoint_close": checkpoint_bar.close,
            }
            if position is None:
                result.update(status="no_position", message="检查时已经没有持仓")
            elif str(position["strategy"] or "") != "trend_pullback":
                result.update(status="not_applicable", message="只对趋势回调持仓启用盘尾均线")
            elif not int(position["target1_hit"]):
                result.update(status="waiting_tp1", message="尚未在此前交易日完成TP1")
            elif (
                bool(self._settings(conn)["enforce_t1"])
                and (opened_date := _parse_date(position["opened_at"])) is not None
                and opened_date >= trading_date
            ):
                result.update(status="t1_locked", message="当日买入，T+1禁止卖出")
            else:
                bars = sorted(
                    (
                        bar
                        for bar in day_bars
                        if bar.closed and bar.time.date() == trading_date
                    ),
                    key=lambda bar: bar.time,
                )
                strategy_stop = float(position["stop_loss"] or 0)
                trend_trail_stop = _active_trend_profit_trail_stop(
                    position, trading_date
                )
                stop = max(strategy_stop, trend_trail_stop)
                target2 = float(position["target2"] or 0)
                if stop and bars and min(bar.low for bar in bars) <= stop:
                    result.update(
                        status="defer_hard_stop",
                        message="盘中已经触及硬止损，交给原止损逻辑优先处理",
                    )
                elif target2 and bars and max(bar.high for bar in bars) >= target2:
                    result.update(
                        status="defer_tp2",
                        message="盘中已经触及TP2，保留TP2优先处理",
                    )
                else:
                    closes = [float(value) for value in prior_daily_closes]
                    if len(closes) < period - 1:
                        result.update(status="insufficient_daily", message="日K数量不足")
                    else:
                        projected = (sum(closes[-(period - 1) :]) + checkpoint_bar.close) / period
                        result["projected_ma"] = round(projected, 4)
                        if checkpoint_bar.close + 1e-9 >= projected:
                            result.update(status="held", message=f"14:45已经收回日线MA{period}")
                        else:
                            quantity = int(position["quantity"])
                            self._sell_position(
                                conn,
                                position,
                                quantity,
                                checkpoint_bar.close,
                                f"TP1后盘尾跌破日线MA{period}",
                            )
                            self._record_equity(conn)
                            result.update(
                                status="sold",
                                quantity=quantity,
                                message=f"14:45未收回日线MA{period}，模拟市价卖出剩余仓位",
                            )
                            self._event(
                                conn,
                                "WARNING",
                                "RISK",
                                f"{code} TP1后14:45跌破日线MA{period}，已执行盘尾趋势退出",
                            )
            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (metadata_key, json.dumps(result, ensure_ascii=False)),
            )
            return result

    def apply_market_regime_before_bar(
        self,
        symbol: str,
        bar: Bar,
        regime_state: dict[str, Any],
        *,
        atr14: float,
        settings: MarketRegimeSettings,
    ) -> dict[str, Any]:
        """Apply yesterday's A500 state before advancing today's daily bar.

        The method is idempotent per symbol and bar.  In a systemic bear it
        cancels stale automatic buys, exits positions that were profitable at
        the previous close at today's open, and otherwise raises (never
        lowers) the stop to previous-close minus the configured ATR multiple.
        """

        code = normalize_symbol(symbol)
        stamp = bar.time.isoformat(timespec="minutes")
        metadata_key = f"market_regime_bar:{code}"
        state = str(regime_state.get("state") or "unknown")
        result: dict[str, Any] = {
            "symbol": code,
            "bar_time": stamp,
            "state": state,
            "status": "unchanged",
        }
        with self._lock, self._connect() as conn:
            processed = conn.execute(
                "SELECT value FROM metadata WHERE key=?", (f"processed_bar:{code}",)
            ).fetchone()
            if processed and str(processed["value"]) >= stamp:
                result["status"] = "bar_already_processed"
                return result
            previous = conn.execute(
                "SELECT value FROM metadata WHERE key=?", (metadata_key,)
            ).fetchone()
            if previous and str(previous["value"]) >= stamp:
                result["status"] = "already_applied"
                return result

            cancel_all_entries = state in {SYSTEMIC_BEAR, TRANSITION}
            cancel_trend_entries = bool(regime_state.get("entry_ma_blocked"))
            if cancel_all_entries or cancel_trend_entries:
                strategy_clause = "" if cancel_all_entries else "AND strategy='trend_pullback' "
                select_sql = (
                    "SELECT id FROM orders WHERE symbol=? AND side='BUY' "
                    "AND source='AUTO_SIGNAL' "
                    + strategy_clause
                    + "AND status IN ('NEW','PENDING')"
                )
                pending = conn.execute(
                    select_sql,
                    (code,),
                ).fetchall()
                if pending:
                    now = _now()
                    update_sql = (
                        "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,message=? "
                        "WHERE symbol=? AND side='BUY' AND source='AUTO_SIGNAL' "
                        + strategy_clause
                        + "AND status IN ('NEW','PENDING')"
                    )
                    conn.execute(
                        update_sql,
                        (
                            now,
                            now,
                            (
                                "A500市场状态变化，撤销旧自动买入挂单"
                                if cancel_all_entries
                                else "A500前收低于MA20，撤销旧自动趋势买入挂单"
                            ),
                            code,
                        ),
                    )
                    result["cancelled_orders"] = len(pending)

            if state == SYSTEMIC_BEAR:
                position = conn.execute(
                    "SELECT * FROM positions WHERE symbol=?", (code,)
                ).fetchone()
                if position is not None:
                    opened = _parse_date(position["opened_at"])
                    t1_locked = bool(self._settings(conn)["enforce_t1"]) and bool(
                        opened and opened >= bar.time.date()
                    )
                    prior_mark = float(position["last_price"])
                    avg_cost = float(position["avg_cost"])
                    if (
                        settings.bear_exit_profitable_positions
                        and prior_mark > avg_cost
                        and not t1_locked
                    ):
                        quantity = int(position["quantity"])
                        self._sell_position(
                            conn,
                            position,
                            quantity,
                            bar.open,
                            "慢速系统性熊市：前收盘持仓盈利，次日开盘退出",
                            execution_type="MARKET",
                            bar_open=bar.open,
                        )
                        self._record_equity(conn)
                        result.update(
                            status="profitable_position_exited",
                            quantity=quantity,
                            reference_price=bar.open,
                        )
                    elif atr14 > 0:
                        old_stop = float(position["stop_loss"] or 0)
                        tightened = _round_price(
                            prior_mark - settings.bear_stop_atr_multiple * atr14
                        )
                        if tightened > old_stop + 1e-9:
                            conn.execute(
                                "UPDATE positions SET stop_loss=?,updated_at=? WHERE symbol=?",
                                (tightened, _now(), code),
                            )
                            self._event(
                                conn,
                                "WARNING",
                                "RISK",
                                (
                                    f"{code} 慢速系统性熊市止损收紧："
                                    f"{old_stop:.3f}→{tightened:.3f}"
                                ),
                            )
                            result.update(
                                status="stop_tightened",
                                old_stop=old_stop,
                                new_stop=tightened,
                            )
                        elif t1_locked:
                            result["status"] = "t1_locked"

            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (metadata_key, stamp),
            )
        return result

    def process_bar(self, symbol: str, bar: Bar) -> list[str]:
        """Advance pending orders and exits once for a newly closed bar."""
        code = normalize_symbol(symbol)
        bar_key = f"processed_bar:{code}"
        stamp = bar.time.isoformat(timespec="minutes")
        messages: list[str] = []
        with self._lock, self._connect() as conn:
            previous = conn.execute("SELECT value FROM metadata WHERE key=?", (bar_key,)).fetchone()
            if previous and previous["value"] >= stamp:
                return messages
            pending = conn.execute(
                "SELECT * FROM orders WHERE symbol=? AND side='BUY' "
                "AND status='PENDING' ORDER BY id",
                (code,),
            ).fetchall()
            for order in pending:
                signal_time = _parse_date(order["signal_bar_time"])
                if signal_time and bar.time.date() <= signal_time:
                    continue
                trigger = float(order["trigger_price"])
                order_type = str(order["order_type"] or "STOP").upper()
                if _buy_order_triggered(order_type, trigger, bar):
                    price = _buy_order_reference(order_type, trigger, bar.open)
                    if _auto_buy_exceeds_chase_limit(order, price):
                        now = _now()
                        conn.execute(
                            "UPDATE orders SET status='CANCELLED',cancelled_at=?,"
                            "updated_at=?,message=? WHERE id=?",
                            (
                                now,
                                now,
                                _chase_cancel_message(order, price),
                                int(order["id"]),
                            ),
                        )
                        messages.append(f"{code} 超过自动追价上限，买单已取消")
                        continue
                    try:
                        self._fill_buy(
                            conn,
                            int(order["id"]),
                            price,
                            "日K触发自动买入",
                            traded_at=bar.time,
                        )
                        messages.append(f"{code} 自动买入已触发")
                    except PaperTradingError as exc:
                        conn.execute(
                            "UPDATE orders SET status='REJECTED',message=?,updated_at=? WHERE id=?",
                            (str(exc), _now(), int(order["id"])),
                        )
                        messages.append(f"{code} 自动买入被拒绝：{exc}")

                elif str(order["source"] or "") == "AUTO_SIGNAL":
                    now = _now()
                    conn.execute(
                        "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,message=? WHERE id=?",
                        (
                            now,
                            now,
                            "预测交易日未触发，自动条件单到期",
                            int(order["id"]),
                        ),
                    )
                    messages.append(f"{code} 自动买入条件单到期")

            position = conn.execute("SELECT * FROM positions WHERE symbol=?", (code,)).fetchone()
            if position:
                if (
                    self.settings_seed.ma_trailing_enabled
                    and self.settings_seed.ma_trailing_replace_tp2
                    and str(position["strategy"] or "") == "trend_pullback"
                ):
                    conn.execute(
                        "UPDATE positions SET target2=NULL,updated_at=? WHERE symbol=?",
                        (_now(), code),
                    )
                opened_before = _parse_date(position["opened_at"])
                sellable_increment = int(
                    opened_before is not None and opened_before < bar.time.date()
                )
                conn.execute(
                    "UPDATE positions SET last_price=?,"
                    "highest_price=MAX(COALESCE(highest_price,avg_cost),?),"
                    "sellable_bars=sellable_bars+?,updated_at=? WHERE symbol=?",
                    (bar.close, bar.high, sellable_increment, _now(), code),
                )
                position = conn.execute("SELECT * FROM positions WHERE symbol=?", (code,)).fetchone()
                if str(position["strategy"] or "") == "crowding_momentum":
                    trailing = _round_price(float(position["highest_price"] or bar.high) * 0.92)
                    if trailing > float(position["stop_loss"] or 0):
                        conn.execute(
                            "UPDATE positions SET stop_loss=?,updated_at=? WHERE symbol=?",
                            (trailing, _now(), code),
                        )
                        position = conn.execute(
                            "SELECT * FROM positions WHERE symbol=?", (code,)
                        ).fetchone()
                strategy_stop = float(position["stop_loss"] or 0)
                trend_trail_stop = _active_trend_profit_trail_stop(
                    position, bar.time.date()
                )
                stop = max(strategy_stop, trend_trail_stop)
                target1 = float(position["target1"] or 0)
                target2 = float(position["target2"] or 0)
                settings = self._settings(conn)
                tp1_exit_pct = _strategy_tp1_exit_pct(
                    str(position["strategy"] or ""),
                    float(settings["tp1_exit_pct"]),
                )
                breakeven_trigger_r = _strategy_breakeven_trigger_r(
                    str(position["strategy"] or ""),
                    float(settings["breakeven_trigger_r"]),
                )
                opened = _parse_date(position["opened_at"])
                t1_locked = bool(settings["enforce_t1"]) and bool(
                    opened and opened >= bar.time.date()
                )
                if t1_locked:
                    messages.append(f"{code} 当日买入，T+1限制下暂不执行卖出")
                elif stop and bar.low <= stop:
                    exit_price = min(stop, bar.open)
                    hard_stop = float(position["hard_stop"] or 0)
                    hard_stop_active = (
                        hard_stop > float(position["initial_stop"] or 0) + 1e-9
                        and abs(stop - hard_stop) <= 1e-9
                    )
                    if trend_trail_stop > 0 and trend_trail_stop >= strategy_stop:
                        exit_reason = (
                            f"趋势盈利回撤超过{TREND_PROFIT_TRAIL_GIVEBACK_PCT:g}%止盈"
                        )
                    else:
                        exit_reason = (
                            str(position["hard_stop_reason"] or "硬止损")
                            if hard_stop_active
                            else "自动止损"
                        )
                    self._sell_position(
                        conn,
                        position,
                        int(position["quantity"]),
                        exit_price,
                        exit_reason,
                        execution_type="STOP",
                        bar_open=bar.open,
                    )
                    messages.append(f"{code} 触发{exit_reason}")
                elif target2 and bar.high >= target2:
                    if (
                        not int(position["target1_hit"])
                        and target1
                        and tp1_exit_pct > 0
                    ):
                        first_qty = _partial_quantity(
                            int(position["quantity"]), tp1_exit_pct, symbol=code
                        )
                        self._sell_position(
                            conn,
                            position,
                            first_qty,
                            target1,
                            "TP1止盈",
                            execution_type="LIMIT",
                            bar_open=bar.open,
                        )
                        position = conn.execute(
                            "SELECT * FROM positions WHERE symbol=?", (code,)
                        ).fetchone()
                    if position:
                        self._sell_position(
                            conn,
                            position,
                            int(position["quantity"]),
                            target2,
                            "TP2止盈",
                            execution_type="LIMIT",
                            bar_open=bar.open,
                        )
                    messages.append(f"{code} 触发TP1/TP2模拟止盈")
                elif target1 and not int(position["target1_hit"]) and bar.high >= target1:
                    if tp1_exit_pct > 0:
                        qty = _partial_quantity(
                            int(position["quantity"]), tp1_exit_pct, symbol=code
                        )
                        self._sell_position(
                            conn,
                            position,
                            qty,
                            target1,
                            "TP1止盈",
                            execution_type="LIMIT",
                            bar_open=bar.open,
                        )
                    remaining = conn.execute(
                        "SELECT * FROM positions WHERE symbol=?", (code,)
                    ).fetchone()
                    if remaining:
                        conn.execute(
                            "UPDATE positions SET target1_hit=1,"
                            "stop_loss=MAX(COALESCE(stop_loss,0),avg_cost),"
                            "breakeven_armed=1,updated_at=? WHERE symbol=?",
                            (_now(), code),
                        )
                    messages.append(f"{code} 触发TP1模拟止盈，剩余仓位止损移至成本")
                elif _leader_breakout_time_stop_due(position):
                    self._sell_position(
                        conn,
                        position,
                        int(position["quantity"]),
                        bar.close,
                        "3个可卖日未达到0.5R",
                    )
                    messages.append(f"{code} 快速突破弱动量退出")
                position = conn.execute(
                    "SELECT * FROM positions WHERE symbol=?", (code,)
                ).fetchone()
                if position and not t1_locked and not int(position["breakeven_armed"]):
                    initial_stop = float(position["initial_stop"] or 0)
                    entry_cost = float(position["avg_cost"])
                    initial_risk = entry_cost - initial_stop
                    trigger_price = entry_cost + breakeven_trigger_r * initial_risk
                    if initial_risk > 0 and bar.high >= trigger_price:
                        conn.execute(
                            "UPDATE positions SET stop_loss=MAX(COALESCE(stop_loss,0),avg_cost),"
                            "breakeven_armed=1,updated_at=? WHERE symbol=?",
                            (_now(), code),
                        )
                        self._event(
                            conn,
                            "INFO",
                            "RISK",
                            f"{code} 达到{breakeven_trigger_r:.2f}R，止损移至成本",
                        )
                        messages.append(
                            f"{code} 达到{breakeven_trigger_r:.2f}R，移动保本止损"
                        )
            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (bar_key, stamp),
            )
            self._record_equity(conn)
        # Commit the bar lifecycle first, then freeze any newly observed trend
        # high and maintain its visible T+1 conditional sell order.
        self.refresh_trend_profit_trails({code: (bar,)})
        return messages

    def open_symbols(self) -> tuple[str, ...]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT symbol FROM positions UNION SELECT symbol FROM orders WHERE status='PENDING'"
            ).fetchall()
            return tuple(row["symbol"] for row in rows)

    def position_symbols(self) -> tuple[str, ...]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT symbol FROM positions ORDER BY symbol").fetchall()
            return tuple(str(row["symbol"]) for row in rows)

    def process_realtime_quote(
        self,
        symbol: str,
        price: float,
        *,
        quoted_at: datetime | str | None = None,
    ) -> list[str]:
        """Trigger paper entries and exits from a current session quote.

        Daily bars remain the strategy signal source.  This method only makes
        an already-created condition order behave like a condition order while
        the market is open; it never creates a new strategy signal.
        """

        code = normalize_symbol(symbol)
        current_price = float(price)
        if not code or current_price <= 0:
            return []
        if isinstance(quoted_at, datetime):
            quote_time = quoted_at
        elif quoted_at:
            quote_time = datetime.fromisoformat(str(quoted_at).replace("Z", "+00:00"))
        else:
            quote_time = datetime.now()
        if not order_matching_session_open(quote_time):
            return []
        messages: list[str] = []
        changed = False

        with self._lock, self._connect() as conn:
            auto_enabled = bool(
                conn.execute("SELECT auto_enabled FROM account WHERE id=1").fetchone()[0]
            )
            pending = conn.execute(
                "SELECT * FROM orders WHERE symbol=? AND status='PENDING' ORDER BY id",
                (code,),
            ).fetchall()
            for order in pending:
                if str(order["source"] or "") == "AUTO_SIGNAL" and not auto_enabled:
                    continue
                signal_date = _parse_date(order["signal_bar_time"])
                if signal_date and quote_time.date() <= signal_date:
                    continue
                trigger = float(order["trigger_price"] or order["requested_price"])
                order_type = str(order["order_type"] or "STOP").upper()
                side = str(order["side"] or "BUY").upper()
                triggered = (
                    _buy_order_triggered_at_price(order_type, trigger, current_price)
                    if side == "BUY"
                    else _sell_order_triggered_at_price(
                        order_type, trigger, current_price
                    )
                )
                if not triggered:
                    continue
                try:
                    if side == "BUY":
                        if _auto_buy_exceeds_chase_limit(order, current_price):
                            now = _now()
                            conn.execute(
                                "UPDATE orders SET status='CANCELLED',cancelled_at=?,"
                                "updated_at=?,message=? WHERE id=?",
                                (
                                    now,
                                    now,
                                    _chase_cancel_message(order, current_price),
                                    int(order["id"]),
                                ),
                            )
                            self._event(
                                conn,
                                "INFO",
                                "RISK",
                                f"{code} 自动买单超过追价上限，已取消",
                            )
                            messages.append(f"{code} 超过自动追价上限，买单已取消")
                            changed = True
                            continue
                        self._fill_buy(
                            conn,
                            int(order["id"]),
                            current_price,
                            (
                                "盘中价格触发自动买入"
                                if str(order["source"] or "") == "AUTO_SIGNAL"
                                else "盘中价格触发手动买入挂单"
                            ),
                            traded_at=quote_time,
                        )
                        messages.append(
                            f"{code} 盘中"
                            f"{('自动' if str(order['source'] or '') == 'AUTO_SIGNAL' else '手动挂单')}"
                            "买入已触发"
                        )
                    else:
                        position = conn.execute(
                            "SELECT * FROM positions WHERE symbol=?", (code,)
                        ).fetchone()
                        sellable = (
                            self._sellable_quantity(conn, position, quote_time.date())
                            if position is not None
                            else 0
                        )
                        if (
                            position is not None
                            and int(order["quantity"]) > sellable
                        ):
                            conn.execute(
                                "UPDATE orders SET message=?,updated_at=? WHERE id=?",
                                (
                                    f"价格已达到，但T+1限制下当前仅可卖{sellable}股",
                                    _now(),
                                    int(order["id"]),
                                ),
                            )
                            continue
                        is_stagnation_exit = (
                            str(order["source"] or "") == "VOLUME_STAGNATION_EXIT"
                        )
                        is_trend_trail = (
                            str(order["source"] or "") == "TREND_PROFIT_TRAIL"
                        )
                        sell_reason = (
                            "前日放量滞涨止盈"
                            if is_stagnation_exit
                            else (
                                f"趋势盈利回撤超过{TREND_PROFIT_TRAIL_GIVEBACK_PCT:g}%止盈"
                                if is_trend_trail
                                else "盘中价格触发卖出挂单"
                            )
                        )
                        self._fill_sell_order(
                            conn,
                            int(order["id"]),
                            current_price,
                            sell_reason,
                            traded_at=quote_time,
                        )
                        if is_stagnation_exit:
                            conn.execute(
                                "INSERT INTO metadata(key,value) VALUES(?,?) "
                                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (
                                    f"volume_stagnation_exit_day:{code}",
                                    quote_time.date().isoformat(),
                                ),
                            )
                            messages.append(f"{code} 前日放量滞涨止盈已执行")
                        elif is_trend_trail:
                            messages.append(f"{code} 趋势盈利回撤保护已执行")
                        else:
                            messages.append(f"{code} 盘中卖出挂单已触发")
                except PaperTradingError as exc:
                    now = _now()
                    conn.execute(
                        "UPDATE orders SET status='REJECTED',message=?,updated_at=? WHERE id=?",
                        (str(exc), now, int(order["id"])),
                    )
                    messages.append(f"{code} 条件挂单被拒绝：{exc}")
                changed = True

            position = conn.execute(
                "SELECT * FROM positions WHERE symbol=?", (code,)
            ).fetchone()
            if position is not None:
                if (
                    self.settings_seed.ma_trailing_enabled
                    and self.settings_seed.ma_trailing_replace_tp2
                    and str(position["strategy"] or "") == "trend_pullback"
                ):
                    conn.execute(
                        "UPDATE positions SET target2=NULL WHERE symbol=?", (code,)
                    )
                conn.execute(
                    "UPDATE positions SET last_price=?,"
                    "highest_price=MAX(COALESCE(highest_price,avg_cost),?),"
                    "updated_at=? WHERE symbol=?",
                    (current_price, current_price, quote_time.isoformat(timespec="seconds"), code),
                )
                position = conn.execute(
                    "SELECT * FROM positions WHERE symbol=?", (code,)
                ).fetchone()
                if str(position["strategy"] or "") == "crowding_momentum":
                    trailing = _round_price(
                        float(position["highest_price"] or current_price) * 0.92
                    )
                    if trailing > float(position["stop_loss"] or 0):
                        conn.execute(
                            "UPDATE positions SET stop_loss=?,updated_at=? WHERE symbol=?",
                            (trailing, _now(), code),
                        )
                        position = conn.execute(
                            "SELECT * FROM positions WHERE symbol=?", (code,)
                        ).fetchone()

                settings = self._settings(conn)
                opened = _parse_date(position["opened_at"])
                t1_locked = bool(settings["enforce_t1"]) and bool(
                    opened and opened >= quote_time.date()
                )
                strategy_stop = float(position["stop_loss"] or 0)
                trend_trail_stop = _active_trend_profit_trail_stop(
                    position, quote_time.date()
                )
                stop = max(strategy_stop, trend_trail_stop)
                target1 = float(position["target1"] or 0)
                target2 = float(position["target2"] or 0)
                tp1_exit_pct = _strategy_tp1_exit_pct(
                    str(position["strategy"] or ""),
                    float(settings["tp1_exit_pct"]),
                )
                breakeven_trigger_r = _strategy_breakeven_trigger_r(
                    str(position["strategy"] or ""),
                    float(settings["breakeven_trigger_r"]),
                )

                if not t1_locked and stop and current_price <= stop:
                    hard_stop = float(position["hard_stop"] or 0)
                    hard_stop_active = (
                        hard_stop > float(position["initial_stop"] or 0) + 1e-9
                        and abs(stop - hard_stop) <= 1e-9
                    )
                    if trend_trail_stop > 0 and trend_trail_stop >= strategy_stop:
                        reason = (
                            f"趋势盈利回撤超过{TREND_PROFIT_TRAIL_GIVEBACK_PCT:g}%止盈"
                        )
                    else:
                        reason = (
                            str(position["hard_stop_reason"] or "最大亏损保护")
                            if hard_stop_active
                            else "盘中触发保护价"
                        )
                    self._sell_position(
                        conn,
                        position,
                        int(position["quantity"]),
                        current_price,
                        reason,
                        execution_type="STOP",
                        bar_open=current_price,
                    )
                    messages.append(f"{code} {reason}")
                    changed = True
                elif not t1_locked and target2 and current_price >= target2:
                    if (
                        not int(position["target1_hit"])
                        and target1
                        and tp1_exit_pct > 0
                    ):
                        first_qty = _partial_quantity(
                            int(position["quantity"]), tp1_exit_pct, symbol=code
                        )
                        self._sell_position(
                            conn,
                            position,
                            first_qty,
                            current_price,
                            "达到第一盈利目标",
                            execution_type="LIMIT",
                            bar_open=current_price,
                        )
                        position = conn.execute(
                            "SELECT * FROM positions WHERE symbol=?", (code,)
                        ).fetchone()
                    if position is not None:
                        self._sell_position(
                            conn,
                            position,
                            int(position["quantity"]),
                            current_price,
                            "达到第二盈利目标",
                            execution_type="LIMIT",
                            bar_open=current_price,
                        )
                    messages.append(f"{code} 达到第二盈利目标")
                    changed = True
                elif (
                    not t1_locked
                    and target1
                    and not int(position["target1_hit"])
                    and current_price >= target1
                ):
                    if tp1_exit_pct > 0:
                        quantity = _partial_quantity(
                            int(position["quantity"]), tp1_exit_pct, symbol=code
                        )
                        self._sell_position(
                            conn,
                            position,
                            quantity,
                            current_price,
                            "达到第一盈利目标",
                            execution_type="LIMIT",
                            bar_open=current_price,
                        )
                    remaining = conn.execute(
                        "SELECT * FROM positions WHERE symbol=?", (code,)
                    ).fetchone()
                    if remaining is not None:
                        conn.execute(
                            "UPDATE positions SET target1_hit=1,"
                            "stop_loss=MAX(COALESCE(stop_loss,0),avg_cost),"
                            "breakeven_armed=1,updated_at=? WHERE symbol=?",
                            (_now(), code),
                        )
                    messages.append(f"{code} 达到第一盈利目标")
                    changed = True
                elif not t1_locked and not int(position["breakeven_armed"]):
                    initial_stop = float(position["initial_stop"] or 0)
                    entry_cost = float(position["avg_cost"])
                    initial_risk = entry_cost - initial_stop
                    trigger_price = entry_cost + breakeven_trigger_r * initial_risk
                    if initial_risk > 0 and current_price >= trigger_price:
                        conn.execute(
                            "UPDATE positions SET "
                            "stop_loss=MAX(COALESCE(stop_loss,0),avg_cost),"
                            "breakeven_armed=1,updated_at=? WHERE symbol=?",
                            (_now(), code),
                        )
                        self._event(
                            conn,
                            "INFO",
                            "RISK",
                            f"{code} 盈利达到初始风险的{breakeven_trigger_r:.2f}倍，保护价抬到成本附近",
                        )
                        messages.append(f"{code} 保护价已抬到成本附近")
                        changed = True

            if changed:
                self._record_equity(conn)
        return messages

    def mark_to_market(
        self, prices: dict[str, float], *, marked_at: str | None = None
    ) -> int:
        """Refresh display valuation without triggering strategy exits or trades."""

        clean = {
            normalize_symbol(symbol): float(price)
            for symbol, price in prices.items()
            if normalize_symbol(symbol) and float(price) > 0
        }
        if not clean:
            return 0
        timestamp = marked_at or _now()
        changed = 0
        with self._lock, self._connect() as conn:
            for symbol, price in clean.items():
                cursor = conn.execute(
                    "UPDATE positions SET last_price=?,updated_at=? WHERE symbol=?",
                    (price, timestamp, symbol),
                )
                changed += int(cursor.rowcount)
        return changed

    def record_intraday_equity(
        self,
        sampled_at: datetime | None = None,
        *,
        min_interval_seconds: int = 60,
    ) -> bool:
        """Persist one timed equity point during continuous A-share trading.

        Event-driven snapshots remain intact.  This sampler only fills the
        time axis while the market is actually open and refuses to create
        multiple points inside the configured interval.
        """

        current = sampled_at or datetime.now()
        if not order_matching_session_open(current):
            return False
        timestamp = current.isoformat(timespec="seconds")
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT recorded_at FROM equity_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                try:
                    previous = datetime.fromisoformat(str(row["recorded_at"]))
                    previous = previous.replace(tzinfo=None)
                    comparable_current = current.replace(tzinfo=None)
                    elapsed = (comparable_current - previous).total_seconds()
                    if 0 <= elapsed < max(1, int(min_interval_seconds)):
                        return False
                except ValueError:
                    pass
            self._record_equity(conn, recorded_at=timestamp)
        return True

    def get_metadata(self, key: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def get_auto_entry_gate(self, strategy: str) -> dict[str, Any]:
        """Return the persisted automatic-entry gate for one strategy."""

        with self._lock, self._connect() as conn:
            return self._auto_entry_gate(conn, strategy)

    def set_auto_entry_gate(
        self,
        strategy: str,
        *,
        blocked: bool,
        reason: str,
        evaluated_at: str | None = None,
    ) -> dict[str, Any]:
        """Persist one automatic-entry gate and cancel now-invalid pending buys.

        The gate is deliberately enforced by the broker as well as the scanner.
        A pending automatic order can therefore never fill merely because it was
        created before the latest market-state refresh.  Explicit manual orders
        and every sell order remain outside this gate.
        """

        strategy_key = str(strategy or "").strip()
        if not strategy_key:
            raise PaperTradingError("自动新仓门控缺少策略标识")
        payload = {
            "strategy": strategy_key,
            "blocked": bool(blocked),
            "reason": str(reason or "自动策略风险门控"),
            "evaluated_at": str(evaluated_at or _now()),
        }
        metadata_key = f"auto_entry_gate:{strategy_key}"
        now = _now()
        with self._lock, self._connect() as conn:
            previous = self._auto_entry_gate(conn, strategy_key)
            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (metadata_key, json.dumps(payload, ensure_ascii=False)),
            )
            cancelled = 0
            if blocked:
                rows = conn.execute(
                    "SELECT id FROM orders WHERE source='AUTO_SIGNAL' AND side='BUY' "
                    "AND strategy=? AND status IN ('NEW','PENDING')",
                    (strategy_key,),
                ).fetchall()
                if rows:
                    conn.execute(
                        "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,message=? "
                        "WHERE source='AUTO_SIGNAL' AND side='BUY' AND strategy=? "
                        "AND status IN ('NEW','PENDING')",
                        (now, now, payload["reason"], strategy_key),
                    )
                    cancelled = len(rows)
            changed = bool(previous.get("blocked")) != bool(blocked)
            if changed or cancelled:
                self._event(
                    conn,
                    "WARNING" if blocked else "INFO",
                    "RISK",
                    (
                        f"{strategy_key} 自动新仓门已关闭：{payload['reason']}"
                        + (f"；撤销{cancelled}笔旧自动买单" if cancelled else "")
                        if blocked
                        else f"{strategy_key} 自动新仓门已恢复：{payload['reason']}"
                    ),
                )
        return {**payload, "cancelled_orders": cancelled}

    def set_metadata(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def _auto_entry_gate(
        self, conn: sqlite3.Connection, strategy: str
    ) -> dict[str, Any]:
        strategy_key = str(strategy or "").strip()
        row = conn.execute(
            "SELECT value FROM metadata WHERE key=?",
            (f"auto_entry_gate:{strategy_key}",),
        ).fetchone()
        if row is None:
            return {
                "strategy": strategy_key,
                "blocked": False,
                "reason": "尚未设置自动新仓门控",
                "evaluated_at": None,
            }
        try:
            value = json.loads(str(row["value"]))
        except (TypeError, ValueError, json.JSONDecodeError):
            value = {}
        return {
            "strategy": strategy_key,
            "blocked": bool(value.get("blocked")),
            "reason": str(value.get("reason") or "自动策略风险门控"),
            "evaluated_at": value.get("evaluated_at"),
        }

    def _auto_entry_block_reason(
        self, conn: sqlite3.Connection, strategy: str
    ) -> str | None:
        gate = self._auto_entry_gate(conn, strategy)
        return str(gate["reason"]) if gate.get("blocked") else None

    def delete_metadata(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM metadata WHERE key=?", (key,))

    def cancel_pending_signals(self, reason: str = "策略切换，撤销旧策略挂单") -> int:
        now = _now()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM orders WHERE source='AUTO_SIGNAL' "
                "AND status IN ('NEW','PENDING')"
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,message=? "
                "WHERE source='AUTO_SIGNAL' AND status IN ('NEW','PENDING')",
                (now, now, reason),
            )
            self._event(conn, "INFO", "STRATEGY", f"{reason}，共{len(rows)}笔")
            return len(rows)

    def expire_pending_auto_signals(self, latest_closed_bar: datetime | date | str) -> int:
        """Expire automatic entries after their single prediction session.

        A signal calculated from the close of day T may wait for its price only
        during the next observed trading session.  Once a newer daily bar has
        closed, an unfilled automatic BUY is stale.  Manual orders and routed
        exit SELL orders deliberately have no such expiry here.
        """

        if isinstance(latest_closed_bar, datetime):
            closed_date = latest_closed_bar.date()
        elif isinstance(latest_closed_bar, date):
            closed_date = latest_closed_bar
        else:
            try:
                closed_date = datetime.fromisoformat(
                    str(latest_closed_bar).replace("Z", "+00:00")
                ).date()
            except ValueError as exc:
                raise PaperTradingError("最新收盘日期无效，无法检查自动挂单到期") from exc

        now = _now()
        expired: list[sqlite3.Row] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id,symbol,signal_bar_time FROM orders "
                "WHERE source='AUTO_SIGNAL' AND side='BUY' "
                "AND status IN ('NEW','PENDING') ORDER BY id"
            ).fetchall()
            for row in rows:
                signal_date = _parse_date(row["signal_bar_time"])
                if signal_date is None or signal_date >= closed_date:
                    continue
                conn.execute(
                    "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,message=? "
                    "WHERE id=? AND status IN ('NEW','PENDING')",
                    (
                        now,
                        now,
                        f"预测交易日{closed_date.isoformat()}未触发，自动条件单到期",
                        int(row["id"]),
                    ),
                )
                expired.append(row)
            if expired:
                self._event(
                    conn,
                    "INFO",
                    "ORDER",
                    f"{closed_date.isoformat()}收盘后清理{len(expired)}笔未触发的自动买入挂单",
                )
        return len(expired)

    def strict_route_ready(self, target_strategy: str) -> bool:
        """Return whether the routed sleeve is empty or already owns the target.

        Manual positions have a null/blank strategy and are deliberately outside
        the automatic router.  A strategy switch must never liquidate a user's
        manual test order as a side effect.
        """

        routed = {
            "trend_pullback",
            "range_rotation_sentiment",
            "leader_breakout_sentiment",
            "small_cap_reversal",
            "crowding_momentum",
        }
        with self._lock, self._connect() as conn:
            held = {
                str(row["strategy"])
                for row in conn.execute("SELECT strategy FROM positions").fetchall()
                if str(row["strategy"] or "") in routed
            }
            return not held or held == {target_strategy}

    def queue_strict_route_exits(
        self,
        target_strategy: str,
        *,
        allowed_symbols: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Queue obsolete automatic positions for the next live session.

        A scan may decide that the strict route changed while the exchange is
        closed.  It must not fabricate a historical fill from a completed
        daily bar.  This method records pending sell orders; live quotes do the
        actual matching during continuous auction hours.
        """

        routed = {
            "trend_pullback",
            "range_rotation_sentiment",
            "leader_breakout_sentiment",
            "small_cap_reversal",
            "crowding_momentum",
        }
        created: list[dict[str, Any]] = []
        now = _now()
        with self._lock, self._connect() as conn:
            positions = conn.execute("SELECT * FROM positions ORDER BY symbol").fetchall()
            for position in positions:
                held_strategy = str(position["strategy"] or "")
                if held_strategy not in routed:
                    continue
                leave_target_set = bool(
                    allowed_symbols is not None
                    and held_strategy == target_strategy
                    and held_strategy in {"small_cap_reversal", "crowding_momentum"}
                    and str(position["symbol"]) not in allowed_symbols
                )
                if held_strategy == target_strategy and not leave_target_set:
                    continue
                # A route exit is stronger than the trend profit-protection
                # order.  Replace that conditional sell so it cannot prevent
                # the mandatory next-session exit from being queued.
                conn.execute(
                    "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,"
                    "message='策略已经切换，由旧策略退出单接管' "
                    "WHERE symbol=? AND side='SELL' AND source='TREND_PROFIT_TRAIL' "
                    "AND status IN ('NEW','PENDING')",
                    (now, now, position["symbol"]),
                )
                duplicate = conn.execute(
                    "SELECT 1 FROM orders WHERE symbol=? AND side='SELL' "
                    "AND status IN ('NEW','PENDING') LIMIT 1",
                    (position["symbol"],),
                ).fetchone()
                if duplicate:
                    continue
                reason = (
                    "组合目标池更新，等待下一连续竞价时段退出"
                    if leave_target_set
                    else "严格单策略切换，等待下一连续竞价时段退出旧策略"
                )
                cursor = conn.execute(
                    """
                    INSERT INTO orders(
                        symbol,name,side,order_type,status,quantity,requested_price,
                        trigger_price,strategy,source,message,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        position["symbol"],
                        position["name"],
                        "SELL",
                        "MARKET",
                        "PENDING",
                        int(position["quantity"]),
                        float(position["last_price"]),
                        float(position["last_price"]),
                        held_strategy,
                        "ROUTE_EXIT",
                        reason,
                        now,
                        now,
                    ),
                )
                order_id = int(cursor.lastrowid)
                created.append(
                    dict(
                        conn.execute(
                            "SELECT * FROM orders WHERE id=?", (order_id,)
                        ).fetchone()
                    )
                )
                self._event(
                    conn,
                    "INFO",
                    "STRATEGY",
                    f"{position['symbol']} 已挂出旧策略退出单，等待开盘撮合",
                )
        return created

    def refresh_trend_profit_trails(
        self,
        histories: dict[str, Iterable[Bar]],
    ) -> list[dict[str, Any]]:
        """Freeze trend profit-protection prices from closed daily bars.

        A high observed on T can only raise the resting stop for T+1.  Repeated
        morning scans see the same latest closed bar and therefore do not reset
        the signal date or accidentally turn T+1 back into T.
        """

        changed_orders: list[dict[str, Any]] = []
        now = _now()
        latest_as_of: str | None = None
        evaluated = 0
        armed = 0
        with self._lock, self._connect() as conn:
            positions = conn.execute(
                "SELECT * FROM positions WHERE strategy='trend_pullback' ORDER BY symbol"
            ).fetchall()
            for original in positions:
                symbol = str(original["symbol"])
                bars = tuple(
                    sorted(
                        (bar for bar in histories.get(symbol, ()) if bar.closed),
                        key=lambda bar: bar.time,
                    )
                )
                if not bars:
                    continue
                evaluated += 1
                latest = bars[-1]
                latest_date = latest.time.date()
                latest_as_of = max(latest_as_of or "", latest_date.isoformat())
                previous_as_of = _parse_date(original["trend_trail_as_of"])
                if previous_as_of is not None and previous_as_of >= latest_date:
                    if int(original["trend_trail_active"] or 0):
                        armed += 1
                    continue

                opened = _parse_date(original["opened_at"])
                high_water = float(original["trend_trail_high"] or original["avg_cost"])
                active = bool(original["trend_trail_active"])
                stop = float(original["trend_trail_stop"] or 0)
                for bar in bars:
                    bar_date = bar.time.date()
                    if previous_as_of is not None and bar_date <= previous_as_of:
                        continue
                    # A fill can happen after the day's high.  Never use the
                    # high from an initial or additional buy day.
                    bought_that_day = conn.execute(
                        "SELECT 1 FROM trades WHERE symbol=? AND side='BUY' "
                        "AND substr(traded_at,1,10)=? LIMIT 1",
                        (symbol, bar_date.isoformat()),
                    ).fetchone()
                    if (opened is not None and bar_date <= opened) or bought_that_day:
                        continue
                    updated = next_trend_profit_trail(
                        avg_cost=float(original["avg_cost"]),
                        previous_high=high_water,
                        observed_high=float(bar.high),
                        was_active=active,
                    )
                    high_water = float(updated["high_water"])
                    active = bool(updated["active"])
                    stop = float(updated["stop"])

                rounded_stop = _round_price(stop) if active and stop > 0 else None
                conn.execute(
                    "UPDATE positions SET trend_trail_high=?,trend_trail_stop=?,"
                    "trend_trail_active=?,trend_trail_as_of=?,updated_at=? WHERE symbol=?",
                    (
                        high_water,
                        rounded_stop,
                        int(active),
                        latest_date.isoformat(),
                        now,
                        symbol,
                    ),
                )
                if not active or rounded_stop is None:
                    continue
                armed += 1
                message = (
                    f"盈利达到{TREND_PROFIT_TRAIL_ACTIVATE_PCT:g}%后保护已启动；"
                    f"按前日最高价回吐{TREND_PROFIT_TRAIL_GIVEBACK_PCT:g}%设置，"
                    f"当前保护价{rounded_stop:.3f}，下一交易日生效"
                )
                existing = conn.execute(
                    "SELECT * FROM orders WHERE symbol=? AND side='SELL' "
                    "AND source='TREND_PROFIT_TRAIL' AND status IN ('NEW','PENDING') "
                    "ORDER BY id DESC LIMIT 1",
                    (symbol,),
                ).fetchone()
                unrelated = conn.execute(
                    "SELECT 1 FROM orders WHERE symbol=? AND side='SELL' "
                    "AND source<>'TREND_PROFIT_TRAIL' AND status IN ('NEW','PENDING') LIMIT 1",
                    (symbol,),
                ).fetchone()
                signal_time = f"{latest_date.isoformat()}T15:00:00"
                if existing is not None:
                    conn.execute(
                        "UPDATE orders SET quantity=?,requested_price=?,trigger_price=?,"
                        "signal_bar_time=?,message=?,updated_at=? WHERE id=?",
                        (
                            int(original["quantity"]),
                            rounded_stop,
                            rounded_stop,
                            signal_time,
                            message,
                            now,
                            int(existing["id"]),
                        ),
                    )
                    changed_orders.append(
                        dict(
                            conn.execute(
                                "SELECT * FROM orders WHERE id=?", (int(existing["id"]),)
                            ).fetchone()
                        )
                    )
                elif unrelated is None:
                    cursor = conn.execute(
                        """
                        INSERT INTO orders(
                            symbol,name,side,order_type,status,quantity,requested_price,
                            trigger_price,strategy,signal_bar_time,source,message,
                            created_at,updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            symbol,
                            original["name"],
                            "SELL",
                            "CONDITION_DOWN",
                            "PENDING",
                            int(original["quantity"]),
                            rounded_stop,
                            rounded_stop,
                            "trend_pullback",
                            signal_time,
                            "TREND_PROFIT_TRAIL",
                            message,
                            now,
                            now,
                        ),
                    )
                    order_id = int(cursor.lastrowid)
                    changed_orders.append(
                        dict(
                            conn.execute(
                                "SELECT * FROM orders WHERE id=?", (order_id,)
                            ).fetchone()
                        )
                    )
                    self._event(
                        conn,
                        "INFO",
                        "RISK",
                        f"{symbol} 趋势盈利保护价已更新至{rounded_stop:.3f}，次日生效",
                    )
            summary = {
                "as_of": latest_as_of,
                "evaluated_positions": evaluated,
                "armed_positions": armed,
                "changed_orders": len(changed_orders),
                "activate_pct": TREND_PROFIT_TRAIL_ACTIVATE_PCT,
                "giveback_pct": TREND_PROFIT_TRAIL_GIVEBACK_PCT,
            }
            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    "trend_profit_trail_last_scan",
                    json.dumps(summary, ensure_ascii=False, sort_keys=True),
                ),
            )
        return changed_orders

    def queue_small_cap_volume_stagnation_exits(
        self,
        histories: dict[str, Iterable[Bar]],
    ) -> list[dict[str, Any]]:
        """Queue the frozen small-cap volume-stagnation take-profit orders.

        The newest completed daily bar is T.  A MARKET sell remains pending
        with ``signal_bar_time=T`` and therefore cannot match until a live
        quote from a later trading date arrives.  SQLite persistence makes the
        decision survive a dashboard restart between T close and T+1 open.
        """

        created: list[dict[str, Any]] = []
        evaluated = 0
        triggered = 0
        now = _now()
        latest_as_of: str | None = None
        with self._lock, self._connect() as conn:
            positions = conn.execute(
                "SELECT * FROM positions WHERE strategy=? ORDER BY symbol",
                (SMALL_CAP_REVERSAL,),
            ).fetchall()
            for position in positions:
                symbol = str(position["symbol"])
                signal = small_cap_volume_stagnation_signal(
                    histories.get(symbol, ()),
                    avg_cost=float(position["avg_cost"]),
                )
                signal["symbol"] = symbol
                evaluated += 1
                as_of_raw = signal.get("as_of")
                latest_as_of = max(latest_as_of or "", str(as_of_raw or "")) or latest_as_of
                as_of = None
                if as_of_raw:
                    try:
                        as_of = date.fromisoformat(str(as_of_raw))
                    except ValueError:
                        as_of = None
                opened = _parse_date(position["opened_at"])
                if bool(signal.get("triggered")) and (
                    as_of is None or (opened is not None and opened >= as_of)
                ):
                    signal["triggered"] = False
                    signal["reason"] = "观察日当天刚买入，不使用同日收盘生成退出信号"
                conn.execute(
                    "INSERT INTO metadata(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (
                        f"volume_stagnation_last:{symbol}",
                        json.dumps(signal, ensure_ascii=False, sort_keys=True),
                    ),
                )
                if not bool(signal.get("triggered")):
                    continue
                triggered += 1
                duplicate = conn.execute(
                    "SELECT 1 FROM orders WHERE symbol=? AND side='SELL' "
                    "AND status IN ('NEW','PENDING') LIMIT 1",
                    (symbol,),
                ).fetchone()
                if duplicate:
                    continue
                requested_price = float(
                    signal.get("latest_close") or position["last_price"] or 0
                )
                message = (
                    "放量滞涨止盈已确认："
                    f"量比{float(signal.get('volume_ratio') or 0):.2f}，"
                    f"持仓浮盈{float(signal.get('gain_pct') or 0):.2f}%，"
                    "等待下一交易日连续竞价开始后按首个有效价格卖出"
                )
                cursor = conn.execute(
                    """
                    INSERT INTO orders(
                        symbol,name,side,order_type,status,quantity,requested_price,
                        trigger_price,strategy,signal_bar_time,source,message,
                        created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        symbol,
                        position["name"],
                        "SELL",
                        "MARKET",
                        "PENDING",
                        int(position["quantity"]),
                        requested_price,
                        requested_price,
                        SMALL_CAP_REVERSAL,
                        f"{as_of.isoformat()}T15:00:00" if as_of is not None else None,
                        "VOLUME_STAGNATION_EXIT",
                        message,
                        now,
                        now,
                    ),
                )
                order_id = int(cursor.lastrowid)
                created.append(
                    dict(
                        conn.execute(
                            "SELECT * FROM orders WHERE id=?", (order_id,)
                        ).fetchone()
                    )
                )
                self._event(
                    conn,
                    "INFO",
                    "RISK",
                    f"{symbol} 放量滞涨止盈已挂出，等待下一交易日开盘",
                )
            summary = {
                "as_of": latest_as_of,
                "evaluated_positions": evaluated,
                "triggered_positions": triggered,
                "queued_orders": len(created),
            }
            conn.execute(
                "INSERT INTO metadata(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (
                    "volume_stagnation_last_scan",
                    json.dumps(summary, ensure_ascii=False, sort_keys=True),
                ),
            )
        return created

    def apply_strict_route_before_bar(
        self,
        symbol: str,
        bar: Bar,
        target_strategy: str,
        *,
        allowed_symbols: set[str] | None = None,
    ) -> dict[str, Any]:
        """Exit an obsolete automatic sleeve at the next tradable daily open."""

        code = normalize_symbol(symbol)
        routed = {
            "trend_pullback",
            "range_rotation_sentiment",
            "leader_breakout_sentiment",
            "small_cap_reversal",
            "crowding_momentum",
        }
        result: dict[str, Any] = {"symbol": code, "status": "unchanged"}
        with self._lock, self._connect() as conn:
            position = conn.execute(
                "SELECT * FROM positions WHERE symbol=?", (code,)
            ).fetchone()
            if position is None:
                return result
            held_strategy = str(position["strategy"] or "")
            if held_strategy not in routed:
                result["status"] = "manual_position_ignored"
                return result
            leave_target_set = bool(
                allowed_symbols is not None
                and held_strategy == target_strategy
                and code not in allowed_symbols
                and held_strategy in {"small_cap_reversal", "crowding_momentum"}
            )
            if held_strategy == target_strategy and not leave_target_set:
                return result
            opened = _parse_date(position["opened_at"])
            if bool(self._settings(conn)["enforce_t1"]) and opened and opened >= bar.time.date():
                result["status"] = "t1_locked"
                return result
            prior = float(position["last_price"] or 0)
            if prior > 0 and bar.open / prior <= 0.905:
                result["status"] = "limit_down_locked"
                return result
            reason = (
                "组合策略周频轮换：离开目标池"
                if leave_target_set
                else f"严格单策略切换：{held_strategy}→{target_strategy or 'cash'}"
            )
            quantity = int(position["quantity"])
            self._sell_position(
                conn,
                position,
                quantity,
                bar.open,
                reason,
                execution_type="MARKET",
                bar_open=bar.open,
            )
            self._record_equity(conn)
            result.update(status="sold", quantity=quantity, reason=reason)
            return result

    def _fill_buy(
        self,
        conn: sqlite3.Connection,
        order_id: int,
        reference_price: float,
        reason: str,
        *,
        traded_at: datetime | None = None,
    ) -> None:
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if order is None:
            raise PaperTradingError("买入委托不存在")
        if str(order["source"] or "") == "AUTO_SIGNAL":
            entry_block_reason = self._auto_entry_block_reason(
                conn, str(order["strategy"] or "")
            )
            if entry_block_reason:
                raise PaperTradingError(entry_block_reason)
        self._check_board_permission(conn, str(order["symbol"]))
        settings = self._settings(conn)
        slip = float(settings["slippage_bps"]) / 10_000
        if str(order["order_type"] or "").upper() == "LIMIT":
            limit_price = float(order["requested_price"])
            price = _round_price(min(limit_price, reference_price * (1 + slip)))
        else:
            price = _round_price(reference_price * (1 + slip))
        strategy_stop = float(order["stop_loss"] or 0)
        hard_stop_pct = float(settings["hard_stop_loss_pct"] or 0)
        strategy_key = str(order["strategy"] or "")
        hard_stop_atr = (
            0.0
            if strategy_key in {"small_cap_reversal", "crowding_momentum"}
            else 2.5
            if strategy_key
            in {"range_rotation_sentiment", "leader_breakout_sentiment"}
            else float(settings["hard_stop_atr_multiple"] or 0)
        )
        signal_atr14 = float(order["signal_atr14"] or 0)
        hard_stop_candidates: list[tuple[float, str]] = []
        if hard_stop_pct > 0:
            hard_stop_candidates.append(
                (
                    _round_price(price * (1 - hard_stop_pct / 100)),
                    f"{hard_stop_pct:g}%硬止损",
                )
            )
        if hard_stop_atr > 0 and signal_atr14 > 0:
            hard_stop_candidates.append(
                (
                    _round_price(price - hard_stop_atr * signal_atr14),
                    f"{hard_stop_atr:g}ATR硬止损",
                )
            )
        hard_stop, hard_stop_reason = (
            max(hard_stop_candidates, key=lambda item: item[0])
            if hard_stop_candidates
            else (0.0, None)
        )
        effective_stop = max(strategy_stop, hard_stop) or None
        initial_stop = strategy_stop or effective_stop
        position_target2 = order["target2"]
        if (
            self.settings_seed.ma_trailing_enabled
            and self.settings_seed.ma_trailing_replace_tp2
            and str(order["strategy"] or "") == "trend_pullback"
        ):
            position_target2 = None
        quantity = int(order["quantity"])
        gross = price * quantity
        commission = max(float(settings["min_commission"]), gross * float(settings["commission_rate"]))
        total = gross + commission
        account = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        if float(account["cash"]) + 1e-6 < total:
            raise PaperTradingError("模拟资金不足")
        now = (
            traded_at.isoformat(timespec="seconds") if traded_at is not None else _now()
        )
        conn.execute("UPDATE account SET cash=cash-?,updated_at=? WHERE id=1", (total, now))
        existing = conn.execute("SELECT * FROM positions WHERE symbol=?", (order["symbol"],)).fetchone()
        if existing:
            new_qty = int(existing["quantity"]) + quantity
            new_cost = (float(existing["avg_cost"]) * int(existing["quantity"]) + total) / new_qty
            updated_strategy = str(order["strategy"] or existing["strategy"] or "")
            trend_trail_high = new_cost if updated_strategy == "trend_pullback" else None
            conn.execute(
                """
                UPDATE positions SET quantity=?,avg_cost=?,last_price=?,
                    stop_loss=MAX(COALESCE(stop_loss,0),COALESCE(?,0)),
                    initial_stop=COALESCE(initial_stop,?),
                    hard_stop_reason=CASE WHEN COALESCE(?,0)>=COALESCE(hard_stop,0)
                        THEN ? ELSE hard_stop_reason END,
                    hard_stop=MAX(COALESCE(hard_stop,0),COALESCE(?,0)),breakeven_armed=0,
                    target1=COALESCE(?,target1),target2=COALESCE(?,target2),strategy=COALESCE(?,strategy),
                    trend_trail_high=?,trend_trail_stop=NULL,trend_trail_active=0,
                    trend_trail_as_of=NULL,
                    updated_at=? WHERE symbol=?
                """,
                (
                    new_qty,
                    new_cost,
                    price,
                    effective_stop,
                    initial_stop,
                    hard_stop or None,
                    hard_stop_reason,
                    hard_stop or None,
                    order["target1"],
                    position_target2,
                    order["strategy"],
                    trend_trail_high,
                    now,
                    order["symbol"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO positions(
                    symbol,name,quantity,avg_cost,last_price,stop_loss,initial_stop,hard_stop,
                    hard_stop_reason,target1,target2,highest_price,sellable_bars,
                    breakeven_armed,strategy,trend_trail_high,trend_trail_stop,
                    trend_trail_active,trend_trail_as_of,opened_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    order["symbol"],
                    order["name"],
                    quantity,
                    total / quantity,
                    price,
                    effective_stop,
                    initial_stop,
                    hard_stop or None,
                    hard_stop_reason,
                    order["target1"],
                    position_target2,
                    price,
                    0,
                    0,
                    order["strategy"],
                    total / quantity
                    if str(order["strategy"] or "") == "trend_pullback"
                    else None,
                    None,
                    0,
                    None,
                    now,
                    now,
                ),
            )
        conn.execute(
            "UPDATE orders SET status='FILLED',filled_quantity=?,filled_at=?,updated_at=?,message=? WHERE id=?",
            (quantity, now, now, reason, order_id),
        )
        conn.execute(
            """
            INSERT INTO trades(order_id,symbol,name,side,quantity,price,gross_amount,commission,stamp_duty,reason,traded_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            (order_id, order["symbol"], order["name"], "BUY", quantity, price, gross, commission, 0, reason, now),
        )
        self._event(conn, "SUCCESS", "TRADE", f"{order['symbol']} 模拟买入 {quantity}股 @ {price:.3f}")

    def _fill_sell_order(
        self,
        conn: sqlite3.Connection,
        order_id: int,
        reference_price: float,
        reason: str,
        *,
        traded_at: datetime | None = None,
    ) -> None:
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        position = conn.execute(
            "SELECT * FROM positions WHERE symbol=?", (order["symbol"],)
        ).fetchone()
        if not position or int(position["quantity"]) < int(order["quantity"]):
            raise PaperTradingError("模拟持仓不足")
        requested_quantity = int(order["quantity"])
        self._check_t1(
            conn,
            position,
            requested_quantity,
            trading_date=traded_at.date() if traded_at is not None else None,
        )
        self._sell_position(
            conn,
            position,
            requested_quantity,
            reference_price,
            reason,
            order_id,
            execution_type=str(order["order_type"] or "MARKET"),
            bar_open=reference_price,
            traded_at=traded_at,
        )

    def _sell_position(
        self,
        conn: sqlite3.Connection,
        position: sqlite3.Row,
        quantity: int,
        reference_price: float,
        reason: str,
        order_id: int | None = None,
        *,
        execution_type: str = "MARKET",
        bar_open: float | None = None,
        traded_at: datetime | None = None,
    ) -> None:
        settings = self._settings(conn)
        if bool(settings["enforce_t1"]):
            sellable = self._sellable_quantity(
                conn,
                position,
                traded_at.date() if traded_at is not None else date.today(),
            )
            if sellable <= 0:
                raise PaperTradingError("T+1限制：当前没有可卖数量")
            quantity = min(int(quantity), sellable)
        slip = float(settings["slippage_bps"]) / 10_000
        open_price = reference_price if bar_open is None else float(bar_open)
        if execution_type.upper() == "LIMIT":
            price = _round_price(
                max(reference_price, max(reference_price, open_price) * (1 - slip))
            )
        elif execution_type.upper() == "STOP":
            price = _round_price(min(reference_price, open_price) * (1 - slip))
        else:
            price = _round_price(reference_price * (1 - slip))
        quantity = min(int(quantity), int(position["quantity"]))
        if (
            is_star_market_symbol(str(position["symbol"]))
            and int(position["quantity"]) >= 200
            and quantity < 200
        ):
            raise PaperTradingError("科创板单笔卖出至少200股；不足200股的余股需一次性卖出")
        gross = price * quantity
        commission = max(float(settings["min_commission"]), gross * float(settings["commission_rate"]))
        stamp = gross * float(settings["stamp_duty_rate"])
        proceeds = gross - commission - stamp
        realized = proceeds - float(position["avg_cost"]) * quantity
        now = (
            traded_at.isoformat(timespec="seconds") if traded_at is not None else _now()
        )
        if order_id is None:
            cursor = conn.execute(
                """
                INSERT INTO orders(
                    symbol,name,side,order_type,status,quantity,filled_quantity,requested_price,
                    trigger_price,source,message,created_at,updated_at,filled_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    position["symbol"],
                    position["name"],
                    "SELL",
                    "MARKET",
                    "FILLED",
                    quantity,
                    quantity,
                    reference_price,
                    reference_price,
                    "RISK_ENGINE",
                    reason,
                    now,
                    now,
                    now,
                ),
            )
            order_id = int(cursor.lastrowid)
        else:
            conn.execute(
                "UPDATE orders SET status='FILLED',filled_quantity=?,filled_at=?,updated_at=?,message=? WHERE id=?",
                (quantity, now, now, reason, order_id),
            )
        remaining = int(position["quantity"]) - quantity
        if remaining:
            conn.execute(
                "UPDATE positions SET quantity=?,last_price=?,updated_at=? WHERE symbol=?",
                (remaining, price, now, position["symbol"]),
            )
        else:
            conn.execute("DELETE FROM positions WHERE symbol=?", (position["symbol"],))
            conn.execute(
                "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,"
                "message='持仓已经清空，剩余卖出挂单自动撤销' "
                "WHERE symbol=? AND side='SELL' AND status IN ('NEW','PENDING') "
                "AND id<>?",
                (now, now, position["symbol"], int(order_id or 0)),
            )
        conn.execute(
            "UPDATE account SET cash=cash+?,realized_pnl=realized_pnl+?,updated_at=? WHERE id=1",
            (proceeds, realized, now),
        )
        conn.execute(
            """
            INSERT INTO trades(
                order_id,symbol,name,side,quantity,price,gross_amount,commission,stamp_duty,realized_pnl,reason,traded_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                order_id,
                position["symbol"],
                position["name"],
                "SELL",
                quantity,
                price,
                gross,
                commission,
                stamp,
                realized,
                reason,
                now,
            ),
        )
        self._event(
            conn,
            "SUCCESS" if realized >= 0 else "WARNING",
            "TRADE",
            f"{position['symbol']} 模拟卖出 {quantity}股 @ {price:.3f}，实现盈亏 {realized:+.2f}",
        )

    def _check_t1(
        self,
        conn: sqlite3.Connection,
        position: sqlite3.Row,
        quantity: int,
        *,
        trading_date: date | None = None,
    ) -> None:
        settings = self._settings(conn)
        if not settings["enforce_t1"]:
            return
        available = self._sellable_quantity(
            conn, position, trading_date or date.today()
        )
        if int(quantity) > available:
            raise PaperTradingError(
                f"T+1限制：当前可卖{available}股，当日买入的数量不能卖出"
            )

    def _sellable_quantity(
        self,
        conn: sqlite3.Connection,
        position: sqlite3.Row,
        trading_date: date,
    ) -> int:
        quantity = int(position["quantity"])
        if not bool(self._settings(conn)["enforce_t1"]):
            return quantity
        bought_today = 0
        for trade in conn.execute(
            "SELECT quantity,traded_at FROM trades "
            "WHERE symbol=? AND side='BUY'",
            (str(position["symbol"]),),
        ):
            traded = _coerce_datetime(trade["traded_at"])
            if traded is not None and traded.date() == trading_date:
                bought_today += int(trade["quantity"])
        opened = _coerce_datetime(position["opened_at"])
        if bought_today == 0 and opened is not None and opened.date() == trading_date:
            # Compatibility for positions created before trade-lot records were
            # introduced: a same-day opening is conservatively fully locked.
            bought_today = quantity
        return max(0, quantity - bought_today)

    def _cancel_t1_invalid_pending_sells(
        self, conn: sqlite3.Connection, trading_date: date
    ) -> None:
        if not bool(self._settings(conn)["enforce_t1"]):
            return
        now = _now()
        positions = {
            str(row["symbol"]): row
            for row in conn.execute("SELECT * FROM positions")
        }
        for symbol, position in positions.items():
            sellable = self._sellable_quantity(conn, position, trading_date)
            reserved = 0
            for order in conn.execute(
                "SELECT * FROM orders WHERE symbol=? AND side='SELL' "
                "AND status IN ('NEW','PENDING') ORDER BY id",
                (symbol,),
            ):
                quantity = int(order["quantity"])
                if reserved + quantity <= sellable:
                    reserved += quantity
                    continue
                conn.execute(
                    "UPDATE orders SET status='CANCELLED',cancelled_at=?,updated_at=?,"
                    "message=? WHERE id=?",
                    (
                        now,
                        now,
                        f"T+1校验撤单：当日可卖{max(0, sellable-reserved)}股",
                        int(order["id"]),
                    ),
                )
                self._event(
                    conn,
                    "WARNING",
                    "ORDER",
                    f"{symbol} 卖出委托 #{int(order['id'])} 因T+1可卖数量不足已撤销",
                )

    def _position_dict(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        item = dict(row)
        market_value = float(row["last_price"]) * int(row["quantity"])
        cost_value = float(row["avg_cost"]) * int(row["quantity"])
        pnl = market_value - cost_value
        sellable = self._sellable_quantity(conn, row, date.today())
        pending_sell = int(
            conn.execute(
                "SELECT COALESCE(SUM(quantity),0) FROM orders "
                "WHERE symbol=? AND side='SELL' AND status IN ('NEW','PENDING')",
                (str(row["symbol"]),),
            ).fetchone()[0]
        )
        locked_quantity = max(0, int(row["quantity"]) - sellable)
        item.update(
            market_value=market_value,
            cost_value=cost_value,
            unrealized_pnl=pnl,
            pnl_pct=(pnl / cost_value * 100) if cost_value else 0.0,
            sellable_quantity=sellable,
            available_sell_quantity=max(0, sellable - pending_sell),
            pending_sell_quantity=pending_sell,
            t1_locked_quantity=locked_quantity,
            t1_locked=bool(self._settings(conn)["enforce_t1"]) and locked_quantity > 0,
        )
        return item

    def _account_summary(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM account WHERE id=1").fetchone()
        positions = conn.execute("SELECT * FROM positions").fetchall()
        market_value = sum(float(item["last_price"]) * int(item["quantity"]) for item in positions)
        cost_value = sum(float(item["avg_cost"]) * int(item["quantity"]) for item in positions)
        unrealized = market_value - cost_value
        equity = float(row["cash"]) + market_value
        initial = float(row["initial_cash"])
        pending = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status IN ('NEW','PENDING')"
        ).fetchone()[0]
        return {
            **dict(row),
            "auto_enabled": bool(row["auto_enabled"]),
            "market_value": market_value,
            "equity": equity,
            "unrealized_pnl": unrealized,
            "total_pnl": equity - initial,
            "return_pct": (equity / initial - 1) * 100 if initial else 0.0,
            "position_count": len(positions),
            "pending_order_count": int(pending),
        }

    def _performance_stats(
        self, conn: sqlite3.Connection, account: dict[str, Any], curve: list[dict[str, Any]]
    ) -> dict[str, Any]:
        sells = conn.execute("SELECT realized_pnl FROM trades WHERE side='SELL'").fetchall()
        values = [float(row["realized_pnl"]) for row in sells]
        wins = [value for value in values if value > 0]
        losses = [value for value in values if value < 0]
        peak = 0.0
        max_dd = 0.0
        for point in curve:
            equity = float(point["equity"])
            peak = max(peak, equity)
            if peak:
                max_dd = max(max_dd, (peak - equity) / peak * 100)
        profit_factor = sum(wins) / abs(sum(losses)) if losses else (None if not wins else 999.0)
        return {
            "closed_trades": len(values),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": len(wins) / len(values) * 100 if values else 0.0,
            "profit_factor": profit_factor,
            "max_drawdown_pct": max_dd,
            "average_win": sum(wins) / len(wins) if wins else 0.0,
            "average_loss": sum(losses) / len(losses) if losses else 0.0,
            "cash_ratio": float(account["cash"]) / float(account["equity"]) * 100
            if account["equity"]
            else 0.0,
        }

    def _settings(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
        result = dict(row)
        result["enforce_t1"] = bool(row["enforce_t1"])
        result["strict_switch_protection"] = bool(
            row["strict_switch_protection"]
        )
        result["chinext_enabled"] = bool(row["chinext_enabled"])
        result["star_market_enabled"] = bool(row["star_market_enabled"])
        return result

    def _board_permission_allowed(
        self, conn: sqlite3.Connection, symbol: str
    ) -> bool:
        settings = self._settings(conn)
        if is_chinext_symbol(symbol):
            return bool(settings["chinext_enabled"])
        if is_star_market_symbol(symbol):
            return bool(settings["star_market_enabled"])
        return True

    def _check_board_permission(
        self, conn: sqlite3.Connection, symbol: str
    ) -> None:
        settings = self._settings(conn)
        if is_chinext_symbol(symbol) and not settings["chinext_enabled"]:
            raise PaperTradingError("创业板交易权限未开启，不能买入300/301开头股票")
        if is_star_market_symbol(symbol) and not settings["star_market_enabled"]:
            raise PaperTradingError("科创板交易权限未开启，不能买入688/689开头股票")

    def _record_equity(
        self, conn: sqlite3.Connection, *, recorded_at: str | None = None
    ) -> None:
        account = self._account_summary(conn)
        conn.execute(
            """
            INSERT INTO equity_snapshots(
                recorded_at,cash,market_value,equity,realized_pnl,unrealized_pnl
            ) VALUES(?,?,?,?,?,?)
            """,
            (
                recorded_at or _now(),
                account["cash"],
                account["market_value"],
                account["equity"],
                account["realized_pnl"],
                account["unrealized_pnl"],
            ),
        )

    def _event(
        self, conn: sqlite3.Connection, level: str, category: str, message: str
    ) -> None:
        conn.execute(
            "INSERT INTO events(level,category,message,created_at) VALUES(?,?,?,?)",
            (level, category, message, _now()),
        )


def _validate_settings(values: dict[str, Any]) -> None:
    if not 0 < float(values["risk_per_trade_pct"]) <= 0.1:
        raise PaperTradingError("单笔风险比例必须在0~10%")
    if not 0 < float(values["max_position_pct"]) <= 1:
        raise PaperTradingError("单票仓位上限必须在0~100%")
    if not 1 <= int(values["max_positions"]) <= 100:
        raise PaperTradingError("最大持仓数必须在1~100")
    for key in ("commission_rate", "min_commission", "stamp_duty_rate", "slippage_bps"):
        if float(values[key]) < 0:
            raise PaperTradingError(f"{key} 不能为负数")
    if not 0 <= float(values["tp1_exit_pct"]) < 1:
        raise PaperTradingError("TP1退出比例必须在0（含）和1之间")
    if float(values["breakeven_trigger_r"]) <= 0:
        raise PaperTradingError("移动保本触发R必须大于0")
    if not 0 <= float(values["hard_stop_loss_pct"]) < 100:
        raise PaperTradingError("最大亏损红线必须在0（含）到100（不含）之间")


    if float(values["hard_stop_atr_multiple"]) < 0:
        raise PaperTradingError("ATR硬止损倍数不能为负数")


def _partial_quantity(
    quantity: int, fraction: float = 0.5, *, symbol: str = ""
) -> int:
    if fraction <= 0:
        return 0
    if quantity <= 100 or fraction >= 1:
        return quantity
    if is_star_market_symbol(symbol):
        if quantity < 200:
            return quantity
        return min(quantity, max(200, int(quantity * fraction)))
    return max(100, int((quantity * fraction) // 100 * 100))


def _strategy_tp1_exit_pct(strategy: str, configured: float) -> float:
    if strategy == "range_rotation_sentiment":
        return 0.8
    if strategy == "leader_breakout_sentiment":
        return 0.3
    return configured


def _strategy_breakeven_trigger_r(strategy: str, configured: float) -> float:
    if strategy == "trend_pullback":
        # 2018-2026 strict-router replay: the stable 1.110R-1.135R plateau
        # outperformed the frozen 1.5R baseline.  Use the readable midpoint.
        return 1.12
    if strategy == "range_rotation_sentiment":
        return 1.0
    if strategy == "leader_breakout_sentiment":
        return 1.2
    return configured


def _active_trend_profit_trail_stop(
    position: sqlite3.Row, trading_date: date
) -> float:
    """Return only a stop frozen by an earlier closed trading day."""

    if str(position["strategy"] or "") != "trend_pullback":
        return 0.0
    if not int(position["trend_trail_active"] or 0):
        return 0.0
    as_of = _parse_date(position["trend_trail_as_of"])
    if as_of is None or as_of >= trading_date:
        return 0.0
    return max(0.0, float(position["trend_trail_stop"] or 0))


def _trend_signal_overheated(strategy: str, return_5d_pct: float) -> bool:
    return strategy == "trend_pullback" and float(return_5d_pct) >= 24.0


def _trend_max_chase_pct(strategy: str, return_5d_pct: float) -> float | None:
    if strategy != "trend_pullback":
        return None
    return 2.0 if float(return_5d_pct) >= 20.0 else 3.0


def _auto_buy_exceeds_chase_limit(
    order: sqlite3.Row, reference_price: float
) -> bool:
    if (
        str(order["source"] or "") != "AUTO_SIGNAL"
        or str(order["side"] or "").upper() != "BUY"
        or str(order["strategy"] or "") != "trend_pullback"
    ):
        return False
    limit_pct = float(order["max_chase_pct"] or 0)
    trigger = float(order["trigger_price"] or order["requested_price"] or 0)
    return (
        limit_pct > 0
        and trigger > 0
        and float(reference_price) > trigger * (1.0 + limit_pct / 100.0) + 1e-9
    )


def _chase_cancel_message(order: sqlite3.Row, reference_price: float) -> str:
    trigger = float(order["trigger_price"] or order["requested_price"] or 0)
    limit_pct = float(order["max_chase_pct"] or 0)
    actual_pct = (
        (float(reference_price) / trigger - 1.0) * 100.0 if trigger > 0 else 0.0
    )
    return (
        f"价格较计划触发价高{actual_pct:.2f}%，超过{limit_pct:g}%追价上限，"
        "本次自动信号已放弃"
    )


def _leader_breakout_time_stop_due(position: sqlite3.Row) -> bool:
    if str(position["strategy"] or "") != "leader_breakout_sentiment":
        return False
    if int(position["sellable_bars"] or 0) < 3:
        return False
    entry = float(position["avg_cost"])
    initial_stop = float(position["initial_stop"] or 0)
    risk = entry - initial_stop
    highest = float(position["highest_price"] or entry)
    return risk > 0 and highest < entry + 0.5 * risk


def _ensure_column(
    conn: sqlite3.Connection, table: str, column: str, declaration: str
) -> bool:
    columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        return True
    return False


def _buy_order_triggered(order_type: str, trigger: float, bar: Bar) -> bool:
    if order_type == "MARKET":
        return True
    if order_type in {"LIMIT", "CONDITION_DOWN"}:
        return bar.low <= trigger
    return bar.high >= trigger


def _buy_order_triggered_at_price(
    order_type: str, trigger: float, current_price: float
) -> bool:
    if order_type == "MARKET":
        return True
    if order_type == "LIMIT":
        return current_price <= trigger
    if order_type == "CONDITION_DOWN":
        return current_price <= trigger
    return current_price >= trigger


def _sell_order_triggered_at_price(
    order_type: str, trigger: float, current_price: float
) -> bool:
    if order_type == "MARKET":
        return True
    if order_type == "LIMIT":
        return current_price >= trigger
    if order_type == "CONDITION_UP":
        return current_price >= trigger
    return current_price <= trigger


def _condition_text(side: str, order_type: str, trigger: float) -> str:
    if order_type == "LIMIT":
        return f"普通限价{('买入' if side == 'BUY' else '卖出')} {trigger:.3f}"
    direction = "涨到或高于" if order_type == "CONDITION_UP" else "跌到或低于"
    return f"价格{direction}{trigger:.3f}"


def _buy_order_reference(order_type: str, trigger: float, open_price: float) -> float:
    if order_type == "MARKET":
        return open_price
    if order_type == "LIMIT":
        return min(trigger, open_price)
    return max(trigger, open_price)


def _round_price(value: float) -> float:
    return round(float(value) + 1e-9, 3)


def _coerce_datetime(value: datetime | str | None) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _session_chart_curve(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return minute-final equity points from continuous A-share sessions."""

    by_minute: dict[str, dict[str, Any]] = {}
    for point in points:
        timestamp = _coerce_datetime(point.get("recorded_at"))
        if timestamp is None or not order_matching_session_open(timestamp):
            continue
        minute_key = timestamp.isoformat(timespec="minutes")
        by_minute[minute_key] = point
    return list(by_minute.values())


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None
