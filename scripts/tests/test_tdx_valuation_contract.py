import json
from pathlib import Path
import tempfile
import unittest

from scripts.etl.tdx_sync.repository import LocalRepository
from scripts.etl.tdx_sync.shadow import ShadowStore


class ValuationContractTests(unittest.TestCase):
    def test_raw_price_disclosure_and_report_shares_are_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory)/'official.sqlite'
            store = ShadowStore(database)
            financial = dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-30',
                             bvps=5, express_bvps=6, express_announce_date='2026-10-20',
                             report_shares=1000, parent_profit_ttm=200)
            store.replace('financial','20260630','sample',[financial],{})
            with store.conn:
                for date in ('2026-10-19','2026-10-20'):
                    store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)', ('600000.SH',date,12,13,11,12,100,1200))
            store.close()
            with LocalRepository(database) as repo:
                before = repo.valuation('600000.SH','20261019')
                after = repo.valuation('600000.SH','20261020')
                self.assertEqual(before['pb'], 2.4)
                self.assertEqual(after['pb'], 2)
                self.assertEqual(after['bvps_basis'], 'express')
                self.assertEqual(after['pe_report_shares'], 60)
                self.assertIsNone(after['pe_ttm'])
                self.assertIsNone(after['total_market_cap'])
                self.assertEqual(after['financial_provenance']['sha256'], 'sample')
                missing = repo.valuation('600000.SH','20261021')
                self.assertIsNone(missing['close'])
                self.assertIsNone(missing['pb'])
                self.assertIn('exact_date_price_missing', missing['missing_reasons'])
                future = repo.valuation('600000.SH','20260801')
                self.assertIn('disclosed_financial_report_missing',future['missing_reasons'])

    def test_loss_and_invalid_bvps_do_not_create_positive_ratios(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory)/'official.sqlite'
            store = ShadowStore(database)
            store.replace('financial','20260630','loss',[dict(ts_code='000001.SZ',period_end='2026-06-30',announce_date='2026-08-30',bvps=-1,parent_profit_ttm=-100,report_shares=1000)],{})
            with store.conn:
                store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)', ('000001.SZ','2026-10-20',12,13,11,12,100,1200))
            store.close()
            with LocalRepository(database) as repo:
                result = repo.valuation('000001.SZ','20261020')
                self.assertIsNone(result['pb'])
                self.assertIsNone(result['pe_report_shares'])
                self.assertIn('positive_ttm_profit_missing',result['missing_reasons'])
