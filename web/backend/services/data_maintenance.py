"""Read-only gap diagnosis and bounded plans; collection and calculation are separate jobs."""
from contextlib import closing
from datetime import date, timedelta
import csv
import json
from pathlib import Path
import sqlite3

SOURCES={'auto','official','desktop','tushare','akshare'}


def read_db(path):
    conn=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=15)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def options(value, expected):
    value=value or {}
    if not isinstance(value,dict):raise ValueError('任务参数格式错误')
    scope=value.get('scope','focus');source=value.get('source','auto');target=value.get('target','valuation')
    if scope not in ('focus','universe'):raise ValueError('无效股票范围')
    if not isinstance(source,str) or source not in SOURCES:raise ValueError('无效数据来源')
    if target not in ('valuation','scoring'):raise ValueError('无效计算目标')
    start=value.get('start') or expected;end=value.get('end') or expected
    try:
        a,b,latest=map(date.fromisoformat,(start,end,expected))
    except (ValueError,TypeError):raise ValueError('日期必须为 YYYY-MM-DD')
    if a>b or b>latest or (b-a).days>366:raise ValueError('请选择不晚于应到交易日、跨度不超过一年的有效日期范围')
    return dict(scope=scope,source=source,target=target,start=a.isoformat(),end=b.isoformat())


def minimum_period(value):
    stamp=date.fromisoformat(value)
    return f'{stamp.year}-09-30' if stamp.month>=11 else f'{stamp.year}-06-30' if stamp.month>=9 else f'{stamp.year}-03-31' if stamp.month>=5 else f'{stamp.year-1}-09-30'


def targets(root,scope,conn,day):
    root=Path(root)
    with closing(read_db(root/'data/user_data.db')) as user:
        if scope=='focus':
            rows=user.execute('SELECT DISTINCT ts_code FROM holdings WHERE quantity>0 UNION SELECT ts_code FROM stock_pool').fetchall()
        else:
            rows=user.execute('SELECT ts_code FROM stock_industry').fetchall()
    codes={r[0] for r in rows if r[0]}
    if scope=='universe':
        codes.update(r[0] for r in conn.execute("SELECT ts_code FROM records WHERE source='daily' AND source_key=?",(day.replace('-',''),)))
        codes.update(r[0] for r in conn.execute('SELECT ts_code FROM market_raw_daily WHERE trade_date=?',(day,)))
    return sorted(c for c in codes if c and c.endswith(('.SH','.SZ')))


