"""Exercise the isolated preview over real loopback HTTP using actual datasets."""
import argparse
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import build_opener,ProxyHandler


def verify(base,day,require_ui=False,require_current_pe=False,require_capital_exceptions=False):
    opener=build_opener(ProxyHandler({}))
    def get(path,**params):
        try:
            with opener.open(base+path+'?'+urlencode(params),timeout=30) as response:
                return response.status,json.load(response)
        except HTTPError as exc:return exc.code,json.loads(exc.read())
    report=dict(date=day,live_routes_changed=False,checks=[],stocks=[])
    code,health=get('/preview/health')
    report['checks'].append(dict(name='read_only_health',passed=code==200 and health['mode']=='read_only_preview' and health['dataset_files_present']))
    if require_ui:
        with opener.open(base+'/preview/ui/',timeout=10) as response:
            html=response.read().decode('utf-8')
            resources=re.findall(r'(?:src|href)="(/preview/ui/assets/[^\"]+)"',html)
            ui_ok=response.status==200 and 'id="app"' in html and bool(resources)
        for resource in resources:
            with opener.open(base+resource,timeout=10) as response:ui_ok=ui_ok and response.status==200 and bool(response.read())
        report['checks'].append(dict(name='standalone_ui_assets',passed=ui_ok,resources=resources))
    stocks=['600000.SH','000001.SZ','600150.SH','000623.SZ','601688.SH','603599.SH','601601.SH']
    for stock in stocks:
        raw_code,raw=get('/preview/stocks/kline/'+stock,as_of=day,price_basis='raw')
        qfq_code,qfq=get('/preview/stocks/kline/'+stock,as_of=day,price_basis='qfq_affine')
        latest_code,latest=get('/preview/stocks/latest',codes=stock,as_of=day)
        val_code,valuation=get('/preview/stocks/valuation/'+stock,as_of=day,days=1)
        passed=(raw_code==qfq_code==latest_code==val_code==200 and bool(raw['data'])
                and qfq['data'][-1]['close']==raw['data'][-1]['close']
                and latest['data'][stock]['price']==raw['data'][-1]['close']
                and latest['data'][stock]['price_basis']=='raw_close'
                and valuation['data'][-1]['pe'] is None and valuation['status']=='warning')
        report['stocks'].append(dict(ts_code=stock,passed=passed,count=raw.get('count'),
            raw_latest=latest,raw_last_bar=raw['data'][-1],qfq_last_bar=qfq['data'][-1],valuation=valuation))
        if require_current_pe:
            row=valuation['data'][-1]
            checked=valuation['metadata']['diagnostics'][-1].get('current_capital_check')
            report['checks'].append(dict(name='current_pe_candidate_'+stock,
                passed=bool(row.get('pe_candidate') and row['pe'] is None and checked and checked.get('dual_source_agreement'))))
    code,_=get('/preview/stocks/kline/600000.SH',as_of=day)
    report['checks'].append(dict(name='explicit_basis_required',passed=code==422))
    code,_=get('/preview/stocks/kline/00700.HK',as_of=day,price_basis='raw')
    report['checks'].append(dict(name='unsupported_market_rejected',passed=code==422))
    code,missing=get('/preview/stocks/latest',codes='600000.SH',as_of='19900101')
    report['checks'].append(dict(name='missing_price_not_zero',passed=code==200 and missing['missing']==['600000.SH'] and not missing['data']))
    if require_capital_exceptions:
        corroborated=['000430.SZ','000691.SZ','000697.SZ','000793.SZ','000908.SZ','000912.SZ','002200.SZ','600117.SH','600136.SH','600165.SH','600399.SH','600759.SH','603559.SH']
        for stock in corroborated:
            code,valuation=get('/preview/stocks/valuation/'+stock,as_of=day,days=1)
            diagnostic=valuation['metadata']['diagnostics'][-1]
            capital=diagnostic['current_capital_check']
            chart_code,_=get('/preview/stocks/kline/'+stock,as_of=day,price_basis='qfq_affine',days=10000)
            recent_code,_=get('/preview/stocks/kline/'+stock,as_of=day,price_basis='qfq_affine',days=2)
            passed=code==200 and capital['dual_source_agreement'] and bool(capital.get('special_capital_corroboration')) and chart_code==409 and recent_code==200
            report['checks'].append(dict(name='special_quantity_not_price_'+stock,passed=passed))
        for stock in ('002241.SZ','601609.SH'):
            code,valuation=get('/preview/stocks/valuation/'+stock,as_of=day,days=1)
            row=valuation['data'][-1];capital=valuation['metadata']['diagnostics'][-1]['current_capital_check']
            report['checks'].append(dict(name='stale_event_capital_stays_missing_'+stock,
                passed=code==200 and not capital['dual_source_agreement'] and row['pe_candidate'] is None and row['pe'] is None))
    report['passed']=all(r['passed'] for r in report['checks']+report['stocks'])
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base',default='http://127.0.0.1:18089')
    parser.add_argument('--date',required=True)
    parser.add_argument('--require-ui',action='store_true')
    parser.add_argument('--require-current-pe',action='store_true')
    parser.add_argument('--require-capital-exceptions',action='store_true')
    args=parser.parse_args();report=verify(args.base,args.date,args.require_ui,args.require_current_pe,args.require_capital_exceptions)
    print(json.dumps(report,ensure_ascii=False))
    raise SystemExit(0 if report['passed'] else 1)
