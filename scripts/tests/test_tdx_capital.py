import json
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

from scripts.etl.tdx_sync.shares import ingest_bundle, observed_shares, parse_base


def dbf(records):
    fields=[('SC',1),('GPDM',6),('ZGB',16),('GXRQ',8)]
    start=32+32*len(fields)+1
    size=1+sum(width for _,width in fields)
    header=bytearray(32)
    struct.pack_into('<IHH',header,4,len(records),start,size)
    for name,width in fields:
        descriptor=bytearray(32);descriptor[:len(name)]=name.encode();descriptor[11]=ord('C');descriptor[16]=width
        header.extend(descriptor)
    header.append(13)
    for record in records:
        header.extend(b' '+b''.join(str(value).encode().ljust(width) for value,(_,width) in zip(record,fields)))
    return bytes(header)


class CapitalTests(unittest.TestCase):
    def test_schema_units_invalid_rows_and_duplicate(self):
        rows,issues=parse_base(dbf([('1','600000','123.45','20261026'),('0','000001','-1','20261026')]))
        self.assertEqual(rows[0]['total_shares'],'1234500.00')
        self.assertEqual(len(issues),1)
        with self.assertRaises(ValueError):
            parse_base(b'x')
        with self.assertRaisesRegex(ValueError,'Duplicate'):
            parse_base(dbf([('1','600000','123','20261026')]*2))

    def test_versions_idempotence_and_no_future_observation(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);database=root/'capital.sqlite'
            for index,(stamp,shares) in enumerate((('2026-10-27T16:00:00+08:00','123'),('2026-10-28T16:00:00+08:00','456'))):
                bundle=root/f'{index}.zip'
                with zipfile.ZipFile(bundle,'w') as archive:
                    archive.writestr('manifest.json',json.dumps(dict(CapturedAt=stamp)))
                    archive.writestr('capital/base.dbf',dbf([('1','600000',shares,'20261026')]))
                self.assertTrue(ingest_bundle(bundle,database)['changed'])
                self.assertFalse(ingest_bundle(bundle,database)['changed'])
            self.assertIsNone(observed_shares(database,'600000.SH','2026-10-27T15:59:59+08:00'))
            row=observed_shares(database,'600000.SH','2026-10-27T17:00:00+08:00')
            self.assertEqual(row['total_shares'],'1230000')
            self.assertFalse(row['effective_date_verified'])
            self.assertEqual(observed_shares(database,'600000.SH','2026-10-28T17:00:00+08:00')['total_shares'],'4560000')
            with self.assertRaises(ValueError):
                observed_shares(database,'600000.SH','2026-10-29')
