from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta

import pa_rule_engine.dashboard as dashboard_module
from pa_rule_engine.config import (
    AppConfig,
    MarketRegimeSettings,
    PaperTradingSettings,
    RuleSettings,
)
from pa_rule_engine.dashboard import (
    DashboardApplication,
    _portfolio_recommendation,
    _portfolio_route_for_display,
    _scheduled_strategy_checkpoint,
)
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker
from pa_rule_engine.portfolio_router import (
    RANGE,
    ROUTER_HISTORY_STATE_VERSION,
    CrossSectionMetrics,
)
from pa_rule_engine.strategy_router import (
    CROWDING_MOMENTUM,
    FAST_BREAKOUT,
    RANGE_ROTATION,
    SMALL_CAP_REVERSAL,
    STRICT_SINGLE_CASH_GATE,
    TREND,
    _confirmed_public_style,
    classify_strategy_environment,
    public_market_state,
    strategy_config,
    strategy_recommendation,
    trend_public_style_gate,
)


def _paper(tmp_path) -> PaperTradingSettings:
    return PaperTradingSettings(
        initial_cash=200_000,
        database_path=str(tmp_path / "strategy.db"),
        commission_rate=0,
        min_commission=0,
        stamp_duty_rate=0,
        slippage_bps=0,
        enforce_t1=False,
        tp1_exit_pct=0,
        hard_stop_atr_multiple=3,
    )


def _opportunity(strategy: str) -> dict:
    return {
        "analysis": {
            "symbol": "600000",
            "name": "测试股票",
            "bar_time": "2026-01-01T15:00:00",
            "features": {"atr14": 0.4},
            "primary": {
                "strategy": strategy,
                "score": 95,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 11.0 if strategy == RANGE_ROTATION else 12.0,
                    "target2": 12.0 if strategy == RANGE_ROTATION else 14.0,
                },
            },
        }
    }


