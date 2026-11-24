from __future__ import annotations

import json
from datetime import datetime, timedelta

from pa_rule_engine.config import MarketRegimeSettings, PaperTradingSettings, config_from_dict
from pa_rule_engine.market_regime import (
    A500SlowRegime,
    NORMAL,
    SYSTEMIC_BEAR,
    TRANSITION,
    order_policy,
)
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker


def _bars(closes: list[float]) -> list[Bar]:
    start = datetime(2020, 1, 1)
    return [
        Bar(
            time=start + timedelta(days=index),
            open=value,
            high=value + 0.5,
            low=value - 0.5,
            close=value,
            volume=1_000,
            amount=1_000_000,
        )
        for index, value in enumerate(closes)
    ]


def test_slow_bear_state_machine_enters_transition_then_normal():
    settings = MarketRegimeSettings(enabled=True)
    closes = [100.0] * 300
    closes += [100.0 - index for index in range(1, 31)]
    closes += [120.0] * 45
    regime = A500SlowRegime(_bars(closes), settings)
    states = [point.state for point in regime.points]
    assert SYSTEMIC_BEAR in states
    bear_index = states.index(SYSTEMIC_BEAR)
    transition_index = states.index(TRANSITION, bear_index + 1)
    normal_index = states.index(NORMAL, transition_index + 1)
    assert bear_index < transition_index < normal_index
    assert regime.effective_state(regime.points[bear_index].date + timedelta(days=1))["state"] == SYSTEMIC_BEAR


def test_fragile_recovery_can_reenter_bear_before_long_ma_turns_down():
    settings = MarketRegimeSettings(
        enabled=True,
        entry_ma_period=3,
        long_ma_period=8,
        long_ma_slope_lookback=2,
        drawdown_lookback=8,
        bear_drawdown_pct=5,
        bear_confirmation_window=3,
        bear_confirmation_days=1,
        transition_above_ma_days=2,
        normal_ma_period=5,
        normal_ma_slope_lookback=2,
        short_ma_slope_lookback=2,
        fragile_recovery_window_days=6,
    )
    closes = [100.0] * 15
    closes += [99, 97, 95, 93, 91, 89]
    closes += [92, 95, 98, 101, 104, 107, 110, 112]
    closes += [108, 104, 100, 96, 92, 88]
    regime = A500SlowRegime(_bars(closes), settings)
    changes = [
        point
        for index, point in enumerate(regime.points)
        if index and point.state != regime.points[index - 1].state
    ]
    transition_index = next(
        index for index, point in enumerate(changes) if point.state == TRANSITION
    )
    early_transition = changes[transition_index]
    assert early_transition.transition_exit_ready is False
    assert early_transition.ma120_slope_pct < 0
    normal_index = next(
        index
        for index, point in enumerate(changes[transition_index + 1 :], transition_index + 1)
        if point.state == NORMAL
    )
    relapse = next(
        point for point in changes[normal_index + 1 :] if point.state == SYSTEMIC_BEAR
    )
    assert relapse.fragile_recovery_active is True
    assert relapse.fragile_bear_condition is True
    assert relapse.ma120_slope_pct > 0


def test_transition_and_bear_order_policy():
    settings = MarketRegimeSettings(enabled=True)
    assert order_policy(TRANSITION, "trend_pullback", 90, 109, settings)[0] is False
    allowed = order_policy(TRANSITION, "trend_pullback", 90, 110, settings)
    assert allowed[:2] == (True, 0.5)
    assert order_policy(TRANSITION, "leader_breakout_sentiment", 99, 114, settings)[0] is False
    assert order_policy(TRANSITION, "range_rotation_sentiment", 90, 110, settings)[:2] == (True, 0.25)
    assert order_policy(SYSTEMIC_BEAR, "trend_pullback", 100, 114, settings)[0] is False


def test_market_regime_config_is_parsed_and_validated():
    config = config_from_dict(
        {
            "market_regime": {
                "enabled": True,
                "bear_drawdown_pct": 12,
                "bear_stop_atr_multiple": 2,
                "short_ma_slope_lookback": 5,
                "fragile_recovery_window_days": 60,
            }
        }
    )
    assert config.market_regime.enabled is True
    assert config.market_regime.bear_drawdown_pct == 12
    assert config.market_regime.bear_stop_atr_multiple == 2
    assert config.market_regime.short_ma_slope_lookback == 5
    assert config.market_regime.fragile_recovery_window_days == 60


