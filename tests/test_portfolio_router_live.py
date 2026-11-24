from __future__ import annotations

from datetime import datetime, timedelta

from pa_rule_engine.config import PaperTradingSettings
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker
from pa_rule_engine.portfolio_router import (
    CASH,
    FAST,
    RANGE,
    SMALL_REVERSAL,
    TREND,
    CrossSectionMetrics,
    StrictSingleCashGateRouter,
    new_board_trend_overlay_allowed,
)


def _bars(closes: list[float]) -> list[Bar]:
    start = datetime(2020, 1, 1)
    return [
        Bar(start + timedelta(days=index), close, close, close, close, amount=1e8)
        for index, close in enumerate(closes)
    ]


def _cross() -> CrossSectionMetrics:
    return CrossSectionMetrics(
        available=True,
        sample_size=1000,
        breadth_above_ma20=0.45,
        new_high_fraction=0.10,
        large_new_high_cap_share=0.20,
        top10_amount_share=0.03,
        top300_return_dispersion=0.02,
        dispersion_80th=0.04,
        crowd_raw=False,
        small_edge_pct=-1.0,
    )


def test_route_confirmation_counts_trading_dates_not_repeat_scans() -> None:
    router = StrictSingleCashGateRouter()
    bars = _bars([100.0] * 252)
    normal = {"state": "normal", "entry_ma_blocked": False}

    first = router.evaluate(bars[:250], normal, _cross())
    duplicate = router.evaluate(bars[:250], normal, _cross())
    forced_duplicate = router.evaluate(bars[:250], normal, _cross(), force=True)
    second = router.evaluate(bars[:251], normal, _cross())
    third = router.evaluate(bars[:252], normal, _cross())

    assert first["route"] == CASH
    assert duplicate["pending_days"] == first["pending_days"]
    assert forced_duplicate["pending_days"] == first["pending_days"]
    assert second["route"] == CASH
    assert third["route"] == TREND


def test_legacy_same_date_state_without_baseline_cannot_increment_on_rescan() -> None:
    bars = _bars([100.0] * 250)
    normal = {"state": "normal", "entry_ma_blocked": False}
    first_router = StrictSingleCashGateRouter()
    first = first_router.evaluate(bars, normal, _cross())
    legacy_state = first_router.snapshot()
    legacy_state.pop("evaluation_day_start", None)

    restored = StrictSingleCashGateRouter(legacy_state)
    repeated = restored.evaluate(bars, normal, _cross(), force=True)
    repeated_again = restored.evaluate(bars, normal, _cross(), force=True)

    assert first["pending_days"] == 1
    assert repeated["pending_days"] == 1
    assert repeated_again["pending_days"] == 1


def test_depressed_sideways_cash_gate_forces_cash_after_five_dates() -> None:
    router = StrictSingleCashGateRouter({"current_route": TREND})
    closes = [100.0] * 260 + [97.0] * 5
    bars = _bars(closes)
    normal = {"state": "normal", "entry_ma_blocked": False}

    results = [
        router.evaluate(bars[: 261 + index], normal, _cross())
        for index in range(5)
    ]

    assert all(item["route"] == TREND for item in results[:4])
    assert results[4]["route"] == CASH
    assert "弱势横盘现金" in results[4]["reason"]


def test_fast_exhaustion_overlay_needs_two_distinct_dates_and_keeps_base_route() -> None:
    router = StrictSingleCashGateRouter(
        {"current_route": FAST, "bull_latched": True}
    )
    closes = [100.0] * 240 + [100.0 + index * 0.7 for index in range(20)]
    bars = _bars(closes)
    normal = {"state": "normal", "entry_ma_blocked": False}
    hot_cross = CrossSectionMetrics(
        **{
            **_cross().to_dict(),
            "breadth_above_ma20": 0.70,
            "small_edge_pct": -6.0,
        }
    )

    first = router.evaluate(bars[:259], normal, hot_cross)
    duplicate = router.evaluate(bars[:259], normal, hot_cross, force=True)
    second = router.evaluate(bars, normal, hot_cross)

    assert first["route"] == FAST
    assert duplicate["route"] == FAST
    assert second["route"] == CASH
    assert second["base_route"] == FAST
    assert second["environment_overlay"] == "fast_exhaustion_cash"
    assert router.snapshot()["current_route"] == FAST


def test_trend_mismatch_overlay_uses_small_reversal_without_changing_base_route() -> None:
    router = StrictSingleCashGateRouter({"current_route": TREND})
    closes = [100.0] * 239 + [100.0 - index * 0.16 for index in range(21)]
    bars = _bars(closes)
    normal = {"state": "normal", "entry_ma_blocked": False}
    cross = CrossSectionMetrics(
        **{
            **_cross().to_dict(),
            "breadth_above_ma20": 0.35,
            "small_edge_pct": 3.0,
        }
    )

    result = router.evaluate(bars, normal, cross)

    assert result["route"] == SMALL_REVERSAL
    assert result["base_route"] == TREND
    assert result["environment_overlay"] == "trend_mismatch_small"
    assert router.snapshot()["current_route"] == TREND