def test_range_rotation_tp1_sells_80_percent_even_when_global_tp1_is_zero(tmp_path):
    broker = PaperBroker(_paper(tmp_path))
    broker.submit_signal(_opportunity(RANGE_ROTATION))
    broker.process_bar("600000", Bar(datetime(2026, 1, 2, 15), 10, 10.2, 9.8, 10.1))
    before = broker.dashboard_state()["positions"][0]
    assert before["quantity"] >= 500

    broker.process_bar("600000", Bar(datetime(2026, 1, 3, 15), 10.4, 11.2, 10.2, 11.0))
    after = broker.dashboard_state()["positions"][0]

    assert after["quantity"] == before["quantity"] - int(before["quantity"] * 0.8 // 100 * 100)
    assert after["target1_hit"] == 1
    assert broker.dashboard_state()["trades"][0]["reason"] == "TP1止盈"


def test_fast_breakout_exits_after_three_sellable_days_without_half_r(tmp_path):
    broker = PaperBroker(_paper(tmp_path))
    broker.submit_signal(_opportunity(FAST_BREAKOUT))
    broker.process_bar("600000", Bar(datetime(2026, 1, 2, 15), 10, 10.2, 9.8, 10.1))
    for day in (3, 4, 5):
        broker.process_bar(
            "600000",
            Bar(datetime(2026, 1, day, 15), 10.1, 10.35, 9.7, 10.05),
        )

    state = broker.dashboard_state()
    assert state["positions"] == []
    assert state["trades"][0]["reason"] == "3个可卖日未达到0.5R"


def test_strategy_environment_and_recommendation_do_not_select_strategy():
    start = datetime(2026, 1, 1)
    flat = [Bar(start + timedelta(days=index), 100, 101, 99, 100) for index in range(160)]
    environment = classify_strategy_environment(flat)
    recommendation = strategy_recommendation(environment, {"state": "normal"})

    assert environment["range_rotation"] is True
    assert recommendation["key"] == RANGE_ROTATION

    rising = []
    for index in range(160):
        close = 80 + index * 0.4
        rising.append(Bar(start + timedelta(days=index), close, close, close, close))
    fast = classify_strategy_environment(rising)
    assert fast["fast_rise"] is True
    assert strategy_recommendation(fast, {"state": "normal"})["key"] == FAST_BREAKOUT


def test_public_market_state_has_three_labels_and_hides_transition():
    normal = {"state": "normal", "available": True, "entry_ma_blocked": False}
    range_environment = {
        "available": True,
        "range_rotation": True,
        "systemic_bear": False,
        "reason": "横盘测试",
    }
    sideways = public_market_state(range_environment, normal)
    assert sideways["public_state"] == "sideways"
    assert sideways["public_label"] == "震荡"

    bull = public_market_state(
        {**range_environment, "range_rotation": False, "reason": "趋势测试"}, normal
    )
    assert bull["public_state"] == "bull"
    assert bull["public_label"] == "牛市"

    hidden = public_market_state(
        range_environment,
        {
            **normal,
            "state": "transition",
            "policy": {"trend_pullback": "高分信号50%仓位"},
        },
    )
    assert hidden["public_state"] == "sideways"
    assert hidden["transition_active"] is True
    assert "过渡" not in hidden["public_label"]

    bear = public_market_state(
        range_environment,
        {**normal, "state": "systemic_bear"},
    )
    assert bear["public_state"] == "bear"
    assert bear["public_label"] == "熊市"


def test_public_bull_sideways_switch_waits_for_configured_confirmations():
    state, pending, days = _confirmed_public_style(
        ["bull", "bull", "sideways"], confirmation_days=2
    )
    assert (state, pending, days) == ("bull", "sideways", 1)
    state, pending, days = _confirmed_public_style(
        ["bull", "bull", "sideways", "sideways"], confirmation_days=2
    )
    assert (state, pending, days) == ("sideways", None, 0)


def test_strong_public_bull_requires_slope_return_and_three_day_confirmation():
    start = datetime(2025, 1, 1)
    bars = []
    for index in range(180):
        close = 100 + index * 0.35
        bars.append(Bar(start + timedelta(days=index), close, close, close, close))
    settings = MarketRegimeSettings(
        public_bull_confirmation_days=3,
        public_bull_min_ma20_slope5_pct=0.5,
        public_bull_min_return20_pct=4.0,
    )
    environment = classify_strategy_environment(bars, settings)
    assert environment["public_style_state"] == "bull"
    assert environment["public_bull_confirmation_days"] == 3


def test_sideways_trend_gate_raises_quality_without_scaling_position():
    settings = MarketRegimeSettings(sideways_trend_min_raw_score=108)
    assert trend_public_style_gate(
        public_state="sideways", internal_state="normal", raw_score=107, settings=settings
    )[0] is False
    allowed, reason = trend_public_style_gate(
        public_state="sideways", internal_state="normal", raw_score=108, settings=settings
    )
    assert allowed is True
    assert "满仓" in reason
    # Hidden transition is still delegated to the old 110-score/50% order policy.
    assert trend_public_style_gate(
        public_state="sideways", internal_state="transition", raw_score=107, settings=settings
    )[0] is True


def test_dashboard_strategy_switch_is_persistent_and_rebuilds_engine(tmp_path):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    result = app.set_active_strategy(RANGE_ROTATION)

    assert result["changed"] is True
    assert app.active_strategy == RANGE_ROTATION
    assert app.analysis_service.engine.settings.strategies == (RANGE_ROTATION,)
    assert app.broker.get_metadata("active_strategy_key") == RANGE_ROTATION
    app._portfolio_route = {
        "available": True,
        "route": TREND,
        "pending_route": None,
        "pending_days": 0,
        "reason": "震荡/small信号：趋势回调",
    }
    payload = app.dashboard_payload()
    assert payload["strategy_control"]["active_key"] == RANGE_ROTATION
    assert len(payload["strategy_control"]["strategies"]) == 5
    assert STRICT_SINGLE_CASH_GATE not in {
        item["key"] for item in payload["strategy_control"]["strategies"]
    }
    assert {CROWDING_MOMENTUM, SMALL_CAP_REVERSAL}.issubset(
        {item["key"] for item in payload["strategy_control"]["strategies"]}
    )
    assert "recommendation" in payload["strategy_control"]
    assert payload["strategy_control"]["recommendation"]["title"] == (
        "总策略建议：趋势回调（自动未接管，仅供手动参考）"
    )
    assert payload["capabilities"] == {
        "deferred_order_matching": True,
        "continuous_auction_only": True,
        "explicit_manual_order_types": True,
        "t1_submit_validation": True,
    }
    # A recommendation is descriptive state only; it never calls this switch.
    assert strategy_config(base, FAST_BREAKOUT).rules.strategies == (FAST_BREAKOUT,)


def test_automatic_strategy_toggle_remembers_manual_choice(tmp_path):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    app.set_active_strategy(RANGE_ROTATION)

    enabled = app.set_automatic_strategy(True)
    assert enabled["automatic_mode"] is True
    assert app.active_strategy == STRICT_SINGLE_CASH_GATE
    assert app.execution_strategy == "cash"
    assert app.dashboard_payload()["engine"]["execution_strategy_label"] == "等待市场数据"

    disabled = app.set_automatic_strategy(False)
    assert disabled["automatic_mode"] is False
    assert app.active_strategy == RANGE_ROTATION


def test_route_display_distinguishes_switch_buffer_from_bear_risk():
    route = {
        "available": True,
        "route": "cash",
        "pending_route": TREND,
        "pending_days": 1,
        "parameters": {"switch_confirmation_days": 3},
        "reason": "震荡默认：趋势回调",
    }
    state = {
        "small_pending": True,
        "small_pending_days": 1,
    }

    displayed = _portfolio_route_for_display(route, state)

    assert displayed["status_label"] == "等待趋势回调确认（1/3）"
    assert displayed["risk_active"] is False
    assert displayed["confirmations"] == [
        {
            "key": "route",
            "label": "等待趋势回调确认",
            "days": 1,
            "required_days": 3,
        },
        {
            "key": "small",
            "label": "小盘优势形成",
            "days": 1,
            "required_days": 3,
        },
    ]


def test_manual_mode_keeps_total_strategy_recommendation_brain():
    route = {
        "available": True,
        "route": TREND,
        "pending_route": None,
        "pending_days": 0,
        "reason": "震荡/small信号：趋势回调",
    }

    manual = _portfolio_recommendation(route, automatic_mode=False)
    automatic = _portfolio_recommendation(route, automatic_mode=True)

    assert manual["key"] == TREND
    assert manual["title"] == "总策略建议：趋势回调（自动未接管，仅供手动参考）"
    assert manual["automatic_applied"] is False
    assert automatic["title"] == "总策略正在运行：趋势回调"
    assert automatic["automatic_applied"] is True


def test_router_bootstrap_replays_history_instead_of_assuming_day_one(
    tmp_path, monkeypatch
):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    start = datetime(2025, 1, 1)
    app._a500_bars = tuple(
        Bar(start + timedelta(days=index), 100, 100, 100, 100, amount=1e8)
        for index in range(270)
    )
    replay_dates = [bar.time.date() for bar in app._a500_bars[-20:]]
    crowd_risk_last_date = replay_dates[-4]
    app.scanner.last_universe = [object()]
    app.scanner.last_fetches = {"dummy": object()}

    def fake_cross(_snapshots, _fetches, *, as_of=None):
        return CrossSectionMetrics(
            available=True,
            sample_size=1000,
            breadth_above_ma20=0.45,
            new_high_fraction=0.01,
            large_new_high_cap_share=0.60,
            top10_amount_share=0.09,
            top300_return_dispersion=0.05,
            dispersion_80th=0.04,
            crowd_raw=as_of <= crowd_risk_last_date,
            small_edge_pct=-1.0,
        )

    class FakeSlowRegime:
        def __init__(self, _bars, _settings):
            pass

        def state(self):
            return {"state": "normal", "entry_ma_blocked": False}

    monkeypatch.setattr(dashboard_module, "compute_cross_section_metrics", fake_cross)
    monkeypatch.setattr(dashboard_module, "A500SlowRegime", FakeSlowRegime)

    assert app._bootstrap_portfolio_router_history() is True
    assert app._portfolio_route["route"] == RANGE
    assert app._portfolio_route["pending_route"] == TREND
    assert app._portfolio_route["pending_days"] == 2
    assert (
        app._portfolio_router.snapshot()["history_state_version"]
        == ROUTER_HISTORY_STATE_VERSION
    )


def test_component_portfolio_strategies_can_be_selected_manually(tmp_path):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)

    for key in (CROWDING_MOMENTUM, SMALL_CAP_REVERSAL):
        result = app.set_active_strategy(key)
        assert result["active_key"] == key
        assert app.active_strategy == key
        assert app.execution_strategy == key
        assert app.analysis_service.engine.settings.strategies == (TREND,)


