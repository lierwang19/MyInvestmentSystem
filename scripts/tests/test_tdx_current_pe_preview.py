from pathlib import Path
import tempfile
import unittest

from scripts.etl.tdx_sync.repository import LocalRepository
from scripts.etl.tdx_sync.shadow import ShadowStore
from web.backend.services.local_market import LocalMarketAdapter


class CurrentPEPreviewTests(unittest.TestCase):
    def test_candidate_is_current_day_only_and_formal_pe_is_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            database=Path(directory)/'official.sqlite'
            store=ShadowStore(database)
            for day in ('2026-10-26','2026-10-27'):
                with store.conn:
                    store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',('600000.SH',day,10,10,10,10,100,1000))
            store.replace('financial','20260630','financial',[dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-30',bvps=5,parent_profit_ttm=100,report_shares=1000)],{})
            store.close()
            calls=[]
            def lookup(stock,day):
                calls.append((stock,day))
                return dict(dual_source_agreement=True,event_total_shares='1200')
            with LocalRepository(database) as repo:
                result=LocalMarketAdapter(repo,lookup).valuation('600000.SH','20261027',2)
                self.assertEqual([r['pe_candidate'] for r in result['data']],[None,120])
                self.assertTrue(all(r['pe'] is None for r in result['data']))
                self.assertEqual(calls,[('600000.SH','2026-10-27')])
                self.assertFalse(result['metadata']['production_accepted'])
                def failed(stock,day):raise OSError('private local path')
                unavailable=LocalMarketAdapter(repo,failed).valuation('600000.SH','20261027',1)
                self.assertIsNone(unavailable['data'][0]['pe_candidate'])
                self.assertNotIn('private local path',str(unavailable))
