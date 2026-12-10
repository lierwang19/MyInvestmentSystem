from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest

from scripts.etl.tdx_sync.history import import_day
from scripts.etl.tdx_sync.shadow import ShadowStore
from scripts.tools.backfill_tdx_history import compare


class HistoryAuditTests(unittest.TestCase):
    def test_overlap_precision_missing_and_actual_difference(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, history, official = root/'sh600000.day', root/'history.sqlite', root/'official.sqlite'
            source.write_bytes(struct.pack('<IIIIIfII',20260105,1000,1100,900,1000,123.456,100,0))
            import_day(source, history)
            store = ShadowStore(official)
            with store.conn:
                store.conn.executemany('INSERT INTO daily_price VALUES(?,?,?,?,?,?,?,?)', [
                    ('600000.SH','2026-01-05',10,11,9,10,100,123.456),
                    ('600000.SH','2026-01-06',10,11,9,10,100,123.456)])
            result = compare(history, official)
            self.assertTrue(result['overlap_passed'])
            self.assertEqual(result['matched'], 1)
            self.assertEqual(result['missing_history'], 1)
            with store.conn:
                store.conn.execute('UPDATE daily_price SET close=10.01 WHERE trade_date=?',('2026-01-05',))
            self.assertEqual(compare(history, official)['differences'][0]['fields'], ['close'])
            store.close()

    def test_shorter_valid_file_does_not_replace_history(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source, history = root/'sz000001.day',root/'history.sqlite'
            records=[struct.pack('<IIIIIfII',day,1000,1100,900,1000,100.,100,0) for day in (20260105,20260106)]
            source.write_bytes(b''.join(records))
            import_day(source,history)
            source.write_bytes(records[1])
            with self.assertRaisesRegex(ValueError,'shrink'):
                import_day(source,history)
            with sqlite3.connect(history) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM history_price').fetchone()[0],2)
