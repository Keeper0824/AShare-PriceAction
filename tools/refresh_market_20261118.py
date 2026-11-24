"""Versioned research-only A-share EOD snapshot. Reruns reuse completed symbol files."""
from __future__ import annotations
import argparse
import gzip
import json
import math
import socket
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'cache/robustness_20261118'
END = '2026-11-18'
START = '2025-04-01'
CUT = '2026-08-07'
PREFIXES = ('000', '001', '002', '003', '300', '301', '600', '601', '603', '605', '688', '689')
FIELDS = 'date,code,open,high,low,close,volume,amount,turn,tradestatus,isST,peTTM,pbMRQ,adjustflag'


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+'.partial')
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(temporary, 'wt', encoding='utf-8') as handle:
        json.dump(data, handle, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    temporary.replace(path)


def init():
    import baostock as bao
    import baostock.util.socketutil as transport
    from types import SimpleNamespace
    socket.setdefaulttimeout(20)
    class BoundedSocket(socket.socket):
        def recv(self, buffersize, flags=0):
            chunk=super().recv(buffersize,flags)
            if not chunk:
                raise ConnectionError('BaoStock session closed')
            return chunk
    transport.socket=SimpleNamespace(socket=BoundedSocket, AF_INET=socket.AF_INET, SOCK_STREAM=socket.SOCK_STREAM)
    login = bao.login()
    if login.error_code != '0':
        raise RuntimeError(login.error_msg)


def fetch_one(symbol):
    import baostock as bao
    path = OUT/'bao_qfq'/f'{symbol}.json.gz'
    if path.exists():
        return symbol, None
    code = ('sh.' if symbol.startswith('6') else 'sz.')+symbol
    for attempt in range(2):
        try:
            query = bao.query_history_k_data_plus(code, FIELDS, start_date=START, end_date=END, frequency='d', adjustflag='2')
            rows = []
            while query.error_code=='0' and query.next():
                row = query.get_row_data()
                if row[1] != code or row[-1] != '2' or not START<=row[0]<=END or (rows and rows[-1][0]>=row[0]):
                    raise ValueError('identity, adjustment, date or sequence mismatch')
                rows.append(row)
            if query.error_code != '0' or not rows:
                raise RuntimeError(f'empty/error {query.error_code} {query.error_msg}')
            write(path, {'source':'BaoStock','fields':FIELDS.split(','),'rows':rows})
            return symbol, None
        except Exception as err:
            message = str(err)
            if attempt == 0:
                try:
                    time.sleep(1)
                    init()
                except Exception:
                    pass
    return symbol, message


def download():
    import requests
    import baostock as bao
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=8)))
    if now.strftime('%Y-%m-%d %H:%M') < END+' 15:01':
        raise RuntimeError('requested end may still be forming')
    init()
    symbols = {path.stem for path in (ROOT/'cache/full_a_share_backtest/universe_seed').glob('*.json') if path.stem.isdigit()}
    catalog_path = OUT/'catalog.json'
    if not catalog_path.exists():
        query = bao.query_stock_basic()
        catalog = []
        while query.error_code=='0' and query.next():
            row = dict(zip(query.fields, query.get_row_data()))
            symbol = row['code'][3:]
            if row['type']=='1' and row['code'][:3] in ('sh.','sz.') and symbol.startswith(PREFIXES) and row['ipoDate']<=END and (not row['outDate'] or row['outDate']>CUT):
                catalog.append(row)
        if query.error_code!='0' or len(catalog)<4900:
            raise RuntimeError('partial universe')
        write(catalog_path, catalog)
    symbols.update(row['code'][3:] for row in json.loads(catalog_path.read_text(encoding='utf-8')))
    if not (OUT/'a500.json').exists():
        response = requests.get('https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get',
                                params={'param':'sh000510,day,,,430,'},timeout=15)
        response.raise_for_status()
        rows=response.json()['data']['sh000510']['day']
        rows=[row for row in rows if START<=row[0]<=END]
        if not rows or rows[-1][0]!=END or len({row[0] for row in rows})!=len(rows):
            raise RuntimeError('incomplete daily calendar')
        write(OUT/'a500.json',rows)
    bao.logout()
    errors={}
    tasks=sorted(symbols,key=lambda symbol:(symbol.startswith(('300','301','688','689')),symbol))
    progress=OUT/'download_progress.json'
    with ProcessPoolExecutor(max_workers=6, initializer=init) as executor:
        for count,(symbol,error) in enumerate(executor.map(fetch_one,tasks,chunksize=2),1):
            if error:errors[symbol]=error
            if count%100==0:
                write(progress,dict(processed=count,requested=len(tasks),errors=errors))
                print('Downloaded',count,'/',len(tasks),'errors',len(errors),flush=True)
    write(OUT/'download_manifest.json',dict(source='BaoStock',end=END,requested_symbols=len(tasks),errors=errors,requested_at=now.isoformat()))
    print('DOWNLOAD DONE',len(tasks),len(errors),flush=True)


if __name__=='__main__':
    download()
