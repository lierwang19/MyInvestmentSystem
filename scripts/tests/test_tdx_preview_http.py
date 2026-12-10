"""Real loopback HTTP tests, run inside the existing Linux backend image."""
import hashlib
import json
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import build_opener,ProxyHandler

import uvicorn
from scripts.etl.tdx_sync.shadow import ShadowStore
from web.backend.local_data_preview import create_app


class PreviewHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.database=Path(cls.tmp.name)/'official.sqlite'
        store=ShadowStore(cls.database)
        for day,close in (('2026-01-05',10),('2026-01-07',9)):
            store.replace('daily',day,day,[dict(ts_code='600000.SH',trade_date=day,open=close,high=close,low=close,close=close,volume=100,amount=1000,status='traded')],dict(trade_date=day))
        store.replace('gbbq','current','action',[dict(ts_code='600000.SH',event_date='2026-01-07',category=1,value1=10,value2=0,value3=0,value4=0),
            dict(ts_code='000001.SZ',event_date='2026-01-07',category=11,value1=0,value2=0,value3=0,value4=0)],{})
        with store.conn:
            store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',('000001.SZ','2026-01-05',10,10,10,10,100,1000))
            store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',('000001.SZ','2026-01-07',10,10,10,10,100,1000))
        store.close()
        cls.initial_hash=hashlib.sha256(cls.database.read_bytes()).hexdigest()
        ui=Path(cls.tmp.name)/'ui';(ui/'assets').mkdir(parents=True)
        (ui/'tdx-preview.html').write_text('<div id="app"></div><script src="/preview/ui/assets/test.js"></script>')
        (ui/'assets/test.js').write_text('window.previewReady=true')
        cls.sock=socket.socket();cls.sock.bind(('127.0.0.1',0));cls.sock.listen(128)
        cls.url='http://127.0.0.1:'+str(cls.sock.getsockname()[1])
        cls.server=uvicorn.Server(uvicorn.Config(create_app(cls.database,ui_directory=ui),log_level='error',lifespan='off'))
        cls.thread=threading.Thread(target=cls.server.run,kwargs=dict(sockets=[cls.sock]),daemon=True)
        cls.thread.start()
        deadline=time.monotonic()+10
        while not cls.server.started and cls.thread.is_alive() and time.monotonic()<deadline:time.sleep(.01)
        if not cls.server.started:raise RuntimeError('HTTP preview failed to start')

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit=True;cls.thread.join(10);cls.sock.close()
        if cls.thread.is_alive():raise RuntimeError('HTTP preview did not stop')
        if hashlib.sha256(cls.database.read_bytes()).hexdigest()!=cls.initial_hash:
            raise AssertionError('HTTP reads changed the database')
        cls.tmp.cleanup()

    def get(self,path):
        opener=build_opener(ProxyHandler({}))
        try:
            with opener.open(self.url+path,timeout=10) as response:return response.status,json.load(response)
        except HTTPError as exc:return exc.code,json.loads(exc.read())

    def test_raw_adjusted_and_existing_chart_fields(self):
        raw=self.get('/preview/stocks/kline/600000.SH?as_of=20260107&price_basis=raw')
        adjusted=self.get('/preview/stocks/kline/600000.SH?as_of=20260107&price_basis=qfq_affine')
        self.assertEqual(raw[0],200);self.assertEqual(adjusted[0],200)
        self.assertEqual([r['close'] for r in raw[1]['data']],[10,9])
        self.assertEqual([r['close'] for r in adjusted[1]['data']],[9,9])
        self.assertEqual(set(raw[1]['data'][0]),{'date','open','high','low','close','volume'})

    def test_ui_and_assets_are_served_from_preview_namespace(self):
        opener=build_opener(ProxyHandler({}))
        with opener.open(self.url+'/preview/ui/',timeout=10) as response:
            self.assertIn('id="app"',response.read().decode())
        with opener.open(self.url+'/preview/ui/assets/test.js',timeout=10) as response:
            self.assertEqual(response.read().decode(),'window.previewReady=true')

    def test_input_validation_and_unsupported_market(self):
        for path in ('/preview/stocks/kline/600000.SH?as_of=20260107',
                     '/preview/stocks/kline/600000.SH?as_of=20260107&price_basis=qfq',
                     '/preview/stocks/kline/600000.SH?as_of=20260107&price_basis=raw&days=-1',
                     '/preview/stocks/kline/00700.HK?as_of=20260107&price_basis=raw',
                     '/preview/stocks/latest?codes=600000.SH&as_of=bad'):
            self.assertEqual(self.get(path)[0],422,path)

    def test_carried_quote_and_missing_are_explicit(self):
        code,result=self.get('/preview/stocks/latest?codes=600000.SH,600001.SH&as_of=20260106')
        self.assertEqual(code,200);self.assertEqual(result['status'],'warning')
        self.assertEqual(result['data']['600000.SH']['price'],10)
        self.assertEqual(result['carried_forward'],['600000.SH'])
        self.assertEqual(result['missing'],['600001.SH'])

    def test_formal_pe_stays_missing_and_reference_excludes_cash_drop(self):
        code,result=self.get('/preview/stocks/valuation/600000.SH?as_of=20260107')
        self.assertEqual(code,200);self.assertTrue(all(r['pe'] is None for r in result['data']))
        self.assertEqual(result['status'],'warning')
        code,result=self.get('/preview/stocks/reference/600000.SH?as_of=20260107')
        self.assertEqual(code,200);self.assertEqual(result['data']['pct_chg'],0)

    def test_unsupported_action_does_not_fall_back(self):
        self.assertEqual(self.get('/preview/stocks/kline/000001.SZ?as_of=20260107&price_basis=qfq_affine')[0],409)

    def test_missing_database_is_503_without_internal_path(self):
        backup=self.database.with_suffix('.backup')
        self.database.rename(backup)
        try:
            code,result=self.get('/preview/stocks/latest?codes=600000.SH&as_of=20260107')
            self.assertEqual(code,503)
            self.assertNotIn(str(self.database),json.dumps(result))
        finally:backup.rename(self.database)
