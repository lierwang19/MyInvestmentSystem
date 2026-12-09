"""Audit same-day share-capital agreement; formal PE and market cap remain unset."""
import argparse
from collections import Counter,defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import write_json,now,protect_database
from scripts.etl.tdx_sync.capital_review import post_close_on_day,review_capital
from scripts.etl.tdx_sync.formats import iso_date
from scripts.etl.tdx_sync.repository import LocalRepository


def ro(path):
    protect_database(path)
    conn=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    return conn


def audit(official,catalog,capital,as_of):
    day=iso_date(as_of);counts=Counter();reasons=Counter();rows=[]
    with LocalRepository(official) as repo,closing(ro(catalog)) as archive,closing(ro(capital)) as cap:
        provenance=archive.execute('SELECT d.sha256,d.checked_at FROM downloads d JOIN current_downloads c USING(source,source_key,sha256) WHERE c.source=? AND c.source_key=?',('gbbq','current')).fetchone()
        imported=repo.official.execute('SELECT sha256 FROM imports WHERE source=? AND source_key=?',('gbbq','current')).fetchone()
        if not provenance or not imported or provenance['sha256']!=imported['sha256']:
            raise ValueError('GBBQ catalog and parsed data versions must match')
        snapshots=cap.execute('SELECT captured_at,sha256 FROM capital_snapshots ORDER BY captured_at DESC').fetchall()
        selected=next((r for r in snapshots if post_close_on_day(r['captured_at'],day)),None)
        cached={r['ts_code']:dict(r) for r in cap.execute('SELECT * FROM capital_observations WHERE captured_at=? AND sha256=?',tuple(selected))} if selected else {}
        prices={r['ts_code']:r['close'] for r in repo.official.execute('SELECT ts_code,close FROM daily_price WHERE trade_date=?',(day,))}
        events=defaultdict(list)
        for row in repo.official.execute('SELECT ts_code,payload FROM records WHERE source=? AND effective_date<=?',('gbbq',day)):
            if row['ts_code'] in prices:events[row['ts_code']].append(json.loads(row['payload']))
        for stock,price in sorted(prices.items()):
            report=repo.financial(stock,day)
            reviewed=review_capital(events[stock],cached.get(stock),day,provenance['checked_at'],report)
            reviewed['ts_code']=stock
            counts['stocks']+=1;counts['dual_source_agreement']+=reviewed['dual_source_agreement']
            reasons.update(reviewed['reasons'])
            profit=report.get('parent_profit_ttm') if report else None
            shares=float(reviewed['event_total_shares']) if reviewed['dual_source_agreement'] else None
            reviewed.update(close=price,price_date=day,pe_ttm=None,total_market_cap=None,
                            financial_period=report['period_end'] if report else None,
                            financial_announce_date=report['announce_date'] if report else None,parent_profit_ttm=profit,
                            pe_crosschecked_shares_candidate=price*shares/profit if shares and profit and profit>0 else None,
                            market_cap_candidate=price*shares if shares else None)
            counts['pe_candidates']+=reviewed['pe_crosschecked_shares_candidate'] is not None
            rows.append(reviewed)
        return dict(created_at=now(),as_of=day,summary=dict(counts),reasons=dict(reasons),
                    gbbq_provenance=dict(provenance),cache_snapshot=dict(selected) if selected else None,
                    financial_packages=[dict(r) for r in repo.official.execute('SELECT source_key,sha256,reader_version FROM imports WHERE source=?',('financial',))],
                    tolerance_policy='max(1000 shares, 1 ppm of cache); diagnostic only',
                    production_accepted=False,rows=rows)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--official',type=Path,default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--catalog',type=Path,default=Path('data/tdx_local/catalog.sqlite'))
    parser.add_argument('--capital',type=Path,default=Path('data/tdx_local/capital/capital.sqlite'))
    parser.add_argument('--date',required=True)
    parser.add_argument('--output',type=Path,default=Path('output/tdx-current-capital-review/report.json'))
    args=parser.parse_args();report=audit(args.official,args.catalog,args.capital,args.date)
    write_json(args.output,report)
    print(dict(summary=report['summary'],reasons=report['reasons']))
