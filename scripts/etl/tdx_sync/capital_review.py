"""Current-day capital cross-checks. Agreement is a candidate, never a PIT history."""
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .formats import iso_date
from contextlib import closing
from pathlib import Path
import sqlite3
import json
from .archive import protect_database

CAPITAL_CATEGORIES={2,3,5,6,7,8,9,10}
CST=ZoneInfo('Asia/Shanghai')


def post_close_on_day(stamp, day):
    moment=datetime.fromisoformat(stamp)
    if moment.tzinfo is None:raise ValueError('Capital observation timestamp needs timezone')
    local=moment.astimezone(CST)
    return local.date().isoformat()==day and local.hour>=15


def at_or_after_close(stamp, day):
    """Official gbbq.zip is event-dated (filtered by event_date <= day), so any check at/after day 15:00 CST is valid."""
    moment=datetime.fromisoformat(stamp)
    if moment.tzinfo is None:raise ValueError('Capital observation timestamp needs timezone')
    local=moment.astimezone(CST)
    close_dt=datetime.fromisoformat(f'{day}T15:00:00+08:00')
    return local>=close_dt


def review_capital(events, cache, as_of, official_checked_at, report=None):
    day=iso_date(as_of)
    result=dict(as_of=day,dual_source_agreement=False,production_accepted=False,
                effective_date_verified=False,point_in_time_safe=False,reasons=[])
    def reject(reason):
        result['reasons'].append(reason)
        return result
    if cache is None:return reject('cache_observation_missing')
    if any(row.get('ts_code')!=cache['ts_code'] for row in events):return reject('capital_stock_mismatch')
    if not post_close_on_day(cache['captured_at'],day):return reject('same_day_post_close_cache_required')
    if not at_or_after_close(official_checked_at,day):return reject('same_day_post_close_official_check_required')
    if cache['cache_updated']>day:return reject('cache_update_in_future')
    visible=[row for row in events if row['event_date']<=day]
    capital=[row for row in visible if row['category'] in CAPITAL_CATEGORIES]
    if not capital:return reject('capital_event_missing')
    latest_day=max(row['event_date'] for row in capital)
    latest=[row for row in capital if row['event_date']==latest_day]
    if any(row.get('problem') for row in latest):return reject('capital_event_quarantined')
    values={Decimal(str(row['value4']))*10000 for row in latest}
    if len(values)!=1:return reject('same_day_capital_events_conflict')
    shares=next(iter(values))
    if not shares.is_finite() or shares<=0:return reject('positive_event_total_shares_missing')
    cached=Decimal(cache['total_shares'])
    if not cached.is_finite() or cached<=0:return reject('positive_cache_total_shares_missing')
    tolerance=max(Decimal(1000),cached*Decimal('0.000001'))
    corroborated=[]
    for row in visible:
        if row['event_date']<latest_day:continue
        if row['category']==15:
            # Resolve current quantity only, never infer category-15 price adjustment.
            # A same-day explicit post-capital record and a later visible report
            # must both independently agree with the current cache observation.
            formal=Decimal(str(report.get('report_shares'))) if report and report.get('report_shares') is not None else None
            supported=bool(report and report.get('ts_code')==cache['ts_code']
                and row['event_date']==latest_day and any(r['category']==9 for r in latest)
                and not row.get('problem')
                and isinstance(report.get('period_end'),str) and isinstance(report.get('announce_date'),str)
                and row['event_date']<=report['period_end']<=report['announce_date']<=day
                and formal is not None and formal.is_finite() and formal>0
                and abs(formal-shares)<=tolerance and abs(formal-cached)<=tolerance
                and abs(shares-cached)<=tolerance)
            if not supported:return reject('special_capital_report_corroboration_missing')
            corroborated.append(dict(category=15,event_date=row['event_date'],period_end=report['period_end'],
                                     announce_date=report['announce_date'],report_shares=str(formal)))
            continue
        if row['category'] in (4,11,12) or row['category'] not in CAPITAL_CATEGORIES|{1,13,14}:
            return reject('unresolved_special_capital_action')
        if row['event_date']>latest_day and row['category']==1 and (row.get('problem') or row['value3']>0 or row['value4']>0):
            return reject('stock_distribution_after_capital_event')
    # A diagnostic allowance for float32 events and the cache's coarse precision.
    # This can mask very small changes: agreement MUST NOT grant production acceptance.
    delta=shares-cached
    result.update(event_date=latest_day,event_categories=sorted({r['category'] for r in latest}),
                  event_total_shares=str(shares),cache_total_shares=str(cached),
                  delta_shares=str(delta),tolerance_shares=str(tolerance),
                  cache_updated=cache['cache_updated'],cache_captured_at=cache['captured_at'],
                  official_checked_at=official_checked_at)
    if corroborated:result['special_capital_corroboration']=corroborated
    if abs(delta)>tolerance:return reject('event_cache_total_shares_differ')
    result['dual_source_agreement']=True
    return result


