from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
import time

import pytest

import pa_rule_engine.market_feeds as feeds
import pa_rule_engine.data as data
from pa_rule_engine.data import DataError, FetchResult
from pa_rule_engine.models import Bar
from pa_rule_engine.realtime import EastMoneyRealtimeProvider
from pa_rule_engine.market_feeds import (
    ResilientKlineProvider, ResilientRealtimeProvider, ResilientUniverseProvider,
    parse_tencent_day, parse_tencent_quotes, qualified_symbol, validate_bars,
)


def row(day="2026-09-29", volume="1000"):
    return [day, "10", "10.5", "11", "9", volume, {}, "2.5", "105", ""]


def result(source="tencent-daily", day="2026-09-29"):
    return FetchResult("600000", "浦发银行", "1d", (parse_tencent_day(row(day), "sh600000"),), source)


class FrozenTime(datetime):
    instant = datetime(2026, 9, 30, 10, 1)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.replace(tzinfo=tz)


@pytest.fixture
def frozen(monkeypatch):
    FrozenTime.instant = datetime(2026, 9, 30, 10, 1)
    monkeypatch.setattr(feeds, "datetime", FrozenTime)
    monkeypatch.setattr(data, "datetime", FrozenTime)
    return FrozenTime


@pytest.mark.parametrize("symbol,expected", [
    ("sh.000510", "sh000510"), ("sh000510", "sh000510"),
    ("000510", "sz000510"), ("600000", "sh600000"), ("300750", "sz300750"),
])
def test_explicit_index_exchange_is_preserved(symbol, expected):
    assert qualified_symbol(symbol) == expected


def test_volume_amount_and_turnover_units():
    main = parse_tencent_day(row(), "sh600000")
    star = parse_tencent_day(row(volume="100000"), "sh688981")
    assert main.volume == star.volume == 1000
    assert main.amount == star.amount == 1_050_000
    assert main.turnover_rate == 2.5


@pytest.mark.parametrize("bad", [row()[:6], row()[:8]])
def test_missing_fields_are_not_fabricated(bad):
    with pytest.raises(DataError):
        parse_tencent_day(bad, "sh600000")


@pytest.mark.parametrize("updates", [
    {"close": float("nan")}, {"volume": -1}, {"amount": 0}, {"high": 9.9},
    {"time": datetime(2099, 1, 1)},
])
def test_invalid_market_bars_fail_closed(updates):
    with pytest.raises((DataError, ValueError)):
        validate_bars([replace(result().bars[0], **updates)])


def test_duplicate_dates_rejected():
    with pytest.raises(DataError):
        validate_bars([result().bars[0], result().bars[0]])


def test_adjusted_stock_cannot_silently_use_raw_prices():
    provider = ResilientKlineProvider()
    provider.tencent.get = Mock(return_value=SimpleNamespace(json=lambda: {
        "code": 0, "data": {"sh600000": {"day": [row()]}}}))
    provider.sina.get = Mock(return_value=SimpleNamespace(text=
        'var sh600000qfq={"total":1,"data":[{"d":"1900-01-01","f":"1.1"}]}'))
    with pytest.raises(DataError, match="复权"):
        provider._daily("sh600000", "1d", 180, "qfq", True)


def test_raw_day_only_allowed_with_independent_identity_factor_proof(frozen):
    provider = ResilientKlineProvider()
    provider.tencent.get = Mock(return_value=SimpleNamespace(json=lambda: {
        "code": 0, "data": {"sh688981": {"day": [row()]}}}))
    provider.sina.get = Mock(return_value=SimpleNamespace(text=
        'var sh688981qfq={"total":1,"data":[{"d":"1900-01-01","f":"1"}]}\n/* comment */'))
    fetched = provider._daily("sh688981", "1d", 180, "qfq", True)
    assert fetched.source == "tencent-daily+identity-verified"
    provider.sina.get = Mock(return_value=SimpleNamespace(text=
        'var sh688981qfq={"total":1,"data":[{"d":"2026-09-30","f":"1"}]}'))
    with pytest.raises(DataError):
        provider._daily("sh688981", "1d", 180, "qfq", True)


def test_index_raw_history_is_allowed_and_today_daily_not_closed(frozen):
    provider = ResilientKlineProvider()
    provider.tencent.get = Mock(return_value=SimpleNamespace(json=lambda: {
        "code": 0, "data": {"sh000510": {"day": [row(), row("2026-09-30")]}}}))
    fetched = provider._daily("sh000510", "1d", 1000, "none", True)
    assert [b.time.day for b in fetched.bars] == [29]
    assert ",1005," in provider.tencent.get.call_args.kwargs["params"]["param"]


def test_fallback_replaces_whole_series_and_preserves_exchange(frozen):
    provider = ResilientKlineProvider()
    provider._daily = Mock(side_effect=DataError("断连"))
    provider.eastmoney.fetch = Mock(return_value=replace(result("eastmoney"), symbol="000510"))
    fetched = provider.fetch("sh.000510", "1d", bars=1000, adjust="none")
    assert fetched.source == "eastmoney"
    assert provider.eastmoney.fetch.call_args.args[0] == "sh.000510"
    assert provider.status()["last_fallback"]["source"] == "eastmoney"


