"""Current A-share PB from disclosed financials, independently of daily-price routing."""
from datetime import date, datetime
import json
import math
import sqlite3

from web.backend.services import production_market as market
from scripts.etl.tdx_sync.formats import date_key
from scripts.etl.tdx_sync.shadow import READER_VERSION
from scripts.etl.tdx_sync.repository import LocalRepository


def policy():
    path=market.ROOT/'config/current_pb.json'
    if not path.exists():return dict(enabled=False)
    value=json.loads(path.read_text(encoding='utf-8'))
    if value.get('schema_version')!=1 or not isinstance(value.get('enabled'),bool):
        raise ValueError('Invalid current PB policy')
    return value


def enabled():return policy()['enabled']


def cache_token():
    config=policy();paths=[market.ROOT/'config/current_pb.json']
    if config['enabled']:
        if market.policy().get('canonical_database'):
            paths.append(market.ROOT/'data/market.db')
        else:
            paths.extend(market.data_path(config[k]) for k in ('database','receipt'))
    date_token=(market.sh_now().date().isoformat(),market.as_of_day()) if config['enabled'] else ()
    return date_token+tuple((str(p),p.stat().st_mtime_ns,p.stat().st_size) for base in paths
                 for p in (base,type(base)(str(base)+'-wal')) if p.exists())


def required_period(day):
    """Latest quarterly period whose standard disclosure deadline has elapsed."""
    if day >= date(day.year,11,1):return f'{day.year}-09-30'
    if day >= date(day.year,9,1):return f'{day.year}-06-30'
    if day >= date(day.year,5,1):return f'{day.year}-03-31'
    return f'{day.year-1}-09-30'