def test_automatic_trend_uses_quarter_size_for_new_boards_only_when_breadth_allows(
    tmp_path, monkeypatch
):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=replace(
            _paper(tmp_path), chinext_enabled=True, star_market_enabled=True
        ),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    app.active_strategy = STRICT_SINGLE_CASH_GATE
    app._portfolio_route = {"route": TREND, "reason": "test"}
    app._portfolio_cross = CrossSectionMetrics(
        available=True,
        sample_size=1000,
        breadth_above_ma20=0.48,
        main_sample_size=800,
        main_breadth_above_ma20=0.45,
    )

    def opportunity(symbol):
        return {
            "analysis": {
                "symbol": symbol,
                "primary": {"strategy": TREND, "score": 100},
            }
        }

    routed = app._regime_adjusted_opportunities(
        [opportunity("600000"), opportunity("300001"), opportunity("688001")]
    )

    assert [item["analysis"]["symbol"] for item in routed] == [
        "600000",
        "300001",
        "688001",
    ]
    assert [item["_position_scale"] for item in routed] == [1.0, 0.25, 0.25]

    app._portfolio_cross = replace(
        app._portfolio_cross, breadth_above_ma20=0.40
    )
    blocked = app._regime_adjusted_opportunities(
        [opportunity("600000"), opportunity("300001")]
    )
    assert [item["analysis"]["symbol"] for item in blocked] == ["600000"]


