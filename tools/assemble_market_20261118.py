"""Assemble dated market matrices; old snapshots are never modified."""
from __future__ import annotations
import gzip
import json
import pickle
import sys
from collections import Counter
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import numpy as np
from refresh_market_20261118 import ROOT, OUT, START, CUT, END, write
sys.path.insert(0,str(ROOT))
import pa_rule_engine
RESTORE = ROOT / 'cache/backtest_restore_tmp'
if str(RESTORE/'pa_rule_engine') not in pa_rule_engine.__path__:
    pa_rule_engine.__path__.append(str(RESTORE/'pa_rule_engine'))
if str(RESTORE) not in sys.path:
    sys.path.append(str(RESTORE))
from pa_rule_engine.models import Bar

FLOATS = ('open','high','low','close','volume','amount','turnover','cap','pe','pb')
PRICES = ('open','high','low','close')
FLAGS = ('is_st','trade_status')
OLD = ROOT/'cache/full_a_share_backtest/full_a_share_dense_market_2012_2026.pkl'


def readjson(path):
    return json.loads(path.read_text(encoding='utf-8'))


def array(value):
    return np.array([float(item) if item not in ('',None) else np.nan for item in value], dtype=np.float64)


def load_old():
    with OLD.open('rb') as handle:
        return pickle.load(handle)


def index_bars():
    return tuple(Bar(datetime.fromisoformat(row[0]),float(row[1]),float(row[3]),float(row[4]),float(row[2]),float(row[5]),float(row[8])*10000)
                 for row in readjson(OUT/'a500.json'))


