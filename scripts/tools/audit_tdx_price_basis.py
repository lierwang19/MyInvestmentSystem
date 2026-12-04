"""Bounded, read-only comparison of production closes and local raw closes."""
from bisect import bisect_right
from collections import Counter
from contextlib import closing
from datetime import date
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import now,write_json
from scripts.etl.tdx_sync.formats import iso_date
from scripts.etl.tdx_sync.repository import LocalRepository


def classify(day, delta, events):
    """Only test the immediate next clean cash-only event, never arbitrary subsets."""
    events=sorted(events,key=lambda r:r['event_date'])
    index=bisect_right([r['event_date'] for r in events],day)
    if index < len(events):
        event=events[index]
        gap=(date.fromisoformat(event['event_date'])-date.fromisoformat(day)).days
        if not event.get('problem') and 0 < gap <= 31 and event['value1'] > 0 and all(event[k]==0 for k in ('value2','value3','value4')):
            cash=event['value1']/10
            if abs(delta-cash) <= .01000001:
                return dict(kind='cash_adjustment_candidate',event_date=event['event_date'],cash_per_share=cash)
    return dict(kind='unexplained')


def audit(database, history, production, start, end, codes=None):
    start,end=iso_date(start),iso_date(end)
    if start>end:raise ValueError('Invalid date range')
    totals=Counter();stocks=[]
    with LocalRepository(database,history) as repo, closing(sqlite3.connect(Path(production).resolve().as_uri()+'?mode=ro',uri=True)) as live:
        live.row_factory=sqlite3.Row
        universe=codes or [r[0] for r in repo.official.execute('SELECT ts_code FROM daily_price WHERE trade_date=? ORDER BY ts_code',(end,))]
        for index,code in enumerate(universe):
            raw={r['trade_date']:r['close'] for r in repo.daily(code,start,end)}
            existing=live.execute('SELECT trade_date,close FROM daily_price WHERE ts_code=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date',(code,start,end)).fetchall()
            events=[json.loads(r[0]) for r in repo.official.execute('SELECT payload FROM records WHERE source=? AND ts_code=? AND effective_date BETWEEN ? AND ?',('gbbq',code,start,end))]
            events=[r for r in events if r['category']==1]
            counts=Counter();examples=[];coverage_examples=[]
            existing_dates=set()
            for row in existing:
                day=row['trade_date'];existing_dates.add(day)
                if day not in raw:
                    counts['local_missing']+=1
                    if len(coverage_examples)<25:coverage_examples.append(dict(date=day,kind='local_missing',production_close=row['close']))
                    continue
                if row['close'] is None:
                    counts['production_close_missing']+=1;continue
                counts['compared']+=1;delta=raw[day]-row['close']
                if abs(delta)<=.01000001:
                    counts['raw_close_match']+=1;continue
                classified=classify(day,delta,events)
                counts[classified['kind']]+=1
                if len(examples)<25:
                    examples.append(dict(date=day,local_close=raw[day],production_close=row['close'],delta=delta,**classified))
            counts['production_date_missing']+=len(raw.keys()-existing_dates)
            totals.update(counts)
            stocks.append(dict(ts_code=code,counts=dict(counts),examples=examples,coverage_examples=coverage_examples,
                               mixed_basis_candidate=bool(counts['raw_close_match'] and counts['cash_adjustment_candidate'])))
            if (index+1)%500==0:print(f'Compared {index+1} stocks',flush=True)
    return dict(created_at=now(),start=start,end=end,universe='explicit_codes' if codes else 'official_traded_on_end_date',
                consistency='per-query read-only; not an atomic cross-database snapshot',
                totals=dict(totals),stocks=stocks,
                mixed_basis_candidates=sum(s['mixed_basis_candidate'] for s in stocks),
                production_written=False,scope='close only; cash matches are diagnostic candidates, not proof of ETL origin')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--history',type=Path,default=Path('data/tdx_local/history/history.sqlite'))
    parser.add_argument('--production',type=Path,default=Path('data/market.db'))
    parser.add_argument('--start',required=True);parser.add_argument('--end',required=True)
    parser.add_argument('--codes');parser.add_argument('--output',type=Path,default=Path('output/tdx-price-basis-review/report.json'))
    args=parser.parse_args()
    result=audit(args.database,args.history,args.production,args.start,args.end,args.codes.split(',') if args.codes else None)
    write_json(args.output,result)
    print(dict(stocks=len(result['stocks']),totals=result['totals'],mixed_basis_candidates=result['mixed_basis_candidates']))
