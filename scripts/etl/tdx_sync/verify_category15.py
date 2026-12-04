#!/usr/bin/env python3
"""Offline verification of gbbq category-15 (破产重整资本公积转增) events.

gbbq records only the transfer ratio (value3) for category 15; the exchange's
official ex-rights reference price is not in the payload. This script scans
every ordinary A-share category-15 event in the read-only local databases
located via config/tdx_production.json, reconstructs what Tencent's official
qfq daily bars imply for each event and writes the validated price ratios to
config/tdx_category15_adjustments.json consumed by LocalRepository.

For each event E (processed newest first per stock):
  * forward_adjust over local raw bars using only events after E that are
    already trusted (category 1/11/12 plus previously verified category-15)
    yields the affine transform (a, b) of the first post-event bar; its qfq
    close must be reproduced within 0.05 yuan (anchor and event-set guard).
  * implied_ex_ref = (qfq_close(prior_bar) - b) / a, ratio = implied / raw.
    |ratio-1| <= 0.004 -> no ex-rights (price_ratio=1); 0.05 <= ratio < 0.996
    -> pure multiplicative partial ex-rights; the exchange reference is
    rounded to cents when that fits Tencent within tolerance, otherwise the
    full-precision implied ratio is kept.
  * the candidate price_ratio is then re-validated against Tencent qfq closes
    on the prior bar and on the earliest interference-free earlier bar within
    60 bars; every error must stay <= 0.05 yuan.

Only events passing every check are emitted; anything else keeps raising
UnsupportedCorporateAction in production, which is fail-safe. Network uses the
Tencent fqkline endpoint (web.ifzq.gtimg.cn with the proxy.finance.qq.com
mirror as fallback, identical payload); responses are cached under
output/tdx-category15/source so reruns stay offline.
"""
import argparse
from bisect import bisect_left
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from scripts.etl.tdx_sync.adjust_prices import (
    CorporateAction, DailyBar, UnsupportedCorporateAction, dec, forward_adjust)
from scripts.etl.tdx_sync.formats import date_key, iso_date, stock_market

CENT = Decimal("0.01")
DAY_TOLERANCE = Decimal("0.05")
NO_EX_RIGHTS_BAND = Decimal("0.004")
PARTIAL_MIN = Decimal("0.05")
PARTIAL_MAX = Decimal("0.996")
LOOKBACK_BARS = 60
HOSTS = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
         "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get")


