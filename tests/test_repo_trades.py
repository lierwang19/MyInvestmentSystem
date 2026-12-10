# -*- coding: utf-8 -*-
"""Comprehensive tests for reverse repo pairing, cash replay, endpoints, and full-year 2026 files."""
import asyncio
import io
import os
import tempfile
import unittest

import openpyxl
from fastapi import HTTPException, UploadFile

from web.backend import database as db_mod
from web.backend.api.accounts_db import (
    delete_account_db,
    delete_repo_trade,
    list_accounts_db,
    list_capital_flows,
)
from web.backend.api.import_flow import (
    _compute_account_baselines,
    _rebuild_holdings,
    import_flow,
    parse_pingan,
    parse_pingan_xls,
)


def _make_pc_tsv(rows):
    header = (
        "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t"
        "手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\t委托编号\t成交编号\t委托价格\t委托数量\t股东代码\t资金帐号\t币种\t备注"
    )
    lines = [header] + ["\t".join(str(c) for c in r) for r in rows]
    return "\r\n".join(lines).encode("gb18030")


class RepoTradesTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "user_data.db")
        self.ref_db_path = os.path.join(self._tmpdir.name, "reference_data.db")
        self._orig_db_path = db_mod.DB_PATH
        self._orig_user_db = db_mod.USER_DB_PATH
        self._orig_ref_db = db_mod.REFERENCE_DB_PATH
        db_mod.DB_PATH = self.db_path
        db_mod.USER_DB_PATH = self.db_path
        db_mod.REFERENCE_DB_PATH = self.ref_db_path
        db_mod.init_db()
        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO brokers (id, name, commission_rate, min_commission, stamp_tax_rate, transfer_fee_rate) "
                "VALUES (2, '平安证券', 0.00015, 5.0, 0.0005, 0.00001)"
            )
            conn.execute(
                "INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) "
                "VALUES ('acc_repo', 'A-02', 2, 100000.0, '2026-01-01 00:00:00')"
            )
            conn.commit()

    def tearDown(self):
        db_mod.DB_PATH = self._orig_db_path
        db_mod.USER_DB_PATH = self._orig_user_db
        db_mod.REFERENCE_DB_PATH = self._orig_ref_db
        self._tmpdir.cleanup()

    def _cash(self, aid="acc_repo") -> float:
        with db_mod.get_db() as conn:
            return float(conn.execute("SELECT cash_balance FROM accounts WHERE id = ?", (aid,)).fetchone()[0])

    def test_same_file_pair_and_idempotency_xls_xlsx(self):
        # Same batch buy + return closes immediately, updates cash_balance by net_profit, leaves net_invested untouched
        tsv = _make_pc_tsv([
            ("2026-11-02", "通用回购逆回购", '="131810"', "Ｒ-001", "1.11", "8070", "807000.00", "0", "8.07", "0", "0", "0", "-807008.07", "76.56", "111889579", "0601000008275075", "1.11", "8070", "1317", "3090", "人民币", ""),
            ("2026-11-03", "通用回购购回(逆)", '="131810"', "Ｒ-001", "1.11", "8070", "807024.54", "0", "0", "0", "0", "0", "807024.54", "807101.10", "111889579", "0601000008275075", "0", "0", "1317", "3090", "人民币", ""),
        ])
        res1 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="repo1.xls", file=io.BytesIO(tsv)),
        ))
        self.assertEqual(res1["result"]["transactions"], {"inserted": 0, "skipped": 0})
        self.assertEqual(res1["result"]["capital_flows"], {"inserted": 0, "skipped": 0})
        self.assertEqual(res1["result"]["repo"], {
            "matched": 1, "opened": 0, "pending_buy": 0, "skipped": 0, "net_profit": 16.47
        })
        self.assertIn("逆回购配对结算 1 笔（净收益 ¥+16.47）", res1["message"])
        self.assertAlmostEqual(self._cash(), 100016.47, places=2)

        # Re-importing same rows as .xlsx (where Excel strips leading 0 from trade_no -> int) must be 100% idempotent
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append([
            "发生日期", "业务名称", "证券代码", "证券名称", "成交均价", "成交数量", "成交金额", "股份余额",
            "手续费", "印花税", "过户费", "其他费", "发生金额", "资金余额", "委托编号", "成交编号",
            "委托价格", "委托数量", "股东代码", "资金帐号", "币种", "备注",
        ])
        ws.append(["2026-11-02", "通用回购逆回购", 131810, "Ｒ-001", 1.11, 8070, 807000.0, 0, 8.07, 0, 0, 0, -807008.07, 76.56, 111889579, 601000008275075, 1.11, 8070, 1317, 3090, "人民币", None])
        ws.append(["2026-11-03", "通用回购购回(逆)", 131810, "Ｒ-001", 1.11, 8070, 807024.54, 0, 0, 0, 0, 0, 807024.54, 807101.1, 111889579, 601000008275075, 0, 0, 1317, 3090, "人民币", None])
        buf = io.BytesIO()
        wb.save(buf)

        res2 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="repo1.xlsx", file=io.BytesIO(buf.getvalue())),
        ))
        self.assertEqual(res2["result"]["repo"], {
            "matched": 0, "opened": 0, "pending_buy": 0, "skipped": 2, "net_profit": 0.0
        })
        self.assertAlmostEqual(self._cash(), 100016.47, places=2)

        # Verify accounts-db & capital-flows query outputs
        accts = list_accounts_db()["data"]
        a_rec = [a for a in accts if a["id"] == "acc_repo"][0]
        self.assertEqual(a_rec["net_invested"], 0.0)
        self.assertEqual(a_rec["repo_income"], 16.47)
        self.assertEqual(a_rec["repo_open_principal"], 0.0)

        cf_resp = list_capital_flows("acc_repo")
        self.assertEqual(cf_resp["repo_summary"]["closed_count"], 1)
        self.assertEqual(cf_resp["repo_summary"]["total_net_profit"], 16.47)
        self.assertEqual(len(cf_resp["repo_trades"]), 1)
        self.assertEqual(cf_resp["repo_trades"][0]["status"], "CLOSED")

    def test_cross_month_forward_and_reverse_pairing_and_delete(self):
        # 1) Month 1: only BUY -> OPEN, cash untouched
        m1 = _make_pc_tsv([
            ("2026-01-30", "通用回购逆回购", "204001", "GC001", "1.50", "1000", "100000.00", "0", "1.00", "0", "0", "0", "-100001.00", "10.00", "1001", "T9001", "1.50", "1000", "A304", "3090", "人民币", ""),
        ])
        r1 = asyncio.run(import_flow(account_id="acc_repo", broker_type="pingan", file=UploadFile(filename="m1.xls", file=io.BytesIO(m1))))
        self.assertEqual(r1["result"]["repo"]["opened"], 1)
        self.assertEqual(r1["result"]["repo"]["matched"], 0)
        self.assertAlmostEqual(self._cash(), 100000.0, places=2)

        # 2) Month 2: only RETURN of prior period (missing buy -> PENDING_BUY, cash untouched) + RETURN matching T9001 -> CLOSED (+3.11 net)
        m2 = _make_pc_tsv([
            ("2026-01-05", "通用回购购回(逆)", "204001", "GC001", "2.075", "50", "5000.28", "0", "0", "0", "0", "0", "5000.28", "5388.48", "0162257414", "1200801006033891", "0", "0", "A304", "3090", "人民币", ""),
            ("2026-02-02", "通用回购购回(逆)", "204001", "GC001", "1.50", "1000", "100004.11", "0", "0", "0", "0", "0", "100004.11", "100014.11", "1001", "T9001", "0", "0", "A304", "3090", "人民币", ""),
        ])
        r2 = asyncio.run(import_flow(account_id="acc_repo", broker_type="pingan", file=UploadFile(filename="m2.xls", file=io.BytesIO(m2))))
        self.assertEqual(r2["result"]["repo"]["matched"], 1)
        self.assertEqual(r2["result"]["repo"]["pending_buy"], 1)
        self.assertEqual(r2["result"]["repo"]["net_profit"], 3.11)
        self.assertAlmostEqual(self._cash(), 100003.11, places=2)

        # 3) Backfill 2025-12 BUY for 1200801006033891 -> closes PENDING_BUY -> +0.23 net (0.28 - 0.05 fee)
        m0 = _make_pc_tsv([
            ("2025-12-31", "通用回购逆回购", "204001", "GC001", "2.075", "50", "5000.00", "0", "0.05", "0", "0", "0", "-5000.05", "10.00", "0162257414", "1200801006033891", "2.075", "50", "A304", "3090", "人民币", ""),
            ("2026-12-03", "通用回购逆回购", "131810", "Ｒ-001", "1.115", "6170", "617000.00", "0", "6.17", "0", "0", "0", "-617006.17", "409.51", "113286544", "601000008405835", "1.115", "6170", "1317", "3090", "人民币", ""),
        ])
        r0 = asyncio.run(import_flow(account_id="acc_repo", broker_type="pingan", file=UploadFile(filename="m0.xls", file=io.BytesIO(m0))))
        self.assertEqual(r0["result"]["repo"]["matched"], 1)
        self.assertEqual(r0["result"]["repo"]["opened"], 1)
        self.assertEqual(r0["result"]["repo"]["net_profit"], 0.23)
        self.assertAlmostEqual(self._cash(), 100003.34, places=2)

        # Rebuild holdings keeps cash exact
        with db_mod.get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            pre_tx_baselines, cash_baseline, _ = _compute_account_baselines(conn.cursor(), "acc_repo")
            _rebuild_holdings("acc_repo", conn, pre_tx_baselines=pre_tx_baselines, cash_baseline=cash_baseline)
            conn.commit()
        self.assertAlmostEqual(self._cash(), 100003.34, places=2)

        # Delete OPEN trade -> cash unchanged; delete CLOSED trade -> cash reversed
        trades = list_capital_flows("acc_repo")["repo_trades"]
        open_row = [t for t in trades if t["status"] == "OPEN"][0]
        closed_row = [t for t in trades if t["trade_no"] == "T9001"][0]
        delete_repo_trade(open_row["id"])
        self.assertAlmostEqual(self._cash(), 100003.34, places=2)
        delete_repo_trade(closed_row["id"])
        self.assertAlmostEqual(self._cash(), 100000.23, places=2)

        # Delete non-existent -> 404
        with self.assertRaises(HTTPException) as ctx:
            delete_repo_trade(999999)
        self.assertEqual(ctx.exception.status_code, 404)

        # Cascade delete account clears repo_trades
        delete_account_db("acc_repo")
        with db_mod.get_db() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM repo_trades WHERE account_id = 'acc_repo'").fetchone()[0]
        self.assertEqual(cnt, 0)

    def test_real_2026_full_year_repo_pairing_exact(self):
        samples_dir = os.environ.get("MIS_REAL_SAMPLES_DIR", "")
        monthly_files = [os.path.join(samples_dir, f"2026{m:02d} 对账单查询.xls") for m in range(1, 13)] if samples_dir else []
        if not monthly_files or not all(os.path.exists(p) for p in monthly_files):
            self.skipTest("full 2026 monthly files not mounted")

        # Keep existing parse_pingan_xls 4-tuple compatible when repo_events_out omitted
        with open(monthly_files[0], "rb") as f:
            t_only = parse_pingan_xls(f.read())
        self.assertEqual(len(t_only), 4)

        for p in monthly_files:
            with open(p, "rb") as f:
                raw = f.read()
            repo_events = []
            _, _, warns, _ = parse_pingan_xls(raw, repo_events_out=repo_events)
            self.assertEqual(warns, [])
            # Write ONLY repo events via import_flow-compatible _write_to_db path
            from web.backend.api.import_flow import _write_to_db
            _write_to_db("acc_repo", [], [], repo_events=repo_events)

        cf_resp = list_capital_flows("acc_repo")
        summary = cf_resp["repo_summary"]
        self.assertEqual(summary["closed_count"], 218)
        self.assertEqual(summary["total_net_profit"], 7336.27)
        self.assertEqual(summary["open_count"], 1)
        self.assertEqual(summary["open_principal"], 617000.0)
        self.assertEqual(summary["pending_buy_count"], 1)
        self.assertAlmostEqual(self._cash(), 107336.27, places=2)

        open_trades = [t for t in cf_resp["repo_trades"] if t["status"] == "OPEN"]
        pending_trades = [t for t in cf_resp["repo_trades"] if t["status"] == "PENDING_BUY"]
        self.assertEqual((open_trades[0]["buy_date"], open_trades[0]["ts_code"], open_trades[0]["principal"]), ("2026-12-03", "131810.SZ", 617000.0))
        self.assertEqual((pending_trades[0]["return_date"], pending_trades[0]["ts_code"], pending_trades[0]["return_amount"]), ("2026-01-05", "204001.SH", 5000.28))

        # Rebuilding holdings keeps exact 107336.27 cash
        with db_mod.get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            pre_tx_baselines, cash_baseline, _ = _compute_account_baselines(conn.cursor(), "acc_repo")
            _rebuild_holdings("acc_repo", conn, pre_tx_baselines=pre_tx_baselines, cash_baseline=cash_baseline)
            conn.commit()
        self.assertAlmostEqual(self._cash(), 107336.27, places=2)

    def test_cross_month_duplicate_trade_no_early_fallback_and_legacy_migration(self):
        # 1) Create a legacy UNIQUE-constrained repo_trades table without return_trade_no, verify migration preserves rows
        with db_mod.get_db() as conn:
            conn.execute("DROP TABLE repo_trades")
            conn.execute('''
            CREATE TABLE repo_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                ts_code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                trade_no TEXT NOT NULL,
                order_no TEXT DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 0,
                principal REAL NOT NULL DEFAULT 0.0,
                rate REAL NOT NULL DEFAULT 0.0,
                buy_date TEXT,
                buy_fee REAL NOT NULL DEFAULT 0.0,
                buy_fund REAL,
                return_date TEXT,
                return_amount REAL,
                gross_interest REAL NOT NULL DEFAULT 0.0,
                net_profit REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'OPEN',
                created_at TEXT,
                updated_at TEXT,
                UNIQUE(account_id, ts_code, trade_no)
            )
            ''')
            conn.execute('''
            INSERT INTO repo_trades (
                account_id, ts_code, name, trade_no, order_no, quantity, principal, rate,
                buy_date, buy_fee, buy_fund, return_date, return_amount, gross_interest, net_profit, status
            ) VALUES ('acc_repo', '131810.SZ', 'Ｒ-001', '601000004904335', '100', 70, 7000.0, 1.35,
                      '2025-02-07', 0.07, -7000.07, '2025-02-10', 7000.33, 0.33, 0.26, 'CLOSED')
            ''')
            conn.commit()

        from web.backend.migrate import migrate_repo_trades_table
        migrate_repo_trades_table()
        migrate_repo_trades_table()  # idempotent second call

        # Adjust cash to include pre-seeded 0.26 profit then import cross-month same trade_no + early mismatched trade_no pair
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 100000.26 WHERE id = 'acc_repo'")
            conn.commit()

        tsv = _make_pc_tsv([
            # Re-import May 2025 trade reusing SAME trade_no 601000004904335 as Feb 2025
            ("2025-05-06", "通用回购逆回购", '="131810"', "Ｒ-001", "1.71", "4490", "449000.00", "0", "4.49", "0", "0", "0", "-449004.49", "0", "200", "601000004904335", "1.71", "4490", "1317", "3090", "人民币", ""),
            ("2025-05-07", "通用回购购回(逆)", '="131810"', "Ｒ-001", "1.71", "4490", "449021.04", "0", "0", "0", "0", "0", "449021.04", "0", "200", "601000004904335", "0", "0", "1317", "3090", "人民币", ""),
            # Early 2018 pair where buy uses 6-digit trade_no and return uses 15-digit trade_no
            ("2018-06-11", "通用回购逆回购", '="131810"', "Ｒ-001", "2.50", "160", "16000.00", "0", "0.16", "0", "0", "0", "-16000.16", "0", "10", "013449", "2.50", "160", "1317", "3090", "人民币", ""),
            ("2018-06-12", "通用回购购回(逆)", '="131810"', "Ｒ-001", "2.50", "160", "16001.10", "0", "0", "0", "0", "0", "16001.10", "0", "10", "201000002625254", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r1 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="edge_repo.xls", file=io.BytesIO(tsv)),
        ))
        self.assertEqual(r1["result"]["repo"]["matched"], 2)
        self.assertEqual(r1["result"]["repo"]["opened"], 0)
        self.assertEqual(r1["result"]["repo"]["pending_buy"], 0)
        # May profit: 449021.04 - 449000.00 - 4.49 = 16.55; 2018 profit: 16001.10 - 16000.00 - 0.16 = 0.94 -> total +17.49
        self.assertAlmostEqual(r1["result"]["repo"]["net_profit"], 17.49, places=2)
        self.assertAlmostEqual(self._cash(), 100000.26 + 17.49, places=2)

        # Re-import must be 100% idempotent
        r2 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="edge_repo.xls", file=io.BytesIO(tsv)),
        ))
        self.assertEqual(r2["result"]["repo"]["matched"], 0)
        self.assertEqual(r2["result"]["repo"]["skipped"], 4)
        self.assertAlmostEqual(self._cash(), 100000.26 + 17.49, places=2)

    def test_p0_1_duplicate_trade_no_different_month_and_principal(self):
        # Jan 10,000 OPEN + Feb 20,000 OPEN sharing trade_no='DUP001'; Feb return 20,002 must match Feb, NOT Jan
        tsv = _make_pc_tsv([
            ("2025-01-10", "通用回购逆回购", '="131810"', "Ｒ-001", "1.50", "100", "10000.00", "0", "0.10", "0", "0", "0", "-10000.10", "0", "101", "DUP001", "1.50", "100", "1317", "3090", "人民币", ""),
            ("2025-02-10", "通用回购逆回购", '="131810"', "Ｒ-001", "1.80", "200", "20000.00", "0", "0.20", "0", "0", "0", "-20000.20", "0", "202", "DUP001", "1.80", "200", "1317", "3090", "人民币", ""),
            ("2025-02-11", "通用回购购回(逆)", '="131810"', "Ｒ-001", "1.80", "200", "20002.00", "0", "0", "0", "0", "0", "20002.00", "0", "202", "DUP001", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="dup_tno.xls", file=io.BytesIO(tsv)),
        ))
        self.assertEqual(r["result"]["repo"]["matched"], 1)
        self.assertEqual(r["result"]["repo"]["opened"], 1)
        self.assertAlmostEqual(r["result"]["repo"]["net_profit"], 1.80, places=2)
        with db_mod.get_db() as conn:
            rows = [dict(x) for x in conn.execute(
                "SELECT buy_date, principal, return_date, status, net_profit FROM repo_trades WHERE account_id='acc_repo' ORDER BY buy_date"
            ).fetchall()]
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["buy_date"], rows[0]["principal"], rows[0]["status"]), ("2025-01-10", 10000.0, "OPEN"))
        self.assertEqual((rows[1]["buy_date"], rows[1]["principal"], rows[1]["return_date"], rows[1]["status"]), ("2025-02-10", 20000.0, "2025-02-11", "CLOSED"))
        self.assertAlmostEqual(rows[1]["net_profit"], 1.80, places=2)

    def test_p0_2_out_of_order_return_strong_identity_and_no_fuzzy_fallback(self):
        # 1) Same principal R1 & R2 with distinct order_no, mismatched trade_no; R2 return arrives first -> must match R2
        tsv_order = _make_pc_tsv([
            ("2018-06-11", "通用回购逆回购", '="131810"', "Ｒ-001", "2.50", "100", "10000.00", "0", "0.10", "0", "0", "0", "-10000.10", "0", "11", "000001", "2.50", "100", "1317", "3090", "人民币", ""),
            ("2018-06-12", "通用回购逆回购", '="131810"', "Ｒ-001", "2.60", "100", "10000.00", "0", "0.10", "0", "0", "0", "-10000.10", "0", "22", "000002", "2.60", "100", "1317", "3090", "人民币", ""),
            ("2018-06-13", "通用回购购回(逆)", '="131810"', "Ｒ-001", "2.60", "100", "10000.71", "0", "0", "0", "0", "0", "10000.71", "0", "22", "201000009999999", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r1 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="ooo_repo.xls", file=io.BytesIO(tsv_order)),
        ))
        self.assertEqual(r1["result"]["repo"]["matched"], 1)
        with db_mod.get_db() as conn:
            rows = [dict(x) for x in conn.execute(
                "SELECT order_no, buy_date, status FROM repo_trades WHERE account_id='acc_repo' ORDER BY buy_date"
            ).fetchall()]
        self.assertEqual((rows[0]["order_no"], rows[0]["status"]), ("11", "OPEN"))
        self.assertEqual((rows[1]["order_no"], rows[1]["status"]), ("22", "CLOSED"))

        # 2) Without matching trade_no AND empty order_no -> must NOT fuzzy-match R1; stays PENDING_BUY
        tsv_ambig = _make_pc_tsv([
            ("2018-06-12", "通用回购购回(逆)", '="131810"', "Ｒ-001", "2.50", "100", "10000.68", "0", "0", "0", "0", "0", "10000.68", "0", "", "201000008888888", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r2 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="ambig_repo.xls", file=io.BytesIO(tsv_ambig)),
        ))
        self.assertEqual(r2["result"]["repo"]["matched"], 0)
        self.assertEqual(r2["result"]["repo"]["pending_buy"], 1)
        with db_mod.get_db() as conn:
            r1_status = conn.execute(
                "SELECT status FROM repo_trades WHERE account_id='acc_repo' AND order_no='11'"
            ).fetchone()[0]
        self.assertEqual(r1_status, "OPEN")

    def test_p1_6_and_p1_7_atomic_migration_rollback_and_sequence_hwm(self):
        import sqlite3
        from web.backend.database import ensure_repo_trades_schema
        from web.backend.migrate import migrate_repo_trades_table

        with db_mod.get_db() as conn:
            conn.execute("DROP TABLE repo_trades")
            conn.execute('''
            CREATE TABLE repo_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                ts_code TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                trade_no TEXT NOT NULL,
                order_no TEXT DEFAULT '',
                quantity INTEGER NOT NULL DEFAULT 0,
                principal REAL NOT NULL DEFAULT 0.0,
                rate REAL NOT NULL DEFAULT 0.0,
                buy_date TEXT,
                buy_fee REAL NOT NULL DEFAULT 0.0,
                buy_fund REAL,
                return_date TEXT,
                return_amount REAL,
                gross_interest REAL NOT NULL DEFAULT 0.0,
                net_profit REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL DEFAULT 'OPEN',
                created_at TEXT,
                updated_at TEXT,
                UNIQUE(account_id, ts_code, trade_no)
            )
            ''')
            conn.execute(
                "INSERT INTO repo_trades (account_id, ts_code, trade_no, principal, status) VALUES ('acc_repo', '131810.SZ', 'T1', 1000.0, 'OPEN')"
            )
            conn.execute(
                "INSERT INTO repo_trades (account_id, ts_code, trade_no, principal, status) VALUES ('acc_repo', '131810.SZ', 'T2', 2000.0, 'OPEN')"
            )
            # Delete max id=2 so sqlite_sequence(2) > MAX(id)(1)
            conn.execute("DELETE FROM repo_trades WHERE trade_no = 'T2'")
            conn.commit()

        # P1 #6: Inject failure on INSERT into repo_trades_new -> must roll back DDL cleanly (no leftover repo_trades_new)
        with db_mod.get_db() as conn:
            def _deny_copy(action, arg1, arg2, dbname, source):
                if action == sqlite3.SQLITE_INSERT and arg1 == "repo_trades_new":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(_deny_copy)
            with self.assertRaises(sqlite3.DatabaseError):
                ensure_repo_trades_schema(conn.cursor())
            conn.set_authorizer(None)
            leftover = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='repo_trades_new'"
            ).fetchone()
            self.assertIsNone(leftover)
            row_cnt = conn.execute("SELECT COUNT(*) FROM repo_trades").fetchone()[0]
            self.assertEqual(row_cnt, 1)

        # Retry succeeds cleanly
        migrate_repo_trades_table()

        # P1 #7: Next AUTOINCREMENT insert must get id=3, never reusing deleted id=2
        with db_mod.get_db() as conn:
            c = conn.cursor()
            c.execute(
                "INSERT INTO repo_trades (account_id, ts_code, trade_no, principal, status) VALUES ('acc_repo', '131810.SZ', 'T3', 3000.0, 'OPEN')"
            )
            new_id = c.lastrowid
            conn.commit()
        self.assertEqual(new_id, 3)

    def test_asset_history_reconstruct_includes_repo_profit_on_return_date(self):
        import sqlite3
        from web.backend.services.asset_history import reconstruct

        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks) VALUES ('acc_repo', 'DEPOSIT', 100000.0, '2026-01-01', '初始入金')"
            )
            conn.commit()

        tsv = _make_pc_tsv([
            ("2026-01-05", "通用回购逆回购", '="131810"', "Ｒ-001", "2.00", "1000", "100000.00", "0", "1.00", "0", "0", "0", "-100001.00", "0", "1", "R100", "2.00", "1000", "1317", "3090", "人民币", ""),
            ("2026-01-06", "通用回购购回(逆)", '="131810"', "Ｒ-001", "2.00", "1000", "100005.48", "0", "0", "0", "0", "0", "100005.48", "0", "1", "R100", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="hist_repo.xls", file=io.BytesIO(tsv)),
        ))
        self.assertAlmostEqual(r["result"]["repo"]["net_profit"], 4.48, places=2)

        market = sqlite3.connect(":memory:")
        market.row_factory = sqlite3.Row
        market.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
        market.executemany(
            "INSERT INTO market_raw_daily VALUES (?, ?, ?)",
            [
                ("000001.SZ", "2026-01-05", 10.0),
                ("000001.SZ", "2026-01-06", 10.0),
                ("000001.SZ", "2026-01-07", 10.0),
            ],
        )
        with db_mod.get_db() as user:
            res = reconstruct(user, market, "acc_repo", days=10)
        market.close()
        self.assertEqual(res["cash_difference"], 0.0)
        by_date = {p["date"]: p for p in res["data"]}
        self.assertAlmostEqual(by_date["2026-01-05"]["cash_balance"], 100000.0, places=2)
        self.assertAlmostEqual(by_date["2026-01-06"]["cash_balance"], 100004.48, places=2)
        self.assertAlmostEqual(by_date["2026-01-07"]["cash_balance"], 100004.48, places=2)

    def test_r2_p0_1_and_2_zero_return_blocked_and_interleaved_same_order_partial_fills(self):
        # R2-P0 #1: Zero return_amount must NOT settle as -10000.10 loss
        tsv_zero = _make_pc_tsv([
            ("2025-05-10", "通用回购逆回购", '="131810"', "Ｒ-001", "1.50", "100", "10000.00", "0", "0.10", "0", "0", "0", "-10000.10", "0", "501", "Z001", "1.50", "100", "1317", "3090", "人民币", ""),
            ("2025-05-11", "通用回购购回(逆)", '="131810"', "Ｒ-001", "1.50", "100", "0.00", "0", "0", "0", "0", "0", "0.00", "0", "501", "Z001", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r0 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="zero_ret.xls", file=io.BytesIO(tsv_zero)),
        ))
        self.assertEqual(r0["result"]["repo"]["matched"], 0)
        self.assertAlmostEqual(r0["result"]["repo"]["net_profit"], 0.0, places=2)

        # R2-P0 #2: Interleaved B1 -> R2 -> B2 -> R1 sharing identical order_no, principal, qty, rate
        tsv_interleaved = _make_pc_tsv([
            ("2025-05-13", "通用回购逆回购", '="131810"', "Ｒ-001", "1.425", "150", "15000.00", "0", "0.15", "0", "0", "0", "-15000.15", "0", "114353574", "T_B1", "1.425", "150", "1317", "3090", "人民币", ""),
            ("2025-05-14", "通用回购购回(逆)", '="131810"', "Ｒ-001", "1.425", "150", "15000.59", "0", "0", "0", "0", "0", "15000.59", "0", "114353574", "T_B2", "0", "0", "1317", "3090", "人民币", ""),
            ("2025-05-13", "通用回购逆回购", '="131810"', "Ｒ-001", "1.425", "150", "15000.00", "0", "0.15", "0", "0", "0", "-15000.15", "0", "114353574", "T_B2", "1.425", "150", "1317", "3090", "人民币", ""),
            ("2025-05-14", "通用回购购回(逆)", '="131810"', "Ｒ-001", "1.425", "150", "15000.59", "0", "0", "0", "0", "0", "15000.59", "0", "114353574", "T_B1", "0", "0", "1317", "3090", "人民币", ""),
        ])
        r1 = asyncio.run(import_flow(
            account_id="acc_repo",
            broker_type="pingan",
            file=UploadFile(filename="interleaved_repo.xls", file=io.BytesIO(tsv_interleaved)),
        ))
        self.assertEqual(r1["result"]["repo"]["matched"], 2)
        self.assertEqual(r1["result"]["repo"]["opened"], 0)
        self.assertEqual(r1["result"]["repo"]["pending_buy"], 0)
        self.assertEqual(r1["result"]["repo"]["skipped"], 0)
        self.assertAlmostEqual(r1["result"]["repo"]["net_profit"], 0.88, places=2)


if __name__ == "__main__":
    unittest.main()
