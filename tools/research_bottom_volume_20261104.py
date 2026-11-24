"""Research-only, causal bottom-volume discovery. No broker/config mutations.

Full-universe signal regeneration, not a replay of the old Top10 candidates.
The archived dataset ends 2026-08-07; Dajin's Sep/Oct case is separate.
"""
from __future__ import annotations
import sys, json, pickle, hashlib
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pa_rule_engine
RESTORE = ROOT/'cache/backtest_restore_tmp'
pa_rule_engine.__path__.append(str(RESTORE/'pa_rule_engine'))
sys.path.append(str(RESTORE))
OUT = ROOT/'reports/bottom_volume_20261104'


@dataclass(frozen=True)
class Spec:
    name: str
    mode: str = 'quality'
    multiple: float = 2.
    exhaustion: bool = False


SPECS = [Spec('仅底部倍量', 'naive'), Spec('底部倍量收强'),
         Spec('收强1.5倍', multiple=1.5), Spec('收强2.5倍', multiple=2.5),
         Spec('放量后站回20日线', 'reclaim'), Spec('放量后缩量回踩', 'retest'),
         Spec('收强加冲高回落退出', exhaustion=True)]


def roll(a, window, kind='mean'):
    return getattr(pd.DataFrame(a).rolling(window, min_periods=window), kind)().to_numpy(dtype=np.float32)


def shift(a, n=1):
    b = np.full_like(a, np.nan, dtype=np.float32)
    b[n:] = a[:-n]
    return b


def features(m):
    c, h, l, v = [np.asarray(getattr(m,k),dtype=np.float32) for k in ('close','high','low','volume')]
    c = np.where(c>0,c,np.nan); h=np.where(h>0,h,np.nan);l=np.where(l>0,l,np.nan)
    prev = shift(c)
    high60,low60 = shift(roll(h,60,'max')),shift(roll(l,60,'min'))
    with np.errstate(divide='ignore',invalid='ignore'):
        position=(prev-low60)/np.maximum(high60-low60,.001)
        vr=v/shift(roll(v,20))
        clv=(c-l)/np.maximum(h-l,.001)
        ret5=c/shift(c,5)-1
    ma5,ma10,ma20=roll(c,5),roll(c,10),roll(c,20)
    atr=roll(np.maximum.reduce([h-l,abs(h-prev),abs(l-prev)]),14)
    return dict(c=c,prev=prev,position=position,vr=vr,clv=clv,ma5=ma5,ma10=ma10,
                ma20=ma20,atr=atr,ret5=ret5,prior_high5=shift(roll(h,5,'max')))


def signals(m,f,spec):
    c,prev,vr=f['c'],f['prev'],f['vr']
    valid=(np.isfinite(f['position']) & (m.amount>=30_000_000) & (m.trade_status==1)
           & ~(m.is_st>0) & (m.volume>0))
    event=valid & (f['position']<=.35) & (vr>=spec.multiple) & (c>prev)
    quality=event & (f['clv']>=.65) & (c>=f['ma5']) & (c-f['ma20']<=2.5*f['atr'])
    if spec.mode=='naive': return event
    if spec.mode=='quality': return quality
    # A watch-list entry only survives the next TEN observed sessions. The
    # current row cannot borrow a later event or a later swing-low confirmation.
    output=np.zeros_like(event)
    floor=np.full(c.shape[1],np.nan);event_volume=np.zeros(c.shape[1]);age=np.full(c.shape[1],999)
    used=np.zeros(c.shape[1],bool)
    for r in range(len(c)):
        age+=1
        age[m.low[r]<floor]=999
        active=(age<=10) & (age>=1) & ~used & valid[r]
        if spec.mode=='reclaim':
            ok=(c[r]>=f['ma20'][r]) & (prev[r]<f['ma20'][r-1]) & (f['clv'][r]>=.6)
        else:
            ok=((m.low[r]<=f['ma5'][r]*1.01) & (c[r]>=f['ma5'][r]) & (c[r]>prev[r])
                & (m.volume[r]<event_volume*.8) & (f['ma5'][r]>=f['ma20'][r]))
        output[r]=active & ok & (c[r]-f['ma20'][r]<=2.5*f['atr'][r])
        used[output[r]]=True
        fresh=quality[r]
        floor[fresh]=m.low[r,fresh];event_volume[fresh]=m.volume[r,fresh];age[fresh]=0;used[fresh]=False
    return output