def diagnose(root,expected,scope='focus'):
    from web.backend.services import valuation_data as valuation
    root=Path(root)
    if scope not in ('focus','universe'):raise ValueError('无效股票范围')
    verification={}
    groups={key:[] for key in ('price','financial','financial_stale','financial_fields','valuation_pending','verification_pending','pb_nonpositive','pe_nonpositive','unmatched','no_trade','pb_checked_difference','pe_quote_difference')}
    with closing(read_db(root/'data/market.db')) as conn:
        conn.execute('BEGIN');codes=targets(root,scope,conn,expected)
        inputs=valuation.snapshot(conn,codes,expected)
        for code in codes:
            state=valuation.input_state(inputs,code,expected)
            if state in ('unmatched','no_trade'):
                groups[state].append(code);continue
            if state=='missing_price':groups['price'].append(code)
            report=inputs['reports'].get(code)
            if not report:groups['financial'].append(code)
            elif report['period_end']<valuation.minimum_period(inputs['financial_as_of']):groups['financial_stale'].append(code)
            elif not valuation.finite(report.get('bvps')) or not valuation.finite(report.get('parent_profit_ttm')):groups['financial_fields'].append(code)
            if report:
                if valuation.finite(report.get('bvps')) and report['bvps']<=0:groups['pb_nonpositive'].append(code)
                if valuation.finite(report.get('parent_profit_ttm')) and report['parent_profit_ttm']<=0:groups['pe_nonpositive'].append(code)
            if state in ('ready','missing_financial_fields'):
                row=inputs['computed'].get(code)
                if row and row['input_signature']==valuation.signature(inputs,code,expected) and row['pb_status']=='verified' and json.loads(row['details']).get('pb_warning')=='independent_quote_basis_difference':groups['pb_checked_difference'].append(code)
                if row and row['input_signature']==valuation.signature(inputs,code,expected) and row['pe_status']=='verified' and json.loads(row['details']).get('pe_warning')=='independent_quote_basis_difference':groups['pe_quote_difference'].append(code)
                if row is None or row['input_signature']!=valuation.signature(inputs,code,expected):
                    groups['valuation_pending'].append(code)
                elif any(row[k] not in ('verified','not_applicable') for k in ('pb_status','pe_status')):
                    groups['verification_pending'].append(code)
                    details=json.loads(row['details'])
                    for metric in ('pb','pe'):
                        status=row[metric+'_status']
                        if status in ('verified','not_applicable'):continue
                        reason=details.get('capital',{}).get('reason',status) if metric=='pe' and status=='pending_capital_validation' else status
                        verification.setdefault((metric,reason),[]).append(code)
        receipt=inputs['meta'].get('financial_receipt',{})
        from web.backend.services.data_center import _read_optional_json, financial_manifest_pending
        manifest=_read_optional_json(root/'data/data_center/financial-manifest.json')
        refresh=(receipt.get('as_of','')<expected) or financial_manifest_pending(manifest)
        summary=dict(pb_verified=0,pe_verified=0,pb_computed=0,pe_computed=0)
        for code,row in inputs['computed'].items():
            if row['input_signature']!=valuation.signature(inputs,code,expected):continue
            summary['pb_verified']+=row['pb_status']=='verified';summary['pe_verified']+=row['pe_status']=='verified'
            summary['pb_computed']+=row['pb_candidate'] is not None;summary['pe_computed']+=row['pe_candidate'] is not None
    fin_cat='action_required' if refresh else 'attention'
    labels={
        'price':('行情确实缺失','正式库缺少当日未复权收盘价，需点击「补齐缺失数据」采集入库。'),
        'financial':('财报确实缺失' if refresh else '个股暂无已披露财报',
                     '正式库缺少已披露财报，请点击「补齐缺失数据」同步官方财务包。' if refresh else '官方财务包今日已同步至最新，该标的尚无已披露财报记录，无需重复补采。'),
        'financial_stale':('财报需要更新' if refresh else '个股当期财报未披露',
                           '已有报告期落后且今日财务包待同步，请点击「补齐缺失数据」检查更新。' if refresh else '官方财务包今日已核验无更新，该标的暂未披露当期财报；系统已隔离旧财报不参与估值，无需重复补采。'),
        'financial_fields':('财报关键字段缺失',
                            '财报缺少每股净资产或 TTM 归母利润，需先同步最新官方财务包。' if refresh else '官方财务包今日已最新，该标的原始财报缺少净资产或 TTM 归母利润字段，估值自动留空，无需重复补采。'),
        'valuation_pending':('估值待重新计算','正式库已有最新行情与财务输入，但估值快照尚未刷新；请点击「重新计算」（选择重新计算估值），无需联网抓数。'),
        'verification_pending':('估值待独立口径校验','通达信行情与财报已具备，外部对照口径或股本校验尚未完成；不是数据缺失，可在高级维护中执行口径校验。'),
        'pb_nonpositive':('负净资产（负 PB 不参与评分）','正常业务规则：净资产为负时照常计算并展示负 PB，自动排除出选股与持仓评分；净资产为零时留空，无需维护。'),
        'pe_nonpositive':('亏损或零利润（负 PE 不参与评分）','正常业务规则：亏损股照常计算并展示负 PE，评分中 PE 分项自动计 0 分防倒挂；利润为零时留空，无需维护。'),
        'unmatched':('未在当日行情全集','行业库中的历史代码未出现在当日交易全集（通常为已退市、吸收合并或待上市标的），无需补数，仅作代码核实提示。'),
        'pb_checked_difference':('PB 外部报价口径差异','正常业务规则：系统严格以通达信财报为准计算，与其他行情源口径差异仅作留档提示，无需处理。'),
        'pe_quote_difference':('PE 外部报价口径差异','正常业务规则：系统严格以通达信 TTM 利润与已验收股本计算，与其他行情源口径差异仅作提示，无需处理。'),
        'no_trade':('当日停牌 / 无成交','正常业务规则：通达信原始包明确记录当日无成交（停牌等），不视为行情缺口，无需补采。')}
    categories={
        'price':'action_required',
        'financial':fin_cat,
        'financial_stale':fin_cat,
        'financial_fields':fin_cat,
        'valuation_pending':'action_required',
        'verification_pending':'attention',
        'unmatched':'attention',
        'pb_nonpositive':'normal_info',
        'pe_nonpositive':'normal_info',
        'no_trade':'normal_info',
        'pb_checked_difference':'normal_info',
        'pe_quote_difference':'normal_info',
    }
    reason_labels={'basis_mismatch':'财务口径与独立估值不一致','pending_reference':'独立报价缺失或无有效值',
        'independent_total_shares_mismatch':'独立总股本与采集股本不一致','capital_observation_unverified':'股本事件审核未通过',
        'independent_capital_fields_inconsistent':'独立市值与股本字段不一致','independent_capital_reference_pending':'独立股本参照待更新',
        'pending_financial_validation':'财报验收未通过'}
    summary['pb_verification_pending']=sum(len(v) for (metric,_),v in verification.items() if metric=='pb')
    summary['pe_verification_pending']=sum(len(v) for (metric,_),v in verification.items() if metric=='pe')
    from web.backend.services.data_center import risk_data_status
    risk_status=risk_data_status(root)
    repairable=bool(groups['price']) or refresh
    recalculable=bool(groups['valuation_pending'])
    return dict(as_of=expected,financial_as_of=inputs['financial_as_of'],scope=scope,total=len(codes),errors=[],
        verification_details=[dict(metric=metric,reason=reason,label=metric.upper()+'：'+reason_labels.get(reason,reason),count=len(v),samples=v[:5]) for (metric,reason),v in sorted(verification.items())],
        items=[dict(key=k,category=categories[k],label=labels[k][0],count=len(v),samples=v[:20],codes=v,reason=labels[k][1]) for k,v in groups.items()],
        financial_refresh_needed=refresh,repairable=repairable,recalculable=recalculable,
        suggested_start=expected,summary=summary,
        risk_missing=risk_status['missing'],
        risk_data=risk_status,
        limitations=['估值输入统一来自正式库的新行情及财务。','通达信已验收数据为准；其他来源差异只作提示。'])


