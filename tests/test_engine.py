from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest
from unittest.mock import patch

from pa_rule_engine.config import RuleSettings, config_from_dict
from pa_rule_engine.data import FetchResult, _mark_forming_bar, _parse_kline
from pa_rule_engine.engine import RuleEngine
from pa_rule_engine.features import compute_features
from pa_rule_engine.monitor import MarketMonitor
from pa_rule_engine.market import MarketScanResult, MarketWideScanner
from pa_rule_engine.market_monitor import MarketWideMonitor
from pa_rule_engine.models import Bar
from pa_rule_engine.paper_broker import PaperBroker
from pa_rule_engine.config import PaperTradingSettings
from pa_rule_engine.service import AnalysisService
from pa_rule_engine.universe import (
    EastMoneyUniverseProvider,
    EquitySnapshot,
    is_chinext_symbol,
    is_main_board_symbol,
    is_star_market_symbol,
    is_symbol_allowed,
    minimum_buy_quantity,
    price_limit_filter_pct,
)
from pa_rule_engine.rules import _trend_plan


def _bar(index: int, open_: float, high: float, low: float, close: float) -> Bar:
    return Bar(
        time=datetime(2026, 1, 1, 9, 30) + timedelta(minutes=15 * index),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=100_000 + index,
    )


def test_preopen_daily_placeholder_is_not_treated_as_closed_signal_day():
    yesterday = Bar(datetime(2026, 8, 12), 10, 11, 9, 10.5)
    today_placeholder = Bar(datetime(2026, 8, 13), 10.5, 10.5, 10.5, 10.5)
    with patch("pa_rule_engine.data.datetime") as clock:
        clock.now.return_value = datetime(2026, 8, 13, 9, 10)
        marked = _mark_forming_bar([yesterday, today_placeholder], "1d")

    assert marked[-1].time.date() == datetime(2026, 8, 13).date()
    assert marked[-1].closed is False
    assert [bar.time.date() for bar in marked if bar.closed] == [
        datetime(2026, 8, 12).date()
    ]


def _uptrend_bars() -> list[Bar]:
    bars: list[Bar] = []
    price = 10.0
    for index in range(76):
        open_ = price
        close = price + 0.08
        bars.append(_bar(index, open_, close + 0.03, open_ - 0.02, close))
        price = close + 0.01
    # Controlled pullback followed by a bullish signal bar.
    for drop in (0.08, 0.08, 0.05):
        open_ = price
        close = price - drop
        bars.append(_bar(len(bars), open_, open_ + 0.02, close - 0.03, close))
        price = close
    bars.append(_bar(len(bars), price - 0.02, price + 0.15, price - 0.04, price + 0.13))
    return bars


def _barbwire_bars() -> list[Bar]:
    bars = []
    for index in range(80):
        center = 10.0 + (0.01 if index % 2 else -0.01)
        bars.append(_bar(index, center - 0.01, center + 0.06, center - 0.06, center + 0.01))
    return bars


def test_eastmoney_row_parser():
    bar = _parse_kline(
        "2026-08-07 15:00,10.00,10.20,10.30,9.90,123456,999,2.0,1.5,0.2,25.6"
    )
    assert bar is not None
    assert bar.close == 10.2
    assert bar.high == 10.3
    assert bar.turnover_rate == 25.6


def test_feature_engine_detects_bullish_context():
    features = compute_features(_uptrend_bars(), RuleSettings())
    assert features.direction == "bullish"
    assert features.direction_score >= 3


def test_structure_stop_uses_nearest_confirmed_support():
    bars = _uptrend_bars()
    base_settings = RuleSettings()
    features = compute_features(bars, base_settings)
    entry = bars[-1].high + 0.01
    confirmed_support = entry - 0.20
    features = replace(features, support_levels=(confirmed_support,))

    recent_plan = _trend_plan(
        "600000", bars, features, "long", base_settings
    )
    structure_plan = _trend_plan(
        "600000",
        bars,
        features,
        "long",
        replace(base_settings, trend_stop_mode="structure"),
    )

    assert structure_plan.stop != recent_plan.stop
    assert structure_plan.stop <= confirmed_support
    expected = confirmed_support - base_settings.structure_stop_atr_buffer * features.atr14
    assert structure_plan.stop == pytest.approx(round(expected, 2), abs=0.011)
    assert features.signal_quality_long > features.signal_quality_short


