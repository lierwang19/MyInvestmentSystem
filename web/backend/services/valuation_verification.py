"""Evidence checks for current valuations. No network or database mutation here."""
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import math

from web.backend.services.valuation_data import digest,finite,positive


def load(conn,codes):
    tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    output={}
    if 'market_valuation_evidence' not in tables:return output
    for offset in range(0,len(codes),300):
        batch=codes[offset:offset+300];marks=','.join('?' for _ in batch)
        for r in conn.execute(f'SELECT ts_code,kind,provider,observed_at,payload,sha256 FROM market_valuation_evidence WHERE ts_code IN ({marks})',batch):
            code,kind,provider,observed,payload,sha=tuple(r);value=json.loads(payload)
            if digest(value)!=sha:continue
            output.setdefault(code,{})[kind]=dict(provider=provider,observed_at=observed,payload=value,sha256=sha)
    return output


def visible_rows(evidence,kind,code,as_of,period=None):
    proof=evidence.get(kind,{})
    if proof.get('provider') not in ('tushare.fina_indicator','tushare.income','tushare.express','tushare.balancesheet'):return []
    rows=[r for r in proof.get('payload',{}).get('records',[]) if r.get('ts_code')==code and isinstance(r.get('ann_date'),str) and r['ann_date']<=as_of.replace('-','') and (period is None or r.get('end_date')==period.replace('-',''))]
    if kind in ('income','balance'):rows=[r for r in rows if str(r.get('report_type')) in ('1','4','5')]
    if any(str(r.get('update_flag'))=='1' for r in rows):rows=[r for r in rows if str(r.get('update_flag'))=='1']
    if rows:
        latest=max(r['ann_date'] for r in rows);rows=[r for r in rows if r['ann_date']==latest]
    return rows


def _bps_precision(value):
    # Some official files publish BPS to cents; others to four decimals. Account
    # only for that quantization and float32 decoding, not percentage discretion.
    return .0051 if abs(value-round(value,2))<1e-5 else .00012


def capital(evidence,quote,code,price_day,as_of):
    reference=quote.get('capital_reference',quote);shares=reference.get('total_shares_reference')
    if reference.get('source')!='tencent_a' or not positive(shares):return None
    stamp=reference.get('quote_time','')
    try:
        quoted=datetime.strptime(stamp,'%Y%m%d%H%M%S').date().isoformat()
    except (ValueError,TypeError):return None
    if not price_day<=quoted<=as_of:return None
    moment=datetime.strptime(stamp,'%Y%m%d%H%M%S').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    price=reference.get('price');cap=reference.get('market_cap_reference')
    if moment>datetime.now(ZoneInfo('Asia/Shanghai')) or not positive(price) or not positive(cap) or abs(price*shares-cap)>500000.01:return None
    for kind,provider in [('capital_sina','sina.capital_structure'),('capital_daily','tushare.daily_basic')]:
        proof=evidence.get(kind,{})
        if proof.get('provider')!=provider or proof.get('observed_at','')[:10]!=as_of:continue
        rows=[r for r in proof.get('payload',{}).get('records',[]) if r.get('ts_code')==code]
        if kind=='capital_sina':
            rows=[r for r in rows if max(r.get('change_date','99999999'),r.get('announce_date','99999999'))<=as_of.replace('-','')]
            if rows:
                latest=max((r['change_date'],r['announce_date']) for r in rows);rows=[r for r in rows if (r['change_date'],r['announce_date'])==latest]
        else:rows=[r for r in rows if price_day.replace('-','')<=r.get('trade_date','')<=as_of.replace('-','')]
        try:values={float(r['total_shares']) for r in rows}
        except (ValueError,TypeError,KeyError):continue
        if len(values)!=1:continue
        other=next(iter(values));tolerance=max(1000,shares*1e-6)
        if positive(other) and abs(shares-other)<=tolerance:
            return dict(total_shares=shares,source='independent_current_capital_consensus',providers=['tencent_a',provider],reference_time=stamp,evidence_sha256=proof['sha256'],dated_records=rows,point_in_time_safe=False)
    return None


