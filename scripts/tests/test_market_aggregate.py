import json
from decimal import Decimal
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts.etl import market_aggregate as pb

DAY='2026-10-30'


def write_financial_package(path, period, records):
    """Build a minimal official financial ZIP: {code: {field_number: float}}."""
    width=320*4
    with zipfile.ZipFile(path,'w') as archive:
        body,index = bytearray(),bytearray()
        header_size=20+len(records)*11
        for i,(code,fields) in enumerate(sorted(records.items())):
            values=[0.0]*(width//4)
            for field_number,value in fields.items():values[field_number-1]=value
            body+=struct.pack(f'<{width // 4}f',*values)
            index+=struct.pack('<6scI',code.encode('ascii'),b'\0',header_size+i*width)
        header=struct.pack('<hIHIII',1,int(period),len(records),0,width,0)
        archive.writestr(f'gpcw{period}.dat',bytes(header)+bytes(index)+bytes(body))


def seed_bh_archive(root, period='20260930'):
    """Create data/tdx_local/catalog.sqlite plus one financial package for fallback tests."""
    archive_root=root/'data/tdx_local'
    (archive_root/'raw/financial'/period).mkdir(parents=True)
    write_financial_package(archive_root/'raw/financial'/period/'abc.zip',period,{
        '600000':{238:10,240:0,241:4,314:261020}})  # A+H: FN241 H-shares 4 of total 10
    with sqlite3.connect(archive_root/'catalog.sqlite') as db:
        db.executescript('CREATE TABLE downloads(source,source_key,sha256,local_path);'
                         'CREATE TABLE current_downloads(source,source_key,sha256);')
        db.execute('INSERT INTO downloads VALUES(?,?,?,?)',
                   ('financial',period,'abc',f'raw/financial/{period}/abc.zip'))
        db.execute('INSERT INTO current_downloads VALUES(?,?,?)',('financial',period,'abc'))


def write_daily_package(path, markets):
    """Build a minimal official daily ZIP: {market: [(code,name,(prev,o,h,l,c),vol,amount)]}."""
    with zipfile.ZipFile(path, 'w') as archive:
        for market, entries in markets.items():
            cod, md1 = bytearray(), bytearray()
            for sequence, (code, name, prices, volume, amount) in enumerate(entries):
                entry = bytearray(150)
                entry[:6] = code.encode('ascii')
                struct.pack_into('<H', entry, 32, sequence)
                label = name.encode('gb18030')
                entry[40:40 + len(label)] = label
                cod += entry
                record = bytearray(512)
                struct.pack_into('<5d', record, 4, *prices)
                struct.pack_into('<Q', record, 56, volume)
                struct.pack_into('<d', record, 72, amount)
                md1 += record
            archive.writestr(f'{market}261030.cod', bytes(cod))
            archive.writestr(f'{market}261030.md1', bytes(md1))


class DailyPackageRetentionTests(unittest.TestCase):
    def test_szse_halt_kept_as_no_trade_and_unlisted_zero_price_skipped(self):
        from scripts.etl.tdx_sync.formats import parse_daily
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'daily.zip'
            write_daily_package(path, {
                'sh': [('600000', '浦发银行', (10.0, 10.0, 10.5, 9.8, 10.2), 1000, 1e6)],
                'sz': [('000002', '万科A', (8.71, 0, 0, 0, 0), 0, 0),
                       ('301999', '未上市新股', (0, 0, 0, 0, 0), 0, 0)],
                'bj': [('430001', '北交所示例', (5.0, 5.0, 5.2, 4.9, 5.1), 100, 5e4)],
            })
            rows, meta = parse_daily(path, DAY)
            halted = [r for r in rows if r['ts_code'] == '000002.SZ']
            self.assertEqual(len(halted), 1)
            self.assertEqual(halted[0]['status'], 'no_trade')
            self.assertEqual(halted[0]['previous'], 8.71)
            self.assertEqual(halted[0]['close'], 0)
            self.assertNotIn('301999.SZ', {r['ts_code'] for r in rows})
            self.assertEqual(meta['markets']['SZ'], dict(total=2, no_trade=1, stock_zero_close=1))
            self.assertEqual(meta['markets']['SH']['traded'], 1)

    def test_volume_with_zero_close_is_still_rejected(self):
        from scripts.etl.tdx_sync.formats import parse_daily
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'daily.zip'
            write_daily_package(path, {
                'sh': [('600000', '浦发银行', (10.0, 10.0, 10.5, 9.8, 10.2), 1000, 1e6)],
                'sz': [('000003', '国农科技', (10.0, 10.0, 10.0, 10.0, 0), 500, 0)],
                'bj': [('430001', '北交所示例', (5.0, 5.0, 5.2, 4.9, 5.1), 100, 5e4)],
            })
            with self.assertRaisesRegex(ValueError, 'OHLC'):
                parse_daily(path, DAY)


class AggregateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        (self.root/'data').mkdir();(self.root/'config').mkdir()
        (self.root/'config/market_aggregate_metadata.json').write_text('{"classification":{},"suspensions":{}}')
        (self.root/'stock_industry_base.csv').write_text('ts_code,name,tdx_l1\n600000.SH,银行,银行\n000001.SZ,*ST示例,制造\n')
        self.path=self.root/'data/market.db'
        with sqlite3.connect(self.path) as db:
            db.executescript('CREATE TABLE records(source,source_key,payload); CREATE TABLE market_publications(source,as_of,receipt); CREATE TABLE market_raw_daily(ts_code,trade_date,close,PRIMARY KEY(ts_code,trade_date));')
            for code in ('600000.SH','000001.SZ'):
                db.execute('INSERT INTO records VALUES(?,?,?)',('daily','20261030',json.dumps(dict(ts_code=code,name=code,status='traded'))))
                db.execute('INSERT INTO market_raw_daily VALUES(?,?,?)',(code,DAY,10))
        self.inputs=dict(meta={},prices={code:dict(close=10) for code in ('600000.SH','000001.SZ')},
                         reports={'600000.SH':dict(parent_equity=100,period_end='2026-09-30',announce_date=DAY),
                                  '000001.SZ':dict(parent_equity=-20,period_end='2026-09-30',announce_date=DAY)})
        self.snapshot=patch.object(pb.valuation_data,'snapshot',return_value=self.inputs).start();self.addCleanup(patch.stopall)
        patch.object(pb,'_capital',return_value=(10,dict(source='tdx'))).start()

    def test_signed_equity_and_bank_split(self):
        result=pb.calculate(self.root,DAY)
        self.assertEqual(result['pb'],2.5)  # 200 / (100 - 20), ST included
        self.assertIsNone(result['pb_excluding_bank'])  # nonpositive aggregate denominator
        self.assertEqual(result['all_market']['negative_equity_count'],1)
        self.snapshot.assert_called_once()
        self.assertEqual(self.snapshot.call_args.kwargs,dict(financial_cutoff=DAY))

    def test_idempotent_and_revisions_preserved(self):
        self.inputs['reports']['000001.SZ']['parent_equity']=50
        a=pb.calculate(self.root,DAY);b=pb.calculate(self.root,DAY)
        self.assertTrue(b['unchanged']);self.assertEqual(a['input_signature'],b['input_signature'])
        self.inputs['prices']['000001.SZ']['close']=12
        c=pb.calculate(self.root,DAY);self.assertNotEqual(c['input_signature'],a['input_signature'])
        self.inputs['prices']['000001.SZ']['close']=10
        restored=pb.calculate(self.root,DAY)
        self.assertTrue(restored['unchanged'])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM market_aggregate_run').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM market_aggregate_member').fetchone()[0],4)
            selected=db.execute('SELECT payload FROM market_aggregate_run WHERE id=(SELECT run_id FROM market_aggregate_current)').fetchone()[0]
            self.assertEqual(json.loads(selected)['input_signature'],a['input_signature'])

    def test_missing_input_cannot_publish_partial_pb(self):
        del self.inputs['reports']['000001.SZ']
        r=pb.calculate(self.root,DAY)
        self.assertEqual(r['status'],'blocked');self.assertIsNone(r['pb'])
        self.assertEqual(r['missing_codes'],['000001.SZ'])

    def test_unknown_industry_blocks_ex_bank_only(self):
        self.inputs['reports']['000001.SZ']['parent_equity']=50
        (self.root/'stock_industry_base.csv').write_text('ts_code,name,tdx_l1\n600000.SH,银行,银行\n')
        r=pb.calculate(self.root,DAY)
        self.assertIsNotNone(r['pb']);self.assertIsNone(r['pb_excluding_bank'])
        self.assertEqual(r['status'],'blocked')

    def test_missing_member_not_assumed_delisted_or_suspended(self):
        pb.calculate(self.root,DAY)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM records WHERE json_extract(payload,'$.ts_code')='000001.SZ'")
        del self.inputs['prices']['000001.SZ']
        r=pb.calculate(self.root,DAY)
        self.assertEqual(r['all_market']['target_count'],2);self.assertIsNone(r['pb'])

    def test_verified_suspension_reusable_and_resume_invalidates_old_notice(self):
        meta={'suspensions':{'000001.SZ':dict(since='2026-10-26',name='测试',source='公告')}}
        (self.root/'config/market_aggregate_metadata.json').write_text(json.dumps(meta))
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM records WHERE json_extract(payload,'$.ts_code')='000001.SZ'")
            db.execute("UPDATE market_raw_daily SET trade_date='2026-10-23' WHERE ts_code='000001.SZ'")
        del self.inputs['prices']['000001.SZ']
        a=pb.calculate(self.root,DAY);b=pb.calculate(self.root,DAY)
        self.assertEqual(a['all_market']['missing_count'],0);self.assertTrue(b['unchanged'])
        with sqlite3.connect(self.path) as db:db.execute("UPDATE market_aggregate_stock SET last_seen='2026-10-29' WHERE ts_code='000001.SZ'")
        self.assertEqual(pb.calculate(self.root,DAY)['missing_codes'],['000001.SZ'])

    def test_crash_rolls_back_new_registry_and_does_not_erase_old_result(self):
        pb.calculate(self.root,DAY)
        with patch.object(pb,'_capital',side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError):pb.calculate(self.root,DAY)
        with sqlite3.connect(self.path) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM market_aggregate_run').fetchone()[0],1)

    def test_scope_filters_bj_b_and_not_yet_listed(self):
        for code in ('920001.BJ','900001.SH','200001.SZ','001381.XX'):
            self.assertFalse(pb.hs_a(code))
        self.assertEqual(pb.calculate(self.root,DAY)['all_market']['target_count'],2)

    def test_delisting_is_excluded_but_st_is_retained(self):
        self.assertTrue(pb.in_delisting_period('萃华退'))
        self.assertTrue(pb.in_delisting_period('退市示例'))
        self.assertFalse(pb.in_delisting_period('*ST示例'))
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE records SET payload=? WHERE json_extract(payload,'$.ts_code')='000001.SZ'",
                       (json.dumps(dict(ts_code='000001.SZ', name='示例退', status='traded')),))
        r=pb.calculate(self.root,DAY)
        self.assertEqual(r['all_market']['target_count'],1)
        self.assertEqual(r['excluded_delisting'][0]['ts_code'],'000001.SZ')
        self.assertEqual(r['pb'],1.0)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM records WHERE json_extract(payload,'$.ts_code')='000001.SZ'")
        self.assertEqual(pb.calculate(self.root,DAY)['all_market']['target_count'],1)

    def test_expired_suspension_cannot_supply_a_stale_close(self):
        meta={'suspensions':{'000001.SZ':dict(since='2026-10-26',valid_through='2026-10-29',name='测试',source='公告')}}
        (self.root/'config/market_aggregate_metadata.json').write_text(json.dumps(meta))
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM records WHERE json_extract(payload,'$.ts_code')='000001.SZ'")
            db.execute("UPDATE market_raw_daily SET trade_date='2026-10-23' WHERE ts_code='000001.SZ'")
        del self.inputs['prices']['000001.SZ']
        self.assertEqual(pb.calculate(self.root,DAY)['missing_codes'],['000001.SZ'])

    def test_history_not_fabricated(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE records SET source_key='20261029'")
        with self.assertRaisesRegex(ValueError,'历史'):pb.calculate(self.root,'2026-10-29')

    def test_check_timestamp_is_not_a_new_input_revision(self):
        self.inputs['meta']={'financial_receipt':{'as_of':DAY,'checked_at':'one'}}
        pb.calculate(self.root,DAY)
        self.inputs['meta']['financial_receipt']['checked_at']='two'
        self.assertTrue(pb.calculate(self.root,DAY)['unchanged'])

    def test_saved_metadata_survives_loss_of_original_seed_files(self):
        pb.calculate(self.root,DAY)
        (self.root/'stock_industry_base.csv').unlink()
        (self.root/'config/market_aggregate_metadata.json').unlink()
        self.assertTrue(pb.calculate(self.root,DAY)['unchanged'])

    def test_api_detects_new_input_without_writing_or_falling_back(self):
        from contextlib import closing
        from web.backend.api import market
        self.inputs['reports']['000001.SZ']['parent_equity']=50
        pb.calculate(self.root,DAY)
        with sqlite3.connect(self.path) as db:db.execute('CREATE TABLE market_metadata(key,value)')
        def connection():
            db=sqlite3.connect(self.path);db.execute('PRAGMA query_only=ON')
            return closing(db)
        with patch.object(market,'get_market_db',side_effect=connection),patch.object(market,'calculate_target_position',return_value=.6),patch('web.backend.services.production_market.as_of_day',return_value=DAY):
            self.assertTrue(market._get_current_aggregate()['signal_usable'])
            with sqlite3.connect(self.path) as db:
                db.execute('INSERT INTO market_metadata VALUES(?,?)',('financial_receipt',json.dumps(dict(as_of=DAY,index_sha256='new'))))
            r=market._get_current_aggregate()
            self.assertTrue(r['stale']);self.assertIsNone(r['target_position'])
            self.assertEqual(len(market.get_aggregate_history()['data']),1)

    def _member(self,ts_code):
        with sqlite3.connect(self.path) as db:
            row=db.execute('''SELECT m.payload FROM market_aggregate_member m
                JOIN market_aggregate_current c ON c.run_id=m.run_id WHERE m.ts_code=?''',(ts_code,)).fetchone()
        return json.loads(row[0])

    def test_a_share_only_pricing_and_dual_caliber_equity(self):
        # 600000.SH A+H with BVPS 12; 000001.SZ A+B without BVPS (ratio fallback).
        self.inputs['reports']['600000.SH'].update(report_shares=10,h_shares=4,bvps=12)
        self.inputs['reports']['000001.SZ'].update(report_shares=10,b_shares=2)
        result=pb.calculate(self.root,DAY)
        bank=self._member('600000.SH');st=self._member('000001.SZ')
        self.assertEqual(Decimal(bank['a_shares']),Decimal(6));self.assertEqual(Decimal(bank['non_a_shares']),Decimal(4))
        self.assertEqual(Decimal(bank['market_value']),Decimal(60))       # 10 × A股股本 6, H shares dropped
        self.assertEqual(Decimal(bank['parent_equity']),Decimal(72))      # A股股本 6 × BVPS 12, no preferred/perpetual
        self.assertEqual(Decimal(bank['raw_parent_equity']),Decimal(100)) # FN271 untouched for the CSI view
        self.assertEqual(Decimal(bank['csindex_equity']),Decimal(60))     # 100 × 6/10 A股占比
        self.assertEqual(Decimal(st['a_shares']),Decimal(8));self.assertEqual(Decimal(st['non_a_shares']),Decimal(2))
        self.assertEqual(Decimal(st['parent_equity']),Decimal(-16))       # BVPS missing → -20 × 0.8 ratio fallback
        self.assertEqual(result['pb'],140/56)                             # main: A股市值 ÷ 普通股净资产
        self.assertEqual(result['csindex']['pb'],1.0)                     # CSI: negatives excluded, 60 ÷ 60
        self.assertEqual(result['csindex']['all_market']['excluded_negative_equity_count'],1)
        self.assertIsNone(result['csindex']['pb_excluding_bank'])         # the only ex-bank member is negative

    def test_bh_shares_fallback_from_local_archive_for_old_reports(self):
        self.assertEqual(pb._load_bh_shares(self.root,['600000.SH']),{})  # offline: no archive, no failure
        seed_bh_archive(self.root)
        self.inputs['reports']['600000.SH']['report_shares']=10           # stored report predates FN240/241
        result=pb.calculate(self.root,DAY)
        bank=self._member('600000.SH')
        self.assertEqual(Decimal(bank['a_shares']),Decimal(6))            # H shares found only in the archive
        self.assertEqual(Decimal(bank['non_a_shares']),Decimal(4))
        self.assertEqual(Decimal(bank['market_value']),Decimal(60))
        self.assertEqual(Decimal(bank['csindex_equity']),Decimal(60))
        self.assertEqual(result['pb'],160/40)  # A股市值 60+100 ÷ 普通股净资产 60-20

    def test_api_outputs_both_caliber_target_positions(self):
        from contextlib import closing
        from web.backend.api import market
        self.inputs['reports']['000001.SZ'].update(parent_equity=50)
        self.inputs['reports']['600000.SH']['bvps']=8                     # main 200/130, CSI 200/150
        pb.calculate(self.root,DAY)
        with sqlite3.connect(self.path) as db:db.execute('CREATE TABLE market_metadata(key,value)')
        def connection():
            db=sqlite3.connect(self.path);db.execute('PRAGMA query_only=ON')
            return closing(db)
        position=lambda pb_value:0.4 if pb_value>1.4 else 0.8
        with patch.object(market,'get_market_db',side_effect=connection),patch.object(market,'calculate_target_position',side_effect=position),patch('web.backend.services.production_market.as_of_day',return_value=DAY):
            r=market._get_current_aggregate()
            self.assertTrue(r['signal_usable'])
            self.assertEqual(r['target_position'],0.4);self.assertEqual(r['target_position_pct'],'40.0%')
            self.assertAlmostEqual(r['csindex']['pb'],200/150,places=6)
            self.assertEqual(r['csindex']['target_position'],0.8);self.assertEqual(r['csindex']['target_position_pct'],'80.0%')
            with sqlite3.connect(self.path) as db:db.execute('INSERT INTO market_metadata VALUES(?,?)',('financial_receipt',json.dumps(dict(as_of=DAY,index_sha256='new'))))
            r=market._get_current_aggregate()
            self.assertTrue(r['stale'])
            self.assertIsNone(r['target_position']);self.assertIsNone(r['csindex']['target_position'])
            self.assertIsNone(r['csindex']['target_position_pct'])

    def _seed_enrich_fixture(self):
        with sqlite3.connect(self.path) as db:
            db.executescript(pb.SCHEMA)
            db.execute("INSERT INTO market_aggregate_stock VALUES('000002.SZ','测试停','制造','通达信行业映射','2026-10-20','2026-10-27')")
            db.execute("INSERT INTO market_raw_daily VALUES('000002.SZ','2026-10-27',8.0)")
            db.execute("INSERT INTO records VALUES(?,?,?)",('daily','20261030',json.dumps(dict(ts_code='688613.SH',name='新股测试',status='traded'))))

    def test_enrich_verifies_halt_and_classifies_new_listing_then_publishes(self):
        self._seed_enrich_fixture()
        fields=['51']*45
        fields[1],fields[2]='测试停','000002'
        fields[3]=fields[4]='8.00';fields[5]='0.00';fields[6]='0'
        def tencent(symbols):
            self.assertEqual(symbols,['sz000002'])
            return 'v_sz000002="'+'~'.join(fields)+'";\n'
        asked=[]
        def eastmoney(code):
            asked.append(code)
            return {'data':{'f57':'688613','f58':'新股测试','f127':'通用设备'}} if code=='688613.SH' else {}
        enriched=pb.enrich_missing_metadata(self.root,DAY,fetch_tencent=tencent,fetch_eastmoney=eastmoney)
        self.assertEqual(enriched['errors'],[])
        self.assertEqual(enriched['verified_suspensions'],['000002.SZ'])
        self.assertEqual(enriched['classified_stocks'],['688613.SH'])
        self.assertEqual(asked,['688613.SH'])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT since,valid_through,source FROM market_aggregate_suspension WHERE ts_code='000002.SZ'").fetchone(),
                             ('2026-10-28','2026-10-30','tencent_suspension_verified'))
            self.assertEqual(db.execute("SELECT industry,classification_source FROM market_aggregate_stock WHERE ts_code='688613.SH'").fetchone(),
                             ('通用设备','eastmoney_industry_auto'))
        self.inputs['prices']['688613.SH']=dict(close=10)
        for code,equity in (('688613.SH',40),('000002.SZ',20)):
            self.inputs['reports'][code]=dict(parent_equity=equity,period_end='2026-09-30',announce_date=DAY)
        result=pb.calculate(self.root,DAY)
        self.assertEqual(result['status'],'ready')
        self.assertAlmostEqual(result['pb'],380/140)  # suspended member priced from verified last close
        self.assertEqual(result['pb_excluding_bank'],7.0)
        self.assertEqual(result['missing_codes'],[])
        self.assertEqual(result['unknown_industry_codes'],[])

    def test_enrich_records_network_failures_without_raising(self):
        self._seed_enrich_fixture()
        def tencent(symbols):raise OSError('网络不可达')
        def eastmoney(code):raise TimeoutError('东财超时')
        enriched=pb.enrich_missing_metadata(self.root,DAY,fetch_tencent=tencent,fetch_eastmoney=eastmoney)
        self.assertEqual(enriched['verified_suspensions'],[])
        self.assertEqual(enriched['classified_stocks'],[])
        self.assertEqual(len(enriched['errors']),2)

    def test_api_keeps_whole_market_signal_when_only_ex_bank_missing(self):
        from contextlib import closing
        from web.backend.api import market
        self.inputs['reports']['000001.SZ']['parent_equity']=50
        (self.root/'stock_industry_base.csv').write_text('ts_code,name,tdx_l1\n600000.SH,银行,银行\n')
        saved=pb.calculate(self.root,DAY)
        self.assertEqual(saved['status'],'blocked')
        self.assertIsNotNone(saved['pb']);self.assertIsNone(saved['pb_excluding_bank'])
        with sqlite3.connect(self.path) as db:db.execute('CREATE TABLE market_metadata(key,value)')
        def connection():
            db=sqlite3.connect(self.path);db.execute('PRAGMA query_only=ON')
            return closing(db)
        with patch.object(market,'get_market_db',side_effect=connection),patch.object(market,'calculate_target_position',return_value=.6),patch('web.backend.services.production_market.as_of_day',return_value=DAY):
            r=market._get_current_aggregate()
            self.assertFalse(r['stale']);self.assertTrue(r['signal_usable'])
            self.assertEqual(r['target_position'],.6);self.assertEqual(r['target_position_pct'],'60.0%')
            del self.inputs['reports']['000001.SZ']
            blocked=pb.calculate(self.root,DAY)
            self.assertIsNone(blocked['pb'])
            r=market._get_current_aggregate()
            self.assertFalse(r['stale']);self.assertFalse(r['signal_usable'])
            self.assertIsNone(r['target_position'])
            with sqlite3.connect(self.path) as db:db.execute('INSERT INTO market_metadata VALUES(?,?)',('financial_receipt',json.dumps(dict(as_of=DAY,index_sha256='new'))))
            r=market._get_current_aggregate()
            self.assertTrue(r['stale']);self.assertFalse(r['signal_usable'])
            self.assertIsNone(r['target_position'])


    def test_unlisted_no_trade_ipo_is_excluded_without_blocking_pb(self):
        with sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO records(source,source_key,payload) VALUES('daily',?,?)",
                (
                    DAY.replace('-', ''),
                    json.dumps(dict(ts_code='301661.SZ', name='猎奇智能', previous=97.53, status='no_trade')),
                ),
            )
        with patch.object(
            pb,
            '_capital',
            side_effect=lambda inp, code, day, meta: (None, dict(reason='official_capital_unavailable'))
            if code == '301661.SZ'
            else (10, dict(source='tdx')),
        ):
            r = pb.calculate(self.root, DAY)
        self.assertIsNotNone(r['pb'])
        self.assertEqual(r['missing_codes'], [])
        self.assertEqual(r['all_market']['target_count'], 2)
        self.assertEqual([e['ts_code'] for e in r['excluded_unlisted']], ['301661.SZ'])
        self.assertEqual(r['excluded_delisting'], [])
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM market_aggregate_stock WHERE ts_code='301661.SZ'").fetchone())

    def test_tracked_member_with_missing_history_is_not_silently_excluded(self):
        # 已在 market_aggregate_stock 中跟踪的老股，即使缺失日线历史且当日 no_trade，也不能被当成未上市新股剔除
        pb.calculate(self.root, DAY)
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM market_raw_daily WHERE ts_code='000001.SZ'")
            db.execute(
                "UPDATE records SET payload=? WHERE source='daily' AND json_extract(payload,'$.ts_code')='000001.SZ'",
                (json.dumps(dict(ts_code='000001.SZ', name='银行甲', previous=10.0, status='no_trade')),),
            )
        del self.inputs['prices']['000001.SZ']
        del self.inputs['reports']['000001.SZ']
        r = pb.calculate(self.root, DAY)
        self.assertEqual(r['status'], 'blocked')
        self.assertEqual(r['missing_codes'], ['000001.SZ'])
        self.assertEqual(r['excluded_unlisted'], [])


