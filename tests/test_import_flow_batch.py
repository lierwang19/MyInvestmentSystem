import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import web.backend.database as db_mod
from web.backend.api import import_flow


SAMPLE_DIR = Path(os.environ.get("MIS_TEST_HUALIN_SAMPLE_DIR", "")) if os.environ.get("MIS_TEST_HUALIN_SAMPLE_DIR") else None


def _make_hualin_tsv(rows: list[list[str]]) -> bytes:
    header = [
        "成交日期", "业务名称", "证券代码", "证券名称", "成交价格", "成交数量",
        "剩余数量", "成交金额", "清算金额", "剩余金额", "佣金", "印花税",
        "过户费", "结算费", "附加费", "成交编号", "股东代码",
    ]
    lines = ["\t".join(f'="{h}"' for h in header)]
    for r in rows:
        lines.append("\t".join(r))
    return ("\r\n".join(lines) + "\r\n").encode("gb18030")


class ImportFlowBatchTest(unittest.TestCase):
    def _build_client(self):
        app = FastAPI()
        app.include_router(import_flow.router, prefix="/api")
        return TestClient(app)

    def test_batch_sorts_by_actual_data_date_not_filename(self):
        """Files uploaded in reverse/misleading filename order must be imported chronologically."""
        # File named "01_later.xls" actually sells on 2024-02-05;
        # File named "99_earlier.xls" actually buys on 2024-01-10.
        buy_bytes = _make_hualin_tsv([
            [
                '="20240110"', '="证券买入"', '="600519"', '="贵州茅台"',
                "1600.000", "100", "100", "160000.000", "-160020.000", "40000.000",
                "20.00", "0.000", "0.000", "0.00", "0.00", '="T1001"', '="A123"',
            ]
        ])
        sell_bytes = _make_hualin_tsv([
            [
                '="20240205"', '="证券卖出"', '="600519"', '="贵州茅台"',
                "1700.000", "100", "0", "170000.000", "169810.000", "209810.000",
                "20.00", "170.000", "0.000", "0.00", "0.00", '="T2001"', '="A123"',
            ]
        ])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "user_data.db"
            with patch.object(db_mod, "DB_PATH", str(tmp_db)):
                db_mod.init_db()
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO accounts (id, name, cash_balance) VALUES (?, ?, ?)",
                        ("acc_batch", "批量测试", 200000.0),
                    )
                    conn.commit()

                client = self._build_client()
                resp = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_batch", "broker_type": "hualin"},
                    files=[
                        ("files", ("01_later.xls", sell_bytes, "application/vnd.ms-excel")),
                        ("files", ("99_earlier.xls", buy_bytes, "application/vnd.ms-excel")),
                    ],
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["files_count"], 2)
                self.assertEqual(
                    [f["filename"] for f in body["ordered_files"]],
                    ["99_earlier.xls", "01_later.xls"],
                )
                self.assertEqual(body["result"]["transactions"]["inserted"], 2)
                self.assertEqual(body["skipped_sells"], [])

                # Re-importing the same batch is 100% idempotent
                resp2 = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_batch", "broker_type": "hualin"},
                    files=[
                        ("files", ("01_later.xls", sell_bytes, "application/vnd.ms-excel")),
                        ("files", ("99_earlier.xls", buy_bytes, "application/vnd.ms-excel")),
                    ],
                )
                self.assertEqual(resp2.status_code, 200, resp2.text)
                body2 = resp2.json()
                self.assertEqual(body2["result"]["transactions"]["inserted"], 0)
                self.assertEqual(body2["result"]["transactions"]["skipped"], 2)

    def test_batch_rejects_bad_file_before_writing_db(self):
        """If any file in the batch fails validation/parsing, zero records are written."""
        good_bytes = _make_hualin_tsv([
            [
                '="20240110"', '="证券买入"', '="600519"', '="贵州茅台"',
                "1600.000", "100", "100", "160000.000", "-160020.000", "40000.000",
                "20.00", "0.000", "0.000", "0.00", "0.00", '="T1001"', '="A123"',
            ]
        ])
        bad_bytes = b"not a valid broker statement"

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "user_data.db"
            with patch.object(db_mod, "DB_PATH", str(tmp_db)):
                db_mod.init_db()
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO accounts (id, name, cash_balance) VALUES (?, ?, ?)",
                        ("acc_atomic", "原子测试", 200000.0),
                    )
                    conn.commit()

                client = self._build_client()
                resp = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_atomic", "broker_type": "hualin"},
                    files=[
                        ("files", ("good.xls", good_bytes, "application/vnd.ms-excel")),
                        ("files", ("bad.xls", bad_bytes, "application/vnd.ms-excel")),
                    ],
                )
                self.assertEqual(resp.status_code, 422)
                self.assertIn("bad.xls", resp.json()["detail"])

                with db_mod.get_db() as conn:
                    cnt = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='acc_atomic'").fetchone()[0]
                self.assertEqual(cnt, 0)

    def test_batch_rejects_overlapping_date_ranges_before_writing_db(self):
        """Overlapping non-identical files must be rejected with 400 so cross-file sells cannot be lost."""
        # File A spans 2024-01-01 (buy 000001) .. 2024-02-05 (sell 600519); File B has 2024-01-10 (buy 600519).
        file_a = _make_hualin_tsv([
            [
                '="20240101"', '="证券买入"', '="000001"', '="平安银行"',
                "10.000", "100", "100", "1000.000", "-1005.000", "198995.000",
                "5.00", "0.000", "0.000", "0.00", "0.00", '="T1000"', '="A123"',
            ],
            [
                '="20240205"', '="证券卖出"', '="600519"', '="贵州茅台"',
                "1700.000", "100", "0", "170000.000", "169810.000", "209810.000",
                "20.00", "170.000", "0.000", "0.00", "0.00", '="T2001"', '="A123"',
            ],
        ])
        file_b = _make_hualin_tsv([
            [
                '="20240110"', '="证券买入"', '="600519"', '="贵州茅台"',
                "1600.000", "100", "100", "160000.000", "-160020.000", "40000.000",
                "20.00", "0.000", "0.000", "0.00", "0.00", '="T1001"', '="A123"',
            ]
        ])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "user_data.db"
            with patch.object(db_mod, "DB_PATH", str(tmp_db)):
                db_mod.init_db()
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO accounts (id, name, cash_balance) VALUES (?, ?, ?)",
                        ("acc_overlap", "重叠测试", 0.0),
                    )
                    conn.commit()

                client = self._build_client()
                resp = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_overlap", "broker_type": "hualin"},
                    files=[
                        ("files", ("file_a.xls", file_a, "application/vnd.ms-excel")),
                        ("files", ("file_b.xls", file_b, "application/vnd.ms-excel")),
                    ],
                )
                self.assertEqual(resp.status_code, 400)
                self.assertIn("重叠", resp.json()["detail"])

                with db_mod.get_db() as conn:
                    tx_cnt = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='acc_overlap'").fetchone()[0]
                    cf_cnt = conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='acc_overlap'").fetchone()[0]
                self.assertEqual(tx_cnt, 0)
                self.assertEqual(cf_cnt, 0)

    def test_batch_deduplicates_identical_files_within_same_upload(self):
        """Uploading the exact same file twice in one batch should succeed cleanly without overlap error."""
        buy_bytes = _make_hualin_tsv([
            [
                '="20240110"', '="证券买入"', '="600519"', '="贵州茅台"',
                "1600.000", "100", "100", "160000.000", "-160020.000", "40000.000",
                "20.00", "0.000", "0.000", "0.00", "0.00", '="T1001"', '="A123"',
            ]
        ])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "user_data.db"
            with patch.object(db_mod, "DB_PATH", str(tmp_db)):
                db_mod.init_db()
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO accounts (id, name, cash_balance) VALUES (?, ?, ?)",
                        ("acc_dup", "重复测试", 200000.0),
                    )
                    conn.commit()

                client = self._build_client()
                resp = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_dup", "broker_type": "hualin"},
                    files=[
                        ("files", ("jan.xls", buy_bytes, "application/vnd.ms-excel")),
                        ("files", ("jan_copy.xls", buy_bytes, "application/vnd.ms-excel")),
                    ],
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["files_count"], 1)
                self.assertEqual(body["result"]["transactions"]["inserted"], 1)

    def test_batch_real_hualin_sample_files_in_reversed_order(self):
        """Test real monthly statements from MIS_TEST_HUALIN_SAMPLE_DIR uploaded in reversed order."""
        if not SAMPLE_DIR or not SAMPLE_DIR.is_dir():
            self.skipTest("Sample directory not configured via MIS_TEST_HUALIN_SAMPLE_DIR")
        sample_files = sorted(SAMPLE_DIR.glob("*.xls"))[:12]
        self.assertGreaterEqual(len(sample_files), 6)
        reversed_uploads = [
            ("files", (f.name, f.read_bytes(), "application/vnd.ms-excel"))
            for f in reversed(sample_files)
        ]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "user_data.db"
            with patch.object(db_mod, "DB_PATH", str(tmp_db)):
                db_mod.init_db()
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO accounts (id, name, cash_balance) VALUES (?, ?, ?)",
                        ("acc_real", "华林实盘样本", 0.0),
                    )
                    conn.commit()

                client = self._build_client()
                resp = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_real", "broker_type": "hualin"},
                    files=reversed_uploads,
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["files_count"], len(sample_files))
                dated = [x["min_date"] for x in body["ordered_files"] if x["min_date"]]
                self.assertEqual(dated, sorted(dated))
                self.assertGreater(body["result"]["transactions"]["inserted"], 0)
                self.assertEqual(body["skipped_sells"], [])

    def test_batch_deduplicates_rebuild_warnings_and_nets_cross_month_repos(self):
        """Batch summary must keep only the latest rebuild attribution warnings and net repo OPEN/PENDING_BUY IDs."""
        jan_buy = _make_hualin_tsv([
            [
                '="20240131"', '="融券购回"', '="131810"', '="R-001"',
                "2.100", "100", "100", "10000.000", "-10000.100", "90000.000",
                "0.10", "0.000", "0.000", "0.00", "0.00", '="R1001"', '="A123"',
            ]
        ])
        feb_buy = _make_hualin_tsv([
            [
                '="20240201"', '="证券买入"', '="600519"', '="贵州茅台"',
                "1600.000", "100", "100", "160000.000", "-160020.000", "40000.000",
                "20.00", "0.000", "0.000", "0.00", "0.00", '="T2001"', '="A123"',
            ]
        ])
        mar_dup = _make_hualin_tsv([
            [
                '="20240301"', '="证券买入"', '="600519"', '="贵州茅台"',
                "1600.000", "100", "100", "160000.000", "-160020.000", "40000.000",
                "20.00", "0.000", "0.000", "0.00", "0.00", '="T3001"', '="A123"',
            ]
        ])
        calls = {"n": 0}

        def fake_write(account_id, txs, cfs, repo_events=None, ipo_debits=None):
            calls["n"] += 1
            if calls["n"] == 1:
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO repo_trades (account_id, ts_code, trade_no, buy_date, order_no, principal, buy_fee, status) "
                        "VALUES (?, '131810.SZ', 'TN1001', '2024-01-31', 'R1001', 10000.0, 0.1, 'OPEN')",
                        (account_id,),
                    )
                    conn.commit()
                return {
                    "transactions": {"inserted": 0, "skipped": 0},
                    "capital_flows": {"inserted": 0, "skipped": 0},
                    "reconciled": 0,
                    "reconciled_fee_delta": 0.0,
                    "skipped_sells": [],
                    "attribution_warnings": ["dedup-1", "transient-warn", "shared-warn"],
                    "_fund_dedup_warnings": ["dedup-1"],
                    "_rebuild_attribution_warnings": ["transient-warn", "shared-warn"],
                    "repo": {"matched": 0, "opened": 1, "pending_buy": 0, "net_profit": 0.0},
                }
            if calls["n"] == 2:
                # Close January's cross-month repo in February
                with db_mod.get_db() as conn:
                    conn.execute("UPDATE repo_trades SET status = 'CLOSED' WHERE account_id = ?", (account_id,))
                    conn.commit()
                return {
                    "transactions": {"inserted": 1, "skipped": 0},
                    "capital_flows": {"inserted": 0, "skipped": 0},
                    "reconciled": 0,
                    "reconciled_fee_delta": 0.0,
                    "skipped_sells": [],
                    "attribution_warnings": ["dedup-1", "shared-warn", "shared-warn"],
                    "_fund_dedup_warnings": ["dedup-1"],
                    "_rebuild_attribution_warnings": ["shared-warn", "shared-warn"],
                    "repo": {"matched": 1, "opened": 0, "pending_buy": 0, "net_profit": 1.25},
                }
            # Third file already existed -> no rebuild (_rebuild_attribution_warnings is None) must preserve call #2's snapshot
            return {
                "transactions": {"inserted": 0, "skipped": 1},
                "capital_flows": {"inserted": 0, "skipped": 0},
                "reconciled": 0,
                "reconciled_fee_delta": 0.0,
                "skipped_sells": [],
                "attribution_warnings": [],
                "_fund_dedup_warnings": [],
                "_rebuild_attribution_warnings": None,
                "repo": {"matched": 0, "opened": 0, "pending_buy": 0, "net_profit": 0.0},
            }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_db = Path(tmp) / "user_data.db"
            with patch.object(db_mod, "DB_PATH", str(tmp_db)), patch.object(import_flow, "_write_to_db", side_effect=fake_write):
                db_mod.init_db()
                with db_mod.get_db() as conn:
                    conn.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc_net', '汇总测试', 100000.0)")
                    conn.commit()
                client = self._build_client()
                resp = client.post(
                    "/api/import/flow/batch",
                    data={"account_id": "acc_net", "broker_type": "hualin"},
                    files=[
                        ("files", ("01.xls", jan_buy, "application/vnd.ms-excel")),
                        ("files", ("02.xls", feb_buy, "application/vnd.ms-excel")),
                        ("files", ("03.xls", mar_dup, "application/vnd.ms-excel")),
                    ],
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["attribution_warnings"], ["dedup-1", "shared-warn"])
        self.assertEqual(body["result"]["repo"]["matched"], 1)
        self.assertEqual(body["result"]["repo"]["opened"], 0)
        self.assertEqual(body["result"]["repo"]["pending_buy"], 0)
        self.assertEqual(body["result"]["repo"]["net_profit"], 1.25)


if __name__ == "__main__":
    unittest.main()
