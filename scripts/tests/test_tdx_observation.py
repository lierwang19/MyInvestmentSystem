"""Observation policy, calendar, retry statistics and pending-source isolation."""
from datetime import date,datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from tdx_observation import TradingCalendar,Ledger,plan,load_config,PROJECT,run_logged


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.config=json.loads((PROJECT/'config/tdx_observation.json').read_text())
        self.cal=TradingCalendar(PROJECT/self.config['calendar'])
        self.now=datetime(2026,10,27,18,tzinfo=ZoneInfo('Asia/Shanghai'))
    def tearDown(self):self.tmp.cleanup()
    def test_exchange_holidays_and_makeup_weekend(self):
        self.assertFalse(self.cal.is_session(date(2026,10,5)))
        self.assertFalse(self.cal.is_session(date(2026,10,10)))
        self.assertTrue(self.cal.is_session(date(2026,10,8)))
        with self.assertRaises(ValueError):self.cal.is_session(date(2027,1,4))
    def test_completed_date_respects_china_time_and_close(self):
        self.assertEqual(self.cal.latest_completed(datetime(2026,10,26,10,tzinfo=ZoneInfo('Asia/Shanghai'))),date(2026,10,23))
        self.assertEqual(self.cal.latest_completed(datetime(2026,10,26,17,tzinfo=ZoneInfo('Asia/Shanghai'))),date(2026,10,26))
    def test_gap_plan_excludes_holidays(self):
        cfg=dict(self.config,start_date='2026-09-30',official_root=str(self.root/'official'))
        p=plan(cfg,'official',date(2026,10,8))
        self.assertEqual(p['dates'],['20260930','20261008'])
    def test_policy_cannot_silently_switch_primary_or_write_production(self):
        cfg=dict(self.config,automatic_source_switch=True);path=self.root/'config.json';path.write_text(json.dumps(cfg))
        with self.assertRaises(ValueError):load_config(path)
    def test_rates_deduplicate_retries_and_exclude_baselines(self):
        ledger=Ledger(self.root/'ledger')
        try:
            ledger.start('failed','official','2026-10-27',self.root/'1',False)
            ledger.finish('failed','failed',False,10,0,{})
            ledger.start('retry','official','2026-10-27',self.root/'2',False)
            ledger.finish('retry','passed',True,20,5570,{})
            ledger.start('baseline','official','2026-10-26',self.root/'3',True)
            ledger.finish('baseline','passed',True,5,5570,{})
            m=ledger.summarize(self.config,self.now)['metrics']['official']
            self.assertEqual(m['attempts'],2);self.assertEqual(m['trading_days'],1)
            self.assertEqual(m['failed_attempts'],1);self.assertEqual(m['capture_success_rate'],1)
            self.assertEqual(m['first_attempt_validated_days'],0)
            self.assertEqual(m['first_attempt_validation_success_rate'],0)
            self.assertEqual(m['unassisted_validated_days'],1)
            with ledger.db:
                ledger.db.execute('INSERT INTO operator_events(created_at,target_date,channel,note) VALUES(?,?,?,?)',('2026-10-27T18:00:00+08:00','2026-10-27','official','manual retry'))
            assisted=ledger.summarize(self.config,self.now)['metrics']['official']
            self.assertEqual(assisted['assisted_validated_days'],1)
            self.assertEqual(assisted['unassisted_validated_days'],0)
        finally:ledger.close()
    def test_missing_scheduled_day_reduces_success_rate(self):
        ledger=Ledger(self.root/'missed')
        try:
            ledger.start('day1','desktop','2026-10-27',self.root/'day1',False)
            ledger.finish('day1','passed',True,15,5570,{})
            now=datetime(2026,10,28,18,tzinfo=ZoneInfo('Asia/Shanghai'))
            m=ledger.summarize(self.config,now)['metrics']['desktop']
            self.assertEqual(m['trading_days'],2);self.assertEqual(m['capture_success_rate'],.5)
            self.assertEqual(m['missing_days'],['2026-10-28'])
        finally:ledger.close()

    def test_p95_uses_nearest_rank(self):
        ledger=Ledger(self.root/'percentile')
        try:
            for index,(day,elapsed) in enumerate([('2026-10-27',10),('2026-10-28',20)]):
                ledger.start(str(index),'desktop',day,self.root/str(index),False)
                ledger.finish(str(index),'passed',True,elapsed,5570,{})
            now=datetime(2026,10,28,18,tzinfo=ZoneInfo('Asia/Shanghai'))
            self.assertEqual(ledger.summarize(self.config,now)['metrics']['desktop']['p95_seconds'],20)
        finally:ledger.close()

    def test_running_process_publishes_readable_progress(self):
        root=self.root/'live';root.mkdir();ledger=Ledger(root)
        cfg=json.loads(json.dumps(self.config));cfg['notifications']['enabled']=False
        try:
            ledger.start('live','desktop','2026-10-27',root,True)
            command=[sys.executable,'-u','-c','import json;print(json.dumps({"stage":"daily_status","Status":"123/9639"}))']
            result=run_logged(command,root,ledger,'live',cfg,'desktop','2026-10-27',True,10)
            self.assertEqual(result.returncode,0)
            status=ledger.summarize(cfg,self.now)['active_runs'][0]
            self.assertEqual(status['message'],'123/9639')
        finally:ledger.close()

    def test_desktop_pending_is_not_mislabeled_as_capture_failure(self):
        ledger=Ledger(self.root/'pending')
        try:
            ledger.start('desktop','desktop','2026-10-27',self.root/'capture',False)
            ledger.finish('desktop','pending_comparison',True,15,5570,{})
            r=ledger.summarize(self.config,self.now);m=r['metrics']['desktop']
            self.assertEqual(m['capture_success_rate'],1);self.assertEqual(m['validation_success_rate'],0)
            self.assertEqual(m['pending_days'],1);self.assertTrue(r['alerts'])
        finally:ledger.close()

if __name__=='__main__':unittest.main()
