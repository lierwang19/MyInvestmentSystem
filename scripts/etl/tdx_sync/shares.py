"""Versioned observations of client share capital; not an effective-date history."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import sqlite3
import struct
import zipfile

from .archive import protect_database
from .formats import iso_date, stock_market


def parse_base(blob):
    if len(blob) < 33:
        raise ValueError('Truncated DBF header')
    count = struct.unpack_from('<I',blob,4)[0]
    start, size = struct.unpack_from('<HH',blob,8)
    if start < 33 or start > len(blob) or size < 2 or start + count*size > len(blob):
        raise ValueError('Invalid DBF layout')
    fields, offset, terminator = {}, 1, False
    for pos in range(32,start):
        if (pos-32) % 32:
            continue
        if blob[pos] == 13:
            terminator = True
            break
        if pos+32 > start:
            raise ValueError('Truncated DBF field')
        name=blob[pos:pos+11].split(b'\0')[0].decode('ascii')
        width=blob[pos+16]
        if not width or name in fields:
            raise ValueError('Invalid DBF field')
        fields[name]=(offset,width)
        offset += width
    if not terminator or offset != size or not {'SC','GPDM','ZGB','GXRQ'} <= fields.keys():
        raise ValueError('Required DBF layout missing')
    rows, issues, seen = [], [], set()
    for index in range(count):
        raw=blob[start+index*size:start+(index+1)*size]
        if raw[:1] == b'*':
            continue
        if raw[:1] != b' ':
            raise ValueError('Invalid DBF deletion marker')
        data={key:raw[pos:pos+width].decode('gb18030').strip() for key,(pos,width) in fields.items() if key in {'SC','GPDM','ZGB','GXRQ'}}
        market={'0':'SZ','1':'SH','2':'BJ'}.get(data['SC'])
        if market is None or stock_market(data['GPDM']) != market:
            continue
        stock=data['GPDM']+'.'+market
        if stock in seen:
            raise ValueError('Duplicate ordinary-stock DBF key: '+stock)
        seen.add(stock)
        try:
            shares=Decimal(data['ZGB'])*10000
            if not shares.is_finite() or shares <= 0:
                raise ValueError('Nonpositive total shares')
            updated=iso_date(data['GXRQ'])
        except (InvalidOperation,ValueError):
            issues.append(dict(ts_code=stock,reason='invalid_shares_or_cache_date'))
            continue
        rows.append(dict(ts_code=stock,total_shares=str(shares),cache_updated=updated))
    if not rows:
        raise ValueError('No usable ordinary-stock capital records')
    return rows, issues


def ingest_bundle(bundle, database):
    protect_database(database)
    with zipfile.ZipFile(bundle) as archive:
        if archive.namelist().count('capital/base.dbf') != 1 or archive.namelist().count('manifest.json') != 1:
            raise ValueError('Unique capital snapshot and manifest required')
        info=archive.getinfo('capital/base.dbf')
        if info.file_size > 32*1024*1024:
            raise ValueError('Capital DBF exceeds bounded size')
        blob=archive.read(info)
        manifest=json.loads(archive.read('manifest.json'))
    observed=datetime.fromisoformat(manifest['CapturedAt'])
    if observed.tzinfo is None:
        raise ValueError('Snapshot must include timezone')
    captured=observed.astimezone(timezone.utc).isoformat()
    rows, issues=parse_base(blob)
    sha=hashlib.sha256(blob).hexdigest()
    database=Path(database)
    database.parent.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(database)) as conn, conn:
        tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables-{'capital_snapshots','capital_observations'}:
            raise ValueError('Destination must be a dedicated capital database')
        conn.execute('CREATE TABLE IF NOT EXISTS capital_snapshots(captured_at TEXT,sha256 TEXT,bundle TEXT,issues TEXT,PRIMARY KEY(captured_at,sha256))')
        conn.execute('CREATE TABLE IF NOT EXISTS capital_observations(captured_at TEXT,sha256 TEXT,ts_code TEXT,total_shares TEXT,cache_updated TEXT,PRIMARY KEY(captured_at,sha256,ts_code))')
        conn.execute('CREATE INDEX IF NOT EXISTS capital_stock ON capital_observations(ts_code,captured_at)')
        conflict=conn.execute('SELECT sha256 FROM capital_snapshots WHERE captured_at=? AND sha256<>?',(captured,sha)).fetchone()
        if conflict:
            raise ValueError('Conflicting cache versions at the same capture timestamp')
        old=conn.execute('SELECT 1 FROM capital_snapshots WHERE captured_at=? AND sha256=?',(captured,sha)).fetchone()
        if not old:
            conn.execute('INSERT INTO capital_snapshots VALUES(?,?,?,?)',(captured,sha,str(Path(bundle).resolve()),json.dumps(issues)))
            conn.executemany('INSERT INTO capital_observations VALUES(?,?,?,?,?)',[(captured,sha,r['ts_code'],r['total_shares'],r['cache_updated']) for r in rows])
    return dict(captured_at=captured,sha256=sha,rows=len(rows),issues=issues,changed=not bool(old),effective_date_verified=False)


def observed_shares(database, stock, at):
    """Return an observation available by timestamp; never imply historical validity."""
    protect_database(database)
    moment=datetime.fromisoformat(at)
    if moment.tzinfo is None:
        raise ValueError('Query timestamp must include timezone')
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        conn.row_factory=sqlite3.Row
        row=conn.execute('SELECT * FROM capital_observations WHERE ts_code=? AND captured_at<=? ORDER BY captured_at DESC LIMIT 1',(stock,moment.astimezone(timezone.utc).isoformat())).fetchone()
        return dict(row,effective_date_verified=False,source='windows_base_dbf') if row else None


if __name__ == '__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle',type=Path,required=True)
    parser.add_argument('--database',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(ingest_bundle(args.bundle,args.database),ensure_ascii=False))
