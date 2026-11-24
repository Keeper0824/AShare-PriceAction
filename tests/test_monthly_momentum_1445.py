from dataclasses import replace

import pytest

from tools.monthly_momentum_1445_engine import (
    Account, Case, Holding, Lot, Snapshot, risk_fraction, metrics,
)


def quote(day="2026-01-05", price=10.5, previous=10., fill=None, close=None, volume=1_000_000):
    return Snapshot(day, "600001", price, fill or price, previous, close or price, volume)


class Store:
    def __init__(self, snapshots):
        self.snapshots = snapshots

    def get(self, symbol, day):
        return self.snapshots.get((symbol, day))

    def action(self, symbol, day):
        return None


MONTH = {"candidates": {"50": [{"symbol": "600001", "momentum_pct": 60.}], "30": []}}
BREADTH = {"n30": 200, "n50": 80}


def test_profit_transfer_does_not_change_wealth():
    a = Account(100000, Case("test"))
    a.cash = 110000
    before = a.total()
    a.bank_surplus("2026-01-05")
    assert a.cash == 100000
    assert a.reserve == 10000
    assert a.total() == before
    a.cash += 90000
    before = a.total()
    a.bank_surplus("2026-01-06")
    assert a.cash == 200000 and a.base == 200000 and a.reserve == 0
    assert a.total() == before


def test_losses_recovered_before_another_withdrawal():
    a = Account(100000, Case("test"))
    a.cash = 95000
    a.reserve = 10000
    a.bank_surplus("2026-01-05")
    assert a.cash == 95000 and a.reserve == 10000
    a.cash += 6000
    a.bank_surplus("2026-01-06")
    assert a.cash == 100000 and a.reserve == 11000


def test_unrealized_profit_cannot_be_withdrawn():
    a = Account(100000, Case("test"))
    a.cash = 50000
    a.positions["600001"] = Holding("600001", [Lot(5000, 10., "2026-01-02", "2026-01-02")], 10., 30.)
    a.bank_surplus("2026-01-05")
    assert a.reserve == 0 and a.base == 100000
    assert a.total() == 200000


def test_t1_blocks_same_day_new_lots_not_old_lots():
    a = Account(100000, Case("test"))
    h = Holding("600001", [Lot(100, 9., "2026-01-02", "2026-01-02"),
                            Lot(200, 9., "2026-01-05", "2026-01-05")], 9., 9.5)
    a.positions[h.symbol] = h
    a.sell(quote(price=9.5), "2026-01-05")
    assert a.transactions[-1]["quantity"] == 100
    assert a.positions[h.symbol].qty == 200
    assert a.blocks["T1"] == 1


def test_limit_down_cannot_force_an_exit():
    a = Account(100000, Case("test"))
    a.positions["600001"] = Holding("600001", [Lot(100, 10., "2026-01-02", "2026-01-02")])
    a.sell(quote(price=9., previous=10.), "2026-01-05")
    assert not a.transactions and a.positions["600001"].qty == 100
    assert a.blocks["sell_limit"] == 1


def test_limit_up_cannot_assume_buy_fill():
    a = Account(100000, Case("test"))
    a.buy(quote(price=11., previous=10.), 100000, "2026-01-05", "entry")
    assert not a.positions and a.blocks["buy_limit"] == 1


def test_no_after_close_price_in_entry_decision():
    case = Case("test", slots=1, budget="full", slippage_bps=0.)
    a, b = Account(100000, case), Account(100000, case)
    day = "2026-01-05"
    q = quote(day, price=10.5)
    a.step(day, MONTH, BREADTH, Store({("600001", day): q}))
    b.step(day, MONTH, BREADTH, Store({("600001", day): replace(q, final_close=1.)}))
    assert a.transactions == b.transactions
    assert a.equity_curve[-1]["equity"] != b.equity_curve[-1]["equity"]


def test_red_at_1445_sells_even_if_daily_close_recovers():
    a = Account(100000, Case("test", slots=1, budget="full"))
    a.positions["600001"] = Holding("600001", [Lot(100, 10., "2026-01-02", "2026-01-02")], 10., 10.)
    day = "2026-01-05"
    q = quote(day, price=9.5, close=10.8)
    a.step(day, MONTH, BREADTH, Store({("600001", day): q}))
    assert not a.positions
    assert a.transactions[0]["side"] == "SELL"


def test_green_1445_does_not_sell_when_closing_price_falls():
    a = Account(100000, Case("test", slots=1, budget="full", add_fraction=0.))
    a.positions["600001"] = Holding("600001", [Lot(100, 10., "2026-01-02", "2026-01-02")], 10., 10.)
    day = "2026-01-05"
    a.step(day, MONTH, BREADTH, Store({("600001", day): quote(day, price=10.5, close=9.)}))
    assert not a.transactions and a.positions


def test_missing_quote_is_reported_not_replaced_by_close():
    a = Account(100000, Case("test"))
    a.step("2026-01-05", MONTH, BREADTH, Store({}))
    assert a.missing == [{"date": "2026-01-05", "symbol": "600001", "held": False}]
    assert not a.transactions


def test_market_heat_200_names_permits_full_budget():
    assert risk_fraction("heat200", {"n30": 200}) == 1
    assert risk_fraction("heat200", {"n30": 50}) == .25
    assert risk_fraction("heat200", {"n30": 0}) == 0


def test_no_averaging_down():
    a = Account(100000, Case("test", slots=1, budget="full"))
    a.cash = 90000
    a.positions["600001"] = Holding("600001", [Lot(1000, 10., "2026-01-02", "2026-01-02")], 10., 10.)
    day = "2026-01-05"
    # Up versus yesterday but below cost: hold, no addition.
    a.step(day, MONTH, BREADTH, Store({("600001", day): quote(day, price=9.5, previous=9.)}))
    assert not a.transactions


