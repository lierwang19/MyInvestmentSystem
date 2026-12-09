"""Isolated transactional ingestion store; production reads require accepted-run provenance."""
import json
import sqlite3
from pathlib import Path
try:
    from .archive import protect_database, now
except ImportError:
    from archive import protect_database, now


READER_VERSION = 2


class ShadowStore:
    def __init__(self, path):
        path = Path(path)
        protect_database(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript('''
          CREATE TABLE IF NOT EXISTS imports(source TEXT, source_key TEXT, sha256 TEXT,
            imported_at TEXT, row_count INTEGER, metadata TEXT, PRIMARY KEY(source,source_key));
          CREATE TABLE IF NOT EXISTS records(source TEXT, source_key TEXT, record_key TEXT,
            ts_code TEXT, effective_date TEXT, payload TEXT NOT NULL,
            PRIMARY KEY(source,source_key,record_key));
          CREATE INDEX IF NOT EXISTS records_stock ON records(source,ts_code,effective_date);
          CREATE TABLE IF NOT EXISTS daily_price(ts_code TEXT, trade_date TEXT,
            open REAL, high REAL, low REAL, close REAL, volume INTEGER, amount REAL,
            PRIMARY KEY(ts_code,trade_date));
          CREATE INDEX IF NOT EXISTS daily_price_date ON daily_price(trade_date);
        ''')

        if 'reader_version' not in {r[1] for r in self.conn.execute('PRAGMA table_info(imports)')}:
            self.conn.execute('ALTER TABLE imports ADD COLUMN reader_version INTEGER NOT NULL DEFAULT 0')
            self.conn.commit()

    def close(self):
        self.conn.close()

    def imported(self, source, key, sha):
        row = self.conn.execute('SELECT sha256,reader_version FROM imports WHERE source=? AND source_key=?', (source,key)).fetchone()
        return bool(row and row[0] == sha and row[1] == READER_VERSION)

    def replace(self, source, key, sha, rows, metadata):
        if self.imported(source,key,sha):
            return False
        with self.conn:
            self.conn.execute('DELETE FROM records WHERE source=? AND source_key=?', (source,key))
            if source == 'daily':
                day = metadata['trade_date']
                self.conn.execute('DELETE FROM daily_price WHERE trade_date=?', (day,))
            for i, row in enumerate(rows):
                effective = row.get('announce_date',row.get('trade_date',row.get('event_date')))
                self.conn.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',
                    (source,key,str(i),row.get('ts_code'),effective,json.dumps(row,ensure_ascii=False)))
                if source == 'daily' and row['status'] == 'traded':
                    self.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',
                        tuple(row[k] for k in ('ts_code','trade_date','open','high','low','close','volume','amount')))
            self.conn.execute('INSERT OR REPLACE INTO imports VALUES(?,?,?,?,?,?,?)',
                (source,key,sha,now(),len(rows),json.dumps(metadata,ensure_ascii=False),READER_VERSION))
        return True

    def valuation_candidates(self, as_of):
        # Latest visible report, not latest package. Prices must be on the requested date.
        financial = {}
        periods = {}
        for item in self.conn.execute('SELECT payload FROM records WHERE source=? AND effective_date<=?', ('financial',as_of)):
            row = json.loads(item[0])
            periods[(row['ts_code'],row['period_end'])] = row
            old = financial.get(row['ts_code'])
            if old is None or (row['period_end'],row['announce_date']) > (old['period_end'],old['announce_date']):
                financial[row['ts_code']] = row
        output = []
        for p in self.conn.execute('SELECT ts_code,close FROM daily_price WHERE trade_date=?', (as_of,)):
            f = financial.get(p['ts_code'])
            if not f:
                continue
            bvps, shares, ttm = f['bvps'], f['report_shares'], f['parent_profit_ttm']
            express_date, express_bvps = f.get('express_announce_date'), f.get('express_bvps')
            use_express = bool(express_date and f['announce_date'] <= express_date <= as_of
                               and express_bvps is not None and express_bvps > 0)
            disclosed_bvps = express_bvps if use_express else bvps
            period = f['period_end']
            recomputed = None
            if period.endswith('12-31'):
                recomputed = f['parent_profit_ytd']
            else:
                previous_year = str(int(period[:4])-1)
                annual = periods.get((p['ts_code'],previous_year+'-12-31'))
                prior = periods.get((p['ts_code'],previous_year+period[4:]))
                if annual and prior and all(x is not None for x in (f['parent_profit_ytd'],annual['parent_profit_ytd'],prior['parent_profit_ytd'])):
                    recomputed = f['parent_profit_ytd']+annual['parent_profit_ytd']-prior['parent_profit_ytd']
            output.append(dict(ts_code=p['ts_code'], price_date=as_of, close=p['close'],
                period_end=f['period_end'],announce_date=f['announce_date'],
                pb_latest_disclosed=p['close']/disclosed_bvps if disclosed_bvps and disclosed_bvps > 0 else None,
                bvps_basis='express' if use_express else 'formal_report',
                bvps_announce_date=express_date if use_express else f['announce_date'],
                pb_report_bvps=p['close']/bvps if bvps and bvps > 0 else None,
                pe_report_shares=p['close']*shares/ttm if shares and shares > 0 and ttm and ttm > 0 else None,
                bvps=bvps,report_shares=shares,parent_profit_ttm=ttm,
                parent_profit_ttm_recomputed=recomputed,
                ttm_recompute_delta=ttm-recomputed if ttm is not None and recomputed is not None else None,
                acceptance='candidate_pending_broker_comparison'))
        return output
