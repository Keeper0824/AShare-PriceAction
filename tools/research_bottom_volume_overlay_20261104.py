"""Frozen archived total-strategy comparison; ranking only, no new trade events.

This is explicitly NOT a fresh full-production-strategy discovery backtest.
Sizing state is lagged, and original market/strategy entry gates are retained.
"""
import sys,json
from pathlib import Path
from dataclasses import replace
from datetime import date,datetime
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import pa_rule_engine
pa_rule_engine.__path__.append(str(ROOT/'cache/backtest_restore_tmp/pa_rule_engine'))
from research_bottom_volume_20261104 import features,signals,Spec,roll,dump,OUT
from research_strategy_refinement_20260905 import Study,BASELINE,_modern_context,engine,CURRENT_RULE,period,metrics
import numpy as np


def main():
    cases=[('baseline',0.),('底部确认优先加2分',2.),('底部确认优先加5分',5.)]
    payload=dict(created_at=datetime.now().isoformat(),cases=cases,
                 method='归档原五策略成交事件重放；不是当前平台全股票池重新生成策略信号。市场门保留；仓位状态滞后一日。',results=[])
    dump(OUT/'total_overlay.json',payload)
    study=Study(_modern_context(),lag_sizing_state=True)
    m,dates,sources,weights,*_=study.context
    print('CONTEXT',len(dates),dates[-1],flush=True)
    f=features(m)
    attention=roll(signals(m,f,Spec('attention')).astype(np.float32),10,'max')>.5
    attention &= (f['c']>=f['ma20'])
    di,si=m.date_index,m.symbol_index
    original=study.original_rank
    payload['cutoff']=str(dates[-1]);payload['matching_old_buy_events']=0
    from audit_dynamic_router_transaction_replay import _prepared_events
    for day,events in _prepared_events(sources,dates).items():
        r=di.get(day,0)-1
        payload['matching_old_buy_events']+=sum(e['side']=='BUY' and e['strategy'] in ('trend','fast') and
            si.get(e['symbol']) is not None and r>=0 and bool(attention[r,si[e['symbol']]]) for e in events)
    for label,bonus in cases:
        def priority(strategy,day,symbol):
            value=original(strategy,day,symbol)
            r=di.get(day,0)-1;k=si.get(symbol)
            return value+(bonus if strategy in ('trend','fast') and r>=0 and k is not None and attention[r,k] else 0)
        study.original_rank=priority
        row=study.run(BASELINE,capital=500000.)
        row['label']=label
        payload['results'].append(row);dump(OUT/'total_overlay.json',payload)
        print('OVERLAY',label,json.dumps(row['metrics'],ensure_ascii=False),flush=True)
    # Explicit sensitivity for the user's 50k account, same fixed rule set.
    for label,bonus in cases:
        def priority(strategy,day,symbol):
            value=original(strategy,day,symbol);r=di.get(day,0)-1;k=si.get(symbol)
            return value+(bonus if strategy in ('trend','fast') and r>=0 and k is not None and attention[r,k] else 0)
        study.original_rank=priority
        row=study.run(BASELINE,capital=50000.);row['label']=label
        payload['results'].append(row);dump(OUT/'total_overlay.json',payload)
    print('DONE OVERLAY',flush=True)


if __name__=='__main__':main()