def test_new_index_close_invalidates_lagging_stock_cache(frozen):
    provider = ResilientKlineProvider()
    provider._fetch_live = Mock(side_effect=[result(), result(day="2026-09-30")])
    provider.fetch("600000", "1d")
    provider._expected_closed_day = datetime(2026, 9, 30).date()
    fetched = provider.fetch("600000", "1d")
    assert fetched.bars[-1].time.day == 30
    assert provider._fetch_live.call_count == 2


def test_lagging_daily_source_falls_back_not_cached_as_success(frozen):
    provider = ResilientKlineProvider()
    provider._expected_closed_day = datetime(2026, 9, 30).date()
    provider._daily = Mock(return_value=result())
    provider._east = Mock(return_value=result("eastmoney", "2026-09-30"))
    fetched = provider.fetch("600000", "1d")
    assert fetched.source == "eastmoney"
    provider._cache.clear()
    provider._east = Mock(return_value=result("eastmoney", "2026-09-28"))
    with pytest.raises(DataError, match="最新已收盘日"):
        provider.fetch("600000", "1d")
    assert provider.status()["cache_entries"] == 0


def test_successful_daily_cache_only_same_session_and_sufficient_window(frozen):
    provider = ResilientKlineProvider()
    provider._fetch_live = Mock(return_value=result())
    provider.fetch("600000", "1d", bars=180)
    provider.fetch("600000", "1d", bars=270)
    assert provider._fetch_live.call_count == 1
    provider.fetch("600000", "1d", bars=1000)
    assert provider._fetch_live.call_count == 2
    frozen.instant = datetime(2026, 9, 30, 15, 1)
    provider.fetch("600000", "1d")
    assert provider._fetch_live.call_count == 3
    frozen.instant = datetime(2026, 10, 1, 9, 10)
    provider.fetch("600000", "1d")
    assert provider._fetch_live.call_count == 4


def test_failed_or_expired_data_never_served_as_cached_success(frozen):
    provider = ResilientKlineProvider(cache_seconds=0)
    provider._fetch_live = Mock(side_effect=[result(), DataError("断连"), result()])
    provider.fetch("600000", "1d")
    with pytest.raises(DataError):
        provider.fetch("600000", "1d")
    provider.fetch("600000", "1d")
    assert provider._fetch_live.call_count == 3


def test_forming_daily_and_minute_bars_are_never_cached(frozen):
    provider = ResilientKlineProvider()
    provider._fetch_live = Mock(return_value=result())
    for _ in range(2):
        provider.fetch("600000", "1d", closed_only=False)
        provider.fetch("600000", "15m")
    assert provider._fetch_live.call_count == 4
    assert provider.status()["cache_entries"] == 0


def test_parallel_scan_and_analysis_share_single_closed_day_request(frozen):
    provider = ResilientKlineProvider()
    def fetch(*args):
        time.sleep(.02)
        return result()
    provider._fetch_live = Mock(side_effect=fetch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _:provider.fetch("600000", "1d"), range(4)))
    assert provider._fetch_live.call_count == 1
    assert len(results) == 4


def test_daily_cache_keeps_raw_and_adjusted_prices_separate(frozen):
    provider = ResilientKlineProvider()
    provider._fetch_live = Mock(return_value=result())
    provider.fetch("600000", "1d", adjust="qfq")
    provider.fetch("600000", "1d", adjust="none")
    assert provider._fetch_live.call_count == 2


def test_sina_minute_uses_end_timestamp_and_shares_units(frozen):
    provider = ResilientKlineProvider()
    provider.sina.get = Mock(return_value=SimpleNamespace(json=lambda: [
        {"day": f"2026-09-30 {stamp}", "open": "10", "high": "11", "low": "9",
         "close": "10.5", "volume": "100000", "amount": "1050000"}
        for stamp in ("09:45:00", "10:00:00", "10:15:00")]))
    fetched = provider._minute("sh600000", "15m", 80, "none", True)
    assert len(fetched.bars) == 2
    assert fetched.bars[-1].time.minute == 0
    assert fetched.bars[-1].volume == 1000


def test_minute_adjustment_requires_exact_day_factor(frozen):
    provider = ResilientKlineProvider()
    provider.sina.get = Mock(return_value=SimpleNamespace(json=lambda: [
        {"day": "2026-09-30 10:00:00", "open": "10", "high": "11", "low": "9",
         "close": "10.5", "volume": "100000", "amount": "1050000"}]))
    provider._daily = Mock(return_value=result(day="2026-09-29"))
    with pytest.raises(DataError, match="同日复权"):
        provider._minute("sh600000", "15m", 80, "qfq", True)


def test_minute_does_not_fabricate_amount(frozen):
    provider = ResilientKlineProvider()
    provider.sina.get = Mock(return_value=SimpleNamespace(json=lambda: [
        {"day":"2026-09-30 10:00:00", "open":"10", "high":"11", "low":"9",
         "close":"10.5", "volume":"100000"}]))
    with pytest.raises(DataError, match="成交额"):
        provider._minute("sh600000", "15m", 80, "none", True)


