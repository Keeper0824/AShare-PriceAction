from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from pa_rule_engine.config import MarketRegimeSettings, PaperTradingSettings, load_config
from pa_rule_engine.market import _is_executable
from pa_rule_engine.market_regime import A500SlowRegime
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import (
    PaperBroker,
    _strategy_breakeven_trigger_r,
    _trend_max_chase_pct,
    _trend_signal_overheated,
)
from pa_rule_engine.universe import EquitySnapshot


def _opportunity(*, atr14: float = 0.5, return_5d_pct: float = 0.0) -> dict:
    return {
        "analysis": {
            "symbol": "600000",
            "name": "测试股票",
            "bar_time": "2026-01-01T15:00:00",
            "features": {"atr14": atr14, "return_5d_pct": return_5d_pct},
            "primary": {
                "strategy": "trend_pullback",
                "score": 88,
                "raw_score": 105,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 7.0,
                    "target1": 12.0,
                    "target2": 14.0,
                },
            },
        }
    }


def _settings(tmp_path) -> PaperTradingSettings:
    return PaperTradingSettings(
        initial_cash=100_000,
        database_path=str(tmp_path / "strict-router.db"),
        commission_rate=0,
        min_commission=0,
        stamp_duty_rate=0,
        slippage_bps=0,
        enforce_t1=False,
        tp1_exit_pct=0,
        hard_stop_atr_multiple=3,
        ma_trailing_enabled=True,
        ma_trailing_replace_tp2=True,
    )


def test_checked_in_config_activates_strict_router_profile():
    config = load_config("config.example.json")
    assert config.profile == "strict_single_cash_gate_405"
    assert config.confirmation_timeframe is None
    assert config.market_scan.min_raw_trade_score == 103
    assert config.market_regime.entry_ma_filter_enabled is True
    assert config.market_regime.fragile_recovery_window_days == 60
    assert config.market_regime.transition_trend_min_raw_score == 110
    assert config.market_regime.transition_trend_position_scale == 0.5
    assert config.market_regime.transition_range_position_scale == 0
    assert config.market_regime.public_bull_confirmation_days == 3
    assert config.market_regime.sideways_trend_min_raw_score == 108
    assert config.paper_trading.tp1_exit_pct == 0
    assert config.paper_trading.hard_stop_atr_multiple == 3
    assert config.paper_trading.ma_trailing_replace_tp2 is True
    assert config.paper_trading.strategy_profile == "strict_single_cash_gate_405"
    assert config.paper_trading.max_positions == 18
    assert config.rules.use_volume_factor is True
    assert config.rules.dynamic_targets_by_quality is True
    assert config.rules.strategies == ("trend_pullback",)


def test_trend_uses_optimized_cost_protection_without_changing_other_sleeves():
    assert _strategy_breakeven_trigger_r("trend_pullback", 1.5) == 1.12
    assert _strategy_breakeven_trigger_r("crowding_momentum", 1.5) == 1.5
    assert _strategy_breakeven_trigger_r("small_cap_reversal", 1.5) == 1.5


def test_trend_entry_heat_and_layered_chase_limits():
    assert _trend_signal_overheated("trend_pullback", 23.99) is False
    assert _trend_signal_overheated("trend_pullback", 24.0) is True
    assert _trend_signal_overheated("small_cap_reversal", 99.0) is False
    assert _trend_max_chase_pct("trend_pullback", 19.99) == 3.0
    assert _trend_max_chase_pct("trend_pullback", 20.0) == 2.0
    assert _trend_max_chase_pct("small_cap_reversal", 20.0) is None


