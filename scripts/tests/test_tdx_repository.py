import json
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest

from scripts.etl.tdx_sync.history import import_day
from scripts.etl.tdx_sync.repository import LocalRepository, load_category15_adjustments
from scripts.etl.tdx_sync.shadow import ShadowStore


def cat15_fixture(directory):
    database = Path(directory) / 'official.sqlite'
    store = ShadowStore(database)
    with store.conn:
        for day, close in (('2026-01-05', 10), ('2026-01-06', 8)):
            store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',
                               ('600000.SH', day, close, close, close, close, 100, close * 100))
        store.replace('gbbq', 'current', 'special',
                      [dict(ts_code='600000.SH', event_date='2026-01-06', category=15,
                            value1=0, value2=0, value3=10, value4=0)], {})
    store.close()
    return database


class RepositoryTests(unittest.TestCase):
    def test_category15_verified_ratio_is_applied(self):
        with tempfile.TemporaryDirectory() as directory:
            database = cat15_fixture(directory)
            for mode in ('ratio', 'affine'):
                with LocalRepository(database, category15_adjustments={
                        '600000.SH|2026-01-06': {'price_ratio': '0.8'}}) as repo:
                    result = repo.adjusted('600000.SH', '20260105', '20260106', mode=mode)
                    self.assertEqual([b.close for b in result['bars']], [8, 8])
                with LocalRepository(database, category15_adjustments={
                        ('600000.SH', '2026-01-06'): {'price_ratio': '1'}}) as repo:
                    result = repo.adjusted('600000.SH', '20260105', '20260106', mode=mode)
                    self.assertEqual(result['steps'], ())
                    self.assertEqual([b.close for b in result['bars']], [10, 8])

    def test_category15_missing_entry_keeps_failing_closed(self):
        from scripts.etl.tdx_sync.adjust_prices import UnsupportedCorporateAction
        with tempfile.TemporaryDirectory() as directory:
            database = cat15_fixture(directory)
            for adjustments in ({}, {'600000.SH|2026-01-07': {'price_ratio': '1'}}):
                with LocalRepository(database, category15_adjustments=adjustments) as repo:
                    with self.assertRaises(UnsupportedCorporateAction):
                        repo.adjusted('600000.SH', '20260105', '20260106', mode='affine')

    def test_load_category15_adjustments_missing_and_cached(self):
        from scripts.etl.tdx_sync import repository
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cat15.json'
            self.assertEqual(load_category15_adjustments(path), {})
            payload = dict(schema_version=1, entries={'600000.SH|2026-01-06': {'price_ratio': '1'}})
            path.write_text(json.dumps(payload), encoding='utf-8')
            first = load_category15_adjustments(path)
            self.assertEqual(first['600000.SH|2026-01-06']['price_ratio'], '1')
            self.assertIs(load_category15_adjustments(path), first)
            payload['entries']['600000.SH|2026-01-07'] = {'price_ratio': '0.8'}
            path.write_text(json.dumps(payload), encoding='utf-8')
            os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            self.assertEqual(load_category15_adjustments(path), payload['entries'])

    def test_old_unvalidated_action_blocks_crossing_window_only(self):
        from scripts.etl.tdx_sync.adjust_prices import UnsupportedCorporateAction
        with tempfile.TemporaryDirectory() as directory:
            database=Path(directory)/'official.sqlite'
            store=ShadowStore(database)
            with store.conn:
                for day in ('2026-01-05','2026-01-07'):
                    store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)',('600000.SH',day,10,10,10,10,100,1000))
            store.replace('gbbq','current','special',[dict(ts_code='600000.SH',event_date='2026-01-06',category=15,value1=0,value2=0,value3=10,value4=0)],{})
            store.close()
            with LocalRepository(database) as repo:
                with self.assertRaises(UnsupportedCorporateAction):repo.adjusted('600000.SH','20260105','20260107',mode='affine')
                result=repo.adjusted('600000.SH','20260107','20260107',mode='affine')
                self.assertEqual(len(result['bars']),1)
                self.assertEqual(result['bars'][0].close,10)

    def test_priority_adjustment_and_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            day = root / 'sh600000.day'
            day.write_bytes(struct.pack('<IIIIIfII', 20260105, 1000, 1100, 900, 1000, 100., 10, 0)
                            + struct.pack('<IIIIIfII', 20260106, 1000, 1100, 900, 1000, 100., 10, 0))
            history, official = root/'history.db', root/'official.db'
            self.assertTrue(import_day(day, history)['changed'])
            self.assertFalse(import_day(day, history)['changed'])
            store = ShadowStore(official)
            with store.conn:
                store.conn.execute('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)', ('600000.SH','2026-01-06',9,10,8,9,11,110))
                event = dict(event_date='2026-01-06', category=1, value1=10, value2=0, value3=0, value4=0)
                store.conn.execute('INSERT INTO records VALUES(?,?,?,?,?,?)', ('gbbq','all','0','600000.SH','2026-01-06',json.dumps(event)))
                for i, (period, disclosed) in enumerate((('2025-09-30','2025-10-30'), ('2025-12-31','2026-03-30'))):
                    financial = dict(ts_code='600000.SH',period_end=period,announce_date=disclosed)
                    store.conn.execute('INSERT INTO records VALUES(?,?,?,?,?,?)', ('financial',period,str(i),'600000.SH',disclosed,json.dumps(financial)))
            store.close()
            with LocalRepository(official, history) as repo:
                rows = repo.daily('600000.SH','20260105','20260106')
                self.assertEqual([r['source'] for r in rows], ['windows_history','official'])
                self.assertEqual(rows[-1]['close'], 9)
                self.assertEqual(repo.latest('600000.SH','20260106')['source'],'official')
                self.assertEqual(repo.latest('600000.SH','20260105')['source'],'windows_history')
                adjusted = repo.adjusted('600000.SH','20260105','20260106',mode='affine')
                self.assertEqual([b.close for b in adjusted['bars']], [9,9])
                self.assertEqual(repo.financial('600000.SH','20260106')['period_end'], '2025-09-30')
                self.assertFalse(repo.financial('600000.SH','20260106')['point_in_time_safe'])
                with self.assertRaises(sqlite3.OperationalError):
                    repo.official.execute('DELETE FROM daily_price')
            # A broken refresh leaves the old stock history intact.
            day.write_bytes(day.read_bytes() + b'x')
            with self.assertRaises(ValueError):
                import_day(day, history)
            with LocalRepository(official, history) as repo:
                self.assertEqual(len(repo.daily('600000.SH','20260105','20260106')), 2)
            with self.assertRaises(ValueError):
                day.write_bytes(struct.pack('<IIIIIfII', 20260105,1000,1100,900,1000,100.,10,0))
                import_day(day, official)


if __name__ == '__main__':
    unittest.main()
