from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from pa_rule_engine.activity_overlay import (
    ACTIVITY_BASE_MULTIPLIER,
    ACTIVITY_HOT_MULTIPLIER,
    compute_activity_overlays,
    compute_peer_strength,
)
from pa_rule_engine.config import PaperTradingSettings
from pa_rule_engine.dashboard import DashboardApplication
from pa_rule_engine.data import FetchResult
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker
from pa_rule_engine.portfolio_router import SMALL_REVERSAL
from pa_rule_engine.strategy_router import STRICT_SINGLE_CASH_GATE, TREND
from pa_rule_engine.universe import EquitySnapshot


def _daily_bars(
    *,
    count: int,
    limit_up_indices: set[int],
    amount: float,
    volume_surge_indices: set[int] | None = None,
) -> tuple[Bar, ...]:
    start = datetime(2025, 1, 1)
    close = 10.0
    bars: list[Bar] = []
    for index in range(count):
        previous = close
        close = previous * 1.1 if index in limit_up_indices else previous
        bars.append(
            Bar(
                time=start + timedelta(days=index),
                open=previous,
                high=max(previous, close),
                low=min(previous, close),
                close=close,
                volume=(
                    3_000_000
                    if index in (volume_surge_indices or set())
                    else 1_000_000
                ),
                amount=amount * (2 if index == count - 1 else 1),
                closed=True,
            )
        )
    return tuple(bars)


def _snapshot(symbol: str, amount: float) -> EquitySnapshot:
    return EquitySnapshot(
        symbol=symbol,
        name=symbol,
        price=10.0,
        pct_change=0.0,
        volume=1_000_000,
        amount=amount,
        market_cap=10_000_000_000,
        float_market_cap=8_000_000_000,
    )


def _correlated_bars(offset: float = 0.0) -> tuple[Bar, ...]:
    start = datetime(2025, 1, 1)
    close = 10.0 + offset
    bars = []
    for index in range(70):
        previous = close
        daily_move = 0.004 if index % 5 != 0 else -0.002
        close = previous * (1.0 + daily_move)
        bars.append(
            Bar(
                time=start + timedelta(days=index),
                open=previous,
                high=max(previous, close),
                low=min(previous, close),
                close=close,
                volume=1_000_000,
                amount=100_000_000,
                closed=True,
            )
        )
    return tuple(bars)


def test_activity_overlay_uses_only_closed_bars_through_signal_date():
    cutoff_index = 252
    active_bars = _daily_bars(
        count=254,
        limit_up_indices={10, 50, 100, 150, 220, 250, 253},
        amount=500_000_000,
        volume_surge_indices={250, 253},
    )
    quiet_bars = _daily_bars(count=254, limit_up_indices=set(), amount=50_000_000)
    snapshots = [_snapshot("600000", 500_000_000), _snapshot("600001", 50_000_000)]
    fetches = {
        "600000": FetchResult("600000", "active", "1d", active_bars, "test"),
        "600001": FetchResult("600001", "quiet", "1d", quiet_bars, "test"),
    }

    result = compute_activity_overlays(
        snapshots,
        fetches,
        as_of=active_bars[cutoff_index].time.date(),
    )

    assert result["600000"].annual_limit_ups == 6
    assert result["600000"].recent_limit_ups == 1
    assert result["600000"].hot is True
    assert result["600000"].sizing_multiplier == ACTIVITY_HOT_MULTIPLIER
    assert result["600000"].volume_surge is True
    assert result["600000"].volume_surge_days == 1
    assert result["600000"].volume_surge_max_ratio > 2.5
    assert result["600001"].hot is False
    assert result["600001"].sizing_multiplier == ACTIVITY_BASE_MULTIPLIER


def test_peer_strength_requires_broad_positive_comoving_group():
    fetches = {
        f"600{index:03d}": FetchResult(
            f"600{index:03d}",
            f"peer-{index}",
            "1d",
            _correlated_bars(index * 0.01),
            "test",
        )
        for index in range(12)
    }

    result = compute_peer_strength(
        fetches,
        ["600000"],
        as_of=_correlated_bars()[-1].time.date(),
    )

    assert result["600000"].confirmed is True
    assert result["600000"].peer_count == 11
    assert result["600000"].median_return20_pct > 0
    assert result["600000"].breadth_above_ma20 == 1.0


