"""Ingest independent valuation checks and accepted current capital into market.db.

This is collection, not calculation. Calculators and API readers use only the
canonical DB; archived client files are read here solely as validated ETL inputs.
"""
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import zipfile

from scripts.etl.market_store import accepted_windows
from scripts.etl.tdx_sync.shares import parse_base
from web.backend.services import valuation_data as data, production_market
from web.backend.services.data_maintenance import targets


def reference_payload(existing,quote,day,now):
    try:
        stamp=datetime.strptime(quote.get('quote_time',''),'%Y%m%d%H%M%S').replace(tzinfo=now.tzinfo)
        if not day<=stamp.date().isoformat()<=now.date().isoformat() or stamp>now:return None
    except (ValueError,TypeError):return None
    if quote.get('source')!='tencent_a' or not data.positive(quote.get('price')):return None
    fields=('price','pb_reference','pe_reference','market_cap_reference','total_shares_reference','quote_time','source')
    # A later observation verifies unchanged current capital only. Never replace
    # historical PB/PE references or relabel its actual observation timestamp.
    payload={k:quote.get(k) for k in fields} if stamp.date().isoformat()==day else dict(existing or {})
    capital_ref={k:quote.get(k) for k in ('price','market_cap_reference','total_shares_reference','quote_time','source')}
    capital_ref['schema']='tencent-total-capital-v1'
    payload['capital_reference']=capital_ref
    # Newer live references can validate the latest current snapshot, with their
    # real timestamp retained. They are never historical point-in-time evidence.
    payload['current_reference']=dict({k:quote.get(k) for k in fields},schema='tencent-current-valuation-v1')
    return payload


def collect(root,day,scope='universe',*,collect_quotes=True):
    from web.backend.services.quote_fetchers.tencent_fetcher import TencentFetcher
    root=Path(root);database=root/'data/market.db'
    if day!=production_market.as_of_day():raise ValueError('只采集最新完成交易日的独立估值校验，不回填历史验证')
    with closing(sqlite3.connect(database,timeout=120)) as conn:
        conn.row_factory=sqlite3.Row;conn.executescript(data.SCHEMA)
        codes=targets(root,scope,conn,day)
        existing={r['ts_code']:json.loads(r['payload']) for r in conn.execute('SELECT ts_code,payload FROM valuation_quote_reference WHERE trade_date=?',(day,))}
    fetched=TencentFetcher().fetch(codes) if collect_quotes else {};references=[]
    for stock,quote in fetched.items():
        payload=reference_payload(existing.get(stock),quote,day,production_market.sh_now())
        if payload is None:continue
        references.append((stock,day,json.dumps(payload,ensure_ascii=False),data.digest(payload)))
    capital=[];receipt=None;capital_warning=None
    try:
        staged,report=accepted_windows(root,day)
        folder=staged.parent.parent;state=json.loads((folder/'run.json').read_text());info=state.get('capital',{})
        if info.get('status')!='observed':raise ValueError('Current client capital observation unavailable')
        with closing(sqlite3.connect((folder/'validation/capital.sqlite').resolve().as_uri()+'?mode=ro',uri=True)) as obs:
            snapshot=obs.execute('SELECT captured_at,sha256,bundle FROM capital_snapshots WHERE captured_at=? AND sha256=?',(info['captured_at'],info['sha256'])).fetchone()
        if not snapshot:raise ValueError('Capital snapshot does not match completed client run')
        bundle=folder/'source'/Path(snapshot[2]).name
        expected=re.fullmatch(r'client-([a-f0-9]{64})\.zip',bundle.name)
        if not expected:raise ValueError('Invalid archived client bundle name')
        with bundle.open('rb') as stream:
            if hashlib.file_digest(stream,'sha256').hexdigest()!=expected[1]:raise ValueError('Archived client bundle hash mismatch')
        with zipfile.ZipFile(bundle) as archive:
            entry=archive.getinfo('capital/base.dbf')
            if entry.file_size>32*1024*1024:raise ValueError('Capital archive exceeds size limit')
            blob=archive.read(entry)
        if hashlib.sha256(blob).hexdigest()!=snapshot[1]:raise ValueError('Capital DBF SHA differs from accepted observation')
        rows,issues=parse_base(blob)
        observed=datetime.fromisoformat(snapshot[0]).astimezone(production_market.sh_now().tzinfo)
        if observed.date().isoformat()!=day or observed.hour<15:raise ValueError('Current post-close capital snapshot required')
        capital=[(r['ts_code'],day,r['total_shares'],r['cache_updated'],snapshot[0],snapshot[1],folder.name) for r in rows]
        receipt=dict(trade_date=day,captured_at=snapshot[0],source_sha256=snapshot[1],run_id=folder.name,issues=issues,point_in_time_safe=False)
    except (OSError,ValueError,KeyError,sqlite3.Error,zipfile.BadZipFile) as exc:capital_warning=str(exc)
    with closing(sqlite3.connect(database,timeout=120)) as target, target:
        target.execute('BEGIN IMMEDIATE')
        target.executemany('INSERT OR REPLACE INTO valuation_quote_reference VALUES(?,?,?,?)',references)
        if receipt:
            target.execute('DELETE FROM market_capital_observation WHERE trade_date=?',(day,))
            target.executemany('INSERT INTO market_capital_observation VALUES(?,?,?,?,?,?,?)',capital)
            target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('capital_receipt',json.dumps(receipt)))
    return dict(network_fetch=collect_quotes,reference_count=len(references),capital_count=len(capital),capital_warning=capital_warning,as_of=day)
