"""Independently compare archived official daily packages with local and live DBs."""
import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3
import struct
import sys
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import ArchiveStore,write_json,now
from scripts.etl.tdx_sync.formats import date_key,iso_date,parse_daily
from scripts.etl.tdx_sync.repository import LocalRepository


def zero_close_evidence(path, day, stock):
    code,market=stock.split('.')
    key=date_key(day)
    with zipfile.ZipFile(path) as archive:
        prefix=market.lower()+key[2:]
        cod,md1=archive.read(prefix+'.cod'),archive.read(prefix+'.md1')
    for pos in range(0,len(cod),150):
        if cod[pos:pos+6]!=code.encode():continue
        offset=struct.unpack_from('<H',cod,pos+32)[0]*512
        previous,open_,high,low,close=struct.unpack_from('<5d',md1,offset+4)
        volume=struct.unpack_from('<Q',md1,offset+56)[0]
        if close==0 and volume==0:
            return dict(ts_code=stock,date=iso_date(day),previous=previous,
                        open=open_,high=high,low=low,close=close,volume=volume,
                        status='zero_close_no_trade_quote')
    return None


def comparison(code,official,own,production):
    def matches(row):
        return bool(official and row and row.get('close') is not None and abs(official['close']-row['close'])<=.01000001)
    return dict(ts_code=code,official=official,local=own,production=production,
                local_close_matches=matches(own),production_close_matches=matches(production),
                local_no_trade_absence_consistent=bool(official and official['status']=='no_trade' and not own))


def verify(root, database, history, production, dates, codes, offline=False):
    report=dict(started_at=now(),production_written=False,packages=[])
    archive=ArchiveStore(root/'archives',timeout=15,attempts=1)
    try:
        with LocalRepository(database,history) as local, closing(sqlite3.connect(Path(production).resolve().as_uri()+'?mode=ro',uri=True)) as live:
            for day in dates:
                key=date_key(day);day=iso_date(day)
                item=dict(date=day,status='unavailable',comparisons=[])
                try:
                    record=archive.fetch('historical_daily',key,f'https://www.tdx.com.cn/products/data/data/g4day/{key}.zip',validator=lambda path:parse_daily(path,key),offline=offline)
                    rows,_=parse_daily(archive.root/record['local_path'],key)
                    by_code={r['ts_code']:r for r in rows}
                    item.update(status='available',sha256=record['sha256'],archive=record['local_path'])
                    selected=codes.get(day,[]) if isinstance(codes,dict) else codes or sorted(by_code)
                    for code in selected:
                        official=by_code.get(code)
                        own=local.daily(code,day,day)
                        production_row=live.execute('SELECT close,volume FROM daily_price WHERE ts_code=? AND trade_date=?',(code,day)).fetchone()
                        item['comparisons'].append(comparison(code,official,own[0] if own else None,
                            dict(close=production_row[0],volume=production_row[1]) if production_row else None))
                    counts=Counter()
                    for compared in item['comparisons']:
                        quote=compared['official']
                        if not quote:
                            counts['official_stock_absent']+=1;continue
                        counts['ordinary_stock_quotes']+=1
                        if quote['status']=='traded':
                            counts['traded_local_match' if compared['local_close_matches'] else 'traded_local_mismatch_or_missing']+=1
                            counts['traded_production_match' if compared['production_close_matches'] else 'traded_production_mismatch_or_missing']+=1
                        elif compared['local_no_trade_absence_consistent']:
                            counts['no_trade_absence_consistent']+=1
                    item['summary']=dict(counts)
                except Exception as exc:
                    item['status']='failed'
                    item['error']=str(exc)
                report['packages'].append(item)
                write_json(root/'report.json',report)
                print(dict(date=day,status=item['status'],error=item.get('error')),flush=True)
    finally:archive.close()
    report['finished_at']=now();write_json(root/'report.json',report)
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('output/tdx-historical-official-review'))
    parser.add_argument('--database',type=Path,default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--history',type=Path,default=Path('data/tdx_local/history/history.sqlite'))
    parser.add_argument('--production',type=Path,default=Path('data/market.db'))
    parser.add_argument('--dates',required=True)
    parser.add_argument('--codes',default='300091.SZ,000691.SZ,000596.SZ,600299.SH,600717.SH,688693.SH')
    parser.add_argument('--all-stocks',action='store_true')
    args=parser.parse_args()
    result=verify(args.root,args.database,args.history,args.production,args.dates.split(','),None if args.all_stocks else args.codes.split(','))
    raise SystemExit(0 if all(p['status']=='available' for p in result['packages']) else 1)