def test_automatic_trend_ma20_gate_blocks_scan_import_and_existing_orders(tmp_path):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        market_regime=MarketRegimeSettings(
            enabled=True,
            entry_ma_filter_enabled=True,
        ),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    app.active_strategy = STRICT_SINGLE_CASH_GATE
    app.execution_strategy = TREND
    app._portfolio_route = {"route": TREND, "reason": "震荡默认：趋势回调"}

    old_order = app.broker.submit_signal(_opportunity(TREND))
    assert old_order is not None
    blocked_state = {
        "state": "normal",
        "available": True,
        "entry_ma_blocked": True,
        "refreshed_at": "2026-01-01T16:00:00",
    }
    app._regime_state = blocked_state

    gate = app._sync_automatic_trend_entry_gate(blocked_state)

    assert gate["blocked"] is True
    assert gate["cancelled_orders"] == 1
    assert app._regime_adjusted_opportunities([_opportunity(TREND)]) == []
    assert app.broker.submit_signal(_opportunity(TREND)) is None
    cancelled = next(
        item
        for item in app.broker.dashboard_state()["orders"]
        if int(item["id"]) == int(old_order["id"])
    )
    assert cancelled["status"] == "CANCELLED"
    assert "MA20" in cancelled["message"]

    # The automatic trend gate must not swallow an explicit manual instruction.
    manual = app.broker.submit_manual_order(
        symbol="600001",
        name="手动测试",
        side="BUY",
        quantity=100,
        price=10.0,
    )
    assert manual["source"] == "MANUAL"
    assert manual["status"] == "PENDING"

    allowed_state = {
        **blocked_state,
        "entry_ma_blocked": False,
        "refreshed_at": "2026-01-02T16:00:00",
    }
    released = app._sync_automatic_trend_entry_gate(allowed_state)
    assert released["blocked"] is False
    assert app.broker.submit_signal(_opportunity(TREND)) is not None


def test_strategy_recalculation_checkpoints_are_preopen_and_postclose():
    monday = datetime(2026, 8, 10)
    assert _scheduled_strategy_checkpoint(monday.replace(hour=9, minute=9)) is None
    assert _scheduled_strategy_checkpoint(monday.replace(hour=9, minute=10)) == "preopen"
    assert _scheduled_strategy_checkpoint(monday.replace(hour=9, minute=30)) is None
    assert _scheduled_strategy_checkpoint(monday.replace(hour=15, minute=9)) is None
    assert _scheduled_strategy_checkpoint(monday.replace(hour=15, minute=10)) == "postclose"
    assert _scheduled_strategy_checkpoint(datetime(2026, 8, 9, 15, 30)) is None


def test_board_permission_change_persists_and_starts_pool_rescan(
    tmp_path, monkeypatch
):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    calls = []

    def fake_start_scan(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(app, "start_scan", fake_start_scan)
    result = app.update_settings({"chinext_enabled": True})

    assert result["chinext_enabled"] is True
    assert result["board_permissions_changed"] == ["chinext_enabled"]
    assert result["scan_started"] is True
    assert result["scan_queued"] is False
    assert app.broker.get_settings()["chinext_enabled"] is True
    assert calls == [
        {
            "import_signals": False,
            "force_recalculate": True,
            "trigger": "board_permission_changed",
        }
    ]
    assert app._last_scan_permissions_match() is False

    snapshot = app._board_permission_snapshot(app.broker.get_settings())
    app.broker.set_metadata(
        "last_scan_board_permissions", json.dumps(snapshot, sort_keys=True)
    )
    assert app._last_scan_permissions_match() is True


def test_non_board_switch_persists_without_rescanning_pool(tmp_path, monkeypatch):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    calls = []
    monkeypatch.setattr(app, "start_scan", lambda **kwargs: calls.append(kwargs))

    result = app.update_settings(
        {"strict_switch_protection": False, "enforce_t1": True}
    )

    assert result["strict_switch_protection"] is False
    assert result["enforce_t1"] is True
    assert result["board_permissions_changed"] == []
    assert calls == []


def test_board_permission_change_queues_one_rescan_when_scan_is_running(
    tmp_path, monkeypatch
):
    base = AppConfig(
        rules=replace(RuleSettings(), strategies=(TREND,)),
        paper_trading=_paper(tmp_path),
    )
    app = DashboardApplication(base, project_root=tmp_path)
    with app._status_lock:
        app._scan_status["running"] = True
    calls = []
    monkeypatch.setattr(app, "start_scan", lambda **kwargs: calls.append(kwargs))

    result = app.update_settings({"star_market_enabled": True})

    assert result["star_market_enabled"] is True
    assert result["scan_started"] is False
    assert result["scan_queued"] is True
    assert app._rescan_after_current is True
    assert calls == []
