"""Audit historical fills against the matching archived matrix and the actual inventory ledger."""
import json
from collections import Counter
from datetime import date
from unittest.mock import patch

import numpy as np
from perturb_archive_20261118 import ROOT, OUT, engine, write, run, Study, _modern_context, summarize


class BarAudit:
    def __init__(self, market):
        self.market = market
        self.dates = market.date_index
        self.symbols = market.symbol_index

    def at(self,day,symbol):
        row,column = self.dates[day],self.symbols[symbol]
        bar = {}
        for field in ("open","high","low","close","volume","amount","trade_status","is_st"):
            value = float(getattr(self.market,field)[row,column])
            bar[field] = value if np.isfinite(value) else None
        prior = float(self.market.close[row-1,column])
        bar["previous_close"] = prior if np.isfinite(prior) and prior>0 else None
        return bar


def flags_for(bar,side,price):
    flags = set()
    if not bar["trade_status"]: flags.add("status_not_active_proxy")
    if bar["volume"]==0 or bar["amount"]==0: flags.add("reported_zero_volume_or_amount")
    if any(bar[field] is None for field in ("volume","amount")): flags.add("missing_liquidity_data")
    if any(bar[field] is None or bar[field]<=0 for field in ("open","high","low","close")):
        flags.add("missing_ohlc")
        return flags
    high,low = bar["high"],bar["low"]
    if high<low: flags.add("invalid_bar")
    if price > high+0.00001 or price < low-0.00001: flags.add("outside_bar_raw")
    tolerance = .011 + .001 * max(high,low,price)
    if price < low-tolerance or price > high+tolerance:
        flags.add("outside_bar_after_tolerance")
        if (side=="BUY" and price < low) or (side=="SELL" and price > high):
            flags.add("outside_in_favorable_direction")
    if bar["previous_close"]:
        previous=bar["previous_close"]
        threshold=.047 if bar["is_st"] else .097
        opening=bar["open"]/previous-1
        near = (side=="BUY" and opening>=threshold) or (side=="SELL" and opening<=-threshold)
        if near: flags.add("adverse_open_near_limit_proxy")
        if near and abs(high-low)<=max(1e-5,high*.00001):
            flags.add("adverse_one_price_limit_proxy")
    return flags


def audit(bar_reader,transactions):
    inventory=Counter()
    today=None
    flags_count=Counter()
    flagged_pnl=Counter()
    totals=Counter()
    examples=[]
    for trade in transactions:
        day=date.fromisoformat(trade["date"])
        if day!=today:
            settled=inventory.copy()
            today=day
        symbol, side, quantity = trade["symbol"],trade["side"],trade["quantity"]
        bar=bar_reader.at(day,symbol)
        flags=flags_for(bar,side,trade["price"])
        if side=="SELL":
            if inventory[symbol]<quantity: flags.add("ledger_oversell")
            if max(0,settled[symbol])<quantity: flags.add("exceeds_T1_available")
            settled[symbol]-=quantity
            inventory[symbol]-=quantity
        else:
            inventory[symbol]+=quantity
        group="forced_sell" if side=="SELL" and "策略切换硬再平衡" in trade["reason"] else side.lower()
        totals[group]+=1
        totals["net_sell_pnl"]+=trade.get("realized_pnl",0) or 0
        for key in flags:
            flags_count[group+"|"+key]+=1
            flagged_pnl[group+"|"+key]+=trade.get("realized_pnl",0) or 0
        if flags-{"outside_bar_raw","adverse_open_near_limit_proxy"}:
            examples.append(dict(**trade,flags=sorted(flags),bar=bar))
    return {"totals":dict(totals),"counts":dict(flags_count),"flagged_realized_pnl":dict(flagged_pnl),"flagged_transactions":examples}


