import unittest
import tempfile
import struct
from pathlib import Path
import zipfile
from scripts.tools.verify_tdx_historical_daily import comparison,zero_close_evidence
from scripts.tools.verify_tdx_unexplained import classify_verification


class OfficialHistoricalTests(unittest.TestCase):
    def test_batch_classifies_against_recorded_audit_values(self):
        expected=dict(local_close=10,production_close=9)
        self.assertEqual(classify_verification(expected,dict(official=dict(status='traded',close=10))), 'official_confirms_local_raw')
        self.assertEqual(classify_verification(expected,dict(official=dict(status='traded',close=9))), 'official_confirms_production')
        self.assertEqual(classify_verification(expected,dict(official=dict(status='traded',close=8))), 'neither_matches')
        self.assertEqual(classify_verification(expected,None), 'verification_unavailable')
        self.assertEqual(classify_verification(expected,dict(official=dict(status='no_trade',close=10))), 'official_no_trade_conflict')
    def test_independent_price_confirmation_does_not_assume_production_is_truth(self):
        result=comparison('600000.SH',dict(status='traded',close=10),dict(close=10),dict(close=9))
        self.assertTrue(result['local_close_matches'])
        self.assertFalse(result['production_close_matches'])
        self.assertFalse(result['local_no_trade_absence_consistent'])

    def test_zero_close_record_is_preserved_as_evidence_not_a_candle(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'daily.zip'
            cod=bytearray(150);cod[:6]=b'000593'
            md1=bytearray(512);struct.pack_into('<5d',md1,4,8.71,0,0,0,0)
            with zipfile.ZipFile(path,'w') as archive:
                archive.writestr('sz251027.cod',cod)
                archive.writestr('sz251027.md1',md1)
            evidence=zero_close_evidence(path,'20251027','000593.SZ')
            self.assertEqual(evidence['previous'],8.71)
            self.assertEqual(evidence['volume'],0)
            self.assertEqual(evidence['status'],'zero_close_no_trade_quote')

    def test_zero_volume_quote_is_not_a_missing_traded_candle(self):
        result=comparison('600000.SH',dict(status='no_trade',close=10),None,dict(close=10))
        self.assertTrue(result['local_no_trade_absence_consistent'])
        self.assertTrue(result['production_close_matches'])
        result=comparison('600000.SH',None,None,dict(close=None))
        self.assertFalse(result['local_no_trade_absence_consistent'])
