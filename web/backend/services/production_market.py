"""Production read-only TDX prices, official first, accepted Windows backup only."""
from contextlib import contextmanager
from datetime import timedelta, time
from functools import lru_cache
import csv
import json
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
from typing import Dict, Optional

from fastapi import HTTPException
from scripts.etl.tdx_sync.repository import LocalRepository,validate_stock
from scripts.etl.tdx_sync.adjust_prices import UnsupportedCorporateAction
from web.backend.config import PROJECT_ROOT
from web.backend.database import (
    open_and_bind_readonly_sqlite,
    unbind_market_db_token,
)
from web.backend.time_utils import sh_now
from web.backend.services.local_market import LocalMarketAdapter

ROOT=Path(PROJECT_ROOT)


def policy():
    path=ROOT/'config/tdx_production.json'
    if not path.exists():return dict(enabled=False)
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
        if value['schema_version']!=1 or not isinstance(value['enabled'],bool):raise ValueError('Invalid policy')
        if value.get('primary')!='official' or value.get('backup')!='validated_windows' or value.get('valuation_source')!='legacy':
            raise ValueError('Unsupported production source policy')
        if value.get('chart_price_basis')!='qfq_affine':raise ValueError('Unaccepted chart price basis')
        return value
    except (ValueError,KeyError,OSError) as exc:
        raise HTTPException(503,'Local market source configuration unavailable') from exc


def enabled():return policy()['enabled']


def ordinary(stock):
    try:validate_stock(stock);return True
    except (ValueError,TypeError,AttributeError):return False


def data_path(name):
    path=(ROOT/name).resolve()
    if not path.is_relative_to((ROOT/'data').resolve()) or path.name in ('market.db','user_data.db') and path.parent==(ROOT/'data').resolve():
        raise ValueError('Expected a dedicated local dataset')
    return path


def as_of_day(config=None,now=None):
    config=config or policy();now=now or sh_now()
    calendar=json.loads((ROOT/config['calendar']).read_text(encoding='utf-8'))['years']
    day=now.date() if now.time()>=time(16,30) else now.date()-timedelta(days=1)
    for _ in range(40):
        spec=calendar.get(str(day.year))
        if spec is None:raise ValueError('Unverified market calendar year')
        if day.weekday()<5 and not any(a<=day.isoformat()<=b for a,b in spec['closed_ranges']):return day.isoformat()
        day-=timedelta(days=1)
    raise ValueError('No completed market session')


@contextmanager
def connect_readonly(path):
    resolved_path = os.path.realpath(path)
    conn = open_and_bind_readonly_sqlite(resolved_path, timeout=10, connect_fn=sqlite3.connect)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        yield conn
    finally:
        unbind_market_db_token(conn)
        conn.close()


def run_folder(config,output):
    root=data_path(config['observation_root'])/'runs'
    folder=Path(output)
    try:
        relative=folder.relative_to(root)
    except ValueError:
        host=Path(config.get('host_project_root',str(ROOT)))/config['observation_root']/'runs'
        relative=folder.relative_to(host)
    if len(relative.parts)!=1:raise ValueError('Invalid run directory')
    resolved=(root/relative).resolve()
    if not resolved.is_relative_to(root.resolve()):raise ValueError('Run directory escaped dataset root')
    return resolved