def book(report,evidence,as_of,confirmed_capital=None):
    code=report['ts_code'];period=report['period_end'];original=report.get('bvps')
    if not positive(original):return None
    rows=visible_rows(evidence,'indicator',code,as_of,period)
    vals={r.get('bps') for r in rows if positive(r.get('bps'))}
    provenance=dict(providers=['tdx.financial','tushare.fina_indicator'],period_end=period,evidence_sha256=evidence.get('indicator',{}).get('sha256'))
    # Independently reported ordinary equity can establish book value even when
    # the indicator vendor adjusts its per-share denominator differently.
    balances=visible_rows(evidence,'balance',code,as_of,period)
    if positive(report.get('report_shares')):
        candidates=[]
        for row in balances:
            eq=row.get('total_hldr_eqy_exc_min_int');tools=row.get('oth_eqt_tools') or 0
            if positive(eq) and finite(tools) and tools>=0:
                candidates.append((eq-tools)/report['report_shares'])
        if candidates and all(abs(v-original)<=max(.0051,abs(original)*1e-5) for v in candidates):
            return dict(value=original,method='independent_ordinary_equity',scale=1,providers=['tdx.financial','tushare.balancesheet'],period_end=period,evidence_sha256=evidence['balance']['sha256'])

    if len(vals)==1:
        other=next(iter(vals));precision=_bps_precision(original)
        if abs(original-other)<=precision:return dict(value=original,method='two_financial_sources',scale=1,**provenance)
        shares=confirmed_capital.get('total_shares') if confirmed_capital else None
        if positive(shares) and positive(report.get('report_shares')):
            normalized=original*report['report_shares']/shares
            if abs(normalized-other)<=max(.00012,abs(normalized)*1e-5):
                return dict(value=normalized,method='two_sources_share_normalized',scale=report['report_shares']/shares,capital=confirmed_capital,**provenance)
        # Preserve the explicit restatement chain: the former provider record
        # agrees with TDX; a separately flagged updated record supersedes it.
        all_rows=evidence.get('indicator',{}).get('payload',{}).get('records',[])
        old=[r for r in all_rows if r.get('ts_code')==code and r.get('end_date')==period.replace('-','') and r.get('ann_date','99999999')<=as_of.replace('-','') and str(r.get('update_flag'))=='0']
        if rows and all(str(r.get('update_flag'))=='1' for r in rows) and any(positive(r.get('bps')) and abs(r['bps']-original)<=precision for r in old):
            return dict(value=other,method='documented_financial_restatement',scale=1,original_bvps=original,restated_rows=rows,**provenance)
    return None


def profit(report,evidence,as_of):
    """Build TTM from dated YTD reports, including disclosed express revisions."""
    code=report['ts_code'];formal=report['period_end'].replace('-','');express=visible_rows(evidence,'express',code,as_of)
    latest=max((r['end_date'] for r in express if r.get('end_date','')>formal),default=None)
    basis='reconstructed_formal_ttm'
    if latest:
        candidates=[r for r in express if r['end_date']==latest and finite(r.get('n_income'))]
        values={r['n_income'] for r in candidates}
        if len(values)!=1:return None
        ytd=next(iter(values));period=latest;ann=max(r['ann_date'] for r in candidates);basis='disclosed_express_ttm'
        # The express record must corroborate TDX's separately captured express value.
        if not finite(report.get('express_parent_profit')) or abs(ytd-report['express_parent_profit'])>max(1000,abs(ytd)*1e-6):return None
    else:
        period=formal;rows=visible_rows(evidence,'income',code,as_of,period);values={r['n_income_attr_p'] for r in rows if finite(r.get('n_income_attr_p'))}
        if len(values)!=1:return None
        ytd=next(iter(values));ann=max(r['ann_date'] for r in rows)
    previous=str(int(period[:4])-1);annual=previous+'1231';same=previous+period[4:]
    if period.endswith('1231'):ttm=ytd
    else:
        def value(end):
            values={r['n_income_attr_p'] for r in visible_rows(evidence,'income',code,as_of,end) if finite(r.get('n_income_attr_p'))}
            return next(iter(values)) if len(values)==1 else None
        a,b=value(annual),value(same)
        if a is None or b is None:return None
        ttm=ytd+a-b
    if not finite(ttm):return None
    return dict(value=ttm,period_end=period[:4]+'-'+period[4:6]+'-'+period[6:],announce_date=ann[:4]+'-'+ann[4:6]+'-'+ann[6:],method=basis,providers=['tdx.financial','tushare.income']+(['tushare.express'] if latest else []),evidence_sha256={k:evidence[k]['sha256'] for k in ('income','express') if k in evidence})