def capital_databases(base, observations, as_of):
    """Discover completed same-day captures without writing/merging run databases."""
    paths=[Path(base)] if base else []
    if not observations:return paths
    root=Path(observations)
    ledger=root/'observation.sqlite'
    if not ledger.is_file():return paths
    with closing(sqlite3.connect(ledger.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
        runs=conn.execute('SELECT id FROM runs WHERE channel=? AND target_date=? AND baseline=0 AND status<>? ORDER BY started_at DESC LIMIT 20',('desktop',iso_date(as_of),'running')).fetchall()
    for identity, in runs:
        if Path(identity).name!=identity or identity in ('.','..'):continue
        folder=root/'runs'/identity
        if not folder.resolve().is_relative_to((root/'runs').resolve()):continue
        state=folder/'run.json';database=folder/'validation/capital.sqlite'
        if not state.is_file() or not database.is_file():continue
        if json.loads(state.read_text()).get('capital',{}).get('status')=='observed':paths.append(database)
    return paths


def lookup_current_capital(repository, stock, as_of, catalog, capital):
    """Bounded read-only lookup for the preview. No missing-data/source fallback."""
    def connect(path):
        protect_database(path)
        connection=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
        connection.row_factory=sqlite3.Row
        return connection
    day=iso_date(as_of)
    with closing(connect(catalog)) as archive:
        source=archive.execute('SELECT d.sha256,d.checked_at FROM downloads d JOIN current_downloads c USING(source,source_key,sha256) WHERE c.source=? AND c.source_key=?',('gbbq','current')).fetchone()
        imported=repository.official.execute('SELECT sha256 FROM imports WHERE source=? AND source_key=?',('gbbq','current')).fetchone()
        if not source or not imported or source['sha256']!=imported['sha256']:
            return dict(dual_source_agreement=False,reasons=['official_capital_version_mismatch'])
        observed=None;snapshot=None
        for path in capital if isinstance(capital,(list,tuple)) else [capital]:
            if not Path(path).is_file():continue
            with closing(connect(path)) as cache:
                snapshots=cache.execute('SELECT captured_at,sha256 FROM capital_snapshots ORDER BY captured_at DESC').fetchall()
                selected=next((row for row in snapshots if post_close_on_day(row['captured_at'],day)),None)
                if selected and snapshot and selected['captured_at']==snapshot['captured_at'] and selected['sha256']!=snapshot['sha256']:
                    return dict(dual_source_agreement=False,reasons=['cache_snapshot_version_conflict'])
                if selected and (snapshot is None or selected['captured_at']>snapshot['captured_at']):
                    snapshot=dict(selected)
                    item=cache.execute('SELECT * FROM capital_observations WHERE captured_at=? AND sha256=? AND ts_code=?',(selected['captured_at'],selected['sha256'],stock)).fetchone()
                    observed=dict(item) if item else None
        events=[json.loads(row[0]) for row in repository.official.execute('SELECT payload FROM records WHERE source=? AND ts_code=? AND effective_date<=?',('gbbq',stock,day))]
        result=review_capital(events,observed,day,source['checked_at'],repository.financial(stock,day))
        result.update(gbbq_sha256=source['sha256'],cache_sha256=snapshot['sha256'] if snapshot else None)
        return result