def test_fast_fade_overlay_pauses_fast_when_market_breadth_narrows() -> None:
    router = StrictSingleCashGateRouter(
        {"current_route": FAST, "bull_latched": True}
    )
    closes = [100.0] * 240 + [100.0 + index * 0.4 for index in range(20)]
    bars = _bars(closes)
    normal = {"state": "normal", "entry_ma_blocked": False}
    narrow_cross = CrossSectionMetrics(
        **{
            **_cross().to_dict(),
            "breadth_above_ma20": 0.45,
            "small_edge_pct": -5.0,
        }
    )

    result = router.evaluate(bars, normal, narrow_cross)

    assert result["route"] == CASH
    assert result["base_route"] == FAST
    assert result["environment_overlay"] == "fast_fade_cash"
    assert router.snapshot()["current_route"] == FAST


def test_fast_fade_overlay_does_not_block_broad_fast_market() -> None:
    router = StrictSingleCashGateRouter(
        {"current_route": FAST, "bull_latched": True}
    )
    closes = [100.0] * 240 + [100.0 + index * 0.4 for index in range(20)]
    bars = _bars(closes)
    normal = {"state": "normal", "entry_ma_blocked": False}
    broad_cross = CrossSectionMetrics(
        **{
            **_cross().to_dict(),
            "breadth_above_ma20": 0.60,
            "small_edge_pct": -5.0,
        }
    )

    result = router.evaluate(bars, normal, broad_cross)

    assert result["route"] == FAST
    assert "environment_overlay" not in result


def test_new_board_trend_overlay_uses_main_and_full_breadth() -> None:
    allowed = CrossSectionMetrics(
        **{
            **_cross().to_dict(),
            "breadth_above_ma20": 0.46,
            "main_sample_size": 800,
            "main_breadth_above_ma20": 0.44,
        }
    )
    narrow_main = CrossSectionMetrics(
        **{
            **allowed.to_dict(),
            "main_breadth_above_ma20": 0.29,
        }
    )
    new_boards_lag = CrossSectionMetrics(
        **{
            **allowed.to_dict(),
            "breadth_above_ma20": 0.41,
            "main_breadth_above_ma20": 0.44,
        }
    )

    assert new_board_trend_overlay_allowed(allowed)
    assert not new_board_trend_overlay_allowed(narrow_main)
    assert not new_board_trend_overlay_allowed(new_boards_lag)


def test_strict_switch_sells_old_automatic_position_at_next_open(tmp_path) -> None:
    settings = PaperTradingSettings(
        initial_cash=200_000,
        database_path=str(tmp_path / "strict.db"),
        commission_rate=0,
        min_commission=0,
        stamp_duty_rate=0,
        slippage_bps=0,
        enforce_t1=False,
        max_positions=20,
    )
    broker = PaperBroker(settings)
    opportunity = {
        "analysis": {
            "symbol": "600000",
            "name": "测试股票",
            "bar_time": "2026-01-01T15:00:00",
            "features": {"atr14": 0.5},
            "primary": {
                "strategy": TREND,
                "score": 90,
                "plan": {
                    "order_type": "market",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 20.0,
                    "target2": 30.0,
                },
            },
        }
    }
    broker.submit_signal(opportunity)
    broker.process_bar("600000", Bar(datetime(2026, 1, 2, 15), 10, 10.2, 9.8, 10.1))

    result = broker.apply_strict_route_before_bar(
        "600000",
        Bar(datetime(2026, 1, 3, 15), 10.2, 10.3, 10.0, 10.1),
        RANGE,
    )

    assert result["status"] == "sold"
    assert broker.dashboard_state()["positions"] == []
    assert broker.strict_route_ready(RANGE)


def test_strict_switch_queues_exit_and_live_session_does_the_fill(tmp_path) -> None:
    settings = PaperTradingSettings(
        initial_cash=200_000,
        database_path=str(tmp_path / "strict-live-exit.db"),
        commission_rate=0,
        min_commission=0,
        stamp_duty_rate=0,
        slippage_bps=0,
        enforce_t1=False,
        max_positions=20,
    )
    broker = PaperBroker(settings)
    broker.submit_signal(
        {
            "analysis": {
                "symbol": "600000",
                "name": "测试股票",
                "bar_time": "2026-01-01T15:00:00",
                "features": {"atr14": 0.5},
                "primary": {
                    "strategy": TREND,
                    "score": 90,
                    "plan": {
                        "order_type": "market",
                        "direction": "long",
                        "entry": 10.0,
                        "stop": 9.0,
                        "target1": 20.0,
                        "target2": 30.0,
                    },
                },
            }
        }
    )
    broker.set_auto_enabled(True)
    broker.process_realtime_quote(
        "600000", 10, quoted_at=datetime(2026, 1, 2, 10, 0)
    )

    queued = broker.queue_strict_route_exits(RANGE)
    assert len(queued) == 1
    assert queued[0]["status"] == "PENDING"
    assert broker.process_realtime_quote(
        "600000", 10.1, quoted_at=datetime(2026, 1, 5, 8, 59)
    ) == []
    assert broker.dashboard_state()["positions"]

    messages = broker.process_realtime_quote(
        "600000", 10.1, quoted_at=datetime(2026, 1, 5, 9, 30)
    )
    assert messages == ["600000 盘中卖出挂单已触发"]
    assert broker.dashboard_state()["positions"] == []
