"""Durable data-center requests and read-only diagnostics for the canonical DB."""
from datetime import datetime, timedelta
from web.backend import file_lock as fcntl
import json
from pathlib import Path
import sqlite3
import uuid
from zoneinfo import ZoneInfo

KINDS={'official','desktop','financial','backup','repair','recalculate','regrab','validation','bootstrap'}


def write_json(path,value):
    import sys as _sys, time as _time
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp-'+uuid.uuid4().hex)
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
    try:
        for attempt in range(6 if _sys.platform=='win32' else 1):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if _sys.platform!='win32' or attempt>=5:
                    raise
                _time.sleep(0.02*(attempt+1))
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def jobs(root):
    folder=Path(root)/'data/data_center/jobs'
    if not folder.exists():return []
    result=[]
    for path in sorted(folder.glob('*.json'),reverse=True)[:30]:
        try:result.append(json.loads(path.read_text(encoding='utf-8')))
        except (OSError,ValueError):continue
    return result


def enqueue(root,kind,options=None):
    if not isinstance(kind,str) or kind not in KINDS:raise ValueError('Unsupported data-center task')
    if kind=='bootstrap':
        mdb=Path(root)/'data/market.db'
        if mdb.is_file() and mdb.stat().st_size>0:
            raise ValueError('data/market.db 已存在，无需从零初始化；请直接使用「刷新盘后行情」')
    folder=Path(root)/'data/data_center/jobs';folder.mkdir(parents=True,exist_ok=True)
    with (folder/'queue.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        active=next((j for j in jobs(root) if j['status'] in ('queued','running')),None)
        if active:return active,False
        now_sh=datetime.now(ZoneInfo('Asia/Shanghai'))
        identity=now_sh.strftime('%Y%m%dT%H%M%S')+'-'+uuid.uuid4().hex[:12]
        value=dict(id=identity,kind=kind,status='queued',started_at=None,finished_at=None,
                   requested_at=now_sh.isoformat(),message='等待采集工作进程执行')
        if options is not None:value['options']=options
        write_json(folder/(identity+'.json'),value)
        return value,True


def _read_optional_json(path: Path):
    if not path.exists():
        return None
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value,dict) else None
    except (OSError, ValueError):
        return None


def financial_manifest_pending(manifest):
    return bool(manifest and (
        manifest.get('status')=='error'
        or (manifest.get('changed_periods') and not manifest.get('refreshed'))
    ))


