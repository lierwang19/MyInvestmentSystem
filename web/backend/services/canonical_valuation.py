"""Compute exact-date current valuations from canonical inputs, with independent gates."""
from contextlib import closing
from datetime import datetime
import json
import sqlite3

from web.backend.services import valuation_data as data
from web.backend.services import current_pb, production_market
from scripts.etl.tdx_sync.capital_review import review_capital


def _quote(row,day):
    if not row:return {}
    value=json.loads(row['payload'])
    latest=value.get('current_reference',{})
    if latest.get('schema')=='tencent-current-valuation-v1' and day==production_market.as_of_day():
        value=dict(latest,capital_reference=value.get('capital_reference',{}))
    try:
        stamp=datetime.strptime(value.get('quote_time',''),'%Y%m%d%H%M%S')
        quoted=stamp.date().isoformat();now=production_market.sh_now()
        valid=day<=quoted<=now.date().isoformat() and stamp.replace(tzinfo=now.tzinfo)<=now
        if quoted!=day:valid=valid and value.get('schema')=='tencent-current-valuation-v1' and day==production_market.as_of_day()
    except (ValueError,TypeError):valid=False
    return value if valid and value.get('source')=='tencent_a' and data.positive(value.get('price')) else {}



def _capital(inputs,stock,day,quote):
    """Use accepted TDX capital. Other vendors do not gate its use."""
    from decimal import Decimal
    from scripts.etl.tdx_sync.capital_review import CAPITAL_CATEGORIES
    actions=inputs['meta'].get('corporate_actions_receipt',{})
    package=inputs['packages'].get(('gbbq','current'),{})
    if actions.get('as_of')!=day or not package.get('sha256') or actions.get('sha256')!=package['sha256']:
        return None,dict(reason='official_capital_receipt_pending')
    checked=actions.get('checked_at');events=inputs['events'].get(stock,[]);report=inputs['reports'].get(stock)
    cache=inputs['capital'].get(stock);receipt=inputs['meta'].get('capital_receipt',{})
    if cache and receipt.get('trade_date')==day and cache['source_sha256']==receipt.get('source_sha256'):
        try:
            review=review_capital(events,dict(cache,ts_code=stock),day,checked,report)
            shares=float(cache['total_shares'])
            if review['dual_source_agreement'] and data.positive(shares):
                return shares,dict(reason=None,total_shares=shares,source='tdx_official_and_windows',as_of=day,review=review)
        except (ValueError,TypeError,KeyError,ArithmeticError):pass
    # Fall back to the latest dated official capital event, applying the same
    # special-action checks. The synthetic comparison is not an independent source.
    try:
        candidates=[e for e in events if e.get('event_date','')<=day and e.get('category') in CAPITAL_CATEGORIES]
        latest=max(e['event_date'] for e in candidates)
        values={Decimal(str(e['value4']))*10000 for e in candidates if e['event_date']==latest}
        if len(values)!=1:raise ValueError('conflicting capital events')
        shares=next(iter(values))
        if not shares.is_finite() or shares<=0:raise ValueError('invalid official capital')
        from scripts.etl.tdx_sync.capital_review import at_or_after_close
        syn_captured=f'{day}T15:00:00+08:00' if (checked and at_or_after_close(checked,day)) else checked
        synthetic=dict(ts_code=stock,total_shares=str(shares),cache_updated=day,captured_at=syn_captured)
        reviewed=review_capital(events,synthetic,day,checked,report)
        if not reviewed['dual_source_agreement']:return None,dict(reason='official_capital_unverified',reasons=reviewed['reasons'])
        return float(shares),dict(reason=None,total_shares=float(shares),source='tdx_official_gbbq',as_of=day,event_date=latest,precision='tdx_float32')
    except (ValueError,TypeError,KeyError,ArithmeticError):return None,dict(reason='official_capital_unavailable')



