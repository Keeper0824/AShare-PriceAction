"""Pure simulation layer. No application/broker writes and no intraday stops."""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from decimal import Decimal, ROUND_HALF_UP
from typing import Any


@dataclass(frozen=True)
class Case:
    name: str
    threshold: int = 50
    slots: int = 2
    budget: str = "heat200"
    banking: str = "ladder"
    initial_fraction: float = .50
    add_fraction: float = .25
    add_step: float = .03
    slippage_bps: float = 5.
    prior_bar_participation: float = .01


def cases():
    rows = []
    for threshold in (30, 50):
        for slots in (1, 2):
            for budget in ("full", "heat100", "heat200", "heatmix"):
                name = f"m{threshold}_n{slots}_{budget}_ladder"
                rows.append(Case(name, threshold, slots, budget))
    for budget in ("full", "heat100", "heat200", "heatmix"):
        rows.append(Case(f"m50_n2_{budget}_compound", budget=budget, banking="compound"))
        rows.append(Case(f"m50_n2_{budget}_no_pyramid", budget=budget,
                         initial_fraction=1., add_fraction=0.))
    # Execution-capacity sensitivity: the conservative 1% of a prior 15m bar
    # can itself suppress exposure even when the nominal allocation is high.
    for budget in ("full", "heat200"):
        rows.append(Case(f"m50_n2_{budget}_capacity5", budget=budget,
                         prior_bar_participation=.05))
    return rows


def risk_fraction(mode, breadth):
    if mode == "full":
        return 1.
    if mode == "heat100":
        return min(1., breadth["n30"] / 100)
    if mode == "heat200":
        return min(1., breadth["n30"] / 200)
    if mode == "heatmix":
        return min(1., max(breadth["n30"] / 200, breadth["n50"] / 100))
    raise ValueError(mode)


@dataclass(frozen=True)
class Snapshot:
    day: str
    symbol: str
    signal: float
    next_open: float
    previous_close: float  # official ex-right reference, known before open
    final_close: float
    prior_bar_volume: float
    trading: bool = True
    st: bool = False
    actual_previous_close: float = 0.
    signal_end: str = "14:45"
    execution_bar_end: str = "15:00"


@dataclass
class Lot:
    qty: int
    unit_cost: float
    bought: str
    available: str


@dataclass
class Holding:
    symbol: str
    lots: list[Lot] = field(default_factory=list)
    last_buy: float = 0.
    last_mark: float = 0.
    negative_streak: int = 0
    realized_pnl: float = 0.
    opened: str = ""

    @property
    def qty(self):
        return sum(lot.qty for lot in self.lots)

    @property
    def cost(self):
        return sum(lot.qty*lot.unit_cost for lot in self.lots)

    @property
    def average(self):
        return self.cost/self.qty if self.qty else 0.


