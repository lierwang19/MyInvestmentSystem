from datetime import datetime
from zoneinfo import ZoneInfo
import unittest
from web.backend.services import valuation_verification as v
from scripts.etl.tdx_sync.sina_capital import parse

class EvidenceTests(unittest.TestCase):
 def setUp(self):
  self.code='600000.SH';self.day='2026-10-29'
  self.report=dict(ts_code=self.code,period_end='2026-06-30',announce_date='2026-08-01',bvps=10,report_shares=1000000)
 def proof(self,provider,rows):return dict(provider=provider,observed_at='2026-10-29T10:00:00+08:00',sha256='audit',payload=dict(records=rows))
 def indicator(self,value,flag='1'):
  return dict(ts_code=self.code,end_date='20260630',ann_date='20260801',bps=value,update_flag=flag)
 def test_matching_financial_reports_are_independent_of_quote_pb(self):
  evidence={'indicator':self.proof('tushare.fina_indicator',[self.indicator(10)])}
  self.assertEqual(v.book(self.report,evidence,self.day)['value'],10)
  self.assertIsNone(v.book(self.report,{},self.day))
 def test_documented_revision_requires_old_record_to_match_primary(self):
  rows=[self.indicator(10,'0'),self.indicator(11,'1')]
  result=v.book(self.report,{'indicator':self.proof('tushare.fina_indicator',rows)},self.day)
  self.assertEqual(result['value'],11);self.assertEqual(result['method'],'documented_financial_restatement')
  rows[0]['bps']=9
  self.assertIsNone(v.book(self.report,{'indicator':self.proof('tushare.fina_indicator',rows)},self.day))
 def test_future_or_ambiguous_financial_records_cannot_verify(self):
  rows=[self.indicator(10),self.indicator(11)]
  self.assertIsNone(v.book(self.report,{'indicator':self.proof('tushare.fina_indicator',rows)},self.day))
  rows=[dict(self.indicator(10),ann_date='20261030')]
  self.assertIsNone(v.book(self.report,{'indicator':self.proof('tushare.fina_indicator',rows)},self.day))
 def test_ordinary_equity_excludes_other_equity_tools(self):
  row=dict(ts_code=self.code,end_date='20260630',ann_date='20260801',total_hldr_eqy_exc_min_int=12000000,oth_eqt_tools=2000000,update_flag='1',report_type='1')
  result=v.book(self.report,{'balance':self.proof('tushare.balancesheet',[row])},self.day)
  self.assertEqual(result['value'],10);self.assertEqual(result['method'],'independent_ordinary_equity')
 def test_share_normalization_needs_confirmed_capital(self):
  evidence={'indicator':self.proof('tushare.fina_indicator',[self.indicator(5)])}
  self.assertIsNone(v.book(self.report,evidence,self.day))
  self.assertEqual(v.book(self.report,evidence,self.day,dict(total_shares=2000000))['value'],5)
 def test_capital_consensus_uses_dated_records_and_keeps_stale_cache_separate(self):
  quote=dict(source='tencent_a',price=12,market_cap_reference=24000000,total_shares_reference=2000000,quote_time='20261029100000')
  row=dict(ts_code=self.code,change_date='20261026',announce_date='20261027',total_shares='2000000')
  evidence={'capital_sina':self.proof('sina.capital_structure',[row])}
  self.assertEqual(v.capital(evidence,quote,self.code,'2026-10-28',self.day)['total_shares'],2000000)
  row['announce_date']='20261030'
  self.assertIsNone(v.capital(evidence,quote,self.code,'2026-10-28',self.day))
 def test_express_ttm_requires_prior_annual_and_comparable_period(self):
  self.report['express_parent_profit']=300
  express=dict(ts_code=self.code,end_date='20260930',ann_date='20261020',n_income=300)
  annual=dict(ts_code=self.code,end_date='20251231',ann_date='20260301',n_income_attr_p=400,report_type='1',update_flag='1')
  prior=dict(ts_code=self.code,end_date='20250930',ann_date='20251020',n_income_attr_p=200,report_type='1',update_flag='1')
  evidence=dict(express=self.proof('tushare.express',[express]),income=self.proof('tushare.income',[annual,prior]))
  self.assertEqual(v.profit(self.report,evidence,self.day)['value'],500)
  evidence['income']['payload']['records']=[annual]
  self.assertIsNone(v.profit(self.report,evidence,self.day))
 def test_html_capital_units_and_identity_are_checked(self):
  html=b'<table id="StockStructureNewTable0"><thead>(600000)</thead><tr><td>\xb1\xe4\xb6\xaf\xc8\xd5\xc6\xda</td><td>20261026</td></tr><tr><td>\xb9\xab\xb8\xe6\xc8\xd5\xc6\xda</td><td>20261027</td></tr><tr><td>\xd7\xdc\xb9\xc9\xb1\xbe</td><td>200 \xcd\xf2\xb9\xc9</td></tr></table>'
  self.assertEqual(parse(html,self.code)[0]['total_shares'],'2000000')
  with self.assertRaises(ValueError):parse(html,'600001.SH')