def test_volume_factor_uses_current_amount_against_prior_twenty_bars():
    bars = [replace(bar, amount=100_000_000) for bar in _uptrend_bars()]
    bars[-1] = replace(bars[-1], amount=150_000_000)
    base = compute_features(bars, RuleSettings())
    enabled_settings = replace(RuleSettings(), use_volume_factor=True)
    enabled = compute_features(bars, enabled_settings)

    assert enabled.volume_ratio_20 == 1.5
    assert enabled.volume_trend == "expanding"
    assert enabled.signal_quality_long >= base.signal_quality_long


def test_dynamic_volume_targets_expand_high_quality_trend_plan():
    bars = [replace(bar, amount=100_000_000) for bar in _uptrend_bars()]
    bars[-1] = replace(bars[-1], amount=160_000_000)
    settings = replace(
        RuleSettings(),
        use_volume_factor=True,
        dynamic_targets_by_quality=True,
        target_r_base=2.5,
        target_r_boost=3.8,
    )
    features = compute_features(bars, settings)
    plan = _trend_plan("600000", bars, features, "long", settings)

    assert features.signal_quality_long >= settings.dynamic_target_high_quality
    assert plan.reward_r1 >= 2.45
    assert plan.reward_r2 >= 3.75


def test_barbwire_is_globally_blocked():
    result = RuleEngine().analyze(
        symbol="600000",
        name="测试",
        timeframe="15m",
        bars=_barbwire_bars(),
    )
    assert result.features.barbwire is True
    assert result.opportunity is False
    assert all(candidate.action == "avoid" for candidate in result.candidates)


def test_trade_plan_has_valid_risk_geometry_when_candidate_triggers():
    settings = replace(RuleSettings(), min_trade_score=55, watch_score=40)
    result = RuleEngine(settings).analyze(
        symbol="600000",
        name="测试",
        timeframe="15m",
        bars=_uptrend_bars(),
    )
    trade_candidates = [candidate for candidate in result.candidates if candidate.plan]
    assert trade_candidates
    assert result.opportunity is True
    plan = trade_candidates[0].plan
    assert plan is not None
    assert plan.entry > plan.stop
    assert plan.target1 > plan.entry
    assert plan.reward_r1 >= settings.min_rr - 0.05


def test_partial_config_keeps_safe_defaults():
    cfg = config_from_dict({"watchlist": ["600000"], "rules": {"min_trade_score": 80}})
    assert cfg.watchlist == ("600000",)
    assert cfg.timeframe == "15m"
    assert cfg.rules.min_trade_score == 80
    assert cfg.rules.min_rr == 1.8


def test_market_scan_nested_config_and_main_board_prefixes():
    cfg = config_from_dict({"market_scan": {"top_n": 7, "workers": 4, "min_amount": 0}})
    assert cfg.market_scan.timeframe == "1d"
    assert cfg.market_scan.top_n == 7
    assert cfg.market_scan.workers == 4
    assert is_main_board_symbol("600000")
    assert is_main_board_symbol("002436")
    assert not is_main_board_symbol("300750")
    assert not is_main_board_symbol("688981")
    assert is_chinext_symbol("300750")
    assert is_chinext_symbol("301308")
    assert is_star_market_symbol("688981")
    assert not is_symbol_allowed(
        "300750", chinext_enabled=False, star_market_enabled=False
    )
    assert is_symbol_allowed(
        "300750", chinext_enabled=True, star_market_enabled=False
    )
    assert not is_symbol_allowed(
        "688981", chinext_enabled=True, star_market_enabled=False
    )
    assert price_limit_filter_pct("600000") == 9.7
    assert price_limit_filter_pct("300750") == 19.5
    assert price_limit_filter_pct("300750", date(2020, 8, 21)) == 9.7
    assert price_limit_filter_pct("300750", date(2020, 8, 24)) == 19.5
    assert price_limit_filter_pct("688981") == 19.5
    assert minimum_buy_quantity("688981") == 200
    assert minimum_buy_quantity("300750") == 100