def _verify(conn,receipt):
    now=market.sh_now();day=now.date().isoformat()
    checked=datetime.fromisoformat(receipt['checked_at'])
    if (receipt['schema_version']!=1 or receipt['database_check']!='ok' or checked.tzinfo is None
            or checked > now or receipt['as_of']>day
            or checked.astimezone(now.tzinfo).date().isoformat()<market.as_of_day()
            or receipt['as_of']<market.as_of_day()):
        raise ValueError('Financial manifest check is stale or invalid')
    packages=receipt['packages']
    if not packages or len({p['key'] for p in packages})!=len(packages):
        raise ValueError('Incomplete financial receipt')
    actual={r['source_key']:r for r in conn.execute("SELECT source_key,sha256,reader_version FROM imports WHERE source='financial'")}
    for p in packages:
        row=actual.get(p['key'])
        if p['source']!='financial' or row is None or row['sha256']!=p['sha256'] or row['reader_version']!=READER_VERSION:
            raise ValueError('Financial import differs from completed receipt')
    actions=conn.execute("SELECT sha256,reader_version FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()
    ca_meta=None
    try:
        ca_meta=conn.execute("SELECT value FROM market_metadata WHERE key='corporate_actions_receipt'").fetchone()
    except sqlite3.OperationalError:
        ca_meta=None
    expected_gbbq=None
    expected_gbbq_rv=None
    if ca_meta and ca_meta[0]:
        try:
            parsed_ca=json.loads(ca_meta[0])
            if isinstance(parsed_ca,dict):
                expected_gbbq=parsed_ca.get('sha256')
                if parsed_ca.get('reader_version') not in (None,''):
                    expected_gbbq_rv=str(parsed_ca.get('reader_version'))
        except Exception:
            expected_gbbq=None
    if not expected_gbbq:
        expected_gbbq=receipt.get('gbbq_sha256')
        if receipt.get('gbbq_reader_version') not in (None,''):
            expected_gbbq_rv=str(receipt.get('gbbq_reader_version'))
    if not actions or actions['sha256']!=expected_gbbq:
        raise ValueError('Corporate actions differ from published corporate_actions_receipt')
    if expected_gbbq_rv is not None and str(actions['reader_version'])!=expected_gbbq_rv:
        raise ValueError('Corporate actions reader_version differs from published corporate_actions_receipt')
    return {p['key']:p['sha256'] for p in packages}


def financials(stocks, *, as_of=None):
    config=policy()
    if not config['enabled']:return {}
    selected=list(dict.fromkeys(s for s in stocks if market.ordinary(s)))
    result={s:dict(pb_bvps=None,pb_source='tdx_financial_current',pb_warning='financial_source_unavailable',
                   pb_period_end=None,pb_announce_date=None,pb_basis=None) for s in selected}
    if not selected:return result
    try:
        canonical=bool(market.policy().get('canonical_database'))
        database=market.ROOT/'data/market.db' if canonical else market.data_path(config['database'])
        with LocalRepository(database,canonical=canonical) as repo:
            repo.official.execute('BEGIN')
            receipt=json.loads(repo.official.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()[0]) if canonical else json.loads(market.data_path(config['receipt']).read_text())
            accepted=_verify(repo.official,receipt)
            day=date.fromisoformat(as_of) if as_of else market.sh_now().date()
            quarantined={}
            for package in repo.official.execute("SELECT source_key,metadata FROM imports WHERE source='financial'"):
                if package['source_key']>date_key(day.isoformat()):continue
                for issue in json.loads(package['metadata']).get('issues',[]):
                    if issue.get('type') in ('conflicting_financial_core','invalid_announcement_date') and issue.get('ts_code'):
                        code=issue['ts_code'];quarantined[code]=max(quarantined.get(code,''),package['source_key'])
            current_mode=canonical and market.policy().get('canonical_valuation')
            for stock in selected:
                row=repo.financial(stock,day.isoformat())
                if not row:
                    result[stock]['pb_warning']='disclosed_financial_report_missing';continue
                item=result[stock]
                item.update(pb_period_end=row['period_end'],pb_announce_date=row['announce_date'])
                if quarantined.get(stock,'')>=date_key(row['period_end']):
                    item['pb_warning']='financial_record_quarantined';continue
                if date_key(row['period_end']) not in accepted:
                    item['pb_warning']='financial_package_unpublished';continue
                if row['period_end']<required_period(day):
                    item['pb_warning']='financial_report_stale';continue
                bvps=row.get('bvps');basis='formal_report';announce=row['announce_date']
                express=row.get('express_announce_date')
                value=row.get('express_bvps')
                if express and announce<=express<=day.isoformat() and isinstance(value,(int,float)) and math.isfinite(value) and value>0:
                    bvps=value;basis='express';announce=express
                item.update(pb_basis=basis,pb_announce_date=announce,
                            pb_package_sha256=accepted[date_key(row['period_end'])],pb_checked_at=receipt['checked_at'])
                if not isinstance(bvps,(int,float)) or not math.isfinite(bvps) or (bvps<=0 and not (current_mode and bvps<0)):
                    item['pb_warning']='positive_bvps_missing';continue
                item['pb_report_bvps']=bvps
                if current_mode:
                    # Unsupported post-disclosure corporate actions remain gated;
                    # verified report BPS alone cannot resolve their effects.
                    problematic=False
                    for event_row in repo.official.execute("SELECT payload FROM records WHERE source='gbbq' AND ts_code=? AND effective_date>? AND effective_date<=?",(stock,announce,day.isoformat())):
                        event=json.loads(event_row[0])
                        if event.get('problem') or event.get('category') in (11,12,15):problematic=True;break
                    if problematic:
                        item['pb_warning']='post_report_capital_action_unverified';continue
                    # Reported equity is the standard financial PB denominator.
                    # Cash dividends can already be accrued in the balance sheet;
                    # an ex-date is not evidence to deduct the payment a second time.
                    item.update(pb_bvps=bvps,pb_warning=None,pb_adjustments=[],pb_basis=basis+'_reported')
                    item['pb_tdx_authoritative']=True
                    continue
                events=[]
                for event in repo.official.execute("SELECT payload FROM records WHERE source='gbbq' AND ts_code=? AND effective_date>? AND effective_date<=? ORDER BY effective_date",(stock,announce,day.isoformat())):
                    event=json.loads(event[0])
                    if event.get('problem') or event['category'] in (11,12,15):
                        item['pb_warning']='post_report_capital_action_unverified';break
                    if event['category']!=1:continue
                    values=[event.get('value'+str(i)) for i in range(1,5)]
                    if any(not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 for v in values):
                        item['pb_warning']='invalid_post_report_corporate_action';break
                    cash,rights_price,bonus,rights=values
                    bvps=(bvps*10-cash+rights_price*rights)/(10+bonus+rights)
                    events.append(dict(date=event['event_date'],cash_per10=cash,rights_price=rights_price,
                                       bonus_per10=bonus,rights_per10=rights))
                else:
                    if bvps>0:
                        item.update(pb_bvps=bvps,pb_warning=None,pb_adjustments=events,
                                    pb_basis=basis+'_post_disclosure_adjusted' if events else basis)
                    else:item['pb_warning']='positive_adjusted_bvps_missing'
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
        pass  # Preserve explicit nulls; never fall back to the old financial table.
    return result


def at_price(financial,price):
    bvps=financial.get('pb_bvps')
    return price/bvps if isinstance(price,(int,float)) and math.isfinite(price) and price>0 and isinstance(bvps,(int,float)) and math.isfinite(bvps) and bvps!=0 else None


def evaluate(financial,price,quote):
    """Independent quote is a guard, not a replacement for the financial formula."""
    item=dict(financial);pb=at_price(item,price);item['pb']=None
    if pb is None:return item
    if item.get('pb_tdx_authoritative'):
        if pb<0:
            item.update(pb=pb,pb_warning='negative_equity_not_scored');return item
        reference=quote.get('pb_reference');quote_price=quote.get('price')
        if isinstance(reference,(int,float)) and math.isfinite(reference) and reference>0 and isinstance(quote_price,(int,float)) and math.isfinite(quote_price) and quote_price>0:
            expected=reference*price/quote_price
            if abs(pb-expected)>max(.015,expected*.03):item['pb_warning']='independent_quote_basis_difference'
        item['pb']=pb
        return item
    reference=quote.get('pb_reference');stamp=quote.get('quote_time','')
    quote_price=quote.get('price')
    try:
        quote_day=datetime.strptime(stamp,'%Y%m%d%H%M%S').date().isoformat()
        dated=market.as_of_day()<=quote_day<=market.sh_now().date().isoformat()
    except (ValueError,TypeError):dated=False
    if (quote.get('source')!='tencent_a' or not dated or not isinstance(reference,(float,int))
            or not math.isfinite(reference) or reference<=0 or not isinstance(quote_price,(int,float))
            or not math.isfinite(quote_price) or quote_price<=0):
        if item.get('pb_financial_verified'):
            item.update(pb=pb,pb_warning='independent_quote_unavailable_financials_checked');return item
        item['pb_warning']='independent_pb_reference_unavailable';return item
    expected=reference*price/quote_price
    item.update(pb_reference=reference,pb_reference_time=stamp)
    if abs(pb-expected)>max(0.015,expected*.03):
        if item.get('pb_financial_verified'):
            item.update(pb=pb,pb_warning='independent_quote_basis_difference');return item
        item['pb_warning']='independent_pb_basis_mismatch';return item
    item.update(pb=pb,pb_warning=None)
    return item
