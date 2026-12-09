import unittest
import json
import sqlite3
import tempfile
from pathlib import Path
from scripts.etl.tdx_sync.capital_review import review_capital,capital_databases


class CapitalReviewTests(unittest.TestCase):
    def setUp(self):
        self.cache=dict(ts_code='600000.SH',captured_at='2026-10-27T16:00:00+08:00',cache_updated='2026-06-30',total_shares='100000000')
        self.event=dict(ts_code='600000.SH',event_date='2026-06-30',category=5,value1=9000,value2=10000,value3=9000,value4=10000)
        self.checked='2026-10-27T16:30:00+08:00'

    def review(self,events=None,cache=None,day='20261027'):
        return review_capital(events or [self.event],cache or self.cache,day,self.checked)

    def test_agreement_does_not_grant_production_or_historical_acceptance(self):
        result=self.review()
        self.assertTrue(result['dual_source_agreement'])
        self.assertFalse(result['production_accepted'])
        self.assertFalse(result['effective_date_verified'])
        self.assertEqual(result['event_total_shares'],'100000000')

    def test_current_snapshot_cannot_fill_previous_day_or_preclose(self):
        self.assertIn('same_day_post_close_cache_required',self.review(day='20261026')['reasons'])
        self.assertIn('same_day_post_close_cache_required',self.review(cache=dict(self.cache,captured_at='2026-10-27T14:59:59+08:00'))['reasons'])

    def test_new_distribution_and_unsupported_changes_are_blocked(self):
        bonus=dict(self.event,event_date='2026-10-20',category=1,value3=1,value4=0)
        self.assertIn('stock_distribution_after_capital_event',self.review([self.event,bonus])['reasons'])
        split=dict(self.event,event_date='2026-10-20',category=11)
        self.assertIn('unresolved_special_capital_action',self.review([self.event,split])['reasons'])

    def test_conflicting_post_capital_and_large_cache_difference_are_blocked(self):
        other=dict(self.event,category=2,value4=10001)
        self.assertIn('same_day_capital_events_conflict',self.review([self.event,other])['reasons'])
        self.assertIn('event_cache_total_shares_differ',self.review(cache=dict(self.cache,total_shares='120000000'))['reasons'])

    def test_future_event_and_warrant_values_are_not_total_capital(self):
        future=dict(self.event,event_date='2026-10-28',value4=99999)
        warrant=dict(self.event,event_date='2026-10-20',category=13,value4=99999)
        self.assertTrue(self.review([self.event,future,warrant])['dual_source_agreement'])
        self.assertIn('capital_stock_mismatch',self.review([dict(self.event,ts_code='000001.SZ')])['reasons'])

    def test_completed_run_capital_is_discovered_without_rewriting_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with sqlite3.connect(root/'observation.sqlite') as conn:
                conn.execute('CREATE TABLE runs(id TEXT,channel TEXT,target_date TEXT,baseline INTEGER,status TEXT,started_at TEXT)')
                conn.executemany('INSERT INTO runs VALUES(?,?,?,?,?,?)',[
                    ('desktop-ok','desktop','2026-10-27',0,'failed','2026-10-27T17:00:00'),
                    ('desktop-live','desktop','2026-10-27',0,'running','2026-10-27T18:00:00'),
                    ('desktop-baseline','desktop','2026-10-27',1,'passed','2026-10-27T16:00:00'),
                    ('../../outside','desktop','2026-10-27',0,'failed','2026-10-27T19:00:00')])
            for identity in ('desktop-ok','desktop-live','desktop-baseline'):
                folder=root/'runs'/identity
                (folder/'validation').mkdir(parents=True)
                (folder/'run.json').write_text(json.dumps(dict(capital=dict(status='observed'))))
                (folder/'validation/capital.sqlite').touch()
            paths=capital_databases(root/'manual.sqlite',root,'20261027')
            self.assertEqual(paths,[root/'manual.sqlite',root/'runs/desktop-ok/validation/capital.sqlite'])

    def test_category15_current_quantity_requires_all_corroboration(self):
        event=dict(self.event,category=9)
        special=dict(self.event,category=15,value4=0)
        report=dict(ts_code='600000.SH',period_end='2026-09-30',announce_date='2026-10-20',report_shares=100000000)
        result=review_capital([event,special],self.cache,'20261027',self.checked,report)
        self.assertTrue(result['dual_source_agreement'])
        self.assertEqual(result['special_capital_corroboration'][0]['category'],15)
        self.assertFalse(result['effective_date_verified'])
        for changed in (None,dict(report,announce_date='2026-10-28'),dict(report,period_end='2026-03-31'),dict(report,report_shares=110000000)):
            self.assertFalse(review_capital([event,special],self.cache,'20261027',self.checked,changed)['dual_source_agreement'])
        self.assertFalse(review_capital([event,dict(special,event_date='2026-07-01')],self.cache,'20261027',self.checked,report)['dual_source_agreement'])

    def test_official_gbbq_checked_next_morning_is_accepted_while_preclose_is_rejected(self):
        # Event-dated official gbbq checked the next morning (e.g. weekend/next-day run) is valid for day's close
        next_morning = '2026-10-28T10:35:00+08:00'
        res_ok = review_capital([self.event], self.cache, '20261027', next_morning)
        self.assertTrue(res_ok['dual_source_agreement'])
        # Checking before 15:00 CST on the target day is still rejected
        pre_close = '2026-10-27T14:59:59+08:00'
        res_bad = review_capital([self.event], self.cache, '20261027', pre_close)
        self.assertFalse(res_bad['dual_source_agreement'])
        self.assertIn('same_day_post_close_official_check_required', res_bad['reasons'])
