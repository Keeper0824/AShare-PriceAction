"""Fixed-horizon stock-selection falsifier, not synthetic account P&L."""
import json
import pickle
from collections import defaultdict
from datetime import date
from pathlib import Path

import numpy as np
from research_strategy_refinement_20260905 import engine


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/robustness_20261118"


def basket_test(samples, start, stop, horizon):
    days = stop-start+1
    picked = np.zeros(days)
    peers = np.zeros(days)
    counts = np.zeros(days)
    tickets = 0
    for day in range(start,stop+1):
        entries=samples.get((day,horizon),[])
        if entries and day+horizon<=stop:
            picked[day-start],peers[day-start]=np.mean(entries,axis=0)
            counts[day-start]=1
            tickets+=len(entries)
    rng=np.random.default_rng(20261118)
    results=[]
    for _ in range(2000):
        blocks=rng.integers(0,days,size=(days+19)//20)
        rows=((blocks[:,None]+np.arange(20))%days).ravel()[:days]
        if counts[rows].sum():
            results.append((picked-peers)[rows].sum()/counts[rows].sum()*100)
    assert counts.sum() and len(results)>1900
    return dict(days=int(counts.sum()),tickets=tickets,pick_pct=100*picked.sum()/counts.sum(),
                peer_pct=100*peers.sum()/counts.sum(),edge_pp=100*(picked-peers).sum()/counts.sum(),
                block20_interval_pp=list(np.percentile(results,[2.5,97.5])))


def main():
    with engine.DENSE.open("rb") as handle:
        market=pickle.load(handle)
    filename=ROOT/"reports/experiments/strategy_refinement_20260905/baseline_50000_0bp_0drop_live0_lag1.json"
    archive=json.loads(filename.read_text(encoding="utf-8"))
    bought=defaultdict(set)
    for row in archive["transaction_details"]:
        if row["side"]=="BUY":
            bought[market.date_index[date.fromisoformat(row["date"])]].add(market.symbol_index[row["symbol"]])
    samples=defaultdict(list)
    skipped=defaultdict(int)
    venue=np.array([str(symbol)[:1]=="6" for symbol in market.symbols])
    for day,chosen in bought.items():
        if day+1>=len(market.dates):continue
        cap=market.cap[day];amount=market.amount[day]
        opening=market.open[day+1]
        elig=(np.isfinite(cap)&(cap>0)&np.isfinite(amount)&(amount>0)&(market.trade_status[day]==1)
              &(market.is_st[day]==0)&(market.trade_status[day+1]==1)&np.isfinite(opening)&(opening>0)
              &(market.close[day]>0)&(opening<market.close[day]*1.095))
        logcap=np.log(np.where(elig,cap,1));logamt=np.log(np.where(elig,amount,1))
        book=np.zeros(len(elig),bool);book[list(chosen)]=True
        for col in sorted(chosen):
            if not elig[col]:
                skipped["ineligible"]+=1;continue
            dist=(logcap-logcap[col])**2+(logamt-logamt[col])**2
            others=np.flatnonzero(elig & ~book & (venue==venue[col]))
            if len(others)<20:
                skipped["thin"]+=1;continue
            matched=others[np.argsort(dist[others],kind="stable")[:20]]
            columns=np.r_[col,matched]
            marks=opening[columns].copy()
            for length in range(1,min(20,len(market.dates)-1-day)+1):
                closes=market.close[day+length,columns]
                marks=np.where((closes>0)&np.isfinite(closes),closes,marks)
                if length in (5,10,20):
                    rets=marks/opening[columns]-1
                    samples[day,length].append([float(rets[0]),float(np.mean(rets[1:]))])
    spans={"all":("2018-01-01","2026-08-07"),"train":("2018-01-01","2025-09-30"),
           "hold":("2025-10-01","2026-08-07"),"focus":("2024-10-10","2026-08-07")}
    result={"primary_horizon":10,"control":"Each 5w filled BUY date, match 20 nonselected same-venue mainboard names by Euclidean log(cap),log(amount) at signal-day close. Start next open, identical limit/suspension eligibility, carry last mark. Equal BUY-date weights; no fees. Not the causal effect of selection or an account simulation.","excluded":dict(skipped),"rows":[]}
    for label,(start,end) in spans.items():
        ids=[i for i,day in enumerate(market.dates) if start<=str(day)<=end]
        for horizon in (5,10,20):
            result["rows"].append(dict(period=label,horizon=horizon,**basket_test(samples,ids[0],ids[-1],horizon)))
    (OUT/"matched.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps([row for row in result["rows"] if row["horizon"]==10]))


if __name__=="__main__":
    main()
