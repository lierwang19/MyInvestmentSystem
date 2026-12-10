"""Read-only local data interface; no network fallback or production switch."""
from contextlib import ExitStack
import json
import math
from pathlib import Path
import sqlite3

from .adjust_prices import CorporateAction, DailyBar, dec, forward_adjust
from .formats import date_key, iso_date, stock_market
from .archive import protect_database


def validate_stock(stock):
    code, market = stock.split('.')
    if stock_market(code) != market:
        raise ValueError('Only ordinary A shares are supported')


import os as _os

_REPO_CODE_ROOT = Path(__file__).resolve().parents[3]
_REPO_ENV_ROOT = _os.environ.get("MIS_PROJECT_ROOT", "").strip()
_USER_CAT15 = (Path(_REPO_ENV_ROOT).expanduser().resolve() / 'config' / 'tdx_category15_adjustments.json') if _REPO_ENV_ROOT else None
CATEGORY15_ADJUSTMENT_PATH = (
    _USER_CAT15 if (_USER_CAT15 is not None and _USER_CAT15.is_file())
    else (_REPO_CODE_ROOT / 'config' / 'tdx_category15_adjustments.json')
)
_CATEGORY15_CACHE = {}


def load_category15_adjustments(path=None):
    """Verified category-15 price ratios keyed by '<ts_code>|<event_date>'.

    A missing file means no event has been validated yet, so every category-15
    event keeps raising UnsupportedCorporateAction (fail-safe). Results are
    cached per path until the file's mtime_ns/size change; the returned dict is
    shared and must be treated as read-only.
    """
    path = Path(path) if path else CATEGORY15_ADJUSTMENT_PATH
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {}
    stamp = (path.resolve(), stat.st_mtime_ns, stat.st_size)
    cached = _CATEGORY15_CACHE.get(str(path))
    if cached and cached[0] == stamp:
        return cached[1]
    payload = json.loads(path.read_text(encoding='utf-8'))
    entries = {key: dict(value) for key, value in (payload.get('entries') or {}).items()}
    _CATEGORY15_CACHE[str(path)] = (stamp, entries)
    return entries