def test_paper_broker_persists_activity_audit_and_scales_risk_budget(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "activity-sizing.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            risk_per_trade_pct=0.01,
            max_position_pct=0.20,
        )
    )
    opportunity = {
        "analysis": {
            "symbol": "600000",
            "name": "活跃候选",
            "bar_time": "2026-08-19T15:00:00",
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
    activity = {
        "label": "活跃且同群走强＋强牛",
        "annual_limit_ups": 8,
        "recent_limit_ups": 2,
        "heat_rank": 36,
        "as_of": "2026-08-19",
        "peer_confirmed": True,
        "peer_count": 30,
        "peer_median_return20_pct": 3.5,
        "peer_breadth": 0.8,
        "strong_bull_boosted": True,
        "volume_surge": True,
        "volume_surge_max_ratio": 2.35,
        "volume_surge_days": 1,
        "volume_baseline_days": 20,
        "volume_recent_days": 7,
        "volume_surge_threshold": 1.75,
        "volume_sizing_multiplier": 1.75,
    }

    order = broker.submit_signal(
        opportunity,
        sizing_multiplier=2.2,
        activity_overlay=activity,
    )

    assert order is not None
    assert order["quantity"] == 2000
    assert order["sizing_multiplier"] == 2.2
    assert order["activity_label"] == "活跃且同群走强＋强牛"
    assert order["activity_annual_limit_ups"] == 8
    assert order["activity_recent_limit_ups"] == 2
    assert order["activity_heat_rank"] == 36
    assert order["activity_as_of"] == "2026-08-19"
    assert order["activity_peer_confirmed"] == 1
    assert order["activity_peer_count"] == 30
    assert order["activity_peer_median_return20_pct"] == 3.5
    assert order["activity_peer_breadth"] == 0.8
    assert order["activity_strong_bull_boosted"] == 1
    assert order["activity_volume_surge"] == 1
    assert order["activity_volume_surge_max_ratio"] == 2.35
    assert order["activity_volume_surge_days"] == 1
    assert order["activity_volume_baseline_days"] == 20
    assert order["activity_volume_recent_days"] == 7
    assert order["activity_volume_surge_threshold"] == 1.75
    assert order["activity_volume_sizing_multiplier"] == 1.75
    assert "2.20倍" in order["message"]


def test_paper_broker_allows_validated_combined_activity_and_volume_multiplier(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "combined-sizing.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            risk_per_trade_pct=0.01,
            max_position_pct=1.0,
        )
    )
    opportunity = {
        "analysis": {
            "symbol": "600000",
            "name": "倍量候选",
            "bar_time": "2026-08-19T15:00:00",
            "features": {"return_5d_pct": 0},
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

    order = broker.submit_signal(
        opportunity,
        sizing_multiplier=1.75 * 1.75,
        activity_overlay={"label": "普通技术信号＋倍量异动", "volume_surge": True},
    )

    assert order is not None
    assert order["quantity"] == 3000
    assert order["sizing_multiplier"] == 1.75 * 1.75


def test_dashboard_layers_volume_surge_on_trend_but_not_legacy_activity_on_small():
    trend_bars = _daily_bars(
        count=70,
        limit_up_indices=set(),
        amount=100_000_000,
        volume_surge_indices={69},
    )
    small_bars = _daily_bars(
        count=70,
        limit_up_indices=set(),
        amount=90_000_000,
        volume_surge_indices={69},
    )
    as_of = trend_bars[-1].time.isoformat()
    application = DashboardApplication.__new__(DashboardApplication)
    application.active_strategy = STRICT_SINGLE_CASH_GATE
    application.scanner = SimpleNamespace(
        last_universe=[
            _snapshot("600000", 100_000_000),
            _snapshot("600001", 90_000_000),
        ],
        last_fetches={
            "600000": FetchResult("600000", "trend", "1d", trend_bars, "test"),
            "600001": FetchResult("600001", "small", "1d", small_bars, "test"),
        },
    )
    application.analysis_service = SimpleNamespace(provider=SimpleNamespace())
    application.config = SimpleNamespace(adjust="qfq")
    application._portfolio_router = SimpleNamespace(
        snapshot=lambda: {"bull_latched": False}
    )
    application._activity_history_cache = {}
    opportunities = [
        {
            "analysis": {
                "symbol": "600000",
                "bar_time": as_of,
                "primary": {"strategy": TREND},
            }
        },
        {
            "analysis": {
                "symbol": "600001",
                "bar_time": as_of,
                "primary": {"strategy": SMALL_REVERSAL},
            }
        },
    ]

    adjusted = application._activity_adjusted_opportunities(opportunities)

    assert adjusted[0]["_sizing_multiplier"] == 1.75 * 1.75
    assert adjusted[1]["_sizing_multiplier"] == 1.75
    assert "倍量异动" in adjusted[0]["_activity_overlay"]["label"]
    assert "小市值原仓位" in adjusted[1]["_activity_overlay"]["label"]
    assert application._last_activity_overlay_summary["volume_surge"] == 2