def accepted_backup(config,day):
    root=data_path(config['observation_root']);ledger=root/'observation.sqlite'
    if not ledger.is_file():return None
    with connect_readonly(ledger) as conn:
        rows=conn.execute("SELECT output,target_date FROM runs WHERE channel='desktop' AND status='passed' AND baseline=0 AND target_date<=? ORDER BY target_date DESC,finished_at DESC LIMIT 10",(day,)).fetchall()
    for row in rows:
        try:
            folder=run_folder(config,row['output'])
            run=json.loads((folder/'run.json').read_text(encoding='utf-8'));report=json.loads((folder/'validation-report.json').read_text(encoding='utf-8'))
            if not run.get('passed') or not run.get('settings_restored') or not report.get('passed') or report['as_of']!=row['target_date']:continue
            receipt=report.get('acceptance_reference')
            if receipt:
                evidence=folder/'source/independent-postclose.json'
                if (receipt.get('mode')!='independent_postclose' or run.get('acceptance_reference')!=receipt
                        or hashlib.sha256(evidence.read_bytes()).hexdigest()!=receipt.get('evidence_sha256')):continue
            db=folder/'validation/market.db'
            with connect_readonly(db) as check:
                imported=check.execute("SELECT sha256 FROM imports WHERE source='daily' AND source_key=?",(row['target_date'].replace('-',''),)).fetchone()
                if not imported or imported['sha256']!=report['source_sha256']:continue
            return db
        except (OSError,ValueError,KeyError,sqlite3.Error):continue
    return None


def accepted_official(config,day,conn):
    root=data_path(config['observation_root'])
    with connect_readonly(root/'observation.sqlite') as ledger:
        runs=ledger.execute("SELECT output FROM runs WHERE channel='official' AND status='passed' AND baseline=0 AND target_date=? ORDER BY finished_at DESC LIMIT 10",(day,)).fetchall()
    actual={tuple(row[:2]):row[2] for row in conn.execute("SELECT source,source_key,sha256 FROM imports WHERE source IN ('daily','gbbq')")}
    for run in runs:
        try:
            folder=run_folder(config,run['output'])
            report=json.loads((folder/'source-report.json').read_text(encoding='utf-8'))
            if report.get('database_check')!='ok' or report.get('failures') or report.get('not_ready'):continue
            expected={(p['source'],p['key']):p['sha256'] for p in report['packages']}
            key=('daily',day.replace('-',''))
            if key not in expected or actual.get(key)!=expected[key]:continue
            action_key=('gbbq','current')
            return True,action_key in expected and actual.get(action_key)==expected[action_key]
        except (OSError,ValueError,KeyError,TypeError):continue
    return False,False


@contextmanager
def repository():
    try:
        config=policy();day=as_of_day(config)
        if config.get('canonical_database'):
            # Source selection belongs to ingestion. Business reads one accepted DB.
            database=ROOT/'data/market.db'
            with LocalRepository(database,canonical=True) as repo:
                repo.official.execute('BEGIN')
                row=repo.official.execute("SELECT source FROM market_publications WHERE as_of=? AND source IN ('official','desktop') ORDER BY CASE source WHEN 'official' THEN 0 ELSE 1 END LIMIT 1",(day,)).fetchone()
                if row is None:raise ValueError('Latest completed session has not been published')
                actions=repo.official.execute("SELECT value FROM market_metadata WHERE key='corporate_actions_as_of'").fetchone()
                yield repo,day,bool(actions and actions[0]>=day)
            return
        official=data_path(config['official_database']);history=data_path(config['history_database'])
        try:backup=accepted_backup(config,day)
        except (OSError,ValueError,sqlite3.Error):backup=None
        official_ok=False;actions_ok=False
        try:
            with connect_readonly(official) as check:
                check.execute('SELECT trade_date FROM daily_price LIMIT 1').fetchone()
                official_ok,actions_ok=accepted_official(config,day,check)
        except (sqlite3.Error,OSError,ValueError):pass
        if not official_ok and backup is None:raise ValueError('Official and accepted backup datasets unavailable')
        with LocalRepository(official if official_ok else backup,history if history.is_file() else None,
                             backup if official_ok else None,primary_source='official' if official_ok else 'windows_backup') as repo:
            for conn in (repo.official,repo.history,repo.backup):
                if conn:conn.execute('BEGIN')
            dates=[conn.execute('SELECT MAX(trade_date) FROM daily_price WHERE trade_date<=?',(day,)).fetchone()[0]
                   for conn in (repo.official,repo.backup) if conn]
            if day not in dates:raise ValueError('No validated dataset for the latest completed session')
            # Recheck on the actual read transaction, excluding an in-progress revision.
            if official_ok:
                verified,actions_ok=accepted_official(config,day,repo.official)
                if not verified:raise ValueError('Official dataset revision has not completed acceptance')
            yield repo,day,official_ok and actions_ok
    except HTTPException:raise
    except (ValueError,OSError,KeyError,sqlite3.Error) as exc:
        raise HTTPException(503,'Local market data unavailable or stale; no silent legacy fallback') from exc