class LocalRepository:
    def __init__(self, official_database, history_database=None, backup_database=None, *, primary_source='official', canonical=False, category15_adjustments=None):
        if primary_source not in ('official','windows_backup'):raise ValueError('Invalid primary source')
        self.primary_source=primary_source
        self.canonical=canonical
        self.category15_adjustments=(load_category15_adjustments()
                                     if category15_adjustments is None
                                     else dict(category15_adjustments))
        self._stack = ExitStack()
        try:
            self.official = self._open(official_database)
            self.history = self._open(history_database) if history_database else None
            self.backup = self._open(backup_database) if backup_database else None
        except Exception:
            self.close()
            raise

    def _open(self, path):
        if not self.canonical:
            protect_database(path)
        conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
        self._stack.callback(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        return conn

    def close(self):
        self._stack.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def daily(self, stock, start, end):
        validate_stock(stock)
        start, end = iso_date(start), iso_date(end)
        if start > end:
            raise ValueError('Start date exceeds end date')
        merged = {}
        for conn, table, source in ((self.history, 'history_price', 'windows_history'),
                                    (self.backup, 'daily_price', 'windows_backup'),
                                    (self.official, 'market_raw_daily' if self.canonical else 'daily_price', self.primary_source)):
            if conn is None:
                continue
            for row in conn.execute(f'SELECT * FROM {table} WHERE ts_code=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date', (stock, start, end)):
                merged[row['trade_date']] = dict(row, source=row['source'] if self.canonical and table=='market_raw_daily' else source)
        return [merged[day] for day in sorted(merged)]

    def latest(self, stock, as_of):
        """Latest real traded raw bar, bounded by date, with official overlap priority."""
        validate_stock(stock)
        day=iso_date(as_of)
        selected=None
        for conn,table,source in ((self.history,'history_price','windows_history'),
                                  (self.backup,'daily_price','windows_backup'),
                                  (self.official,'market_raw_daily' if self.canonical else 'daily_price',self.primary_source)):
            if conn is None:continue
            row=conn.execute(f'SELECT * FROM {table} WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 1',(stock,day)).fetchone()
            if row and (selected is None or row['trade_date']>=selected['trade_date']):
                selected=dict(row,source=row['source'] if self.canonical and table=='market_raw_daily' else source)
        return selected

    def financial(self, stock, as_of):
        """Latest disclosed formal report; historical restatements are not PIT-safe."""
        validate_stock(stock)
        as_of = iso_date(as_of)
        rows = [json.loads(r[0]) for r in self.official.execute(
            'SELECT payload FROM records WHERE source=? AND ts_code=? AND effective_date<=?',
            ('financial', stock, as_of))]
        if not rows:
            return None
        row = max(rows, key=lambda r: (r['period_end'], r['announce_date']))
        return dict(row, point_in_time_safe=False, source='official',
                    limitation='Current package may contain historical restatements')

    def valuation(self, stock, price_date):
        """Exact-date raw-price valuation. Report shares never imply current shares."""
        price_date = iso_date(price_date)
        prices = self.daily(stock, price_date, price_date)
        report = self.financial(stock, price_date)
        result = dict(ts_code=stock, price_date=price_date, price_basis='raw_close',
                      close=prices[0]['close'] if prices else None,
                      price_source=prices[0]['source'] if prices else None,
                      pb=None, pe_ttm=None, pe_report_shares=None,
                      total_market_cap=None, report_shares=None,
                      total_shares=None, shares_source=None,
                      point_in_time_safe=False, production_accepted=False,
                      missing_reasons=['current_total_shares_not_verified'])
        if not prices:
            result['missing_reasons'].append('exact_date_price_missing')
        if report is None:
            result['missing_reasons'].append('disclosed_financial_report_missing')
            return result
        def positive(value):
            return isinstance(value, (int, float)) and math.isfinite(value) and value > 0
        bvps = report.get('bvps')
        basis, disclosed = 'formal_report', report['announce_date']
        express_date = report.get('express_announce_date')
        if express_date and disclosed <= express_date <= price_date and positive(report.get('express_bvps')):
            bvps, basis, disclosed = report['express_bvps'], 'express', express_date
        profit, shares = report.get('parent_profit_ttm'), report.get('report_shares')
        result.update(period_end=report['period_end'], announce_date=report['announce_date'],
                      bvps=bvps, bvps_basis=basis, bvps_announce_date=disclosed,
                      parent_profit_ttm=profit, profit_basis='FN308_yuan',
                      report_shares=shares, report_shares_basis='report_period_end')
        source = self.official.execute('SELECT source_key,sha256,reader_version FROM imports WHERE source=? AND source_key=?', ('financial', date_key(report['period_end']))).fetchone()
        result['financial_provenance'] = dict(source) if source else None
        if not positive(bvps):
            result['missing_reasons'].append('positive_bvps_missing')
        elif prices:
            result['pb'] = result['close'] / bvps
        if not positive(profit):
            result['missing_reasons'].append('positive_ttm_profit_missing')
        elif not positive(shares):
            result['missing_reasons'].append('positive_report_shares_missing')
        elif prices:
            result['pe_report_shares'] = result['close'] * shares / profit
        return result

    def adjusted(self, stock, start, as_of, *, mode):
        # Events on/before the first displayed traded bar cannot adjust any
        # displayed bar. Later suspension-gap events have a prior bar here.
        raw = self.daily(stock, start, as_of)
        events = []
        for item in self.official.execute('SELECT payload FROM records WHERE source=? AND ts_code=? AND effective_date>? AND effective_date<=?', ('gbbq', stock, raw[0]['trade_date'] if raw else iso_date(start), iso_date(as_of))):
            row = json.loads(item[0])
            if row.get('problem'):
                raise ValueError('Quarantined corporate action for ' + stock)
            kwargs = {}
            if row['category'] == 15:
                # gbbq lacks the exchange ex-rights reference; only a verified
                # price ratio from the offline check may adjust prices here.
                entry = (self.category15_adjustments.get(f"{stock}|{row['event_date']}")
                         or self.category15_adjustments.get((stock, row['event_date'])))
                if entry is not None:
                    kwargs['price_ratio'] = dec(entry['price_ratio'])
            events.append(CorporateAction(int(date_key(row['event_date'])),
                *(dec(row[f'value{i}']) for i in range(1, 5)), category=row['category'], **kwargs))
        bars = [DailyBar(int(date_key(r['trade_date'])), *(dec(r[k]) for k in ('open','high','low','close')), r['volume'], dec(r['amount'])) for r in raw]
        result = forward_adjust(bars, events, mode=mode, as_of=int(date_key(as_of)))
        cutoff = int(date_key(start))
        if cutoff > int(date_key(as_of)):
            raise ValueError('Start date exceeds anchor date')
        return dict(mode=result.mode, anchor_date=result.anchor_date,
                    bars=tuple(b for b in result.bars if b.raw.date >= cutoff),
                    steps=result.steps)
