from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import pa_rule_engine.data as data_module
import pa_rule_engine.dashboard as dashboard_module
from pa_rule_engine.background_checks import BackgroundChecks
from pa_rule_engine.config import AppConfig, PaperTradingSettings
from pa_rule_engine.dashboard import DashboardApplication
from pa_rule_engine.data import DataError, EastMoneyProvider
from pa_rule_engine.market import MarketScanResult
from pa_rule_engine.paper_broker import PaperBroker, PaperTradingError
from pa_rule_engine.strategy_router import TREND


PARAMS = {"secid": "1.600000", "klt": "101"}


def response(code="600000", rows=None):
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
        "data": {"code": code, "klines": ["2026-09-29,10,10,11,9,100,100000"] if rows is None else rows}})


def setup_transport(monkeypatch, get):
    monkeypatch.setattr(data_module, "_http", SimpleNamespace(get=get))
    monkeypatch.setattr(data_module, "_CURL_CFFI", False)


def test_network_circuit_stops_repeating_failed_full_market_requests(monkeypatch):
    get = Mock(side_effect=RuntimeError("curl: (56) Connection closed abruptly"))
    setup_transport(monkeypatch, get)
    provider = EastMoneyProvider(attempts=1)
    for _ in range(3):
        with pytest.raises(DataError, match="连接中途断开"):
            provider._request(PARAMS)
    count = get.call_count
    with pytest.raises(DataError, match="冷却重试"):
        provider._request(PARAMS)
    assert get.call_count == count == 9


def test_circuit_recovery_clears_failures_and_uses_fresh_response(monkeypatch):
    get = Mock(return_value=response())
    setup_transport(monkeypatch, get)
    provider = EastMoneyProvider(attempts=1)
    provider._network_failures = 3
    provider._retry_after = 0.
    result = provider._request(PARAMS)
    assert result["data"]["code"] == "600000"
    assert provider._network_failures == 0 and provider._retry_after == 0


def test_empty_payload_and_wrong_stock_are_not_accepted_as_recovery(monkeypatch):
    for result in (response(rows=[]), response("600001")):
        setup_transport(monkeypatch, Mock(return_value=result))
        provider = EastMoneyProvider(attempts=1)
        with pytest.raises(DataError):
            provider._request(PARAMS)
        assert provider._last_good_request == 0


def test_bad_connection_falls_back_and_remembers_successful_host(monkeypatch):
    get = Mock(side_effect=[RuntimeError("connection closed"), response(), response()])
    setup_transport(monkeypatch, get)
    provider = EastMoneyProvider(attempts=1)
    provider._request(PARAMS)
    provider._request(PARAMS)
    urls = [call.args[0] for call in get.call_args_list]
    assert "33.push2his" in urls[1] and urls[2] == urls[1]


def test_connection_is_reused_within_worker(monkeypatch):
    session = SimpleNamespace(get=Mock(return_value=response()), close=Mock())
    factory = Mock(return_value=session)
    monkeypatch.setattr(data_module, "_http", SimpleNamespace(Session=factory))
    monkeypatch.setattr(data_module, "_CURL_CFFI", False)
    provider = EastMoneyProvider(attempts=1)
    provider._request(PARAMS)
    provider._request(PARAMS)
    assert factory.call_count == 1 and session.get.call_count == 2


def test_request_deadline_limits_total_retries(monkeypatch):
    now = [100.]
    monkeypatch.setattr(data_module.time, "monotonic", lambda: now[0])
    def get(*args, **kwargs):
        now[0] += 20
        raise RuntimeError("timeout")
    fake = Mock(side_effect=get)
    setup_transport(monkeypatch, fake)
    with pytest.raises(DataError, match="超时"):
        EastMoneyProvider(attempts=3)._request(PARAMS)
    assert fake.call_count == 1


def test_background_hung_kline_does_not_block_other_tasks_or_duplicate():
    checks = BackgroundChecks()
    entered, release, matched = threading.Event(), threading.Event(), threading.Event()
    def slow():
        entered.set()
        release.wait(2)
    try:
        assert checks.launch("日K", slow)
        assert entered.wait(1)
        assert not checks.launch("日K", slow)
        assert checks.launch("挂单", matched.set)
        assert matched.wait(1)
    finally:
        release.set()