def kline(stock,days):
    with repository() as (repo,day,official_ok):
        if not official_ok:raise HTTPException(503,'Corporate actions unavailable; adjusted chart cannot use a raw-price backup')
        try:result=LocalMarketAdapter(repo).kline(stock,day,days,price_basis='qfq_affine')
        except UnsupportedCorporateAction as exc:raise HTTPException(409,'Historical corporate action has not passed adjustment acceptance') from exc
        result['metadata'].update(production_accepted=True,source='tdx_local',primary='official',backup='validated_windows')
        return result


def raw_prices(stocks):
    selected=list(dict.fromkeys(s for s in stocks if ordinary(s)))
    if not selected:return {}
    with repository() as (repo,day,_):
        result={}
        for stock in selected:
            row=repo.latest(stock,day)
            if row is None:raise HTTPException(503,'Local raw close missing for '+stock)
            result[stock]=dict(price=row['close'],price_date=row['trade_date'],source=row['source'],price_basis='raw_close')
        return result


def cache_token():
    config=policy();paths=[ROOT/'config/tdx_production.json']
    if not config['enabled']:
        return ('legacy',paths[0].stat().st_mtime_ns if paths[0].exists() else 0)
    if config.get('canonical_database'):
        paths.append(ROOT/'data/market.db')
        return (as_of_day(config),)+tuple((str(p),p.stat().st_mtime_ns,p.stat().st_size) for base in paths for p in (base,Path(str(base)+'-wal')) if p.exists())
    paths.extend(data_path(config[key]) for key in ('official_database','history_database'))
    paths.append(data_path(config['observation_root'])/'observation.sqlite')
    return (as_of_day(config),)+tuple((str(p),p.stat().st_mtime_ns,p.stat().st_size) for base in paths for p in (base,Path(str(base)+'-wal')) if p.exists())


def reference_cache_token():
    """Invalidate historical lows on accepted price/action changes, not valuation writes."""
    config=policy()
    if not config.get('canonical_database'):
        return cache_token()
    database=ROOT/'data/market.db'
    try:
        with connect_readonly(database) as conn:
            conn.execute('BEGIN')
            publications=tuple(tuple(row) for row in conn.execute(
                "SELECT source,as_of,published_at,receipt FROM market_publications WHERE source IN ('official','desktop') ORDER BY source,as_of"))
            actions=tuple(tuple(row) for row in conn.execute(
                "SELECT key,value FROM market_metadata WHERE key IN ('corporate_actions_as_of','corporate_actions_receipt') ORDER BY key"))
    except (sqlite3.Error,OSError) as exc:
        raise HTTPException(503,'Historical reference data unavailable') from exc
    stat=database.stat()
    revision=hashlib.sha256(json.dumps((publications,actions),separators=(',',':')).encode()).hexdigest()
    return (as_of_day(config),stat.st_dev,stat.st_ino,revision,
            (ROOT/'config/tdx_production.json').stat().st_mtime_ns)


_REF_CACHE_LOCK = threading.Lock()
_REF_COMPUTE_LOCK = threading.Lock()
_REF_CACHE_KEY = None
_REF_CACHE_DATA: dict = {}


def _token_digest(token) -> str:
    return hashlib.sha256(json.dumps(token, default=str, separators=(',', ':')).encode()).hexdigest()


