"""Preview existing chart response contracts without switching live routes."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import write_json, now
from scripts.etl.tdx_sync.formats import iso_date
from scripts.etl.tdx_sync.repository import LocalRepository
from web.backend.services.local_market import LocalMarketAdapter


def verify(database, history, production, codes, as_of, days=252):
    day=iso_date(as_of)
    report=dict(created_at=now(),as_of=day,production_switched=False,
                ready_for_production=False,
                blockers=['current_total_shares_not_verified','historical_point_in_time_financials_not_verified',
                          'chart_price_basis_requires_migration_acceptance'],stocks=[])
    with LocalRepository(database,history) as repo, closing(sqlite3.connect(Path(production).resolve().as_uri()+'?mode=ro',uri=True)) as live:
        repo.official.execute('BEGIN')
        if repo.history:repo.history.execute('BEGIN')
        live.execute('BEGIN')
        live.row_factory=sqlite3.Row
        adapter=LocalMarketAdapter(repo)
        for code in codes:
            row=dict(ts_code=code,errors=[])
            for basis in ('raw','qfq_affine'):
                try:row[basis]=adapter.kline(code,day,days,price_basis=basis)
                except ValueError as exc:row['errors'].append(dict(stage=basis,error=str(exc)))
            try:row['valuation']=adapter.valuation(code,day,days)
            except ValueError as exc:row['errors'].append(dict(stage='valuation',error=str(exc)))
            try:row['reference_metrics']=adapter.reference_metrics(code,day)
            except ValueError as exc:row['errors'].append(dict(stage='reference_metrics',error=str(exc)))
            existing=live.execute('SELECT trade_date,close FROM daily_price WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?',(code,day,days)).fetchall()
            existing={r['trade_date']:r['close'] for r in existing}
            row['existing_dates']=len(existing)
            for basis in ('raw','qfq_affine'):
                prices=row.get(basis,{}).get('data',[])
                common=[r for r in prices if r['date'] in existing]
                differences=[dict(date=r['date'],local_close=r['close'],production_close=existing[r['date']],delta=r['close']-existing[r['date']]) for r in common if abs(r['close']-existing[r['date']])>.01000001]
                row[basis+'_comparison']=dict(common_dates=len(common),
                    close_differences_over_cent=len(differences),
                    difference_examples=differences[:50],
                    local_only_dates=sorted({r['date'] for r in prices}-existing.keys()),
                    production_only_dates=sorted(existing.keys()-{r['date'] for r in prices}))
            report['stocks'].append(row)
    report['summary']=dict(stocks=len(report['stocks']),errors=sum(len(r['errors']) for r in report['stocks']),
                           pb_available=sum(r.get('valuation',{}).get('metadata',{}).get('available',{}).get('pb',0) for r in report['stocks']))
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database',type=Path,default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--history',type=Path,default=Path('data/tdx_local/history/history.sqlite'))
    parser.add_argument('--production',type=Path,default=Path('data/market.db'))
    parser.add_argument('--date',required=True)
    parser.add_argument('--codes',default='600000.SH,000001.SZ,600150.SH,000623.SZ,601688.SH,603599.SH,601601.SH')
    parser.add_argument('--days',type=int,default=252)
    parser.add_argument('--output',type=Path,default=Path('output/tdx-local-adapter-review/report.json'))
    args=parser.parse_args()
    result=verify(args.database,args.history,args.production,args.codes.split(','),args.date,args.days)
    write_json(args.output,result)
    print(dict(summary=result['summary'],ready_for_production=result['ready_for_production'],blockers=result['blockers']))
