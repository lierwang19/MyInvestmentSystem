"""Publish accepted source packages to the sole business market database.

Staging databases are ingestion inputs only. Raw prices have their own table:
legacy daily_price contains adjusted bars and must never be mixed with raw OHLC.
All publication data and its acceptance receipt commit in one SQLite transaction.
"""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

_CODE_ROOT = str(Path(__file__).resolve().parents[2])
if _CODE_ROOT not in sys.path:
    sys.path.insert(0, _CODE_ROOT)
try:
    import fcntl
except ImportError:
    from web.backend import file_lock as fcntl

SCHEMA = '''
CREATE TABLE IF NOT EXISTS market_raw_daily(
 ts_code TEXT NOT NULL,trade_date TEXT NOT NULL,open REAL,high REAL,low REAL,close REAL,
 volume INTEGER,amount REAL,source TEXT NOT NULL,priority INTEGER NOT NULL,
 PRIMARY KEY(ts_code,trade_date));
CREATE INDEX IF NOT EXISTS market_raw_date ON market_raw_daily(trade_date);
CREATE TABLE IF NOT EXISTS imports(source TEXT,source_key TEXT,sha256 TEXT,
 imported_at TEXT,row_count INTEGER,metadata TEXT,reader_version INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(source,source_key));
CREATE TABLE IF NOT EXISTS records(source TEXT,source_key TEXT,record_key TEXT,
 ts_code TEXT,effective_date TEXT,payload TEXT NOT NULL,PRIMARY KEY(source,source_key,record_key));
CREATE INDEX IF NOT EXISTS records_stock ON records(source,ts_code,effective_date);
CREATE TABLE IF NOT EXISTS market_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_publications(
 id INTEGER PRIMARY KEY,source TEXT NOT NULL,as_of TEXT NOT NULL,published_at TEXT NOT NULL,
 receipt TEXT NOT NULL,UNIQUE(source,as_of));
'''

from web.backend.services.valuation_data import SCHEMA as VALUATION_SCHEMA
SCHEMA += VALUATION_SCHEMA
from scripts.etl.market_aggregate import SCHEMA as AGGREGATE_SCHEMA
SCHEMA += AGGREGATE_SCHEMA


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def readonly(path):
    conn=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=30)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