def open_ro(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def production_databases(config_path):
    config = json.loads(Path(config_path).read_text(encoding='utf-8'))
    root = Path(config.get('host_project_root') or ROOT)

    def resolve(value):
        path = Path(value)
        return path if path.is_absolute() else root / path
    return resolve(config['official_database']), resolve(config['history_database'])


def scan_events(official):
    """All gbbq rows for ordinary A shares grouped by ts_code."""
    events = defaultdict(list)
    for row in official.execute("SELECT ts_code, payload FROM records WHERE source='gbbq'"):
        payload = json.loads(row['payload'])
        stock = payload.get('ts_code') or row['ts_code']
        if not stock or stock_market(stock.split('.')[0]) != stock.split('.')[-1]:
            continue
        events[stock].append(payload)
    return events


def load_bars(official, history, stock):
    merged = {}
    for conn, table in ((history, 'history_price'), (official, 'daily_price')):
        if conn is None:
            continue
        for row in conn.execute(f'SELECT * FROM {table} WHERE ts_code=? ORDER BY trade_date', (stock,)):
            merged[row['trade_date']] = row
    return [DailyBar(int(date_key(day)), *(dec(merged[day][field]) for field in ('open', 'high', 'low', 'close')),
                     merged[day]['volume'], dec(merged[day]['amount'])) for day in sorted(merged)]


def window_job(symbol, y1, y2):
    param = f'{symbol},day,{y1}-01-01,{y2}-12-31,640,qfq'
    return dict(filename=f'tencent-{symbol}-{y1}-01-01-{y2}-12-31.json',
                urls=[f'{host}?{urlencode({"param": param})}' for host in HOSTS])


def fetch(job, cache_dir, refresh):
    path = cache_dir / job['filename']
    if not refresh and path.exists():
        try:
            parse_qfq(path.read_text(encoding='utf-8-sig'))
            return path, None
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            pass
    errors = []
    for url in job['urls']:
        run = subprocess.run(['curl', '-4fsS', '--connect-timeout', '10', '--max-time', '35',
                              '--retry', '1', url, '-o', str(path) + '.part'],
                             capture_output=True, text=True)
        if run.returncode:
            errors.append(run.stderr[-200:] or f'curl rc={run.returncode}')
            continue
        try:
            parse_qfq((path.with_name(path.name + '.part')).read_text(encoding='utf-8-sig'))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            errors.append(f'{url.split("/")[2]}: bad payload {exc}')
            continue
        (path.with_name(path.name + '.part')).replace(path)
        return path, None
    return None, '; '.join(errors) or 'no response'


def parse_qfq(text):
    payload = json.loads(text)
    data = payload.get('data') or {}
    for series in data.values():
        if not isinstance(series, dict):
            continue
        records = series.get('qfqday') or series.get('day')
        if records:
            return {int(rec[0].replace('-', '')): Decimal(str(rec[2])) for rec in records}
    raise ValueError('no qfqday records')


def trusted_events(rows, verified, stock, event_date_int):
    events = []
    skipped = []
    for row in rows:
        if row.get('problem') or row['category'] not in (1, 11, 12, 15):
            continue
        when = int(date_key(row['event_date']))
        if when <= event_date_int:
            continue
        values = tuple(dec(row[f'value{i}']) for i in range(1, 5))
        if row['category'] == 15:
            ratio = verified.get((stock, row['event_date']))
            if ratio is None:
                skipped.append(row['event_date'])
                continue
            events.append(CorporateAction(when, *values, category=15, price_ratio=ratio))
        else:
            events.append(CorporateAction(when, *values, category=row['category']))
    return events, skipped


def shared_indices(dates, tx, when):
    """(ia, ib): first/last local bar shared with Tencent at/on-after/before the event.

    Suspension gaps can span months, so matching walks the shared-date sets
    instead of a fixed bar count; long suspensions are exactly where a
    restructuring ex-date lands.
    """
    common = sorted(set(dates) & set(tx))
    ia_pos = bisect_left(common, when)
    ib_pos = bisect_left(common, when) - 1
    by_date = {day: i for i, day in enumerate(dates)}
    ia = by_date[common[ia_pos]] if ia_pos < len(common) else None
    ib = by_date[common[ib_pos]] if ib_pos >= 0 else None
    return ia, ib


def verify_event(bars, rows, verified, stock, row, tx):
    """Return (status, price_ratio, entry_or_reason, need_wider_window)."""
    when = int(date_key(row['event_date']))
    events, skipped = trusted_events(rows, verified, stock, when)
    dates = [bar.date for bar in bars]
    ia, ib = shared_indices(dates, tx, when)
    if ia is None or ib is None:
        return ('failed', None, 'no prior/post bar shared with Tencent qfq'
                + (f' (later category-15 unverified: {skipped})' if skipped else ''), True)
    start = max(0, ib - (LOOKBACK_BARS - 1))
    try:
        result = forward_adjust(bars[start:], events, mode='affine')
    except (UnsupportedCorporateAction, ValueError) as exc:
        return 'failed', None, f'trusted-event adjustment failed: {exc}', False
    shift = ib - start
    adj_a = result.bars[ia - start]
    error_after = abs(adj_a.close - tx[dates[ia]])
    if error_after > DAY_TOLERANCE:
        return ('failed', None, f'post-event first-day error {error_after} > {DAY_TOLERANCE}'
                + (f' (later category-15 unverified: {skipped})' if skipped else ''), False)
    a, b = adj_a.multiplier, adj_a.offset
    raw_b = bars[ib].close
    implied = (tx[dates[ib]] - b) / a
    ratio = implied / raw_b
    values = tuple(dec(row[f'value{i}']) for i in range(1, 5))

    blockers = [int(date_key(other['event_date'])) for other in rows
                if not other.get('problem') and other['category'] in (1, 11, 15)
                and int(date_key(other['event_date'])) < when
                and not (other['category'] == 15 and (stock, other['event_date']) in verified)]
    latest_blocker = max(blockers, default=0)
    ie = next((j for j in range(start, ib + 1) if dates[j] > latest_blocker and dates[j] in tx), ib)

    if abs(ratio - Decimal(1)) <= NO_EX_RIGHTS_BAND:
        candidates = [(Decimal(1), str(raw_b))]
    elif PARTIAL_MIN <= ratio < PARTIAL_MAX:
        ex_ref_cents = implied.quantize(CENT, rounding=ROUND_HALF_UP)
        candidates = [(dec(str(ex_ref_cents)) / raw_b, str(ex_ref_cents)),
                      (implied / raw_b, str(implied))]
    else:
        return 'failed', None, f'implied ratio {ratio:.6f} outside validated bands', False

    for price_ratio, ex_reference in candidates:
        try:
            checked = forward_adjust(bars[start:], events + [
                CorporateAction(when, *values, category=15, price_ratio=price_ratio)], mode='affine')
        except (UnsupportedCorporateAction, ValueError) as exc:
            return 'failed', None, f'candidate adjustment failed: {exc}', False
        error_prior = abs(checked.bars[shift].close - tx[dates[ib]])
        error_early = abs(checked.bars[ie - start].close - tx[dates[ie]]) if ie != ib else Decimal(0)
        if error_prior <= DAY_TOLERANCE and error_early <= DAY_TOLERANCE:
            maximum = max(error_after, error_prior, error_early)
            entry = dict(ts_code=stock, event_date=row['event_date'],
                         ex_rights=price_ratio != Decimal(1), price_ratio=str(price_ratio),
                         prior_date=iso_date(dates[ib]), prior_close=str(raw_b),
                         ex_reference=ex_reference, post_date=iso_date(dates[ia]),
                         max_check_error=str(maximum))
            return 'verified', price_ratio, entry, False
    return ('failed', None, f'candidate ratios {", ".join(str(c[0]) for c in candidates)} '
            f'fail prior/early-bar check (prior={error_prior}, early={error_early})', False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config' / 'tdx_production.json')
    parser.add_argument('--out', type=Path, default=ROOT / 'config' / 'tdx_category15_adjustments.json')
    parser.add_argument('--report', type=Path, default=ROOT / 'output' / 'tdx-category15' / 'verification_report.json')
    parser.add_argument('--cache-dir', type=Path, default=ROOT / 'output' / 'tdx-category15' / 'source')
    parser.add_argument('--stock', action='append', help='only verify these ts_codes (repeatable)')
    parser.add_argument('--refresh', action='store_true', help='refetch Tencent references')
    args = parser.parse_args()
    official_path, history_path = production_databases(args.config)
    official, history = open_ro(official_path), open_ro(history_path)
    try:
        events_by_stock = scan_events(official)
        targets = sorted(stock for stock, rows in events_by_stock.items()
                         if any(row['category'] == 15 and not row.get('problem') for row in rows))
        if args.stock:
            targets = [stock for stock in targets if stock in set(args.stock)]
        cache_dir = args.cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        current_year = date.today().year
        jobs = {}
        for stock in targets:
            symbol = stock[-2:].lower() + stock[:6]
            for row in events_by_stock[stock]:
                if row['category'] != 15 or row.get('problem'):
                    continue
                year = int(row['event_date'][:4])
                for y1, y2 in ((max(year - 1, 1990), year), (year, min(year + 1, current_year))):
                    job = window_job(symbol, y1, y2)
                    jobs[job['filename']] = job
        with ThreadPoolExecutor(max_workers=4) as pool:
            fetched = dict(zip(jobs, pool.map(lambda job: fetch(job, cache_dir, args.refresh), jobs.values())))
        fetch_errors = {name: error for name, (_path, error) in fetched.items() if error}

        def merged_tx(symbol, windows):
            merged, missing = {}, []
            for y1, y2 in windows:
                job = window_job(symbol, y1, y2)
                entry = fetched.get(job['filename'])
                if entry is None or entry[0] is None:
                    entry = fetch(job, cache_dir, args.refresh)
                    fetched[job['filename']] = entry
                path, error = entry
                if path is None:
                    fetch_errors[job['filename']] = error
                    missing.append(f'{y1}-{y2}')
                    continue
                merged.update(parse_qfq(path.read_text(encoding='utf-8-sig')))
            return merged, missing

        verified, attempts = {}, []
        for stock in targets:
            rows = events_by_stock[stock]
            bars = load_bars(official, history, stock)
            symbol = stock[-2:].lower() + stock[:6]
            cat15_rows = sorted((row for row in rows if row['category'] == 15 and not row.get('problem')),
                                key=lambda item: date_key(item['event_date']), reverse=True)
            for row in cat15_rows:
                year = int(row['event_date'][:4])
                attempt = dict(ts_code=stock, event_date=row['event_date'], value3=str(row['value3']))
                if not bars or len(bars) < 2:
                    status, ratio, payload = 'failed', None, 'fewer than two local bars'
                else:
                    tx, missing = merged_tx(symbol, ((max(year - 1, 1990), year),
                                                     (year, min(year + 1, current_year))))
                    attempt['missing_windows'] = missing
                    try:
                        status, ratio, payload, wide_needed = verify_event(bars, rows, verified, stock, row, tx)
                    except Exception as exc:  # keep auditing one bad stock isolated
                        status, ratio, payload, wide_needed = 'failed', None, f'{type(exc).__name__}: {exc}', False
                    if status == 'failed' and wide_needed:
                        # Sparse Tencent coverage around long suspensions or the
                        # delisting boundary: retry once with a widened window.
                        tx, missing2 = merged_tx(symbol, ((max(year - 4, 1990), min(year + 1, current_year)),))
                        attempt['wide_window_missing'] = missing2
                        try:
                            status, ratio, payload, _ = verify_event(bars, rows, verified, stock, row, tx)
                        except Exception as exc:
                            status, ratio, payload = 'failed', None, f'{type(exc).__name__}: {exc}'
                attempt['status'] = status
                if status == 'verified':
                    verified[(stock, row['event_date'])] = ratio
                    attempt.update(payload)
                else:
                    attempt['reason'] = payload
                attempts.append(attempt)
    finally:
        official.close()
        history.close()

    entries = {f"{attempt['ts_code']}|{attempt['event_date']}": {
                   key: value for key, value in attempt.items()
                   if key not in ('status', 'value3', 'missing_windows', 'wide_window_missing')}
               for attempt in attempts if attempt['status'] == 'verified'}
    document = dict(schema_version=1,
                    generated_at=datetime.now().astimezone().isoformat(timespec='seconds'),
                    source='tencent_qfq_verified', count=len(entries),
                    entries={key: entries[key] for key in sorted(entries)})
    args.out.write_text(json.dumps(document, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(dict(
        attempts=sorted(attempts, key=lambda item: (item['ts_code'], item['event_date'])),
        fetch_errors=fetch_errors), ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')

    verified_count = len(entries)
    ex_rights = sum(1 for entry in entries.values() if entry['ex_rights'])

    def display(path):
        try:
            return str(Path(path).relative_to(ROOT))
        except ValueError:
            return str(path)
    print(json.dumps(dict(category15_events=len(attempts), verified=verified_count,
                          no_ex_rights=verified_count - ex_rights, partial_ex_rights=ex_rights,
                          failed=len(attempts) - verified_count, fetch_errors=len(fetch_errors),
                          out=display(args.out), report=display(args.report)),
                     ensure_ascii=False))
    for attempt in attempts:
        if attempt['status'] != 'verified':
            print(f"FAILED {attempt['ts_code']} {attempt['event_date']}: {attempt['reason']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
