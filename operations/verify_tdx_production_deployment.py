#!/usr/bin/env python3
"""Read-only HTTP/deployment verification without printing account or credential data."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import urllib.request
import urllib.parse

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--base-url',default='http://127.0.0.1:8080');parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    def blob(path):
        with urllib.request.urlopen(args.base_url+path,timeout=120) as response:return response.read()
    def get(path):return json.loads(blob(path))
    def db(path):return closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True))
    source=get('/api/market/source-status')['data']
    assert source['enabled'] and source['ready'] and source['primary']=='official'
    report=dict(passed=False,source=source,charts=[],holding_prices_verified=0)
    for stock in ('600000.SH','000001.SZ','600097.SH','002241.SZ','601609.SH','301139.SZ','920002.BJ'):
        value=get('/api/stocks/kline/'+stock+'?days=252')
        assert value['status']=='success' and value['metadata']['production_accepted']
        assert value['metadata']['price_basis']=='qfq_affine'
        assert value['data'][-1]['date']<=source['as_of']
        report['charts'].append(dict(stock=stock,count=value['count'],last_date=value['data'][-1]['date']))
    assert get('/api/stocks/valuation/600000.SH?days=5')['metadata']['source']=='legacy'
    accounts=get('/api/accounts-db');assert accounts['status']=='success'
    with db(ROOT/'data/user_data.db') as conn:
        holdings=conn.execute('SELECT account_id,ts_code,quantity FROM holdings WHERE quantity>0').fetchall()
    expected={}
    with db(ROOT/'data/tdx_local/validation/market.db') as official,db(ROOT/'data/tdx_local/history/history.sqlite') as history,db(ROOT/'data/market.db') as legacy:
        for _,code,_ in holdings:
            if code in expected:continue
            # Same ordinary A-share scope as production; preserve other markets.
            suffix=code.rsplit('.',1)
            ordinary=len(suffix)==2 and ((suffix[1]=='SH' and suffix[0].startswith(('60','68'))) or (suffix[1]=='SZ' and suffix[0].startswith(('00','30'))) or (suffix[1]=='BJ' and suffix[0].startswith(('43','83','87','92'))))
            candidates=[]
            if ordinary:
                for conn,table,priority in ((history,'history_price',0),(official,'daily_price',1)):
                    row=conn.execute(f'SELECT trade_date,close FROM {table} WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 1',(code,source['as_of'])).fetchone()
                    if row:candidates.append((row[0],priority,row[1]))
            else:
                row=legacy.execute('SELECT trade_date,close FROM daily_price WHERE ts_code=? ORDER BY trade_date DESC LIMIT 1',(code,)).fetchone()
                if row:candidates.append((row[0],0,row[1]))
            expected[code]=(max(candidates)[2] if candidates else 0,ordinary)
    codes=','.join(expected)
    quotes=get('/api/quotes/realtime?codes='+urllib.parse.quote(codes,safe=''))['data']
    for code,quote in quotes.items():
        if code in expected and quote.get('price',0)>0:
            expected[code]=(quote['price'],expected[code][1])
    accounts=get('/api/accounts-db')
    quotes_after=get('/api/quotes/realtime?codes='+urllib.parse.quote(codes,safe=''))['data']
    stable=all(quotes.get(code,{}).get('price')==quotes_after.get(code,{}).get('price') for code in expected)
    report['account_quote_snapshot_stable']=stable
    totals={}
    for account,code,quantity in holdings:totals[account]=totals.get(account,0)+quantity*expected[code][0]
    for account in accounts['data']:
        if stable:
            assert abs(account['holdings_value']-totals.get(account['id'],0))<.011,'Account display valuation mismatch'
    for account in dict.fromkeys(a for a,_,_ in holdings):
        before=get('/api/quotes/realtime?codes='+urllib.parse.quote(codes,safe=''))['data']
        value=get('/api/analysis/holdings/'+urllib.parse.quote(account,safe=''))
        after=get('/api/quotes/realtime?codes='+urllib.parse.quote(codes,safe=''))['data']
        assert value['status']=='success'
        for row in value['holdings']:
            if row['ts_code'] not in expected or not expected[row['ts_code']][1]:continue
            code=row['ts_code'];a=before.get(code,{}).get('price');b=after.get(code,{}).get('price')
            if a and a==b:
                assert abs(row['price']-a)<.0051
                assert row['price_source']=='realtime'
            elif not a and not b:
                assert row['price_source'] in ('official','windows_history','windows_backup','legacy')
            assert abs(row['market_value']-row['price']*row['quantity'])<.011
            report['holding_prices_verified']+=1
    index=(ROOT/'web/frontend/dist/index.html').read_bytes();assert blob('/')==index
    panel=next((ROOT/'web/frontend/dist/assets').glob('OpsSettings-*.js'))
    assert blob('/assets/'+panel.name)==panel.read_bytes()
    assert '实际行情数据源' in panel.read_text()
    report['frontend_bundle_sha256']=hashlib.sha256(index).hexdigest()
    containers=json.loads(subprocess.check_output(['docker','inspect','invest_backend','invest_frontend']))
    report['containers']=[dict(name=c['Name'],image=c['Config']['Image'],image_id=c['Image'],health=c['State'].get('Health',{}).get('Status'),revision=c['Config'].get('Labels',{}).get('org.opencontainers.image.revision')) for c in containers]
    assert all(c['health']=='healthy' for c in report['containers'])
    report.update(passed=True,account_count=len(accounts['data']),holding_rows=len(holdings))
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