def test_background_failure_backoff_skip_and_actual_recovery():
    checks = BackgroundChecks()
    checks._items["日K"] = {"name": "日K", "running": True, "failures": 0, "due": 0., "error": None}
    checks._run("日K", Mock(side_effect=RuntimeError("curl: (56) Connection closed abruptly")), 30.)
    row = checks.snapshot()[0]
    assert row["failures"] == 1 and "连接中途断开" in row["error"]
    assert not checks.launch("日K", lambda: None)
    checks._run("日K", lambda: False, 30.)
    assert checks.snapshot()[0]["error"]
    checks._run("日K", lambda: True, 30.)
    row = checks.snapshot()[0]
    assert row["failures"] == 0 and row["error"] is None and row["retry_at"] is None


def app_stub():
    app = DashboardApplication.__new__(DashboardApplication)
    base = AppConfig()
    app.config = replace(base, market_regime=replace(base.market_regime, enabled=True))
    app._status_lock = threading.RLock()
    app._scan_status = {"running": False, "stage": "idle"}
    app._scan_retry_at = 0.
    app._regime_state = {"available": True, "date": "2026-09-29"}
    app._load_latest_scan = lambda: {}
    return app


def scan_result(analyzed=100, universe=100):
    return MarketScanResult(datetime(2026, 9, 30, 10), "1d", datetime(2026, 9, 29),
                            universe, analyzed, 0, 0, universe-analyzed, 1., ())


def test_incomplete_scan_and_misaligned_date_cannot_advance_router():
    app = app_stub()
    with pytest.raises(DataError, match="不足95%"):
        app._validate_scan_data(scan_result(86))
    app._validate_scan_data(scan_result(98))
    with pytest.raises(DataError, match="不一致"):
        app._validate_scan_data(replace(scan_result(), bar_time=datetime(2026, 9, 28)))
    app._regime_state["available"] = False
    with pytest.raises(DataError):
        app._validate_scan_data(scan_result())


def test_empty_scan_is_not_successful_empty_radar():
    with pytest.raises(DataError):
        app_stub()._validate_scan_data(replace(scan_result(0), bar_time=None))


def test_failed_scan_cannot_sync_previous_opportunities():
    app = app_stub()
    app._scan_status["stage"] = "data_error"
    app._load_latest_scan = Mock(side_effect=AssertionError("must not import stale report"))
    with pytest.raises(PaperTradingError, match="行情不完整"):
        app.sync_latest_signals()
    app._load_latest_scan.assert_not_called()


def test_saved_incomplete_report_cannot_be_synced_after_restart():
    app = app_stub()
    app._load_latest_scan = lambda: {"universe_size": 100, "analyzed": 86}
    with pytest.raises(PaperTradingError, match="覆盖不足"):
        app.sync_latest_signals()


def test_stale_stock_days_cannot_advance_strategy():
    app = app_stub()
    app.scanner = SimpleNamespace(last_fetches={str(i): SimpleNamespace(
        bars=[SimpleNamespace(time=datetime(2026, 9, 29 if i < 90 else 28))]) for i in range(100)})
    with pytest.raises(DataError, match="不混用旧日K"):
        app._validate_scan_data(scan_result())


def test_unknown_a500_does_not_unlock_existing_entry_protection(tmp_path):
    app = app_stub()
    app.broker = PaperBroker(PaperTradingSettings(database_path=str(tmp_path/"paper.db")))
    app.broker.set_auto_entry_gate(TREND, blocked=True, reason="已有弱势保护")
    before = app.broker.get_auto_entry_gate(TREND)
    result = app._sync_automatic_trend_entry_gate({"available": False, "state": "unknown"})
    assert result == before
    assert app.broker.get_auto_entry_gate(TREND)["blocked"] is True