def test_paper_defaults_use_500k_and_board_permissions_are_closed():
    settings = PaperTradingSettings()
    assert settings.initial_cash == 500_000
    assert settings.chinext_enabled is False
    assert settings.star_market_enabled is False


def test_universe_provider_uses_fresh_cache_and_applies_filters(tmp_path):
    cache = tmp_path / "universe.json"
    items = [
        EquitySnapshot("600000", "浦发银行", 10, 1, 100, 50_000_000, 0, 0).to_dict(),
        EquitySnapshot("600001", "ST测试", 5, 1, 100, 60_000_000, 0, 0).to_dict(),
    ]
    cache.write_text(
        json.dumps({"fetched_at": datetime.now().isoformat(), "items": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    provider = EastMoneyUniverseProvider(cache_path=cache, cache_hours=18)
    result = provider.fetch_main_board(exclude_st=True, min_amount=30_000_000)
    assert provider.last_source == "cache"
    assert [item.symbol for item in result] == ["600000"]


def test_universe_provider_keeps_active_preopen_rows_with_zero_quote(tmp_path):
    cache = tmp_path / "universe.json"
    items = [
        EquitySnapshot("600000", "浦发银行", 0, 0, 0, 0, 100_000_000, 90_000_000).to_dict(),
        EquitySnapshot("600001", "退市占位", 0, 0, 0, 0, 0, 0).to_dict(),
    ]
    cache.write_text(
        json.dumps({"fetched_at": datetime.now().isoformat(), "items": items}, ensure_ascii=False),
        encoding="utf-8",
    )
    provider = EastMoneyUniverseProvider(cache_path=cache, cache_hours=18)
    result = provider.fetch_main_board(exclude_st=True, min_amount=0)
    assert [item.symbol for item in result] == ["600000"]


def test_confirmation_timeframe_is_always_higher_than_execution_period():
    service = AnalysisService(config_from_dict({"confirmation_timeframe": "60m"}))
    assert service.confirmation_timeframe_for("15m") == "60m"
    assert service.confirmation_timeframe_for("60m") == "1d"
    assert service.confirmation_timeframe_for("1d") is None


def test_monitor_analyzes_same_closed_bar_only_once(tmp_path):
    bars = _uptrend_bars()
    fetched = FetchResult("600000", "测试", "15m", tuple(bars), "fixture")
    result = RuleEngine(replace(RuleSettings(), min_trade_score=55)).analyze(
        symbol="600000", name="测试", timeframe="15m", bars=bars
    )

    class FakeService:
        analyze_calls = 0

        def confirmation_timeframe_for(self, _timeframe):
            return "60m"

        def fetch_main(self, _symbol, *, timeframe):
            assert timeframe == "15m"
            return fetched

        def analyze_fetch(self, _main, *, use_confirmation):
            assert use_confirmation is True
            self.analyze_calls += 1
            return result

    config = config_from_dict(
        {
            "watchlist": ["600000"],
            "poll_seconds": 3,
            "beep_on_opportunity": False,
            "reports_dir": str(tmp_path),
            "rules": {"min_trade_score": 55},
        }
    )
    fake = FakeService()
    with patch("pa_rule_engine.monitor.time.sleep", return_value=None):
        MarketMonitor(config, fake).run(["600000"], max_cycles=2)
    assert fake.analyze_calls == 1


def test_market_wide_scan_ranks_only_executable_opportunities():
    bars = tuple(_uptrend_bars())
    snapshots = (
        EquitySnapshot("600001", "低流动", 10, 1.0, 1000, 50_000_000, 0, 0),
        EquitySnapshot("600002", "高流动", 10, 1.0, 1000, 500_000_000, 0, 0),
        EquitySnapshot("600003", "近涨停", 10, 9.9, 1000, 900_000_000, 0, 0),
    )

    class FakeUniverse:
        def fetch_main_board(self, **_kwargs):
            return snapshots

    class FakeService:
        def __init__(self):
            settings = replace(RuleSettings(), min_trade_score=55, watch_score=40)
            self.engine = RuleEngine(settings)

        def fetch_main(self, symbol, *, timeframe):
            return FetchResult(symbol, symbol, timeframe, bars, "fixture")

        def confirmation_timeframe_for(self, _timeframe):
            return "60m"

        def analyze_fetch(self, fetched, *, use_confirmation):
            return self.engine.analyze(
                symbol=fetched.symbol,
                name=fetched.symbol,
                timeframe=fetched.timeframe,
                bars=fetched.bars,
                higher_bars=fetched.bars if use_confirmation else None,
                source="fixture",
            )

    config = config_from_dict(
        {
            "rules": {"min_trade_score": 55, "watch_score": 40},
            "market_scan": {
                "top_n": 1,
                "workers": 2,
                "min_amount": 0,
                "exclude_price_limits": True,
            },
        }
    )
    result = MarketWideScanner(config, FakeService(), FakeUniverse()).scan(progress=False)
    assert result.analyzed == 3
    assert result.confirmed == 2
    assert len(result.opportunities) == 1
    assert result.opportunities[0].snapshot.symbol == "600002"


def test_market_scan_uses_closed_daily_amount_instead_of_intraday_snapshot():
    bars = tuple(replace(bar, amount=50_000_000) for bar in _uptrend_bars())
    snapshots = (
        EquitySnapshot("600001", "早盘成交很少", 10, 1.0, 1000, 100_000, 0, 0),
        EquitySnapshot("600002", "前日成交足够", 10, 1.0, 1000, 120_000, 0, 0),
    )

    class FakeUniverse:
        kwargs = None

        def fetch_main_board(self, **kwargs):
            self.kwargs = kwargs
            return snapshots

    class FakeService:
        def __init__(self):
            settings = replace(RuleSettings(), min_trade_score=55, watch_score=40)
            self.engine = RuleEngine(settings)

        def fetch_main(self, symbol, *, timeframe):
            symbol_bars = (
                tuple(replace(bar, amount=10_000_000) for bar in bars)
                if symbol == "600001"
                else bars
            )
            return FetchResult(symbol, symbol, timeframe, symbol_bars, "fixture")

        def confirmation_timeframe_for(self, _timeframe):
            return None

        def analyze_fetch(self, fetched, *, use_confirmation):
            return self.engine.analyze(
                symbol=fetched.symbol,
                name=fetched.symbol,
                timeframe=fetched.timeframe,
                bars=fetched.bars,
                source="fixture",
            )

    universe = FakeUniverse()
    config = config_from_dict(
        {
            "rules": {"min_trade_score": 55, "watch_score": 40},
            "market_scan": {"min_amount": 30_000_000, "workers": 1},
        }
    )
    scanner = MarketWideScanner(config, FakeService(), universe)
    result = scanner.scan(progress=False)

    assert universe.kwargs["min_amount"] == 0.0
    assert result.universe_size == 2
    assert result.analyzed == 2
    assert result.liquidity_filtered == 1
    assert set(scanner.last_fetches) == {"600001", "600002"}


def test_market_monitor_skips_unchanged_closed_bar(tmp_path):
    bar_time = datetime(2026, 8, 7, 15, 0)
    scan_result = MarketScanResult(
        scanned_at=datetime(2026, 8, 8, 10, 0),
        timeframe="15m",
        bar_time=bar_time,
        universe_size=100,
        analyzed=100,
        preliminary_candidates=0,
        confirmed=0,
        error_count=0,
        duration_seconds=1.0,
        opportunities=(),
    )

    class FakeScanner:
        scan_calls = 0
        probe_calls = 0

        def scan(self, **_kwargs):
            self.scan_calls += 1
            return scan_result

        def latest_closed_bar_time(self, _timeframe):
            self.probe_calls += 1
            return bar_time

    config = config_from_dict(
        {
            "reports_dir": str(tmp_path),
            "beep_on_opportunity": False,
            "market_scan": {"interval_seconds": 3, "rescan_same_bar": False},
        }
    )
    fake = FakeScanner()
    with patch("pa_rule_engine.market_monitor.time.sleep", return_value=None):
        MarketWideMonitor(config, fake).run(max_cycles=2, interval_seconds=3)
    assert fake.scan_calls == 1
    assert fake.probe_calls == 1


def test_paper_broker_manual_buy_and_sell_preserve_cash_math(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "paper.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    buy_order = broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="BUY",
        quantity=100,
        price=10,
        current_price=10,
    )
    assert buy_order["status"] == "PENDING"
    assert broker.dashboard_state()["account"]["cash"] == 100_000
    broker.process_realtime_quote(
        "600000", 10, quoted_at=datetime(2026, 1, 5, 10, 0)
    )
    bought = broker.dashboard_state()
    assert bought["account"]["cash"] == 99_000
    assert bought["positions"][0]["quantity"] == 100

    sell_order = broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="SELL",
        quantity=100,
        price=11,
        current_price=10,
    )
    assert sell_order["status"] == "PENDING"
    broker.process_realtime_quote(
        "600000", 11, quoted_at=datetime(2026, 1, 5, 10, 30)
    )
    sold = broker.dashboard_state()
    assert sold["account"]["cash"] == 100_100
    assert sold["account"]["realized_pnl"] == 100
    assert sold["positions"] == []
    assert sold["performance"]["wins"] == 1


def test_paper_broker_reset_persists_explicit_initial_cash(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=1_000_000,
            database_path=str(tmp_path / "paper-reset.db"),
        )
    )
    broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="BUY",
        quantity=100,
        price=10,
    )

    broker.reset(500_000)

    dashboard = broker.dashboard_state()
    assert dashboard["account"]["initial_cash"] == 500_000
    assert dashboard["account"]["cash"] == 500_000
    assert dashboard["account"]["equity"] == 500_000
    assert dashboard["orders"] == []
    assert dashboard["positions"] == []


