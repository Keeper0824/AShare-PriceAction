from __future__ import annotations

import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from pa_rule_engine.config import PaperTradingSettings, config_from_dict
from pa_rule_engine.dashboard import DashboardApplication
from pa_rule_engine.data import FetchResult
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker


def _settings(tmp_path) -> PaperTradingSettings:
    return PaperTradingSettings(
        initial_cash=100_000,
        database_path=str(tmp_path / "paper-ma.db"),
        commission_rate=0,
        min_commission=0,
        stamp_duty_rate=0,
        slippage_bps=0,
        enforce_t1=True,
        tp1_exit_pct=0.5,
    )


def _prepare_tp1_position(broker: PaperBroker) -> None:
    opportunity = {
        "analysis": {
            "symbol": "600000",
            "name": "测试股票",
            "bar_time": "2026-01-01T15:00:00",
            "primary": {
                "strategy": "trend_pullback",
                "score": 88,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 11.0,
                    "target2": 12.0,
                },
            },
        }
    }
    broker.submit_signal(opportunity)
    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 2, 15), 9.8, 10.5, 9.5, 10.2, 1000)
    )
    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 3, 15), 10.4, 11.2, 10.2, 11.0, 1000)
    )
    position = broker.dashboard_state()["positions"][0]
    assert position["quantity"] == 500
    assert position["target1_hit"] == 1


def test_projected_ma5_sells_remaining_tp1_position_once(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    _prepare_tp1_position(broker)
    checkpoint = Bar(datetime(2026, 1, 5, 14, 45), 10.6, 10.7, 10.4, 10.5, 1000)

    result = broker.process_projected_ma_checkpoint(
        "600000", checkpoint, [checkpoint], [14.0, 14.0, 14.0, 14.0], period=5
    )
    repeated = broker.process_projected_ma_checkpoint(
        "600000", checkpoint, [checkpoint], [14.0, 14.0, 14.0, 14.0], period=5
    )

    assert result["status"] == "sold"
    assert result["projected_ma"] == pytest.approx(13.3)
    assert repeated == result
    state = broker.dashboard_state()
    assert state["positions"] == []
    assert sum(trade["side"] == "SELL" for trade in state["trades"]) == 2
    assert "MA5" in state["trades"][0]["reason"]


def test_projected_ma5_holds_when_checkpoint_recovers(tmp_path):
    broker = PaperBroker(_settings(tmp_path))
    _prepare_tp1_position(broker)
    checkpoint = Bar(datetime(2026, 1, 5, 14, 45), 10.4, 10.7, 10.3, 10.5, 1000)

    result = broker.process_projected_ma_checkpoint(
        "600000", checkpoint, [checkpoint], [10.0, 10.0, 10.0, 10.0], period=5
    )

    assert result["status"] == "held"
    assert broker.dashboard_state()["positions"][0]["quantity"] == 500


def test_dashboard_checkpoint_fetches_exact_bar_and_keeps_tp2(tmp_path):
    config = config_from_dict(
        {
            "paper_trading": {
                **_settings(tmp_path).__dict__,
                "ma_trailing_enabled": True,
                "ma_trailing_period": 5,
                "ma_trailing_checkpoint": "14:45",
                "ma_trailing_activation": "tp1",
                "ma_trailing_replace_tp2": False,
            }
        }
    )
    broker = PaperBroker(config.paper_trading)
    _prepare_tp1_position(broker)
    minute_bars = (
        Bar(datetime(2026, 1, 5, 14, 30), 10.7, 10.8, 10.5, 10.6),
        Bar(datetime(2026, 1, 5, 14, 45), 10.6, 10.7, 10.4, 10.5, closed=False),
    )
    daily_bars = tuple(
        Bar(datetime(2026, 1, day, 15), 14, 14.2, 13.8, 14)
        for day in (1, 2, 3, 4)
    )

    class FakeProvider:
        def fetch(self, symbol, timeframe, **_kwargs):
            bars = minute_bars if timeframe == "15m" else daily_bars
            return FetchResult(symbol, symbol, timeframe, bars, "fixture")

    app = DashboardApplication.__new__(DashboardApplication)
    app.config = config
    app.broker = broker
    app.analysis_service = SimpleNamespace(provider=FakeProvider())
    app._status_lock = threading.RLock()
    app._scan_status = {}

    results = app._maybe_process_ma_trailing(datetime(2026, 1, 5, 14, 46))

    assert results[0]["status"] == "sold"
    assert config.paper_trading.ma_trailing_replace_tp2 is False