def _load_ref_cache_db(day: str, token_hash: str, codes: list[str], *, read_only: bool = False) -> dict:
    """从 reference_data.db 批量读取已持久化的参考价缓存（跨重启毫秒级命中）。"""
    if not codes:
        return {}
    hits = {}
    try:
        if read_only:
            from web.backend.config import REFERENCE_DB_PATH
            ref_path = Path(REFERENCE_DB_PATH)
            if not ref_path.is_file():
                return {}
            ctx = connect_readonly(ref_path)
        else:
            from web.backend.database import get_reference_db
            ctx = get_reference_db()
        with ctx as conn:
            for i in range(0, len(codes), 500):
                chunk = codes[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT ts_code, payload_json FROM reference_price_cache "
                    f"WHERE as_of_day = ? AND cache_token = ? AND ts_code IN ({placeholders})",
                    [day, token_hash, *chunk],
                ).fetchall()
                for row in rows:
                    ts_code, payload_json = row[0], row[1]
                    try:
                        hits[ts_code] = json.loads(payload_json)
                    except (TypeError, ValueError):
                        pass
    except Exception:
        return {}
    return hits


def _save_ref_cache_db(day: str, token_hash: str, items: dict) -> None:
    """将新计算的参考价批量持久化到 reference_data.db，避免重启或并发重复计算。"""
    if not items:
        return
    try:
        from web.backend.database import get_reference_db
        from web.backend.time_utils import sh_timestamp_str
        now_str = sh_timestamp_str()
        rows = [
            (code, day, token_hash, json.dumps(payload, ensure_ascii=False, separators=(',', ':')), now_str)
            for code, payload in items.items()
        ]
        with get_reference_db() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO reference_price_cache "
                "(ts_code, as_of_day, cache_token, payload_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
    except Exception:
        pass


