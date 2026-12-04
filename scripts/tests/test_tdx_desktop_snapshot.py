"""A rehearsal must reject gaps and isolate intraday bars before publishing."""
import json
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools/tdx_desktop'))
from validate_snapshot import validate


class DesktopSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.reference=self.root/'reference.db'
        c=sqlite3.connect(self.reference)
        c.execute('CREATE TABLE daily_price(ts_code,trade_date,open,high,low,close,volume,amount)')
        for code in ['600000.SH','000001.SZ','920002.BJ']:
            c.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',(code,'2026-10-26',10,11,9,10.5,123456789,12345.678))
        c.commit();c.close()

    def tearDown(self):self.tmp.cleanup()

    def independent(self):
        from independent_reference import URL, FILTER
        conn=sqlite3.connect(self.reference)
        conn.execute("UPDATE daily_price SET trade_date='2026-10-23'")
        conn.commit();conn.close()
        stamp=int(datetime(2026,10,26,15,1,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp())
        rows=[dict(f12=code,f13=market,f2=10.5,f17=10,f15=11,f16=9,
                   f5=1234567.89,f6=12345.678,f124=stamp)
              for code,market in [('600000',1),('000001',0),('920002',0)]]
        value=dict(schema_version=1,provider='eastmoney_postclose',endpoint=URL,
            universe_filter=FILTER,as_of='2026-10-26',started_at='2026-10-26T17:00:00+08:00',
            finished_at='2026-10-26T17:01:00+08:00',pages=[dict(data=dict(total=3,diff=rows))])
        path=self.root/'independent.json';path.write_text(json.dumps(value))
        return path,value

    def test_official_day_outage_accepts_complete_independent_evidence(self):
        evidence,_=self.independent()
        r=validate(self.bundle(),self.reference,self.root/'independent','20261026',
                   independent_evidence=evidence)
        self.assertTrue(r['passed']);self.assertFalse(r['pending_reference'])
        self.assertEqual(r['acceptance_reference']['mode'],'independent_postclose')
        self.assertTrue((self.root/'independent/validation/market.db').exists())

    def test_independent_missing_stock_cannot_take_over(self):
        evidence,_=self.independent()
        r=validate(self.bundle(missing=True),self.reference,self.root/'independent-gap','20261026',
                   independent_evidence=evidence)
        self.assertFalse(r['passed']);self.assertIn('920002.BJ',r['daily']['missing'])

    def test_independent_evidence_rejects_stale_partial_deleted_and_wrong_price(self):
        evidence,value=self.independent()
        import copy
        for case in ('stale','partial','deleted','wrong_price','duplicate','new_listing'):
            with self.subTest(case=case):
                changed=copy.deepcopy(value);data=changed['pages'][0]['data']
                if case=='stale':data['diff'][0]['f124']-=86400
                if case=='partial':data['total']=4
                if case=='deleted':data['diff'].pop();data['total']=2
                if case=='wrong_price':data['diff'][0]['f2']=10.6
                if case=='duplicate':data['diff'].append(data['diff'][0]);data['total']=4
                if case=='new_listing':
                    row=copy.deepcopy(data['diff'][0]);row['f12']='600001';data['diff'].append(row);data['total']=4
                evidence.write_text(json.dumps(changed))
                output=self.root/case
                r=validate(self.bundle(),self.reference,output,'20261026',independent_evidence=evidence)
                self.assertFalse(r['passed']);self.assertFalse((output/'validation/market.db').exists())

    def bundle(self,missing=False,bad_ohlc=False):
        p=self.root/'client.zip'
        with zipfile.ZipFile(p,'w') as z:
            z.writestr('manifest.json',json.dumps(dict(ClientRoot='synthetic',DailyTailRecords=16)))
            for name in ['sh600000','sz000001','bj920002']:
                if missing and name.startswith('bj'):continue
                # The current session's unfinished bar must never enter the completed-day DB.
                raw=b''.join(struct.pack('<IIIIIfII',day,1000,1100,1200 if bad_ohlc else 900,1050,12345.678,123456792,0) for day in [20261026,20261027])
                z.writestr('daily/'+name+'.day',raw)
            for period in ['20241231','20250630','20251231','20260331','20260630','20260930']:
                values=[0.0]*584;values[3]=5;values[237]=100;values[307]=1;values[313]=int(period[2:])
                raw=struct.pack('<hIHIII',1,int(period),1,0,584*4,0)+struct.pack('<6scI',b'600000',b'\0',31)+struct.pack('<584f',*values)
                z.writestr('gpcw'+period+'.dat',raw)
        return p

    def test_complete_snapshot_excludes_intraday_and_is_idempotent(self):
        bundle=self.bundle();output=self.root/'accepted'
        r=validate(bundle,self.reference,output,'20261026')
        self.assertTrue(r['passed']);self.assertEqual(r['daily']['volume_float32_rounding'],3)
        validate(bundle,self.reference,output,'20261026')
        c=sqlite3.connect(output/'validation/market.db')
        self.assertEqual(c.execute('SELECT count(*) FROM daily_price').fetchone()[0],3)
        self.assertEqual(c.execute('SELECT max(trade_date) FROM daily_price').fetchone()[0],'2026-10-26');c.close()

    def test_missing_stock_is_not_published(self):
        output=self.root/'rejected';r=validate(self.bundle(missing=True),self.reference,output,'20261026')
        self.assertFalse(r['passed']);self.assertEqual(r['daily']['missing'],['920002.BJ'])
        self.assertFalse((output/'validation/market.db').exists())

    def test_removed_from_current_catalog_is_still_required_for_historical_day(self):
        bundle=self.bundle(missing=True)
        with zipfile.ZipFile(bundle,'a') as z:
            z.writestr('catalog/security-catalog.json',json.dumps(dict(SchemaVersion=1,
                CapturedAt='2026-10-27T09:00:00+08:00',Markets=[dict(Market='BJ',
                Status='recognized_50_360',Codes=[],SourceSHA256='a'*64)])))
            z.writestr('daily/bj920002.day',struct.pack('<IIIIIfII',20261023,1000,1100,900,1050,12345.678,123456792,0))
        output=self.root/'historical-gap';r=validate(bundle,self.reference,output,'20261026')
        detail=r['daily']['missing_details'][0]
        self.assertFalse(r['passed']);self.assertEqual(r['daily']['expected_traded'],3)
        self.assertEqual(detail['latest_client_date'],'2026-10-23')
        self.assertEqual(detail['file_status'],'stale')
        self.assertIs(detail['present_in_capture_catalog'],False)
        self.assertFalse((output/'validation/market.db').exists())

    def test_unknown_catalog_does_not_guess_membership_or_suppress_gap(self):
        bundle=self.bundle(missing=True)
        with zipfile.ZipFile(bundle,'a') as z:
            z.writestr('catalog/security-catalog.json',json.dumps(dict(SchemaVersion=1,
                CapturedAt='2026-10-27T09:00:00+08:00',Markets=[dict(Market='BJ',
                Status='unavailable_or_unrecognized')])))
        r=validate(bundle,self.reference,self.root/'unknown-catalog','20261026')
        self.assertFalse(r['passed']);detail=r['daily']['missing_details'][0]
        self.assertIsNone(detail['present_in_capture_catalog']);self.assertEqual(detail['file_status'],'absent')

    def test_invalid_catalog_is_diagnostic_only_and_cannot_hide_missing_stock(self):
        bundle=self.bundle(missing=True)
        with zipfile.ZipFile(bundle,'a') as z:
            z.writestr('catalog/security-catalog.json',json.dumps(dict(SchemaVersion=1,
                CapturedAt='2026-10-27T09:00:00+08:00',Markets=[dict(Market='BJ',
                Status='recognized_50_360',Codes=['600000'])])))
        r=validate(bundle,self.reference,self.root/'invalid-catalog','20261026')
        self.assertFalse(r['passed']);self.assertEqual(r['daily']['missing'],['920002.BJ'])
        self.assertEqual(r['catalog_diagnostic_error'],'unrecognized_catalog_evidence')

    def test_reference_outage_keeps_capture_pending_without_publication(self):
        missing_reference=self.root/'not-yet-downloaded.db';output=self.root/'pending'
        r=validate(self.bundle(),missing_reference,output,'20261026',allow_missing_reference=True)
        self.assertTrue(r['self_valid']);self.assertTrue(r['pending_reference']);self.assertFalse(r['passed'])
        self.assertFalse((output/'validation/market.db').exists())
        # Once official data recovers, the identical capture can be validated without GUI download.
        r=validate(self.root/'client.zip',self.reference,output,'20261026')
        self.assertTrue(r['passed']);self.assertTrue((output/'validation/market.db').exists())

    def test_invalid_ohlc_is_not_published(self):
        output=self.root/'malformed'
        with self.assertRaises(ValueError):validate(self.bundle(bad_ohlc=True),self.reference,output,'20261026')
        self.assertFalse((output/'validation/market.db').exists())

if __name__=='__main__':unittest.main()
