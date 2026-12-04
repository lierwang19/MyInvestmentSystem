#!/usr/bin/env python3
"""Compare financial candidates with a tab-delimited broker quote export at its own price."""
import argparse
import csv
import json
from pathlib import Path
import sqlite3
try:
    from .archive import protect_database, write_json
    from .formats import iso_date, stock_market
except ImportError:
    from archive import protect_database, write_json
    from formats import iso_date, stock_market


def compare(database, export, as_of):
    as_of=iso_date(as_of)
    conn=sqlite3.connect(f'{Path(database).resolve().as_uri()}?mode=ro',uri=True)
    records={}
    try:
        for (payload,) in conn.execute('SELECT payload FROM records WHERE source=? AND effective_date<=?',('financial',as_of)):
            f=json.loads(payload); old=records.get(f['ts_code'])
            if old is None or (f['period_end'],f['announce_date'])>(old['period_end'],old['announce_date']):records[f['ts_code']]=f
    finally:conn.close()
    with Path(export).open(encoding='gb18030',newline='') as stream:
        reader=csv.DictReader(stream,delimiter='\t')
        if not {'代码','现价','市净率','市盈(TTM)'}.issubset(reader.fieldnames or []):
            raise ValueError('Export must include 代码/现价/市净率/市盈(TTM)')
        output=[]
        for row in reader:
            code=row['代码'].strip().removeprefix('="').removesuffix('"')
            f=records.get(f'{code}.{stock_market(code)}')
            if not f:continue
            def number(name):
                try:return float(row[name].strip())
                except (ValueError,KeyError):return None
            price=number('现价')
            if price is None or price<=0:continue
            item=dict(ts_code=f['ts_code'],name=row.get('名称'),price=price,as_of=as_of,
                      period_end=f['period_end'],announce_date=f['announce_date'])
            for name,broker,denominator in [('pb','市净率',f['bvps']),('pe','市盈(TTM)',
                    f['parent_profit_ttm']/f['report_shares'] if f['parent_profit_ttm'] is not None and f['report_shares'] and f['report_shares']>0 else None)]:
                expected=number(broker)
                candidate=price/denominator if denominator and denominator>0 else None
                item[name]=dict(broker=expected,candidate=candidate,
                    delta=candidate-expected if candidate is not None and expected is not None else None,
                    within_001=abs(candidate-expected)<=.01 if candidate is not None and expected is not None else None)
            output.append(item)
    return dict(as_of=as_of,price_basis='broker_export_price',export=str(export),rows=output,
                summary={k:dict(comparable=sum(r[k]['within_001'] is not None for r in output),
                                within_001=sum(r[k]['within_001'] is True for r in output)) for k in ('pb','pe')})

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',type=Path,required=True);p.add_argument('--export',type=Path,required=True)
    p.add_argument('--as-of',required=True);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();result=compare(a.database,a.export,a.as_of)
    write_json(a.output,result);print(json.dumps(result['summary'],ensure_ascii=False,indent=2))
