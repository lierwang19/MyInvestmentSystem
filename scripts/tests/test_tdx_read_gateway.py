from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from scripts.etl.tdx_sync.repository import LocalRepository
from scripts.etl.tdx_sync.shadow import ShadowStore
from web.backend.services.local_market import LocalMarketAdapter
from web.backend.services.market_read_gateway import MarketReadGateway,PURPOSES


def policy(route):
    return dict(schema_version=1,production_writes=False,chart_price_basis='qfq_affine',routes=dict.fromkeys(PURPOSES,route))


class GatewayTests(unittest.TestCase):
    def test_routing_snapshot_rollback_and_no_automatic_fallback(self):
        legacy,local=Mock(),Mock()
        legacy.kline.return_value=dict(status='success',data=['legacy'])
        local.kline.return_value=dict(status='success',data=['local'])
        config=policy('legacy')
        original=MarketReadGateway(legacy,local,config)
        config['routes']['kline']='local'
        self.assertEqual(original.kline('600000.SH','20260107')['data'],['legacy'])
        candidate=MarketReadGateway(legacy,local,config)
        self.assertEqual(candidate.kline('600000.SH','20260107')['data'],['local'])
        local.kline.assert_called_once_with('600000.SH','20260107',252,price_basis='qfq_affine')
        local.kline.side_effect=ValueError('Unsupported corporate action')
        with self.assertRaises(ValueError):candidate.kline('600000.SH','20260107')
        self.assertEqual(legacy.kline.call_count,1)
        self.assertEqual(original.kline('600000.SH','20260107')['data'],['legacy'])
        with self.assertRaises(ValueError):MarketReadGateway(legacy,local,dict(config,production_writes=True))

    def test_last_raw_quote_keeps_date_and_missing_is_not_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            database=Path(directory)/'official.sqlite'
            store=ShadowStore(database)
            with store.conn:
                store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',('600000.SH','2026-01-05',10,10,10,10,100,1000))
            store.close()
            with LocalRepository(database) as repo:
                local=LocalMarketAdapter(repo)
                gateway=MarketReadGateway(Mock(),local,policy('local'))
                result=gateway.latest_prices(['600000.SH','000001.SZ'],'20260106')
                self.assertEqual(result['data']['600000.SH']['price'],10)
                self.assertEqual(result['data']['600000.SH']['price_date'],'2026-01-05')
                self.assertEqual(result['data']['600000.SH']['age_calendar_days'],1)
                self.assertFalse(result['data']['600000.SH']['is_exact_date'])
                self.assertEqual(result['missing'],['000001.SZ'])
                self.assertEqual(result['carried_forward'],['600000.SH'])
                self.assertEqual(result['status'],'warning')
                self.assertNotIn('000001.SZ',result['data'])
                self.assertEqual(result['metadata']['read_route'],'local')