def make():
    manifest = readjson(OUT/'download_manifest.json')
    old = load_old()
    catalog = {row['code'][3:]:row for row in readjson(OUT/'catalog.json')}
    symbols = tuple(sorted(set(catalog)|set(old.symbols)))
    assert len(symbols)==manifest['requested_symbols']
    dates = [bar.time.date().isoformat() for bar in index_bars()]
    date_row = {day:index for index,day in enumerate(dates)}
    assert dates[-1]==END and CUT in dates
    shape=(len(dates),len(symbols))
    mats={key:np.full(shape,np.nan,dtype='f4') for key in FLOATS}
    mats.update({key:np.zeros(shape,dtype='?') for key in FLAGS+('observed',)})
    bad_rows=Counter()
    for column,symbol in enumerate(symbols):
        path=OUT/'bao_qfq'/f'{symbol}.json.gz'
        if not path.exists():continue
        with gzip.open(path,'rt',encoding='utf-8') as handle:rows=json.load(handle)['rows']
        if any(row[0] not in date_row and row[0]>=dates[0] for row in rows):
            raise ValueError(f'outside index calendar: {symbol}')
        rows=[row for row in rows if row[0] in date_row]
        if not rows:continue
        idx=np.array([date_row[row[0]] for row in rows])
        cols=list(zip(*rows))
        op,hi,lo,cl,vol,amt,turn=(array(cols[index]) for index in range(2,9))
        status=np.array(cols[9])=='1'; st=np.array(cols[10])
        ok=(op>0)&(cl>0)&(lo>0)&(hi+1e-6>=np.maximum(op,cl))&(lo-1e-6<=np.minimum(op,cl))&(vol>0)&(amt>0)&status&np.isin(st,['0','1'])
        bad_rows['bad_active_ohlcv_or_st']+=int(np.sum(status&~ok))
        bad_rows['suspended']+=int(np.sum(~status))
        mats['observed'][idx,column]=True
        mats['is_st'][idx,column]=st!='0'
        mats['trade_status'][idx,column]=ok
        cap=np.divide(amt*100,turn,out=np.full(len(rows),np.nan),where=turn>0)
        for key,values in zip(FLOATS,[op,hi,lo,cl,vol/100,amt,turn,cap,array(cols[11]),array(cols[12])]):
            mats[key][idx[ok],column]=values[ok]
    np.savez(OUT/'native.npz',dates=dates,symbols=symbols,**mats)
    old_to_new=np.array([symbols.index(symbol) for symbol in old.symbols])
    old_dates={day.isoformat():index for index,day in enumerate(old.dates)}
    overlap=[day for day in dates if '2026-07-01'<=day<=CUT and day in old_dates]
    new_rows=np.array([date_row[day] for day in overlap])
    old_rows=np.array([old_dates[day] for day in overlap])
    tail=np.array(dates)>CUT
    stitched={key:mats[key][tail][:,old_to_new].copy() for key in FLOATS+FLAGS+('observed',)}
    excluded={}; anchor_days={}; max_error={}
    for col,symbol in enumerate(old.symbols):
        new_close=mats['close'][new_rows,old_to_new[col]]
        old_close=old.close[old_rows,col]
        eligible=np.flatnonzero(np.isfinite(new_close)&np.isfinite(old_close)&(old_close>0)&(new_close>0))
        if len(eligible)<3:
            excluded[symbol]='less than 3 verifiable overlap dates'
        else:
            window=eligible[-10:];anchor=eligible[-1]
            scale=float(old_close[anchor])/float(new_close[anchor])
            residuals=[]
            for key in PRICES:
                historical=getattr(old,key)[old_rows[window],col]
                fresh=mats[key][new_rows[window],old_to_new[col]]
                residuals.extend(np.abs(fresh*scale/historical-1).tolist())
            err=max(residuals)
            anchor_days[symbol]=overlap[anchor]
            max_error[symbol]=float(err)
            if not np.isfinite(err) or err>0.01:
                excluded[symbol]='overlap OHLC max relative error >1%'
            else:
                for key in PRICES:stitched[key][:,col]*=scale
        if symbol in excluded:
            for key in FLOATS:stitched[key][:,col]=np.nan
            stitched['trade_status'][:,col]=False
    tail_dates=list(np.asarray(dates)[tail])
    for key in ('cap','pe','pb'):
        last=np.asarray(getattr(old,key)[-1],dtype=np.float32).copy()
        for index,day in enumerate(tail_dates):
            today=date.fromisoformat(day)
            week_close=(today.weekday()==4 or (index+1<len(tail_dates) and date.fromisoformat(tail_dates[index+1]).isocalendar()[:2]!=today.isocalendar()[:2]))
            if week_close:
                newer=stitched[key][index]
                valid=np.isfinite(newer)
                last[valid]=newer[valid]
            stitched[key][index]=last
    np.savez(OUT/'market.npz',dates=tail_dates,symbols=old.symbols,**stitched)
    official_daily=[]
    for idx,day in enumerate(dates):
        if day<=CUT:continue
        expected=np.array([item in catalog and catalog[item]['ipoDate']<=day and (not catalog[item]['outDate'] or catalog[item]['outDate']>=day) for item in symbols])
        observed=mats['observed'][idx]
        eligible=mats['trade_status'][idx]
        official_daily.append(dict(day=day,listed=int(expected.sum()),observed=int((expected&observed).sum()),tradable=int((expected&eligible).sum()),
                                  missing=int((expected&~observed).sum()),st_traded=int((expected&eligible&mats['is_st'][idx]).sum()),
                                  valid_cap=int((expected&eligible&np.isfinite(mats['cap'][idx])).sum()),
                                  valid_pe=int((expected&eligible&np.isfinite(mats['pe'][idx])).sum()),
                                  valid_pb=int((expected&eligible&np.isfinite(mats['pb'][idx])).sum())))
    daily_missing={}
    for idx in np.flatnonzero(tail):
        day=dates[idx]
        missing=[sym for col,sym in enumerate(symbols) if sym in catalog and catalog[sym]['ipoDate']<=day and
                 (not catalog[sym]['outDate'] or catalog[sym]['outDate']>=day) and not mats['observed'][idx,col]]
        if missing:daily_missing[day]=missing
    write(OUT/'coverage.json',dict(cutoff_old=CUT,cutoff_new=END,warmup=dates[0],extension_sessions=len(tail_dates),
        native_universe=len(symbols),old_universe=len(old.symbols),excluded_join=excluded,missing_expected=daily_missing,
        overlap_max_residual_percentiles=(np.quantile(list(max_error.values()),[0,.50,.95,.99,1])*100).tolist(),
        anchors=dict(Counter(anchor_days.values())),quality_counts=dict(bad_rows),daily=official_daily,download_errors=manifest['errors'],
        source='BaoStock current-qfq and current catalog screened by ipoDate/outDate, Tencent official-symbol index; not vintage PIT master',
        volume='100-share lots',amount='yuan',cap='historical float cap proxy amount / turnover_fraction',
        historical_join='per-symbol constant scaling of new BaoStock qfq bars to last traded old close with 3+ overlaps and last 10 OHLC residual<=1%; partial sessions untouched, failed joins embargoed; not raw executable prices',
        factors='native daily, stitched cap/PE/PB follow old weekly updates. ST/tradability use actual current-day record. Missing prices remain NaN.'))
    print(json.dumps(dict(extension=len(tail_dates),last=official_daily[-1],rejected=len(excluded),errors=len(manifest['errors'])),ensure_ascii=False),flush=True)


def load_extended_market():
    archived=load_old()
    with np.load(OUT/'market.npz') as extension:
        assert tuple(extension['symbols'])==archived.symbols
        dates=archived.dates+tuple(date.fromisoformat(str(value)) for value in extension['dates'])
        assert len(set(dates))==len(dates)
        matrices={key:np.concatenate([getattr(archived,key),extension[key]],axis=0) for key in PRICES+('volume','amount','cap','pe','pb')+FLAGS}
    assets={**archived.assets,'a500':tuple(bar for bar in archived.assets['a500'] if bar.time.date()<=archived.dates[-1])+tuple(bar for bar in index_bars() if bar.time.date()>archived.dates[-1])}
    return replace(archived,dates=dates,assets=assets,**matrices)


if __name__=='__main__':
    make()
