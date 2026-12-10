#!/usr/bin/env python3
"""Read-only valuation hypotheses; never choose a formula by fitting broker values."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'etl'))
from tdx_sync.archive import write_json
from tdx_sync.formats import iso_date
from inspect_tdx_local_financials import read_dbf


def ratio(price,shares,profit):
    if any(v is None for v in (price,shares,profit)) or price<=0 or shares<=0 or profit<=0:
        return None
    return price*shares/profit


def matches(value,expected):
    return None if value is None or expected is None else abs(value-expected)<=.01


def diagnose(database,export,cache,as_of):
    cutoff=iso_date(as_of)
    conn=sqlite3.connect(f'{Path(database).resolve().as_uri()}?mode=ro',uri=True)
    reports={}
    try:
        for payload, in conn.execute("SELECT payload FROM records WHERE source='financial' AND effective_date<=?",(cutoff,)):
            f=json.loads(payload);reports.setdefault(f['ts_code'][:6],[]).append(f)
    finally:conn.close()
    basic={code:r for (market,code),r in read_dbf(cache).items()}
    result=[]
    with Path(export).open(encoding='gb18030',newline='') as stream:
        reader=csv.DictReader(stream,delimiter='\t')
        required={'代码','现价','昨收','市净率','市盈(TTM)'}
        if not required.issubset(reader.fieldnames or []):raise ValueError('Missing broker columns')
        for row in reader:
            code=(row.get('代码') or '').strip().removeprefix('="').removesuffix('"')
            if code not in reports:continue
            ordered=sorted(reports[code],key=lambda f:(f['period_end'],f['announce_date']),reverse=True)
            f=ordered[0];b=basic.get(code,{})
            def num(value):
                try:return float(value)
                except (ValueError,TypeError):return None
            price,previous,pb,pe=map(num,[row.get('现价'),row.get('昨收'),row.get('市净率'),row.get('市盈(TTM)')])
            if not price or price<=0:continue
            cache_shares=num(b.get('ZGB'));cache_shares=cache_shares*10000 if cache_shares is not None else None
            cache_bvps=num(b.get('TZMGJZ'))
            express_date=f.get('express_announce_date');express_bvps=f.get('express_bvps')
            express_visible=bool(express_date and f['announce_date']<=express_date<=cutoff and express_bvps and express_bvps>0)
            disclosed=express_bvps if express_visible else f['bvps']
            pb_values={k:ratio(price,1,v) for k,v in [('formal_report',f['bvps']),('latest_disclosed',disclosed),('client_cache',cache_bvps)]}
            pe_values={k:ratio(p,shares,f['parent_profit_ttm']) for k,p,shares in [
                ('current_report_shares',price,f['report_shares']),('previous_report_shares',previous,f['report_shares']),
                ('current_cache_shares',price,cache_shares),('previous_cache_shares',previous,cache_shares)]}
            # Explicit historical alternatives for diagnosis only, never silently replace selected report.
            alternatives=[]
            if pe is not None and pe>0:
                for old in ordered:
                    for basis,shares in [('report_shares',old['report_shares']),('cache_shares',cache_shares)]:
                        candidate=ratio(previous,shares,old['parent_profit_ttm'])
                        if matches(candidate,pe):
                            alternatives.append(dict(period_end=old['period_end'],announce_date=old['announce_date'],
                                                     shares_basis=basis,candidate=candidate))
            result.append(dict(ts_code=f['ts_code'],name=row.get('名称'),price=price,previous=previous,
                period_end=f['period_end'],announce_date=f['announce_date'],report_shares=f['report_shares'],
                cache_shares=cache_shares,cache_update=b.get('GXRQ'),formal_bvps=f['bvps'],
                express_bvps=express_bvps,express_announce_date=express_date,
                disclosed_bvps_basis='express' if express_visible else 'formal_report',
                pb=dict(broker=pb,candidates=pb_values,matches={k:matches(v,pb) for k,v in pb_values.items()}),
                pe=dict(broker=pe,candidates=pe_values,matches={k:matches(v,pe) if pe and pe>0 else None for k,v in pe_values.items()},
                        historical_matches=alternatives)))
    summary={}
    for metric in ('pb','pe'):
        summary[metric]={}
        keys=result[0][metric]['matches'] if result else []
        for key in keys:
            summary[metric][key]=dict(comparable=sum(r[metric]['matches'][key] is not None for r in result),
                                      within_001=sum(r[metric]['matches'][key] is True for r in result))
    positive=[r for r in result if r['pe']['broker'] and r['pe']['broker']>0]
    summary['pe_any_previous_price_hypothesis']=dict(comparable=len(positive),
        explained=sum(bool(r['pe']['historical_matches']) for r in positive),
        unexplained=[r['ts_code'] for r in positive if not r['pe']['historical_matches']])
    return dict(as_of=cutoff,summary=summary,rows=result,
        provenance={str(p):hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in (export,cache)},
        caveat='Client cache is an independent snapshot; historical formula matches are diagnostic, not business acceptance.')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',type=Path,required=True);p.add_argument('--export',type=Path,required=True)
    p.add_argument('--cache',type=Path,required=True);p.add_argument('--as-of',required=True)
    p.add_argument('--output',type=Path,required=True);a=p.parse_args()
    r=diagnose(a.database,a.export,a.cache,a.as_of);write_json(a.output,r)
    print(json.dumps(r['summary'],ensure_ascii=False,indent=2))
