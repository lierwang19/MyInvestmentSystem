from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.tests.test_market_store import PublicationTests
from scripts.etl.market_store import publish
from web.backend.services import data_center


class CanonicalReadTests(PublicationTests):
    def test_business_read_survives_staging_removal(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        import json,shutil
        from web.backend.services import production_market as market,current_pb
        (self.root/'config').mkdir()
        policy=dict(market.policy(),canonical_database=True)
        (self.root/'config/tdx_production.json').write_text(json.dumps(policy))
        (self.root/'config/current_pb.json').write_text(json.dumps(dict(schema_version=1,enabled=True)))
        shutil.copy(market.ROOT/'config/tdx_trading_calendar.json',self.root/'config/tdx_trading_calendar.json')
        publish(self.root,'2026-10-27')
        self.source.close()
        (self.root/'data/tdx_local').rename(self.root/'data/offline-staging')
        moment=datetime(2026,10,27,18,tzinfo=ZoneInfo('Asia/Shanghai'))
        with patch.object(market,'ROOT',self.root),patch.object(market,'sh_now',return_value=moment):
            self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['price'],10)
            self.assertEqual(current_pb.financials(['600000.SH'])['600000.SH']['pb_bvps'],8)
            self.assertEqual(market.kline('600000.SH',1)['data'][0]['close'],10)


class JobTests(unittest.TestCase):
    def test_active_request_is_not_duplicated_and_survives_reload(self):
        with tempfile.TemporaryDirectory() as name:
            first,created=data_center.enqueue(name,'official')
            second,created_again=data_center.enqueue(name,'desktop')
            self.assertTrue(created);self.assertFalse(created_again)
            self.assertEqual(first['id'],second['id'])
            self.assertEqual(data_center.jobs(name)[0]['kind'],'official')
            with self.assertRaises(ValueError):data_center.enqueue(name,'shell')
