"""Failure safety and financial visibility tests using disposable resources."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'etl'))
from tdx_sync.archive import ArchiveStore, protect_database, writer_lock
from tdx_sync.formats import parse_financial
from tdx_sync.shadow import ShadowStore


def zipped(name,blob):
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as z:
        z.writestr(name,blob)
    return out.getvalue()


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_download_revision_failure_cache_and_recovery(self):
        state={'body':zipped('test',b'first'),'etag':'"1"'}
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_GET(self):
                if self.headers.get('If-None-Match')==state['etag']:
                    self.send_response(304);self.end_headers();return
                self.send_response(200)
                self.send_header('Etag',state['etag'])
                self.send_header('Content-Length',str(len(state['body'])))
                self.end_headers();self.wfile.write(state['body'])
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        store=ArchiveStore(self.root,attempts=1,allow_http=True)
        url=f'http://127.0.0.1:{server.server_port}/test.zip'
        try:
            first=store.fetch('test','version',url)
            self.assertEqual(store.fetch('test','version',url)['transfer'],'not_modified')
            state.update(body=b'broken',etag='"2"')
            with self.assertRaises(RuntimeError):store.fetch('test','version',url)
            self.assertEqual(store.current('test','version')['sha256'],first['sha256'])
            state.update(body=zipped('test',b'second'))
            second=store.fetch('test','version',url)
            self.assertNotEqual(first['sha256'],second['sha256'])
            self.assertTrue((self.root/first['local_path']).exists())
            with self.assertRaises(RuntimeError):
                store.fetch('test','version',url,expected_md5='0'*32)
            (self.root/second['local_path']).write_bytes(b'corrupt')
            recovered=store.fetch('test','version',url)
            self.assertEqual(recovered['sha256'],second['sha256'])
            state['body']=zipped('test',b'third')  # Manifest revision despite unchanged ETag.
            revised=store.fetch('test','version',url,expected_md5=hashlib.md5(state['body']).hexdigest())
            self.assertNotEqual(revised['sha256'],second['sha256'])
            self.assertFalse(list((self.root/'staging').iterdir()))
        finally:
            store.close();server.shutdown();server.server_close();thread.join()

    def test_paths_and_concurrency(self):
        with self.assertRaises(ValueError):protect_database(Path(__file__).resolve().parents[2]/'data/market.db')
        original=self.root/'production.db';original.touch()
        linked=self.root/'linked.db';linked.hardlink_to(original)
        with patch('tdx_sync.archive.PRODUCTION_DBS',(original,)):
            with self.assertRaises(ValueError):protect_database(linked)
        with writer_lock(self.root):
            with self.assertRaises(RuntimeError):
                with writer_lock(self.root):pass
        store=ArchiveStore(self.root)
        try:
            with self.assertRaises(ValueError):store.fetch('test','..','https://example.com')
        finally:store.close()

    def test_financial_units_missing_conflicts_and_empty(self):
        def package(profits):
            width=584*4; count=len(profits); blob=bytearray(struct.pack('<hIHIII',1,20260630,count,0,width,0))
            for i in range(count):blob.extend(struct.pack('<6scI',b'600000',b'\0',20+11*count+i*width))
            for profit in profits:
                values=[0.0]*584;values[3]=12;values[237]=100;values[307]=profit;values[313]=260830
                blob.extend(struct.pack('<584f',*values))
            p=self.root/'financial.zip';p.write_bytes(zipped('gpcw20260630.dat',blob));return p
        rows,meta=parse_financial(package([10,10]),'20260630')
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['parent_profit_ttm'],100000)
        self.assertTrue(meta['issues'])
        self.assertEqual(parse_financial(package([10,11]),'20260630')[0],[])
        self.assertIsNone(parse_financial(package([float('nan')]),'20260630')[0][0]['parent_profit_ttm'])
        p=self.root/'empty.zip';p.write_bytes(zipped('gpcw20260630.dat',struct.pack('<hIHIII',1,20260630,0,0,0xfffffffc,0)))
        self.assertTrue(parse_financial(p,'20260630')[1]['empty'])

    def test_express_bvps_requires_visible_announcement(self):
        db=ShadowStore(self.root/'express.db')
        try:
            price=dict(ts_code='600000.SH',trade_date='2026-10-23',open=10,high=10,low=10,close=10,volume=1,amount=10,status='traded')
            db.replace('daily','20261023','p',[price],{'trade_date':'2026-10-23'})
            f=dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-30',
                   bvps=5,report_shares=100,parent_profit_ttm=200,parent_profit_ytd=100,
                   express_bvps=10,express_announce_date='2026-10-24')
            db.replace('financial','20260630','f',[f],{})
            self.assertEqual(db.valuation_candidates('2026-10-23')[0]['pb_latest_disclosed'],2)
            f['express_announce_date']='2026-10-22'
            db.replace('financial','20260630','g',[f],{})
            row=db.valuation_candidates('2026-10-23')[0]
            self.assertEqual(row['pb_latest_disclosed'],1)
            self.assertEqual(row['pb_report_bvps'],2)
            self.assertEqual(row['bvps_basis'],'express')
            f['express_announce_date']=None
            db.replace('financial','20260630','h',[f],{})
            self.assertEqual(db.valuation_candidates('2026-10-23')[0]['bvps_basis'],'formal_report')
        finally:db.close()

    def test_transactions_idempotence_visibility_and_revision(self):
        db=ShadowStore(self.root/'shadow.db')
        try:
            price=dict(ts_code='600000.SH',trade_date='2026-10-23',open=10,high=10,low=10,close=10,volume=1,amount=10,status='traded')
            self.assertTrue(db.replace('daily','20261023','a',[price],{'trade_date':'2026-10-23'}))
            self.assertFalse(db.replace('daily','20261023','a',[price],{}))
            with self.assertRaises(KeyError):db.replace('daily','20261023','b',[{}],{'trade_date':'2026-10-23'})
            self.assertEqual(db.conn.execute('SELECT close FROM daily_price').fetchone()[0],10)
            financial=[dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-30',bvps=5,report_shares=100,parent_profit_ttm=200,parent_profit_ytd=100),
                       dict(ts_code='600000.SH',period_end='2026-09-30',announce_date='2026-10-26',bvps=10,report_shares=100,parent_profit_ttm=100,parent_profit_ytd=50)]
            db.replace('financial','reports','c',financial,{})
            result=db.valuation_candidates('2026-10-23')
            self.assertEqual(result[0]['pb_report_bvps'],2)
            self.assertEqual(result[0]['pe_report_shares'],5)
            price['close']=11
            db.replace('daily','20261023','d',[price],{'trade_date':'2026-10-23'})
            self.assertEqual(db.conn.execute('SELECT count(*) FROM daily_price').fetchone()[0],1)
        finally:db.close()

if __name__=='__main__':unittest.main()
