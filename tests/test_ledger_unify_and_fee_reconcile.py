# -*- coding: utf-8 -*-
"""Regression tests for unified ledger entry, duplicate confirmation,
screenshot capital-flow OCR/import, ledger watermarks, T-trading 180/365d,
and two-tier estimated->confirmed broker fee reconciliation.
"""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from io import BytesIO
from unittest.mock import patch

from fastapi import HTTPException
from starlette.datastructures import UploadFile

from web.backend import database as db_mod


class LedgerUnifyAndFeeReconcileTests(unittest.TestCase):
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
                "VALUES (1, '华林证券', 0.0003, 5.0, 0.001, 0.00002)"
            )
            conn.execute(
                "INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash, created_at) "
                "VALUES ('A-01', 'A-01', 1, 100000.0, 20000.0, '2026-01-01 00:00:00')"
            )
            conn.execute(
                "INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash, created_at) "
                "VALUES ('A-02', 'A-02', 1, 50000.0, 0.0, '2026-01-01 00:00:00')"
            )
            conn.commit()

    def tearDown(self):
        db_mod.DB_PATH = self._orig_db_path
        db_mod.USER_DB_PATH = self._orig_user_db
        db_mod.REFERENCE_DB_PATH = self._orig_ref_db
        self._tmpdir.cleanup()

    def _get_cash(self, account_id="A-01"):
        with db_mod.get_db() as conn:
            return float(conn.execute("SELECT cash_balance FROM accounts WHERE id = ?", (account_id,)).fetchone()[0])

    def _get_holding(self, ts_code="600519.SH", account_id="A-01"):
        with db_mod.get_db() as conn:
            row = conn.execute(
                "SELECT quantity, cost_price, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?",
                (account_id, ts_code),
            ).fetchone()
            return dict(row) if row else None

    def _get_tx(self, tx_id: int):
        with db_mod.get_db() as conn:
            row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            return dict(row) if row else None

    # ── 1. Transactions: fee_source='estimated', est_* persistence, 409 DUPLICATE_TRANSACTION ──

    def test_manual_trade_estimated_fee_and_duplicate_confirmation(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction, get_transactions

        buy = TransactionCreate(
            ts_code="601318.SH",
            name="中国平安",
            trans_type="BUY",
            price=50.0,
            amount=100,
            date="2026-06-03",
        )
        res = create_transaction("A-01", buy)
        tx_id = res["id"]
        row = self._get_tx(tx_id)
        self.assertEqual(row["fee_source"], "estimated")
        self.assertAlmostEqual(float(row["est_fee"]), float(row["fee"]), places=2)
        self.assertAlmostEqual(float(row["est_stamp_tax"]), float(row["stamp_tax"]), places=2)

        listed = get_transactions("A-01")["data"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["fee_source"], "estimated")
        self.assertAlmostEqual(float(listed[0]["est_fee"]), float(row["fee"]), places=2)

        # Dividend defaults to confirmed
        div = TransactionCreate(
            ts_code="601318.SH",
            name="中国平安",
            trans_type="DIVIDEND",
            price=1.0,
            amount=100,
            date="2026-06-05",
        )
        div_res = create_transaction("A-01", div)
        self.assertEqual(self._get_tx(div_res["id"])["fee_source"], "confirmed")

        # Duplicate manual BUY without allow_duplicate triggers 409 DUPLICATE_TRANSACTION
        dup_buy = TransactionCreate(
            ts_code="601318.SH",
            name="中国平安",
            trans_type="BUY",
            price=50.0,
            amount=100,
            date="2026-06-03",
        )
        with self.assertRaises(HTTPException) as ctx:
            create_transaction("A-01", dup_buy)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "DUPLICATE_TRANSACTION")
        self.assertTrue(len(ctx.exception.detail["duplicates"]) >= 1)

        # Explicitly confirmed duplicate succeeds
        dup_ok = TransactionCreate(
            ts_code="601318.SH",
            name="中国平安",
            trans_type="BUY",
            price=50.0,
            amount=100,
            date="2026-06-03",
            allow_duplicate=True,
        )
        res2 = create_transaction("A-01", dup_ok)
        self.assertNotEqual(res2["id"], tx_id)

    # ── 2. Capital flows: 409 DUPLICATE_CAPITAL_FLOW & override ──

    def test_capital_flow_duplicate_guard_and_override(self):
        from web.backend.api.accounts_db import CapitalFlowCreate, add_capital_flow

        cf = CapitalFlowCreate(flow_type="DEPOSIT", amount=40000.0, date="2026-06-08", remarks="银证转入")
        res1 = add_capital_flow("A-01", cf)
        self.assertEqual(res1["status"], "success")
        self.assertAlmostEqual(self._get_cash("A-01"), 140000.0, places=2)

        with self.assertRaises(HTTPException) as ctx:
            add_capital_flow("A-01", cf)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["code"], "DUPLICATE_CAPITAL_FLOW")

        cf_dup = CapitalFlowCreate(
            flow_type="DEPOSIT",
            amount=40000.0,
            date="2026-06-08",
            remarks="第二笔转入",
            allow_duplicate=True,
        )
        res2 = add_capital_flow("A-01", cf_dup)
        self.assertEqual(res2["status"], "success")
        self.assertAlmostEqual(self._get_cash("A-01"), 180000.0, places=2)

    # ── 3. Broker import reconciliation (Pass 1a, Pass 1d BUY/SELL, ambiguity, confirmed protection) ──

    def test_import_flow_pass1a_exact_estimated_confirms_and_backfills_orig_sig(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction

        created = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="600519.SH",
                name="贵州茅台",
                trans_type="BUY",
                price=10.0,
                amount=1000,
                date="2026-06-01",
            ),
        )
        row_before = self._get_tx(created["id"])
        self.assertEqual(row_before["fee_source"], "estimated")

        res = _write_to_db(
            "A-01",
            [
                {
                    "ts_code": "600519.SH",
                    "name": "贵州茅台",
                    "trans_type": "BUY",
                    "price": 10.0,
                    "amount": 1000,
                    "total_amt": 10000.0,
                    "fee": float(row_before["fee"]),
                    "stamp_tax": float(row_before["stamp_tax"]),
                    "date": "2026-06-01",
                    "remarks": None,
                }
            ],
            [],
        )
        self.assertEqual(res["transactions"], {"inserted": 0, "skipped": 1})
        self.assertEqual(res["reconciled"], 1)
        self.assertAlmostEqual(res["reconciled_fee_delta"], 0.0, places=2)

        row_after = self._get_tx(created["id"])
        self.assertEqual(row_after["fee_source"], "confirmed")
        self.assertEqual(row_after["source_version"], 2)
        self.assertIsNotNone(row_after["orig_sig"])

        # Re-importing exact CSV again yields 0 reconciled
        res_again = _write_to_db(
            "A-01",
            [
                {
                    "ts_code": "600519.SH",
                    "name": "贵州茅台",
                    "trans_type": "BUY",
                    "price": 10.0,
                    "amount": 1000,
                    "total_amt": 10000.0,
                    "fee": float(row_before["fee"]),
                    "stamp_tax": float(row_before["stamp_tax"]),
                    "date": "2026-06-01",
                    "remarks": None,
                }
            ],
            [],
        )
        self.assertEqual(res_again["reconciled"], 0)
        self.assertEqual(res_again["transactions"], {"inserted": 0, "skipped": 1})

    def test_import_flow_pass1d_reconciles_buy_and_sell_fees_in_place(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction

        # Manual BUY: 5000 shares @ 10.0 -> est_fee = max(50000*0.0003,5) + 50000*0.00002 = 16.00
        buy_res = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="601318.SH",
                name="中国平安",
                trans_type="BUY",
                price=10.0,
                amount=5000,
                date="2026-06-02",
            ),
        )
        buy_row = self._get_tx(buy_res["id"])
        est_buy_fee = float(buy_row["fee"])
        self.assertEqual(buy_row["fee_source"], "estimated")

        # Broker BUY actual fee is 19.50 (different from estimated est_buy_fee)
        broker_buy = {
            "ts_code": "601318.SH",
            "name": "中国平安",
            "trans_type": "BUY",
            "price": 10.0,
            "amount": 5000,
            "total_amt": 50000.0,
            "fee": 19.50,
            "stamp_tax": 0.0,
            "date": "2026-06-02",
            "remarks": "成交确认",
        }
        rec1 = _write_to_db("A-01", [broker_buy], [])
        self.assertEqual(rec1["transactions"], {"inserted": 0, "skipped": 1})
        self.assertEqual(rec1["reconciled"], 1)
        expected_delta = round(19.50 - est_buy_fee, 2)
        self.assertAlmostEqual(rec1["reconciled_fee_delta"], expected_delta, places=2)

        reconciled_buy = self._get_tx(buy_res["id"])
        self.assertEqual(reconciled_buy["fee_source"], "confirmed")
        self.assertAlmostEqual(float(reconciled_buy["fee"]), 19.50, places=2)
        self.assertAlmostEqual(float(reconciled_buy["est_fee"]), est_buy_fee, places=2)
        self.assertAlmostEqual(self._get_cash("A-01"), 100000.0 - 50019.50, places=2)
        h_after_buy = self._get_holding("601318.SH", "A-01")
        self.assertEqual(h_after_buy["quantity"], 5000)
        self.assertAlmostEqual(h_after_buy["total_cost"], 50019.50, places=2)

        # Manual SELL: 1000 shares @ 12.0 (stored as negative amount=-1000 by transactions.py)
        sell_res = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="601318.SH",
                name="中国平安",
                trans_type="SELL",
                price=12.0,
                amount=-1000,
                date="2026-06-03",
            ),
        )
        sell_row = self._get_tx(sell_res["id"])
        self.assertEqual(sell_row["amount"], -1000)
        self.assertEqual(sell_row["fee_source"], "estimated")
        est_sell_fee = float(sell_row["fee"])
        est_sell_st = float(sell_row["stamp_tax"])

        # Broker CSV parses SELL with positive amount=1000 and actual fee=6.50, stamp_tax=6.00 (5bps)
        broker_sell = {
            "ts_code": "601318.SH",
            "name": "中国平安",
            "trans_type": "SELL",
            "price": 12.0,
            "amount": 1000,
            "total_amt": 12000.0,
            "fee": 6.50,
            "stamp_tax": 6.00,
            "date": "2026-06-03",
            "remarks": "卖出成交",
        }
        rec2 = _write_to_db("A-01", [broker_buy, broker_sell], [])
        self.assertEqual(rec2["transactions"], {"inserted": 0, "skipped": 2})
        self.assertEqual(rec2["reconciled"], 1)
        expected_sell_delta = round((6.50 + 6.00) - (est_sell_fee + est_sell_st), 2)
        self.assertAlmostEqual(rec2["reconciled_fee_delta"], expected_sell_delta, places=2)

        reconciled_sell = self._get_tx(sell_res["id"])
        self.assertEqual(reconciled_sell["fee_source"], "confirmed")
        self.assertEqual(reconciled_sell["amount"], 1000)
        self.assertAlmostEqual(float(reconciled_sell["fee"]), 6.50, places=2)
        self.assertAlmostEqual(float(reconciled_sell["stamp_tax"]), 6.00, places=2)
        self.assertAlmostEqual(float(reconciled_sell["est_fee"]), est_sell_fee, places=2)
        self.assertAlmostEqual(float(reconciled_sell["est_stamp_tax"]), est_sell_st, places=2)

        # Cash: 100000 - 50019.50 + (12000 - 12.50) = 61968.00
        self.assertAlmostEqual(self._get_cash("A-01"), 61968.00, places=2)
        h_after_sell = self._get_holding("601318.SH", "A-01")
        self.assertEqual(h_after_sell["quantity"], 4000)
        self.assertAlmostEqual(h_after_sell["total_cost"], 50019.50 - 11987.50, places=2)

        # Re-importing both rows skips cleanly without further reconciliation
        rec3 = _write_to_db("A-01", [broker_buy, broker_sell], [])
        self.assertEqual(rec3["transactions"], {"inserted": 0, "skipped": 2})
        self.assertEqual(rec3["reconciled"], 0)

    def test_import_flow_pass1d_ambiguity_rolls_back_and_preserves_confirmed_splits(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.utils import LedgerConflictError

        # Create 2 estimated BUY rows with identical date/code/price/qty
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="600036.SH", name="招商银行", trans_type="BUY", price=35.0, amount=100, date="2026-06-04"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="600036.SH", name="招商银行", trans_type="BUY", price=35.0, amount=100, date="2026-06-04",
                allow_duplicate=True,
            ),
        )
        cash_before = self._get_cash("A-01")

        # Ambiguous 2 vs 2 diff-fee rows -> must raise LedgerConflictError and rollback
        broker_rows = [
            {
                "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                "price": 35.0, "amount": 100, "total_amt": 3500.0, "fee": 7.0, "stamp_tax": 0.0,
                "date": "2026-06-04", "remarks": None,
            },
            {
                "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                "price": 35.0, "amount": 100, "total_amt": 3500.0, "fee": 7.0, "stamp_tax": 0.0,
                "date": "2026-06-04", "remarks": None,
            },
        ]
        with self.assertRaises(LedgerConflictError):
            _write_to_db("A-01", broker_rows, [])
        self.assertAlmostEqual(self._get_cash("A-01"), cash_before, places=2)

        # Confirmed split-fills on same day/price/qty should NOT raise Pass 1d ambiguity
        res_conf = _write_to_db(
            "A-02",
            [
                {
                    "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                    "price": 35.0, "amount": 100, "total_amt": 3500.0, "fee": 5.0, "stamp_tax": 0.0,
                    "date": "2026-06-04", "remarks": None,
                },
                {
                    "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                    "price": 35.0, "amount": 100, "total_amt": 3500.0, "fee": 5.0, "stamp_tax": 0.0,
                    "date": "2026-06-04", "remarks": None,
                },
            ],
            [],
        )
        self.assertEqual(res_conf["transactions"], {"inserted": 2, "skipped": 0})
        self.assertEqual(res_conf["reconciled"], 0)
        res_conf_re = _write_to_db(
            "A-02",
            [
                {
                    "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                    "price": 35.0, "amount": 100, "total_amt": 3500.0, "fee": 5.0, "stamp_tax": 0.0,
                    "date": "2026-06-04", "remarks": None,
                },
                {
                    "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                    "price": 35.0, "amount": 100, "total_amt": 3500.0, "fee": 5.0, "stamp_tax": 0.0,
                    "date": "2026-06-04", "remarks": None,
                },
            ],
            [],
        )
        self.assertEqual(res_conf_re["transactions"], {"inserted": 0, "skipped": 2})

    # ── 4. Screenshot OCR metadata, capital flows, second-pass dedup & ID-space isolation ──

    def test_screenshot_parse_metadata_capital_flows_and_id_isolation(self):
        from web.backend.api.accounts_db import CapitalFlowCreate, add_capital_flow
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            _detect_screenshot_metadata,
            _normalize_keywords_map,
            import_screenshot,
            parse_screenshot,
        )

        # Legacy keyword map normalization
        legacy_kw = {
            "BUY": ["买入"],
            "SELL": ["卖出"],
            "IGNORE": ["银行转证券", "证券转银行", "融资利息"],
        }
        norm_kw = _normalize_keywords_map(legacy_kw)
        self.assertEqual(norm_kw["DEPOSIT"], ["银行转证券"])
        self.assertEqual(norm_kw["WITHDRAW"], ["证券转银行"])
        self.assertEqual(norm_kw["IGNORE"], ["融资利息"])

        # Metadata detection
        sample_lines = [
            "10:48",
            "对账单",
            "华林证券 A-01/WHQ",
            "2026-06操作 价格/数量 金额/税费",
            "银行转证券 0.000 40000.00",
            "银 06-08 0 0.00",
            "证券转银行 0.000 -5000.00",
            "银 06-09 0 0.00",
            "证券买入-中国平安 53.830 -5388.05",
            "买 06-03 13:49 100 5.05",
        ]
        det_year, det_acc = _detect_screenshot_metadata(
            sample_lines,
            [{"id": "A-01", "name": "A-01"}, {"id": "A-02", "name": "A-02"}],
        )
        self.assertEqual(det_year, 2026)
        self.assertEqual(det_acc, {"id": "A-01", "name": "A-01"})

        # Seed existing 40000 DEPOSIT in A-01 so parse flags it maybe_duplicate
        add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=40000.0, date="2026-06-08"))

        fake_index = {"中国平安": {"ts_code": "601318.SH", "name": "中国平安", "industry": "非银金融"}}

        async def _run_parse(acct_id, yr, yr_explicit):
            uf = UploadFile(file=BytesIO(b"fake-img"), filename="bill.jpg")
            return await parse_screenshot(file=uf, year=yr, account_id=acct_id, year_explicit=yr_explicit)

        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=sample_lines), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value=fake_index):
            # Auto-detected year overrides default year when year_explicit=False
            p_a1 = asyncio.run(_run_parse("A-01", 2025, False))
            self.assertEqual(p_a1["detected_year"], 2026)
            self.assertEqual(p_a1["applied_year"], 2026)
            self.assertFalse(p_a1["account_mismatch"])
            self.assertEqual(len(p_a1["data"]), 3)
            r_dep, r_wd, r_buy = p_a1["data"]
            self.assertEqual(r_dep["trans_type"], "DEPOSIT")
            self.assertEqual(r_dep["duplicate_status"], "maybe_duplicate")
            self.assertEqual(r_wd["trans_type"], "WITHDRAW")
            self.assertEqual(r_wd["duplicate_status"], "new")
            self.assertEqual(r_buy["ts_code"], "601318.SH")
            self.assertEqual(r_buy["date"], "2026-06-03")

            # Explicit year overrides detected_year, and mismatched account sets account_mismatch=True
            p_a2 = asyncio.run(_run_parse("A-02", 2024, True))
            self.assertEqual(p_a2["detected_year"], 2026)
            self.assertEqual(p_a2["applied_year"], 2024)
            self.assertTrue(p_a2["account_mismatch"])
            self.assertEqual(p_a2["detected_account"]["id"], "A-01")

        # Second-pass dedup & ID-space isolation in import_screenshot
        # Existing capital_flows id=1 is the 40000 DEPOSIT on 2026-06-08; A-01 cash = 140000
        # Submit with preview_id='prev-iso':
        #   row_index=0: duplicate DEPOSIT 40000 (allow_duplicate=False -> skipped)
        #   row_index=1: new WITHDRAW 5000 (-> created capital_flow id=2, stored with status='created_cf')
        #   row_index=2: new BUY 601318.SH 100@53.83 (-> created transaction id=1, fee_source='estimated')
        # Notice transactions.id == 1 == capital_flows.id(1)! Replay MUST NOT confuse them.
        req = ImportRequest(
            preview_id="prev-iso",
            transactions=[
                ImportTransaction(
                    row_index=0, ts_code="", name="银行转证券", trans_type="DEPOSIT",
                    price=40000.0, amount=1, date="2026-06-08", allow_duplicate=False,
                ),
                ImportTransaction(
                    row_index=1, ts_code="", name="证券转银行", trans_type="WITHDRAW",
                    price=5000.0, amount=1, date="2026-06-09",
                ),
                ImportTransaction(
                    row_index=2, ts_code="601318.SH", name="中国平安", trans_type="BUY",
                    price=53.83, amount=100, date="2026-06-03", time="13:49",
                ),
            ],
        )
        imp_res = import_screenshot("A-01", req)
        self.assertEqual(imp_res["summary"]["duplicate_skipped"], 1)
        self.assertEqual(imp_res["summary"]["created"], 2)
        self.assertEqual(imp_res["results"][0]["status"], "duplicate_skipped")
        self.assertEqual(imp_res["results"][1]["status"], "created")
        self.assertEqual(imp_res["results"][1]["entry_kind"], "capital_flow")
        tx_id = imp_res["results"][2]["id"]
        self.assertEqual(self._get_tx(tx_id)["fee_source"], "estimated")

        # Independent fee calculation: 5383 * 0.0003 = 1.61 (< min 5.0 -> 5.00) + transfer_fee 5383 * 0.00002 = 0.10766 -> total 5.11
        tx_row = self._get_tx(tx_id)
        expected_buy_fee = round(max(5383.0 * 0.0003, 5.0) + 5383.0 * 0.00002, 2)
        self.assertAlmostEqual(expected_buy_fee, 5.11, places=2)
        self.assertAlmostEqual(float(tx_row["fee"]), expected_buy_fee, places=2)
        self.assertAlmostEqual(float(tx_row["est_fee"]), expected_buy_fee, places=2)

        # Cash: 140000 - 5000 (WITHDRAW) - (5383 + 5.11) = 129611.89
        cash_after = self._get_cash("A-01")
        self.assertAlmostEqual(cash_after, 140000.0 - 5000.0 - (5383.0 + expected_buy_fee), places=2)

        # Same preview session retry of row_index=1 + another non-cf transaction must not collide on id=1
        req_retry = ImportRequest(
            preview_id="prev-iso",
            transactions=[
                ImportTransaction(
                    row_index=1, ts_code="", name="证券转银行", trans_type="WITHDRAW",
                    price=5000.0, amount=1, date="2026-06-09",
                ),
                ImportTransaction(
                    row_index=3, ts_code="601318.SH", name="中国平安", trans_type="BUY",
                    price=53.83, amount=100, date="2026-06-03", time="13:49",
                ),
            ],
        )
        imp_retry = import_screenshot("A-01", req_retry)
        # row_index=1 replayed as skipped; row_index=3 sees transactions.id=1 as STILL available unless prev tx was done
        # wait: row_index=2 in prev_done_by_rkey holds transactions.id=1, so row_index=3 matches nothing and creates a new BUY!
        self.assertEqual(imp_retry["results"][0]["status"], "duplicate_skipped")
        self.assertEqual(imp_retry["results"][1]["status"], "created")

        # Now submit DEPOSIT 40000 with allow_duplicate=True under a fresh session -> creates!
        imp_dup_ok = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id="prev-allow-dup",
                transactions=[
                    ImportTransaction(
                        row_index=0, ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=40000.0, amount=1, date="2026-06-08", allow_duplicate=True,
                    ),
                ],
            ),
        )
        self.assertEqual(imp_dup_ok["summary"]["created"], 1)

    # ── 5. Ledger Watermarks & Mixed Ledger ──

    def test_ledger_watermarks_endpoints(self):
        from web.backend.api.accounts_db import (
            CapitalFlowCreate,
            add_capital_flow,
            get_account_ledger_watermark,
            list_ledger_watermarks,
        )
        from web.backend.api.transactions import TransactionCreate, create_transaction

        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="601318.SH", name="中国平安", trans_type="BUY", price=50.0, amount=100, date="2026-06-03"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="601318.SH", name="中国平安", trans_type="DIVIDEND", price=1.2, amount=100, date="2026-06-05"
            ),
        )
        add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=30000.0, date="2026-06-08"))

        all_wm = list_ledger_watermarks()["data"]
        a1_summary = next(r for r in all_wm if r["account_id"] == "A-01")
        self.assertEqual(a1_summary["latest_trade_date"], "2026-06-03")
        self.assertEqual(a1_summary["latest_equity_date"], "2026-06-05")
        self.assertEqual(a1_summary["latest_flow_date"], "2026-06-08")
        self.assertEqual(a1_summary["estimated_count"], 1)

        detail_wm = get_account_ledger_watermark("A-01", limit=10)
        self.assertEqual(detail_wm["estimated_count"], 1)
        self.assertEqual(detail_wm["latest_trade"]["date"], "2026-06-03")
        self.assertEqual(detail_wm["latest_equity"]["date"], "2026-06-05")
        self.assertEqual(detail_wm["latest_capital_flow"]["date"], "2026-06-08")
        # Mixed recent_entries must be sorted reverse-chronologically
        dates = [e["date"] for e in detail_wm["recent_entries"]]
        self.assertEqual(dates, ["2026-06-08", "2026-06-05", "2026-06-03"])
        self.assertEqual(detail_wm["recent_entries"][0]["entry_kind"], "capital_flow")
        self.assertEqual(detail_wm["recent_entries"][2]["fee_source"], "estimated")

    # ── 6. T-Trading 180 / 365 day validation ──

    def test_t_trading_import_days_bounds(self):
        from datetime import timedelta
        from web.backend.api.t_trading import ImportDaysRequest, import_t_trading_items
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.time_utils import sh_now

        today = sh_now().date()
        d_120 = (today - timedelta(days=120)).strftime("%Y-%m-%d")
        d_300 = (today - timedelta(days=300)).strftime("%Y-%m-%d")
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100, date=d_120),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="601318.SH", name="中国平安", trans_type="BUY", price=10.0, amount=100, date=d_300
            ),
        )

        res180 = import_t_trading_items("A-01", ImportDaysRequest(days=180, side="BUY"))
        self.assertEqual(res180["imported"], 1)

        res365 = import_t_trading_items("A-01", ImportDaysRequest(days=365, side="BUY"))
        self.assertEqual(res365["total"], 2)

        for bad_days in (0, 500):
            with self.assertRaises(HTTPException) as ctx:
                import_t_trading_items("A-01", ImportDaysRequest(days=bad_days, side="BUY"))
            self.assertEqual(ctx.exception.status_code, 400)

    def test_t_trading_import_excludes_funds_bonds_and_ipos_and_filters_by_days(self):
        from datetime import timedelta
        from web.backend.api.t_trading import (
            ImportDaysRequest,
            ImportOneRequest,
            get_t_trading_items,
            import_one_t_trading_item,
            import_t_trading_items,
        )
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.time_utils import sh_now

        today = sh_now().date()
        d_5 = (today - timedelta(days=5)).strftime("%Y-%m-%d")
        d_60 = (today - timedelta(days=60)).strftime("%Y-%m-%d")

        # 正常股票（应导入）
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=100.0, amount=100, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=12.0, amount=100, date=d_60),
        )
        # 基金（应过滤）
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="510300.SH", name="沪深300ETF", trans_type="BUY", price=4.0, amount=100, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="159915.SZ", name="创业板ETF", trans_type="BUY", price=2.0, amount=100, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="161725.SZ", name="招商中证白酒", trans_type="BUY", price=1.0, amount=100, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="02800.HK", name="盈富基金", trans_type="BUY", price=20.0, amount=500, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="02828.HK", name="恒生中国企业", trans_type="BUY", price=75.0, amount=200, date=d_5),
        )
        # 可转债（应过滤）
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="113050.SH", name="南银转债", trans_type="BUY", price=120.0, amount=10, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="127045.SZ", name="牧原转债", trans_type="BUY", price=115.0, amount=10, date=d_5),
        )
        # 新股申购 / 中签入账（正股代码但备注为新股，应过滤）
        ipo_tx = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="603123.SH", name="某新股", trans_type="BUY", price=25.0, amount=500, date=d_5, remarks="新股入账"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="001388.SZ", name="中签股", trans_type="BUY", price=18.0, amount=500, date=d_5, remarks="市值申购中签"
            ),
        )

        res = import_t_trading_items("A-01", ImportDaysRequest(days=180, side="BUY"))
        self.assertEqual(res["imported"], 2)
        self.assertEqual(res["skipped"], 9)
        self.assertEqual(res["total"], 2)

        # 单条导入同样过滤新股
        res_one = import_one_t_trading_item("A-01", ImportOneRequest(transaction_id=ipo_tx["id"], side="BUY"))
        self.assertFalse(res_one["imported"])
        self.assertTrue(res_one.get("skipped"))

        # GET 支持按 days 筛选
        all_items = get_t_trading_items("A-01", side="BUY", days=None)["data"]
        self.assertEqual({i["ts_code"] for i in all_items}, {"600519.SH", "000001.SZ"})
        recent_items = get_t_trading_items("A-01", side="BUY", days=30)["data"]
        self.assertEqual([i["ts_code"] for i in recent_items], ["600519.SH"])

    def test_t_trading_sell_excludes_funds_bonds_and_ipo_sells_without_false_positives(self):
        from datetime import timedelta
        from web.backend.api.t_trading import (
            ImportDaysRequest,
            ImportOneRequest,
            get_t_trading_items,
            import_one_t_trading_item,
            import_t_trading_items,
        )
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.database import get_db
        from web.backend.time_utils import sh_now

        today = sh_now().date()
        d_20 = (today - timedelta(days=20)).strftime("%Y-%m-%d")
        d_15 = (today - timedelta(days=15)).strftime("%Y-%m-%d")
        d_10 = (today - timedelta(days=10)).strftime("%Y-%m-%d")
        d_5 = (today - timedelta(days=5)).strftime("%Y-%m-%d")

        # 1. 正常股票买入 -> 卖出（应保留）
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=100.0, amount=200, date=d_20),
        )
        normal_sell = create_transaction(
            "A-01",
            TransactionCreate(ts_code="600519.SH", name="贵州茅台", trans_type="SELL", price=110.0, amount=100, date=d_5),
        )

        # 2. 基金卖出（含历史后缀误标为 .SH 的 16xxxx LOF 基金，均应过滤）
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="510300.SH", name="沪深300ETF", trans_type="BUY", price=4.0, amount=100, date=d_20),
        )
        fund_sell = create_transaction(
            "A-01",
            TransactionCreate(ts_code="510300.SH", name="沪深300ETF", trans_type="SELL", price=4.2, amount=100, date=d_5),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="162719.SH", name="广发石油", trans_type="BUY", price=1.5, amount=100, date=d_20),
        )
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="162719.SH", name="广发石油", trans_type="SELL", price=1.6, amount=100, date=d_5),
        )

        # 3. 可转债卖出（应过滤）
        create_transaction(
            "A-01",
            TransactionCreate(ts_code="113050.SH", name="南银转债", trans_type="BUY", price=110.0, amount=10, date=d_20),
        )
        bond_sell = create_transaction(
            "A-01",
            TransactionCreate(ts_code="113050.SH", name="南银转债", trans_type="SELL", price=120.0, amount=10, date=d_5),
        )

        # 4. 新股中签后直接卖出（同日卖出，应过滤）
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="603123.SH", name="华虹公司", trans_type="BUY", price=20.0, amount=500, date=d_10, remarks="新股入账"
            ),
        )
        ipo_sell_same_day = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="603123.SH", name="华虹公司", trans_type="SELL", price=40.0, amount=500, date=d_10, remarks="证券卖出"
            ),
        )

        # 5. 历史曾中签新股并已清仓，之后二级市场重新买入再卖出（第一笔卖出过滤，第二笔卖出保留）
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="001388.SZ", name="盛科通信", trans_type="BUY", price=15.0, amount=500, date=d_20, remarks="市值申购中签"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="001388.SZ", name="盛科通信", trans_type="SELL", price=30.0, amount=500, date=d_15, remarks="证券卖出"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="001388.SZ", name="盛科通信", trans_type="BUY", price=25.0, amount=300, date=d_10, remarks="证券买入"
            ),
        )
        secondary_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="001388.SZ", name="盛科通信", trans_type="SELL", price=28.0, amount=300, date=d_5, remarks="证券卖出"
            ),
        )

        res = import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        self.assertEqual(res["imported"], 2)
        self.assertEqual(res["skipped"], 5)

        items = get_t_trading_items("A-01", side="SELL")["data"]
        self.assertEqual(
            {i["transaction_id"] for i in items},
            {normal_sell["id"], secondary_sell["id"]},
        )

        # 单条导入新股卖出也应跳过
        res_one = import_one_t_trading_item("A-01", ImportOneRequest(transaction_id=ipo_sell_same_day["id"], side="SELL"))
        self.assertFalse(res_one["imported"])
        self.assertTrue(res_one.get("skipped"))

        # 即使历史上已遗留在 t_trading_items 中的基金/转债/新股卖出，GET 也应过滤掉
        with get_db() as conn:
            for tx_id, code, name, price, qty, dt in [
                (fund_sell["id"], "510300.SH", "沪深300ETF", 4.2, 100, d_5),
                (bond_sell["id"], "113050.SH", "南银转债", 120.0, 10, d_5),
                (ipo_sell_same_day["id"], "603123.SH", "华虹公司", 40.0, 500, d_10),
            ]:
                conn.execute(
                    "INSERT INTO t_trading_items (account_id, transaction_id, ts_code, name, buy_price, buy_quantity, buy_date, trade_side) VALUES (?, ?, ?, ?, ?, ?, ?, 'SELL')",
                    ("A-01", tx_id, code, name, price, qty, dt),
                )
            conn.commit()

        items_after = get_t_trading_items("A-01", side="SELL")["data"]
        self.assertEqual(
            {i["transaction_id"] for i in items_after},
            {normal_sell["id"], secondary_sell["id"]},
        )

        # 6. 新股清仓后同日二级市场回买，再于次日卖出：首笔新股清仓卖出应过滤，次日回买后的卖出应保留
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688999.SH", name="同日回买股", trans_type="BUY", price=10.0, amount=500, date=d_15, remarks="新股入账"
            ),
        )
        ipo_sell_before_rebuy = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688999.SH", name="同日回买股", trans_type="SELL", price=20.0, amount=500, date=d_10, remarks="证券卖出"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688999.SH", name="同日回买股", trans_type="BUY", price=19.0, amount=100, date=d_10, remarks="证券买入"
            ),
        )
        rebuy_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688999.SH", name="同日回买股", trans_type="SELL", price=21.0, amount=100, date=d_5, remarks="证券卖出"
            ),
        )
        res_rebuy = import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        self.assertEqual(res_rebuy["imported"], 1)
        items_rebuy = get_t_trading_items("A-01", side="SELL")["data"]
        rebuy_tx_ids = {i["transaction_id"] for i in items_rebuy}
        self.assertNotIn(ipo_sell_before_rebuy["id"], rebuy_tx_ids)
        self.assertIn(rebuy_sell["id"], rebuy_tx_ids)

        # 7. 历史存在未入账超卖（is_unbooked=1）时不应重置新股持仓周期
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688888.SH", name="未入账测试股", trans_type="BUY", price=12.0, amount=500, date=d_15, remarks="新股入账"
            ),
        )
        with get_db() as conn:
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, date, remarks, is_unbooked) "
                "VALUES (?, ?, ?, 'SELL', ?, ?, ?, ?, ?, 1)",
                ("A-01", "688888.SH", "未入账测试股", 20.0, -1000, 20000.0, d_10, "证券卖出"),
            )
            conn.commit()
        booked_ipo_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688888.SH", name="未入账测试股", trans_type="SELL", price=22.0, amount=500, date=d_5, remarks="证券卖出"
            ),
        )
        import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        items_unbooked = get_t_trading_items("A-01", side="SELL")["data"]
        self.assertNotIn(booked_ipo_sell["id"], {i["transaction_id"] for i in items_unbooked})

        # 8. 存在持久化期初持仓基线（stock_cost_baselines.baseline_qty > 0）时，
        #    后续再叠加入账新股并卖出，属于混合来源持仓周期，不应被误过滤为纯新股卖出
        with get_db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO stock_cost_baselines (account_id, ts_code, baseline_qty, baseline_cost, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("A-01", "688777.SH", 100, 1000.0, d_20),
            )
            conn.commit()
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688777.SH", name="期初混合股", trans_type="BUY", price=10.0, amount=500, date=d_10, remarks="新股入账"
            ),
        )
        mixed_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688777.SH", name="期初混合股", trans_type="SELL", price=15.0, amount=300, date=d_5, remarks="证券卖出"
            ),
        )
        import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        items_baseline = get_t_trading_items("A-01", side="SELL")["data"]
        self.assertIn(mixed_sell["id"], {i["transaction_id"] for i in items_baseline})

        # 9. 倒序账单入库：同日二级市场回买的 id 小于同日新股清仓卖出的 id 时，
        #    不依赖入库 id 顺序，仍能正确过滤新股清仓卖出并保留次日回买后的卖出
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688666.SH", name="倒序回买股", trans_type="BUY", price=10.0, amount=500, date=d_15, remarks="新股入账"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688666.SH", name="倒序回买股", trans_type="BUY", price=19.0, amount=100, date=d_10, remarks="证券买入"
            ),
        )
        rev_ipo_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688666.SH", name="倒序回买股", trans_type="SELL", price=20.0, amount=500, date=d_10, remarks="证券卖出"
            ),
        )
        rev_next_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688666.SH", name="倒序回买股", trans_type="SELL", price=21.0, amount=100, date=d_5, remarks="证券卖出"
            ),
        )
        import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        items_rev = get_t_trading_items("A-01", side="SELL")["data"]
        rev_ids = {i["transaction_id"] for i in items_rev}
        self.assertNotIn(rev_ipo_sell["id"], rev_ids)
        self.assertIn(rev_next_sell["id"], rev_ids)

        # 10. 无 stock_cost_baselines 但存在非手工 archived_holdings 期初基线时，同样回退识别为混合周期
        with get_db() as conn:
            conn.execute(
                "INSERT INTO archived_holdings (account_id, ts_code, archived_at, baseline_qty, baseline_cost, is_manual) "
                "VALUES (?, ?, ?, ?, ?, 0)",
                ("A-01", "688555.SH", d_20, 100, 1000.0),
            )
            conn.commit()
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688555.SH", name="归档基线股", trans_type="BUY", price=10.0, amount=500, date=d_10, remarks="新股入账"
            ),
        )
        arch_mixed_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688555.SH", name="归档基线股", trans_type="SELL", price=15.0, amount=300, date=d_5, remarks="证券卖出"
            ),
        )
        import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        items_arch = get_t_trading_items("A-01", side="SELL")["data"]
        self.assertIn(arch_mixed_sell["id"], {i["transaction_id"] for i in items_arch})

        # 11. 港股（T+0）：新股中签后次日先加仓再全部卖出，属于混合周期，应保留在卖出分析中
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="01234.HK", name="港股样本", trans_type="BUY", price=10.0, amount=500, date=d_10, remarks="新股入账"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="01234.HK", name="港股样本", trans_type="BUY", price=12.0, amount=100, date=d_5, remarks="截图导入 09:30"
            ),
        )
        hk_mixed_sell = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="01234.HK", name="港股样本", trans_type="SELL", price=13.0, amount=600, date=d_5, remarks="截图导入 10:00"
            ),
        )
        import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        items_hk = get_t_trading_items("A-01", side="SELL")["data"]
        self.assertIn(hk_mixed_sell["id"], {i["transaction_id"] for i in items_hk})

        # 12. 新股送股（SPLIT）与同日卖出：送股应在同日卖出前入账，避免提前清仓重置周期导致后续剩余新股卖出漏滤
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688444.SH", name="送股样本", trans_type="BUY", price=10.0, amount=500, date=d_15, remarks="新股入账"
            ),
        )
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688444.SH", name="送股样本", trans_type="SPLIT", price=0.0, amount=500, date=d_10, remarks="红股入账"
            ),
        )
        split_sell_1 = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688444.SH", name="送股样本", trans_type="SELL", price=8.0, amount=500, date=d_10, remarks="证券卖出"
            ),
        )
        split_sell_2 = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="688444.SH", name="送股样本", trans_type="SELL", price=9.0, amount=500, date=d_5, remarks="证券卖出"
            ),
        )
        import_t_trading_items("A-01", ImportDaysRequest(days=30, side="SELL"))
        items_split = get_t_trading_items("A-01", side="SELL")["data"]
        split_ids = {i["transaction_id"] for i in items_split}
        self.assertNotIn(split_sell_1["id"], split_ids)
        self.assertNotIn(split_sell_2["id"], split_ids)

    # ── 7. Idempotent Migrations ──

    def test_migrations_fee_source_and_screenshot_keywords(self):
        from web.backend.migrate import migrate_screenshot_keywords_capital_flows, migrate_transactions_fee_source

        with tempfile.TemporaryDirectory() as tmpdir:
            legacy_db = os.path.join(tmpdir, "legacy.db")
            conn = sqlite3.connect(legacy_db)
            conn.execute(
                "CREATE TABLE transactions ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, "
                "trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL, stamp_tax REAL, date TEXT)"
            )
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) "
                "VALUES ('A-01', '600519.SH', '茅台', 'BUY', 100.0, 100, 10000.0, 5.0, 0.0, '2026-01-01')"
            )
            conn.execute(
                "CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, description TEXT, updated_at TEXT)"
            )
            conn.execute(
                "INSERT INTO system_settings (key, value) VALUES (?, ?)",
                (
                    "screenshot_keywords",
                    json.dumps({"BUY": ["买入"], "IGNORE": ["银行转证券", "证券转银行", "融资利息"]}, ensure_ascii=False),
                ),
            )
            conn.commit()
            conn.close()

            orig_db, orig_user = db_mod.DB_PATH, db_mod.USER_DB_PATH
            try:
                db_mod.DB_PATH = legacy_db
                db_mod.USER_DB_PATH = legacy_db

                migrate_transactions_fee_source()
                migrate_transactions_fee_source()  # idempotent second call
                migrate_screenshot_keywords_capital_flows()
                migrate_screenshot_keywords_capital_flows()  # idempotent second call

                check_conn = sqlite3.connect(legacy_db)
                cols = {r[1] for r in check_conn.execute("PRAGMA table_info(transactions)").fetchall()}
                self.assertTrue({"fee_source", "est_fee", "est_stamp_tax"}.issubset(cols))
                fs_val = check_conn.execute("SELECT fee_source FROM transactions WHERE id = 1").fetchone()[0]
                self.assertEqual(fs_val, "confirmed")

                kw_json = json.loads(
                    check_conn.execute(
                        "SELECT value FROM system_settings WHERE key = 'screenshot_keywords'"
                    ).fetchone()[0]
                )
                self.assertEqual(kw_json["DEPOSIT"], ["银行转证券"])
                self.assertEqual(kw_json["WITHDRAW"], ["证券转银行"])
                self.assertEqual(kw_json["IGNORE"], ["融资利息"])
                check_conn.close()
            finally:
                db_mod.DB_PATH = orig_db
                db_mod.USER_DB_PATH = orig_user

    # ── 8. Timed screenshot matches timeless CSV/manual DB row, distinguishes differing HH:MM ──

    def test_screenshot_timed_trade_dedup_against_timeless_vs_timed_db(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction

        # Case 1: DB has timeless CSV BUY + SELL (remarks="") for 600982.SH 2026-06-03
        _write_to_db(
            "A-01",
            [
                {
                    "ts_code": "600982.SH", "name": "宁波能源", "trans_type": "BUY",
                    "price": 6.5, "amount": 1200, "total_amt": 7800.0, "fee": 5.0, "stamp_tax": 0.0,
                    "date": "2026-06-01", "remarks": "",
                },
                {
                    "ts_code": "600982.SH", "name": "宁波能源", "trans_type": "SELL",
                    "price": 7.0, "amount": 1200, "total_amt": 8400.0, "fee": 5.17, "stamp_tax": 4.2,
                    "date": "2026-06-03", "remarks": "",
                },
            ],
            [],
        )
        sell_row = [r for r in self._get_all_txs("A-01") if r["trans_type"] == "SELL"][0]

        # Case 2: DB has explicit timed BUY (remarks="截图导入 10:00") for 601318.SH 2026-06-04
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="601318.SH", name="中国平安", trans_type="BUY",
                price=50.0, amount=100, date="2026-06-04", remarks="截图导入 10:00",
            ),
        )

        ocr_lines = [
            "2026-06操作 价格/数量 金额/税费",
            "证券卖出-宁波能源 7.000 8390.72",
            "卖 06-03 13:30 1200 9.28",
            "证券买入-中国平安 50.000 -5005.10",
            "买 06-04 13:30 100 5.10",
        ]
        fake_index = {
            "宁波能源": {"ts_code": "600982.SH", "name": "宁波能源", "industry": "公用事业"},
            "中国平安": {"ts_code": "601318.SH", "name": "中国平安", "industry": "非银金融"},
        }
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value=fake_index):
            parsed = asyncio.run(
                parse_screenshot(
                    file=UploadFile(file=BytesIO(b"fake"), filename="t.png"),
                    year=2025,
                    account_id="A-01",
                    year_explicit=False,
                )
            )
        r_sell, r_buy_diff_time = parsed["data"]
        self.assertEqual(r_sell["duplicate_status"], "duplicate")
        self.assertEqual(r_sell["matched_db_id"], sell_row["id"])
        self.assertEqual(r_buy_diff_time["duplicate_status"], "new")

        # Submitting timed 600982.SH SELL via import_screenshot skips it instead of double-inserting
        sub = import_screenshot(
            "A-01",
            ImportRequest(
                transactions=[
                    ImportTransaction(
                        row_index=r_sell["row_index"],
                        ts_code="600982.SH",
                        name="宁波能源",
                        trans_type="SELL",
                        price=7.0,
                        amount=-1200,
                        date="2026-06-03",
                        time="13:30",
                        batch_occurrence_index=r_sell["batch_occurrence_index"],
                        batch_sig_hash=r_sell["batch_sig_hash"],
                    ),
                ],
            ),
        )
        self.assertEqual(sub["summary"]["duplicate_skipped"], 1)
        self.assertEqual(sub["summary"]["created"], 0)
        self.assertEqual(sub["results"][0]["matched_db_id"], sell_row["id"])

    def _get_all_txs(self, account_id: str):
        with db_mod.get_db() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM transactions WHERE account_id = ? ORDER BY id ASC", (account_id,)).fetchall()]

    # ── 9. Codex Audit P0 Regressions: Pass 1d tolerance component, Pass 1b vs estimated, is_unbooked=1 ──

    def test_pass1d_cross_rounding_boundary_and_distinct_prices(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.utils import LedgerConflictError

        # Single DB estimated row at 10.0003
        create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="600000.SH", name="浦发银行", trans_type="BUY", price=10.0003, amount=100, date="2026-06-10"
            ),
        )
        cash_before = self._get_cash("A-01")

        # Two broker rows straddling round(price, 3): 10.0001 -> 10.000, 10.0006 -> 10.001; BOTH within <0.001 of 10.0003!
        with self.assertRaises(LedgerConflictError):
            _write_to_db(
                "A-01",
                [
                    {
                        "ts_code": "600000.SH", "name": "浦发银行", "trans_type": "BUY",
                        "price": 10.0001, "amount": 100, "total_amt": 1000.01, "fee": 6.0, "stamp_tax": 0.0,
                        "date": "2026-06-10", "remarks": None,
                    },
                    {
                        "ts_code": "600000.SH", "name": "浦发银行", "trans_type": "BUY",
                        "price": 10.0006, "amount": 100, "total_amt": 1000.06, "fee": 6.0, "stamp_tax": 0.0,
                        "date": "2026-06-10", "remarks": None,
                    },
                ],
                [],
            )
        self.assertAlmostEqual(self._get_cash("A-01"), cash_before, places=2)

        # Distinct non-overlapping prices (10.0003 matches 10.0003 estimated; 10.5000 is new) reconcile 1 & insert 1
        res = _write_to_db(
            "A-01",
            [
                {
                    "ts_code": "600000.SH", "name": "浦发银行", "trans_type": "BUY",
                    "price": 10.0003, "amount": 100, "total_amt": 1000.03, "fee": 6.50, "stamp_tax": 0.0,
                    "date": "2026-06-10", "remarks": None,
                },
                {
                    "ts_code": "600000.SH", "name": "浦发银行", "trans_type": "BUY",
                    "price": 10.5000, "amount": 100, "total_amt": 1050.00, "fee": 5.50, "stamp_tax": 0.0,
                    "date": "2026-06-10", "remarks": None,
                },
            ],
            [],
        )
        self.assertEqual(res["transactions"], {"inserted": 1, "skipped": 1})
        self.assertEqual(res["reconciled"], 1)
        self.assertAlmostEqual(self._get_cash("A-01"), 100000.0 - 1006.53 - 1055.50, places=2)

    def test_pass1b_edited_estimated_fee_reconciles_while_edited_identity_blocks(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction, update_transaction
        from web.backend.utils import LedgerConflictError

        # 1) Create estimated BUY (fee ~5.02), manually edit fee -> 6.00 (still estimated, orig_sig keeps 5.02)
        c1 = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100, date="2026-06-11"
            ),
        )
        orig_row = self._get_tx(c1["id"])
        orig_fee = float(orig_row["fee"])
        self.assertEqual(orig_row["fee_source"], "estimated")
        update_transaction(
            c1["id"],
            TransactionCreate(
                ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100, date="2026-06-11",
                fee=6.00, stamp_tax=0.0, fee_source="estimated",
            ),
        )
        self.assertEqual(self._get_tx(c1["id"])["fee_source"], "estimated")

        # Broker CSV matches original fee (matches orig_sig!), must NOT be skipped by Pass 1b; Pass 1d must reconcile to confirmed!
        broker_tx = {
            "ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY",
            "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": orig_fee, "stamp_tax": 0.0,
            "date": "2026-06-11", "remarks": None,
        }
        rec = _write_to_db("A-01", [broker_tx], [])
        self.assertEqual(rec["reconciled"], 1)
        self.assertEqual(rec["transactions"], {"inserted": 0, "skipped": 1})
        post_row = self._get_tx(c1["id"])
        self.assertEqual(post_row["fee_source"], "confirmed")
        self.assertAlmostEqual(float(post_row["fee"]), orig_fee, places=2)
        self.assertAlmostEqual(self._get_cash("A-01"), 100000.0 - 1000.0 - orig_fee, places=2)

        # 2) Estimated row edited date or price -> orig_sig hits edited estimated row -> 409 LedgerConflictError!
        c2 = create_transaction(
            "A-02",
            TransactionCreate(
                ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100, date="2026-06-11"
            ),
        )
        orig2_fee = float(self._get_tx(c2["id"])["fee"])
        update_transaction(
            c2["id"],
            TransactionCreate(
                ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100, date="2026-06-12",
                fee=orig2_fee, stamp_tax=0.0, fee_source="estimated",
            ),
        )
        with self.assertRaises(LedgerConflictError):
            _write_to_db("A-02", [broker_tx], [])

        # Edit price -> also 409
        update_transaction(
            c2["id"],
            TransactionCreate(
                ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.5, amount=100, date="2026-06-11",
                fee=orig2_fee, stamp_tax=0.0, fee_source="estimated",
            ),
        )
        with self.assertRaises(LedgerConflictError):
            _write_to_db("A-02", [broker_tx], [])

    def test_is_unbooked_estimated_row_blocks_pass1a_and_pass1d(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.utils import LedgerConflictError

        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, fee_source, is_unbooked) "
                "VALUES ('A-01', '600036.SH', '招商银行', 'BUY', 30.0, 100, 3000.0, 5.0, 0.0, '2026-06-10', 'estimated', 1)"
            )
            conn.commit()
        cash_before = self._get_cash("A-01")

        # Pass 1a exact hit on is_unbooked=1 estimated row -> 409 rollback
        with self.assertRaises(LedgerConflictError):
            _write_to_db(
                "A-01",
                [{
                    "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                    "price": 30.0, "amount": 100, "total_amt": 3000.0, "fee": 5.0, "stamp_tax": 0.0,
                    "date": "2026-06-10", "remarks": None,
                }],
                [],
            )
        # Pass 1d diff-fee hit on is_unbooked=1 estimated row -> 409 rollback
        with self.assertRaises(LedgerConflictError):
            _write_to_db(
                "A-01",
                [{
                    "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                    "price": 30.0, "amount": 100, "total_amt": 3000.0, "fee": 6.0, "stamp_tax": 0.0,
                    "date": "2026-06-10", "remarks": None,
                }],
                [],
            )
        self.assertAlmostEqual(self._get_cash("A-01"), cash_before, places=2)

    def test_pass1a_and_pass1d_unified_estimated_ambiguity_and_mixed_confirmed(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.utils import LedgerConflictError

        # 1) 2 estimated DB (fee=5.02 and 6.00) + 1 broker fill (fee=5.02) -> MUST raise 409 rollback!
        t1 = create_transaction(
            "A-01",
            TransactionCreate(ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100, date="2026-06-12"),
        )
        t2 = create_transaction(
            "A-01",
            TransactionCreate(
                ts_code="600519.SH", name="贵州茅台", trans_type="BUY", price=10.0, amount=100,
                date="2026-06-12", fee=6.0, stamp_tax=0.0, allow_duplicate=True,
            ),
        )
        cash_a1_before = self._get_cash("A-01")
        with self.assertRaises(LedgerConflictError):
            _write_to_db(
                "A-01",
                [{
                    "ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY",
                    "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 5.02, "stamp_tax": 0.0,
                    "date": "2026-06-12", "remarks": None,
                }],
                [],
            )
        self.assertEqual(self._get_tx(t1["id"])["fee_source"], "estimated")
        self.assertEqual(self._get_tx(t2["id"])["fee_source"], "estimated")
        self.assertAlmostEqual(self._get_cash("A-01"), cash_a1_before, places=2)

        # 2) 1 estimated DB (fee=5.02) + 2 broker fills (fee=5.02 and 6.00) -> MUST raise 409 rollback!
        e1 = create_transaction(
            "A-02",
            TransactionCreate(ts_code="600036.SH", name="招商银行", trans_type="BUY", price=10.0, amount=100, date="2026-06-13"),
        )
        cash_a2_before = self._get_cash("A-02")
        with db_mod.get_db() as conn:
            cnt_before = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE account_id='A-02' AND ts_code='600036.SH'"
            ).fetchone()[0]
        with self.assertRaises(LedgerConflictError):
            _write_to_db(
                "A-02",
                [
                    {
                        "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                        "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 5.02, "stamp_tax": 0.0,
                        "date": "2026-06-13", "remarks": None,
                    },
                    {
                        "ts_code": "600036.SH", "name": "招商银行", "trans_type": "BUY",
                        "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 6.0, "stamp_tax": 0.0,
                        "date": "2026-06-13", "remarks": None,
                    },
                ],
                [],
            )
        self.assertEqual(self._get_tx(e1["id"])["fee_source"], "estimated")
        self.assertAlmostEqual(self._get_cash("A-02"), cash_a2_before, places=2)
        with db_mod.get_db() as conn:
            cnt_after = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE account_id='A-02' AND ts_code='600036.SH'"
            ).fetchone()[0]
        self.assertEqual(cnt_after, cnt_before)

        # 3) 1 confirmed (5.02) + 1 estimated (6.00) in DB + 2 broker fills (5.02 & 5.50) -> confirmed skipped via 1a, estimated reconciled via 1d!
        broker_confirmed = {
            "ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY",
            "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 5.02, "stamp_tax": 0.0,
            "date": "2026-06-14", "remarks": None,
        }
        _write_to_db("A-02", [broker_confirmed], [])
        e2 = create_transaction(
            "A-02",
            TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100,
                date="2026-06-14", fee=6.0, stamp_tax=0.0, allow_duplicate=True,
            ),
        )
        cash_before_mix = self._get_cash("A-02")
        res_mix = _write_to_db(
            "A-02",
            [
                broker_confirmed,
                {
                    "ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY",
                    "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 5.50, "stamp_tax": 0.0,
                    "date": "2026-06-14", "remarks": None,
                },
            ],
            [],
        )
        self.assertEqual(res_mix["transactions"], {"inserted": 0, "skipped": 2})
        self.assertEqual(res_mix["reconciled"], 1)
        self.assertAlmostEqual(res_mix["reconciled_fee_delta"], -0.50, places=2)
        e2_after = self._get_tx(e2["id"])
        self.assertEqual(e2_after["fee_source"], "confirmed")
        self.assertAlmostEqual(float(e2_after["fee"]), 5.50, places=2)
        self.assertAlmostEqual(float(e2_after["est_fee"]), 6.00, places=2)
        self.assertAlmostEqual(self._get_cash("A-02"), cash_before_mix + 0.50, places=2)

        # 4) 1 exact-fee estimated DB (5.02) + 1 broker fill (5.02) -> reconciles cleanly via Pass 1d
        e3 = create_transaction(
            "A-02",
            TransactionCreate(ts_code="601318.SH", name="中国平安", trans_type="BUY", price=10.0, amount=100, date="2026-06-15"),
        )
        res_exact = _write_to_db(
            "A-02",
            [{
                "ts_code": "601318.SH", "name": "中国平安", "trans_type": "BUY",
                "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 5.02, "stamp_tax": 0.0,
                "date": "2026-06-15", "remarks": None,
            }],
            [],
        )
        self.assertEqual(res_exact["transactions"], {"inserted": 0, "skipped": 1})
        self.assertEqual(res_exact["reconciled"], 1)
        self.assertAlmostEqual(res_exact["reconciled_fee_delta"], 0.0, places=2)
        e3_after = self._get_tx(e3["id"])
        self.assertEqual(e3_after["fee_source"], "confirmed")
        self.assertAlmostEqual(float(e3_after["est_fee"]), 5.02, places=2)
        self.assertAlmostEqual(float(e3_after["est_stamp_tax"]), 0.0, places=2)
        self.assertEqual(e3_after["source_version"], 2)
        self.assertTrue(bool(e3_after["orig_sig"]))

    # ── 10. Multi-row same-amount screenshot capital flows, partial retry & stale binding 409 ──

    def test_screenshot_multi_same_amount_capital_flows_and_partial_retry(self):
        from web.backend.api.accounts_db import CapitalFlowCreate, add_capital_flow
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot

        # Pre-existing DB DEPOSIT of 30000 on 2026-06-04 (A-01 starts with cash 100000 -> 130000)
        cf_db = add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=30000.0, date="2026-06-04"))
        db_cf_id = cf_db["id"]

        ocr_lines = [
            "2026-06操作 价格/数量 金额/税费",
            "银行转证券 0.000 30000.00",
            "银 06-04 0 0.00",
            "银行转证券 0.000 30000.00",
            "银 06-04 0 0.00",
        ]
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={}):
            parsed = asyncio.run(
                parse_screenshot(
                    file=UploadFile(file=BytesIO(b"fake"), filename="cf2.png"),
                    year=2025,
                    account_id="A-01",
                    year_explicit=False,
                )
            )
        self.assertEqual([r["duplicate_status"] for r in parsed["data"]], ["maybe_duplicate", "new"])
        self.assertEqual(len(parsed["preview_duplicates"]), 1)
        self.assertEqual(parsed["preview_duplicates"][0]["matched_db_id"], db_cf_id)

        r0, r1 = parsed["data"]
        # Scenario A: User unchecks r0 (maybe_duplicate) and submits ONLY r1 -> must create 1 (+30000 -> 160000)
        res_a = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=parsed["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=30000.0, amount=1, date="2026-06-04",
                        batch_occurrence_index=r1["batch_occurrence_index"], batch_sig_hash=r1["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[ImportTransaction(**d) for d in parsed["preview_duplicates"]],
            ),
        )
        self.assertEqual(res_a["summary"]["created"], 1)
        self.assertAlmostEqual(self._get_cash("A-01"), 160000.0, places=2)

        # Scenario B: Fresh preview (now 2 in DB, 3 in screenshot -> 2 maybe_duplicate, 1 new):
        # User checks BOTH one confirmed maybe_duplicate (allow_duplicate=True) AND the new row -> BOTH created (+60000)
        ocr3 = ocr_lines + ["银行转证券 0.000 30000.00", "银 06-04 0 0.00"]
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr3), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={}):
            p3 = asyncio.run(
                parse_screenshot(
                    file=UploadFile(file=BytesIO(b"fake"), filename="cf3.png"),
                    year=2025,
                    account_id="A-01",
                    year_explicit=False,
                )
            )
        self.assertEqual([r["duplicate_status"] for r in p3["data"]], ["maybe_duplicate", "maybe_duplicate", "new"])
        p_r0, p_r1, p_r2 = p3["data"]
        # Submit r0 (confirmed allow_duplicate=True) and r2 (new), leaving r1 unchecked in excluded_duplicates
        res_b = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=p3["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=p_r0["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=30000.0, amount=1, date="2026-06-04",
                        matched_db_id=p_r0["matched_db_id"], allow_duplicate=True,
                        batch_occurrence_index=p_r0["batch_occurrence_index"], batch_sig_hash=p_r0["batch_sig_hash"],
                    ),
                    ImportTransaction(
                        row_index=p_r2["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=30000.0, amount=1, date="2026-06-04",
                        batch_occurrence_index=p_r2["batch_occurrence_index"], batch_sig_hash=p_r2["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[ImportTransaction(**d) for d in p3["preview_duplicates"] if d["row_index"] == p_r1["row_index"]],
            ),
        )
        self.assertEqual(res_b["summary"]["created"], 2)
        self.assertAlmostEqual(self._get_cash("A-01"), 220000.0, places=2)

        # Scenario C: Genuine partial failure + same-preview_id retry (frontend-shape: failed row only + excluded_duplicates)
        cf_c_orig = add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=20000.0, date="2026-06-05"))
        id_c_orig = cf_c_orig["id"]
        # Cash now 240000
        ocr_c = [
            "2026-06操作 价格/数量 金额/税费",
            "银行转证券 0.000 20000.00",
            "银 06-05 0 0.00",
            "银行转证券 0.000 20000.00",
            "银 06-05 0 0.00",
        ]
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_c), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={}):
            p_c = asyncio.run(
                parse_screenshot(
                    file=UploadFile(file=BytesIO(b"fake"), filename="cfc.png"),
                    year=2025,
                    account_id="A-01",
                    year_explicit=False,
                )
            )
        c_r0, c_r1 = p_c["data"]
        c_res1 = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=p_c["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=c_r0["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=20000.0, amount=1, date="2026-06-05",
                        matched_db_id=c_r0["matched_db_id"], allow_duplicate=True,
                        batch_occurrence_index=c_r0["batch_occurrence_index"], batch_sig_hash=c_r0["batch_sig_hash"],
                    ),
                    ImportTransaction(
                        row_index=c_r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=20000.0, amount=1, date="2026-6-5",
                        batch_occurrence_index=c_r1["batch_occurrence_index"], batch_sig_hash=c_r1["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[],
            ),
        )
        self.assertEqual(c_res1["status"], "partial")
        self.assertEqual(c_res1["summary"]["created"], 1)
        self.assertEqual(c_res1["summary"]["errors"], 1)
        new_id_0 = c_res1["results"][0]["id"]
        self.assertEqual(c_res1["results"][1]["status"], "error")
        self.assertAlmostEqual(self._get_cash("A-01"), 260000.0, places=2)

        # Retry C2 (frontend retry shape: fixed c_r1 only + preview_duplicates containing c_r0)
        c_res2 = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=p_c["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=c_r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=20000.0, amount=1, date="2026-06-05",
                        batch_occurrence_index=c_r1["batch_occurrence_index"], batch_sig_hash=c_r1["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[ImportTransaction(**d) for d in p_c["preview_duplicates"]],
            ),
        )
        self.assertEqual(c_res2["status"], "success")
        self.assertEqual(c_res2["summary"]["created"], 1)
        new_id_1 = c_res2["results"][0]["id"]
        self.assertNotEqual(new_id_1, new_id_0)
        self.assertNotEqual(new_id_1, id_c_orig)
        self.assertAlmostEqual(self._get_cash("A-01"), 280000.0, places=2)

        # Retry C3 (full-batch idempotent replay -> duplicate_skipped=2, matched_db_ids exact, cash unchanged)
        c_res3 = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=p_c["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=c_r0["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=20000.0, amount=1, date="2026-06-05",
                        matched_db_id=c_r0["matched_db_id"], allow_duplicate=True,
                        batch_occurrence_index=c_r0["batch_occurrence_index"], batch_sig_hash=c_r0["batch_sig_hash"],
                    ),
                    ImportTransaction(
                        row_index=c_r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=20000.0, amount=1, date="2026-06-05",
                        batch_occurrence_index=c_r1["batch_occurrence_index"], batch_sig_hash=c_r1["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[],
            ),
        )
        self.assertEqual(c_res3["summary"]["created"], 0)
        self.assertEqual(c_res3["summary"]["duplicate_skipped"], 2)
        self.assertEqual([r["matched_db_id"] for r in c_res3["results"]], [new_id_0, new_id_1])
        self.assertAlmostEqual(self._get_cash("A-01"), 280000.0, places=2)

        # Scenario D: Partial failure + full-resend recovery shape (excluded_duplicates=[])
        cf_d_orig = add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=15000.0, date="2026-06-06"))
        ocr_d = [
            "2026-06操作 价格/数量 金额/税费",
            "银行转证券 0.000 15000.00",
            "银 06-06 0 0.00",
            "银行转证券 0.000 15000.00",
            "银 06-06 0 0.00",
        ]
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_d), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={}):
            p_d = asyncio.run(
                parse_screenshot(
                    file=UploadFile(file=BytesIO(b"fake"), filename="cfd.png"),
                    year=2025,
                    account_id="A-01",
                    year_explicit=False,
                )
            )
        d_r0, d_r1 = p_d["data"]
        d_res1 = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=p_d["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=d_r0["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=15000.0, amount=1, date="2026-06-06",
                        matched_db_id=d_r0["matched_db_id"], allow_duplicate=True,
                        batch_occurrence_index=d_r0["batch_occurrence_index"], batch_sig_hash=d_r0["batch_sig_hash"],
                    ),
                    ImportTransaction(
                        row_index=d_r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=15000.0, amount=1, date="2026-6-6",
                        batch_occurrence_index=d_r1["batch_occurrence_index"], batch_sig_hash=d_r1["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[],
            ),
        )
        self.assertEqual(d_res1["status"], "partial")
        self.assertEqual(d_res1["summary"]["created"], 1)
        d_res2 = import_screenshot(
            "A-01",
            ImportRequest(
                preview_id=p_d["preview_id"],
                transactions=[
                    ImportTransaction(
                        row_index=d_r0["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=15000.0, amount=1, date="2026-06-06",
                        matched_db_id=d_r0["matched_db_id"], allow_duplicate=True,
                        batch_occurrence_index=d_r0["batch_occurrence_index"], batch_sig_hash=d_r0["batch_sig_hash"],
                    ),
                    ImportTransaction(
                        row_index=d_r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                        price=15000.0, amount=1, date="2026-06-06",
                        batch_occurrence_index=d_r1["batch_occurrence_index"], batch_sig_hash=d_r1["batch_sig_hash"],
                    ),
                ],
                excluded_duplicates=[],
            ),
        )
        self.assertEqual(d_res2["summary"]["created"], 1)
        self.assertEqual(d_res2["summary"]["duplicate_skipped"], 1)
        self.assertNotEqual(d_res2["results"][1]["id"], cf_d_orig["id"])
        self.assertAlmostEqual(self._get_cash("A-01"), 325000.0, places=2)

    def test_screenshot_stale_bound_capital_flow_409(self):
        from web.backend.api.accounts_db import CapitalFlowCreate, add_capital_flow
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot

        cf_a = add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=30000.0, date="2026-06-07"))
        id_a = cf_a["id"]
        ocr_lines = [
            "2026-06操作 价格/数量 金额/税费",
            "银行转证券 0.000 30000.00",
            "银 06-07 0 0.00",
            "银行转证券 0.000 30000.00",
            "银 06-07 0 0.00",
        ]
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={}):
            parsed = asyncio.run(
                parse_screenshot(
                    file=UploadFile(file=BytesIO(b"fake"), filename="cfstale.png"),
                    year=2025,
                    account_id="A-01",
                    year_explicit=False,
                )
            )
        r0, r1 = parsed["data"]
        self.assertEqual(r0["matched_db_id"], id_a)

        # Delete A and insert a new same-amount DEPOSIT B before user submits!
        with db_mod.get_db() as conn:
            conn.execute("DELETE FROM capital_flows WHERE id = ?", (id_a,))
            conn.commit()
        cf_b = add_capital_flow("A-01", CapitalFlowCreate(flow_type="DEPOSIT", amount=30000.0, date="2026-06-07"))
        id_b = cf_b["id"]
        self.assertNotEqual(id_b, id_a)
        cash_before = self._get_cash("A-01")
        with db_mod.get_db() as conn:
            cnt_before = conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='A-01'").fetchone()[0]

        # 1) Bound allow_duplicate=True pointing to deleted id_a MUST raise 409 (must NOT fall back to id_b!)
        with self.assertRaises(HTTPException) as ctx1:
            import_screenshot(
                "A-01",
                ImportRequest(
                    preview_id=parsed["preview_id"],
                    transactions=[
                        ImportTransaction(
                            row_index=r0["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                            price=30000.0, amount=1, date="2026-06-07",
                            matched_db_id=id_a, allow_duplicate=True,
                            batch_occurrence_index=r0["batch_occurrence_index"], batch_sig_hash=r0["batch_sig_hash"],
                        ),
                        ImportTransaction(
                            row_index=r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                            price=30000.0, amount=1, date="2026-06-07",
                            batch_occurrence_index=r1["batch_occurrence_index"], batch_sig_hash=r1["batch_sig_hash"],
                        ),
                    ],
                    excluded_duplicates=[],
                ),
            )
        self.assertEqual(ctx1.exception.status_code, 409)

        # 2) Unchecked r0 in excluded_duplicates still bound to deleted id_a MUST raise 409!
        with self.assertRaises(HTTPException) as ctx2:
            import_screenshot(
                "A-01",
                ImportRequest(
                    preview_id=parsed["preview_id"],
                    transactions=[
                        ImportTransaction(
                            row_index=r1["row_index"], ts_code="", name="银行转证券", trans_type="DEPOSIT",
                            price=30000.0, amount=1, date="2026-06-07",
                            batch_occurrence_index=r1["batch_occurrence_index"], batch_sig_hash=r1["batch_sig_hash"],
                        ),
                    ],
                    excluded_duplicates=[ImportTransaction(**d) for d in parsed["preview_duplicates"]],
                ),
            )
        self.assertEqual(ctx2.exception.status_code, 409)

        # 3) Two items claiming the same existing id_b MUST raise 409!
        with self.assertRaises(HTTPException) as ctx3:
            import_screenshot(
                "A-01",
                ImportRequest(
                    preview_id="pv-contend-cf",
                    transactions=[
                        ImportTransaction(
                            row_index=0, ts_code="", name="银行转证券", trans_type="DEPOSIT",
                            price=30000.0, amount=1, date="2026-06-07",
                            matched_db_id=id_b, allow_duplicate=True,
                        ),
                        ImportTransaction(
                            row_index=1, ts_code="", name="银行转证券", trans_type="DEPOSIT",
                            price=30000.0, amount=1, date="2026-06-07",
                            matched_db_id=id_b, allow_duplicate=False,
                        ),
                    ],
                    excluded_duplicates=[],
                ),
            )
        self.assertEqual(ctx3.exception.status_code, 409)

        self.assertAlmostEqual(self._get_cash("A-01"), cash_before, places=2)
        with db_mod.get_db() as conn:
            cnt_after = conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='A-01'").fetchone()[0]
        self.assertEqual(cnt_after, cnt_before)

    def test_capital_flow_idempotency_hkd_archive_reconcile_and_watermark_boundary(self):
        from web.backend.api.accounts_db import CapitalFlowCreate, add_capital_flow, get_account_ledger_watermark
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.migrate import migrate_capital_flow_idempotency

        # Idempotent capital flow replay + conflicting hash 409
        cf1 = add_capital_flow(
            "A-01",
            CapitalFlowCreate(flow_type="DEPOSIT", amount=5000.0, date="2026-06-01", client_request_id="cf-idem-1"),
        )
        cf1_replay = add_capital_flow(
            "A-01",
            CapitalFlowCreate(flow_type="DEPOSIT", amount=5000.0, date="2026-06-01", client_request_id="cf-idem-1"),
        )
        self.assertTrue(cf1_replay.get("idempotent_replay"))
        self.assertEqual(cf1_replay["id"], cf1["id"])
        self.assertAlmostEqual(self._get_cash("A-01"), 105000.0, places=2)
        with self.assertRaises(HTTPException) as ctx_idem:
            add_capital_flow(
                "A-01",
                CapitalFlowCreate(flow_type="DEPOSIT", amount=6000.0, date="2026-06-01", client_request_id="cf-idem-1"),
            )
        self.assertEqual(ctx_idem.exception.status_code, 409)
        migrate_capital_flow_idempotency()  # idempotent check

        # HKD estimated BUY + SELL clearing into archived_holdings -> pure reconcile updates cash & archive!
        b_hk = create_transaction(
            "A-02",
            TransactionCreate(
                ts_code="00700.HK", name="腾讯控股", trans_type="BUY", price=100.0, amount=100,
                date="2026-06-01", price_currency="HKD", fx_rate=0.90,
            ),
        )
        s_hk = create_transaction(
            "A-02",
            TransactionCreate(
                ts_code="00700.HK", name="腾讯控股", trans_type="SELL", price=110.0, amount=-100,
                date="2026-06-05", price_currency="HKD", fx_rate=0.90,
            ),
        )
        self.assertEqual(self._get_tx(b_hk["id"])["fee_source"], "estimated")
        self.assertEqual(self._get_tx(s_hk["id"])["fee_source"], "estimated")

        # Broker clears exact FX rate 0.91 and exact broker fee/stamp_tax -> inserted=0, reconciled=2
        rec_hk = _write_to_db(
            "A-02",
            [
                {
                    "ts_code": "00700.HK", "name": "腾讯控股", "trans_type": "BUY",
                    "price": 100.0, "amount": 100, "total_amt": 9100.0, "fee": 12.0, "stamp_tax": 10.0,
                    "date": "2026-06-01", "remarks": None, "price_currency": "HKD", "fx_rate": 0.91,
                },
                {
                    "ts_code": "00700.HK", "name": "腾讯控股", "trans_type": "SELL",
                    "price": 110.0, "amount": 100, "total_amt": 10010.0, "fee": 12.0, "stamp_tax": 11.0,
                    "date": "2026-06-05", "remarks": None, "price_currency": "HKD", "fx_rate": 0.91,
                },
            ],
            [],
        )
        self.assertEqual(rec_hk["transactions"], {"inserted": 0, "skipped": 2})
        self.assertEqual(rec_hk["reconciled"], 2)
        # Cash: 50000 - (9100 + 22) + (10010 - 23) = 50865.00
        self.assertAlmostEqual(self._get_cash("A-02"), 50865.00, places=2)
        with db_mod.get_db() as conn:
            arch = conn.execute(
                "SELECT total_buy_amount, total_sell_amount, total_profit, total_fees FROM archived_holdings "
                "WHERE account_id='A-02' AND ts_code='00700.HK'"
            ).fetchone()
            self.assertAlmostEqual(float(arch["total_buy_amount"]), 9122.0, places=2)
            self.assertAlmostEqual(float(arch["total_sell_amount"]), 9987.0, places=2)
            self.assertAlmostEqual(float(arch["total_fees"]), 45.0, places=2)

        # Watermark same-day > 10 entries keeps earlier-inserted later HH:MM entry in top 5
        for idx in range(15):
            tm = "15:00" if idx == 0 else "09:30"
            create_transaction(
                "A-01",
                TransactionCreate(
                    ts_code="600519.SH", name="贵州茅台", trans_type="BUY",
                    price=10.0 + idx * 0.1, amount=100, date="2026-06-15",
                    remarks=f"截图导入 {tm}", allow_duplicate=True,
                ),
            )
        wm = get_account_ledger_watermark("A-01", limit=5)
        self.assertEqual(len(wm["recent_entries"]), 5)
        self.assertEqual(wm["recent_entries"][0]["time"], "15:00")


if __name__ == "__main__":
    unittest.main()