class AutomaticPBTests(unittest.TestCase):
    def test_worker_runs_once_per_revision_and_records_retryable_failure(self):
        from operations import data_center_worker as worker
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);(root/'data/data_center').mkdir(parents=True);(root/'config').mkdir();(root/'scripts/etl').mkdir(parents=True)
            with sqlite3.connect(root/'data/market.db') as db:db.execute('CREATE TABLE market_metadata(key,value)')
            for file in ('scripts/etl/market_aggregate.py','config/market_aggregate_metadata.json','stock_industry_base.csv'):(root/file).write_text('fixture')
            with patch.object(worker,'ROOT',root),patch.object(subprocess,'run') as run:
                worker.auto_market_pb(DAY,dict(signature='one'));worker.auto_market_pb(DAY,dict(signature='one'))
                self.assertEqual(run.call_count,1)
                self.assertIn('--auto-market-pb',run.call_args.args[0])
                run.side_effect=RuntimeError('compute failed')
                with patch.object(worker.traceback,'print_exc'):
                    worker.auto_market_pb(DAY,dict(signature='two'))
                marker=json.loads((root/'data/data_center/market-pb-auto.json').read_text())
                self.assertEqual(marker['status'],'error')
                worker.auto_market_pb(DAY,dict(signature='two'));self.assertEqual(run.call_count,2)

    def test_valuation_data_snapshot_falls_back_to_tdx_financial_history(self):
        from web.backend.services import valuation_data
        from scripts.etl.build_tdx_financial_history import _classify_announce_date
        # _classify_announce_date: 正常披露日 verified=1；缺失/非法/远晚补录日 verified=0
        self.assertEqual(_classify_announce_date('2026-09-30', '2026-10-31'), ('2026-10-31', '2026-10-31', 1))
        self.assertEqual(_classify_announce_date('2026-09-30', None), ('2026-10-31', None, 0))
        self.assertEqual(_classify_announce_date('2020-09-30', '2023-05-01'), ('2020-10-31', '2023-05-01', 0))

        with sqlite3.connect(':memory:') as db:
            db.row_factory=sqlite3.Row
            db.executescript('''
                CREATE TABLE market_raw_daily(ts_code TEXT,trade_date TEXT,close REAL);
                CREATE TABLE records(source TEXT,source_key TEXT,ts_code TEXT,effective_date TEXT,payload TEXT);
                CREATE TABLE imports(source TEXT,source_key TEXT,sha256 TEXT,reader_version INTEGER);
                CREATE TABLE market_metadata(key TEXT,value TEXT);
                CREATE TABLE market_valuation_evidence(ts_code TEXT,kind TEXT,provider TEXT,observed_at TEXT,payload TEXT,sha256 TEXT);
                CREATE TABLE tdx_financial_history(
                    ts_code TEXT,period_end TEXT,announce_date TEXT,bvps REAL,
                    parent_equity REAL,parent_profit REAL,report_shares REAL,source TEXT,
                    raw_announce_date TEXT,announce_date_verified INTEGER NOT NULL DEFAULT 0
                );
            ''')
            for code in ('000001.SZ','688121.SH','688122.SH','688123.SH'):
                db.execute("INSERT INTO market_raw_daily VALUES(?,'2026-12-04',1.0)",(code,))
            # 000001.SZ exists in records(financial) -> must NOT be overridden by tdx_financial_history
            db.execute(
                "INSERT INTO records VALUES('financial','20260930','000001.SZ','2026-10-25',?)",
                (json.dumps(dict(ts_code='000001.SZ',period_end='2026-09-30',announce_date='2026-10-25',bvps=20.0,parent_equity=200.0)),),
            )
            db.execute("INSERT INTO tdx_financial_history VALUES('000001.SZ','2026-09-30','2026-10-25',99.0,999.0,0.0,10.0,'tdx_financial_package','2026-10-25',1)")
            # 688121.SH missing in records(financial), has verified 2026-09-30 + future 2026-12-31
            db.execute("INSERT INTO tdx_financial_history VALUES('688121.SH','2026-09-30','2026-10-31',9.1253,2131804416.0,0.0,0.0,'tdx_financial_package','2026-10-31',1)")
            db.execute("INSERT INTO tdx_financial_history VALUES('688121.SH','2026-12-31','2026-12-10',1.0,100.0,0.0,0.0,'tdx_financial_package','2026-12-10',1)")
            # 688122.SH: only imputed/unverified announce_date (verified=0) -> MUST NOT be accepted
            db.execute("INSERT INTO tdx_financial_history VALUES('688122.SH','2026-09-30','2026-10-31',5.0,500.0,0.0,0.0,'tdx_financial_package',NULL,0)")
            # 688123.SH: latest verified report (2026-12-31) has NULL parent_equity -> MUST NOT fall back to older 2026-09-30 report
            db.execute("INSERT INTO tdx_financial_history VALUES('688123.SH','2026-09-30','2026-10-25',5.0,500.0,0.0,0.0,'tdx_financial_package','2026-10-25',1)")
            db.execute("INSERT INTO tdx_financial_history VALUES('688123.SH','2026-12-31','2026-12-01',NULL,NULL,0.0,0.0,'tdx_financial_package','2026-12-01',1)")
            snap=valuation_data.snapshot(db,['000001.SZ','688121.SH','688122.SH','688123.SH'],'2026-12-04',financial_cutoff='2026-12-04')
            self.assertEqual(snap['reports']['000001.SZ']['bvps'],20.0)
            self.assertEqual(snap['reports']['688121.SH']['period_end'],'2026-09-30')
            self.assertAlmostEqual(snap['reports']['688121.SH']['bvps'],9.1253,places=4)
            self.assertAlmostEqual(snap['reports']['688121.SH']['parent_equity'],2131804416.0,places=1)
            self.assertEqual(snap['reports']['688121.SH']['fallback'],'tdx_financial_history')
            self.assertNotIn('688122.SH',snap['reports'])
            self.assertNotIn('688123.SH',snap['reports'])


if __name__=='__main__':unittest.main()