def test_bank_reserve_included_in_drawdown():
    a = Account(100000, Case("test"))
    a.equity_curve = [{"date": "2026-01-05", "equity": 200000, "exposure_pct": 50,
                       "reserve": 100000, "base": 100000},
                      {"date": "2026-01-06", "equity": 180000, "exposure_pct": 44,
                       "reserve": 100000, "base": 100000}]
    m = metrics(a)
    assert m["total_return_pct"] == 80
    assert m["max_drawdown_pct"] == pytest.approx(10)


def test_bonus_shares_unavailable_before_listing():
    a = Account(100000, Case("test"))
    a.positions["600001"] = Holding("600001", [Lot(100, 10., "2026-01-02", "2026-01-02")], 10., 10.)
    q = replace(quote(price=4.8, previous=5.), actual_previous_close=10.)
    a.corporate_action("600001", {"dividStocksPs": "1", "dividStockMarketDate": "2026-01-06"}, q, "2026-01-05")
    a.sell(q, "2026-01-05")
    assert a.transactions[-1]["quantity"] == 100
    assert a.positions["600001"].qty == 100


def test_partial_sales_are_one_completed_trade():
    a = Account(100000, Case("test"))
    a.positions["600001"] = Holding("600001", [Lot(200, 10., "2026-01-02", "2026-01-02")])
    a.sell(quote(price=10.5, volume=10000), "2026-01-05")
    assert len(a.transactions) == 1 and not a.closed_trades
    a.sell(quote(day="2026-01-06", price=9.6, volume=10000), "2026-01-06")
    assert len(a.closed_trades) == 1
    assert a.closed_trades[0]["realized_pnl"] == pytest.approx(sum(t["realized_pnl"] for t in a.transactions))


def test_order_budget_includes_commission():
    a = Account(100000, Case("test", slippage_bps=0.))
    a.buy(quote(price=10.), 1000., "2026-01-05", "entry")
    assert not a.positions
    a.buy(quote(price=10.), 1005., "2026-01-05", "entry")
    assert a.cash == 98995.


def test_zero_market_heat_blocks_new_entries():
    a = Account(100000, Case("test"))
    day = "2026-01-05"
    a.step(day, MONTH, {"n30": 0, "n50": 0}, Store({("600001", day): quote(day)}))
    assert not a.positions and a.cash == 100000


def test_removal_from_monthly_pool_does_not_sell_green_holding():
    a = Account(100000, Case("test"))
    a.positions["600001"] = Holding("600001", [Lot(100, 10., "2026-01-02", "2026-01-02")], 10., 10.)
    day = "2026-01-05"
    a.step(day, {"candidates": {"50": []}}, BREADTH, Store({("600001", day): quote(day)}))
    assert not a.transactions and a.positions


def test_small_ex_dividend_adjustment_is_not_ignored():
    a = Account(100000, Case("test", add_fraction=0.))
    a.positions["600001"] = Holding("600001", [Lot(100, 100., "2026-01-02", "2026-01-02")], 100., 100.)
    day = "2026-01-05"
    q = replace(quote(day, price=100.1, previous=99.99), actual_previous_close=100.)
    s = Store({("600001", day): q})
    s.action = lambda symbol, date: {"dividCashPsBeforeTax": "0.01"}
    a.step(day, {"candidates": {"50": []}}, BREADTH, s)
    assert len(a.corporate_events) == 1
    assert a.corporate_events[0]["cash_after_20pct_haircut"] == pytest.approx(.8)


def test_response_stock_and_date_must_match_request():
    from tools.research_monthly_momentum_1445 import rows_match_request
    assert rows_match_request([["2026-01-05", "sh.600001"]], "daily", "600001", "2026-01-01", "2026-01-31")
    assert not rows_match_request([["2026-01-05", "sh.600002"]], "daily", "600001", "2026-01-01", "2026-01-31")
    assert not rows_match_request([["2026-02-05", "sh.600001"]], "daily", "600001", "2026-01-01", "2026-01-31")
    assert rows_match_request([["2026-01-05", "20260105144500000", "sh.600001"]], "minute", "600001", "2026-01-01", "2026-01-31")


def test_monthly_selection_ignores_current_month_future_return(tmp_path, monkeypatch):
    import json
    from tools import research_monthly_momentum_1445 as r
    monkeypatch.setattr(r, "CACHE", tmp_path)
    monkeypatch.setattr(r, "init_worker", lambda: None)
    monkeypatch.setattr(r, "universe", lambda: [{"symbol": "600001"}, {"symbol": "600002"}])
    (tmp_path/"calendar_2020-01-02_2020-01-31.json").write_text(json.dumps(["2020-01-02", "2020-01-03"]))
    for symbol, last in (("600001", 60), ("600002", 55)):
        rows = [[d, "sh."+symbol, "10", "1000000000", "10000", str(ret)]
                for d, ret in (("2019-10-31", 0), ("2019-11-29", 0),
                               ("2019-12-31", last), ("2020-01-31", 9999))]
        r.dump_gzip(tmp_path/"monthly"/f"{symbol}_2019-01-01_2020-01-31_monthly.json.gz", {"rows": rows})
    a = r.month_based_plan("2020-01-02", "2020-01-31")
    path = tmp_path/"monthly/600001_2019-01-01_2020-01-31_monthly.json.gz"
    data = r.load_gzip(path)
    data["rows"][-1][-1] = "-99"
    r.dump_gzip(path, data)
    b = r.month_based_plan("2020-01-02", "2020-01-31")
    assert a == b
    assert a["months"]["2020-01"]["candidates"]["50"][0]["symbol"] == "600001"