def exchange_round(value):
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class Account:
    def __init__(self, capital, case: Case):
        self.initial = self.base = self.cash = float(capital)
        self.case = case
        self.reserve = 0.
        self.positions: dict[str, Holding] = {}
        self.receivables = []
        self.transactions = []
        self.closed_trades = []
        self.transfers = []
        self.equity_curve = []
        self.missing = []
        self.corporate_events = []
        self.blocks = {"buy_limit": 0, "sell_limit": 0, "T1": 0, "capacity": 0,
                       "lot_or_cash": 0, "missing": 0}
        self.max_negative_streak = 0

    def value(self, quotes=None):
        quotes = quotes or {}
        return sum(h.qty*quotes.get(s, h.last_mark) for s, h in self.positions.items())

    def pending_cash(self):
        return sum(item["amount"] for item in self.receivables)

    def total(self, quotes=None):
        return self.cash+self.reserve+self.pending_cash()+self.value(quotes)

    @staticmethod
    def commission(gross):
        return max(5., gross*.00025)

    def bank_surplus(self, day):
        if self.case.banking != "ladder":
            return
        # Cost, not market value: do not withdraw or reuse unrealised profits.
        book = self.cash+self.pending_cash()+sum(h.cost for h in self.positions.values())
        withdraw = min(self.cash, max(0., book-self.base))
        if withdraw > 1e-7:
            self.cash -= withdraw
            self.reserve += withdraw
            self.transfers.append({"date": day, "kind": "profit_reserved", "amount": withdraw})
        while self.reserve >= self.base and self.base > 0:
            add = self.base
            self.reserve -= add
            self.cash += add
            self.base *= 2
            self.transfers.append({"date": day, "kind": "double_base", "amount": add,
                                   "new_base": self.base})

    def capacity(self, snapshot):
        # Capacity uses the already completed bar, not future interval volume.
        return max(0, int(snapshot.prior_bar_volume*self.case.prior_bar_participation))

    def buy(self, snap, target, day, kind):
        if not snap.trading or snap.st or min(snap.signal, snap.next_open, snap.previous_close) <= 0:
            return
        upper = exchange_round(snap.previous_close*1.1)
        if snap.signal >= upper-.005 or snap.next_open >= upper-.005:
            self.blocks["buy_limit"] += 1
            return
        price = snap.next_open*(1+self.case.slippage_bps/10000)
        if price > upper+.005:
            self.blocks["buy_limit"] += 1
            return
        qty = int(min(target, self.cash)/price/100)*100
        cap = int(self.capacity(snap)/100)*100
        if qty > cap:
            self.blocks["capacity"] += 1
            qty = cap
        while qty > 0 and qty*price+self.commission(qty*price) > min(target, self.cash):
            qty -= 100
        if qty <= 0:
            self.blocks["lot_or_cash"] += 1
            return
        fee = self.commission(qty*price)
        self.cash -= qty*price+fee
        holding = self.positions.setdefault(snap.symbol, Holding(snap.symbol))
        if not holding.opened:
            holding.opened = day
        holding.lots.append(Lot(qty, price+fee/qty, day, day))
        holding.last_buy = price
        holding.last_mark = snap.signal
        self.transactions.append({"date": day, "symbol": snap.symbol, "side": "BUY",
                                  "kind": kind, "quantity": qty, "price": price, "fee": fee,
                                  "signal_price": snap.signal, "reference_close": snap.previous_close,
                                  "signal_time": "14:45", "fill": "next interval open after 14:45"})

    def sell(self, snap, day):
        h = self.positions[snap.symbol]
        available = sum(lot.qty for lot in h.lots if lot.bought < day and lot.available <= day)
        if available < h.qty:
            self.blocks["T1"] += 1
        if available <= 0 or not snap.trading or snap.next_open <= 0:
            return
        lower = exchange_round(snap.previous_close*(.95 if snap.st else .90))
        if snap.signal <= lower+.005 or snap.next_open <= lower+.005:
            self.blocks["sell_limit"] += 1
            return
        cap = self.capacity(snap)
        qty = available if cap >= available else int(cap/100)*100
        if qty < available:
            self.blocks["capacity"] += 1
        if qty <= 0:
            return
        price = max(lower, snap.next_open*(1-self.case.slippage_bps/10000))
        remaining = qty
        basis = 0.
        for lot in h.lots:
            if lot.bought >= day or lot.available > day:
                continue
            used = min(lot.qty, remaining)
            basis += used*lot.unit_cost
            lot.qty -= used
            remaining -= used
            if not remaining:
                break
        h.lots = [lot for lot in h.lots if lot.qty]
        gross = qty*price
        stamp = .001 if day < "2023-08-28" else .0005
        fee = self.commission(gross)+gross*stamp
        pnl = gross-fee-basis
        h.realized_pnl += pnl
        self.cash += gross-fee
        self.transactions.append({"date": day, "symbol": snap.symbol, "side": "SELL",
                                  "kind": "14:45 below previous close", "quantity": qty,
                                  "price": price, "fee": fee, "realized_pnl": pnl,
                                  "signal_price": snap.signal, "reference_close": snap.previous_close,
                                  "signal_time": "14:45", "fill": "next interval open after 14:45"})
        if not h.lots:
            self.closed_trades.append({"symbol": snap.symbol, "opened": h.opened,
                                       "closed": day, "realized_pnl": h.realized_pnl})
            del self.positions[snap.symbol]

    def corporate_action(self, symbol, action, snap, day):
        h = self.positions[symbol]
        cash_per_share = float(action.get("dividCashPsBeforeTax") or 0.)*.80
        bonus = float(action.get("dividStocksPs") or 0.)+float(action.get("dividReserveToStockPs") or 0.)
        pay = str(action.get("dividPayDate") or day)
        listing = str(action.get("dividStockMarketDate") or day)
        created, entitlement = [], 0.
        for lot in h.lots:
            if lot.bought >= day:
                continue
            qty = lot.qty
            entitlement += qty*cash_per_share
            extra = int(math.floor(qty*bonus+1e-8))
            total_basis = lot.unit_cost*qty-qty*cash_per_share
            lot.unit_cost = total_basis/(qty+extra)
            if extra:
                created.append(Lot(extra, lot.unit_cost, lot.bought, listing))
        h.lots.extend(created)
        self.receivables.append({"pay_date": pay, "amount": entitlement})
        h.last_buy *= snap.previous_close/snap.actual_previous_close
        self.corporate_events.append({"date": day, "symbol": symbol,
                                      "cash_after_20pct_haircut": entitlement,
                                      "bonus_shares": sum(lot.qty for lot in created),
                                      "payment_date": pay, "bonus_listing_date": listing})

    def settle_receivables(self, day):
        due = [p for p in self.receivables if p["pay_date"] <= day]
        self.cash += sum(p["amount"] for p in due)
        self.receivables = [p for p in self.receivables if p["pay_date"] > day]

    def step(self, day, month, breadth, store):
        pool = [r["symbol"] for r in month["candidates"][str(self.case.threshold)]]
        snapshots = {}
        # Inspect all fixed candidates, never select names based on cached coverage.
        for symbol in set(pool) | set(self.positions):
            snap = store.get(symbol, day)
            if snap is None:
                self.missing.append({"date": day, "symbol": symbol, "held": symbol in self.positions})
                self.blocks["missing"] += 1
            else:
                snapshots[symbol] = snap
        for symbol in list(self.positions):
            snap = snapshots.get(symbol)
            if snap is None:
                continue
            if (snap.actual_previous_close > 0 and snap.previous_close > 0
                    and abs(snap.actual_previous_close-snap.previous_close) > .00005):
                action = store.action(symbol, day)
                if action is None:
                    self.missing.append({"date": day, "symbol": symbol, "corporate_action": True})
                else:
                    self.corporate_action(symbol, action, snap, day)
        self.settle_receivables(day)
        marks = {s: q.signal for s, q in snapshots.items() if q.signal > 0}
        for symbol in list(self.positions):
            snap = snapshots.get(symbol)
            if snap is None or not snap.trading:
                continue
            h = self.positions[symbol]
            # Exactly the user's confirmed rule. Cost/MA/high-low don't trigger exits.
            red = snap.signal < snap.previous_close-1e-8
            h.negative_streak = h.negative_streak+1 if red else 0
            self.max_negative_streak = max(self.max_negative_streak, h.negative_streak)
            if red:
                self.sell(snap, day)
        self.bank_surplus(day)

        rf = risk_fraction(self.case.budget, breadth)
        active = self.cash+self.pending_cash()+self.value(marks)
        basis = self.base if self.case.banking == "ladder" else active
        total_budget = rf*min(basis, active)
        per_stock = total_budget/self.case.slots
        # Only winners get additions; names absent from this month's list may
        # remain held while green, but do not receive new additions.
        for symbol in pool:
            if symbol not in self.positions:
                continue
            snap = snapshots.get(symbol)
            h = self.positions[symbol]
            if (snap is None or snap.signal <= snap.previous_close or snap.signal <= h.average
                    or snap.signal < h.last_buy*(1+self.case.add_step)):
                continue
            remaining = max(0., total_budget-self.value(marks))
            target = min(self.case.add_fraction*per_stock, per_stock-h.qty*snap.signal, remaining)
            if target > 0:
                self.buy(snap, target, day, "pyramid winner")
        for symbol in pool:
            if len(self.positions) >= self.case.slots:
                break
            if symbol in self.positions:
                continue
            snap = snapshots.get(symbol)
            if snap is None or snap.signal <= snap.previous_close:
                continue
            remaining = max(0., total_budget-self.value(marks))
            target = min(self.case.initial_fraction*per_stock, remaining)
            if target > 0:
                self.buy(snap, target, day, "monthly-pool positive-day entry")
        # Official daily close is valuation only, never a 14:45 decision input.
        for symbol, h in self.positions.items():
            snap = snapshots.get(symbol)
            if snap and snap.final_close > 0:
                h.last_mark = snap.final_close
        total = self.total()
        self.equity_curve.append({"date": day, "equity": total, "cash": self.cash,
                                  "reserve": self.reserve, "base": self.base,
                                  "market_value": self.value(), "receivables": self.pending_cash(),
                                  "positions": len(self.positions), "target_risk_pct": rf*100,
                                  "exposure_pct": self.value()/total*100 if total > 0 else 0})
        assert self.cash >= -.00001 and self.reserve >= -.00001
        assert len(self.positions) <= self.case.slots


