from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

import pa_rule_engine.realtime as realtime_module
from pa_rule_engine.config import PaperTradingSettings
from pa_rule_engine.dashboard import _has_fresh_session_quote
from pa_rule_engine.paper_broker import PaperBroker, PaperTradingError
from pa_rule_engine.realtime import EastMoneyRealtimeProvider, RealtimeQuote


class _Response:
    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {
            "data": {
                "diff": [
                    {
                        "f2": 1348.99,
                        "f3": 3.04,
                        "f5": 57108,
                        "f6": 7_676_638_163,
                        "f12": "600519",
                        "f14": "贵州茅台",
                        "f15": 1359.97,
                        "f16": 1318.08,
                        "f17": 1325.0,
                        "f18": 1309.22,
                        "f124": 1_786_340_940,
                    }
                ]
            }
        }


def test_realtime_provider_maps_batch_snapshot_and_caches(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_get(url, **kwargs):  # noqa: ANN001
        calls.append((url, kwargs))
        return _Response()

    monkeypatch.setattr(realtime_module, "_http", SimpleNamespace(get=fake_get))
    monkeypatch.setattr(realtime_module, "_CURL_CFFI", False)
    provider = EastMoneyRealtimeProvider(cache_seconds=60)

    first = provider.fetch("600519")
    second = provider.fetch("600519")

    assert first is second
    assert len(calls) == 1
    assert calls[0][1]["params"]["secids"] == "1.600519"
    assert first.name == "贵州茅台"
    assert first.price == 1348.99
    assert first.previous_close == 1309.22
    assert first.volume == 57108
    assert first.amount == 7_676_638_163
    assert first.to_dict()["close"] == first.price


def test_mark_to_market_refreshes_account_without_creating_trade(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=200_000,
            database_path=str(tmp_path / "paper.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    broker.submit_manual_order(
        symbol="600519",
        name="贵州茅台",
        side="BUY",
        quantity=100,
        price=1000,
        current_price=1000,
    )
    broker.process_realtime_quote(
        "600519", 1000, quoted_at=datetime(2026, 8, 10, 10, 0)
    )
    before = broker.dashboard_state()
    curve_count = len(before["equity_curve"])
    trade_count = len(before["trades"])

    assert broker.mark_to_market({"600519": 1100}, marked_at="2026-08-10T14:45:00") == 1
    after = broker.dashboard_state()

    assert after["positions"][0]["last_price"] == 1100
    assert after["positions"][0]["unrealized_pnl"] == 10_000
    assert after["account"]["market_value"] == 110_000
    assert len(after["trades"]) == trade_count
    assert len(after["equity_curve"]) == curve_count


def test_intraday_equity_sampler_only_advances_during_market_hours(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=200_000,
            database_path=str(tmp_path / "intraday-equity.db"),
        )
    )

    assert not broker.record_intraday_equity(datetime(2026, 8, 14, 9, 29, 59))
    assert broker.record_intraday_equity(datetime(2026, 8, 14, 9, 30, 0))
    assert not broker.record_intraday_equity(datetime(2026, 8, 14, 9, 30, 30))
    assert broker.record_intraday_equity(datetime(2026, 8, 14, 9, 31, 0))
    assert not broker.record_intraday_equity(datetime(2026, 8, 14, 11, 31, 0))
    assert broker.record_intraday_equity(datetime(2026, 8, 14, 13, 0, 0))
    assert not broker.record_intraday_equity(datetime(2026, 8, 14, 15, 1, 0))

    sampled = [
        point["recorded_at"]
        for point in broker.dashboard_state()["equity_curve"]
        if point["recorded_at"].startswith("2026-08-14T")
    ]
    assert sampled[-3:] == [
        "2026-08-14T09:30:00",
        "2026-08-14T09:31:00",
        "2026-08-14T13:00:00",
    ]


def test_equity_curve_returns_newest_rows_and_collapses_same_second(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=200_000,
            database_path=str(tmp_path / "newest-equity.db"),
        )
    )
    with broker._lock, broker._connect() as conn:  # noqa: SLF001
        conn.execute("DELETE FROM equity_snapshots")
        for index in range(1005):
            recorded_at = f"2026-08-14T09:{30 + index // 60:02d}:{index % 60:02d}"
            conn.execute(
                "INSERT INTO equity_snapshots(recorded_at,cash,market_value,equity,realized_pnl,unrealized_pnl) "
                "VALUES(?,?,?,?,?,?)",
                (recorded_at, 200_000, 0, 200_000 + index, 0, index),
            )
        conn.execute(
            "INSERT INTO equity_snapshots(recorded_at,cash,market_value,equity,realized_pnl,unrealized_pnl) "
            "VALUES(?,?,?,?,?,?)",
            (recorded_at, 200_000, 0, 999_999, 0, 799_999),
        )

    curve = broker.dashboard_state()["equity_curve"]

    assert curve[-1]["equity"] == 999_999
    assert curve[-1]["recorded_at"] == recorded_at
    assert sum(point["recorded_at"] == recorded_at for point in curve) == 1


