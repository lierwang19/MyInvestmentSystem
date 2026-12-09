#!/usr/bin/env python3
"""Exercise actual production routers in a network-isolated container with a user DB copy.

Never import main: its scheduler, poller and migrations must not run in this rehearsal.
"""
import argparse
import json
import logging
from pathlib import Path
import socket
import sqlite3
import threading
import tempfile
import time
import urllib.request
import urllib.error
import urllib.parse

from fastapi import FastAPI
import uvicorn
from web.backend.api import accounts_db,analysis,market_kline,stock_pool
from web.backend.config import USER_DB_PATH,MARKET_DB_PATH
from web.backend.services import production_market


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--report',type=Path,required=True);args=parser.parse_args()
    logging.disable(logging.WARNING)
    app=FastAPI()
    for router in (accounts_db.router,analysis.router,market_kline.router,stock_pool.router):app.include_router(router,prefix='/api')
    listener=socket.socket();listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(app,log_level='error',access_log=False,lifespan='off'))
    thread=threading.Thread(target=server.run,kwargs=dict(sockets=[listener]),daemon=True);thread.start()
    for _ in range(100):
        if server.started:break
        time.sleep(.05)
    def get(path):
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{port}'+path,timeout=120) as response:return response.status,json.load(response)
        except urllib.error.HTTPError as error:return error.code,json.load(error)
    report=dict(passed=False,network='none',production_user_database_written=False,charts=[],verified_holding_prices=0)
    try:
        status,data=get('/api/market/source-status');assert status==200 and data['data']['ready'];report['source']=data['data']
        for stock in ('600000.SH','000001.SZ','600097.SH','002241.SZ','601609.SH','301139.SZ','920002.BJ'):
            status,data=get('/api/stocks/kline/'+stock+'?days=252')
            assert status in (200,409),(stock,status,data)
            if status==200:assert data['metadata']['source']=='tdx_local' and data['metadata']['price_basis']=='qfq_affine'
            report['charts'].append(dict(stock=stock,http_status=status,count=data.get('count')))
        status,accounts=get('/api/accounts-db');assert status==200 and accounts['status']=='success'
        with sqlite3.connect(USER_DB_PATH) as conn:
            held=conn.execute('SELECT account_id,ts_code,quantity FROM holdings WHERE quantity>0').fetchall()
        supported=list(dict.fromkeys(code for _,code,_ in held if production_market.ordinary(code)))
        raw=production_market.raw_prices(supported)
        # Verify raw holding close independently against SQL in the official archive.
        with production_market.repository() as (repo,day,_):
            for stock in supported:
                candidates=[]
                for connection,table,priority in ((repo.history,'history_price',0),(repo.backup,'daily_price',1),(repo.official,'daily_price',2)):
                    if connection is None:continue
                    row=connection.execute(f'SELECT trade_date,close FROM {table} WHERE ts_code=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 1',(stock,day)).fetchone()
                    if row:candidates.append((row['trade_date'],priority,row['close']))
                expected_close=max(candidates)[2] if candidates else None
                assert expected_close is not None and abs(raw[stock]['price']-expected_close)<1e-8,stock
        nonordinary={code for _,code,_ in held if code not in raw}
        legacy={}
        with sqlite3.connect(Path(MARKET_DB_PATH).resolve().as_uri()+'?mode=ro',uri=True) as conn:
            for code in nonordinary:
                row=conn.execute('SELECT close FROM daily_price WHERE ts_code=? ORDER BY trade_date DESC LIMIT 1',(code,)).fetchone()
                legacy[code]=row[0] if row else 0
        expected={}
        for account,code,quantity in held:expected[account]=expected.get(account,0)+quantity*(raw[code]['price'] if code in raw else legacy[code])
        for account in accounts['data']:
            assert abs(account['holdings_value']-expected.get(account['id'],0))<.011,'Account market value mismatch'
        for account in dict.fromkeys(a for a,_,_ in held):
            status,data=get('/api/analysis/holdings/'+urllib.parse.quote(account,safe=''))
            assert status==200 and data['status']=='success',(status,str(data)[:500])
            for row in data['holdings']:
                code=row['ts_code']
                if code not in raw:continue
                assert abs(row['price']-raw[code]['price'])<.0051,'Analysis price differs from raw close'
                assert row['price_source'] in ('official','windows_history','windows_backup')
                report['verified_holding_prices']+=1
        status,data=get('/api/analysis/stock-pool');assert status==200 and data['status']=='success',(status,str(data)[:500])
        report.update(passed=True,account_count=len(accounts['data']),holding_rows=len(held),stock_pool_rows=len(data.get('data',[])))
        original_root=production_market.ROOT
        try:
            with tempfile.TemporaryDirectory() as directory:
                root=Path(directory);(root/'config').mkdir()
                config=production_market.policy();config['enabled']=False
                (root/'config/tdx_production.json').write_text(json.dumps(config))
                production_market.ROOT=root
                status,data=get('/api/market/source-status');assert status==200 and data['data']['enabled'] is False
                status,data=get('/api/stocks/kline/600000.SH?days=2');assert status==200 and data['status']=='success' and 'metadata' not in data
                status,data=get('/api/accounts-db');assert status==200 and data['status']=='success'
        finally:production_market.ROOT=original_root
        status,data=get('/api/market/source-status');assert status==200 and data['data']['ready']
        report['rollback_api_verified']=True
    finally:
        server.should_exit=True;thread.join(timeout=5)
        args.report.parent.mkdir(parents=True,exist_ok=True);args.report.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False))


if __name__=='__main__':main()