@contextmanager
def publication_lock(database):
    with Path(str(database)+'.publish.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        try:yield
        finally:fcntl.flock(lock,fcntl.LOCK_UN)


def initialize(conn):
    conn.executescript(SCHEMA)


def _run_folder(root, output):
    # Ledger paths can refer to the host while the publisher runs in Docker.
    name=Path(output).name
    if name in ('','.','..'):raise ValueError('Invalid run folder')
    folder=(root/'data/tdx_observation/runs'/name).resolve()
    if not folder.is_relative_to((root/'data/tdx_observation/runs').resolve()):
        raise ValueError('Run folder escaped observation directory')
    return folder


def accepted_official(root, source, day):
    with closing(readonly(root/'data/tdx_observation/observation.sqlite')) as ledger:
        runs=ledger.execute("SELECT output FROM runs WHERE channel='official' AND status='passed' AND baseline=0 AND target_date=? ORDER BY finished_at DESC",(day,)).fetchall()
    actual={(r['source'],r['source_key']):(r['sha256'], r['reader_version'] if 'reader_version' in r.keys() else None)
            for r in source.execute("SELECT * FROM imports WHERE source IN ('daily','gbbq')")}
    for run in runs:
        report=json.loads((_run_folder(root,run['output'])/'source-report.json').read_text(encoding='utf-8'))
        blocking_errors=[
            item for item in (report.get('failures') or []) + (report.get('not_ready') or [])
            if not isinstance(item, dict) or item.get('source') not in ('financial', 'financial_index')
        ]
        if report.get('database_check')!='ok' or blocking_errors:continue
        packages=report.get('packages',[])
        expected={(p['source'],p['key']):(p['sha256'], p.get('reader_version')) for p in packages if p['source'] in ('daily','gbbq')}
        if ('daily',day.replace('-','')) not in expected:continue
        if all(
            actual.get(k) is not None
            and actual[k][0]==exp_sha
            and exp_rv is not None
            and actual[k][1]==exp_rv
            for k,(exp_sha,exp_rv) in expected.items()
        ):return report
    raise ValueError('No accepted official run matching staged package hashes for '+day)


def accepted_windows(root, day):
    with closing(readonly(root/'data/tdx_observation/observation.sqlite')) as ledger:
        runs=ledger.execute("SELECT output FROM runs WHERE channel='desktop' AND status='passed' AND baseline=0 AND target_date=? ORDER BY finished_at DESC",(day,)).fetchall()
    for run in runs:
        folder=_run_folder(root,run['output'])
        state=json.loads((folder/'run.json').read_text(encoding='utf-8'))
        report=json.loads((folder/'validation-report.json').read_text(encoding='utf-8'))
        if not state.get('passed') or not state.get('settings_restored') or not report.get('passed') or report.get('as_of')!=day:continue
        receipt=report.get('acceptance_reference')
        if receipt:
            evidence=folder/'source/independent-postclose.json'
            if receipt.get('mode')!='independent_postclose' or state.get('acceptance_reference')!=receipt or hashlib.sha256(evidence.read_bytes()).hexdigest()!=receipt.get('evidence_sha256'):continue
        with closing(readonly(folder/'validation/market.db')) as source:
            row=source.execute("SELECT sha256 FROM imports WHERE source='daily' AND source_key=?",(day.replace('-',''),)).fetchone()
            if row and row[0]==report.get('source_sha256'):return folder/'validation/market.db',report
    raise ValueError('No accepted Windows backup for '+day)


def _copy_records(target, source, packages):
    for package in packages:
        key=(package['source'],package['key'])
        row=source.execute('SELECT * FROM imports WHERE source=? AND source_key=?',key).fetchone()
        if row is None or row['sha256']!=package['sha256']:raise ValueError('Package changed during publication')
        if package.get('reader_version') is None or row['reader_version']!=package['reader_version']:
            raise ValueError('Package reader_version missing or changed during publication')
        old=target.execute('SELECT sha256,reader_version FROM imports WHERE source=? AND source_key=?',key).fetchone()
        if old and tuple(old)==(row['sha256'],row['reader_version']):continue
        target.execute('DELETE FROM records WHERE source=? AND source_key=?',key)
        target.executemany('INSERT INTO records VALUES(?,?,?,?,?,?)',source.execute('SELECT * FROM records WHERE source=? AND source_key=?',key))
        target.execute('INSERT OR REPLACE INTO imports VALUES(?,?,?,?,?,?,?)',tuple(row))


def _financial_receipt(root, source, *, check_gbbq: bool = True):
    receipt=json.loads((root/'data/tdx_local/reports/current-financial.json').read_text(encoding='utf-8'))
    if receipt.get('schema_version')!=1 or receipt.get('database_check')!='ok' or not receipt.get('packages'):
        raise ValueError('Incomplete financial receipt')
    for p in receipt['packages']:
        row=source.execute('SELECT sha256,reader_version FROM imports WHERE source=? AND source_key=?',('financial',p['key'])).fetchone()
        if not row or row[0]!=p['sha256']:raise ValueError('Financial receipt differs from staged data')
        if p.get('reader_version') is None or row[1]!=p['reader_version']:
            raise ValueError('Financial receipt reader_version missing or differs from staged data')
    if check_gbbq:
        row=source.execute("SELECT sha256,reader_version FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()
        if not row or row[0]!=receipt.get('gbbq_sha256'):raise ValueError('Financial corporate-action receipt mismatch')
        if receipt.get('gbbq_reader_version') is None or row[1]!=receipt['gbbq_reader_version']:
            raise ValueError('Financial corporate-action reader_version missing or mismatch')
    return receipt


def _check_runtime_cleanup_gate(root: Path) -> None:
    """Shared staging gate across automatic, manual, and CLI publish: refuse publishing while a prior runtime PGID is unreaped."""
    blocker = Path(root) / 'data/data_center/runtime-cleanup-blocked.json'
    if not blocker.is_file():
        return
    try:
        binfo = json.loads(blocker.read_text(encoding='utf-8'))
        bpgid = int(binfo.get('pgid') or 0)
    except Exception:
        raise RuntimeError('前序 tdx_runtime 清理阻断记录损坏，拒绝读取 staging 发布')
    if bpgid > 1:
        if sys.platform == 'win32':
            from operations.data_center_compute import _win_pid_is_alive
            if _win_pid_is_alive(bpgid):
                raise RuntimeError(f'前序 tdx_runtime 进程（pid={bpgid}）尚未退出，拒绝读取 staging 发布')
            blocker.unlink(missing_ok=True)
            return
        try:
            os.killpg(bpgid, 0)
            raise RuntimeError(f'前序 tdx_runtime 进程组（pgid={bpgid}）尚未退出，拒绝读取 staging 发布')
        except ProcessLookupError:
            blocker.unlink(missing_ok=True)
            return
    blocker.unlink(missing_ok=True)


def publish(root, day, *, channel='official', include_history=False, financial_only=False, bootstrap_archives=False, runtime_version=None, allow_create=False):
    root=Path(root).resolve();database=root/'data/market.db'
    _check_runtime_cleanup_gate(root)
    if not database.is_file():
        if not allow_create:
            raise ValueError('Canonical market.db must already exist')
        database.parent.mkdir(parents=True, exist_ok=True)
    if channel not in ('official','desktop'):raise ValueError('Unsupported channel')
    if financial_only and channel!='official':raise ValueError('Financial-only publication requires official source')
    source_path=root/'data/tdx_local/validation/market.db'
    windows_report=None
    if channel=='desktop':source_path,windows_report=accepted_windows(root,day)
    source=readonly(source_path)
    target=None
    try:
        source.execute('BEGIN')
        report=windows_report or (None if financial_only else accepted_official(root,source,day))
        receipt=None
        if channel=='official':
            try:receipt=_financial_receipt(root,source,check_gbbq=(not financial_only))
            except (OSError,ValueError,KeyError):
                if financial_only:raise
                # A financial refresh failure must not block accepted daily prices.
                receipt=None
        if financial_only and receipt['as_of']!=day:raise ValueError('Financial receipt date mismatch')
        packages=receipt['packages'] if financial_only else [p for p in report.get('packages',[]) if p['source']!='financial']
        if channel=='official' and receipt and not financial_only:
            packages=list({(p['source'],p['key']):p for p in packages+receipt['packages']}.values())
            actions=source.execute("SELECT * FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()
            if actions and ('gbbq','current') not in {(p['source'],p['key']) for p in packages}:
                if receipt.get('gbbq_reader_version') is None:
                    raise ValueError('Financial receipt missing gbbq_reader_version')
                packages.append(dict(source='gbbq',key='current',sha256=actions['sha256'],reader_version=receipt['gbbq_reader_version']))
            packages=list({(p['source'],p['key']):p for p in packages}.values())
        if bootstrap_archives:
            # Preserve already-used historical official bars. Revalidate the archived
            # bytes and parsed rows instead of trusting an arbitrary staging DB.
            try:
                from scripts.etl.tdx_sync.formats import parse_daily
            except ModuleNotFoundError:
                from tdx_sync.formats import parse_daily
            with closing(readonly(root/'data/tdx_local/catalog.sqlite')) as catalog:
                for imported in source.execute("SELECT * FROM imports WHERE source='daily' AND source_key<=?",(day.replace('-',''),)):
                    item=catalog.execute("SELECT local_path FROM downloads WHERE source='daily' AND source_key=? AND sha256=?",(imported['source_key'],imported['sha256'])).fetchone()
                    if not item:raise ValueError('Archived official provenance missing')
                    path=(root/'data/tdx_local'/item['local_path']).resolve()
                    if not path.is_relative_to((root/'data/tdx_local').resolve()):raise ValueError('Archive path escaped staging directory')
                    if hashlib.sha256(path.read_bytes()).hexdigest()!=imported['sha256']:raise ValueError('Historical archive hash mismatch')
                    parsed,_=parse_daily(path,imported['source_key'])
                    date=imported['source_key'];date=date[:4]+'-'+date[4:6]+'-'+date[6:]
                    actual={r['ts_code']:tuple(r) for r in source.execute('SELECT ts_code,trade_date,open,high,low,close,volume,amount FROM daily_price WHERE trade_date=?',(date,))}
                    expected={r['ts_code']:tuple(r[k] for k in ('ts_code','trade_date','open','high','low','close','volume','amount')) for r in parsed if r['status']=='traded'}
                    if actual!=expected:raise ValueError('Staged historical rows differ from original archive')
                    packages.append(dict(source='daily',key=imported['source_key'],sha256=imported['sha256'],reader_version=imported['reader_version']))
            packages=list({(p['source'],p['key']):p for p in packages}.values())
        corporate_receipt=None
        if channel=='official' and not financial_only:
            # 仅在真正抓取并验收了 GBBQ 的日线发布中推进公司行为水位；
            # financial_only 刷新不抓取 GBBQ，绝不用财务刷新时间签发/推进 GBBQ 水位。
            daily_gbbq=next((p for p in (report.get('packages',[]) if isinstance(report,dict) else []) if p.get('source')=='gbbq'),None)
            if daily_gbbq:
                if daily_gbbq.get('reader_version') is None:
                    raise ValueError('Accepted GBBQ report missing reader_version')
                gbbq_rv=str(daily_gbbq['reader_version'])
                corporate_receipt=dict(
                    as_of=day,
                    checked_at=str(report.get('finished_at') or ''),
                    sha256=daily_gbbq['sha256'],
                    reader_version=gbbq_rv,
                    runtime_version=str(report.get('runtime_version') or 'unknown'),
                    source='official',
                )
        elif channel=='official' and financial_only:
            # financial_only 仅发布财务包，不触碰 gbbq/current 与 corporate_actions 水位
            packages=[p for p in packages if p.get('source')!='gbbq']
        # 严格仅以实际选中的验收证据中记载的运行版本为准；旧记录缺少版本时统一标为 unknown
        effective_runtime_version='unknown'
        if isinstance(report,dict) and report.get('runtime_version'):
            effective_runtime_version=str(report['runtime_version'])
        elif isinstance(windows_report,dict) and windows_report.get('runtime_version'):
            effective_runtime_version=str(windows_report['runtime_version'])
        elif financial_only and isinstance(receipt,dict) and receipt.get('runtime_version'):
            effective_runtime_version=str(receipt['runtime_version'])
        signature=hashlib.sha256(json.dumps(dict(packages=packages,receipt=receipt,windows=windows_report,corporate_receipt=corporate_receipt),sort_keys=True).encode()).hexdigest()
        with publication_lock(database):
            # uri=True 是必需的：include_history 分支用 file:...?mode=ro URI ATTACH 历史库，
            # 连接未启用 URI 处理时部分 SQLite 版本会报 unable to open database。
            target=sqlite3.connect(Path(database).resolve().as_uri(),uri=True,timeout=120)
            target.execute('PRAGMA journal_mode=WAL');initialize(target)
            previous=target.execute('SELECT receipt FROM market_publications WHERE source=? AND as_of=?',(channel+('_financial' if financial_only else ''),day)).fetchone()
            if previous and json.loads(previous[0]).get('signature')==signature and not include_history and not bootstrap_archives:
                return dict(json.loads(previous[0]),unchanged=True)
            if include_history:
                history=root/'data/tdx_local/history/history.sqlite'
                target.execute('ATTACH DATABASE ? AS history_input',(history.resolve().as_uri()+'?mode=ro',))
            target.execute('BEGIN IMMEDIATE')
            if include_history:
                # An explicit basis separates legacy adjusted rows from raw TDX history.
                target.execute("INSERT INTO market_raw_daily SELECT ts_code,trade_date,open,high,low,close,volume,amount,'windows_history',10 FROM history_input.history_price WHERE 1 ON CONFLICT(ts_code,trade_date) DO NOTHING")
            if channel=='official':
                existing_ca_row=target.execute("SELECT value FROM market_metadata WHERE key='corporate_actions_as_of'").fetchone()
                existing_ca_as_of=str(existing_ca_row[0]).strip() if (existing_ca_row and existing_ca_row[0]) else ''
                existing_ca_rec_row=target.execute("SELECT value FROM market_metadata WHERE key='corporate_actions_receipt'").fetchone()
                existing_ca_sha=''
                existing_ca_rv=''
                existing_ca_checked_at=''
                if existing_ca_rec_row and existing_ca_rec_row[0]:
                    try:
                        parsed_ca=json.loads(existing_ca_rec_row[0])
                        existing_ca_sha=str(parsed_ca.get('sha256') or '')
                        existing_ca_rv=str(parsed_ca.get('reader_version') or '')
                        existing_ca_checked_at=str(parsed_ca.get('checked_at') or '')
                    except Exception:
                        existing_ca_sha=''
                        existing_ca_rv=''
                        existing_ca_checked_at=''
                gbbq_pkg=next((p for p in packages if p.get('source')=='gbbq'),None)
                ca_day=str((corporate_receipt or {}).get('as_of') or day)
                new_ca_checked_at=str((corporate_receipt or {}).get('checked_at') or '')
                new_ca_rv=str((corporate_receipt or {}).get('reader_version') or '')
                # 无论是日线还是财务发布，均统一按所选 gbbq 候选自身的 (as_of, checked_at) 单调推进：
                same_day_time_newer=bool(
                    ca_day == existing_ca_as_of
                    and new_ca_checked_at
                    and (not existing_ca_checked_at or new_ca_checked_at > existing_ca_checked_at)
                )
                same_day_no_time_bootstrap=bool(
                    ca_day == existing_ca_as_of
                    and not existing_ca_checked_at
                    and not new_ca_checked_at
                    and gbbq_pkg is not None
                    and (gbbq_pkg.get('sha256') != existing_ca_sha or new_ca_rv != existing_ca_rv)
                )
                ca_should_update=bool(
                    gbbq_pkg and (
                        (not existing_ca_as_of)
                        or (ca_day > existing_ca_as_of)
                        or same_day_time_newer
                        or same_day_no_time_bootstrap
                    )
                )
                copy_packages=packages if ca_should_update else [p for p in packages if p.get('source')!='gbbq']
                _copy_records(target,source,copy_packages)
                if ca_should_update and corporate_receipt is not None:
                    # 严格保留所选 gbbq 候选自身绑定的 as_of 与 runtime_version，绝不用外层发布参数覆写
                    target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('corporate_actions_as_of',ca_day))
                    target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('corporate_actions_receipt',json.dumps(corporate_receipt)))
                elif financial_only and not existing_ca_rec_row:
                    # 兼容旧正式库：已有正式 gbbq/current 但尚未写入独立 corporate_actions_receipt 时，
                    # 在覆盖 financial_receipt 前先从旧正式库可验证元数据锚定 corporate_actions_receipt，
                    # 防止 financial_only 刷新后 current_pb._verify() 回退到新财务回执的 gbbq_sha256 导致拒收。
                    target_gbbq=target.execute("SELECT sha256,reader_version FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()
                    if target_gbbq and target_gbbq[0]:
                        prior_fin_row=target.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()
                        prior_pub=target.execute("SELECT as_of,published_at FROM market_publications WHERE source='official' ORDER BY as_of DESC LIMIT 1").fetchone()
                        prior_fin_ok=False
                        prior_as_of=str(prior_pub[0]) if (prior_pub and prior_pub[0]) else ''
                        prior_checked=str(prior_pub[1]) if (prior_pub and prior_pub[1]) else ''
                        if prior_fin_row and prior_fin_row[0]:
                            try:
                                pf=json.loads(prior_fin_row[0])
                                if isinstance(pf,dict) and pf.get('gbbq_sha256')==target_gbbq[0]:
                                    prior_fin_ok=True
                                    prior_as_of=prior_as_of or str(pf.get('as_of') or '')
                                    prior_checked=prior_checked or str(pf.get('checked_at') or '')
                            except Exception:
                                pass
                        if prior_fin_ok or prior_pub is not None:
                            legacy_ca=dict(
                                as_of=prior_as_of or existing_ca_as_of or '',
                                checked_at=prior_checked,
                                sha256=str(target_gbbq[0]),
                                reader_version=str(target_gbbq[1]) if target_gbbq[1] is not None else '',
                                runtime_version='unknown',
                                source='official_legacy_backfill',
                            )
                            target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('corporate_actions_receipt',json.dumps(legacy_ca)))
                            if legacy_ca['as_of'] and not existing_ca_as_of:
                                target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('corporate_actions_as_of',legacy_ca['as_of']))
            if not financial_only:
                days=[p['key'] for p in packages if p['source']=='daily'] if channel=='official' else [day.replace('-','')]
                count=0;priority=100 if channel=='official' else 80
                label='official' if channel=='official' else 'windows_backup'
                for key in days:
                    date=key[:4]+'-'+key[4:6]+'-'+key[6:8]
                    rows=source.execute('SELECT ts_code,trade_date,open,high,low,close,volume,amount FROM daily_price WHERE trade_date=?',(date,)).fetchall()
                    if not rows:raise ValueError('Accepted package has no traded rows: '+date)
                    # Revisions replace this source's day, but never delete another market/source.
                    target.execute('DELETE FROM market_raw_daily WHERE trade_date=? AND source=?',(date,label))
                    target.executemany('''INSERT INTO market_raw_daily VALUES(?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(ts_code,trade_date) DO UPDATE SET
                      open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,
                      volume=excluded.volume,amount=excluded.amount,source=excluded.source,priority=excluded.priority
                      WHERE excluded.priority>=market_raw_daily.priority''',[tuple(r)+(label,priority) for r in rows])
                    count+=len(rows)
            else:count=0
            if receipt:
                target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('financial_receipt',json.dumps(receipt)))
            result=dict(channel=channel,as_of=day,rows=count,published_at=now(),database='data/market.db',financial_only=financial_only,signature=signature)
            if effective_runtime_version:
                result['runtime_version']=str(effective_runtime_version)
            target.execute('INSERT OR REPLACE INTO market_publications(source,as_of,published_at,receipt) VALUES(?,?,?,?)',(channel+('_financial' if financial_only else ''),day,result['published_at'],json.dumps(result)))
            target.execute('INSERT OR REPLACE INTO market_metadata VALUES(?,?)',('schema_version','1'))
            target.commit()
            return result
    except Exception:
        if target:target.rollback()
        raise
    finally:
        if target:target.close()
        source.close()


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[2])
    parser.add_argument('--date',required=True)
    parser.add_argument('--channel',choices=['official','desktop'],default='official')
    parser.add_argument('--include-history',action='store_true')
    parser.add_argument('--financial-only',action='store_true')
    parser.add_argument('--bootstrap-archives',action='store_true')
    args=parser.parse_args()
    print(json.dumps(publish(args.root,args.date,channel=args.channel,include_history=args.include_history,financial_only=args.financial_only,bootstrap_archives=args.bootstrap_archives)))