def simulate(m,f,signal,spec,start,end,*,capital=500000.,budget=.30,slip_bps=5.,bear=None,slot_fraction=.05):
    dates=m.dates; ids=[r for r,d in enumerate(dates) if start<=str(d)<=end]
    cash=capital;positions={};trades=[];curve=[];blocked=0;cooldown={};exposure=[]
    slip=slip_bps/10000
    def sell(k,r,price,why):
        nonlocal cash
        p=positions[k];value=p['qty']*price*(1-slip)
        fee=max(5.,value*.00025)+value*(.001 if str(dates[r])<'2023-08-28' else .0005)
        pnl=value-fee-p['cost'];cash+=value-fee
        trades.append(dict(symbol=m.symbols[k],entry=p['day'],exit=str(dates[r]),
                           entry_price=p['entry'],exit_price=price*(1-slip),qty=p['qty'],
                           pnl=round(pnl,4),return_pct=round(pnl/p['cost']*100,4),reason=why))
        del positions[k];cooldown[k]=r+5
    for r in ids:
        if r<61:continue
        # Every scheduled decision below was made at previous close. Today's
        # high/low/close is never used for ranking, sizing or budget selection.
        for k,p in list(positions.items()):
            op=float(m.open[r,k]);prev=float(f['prev'][r,k])
            tradeable=(m.trade_status[r,k]==1 and np.isfinite(op) and op>0 and np.isfinite(prev) and prev>0)
            if not tradeable:continue
            if op/prev<=.905:  # conservative no sale at a down-limit open
                blocked+=1;continue
            why=p.get('pending')
            if why:
                sell(k,r,op,why);continue
            if op<=p['stop']:
                sell(k,r,op,'开盘跳空触及硬止损');continue
        # Fixed 30% total budget; securities bought today are not sold today.
        marks={k:float(f['prev'][r,k]) if np.isfinite(f['prev'][r,k]) and f['prev'][r,k]>0 else p['mark'] for k,p in positions.items()}
        invested=sum(p['qty']*marks[k] for k,p in positions.items());equity=cash+invested
        can_buy=bear is None or not bool(bear[r-1])
        candidates=np.flatnonzero(signal[r-1]) if can_buy else []
        candidates=sorted(candidates,key=lambda k:(float(f['clv'][r-1,k])*3+min(float(f['vr'][r-1,k]),4),m.symbols[k]),reverse=True)
        for k in candidates:
            if k in positions or cooldown.get(k,-1)>=r or len(positions)>=18:continue
            op=float(m.open[r,k]);ref=float(f['c'][r-1,k])
            if not np.isfinite(op) or op<=0 or ref<=0 or m.trade_status[r,k]!=1 or m.is_st[r,k]>0:continue
            # No chasing a gap, including one-price upper-limit sessions.
            if op/ref>1.015 or op/ref<=.905:continue
            price=op*(1+slip)
            target=min(equity*slot_fraction,max(0.,equity*budget-invested),cash, float(m.amount[r-1,k])*.01)
            qty=int(max(0.,target-5)/(price*(1+.00025))//100)*100
            if qty<100:continue
            gross=qty*price;cost=gross+max(5.,gross*.00025)
            if cost>cash:continue
            cash-=cost;invested+=gross
            positions[k]=dict(qty=qty,cost=cost,entry=price,day=str(dates[r]),row=r,
                              stop=price*.92,mark=price,pending=None)
        # Intraday stops happen AFTER the opening purchases. Their proceeds
        # cannot fund an earlier open-price purchase or free an earlier slot.
        # New lots remain locked by T+1 even when today's low crosses the stop.
        for k,p in list(positions.items()):
            if p['row']==r:continue
            op=float(m.open[r,k]);prev=float(f['prev'][r,k])
            if (m.trade_status[r,k]!=1 or not np.isfinite(op) or op<=0
                or not np.isfinite(prev) or prev<=0 or op/prev<=.905):continue
            if float(m.low[r,k])<=p['stop']:
                sell(k,r,p['stop'],'盘中触及既定硬止损')
        for k,p in positions.items():
            close=float(f['c'][r,k])
            if not np.isfinite(close) or close<=0:continue
            p['mark']=close
            gain=close/p['entry']-1
            if bear is not None and bear[r]:p['pending']='慢熊确认后次日退出'
            elif r-p['row']>=30:p['pending']='持有30日后次日退出'
            elif (spec.exhaustion and (gain>=.12 or f['ret5'][r,k]>=.10)
                  and f['vr'][r,k]>=1.5 and f['clv'][r,k]<=.35 and close<f['prev'][r,k]):
                p['pending']='放量冲高回落收盘确认，次日退出'
            elif close<f['ma10'][r,k]:p['pending']='跌破10日线收盘确认，次日退出'
            if gain>=.12:p['stop']=max(p['stop'],p['entry'])  # effective NEXT session
        invested=sum(p['qty']*p['mark'] for p in positions.values());equity=cash+invested
        curve.append(dict(date=str(dates[r]),equity=round(equity,4)))
        exposure.append(invested/equity if equity else 0)
    values=np.array([capital]+[p['equity'] for p in curve]);pnl=np.array([t['pnl'] for t in trades])
    losses=-pnl[pnl<0].sum();ret=values[-1]/capital-1
    metrics=dict(return_pct=round(ret*100,4),annualized_pct=round(((1+ret)**(242/max(1,len(curve)))-1)*100,4),
                 win_rate_pct=round(float(np.mean(pnl>0))*100,4) if len(pnl) else 0,
                 max_drawdown_pct=round(float(np.max(1-values/np.maximum.accumulate(values)))*100,4),
                 profit_factor=round(float(pnl[pnl>0].sum()/losses),4) if losses else None,
                 round_trips=len(trades),average_exposure_pct=round(float(np.mean(exposure))*100,4),
                 blocked_limit_sells=blocked,open_positions=len(positions))
    return dict(metrics=metrics,trades=trades,curve=curve)


def dump(path,obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(obj,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')


def load_market():
    with (ROOT/'cache/full_a_share_backtest/full_a_share_dense_market_2012_2026.pkl').open('rb') as stream:m=pickle.load(stream)
    keep=np.array([s.startswith(('000','001','002','003','600','601','603','605')) for s in m.symbols])
    from types import SimpleNamespace
    p={k:v for k,v in vars(m).items()}
    for name in ('open','high','low','close','amount','volume','cap','pe','pb','is_st','trade_status'):
        p[name]=np.asarray(p[name][:,keep],dtype=np.float32)
    p['symbols']=tuple(np.array(m.symbols)[keep]);p['names']=tuple(np.array(m.names)[keep])
    return SimpleNamespace(**p)


def case_study():
    from pa_rule_engine.market_feeds import ResilientKlineProvider
    from pa_rule_engine.market_regime import A500SlowRegime
    from pa_rule_engine.config import load_config
    from types import SimpleNamespace
    provider=ResilientKlineProvider()
    raw=provider.fetch('002487','1d',bars=600,adjust='none')
    adjusted=provider.fetch('002487','1d',bars=600,adjust='qfq')
    m=SimpleNamespace(dates=tuple(b.time.date() for b in adjusted.bars),symbols=('002487',))
    for field in ('open','high','low','close','volume','amount'):
        setattr(m,field,np.array([[getattr(b,field)] for b in adjusted.bars],dtype=np.float32))
    m.is_st=np.zeros_like(m.close);m.trade_status=(m.volume>0).astype(float)
    f=features(m)
    index=provider.fetch('sh.000510','1d',bars=1000,adjust='none')
    regime=A500SlowRegime(index.bars,load_config(ROOT/'config.json').market_regime)
    dates=[str(x) for x in m.dates]
    annotations=[]
    for i,d in enumerate(dates):
        if '2026-09-01'<=d<='2026-10-20':
            annotations.append(dict(date=d,close=float(m.close[i,0]),volume_multiple=round(float(f['vr'][i,0]),3),
                prior60_position=round(float(f['position'][i,0]),3),close_location=round(float(f['clv'][i,0]),3),
                ma20=round(float(f['ma20'][i,0]),3),
                slow_regime=regime.effective_state(date.fromisoformat(d)).get('state')))
    rows=[]
    bear=np.array([regime.effective_state(d+timedelta(days=1)).get('state')=='systemic_bear' for d in m.dates])
    for spec in SPECS:
        sig=signals(m,f,spec)
        for capital,slot,gated in [(500000.,.05,False),(500000.,.05,True),(50000.,.05,False),(50000.,.10,False)]:
            replay=simulate(m,f,sig,spec,'2026-09-01','2026-11-04',capital=capital,budget=.3,
                            bear=bear if gated else None,slot_fraction=slot)
            rows.append(dict(spec=asdict(spec),capital=capital,slot_fraction=slot,slow_bear_gate=gated,
                             signal_dates=[d for i,d in enumerate(dates) if '2026-09-01'<=d<='2026-10-31' and sig[i,0]],**replay))
    payload=dict(note='案例已被用户选中，不是样本外证明；无51元最高价卖出假设。单股默认5%，另列5万元单股10%敏感性。',
                 rows=rows,annotations=annotations,raw=[asdict(b)|{'time':b.time.isoformat()} for b in raw.bars],
                 adjusted=[asdict(b)|{'time':b.time.isoformat()} for b in adjusted.bars])
    dump(OUT/'dajin_case.json',payload)
    print('CASE',json.dumps([{k:r[k] for k in ('spec','capital','slow_bear_gate','signal_dates','metrics','trades')} for r in rows if r['spec']['name']=='底部倍量收强'],ensure_ascii=False),flush=True)


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    declaration=dict(created_at=datetime.now().isoformat(),research_only=True,specs=[asdict(s) for s in SPECS],
        train=['2018-01-01','2025-09-30'],validation=['2025-10-01','2026-08-07'],
        old_stress=['2013-01-01','2017-12-31'],focus=['2024-10-10','2026-08-07'],
        caveats=['当前存续股票池存在幸存者偏差','当前前复权有因子偏差风险','2013–2016缺少完整历史ST标签',
                 '日线执行不能证明盘中排队成交；跌停开盘保守延迟卖出','该研究期过去已重复使用，并非未见过的样本外测试'],
        selection='只读训练收益排序，要求训练回撤<12%；无达标则不推荐。保留全部声明方案，不继续调参。')
    dump(OUT/'declaration.json',declaration)
    case_study()
    print('LOAD FULL MARKET',flush=True);m=load_market();f=features(m)
    print('MARKET',len(m.symbols),str(m.dates[0]),str(m.dates[-1]),flush=True)
    signals_by_name={s.name:signals(m,f,s) for s in SPECS}
    training=[]
    for spec in SPECS:
        r=simulate(m,f,signals_by_name[spec.name],spec,'2018-01-01','2025-09-30')
        training.append(dict(spec=asdict(spec),**r['metrics']))
        print('TRAIN',json.dumps(training[-1],ensure_ascii=False),flush=True)
    valid=[r for r in training[1:] if r['max_drawdown_pct']<12 and r['round_trips']>=100]
    valid.sort(key=lambda x:(x['return_pct'],x['win_rate_pct'],-x['max_drawdown_pct'],x['profit_factor'] or 0),reverse=True)
    selected=next((s for s in SPECS if valid and s.name==valid[0]['spec']['name']),None)
    payload=dict(declaration=declaration,symbols=len(m.symbols),cutoff=str(m.dates[-1]),training=training,
                 selected=asdict(selected) if selected else None,validation=[])
    dump(OUT/'summary.json',payload)
    chosen=[SPECS[0]]+([selected] if selected else [])
    for spec in chosen:
        for label,start,end,cap,slip in [
            ('full','2018-01-01','2026-08-07',500000.,5.),
            ('holdout','2025-10-01','2026-08-07',500000.,5.),
            ('focus','2024-10-10','2026-08-07',500000.,5.),
            ('2026','2026-01-01','2026-08-07',500000.,5.),
            ('old','2013-01-01','2017-12-31',500000.,5.),
            ('50k','2018-01-01','2026-08-07',50000.,5.),
            ('slip25','2018-01-01','2026-08-07',500000.,25.)]:
            r=simulate(m,f,signals_by_name[spec.name],spec,start,end,capital=cap,slip_bps=slip)
            row=dict(name=spec.name,period=label,start=start,end=end,capital=cap,slip=slip,**r['metrics'])
            payload['validation'].append(row);print('VALIDATE',json.dumps(row,ensure_ascii=False),flush=True)
            dump(OUT/(spec.name+'_'+label+'.json'),r);dump(OUT/'summary.json',payload)
    print('DONE',flush=True)


if __name__=='__main__':main()