def preview(root,kind,value,expected):
    if kind not in ('repair','recalculate','regrab','validation'):raise ValueError('无效维护任务')
    opts=options(value,expected)
    if kind=='regrab' and opts['source']=='auto':raise ValueError('重抓必须指定来源')
    if kind=='regrab' and opts['source'] in ('official','desktop') and opts['start']!=opts['end']:
        raise ValueError('通达信采集按交易日执行，请选择同一天；备用接口可指定日期范围')
    if kind=='recalculate' and opts['target']=='scoring' and (opts['start']!=expected or opts['end']!=expected):
        raise ValueError('选股评分只支持当前数据快照，不能用当前财务包回填历史评分')
    if kind=='recalculate' and opts['target']=='scoring':opts['scope']='universe'
    diagnosis=diagnose(root,opts['end'],opts['scope'])
    if kind=='repair' and not (value or {}).get('start'):opts['start']=diagnosis['suggested_start']
    label={'validation':'校验估值口径','repair':'补齐缺失数据','recalculate':'重新计算估值' if opts['target']=='valuation' else '重新计算评分','regrab':'指定来源重抓'}[kind]
    blocked=None
    if kind=='recalculate' and opts['target']=='valuation':
        if opts['start']!=opts['end'] or opts['end']!=expected:
            blocked='当前财务包仅支持最新完成交易日的估值快照，不能用当前修订包生成历史时点估值。'
        if diagnosis['total']==0:blocked='所选范围没有股票，未启动计算。'
    if kind=='validation' and (opts['start']!=expected or opts['end']!=expected):
        blocked='仅校验最新完成交易日的当前估值，不回填历史验证。'
    if kind=='recalculate' and opts['target']=='scoring' and diagnosis['risk_missing']:
        blocked='风险数据缺失，评分任务暂停；保留现有股票池，不写入空结果。'
    return dict(kind=kind,options=opts,label=label,total=diagnosis['total'],diagnosis=diagnosis,blocked=blocked,
                impact='采集独立估值核对和已验收股本观察，不重抓已有行情或财报。' if kind=='validation' else '只读取正式库新行情和财务并重算，不抓取外部数据。' if kind=='recalculate' else ('将重新获取所选范围的兼容估值输入并更新原记录；财报按完整报告采集。不会覆盖高优先级原始行情，执行前保留备份。' if kind=='regrab' and opts['source'] in ('tushare','akshare') else '采集验收后写入正式库；普通补齐仅新增或填空，来源冲突保留原值并记录待核对。'),
                source_scope='通达信按整日全市场包采集；持仓范围用于缺口判断。' if opts['source'] in ('auto','official','desktop') else '备用接口只处理所选股票和日期范围。')
