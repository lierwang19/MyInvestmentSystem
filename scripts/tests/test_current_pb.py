from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.etl.tdx_sync.shadow import ShadowStore
from web.backend.services import current_pb as pb, production_market as market


class CurrentPBTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        (self.root/'config').mkdir()
        shutil.copyfile(market.ROOT/'config/tdx_trading_calendar.json',self.root/'config/tdx_trading_calendar.json')
        (self.root/'config/tdx_production.json').write_text(json.dumps(dict(market.policy(),canonical_database=False)))
        self.config=dict(schema_version=1,enabled=True,database='data/financial/market.db',receipt='data/financial/receipt.json')
        (self.root/'config/current_pb.json').write_text(json.dumps(self.config))
        self.store=ShadowStore(self.root/self.config['database'])
        self.financial=dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-20',
                            bvps=10,express_bvps=0,express_announce_date=None)
        self.store.replace('financial','20260630','financial-v1',[self.financial],{})
        self.store.replace('gbbq','current','actions-v1',[],{})
        self.receipt=dict(schema_version=1,checked_at='2026-10-28T06:00:00+00:00',as_of='2026-10-28',
                          database_check='ok',gbbq_sha256='actions-v1',
                          packages=[dict(source='financial',key='20260630',sha256='financial-v1')])
        self.save_receipt()
        self.patches=[patch.object(market,'ROOT',self.root),patch.object(market,'sh_now',return_value=datetime(2026,10,28,15,tzinfo=ZoneInfo('Asia/Shanghai')))]
        for p in self.patches:p.start()

    def tearDown(self):
        for p in reversed(self.patches):p.stop()
        self.store.close();self.tmp.cleanup()

    def save_receipt(self):
        (self.root/self.config['receipt']).write_text(json.dumps(self.receipt))

    def test_live_price_uses_new_report_and_emits_provenance(self):
        row=pb.financials(['600000.SH'])['600000.SH']
        quote=dict(price=12,pb_reference=1.2,source='tencent_a',quote_time='20261028145900')
        result=pb.evaluate(row,12,quote)
        self.assertEqual(result['pb'],1.2)
        self.assertEqual(result['pb_package_sha256'],'financial-v1')
        self.assertEqual(pb.evaluate(row,15,dict(quote,price=15,pb_reference=1.5))['pb'],1.5)

    def test_future_disclosure_is_invisible_and_invalid_latest_never_uses_old_bvps(self):
        newer=dict(self.financial,period_end='2026-09-30',announce_date='2026-10-29',bvps=5)
        self.store.replace('financial','20260930','financial-v2',[newer],{})
        self.receipt['packages'].append(dict(source='financial',key='20260930',sha256='financial-v2'));self.save_receipt()
        self.assertEqual(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'],10)
        newer.update(announce_date='2026-10-28',bvps=-1)
        self.store.replace('financial','20260930','financial-v2b',[newer],{})
        self.receipt['packages'][-1]['sha256']='financial-v2b';self.save_receipt()
        row=pb.financials(['600000.SH'])['600000.SH']
        self.assertIsNone(row['pb_bvps']);self.assertEqual(row['pb_warning'],'positive_bvps_missing')

    def test_receipt_staleness_and_unpublished_revisions_cannot_use_legacy(self):
        self.receipt['checked_at']='2026-10-26T10:00:00+00:00';self.save_receipt()
        self.assertIsNone(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'])
        self.receipt['checked_at']='2026-10-28T06:00:00+00:00';self.save_receipt()
        self.store.replace('financial','20260630','unpublished',[self.financial],{})
        self.assertIsNone(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'])

    def test_cash_bonus_and_rights_adjustments_after_disclosure(self):
        events=[dict(ts_code='600000.SH',event_date='2026-10-15',category=1,
                     value1=2.65,value2=0,value3=0,value4=0,problem=None)]
        self.store.replace('gbbq','current','actions-v2',events,{})
        self.receipt['gbbq_sha256']='actions-v2';self.save_receipt()
        row=pb.financials(['600000.SH'])['600000.SH']
        self.assertEqual(row['pb_report_bvps'],10)
        self.assertAlmostEqual(row['pb_bvps'],9.735)
        events[0].update(value1=0,value2=4,value3=2,value4=1)
        self.store.replace('gbbq','current','actions-v3',events,{})
        self.receipt['gbbq_sha256']='actions-v3';self.save_receipt()
        self.assertAlmostEqual(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'],104/13)

    def test_pre_disclosure_event_does_not_adjust_report_twice(self):
        event=dict(ts_code='600000.SH',event_date='2026-08-10',category=1,value1=10,value2=0,value3=0,value4=0)
        self.store.replace('gbbq','current','early',[event],{});self.receipt['gbbq_sha256']='early';self.save_receipt()
        self.assertEqual(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'],10)

    def test_unsupported_capital_event_and_broker_basis_mismatch_are_explicit_nulls(self):
        row=pb.financials(['600000.SH'])['600000.SH']
        quote=dict(price=12,pb_reference=2,source='tencent_a',quote_time='20261028145900')
        self.assertEqual(pb.evaluate(row,12,quote)['pb_warning'],'independent_pb_basis_mismatch')
        self.assertIsNone(pb.evaluate(row,12,quote)['pb'])
        self.assertEqual(pb.evaluate(row,12,{})['pb_warning'],'independent_pb_reference_unavailable')
        event=dict(ts_code='600000.SH',event_date='2026-10-15',category=15)
        self.store.replace('gbbq','current','unsupported',[event],{});self.receipt['gbbq_sha256']='unsupported';self.save_receipt()
        self.assertIsNone(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'])

    def test_express_disclosure_dates_and_policy_rollback(self):
        self.financial.update(express_bvps=12,express_announce_date='2026-10-28')
        self.store.replace('financial','20260630','express-v2',[self.financial],{})
        self.receipt['packages'][0]['sha256']='express-v2';self.save_receipt()
        self.assertEqual(pb.financials(['600000.SH'])['600000.SH']['pb_bvps'],12)
        self.config['enabled']=False;(self.root/'config/current_pb.json').write_text(json.dumps(self.config))
        self.assertEqual(pb.financials(['600000.SH']),{})

    def test_conflicting_newer_report_cannot_silently_fall_back_to_older_report(self):
        self.store.replace('financial','20260930','conflict',[],dict(issues=[dict(ts_code='600000.SH',type='conflicting_financial_core')]))
        self.receipt['packages'].append(dict(source='financial',key='20260930',sha256='conflict'));self.save_receipt()
        row=pb.financials(['600000.SH'])['600000.SH']
        self.assertIsNone(row['pb_bvps']);self.assertEqual(row['pb_warning'],'financial_record_quarantined')

    def test_financial_only_refresh_publishes_complete_receipt_and_keeps_failed_receipt(self):
        import argparse
        import contextlib
        import io
        from scripts.etl.tdx_sync import sync_official
        root=self.root/'refresh';store=ShadowStore(root/'validation/market.db')
        store.replace('gbbq','current','retained-actions',[],{});store.close()
        (root/'index.txt').write_text('fixture')
        calls=[];fail=[False]
        class Archive:
            def __init__(self,*a,**k):pass
            def close(self):pass
            def fetch(self,source,key,*args,**kwargs):
                calls.append((source,key))
                if fail[0] and source=='financial':raise sync_official.DownloadNotReady('outage')
                return dict(sha256='f'*64,local_path='index.txt',transfer='downloaded')
        args=argparse.Namespace(root=root,start='20261028',end='20261028',proxy=None,offline=False,
            recheck_all=False,dates=None,financial_since='20260630',financial_only=True)
        index={'20260630':dict(filename='gpcw20260630.zip',md5='a'*32,bytes=100)}
        with patch.object(sync_official,'ArchiveStore',Archive), \
             patch.object(sync_official,'parse_financial_index',return_value=index), \
             patch.object(sync_official,'parse_financial',return_value=([self.financial],{})),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(sync_official.run(args),0)
            published=(root/'reports/current-financial.json').read_bytes()
            self.assertEqual(json.loads(published)['gbbq_sha256'],'retained-actions')
            self.assertEqual(calls,[('financial_index','listing'),('financial','20260630')])
            fail[0]=True
            self.assertEqual(sync_official.run(args),1)
            self.assertEqual((root/'reports/current-financial.json').read_bytes(),published)


if __name__=='__main__':unittest.main()
