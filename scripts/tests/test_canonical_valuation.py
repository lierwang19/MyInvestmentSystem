from copy import deepcopy
from datetime import datetime
import json
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
from web.backend.services import canonical_valuation as calc,valuation_data as data

DAY='2026-10-28'
class CanonicalMathTests(unittest.TestCase):
    def setUp(self):
        self.stock='600000.SH'
        self.inputs=dict(prices={self.stock:dict(close=12)},reports={self.stock:dict(ts_code=self.stock,period_end='2026-06-30',announce_date='2026-08-01',bvps=10,parent_profit_ttm=2000000,report_shares=999999999)},events={self.stock:[dict(ts_code=self.stock,event_date='2026-06-30',category=5,value4=100,problem=None)]},quotes={self.stock:dict(payload=json.dumps(dict(price=12,pb_reference=1.2,pe_reference=6,market_cap_reference=12000000,source='tencent_a',quote_time='20261028150000')))},capital={self.stock:dict(total_shares='1000000',source_sha256='cache',cache_updated=DAY,captured_at=DAY+'T09:00:00+00:00')},meta=dict(capital_receipt=dict(trade_date=DAY,source_sha256='cache'),financial_receipt=dict(checked_at=DAY+'T08:30:00+00:00')),packages={('gbbq','current'):dict(sha256='actions')},known={self.stock},no_trade=set(),computed={})
        self.inputs['meta']['corporate_actions_receipt']=dict(as_of=DAY,sha256='actions',checked_at=DAY+'T08:30:00+00:00')
        q=json.loads(self.inputs['quotes'][self.stock]['payload']);q['capital_reference']=dict(price=12,market_cap_reference=12000000,total_shares_reference=1000000,quote_time='20261028150000',source='tencent_a',schema='tencent-total-capital-v1');self.inputs['quotes'][self.stock]['payload']=json.dumps(q)
        self.clock=patch.object(calc.production_market,'sh_now',return_value=datetime(2026,10,28,18,tzinfo=ZoneInfo('Asia/Shanghai')));self.clock.start()
    def tearDown(self):self.clock.stop()
    def calculate(self):return calc.evaluate(self.inputs,self.stock,DAY,dict(pb_bvps=10))
    def test_current_shares_replace_report_shares_and_match_independent_references(self):
        row=self.calculate()
        self.assertEqual((row['pb'],row['pe_ttm']),(1.2,6))
        self.assertEqual(row['details']['total_market_cap'],12000000)
    def test_invalid_current_capital_never_uses_report_shares(self):
        self.inputs['capital'].clear();self.inputs['events'].clear();row=self.calculate()
        self.assertIsNone(row['pe_ttm']);self.assertEqual(row['pe_status'],'pending_capital_validation')
    def test_tdx_inputs_need_no_external_quote_or_client_cache(self):
        self.inputs['quotes'].clear();self.inputs['capital'].clear()
        row=calc.evaluate(self.inputs,self.stock,DAY,dict(pb_bvps=10,pb_tdx_authoritative=True))
        self.assertEqual((row['pb'],row['pe_ttm']),(1.2,6))
        self.assertEqual(row['details']['capital']['source'],'tdx_official_gbbq')

    def test_conflicting_tdx_capital_events_remain_unavailable(self):
        self.inputs['capital'].clear()
        self.inputs['events'][self.stock].append(dict(ts_code=self.stock,event_date='2026-06-30',category=5,value4=200,problem=None))
        row=calc.evaluate(self.inputs,self.stock,DAY,dict(pb_bvps=10,pb_tdx_authoritative=True))
        self.assertIsNone(row['pe_ttm']);self.assertEqual(row['pe_status'],'pending_capital_validation')

    def test_external_pb_disagreement_does_not_change_tdx_pb(self):
        row=self.inputs['quotes'][self.stock];quote=json.loads(row['payload']);quote['pb_reference']=1.6;row['payload']=json.dumps(quote)
        result=calc.evaluate(self.inputs,self.stock,DAY,dict(pb_bvps=10,pb_tdx_authoritative=True))
        self.assertEqual(result['pb'],1.2);self.assertEqual(result['details']['pb_warning'],'independent_quote_basis_difference')

    def test_independent_pe_mismatch_is_reported_but_tdx_is_used(self):
        self.inputs['reports'][self.stock]['parent_profit_ttm']=1000000
        row=self.calculate();self.assertEqual(row['pe_candidate'],12);self.assertEqual(row['pe_ttm'],12);self.assertEqual(row['details']['pe_warning'],'independent_quote_basis_difference')
    def test_quarantined_financial_blocks_pe(self):
        row=calc.evaluate(self.inputs,self.stock,DAY,dict(pb_warning='financial_record_quarantined'))
        self.assertIsNone(row['pe_ttm']);self.assertEqual(row['pe_status'],'pending_financial_validation')
    def test_missing_or_negative_fields_are_distinct(self):
        self.inputs['reports'][self.stock].update(bvps=None,parent_profit_ttm=-1)
        row=self.calculate();self.assertEqual(row['pb_status'],'missing_financial_fields');self.assertEqual(row['pe_status'],'not_applicable')
        self.assertEqual(row['pe_ttm'],-12000000.0)
        self.assertEqual(row['details']['pe_warning'],'negative_profit_not_scored')
        self.inputs['reports'][self.stock].update(parent_profit_ttm=0)
        row_zero=self.calculate();self.assertEqual(row_zero['pe_status'],'not_applicable');self.assertIsNone(row_zero['pe_ttm'])
    def test_future_reference_is_rejected(self):
        row=self.inputs['quotes'][self.stock];q=json.loads(row['payload']);q['quote_time']='20261029150000';row['payload']=json.dumps(q)
        result=self.calculate();self.assertIsNone(result['pb']);self.assertEqual(result['pe_ttm'],6)
    def test_input_changes_invalidate_saved_calculations(self):
        signature=data.signature(self.inputs,self.stock,DAY)
        changed=deepcopy(self.inputs);changed['reports'][self.stock]['parent_profit_ttm']=250
        self.assertNotEqual(signature,data.signature(changed,self.stock,DAY))
        changed=deepcopy(self.inputs);changed['meta']['capital_receipt']['source_sha256']='different'
        self.assertNotEqual(signature,data.signature(changed,self.stock,DAY))

    def test_financial_refresh_does_not_change_corporate_action_check_date(self):
        self.inputs['meta']['financial_receipt']['checked_at']='2026-10-29T01:00:00+00:00'
        self.assertEqual(self.calculate()['pe_ttm'],6)
        self.inputs['meta']['corporate_actions_receipt']['sha256']='wrong-source'
        self.assertIsNone(self.calculate()['pe_ttm'])

    def test_inconsistent_external_capital_does_not_block_tdx(self):
        row=self.inputs['quotes'][self.stock];q=json.loads(row['payload'])
        q['capital_reference']['market_cap_reference']=6000000
        row['payload']=json.dumps(q)
        result=self.calculate()
        self.assertEqual(result['details']['capital']['source'],'tdx_official_and_windows')
        self.assertEqual(result['pe_ttm'],6)

    def test_new_capital_observation_preserves_same_day_valuation_quotes(self):
        from operations.valuation_support import reference_payload
        old=json.loads(self.inputs['quotes'][self.stock]['payload'])
        now=datetime(2026,10,29,9,20,tzinfo=ZoneInfo('Asia/Shanghai'))
        live=dict(price=15,market_cap_reference=15000000,total_shares_reference=1000000,quote_time='20261029091900',source='tencent_a',pe_reference=7.5,pb_reference=1.5)
        merged=reference_payload(old,live,DAY,now)
        self.assertEqual(merged['pe_reference'],6);self.assertEqual(merged['quote_time'],'20261028150000')
        self.assertEqual(merged['capital_reference']['quote_time'],'20261029091900')
        self.assertEqual(merged['current_reference']['pe_reference'],7.5)
        self.inputs['quotes'][self.stock]['payload']=json.dumps(merged)
        with patch.object(calc.production_market,'sh_now',return_value=now),patch.object(calc.production_market,'as_of_day',return_value=DAY):
            self.assertEqual(self.calculate()['pe_ttm'],6)
        # When not current, the future reference is ignored; publishing historical snapshots is separately prohibited.
        with patch.object(calc.production_market,'sh_now',return_value=now),patch.object(calc.production_market,'as_of_day',return_value='2026-10-29'):
            old_result=self.calculate()
            self.assertEqual(old_result['pe_ttm'],6)
            self.assertEqual(old_result['details']['quote_time'],'20261028150000')

    def test_external_share_difference_does_not_override_tdx(self):
        row=self.inputs['quotes'][self.stock];q=json.loads(row['payload']);q['capital_reference'].update(total_shares_reference=2000000,market_cap_reference=24000000);row['payload']=json.dumps(q)
        result=self.calculate();self.assertEqual(result['pe_ttm'],6)
        self.assertEqual(result['details']['capital']['source'],'tdx_official_and_windows')

