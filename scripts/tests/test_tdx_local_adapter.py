from pathlib import Path
import tempfile
import unittest

from scripts.etl.tdx_sync.repository import LocalRepository
from scripts.etl.tdx_sync.shadow import ShadowStore
from web.backend.services.local_market import LocalMarketAdapter


class AdapterTests(unittest.TestCase):
    def _reference(self, category):
        with tempfile.TemporaryDirectory() as directory:
            database=Path(directory)/'official.sqlite'
            store=ShadowStore(database)
            for day,close in (('2005-01-05',2),('2006-01-05',3),('2024-01-05',10),('2026-01-05',9)):
                store.replace('daily',day,day,[dict(ts_code='600000.SH',trade_date=day,open=close,high=close,low=close,close=close,volume=100,amount=1000,status='traded')],dict(trade_date=day))
            store.replace('gbbq','current','event',[dict(ts_code='600000.SH',event_date='2006-01-05',category=category,value1=0,value2=0,value3=0,value4=0)],{})
            store.close()
            with LocalRepository(database) as repo:
                return LocalMarketAdapter(repo).reference_metrics('600000.SH','20260105')['data']

    def test_old_special_action_does_not_erase_recent_lows(self):
        for category in (11,15):
            with self.subTest(category=category):
                data=self._reference(category)
                self.assertEqual(data['low_252d'],9)
                self.assertEqual(data['low_756d'],9)
                self.assertIsNone(data['low_all'])
                self.assertEqual(set(data['reference_errors']),{'low_all'})
                self.assertIn('2006-01-05',data['reference_errors']['low_all'])

    def test_category12_non_tradable_shrink_is_noop_for_lows(self):
        data=self._reference(12)
        self.assertEqual(data['low_252d'],9)
        self.assertEqual(data['low_756d'],9)
        self.assertEqual(data['low_all'],2)
        self.assertEqual(data['reference_errors'],{})

    def test_existing_chart_contract_and_explicit_basis(self):
        with tempfile.TemporaryDirectory() as directory:
            database=Path(directory)/'official.sqlite'
            store=ShadowStore(database)
            for day,close in (('2026-01-05',10),('2026-01-07',9)):
                store.replace('daily',day,day,[dict(ts_code='600000.SH',trade_date=day,open=close,high=close,low=close,close=close,volume=100,amount=1000,status='traded')],dict(trade_date=day))
            store.replace('gbbq','current','event',[dict(ts_code='600000.SH',event_date='2026-01-07',category=1,value1=10,value2=0,value3=0,value4=0)],{})
            store.close()
            with LocalRepository(database) as repo:
                adapter=LocalMarketAdapter(repo)
                raw=adapter.kline(' 600000.sh ','20260107',2,price_basis='raw')
                adjusted=adapter.kline('600000.SH','20260107',2,price_basis='qfq_affine')
                self.assertEqual([r['close'] for r in raw['data']],[10,9])
                self.assertEqual([r['close'] for r in adjusted['data']],[9,9])
                metrics=adapter.reference_metrics('600000.SH','20260107')
                self.assertEqual(metrics['data']['latest'],9)
                self.assertEqual(metrics['data']['prev_close_raw'],10)
                self.assertEqual(metrics['data']['pct_chg'],0)
                self.assertEqual(metrics['data']['low_252d'],9)
                self.assertEqual(metrics['metadata']['latest_basis'],'raw_close')
                self.assertEqual(set(raw['data'][0]),{'date','open','high','low','close','volume'})
                self.assertEqual(adapter.kline('600000.SH','20260107',1,price_basis='raw')['count'],1)
                self.assertEqual(adapter.kline('600000.SH','20260106',1,price_basis='raw')['metadata']['latest_trade_date'],'2026-01-05')
                valuation=adapter.valuation('600000.SH','20260107',2)
                self.assertEqual(valuation['status'],'warning')
                self.assertEqual([r['close'] for r in valuation['data']],[10,9])
                self.assertTrue(all(r['pe'] is None for r in valuation['data']))
                with self.assertRaises(ValueError):adapter.kline('600000.SH','20260107',-1,price_basis='raw')
                with self.assertRaises(ValueError):adapter.kline('600000.SH','20260107',price_basis='qfq')
                with self.assertRaises(ValueError):adapter.kline('00700.HK','20260107',price_basis='raw')
                with self.assertRaises(TypeError):adapter.kline('600000.SH','20260107')