def metrics(account, start=None, end=None):
    rows = [r for r in account.equity_curve if (start is None or r["date"] >= start)
            and (end is None or r["date"] <= end)]
    if not rows:
        return {}
    before = [r for r in account.equity_curve if r["date"] < rows[0]["date"]]
    base = before[-1]["equity"] if before else account.initial
    peak, drawdown = base, 0.
    for row in rows:
        peak = max(peak, row["equity"])
        drawdown = max(drawdown, 1-row["equity"]/peak)
    batch_pnl = [t["realized_pnl"] for t in account.transactions if t["side"] == "SELL"
           and rows[0]["date"] <= t["date"] <= rows[-1]["date"]]
    pnl = [t["realized_pnl"] for t in account.closed_trades
           if rows[0]["date"] <= t["closed"] <= rows[-1]["date"]]
    gains = sum(p for p in pnl if p > 0)
    losses = -sum(p for p in pnl if p < 0)
    return {"first": rows[0]["date"], "last": rows[-1]["date"], "trading_days": len(rows),
            "total_return_pct": (rows[-1]["equity"]/base-1)*100,
            "annualized_pct_242": ((rows[-1]["equity"]/base)**(242/len(rows))-1)*100,
            "max_drawdown_pct": drawdown*100, "win_rate_pct": sum(p > 0 for p in pnl)/len(pnl)*100 if pnl else 0,
            "profit_factor": gains/losses if losses else None,
            "completed_trades": len(pnl), "sell_batches": len(batch_pnl),
            "sell_batch_win_rate_pct": sum(p > 0 for p in batch_pnl)/len(batch_pnl)*100 if batch_pnl else 0,
            "average_exposure_pct": sum(r["exposure_pct"] for r in rows)/len(rows),
            "maximum_exposure_pct": max(r["exposure_pct"] for r in rows),
            "end_equity": rows[-1]["equity"], "end_reserve": rows[-1]["reserve"],
            "end_risk_base": rows[-1]["base"]}


def replay(plan, store, case, capital, start=None, end=None):
    account = Account(capital, case)
    for day in plan["dates"]:
        if (start and day < start) or (end and day > end):
            continue
        account.step(day, plan["months"][day[:7]], plan["breadth"][day], store)
    return account
