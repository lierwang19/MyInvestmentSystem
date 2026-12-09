"""Read-only service-layer rehearsal; no router registration or global config change."""
import argparse
from copy import deepcopy
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import now,write_json
from scripts.etl.tdx_sync.repository import LocalRepository
from scripts.etl.tdx_sync.formats import iso_date
from web.backend.services.local_market import LocalMarketAdapter
from web.backend.services.market_read_gateway import MarketReadGateway


class LegacyPreview:
    """Reproduce scoped existing read SQL, without loading backend startup side effects."""
    def __init__(self,connection):self.connection=connection

    def kline(self,stock,as_of,days):
        rows=self.connection.execute('SELECT trade_date,open,high,low,close,volume FROM daily_price WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?',(stock,iso_date(as_of),days)).fetchall()
        data=[dict(date=r['trade_date'],**{k:r[k] for k in ('open','high','low','close','volume')}) for r in reversed(rows)]
        return dict(status='success' if data else 'warning',data=data,count=len(data),metadata=dict(price_basis='legacy_unspecified'))

    def latest_prices(self,stocks,as_of):
        prices={};missing=[]
        for stock in stocks:
            row=self.connection.execute('SELECT trade_date,close FROM daily_price WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 1',(stock,iso_date(as_of))).fetchone()
            if row:prices[stock]=dict(price=row['close'],price_date=row['trade_date'],price_basis='legacy_unspecified')
            else:missing.append(stock)
        return dict(status='warning' if missing else 'success',data=prices,missing=missing)

    def valuation(self,stock,as_of,days):
        for table in ('daily_valuation','daily_snapshot'):
            if not self.connection.execute('SELECT 1 FROM sqlite_master WHERE type=? AND name=?',('table',table)).fetchone():continue
            if table=='daily_valuation':
                sql='SELECT v.trade_date,v.pb,v.pe_ttm,p.close FROM daily_valuation v LEFT JOIN daily_price p ON v.ts_code=p.ts_code AND v.trade_date=p.trade_date WHERE v.ts_code=? AND v.trade_date<=? ORDER BY v.trade_date DESC LIMIT ?'
            else:
                sql='SELECT trade_date,pb,pe_ttm,latest AS close FROM daily_snapshot WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?'
            rows=self.connection.execute(sql,(stock,iso_date(as_of),days)).fetchall()
            if rows:
                data=[dict(date=r['trade_date'],pb=r['pb'],pe=r['pe_ttm'],close=r['close']) for r in reversed(rows)]
                return dict(status='success',data=data,count=len(data),metadata=dict(source=table))
        return dict(status='warning',data=[],count=0)


def rehearse(policy_path, official, history, production, codes, as_of):
    baseline_policy=json.loads(Path(policy_path).read_text())
    if any(route!='legacy' for route in baseline_policy['routes'].values()):
        raise ValueError('Rehearsal must begin with all-legacy policy')
    candidate_policy=deepcopy(baseline_policy)
    for purpose in ('kline','latest_prices','reference_metrics'):candidate_policy['routes'][purpose]='local'
    report=dict(created_at=now(),as_of=iso_date(as_of),baseline_policy=baseline_policy,
                candidate_policy=candidate_policy,stocks=[],production_written=False,
                live_routes_changed=False)
    with LocalRepository(official,history) as repo, closing(sqlite3.connect(Path(production).resolve().as_uri()+'?mode=ro',uri=True)) as live:
        live.row_factory=sqlite3.Row;live.execute('PRAGMA query_only=ON')
        local=LocalMarketAdapter(repo);legacy=LegacyPreview(live)
        before=MarketReadGateway(legacy,local,baseline_policy)
        candidate=MarketReadGateway(legacy,local,candidate_policy)
        rollback=MarketReadGateway(legacy,local,baseline_policy)
        for code in codes:
            original=dict(kline=before.kline(code,as_of),latest=before.latest_prices([code],as_of),valuation=before.valuation(code,as_of))
            restored=dict(kline=rollback.kline(code,as_of),latest=rollback.latest_prices([code],as_of),valuation=rollback.valuation(code,as_of))
            selected=dict(kline=candidate.kline(code,as_of),latest=candidate.latest_prices([code],as_of),
                          reference=candidate.reference_metrics(code,as_of),valuation=candidate.valuation(code,as_of))
            quote=selected['latest']['data'].get(code)
            report['stocks'].append(dict(ts_code=code,rollback_equal=original==restored,
                latest_uses_raw=bool(quote and quote['price_basis']=='raw_close'),
                chart_uses_affine=selected['kline']['metadata']['price_basis']=='qfq_affine',
                valuation_stays_legacy=selected['valuation']['metadata']['read_route']=='legacy',
                baseline=original,candidate=selected))
    report['passed']=bool(report['stocks']) and all(all(s[key] for key in ('rollback_equal','latest_uses_raw','chart_uses_affine','valuation_stays_legacy')) for s in report['stocks'])
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy',type=Path,default=Path('config/tdx_read_candidate.json'))
    parser.add_argument('--official',type=Path,default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--history',type=Path,default=Path('data/tdx_local/history/history.sqlite'))
    parser.add_argument('--production',type=Path,default=Path('data/market.db'))
    parser.add_argument('--codes',default='600000.SH,000001.SZ,600150.SH,000623.SZ,601688.SH,603599.SH,601601.SH')
    parser.add_argument('--date',required=True)
    parser.add_argument('--output',type=Path,default=Path('output/tdx-read-gateway-review/report.json'))
    args=parser.parse_args()
    result=rehearse(args.policy,args.official,args.history,args.production,args.codes.split(','),args.date)
    write_json(args.output,result)
    print(dict(passed=result['passed'],stocks=len(result['stocks']),live_routes_changed=False))
    raise SystemExit(0 if result['passed'] else 1)
