from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from pa_rule_engine.config import PaperTradingSettings
from pa_rule_engine.data import FetchResult
from pa_rule_engine.market import RankedOpportunity, _rank_confirmed
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker
from pa_rule_engine.price_action_priority import price_action_priority


def _trend_bars(*, clean: bool) -> tuple[Bar, ...]:
    start = datetime(2025, 9, 1, 15)
    bars: list[Bar] = []
    for index in range(80):
        base = 10.0 + index * 0.08
        noise = 0.0 if clean else (0.42 if index % 2 else -0.42)
        close = base + noise
        open_ = close - (0.10 if clean else (-0.18 if index % 2 else 0.18))
        bars.append(
            Bar(
                time=start + timedelta(days=index),
                open=open_,
                high=max(open_, close) + 0.14,
                low=min(open_, close) - 0.14,
                close=close,
                volume=100.0 + index,
            )
        )
    return tuple(bars)


def _rank_item(symbol: str, score: int) -> RankedOpportunity:
    snapshot = SimpleNamespace(
        symbol=symbol,
        amount=100_000_000.0,
        pct_change=1.0,
    )
    primary = SimpleNamespace(score=score, plan=SimpleNamespace(reward_r1=2.0))
    return RankedOpportunity(snapshot, SimpleNamespace(primary=primary))


def test_price_action_only_reorders_eligible_trend_and_fast_candidates():
    clean = _trend_bars(clean=True)
    choppy = _trend_bars(clean=False)
    assert price_action_priority(clean).score > price_action_priority(choppy).score

    items = [_rank_item("600001", 80), _rank_item("600002", 100)]
    histories = {
        "600001": FetchResult("600001", "clean", "1d", clean, "test"),
        "600002": FetchResult("600002", "choppy", "1d", choppy, "test"),
    }
    ranked = _rank_confirmed(
        items, histories, priority_strategy="trend_pullback"
    )
    assert ranked[0].snapshot.symbol == "600001"
    assert ranked[0].price_action is not None

    unchanged = _rank_confirmed(
        items, histories, priority_strategy="small_cap_reversal"
    )
    assert unchanged[0].snapshot.symbol == "600002"
    assert unchanged[0].price_action is None


def _trend_opportunity() -> dict:
    return {
        "analysis": {
            "symbol": "600000",
            "name": "趋势保护测试",
            "bar_time": "2026-01-01T15:00:00",
            "features": {"atr14": 0.5, "return_5d_pct": 3.0},
            "primary": {
                "strategy": "trend_pullback",
                "score": 110,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 8.0,
                    "target1": 100.0,
                    "target2": 200.0,
                },
            },
        }
    }


def test_trend_profit_trail_is_frozen_for_t_plus_one_and_survives_restart(tmp_path):
    database = tmp_path / "trend-profit-trail.db"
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
    assert broker.submit_signal(_trend_opportunity()) is not None
    broker.process_realtime_quote(
        "600000", 10.0, quoted_at=datetime(2026, 1, 2, 10)
    )

    # The buy day's high may have happened before the fill and must be ignored.
    broker.refresh_trend_profit_trails(
        {
            "600000": (
                Bar(datetime(2026, 1, 2, 15), 10, 20, 9.8, 12, 100),
            )
        }
    )
    position = broker.dashboard_state()["positions"][0]
    assert position["trend_trail_active"] == 0

    history = (
        Bar(datetime(2026, 1, 2, 15), 10, 20, 9.8, 12, 100),
        Bar(datetime(2026, 1, 3, 15), 12, 12.4, 11.8, 12.2, 100),
        Bar(datetime(2026, 1, 4, 15), 12.2, 12.5, 12.0, 12.4, 100),
    )
    changed = broker.refresh_trend_profit_trails({"600000": history})
    assert len(changed) == 1
    order = changed[0]
    assert order["source"] == "TREND_PROFIT_TRAIL"
    assert order["signal_bar_time"].startswith("2026-01-04")
    assert order["trigger_price"] == pytest.approx(10.625)

    # T's close generated the stop, so a quote stamped T cannot execute it.
    assert broker.process_realtime_quote(
        "600000", 10.60, quoted_at=datetime(2026, 1, 4, 14)
    ) == []
    assert len(broker.dashboard_state()["positions"]) == 1

    # A morning scan still sees the same T close and must not reset the date.
    assert broker.refresh_trend_profit_trails({"600000": history}) == []
    pending = next(
        item
        for item in broker.dashboard_state()["orders"]
        if item["source"] == "TREND_PROFIT_TRAIL" and item["status"] == "PENDING"
    )
    assert pending["signal_bar_time"].startswith("2026-01-04")

    restarted = PaperBroker(settings)
    messages = restarted.process_realtime_quote(
        "600000", 10.60, quoted_at=datetime(2026, 1, 5, 9, 31)
    )
    assert messages == ["600000 趋势盈利回撤保护已执行"]
    state = restarted.dashboard_state()
    assert state["positions"] == []
    sell = next(item for item in state["trades"] if item["side"] == "SELL")
    assert "趋势盈利回撤超过15%" in sell["reason"]