def test_nonuniform_adjustment_is_not_applied_to_minute_bar(frozen):
    provider = ResilientKlineProvider()
    provider.sina.get = Mock(return_value=SimpleNamespace(json=lambda: [
        {"day":"2026-09-30 10:00:00", "open":"10", "high":"11", "low":"9",
         "close":"10.5", "volume":"100000", "amount":"1050000"}]))
    raw = result(day="2026-09-30")
    adjusted = replace(raw, bars=(replace(raw.bars[0], close=5.),))
    provider._daily = Mock(side_effect=[raw, adjusted])
    with pytest.raises(DataError, match="一致比例"):
        provider._minute("sh600000", "15m", 80, "qfq", True)


def quote_text(symbol="sh600000", stamp="20260930100000", volume="1000"):
    fields = [""]*40
    for index, value in {1:"测试", 2:symbol[2:], 3:"10.5", 4:"10", 5:"10.2",
                         6:volume, 30:stamp, 32:"5", 33:"11", 34:"10", 37:"105", 38:"2.5"}.items():
        fields[index] = value
    return f'v_{symbol}="'+"~".join(fields)+'";'


def test_realtime_identity_units_timestamp_and_future_rejection(frozen):
    text = quote_text()+quote_text("sh688981", volume="100000")
    quotes = parse_tencent_quotes(text, {"600000", "688981"})
    assert quotes["600000"].price == 10.5
    assert quotes["600000"].volume == quotes["688981"].volume == 1000
    assert quotes["600000"].amount == 1_050_000
    assert not parse_tencent_quotes(quote_text(stamp="20260930101500"), {"600000"})
    assert not parse_tencent_quotes(quote_text(), {"600001"})


def test_realtime_independent_fallback_only_for_missing_symbols(frozen, monkeypatch):
    provider = ResilientRealtimeProvider()
    provider.tencent.get = Mock(return_value=SimpleNamespace(content=quote_text().encode("gbk")))
    second = replace(parse_tencent_quotes(quote_text(), {"600000"})["600000"], symbol="600001", source="eastmoney-realtime")
    backup = Mock(return_value={"600001":second})
    monkeypatch.setattr(EastMoneyRealtimeProvider, "_request_chunk", backup)
    quotes = provider.fetch_many(["600000", "600001"])
    assert set(quotes) == {"600000", "600001"}
    assert backup.call_args.args[0] == ["600001"]


def test_partial_realtime_failure_does_not_discard_other_stocks(frozen, monkeypatch):
    provider = ResilientRealtimeProvider()
    provider.tencent.get = Mock(return_value=SimpleNamespace(content=quote_text().encode("gbk")))
    monkeypatch.setattr(EastMoneyRealtimeProvider, "_request_chunk", Mock(side_effect=DataError("断连")))
    quotes = provider.fetch_many(["600000", "600001"])
    assert set(quotes) == {"600000"}
    assert provider.last_error


def test_stale_quote_cache_not_allowed_to_match_orders(frozen, monkeypatch):
    provider = ResilientRealtimeProvider()
    quote = parse_tencent_quotes(quote_text(stamp="20260930094500"), {"600000"})["600000"]
    monkeypatch.setattr(EastMoneyRealtimeProvider, "fetch_many", Mock(return_value={"600000":quote}))
    assert provider.fetch_many(["600000"]) == {}
    assert "120秒" in provider.last_error


def test_old_tencent_quote_attempts_independent_fallback(frozen, monkeypatch):
    provider = ResilientRealtimeProvider()
    provider.tencent.get = Mock(return_value=SimpleNamespace(
        content=quote_text(stamp="20260930094500").encode("gbk")))
    live = parse_tencent_quotes(quote_text(), {"600000"})["600000"]
    backup = Mock(return_value={"600000":replace(live, source="eastmoney-realtime")})
    monkeypatch.setattr(EastMoneyRealtimeProvider, "_request_chunk", backup)
    assert provider.fetch("600000").source == "eastmoney-realtime"
    backup.assert_called_once()


def test_market_feed_network_circuit_does_not_repeat_failed_requests(monkeypatch):
    session = SimpleNamespace(get=Mock(side_effect=feeds.requests.ConnectionError("断连")), close=Mock())
    monkeypatch.setattr(feeds.requests, "Session", Mock(return_value=session))
    client = feeds.FeedHTTP(rate=10000.)
    for _ in range(3):
        with pytest.raises(feeds.requests.ConnectionError):
            client.get("https://example.test")
    with pytest.raises(DataError, match="冷却"):
        client.get("https://example.test")
    assert session.get.call_count == 3


def test_universe_incomplete_pages_cannot_be_cached(tmp_path):
    provider = ResilientUniverseProvider(cache_path=tmp_path/"universe.json")
    provider.sina.get = Mock(side_effect=lambda url, **kwargs: SimpleNamespace(
        json=lambda: "3000" if "Count" in url else [{"symbol":"sh600000"}]))
    with pytest.raises(DataError, match="分页不完整"):
        provider._sina_universe()
    assert not (tmp_path/"universe.json").exists()
