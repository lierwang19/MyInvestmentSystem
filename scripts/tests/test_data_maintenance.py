from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from scripts.etl.market_store import initialize
from web.backend.services import data_maintenance as maintenance


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);(self.root/'data').mkdir()
        self.market=sqlite3.connect(self.root/'data/market.db');initialize(self.market)
        self.market.executescript('''CREATE TABLE daily_price(ts_code,trade_date,open,high,low,close,volume,amount,PRIMARY KEY(ts_code,trade_date));
        CREATE TABLE fin_indicators_q(ts_code,period_end,announce_date,bvps,eps_ttm);
        CREATE TABLE daily_valuation(ts_code,trade_date,pb,pe_ttm,method,PRIMARY KEY(ts_code,trade_date));''')
        with sqlite3.connect(self.root/'data/user_data.db') as c:
            c.executescript("CREATE TABLE holdings(ts_code,quantity); CREATE TABLE stock_pool(ts_code); CREATE TABLE stock_industry(ts_code); INSERT INTO holdings VALUES('600000.SH',1); INSERT INTO holdings VALUES('83690.HK',1); INSERT INTO stock_industry VALUES('600000.SH');")
        self.market.execute("INSERT INTO fin_indicators_q VALUES('600000.SH','2026-06-30','2026-08-01',10,2)")
        self.market.execute("INSERT INTO daily_price(ts_code,trade_date,close) VALUES('600000.SH','2026-10-27',12)")
        self.market.commit()

    def tearDown(self):self.market.close();self.tmp.cleanup()

    def test_no_trade_is_not_missing_and_only_a_shares_are_targets(self):
        self.market.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',('daily','20261027','1','600000.SH','2026-10-27',json.dumps({'status':'no_trade'})))
        self.market.execute('INSERT INTO market_raw_daily VALUES(?,?,?,?,?,?,?,?,?,?)',('920067.BJ','2026-10-27',10,10,10,10,100,1000,'official',100));self.market.commit()
        result=maintenance.diagnose(self.root,'2026-10-27')
        groups={i['key']:i['count'] for i in result['items']}
        self.assertEqual(result['total'],1);self.assertEqual(groups['price'],0);self.assertEqual(groups['no_trade'],1)
        univ=maintenance.diagnose(self.root,'2026-10-27','universe')
        self.assertEqual(univ['total'],1)

    def test_date_and_source_validation(self):
        for value in [{'start':'2026-10-28','end':'2026-10-27'},{'end':'2026-10-29'},{'source':'shell'},{'source':[]}]:
            with self.assertRaises(ValueError):maintenance.options(value,'2026-10-28')
        with self.assertRaises(ValueError):maintenance.preview(self.root,'regrab',{'source':'official','start':'2026-10-26','end':'2026-10-27'},'2026-10-28')

    def test_scoring_blocked_without_writing_stock_pool(self):
        plan=maintenance.preview(self.root,'recalculate',{'target':'scoring'},'2026-10-27')
        self.assertTrue(plan['blocked']);self.assertEqual(plan['options']['scope'],'universe')
        with sqlite3.connect(self.root/'data/user_data.db') as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM stock_pool').fetchone()[0],0)

    def test_risk_flags_table_satisfies_risk_data_check(self):
        from web.backend.services import data_center
        with sqlite3.connect(self.root/'data/user_data.db') as c:
            c.execute("CREATE TABLE risk_flags(ts_code TEXT PRIMARY KEY)")
            c.execute("INSERT INTO risk_flags VALUES('600000.SH')")
        dc=data_center.status(self.root,'2026-10-27')
        self.assertFalse(dc['risk_data_missing'])
        self.assertEqual(dc['risk_data'],{'missing':False,'source':'user_data.db:risk_flags','count':1})
        diag=maintenance.diagnose(self.root,'2026-10-27')
        self.assertFalse(diag['risk_missing'])
        plan=maintenance.preview(self.root,'recalculate',{'target':'scoring'},'2026-10-27')
        self.assertIsNone(plan['blocked'])

    def canonical_inputs(self,day='2026-10-27',**changes):
        report=dict(ts_code='600000.SH',period_end='2026-06-30',announce_date='2026-08-01',bvps=10,parent_profit_ttm=200,report_shares=999999)
        report.update(changes)
        self.market.execute('INSERT OR REPLACE INTO records VALUES(?,?,?,?,?,?)',('financial','20260630','600000.SH','600000.SH',report['announce_date'],json.dumps(report)))
        self.market.execute('INSERT OR REPLACE INTO market_raw_daily VALUES(?,?,?,?,?,?,?,?,?,?)',('600000.SH',day,12,12,12,12,100,1200,'official',100));self.market.commit()

    def test_calculation_is_network_free_and_writes_only_selected_days(self):
        from web.backend.services import canonical_valuation as calc,production_market
        self.canonical_inputs()
        self.market.execute("INSERT INTO daily_valuation VALUES('600000.SH','2026-10-26',9,9,'before')");self.market.commit()
        with patch.object(production_market,'ROOT',self.root),patch.object(production_market,'as_of_day',return_value='2026-10-27'),patch.object(calc.current_pb,'financials',return_value={'600000.SH':dict(pb_bvps=10)}),patch('socket.socket',side_effect=AssertionError('network called')):
            result=calc.calculate(self.root,dict(scope='focus',start='2026-10-27',end='2026-10-27'))
        self.assertEqual(result['rows'],1);self.assertFalse(result['network_fetch'])
        # No independent reference or validated capital: keep candidates, never invent PE.
        self.assertEqual(self.market.execute('SELECT pb_candidate,pb,pe_ttm FROM market_valuation').fetchone(),(1.2,None,None))
        self.assertEqual(self.market.execute('SELECT pb,pe_ttm FROM daily_valuation').fetchone(),(9,9))
        self.assertEqual(self.market.execute('SELECT DISTINCT trade_date FROM market_valuation').fetchone()[0],'2026-10-27')

    def test_diagnosis_ignores_legacy_and_separates_calculation_from_collection(self):
        self.canonical_inputs()
        self.market.execute('DELETE FROM fin_indicators_q');self.market.execute('DELETE FROM daily_price');self.market.commit()
        result=maintenance.diagnose(self.root,'2026-10-27')
        counts={r['key']:r['count'] for r in result['items']}
        self.assertEqual(counts['valuation_pending'],1)
        self.assertEqual(sum(counts[k] for k in ('price','financial','financial_fields','financial_stale')),0)
        plan=maintenance.preview(self.root,'recalculate',{},'2026-10-27')
        self.assertIsNone(plan['blocked'])

    def test_invalid_latest_or_stale_financial_does_not_publish_old_values(self):
        self.canonical_inputs(period_end='2025-06-30')
        diagnosis=maintenance.diagnose(self.root,'2026-10-27')
        self.assertEqual(next(i['count'] for i in diagnosis['items'] if i['key']=='financial_stale'),1)
        # Old compatibility EPS values are present, but cannot satisfy new inputs.
        self.assertEqual(self.market.execute('SELECT COUNT(*) FROM daily_valuation').fetchone()[0],0)

    def test_nonpositive_profit_is_not_a_missing_financial_field(self):
        self.canonical_inputs(bvps=-1,parent_profit_ttm=-2)
        result=maintenance.diagnose(self.root,'2026-10-27')
        counts={i['key']:i['count'] for i in result['items']}
        self.assertEqual(counts['financial_fields'],0)
        self.assertEqual((counts['pb_nonpositive'],counts['pe_nonpositive']),(1,1))

    def test_future_disclosures_do_not_satisfy_current_inputs(self):
        self.canonical_inputs(announce_date='2026-10-28')
        counts={i['key']:i['count'] for i in maintenance.diagnose(self.root,'2026-10-27')['items']}
        self.assertEqual(counts['financial'],1)

    def test_input_collection_uses_fetch_only_and_explicit_price_bounds(self):
        from operations.data_center_compute import collect_inputs
        self.market.execute("UPDATE fin_indicators_q SET period_end='2025-06-30',announce_date='2025-08-01'");self.market.execute("INSERT INTO records VALUES('daily','20261028','600000.SH','600000.SH','2026-10-28','{}')");self.market.commit()
        (self.root/'stock_industry_base.csv').write_text('ts_code,name,tdx_l1\n600000.SH,浦发银行,银行\n')
        with patch('web.backend.api.settings.get_setting_value',return_value=''),patch('operations.data_center_compute.subprocess.run') as run:
            collect_inputs(self.root,dict(scope='focus',source='akshare',start='2026-10-26',end='2026-10-28'))
        commands=[call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands),2)
        self.assertIn('--start-date',commands[0]);self.assertEqual(commands[0][commands[0].index('--start-date')+1],'2026-10-26')
        self.assertIn('--fetch-only',commands[1])

    def test_repair_quarantines_conflicts_and_never_writes_outside_dates(self):
        from operations.data_center_compute import merge_inputs
        staged=self.root/'stage.db'
        with sqlite3.connect(staged) as c:
            c.execute('CREATE TABLE daily_price(ts_code,trade_date,open,high,low,close,volume,amount)')
            c.execute("INSERT INTO daily_price VALUES('600000.SH','2026-10-27',15,15,15,15,100,1500)")
            c.execute("INSERT INTO daily_price VALUES('600000.SH','2026-10-26',15,15,15,15,100,1500)")
        result=merge_inputs(self.root,staged,dict(start='2026-10-27',end='2026-10-27'))
        self.assertEqual(result['conflict_count'],1)
        self.assertEqual(self.market.execute("SELECT close FROM daily_price WHERE trade_date='2026-10-27'").fetchone()[0],12)
        self.assertIsNone(self.market.execute("SELECT close FROM daily_price WHERE trade_date='2026-10-26'").fetchone())
        self.assertTrue((self.root/result['conflict_report']).exists())

    def test_blocked_api_request_is_not_queued(self):
        from fastapi import HTTPException
        from web.backend.api import system
        from web.backend.services import production_market
        with patch.object(system,'PROJECT_ROOT',str(self.root)),patch.object(production_market,'as_of_day',return_value='2026-10-27'):
            with self.assertRaises(HTTPException) as caught:
                system.enqueue_data_center_job({'kind':'recalculate','options':{'target':'scoring'}})
        self.assertEqual(caught.exception.status_code,400)
        self.assertFalse((self.root/'data/data_center/jobs').exists())

    def test_stale_financial_alone_is_attention_and_not_repairable_when_receipt_current(self):
        self.canonical_inputs(period_end='2025-06-30')
        self.market.execute(
            "INSERT OR REPLACE INTO market_metadata VALUES('financial_receipt',?)",
            (json.dumps({'as_of':'2026-10-27','checked_at':'2026-10-27T17:00:00+08:00'}),),
        )
        self.market.commit()
        dc_dir=self.root/'data/data_center';dc_dir.mkdir(parents=True,exist_ok=True)
        (dc_dir/'financial-manifest.json').write_text(json.dumps({'status':'ok','changed_periods':[],'refreshed':False}))
        diag=maintenance.diagnose(self.root,'2026-10-27')
        self.assertFalse(diag['financial_refresh_needed'])
        self.assertFalse(diag['repairable'])
        items={i['key']:i for i in diag['items']}
        self.assertEqual(items['financial_stale']['count'],1)
        self.assertEqual(items['financial_stale']['category'],'attention')
        self.assertEqual(items['pb_nonpositive']['category'],'normal_info')

    def test_missing_price_or_old_receipt_is_repairable_and_action_required(self):
        diag_missing=maintenance.diagnose(self.root,'2026-10-27')
        self.assertTrue(diag_missing['repairable'])
        items={i['key']:i for i in diag_missing['items']}
        self.assertEqual(items['price']['category'],'action_required')
        self.assertEqual(items['financial']['category'],'action_required')

    def test_data_center_status_exposes_auto_valuation_and_market_pb(self):
        from web.backend.services import data_center
        dc_dir=self.root/'data/data_center';dc_dir.mkdir(parents=True,exist_ok=True)
        (dc_dir/'valuation-auto.json').write_text(json.dumps({'status':'ok','checked_at':'2026-10-27T17:05:00+08:00'}))
        (dc_dir/'market-pb-auto.json').write_text(json.dumps({'status':'ok','checked_at':'2026-10-27T17:04:00+08:00'}))
        st=data_center.status(self.root,'2026-10-27')
        self.assertEqual(st['valuation_auto']['status'],'ok')
        self.assertEqual(st['market_pb_auto']['status'],'ok')

    def test_data_center_status_unifies_universe_totals_across_price_and_financial(self):
        from web.backend.services import data_center
        with sqlite3.connect(self.root/'data/user_data.db') as c:
            c.executemany('INSERT INTO stock_industry VALUES(?)',[('600001.SH',),('600002.SH',)])
        self.market.execute('INSERT INTO market_raw_daily VALUES(?,?,?,?,?,?,?,?,?,?)',('600000.SH','2026-10-27',12,12,12,12,100,1200,'official',100))
        self.market.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',('daily','20261027','600001.SH','600001.SH','2026-10-27',json.dumps({'status':'no_trade'})))
        self.market.execute("INSERT INTO market_metadata VALUES('financial_receipt',?)",(json.dumps({'as_of':'2026-10-27','checked_at':'2026-10-27T17:00:00+08:00'}),))
        self.market.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',('financial','20260930','600000.SH','600000.SH','2026-10-20','{}'))
        self.market.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',('financial','20260630','600001.SH','600001.SH','2026-08-20','{}'))
        self.market.commit()
        st=data_center.status(self.root,'2026-10-27')
        rc=st['raw_coverage']
        self.assertEqual(rc['universe_total'],3)
        self.assertEqual((rc['latest_traded_count'],rc['suspended_count'],rc['unmatched_count'],rc['missing_count']),(1,1,1,0))
        cov=st['financial']['coverage']
        self.assertEqual(cov['total'],rc['universe_total'])
        self.assertEqual((cov['covered'],cov['stale'],cov['missing'],cov['unmatched']),(1,1,0,1))

    def test_unpublished_day_does_not_report_previous_session_as_current_coverage(self):
        from web.backend.services import data_center
        self.canonical_inputs()
        state=data_center.status(self.root,'2026-10-28')
        diagnosis=maintenance.diagnose(self.root,'2026-10-28','universe')
        coverage=state['raw_coverage']
        self.assertFalse(state['ready'])
        self.assertEqual(coverage['universe_total'],diagnosis['total'])
        self.assertEqual(coverage['latest_traded_count'],0)
        self.assertEqual(coverage['missing_count'],1)

    def test_pending_financial_manifest_prevents_fresh_status(self):
        from web.backend.services import data_center
        self.canonical_inputs()
        self.market.execute("INSERT INTO market_metadata VALUES('financial_receipt',?)",(json.dumps({'as_of':'2026-10-27','checked_at':'2026-10-27T17:00:00+08:00'}),))
        self.market.commit()
        folder=self.root/'data/data_center';folder.mkdir(parents=True)
        for manifest in ({'status':'error'}, {'status':'ok','changed_periods':['20260930'],'refreshed':False}):
            (folder/'financial-manifest.json').write_text(json.dumps(manifest))
            self.assertTrue(maintenance.diagnose(self.root,'2026-10-27')['financial_refresh_needed'])
            self.assertFalse(data_center.status(self.root,'2026-10-27')['financial']['fresh'])

    def test_partial_valuation_snapshot_is_not_full_market_coverage(self):
        from web.backend.services import data_center
        self.canonical_inputs()
        with sqlite3.connect(self.root/'data/user_data.db') as c:
            c.execute("INSERT INTO stock_industry VALUES('600001.SH')")
        self.market.execute("INSERT INTO market_valuation(ts_code,trade_date,pb,pb_status,pe_status) VALUES('600000.SH','2026-10-27',1.2,'verified','pending_capital_validation')")
        self.market.commit()
        state=data_center.status(self.root,'2026-10-27')
        self.assertEqual(state['valuation']['total'],state['raw_coverage']['universe_total'])
        self.assertEqual(state['valuation']['snapshot_count'],1)
        self.assertFalse(state['valuation']['fresh'])

    def test_malformed_optional_status_documents_do_not_break_diagnostics(self):
        from web.backend.services import data_center
        folder=self.root/'data/data_center';folder.mkdir(parents=True)
        (folder/'financial-manifest.json').write_text('[]')
        observation=self.root/'data/tdx_observation/reports';observation.mkdir(parents=True)
        (observation/'latest.json').write_text('{')
        self.assertIsNone(data_center.status(self.root,'2026-10-27').get('channels'))
        self.assertTrue(maintenance.diagnose(self.root,'2026-10-27')['repairable'])