def test_equity_curve_hides_off_session_points_and_keeps_last_point_per_minute(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=200_000,
            database_path=str(tmp_path / "session-only-equity.db"),
        )
    )
    with broker._lock, broker._connect() as conn:  # noqa: SLF001
        conn.execute("DELETE FROM equity_snapshots")
        for timestamp, equity in (
            ("2026-08-14T09:25:00", 199_000),
            ("2026-08-14T09:30:05", 200_100),
            ("2026-08-14T09:30:55", 200_200),
            ("2026-08-14T11:45:00", 188_000),
            ("2026-08-14T13:00:01", 200_300),
            ("2026-08-14T15:10:00", 177_000),
        ):
            conn.execute(
                "INSERT INTO equity_snapshots(recorded_at,cash,market_value,equity,realized_pnl,unrealized_pnl) "
                "VALUES(?,?,?,?,?,?)",
                (timestamp, 200_000, 0, equity, 0, equity - 200_000),
            )

    curve = broker.dashboard_state()["equity_curve"]

    assert [(point["recorded_at"], point["equity"]) for point in curve] == [
        ("2026-08-14T09:30:55", 200_200),
        ("2026-08-14T13:00:01", 200_300),
    ]


def test_fresh_quote_proves_real_trading_day_before_curve_sampling():
    def quote(last_trade_time: str) -> RealtimeQuote:
        return RealtimeQuote(
            symbol="600000",
            name="浦发银行",
            price=10.0,
            pct_change=0.0,
            open=10.0,
            high=10.0,
            low=10.0,
            previous_close=10.0,
            volume=1,
            amount=10.0,
            last_trade_time=last_trade_time,
            received_at="2026-08-20T10:00:01",
        )

    now = datetime(2026, 8, 20, 10, 0, 0)
    assert _has_fresh_session_quote({"600000": quote("2026-08-20T09:59:58")}, now)
    assert not _has_fresh_session_quote(
        {"600000": quote("2026-08-19T15:00:00")}, now
    )
    assert not _has_fresh_session_quote(
        {"600000": quote("2026-08-20T09:20:00")}, now
    )


def test_realtime_quote_triggers_pending_buy_and_later_profit_exit(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "realtime-orders.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=True,
            tp1_exit_pct=0.5,
        )
    )
    broker.submit_signal(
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
                        "stop": 9.0,
                        "target1": 11.0,
                        "target2": 12.0,
                    },
                },
            }
        }
    )
    broker.set_auto_enabled(True)

    # Signals are based on a completed day and cannot fill on that same date.
    assert broker.process_realtime_quote(
        "600000", 10.2, quoted_at=datetime(2026, 1, 1, 10, 0)
    ) == []
    assert broker.dashboard_state()["positions"] == []

    buy_messages = broker.process_realtime_quote(
        "600000", 10.2, quoted_at=datetime(2026, 1, 2, 10, 0)
    )
    after_buy = broker.dashboard_state()
    assert buy_messages == ["600000 盘中自动买入已触发"]
    assert after_buy["orders"][0]["status"] == "FILLED"
    assert after_buy["positions"][0]["quantity"] == 1000

    # A-share T+1 still applies even when a target is reached intraday.
    broker.process_realtime_quote(
        "600000", 11.2, quoted_at=datetime(2026, 1, 2, 14, 0)
    )
    assert broker.dashboard_state()["positions"][0]["quantity"] == 1000

    sell_messages = broker.process_realtime_quote(
        "600000", 11.2, quoted_at=datetime(2026, 1, 5, 10, 0)
    )
    after_sell = broker.dashboard_state()
    assert sell_messages == ["600000 达到第一盈利目标"]
    assert after_sell["positions"][0]["quantity"] == 500
    assert after_sell["positions"][0]["target1_hit"] == 1


