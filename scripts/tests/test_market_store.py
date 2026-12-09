"""Canonical publication: acceptance, atomicity, idempotency and basis isolation."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.etl.market_store import publish, readonly
from scripts.etl.tdx_sync.shadow import ShadowStore


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        (self.root/'data/tdx_local/reports').mkdir(parents=True)
        self.db=self.root/'data/market.db'
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE daily_price(ts_code TEXT,close REAL)')
            conn.execute("INSERT INTO daily_price VALUES('600000.SH',7)")
        self.source=ShadowStore(self.root/'data/tdx_local/validation/market.db')
        self.source.replace('daily','20261027','daily-sha',[dict(ts_code='600000.SH',trade_date='2026-10-27',open=10,high=10,low=10,close=10,volume=100,amount=1000,status='traded')],dict(trade_date='2026-10-27'))
        self.source.replace('gbbq','current','actions',[],{})
        self.source.replace('financial','20260630','financial',[dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-20',bvps=8)],{})
        self.receipt=dict(schema_version=1,database_check='ok',as_of='2026-10-27',checked_at='2026-10-27T08:00:00+00:00',gbbq_sha256='actions',gbbq_reader_version=2,packages=[dict(source='financial',key='20260630',sha256='financial',reader_version=2)])
        self.save_receipt()
        self.run=self.root/'data/tdx_observation/runs/run-1';self.run.mkdir(parents=True)
        self.report=dict(database_check='ok',failures=[],not_ready=[],packages=[dict(source=r['source'],key=r['source_key'],sha256=r['sha256'],reader_version=r['reader_version']) for r in self.source.conn.execute('SELECT * FROM imports')])
        (self.run/'source-report.json').write_text(json.dumps(self.report))
        with sqlite3.connect(self.root/'data/tdx_observation/observation.sqlite') as conn:
            conn.execute('CREATE TABLE runs(output,target_date,channel,status,baseline,finished_at)')
            conn.execute('INSERT INTO runs VALUES(?,?,?,?,?,?)',(str(self.run),'2026-10-27','official','passed',0,'now'))

    def save_receipt(self):
        (self.root/'data/tdx_local/reports/current-financial.json').write_text(json.dumps(self.receipt))

    def tearDown(self):
        self.source.close();self.temp.cleanup()

    def test_publication_is_idempotent_and_does_not_mix_price_bases(self):
        result=publish(self.root,'2026-10-27')
        self.assertEqual(result['rows'],1)
        self.assertTrue(publish(self.root,'2026-10-27')['unchanged'])
        with readonly(self.db) as conn:
            self.assertEqual(conn.execute('SELECT close FROM market_raw_daily').fetchone()[0],10)
            self.assertEqual(conn.execute('SELECT close FROM daily_price').fetchone()[0],7)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM market_publications').fetchone()[0],1)
            self.assertEqual(json.loads(conn.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()[0]),self.receipt)

    def test_failed_run_cannot_publish(self):
        with sqlite3.connect(self.root/'data/tdx_observation/observation.sqlite') as conn:
            conn.execute("UPDATE runs SET status='failed'")
        with self.assertRaises(ValueError):publish(self.root,'2026-10-27')
        with readonly(self.db) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='market_raw_daily'").fetchone())

    def test_bad_financial_revision_cannot_replace_published_state(self):
        publish(self.root,'2026-10-27')
        self.receipt['packages'][0]['sha256']='tampered';self.save_receipt()
        with self.assertRaises(ValueError):publish(self.root,'2026-10-27',financial_only=True)
        with readonly(self.db) as conn:
            self.assertEqual(conn.execute('SELECT close FROM market_raw_daily').fetchone()[0],10)

    def test_bad_financial_receipt_does_not_block_accepted_prices(self):
        self.receipt['packages'][0]['sha256']='unpublished'
        self.save_receipt()
        publish(self.root,'2026-10-27')
        with readonly(self.db) as conn:
            self.assertEqual(conn.execute('SELECT close FROM market_raw_daily').fetchone()[0],10)
            self.assertIsNone(conn.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone())

    def test_history_never_overwrites_accepted_current_price(self):
        path=self.root/'data/tdx_local/history/history.sqlite';path.parent.mkdir()
        with sqlite3.connect(path) as conn:
            conn.execute('CREATE TABLE history_price(ts_code,trade_date,open,high,low,close,volume,amount)')
            conn.execute("INSERT INTO history_price VALUES('600000.SH','2026-10-27',5,5,5,5,100,500)")
        publish(self.root,'2026-10-27',include_history=True)
        with readonly(self.db) as conn:
            row=conn.execute('SELECT close,source FROM market_raw_daily').fetchone()
            self.assertEqual(tuple(row),(10,'official'))

    def test_financial_refresh_requires_matching_date(self):
        with self.assertRaises(ValueError):publish(self.root,'2026-10-28',financial_only=True)


if __name__=='__main__':unittest.main()