class TencentFieldTests(unittest.TestCase):
    def test_float_and_total_capital_fields_are_separate(self):
        from web.backend.services.quote_fetchers.tencent_fetcher import TencentFetcher
        fields=['0']*85
        for i,v in {1:'建设银行',2:'601939',3:'11.72',30:'20261029091900',39:'8.85',44:'1124.38',45:'30659.56',46:'0.86',72:'9593657606',73:'261600381459'}.items():fields[i]=v
        row=TencentFetcher._parse('v_sh601939="'+'~'.join(fields)+'";')['601939.SH']
        self.assertEqual(row['market_cap_reference'],30659.56*1e8)
        self.assertEqual(row['float_market_cap_reference'],1124.38*1e8)
        self.assertEqual(row['total_shares_reference'],261600381459)
        self.assertLess(abs(row['price']*row['total_shares_reference']-row['market_cap_reference']),500000)

class CanonicalSchedulerTests(unittest.TestCase):
    def test_daily_jobs_do_not_reenter_legacy_collection_or_scoring_without_risk(self):
        from web.backend import scheduler
        with patch.object(calc.production_market,'policy',return_value=dict(canonical_valuation=True)),patch.object(calc.production_market,'as_of_day',return_value=DAY),patch('web.backend.services.data_center.status',return_value=dict(ready=True)),patch.object(calc,'calculate',return_value=dict(rows=2,network_fetch=False)),patch('web.backend.services.data_maintenance.preview',return_value=dict(blocked='风险数据缺失')),patch.object(scheduler.subprocess,'run',side_effect=AssertionError('legacy invoked')):
            scheduler.run_daily_market_update()
            scheduler.run_valuation_build()
            scheduler.run_daily_scoring()
        self.assertEqual(scheduler.SCHEDULER_LAST_RUN['market_update']['status'],'ok')
        self.assertEqual(scheduler.SCHEDULER_LAST_RUN['valuation_build']['status'],'ok')
        self.assertEqual(scheduler.SCHEDULER_LAST_RUN['scoring']['status'],'error')
        self.assertTrue(scheduler._valuation_done.is_set())

class NegativePBDisplayTests(unittest.TestCase):
    def test_negative_book_is_displayed_without_making_it_scorable(self):
        from web.backend.services import current_pb
        basis=dict(pb_bvps=-2,pb_tdx_authoritative=True)
        value=current_pb.evaluate(basis,4,{})
        self.assertEqual(value['pb'],-2)
        self.assertEqual(value['pb_warning'],'negative_equity_not_scored')
        self.assertIsNone(current_pb.evaluate(dict(pb_bvps=0,pb_tdx_authoritative=True),4,{})['pb'])