def test_checked_regime_raises_on_unavailable_data():
    app = app_stub()
    app._refresh_market_regime = lambda: {"available": False, "reason": "行情断开"}
    with pytest.raises(DataError, match="行情断开"):
        app._checked_market_regime()


def test_matching_one_stock_failure_does_not_skip_other_orders(monkeypatch):
    app = app_stub()
    quote = SimpleNamespace(last_trade_time=datetime.now().isoformat(), price=10.)
    app._refresh_realtime_open_marks = lambda: {"600000": quote, "600001": quote}
    app.realtime_provider = SimpleNamespace(last_error=None)
    app.broker = SimpleNamespace(process_realtime_quote=Mock(side_effect=[ValueError("bad order"), None]),
                                 record_intraday_equity=Mock())
    monkeypatch.setattr(dashboard_module, "order_matching_session_open", lambda now: True)
    monkeypatch.setattr(dashboard_module, "_has_fresh_session_quote", lambda quotes, now: False)
    with pytest.raises(DataError):
        app._realtime_tick()
    assert app.broker.process_realtime_quote.call_count == 2


def test_failed_full_scan_is_not_marked_as_scheduled_checkpoint(monkeypatch):
    app = app_stub()
    app._scan_status["running"] = True
    app.broker = Mock()
    assert app._market_check_tick() is False
    app.broker.set_metadata.assert_not_called()


def test_new_day_probe_reuses_recent_successful_a500_not_another_stock(monkeypatch):
    app = app_stub()
    app._regime_refreshed_at = datetime.now()
    app.broker = SimpleNamespace(dashboard_state=lambda: {"account": {"auto_enabled": True}},
                                 get_metadata=lambda key: "2026-09-29T00:00:00")
    app.scanner = SimpleNamespace(latest_closed_bar_time=Mock(side_effect=AssertionError("redundant request")))
    monkeypatch.setattr(dashboard_module, "_scheduled_strategy_checkpoint", lambda now: None)
    assert app._market_check_tick() is True
    app.scanner.latest_closed_bar_time.assert_not_called()


def test_unavailable_a500_is_not_used_as_new_day_signal(monkeypatch):
    app = app_stub()
    app._regime_refreshed_at = datetime.now()
    app._regime_state["available"] = False
    app.broker = SimpleNamespace(dashboard_state=lambda: {"account": {"auto_enabled": True}})
    monkeypatch.setattr(dashboard_module, "_scheduled_strategy_checkpoint", lambda now: None)
    with pytest.raises(DataError, match="不会用旧日期"):
        app._market_check_tick()


def test_saved_partial_scan_retried_even_if_old_version_marked_day_complete(monkeypatch):
    app = app_stub()
    app.broker = SimpleNamespace(dashboard_state=lambda: {"account": {"auto_enabled": True}})
    app._load_latest_scan = lambda: {"universe_size": 100, "analyzed": 86}
    app.start_scan = Mock(return_value=True)
    monkeypatch.setattr(dashboard_module, "_scheduled_strategy_checkpoint", lambda now: None)
    assert app._market_check_tick() is True
    assert app.start_scan.call_args.kwargs["trigger"] == "incomplete_retry"


def test_scan_job_stops_before_router_and_order_changes_on_incomplete_data(monkeypatch):
    app = app_stub()
    app._checked_market_regime = lambda: True
    app._restart_queued_permission_scan = lambda: False
    app._board_permission_snapshot = lambda x: x
    app.broker = SimpleNamespace(get_settings=lambda: {}, expire_pending_auto_signals=Mock(),
                                 cancel_pending_signals=Mock(), sync_signals=Mock())
    app.active_strategy = "strict_single_cash_gate_405"
    app.execution_strategy = TREND
    app.scanner = SimpleNamespace(scan=lambda **kwargs: scan_result(86))
    app._update_portfolio_route = Mock()
    app._scan_job(True, True, "manual", None)
    assert app._scan_status["stage"] == "data_error"
    app._update_portfolio_route.assert_not_called()
    app.broker.expire_pending_auto_signals.assert_not_called()
    app.broker.cancel_pending_signals.assert_not_called()
    app.broker.sync_signals.assert_not_called()