def _unlisted_codes_as_of(day: str, *, include_empty_list_date: bool = False) -> set[str]:
    """根据行业基表 list_date 识别决策日尚未上市的新股。

    默认仅返回明确晚于目标交易日（list_date > day）的标的用于前置过滤；
    list_date 为空时不可在未查本地行情前直接剔除，仅在本地确认无行情时作为无历史未上市标签（include_empty_list_date=True）。
    """
    base_csv = ROOT / "stock_industry_base.csv"
    if not base_csv.is_file():
        return set()
    day_compact = str(day or "").replace("-", "")[:8]
    unlisted: set[str] = set()
    try:
        with base_csv.open("r", encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                code = str(row.get("ts_code") or "").strip().upper()
                if not code:
                    continue
                ld = str(row.get("list_date") or "").strip().replace("-", "")
                if (include_empty_list_date and not ld) or (day_compact and ld.isdigit() and ld > day_compact):
                    unlisted.add(code)
    except OSError:
        return set()
    return unlisted


def _compute_reference_with_adapter(repo, adapter, stock, day, official_ok):
    from decimal import Decimal, localcontext
    row=repo.latest(stock,day)
    if row is None:raise HTTPException(503,'Local raw close missing for '+stock)
    warning=None
    try:
        if not official_ok:raise ValueError('corporate_actions_unavailable')
        result=adapter.reference_metrics(stock,day)
        data=result['data']
        if data.get('reference_errors'):warning='adjusted_reference_unavailable'
    except (UnsupportedCorporateAction,ValueError):
        warning='adjusted_reference_unavailable'
        data=dict(latest=row['close'],trade_date=row['trade_date'],pct_chg=None,low_252d=None,low_756d=None,low_all=None)
    result=dict(data,price_source=row['source'],price_basis='raw_close',reference_basis='qfq_affine',source_warning=warning)
    for low,suffix in (('low_252d','1y'),('low_756d','3y'),('low_all','all')):
        value=result.get(low)
        if value is not None and value>0:
            with localcontext() as ctx:
                ctx.prec=28
                exact_dec=(Decimal(str(row['close']))-Decimal(str(value)))*Decimal('100')/Decimal(str(value))
            exact_rise=float(exact_dec)
            result['rise_from_'+suffix+'_low_pct_exact']=exact_rise
            result['rise_from_'+suffix+'_low_pct']=round(exact_rise,2)
        else:
            result['rise_from_'+suffix+'_low_pct_exact']=None
            result['rise_from_'+suffix+'_low_pct']=None
    return result


@lru_cache(maxsize=512)
def _reference(stock,day,token):
    with repository() as (repo,actual_day,official_ok):
        return _compute_reference_with_adapter(repo,LocalMarketAdapter(repo),stock,day,official_ok)


def reference_prices(
    stocks,
    *,
    read_only: bool = False,
    isolate_missing: bool = False,
    excluded_out: Optional[Dict[str, str]] = None,
):
    global _REF_CACHE_KEY, _REF_CACHE_DATA
    config=policy();day=as_of_day(config);token=reference_cache_token()
    token_hash=_token_digest(token)
    bucket_key=(day,token_hash)
    unique_stocks=[s for s in dict.fromkeys(stocks) if ordinary(s)]
    if not unique_stocks:
        return {}

    # 决策日上市状态前置过滤：在 L1/L2 缓存与回源前剔除未上市标的，防止残留缓存或异常行情掩盖上市状态
    unlisted_set = _unlisted_codes_as_of(day) if isolate_missing else set()
    if unlisted_set:
        listed_stocks = []
        for s in unique_stocks:
            if s.upper() in unlisted_set:
                if excluded_out is not None:
                    excluded_out[s] = "unlisted_stock_no_trade_history"
            else:
                listed_stocks.append(s)
        unique_stocks = listed_stocks
        if not unique_stocks:
            return {}

    # L1：内存命中
    with _REF_CACHE_LOCK:
        if _REF_CACHE_KEY != bucket_key:
            _REF_CACHE_KEY = bucket_key
            _REF_CACHE_DATA = {}
        missing_l1 = [s for s in unique_stocks if s not in _REF_CACHE_DATA]

    # L2：SQLite 持久化缓存命中（跨重启/部署直接读库，毫秒级返回）
    if missing_l1:
        db_hits = _load_ref_cache_db(day, token_hash, missing_l1, read_only=read_only)
        if db_hits:
            if not read_only:
                with _REF_CACHE_LOCK:
                    if _REF_CACHE_KEY == bucket_key:
                        _REF_CACHE_DATA.update(db_hits)
            missing_l1 = [s for s in missing_l1 if s not in db_hits]
    else:
        db_hits = {}

    # L3：单飞回源计算（防并发重复算同一批股票），read_only=True 时不写回持久化缓存
    computed = {}
    if missing_l1:
        unlisted_no_bar_set = _unlisted_codes_as_of(day, include_empty_list_date=True) if isolate_missing else set()
        with _REF_COMPUTE_LOCK:
            with _REF_CACHE_LOCK:
                if _REF_CACHE_KEY != bucket_key:
                    _REF_CACHE_KEY = bucket_key
                    _REF_CACHE_DATA = {}
                still_missing = [s for s in missing_l1 if s not in _REF_CACHE_DATA]
            if still_missing:
                db_hits2 = _load_ref_cache_db(day, token_hash, still_missing, read_only=read_only)
                if db_hits2:
                    db_hits.update(db_hits2)
                    if not read_only:
                        with _REF_CACHE_LOCK:
                            if _REF_CACHE_KEY == bucket_key:
                                _REF_CACHE_DATA.update(db_hits2)
                    still_missing = [s for s in still_missing if s not in db_hits2]
            if still_missing:
                with repository() as (repo,actual_day,official_ok):
                    adapter = LocalMarketAdapter(repo)
                    for stock in still_missing:
                        if isolate_missing:
                            latest_bar = repo.latest(stock, day)
                            if latest_bar is None:
                                reason = (
                                    "unlisted_stock_no_trade_history"
                                    if stock.upper() in unlisted_no_bar_set
                                    else "missing_local_raw_close"
                                )
                                if excluded_out is not None:
                                    excluded_out[stock] = reason
                                continue
                        try:
                            computed[stock] = _compute_reference_with_adapter(repo,adapter,stock,day,official_ok)
                        except HTTPException as exc:
                            if isolate_missing and exc.status_code == 503:
                                reason = (
                                    "unlisted_stock_no_trade_history"
                                    if stock.upper() in unlisted_set
                                    else "missing_local_raw_close"
                                )
                                if excluded_out is not None:
                                    excluded_out[stock] = reason
                                continue
                            raise
                if not read_only and computed:
                    with _REF_CACHE_LOCK:
                        if _REF_CACHE_KEY == bucket_key:
                            _REF_CACHE_DATA.update(computed)
                    _save_ref_cache_db(day, token_hash, computed)

    out = {}
    with _REF_CACHE_LOCK:
        cached_snap = dict(_REF_CACHE_DATA) if _REF_CACHE_KEY == bucket_key else {}
    for s in unique_stocks:
        if s in cached_snap:
            out[s] = dict(cached_snap[s])
        elif s in db_hits:
            out[s] = dict(db_hits[s])
        elif s in computed:
            out[s] = dict(computed[s])
    return out


def warmup_reference_prices():
    """后台预热持仓、自选、优选池的参考价缓存，消除首开 17~32s 冷启动等待。"""
    if not enabled():
        return 0
    from web.backend.database import get_db
    codes = []
    try:
        with get_db() as conn:
            for sql in (
                "SELECT DISTINCT ts_code FROM holdings WHERE quantity > 0",
                "SELECT DISTINCT ts_code FROM watchlist_stocks WHERE removed_at IS NULL",
                "SELECT DISTINCT ts_code FROM stock_pool",
            ):
                try:
                    codes.extend(r[0] for r in conn.execute(sql).fetchall() if r[0])
                except sqlite3.Error:
                    pass
    except Exception:
        return 0
    unique = [c for c in dict.fromkeys(codes) if ordinary(c)]
    if not unique:
        return 0
    reference_prices(unique, isolate_missing=True)
    return len(unique)


def source_status():
    config=policy()
    from web.backend.services import current_pb
    current_pb_enabled=current_pb.enabled()
    if not config['enabled']:return dict(enabled=False,price_source='legacy',valuation_source='canonical_valuation' if config.get('canonical_valuation') else 'current_pb_legacy_pe' if current_pb_enabled else 'legacy',current_pb_enabled=current_pb_enabled)
    try:
        with repository() as (repo,day,official_ok):
            return dict(enabled=True,ready=True,as_of=day,price_source='tdx_local',primary='official',
                database='data/market.db' if config.get('canonical_database') else config['official_database'],
                current_pb_enabled=current_pb_enabled,
                backup='validated_windows',backup_ready=bool(repo.official.execute("SELECT 1 FROM market_publications WHERE source='desktop' AND as_of=?",(day,)).fetchone()) if config.get('canonical_database') else bool(repo.backup or repo.primary_source=='windows_backup'),
                chart_price_basis='qfq_affine',holdings_price_basis='realtime_with_close_fallback',valuation_source='canonical_valuation' if config.get('canonical_valuation') else 'current_pb_legacy_pe' if current_pb_enabled else 'legacy',
                scope='A-share daily charts and adjusted reference lows; holdings use realtime quotes with daily close fallback; legacy valuation/scoring ETL and non-A-share sources retained')
    except HTTPException:
        return dict(enabled=True,ready=False,price_source='tdx_local',primary='official',backup='validated_windows',valuation_source='canonical_valuation' if config.get('canonical_valuation') else 'current_pb_legacy_pe' if current_pb_enabled else 'legacy',current_pb_enabled=current_pb_enabled)
