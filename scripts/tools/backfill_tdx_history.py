"""Backfill isolated DAY history and audit overlap against official daily bars."""
import argparse
from collections import Counter
from contextlib import closing
from pathlib import Path
import sqlite3
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.etl.tdx_sync.archive import now, protect_database, write_json, writer_lock
from scripts.etl.tdx_sync.formats import stock_market
from scripts.etl.tdx_sync.history import import_day


def f32(value):
    return struct.unpack('<f', struct.pack('<f', value))[0]


def compare(history, official):
    protect_database(history)
    protect_database(official)
    report = dict(compared=0, matched=0, missing_history=0, differences=[], dates={})
    with closing(sqlite3.connect(Path(history).resolve().as_uri()+'?mode=ro', uri=True)) as hist, closing(sqlite3.connect(Path(official).resolve().as_uri()+'?mode=ro', uri=True)) as ref:
        hist.row_factory = ref.row_factory = sqlite3.Row
        hist.execute('BEGIN')
        ref.execute('BEGIN')
        report['coverage'] = [dict(ts_code=code, rows=count, first_date=start, last_date=end) for code,count,start,end in hist.execute('SELECT ts_code,COUNT(*),MIN(trade_date),MAX(trade_date) FROM history_price GROUP BY ts_code')]
        coverage = {row['ts_code']: row for row in report['coverage']}
        missing_reasons = Counter()
        for day, in ref.execute('SELECT DISTINCT trade_date FROM daily_price ORDER BY trade_date'):
            stats = Counter()
            for row in ref.execute('SELECT * FROM daily_price WHERE trade_date=?', (day,)):
                item = hist.execute('SELECT * FROM history_price WHERE ts_code=? AND trade_date=?', (row['ts_code'], day)).fetchone()
                if item is None:
                    stats['missing_history'] += 1
                    report['missing_history'] += 1
                    span = coverage.get(row['ts_code'])
                    reason = 'stock_absent' if span is None else ('after_history_end' if day > span['last_date'] else ('before_history_start' if day < span['first_date'] else 'inside_history_span'))
                    missing_reasons[reason] += 1
                    continue
                stats['compared'] += 1
                report['compared'] += 1
                fields = [k for k in ('open','high','low','close') if abs(item[k]-row[k]) > 1e-8]
                if item['amount'] != f32(row['amount']):
                    fields.append('amount')
                if item['volume'] not in (row['volume'], f32(row['volume'])):
                    fields.append('volume')
                if fields:
                    stats['different'] += 1
                    report['differences'].append(dict(ts_code=row['ts_code'], trade_date=day, fields=fields, history=dict(item), official=dict(row)))
                else:
                    stats['matched'] += 1
                    report['matched'] += 1
            report['dates'][day] = dict(stats)
        report['missing_reasons'] = dict(missing_reasons)
        report['history_tail_dates'] = dict(Counter(row['last_date'] for row in report['coverage']))
    report['overlap_passed'] = report['compared'] > 0 and not report['differences']
    report['all_official_rows_present_in_history'] = report['missing_history'] == 0
    # Missing history dates remain visible; this is not a full-coverage assertion.
    return report


def run(client, database, official, output):
    report = dict(started_at=now(), production_written=False, imported=[], failed=[], skipped=0)
    with writer_lock(Path(database).parent):
        for market in ('sh','sz','bj'):
            for path in sorted((Path(client)/'vipdoc'/market/'lday').glob('*.day')):
                if path.stem[:2] != market or stock_market(path.stem[2:]) != market.upper():
                    report['skipped'] += 1
                    continue
                try:
                    report['imported'].append(import_day(path, database))
                except (ValueError, OSError, sqlite3.Error) as exc:
                    report['failed'].append(dict(file=str(path), error=str(exc)))
                count = len(report['imported']) + len(report['failed'])
                if count % 250 == 0:
                    print(f'Processed {count} ordinary-stock files', flush=True)
        if report['imported']:
            report['audit'] = compare(database, official)
        report['finished_at'] = now()
        report['passed'] = bool(report['imported']) and not report['failed'] and report['audit']['overlap_passed']
        write_json(Path(output), report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client-root', type=Path, required=True)
    parser.add_argument('--database', type=Path, default=Path('data/tdx_local/history/history.sqlite'))
    parser.add_argument('--official', type=Path, default=Path('data/tdx_local/validation/market.db'))
    parser.add_argument('--output', type=Path, default=Path('output/tdx-history-review/report.json'))
    args = parser.parse_args()
    report = run(args.client_root, args.database, args.official, args.output)
    print(dict(passed=report['passed'], imported=len(report['imported']), failed=len(report['failed']), skipped=report['skipped']), flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
