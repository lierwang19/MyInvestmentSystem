"""Production routing must preserve raw prices, strict freshness and accepted backup gates."""
from datetime import datetime
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
from contextlib import contextmanager

from fastapi import HTTPException
from scripts.etl.tdx_sync.shadow import ShadowStore
from web.backend.services import production_market as market


class ProductionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        (self.root/'config').mkdir();(self.root/'data/tdx_local/validation').mkdir(parents=True)
        self.config=json.loads((market.ROOT/'config/tdx_production.json').read_text())
        self.config.pop('canonical_database',None)
        self.config['enabled']=True
        self.config.setdefault('host_project_root','/opt/myinvestmentsystem')
        (self.root/'config/tdx_production.json').write_text(json.dumps(self.config))
        shutil.copyfile(market.ROOT/self.config['calendar'],self.root/self.config['calendar'])
        self.db=self.root/self.config['official_database']
        self.store=ShadowStore(self.db)
        self.add_day('2026-10-26',10);self.add_day('2026-10-27',9)
        self.store.replace('gbbq','current','event',[dict(ts_code='600000.SH',event_date='2026-10-27',category=1,value1=10,value2=0,value3=0,value4=0)],{})
        self.observation=self.root/self.config['observation_root'];self.official_run=self.observation/'runs/official-fixture';self.official_run.mkdir(parents=True)
        conn=sqlite3.connect(self.observation/'observation.sqlite')
        conn.execute('CREATE TABLE runs(output,target_date,channel,status,baseline,finished_at)')
        conn.execute('INSERT INTO runs VALUES(?,?,?,?,?,?)',(str(self.official_run),'2026-10-27','official','passed',0,'2026-10-27T18:00:00+08:00'));conn.commit();conn.close()
        self.accept_current()
        self.root_patch=patch.object(market,'ROOT',self.root);self.root_patch.start()
        self.time_patch=patch.object(market,'sh_now',return_value=datetime(2026,10,27,18,tzinfo=ZoneInfo('Asia/Shanghai')));self.time_patch.start()
        market._reference.cache_clear()

    def add_day(self,day,close):
        self.store.replace('daily',day.replace('-',''),day.replace('-',''),[dict(ts_code='600000.SH',trade_date=day,open=close,high=close,low=close,close=close,volume=100,amount=close*100,status='traded')],dict(trade_date=day))

    def accept_current(self):
        packages=[dict(source=r[0],key=r[1],sha256=r[2]) for r in self.store.conn.execute('SELECT source,source_key,sha256 FROM imports')]
        (self.official_run/'source-report.json').write_text(json.dumps(dict(database_check='ok',packages=packages,failures=[],not_ready=[])))

    def tearDown(self):
        self.time_patch.stop();self.root_patch.stop();self.store.close();market._reference.cache_clear();self.tmp.cleanup()

    def backup(self,accepted=True):
        root=self.root/self.config['observation_root'];folder=root/'runs/desktop-fixture';folder.mkdir(parents=True)
        conn=sqlite3.connect(root/'observation.sqlite')
        conn.execute('INSERT INTO runs VALUES(?,?,?,?,?,?)',(str(folder),'2026-10-27','desktop','passed' if accepted else 'pending_comparison',0,'2026-10-27T18:00:00+08:00'));conn.commit();conn.close()
        (folder/'run.json').write_text(json.dumps(dict(passed=accepted,settings_restored=True)))
        (folder/'validation-report.json').write_text(json.dumps(dict(passed=accepted,as_of='2026-10-27',source_sha256='backup-sha')))
        store=ShadowStore(folder/'validation/market.db')
        store.replace('daily','20261027','backup-sha',[dict(ts_code='600000.SH',trade_date='2026-10-27',open=8,high=8,low=8,close=8,volume=100,amount=800,status='traded')],dict(trade_date='2026-10-27'))
        store.close()
        return folder

    def test_reference_cache_ignores_valuation_writes_but_tracks_publications(self):
        self.config['canonical_database']=True
        (self.root/'config/tdx_production.json').write_text(json.dumps(self.config))
        conn=sqlite3.connect(self.root/'data/market.db')
        conn.executescript("CREATE TABLE market_publications(source,as_of,published_at,receipt); CREATE TABLE market_metadata(key PRIMARY KEY,value);")
        conn.execute("INSERT INTO market_publications VALUES('official','2026-10-27','first','{}')")
        conn.execute("INSERT INTO market_metadata VALUES('corporate_actions_receipt','first')")
        conn.commit()
        first=market.reference_cache_token()
        conn.execute("INSERT INTO market_metadata VALUES('financial_receipt','new')");conn.commit()
        self.assertEqual(first,market.reference_cache_token())
        conn.execute("UPDATE market_metadata SET value='second' WHERE key='corporate_actions_receipt'");conn.commit()
        second=market.reference_cache_token()
        self.assertNotEqual(first,second)
        conn.execute("UPDATE market_publications SET published_at='second'");conn.commit()
        self.assertNotEqual(second,market.reference_cache_token())
        conn.close()

    def test_chart_adjustment_cannot_change_holding_raw_price(self):
        chart=market.kline('600000.SH',2)
        self.assertEqual([r['close'] for r in chart['data']],[9,9])
        self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['price'],9)
        self.assertEqual(chart['metadata']['price_basis'],'qfq_affine')
        self.assertTrue(chart['metadata']['production_accepted'])

    def test_official_overrides_accepted_windows_overlap(self):
        self.backup()
        self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['price'],9)
        self.assertTrue(market.source_status()['backup_ready'])

    def test_accepted_backup_supplies_missing_official_day(self):
        self.backup()
        with self.store.conn:self.store.conn.execute('DELETE FROM daily_price WHERE trade_date=?',('2026-10-27',))
        row=market.raw_prices(['600000.SH'])['600000.SH']
        self.assertEqual(row['price'],8);self.assertEqual(row['source'],'windows_backup')

    def test_pending_or_failed_capture_is_never_a_production_backup(self):
        self.backup(accepted=False)
        with self.store.conn:self.store.conn.execute('DELETE FROM daily_price WHERE trade_date=?',('2026-10-27',))
        with self.assertRaises(HTTPException) as ctx:market.raw_prices(['600000.SH'])
        self.assertEqual(ctx.exception.status_code,503)

    def test_independent_backup_receipt_is_bound_to_run_and_evidence(self):
        import hashlib
        folder=self.backup();(folder/'source').mkdir()
        evidence=folder/'source/independent-postclose.json';evidence.write_text('immutable capture')
        receipt=dict(mode='independent_postclose',evidence_sha256=hashlib.sha256(evidence.read_bytes()).hexdigest())
        report=json.loads((folder/'validation-report.json').read_text());report['acceptance_reference']=receipt
        (folder/'validation-report.json').write_text(json.dumps(report))
        run=json.loads((folder/'run.json').read_text());run['acceptance_reference']=receipt
        (folder/'run.json').write_text(json.dumps(run))
        with self.store.conn:self.store.conn.execute("DELETE FROM daily_price WHERE trade_date='2026-10-27'")
        self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['price'],8)
        evidence.write_text('changed capture')
        with self.assertRaises(HTTPException):market.raw_prices(['600000.SH'])

    def test_broken_official_db_allows_raw_backup_but_not_unverified_adjustment(self):
        self.backup();self.store.close();self.db.unlink()
        self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['source'],'windows_backup')
        with self.assertRaises(HTTPException) as ctx:market.kline('600000.SH',2)
        self.assertEqual(ctx.exception.status_code,503)

    def test_missing_price_is_an_error_instead_of_zero(self):
        with self.assertRaises(HTTPException) as ctx:market.raw_prices(['600001.SH'])
        self.assertEqual(ctx.exception.status_code,503)

    def test_unaccepted_action_blocks_chart_but_keeps_raw_price(self):
        self.store.replace('gbbq','current','event2',[dict(ts_code='600000.SH',event_date='2026-10-27',category=15,value1=0,value2=0,value3=10,value4=0)],{})
        self.accept_current()
        with self.assertRaises(HTTPException) as ctx:market.kline('600000.SH',2)
        self.assertEqual(ctx.exception.status_code,409)
        metrics=market.reference_prices(['600000.SH'])['600000.SH']
        self.assertEqual(metrics['latest'],9);self.assertIsNone(metrics['low_all'])
        self.assertEqual(metrics['source_warning'],'adjusted_reference_unavailable')

    def test_bad_backup_provenance_is_rejected(self):
        folder=self.backup()
        (folder/'validation-report.json').write_text(json.dumps(dict(passed=True,as_of='2026-10-27',source_sha256='other')))
        self.assertIsNone(market.accepted_backup(self.config,'2026-10-27'))

    def test_host_run_paths_map_into_container_without_accepting_other_roots(self):
        folder=self.backup()
        host=Path(self.config['host_project_root'])/self.config['observation_root']/'runs'
        conn=sqlite3.connect(self.observation/'observation.sqlite')
        with conn:
            conn.execute("UPDATE runs SET output=? WHERE channel='official'",(str(host/self.official_run.name),))
            conn.execute("UPDATE runs SET output=? WHERE channel='desktop'",(str(host/folder.name),))
        conn.close()
        self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['source'],'official')
        self.assertTrue(market.source_status()['backup_ready'])
        with self.assertRaises(ValueError):market.run_folder(self.config,'/unrelated/runs/desktop-fixture')

    def test_unpublished_official_revision_cannot_be_read_as_accepted(self):
        with self.store.conn:self.store.conn.execute("UPDATE imports SET sha256='new-unpublished' WHERE source='daily' AND source_key='20261027'")
        with self.assertRaises(HTTPException) as ctx:market.raw_prices(['600000.SH'])
        self.assertEqual(ctx.exception.status_code,503)

    def test_future_bar_is_not_used_before_official_close_window(self):
        now=datetime(2026,10,27,15,tzinfo=ZoneInfo('Asia/Shanghai'))
        conn=sqlite3.connect(self.observation/'observation.sqlite')
        conn.execute('INSERT INTO runs VALUES(?,?,?,?,?,?)',(str(self.official_run),'2026-10-26','official','passed',0,'2026-10-26T18:00:00+08:00'));conn.commit();conn.close()
        with patch.object(market,'sh_now',return_value=now):
            self.assertEqual(market.raw_prices(['600000.SH'])['600000.SH']['price_date'],'2026-10-26')

    def test_policy_rollback_changes_cache_token_and_disables_local(self):
        token=market.cache_token();self.config['enabled']=False
        (self.root/'config/tdx_production.json').write_text(json.dumps(self.config))
        self.assertFalse(market.enabled());self.assertNotEqual(token,market.cache_token())

    def test_account_api_propagates_missing_data_instead_of_zeroing_assets(self):
        from web.backend.api import accounts_db
        from scripts.tests.test_accounts_db_performance import _init_user_db
        conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row;_init_user_db(conn)
        with conn:conn.execute("INSERT INTO accounts(id,name) VALUES('fixture','fixture')")
        @contextmanager
        def user_db():yield conn
        try:
            with patch.object(accounts_db,'get_db',user_db),patch.object(accounts_db,'_calc_holdings_market_values',side_effect=HTTPException(503,'Price unavailable')):
                with self.assertRaises(HTTPException) as ctx:accounts_db.list_accounts_db()
                self.assertEqual(ctx.exception.status_code,503)
        finally:conn.close()

    def test_account_aggregate_uses_raw_local_price(self):
        from web.backend.api import accounts_db
        from scripts.tests.test_accounts_db_performance import _init_user_db
        conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row;_init_user_db(conn)
        with conn:conn.execute("INSERT INTO holdings(account_id,ts_code,quantity) VALUES('fixture','600000.SH',100)")
        @contextmanager
        def user_db():yield conn
        @contextmanager
        def legacy_db():yield None
        try:
            with patch.object(accounts_db,'get_db',user_db),patch.object(accounts_db,'get_market_db',legacy_db),patch('web.backend.services.holding_prices.live_prices',return_value={}):
                self.assertEqual(accounts_db._calc_holdings_market_values()['fixture'],900)
        finally:conn.close()


if __name__=='__main__':unittest.main()
