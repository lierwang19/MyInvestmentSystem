#!/usr/bin/env python3
"""Reproduce the five disputed broker PE values using fixed, auditable snapshots."""
import argparse
import csv
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'etl'))
from tdx_sync.archive import write_json
from tdx_sync.formats import iso_date, stock_market
from inspect_tdx_local_financials import read_dbf

CODES=('600150','000623','601688','603599','601601')


def cents(value):
    return str(Decimal(str(value)).quantize(Decimal('.01'),rounding=ROUND_HALF_UP))


def verify(database,quotes,cache,as_of,price_date,restatements=None):
    restatements = restatements or {}
    cutoff,price_date=iso_date(as_of),iso_date(price_date)
    if price_date>=cutoff:
        raise ValueError('Prior-close verification requires price_date before snapshot date')
    with Path(quotes).open(encoding='gb18030',newline='') as stream:
        all_quotes=list(csv.DictReader(stream,delimiter='\t'))
    quote_rows={}
    for q in all_quotes:
        code=(q.get('代码') or '').strip().removeprefix('="').removesuffix('"')
        if code in CODES:
            if code in quote_rows:raise ValueError(f'Duplicate quote: {code}')
            quote_rows[code]=q
    basic={code:r for (market,code),r in read_dbf(cache).items() if code in CODES}
    conn=sqlite3.connect(f'{Path(database).resolve().as_uri()}?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    rows=[]
    try:
        for code in CODES:
            q,b=quote_rows[code],basic[code]
            ts_code=f'{code}.{stock_market(code)}'
            reports={}
            for rec in conn.execute("SELECT payload,source_key FROM records WHERE source='financial' AND ts_code=? AND effective_date<=?",(ts_code,cutoff)):
                f=json.loads(rec['payload']);reports[f['period_end']]=(f,rec['source_key'])
            if not reports:raise ValueError(f'No visible report: {code}')
            f,source_key=reports[max(reports)]
            # This check is deliberately narrow: these five exports explicitly say interim report.
            if q['报告期'].strip()!='中报' or not f['period_end'].endswith('-06-30'):
                raise ValueError(f'Report period changed; review snapshot before accepting {code}')
            shares=Decimal(b['ZGB'])*10000
            profit=Decimal(str(f['parent_profit_ttm']))
            previous,current,broker=map(Decimal,(q['昨收'].strip(),q['现价'].strip(),q['市盈(TTM)'].strip()))
            if min(shares,profit,previous,current,broker)<=0:raise ValueError(f'Invalid positive input: {code}')
            computed=previous*shares/profit
            market=conn.execute('SELECT close FROM daily_price WHERE ts_code=? AND trade_date=?',(ts_code,price_date)).fetchone()
            price_verified=bool(market and Decimal(str(market[0]))==previous)
            cache_visible=bool(b['GXRQ'] and iso_date(b['GXRQ'])<=cutoff)
            year=int(f['period_end'][:4])
            annual=reports.get(f'{year-1}-12-31');prior=reports.get(f'{year-1}-06-30')
            recomputed_ttm=None
            if annual and prior:
                values=[f['parent_profit_ytd'],annual[0]['parent_profit_ytd'],prior[0]['parent_profit_ytd']]
                if all(v is not None for v in values):recomputed_ttm=values[0]+values[1]-values[2]
            crosscheck_basis='historical_report_sum'
            restatement=restatements.get(ts_code)
            if restatement:
                if (restatement['current_period']!=f['period_end'] or
                    restatement['prior_period']!=f'{year-1}-06-30' or
                    iso_date(restatement['published_date'])>cutoff):
                    raise ValueError(f'Invalid restatement evidence period/date: {code}')
                if not annual:raise ValueError(f'Missing annual report: {code}')
                recomputed_ttm=f['parent_profit_ytd']+annual[0]['parent_profit_ytd']-restatement['prior_ytd_restated_yuan']
                crosscheck_basis='restated_comparable_prior_period'
            ttm_verified=bool(recomputed_ttm is not None and abs(float(profit)-recomputed_ttm)<=max(10000,float(profit)*1e-6))
            provenance=dict(conn.execute("SELECT sha256,reader_version FROM imports WHERE source='financial' AND source_key=?",(source_key,)).fetchone())
            rows.append(dict(ts_code=ts_code,name=q['名称'],snapshot_date=cutoff,price_date=price_date,
                quote_current=str(current),quote_previous=str(previous),official_close_verified=price_verified,
                total_shares=str(shares),cache_updated=b['GXRQ'],cache_visible=cache_visible,
                report_period=f['period_end'],announce_date=f['announce_date'],parent_profit_ttm_yuan=str(profit),
                ttm_crosscheck_basis=crosscheck_basis,ttm_verified=ttm_verified,
                restatement_evidence=restatement,ttm_recomputed_yuan=recomputed_ttm,
                ttm_recomputed_delta=float(profit)-recomputed_ttm if recomputed_ttm is not None else None,
                broker_pe=str(broker),computed_pe=str(computed),computed_pe_2dp=cents(computed),
                computed_current_price_pe=str(current*shares/profit),
                pe_matches_2dp=cents(computed)==cents(broker),financial_source=provenance,
                passed=cents(computed)==cents(broker) and price_verified and cache_visible and ttm_verified))
    finally:conn.close()
    return dict(snapshot_date=cutoff,price_date=price_date,formula='prior_close * client_total_shares / FN308_yuan',
        passed=all(r['passed'] for r in rows),rows=rows,
        snapshot_hashes={str(p):hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in (quotes,cache)},
        scope='Five stocks in this snapshot only. Does not prove the original stale snapshot cause or dictate production price basis.')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',type=Path,required=True);p.add_argument('--quotes',type=Path,required=True)
    p.add_argument('--cache',type=Path,required=True);p.add_argument('--as-of',required=True)
    p.add_argument('--restatements',type=Path);p.add_argument('--price-date',required=True);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();r=verify(a.database,a.quotes,a.cache,a.as_of,a.price_date,json.loads(a.restatements.read_text()) if a.restatements else None);write_json(a.output,r)
    print(json.dumps({'passed':r['passed'],'rows':[{k:x[k] for k in ('ts_code','name','broker_pe','computed_pe_2dp','passed')} for x in r['rows']]},ensure_ascii=False,indent=2))
    sys.exit(0 if r['passed'] else 1)
