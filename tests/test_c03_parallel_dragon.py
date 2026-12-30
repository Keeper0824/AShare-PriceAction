"""C03 parity checks on synthetic signals and a temporary paper account."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import RLock

import pytest

from pa_rule_engine.config import AppConfig, PaperTradingSettings
from pa_rule_engine.dashboard import DashboardApplication
from pa_rule_engine.dragon_ultrashort import DEFAULT_DRAGON_CONFIG
from pa_rule_engine.paper_broker import (
    BEAR_CASH_SLEEVE,
    DRAGON_ULTRASHORT,
    SMALL_CAP_EQUAL_SLOT_ALLOC_PCT,
    PaperBroker,
    replay_time,
)
from pa_rule_engine.portfolio_router import CASH, SMALL_REVERSAL, TREND, CrossSectionMetrics
from pa_rule_engine.strategy_router import STRICT_SINGLE_CASH_GATE


@pytest.fixture
def app(tmp_path: Path):
    # Only construct the signal path. A dashboard session would start a scheduler.
    clock = replay_time.set(datetime(2026, 12, 7, 15, 10))
    try:
        instance = DashboardApplication.__new__(DashboardApplication)
        instance.config = AppConfig(paper_trading=PaperTradingSettings(
            database_path=str(tmp_path / "parallel.db"), initial_cash=500_000.0,
        ))
        instance.broker = PaperBroker(instance.config.paper_trading, run_startup_reconcile=False)
        instance._status_lock = RLock()
        instance._strategy_environment = {}
        instance._portfolio_cross = CrossSectionMetrics(available=False)
        instance.active_strategy = STRICT_SINGLE_CASH_GATE
        instance._portfolio_route = {"route": TREND, "available": True}
        instance._regime_state = {
            "state": "normal", "public_state": "bull", "available": True,
            "date": "2026-12-07", "entry_ma_blocked": True,
        }
        instance._dragon_config = DEFAULT_DRAGON_CONFIG
        instance._dragon_decision = {
            "heat_hot": True,
            "first_yin_candidates": [{"symbol": "600001", "sub_engine": "first_yin_w2s"}],
            "ice_candidates": [{"symbol": "600002", "sub_engine": "ice_turn_dragon"}],
        }
        yield instance
    finally:
        replay_time.reset(clock)


def candidate(symbol: str, strategy: str = DRAGON_ULTRASHORT) -> dict:
    return {"analysis": {
        "symbol": symbol, "name": symbol, "bar_time": "2026-12-07T15:00:00",
        "primary": {
            "strategy": strategy, "score": 95, "raw_score": 112,
            "plan": {
                "direction": "long", "order_type": "MARKET", "entry": 10.0,
                "stop": 9.3, "target1": 0.0, "target2": 0.0,
            },
        },
    }}


@pytest.mark.parametrize("route", [TREND, SMALL_REVERSAL])
@pytest.mark.parametrize("vol_scale", [1.0, 0.7003])
def test_parallel_budget_halves_after_volatility_rounding(app, monkeypatch, route, vol_scale):
    app._portfolio_route["route"] = route
    monkeypatch.setattr(
        app.broker, "portfolio_volatility_control", lambda *, through_date: {"scale": vol_scale},
    )
    candidates = [candidate("600003", route), candidate("600001"), candidate("600002")]
    raw = deepcopy(candidates)
    app._regime_state["entry_ma_blocked"] = False
    normal = app._regime_adjusted_opportunities(candidates)
    app._regime_state["entry_ma_blocked"] = True
    reduced = app._regime_adjusted_opportunities(candidates)
    assert len(normal) == 3
    assert len(reduced) == (2 if route == TREND else 3)
    assert [op["_dragon_sub_engine"] for op in reduced[:2]] == ["first_yin_w2s", "ice_turn_dragon"]
    for full, half in zip(normal[:2], reduced[:2]):
        # For scale 0.7003, half of the rounded 0.1401 is 0.07005.
        for key in ("_target_allocation_pct", "_dragon_cap_pct"):
            assert full[key] == round(0.20 * vol_scale, 4)
            assert half[key] == round(full[key] * 0.5, 6)
        assert half["_dragon_shared_bear_cap_pct"] == round(0.98 * vol_scale, 4)
        assert half["_dragon_max_positions"] == 2
        assert half["_position_scale"] == 1.0
    if route == SMALL_REVERSAL:
        assert reduced[2] == normal[2]
        assert reduced[2]["_target_allocation_pct"] == round(SMALL_CAP_EQUAL_SLOT_ALLOC_PCT * 0.80, 6)
        assert reduced[2]["_combined_cap_pct"] == round(0.98 * vol_scale, 4)
    assert app._regime_adjusted_opportunities(candidates) == reduced
    assert candidates == raw


def test_target_and_total_are_independent(app):
    app._dragon_config = replace(DEFAULT_DRAGON_CONFIG, bear_heat_slot_weight=0.12)
    (dragon,) = app._regime_adjusted_opportunities([candidate("600001")])
    assert dragon["_target_allocation_pct"] == 0.06
    assert dragon["_dragon_cap_pct"] == 0.10


def test_bear_hot_and_standalone_dragon_keep_their_budgets(app):
    app._portfolio_route = {"route": BEAR_CASH_SLEEVE, "available": True}
    app._bear_sleeve_decision = {"effective_total_cap_pct": 0.425}
    (dragon,) = app._regime_adjusted_opportunities([candidate("600001")])
    assert dragon["_target_allocation_pct"] == 0.10
    assert dragon["_dragon_cap_pct"] == 0.225
    assert dragon["_dragon_shared_bear_cap_pct"] == 0.425
    assert dragon["_dragon_max_positions"] == 3

    app.active_strategy = DRAGON_ULTRASHORT
    (solo,) = app._regime_adjusted_opportunities([candidate("600001")])
    assert solo["_target_allocation_pct"] == DEFAULT_DRAGON_CONFIG.full_pos_weight
    assert "_dragon_cap_pct" not in solo
    assert "_dragon_shared_bear_cap_pct" not in solo


def test_heat_gate_and_cash_pause_still_reject_entries(app):
    app._dragon_decision["heat_hot"] = False
    assert app._regime_adjusted_opportunities([candidate("600001")]) == []
    app._dragon_decision["heat_hot"] = True
    app._portfolio_route = {"route": CASH, "available": False}
    assert app._regime_adjusted_opportunities([candidate("600001")]) == []


@pytest.mark.parametrize("blocked, expected_shares, cap", [(False, 10_000, 0.20), (True, 5_000, 0.10)])
def test_paper_broker_records_size_and_caps(app, blocked, expected_shares, cap):
    app._regime_state["entry_ma_blocked"] = blocked
    app.broker.set_auto_enabled(True)
    adjusted = app._regime_adjusted_opportunities([candidate("600001")])
    (order,) = app.broker.sync_signals(adjusted)
    assert order["status"] == "PENDING"
    assert order["quantity"] == expected_shares
    assert order["dragon_cap_pct"] == cap
    assert order["dragon_shared_bear_cap_pct"] == 0.98
    assert order["dragon_max_positions"] == 2


def test_dashboard_reports_the_automatic_route_and_preserves_the_base_cap(tmp_path, monkeypatch):
    from pa_rule_engine.dashboard import BackgroundChecks

    monkeypatch.setattr(BackgroundChecks, "launch", lambda *args, **kwargs: None)
    monkeypatch.setattr(DashboardApplication, "_scheduler_loop", lambda self: None)
    config = AppConfig(paper_trading=PaperTradingSettings(database_path=str(tmp_path / "ui.db")))
    dashboard = DashboardApplication(config, project_root=tmp_path)
    monkeypatch.setattr(dashboard.display_realtime_provider, "fetch_many", lambda symbols: {})
    for active, route, blocked, expected in (
        (STRICT_SINGLE_CASH_GATE, TREND, True, True),
        (STRICT_SINGLE_CASH_GATE, SMALL_REVERSAL, True, True),
        (STRICT_SINGLE_CASH_GATE, TREND, False, False),
        (STRICT_SINGLE_CASH_GATE, BEAR_CASH_SLEEVE, True, False),
        (DRAGON_ULTRASHORT, TREND, True, False),
    ):
        dashboard.active_strategy = active
        dashboard._portfolio_route = {"route": route, "available": True}
        dashboard.execution_strategy = route if active == STRICT_SINGLE_CASH_GATE else active
        dashboard._regime_state["entry_ma_blocked"] = blocked
        state = dashboard.dashboard_payload()
        dragon = state["engine"]["dragon_ultrashort"]
        assert dragon["global_dragon_cap_pct"] == 20
        assert dragon["c03_reduced"] is expected
