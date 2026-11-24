from __future__ import annotations

from datetime import datetime, timedelta

from pa_rule_engine.config import PaperTradingSettings
from pa_rule_engine.exit_overlays import small_cap_volume_stagnation_signal
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker


def _history(*, latest_volume: float = 150.0) -> tuple[Bar, ...]:
    start = datetime(2025, 12, 16, 15, 0)
    bars = [
        Bar(
            time=start + timedelta(days=index),
            open=11.0,
            high=11.1,
            low=10.9,
            close=11.0,
            volume=100.0,
        )
        for index in range(20)
    ]
    bars.append(
        Bar(
            time=datetime(2026, 1, 5, 15, 0),
            open=11.0,
            high=11.22,
            low=10.90,
            close=11.05,
            volume=latest_volume,
        )
    )
    return tuple(bars)


def _small_opportunity(*, bar_time: str, entry: float = 10.0) -> dict:
    return {
        "analysis": {
            "symbol": "600000",
            "name": "小市值测试",
            "bar_time": bar_time,
            "primary": {
                "strategy": "small_cap_reversal",
                "score": 90,
                "plan": {
                    "order_type": "limit",
                    "direction": "long",
                    "entry": entry,
                    "stop": 0.01,
                    "target1": 100.0,
                    "target2": 200.0,
                },
            },
        }
    }


def test_small_cap_volume_stagnation_signal_uses_prior_20_closed_bars():
    signal = small_cap_volume_stagnation_signal(_history(), avg_cost=10.0)

    assert signal["available"] is True
    assert signal["triggered"] is True
    assert signal["as_of"] == "2026-01-05"
    assert signal["volume_ratio"] == 1.5
    assert signal["gain_pct"] >= 8.0

    below_volume_threshold = small_cap_volume_stagnation_signal(
        _history(latest_volume=149.0), avg_cost=10.0
    )
    assert below_volume_threshold["triggered"] is False


def test_small_cap_stagnation_exit_waits_for_next_session_and_survives_restart(
    tmp_path,
):
    database = tmp_path / "small-stagnation.db"
    settings = PaperTradingSettings(
        initial_cash=100_000,
        database_path=str(database),
        commission_rate=0,
        min_commission=0,
        stamp_duty_rate=0,
        slippage_bps=0,
        enforce_t1=True,
    )
    broker = PaperBroker(settings)
    broker.set_auto_enabled(True)
    assert broker.submit_signal(
        _small_opportunity(bar_time="2026-01-01T15:00:00")
    ) is not None
    broker.process_realtime_quote(
        "600000", 10.0, quoted_at=datetime(2026, 1, 2, 10, 0)
    )
    assert len(broker.dashboard_state()["positions"]) == 1

    queued = broker.queue_small_cap_volume_stagnation_exits(
        {"600000": _history()}
    )
    assert len(queued) == 1
    assert queued[0]["source"] == "VOLUME_STAGNATION_EXIT"
    assert queued[0]["signal_bar_time"].startswith("2026-01-05")

    # The observed close is T.  Even an in-session quote stamped T must not
    # execute the decision that required T's close.
    assert broker.process_realtime_quote(
        "600000", 11.05, quoted_at=datetime(2026, 1, 5, 14, 0)
    ) == []
    assert len(broker.dashboard_state()["positions"]) == 1

    restarted = PaperBroker(settings)
    messages = restarted.process_realtime_quote(
        "600000", 11.10, quoted_at=datetime(2026, 1, 6, 9, 31)
    )
    assert messages == ["600000 前日放量滞涨止盈已执行"]
    state = restarted.dashboard_state()
    assert state["positions"] == []
    trade = next(item for item in state["trades"] if item["side"] == "SELL")
    assert trade["reason"] == "前日放量滞涨止盈"

    # A scan later on the execution day still carries the prior close and may
    # not immediately buy the just-sold symbol back.
    assert restarted.submit_signal(
        _small_opportunity(bar_time="2026-01-05T15:00:00")
    ) is None
    # Once a new daily close exists, the normal weekly selector may consider it
    # again; the protection is intentionally one execution session, not a ban.
    assert restarted.submit_signal(
        _small_opportunity(bar_time="2026-01-06T15:00:00")
    ) is not None