class FallbackPriceBasisTests(unittest.TestCase):
    def _pro(self):
        from unittest.mock import MagicMock
        import pandas as pd
        pro=MagicMock()
        pro.daily.return_value=pd.DataFrame({'trade_date':['20261027','20261028'],'open':[10.0,11.0],'high':[10.5,11.5],'low':[9.5,10.5],'close':[10.0,11.0],'vol':[100.0,200.0],'amount':[1000.0,2000.0]})
        return pro

    def test_adjusted_request_never_falls_back_to_raw_prices_or_token_file(self):
        # pro_bar 失败且拿不到复权因子时必须抛错记入失败清单，绝不混写未复权价
        from scripts.etl import get_market_data_db_robust as etl
        import os,pandas as pd,tushare
        pro=self._pro();pro.adj_factor.return_value=pd.DataFrame()
        with patch.dict(os.environ,{'TUSHARE_TOKEN':'test-token'}),patch.object(tushare,'pro_api',return_value=pro),patch.object(tushare,'pro_bar',return_value=None),patch.object(tushare,'set_token') as token_file:
            with self.assertRaises(ValueError):etl.fetch_hist_ts('600000.SH','20261027','20261028','qfq')
            pro.daily.assert_called_once();token_file.assert_not_called()

    def test_qfq_fallback_derives_prices_from_adj_factor(self):
        # daily+adj_factor 兜底：price_qfq = price * (adj_factor / adj_factor_at_end)
        from scripts.etl import get_market_data_db_robust as etl
        import os,pandas as pd,tushare
        pro=self._pro();pro.adj_factor.return_value=pd.DataFrame({'trade_date':['20261027','20261028'],'adj_factor':[2.0,4.0]})
        with patch.dict(os.environ,{'TUSHARE_TOKEN':'test-token'}),patch.object(tushare,'pro_api',return_value=pro),patch.object(tushare,'pro_bar',return_value=None),patch.object(tushare,'set_token'):
            out=etl.fetch_hist_ts('600000.SH','20261027','20261028','qfq')
        self.assertEqual([float(v) for v in out['收盘']],[5.0,11.0])  # 末日因子为基准：10*2/4=5，11*4/4=11
        self.assertEqual([float(v) for v in out['成交量']],[10000.0,20000.0])  # 手->股