def test_manual_buy_stays_pending_outside_continuous_auction(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "manual-session.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    order = broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="BUY",
        quantity=100,
        price=10,
        current_price=10.2,
    )
    assert order["status"] == "PENDING"
    assert order["order_type"] == "LIMIT"

    for quote_time in (
        datetime(2026, 1, 5, 9, 29),
        datetime(2026, 1, 5, 11, 31),
        datetime(2026, 1, 5, 15, 1),
    ):
        assert broker.process_realtime_quote(
            "600000", 9.9, quoted_at=quote_time
        ) == []
    assert broker.dashboard_state()["orders"][0]["status"] == "PENDING"
    assert broker.dashboard_state()["positions"] == []

    messages = broker.process_realtime_quote(
        "600000", 9.9, quoted_at=datetime(2026, 1, 6, 9, 30)
    )
    assert messages == ["600000 盘中手动挂单买入已触发"]
    assert broker.dashboard_state()["orders"][0]["status"] == "FILLED"


def test_marketable_manual_limit_orders_fill_immediately_in_session(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "marketable-limit.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    bought = broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="BUY",
        quantity=100,
        price=10.5,
        current_price=10,
        order_type="LIMIT",
        quoted_at=datetime(2026, 1, 5, 10, 0),
    )
    assert bought["status"] == "FILLED"
    assert broker.dashboard_state()["trades"][0]["price"] == 10

    sold = broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="SELL",
        quantity=100,
        price=9.5,
        current_price=10,
        order_type="LIMIT",
        quoted_at=datetime(2026, 1, 5, 10, 1),
    )
    assert sold["status"] == "FILLED"
    assert broker.dashboard_state()["positions"] == []


def test_explicit_condition_order_does_not_use_limit_semantics(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "condition-up.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    order = broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="BUY",
        quantity=100,
        price=10.5,
        current_price=10,
        order_type="CONDITION_UP",
        quoted_at=datetime(2026, 1, 5, 10, 0),
    )
    assert order["status"] == "PENDING"
    assert broker.process_realtime_quote(
        "600000", 10.4, quoted_at=datetime(2026, 1, 5, 10, 1)
    ) == []
    assert broker.process_realtime_quote(
        "600000", 10.5, quoted_at=datetime(2026, 1, 5, 10, 2)
    ) == ["600000 盘中手动挂单买入已触发"]


def test_manual_sell_is_rejected_at_submission_when_t1_has_no_sellable_shares(
    tmp_path, monkeypatch
):
    # Keep the T+1 unit test deterministic when the suite is run on a weekend.
    monkeypatch.setattr(
        "pa_rule_engine.paper_broker.order_matching_session_open", lambda _value: True
    )
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "manual-sell.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=True,
        )
    )
    trade_time = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    broker.submit_manual_order(
        symbol="600000",
        name="浦发银行",
        side="BUY",
        quantity=100,
        price=10,
        current_price=10,
    )
    broker.process_realtime_quote(
        "600000", 10, quoted_at=trade_time
    )
    with pytest.raises(PaperTradingError, match=r"T\+1限制：当前可卖0股"):
        broker.submit_manual_order(
            symbol="600000",
            name="浦发银行",
            side="SELL",
            quantity=100,
            price=9.5,
            current_price=10,
            order_type="LIMIT",
            quoted_at=trade_time.replace(minute=30),
        )

    position = broker.dashboard_state()["positions"][0]
    assert position["sellable_quantity"] == 0
    assert position["available_sell_quantity"] == 0
    assert position["t1_locked"] is True


def test_auto_signal_pauses_but_manual_condition_still_matches_when_auto_off(tmp_path):
    broker = PaperBroker(
        PaperTradingSettings(
            initial_cash=100_000,
            database_path=str(tmp_path / "auto-pause.db"),
            commission_rate=0,
            min_commission=0,
            stamp_duty_rate=0,
            slippage_bps=0,
            enforce_t1=False,
        )
    )
    broker.submit_signal(
        {
            "analysis": {
                "symbol": "600000",
                "name": "浦发银行",
                "bar_time": "2026-01-02T15:00:00",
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
    )
    broker.submit_manual_order(
        symbol="000001",
        name="平安银行",
        side="BUY",
        quantity=100,
        price=10,
        current_price=10,
    )

    assert broker.process_realtime_quote(
        "600000", 10.2, quoted_at=datetime(2026, 1, 5, 10, 0)
    ) == []
    manual_messages = broker.process_realtime_quote(
        "000001", 10, quoted_at=datetime(2026, 1, 5, 10, 0)
    )
    assert manual_messages == ["000001 盘中手动挂单买入已触发"]
    state = broker.dashboard_state()
    auto_order = next(order for order in state["orders"] if order["symbol"] == "600000")
    assert auto_order["status"] == "PENDING"