def test_board_permissions_block_all_buys_but_never_existing_position_sells(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=500_000,
            database_path=str(tmp_path / "board-permissions.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    with pytest.raises(Exception, match="创业板交易权限未开启"):
        broker.submit_manual_order(
            symbol="300750", name="宁德时代", side="BUY", quantity=100, price=100
        )
    with pytest.raises(Exception, match="科创板交易权限未开启"):
        broker.submit_manual_order(
            symbol="688981", name="中芯国际", side="BUY", quantity=100, price=50
        )
    enabled = broker.update_settings(
        {"chinext_enabled": True, "star_market_enabled": True}
    )
    assert enabled["chinext_enabled"] is True
    assert enabled["star_market_enabled"] is True
    with pytest.raises(Exception, match="至少需要200股"):
        broker.submit_manual_order(
            symbol="688981", name="中芯国际", side="BUY", quantity=100, price=50
        )
    order = broker.submit_manual_order(
        symbol="300750", name="宁德时代", side="BUY", quantity=100, price=100
    )
    assert order["status"] == "PENDING"
    broker.process_realtime_quote(
        "300750", 100, quoted_at=datetime(2026, 1, 5, 10, 0)
    )
    broker.update_settings({"chinext_enabled": False})
    sell = broker.submit_manual_order(
        symbol="300750", name="宁德时代", side="SELL", quantity=100, price=99
    )
    assert sell["status"] == "PENDING"


def test_disabling_board_permission_cancels_only_pending_buys(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=500_000,
            database_path=str(tmp_path / "disable-board-permission.db"),
            chinext_enabled=True,
            star_market_enabled=True,
        )
    )
    chinext = broker.submit_manual_order(
        symbol="300750", name="宁德时代", side="BUY", quantity=100, price=100
    )
    star = broker.submit_manual_order(
        symbol="688981", name="中芯国际", side="BUY", quantity=200, price=50
    )
    broker.update_settings({"chinext_enabled": False})
    orders = {item["id"]: item for item in broker.dashboard_state()["orders"]}
    assert orders[chinext["id"]]["status"] == "CANCELLED"
    assert orders[star["id"]]["status"] == "PENDING"


def test_star_market_order_sizes_follow_200_share_minimum(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=500_000,
            database_path=str(tmp_path / "star-order-size.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
            star_market_enabled=True,
        )
    )
    buy = broker.submit_manual_order(
        symbol="688981", name="中芯国际", side="BUY", quantity=251, price=50
    )
    broker.process_realtime_quote(
        "688981", 50, quoted_at=datetime(2026, 1, 5, 10, 0)
    )
    assert buy["status"] == "PENDING"
    rejected = broker.submit_manual_order(
        symbol="688981", name="中芯国际", side="SELL", quantity=51, price=49
    )
    broker.process_realtime_quote(
        "688981", 49, quoted_at=datetime(2026, 1, 6, 10, 0)
    )
    state = broker.dashboard_state()
    rejected = next(item for item in state["orders"] if item["id"] == rejected["id"])
    assert rejected["status"] == "REJECTED"
    assert "单笔卖出至少200股" in rejected["message"]
    sell = broker.submit_manual_order(
        symbol="688981", name="中芯国际", side="SELL", quantity=251, price=49
    )
    broker.process_realtime_quote(
        "688981", 49, quoted_at=datetime(2026, 1, 6, 10, 1)
    )
    assert sell["status"] == "PENDING"


def test_pending_buys_reserve_dynamic_remaining_cash(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "reserved-buy-budget.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            risk_per_trade_pct=0.1,
            max_position_pct=0.6,
            max_positions=3,
        )
    )

    def opportunity(symbol: str):
        return {
            "analysis": {
                "symbol": symbol,
                "name": symbol,
                "bar_time": "2026-01-01T15:00:00",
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

    first = broker.submit_signal(opportunity("600000"))
    second = broker.submit_signal(opportunity("600001"))
    third = broker.submit_signal(opportunity("600002"))

    assert first is not None and first["quantity"] == 6000
    assert second is not None and second["quantity"] == 4000
    assert third is None
    pending_value = sum(
        order["quantity"] * order["requested_price"]
        for order in broker.dashboard_state()["orders"]
        if order["status"] == "PENDING" and order["side"] == "BUY"
    )
    assert pending_value == 100_000


def test_strict_switch_setting_persists_and_sell_exit_does_not_consume_slot(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "controlled-switch.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            risk_per_trade_pct=0.01,
            max_position_pct=0.2,
            max_positions=2,
        )
    )
    assert broker.get_settings()["strict_switch_protection"] is True
    assert broker.update_settings({"strict_switch_protection": False})[
        "strict_switch_protection"
    ] is False

    old = {
        "analysis": {
            "symbol": "600000",
            "name": "旧策略仓",
            "bar_time": "2026-01-01T15:00:00",
            "primary": {
                "strategy": "trend_pullback",
                "score": 90,
                "plan": {
                    "order_type": "stop",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 20.0,
                    "target2": 30.0,
                },
            },
        }
    }
    broker.submit_signal(old)
    broker.set_auto_enabled(True)
    broker.process_realtime_quote(
        "600000", 10.0, quoted_at=datetime(2026, 1, 2, 10, 0)
    )
    assert broker.queue_strict_route_exits("range_rotation_sentiment")
    assert broker.cancel_pending_signals("手动切换，只撤销旧买单") == 0
    pending_sells = [
        order
        for order in broker.dashboard_state()["orders"]
        if order["status"] == "PENDING" and order["side"] == "SELL"
    ]
    assert len(pending_sells) == 1
    assert pending_sells[0]["source"] == "ROUTE_EXIT"

    new = {
        "analysis": {
            "symbol": "600001",
            "name": "新策略候选",
            "bar_time": "2026-01-02T15:00:00",
            "primary": {
                "strategy": "range_rotation_sentiment",
                "score": 90,
                "plan": {
                    "order_type": "limit",
                    "direction": "long",
                    "entry": 10.0,
                    "stop": 9.0,
                    "target1": 12.0,
                    "target2": 14.0,
                },
            },
        }
    }
    assert broker.submit_signal(new) is not None


def test_paper_signal_becomes_pending_then_triggers_on_later_bar(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "paper.db"),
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
            "name": "浦发银行",
            "bar_time": "2026-01-01T00:00:00",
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
    order = broker.submit_signal(opportunity)
    assert order is not None
    assert order["status"] == "PENDING"

    trigger_bar = Bar(datetime(2026, 1, 2), 9.8, 10.5, 9.5, 10.2, 1000)
    broker.process_bar("600000", trigger_bar)
    after_entry = broker.dashboard_state()
    assert after_entry["positions"][0]["quantity"] == 1000
    assert after_entry["orders"][0]["status"] == "FILLED"

    target_bar = Bar(datetime(2026, 1, 3), 10.4, 11.2, 10.2, 11.0, 1000)
    broker.process_bar("600000", target_bar)
    after_target = broker.dashboard_state()
    assert after_target["positions"][0]["quantity"] == 500
    assert after_target["positions"][0]["target1_hit"] == 1
    assert after_target["positions"][0]["stop_loss"] == after_target["positions"][0]["avg_cost"]


def test_paper_hard_loss_cap_tightens_stop_after_fill_and_keeps_t1(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "paper-hard-stop.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            risk_per_trade_pct=0.01,
            max_position_pct=0.15,
            hard_stop_loss_pct=12,
        )
    )
    order = broker.submit_signal(
        {
            "analysis": {
                "symbol": "600000",
                "name": "浦发银行",
                "bar_time": "2026-01-01T00:00:00",
                "primary": {
                    "strategy": "trend_pullback",
                    "score": 88,
                    "plan": {
                        "order_type": "stop",
                        "direction": "long",
                        "entry": 10.0,
                        "stop": 8.0,
                        "target1": 12.0,
                        "target2": 14.0,
                    },
                },
            }
        }
    )
    assert order is not None

    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 2), 9.8, 10.5, 8.5, 9.5, 1000)
    )
    position = broker.dashboard_state()["positions"][0]
    assert position["initial_stop"] == 8.0
    assert position["hard_stop"] == 8.8
    assert position["stop_loss"] == 8.8

    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 3), 9.0, 9.1, 8.7, 8.9, 1000)
    )
    state = broker.dashboard_state()
    assert state["positions"] == []
    assert state["trades"][0]["reason"] == "12%硬止损"
    assert state["trades"][0]["price"] == 8.8


def test_paper_limit_signal_receives_gap_down_open_price(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "paper-limit.db"),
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
            "name": "浦发银行",
            "bar_time": "2026-01-01T00:00:00",
            "primary": {
                "strategy": "range_rotation_sentiment",
                "score": 88,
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
    order = broker.submit_signal(opportunity)
    assert order is not None
    assert order["order_type"] == "LIMIT"

    broker.process_bar(
        "600000", Bar(datetime(2026, 1, 2), 9.5, 9.9, 9.2, 9.7, 1000)
    )

    trades = broker.dashboard_state()["trades"]
    assert trades[0]["price"] == 9.5