def evaluate(inputs,stock,day,basis):
    state=data.input_state(inputs,stock,day)
    row=dict(ts_code=stock,trade_date=day,close=None,pb=None,pe_ttm=None,pb_candidate=None,pe_candidate=None,
             pb_status=state,pe_status=state,input_signature=data.signature(inputs,stock,day),details={})
    report=inputs['reports'].get(stock)
    row['details']['price_date']=day;row['details']['financial_as_of']=inputs.get('financial_as_of',day)
    if report:row['details'].update(period_end=report['period_end'],announce_date=report['announce_date'],parent_profit_ttm=report.get('parent_profit_ttm'))
    if state not in ('ready','missing_financial_fields'):return row
    price=inputs['prices'][stock]['close'];row['close']=price
    quote=_quote(inputs['quotes'].get(stock),day)
    row['details']['reference_time']=quote.get('quote_time')
    row['details']['point_in_time_safe']=False
    bvps=basis.get('pb_bvps')
    row['details'].update(bvps=bvps,pb_report_bvps=basis.get('pb_report_bvps'),pb_warning=basis.get('pb_warning'),adjustments=basis.get('pb_adjustments',[]))
    row['details']['pb_verification']=basis.get('pb_verification_details')
    if not data.finite(report.get('bvps')):row['pb_status']='missing_financial_fields'
    elif report['bvps']<=0:
        row['pb_status']='not_applicable'
        if data.finite(bvps) and bvps<0:
            row['pb']=price/bvps;row['pb_candidate']=row['pb'];row['details']['pb_warning']='negative_equity_not_scored'
    elif not data.positive(bvps):row['pb_status']='pending_financial_validation'
    else:
        candidate=price/bvps;row['pb_candidate']=candidate
        checked=current_pb.evaluate(basis,price,quote)
        if checked.get('pb') is not None:
            row.update(pb=checked['pb'],pb_status='verified');row['details']['pb_warning']=checked.get('pb_warning')
        else:
            row['pb_status']='pending_reference' if not quote or not data.positive(quote.get('pb_reference')) else 'basis_mismatch'
            row['details']['pb_warning']=checked.get('pb_warning')
    profit=report.get('parent_profit_ttm')
    if not data.finite(profit):row['pe_status']='missing_financial_fields';return row
    if profit==0:row['pe_status']='not_applicable';return row
    # Do not compute any PE from a rejected/stale/conflicting financial package.
    if not basis or basis.get('pb_warning') in ('financial_source_unavailable','financial_record_quarantined','financial_report_stale','financial_package_unpublished'):
        row['pe_status']='pending_financial_validation';return row
    shares,capital=_capital(inputs,stock,day,quote);row['details']['capital']=capital
    if shares is None:
        row['pe_status']='not_applicable' if profit<0 else 'pending_capital_validation'
        return row
    candidate=price*shares/profit;row['pe_candidate']=candidate
    row['details']['total_market_cap']=price*shares
    if profit<0:
        row['details']['pe_warning']='negative_profit_not_scored'
        row.update(pe_ttm=candidate,pe_status='not_applicable')
        return row
    reference=quote.get('pe_reference')
    if data.positive(reference) and data.positive(quote.get('price')):
        expected=reference*price/quote['price']
        if abs(candidate-expected)>max(.015,expected*.03):row['details']['pe_warning']='independent_quote_basis_difference'
        row['details'].update(pe_reference=reference,quote_time=quote.get('quote_time'))
    row.update(pe_ttm=candidate,pe_status='verified')
    return row


def calculate(root,opts):
    from pathlib import Path
    from collections import Counter
    from web.backend.services.data_maintenance import targets
    root=Path(root);day=opts['end']
    if day!=production_market.as_of_day():raise ValueError('仅允许计算最新完成交易日的当前估值')
    if opts['start']!=day:raise ValueError('当前财务包仅用于当前估值快照，不能生成历史时点评分或估值')
    if root.resolve()!=production_market.ROOT.resolve():raise ValueError('任务路径必须与正式市场配置一致')
    database=root/'data/market.db'
    with closing(sqlite3.connect(database,timeout=120)) as target:
        target.executescript(data.SCHEMA)
    with closing(sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=30)) as source:
        source.row_factory=sqlite3.Row
        version=source.execute('PRAGMA data_version').fetchone()[0];source.execute('BEGIN')
        stocks=targets(root,opts['scope'],source,day);inputs=data.snapshot(source,stocks,day)
        bases=current_pb.financials(stocks,as_of=inputs['financial_as_of'])
        rows=[evaluate(inputs,s,day,bases.get(s,{})) for s in stocks]
        source.commit()
        if not rows:raise ValueError('所选范围没有股票，未发布估值')
        stamp=production_market.sh_now().isoformat()
        with closing(sqlite3.connect(database,timeout=120)) as target, target:
            target.execute('BEGIN IMMEDIATE')
            if source.execute('PRAGMA data_version').fetchone()[0]!=version:raise ValueError('计算期间市场输入变化，本次未发布，请重试')
            target.executemany('''INSERT INTO market_valuation VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ts_code,trade_date) DO UPDATE SET close=excluded.close,pb=excluded.pb,pe_ttm=excluded.pe_ttm,pb_candidate=excluded.pb_candidate,pe_candidate=excluded.pe_candidate,pb_status=excluded.pb_status,pe_status=excluded.pe_status,input_signature=excluded.input_signature,details=excluded.details,calculated_at=excluded.calculated_at''',[(r['ts_code'],day,r['close'],r['pb'],r['pe_ttm'],r['pb_candidate'],r['pe_candidate'],r['pb_status'],r['pe_status'],r['input_signature'],json.dumps(r['details'],ensure_ascii=False),stamp) for r in rows])
        return dict(rows=len(rows),pb=dict(Counter(r['pb_status'] for r in rows)),pe=dict(Counter(r['pe_status'] for r in rows)),network_fetch=False,method=data.MODEL_VERSION,start=day,end=day)