def test_overheated_trend_signal_does_not_create_order(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    assert broker.submit_signal(_opportunity(return_5d_pct=24.0)) is None
    assert broker.dashboard_state()["orders"] == []


def test_warm_trend_signal_cancels_when_live_price_exceeds_chase_limit(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    broker.set_auto_enabled(True)
    order = broker.submit_signal(_opportunity(return_5d_pct=20.0))
    assert order is not None
    assert order["max_chase_pct"] == 2.0
    broker.process_realtime_quote(
        "600000", 10.21, quoted_at=datetime(2026, 1, 2, 10, 0)
    )
    state = broker.dashboard_state()
    assert state["positions"] == []
    assert state["orders"][0]["status"] == "CANCELLED"
    assert "2%追价上限" in state["orders"][0]["message"]


def test_normal_trend_signal_can_fill_within_three_percent_chase(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    broker.set_auto_enabled(True)
    order = broker.submit_signal(_opportunity(return_5d_pct=10.0))
    assert order is not None
    assert order["max_chase_pct"] == 3.0
    broker.process_realtime_quote(
        "600000", 10.25, quoted_at=datetime(2026, 1, 2, 10, 0)
    )
    assert broker.dashboard_state()["positions"][0]["symbol"] == "600000"


def test_raw_score_gate_rejects_102_and_accepts_103():
    snapshot = EquitySnapshot("600000", "测试", 10, 1, 1_000, 1_000_000, 1, 1)
    plan = SimpleNamespace(direction="long")
    result = SimpleNamespace(
        opportunity=True,
        primary=SimpleNamespace(plan=plan, raw_score=102),
    )
    assert _is_executable(result, snapshot, True, True, 103) is False
    result.primary.raw_score = 103
    assert _is_executable(result, snapshot, True, True, 103) is True


def test_a500_previous_close_below_ma20_sets_next_day_entry_block():
    start = datetime(2026, 1, 1)
    closes = [100.0] * 20 + [90.0]
    bars = [
        Bar(start + timedelta(days=index), value, value, value, value)
        for index, value in enumerate(closes)
    ]
    settings = MarketRegimeSettings(
        enabled=True,
        entry_ma_filter_enabled=True,
        entry_ma_period=20,
    )
    regime = A500SlowRegime(bars, settings)
    next_day = bars[-1].time.date() + timedelta(days=1)
    state = regime.effective_state(next_day)
    assert state["entry_ma_blocked"] is True
    assert state["close"] < state["entry_ma"]


def test_strict_router_uses_fill_price_atr_stop_and_removes_tp2(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    assert broker.submit_signal(_opportunity()) is not None
    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 2, 15), 10, 10.5, 9.5, 10.2)
    )
    position = broker.dashboard_state()["positions"][0]
    assert position["initial_stop"] == 7.0
    assert position["hard_stop"] == 8.5
    assert position["hard_stop_reason"] == "3ATR硬止损"
    assert position["stop_loss"] == 8.5
    assert position["target2"] is None

    quantity = position["quantity"]
    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 3, 15), 11, 12.2, 10.5, 12)
    )
    after_tp1 = broker.dashboard_state()["positions"][0]
    assert after_tp1["quantity"] == quantity
    assert after_tp1["target1_hit"] == 1
    assert after_tp1["stop_loss"] == after_tp1["avg_cost"]

    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 4, 15), 13, 15, 12.5, 14.5)
    )
    assert broker.dashboard_state()["positions"][0]["quantity"] == quantity


def test_auto_signal_expires_if_prediction_day_does_not_trigger(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    assert broker.submit_signal(_opportunity()) is not None
    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 2, 15), 9.5, 9.9, 9.0, 9.6)
    )
    state = broker.dashboard_state()
    assert state["positions"] == []
    assert state["orders"][0]["status"] == "CANCELLED"
    assert "到期" in state["orders"][0]["message"]


def test_market_scan_checkpoint_expires_stale_auto_signal_only(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    auto_order = broker.submit_signal(_opportunity())
    assert auto_order is not None
    manual_order = broker.submit_manual_order(
        symbol="600001",
        name="手动测试",
        side="BUY",
        quantity=100,
        price=9.0,
        order_type="CONDITION_DOWN",
    )

    # T日收盘生成的自动信号，在同一个收盘日不能被提前清理。
    assert broker.expire_pending_auto_signals(datetime(2026, 1, 1, 15)) == 0
    # T+1收盘仍未成交时到期；手动挂单继续保留。
    assert broker.expire_pending_auto_signals(datetime(2026, 1, 2, 15)) == 1

    orders = {item["id"]: item for item in broker.dashboard_state()["orders"]}
    assert orders[auto_order["id"]]["status"] == "CANCELLED"
    assert "2026-01-02" in orders[auto_order["id"]]["message"]
    assert orders[manual_order["id"]]["status"] == "PENDING"


def test_preopen_rescan_cannot_renew_existing_auto_signal(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    original = broker.submit_signal(_opportunity())
    assert original is not None

    # 次日开盘前仍只能看到T日已收盘K线：不撤旧单，也不能创建一个新ID
    # 来重置有效期。重复扫描只复用原挂单。
    assert broker.expire_pending_auto_signals(datetime(2026, 1, 1, 15)) == 0
    assert broker.submit_signal(_opportunity()) is None
    pending = [
        order
        for order in broker.dashboard_state()["orders"]
        if order["status"] == "PENDING"
    ]
    assert [order["id"] for order in pending] == [original["id"]]
    assert pending[0]["signal_bar_time"] == "2026-01-01T15:00:00"