def test_paper_broker_exits_prior_close_profit_at_next_open(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "bear-profit.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    broker.submit_manual_order(
        symbol="600000", name="测试", side="BUY", quantity=100, price=10
    )
    broker.process_bar(
        "600000", Bar(datetime(2026, 8, 10), 10, 11.2, 9.8, 11, 1_000)
    )
    result = broker.apply_market_regime_before_bar(
        "600000",
        Bar(datetime(2026, 8, 11), 10.8, 11, 10.5, 10.7, 1_000),
        {"state": SYSTEMIC_BEAR},
        atr14=1.0,
        settings=MarketRegimeSettings(enabled=True),
    )
    assert result["status"] == "profitable_position_exited"
    state = broker.dashboard_state()
    assert state["positions"] == []
    assert state["trades"][0]["price"] == 10.8


def test_paper_broker_tightens_losing_position_stop(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "bear-stop.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    broker.submit_manual_order(
        symbol="600000",
        name="测试",
        side="BUY",
        quantity=100,
        price=10,
        stop_loss=5,
    )
    broker.process_bar(
        "600000", Bar(datetime(2026, 8, 10), 10, 10.1, 8.5, 9, 1_000)
    )
    result = broker.apply_market_regime_before_bar(
        "600000",
        Bar(datetime(2026, 8, 11), 8.8, 9, 8.2, 8.5, 1_000),
        {"state": SYSTEMIC_BEAR},
        atr14=1.0,
        settings=MarketRegimeSettings(enabled=True),
    )
    assert result["status"] == "stop_tightened"
    assert broker.dashboard_state()["positions"][0]["stop_loss"] == 7.0


def test_paper_signal_quantity_scale_rounds_to_board_lot(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "scaled-order.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            risk_per_trade_pct=0.01,
            max_position_pct=0.15,
        )
    )
    opportunity = {
        "analysis": {
            "symbol": "600000",
            "name": "测试",
            "bar_time": "2026-08-10T00:00:00",
            "primary": {
                "strategy": "trend_pullback",
                "score": 90,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 12.0,
                    "target2": 14.0,
                },
            },
        }
    }
    order = broker.submit_signal(opportunity, quantity_scale=0.5)
    assert order is not None
    assert order["quantity"] == 500


def test_broker_rechecks_persisted_auto_entry_gate_before_fill(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "broker-entry-gate.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    opportunity = {
        "analysis": {
            "symbol": "600000",
            "name": "测试",
            "bar_time": "2026-08-10T15:00:00",
            "features": {"atr14": 0.4},
            "primary": {
                "strategy": "trend_pullback",
                "score": 90,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 12.0,
                    "target2": 14.0,
                },
            },
        }
    }
    order = broker.submit_signal(opportunity)
    assert order is not None
    # Simulate a gate refresh racing with an already-created pending order.  The
    # fill layer must still refuse it even if the cancellation layer is bypassed.
    broker.set_metadata(
        "auto_entry_gate:trend_pullback",
        json.dumps(
            {
                "strategy": "trend_pullback",
                "blocked": True,
                "reason": "测试：禁止趋势策略自动新仓",
                "evaluated_at": "2026-08-11T09:20:00",
            },
            ensure_ascii=False,
        ),
    )

    broker.process_bar(
        "600000",
        Bar(datetime(2026, 8, 11, 15), 10.0, 10.5, 9.8, 10.2, 1_000),
    )

    state = broker.dashboard_state()
    assert state["positions"] == []
    rejected = next(item for item in state["orders"] if item["id"] == order["id"])
    assert rejected["status"] == "REJECTED"
    assert "禁止趋势策略自动新仓" in rejected["message"]


def test_ma20_entry_gate_does_not_cancel_other_strategy_auto_orders(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "ma20-strategy-scope.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    range_order = broker.submit_signal(
        {
            "analysis": {
                "symbol": "600001",
                "name": "横盘测试",
                "bar_time": "2026-08-10T15:00:00",
                "features": {"atr14": 0.4},
                "primary": {
                    "strategy": "range_rotation_sentiment",
                    "score": 90,
                    "plan": {
                        "order_type": "limit",
                        "direction": "long",
                        "entry": 10.0,
                        "stop": 9.0,
                        "target1": 11.0,
                        "target2": 12.0,
                    },
                },
            }
        }
    )
    assert range_order is not None

    result = broker.apply_market_regime_before_bar(
        "600001",
        Bar(datetime(2026, 8, 11, 15), 10.0, 10.2, 9.8, 10.1, 1_000),
        {"state": NORMAL, "entry_ma_blocked": True},
        atr14=0.4,
        settings=MarketRegimeSettings(enabled=True, entry_ma_filter_enabled=True),
    )

    assert result.get("cancelled_orders", 0) == 0
    current = next(
        item
        for item in broker.dashboard_state()["orders"]
        if item["id"] == range_order["id"]
    )
    assert current["status"] == "PENDING"