class AutomaticFlowTests(unittest.TestCase):
 def test_container_model_version_controls_dedup_and_new_calendar_day(self):
  from tempfile import TemporaryDirectory
  from pathlib import Path
  import sqlite3,json
  from unittest.mock import patch
  from operations import data_center_worker as worker
  with TemporaryDirectory() as tmp:
   root=Path(tmp);(root/'data/tdx_observation').mkdir(parents=True);(root/'data/data_center').mkdir(parents=True)
   with sqlite3.connect(root/'data/tdx_observation/observation.sqlite') as c:
    c.execute('CREATE TABLE runs(id,channel,status,baseline,target_date,finished_at)')
   calls=[]
   def run(*args,**kwargs):calls.append(args[0])
   with patch.object(worker,'ROOT',root),patch('subprocess.check_output',return_value='tdx-current-v3\n'),patch('subprocess.run',side_effect=run):
    worker.auto_valuation('2026-10-28',{'signature':'source-a'});worker.auto_valuation('2026-10-28',{'signature':'source-a'})
    self.assertEqual(len(calls),1)
    marker=json.loads((root/'data/data_center/valuation-auto.json').read_text())
    self.assertEqual(marker['signature'][3],'tdx-current-v3')
   with patch.object(worker,'ROOT',root),patch('subprocess.check_output',return_value='tdx-current-v4\n'),patch('subprocess.run',side_effect=run):
    worker.auto_valuation('2026-10-28',{'signature':'source-a'})
    self.assertEqual(len(calls),2)

 def test_validation_job_collects_quote_and_financial_evidence(self):
  from unittest.mock import patch
  from operations import data_center_compute as worker
  options=dict(scope='focus',end='2026-10-28')
  with patch('operations.valuation_support.collect',return_value={'reference_count':2}) as quotes,patch('operations.valuation_evidence.collect',return_value={'evidence_rows':1}) as evidence:
   result=worker.execute('/tmp',dict(kind='validation',options=options))
  self.assertEqual(result['quotes']['reference_count'],2);self.assertEqual(result['evidence']['evidence_rows'],1)
  quotes.assert_called_once_with('/tmp','2026-10-28','focus');evidence.assert_called_once_with('/tmp','2026-10-28','focus')

class FinancialManifestTests(unittest.TestCase):
 def test_network_failure_is_recorded_without_raising(self):
  from tempfile import TemporaryDirectory
  from pathlib import Path
  from unittest.mock import patch
  from operations import data_center_worker as worker
  with TemporaryDirectory() as tmp:
   root=Path(tmp);(root/'data/data_center').mkdir(parents=True)
   with patch.object(worker,'ROOT',root),patch('urllib.request.urlopen',side_effect=OSError('offline')):
    result=worker.refresh_financial_manifest()
   self.assertEqual(result['status'],'error');self.assertIn('offline',result['message'])
   self.assertTrue((root/'data/data_center/financial-manifest.json').exists())

 def test_changed_manifest_refreshes_once_and_keeps_timer_interval(self):
  from tempfile import TemporaryDirectory
  from pathlib import Path
  from unittest.mock import patch,MagicMock
  from datetime import datetime
  from zoneinfo import ZoneInfo
  import sqlite3,json
  from operations import data_center_worker as worker
  with TemporaryDirectory() as tmp:
   root=Path(tmp);(root/'data/data_center').mkdir(parents=True);(root/'data/tdx_local').mkdir()
   with sqlite3.connect(root/'data/tdx_local/catalog.sqlite') as c:
    c.executescript("CREATE TABLE downloads(source,source_key,sha256,md5,bytes); CREATE TABLE current_downloads(source,source_key,sha256); INSERT INTO downloads VALUES('financial','20260930','x','old',10); INSERT INTO current_downloads VALUES('financial','20260930','x');")
   with sqlite3.connect(root/'data/market.db') as c:
    c.execute('CREATE TABLE market_metadata(key,value)');c.execute('INSERT INTO market_metadata VALUES(?,?)',('financial_receipt',json.dumps(dict(as_of='2026-10-29'))))
   response=MagicMock();response.__enter__.return_value.read.return_value=b'fixture'
   fakeclock=MagicMock(wraps=datetime);fakeclock.now.return_value=datetime(2026,10,29,10,tzinfo=ZoneInfo('Asia/Shanghai'));fakeclock.fromisoformat=datetime.fromisoformat
   with patch.object(worker,'ROOT',root),patch.object(worker,'datetime',fakeclock),patch('urllib.request.urlopen',return_value=response),patch('scripts.etl.tdx_sync.formats.parse_financial_index',return_value={'20260930':dict(md5='new',bytes=11)}),patch.object(worker,'execute',return_value={'published':True}) as execute:
    result=worker.refresh_financial_manifest();self.assertEqual(result['changed_periods'],['20260930']);self.assertTrue(result['refreshed']);execute.assert_called_once_with(dict(kind='financial'))
    worker.refresh_financial_manifest();self.assertEqual(execute.call_count,1)