def risk_data_status(root):
    root=Path(root)
    for rel in ('risk_basics.csv','config/risk_basics.csv'):
        if (root/rel).is_file():
            return {'missing':False,'source':rel,'count':None}
    user_db=root/'data/user_data.db'
    if user_db.is_file():
        conn=None
        try:
            conn=sqlite3.connect(user_db.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
            has_table=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_flags'").fetchone()
            if has_table:
                count=conn.execute('SELECT COUNT(*) FROM risk_flags').fetchone()[0]
                if count and count>0:
                    return {'missing':False,'source':'user_data.db:risk_flags','count':int(count)}
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:conn.close()
    return {'missing':True,'source':None,'count':0}


def status(root,expected_day):
    root=Path(root);database=root/'data/market.db'
    manifest=_read_optional_json(root/'data/data_center/financial-manifest.json')
    result=dict(database='data/market.db',database_path=str(database.resolve()),database_exists=database.is_file() and database.stat().st_size>0,expected_date=expected_day,ready=False,
                primary='official',backup='windows_backup',providers=[
                    dict(id='official',name='通达信官网',role='主通道'),
                    dict(id='desktop',name='Windows 通达信',role='验收后备用'),
                    dict(id='tushare',name='Tushare',role='保留备用'),
                    dict(id='akshare',name='AkShare / 腾讯 / 新浪 / 东方财富',role='保留备用')],
                publications=[],jobs=jobs(root),raw_coverage=None,financial=None)
    if database.exists():
        conn=sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
        conn.row_factory=sqlite3.Row
        try:
            conn.execute('BEGIN')
            result['publications']=[dict(r) for r in conn.execute('SELECT source,as_of,published_at FROM market_publications ORDER BY published_at DESC LIMIT 12')]
            hs_cond="(ts_code LIKE '%.SH' OR ts_code LIKE '%.SZ')"
            rows=conn.execute(f'SELECT source,COUNT(*) AS count FROM market_raw_daily WHERE trade_date=? AND {hs_cond} GROUP BY source',(expected_day,)).fetchall()
            total=sum(r['count'] for r in rows)
            result['ready']=any(p['as_of']==expected_day and p['source'] in ('official','desktop') for p in result['publications'])
            latest=conn.execute(f'SELECT MAX(trade_date) FROM market_raw_daily WHERE trade_date<=? AND {hs_cond}',(expected_day,)).fetchone()[0]

            ind_codes=set()
            user_db=root/'data/user_data.db'
            if user_db.is_file():
                uconn=None
                try:
                    uconn=sqlite3.connect(user_db.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)
                    if uconn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_industry'").fetchone():
                        ind_codes={r[0] for r in uconn.execute('SELECT ts_code FROM stock_industry') if r[0] and r[0].endswith(('.SH','.SZ'))}
                except sqlite3.Error:
                    pass
                finally:
                    if uconn is not None:uconn.close()

            # Coverage describes the requested session, even before it is published.
            # The last available date is reported separately, never counted as today.
            price_day=expected_day
            traded_codes={r[0] for r in conn.execute(f'SELECT ts_code FROM market_raw_daily WHERE trade_date=? AND {hs_cond}',(price_day,))} if price_day else set()
            daily_records={}
            if price_day:
                for ts_code,payload_text in conn.execute(f"SELECT ts_code,payload FROM records WHERE source='daily' AND source_key=? AND {hs_cond}",(price_day.replace('-',''),)):
                    try:daily_records[ts_code]=json.loads(payload_text) if payload_text else {}
                    except ValueError:daily_records[ts_code]={}
            suspended_codes={c for c,p in daily_records.items() if isinstance(p,dict) and p.get('status')=='no_trade'}-traded_codes
            active_codes=traded_codes|set(daily_records)
            universe_codes=ind_codes|active_codes
            if active_codes:
                unmatched_codes=universe_codes-active_codes
                missing_price_codes=active_codes-traded_codes-suspended_codes
            else:
                unmatched_codes=set()
                missing_price_codes=set(universe_codes)

            result['raw_coverage']=dict(
                date=expected_day,latest_date=latest,traded_count=total,
                universe_total=len(universe_codes),
                latest_traded_count=len(traded_codes),
                suspended_count=len(suspended_codes),
                unmatched_count=len(unmatched_codes),
                missing_count=len(missing_price_codes),
                sources=[dict(r) for r in rows],price_basis='raw',volume_unit='share',
            )
            receipt=conn.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()
            if receipt:
                financial=json.loads(receipt[0]);day=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat()
                counts=conn.execute(f"SELECT source_key,COUNT(*) AS count FROM records WHERE source='financial' AND effective_date<=? AND {hs_cond} GROUP BY source_key ORDER BY source_key DESC",(day,)).fetchall()
                coverage=None
                coverage_date=expected_day
                if counts and coverage_date and universe_codes:
                    latest_key=counts[0]['source_key']
                    has_latest={r[0] for r in conn.execute(f"SELECT ts_code FROM records WHERE source='financial' AND source_key=? AND effective_date<=? AND {hs_cond}",(latest_key,day))}
                    has_any={r[0] for r in conn.execute(f"SELECT DISTINCT ts_code FROM records WHERE source='financial' AND effective_date<=? AND {hs_cond}",(day,))}
                    covered_set=universe_codes&has_latest
                    remaining=universe_codes-covered_set
                    unmatched_unreported=sorted(remaining&unmatched_codes)
                    active_remaining=remaining-set(unmatched_unreported)
                    stale=sorted(active_remaining&has_any)
                    missing=sorted(active_remaining-has_any)
                    coverage=dict(
                        period=latest_key,as_of=coverage_date,
                        total=len(universe_codes),covered=len(covered_set),
                        missing=len(missing),stale=len(stale),unmatched=len(unmatched_unreported),
                        missing_samples=missing[:10],stale_samples=stale[:10],
                    )
                result['financial']=dict(checked_at=financial['checked_at'],as_of=financial['as_of'],fresh=financial['as_of']>=expected_day and not financial_manifest_pending(manifest),periods=[dict(r) for r in counts],
                    coverage=coverage,current_pb='采用通达信财务计算，其他来源仅供对照',pe='采用通达信 TTM 归母利润与已验收股本计算')
            valuation=None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_valuation'").fetchone():
                val_date=conn.execute(f'SELECT MAX(trade_date) FROM market_valuation WHERE trade_date<=? AND {hs_cond}',(expected_day,)).fetchone()[0]
                if val_date:
                    snapshot_codes={r[0] for r in conn.execute(f'SELECT ts_code FROM market_valuation WHERE trade_date=? AND {hs_cond}',(val_date,))}
                    vrow=conn.execute(f'''
                        SELECT
                            COUNT(*),
                            SUM(CASE WHEN pb IS NOT NULL THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pe_ttm IS NOT NULL THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pb_status = 'verified' THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pb IS NOT NULL AND pb_status = 'not_applicable' THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pe_status = 'not_applicable' THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pb_status IN ('no_trade', 'stale_financial', 'unmatched') THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pe_status = 'verified' THEN 1 ELSE 0 END),
                            SUM(CASE WHEN pe_ttm IS NOT NULL AND pe_status = 'not_applicable' THEN 1 ELSE 0 END)
                        FROM market_valuation WHERE trade_date=? AND {hs_cond}
                    ''',(val_date,)).fetchone()
                    agg_date=None
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_aggregate_current'").fetchone():
                        agg_date=conn.execute('SELECT MAX(trade_date) FROM market_aggregate_current').fetchone()[0]
                    valuation=dict(
                        latest_date=val_date,fresh=val_date==expected_day and bool(universe_codes) and universe_codes<=snapshot_codes,
                        total=len(universe_codes),snapshot_count=len(snapshot_codes&universe_codes),
                        pb_count=vrow[1] or 0,pe_count=vrow[2] or 0,
                        pb_positive_count=vrow[3] or 0,pb_negative_count=vrow[4] or 0,
                        pe_loss_count=vrow[5] or 0,uncomputed_count=vrow[6] or 0,
                        pe_positive_count=vrow[7] or 0,pe_negative_count=vrow[8] or 0,
                        market_pb_date=agg_date,
                    )
            result['valuation']=valuation
        except sqlite3.Error as exc:result['diagnostic_error']=str(exc)
        finally:conn.close()
    report=_read_optional_json(root/'data/tdx_observation/reports/latest.json')
    if report:
        metrics=report.get('metrics',{})
        result['channels']={k:dict(latest=v.get('latest'),validated_days=v.get('validated_days')) for k,v in metrics.items()}
        latest=metrics.get('desktop',{}).get('latest') or {}
        result['windows_ready']=latest.get('status')=='passed' and latest.get('target_date')==expected_day
    result['worker']=_read_optional_json(root/'data/data_center/worker.json')
    result['financial_manifest']=manifest
    result['last_backup']=_read_optional_json(root/'data/data_center/prepublication-backup.json')
    result['publisher']=_read_optional_json(root/'data/data_center/publication.json')
    result['valuation_auto']=_read_optional_json(root/'data/data_center/valuation-auto.json')
    result['market_pb_auto']=_read_optional_json(root/'data/data_center/market-pb-auto.json')
    result['legacy_price_basis']='daily_price：既有复权行情；market_raw_daily：已验收未复权行情，二者不得混用'
    risk_status=risk_data_status(root)
    result['risk_data_missing']=risk_status['missing']
    result['risk_data']=risk_status
    return result