def deferred_portfolio(original_class,reader,records,defer_off_bar):
    class Deferred(original_class):
        def __init__(self,**kwargs):
            super().__init__(**kwargs)
            self.deferred={}
            self.attempting_retry=False

        def sell(self,key,price,quantity,trading_date,reason):
            position=self.positions.get(key)
            if position is None or quantity<=0:
                return
            flags=flags_for(reader.at(trading_date,key[1]),"SELL",price)
            hard={"missing_ohlc","reported_zero_volume_or_amount","adverse_one_price_limit_proxy","missing_liquidity_data"}
            if defer_off_bar:
                hard.add("outside_bar_after_tolerance")
            if reason=="策略切换硬再平衡" or self.attempting_retry:
                hard.add("adverse_open_near_limit_proxy")
            if flags & hard:
                prior=self.deferred.get(key)
                requested=min(position.quantity,int(quantity))
                if not prior:
                    records.append({"deferred":trading_date.isoformat(),"symbol":key[1],"qty":requested,"reason":reason,"flags":sorted(flags&hard)})
                self.deferred[key]=(prior[0] if prior else trading_date,max(prior[1] if prior else 0,requested))
                return
            before=position.quantity
            super().sell(key,price,quantity,trading_date,reason)
            after=self.positions[key].quantity if key in self.positions else 0
            if key in self.deferred and before>after:
                original_day,owed=self.deferred[key]
                records.append({"from":original_day.isoformat(),"execution":trading_date.isoformat(),"qty":min(owed,before-after),
                                "symbol":key[1],"actual_reason":reason,"price":price})
                if before-after>=owed or not after:
                    self.deferred.pop(key,None)
                else:
                    self.deferred[key]=(original_day,owed-(before-after))

        def rebalance_down(self,weights,prices,opens,trading_date):
            self.attempting_retry=True
            for key,(original,quantity) in list(self.deferred.items()):
                if original>=trading_date or key not in self.positions:
                    continue
                opening=opens.get(key[1])
                if opening is not None and opening>0:
                    self.sell(key,opening*.9995,min(self.positions[key].quantity,quantity),trading_date,"延迟卖出重试")
            self.attempting_retry=False
            return super().rebalance_down(weights,prices,opens,trading_date)
    return Deferred


def main():
    market,*_=engine.load_inputs()
    reader=BarAudit(market)
    payload={"matrix":str(engine.DENSE.relative_to(ROOT)),"last_market_date":str(market.dates[-1]),
        "interpretation":"Reported zero differs from missing. Matrix status/ST can be forward-filled or default False. T+1 inventory across all sleeves: only start-of-session inventory may sell; no broker fills assumed. Prices current-adjusted; OHLC tolerance .011 CNY + 10bp. Single-price adverse limit inferred from prior close with 4.7% ST/9.7% nonST thresholds, NOT actual exchange limit or queue. PnL is signed realized sell batch, flags overlap; omitted trades/replacement path not implied.", "archive":{}}
    for capital in (50000,500000):
        path=ROOT/f"reports/experiments/strategy_refinement_20260905/baseline_{capital}_0bp_0drop_live0_lag1.json"
        result=audit(reader,json.loads(path.read_text(encoding="utf-8"))["transaction_details"])
        payload["archive"][str(capital)]=result
        print(capital,result["totals"],result["counts"],flush=True)
    OUT.mkdir(parents=True,exist_ok=True)
    write("execution_audit.json",payload)
    study=Study(_modern_context(),lag_sizing_state=True)
    from perturb_archive_20261118 import make_portfolio as base_factory
    reader=BarAudit(study.context[0])
    payload["stress_method"]="Conservatively defer source sells at inferred adverse all-day one-price, and defer forced/open retry sells at adverse limit opens, even if volume traded. Preserve outstanding requested quantities until later usable open; dip below QFQ OHLC is a separate optional source mismatch stress, not proof of real-world fraud. No exposure is fabricated after a blocked exit. This does not reconstruct historical limit queue."
    payload["stress"]={}
    for capital in (50000,500000):
        for include_mismatch in (False,True):
            log=[]
            def factory(*args):
                return deferred_portfolio(base_factory(*args),reader,log,include_mismatch)
            with patch("perturb_archive_20261118.make_portfolio",factory):
                replay=run(study,capital)
            payload["stress"][f"{capital}_offbar{int(include_mismatch)}"]={"periods":summarize(replay,capital),"log":log}
            write("execution_audit.json",payload)
            print(capital, include_mismatch,payload["stress"][f"{capital}_offbar{int(include_mismatch)}"]["periods"]["full"],len(log),flush=True)


if __name__=="__main__":
    main()
