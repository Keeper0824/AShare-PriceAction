import sys
from pathlib import Path
from types import SimpleNamespace
from datetime import date,timedelta
import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from research_bottom_volume_20261104 import features,signals,Spec,simulate


def market(n=110):
    c=np.full((n,1),10.,dtype=np.float32)
    return SimpleNamespace(dates=tuple(date(2020,1,1)+timedelta(days=i) for i in range(n)),
        symbols=('600000',),open=c.copy(),high=c+1,low=c-1,close=c,
        amount=np.full_like(c,100_000_000),volume=np.full_like(c,1000),
        is_st=np.zeros_like(c),trade_status=np.ones_like(c))


def test_no_future_rows_change_earlier_features_or_signals():
    m=market();m.volume[70]=5000;m.close[70]=10.7
    original=features(m)
    before={mode:signals(m,original,Spec(mode,mode))[:81].copy() for mode in ['naive','quality','reclaim','retest']}
    m.close[81:]=50;m.high[81:]=60;m.volume[81:]=99999
    changed=features(m)
    for key in original:np.testing.assert_allclose(original[key][:81],changed[key][:81],equal_nan=True)
    for mode in before:np.testing.assert_array_equal(before[mode],signals(m,changed,Spec(mode,mode))[:81])


def test_signal_at_close_enters_next_open_and_enforces_t1():
    m=market(70);s=np.zeros_like(m.close,dtype=bool);s[61]=True
    m.low[62]=1;m.low[63]=1
    f=features(m);r=simulate(m,f,s,Spec('test'),str(m.dates[61]),str(m.dates[-1]))
    assert r['trades'][0]['entry']==str(m.dates[62])
    assert r['trades'][0]['exit']==str(m.dates[63])


def test_gap_chase_limit_and_lot_affordability():
    m=market(70);s=np.zeros_like(m.close,dtype=bool);s[61]=True
    m.open[62]=10.3
    assert simulate(m,features(m),s,Spec('test'),str(m.dates[61]),str(m.dates[-1]))['metrics']['open_positions']==0
    m.open[:]=35;m.close[:]=35;m.high[:]=36;m.low[:]=34
    r=simulate(m,features(m),s,Spec('test'),str(m.dates[61]),str(m.dates[-1]),capital=50000)
    assert r['metrics']['open_positions']==0 and r['metrics']['return_pct']==0


def test_down_limit_exit_deferred_not_filled_at_hypothetical_stop():
    m=market(70);s=np.zeros_like(m.close,dtype=bool);s[61]=True
    m.open[63]=8.9;m.low[63]=8.9;m.high[63]=8.9;m.close[63]=8.9
    r=simulate(m,features(m),s,Spec('test'),str(m.dates[61]),str(m.dates[-1]))
    assert r['metrics']['blocked_limit_sells']>0
    assert not any(t['exit']==str(m.dates[63]) for t in r['trades'])


def test_total_budget_stays_bounded_and_bear_gate_uses_prior_day():
    m=market(70);s=np.zeros_like(m.close,dtype=bool);s[61]=True
    bear=np.zeros(70,dtype=bool);bear[61]=True
    r=simulate(m,features(m),s,Spec('test'),str(m.dates[61]),str(m.dates[-1]),bear=bear)
    assert r['metrics']['return_pct']==0 and not r['trades']


def two_stock_market():
    m=market(64)
    m.symbols=('600000','600001')
    for field in ('open','high','low','close','amount','volume','is_st','trade_status'):
        setattr(m,field,np.repeat(getattr(m,field),2,axis=1))
    m.low[:]=9.5
    s=np.zeros_like(m.close,dtype=bool)
    s[61,0]=True;s[62,1]=True
    return m,s


def test_intraday_stop_proceeds_cannot_fund_earlier_open_purchase():
    m,s=two_stock_market()
    m.low[63,0]=9.
    r=simulate(m,features(m),s,Spec('test'),str(m.dates[61]),str(m.dates[-1]),
               budget=1.,slot_fraction=1.)
    assert len(r['trades'])==1 and r['trades'][0]['symbol']=='600000'
    assert r['metrics']['open_positions']==0


def test_opening_stop_proceeds_can_fund_same_open_purchase():
    m,s=two_stock_market()
    m.open[63,0]=9.15;m.low[63,0]=9.
    r=simulate(m,features(m),s,Spec('test'),str(m.dates[61]),str(m.dates[-1]),
               budget=1.,slot_fraction=1.)
    assert len(r['trades'])==1 and r['trades'][0]['symbol']=='600000'
    assert r['metrics']['open_positions']==1
