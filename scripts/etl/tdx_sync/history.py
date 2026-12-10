"""Import ordinary A-share DAY files into a separate, replaceable history DB."""
import argparse
from contextlib import closing
import hashlib
import math
from pathlib import Path
import sqlite3
import struct

from .archive import protect_database, now
from .formats import iso_date, stock_market


def read_day(path):
    path = Path(path)
    market, code = path.stem[:2].upper(), path.stem[2:]
    if stock_market(code) != market:
        raise ValueError('Only ordinary A-share DAY files are supported')
    blob = path.read_bytes()
    if not blob or len(blob) % 32:
        raise ValueError('Empty or truncated DAY file')
    rows, previous = [], ''
    for raw in struct.iter_unpack('<IIIIIfII', blob):
        day = iso_date(raw[0])
        if day <= previous:
            raise ValueError('DAY dates must strictly increase')
        previous = day
        o, h, l, c = (v / 100 for v in raw[1:5])
        amount = raw[5]
        volume = raw[6] * 100 + (raw[7] & 255) if raw[7] & 0xffffff00 == 0xc3640000 else raw[6]
        if not math.isfinite(amount) or amount < 0:
            raise ValueError('Invalid DAY amount')
        if volume:
            if not 0 < l <= min(o, c) <= max(o, c) <= h:
                raise ValueError('Invalid DAY OHLC')
            rows.append((f'{code}.{market}', day, o, h, l, c, volume, amount))
    return rows, hashlib.sha256(blob).hexdigest()


def import_day(path, database):
    path, database = Path(path), Path(database)
    protect_database(database)
    if database.exists() and path.samefile(database):
        raise ValueError('Source and destination must differ')
    rows, sha = read_day(path)  # Validate entire file before replacing this stock.
    if not rows:
        raise ValueError('No traded bars in DAY file')
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as conn, conn:
        # An observer DB must never be mistaken for a disposable history DB.
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables - {'history_price', 'history_imports'}:
            raise ValueError('Destination is not a dedicated history database')
        conn.execute('CREATE TABLE IF NOT EXISTS history_price(ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume INTEGER, amount REAL, PRIMARY KEY(ts_code,trade_date))')
        conn.execute('CREATE TABLE IF NOT EXISTS history_imports(ts_code TEXT PRIMARY KEY, sha256 TEXT, imported_at TEXT, row_count INTEGER)')
        stock = rows[0][0]
        old = conn.execute('SELECT sha256 FROM history_imports WHERE ts_code=?', (stock,)).fetchone()
        if old and old[0] == sha:
            return dict(ts_code=stock, rows=len(rows), changed=False, sha256=sha)
        coverage = conn.execute('SELECT MIN(trade_date),MAX(trade_date),COUNT(*) FROM history_price WHERE ts_code=?', (stock,)).fetchone()
        if coverage[2] and (rows[0][1] > coverage[0] or rows[-1][1] < coverage[1] or len(rows) < coverage[2]):
            raise ValueError('Refresh would shrink existing history coverage')
        dates = {row[1] for row in rows}
        if any(day not in dates for day, in conn.execute('SELECT trade_date FROM history_price WHERE ts_code=?', (stock,))):
            raise ValueError('Refresh would remove existing traded dates')
        conn.execute('DELETE FROM history_price WHERE ts_code=?', (stock,))
        conn.executemany('INSERT INTO history_price VALUES(?,?,?,?,?,?,?,?)', rows)
        conn.execute('INSERT OR REPLACE INTO history_imports VALUES(?,?,?,?)', (stock, sha, now(), len(rows)))
    return dict(ts_code=stock, rows=len(rows), changed=True, sha256=sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('files', type=Path, nargs='+')
    args = parser.parse_args()
    for path in args.files:
        print(import_day(path, args.database))


if __name__ == '__main__':
    main()
