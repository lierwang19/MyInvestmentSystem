"""Report local valuation availability without filling gaps from remote sources."""
import argparse
from collections import Counter
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import now, write_json
from scripts.etl.tdx_sync.formats import iso_date
from scripts.etl.tdx_sync.repository import LocalRepository


def audit(database, history, price_date):
    day = iso_date(price_date)
    counts, reasons, rows = Counter(), Counter(), []
    with LocalRepository(database, history) as repo:
        repo.official.execute('BEGIN')
        if repo.history:
            repo.history.execute('BEGIN')
        stocks = {r[0] for r in repo.official.execute('SELECT ts_code FROM daily_price WHERE trade_date=?', (day,))}
        if repo.history:
            stocks.update(r[0] for r in repo.history.execute('SELECT ts_code FROM history_price WHERE trade_date=?', (day,)))
        for stock in sorted(stocks):
            row = repo.valuation(stock, day)
            rows.append(row)
            for field in ('pb','pe_ttm','pe_report_shares','total_market_cap'):
                counts[field] += row[field] is not None
            reasons.update(row['missing_reasons'])
    return dict(created_at=now(),price_date=day,stocks=len(stocks),available=dict(counts),
                missing_reasons=dict(reasons),production_accepted=False,rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--history', type=Path)
    parser.add_argument('--date', required=True)
    parser.add_argument('--output', type=Path, default=Path('output/tdx-valuation-contract/report.json'))
    args = parser.parse_args()
    result = audit(args.database,args.history,args.date)
    write_json(args.output,result)
    print({k:v for k,v in result.items() if k != 'rows'})