class PBGuardTests(unittest.TestCase):
 def test_independent_financial_match_keeps_quote_difference_visible(self):
  from web.backend.services import current_pb,production_market
  from unittest.mock import patch
  from datetime import datetime
  from zoneinfo import ZoneInfo
  basis=dict(pb_bvps=10,pb_financial_verified=True)
  quote=dict(price=12,pb_reference=1.5,source='tencent_a',quote_time='20261029100000')
  with patch.object(production_market,'as_of_day',return_value='2026-10-28'),patch.object(production_market,'sh_now',return_value=datetime(2026,10,29,11,tzinfo=ZoneInfo('Asia/Shanghai'))):
   verified=current_pb.evaluate(basis,12,quote)
   unverified=current_pb.evaluate(dict(pb_bvps=10),12,quote)
  self.assertEqual(verified['pb'],1.2);self.assertEqual(verified['pb_warning'],'independent_quote_basis_difference')
  self.assertIsNone(unverified['pb'])

 def test_partial_source_failure_sets_error_and_backs_off(self):
  from tempfile import TemporaryDirectory
  from pathlib import Path
  from unittest.mock import patch
  import sqlite3,json
  from operations import data_center_worker as worker
  with TemporaryDirectory() as tmp:
   root=Path(tmp);(root/'data/data_center').mkdir(parents=True);(root/'data/tdx_observation').mkdir(parents=True)
   with sqlite3.connect(root/'data/tdx_observation/observation.sqlite') as c:c.execute('CREATE TABLE runs(id,channel,status,baseline,target_date,finished_at)')
   def failed_evidence(command,**kwargs):kwargs['stdout'].write(json.dumps(dict(evidence_rows=0,errors={'600000.SH':'offline'}))+'\n')
   with patch.object(worker,'ROOT',root),patch('subprocess.check_output',return_value='tdx-current-v4\n'),patch('subprocess.run',side_effect=failed_evidence) as run:
    with self.assertRaises(ValueError):worker.auto_valuation('2026-10-28',dict(signature='test'))
    self.assertEqual(json.loads((root/'data/data_center/valuation-auto.json').read_text())['status'],'error')
    worker.auto_valuation('2026-10-28',dict(signature='test'));self.assertEqual(run.call_count,1)

class CurrentSnapshotDateTests(unittest.TestCase):
 def test_latest_close_uses_today_disclosure_but_older_snapshot_does_not(self):
  import sqlite3,json
  from unittest.mock import patch
  from datetime import datetime
  from zoneinfo import ZoneInfo
  from scripts.etl.market_store import initialize
  from web.backend.services import valuation_data as data
  c=sqlite3.connect(':memory:');c.row_factory=sqlite3.Row;initialize(c)
  c.execute("INSERT INTO market_raw_daily VALUES('600000.SH','2026-10-28',1,1,1,1,1,1,'official',100)")
  c.execute("INSERT INTO market_metadata VALUES('financial_receipt',?)",(json.dumps(dict(as_of='2026-10-29')),))
  report=dict(ts_code='600000.SH',period_end='2026-09-30',announce_date='2026-10-29',bvps=1,parent_profit_ttm=2)
  c.execute('INSERT INTO records VALUES(?,?,?,?,?,?)',('financial','20260930','x','600000.SH','2026-10-29',json.dumps(report)))
  with patch.object(data,'datetime') as clock:
   clock.now.return_value=datetime(2026,10,29,10,tzinfo=ZoneInfo('Asia/Shanghai'))
   self.assertEqual(data.snapshot(c,['600000.SH'],'2026-10-28')['reports']['600000.SH']['period_end'],'2026-09-30')
   self.assertNotIn('600000.SH',data.snapshot(c,['600000.SH'],'2026-10-27')['reports'])
  c.close()

class AutomaticTDXCollectionTests(unittest.TestCase):
 def test_automatic_capital_import_does_not_fetch_external_quotes(self):
  import sqlite3
  from pathlib import Path
  from tempfile import TemporaryDirectory
  from unittest.mock import patch
  from operations import valuation_support
  from web.backend.services import production_market
  with TemporaryDirectory() as tmp:
   root=Path(tmp);(root/'data').mkdir();sqlite3.connect(root/'data/market.db').close()
   with patch.object(production_market,'as_of_day',return_value='2026-10-28'),patch.object(valuation_support,'targets',return_value=[]),patch.object(valuation_support,'accepted_windows',side_effect=ValueError('no client capture')),patch('web.backend.services.quote_fetchers.tencent_fetcher.TencentFetcher.fetch',side_effect=AssertionError('unexpected network')):
    result=valuation_support.collect(root,'2026-10-28',collect_quotes=False)
   self.assertFalse(result['network_fetch']);self.assertEqual(result['capital_count'],0)
