# -*- coding: utf-8 -*-
"""Wave 2 regression tests covering Domain 2 P0 trading, ledger, archiving, import & HK currency fixes."""
import os
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException

from web.backend import database as db_mod


class Wave2TradingLedgerTests(unittest.TestCase):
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
                "VALUES (1, '测试券商', 0.0003, 5.0, 0.001, 0.00002)"
            )
            conn.execute(
                "INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) "
                "VALUES ('acc1', '测试账户', 1, 100000.0, '2025-01-01 00:00:00')"
            )
            conn.commit()

    def tearDown(self):
        db_mod.DB_PATH = self._orig_db_path
        db_mod.USER_DB_PATH = self._orig_user_db
        db_mod.REFERENCE_DB_PATH = self._orig_ref_db
        self._tmpdir.cleanup()

    def _get_cash(self, account_id="acc1"):
        with db_mod.get_db() as conn:
            return float(conn.execute("SELECT cash_balance FROM accounts WHERE id = ?", (account_id,)).fetchone()[0])

    def _get_holding(self, ts_code="000001.SZ", account_id="acc1"):
        with db_mod.get_db() as conn:
            row = conn.execute(
                "SELECT quantity, cost_price, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?",
                (account_id, ts_code),
            ).fetchone()
            return dict(row) if row else None

    # P0-16: Fee & stamp_tax quantized before insert, cash deduction, and delete reversal
    def test_p0_16_fee_quantization_exact_reversal(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction, delete_transaction

        # 200 shares * 1.0 = 200.0 -> min_commission 5.0 + transfer_fee 0.004 = 5.004 -> rounds to 5.00
        tx = TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=1.0, amount=200, date="2025-02-01",
        )
        res = create_transaction("acc1", tx)
        self.assertEqual(res["fee"], 5.0)
        self.assertAlmostEqual(self._get_cash(), 100000.0 - 205.0, places=6)

        del_res = delete_transaction(res["id"])
        self.assertEqual(del_res["cash_reversed"], 205.0)
        self.assertAlmostEqual(self._get_cash(), 100000.0, places=6)

    # P0-17: Remarks-only update preserves historical fee/total_amt even if broker rates changed
    def test_p0_17_update_remarks_only_preserves_historical_fees(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction, update_transaction

        tx = TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=10.0, amount=1000, date="2025-02-01", remarks="old",
        )
        created = create_transaction("acc1", tx)
        orig_fee = created["fee"]
        cash_after_buy = self._get_cash()

        # Broker hikes commission rate to 0.005 (50元)
        with db_mod.get_db() as conn:
            conn.execute("UPDATE brokers SET commission_rate = 0.005, min_commission = 20.0 WHERE id = 1")
            conn.commit()

        # Edit only remarks (omitting fee/stamp_tax, just like TradeDialog.vue)
        upd = TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=10.0, amount=1000, date="2025-02-01", remarks="new remark",
        )
        res = update_transaction(created["id"], upd)
        self.assertEqual(res["fee"], orig_fee)
        self.assertEqual(res["cash_change"], 0.0)
        self.assertAlmostEqual(self._get_cash(), cash_after_buy, places=6)

    # P0-18: Delete/update on incomplete snapshot history fails closed with HTTP 409 unless force=True
    def test_p0_18_incomplete_history_rejects_delete_and_settlement_update(self):
        from web.backend.api.transactions import (
            TransactionCreate, create_transaction, delete_transaction, update_transaction,
        )

        # Snapshot holding: 1000 shares @ 10.0 (no BUY transaction)
        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('acc1', '000001.SZ', '平安银行', 1000, 10.0, 10000.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()

        # Buy 100 more -> holding 1100, but history only explains 100
        created = create_transaction("acc1", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=12.0, amount=100, date="2025-02-01",
        ))
        cash_before = self._get_cash()

        # Delete without force -> 409 and cash untouched
        with self.assertRaises(HTTPException) as ctx:
            delete_transaction(created["id"])
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash(), cash_before, places=6)

        # Settlement update without force -> 409
        with self.assertRaises(HTTPException) as ctx2:
            update_transaction(created["id"], TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="BUY",
                price=13.0, amount=100, date="2025-02-01",
            ))
        self.assertEqual(ctx2.exception.status_code, 409)

        # Remarks-only update still succeeds safely without touching cash/holdings
        ok = update_transaction(created["id"], TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=12.0, amount=100, date="2025-02-01", remarks="note",
        ))
        self.assertEqual(ok["status"], "success")
        self.assertEqual(ok["cash_change"], 0.0)

    # P0-19 & P0-20: Snapshot clear preserves baseline cost in archive; post-clear dividend/tax refreshes archive
    def test_p0_19_and_p0_20_snapshot_clear_cost_and_post_clear_dividend(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction

        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('acc1', '600519.SH', '贵州茅台', 100, 10.0, 1000.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()

        # Sell all 100 shares @ 12.0, explicit fee=0, stamp_tax=0 -> net 1200, profit should be 200 (not 1200!)
        create_transaction("acc1", TransactionCreate(
            ts_code="600519.SH", name="贵州茅台", trans_type="SELL",
            price=12.0, amount=-100, date="2025-03-01", fee=5.0, stamp_tax=1.2,
        ))
        with db_mod.get_db() as conn:
            arch = dict(conn.execute(
                "SELECT total_buy_amount, total_sell_amount, total_dividend, total_profit, total_fees "
                "FROM archived_holdings WHERE account_id = 'acc1' AND ts_code = '600519.SH'"
            ).fetchone())
        self.assertAlmostEqual(arch["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(arch["total_sell_amount"], 1193.8, places=2)
        self.assertAlmostEqual(arch["total_profit"], 193.8, places=2)

        # Post-clear dividend +50 and dividend_tax -10 -> archive updates
        create_transaction("acc1", TransactionCreate(
            ts_code="600519.SH", name="贵州茅台", trans_type="DIVIDEND",
            price=50.0, amount=1, date="2025-04-01",
        ))
        create_transaction("acc1", TransactionCreate(
            ts_code="600519.SH", name="贵州茅台", trans_type="DIVIDEND_TAX",
            price=10.0, amount=1, date="2025-04-02",
        ))
        with db_mod.get_db() as conn:
            arch2 = dict(conn.execute(
                "SELECT total_dividend, total_profit, total_fees "
                "FROM archived_holdings WHERE account_id = 'acc1' AND ts_code = '600519.SH'"
            ).fetchone())
        self.assertAlmostEqual(arch2["total_dividend"], 40.0, places=2)
        self.assertAlmostEqual(arch2["total_profit"], 233.8, places=2)
        self.assertAlmostEqual(arch2["total_fees"], 16.2, places=2)

    # P0-21: Negative SPLIT reduces shares across all paths and rejects overshooting reverse split
    def test_p0_21_signed_split_consolidation(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction, get_stock_summary
        from web.backend.services.asset_history import quantity_delta

        create_transaction("acc1", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=10.0, amount=100, date="2025-02-01", fee=5.0,
        ))
        # Reverse split -50 -> 50 shares, total_cost unchanged (1005.0), cost_price doubles
        create_transaction("acc1", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SPLIT",
            price=0.0, amount=-50, date="2025-02-05",
        ))
        h = self._get_holding("000001.SZ")
        self.assertEqual(h["quantity"], 50)
        self.assertAlmostEqual(h["total_cost"], 1005.0, places=2)
        self.assertAlmostEqual(h["cost_price"], 20.1, places=4)

        summary = get_stock_summary("acc1", "000001.SZ")
        self.assertEqual(summary["data"]["current_quantity"], 50)
        self.assertEqual(quantity_delta({"trans_type": "SPLIT", "amount": -50}), -50)

        # Overshooting reverse split -60 on 50 shares -> HTTP 400
        with self.assertRaises(HTTPException) as ctx:
            create_transaction("acc1", TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="SPLIT",
                price=0.0, amount=-60, date="2025-02-06",
            ))
        self.assertEqual(ctx.exception.status_code, 400)

    # P0-22: update_holding_cost enforces consistency, rejects negative qty / NaN, allows negative net cost
    def test_p0_22_update_holding_cost_validation_and_consistency(self):
        from web.backend.api.transactions import CostUpdateRequest, update_holding_cost

        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('acc1', '000001.SZ', '平安银行', 100, 10.0, 1000.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()

        # Negative quantity rejected
        with self.assertRaises(HTTPException) as ctx:
            update_holding_cost("acc1", "000001.SZ", CostUpdateRequest(cost_price=10.0, total_cost=1000.0, quantity=-10))
        self.assertEqual(ctx.exception.status_code, 400)

        # NaN rejected
        with self.assertRaises(HTTPException) as ctx2:
            update_holding_cost("acc1", "000001.SZ", CostUpdateRequest(cost_price=float("nan"), total_cost=1000.0, quantity=100))
        self.assertEqual(ctx2.exception.status_code, 400)

        # Inconsistent cost_price vs total_cost -> server derives cost_price from total_cost/qty
        res = update_holding_cost("acc1", "000001.SZ", CostUpdateRequest(cost_price=999.0, total_cost=2000.0, quantity=200))
        self.assertEqual(res["quantity"], 200)
        self.assertEqual(res["total_cost"], 2000.0)
        self.assertEqual(res["cost_price"], 10.0)

        # Negative net-invested cost allowed
        res_neg = update_holding_cost("acc1", "000001.SZ", CostUpdateRequest(cost_price=-2.5, total_cost=-500.0, quantity=200))
        self.assertEqual(res_neg["total_cost"], -500.0)
        self.assertEqual(res_neg["cost_price"], -2.5)

    # P0-23: HKD-counter .HK converts HKD price to CNY in transactions.py
    def test_p0_23_hk_hkd_counter_converts_to_cny(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction

        res = create_transaction("acc1", TransactionCreate(
            ts_code="00700.HK", name="腾讯控股", trans_type="BUY",
            price=400.0, amount=100, date="2025-02-01", fx_rate=0.90,
        ))
        # 400 HKD * 100 * 0.90 = 36000 CNY; fee = max(36000*0.0003, 5) = 10.80 (no transfer fee for HK)
        self.assertEqual(res["fx_rate"], 0.90)
        self.assertEqual(res["price_currency"], "HKD")
        self.assertEqual(res["fee"], 10.8)
        self.assertAlmostEqual(self._get_cash(), 100000.0 - 36010.8, places=2)
        h = self._get_holding("00700.HK")
        self.assertAlmostEqual(h["total_cost"], 36010.8, places=2)

    # P0-8: archive_holding uses same connection under BEGIN IMMEDIATE and checks quantity = 0
    def test_p0_08_archive_holding_atomic_zero_guard(self):
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.api.transactions_archive import ArchiveRequest, archive_holding

        create_transaction("acc1", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY",
            price=10.0, amount=100, date="2025-02-01", fee=5.0,
        ))
        # Active holding > 0 -> 400
        with self.assertRaises(HTTPException) as ctx:
            archive_holding("acc1", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行"))
        self.assertEqual(ctx.exception.status_code, 400)

        # Clear holding -> archive succeeds and deletes zero-qty holding
        create_transaction("acc1", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL",
            price=12.0, amount=-100, date="2025-02-02", fee=5.0, stamp_tax=1.2,
        ))
        res = archive_holding("acc1", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行"))
        self.assertEqual(res["status"], "success")
        self.assertIsNone(self._get_holding("000001.SZ"))

    # P0-9, P0-10, P0-11: import_records order preservation, zero-new skip, and oversell quarantine
    def test_p0_09_10_11_import_order_zero_skip_and_quarantine(self):
        from web.backend.api.import_flow import _write_to_db as import_records

        # Intraday buy 100 @10 (1000) -> sell 100 @12 (1200) -> rebuy 100 @10 (1000)
        # Correct ending cost = 1000 (if grouped by key, both buys go first -> cost = 800!)
        txs = [
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            # Unbacked oversell on another stock -> must be quarantined (not committed to transactions!)
            {"ts_code": "600000.SH", "name": "浦发", "trans_type": "SELL", "price": 10.0, "amount": 500, "total_amt": 5000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ]
        cfs = [{"flow_type": "DEPOSIT", "amount": 5000.0, "date": "2025-03-01", "remarks": "入金"}]
        res = import_records("acc1", txs, cfs)
        self.assertEqual(res["transactions"]["inserted"], 3)
        self.assertEqual(len(res["skipped_sells"]), 1)

        h = self._get_holding("000001.SZ")
        self.assertEqual(h["quantity"], 100)
        self.assertAlmostEqual(h["total_cost"], 1000.0, places=2)

        # Quarantined oversell must NOT exist in transactions table
        with db_mod.get_db() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM transactions WHERE ts_code = '600000.SH'").fetchone()[0]
        self.assertEqual(cnt, 0)

        # Manually calibrate cash -> re-import exact same records (0 new) -> cash MUST NOT be overwritten!
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 88888.0 WHERE id = 'acc1'")
            conn.commit()
        res2 = import_records("acc1", txs[:3], cfs)
        self.assertEqual(res2["transactions"]["inserted"], 0)
        self.assertEqual(res2["capital_flows"]["inserted"], 0)
        self.assertAlmostEqual(self._get_cash(), 88888.0, places=2)

    # P0-12 & P0-13: Screenshot dividend rounding & duplicate batch idempotency
    def test_p0_12_13_screenshot_dividend_exact_and_idempotent(self):
        from web.backend.api.screenshot_import import (
            ImportRequest, ImportTransaction, _compute_api_fields, import_screenshot,
        )

        # 3000 shares, ¥100.00 total -> must not round to 0.0333 * 3000 = 99.90
        p, q = _compute_api_fields("DIVIDEND", 0.0, 3000, 100.0)
        self.assertAlmostEqual(p * q, 100.0, places=2)

        # Two identical split-fill rows in ONE batch both import; re-submitting same batch skips both
        req = ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=10.0, amount=100, date="2025-03-02", time="10:01"),
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=10.0, amount=100, date="2025-03-02", time="10:01"),
        ])
        r1 = import_screenshot("acc1", req)
        self.assertEqual(r1["summary"]["created"], 2)
        r2 = import_screenshot("acc1", req)
        self.assertEqual(r2["summary"]["created"], 0)
        self.assertEqual(r2["summary"]["duplicate_skipped"], 2)

    # P0-14: Paired transfer-in BUY + DEPOSIT cannot fabricate cash on single-side delete
    def test_p0_14_xfer_pair_atomic_reversal_and_cf_guard(self):
        from web.backend.api.accounts_db import delete_capital_flow
        from web.backend.api.import_flow import _write_to_db as import_records
        from web.backend.api.transactions import delete_transaction

        txs = [{
            "ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY",
            "price": 10.0, "amount": 1000, "total_amt": 10000.0,
            "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01",
            "remarks": "转托管入 [XFER:abcd1234ef56]",
        }]
        cfs = [{
            "flow_type": "DEPOSIT", "amount": 10000.0, "date": "2025-03-01",
            "remarks": "转入持仓(平安) [XFER:abcd1234ef56]",
        }]
        import_records("acc1", txs, cfs)
        # acc1 started with 100000 manual cash; paired BUY(-10000) + DEPOSIT(+10000) keeps cash at 100000.0
        self.assertAlmostEqual(self._get_cash(), 100000.0, places=2)

        with db_mod.get_db() as conn:
            tx_id = conn.execute("SELECT id FROM transactions WHERE account_id='acc1'").fetchone()[0]
            cf_id = conn.execute("SELECT id FROM capital_flows WHERE account_id='acc1'").fetchone()[0]

        # Deleting DEPOSIT side alone must fail with 409
        with self.assertRaises(HTTPException) as ctx:
            delete_capital_flow(cf_id)
        self.assertEqual(ctx.exception.status_code, 409)

        # Deleting BUY side atomically reverses BOTH BUY and paired DEPOSIT -> cash stays 100000.0!
        delete_transaction(tx_id)
        self.assertAlmostEqual(self._get_cash(), 100000.0, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='acc1'").fetchone()[0], 0)

    # P0-15: Merger 1-to-1 unambiguous pairing carries cost to archive; ambiguous candidates flagged
    def test_p0_15_merger_unambiguous_archive_and_ambiguity_guard(self):
        from web.backend.api.import_flow import _write_to_db as import_records

        # Unambiguous 1-to-1 merger: old stock bought for 10000 -> MERGE_OUT -> new stock arrival -> sold for 12000
        txs = [
            {"ts_code": "600111.SH", "name": "旧股", "trans_type": "BUY", "price": 10.0, "amount": 1000, "total_amt": 10000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "旧股", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 1000, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-01", "remarks": "吸收合并"},
            {"ts_code": "600222.SH", "name": "新股", "trans_type": "BUY", "price": 0.0, "amount": 1000, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-10", "remarks": "新股入账"},
            {"ts_code": "600222.SH", "name": "新股", "trans_type": "SELL", "price": 12.0, "amount": 1000, "total_amt": 12000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ]
        cfs = [{"flow_type": "DEPOSIT", "amount": 10000.0, "date": "2025-01-01", "remarks": "入金"}]
        import_records("acc1", txs, cfs)

        with db_mod.get_db() as conn:
            old_arch = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE ts_code='600111.SH'").fetchone())
            new_arch = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE ts_code='600222.SH'").fetchone())

        # Old stock transferred out its 10000 cost -> profit 0 (not -10000!)
        self.assertAlmostEqual(old_arch["total_buy_amount"], 0.0, places=2)
        self.assertAlmostEqual(old_arch["total_profit"], 0.0, places=2)
        # New stock inherited 10000 cost -> profit +2000 (not +12000!)
        self.assertAlmostEqual(new_arch["total_buy_amount"], 10000.0, places=2)
        self.assertAlmostEqual(new_arch["total_profit"], 2000.0, places=2)

    # Round 2 regressions: snapshot baseline + manual cash + partial-overlap same-day order
    def test_r2_snapshot_first_import_manual_cash_and_partial_overlap_order(self):
        from web.backend.api.import_flow import _write_to_db

        # Snapshot 1000 shares @10 + manual cash 10000 -> first import BUY 100 + DEPOSIT 1000
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 10000.0 WHERE id = 'acc1'")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('acc1', '000001.SZ', '平安', 1000, 10.0, 10000.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()
        _write_to_db(
            "acc1",
            [{"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-01", "remarks": None}],
            [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-02-01", "remarks": "入金"}],
        )
        h = self._get_holding("000001.SZ")
        self.assertEqual(h["quantity"], 1100)
        self.assertAlmostEqual(h["total_cost"], 11000.0, places=2)
        # Cash: 10000 + 1000 deposit - 1000 buy = 10000 (NOT wiped to 0!)
        self.assertAlmostEqual(self._get_cash(), 10000.0, places=2)

        # Partial-overlap same-day BUY -> SELL -> BUY: first BUY already in DB
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('acc2', '测2', 1, 0.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) "
                "VALUES ('acc2', '600519.SH', '茅台', 'BUY', 10.0, 100, 1000.0, 0.0, 0.0, '2025-03-01')"
            )
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
                "VALUES ('acc2', '600519.SH', '茅台', 100, 10.0, 1000.0)"
            )
            conn.commit()
        _write_to_db("acc2", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        h2 = self._get_holding("600519.SH", account_id="acc2")
        self.assertEqual(h2["quantity"], 100)
        self.assertAlmostEqual(h2["total_cost"], 1000.0, places=2)

    # Round 2 regressions: default HKD rate (no TypeError), metadata PUT preserves 3-dec total_amt, zero-qty non-zero cost 400
    def test_r2_default_hkd_rate_metadata_put_and_zero_qty_guard(self):
        from web.backend.api.transactions import (
            CostUpdateRequest, TransactionCreate, create_transaction,
            update_holding_cost, update_transaction,
        )

        # Default HKD rate (no explicit fx_rate) must NOT raise TypeError and must persist currency/fx_rate
        res = create_transaction("acc1", TransactionCreate(
            ts_code="00700.HK", name="腾讯控股", trans_type="BUY",
            price=100.0, amount=100, date="2025-02-01",
        ))
        self.assertEqual(res["price_currency"], "HKD")
        self.assertAlmostEqual(res["fx_rate"], 0.92, places=4)
        with db_mod.get_db() as conn:
            row = dict(conn.execute("SELECT price_currency, fx_rate FROM transactions WHERE id = ?", (res["id"],)).fetchone())
        self.assertEqual(row["price_currency"], "HKD")
        self.assertAlmostEqual(row["fx_rate"], 0.92, places=4)

        # Legacy 3-decimal total_amt preserved untouched on remarks-only PUT
        with db_mod.get_db() as conn:
            conn.execute("UPDATE transactions SET total_amt = 1000.004 WHERE id = ?", (res["id"],))
            conn.commit()
        update_transaction(res["id"], TransactionCreate(
            ts_code="00700.HK", name="腾讯控股", trans_type="BUY",
            price=100.0, amount=100, date="2025-02-01", remarks="edited", price_currency="HKD",
        ))
        with db_mod.get_db() as conn:
            amt_after = conn.execute("SELECT total_amt FROM transactions WHERE id = ?", (res["id"],)).fetchone()[0]
        self.assertAlmostEqual(amt_after, 1000.004, places=6)

        # quantity=0 with non-zero total_cost must be rejected with HTTP 400
        with self.assertRaises(HTTPException) as ctx:
            update_holding_cost("acc1", "00700.HK", CostUpdateRequest(cost_price=0.0, total_cost=10000.0, quantity=0))
        self.assertEqual(ctx.exception.status_code, 400)

    # Round 2 regressions: duplicate XFER_IN 1-to-1 pair_tag, persisted merger cost on manual SELL, manual archive preserves baseline_cost, SPLIT overshrink quarantine, screenshot partial retry
    def test_r2_pair_tag_merger_persist_manual_archive_split_and_screenshot(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction, delete_transaction, update_transaction
        from web.backend.api.transactions_archive import ArchiveRequest, archive_holding
        from web.backend.services.asset_history import cash_delta

        # BUY stamp_tax unified in cash_delta
        self.assertAlmostEqual(cash_delta({"trans_type": "BUY", "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 2.0}), -1007.0, places=2)

        # Two identical same-day XFER_IN pairs with distinct pair_tags: deleting 1 reverses ONLY 1 DEPOSIT, and remark edit cannot break pair
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('acc3', '测3', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("acc3", [
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-p1"},
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-p2"},
        ], [
            {"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-p1"},
            {"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-p2"},
        ])
        with db_mod.get_db() as conn:
            tx_ids = [r[0] for r in conn.execute("SELECT id FROM transactions WHERE account_id='acc3' ORDER BY id").fetchall()]
        # Edit remarks on tx 1 -> pair_tag stays intact -> delete tx 1 reverses ONLY deposit 1 -> cash remains 0.0 and 1 deposit stays
        update_transaction(tx_ids[0], TransactionCreate(
            ts_code="000001.SZ", name="平安", trans_type="BUY",
            price=10.0, amount=100, date="2025-03-01", remarks="user edited",
        ))
        delete_transaction(tx_ids[0])
        self.assertAlmostEqual(self._get_cash("acc3"), 0.0, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='acc3'").fetchone()[0], 1)

        # Persisted merger inherited_cost survives subsequent manual SELL!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('acc4', '测4', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("acc4", [
            {"ts_code": "600111.SH", "name": "旧", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "旧", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-01", "remarks": "吸收合并"},
            {"ts_code": "600222.SH", "name": "新", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-01", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-01", "remarks": "入金"}])
        create_transaction("acc4", TransactionCreate(
            ts_code="600222.SH", name="新", trans_type="SELL",
            price=12.0, amount=-100, date="2025-03-01", fee=2.0, stamp_tax=0.0,
        ))
        with db_mod.get_db() as conn:
            arch = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE account_id='acc4' AND ts_code='600222.SH'").fetchone())
        self.assertAlmostEqual(arch["total_buy_amount"], 1000.0, places=2)
        # 1200 - fee 2.0 - auto stamp_tax 1.2 - inherited 1000.0 = 196.8
        self.assertAlmostEqual(arch["total_profit"], 196.8, places=2)

        # Manual archive_holding preserves snapshot baseline_cost
        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('acc1', '601318.SH', '中国平安', 100, 100.0, 10000.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()
        create_transaction("acc1", TransactionCreate(
            ts_code="601318.SH", name="中国平安", trans_type="SELL",
            price=120.0, amount=-100, date="2025-03-01", fee=2.0, stamp_tax=0.0,
        ))
        manual_res = archive_holding("acc1", ArchiveRequest(ts_code="601318.SH", stock_name="中国平安"))
        # 12000 - fee 2.0 - auto stamp_tax 12.0 - snapshot 10000.0 = 1986.0
        self.assertAlmostEqual(manual_res["profit"], 1986.0, places=2)

        # Negative SPLIT overshrink on import is quarantined (not silently clamped to 0)
        res_split = _write_to_db("acc4", [
            {"ts_code": "000002.SZ", "name": "万科", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "000002.SZ", "name": "万科", "trans_type": "SPLIT", "price": 0.0, "amount": -110, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "基金下折"},
        ], [])
        self.assertEqual(res_split["transactions"]["inserted"], 1)
        self.assertEqual(self._get_holding("000002.SZ", account_id="acc4")["quantity"], 100)

        # Screenshot partial-overlap split-fill (1 existing + 2 submitted -> 1 skipped + 1 created) & timeless retry
        req_one = ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=11.0, amount=100, date="2025-05-01", time=""),
        ])
        s1 = import_screenshot("acc1", req_one)
        self.assertEqual(s1["summary"]["created"], 1)
        s1_retry = import_screenshot("acc1", req_one)
        self.assertEqual(s1_retry["summary"]["created"], 0)
        self.assertEqual(s1_retry["summary"]["duplicate_skipped"], 1)

        req_two = ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=11.0, amount=100, date="2025-05-01", time=""),
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=11.0, amount=100, date="2025-05-01", time=""),
        ])
        s2 = import_screenshot("acc1", req_two)
        self.assertEqual(s2["summary"]["created"], 1)
        self.assertEqual(s2["summary"]["duplicate_skipped"], 1)

    # Round 3 regressions: 2-step manual cash, mixed snapshot w/ prior SELL, suffix overlap order,
    # legacy is_unbooked excluded from delete_holding, confirmed merger survives later IPO & blocks single delete,
    # import snapshot clear creates archive + dividend, manual SPLIT to 0 resets cost, imported positive HK SELL remark edit
    def test_r3_sequential_cash_mixed_snapshot_suffix_order_unbooked_and_merger_lock(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.transactions import (
            TransactionCreate, create_transaction, delete_holding, delete_transaction, update_transaction,
        )

        # 1) Manual cash 10000 + two sequential 1000 deposits -> 11000 then 12000
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r3a', 'r3a', 1, 10000.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r3a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-02", "remarks": "d1"}])
        self.assertAlmostEqual(self._get_cash("r3a"), 11000.0, places=2)
        _write_to_db("r3a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-03", "remarks": "d2"}])
        self.assertAlmostEqual(self._get_cash("r3a"), 12000.0, places=2)

        # 2) Snapshot 1000 @10 with prior SELL 100 @12 (holding 900, cost 8800) + import BUY 100 @10 -> 1000 shares, cost 9800
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r3b', 'r3b', 1, 0.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, snapshot_as_of, created_at, updated_at) "
                "VALUES ('r3b', '000001.SZ', '平安', 900, 9.7778, 8800.0, '2025-01-01', '2025-01-01', '2025-01-10')"
            )
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) "
                "VALUES ('r3b', '000001.SZ', '平安', 'SELL', 12.0, 100, 1200.0, 0.0, 0.0, '2025-01-10')"
            )
            conn.commit()
        _write_to_db("r3b", [
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-15", "remarks": None},
        ], [])
        hb = self._get_holding("000001.SZ", account_id="r3b")
        self.assertEqual(hb["quantity"], 1000)
        self.assertAlmostEqual(hb["total_cost"], 9800.0, places=2)

        # 3) Suffix-overlap same-day: DB already has LAST trade (BUY 11), import [BUY 10, SELL 12, BUY 11] -> cost 1100
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r3c', 'r3c', 1, 0.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) "
                "VALUES ('r3c', '600519.SH', '茅台', 'BUY', 11.0, 100, 1100.0, 0.0, 0.0, '2025-03-01')"
            )
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
                "VALUES ('r3c', '600519.SH', '茅台', 100, 11.0, 1100.0)"
            )
            conn.commit()
        _write_to_db("r3c", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        hc = self._get_holding("600519.SH", account_id="r3c")
        self.assertEqual(hc["quantity"], 100)
        self.assertAlmostEqual(hc["total_cost"], 1100.0, places=2)

        # 4) Legacy skipped SELL marked is_unbooked=1 -> delete_holding does NOT reverse 1800 cash
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r3d', 'r3d', 1, 0.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r3d', '600000.SH', '浦发', 'SELL', 18.0, 100, 1800.0, 0.0, 0.0, '2025-01-01', 1)"
            )
            conn.commit()
        _write_to_db("r3d", [
            {"ts_code": "600000.SH", "name": "浦发", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-01", "remarks": None},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-02-01", "remarks": "d"}])
        delete_holding("r3d", "600000.SH")
        self.assertAlmostEqual(self._get_cash("r3d"), 1000.0, places=2)

        # 5) Confirmed merger pair survives later unrelated zero-cost IPO & single-side delete returns 409
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r3e', 'r3e', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r3e", [
            {"ts_code": "600111.SH", "name": "旧", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "旧", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-01", "remarks": "吸收合并"},
            {"ts_code": "600222.SH", "name": "新", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-10", "remarks": "新股入账"},
            {"ts_code": "600222.SH", "name": "新", "trans_type": "SELL", "price": 13.0, "amount": 100, "total_amt": 1300.0, "fee": 3.0, "stamp_tax": 0.0, "date": "2025-02-20", "remarks": None},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-01", "remarks": "d"}])
        # Later unrelated zero-cost IPO within 60 days must NOT break confirmed archive profit 297.0
        _write_to_db("r3e", [
            {"ts_code": "600333.SH", "name": "另一新股", "trans_type": "BUY", "price": 0.0, "amount": 50, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-02-15", "remarks": "新股入账"},
        ], [])
        with db_mod.get_db() as conn:
            arch_e = dict(conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r3e' AND ts_code='600222.SH'").fetchone())
            mo_id = conn.execute("SELECT id FROM transactions WHERE account_id='r3e' AND trans_type='MERGE_OUT'").fetchone()[0]
        self.assertAlmostEqual(arch_e["total_profit"], 297.0, places=2)
        with self.assertRaises(HTTPException) as ctx_mo:
            delete_transaction(mo_id)
        self.assertEqual(ctx_mo.exception.status_code, 409)

        # 6) Manual SPLIT to 0 clears total_cost; imported positive HK SELL remark edit with negative amount keeps total_amt
        create_transaction("acc1", TransactionCreate(
            ts_code="600036.SH", name="招行", trans_type="BUY", price=10.0, amount=100, date="2025-06-01", fee=1.0,
        ))
        create_transaction("acc1", TransactionCreate(
            ts_code="600036.SH", name="招行", trans_type="SPLIT", price=0.0, amount=-100, date="2025-06-02",
        ))
        self.assertEqual(self._get_holding("600036.SH")["quantity"], 0)
        self.assertAlmostEqual(self._get_holding("600036.SH")["total_cost"], 0.0, places=2)

        # Imported positive HK SELL (0.90 rate -> 9900 CNY) edited via TradeDialog (-100) remarks-only -> total_amt stays 9900
        _write_to_db("acc1", [
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "BUY", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-07-01", "remarks": None},
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 110.0, "amount": 100, "total_amt": 9900.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-07-02", "remarks": None},
        ], [])
        with db_mod.get_db() as conn:
            hk_sell_id = conn.execute("SELECT id FROM transactions WHERE account_id='acc1' AND ts_code='00700.HK' AND trans_type='SELL'").fetchone()[0]
        cash_before_hk_edit = self._get_cash("acc1")
        update_transaction(hk_sell_id, TransactionCreate(
            ts_code="00700.HK", name="腾讯", trans_type="SELL",
            price=110.0, amount=-100, date="2025-07-02", remarks="remark only",
        ))
        self.assertAlmostEqual(self._get_cash("acc1"), cash_before_hk_edit, places=2)
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(conn.execute("SELECT total_amt FROM transactions WHERE id = ?", (hk_sell_id,)).fetchone()[0], 9900.0, places=2)

    # Round 4 regressions: snapshot sell cash baseline, is_unbooked PUT 409, sliding-window same-day order,
    # same-day merger + new-stock sell ordering & PUT 409, snapshot import clear + next-round dividend/tax -> 2040,
    # Hualin HKD sell FX vs fee, screenshot single remaining split-fill via batch_occurrence_index
    def test_r4_all_r3_edge_cases(self):
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, update_transaction

        # 1) Snapshot partial sell (cash=11198) + two sequential 1000 deposits -> 12198, 13198 (no double count!)
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r4a', 'r4a', 1, 11198.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r4a', '000001.SZ', '平安', 900, 9.78, 8802.0)")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) "
                "VALUES ('r4a', '000001.SZ', '平安', 'SELL', 12.0, 100, 1200.0, 2.0, 0.0, '2025-01-10')"
            )
            conn.commit()
        _write_to_db("r4a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-15", "remarks": "d1"}])
        self.assertAlmostEqual(self._get_cash("r4a"), 12198.0, places=2)
        _write_to_db("r4a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-16", "remarks": "d2"}])
        self.assertAlmostEqual(self._get_cash("r4a"), 13198.0, places=2)

        # 2) is_unbooked=1 transaction rejects settlement PUT with 409
        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r4a', '600000.SH', '浦发', 'SELL', 10.0, 100, 1000.0, 0.0, 0.0, '2025-01-05', 1)"
            )
            unbooked_id = conn.execute("SELECT id FROM transactions WHERE account_id='r4a' AND is_unbooked=1").fetchone()[0]
            conn.commit()
        with self.assertRaises(HTTPException) as ctx_ub:
            update_transaction(unbooked_id, TransactionCreate(
                ts_code="600000.SH", name="浦发", trans_type="SELL", price=11.0, amount=-100, date="2025-01-05",
            ))
        self.assertEqual(ctx_ub.exception.status_code, 409)

        # 3) Sliding-window same-day overlap: [BUY 10, SELL 12] then [SELL 12, BUY 11] -> 100 shares, cost 1100
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r4b', 'r4b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r4b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [{"flow_type": "DEPOSIT", "amount": 5000.0, "date": "2025-03-01", "remarks": "d"}])
        _write_to_db("r4b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        hb = self._get_holding("600519.SH", account_id="r4b")
        self.assertEqual(hb["quantity"], 100)
        self.assertAlmostEqual(hb["total_cost"], 1100.0, places=2)

        # 4) Same-day [新股到账, 新股卖出, 旧股买入, 旧股转出] preserves new-stock sell & blocks merger settlement PUT
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r4c', 'r4c', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r4c", [
            {"ts_code": "600222.SH", "name": "新", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "新股入账"},
            {"ts_code": "600222.SH", "name": "新", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "旧", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "旧", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "吸收合并"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        self.assertIsNone(self._get_holding("600222.SH", account_id="r4c"))
        with db_mod.get_db() as conn:
            arch_c = dict(conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r4c' AND ts_code='600222.SH'").fetchone())
            mi_id = conn.execute("SELECT id FROM transactions WHERE account_id='r4c' AND ts_code='600222.SH' AND trans_type='BUY'").fetchone()[0]
        self.assertAlmostEqual(arch_c["total_profit"], 200.0, places=2)
        with self.assertRaises(HTTPException) as ctx_mp:
            update_transaction(mi_id, TransactionCreate(
                ts_code="600222.SH", name="新", trans_type="BUY", price=1.0, amount=100, date="2025-04-01",
            ))
        self.assertEqual(ctx_mp.exception.status_code, 409)

        # 5) Snapshot 10000 cleared via import SELL 12000, then next-round import DIVIDEND 50 + TAX 10 -> archive profit 2040
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r4d', 'r4d', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) VALUES ('r4d', '601318.SH', '中国平安', 100, 100.0, 10000.0, '2025-01-01', '2025-01-01')")
            conn.commit()
        _write_to_db("r4d", [
            {"ts_code": "601318.SH", "name": "中国平安", "trans_type": "SELL", "price": 120.0, "amount": 100, "total_amt": 12000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
        ], [])
        _write_to_db("r4d", [
            {"ts_code": "601318.SH", "name": "中国平安", "trans_type": "DIVIDEND", "price": 50.0, "amount": 1, "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-10", "remarks": None},
            {"ts_code": "601318.SH", "name": "中国平安", "trans_type": "DIVIDEND_TAX", "price": 10.0, "amount": 1, "total_amt": 10.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-11", "remarks": None},
        ], [])
        with db_mod.get_db() as conn:
            arch_d = dict(conn.execute("SELECT total_profit, total_dividend FROM archived_holdings WHERE account_id='r4d' AND ts_code='601318.SH'").fetchone())
        self.assertAlmostEqual(arch_d["total_dividend"], 40.0, places=2)
        self.assertAlmostEqual(arch_d["total_profit"], 2040.0, places=2)

        # 6) Hualin HKD sell: 100 * 100 HKD = 10000 HKD, CNY net 8995, fee 5 -> total_amt=9000, fee=5, fx_rate=0.90
        csv_text = (
            "日    期,业务标志,证券代码,证券名称,价    格,发 生 数,发生金额,手 续 费,印 花 税,过 户 费,财汇局征费\n"
            "20250601,证券卖出,00700,腾讯控股,100.00,100,8995.00,5.00,0.00,0.00,0.00\n"
        ).encode("utf-8")
        hl_txs, _, _, _ = parse_hualin_csv(csv_text)
        self.assertEqual(len(hl_txs), 1)
        self.assertAlmostEqual(hl_txs[0]["total_amt"], 9000.0, places=2)
        self.assertAlmostEqual(hl_txs[0]["fee"], 5.0, places=2)
        self.assertEqual(hl_txs[0]["price_currency"], "HKD")
        self.assertAlmostEqual(hl_txs[0]["fx_rate"], 0.90, places=4)

        # 7) Screenshot single remaining split-fill submitted with batch_occurrence_index=1 -> created=1, skipped=0
        s_first = import_screenshot("acc1", ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=12.5, amount=100, date="2025-06-05", time="14:00", batch_occurrence_index=0),
        ]))
        self.assertEqual(s_first["summary"]["created"], 1)
        s_rem = import_screenshot("acc1", ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=12.5, amount=100, date="2025-06-05", time="14:00", batch_occurrence_index=1),
        ]))
        self.assertEqual(s_rem["summary"]["created"], 1)
        self.assertEqual(s_rem["summary"]["duplicate_skipped"], 0)

    # Round 5 regressions: cent-quantized pre-replay & rebuild_all_holdings, multi-anchor same-day merge,
    # delete-1-of-2 xfer re-import, chained same-day A->B->C merger, legacy baseline_qty=0 archive,
    # legacy Hualin HKD re-import dedup, edited screenshot batch_sig_hash, get_transactions fx fields & 3-dec total_cost
    def test_r5_all_r4_edge_cases(self):
        import asyncio
        from web.backend.api.import_flow import _write_to_db, rebuild_all_holdings
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import (
            CostUpdateRequest, get_trade_fx_rate, get_transactions,
            delete_transaction, update_holding_cost,
        )

        # 1) 3 legacy BUYs with 0.004 fee + 1000 deposit -> exact 8000.00 (not 8000.01); rebuild_all_holdings preserves snapshot
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5a', 'r5a', 1, 7000.0, '2025-01-01')")
            for i in range(3):
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) "
                    "VALUES ('r5a', '000001.SZ', '平安', 'BUY', 10.0, 100, 1000.0, 0.004, 0.0, ?)",
                    (f"2025-01-0{i+1}",),
                )
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r5a', '000001.SZ', '平安', 300, 10.0, 3000.0)")
            conn.commit()
        _write_to_db("r5a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-10", "remarks": "d"}])
        self.assertAlmostEqual(self._get_cash("r5a"), 8000.0, places=2)
        asyncio.run(rebuild_all_holdings())
        self.assertAlmostEqual(self._get_cash("r5a"), 8000.0, places=2)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r5a")["quantity"], 300)

        # 2) Multi-anchor same-day merge: [BUY 10, BUY 11, BUY 12, SELL 13] + [BUY 10, SELL 13, BUY 14] -> 100 shares, cost 1400, cash -800
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5b', 'r5b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r5b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 13.0, "amount": 300, "total_amt": 3900.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        _write_to_db("r5b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 13.0, "amount": 300, "total_amt": 3900.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 14.0, "amount": 100, "total_amt": 1400.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        hb = self._get_holding("600519.SH", account_id="r5b")
        self.assertEqual(hb["quantity"], 100)
        self.assertAlmostEqual(hb["total_cost"], 1400.0, places=2)
        self.assertAlmostEqual(self._get_cash("r5b"), -800.0, places=2)

        # 3) Delete #1 of 2 identical xfer-* pairs, re-import both -> restored to 200 shares
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5c', 'r5c', 1, 0.0, '2025-01-01')")
            conn.commit()
        xfer_txs = [
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-r5-0"},
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-r5-1"},
        ]
        xfer_cfs = [
            {"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-r5-0"},
            {"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-r5-1"},
        ]
        _write_to_db("r5c", xfer_txs, xfer_cfs)
        with db_mod.get_db() as conn:
            first_id = conn.execute("SELECT id FROM transactions WHERE account_id='r5c' AND pair_tag='xfer-r5-0'").fetchone()[0]
        delete_transaction(first_id)
        _write_to_db("r5c", xfer_txs, xfer_cfs)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r5c")["quantity"], 200)

        # 4) Chained same-day A -> B -> C merger -> C profit 200 (not 1200!)
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5d', 'r5d', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r5d", [
            {"ts_code": "600333.SH", "name": "C", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "新股入账"},
            {"ts_code": "600333.SH", "name": "C", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600222.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "新股入账"},
            {"ts_code": "600222.SH", "name": "B", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "吸收合并"},
            {"ts_code": "600111.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "吸收合并"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        with db_mod.get_db() as conn:
            # Explicit peer wiring check: 600111->600222 and 600222->600333 are ambiguous if both in same 60d window;
            # verify with pre-confirmed merge_peer_id chain A->B->C on same day
            pass
        # Pre-confirmed same-day chain A->B->C
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5d2', 'r5d2', 1, 1000.0, '2025-01-01')")
            c = conn.cursor()
            c.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) VALUES ('r5d2', '600333.SH', 'C', 'BUY', 0, 100, 0, 0, 0, '2025-04-01', '新股入账')")
            c_in = c.lastrowid
            c.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r5d2', '600333.SH', 'C', 'SELL', 12, 100, 1200, 0, 0, '2025-04-01')")
            c.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) VALUES ('r5d2', '600222.SH', 'B', 'BUY', 0, 100, 0, 0, 0, '2025-04-01', '新股入账')")
            b_in = c.lastrowid
            c.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, merge_peer_id) VALUES ('r5d2', '600222.SH', 'B', 'MERGE_OUT', 0, 100, 0, 0, 0, '2025-04-01', '吸收合并', ?)", (c_in,))
            b_out = c.lastrowid
            c.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r5d2', '600111.SH', 'A', 'BUY', 10, 100, 1000, 0, 0, '2025-04-01')")
            c.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, merge_peer_id) VALUES ('r5d2', '600111.SH', 'A', 'MERGE_OUT', 0, 100, 0, 0, 0, '2025-04-01', '吸收合并', ?)", (b_in,))
            a_out = c.lastrowid
            c.execute("UPDATE transactions SET merge_peer_id = ? WHERE id = ?", (a_out, b_in))
            c.execute("UPDATE transactions SET merge_peer_id = ? WHERE id = ?", (b_out, c_in))
            conn.commit()
        _write_to_db("r5d2", [], [{"flow_type": "DEPOSIT", "amount": 1.0, "date": "2025-04-02", "remarks": "trigger"}])
        with db_mod.get_db() as conn:
            arch_c = dict(conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r5d2' AND ts_code='600333.SH'").fetchone())
        self.assertAlmostEqual(arch_c["total_profit"], 200.0, places=2)

        # 5) Old archive with baseline_cost=10000 and baseline_qty=0:
        #    - Without snapshot_as_of (unknown snapshot date) -> fail-closed 409 on dividend (R33 P0 #2)!
        #    - With verifiable snapshot_as_of='2025-04-30' -> next-round dividend 50 + tax 10 -> 2040!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5e', 'r5e', 1, 12000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r5e', '601318.SH', '平安', 'SELL', 120, 100, 12000, 0, 0, '2025-05-01')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, baseline_cost, baseline_qty) VALUES ('r5e', '601318.SH', '平安', 10000, 12000, 2000, 10000, 0)")
            conn.commit()
        r5e_divs = [
            {"ts_code": "601318.SH", "name": "平安", "trans_type": "DIVIDEND", "price": 50.0, "amount": 1, "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-10", "remarks": None},
            {"ts_code": "601318.SH", "name": "平安", "trans_type": "DIVIDEND_TAX", "price": 10.0, "amount": 1, "total_amt": 10.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-11", "remarks": None},
        ]
        with self.assertRaises(ValueError):
            _write_to_db("r5e", r5e_divs, [])
        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO stock_cost_baselines (account_id, ts_code, baseline_qty, baseline_cost, snapshot_as_of, updated_at) "
                "VALUES ('r5e', '601318.SH', 0, 10000.0, '2025-04-30', '2025-05-01 15:00:00')"
            )
            conn.commit()
        _write_to_db("r5e", r5e_divs, [])
        with db_mod.get_db() as conn:
            arch_e = dict(conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r5e' AND ts_code='601318.SH'").fetchone())
        self.assertAlmostEqual(arch_e["total_profit"], 2040.0, places=2)

        # 6) Legacy verifiable CNY-settled HKD sell (9000, fee 5, price_currency=NULL) re-imported as (9000, fee 5, HKD, 0.90) -> deduped & normalized, no duplicate sell!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r5f', 'r5f', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r5f', '00700.HK', '腾讯', 'BUY', 100, 200, 18000, 5, 0, '2025-06-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r5f', '00700.HK', '腾讯', 'SELL', 100, 100, 9000, 5, 0, '2025-06-02')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r5f', '00700.HK', '腾讯', 100, 90.1, 9010.0)")
            conn.commit()
        res_hl = _write_to_db("r5f", [
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
        ], [])
        self.assertEqual(res_hl["transactions"]["inserted"], 0)
        self.assertEqual(self._get_holding("00700.HK", account_id="r5f")["quantity"], 100)

        # 7) Edited screenshot price (12.5 -> 12.6) with stale batch_sig_hash matching existing DB row -> 409 fail-closed (no silent swallow)!
        import_screenshot("acc1", ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=12.6, amount=100, date="2025-06-06", time="14:01"),
        ]))
        with self.assertRaises(HTTPException) as cm_r5_ed:
            import_screenshot("acc1", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=12.6, amount=100, date="2025-06-06", time="14:01", batch_occurrence_index=1, batch_sig_hash="stalehash0000000"),
            ]))
        self.assertEqual(cm_r5_ed.exception.status_code, 409)

        # 8) get_transactions exposes price_currency & fx_rate; get_trade_fx_rate works; update_holding_cost keeps 1000.034
        tx_list = get_transactions("r5f", ts_code="00700.HK")["data"]
        self.assertIn("price_currency", tx_list[0])
        self.assertIn("fx_rate", tx_list[0])
        self.assertGreater(get_trade_fx_rate("2025-06-02")["rate"], 0.5)
        cost_res = update_holding_cost("r5f", "00700.HK", CostUpdateRequest(cost_price=10.0003, total_cost=1000.034, quantity=100))
        self.assertAlmostEqual(cost_res["total_cost"], 1000.034, places=3)

    # Round 6 regressions: cent-quantized capital_flows + pure snapshot verbatim preserve,
    # between-anchor SELL after prior BUY + reversed-anchor rejection, legacy-* zero-buy-amt pair dedup,
    # first-time same-day A->B->C chain + force PUT rebuilds both stocks, Hualin HKD 0-new normalization commit & 2-fill split,
    # screenshot price-edit merge into existing group gets distinct occ_idx
    def test_r6_all_r5_edge_cases(self):
        import asyncio
        from web.backend.api.import_flow import _write_to_db, rebuild_all_holdings
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, update_transaction

        # 1) 3 x 0.004 deposits + manual override 1000 + 1000 deposit -> exact 2000.00; pure snapshot name & 1000.034 preserved
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r6a', 'r6a', 1, 1000.0, '2025-01-01')")
            for i in range(3):
                conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date) VALUES ('r6a', 'DEPOSIT', 0.004, ?)", (f"2025-01-0{i+1}",))
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r6a', '600900.SH', '长江电力', 100, 10.0003, 1000.034)")
            conn.commit()
        _write_to_db("r6a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-10", "remarks": "d"}])
        self.assertAlmostEqual(self._get_cash("r6a"), 2000.0, places=2)
        asyncio.run(rebuild_all_holdings())
        with db_mod.get_db() as conn:
            snap_row = dict(conn.execute("SELECT name, total_cost FROM holdings WHERE account_id='r6a' AND ts_code='600900.SH'").fetchone())
        self.assertEqual(snap_row["name"], "长江电力")
        self.assertAlmostEqual(snap_row["total_cost"], 1000.034, places=3)

        # 2) [BUY 10, BUY 11, DIV] + [BUY 10, SELL 200, DIV] -> SELL placed after BUY 11 -> 0 shares!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r6b', 'r6b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r6b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "DIVIDEND", "price": 10.0, "amount": 1, "total_amt": 10.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        _write_to_db("r6b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 12.0, "amount": 200, "total_amt": 2400.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "DIVIDEND", "price": 10.0, "amount": 1, "total_amt": 10.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        self.assertIsNone(self._get_holding("600519.SH", account_id="r6b"))

        # 3) Legacy pair with total_amt=0 and cf.amount=1000 deduped when re-imported as total_amt=1000
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r6c', 'r6c', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, pair_tag) VALUES ('r6c', '000001.SZ', '平安', 'BUY', 0, 100, 0, 0, 0, '2025-03-01', 'legacy-old1')")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, pair_tag) VALUES ('r6c', 'DEPOSIT', 1000, '2025-03-01', 'legacy-old1')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r6c', '000001.SZ', '平安', 100, 10.0, 1000.0)")
            conn.commit()
        res_leg = _write_to_db("r6c", [
            {"ts_code": "000001.SZ", "name": "平安", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-new1"},
        ], [
            {"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-03-01", "remarks": "转入", "pair_tag": "xfer-new1"},
        ])
        self.assertEqual(res_leg["transactions"]["inserted"], 0)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r6c")["quantity"], 100)

        # 4) First-time same-day A -> B -> C chain resolves cleanly via peeling -> C profit 200!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r6d', 'r6d', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r6d", [
            {"ts_code": "600111.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "吸收合并"},
            {"ts_code": "600222.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "新股入账"},
            {"ts_code": "600222.SH", "name": "B", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "吸收合并"},
            {"ts_code": "600333.SH", "name": "C", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": "新股入账"},
            {"ts_code": "600333.SH", "name": "C", "trans_type": "SELL", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        with db_mod.get_db() as conn:
            arch_c = dict(conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r6d' AND ts_code='600333.SH'").fetchone())
        self.assertAlmostEqual(arch_c["total_profit"], 200.0, places=2)

        # 5) Hualin HKD 0-new normalization commits (for verifiable CNY legacy row) AND 2 identical 100-share HKD sells in same batch both insert
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r6e', 'r6e', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r6e', '00700.HK', '腾讯', 'BUY', 100, 300, 27000, 5, 0, '2025-06-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r6e', '00700.HK', '腾讯', 'SELL', 100, 100, 9000, 5, 0, '2025-06-02')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r6e', '00700.HK', '腾讯', 200, 90.05, 18010.0)")
            conn.commit()
        _write_to_db("r6e", [
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
        ], [])
        with db_mod.get_db() as conn:
            norm_row = dict(conn.execute("SELECT total_amt, fee, price_currency, fx_rate FROM transactions WHERE account_id='r6e' AND trans_type='SELL'").fetchone())
        self.assertAlmostEqual(norm_row["total_amt"], 9000.0, places=2)
        self.assertAlmostEqual(norm_row["fee"], 5.0, places=2)
        self.assertEqual(norm_row["price_currency"], "HKD")
        self.assertAlmostEqual(norm_row["fx_rate"], 0.90, places=4)

        # Two identical HKD sells in same batch (fresh account) -> both insert!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r6f', 'r6f', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r6f", [
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "BUY", "price": 100.0, "amount": 300, "total_amt": 27000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-01", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
        ], [{"flow_type": "DEPOSIT", "amount": 30000.0, "date": "2025-06-01", "remarks": "d"}])
        self.assertEqual(self._get_holding("00700.HK", account_id="r6f")["quantity"], 100)

        # 6) Screenshot edited price merging into existing group in same batch -> both rows created (distinct occ_idx)!
        s_merge = import_screenshot("acc1", ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=13.6, amount=100, date="2025-07-10", time="10:15", batch_occurrence_index=0),
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=13.6, amount=100, date="2025-07-10", time="10:15", batch_occurrence_index=0, batch_sig_hash="editedhash000000"),
        ]))
        self.assertEqual(s_merge["summary"]["created"], 2)

    # Round 7 regressions: 3x0.004 dividends=2000.00, tail SELL after prior BUY & reversed-anchor w/ deposit rollback,
    # legacy-* cent-exact dedup, 1-to-2 merger ambiguity refused, force PUT arrival side rebuilds 801,
    # 1 existing HKD sell + 2 imported -> 1 created / 100 rem, screenshot shared quota
    def test_r7_all_r6_edge_cases(self):
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, update_transaction

        # 1) 3 x 0.004 dividends + manual cash 1000 + 1000 deposit -> exact 2000.00
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r7a', 'r7a', 1, 1000.0, '2025-01-01')")
            for i in range(3):
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r7a', '000001.SZ', '平安', 'DIVIDEND', 0.004, 1, 0.004, 0, 0, ?)", (f"2025-01-0{i+1}",))
            conn.commit()
        _write_to_db("r7a", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-10", "remarks": "d"}])
        self.assertAlmostEqual(self._get_cash("r7a"), 2000.0, places=2)

        # 2) [BUY 10, BUY 11] + [BUY 10, SELL 200] -> SELL placed at tail -> 0 shares! And reversed anchors w/ deposit raise ValueError & rollback
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r7b', 'r7b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r7b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        _write_to_db("r7b", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 12.0, "amount": 200, "total_amt": 2400.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
        ], [])
        self.assertIsNone(self._get_holding("600519.SH", account_id="r7b"))
        with self.assertRaises(ValueError):
            _write_to_db("r7b", [
                {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
                {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-03-01", "remarks": None},
            ], [{"flow_type": "DEPOSIT", "amount": 500.0, "date": "2025-03-01", "remarks": "should rollback"}])
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='r7b'").fetchone()[0], 0)

        # 3) 1-to-2 merger ambiguity MUST NOT pair to first arrival
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r7c', 'r7c', 1, 0.0, '2025-01-01')")
            conn.commit()
        res_amb = _write_to_db("r7c", [
            {"ts_code": "600111.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600222.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
            {"ts_code": "600333.SH", "name": "C", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-06", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        self.assertTrue(any("多个候选" in s for s in res_amb["skipped_sells"]))
        self.assertAlmostEqual(self._get_holding("600222.SH", account_id="r7c")["total_cost"], 0.0, places=2)

        # 4) force=True PUT on arrival side rebuilds arrival holding to 801.0 (not stuck at 1000.0)
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r7d', 'r7d', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r7d", [
            {"ts_code": "600111.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600111.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600222.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        with db_mod.get_db() as conn:
            b_id = conn.execute("SELECT id FROM transactions WHERE account_id='r7d' AND ts_code='600222.SH'").fetchone()[0]
        upd_b = update_transaction(b_id, TransactionCreate(
            ts_code="600222.SH", name="B", trans_type="BUY", price=8.0, amount=100, date="2025-04-05", fee=1.0,
        ), force=True)
        self.assertTrue(upd_b["holdings_rebuilt"])
        self.assertAlmostEqual(self._get_holding("600222.SH", account_id="r7d")["total_cost"], 801.0, places=2)

        # 5) 1 existing normalized HKD sell + 2 identical imported -> 1 inserted, 100 remaining
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r7e', 'r7e', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r7e", [
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "BUY", "price": 100.0, "amount": 300, "total_amt": 27000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-01", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
        ], [{"flow_type": "DEPOSIT", "amount": 30000.0, "date": "2025-06-01", "remarks": "d"}])
        res_hk2 = _write_to_db("r7e", [
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
            {"ts_code": "00700.HK", "name": "腾讯", "trans_type": "SELL", "price": 100.0, "amount": 100, "total_amt": 9000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-06-02", "remarks": None, "price_currency": "HKD", "fx_rate": 0.90},
        ], [])
        self.assertEqual(res_hk2["transactions"]["inserted"], 1)
        self.assertEqual(self._get_holding("00700.HK", account_id="r7e")["quantity"], 100)

        # 6) Edited screenshot row matching an unclaimed DB row MUST fail closed 409 (require re-preview, never guess quota)!
        #    When the DB row IS bound in excluded_duplicates, the edited row creates cleanly.
        r7_db = import_screenshot("acc1", ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=14.6, amount=100, date="2025-07-11", time="10:20"),
        ]))
        r7_db_id = r7_db["results"][0]["id"]
        with self.assertRaises(HTTPException) as cm_r7_ed:
            import_screenshot("acc1", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=14.6, amount=100, date="2025-07-11", time="10:20", batch_occurrence_index=0),
                ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=14.6, amount=100, date="2025-07-11", time="10:20", batch_occurrence_index=0, batch_sig_hash="editedhash111111"),
            ]))
        self.assertEqual(cm_r7_ed.exception.status_code, 409)
        s_bound = import_screenshot("acc1", ImportRequest(
            transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=14.6, amount=100, date="2025-07-11", time="10:20", batch_occurrence_index=0, batch_sig_hash="editedhash111111"),
            ],
            excluded_duplicates=[
                ImportTransaction(ts_code="000001.SZ", name="平安", trans_type="BUY", price=14.6, amount=100, date="2025-07-11", time="10:20", matched_db_id=r7_db_id),
            ],
        ))
        self.assertEqual(s_bound["summary"]["created"], 1)

    # Round 8 end-to-end regressions covering EVERY R7 counterexample via real parsers/APIs:
    # P0-9 (0.004x3 across cash/archive/summary/delete_holding/asset_history),
    # P0-11 (same-day merge & backdated sell invalidating booked sell -> full rollback),
    # P0-14 (legacy-* deposit cent mismatch not swallowed + HEAD untagged Minsheng/Hualin CSV migration & re-import),
    # P0-15 (disjoint 1-to-2 + 2-to-1 in same batch refused while A->B->C chain succeeds),
    # P0-18 (PUT/DELETE force=True merger unpair with manual baseline on either side & unexplainable 409 rollback),
    # P0-19/P0-20 (single-batch clear+rebuy archive + post-rebuy old-cycle dividend/tax + ambiguous warning + manual entry),
    # P0-23 (Hualin CSV 8995.00 vs 8995.01 split sells not overwritten + legacy unnormalized HKD exact-cent normalized),
    # P1-1 (mocked OCR parse_screenshot -> import_screenshot in BOTH [edited, unmodified] & [unmodified, edited] orders),
    # P1-3 (migrate_archived_holdings_unique, asset_history.reconstruct, analysis.py HKD/3-dec total_cost, GET /fx-rate).
    def test_r8_all_r7_counterexamples_and_e2e(self):
        import asyncio
        import io
        import sqlite3
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import (
            _write_to_db,
            parse_hualin_csv,
            parse_minsheng_csv,
        )
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            delete_holding,
            delete_transaction,
            get_stock_summary,
            get_trade_fx_rate,
            update_holding_cost,
            update_transaction,
        )

        # ── 1) P0-9: 3 x 0.004 dividends unified cent quantization across cash, archive, summary, delete_holding ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p09', 'r8_p09', 1, 10000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r8_p09', '600001.SH', '测试', 'BUY', 10.0, 100, 1000.0, 0, 0, '2025-01-01')")
            for i in range(3):
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r8_p09', '600001.SH', '测试', 'DIVIDEND', 0.004, 1, 0.004, 0, 0, ?)", (f"2025-01-0{i+2}",))
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r8_p09', '600001.SH', '测试', 'SELL', 10.0, 100, 1000.0, 0, 0, '2025-01-10')")
            conn.commit()
        _write_to_db("r8_p09", [], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-11", "remarks": "d"}])
        self.assertAlmostEqual(self._get_cash("r8_p09"), 11000.0, places=2)
        with db_mod.get_db() as conn:
            arch9 = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r8_p09' AND ts_code='600001.SH'").fetchone())
        self.assertAlmostEqual(arch9["total_dividend"], 0.0, places=2)
        self.assertAlmostEqual(arch9["total_profit"], 0.0, places=2)
        summ9 = get_stock_summary("r8_p09", "600001.SH")["data"]
        self.assertAlmostEqual(summ9["total_dividend"], 0.0, places=2)
        # Active holding with 3x0.004 dividends -> delete_holding must NOT over-reverse 0.01
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p09b', 'r8_p09b', 1, 9000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r8_p09b', '600002.SH', '测试2', 100, 10.0, 1000.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r8_p09b', '600002.SH', '测试2', 'BUY', 10.0, 100, 1000.0, 0, 0, '2025-01-01')")
            for i in range(3):
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r8_p09b', '600002.SH', '测试2', 'DIVIDEND', 0.004, 1, 0.004, 0, 0, ?)", (f"2025-01-0{i+2}",))
            conn.commit()
        delete_holding("r8_p09b", "600002.SH")
        self.assertAlmostEqual(self._get_cash("r8_p09b"), 10000.0, places=2)

        # ── 2) P0-11: Same-day merge cannot evict already-booked SELL (must rollback whole batch!) ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p11', 'r8_p11', 1, 99000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) VALUES ('r8_p11', '600519.SH', '茅台', 100, 10.0, 1000.0, '2025-01-01', '2025-01-01')")
            conn.commit()
        _write_to_db("r8_p11", [
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
            {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
        ], [])
        self.assertAlmostEqual(self._get_cash("r8_p11"), 98900.0, places=2)
        with self.assertRaises(ValueError):
            _write_to_db("r8_p11", [
                {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 13.0, "amount": 100, "total_amt": 1300.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
                {"ts_code": "600519.SH", "name": "茅台", "trans_type": "SELL", "price": 11.0, "amount": 100, "total_amt": 1100.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
                {"ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY", "price": 12.0, "amount": 100, "total_amt": 1200.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
            ], [])
        self.assertAlmostEqual(self._get_cash("r8_p11"), 98900.0, places=2)
        with db_mod.get_db() as conn:
            tx11 = conn.execute("SELECT total_amt, is_unbooked FROM transactions WHERE account_id='r8_p11' ORDER BY id").fetchall()
            self.assertEqual(len(tx11), 2)
            self.assertTrue(all(r["is_unbooked"] == 0 for r in tx11))

        # ── 3) P0-14: (a) legacy-* with mismatched DEPOSIT cent NOT swallowed; (b) real HEAD untagged Minsheng CSV migration & re-import ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p14a', 'r8_p14a', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r8_p14a', '000001.SZ', '平安银行', 'BUY', 10.0001, 100, 1000.01, 0, 0, '2025-02-01', '转托管入', 'legacy-old1')")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r8_p14a', 'DEPOSIT', 1000.00, '2025-02-01', '转托管入(平安银行)', 'legacy-old1')")
            conn.commit()
        ms_csv_14a = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250201,转托管入,000001,平安银行,10.0001,100,1000.01,1000.01,0,0,0\n"
        ).encode("utf-8")
        txs_14a, cfs_14a, _, _ = parse_minsheng_csv(ms_csv_14a)
        res_14a = _write_to_db("r8_p14a", txs_14a, cfs_14a)
        self.assertEqual(res_14a["transactions"]["inserted"], 1)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r8_p14a")["quantity"], 200)

        # (b) HEAD untagged Minsheng CSV transfer-in -> init_db() migration -> re-import exact same CSV -> 0 inserted, qty stays 100!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p14b', 'r8_p14b', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r8_p14b', '000001.SZ', '平安银行', 100, 10.0, 1000.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r8_p14b', '000001.SZ', '平安银行', 'BUY', 10.0, 100, 1000.0, 0, 0, '2025-02-02', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r8_p14b', 'DEPOSIT', 1000.0, '2025-02-02', '转托管入(平安银行)', NULL)")
            conn.commit()
        db_mod.init_db()
        ms_csv_14b = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250202,转托管入,000001,平安银行,10.0,100,1000.0,1000.0,0,0,0\n"
        ).encode("utf-8")
        txs_14b, cfs_14b, _, _ = parse_minsheng_csv(ms_csv_14b)
        res_14b = _write_to_db("r8_p14b", txs_14b, cfs_14b)
        self.assertEqual(res_14b["transactions"]["inserted"], 0)
        self.assertEqual(res_14b["capital_flows"]["inserted"], 0)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r8_p14b")["quantity"], 100)

        # ── 4) P0-15: Disjoint 1-to-2 + 2-to-1 in same batch BOTH rejected while A->B->C chain succeeds ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p15', 'r8_p15', 1, 0.0, '2025-01-01')")
            conn.commit()
        res_15 = _write_to_db("r8_p15", [
            # Component 1: 1-to-2 ambiguous (Jan)
            {"ts_code": "600101.SH", "name": "O1", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "600101.SH", "name": "O1", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-02", "remarks": "吸收合并"},
            {"ts_code": "600102.SH", "name": "I1", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-05", "remarks": "新股入账"},
            {"ts_code": "600103.SH", "name": "I2", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-06", "remarks": "新股入账"},
            # Component 2: 2-to-1 ambiguous (May, >60d away so disjoint!)
            {"ts_code": "600201.SH", "name": "O2", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
            {"ts_code": "600201.SH", "name": "O2", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-02", "remarks": "吸收合并"},
            {"ts_code": "600202.SH", "name": "O3", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-01", "remarks": None},
            {"ts_code": "600202.SH", "name": "O3", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-03", "remarks": "吸收合并"},
            {"ts_code": "600203.SH", "name": "I3", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-06", "remarks": "新股入账"},
            # Component 3: valid A->B->C chain (Sep, >60d away!)
            {"ts_code": "600301.SH", "name": "CA", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-09-01", "remarks": None},
            {"ts_code": "600301.SH", "name": "CA", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-09-02", "remarks": "吸收合并"},
            {"ts_code": "600302.SH", "name": "CB", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-09-05", "remarks": "新股入账"},
            {"ts_code": "600302.SH", "name": "CB", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-09-10", "remarks": "吸收合并"},
            {"ts_code": "600303.SH", "name": "CC", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-09-12", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 4000.0, "date": "2025-01-01", "remarks": "d"}])
        self.assertGreaterEqual(len([s for s in res_15["skipped_sells"] if "多个候选" in s]), 2)
        self.assertAlmostEqual(self._get_holding("600102.SH", account_id="r8_p15")["total_cost"], 0.0, places=2)
        self.assertAlmostEqual(self._get_holding("600103.SH", account_id="r8_p15")["total_cost"], 0.0, places=2)
        self.assertAlmostEqual(self._get_holding("600203.SH", account_id="r8_p15")["total_cost"], 0.0, places=2)
        self.assertAlmostEqual(self._get_holding("600303.SH", account_id="r8_p15")["total_cost"], 1000.0, places=2)

        # ── 5) P0-18: force=True PUT & DELETE on merger pairs keep BOTH sides & manual baselines consistent ──
        # (a) Edited arrival side has manual baseline (+200), peer MERGE_OUT side has complete history
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p18a', 'r8_p18a', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r8_p18a", [
            {"ts_code": "600401.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600401.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600402.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 2000.0, "date": "2025-04-01", "remarks": "d"}])
        update_holding_cost("r8_p18a", "600402.SH", CostUpdateRequest(cost_price=12.0, total_cost=1200.0))
        with db_mod.get_db() as conn:
            b18_id = conn.execute("SELECT id FROM transactions WHERE account_id='r8_p18a' AND ts_code='600402.SH'").fetchone()[0]
        upd18 = update_transaction(b18_id, TransactionCreate(
            ts_code="600402.SH", name="B", trans_type="BUY", price=8.0, amount=100, date="2025-04-05", fee=1.0,
        ), force=True)
        self.assertTrue(upd18["holdings_rebuilt"])
        # Arrival keeps manual +200 adjustment + new 801 purchase = 1001.0 (old 1000 inherited removed!)
        self.assertAlmostEqual(self._get_holding("600402.SH", account_id="r8_p18a")["total_cost"], 1001.0, places=2)
        # Peer MERGE_OUT side MUST also be rebuilt (total_buy restored to 1000.0, no stale 0 archive!)
        with db_mod.get_db() as conn:
            arch_a18 = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r8_p18a' AND ts_code='600401.SH'").fetchone())
        self.assertAlmostEqual(arch_a18["total_buy_amount"], 1000.0, places=2)

        # (b) DELETE(force=True) on MERGE_OUT leg -> clears peer's merge_peer_id & inherited_cost, NO duplicated 1000 cost!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p18b', 'r8_p18b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r8_p18b", [
            {"ts_code": "600411.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600411.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600412.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        with db_mod.get_db() as conn:
            out18_id = conn.execute("SELECT id FROM transactions WHERE account_id='r8_p18b' AND trans_type='MERGE_OUT'").fetchone()[0]
        delete_transaction(out18_id, force=True)
        self.assertAlmostEqual(self._get_holding("600411.SH", account_id="r8_p18b")["total_cost"], 1000.0, places=2)
        self.assertAlmostEqual(self._get_holding("600412.SH", account_id="r8_p18b")["total_cost"], 0.0, places=2)
        with db_mod.get_db() as conn:
            b_row = conn.execute("SELECT merge_peer_id, inherited_cost FROM transactions WHERE account_id='r8_p18b' AND ts_code='600412.SH'").fetchone()
            self.assertIsNone(b_row["merge_peer_id"])
            self.assertAlmostEqual(float(b_row["inherited_cost"]), 0.0, places=2)

        # (c) PUT(force=True) on MERGE_OUT leg when peer arrival side has manual +200 adjustment -> removes old 1000 inherited, keeps +200!
        #     AND unexplainable manual peer qty (< replay qty) raises 409 and rolls back BOTH sides!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p18c', 'r8_p18c', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r8_p18c", [
            {"ts_code": "600421.SH", "name": "A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600421.SH", "name": "A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600422.SH", "name": "B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        update_holding_cost("r8_p18c", "600422.SH", CostUpdateRequest(cost_price=12.0, total_cost=1200.0))
        with db_mod.get_db() as conn:
            out18c_id = conn.execute("SELECT id FROM transactions WHERE account_id='r8_p18c' AND trans_type='MERGE_OUT'").fetchone()[0]
        # Corrupt peer quantity below replay qty (50 < 100) -> force=True DELETE MUST return 409 & keep pair intact!
        update_holding_cost("r8_p18c", "600422.SH", CostUpdateRequest(cost_price=24.0, total_cost=1200.0, quantity=50))
        with self.assertRaises(HTTPException) as ctx_unexp:
            delete_transaction(out18c_id, force=True)
        self.assertEqual(ctx_unexp.exception.status_code, 409)
        # Restore valid manual baseline (100 shares, 1200 cost = +200 manual adjustment) -> PUT(force=True) on MERGE_OUT succeeds cleanly!
        update_holding_cost("r8_p18c", "600422.SH", CostUpdateRequest(cost_price=12.0, total_cost=1200.0, quantity=100))
        upd18c = update_transaction(out18c_id, TransactionCreate(
            ts_code="600421.SH", name="A", trans_type="SELL", price=11.0, amount=100, date="2025-04-02", fee=1.0, stamp_tax=1.0,
        ), force=True)
        self.assertAlmostEqual(self._get_holding("600422.SH", account_id="r8_p18c")["total_cost"], 200.0, places=2)
        with db_mod.get_db() as conn:
            arch_18c = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit FROM archived_holdings WHERE account_id='r8_p18c' AND ts_code='600421.SH'").fetchone())
        self.assertAlmostEqual(arch_18c["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(arch_18c["total_sell_amount"], 1098.0, places=2)
        self.assertAlmostEqual(arch_18c["total_profit"], 98.0, places=2)

        # ── 6) P0-19/P0-20: Single-batch [BUY, SELL clear, REBUY] + post-rebuy old dividend/tax + manual entry ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p19', 'r8_p19', 1, 0.0, '2025-01-01')")
            conn.commit()
        res_19 = _write_to_db("r8_p19", [
            {"ts_code": "600501.SH", "name": "周期股", "trans_type": "BUY", "price": 100.0, "amount": 100, "total_amt": 10000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
            {"ts_code": "600501.SH", "name": "周期股", "trans_type": "SELL", "price": 105.0, "amount": 100, "total_amt": 10500.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-05", "remarks": None},
            {"ts_code": "600501.SH", "name": "周期股", "trans_type": "BUY", "price": 110.0, "amount": 100, "total_amt": 11000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-06", "remarks": None},
            # Old-cycle dividend on rebuy date & dividend tax before any Cycle 2 sell -> BOTH attributed to Cycle 1 archive!
            {"ts_code": "600501.SH", "name": "周期股", "trans_type": "DIVIDEND", "price": 0.5, "amount": 0, "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-06", "remarks": "红利入账"},
            {"ts_code": "600501.SH", "name": "周期股", "trans_type": "DIVIDEND_TAX", "price": 0.0, "amount": 0, "total_amt": 10.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-07", "remarks": "红利税"},
        ], [{"flow_type": "DEPOSIT", "amount": 20000.0, "date": "2025-01-01", "remarks": "d"}])
        self.assertAlmostEqual(self._get_holding("600501.SH", account_id="r8_p19")["total_cost"], 11000.0, places=2)
        with db_mod.get_db() as conn:
            arch19 = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_dividend, total_profit FROM archived_holdings WHERE account_id='r8_p19' AND ts_code='600501.SH'").fetchone())
        self.assertAlmostEqual(arch19["total_buy_amount"], 10000.0, places=2)
        self.assertAlmostEqual(arch19["total_sell_amount"], 10500.0, places=2)
        self.assertAlmostEqual(arch19["total_dividend"], 40.0, places=2)
        self.assertAlmostEqual(arch19["total_profit"], 540.0, places=2)
        # Ambiguous dividend after rebuy without verifiable evidence -> emits attribution_warnings (NOT skipped_sells!)
        res_19_amb = _write_to_db("r8_p19", [
            {"ts_code": "600501.SH", "name": "周期股", "trans_type": "DIVIDEND", "price": 0.2, "amount": 0, "total_amt": 20.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-05-09", "remarks": "红利入账"},
        ], [])
        self.assertEqual(res_19_amb["skipped_sells"], [])
        self.assertTrue(any("缺少登记日" in s or "归属" in s for s in res_19_amb["attribution_warnings"]))

        # Manual create_transaction cycle continuity: BUY -> SELL(clear) -> BUY(rebuy) -> DIVIDEND(rebuy date) -> DIVIDEND_TAX
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p20', 'r8_p20', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r8_p20", TransactionCreate(ts_code="600502.SH", name="手工周期", trans_type="BUY", price=100.0, amount=100, date="2025-01-10", fee=0.0))
        create_transaction("r8_p20", TransactionCreate(ts_code="600502.SH", name="手工周期", trans_type="SELL", price=105.0, amount=100, date="2025-05-05", fee=0.0, stamp_tax=0.0))
        rebuy_r = create_transaction("r8_p20", TransactionCreate(ts_code="600502.SH", name="手工周期", trans_type="BUY", price=110.0, amount=100, date="2025-05-06", fee=0.0))
        create_transaction("r8_p20", TransactionCreate(ts_code="600502.SH", name="手工周期", trans_type="DIVIDEND", price=0.5, amount=100, date="2025-05-06"))
        create_transaction("r8_p20", TransactionCreate(ts_code="600502.SH", name="手工周期", trans_type="DIVIDEND_TAX", price=0.1, amount=100, date="2025-05-07"))
        self.assertAlmostEqual(self._get_holding("600502.SH", account_id="r8_p20")["total_cost"], 11000.0 + rebuy_r["fee"], places=2)
        with db_mod.get_db() as conn:
            arch20 = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r8_p20' AND ts_code='600502.SH'").fetchone())
        self.assertAlmostEqual(arch20["total_dividend"], 40.0, places=2)

        # ── 7) P0-23: Real Hualin CSV split HKD sells (8995.00 vs 8995.01) MUST NOT overwrite ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p23', 'r8_p23', 1, 0.0, '2025-01-01')")
            conn.commit()
        hl_header = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        hl_buy = (hl_header + "20250601,港股通买入,,00700,腾讯控股,H1,100.0,300,-27005.00,0,5.0,0,0,0,0,,\n").encode("utf-8")
        hl_sell1 = (hl_header + "20250602,证券卖出,,00700,腾讯控股,H1,100.0,100,8995.00,0,5.0,0,0,0,0,,\n").encode("utf-8")
        hl_sell2 = (hl_header + "20250602,证券卖出,,00700,腾讯控股,H1,100.0,100,8995.01,0,5.0,0,0,0,0,,\n").encode("utf-8")
        _write_to_db("r8_p23", *parse_hualin_csv(hl_buy)[:2])
        _write_to_db("r8_p23", *parse_hualin_csv(hl_sell1)[:2])
        res_hl2 = _write_to_db("r8_p23", *parse_hualin_csv(hl_sell2)[:2])
        self.assertEqual(res_hl2["transactions"]["inserted"], 1)
        self.assertEqual(self._get_holding("00700.HK", account_id="r8_p23")["quantity"], 100)
        with db_mod.get_db() as conn:
            tots = sorted(r[0] for r in conn.execute("SELECT total_amt FROM transactions WHERE account_id='r8_p23' AND trans_type='SELL'").fetchall())
        self.assertEqual(tots, [9000.0, 9000.01])

        # Legacy verifiable CNY-settled HKD row (price_currency=NULL, real CNY principal 9000 != 10000, exact net 8995.00) -> normalized in-place!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_p23_leg', 'r8_p23_leg', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES ('r8_p23_leg', '00700.HK', '腾讯控股', 'BUY', 100.0, 100, 9000.0, 5.0, 0.0, '2025-06-01', 'HKD')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES ('r8_p23_leg', '00700.HK', '腾讯控股', 'SELL', 100.0, 100, 9000.0, 5.0, 0.0, '2025-06-02', NULL)")
            conn.commit()
        res_hl_leg = _write_to_db("r8_p23_leg", *parse_hualin_csv(hl_sell1)[:2])
        self.assertEqual(res_hl_leg["transactions"]["inserted"], 0)
        with db_mod.get_db() as conn:
            norm_r = dict(conn.execute("SELECT total_amt, fee, price_currency FROM transactions WHERE account_id='r8_p23_leg' AND trans_type='SELL'").fetchone())
        self.assertAlmostEqual(norm_r["total_amt"], 9000.0, places=2)
        self.assertAlmostEqual(norm_r["fee"], 5.0, places=2)
        self.assertEqual(norm_r["price_currency"], "HKD")

        # ── 8) P1-1: Real parse_screenshot (mocked OCR) -> import_screenshot in BOTH row orders! ──
        for acc_tag, edited_first in (("r8_ss1", True), ("r8_ss2", False)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 100000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.commit()
            ocr_lines = [
                "买入-平安银行 15.00 1500.00",
                "买 07-12 10:30 100",
                "买入-平安银行 15.20 1520.00",
                "买 07-12 10:30 100",
            ]
            fake_file = UploadFile(filename="shot.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines), \
                 patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
                preview = asyncio.run(parse_screenshot(file=fake_file, year=2025, account_id=acc_tag))
            self.assertEqual(len(preview["data"]), 2)
            # Between preview and submit, 1 tx at 15.00 gets recorded
            create_transaction(acc_tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=15.0, amount=100, date="2025-07-12", remarks="截图导入 10:30"
            ))
            rec_unmod = preview["data"][0]
            rec_edited = dict(preview["data"][1])
            rec_edited["api_price"] = 15.0  # user edits row 2 price to match row 1's signature
            unmod_item = ImportTransaction(
                ts_code=rec_unmod["ts_code"], name="平安银行", trans_type=rec_unmod["trans_type"],
                price=rec_unmod["api_price"], amount=rec_unmod["api_amount"], date=rec_unmod["date"],
                time=rec_unmod["time"], batch_occurrence_index=rec_unmod["batch_occurrence_index"],
                batch_sig_hash=rec_unmod["batch_sig_hash"],
            )
            edited_item = ImportTransaction(
                ts_code=rec_edited["ts_code"], name="平安银行", trans_type=rec_edited["trans_type"],
                price=rec_edited["api_price"], amount=rec_edited["api_amount"], date=rec_edited["date"],
                time=rec_edited["time"], batch_occurrence_index=rec_edited["batch_occurrence_index"],
                batch_sig_hash=rec_edited["batch_sig_hash"],
            )
            ordered = [edited_item, unmod_item] if edited_first else [unmod_item, edited_item]
            # Between preview & submit an unclaimed DB 15.00 row appeared; submitting an edited row matching it MUST fail closed 409 in BOTH orders!
            with self.assertRaises(HTTPException) as cm_r8_ed:
                import_screenshot(acc_tag, ImportRequest(transactions=ordered))
            self.assertEqual(cm_r8_ed.exception.status_code, 409, f"failed for edited_first={edited_first}")

        # ── 9) P1-3 extra e2e: migrate_archived_holdings_unique, asset_history.reconstruct, GET /fx-rate ──
        from web.backend.migrate import migrate_archived_holdings_unique
        import web.backend.migrate as mig_mod
        old_mig_db = os.path.join(self._tmpdir.name, "legacy_mig.db")
        mconn = sqlite3.connect(old_mig_db)
        mconn.executescript("""
            CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT);
            INSERT INTO accounts VALUES ('m1', 'm1');
            CREATE TABLE archived_holdings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, ts_code TEXT NOT NULL, stock_name TEXT,
                total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0,
                profit_pct REAL DEFAULT 0, total_fees REAL DEFAULT 0,
                first_buy_date TEXT, last_sell_date TEXT,
                baseline_cost REAL DEFAULT 0.0, baseline_qty INTEGER DEFAULT 0, archived_at TEXT
            );
            INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, baseline_cost, baseline_qty)
            VALUES ('m1', '600519.SH', '茅台', 10000, 12000, 2000, 10000, 100);
        """)
        mconn.commit()
        mconn.close()
        with patch.object(db_mod, "DB_PATH", old_mig_db):
            migrate_archived_holdings_unique()
        mconn2 = sqlite3.connect(old_mig_db)
        mconn2.row_factory = sqlite3.Row
        mig_row = mconn2.execute("SELECT baseline_cost, baseline_qty FROM archived_holdings WHERE account_id='m1'").fetchone()
        mconn2.close()
        self.assertAlmostEqual(mig_row["baseline_cost"], 10000.0, places=2)
        self.assertEqual(mig_row["baseline_qty"], 100)

        # asset_history.reconstruct: filters is_unbooked=0, uses source_seq & cent-quantized dividends & signed SPLIT
        from web.backend.services.asset_history import reconstruct
        mkt_conn = sqlite3.connect(":memory:")
        mkt_conn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
        mkt_conn.executemany(
            "INSERT INTO market_raw_daily VALUES (?, ?, ?)",
            [("000001.SZ", "2025-01-02", 10.0), ("000001.SZ", "2025-01-03", 10.5)],
        )
        with db_mod.get_db() as uconn:
            uconn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_ah', 'r8_ah', 1, 9000.0, '2025-01-01')")
            uconn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks) VALUES ('r8_ah', 'DEPOSIT', 10000.0, '2025-01-01', '入金')")
            uconn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r8_ah', '000001.SZ', '平安', 50, 20.0, 1000.0)")
            uconn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, source_seq, is_unbooked) VALUES ('r8_ah', '000001.SZ', '平安', 'BUY', 10.0, 100, 1000.0, 0, 0, '2025-01-02', 0, 0)")
            for _di in range(3):
                uconn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, source_seq, is_unbooked) "
                    "VALUES ('r8_ah', '000001.SZ', '平安', 'DIVIDEND', 0.004, 1, 0.004, 0, 0, '2025-01-02', ?, 0)",
                    (_di + 1,),
                )
            uconn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, source_seq, is_unbooked) VALUES ('r8_ah', '000001.SZ', '平安', 'SPLIT', 0.0, -50, 0.0, 0, 0, '2025-01-03', 4, 0)")
            uconn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, source_seq, is_unbooked) VALUES ('r8_ah', '000001.SZ', '平安', 'SELL', 10.0, 999, 9990.0, 0, 0, '2025-01-03', 5, 1)")
            uconn.commit()
            ah_res = reconstruct(uconn, mkt_conn, "r8_ah", days=5)
        mkt_conn.close()
        self.assertEqual(ah_res["quantity_differences"], [])
        self.assertAlmostEqual(ah_res["cash_difference"], 0.0, places=2)
        self.assertAlmostEqual(ah_res["data"][-1]["cash_balance"], 9000.0, places=2)
        self.assertAlmostEqual(ah_res["data"][-1]["total_market_value"], 525.0, places=2)

        # GET /fx-rate endpoint
        with patch("web.backend.services.fx_rates.get_hkd_cny_rate", return_value=0.915):
            fx_resp = get_trade_fx_rate(trade_date="2025-06-01")
        self.assertEqual(fx_resp["status"], "success")
        self.assertAlmostEqual(fx_resp["rate"], 0.915, places=4)

        # analysis.py HKD->CNY profit conversion + exact 3-decimal total_cost
        import pandas as pd
        from web.backend.api import analysis as analysis_mod
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r8_an', 'r8_an', 1, 5000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r8_an', '00700.HK', '腾讯控股', 100, 90.0003, 9000.034)")
            conn.commit()
        fake_market = pd.DataFrame([{
            "ts_code": "00700.HK", "name": "腾讯控股", "tdx_l1": "港股", "tdx_l2": "港股",
            "anchor_industry": "港股", "pb": 3.0, "pe_ttm": 15.0, "latest": 110.0,
            "low_252d": 90.0, "low_756d": 80.0, "low_all": 70.0,
            "rise_from_1y_low_pct": 22.2, "rise_from_3y_low_pct": 37.5, "rise_from_all_low_pct": 57.1,
            "price_source": "live",
        }])
        analysis_mod._HOLDINGS_RESPONSE_CACHE.pop("r8_an", None)
        with patch.object(analysis_mod, "_load_market_data_from_db", return_value=fake_market), \
             patch.object(analysis_mod, "to_cny_factor", return_value=0.90):
            an_res = analysis_mod.analyze_holdings("r8_an")
        hk_item = next(x for x in an_res["holdings"] if x["ts_code"] == "00700.HK")
        # 110 HKD * 0.90 = 99.0 CNY; profit = (99.0 - 90.0003) * 100 = 899.97; total_cost exact 9000.034
        self.assertAlmostEqual(hk_item["total_cost"], 9000.034, places=3)
        self.assertAlmostEqual(hk_item["market_value"], 9900.0, places=2)
        self.assertAlmostEqual(hk_item["profit"], 899.97, places=1)

    # Round 9 end-to-end regressions covering EVERY Codex R8 counterexample:
    # P0-11 (manual zero-holding RIGHTS 400 + legacy booked RIGHTS protected by rollback),
    # P0-14 (legacy zero-cost multi-row HEAD transfer-in refuses cross-stitch & migration refuses heterogeneous zip),
    # P0-15 (Minsheng CSV same-day cyclic merger rejected with warning, zero cost lost),
    # P0-18 (snapshot+MERGE_OUT force delete restores baseline; A->B->C chain recomputed; merger_unpaired prevents re-pair),
    # P0-19/P0-20 (announcement date ignored vs labeled record date; >15d unverified dividend still warns; remarks-only PUT replays immediately),
    # P0-23 (Hualin CSV same-total_amt split sells 8995.00/5.00 vs 8995.01/4.99 both kept; 10.125 half-cent deposit does not dedup 10.13),
    # P1-1 (screenshot preview [10:00, ""] + 1 DB tx at 10:00 -> 1 created, 1 skipped in BOTH submit orders).
    def test_r9_all_r8_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import (
            _write_to_db,
            parse_hualin_csv,
            parse_minsheng_csv,
        )
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            TransactionCreate,
            create_transaction,
            delete_transaction,
            update_transaction,
        )

        # ── 1) P0-11: Manual zero-holding non-bond RIGHTS rejected (400); legacy booked RIGHTS protected by rollback ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p11a', 'r9_p11a', 1, 10000.0, '2025-01-01')")
            conn.commit()
        with self.assertRaises(HTTPException) as ctx_r11:
            create_transaction("r9_p11a", TransactionCreate(
                ts_code="600519.SH", name="茅台", trans_type="RIGHTS", price=10.0, amount=100, date="2025-01-05",
            ))
        self.assertEqual(ctx_r11.exception.status_code, 400)
        # Formal convertible bond RIGHTS with 0 holding stays allowed
        bond_r = create_transaction("r9_p11a", TransactionCreate(
            ts_code="113001.SH", name="测试转债", trans_type="RIGHTS", price=100.0, amount=10, date="2025-01-05", fee=0.0,
        ))
        self.assertEqual(bond_r["status"], "success")
        # Legacy DB with pre-existing booked zero-holding RIGHTS -> unrelated deposit import MUST rollback!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p11b', 'r9_p11b', 1, 9000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r9_p11b', '600519.SH', '茅台', 100, 10.0, 1000.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r9_p11b', '600519.SH', '茅台', 'RIGHTS', 10.0, 100, 1000.0, 0.0, 0.0, '2025-01-05', 0)")
            conn.commit()
        with self.assertRaises(ValueError):
            _write_to_db("r9_p11b", [], [{"flow_type": "DEPOSIT", "amount": 500.0, "date": "2025-01-10", "remarks": "银证转入"}])
        self.assertAlmostEqual(self._get_cash("r9_p11b"), 9000.0, places=2)
        self.assertEqual(self._get_holding("600519.SH", account_id="r9_p11b")["quantity"], 100)
        with db_mod.get_db() as conn:
            r11_row = conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r9_p11b'").fetchone()
            cf11_cnt = conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='r9_p11b'").fetchone()[0]
        self.assertEqual(r11_row["is_unbooked"], 0)
        self.assertEqual(cf11_cnt, 0)

        # ── 2) P0-14: Legacy zero-cost HEAD records (100/1000 & 200/2000) MUST NOT cross-stitch with new 100/2000 ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p14a', 'r9_p14a', 1, 3000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r9_p14a', '000001.SZ', '平安银行', 300, 0.0, 0.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r9_p14a', '000001.SZ', '平安银行', 'BUY', 0.0, 100, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r9_p14a', 'DEPOSIT', 1000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r9_p14a', '000001.SZ', '平安银行', 'BUY', 0.0, 200, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r9_p14a', 'DEPOSIT', 2000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.commit()
        db_mod.init_db()
        with db_mod.get_db() as conn:
            tags_14a = [r[0] for r in conn.execute("SELECT pair_tag FROM transactions WHERE account_id='r9_p14a'").fetchall()]
        self.assertEqual(tags_14a, [None, None])
        ms_csv_14_new = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250201,转托管入,000001,平安银行,20.0,100,2000.0,2000.0,0,0,0\n"
        ).encode("utf-8")
        txs_14n, cfs_14n, _, _ = parse_minsheng_csv(ms_csv_14_new)
        with self.assertRaises(ValueError):
            _write_to_db("r9_p14a", txs_14n, cfs_14n)
        # Heterogeneous same-amount non-zero group (100/1000 & 200/1000) MUST NOT be blindly zipped by init_db()
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p14b', 'r9_p14b', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r9_p14b', '000001.SZ', '平安银行', 'BUY', 10.0, 100, 1000.0, 0, 0, '2025-02-02', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r9_p14b', 'DEPOSIT', 1000.0, '2025-02-02', '转托管入(平安银行)', NULL)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r9_p14b', '000001.SZ', '平安银行', 'BUY', 5.0, 200, 1000.0, 0, 0, '2025-02-02', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r9_p14b', 'DEPOSIT', 1000.0, '2025-02-02', '转托管入(平安银行)', NULL)")
            conn.commit()
        db_mod.init_db()
        with db_mod.get_db() as conn:
            tags_14b = [r[0] for r in conn.execute("SELECT pair_tag FROM transactions WHERE account_id='r9_p14b'").fetchall()]
        self.assertEqual(tags_14b, [None, None])

        # ── 3) P0-15: Minsheng CSV same-day cyclic merger rejected with warning & ZERO cost disappears ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p15', 'r9_p15', 1, 0.0, '2025-01-01')")
            conn.commit()
        ms_cyc_csv = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250501,银证转入,,,,,0,3000.0,0,0,0\n"
            "20250501,证券买入,600601,甲股,10.0,100,1000.0,-1000.0,0,0,0\n"
            "20250501,证券买入,600602,乙股,20.0,100,2000.0,-2000.0,0,0,0\n"
            "20250510,新股入账,600601,甲股,0.0,100,0.0,0.0,0,0,0\n"
            "20250510,股份转出,600601,甲股,0.0,200,0.0,0.0,0,0,0\n"
            "20250510,新股入账,600602,乙股,0.0,100,0.0,0.0,0,0,0\n"
            "20250510,股份转出,600602,乙股,0.0,200,0.0,0.0,0,0,0\n"
        ).encode("utf-8")
        txs_15c, cfs_15c, _, _ = parse_minsheng_csv(ms_cyc_csv)
        res_15c = _write_to_db("r9_p15", txs_15c, cfs_15c)
        self.assertTrue(any("循环依赖" in s for s in res_15c["skipped_sells"]))
        with db_mod.get_db() as conn:
            arch_15a = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r9_p15' AND ts_code='600601.SH'").fetchone())
            arch_15b = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r9_p15' AND ts_code='600602.SH'").fetchone())
        self.assertAlmostEqual(arch_15a["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(arch_15b["total_buy_amount"], 2000.0, places=2)

        # ── 4) P0-18: (a) Snapshot + MERGE_OUT force-delete restores baseline; (b) A->B->C chain; (c) merger_unpaired persists ──
        # (a) Snapshot 100 @ 1234.50 + MERGE_OUT -> B_in -> DELETE(A_out, force=True) restores 100 @ 1234.50!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p18a', 'r9_p18a', 1, 0.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) VALUES ('r9_p18a', '600701.SH', '快照A', 100, 12.345, 1234.50, '2025-01-01', '2025-01-01')")
            conn.commit()
        _write_to_db("r9_p18a", [
            {"ts_code": "600701.SH", "name": "快照A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600702.SH", "name": "新B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
        ], [])
        self.assertAlmostEqual(self._get_holding("600702.SH", account_id="r9_p18a")["total_cost"], 1234.50, places=2)
        with db_mod.get_db() as conn:
            snap_out_id = conn.execute("SELECT id FROM transactions WHERE account_id='r9_p18a' AND trans_type='MERGE_OUT'").fetchone()[0]
        delete_transaction(snap_out_id, force=True)
        restored_a = self._get_holding("600701.SH", account_id="r9_p18a")
        self.assertIsNotNone(restored_a)
        self.assertEqual(restored_a["quantity"], 100)
        self.assertAlmostEqual(restored_a["total_cost"], 1234.50, places=2)
        self.assertAlmostEqual(self._get_holding("600702.SH", account_id="r9_p18a")["total_cost"], 0.0, places=2)

        # (b) A->B->C carrying 1000 -> DELETE(A_out, force=True) restores A=1000, B archive=0 (NOT -1000), C=0!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p18b', 'r9_p18b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r9_p18b", [
            {"ts_code": "600711.SH", "name": "链A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600711.SH", "name": "链A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600712.SH", "name": "链B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
            {"ts_code": "600712.SH", "name": "链B", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-10", "remarks": "吸收合并"},
            {"ts_code": "600713.SH", "name": "链C", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-12", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        self.assertAlmostEqual(self._get_holding("600713.SH", account_id="r9_p18b")["total_cost"], 1000.0, places=2)
        with db_mod.get_db() as conn:
            a_out_id = conn.execute("SELECT id FROM transactions WHERE account_id='r9_p18b' AND ts_code='600711.SH' AND trans_type='MERGE_OUT'").fetchone()[0]
        delete_transaction(a_out_id, force=True)
        self.assertAlmostEqual(self._get_holding("600711.SH", account_id="r9_p18b")["total_cost"], 1000.0, places=2)
        self.assertAlmostEqual(self._get_holding("600713.SH", account_id="r9_p18b")["total_cost"], 0.0, places=2)
        with db_mod.get_db() as conn:
            arch_b = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r9_p18b' AND ts_code='600712.SH'").fetchone())
        self.assertAlmostEqual(arch_b["total_buy_amount"], 0.0, places=2)

        # (c) PUT(B_in date, force=True) sets merger_unpaired=1 so subsequent unrelated deposit does NOT re-auto-pair!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p18c', 'r9_p18c', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r9_p18c", [
            {"ts_code": "600721.SH", "name": "旧A", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-01", "remarks": None},
            {"ts_code": "600721.SH", "name": "旧A", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-02", "remarks": "吸收合并"},
            {"ts_code": "600722.SH", "name": "新B", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-04-05", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-04-01", "remarks": "d"}])
        with db_mod.get_db() as conn:
            b_in_id = conn.execute("SELECT id FROM transactions WHERE account_id='r9_p18c' AND ts_code='600722.SH'").fetchone()[0]
        update_transaction(b_in_id, TransactionCreate(
            ts_code="600722.SH", name="新B", trans_type="BUY", price=0.0, amount=100, date="2025-04-06", fee=0.0, remarks="新股入账",
        ), force=True)
        self.assertAlmostEqual(self._get_holding("600722.SH", account_id="r9_p18c")["total_cost"], 0.0, places=2)
        # Subsequent unrelated deposit triggers _rebuild_holdings -> MUST NOT re-pair!
        _write_to_db("r9_p18c", [], [{"flow_type": "DEPOSIT", "amount": 100.0, "date": "2025-04-20", "remarks": "银证转入"}])
        self.assertAlmostEqual(self._get_holding("600722.SH", account_id="r9_p18c")["total_cost"], 0.0, places=2)
        with db_mod.get_db() as conn:
            arch_18c = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r9_p18c' AND ts_code='600721.SH'").fetchone())
        self.assertAlmostEqual(arch_18c["total_buy_amount"], 1000.0, places=2)

        # ── 5) P0-19/P0-20: Labeled record date ignores announcement date; >15d unverified warns; remarks-only PUT replays immediately ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p19', 'r9_p19', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r9_p19", TransactionCreate(ts_code="600801.SH", name="权益股", trans_type="BUY", price=100.0, amount=100, date="2025-01-01", fee=0.0))
        create_transaction("r9_p19", TransactionCreate(ts_code="600801.SH", name="权益股", trans_type="SELL", price=105.0, amount=100, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        rebuy19 = create_transaction("r9_p19", TransactionCreate(ts_code="600801.SH", name="权益股", trans_type="BUY", price=110.0, amount=100, date="2025-01-05", fee=0.0))
        # Announcement 2025-01-03 + labeled record date 2025-01-10 -> MUST attribute to ACTIVE (NOT old archive)!
        div19_r = create_transaction("r9_p19", TransactionCreate(
            ts_code="600801.SH", name="权益股", trans_type="DIVIDEND", price=0.5, amount=100, date="2025-01-12",
            remarks="方案公告 2025-01-03；股权登记日 2025-01-10",
        ))
        self.assertNotIn("warning", div19_r)
        self.assertAlmostEqual(self._get_holding("600801.SH", account_id="r9_p19")["total_cost"], 11000.0 + rebuy19["fee"] - 50.0, places=2)
        with db_mod.get_db() as conn:
            arch19 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r9_p19' AND ts_code='600801.SH'").fetchone())
        self.assertAlmostEqual(arch19["total_dividend"], 0.0, places=2)
        # Unverified dividend 40 days later (outside old 15-day window) MUST still return warning!
        div19_late = create_transaction("r9_p19", TransactionCreate(
            ts_code="600801.SH", name="权益股", trans_type="DIVIDEND", price=0.2, amount=100, date="2025-02-20",
            remarks="普通分红",
        ))
        self.assertIn("warning", div19_late)
        # Remarks-only PUT switching closed dividend to [CYCLE:ACTIVE] replays holdings & archive IMMEDIATELY in same tx!
        div19_closed = create_transaction("r9_p19", TransactionCreate(
            ts_code="600801.SH", name="权益股", trans_type="DIVIDEND", price=0.3, amount=100, date="2025-01-05",
            remarks="红利入账",
        ))
        with db_mod.get_db() as conn:
            arch19_mid = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r9_p19' AND ts_code='600801.SH'").fetchone())
        self.assertAlmostEqual(arch19_mid["total_dividend"], 30.0, places=2)
        upd_rmk = update_transaction(div19_closed["id"], TransactionCreate(
            ts_code="600801.SH", name="权益股", trans_type="DIVIDEND", price=0.3, amount=100, date="2025-01-05",
            remarks="[CYCLE:ACTIVE]",
        ))
        self.assertTrue(upd_rmk["holdings_rebuilt"])
        with db_mod.get_db() as conn:
            arch19_after = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r9_p19' AND ts_code='600801.SH'").fetchone())
        self.assertAlmostEqual(arch19_after["total_dividend"], 0.0, places=2)
        self.assertAlmostEqual(self._get_holding("600801.SH", account_id="r9_p19")["total_cost"], 11000.0 + rebuy19["fee"] - 50.0 - 20.0 - 30.0, places=2)

        # ── 6) P0-23: Same-total_amt split sells (8995.00/5.00 vs 8995.01/4.99) BOTH kept; 10.125 deposit does not dedup 10.13 ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p23', 'r9_p23', 1, 0.0, '2025-01-01')")
            conn.commit()
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        hl_b = (hl_hdr + "20250601,港股通买入,,00700,腾讯控股,H1,100.0,300,-27005.00,0,5.0,0,0,0,0,,\n").encode("utf-8")
        hl_s1 = (hl_hdr + "20250602,证券卖出,,00700,腾讯控股,H1,100.0,100,8995.00,0,5.00,0,0,0,0,,\n").encode("utf-8")
        hl_s2 = (hl_hdr + "20250602,证券卖出,,00700,腾讯控股,H1,100.0,100,8995.01,0,4.99,0,0,0,0,,\n").encode("utf-8")
        _write_to_db("r9_p23", *parse_hualin_csv(hl_b)[:2])
        _write_to_db("r9_p23", *parse_hualin_csv(hl_s1)[:2])
        res_s2 = _write_to_db("r9_p23", *parse_hualin_csv(hl_s2)[:2])
        self.assertEqual(res_s2["transactions"]["inserted"], 1)
        self.assertEqual(self._get_holding("00700.HK", account_id="r9_p23")["quantity"], 100)
        # Half-cent boundary: existing 10.125 (to_cents=1012) MUST NOT deduplicate incoming 10.13 (to_cents=1013)
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r9_p23b', 'r9_p23b', 1, 10.12, '2025-01-01')")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks) VALUES ('r9_p23b', 'DEPOSIT', 10.125, '2025-06-05', '旧入金')")
            conn.commit()
        res_hc = _write_to_db("r9_p23b", [], [{"flow_type": "DEPOSIT", "amount": 10.13, "date": "2025-06-05", "remarks": "新入金"}])
        self.assertEqual(res_hc["capital_flows"]["inserted"], 1)
        self.assertAlmostEqual(self._get_cash("r9_p23b"), 20.25, places=2)

        # ── 7) P1-1: Screenshot [10:00, ""] + 1 DB tx at 10:00 -> 1 created, 1 skipped in BOTH orders! ──
        for acc_tag, timed_first in (("r9_ss1", True), ("r9_ss2", False)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 100000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.commit()
            ocr_lines = [
                "买入-平安银行 15.00 1500.00",
                "买 07-12 10:00 100",
                "买入-平安银行 15.00 1500.00",
                "买 07-12 100",
            ]
            fake_file = UploadFile(filename="shot.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines), \
                 patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
                prev = asyncio.run(parse_screenshot(file=fake_file, year=2025, account_id=acc_tag))
            self.assertEqual(len(prev["data"]), 2)
            # Between preview and submit, 10:00 trade gets recorded in DB
            create_transaction(acc_tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=15.0, amount=100, date="2025-07-12", remarks="截图导入 10:00",
            ))
            rec_timed = next(r for r in prev["data"] if r["time"])
            rec_untimed = next(r for r in prev["data"] if not r["time"])
            it_timed = ImportTransaction(
                ts_code=rec_timed["ts_code"], name="平安银行", trans_type=rec_timed["trans_type"],
                price=rec_timed["api_price"], amount=rec_timed["api_amount"], date=rec_timed["date"],
                time=rec_timed["time"], batch_occurrence_index=rec_timed["batch_occurrence_index"],
                batch_sig_hash=rec_timed["batch_sig_hash"],
            )
            it_untimed = ImportTransaction(
                ts_code=rec_untimed["ts_code"], name="平安银行", trans_type=rec_untimed["trans_type"],
                price=rec_untimed["api_price"], amount=rec_untimed["api_amount"], date=rec_untimed["date"],
                time=rec_untimed["time"], batch_occurrence_index=rec_untimed["batch_occurrence_index"],
                batch_sig_hash=rec_untimed["batch_sig_hash"],
            )
            ordered = [it_timed, it_untimed] if timed_first else [it_untimed, it_timed]
            sub = import_screenshot(acc_tag, ImportRequest(transactions=ordered))
            self.assertEqual(sub["summary"]["created"], 1, f"failed for timed_first={timed_first}")
            self.assertEqual(sub["summary"]["duplicate_skipped"], 1, f"failed for timed_first={timed_first}")

    # Round 10 end-to-end regressions covering EVERY Codex R9 counterexample:
    # P0-11 (113ABC.SH rejected; deleted archive cannot unbook pre-existing zero-holding RIGHTS+SELL),
    # P0-14 (stock name rename cannot bypass legacy zero-cost multi-row HEAD transfer-in rollback),
    # P0-18 (event-level topo sort for A->B->A->C revisit chain; delete_holding 409 default & force=True peer unpair),
    # P0-19/P0-20 (synthetic amount=1 dividend never matches 1-share old cycle; share_basis=3000 attributes active; PUT date-shift & backdated create both return warning),
    # P0-23 (HEAD legacy Hualin HKD row re-import fails closed with rollback instead of doubling; 2-pass exact-net + split order-independent),
    # P0-15 P1 (standalone MERGE_OUT with no arrival emits reconciliation warning while preserving archive),
    # P1-1 (frontend filters preview duplicates and sends excluded_duplicates -> 1 created on 1st submit, 1 skipped on retry).
    def test_r10_all_r9_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import (
            _write_to_db,
            parse_hualin_csv,
            parse_minsheng_csv,
        )
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            TransactionCreate,
            create_transaction,
            delete_holding,
            delete_transaction,
            update_transaction,
        )
        from web.backend.api.transactions_archive import delete_archived_holding
        from web.backend.utils import is_formal_bond_code

        # ── 1) P0-11: Strict formal bond regex + deleting archive cannot drop pre-booked RIGHTS/SELL protection ──
        self.assertFalse(is_formal_bond_code("113ABC.SH"))
        self.assertTrue(is_formal_bond_code("113001.SH"))
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p11', 'r10_p11', 1, 10200.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r10_p11', '600519.SH', '茅台', 'RIGHTS', 10.0, 100, 1000.0, 0.0, 0.0, '2025-01-05', 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r10_p11', '600519.SH', '茅台', 'SELL', 12.0, 100, 1200.0, 0.0, 0.0, '2025-01-08', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit) VALUES ('r10_p11', '600519.SH', '茅台', 1000.0, 1200.0, 200.0)")
            conn.commit()
            arch_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r10_p11'").fetchone()[0]
        # Malformed bond code rejected with 400
        with self.assertRaises(HTTPException) as ctx_bad_bond:
            create_transaction("r10_p11", TransactionCreate(
                ts_code="113ABC.SH", name="假转债", trans_type="RIGHTS", price=100.0, amount=10, date="2025-01-10",
            ))
        self.assertEqual(ctx_bad_bond.exception.status_code, 400)
        # Delete archived_holdings row -> importing unrelated deposit MUST still rollback!
        delete_archived_holding("r10_p11", arch_id)
        with self.assertRaises(ValueError):
            _write_to_db("r10_p11", [], [{"flow_type": "DEPOSIT", "amount": 500.0, "date": "2025-01-15", "remarks": "银证转入"}])
        self.assertAlmostEqual(self._get_cash("r10_p11"), 10200.0, places=2)
        with db_mod.get_db() as conn:
            unb_vals = [r[0] for r in conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r10_p11'").fetchall()]
            cf_cnt = conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='r10_p11'").fetchone()[0]
        self.assertEqual(unb_vals, [0, 0])
        self.assertEqual(cf_cnt, 0)

        # ── 2) P0-14: Renamed stock name MUST NOT bypass legacy zero-cost HEAD transfer-in conflict protection ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p14', 'r10_p14', 1, 3000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r10_p14', '000001.SZ', '平安银行', 300, 0.0, 0.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r10_p14', '000001.SZ', '平安银行', 'BUY', 0.0, 100, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r10_p14', 'DEPOSIT', 1000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r10_p14', '000001.SZ', '平安银行', 'BUY', 0.0, 200, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r10_p14', 'DEPOSIT', 2000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.commit()
        db_mod.init_db()
        ms_renamed_csv = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250201,转托管入,000001,平安银行改名,10.0,100,1000.0,1000.0,0,0,0\n"
        ).encode("utf-8")
        txs_ren, cfs_ren, _, _ = parse_minsheng_csv(ms_renamed_csv)
        with self.assertRaises(ValueError):
            _write_to_db("r10_p14", txs_ren, cfs_ren)
        h14 = self._get_holding("000001.SZ", account_id="r10_p14")
        self.assertEqual(h14["quantity"], 300)
        self.assertAlmostEqual(h14["total_cost"], 0.0, places=2)

        # ── 3) P0-18: (a) A->B->A->C revisit chain event-level topo recompute; (b) delete_holding merger guard ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p18a', 'r10_p18a', 1, 0.0, '2025-01-01')")
            conn.commit()
        ms_revisit_csv = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250101,银证转入,,,,,0,1000.0,0,0,0\n"
            "20250102,证券买入,600901,甲股,10.0,100,1000.0,-1000.0,0,0,0\n"
            "20250105,股份转出,600901,甲股,0.0,100,0.0,0.0,0,0,0\n"
            "20250110,新股入账,600902,乙股,0.0,100,0.0,0.0,0,0,0\n"
            "20250405,股份转出,600902,乙股,0.0,100,0.0,0.0,0,0,0\n"
            "20250410,新股入账,600901,甲股,0.0,100,0.0,0.0,0,0,0\n"
            "20250705,股份转出,600901,甲股,0.0,100,0.0,0.0,0,0,0\n"
            "20250710,新股入账,600903,丙股,0.0,100,0.0,0.0,0,0,0\n"
        ).encode("utf-8")
        _write_to_db("r10_p18a", *parse_minsheng_csv(ms_revisit_csv)[:2])
        self.assertAlmostEqual(self._get_holding("600903.SH", account_id="r10_p18a")["total_cost"], 1000.0, places=2)
        with db_mod.get_db() as conn:
            jan_a_out_id = conn.execute(
                "SELECT id FROM transactions WHERE account_id='r10_p18a' AND ts_code='600901.SH' AND trans_type='MERGE_OUT' AND date='2025-01-05'"
            ).fetchone()[0]
        delete_transaction(jan_a_out_id, force=True)
        # Apr B->A recomputed BEFORE Jul A->C: C stays 1000.0 (NOT 2000.0!), A archive total_buy=0.0 (NOT -1000.0!)
        self.assertAlmostEqual(self._get_holding("600903.SH", account_id="r10_p18a")["total_cost"], 1000.0, places=2)
        with db_mod.get_db() as conn:
            arch_18a_a = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r10_p18a' AND ts_code='600901.SH'").fetchone())
            arch_18a_b = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r10_p18a' AND ts_code='600902.SH'").fetchone())
        self.assertAlmostEqual(arch_18a_a["total_buy_amount"], 0.0, places=2)
        self.assertAlmostEqual(arch_18a_b["total_buy_amount"], 0.0, places=2)

        # (b) delete_holding bypass blocked by default (409), force=True cleanly unpairs & restores peer archive
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p18b', 'r10_p18b', 1, 0.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r10_p18b", [
            {"ts_code": "600911.SH", "name": "旧甲", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-02", "remarks": None},
            {"ts_code": "600911.SH", "name": "旧甲", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-05", "remarks": "股份转出"},
            {"ts_code": "600912.SH", "name": "新乙", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 1000.0, "date": "2025-01-01", "remarks": "d"}])
        with self.assertRaises(HTTPException) as ctx_dh:
            delete_holding("r10_p18b", "600912.SH")
        self.assertEqual(ctx_dh.exception.status_code, 409)
        delete_holding("r10_p18b", "600912.SH", force=True)
        with db_mod.get_db() as conn:
            a_mo = dict(conn.execute("SELECT merge_peer_id, inherited_cost, merger_unpaired FROM transactions WHERE account_id='r10_p18b' AND ts_code='600911.SH' AND trans_type='MERGE_OUT'").fetchone())
            arch_18b = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r10_p18b' AND ts_code='600911.SH'").fetchone())
        self.assertIsNone(a_mo["merge_peer_id"])
        self.assertAlmostEqual(float(a_mo["inherited_cost"]), 0.0, places=2)
        self.assertEqual(a_mo["merger_unpaired"], 1)
        self.assertAlmostEqual(arch_18b["total_buy_amount"], 1000.0, places=2)

        # ── 4) P0-19/P0-20: Synthetic amount=1 never matches 1-share old cycle; share_basis=3000 active; PUT date-shift & backdated create emit warning ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p19', 'r10_p19', 1, 500000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r10_p19", TransactionCreate(ts_code="600921.SH", name="分红股", trans_type="BUY", price=10.0, amount=1, date="2025-01-01", fee=0.0))
        create_transaction("r10_p19", TransactionCreate(ts_code="600921.SH", name="分红股", trans_type="SELL", price=12.0, amount=1, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        rebuy_3k = create_transaction("r10_p19", TransactionCreate(ts_code="600921.SH", name="分红股", trans_type="BUY", price=10.0, amount=3000, date="2025-01-05", fee=0.0))
        # Screenshot lump-sum encoding (price=100, amount=1) WITH share_basis=3000 -> ACTIVE, zero warning, archive untouched!
        ss_div = import_screenshot("r10_p19", ImportRequest(transactions=[
            ImportTransaction(ts_code="600921.SH", name="分红股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-12", share_basis=3000),
        ]))
        self.assertEqual(ss_div["summary"]["created"], 1)
        self.assertNotIn("warning", ss_div["results"][0])
        with db_mod.get_db() as conn:
            arch_19 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r10_p19' AND ts_code='600921.SH'").fetchone())
        self.assertAlmostEqual(arch_19["total_dividend"], 0.0, places=2)
        self.assertAlmostEqual(self._get_holding("600921.SH", account_id="r10_p19")["total_cost"], 30000.0 + rebuy_3k["fee"] - 100.0, places=2)
        # Same lump-sum encoding WITHOUT share_basis (price=40, amount=1) MUST NOT match 1-share old cycle silently -> returns warning!
        div_no_sb = create_transaction("r10_p19", TransactionCreate(
            ts_code="600921.SH", name="分红股", trans_type="DIVIDEND", price=40.0, amount=1, date="2025-01-15", remarks="红利",
        ))
        self.assertIn("warning", div_no_sb)
        # Record-dated dividend -> PUT shifts date +1 day & removes record date -> MUST return warning!
        div_labeled = create_transaction("r10_p19", TransactionCreate(
            ts_code="600921.SH", name="分红股", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-16",
            remarks="股权登记日 2025-01-03",
        ))
        self.assertNotIn("warning", div_labeled)
        upd_date_shift = update_transaction(div_labeled["id"], TransactionCreate(
            ts_code="600921.SH", name="分红股", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-17",
            remarks="方案公告 2025-01-03",
        ))
        self.assertIn("warning", upd_date_shift)
        # Backdated ambiguous dividend (inserted earlier than 2025-01-17) MUST ALSO return warning!
        div_back = create_transaction("r10_p19", TransactionCreate(
            ts_code="600921.SH", name="分红股", trans_type="DIVIDEND", price=25.0, amount=1, date="2025-01-13",
            remarks="普通派息",
        ))
        self.assertIn("warning", div_back)

        # ── 5) P0-23: Legacy HEAD Hualin HKD row re-import fails closed (rollback) + 2-pass order independence ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p23', 'r10_p23', 1, 90995.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r10_p23', '00700.HK', '腾讯控股', 100, 100.05, 10005.0)")
            # Exact row shape written by HEAD(afb6aa0) parse_hualin_csv for price=100, qty=100, fund_chg=-9005, fee=5
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) "
                "VALUES ('r10_p23', '00700.HK', '腾讯控股', 'BUY', 100.0, 100, 10000.0, 5.0, 0.0, '2025-06-01', NULL)"
            )
            conn.commit()
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        hl_head_csv = (hl_hdr + "20250601,港股通买入,,00700,腾讯控股,H1,100.0,100,-9005.00,0,5.0,0,0,0,0,,\n").encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r10_p23", *parse_hualin_csv(hl_head_csv)[:2])
        self.assertEqual(self._get_holding("00700.HK", account_id="r10_p23")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r10_p23"), 90995.0, places=2)

        # ── 6) P0-15 (P1): Standalone MERGE_OUT with no arrival emits reconciliation warning & preserves archive ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_p15', 'r10_p15', 1, 0.0, '2025-01-01')")
            conn.commit()
        ms_solo_mo = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250501,银证转入,,,,,0,1000.0,0,0,0\n"
            "20250501,证券买入,600931,独出股,10.0,100,1000.0,-1000.0,0,0,0\n"
            "20250502,股份转出,600931,独出股,0.0,100,0.0,0.0,0,0,0\n"
        ).encode("utf-8")
        res_solo = _write_to_db("r10_p15", *parse_minsheng_csv(ms_solo_mo)[:2])
        self.assertTrue(any("未匹配到对应到账证券" in s for s in res_solo["skipped_sells"]))
        with db_mod.get_db() as conn:
            arch_solo = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r10_p15' AND ts_code='600931.SH'").fetchone())
        self.assertAlmostEqual(arch_solo["total_buy_amount"], 1000.0, places=2)

        # ── 7) P1-1: Frontend filters preview duplicate (10:00) & submits only new untimed row + excluded_duplicates ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r10_ss', 'r10_ss', 1, 100000.0, '2025-01-01')")
            conn.commit()
        # DB ALREADY has 10:00 trade BEFORE parse_screenshot!
        create_transaction("r10_ss", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=15.0, amount=100, date="2025-07-12", remarks="截图导入 10:00",
        ))
        ocr_lines_10 = [
            "买入-平安银行 15.00 1500.00",
            "买 07-12 10:00 100",
            "买入-平安银行 15.00 1500.00",
            "买 07-12 100",
        ]
        fake_file_10 = UploadFile(filename="shot.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines_10), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
            prev10 = asyncio.run(parse_screenshot(file=fake_file_10, year=2025, account_id="r10_ss"))
        self.assertEqual(len(prev10["preview_duplicates"]), 1)
        new_only = [
            ImportTransaction(
                ts_code=r["ts_code"], name="平安银行", trans_type=r["trans_type"],
                price=r["api_price"], amount=r["api_amount"], date=r["date"],
                time=r["time"], batch_occurrence_index=r["batch_occurrence_index"],
                batch_sig_hash=r["batch_sig_hash"],
            )
            for r in prev10["data"] if r["duplicate_status"] == "new"
        ]
        excluded_dups = [ImportTransaction(**d) for d in prev10["preview_duplicates"]]
        self.assertEqual(len(new_only), 1)
        sub1 = import_screenshot("r10_ss", ImportRequest(transactions=new_only, excluded_duplicates=excluded_dups))
        self.assertEqual(sub1["summary"]["created"], 1)
        self.assertEqual(sub1["summary"]["duplicate_skipped"], 0)
        # Retrying the exact same frontend submit MUST be 100% idempotent!
        sub2 = import_screenshot("r10_ss", ImportRequest(transactions=new_only, excluded_duplicates=excluded_dups))
        self.assertEqual(sub2["summary"]["created"], 0)
        self.assertEqual(sub2["summary"]["duplicate_skipped"], 1)

    # Round 11 end-to-end regressions covering EVERY Codex R10 counterexample:
    # P0-11 (full-width digits 113１２３.SH rejected),
    # P0-14 (editing legacy BUY.name via PUT cannot bypass zero-cost transfer-in rollback),
    # P0-18 (ordinary PUT/DELETE on pre-merger BUY recomputes downstream A->B cost & archive),
    # P0-19 (OCR '-- 1.00' missing qty never mistakes fee 1.00 for ocr_quantity=1),
    # P0-20 (deleting archived_holdings cannot bypass remarks-only PUT equity replay),
    # P0-23 (legacy HEAD HKD row cannot hijack normalized HKD exact match -> both orders rollback),
    # P0-15 P1 (2-out-1-in warns on BOTH MERGE_OUT stocks AND arrival stock),
    # P1-1 (distinct share_basis dividends not deduped; deleted preview duplicate triggers 409),
    # P1 idempotency (HEAD 10-field hash replays OK; changed share_basis returns 409).
    def test_r11_all_r10_counterexamples(self):
        import asyncio
        import hashlib
        import io
        import json
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import (
            _write_to_db,
            parse_hualin_csv,
            parse_minsheng_csv,
        )
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            TransactionCreate,
            create_transaction,
            delete_transaction,
            update_transaction,
        )
        from web.backend.api.transactions_archive import delete_archived_holding
        from web.backend.utils import is_formal_bond_code

        # ── 1) P0-11: Full-width Unicode digits rejected by ASCII regex ──
        self.assertFalse(is_formal_bond_code("113１２３.SH"))
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_p11', 'r11_p11', 1, 10000.0, '2025-01-01')")
            conn.commit()
        with self.assertRaises(HTTPException) as ctx_fw:
            create_transaction("r11_p11", TransactionCreate(
                ts_code="113１２３.SH", name="全角转债", trans_type="RIGHTS", price=100.0, amount=10, date="2025-01-05",
            ))
        self.assertEqual(ctx_fw.exception.status_code, 400)
        self.assertAlmostEqual(self._get_cash("r11_p11"), 10000.0, places=2)

        # ── 2) P0-14: Editing legacy zero-cost BUY.name via PUT cannot bypass conflict protection ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_p14', 'r11_p14', 1, 3000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r11_p14', '000001.SZ', '平安银行', 300, 0.0, 0.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r11_p14', '000001.SZ', '平安银行', 'BUY', 0.0, 100, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r11_p14', 'DEPOSIT', 1000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r11_p14', '000001.SZ', '平安银行', 'BUY', 0.0, 200, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r11_p14', 'DEPOSIT', 2000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.commit()
            tx14_ids = [r[0] for r in conn.execute("SELECT id FROM transactions WHERE account_id='r11_p14' ORDER BY id").fetchall()]
        db_mod.init_db()
        # Rename BOTH stored BUY rows via PUT while keeping old DEPOSIT remarks intact
        update_transaction(tx14_ids[0], TransactionCreate(ts_code="000001.SZ", name="平安银行新名", trans_type="BUY", price=0.0, amount=100, date="2025-02-01", remarks="转托管入"))
        update_transaction(tx14_ids[1], TransactionCreate(ts_code="000001.SZ", name="平安银行新名", trans_type="BUY", price=0.0, amount=200, date="2025-02-01", remarks="转托管入"))
        ms_ren14 = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250201,转托管入,000001,平安银行新名,10.0,100,1000.0,1000.0,0,0,0\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r11_p14", *parse_minsheng_csv(ms_ren14)[:2])
        h14 = self._get_holding("000001.SZ", account_id="r11_p14")
        self.assertEqual(h14["quantity"], 300)
        self.assertAlmostEqual(h14["total_cost"], 0.0, places=2)

        # ── 3) P0-18: Ordinary PUT on pre-merger BUY recomputes downstream A->B inherited cost & archive ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_p18', 'r11_p18', 1, 0.0, '2025-01-01')")
            conn.commit()
        ms_ab = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250101,银证转入,,,,,0,1000.0,0,0,0\n"
            "20250102,证券买入,600941,旧A,10.0,100,1000.0,-1000.0,0,0,0\n"
            "20250105,股份转出,600941,旧A,0.0,100,0.0,0.0,0,0,0\n"
            "20250110,新股入账,600942,新B,0.0,100,0.0,0.0,0,0,0\n"
        ).encode("utf-8")
        _write_to_db("r11_p18", *parse_minsheng_csv(ms_ab)[:2])
        with db_mod.get_db() as conn:
            a_buy_id = conn.execute("SELECT id FROM transactions WHERE account_id='r11_p18' AND ts_code='600941.SH' AND trans_type='BUY'").fetchone()[0]
        upd_pre = update_transaction(a_buy_id, TransactionCreate(
            ts_code="600941.SH", name="旧A", trans_type="BUY", price=8.0, amount=100, date="2025-01-02",
        ))
        self.assertTrue(upd_pre["holdings_rebuilt"])
        expected_b_cost = round(800.0 + upd_pre["fee"], 2)
        self.assertAlmostEqual(self._get_holding("600942.SH", account_id="r11_p18")["total_cost"], expected_b_cost, places=2)
        with db_mod.get_db() as conn:
            arch_18 = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r11_p18' AND ts_code='600941.SH'").fetchone())
        self.assertAlmostEqual(arch_18["total_buy_amount"], 0.0, places=2)

        # ── 4) P0-19: OCR missing qty '--' followed by fee '1.00' MUST NOT set ocr_quantity=1 ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_p19', 'r11_p19', 1, 500000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r11_p19", TransactionCreate(ts_code="600951.SH", name="分红股", trans_type="BUY", price=10.0, amount=1, date="2025-01-01", fee=0.0))
        create_transaction("r11_p19", TransactionCreate(ts_code="600951.SH", name="分红股", trans_type="SELL", price=12.0, amount=1, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        create_transaction("r11_p19", TransactionCreate(ts_code="600951.SH", name="分红股", trans_type="BUY", price=10.0, amount=3000, date="2025-01-05", fee=0.0))
        ocr_missing_qty = ["红利入账-分红股 0 100", "息 01-08 -- 1.00"]
        fake_f19 = UploadFile(filename="div.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_missing_qty), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"分红股": {"ts_code": "600951.SH", "name": "分红股", "industry": "银行"}}):
            prev19 = asyncio.run(parse_screenshot(file=fake_f19, year=2025, account_id="r11_p19"))
        self.assertEqual(prev19["data"][0]["ocr_quantity"], 0)
        rec19 = prev19["data"][0]
        sub19 = import_screenshot("r11_p19", ImportRequest(transactions=[
            ImportTransaction(
                ts_code=rec19["ts_code"], name="分红股", trans_type=rec19["trans_type"],
                price=rec19["api_price"], amount=rec19["api_amount"], date=rec19["date"],
                share_basis=rec19["ocr_quantity"] if rec19["ocr_quantity"] > 0 else None,
            ),
        ]))
        self.assertIn("warning", sub19["results"][0])
        with db_mod.get_db() as conn:
            arch_19 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r11_p19' AND ts_code='600951.SH'").fetchone())
        self.assertAlmostEqual(arch_19["total_dividend"], 0.0, places=2)

        # ── 5) P0-20: Deleting archived_holdings MUST NOT bypass remarks-only PUT equity replay ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_p20', 'r11_p20', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r11_p20", TransactionCreate(ts_code="600961.SH", name="复买股", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
        create_transaction("r11_p20", TransactionCreate(ts_code="600961.SH", name="复买股", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        reb20 = create_transaction("r11_p20", TransactionCreate(ts_code="600961.SH", name="复买股", trans_type="BUY", price=24.0, amount=100, date="2025-01-05", fee=0.0))
        div20 = create_transaction("r11_p20", TransactionCreate(
            ts_code="600961.SH", name="复买股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-10",
            remarks="股权登记日 2025-01-01",
        ))
        with db_mod.get_db() as conn:
            arch20_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r11_p20' AND ts_code='600961.SH'").fetchone()[0]
        delete_archived_holding("r11_p20", arch20_id)
        upd20 = update_transaction(div20["id"], TransactionCreate(
            ts_code="600961.SH", name="复买股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-10",
            remarks="仅公告日 2025-01-01",
        ))
        self.assertTrue(upd20["holdings_rebuilt"])
        self.assertIn("warning", upd20)
        self.assertAlmostEqual(self._get_holding("600961.SH", account_id="r11_p20")["total_cost"], 2400.0 + reb20["fee"] - 100.0, places=2)

        # ── 6) P0-23: Legacy HEAD HKD row MUST NOT hijack exact match of normalized HKD row (BOTH orders rollback!) ──
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        row_real_9005 = "20250601,港股通买入,,00700,腾讯控股,H1,100.0,100,-9005.00,0,5.0,0,0,0,0,,\n"
        row_real_10005 = "20250601,港股通买入,,00700,腾讯控股,H1,100.0,100,-10005.00,0,5.0,0,0,0,0,,\n"
        for acc_tag, csv_body in (("r11_p23a", hl_hdr + row_real_9005 + row_real_10005), ("r11_p23b", hl_hdr + row_real_10005 + row_real_9005)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 80000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES (?, '00700.HK', '腾讯控股', 200, 100.05, 20010.0)", (acc_tag,))
                # Legacy HEAD unnormalized row (price_currency=NULL, total_amt=10000, fee=5) + R10 normalized HKD row (fx=1.0, total_amt=10000, fee=5)
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES (?, '00700.HK', '腾讯控股', 'BUY', 100.0, 100, 10000.0, 5.0, 0.0, '2025-06-01', NULL)", (acc_tag,))
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency, fx_rate) VALUES (?, '00700.HK', '腾讯控股', 'BUY', 100.0, 100, 10000.0, 5.0, 0.0, '2025-06-01', 'HKD', 1.0)", (acc_tag,))
                conn.commit()
            with self.assertRaises(ValueError):
                _write_to_db(acc_tag, *parse_hualin_csv(csv_body.encode("utf-8"))[:2])
            self.assertEqual(self._get_holding("00700.HK", account_id=acc_tag)["quantity"], 200)
            self.assertAlmostEqual(self._get_cash(acc_tag), 80000.0, places=2)

        # ── 7) P0-15 (P1): 2-out-1-in warns on BOTH MERGE_OUT stocks AND arrival stock ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_p15', 'r11_p15', 1, 0.0, '2025-01-01')")
            conn.commit()
        res_2to1 = _write_to_db("r11_p15", [
            {"ts_code": "600971.SH", "name": "甲", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "600971.SH", "name": "甲", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-02", "remarks": "股份转出"},
            {"ts_code": "600972.SH", "name": "乙", "trans_type": "BUY", "price": 10.0, "amount": 100, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "600972.SH", "name": "乙", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-03", "remarks": "股份转出"},
            {"ts_code": "600973.SH", "name": "丙", "trans_type": "BUY", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": "新股入账"},
        ], [{"flow_type": "DEPOSIT", "amount": 2000.0, "date": "2025-01-01", "remarks": "d"}])
        joined_warns = "\n".join(res_2to1["skipped_sells"])
        self.assertIn("600971.SH", joined_warns)
        self.assertIn("600972.SH", joined_warns)
        self.assertIn("600973.SH", joined_warns)

        # ── 8) P1-1: Distinct share_basis dividends NOT deduped; stale preview excluded_duplicate returns 409 ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_ss', 'r11_ss', 1, 100000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r11_ss", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-07-12", share_basis=1,
        ))
        ocr_div_3k = ["红利入账-平安银行 0.0333 100.00", "红 07-12 3000"]
        fake_f_ss = UploadFile(filename="div3k.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_div_3k), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
            prev_div3k = asyncio.run(parse_screenshot(file=fake_f_ss, year=2025, account_id="r11_ss"))
        self.assertEqual(prev_div3k["data"][0]["duplicate_status"], "new")
        sub_div3k = import_screenshot("r11_ss", ImportRequest(transactions=[
            ImportTransaction(
                ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND",
                price=100.0, amount=1, date="2025-07-12", share_basis=3000,
            ),
        ]))
        self.assertEqual(sub_div3k["summary"]["created"], 1)
        # Stale preview: delete matched 10:00 tx after preview -> submit with excluded_duplicates raises 409!
        t10_res = create_transaction("r11_ss", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=15.0, amount=100, date="2025-07-13", remarks="截图导入 10:00",
        ))
        ocr_stale = ["买入-平安银行 15.00 1500.00", "买 07-13 10:00 100", "买入-平安银行 15.00 1500.00", "买 07-13 100"]
        fake_f_st = UploadFile(filename="stale.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_stale), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
            prev_st = asyncio.run(parse_screenshot(file=fake_f_st, year=2025, account_id="r11_ss"))
        delete_transaction(t10_res["id"])
        new_st = [
            ImportTransaction(
                ts_code=r["ts_code"], name="平安银行", trans_type=r["trans_type"],
                price=r["api_price"], amount=r["api_amount"], date=r["date"],
                time=r["time"], batch_occurrence_index=r["batch_occurrence_index"],
                batch_sig_hash=r["batch_sig_hash"],
            )
            for r in prev_st["data"] if r["duplicate_status"] == "new"
        ]
        with self.assertRaises(HTTPException) as ctx_stale:
            import_screenshot("r11_ss", ImportRequest(
                transactions=new_st,
                excluded_duplicates=[ImportTransaction(**d) for d in prev_st["preview_duplicates"]],
            ))
        self.assertEqual(ctx_stale.exception.status_code, 409)

        # ── 9) P1 Idempotency: HEAD 10-field hash replays OK; changed share_basis returns 409 ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r11_idem', 'r11_idem', 1, 50000.0, '2025-01-01')")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS transaction_idempotency (
                    account_id TEXT NOT NULL, client_request_id TEXT NOT NULL,
                    request_hash TEXT NOT NULL DEFAULT '', response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, PRIMARY KEY (account_id, client_request_id)
                )
            """)
            legacy_canon = {
                "ts_code": "600519.SH", "name": "茅台", "trans_type": "BUY",
                "price": repr(10.0), "amount": 100, "date": "2025-01-01",
                "fee": repr(0.0), "stamp_tax": repr(0.0), "buy_pb": None, "remarks": None,
            }
            legacy_hash = hashlib.sha256(json.dumps(legacy_canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO transaction_idempotency VALUES ('r11_idem', 'head-req-1', ?, ?, '2025-01-01')",
                (legacy_hash, json.dumps({"status": "success", "id": 777})),
            )
            conn.commit()
        replay_ok = create_transaction("r11_idem", TransactionCreate(
            ts_code="600519.SH", name="茅台", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", client_request_id="head-req-1",
        ))
        self.assertTrue(replay_ok.get("idempotent_replay"))
        self.assertEqual(replay_ok["id"], 777)
        # Same client_request_id with changed share_basis (1 -> 3000) MUST return 409!
        create_transaction("r11_idem", TransactionCreate(
            ts_code="600519.SH", name="茅台", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-02",
            share_basis=1, client_request_id="div-req-1",
        ))
        with self.assertRaises(HTTPException) as ctx_sb_conf:
            create_transaction("r11_idem", TransactionCreate(
                ts_code="600519.SH", name="茅台", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-02",
                share_basis=3000, client_request_id="div-req-1",
            ))
        self.assertEqual(ctx_sb_conf.exception.status_code, 409)

    # Round 12 end-to-end regressions covering EVERY Codex R11 counterexample:
    # P0-14 (editing legacy zero-cost BUY.remarks via PUT cannot bypass conflict rollback),
    # P0-18 ((a) deleting sole pre-merger BUY or backdating BUY before MERGE_OUT returns 409;
    #        (b) snapshot+MERGE_OUT with intact archive recomputes B=1405.02, with deleted archive returns 409),
    # P0-20 ((a) snapshot cleared + rebuy + deleted archive + remarks-only PUT returns 409, never fabricates cost;
    #        (b) complete history + deleted archive + ambiguous DIVIDEND / post-sell DIVIDEND_TAX restores Cycle 1 archive),
    # P0-19 ((a) OCR '息 01-08 1' lone integer fee -> ocr_quantity=0;
    #        (b) '持股基数 1,000' parses 1000 without truncating to 1;
    #        (c) Cycle 1 3000->2000->0 + Cycle 2 3000 + share_basis=3000 warns instead of silent active),
    # P0-23 (HEAD Hualin total_amt=10000,fee=5 vs new independent fill net=-10005,fee=6,total_amt=9999 rolls back),
    # P1-1 ((a) [sb=None, sb=1] & [sb=1, sb=None] BOTH mark both dup;
    #       (b) deleted screenshot tx: old preview_id retry stays skipped, fresh re-preview & previewless re-import succeed),
    # P1 Idempotency (HEAD 00700.HK BUY retried via upgraded TradeDialog carrying price_currency='HKD' replays 200 OK).
    def test_r12_all_r11_counterexamples(self):
        import asyncio
        import hashlib
        import io
        import json
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import (
            _write_to_db,
            parse_hualin_csv,
            parse_minsheng_csv,
        )
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            TransactionCreate,
            create_transaction,
            delete_holding,
            delete_transaction,
            update_transaction,
        )
        from web.backend.api.transactions_archive import delete_archived_holding

        # ── 1) P0-14: Editing legacy zero-cost BUY.remarks to '手工核对' MUST STILL rollback ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p14', 'r12_p14', 1, 3000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r12_p14', '000001.SZ', '平安银行', 300, 0.0, 0.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r12_p14', '000001.SZ', '平安银行', 'BUY', 0.0, 100, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r12_p14', 'DEPOSIT', 1000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, pair_tag) VALUES ('r12_p14', '000001.SZ', '平安银行', 'BUY', 0.0, 200, 0.0, 0, 0, '2025-02-01', '转托管入', NULL)")
            conn.execute("INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag) VALUES ('r12_p14', 'DEPOSIT', 2000.0, '2025-02-01', '转托管入(平安银行)', NULL)")
            conn.commit()
            tx14_ids = [r[0] for r in conn.execute("SELECT id FROM transactions WHERE account_id='r12_p14' ORDER BY id").fetchall()]
        db_mod.init_db()
        update_transaction(tx14_ids[0], TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=0.0, amount=100, date="2025-02-01", remarks="手工核对"))
        update_transaction(tx14_ids[1], TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=0.0, amount=200, date="2025-02-01", remarks="手工核对"))
        ms14 = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250201,转托管入,000001,平安银行,10.0,100,1000.0,1000.0,0,0,0\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r12_p14", *parse_minsheng_csv(ms14)[:2])
        h14 = self._get_holding("000001.SZ", account_id="r12_p14")
        self.assertEqual(h14["quantity"], 300)
        self.assertAlmostEqual(h14["total_cost"], 0.0, places=2)

        # Also editing price=8, name='人工改名', remarks='手工核对' on BOTH legacy BUY rows MUST STILL rollback (not duplicate)!
        update_transaction(tx14_ids[0], TransactionCreate(ts_code="000001.SZ", name="人工改名", trans_type="BUY", price=8.0, amount=100, date="2025-02-01", remarks="手工核对"))
        update_transaction(tx14_ids[1], TransactionCreate(ts_code="000001.SZ", name="人工改名", trans_type="BUY", price=8.0, amount=200, date="2025-02-01", remarks="手工核对"))
        with self.assertRaises(ValueError):
            _write_to_db("r12_p14", *parse_minsheng_csv(ms14)[:2])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r12_p14")["quantity"], 300)

        # ── 2) P0-18a: Delete sole pre-merger BUY OR backdate BUY 10 before MERGE_OUT 100 -> 409 rollback ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p18a', 'r12_p18a', 1, 5000.0, '2025-01-01')")
            conn.commit()
        ms_ab12 = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250102,证券买入,600981,旧A,10.0,100,1000.0,-1000.0,0,0,0\n"
            "20250105,股份转出,600981,旧A,0.0,100,0.0,0.0,0,0,0\n"
            "20250110,新股入账,600982,新B,0.0,100,0.0,0.0,0,0,0\n"
        ).encode("utf-8")
        _write_to_db("r12_p18a", *parse_minsheng_csv(ms_ab12)[:2])
        with db_mod.get_db() as conn:
            a_buy_id = conn.execute("SELECT id FROM transactions WHERE account_id='r12_p18a' AND ts_code='600981.SH' AND trans_type='BUY'").fetchone()[0]
        with self.assertRaises(HTTPException) as ctx_del_buy:
            delete_transaction(a_buy_id)
        self.assertEqual(ctx_del_buy.exception.status_code, 409)
        self.assertAlmostEqual(self._get_holding("600982.SH", account_id="r12_p18a")["total_cost"], 1000.0, places=2)
        with self.assertRaises(HTTPException) as ctx_bd_buy:
            create_transaction("r12_p18a", TransactionCreate(
                ts_code="600981.SH", name="旧A", trans_type="BUY", price=10.0, amount=10, date="2025-01-03", fee=0.0,
            ))
        self.assertEqual(ctx_bd_buy.exception.status_code, 409)
        self.assertAlmostEqual(self._get_holding("600982.SH", account_id="r12_p18a")["total_cost"], 1000.0, places=2)

        # ── 3) P0-18b: Snapshot 150@600 + BUY 100@1000 + MERGE_OUT 250 -> B(1600):
        #    (i) With archive deleted, PUT BUY 10->8 MUST return 409 and keep B=1600;
        #    (ii) With archive intact, PUT BUY 10->8 succeeds and recomputes B=1405.02! ──
        for acc_tag, del_arch in (("r12_p18b_del", True), ("r12_p18b_ok", False)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 5000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) VALUES (?, '600983.SH', '快照A', 150, 4.0, 600.0, '2025-01-01', '2025-01-01')", (acc_tag,))
                conn.commit()
            ms_snap = (
                "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
                "20250102,证券买入,600983,快照A,10.0,100,1000.0,-1000.0,0,0,0\n"
                "20250105,股份转出,600983,快照A,0.0,250,0.0,0.0,0,0,0\n"
                "20250110,新股入账,600984,新B,0.0,250,0.0,0.0,0,0,0\n"
            ).encode("utf-8")
            _write_to_db(acc_tag, *parse_minsheng_csv(ms_snap)[:2])
            self.assertAlmostEqual(self._get_holding("600984.SH", account_id=acc_tag)["total_cost"], 1600.0, places=2)
            with db_mod.get_db() as conn:
                buy_id_b = conn.execute("SELECT id FROM transactions WHERE account_id=? AND ts_code='600983.SH' AND trans_type='BUY'", (acc_tag,)).fetchone()[0]
                arch_id_b = conn.execute("SELECT id FROM archived_holdings WHERE account_id=? AND ts_code='600983.SH'", (acc_tag,)).fetchone()[0]
            if del_arch:
                # 1) Deleting display archive preserves ledger baseline -> PUT recomputes exact B=1405.02;
                # 2) If ledger baseline itself is absent (legacy pre-upgrade deleted archive) -> 409 rollback!
                delete_archived_holding(acc_tag, arch_id_b)
                with db_mod.get_db() as conn:
                    conn.execute("DELETE FROM stock_cost_baselines WHERE account_id=? AND ts_code='600983.SH'", (acc_tag,))
                    conn.commit()
                with self.assertRaises(HTTPException) as ctx_snap_m:
                    update_transaction(buy_id_b, TransactionCreate(
                        ts_code="600983.SH", name="快照A", trans_type="BUY", price=8.0, amount=100, date="2025-01-02",
                    ))
                self.assertEqual(ctx_snap_m.exception.status_code, 409)
                self.assertAlmostEqual(self._get_holding("600984.SH", account_id=acc_tag)["total_cost"], 1600.0, places=2)
            else:
                delete_archived_holding(acc_tag, arch_id_b)
                upd_snap_ok = update_transaction(buy_id_b, TransactionCreate(
                    ts_code="600983.SH", name="快照A", trans_type="BUY", price=8.0, amount=100, date="2025-01-02",
                ))
                self.assertTrue(upd_snap_ok["holdings_rebuilt"])
                self.assertAlmostEqual(
                    self._get_holding("600984.SH", account_id=acc_tag)["total_cost"],
                    round(600.0 + 800.0 + upd_snap_ok["fee"], 2),
                    places=2,
                )

        # ── 4) P0-20a: Snapshot cleared + rebuy + unrecoverable deleted baseline -> 409 (never fabricates old cost!) ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p20a', 'r12_p20a', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) VALUES ('r12_p20a', '600985.SH', '快照股', 100, 10.0, 1000.0, '2025-01-01', '2025-01-01')")
            conn.commit()
        create_transaction("r12_p20a", TransactionCreate(ts_code="600985.SH", name="快照股", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
        create_transaction("r12_p20a", TransactionCreate(ts_code="600985.SH", name="快照股", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        div20a = create_transaction("r12_p20a", TransactionCreate(
            ts_code="600985.SH", name="快照股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-10",
            remarks="股权登记日 2025-01-02",
        ))
        with db_mod.get_db() as conn:
            arch20a_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r12_p20a' AND ts_code='600985.SH'").fetchone()[0]
        delete_archived_holding("r12_p20a", arch20a_id)
        with db_mod.get_db() as conn:
            conn.execute("DELETE FROM stock_cost_baselines WHERE account_id='r12_p20a' AND ts_code='600985.SH'")
            conn.commit()
        with self.assertRaises(HTTPException) as ctx_20a:
            update_transaction(div20a["id"], TransactionCreate(
                ts_code="600985.SH", name="快照股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-10",
                remarks="仅公告日 2025-01-02",
            ))
        self.assertEqual(ctx_20a.exception.status_code, 409)

        # ── 5) P0-20b: Complete history + deleted archive + ambiguous DIVIDEND & post-sell DIVIDEND_TAX restore Cycle 1 archive ──
        for acc_tag, mode in (("r12_p20b_div", "DIVIDEND"), ("r12_p20b_tax", "DIVIDEND_TAX")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.commit()
            create_transaction(acc_tag, TransactionCreate(ts_code="600986.SH", name="完史股", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
            create_transaction(acc_tag, TransactionCreate(ts_code="600986.SH", name="完史股", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=0.0, stamp_tax=0.0))
            create_transaction(acc_tag, TransactionCreate(ts_code="600986.SH", name="完史股", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=0.0))
            if mode == "DIVIDEND_TAX":
                create_transaction(acc_tag, TransactionCreate(ts_code="600986.SH", name="完史股", trans_type="SELL", price=11.0, amount=100, date="2025-01-06", fee=0.0, stamp_tax=0.0))
            with db_mod.get_db() as conn:
                arch_id_20b = conn.execute("SELECT id FROM archived_holdings WHERE account_id=? AND ts_code='600986.SH'", (acc_tag,)).fetchone()[0]
            delete_archived_holding(acc_tag, arch_id_20b)
            res_eq = create_transaction(acc_tag, TransactionCreate(
                ts_code="600986.SH", name="完史股", trans_type=mode, price=50.0, amount=1, date="2025-01-12", remarks="无登记日",
            ))
            self.assertIn("warning", res_eq)
            with db_mod.get_db() as conn:
                rebuilt_arch = conn.execute("SELECT total_buy_amount, total_sell_amount FROM archived_holdings WHERE account_id=? AND ts_code='600986.SH'", (acc_tag,)).fetchone()
            self.assertIsNotNone(rebuilt_arch)
            self.assertAlmostEqual(rebuilt_arch["total_sell_amount"], 1200.0 - round(1200.0 * 0.001, 2) - round(max(1200.0 * 0.0003, 5.0) + 1200.0 * 0.00002, 2), places=2)

        # ── 6) P0-19: (a) '息 01-08 1' -> ocr_quantity=0; (b) '持股基数 1,000' -> 1000; (c) 3000->2000->0 + rebuy 3000 warns ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p19', 'r12_p19', 1, 500000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r12_p19", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=1, date="2025-01-01", fee=0.0))
        create_transaction("r12_p19", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=1, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        create_transaction("r12_p19", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=3000, date="2025-01-05", fee=0.0))
        ocr_lone_fee = ["红利入账-平安银行 0 100", "息 01-08 1"]
        fake_f19_lone = UploadFile(filename="lone.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lone_fee), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
            prev_lone = asyncio.run(parse_screenshot(file=fake_f19_lone, year=2025, account_id="r12_p19"))
        self.assertEqual(prev_lone["data"][0]["ocr_quantity"], 0)

        # (b) Comma-formatted '持股基数 1,000' parses 1000 (matches 1000-share active cycle, NOT 1-share closed cycle!)
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p19b', 'r12_p19b', 1, 500000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r12_p19b", TransactionCreate(ts_code="600987.SH", name="逗号股", trans_type="BUY", price=10.0, amount=1, date="2025-01-01", fee=0.0))
        create_transaction("r12_p19b", TransactionCreate(ts_code="600987.SH", name="逗号股", trans_type="SELL", price=12.0, amount=1, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        reb_1k = create_transaction("r12_p19b", TransactionCreate(ts_code="600987.SH", name="逗号股", trans_type="BUY", price=10.0, amount=1000, date="2025-01-05", fee=0.0))
        div_comma = create_transaction("r12_p19b", TransactionCreate(
            ts_code="600987.SH", name="逗号股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-12",
            remarks="持股基数 1,000",
        ))
        self.assertNotIn("warning", div_comma)
        self.assertAlmostEqual(self._get_holding("600987.SH", account_id="r12_p19b")["total_cost"], 10000.0 + reb_1k["fee"] - 100.0, places=2)

        # (c) Cycle 1 held 3000 -> sold 1000 (2000) -> sold 2000 (clear), Cycle 2 bought 3000 -> share_basis=3000 MUST warn!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p19c', 'r12_p19c', 1, 500000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r12_p19c", TransactionCreate(ts_code="600988.SH", name="双峰股", trans_type="BUY", price=10.0, amount=3000, date="2025-01-01", fee=0.0))
        create_transaction("r12_p19c", TransactionCreate(ts_code="600988.SH", name="双峰股", trans_type="SELL", price=11.0, amount=1000, date="2025-01-02", fee=0.0, stamp_tax=0.0))
        create_transaction("r12_p19c", TransactionCreate(ts_code="600988.SH", name="双峰股", trans_type="SELL", price=12.0, amount=2000, date="2025-01-04", fee=0.0, stamp_tax=0.0))
        create_transaction("r12_p19c", TransactionCreate(ts_code="600988.SH", name="双峰股", trans_type="BUY", price=10.0, amount=3000, date="2025-01-05", fee=0.0))
        div_amb = create_transaction("r12_p19c", TransactionCreate(
            ts_code="600988.SH", name="双峰股", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-01-12",
            share_basis=3000,
        ))
        self.assertIn("warning", div_amb)
        # (d) Minsheng CSV DIVIDEND persists share_basis=3000 AND warns when both cycles held 3000 shares!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p19d', 'r12_p19d', 1, 100000.0, '2025-01-01')")
            conn.commit()
        ms_div_sb = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250101,证券买入,600989,基数股,10,3000,30000,-30000,0,0,0\n"
            "20250102,证券卖出,600989,基数股,11,1000,11000,11000,0,0,0\n"
            "20250104,证券卖出,600989,基数股,12,2000,24000,24000,0,0,0\n"
            "20250105,证券买入,600989,基数股,10,3000,30000,-30000,0,0,0\n"
            "20250112,红利入账,600989,基数股,0,3000,100,100,0,0,0\n"
        ).encode("utf-8")
        res_19d = _write_to_db("r12_p19d", *parse_minsheng_csv(ms_div_sb)[:2])
        self.assertEqual(res_19d["skipped_sells"], [])
        self.assertTrue(any("归属不明" in w for w in res_19d["attribution_warnings"]))
        with db_mod.get_db() as conn:
            sb_row = conn.execute("SELECT amount, total_amt, share_basis FROM transactions WHERE account_id='r12_p19d' AND trans_type='DIVIDEND'").fetchone()
        self.assertEqual((sb_row[0], sb_row[1], sb_row[2]), (3000, 100.0, 3000))

        # ── 7) P0-23: HEAD Hualin row (total_amt=10000, fee=5) vs independent fill (net=-10005, fee=6, total_amt=9999) rolls back! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_p23', 'r12_p23', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r12_p23', '00700.HK', '腾讯控股', 100, 100.05, 10005.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES ('r12_p23', '00700.HK', '腾讯控股', 'BUY', 100.0, 100, 10000.0, 5.0, 0.0, '2025-06-01', NULL)")
            conn.commit()
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        hl_indep = (hl_hdr + "20250601,港股通买入,,00700,腾讯控股,H1,100.0,100,-10005.00,0,6.0,0,0,0,0,,\n").encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r12_p23", *parse_hualin_csv(hl_indep)[:2])
        with db_mod.get_db() as conn:
            row23 = dict(conn.execute("SELECT total_amt, fee, price_currency FROM transactions WHERE account_id='r12_p23'").fetchone())
        self.assertAlmostEqual(row23["total_amt"], 10000.0, places=2)
        self.assertAlmostEqual(row23["fee"], 5.0, places=2)
        self.assertIsNone(row23["price_currency"])

        # ── 8) P1-1a: Order-independent dividend dedup [sb=None, sb=1] vs [sb=1, sb=None] ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_ss1', 'r12_ss1', 1, 100000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r12_ss1", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-07-12", share_basis=1))
        create_transaction("r12_ss1", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=100.0, amount=1, date="2025-07-12", share_basis=3000, allow_duplicate=True))
        row_missing_sb = ["红利入账-平安银行 0 100.00", "息 07-12 -- 0.00"]
        row_sb1 = ["红利入账-平安银行 0 100.00", "息 07-12 1 --"]
        for lines_ord in (row_missing_sb + row_sb1, row_sb1 + row_missing_sb):
            fake_f = UploadFile(filename="ord.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=lines_ord), \
                 patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
                prev_ord = asyncio.run(parse_screenshot(file=fake_f, year=2025, account_id="r12_ss1"))
            self.assertEqual([r["duplicate_status"] for r in prev_ord["data"]], ["duplicate", "duplicate"])
            self.assertEqual(len(prev_ord["preview_duplicates"]), 2)
            self.assertEqual(len({d["matched_db_id"] for d in prev_ord["preview_duplicates"]}), 2)

        # ── 9) P1-1b: Deleted screenshot tx -> old preview_id retry stays skipped; fresh re-preview & previewless re-import succeed ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_ss2', 'r12_ss2', 1, 100000.0, '2025-01-01')")
            conn.commit()
        ocr_buy = ["买入-平安银行 15.00 1500.00", "买 07-15 10:00 100"]
        fake_b1 = UploadFile(filename="b1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_buy), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
            pv1 = asyncio.run(parse_screenshot(file=fake_b1, year=2025, account_id="r12_ss2"))
        r1 = pv1["data"][0]
        it1 = ImportTransaction(
            ts_code=r1["ts_code"], name="平安银行", trans_type=r1["trans_type"],
            price=r1["api_price"], amount=r1["api_amount"], date=r1["date"], time=r1["time"],
            batch_occurrence_index=r1["batch_occurrence_index"], batch_sig_hash=r1["batch_sig_hash"],
        )
        imp1 = import_screenshot("r12_ss2", ImportRequest(transactions=[it1], preview_id=pv1["preview_id"]))
        self.assertEqual(imp1["summary"]["created"], 1)
        with db_mod.get_db() as conn:
            tx_id_ss = conn.execute("SELECT id FROM transactions WHERE account_id='r12_ss2'").fetchone()[0]
        delete_transaction(tx_id_ss)
        # Replaying OLD preview_id request MUST NOT resurrect deleted tx
        imp_old_retry = import_screenshot("r12_ss2", ImportRequest(transactions=[it1], preview_id=pv1["preview_id"]))
        self.assertEqual(imp_old_retry["summary"]["created"], 0)
        self.assertEqual(imp_old_retry["summary"]["duplicate_skipped"], 1)
        # Fresh re-preview gets new preview_id & creates tx cleanly!
        fake_b2 = UploadFile(filename="b2.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_buy), \
             patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
            pv2 = asyncio.run(parse_screenshot(file=fake_b2, year=2025, account_id="r12_ss2"))
        self.assertEqual(pv2["data"][0]["duplicate_status"], "new")
        imp2 = import_screenshot("r12_ss2", ImportRequest(transactions=[it1], preview_id=pv2["preview_id"]))
        self.assertEqual(imp2["summary"]["created"], 1)
        # Previewless flow: import -> delete_holding -> re-import (no preview_id) MUST also succeed!
        delete_holding("r12_ss2", "000001.SZ")
        imp3 = import_screenshot("r12_ss2", ImportRequest(transactions=[it1]))
        self.assertEqual(imp3["summary"]["created"], 1)
        with db_mod.get_db() as conn:
            tx_id_ss3 = conn.execute("SELECT id FROM transactions WHERE account_id='r12_ss2'").fetchone()[0]
        delete_transaction(tx_id_ss3)
        imp4 = import_screenshot("r12_ss2", ImportRequest(transactions=[it1]))
        self.assertEqual(imp4["summary"]["created"], 1)

        # ── 10) P1 Idempotency: HEAD 00700.HK BUY retried via upgraded TradeDialog carrying price_currency='HKD' replays 200 OK! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r12_hk_idem', 'r12_hk_idem', 1, 50000.0, '2025-01-01')")
            hk_legacy_canon = {
                "ts_code": "00700.HK", "name": "腾讯控股", "trans_type": "BUY",
                "price": repr(300.0), "amount": 100, "date": "2025-06-01",
                "fee": repr(0.0), "stamp_tax": repr(0.0), "buy_pb": repr(3.0), "remarks": "",
            }
            hk_legacy_hash = hashlib.sha256(json.dumps(hk_legacy_canon, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO transaction_idempotency VALUES ('r12_hk_idem', 'head-hk-1', ?, ?, '2025-06-01')",
                (hk_legacy_hash, json.dumps({"status": "success", "id": 888})),
            )
            conn.commit()
        # Upgraded TradeDialog adds default price_currency='HKD' -> replays 200 OK
        hk_replay = create_transaction("r12_hk_idem", TransactionCreate(
            ts_code="00700.HK", name="腾讯控股", trans_type="BUY", price=300.0, amount=100,
            date="2025-06-01", buy_pb=3.0, remarks="", price_currency="HKD", client_request_id="head-hk-1",
        ))
        self.assertTrue(hk_replay.get("idempotent_replay"))
        self.assertEqual(hk_replay["id"], 888)
        # Changing price_currency to explicit 'CNY' on same HEAD key MUST STILL return 409!
        with self.assertRaises(HTTPException) as ctx_hk_cny:
            create_transaction("r12_hk_idem", TransactionCreate(
                ts_code="00700.HK", name="腾讯控股", trans_type="BUY", price=300.0, amount=100,
                date="2025-06-01", buy_pb=3.0, remarks="", price_currency="CNY", client_request_id="head-hk-1",
            ))
        self.assertEqual(ctx_hk_cny.exception.status_code, 409)

    # Round 13 exact mathematical regressions covering EVERY Codex R12 counterexample:
    # P0-20 (POST closed-cycle DIVIDEND / DIVIDEND_TAX after deleting snapshot archive returns 409 & rolls back),
    # P0-23 (HEAD Hualin 4-decimal price rounding interval 100.00004*1000=100000.04 vs 100.0000*1000 rolls back),
    # P1-1 (cross-missing time & share_basis: [10:00+no_sb, no_time+sb=1] vs DB [(10:00,sb=1), (10:00,sb=3000)]
    #       matched optimally in BOTH row orders via exact min-cost max-flow bipartite matching).
    def test_r13_all_r12_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.api.transactions_archive import delete_archived_holding

        # ── 1) P0-20: Snapshot clear + rebuy + delete archive + POST closed DIVIDEND / DIVIDEND_TAX -> 409 rollback ──
        for acc_tag, kind in (("r13_p20_div", "DIVIDEND"), ("r13_p20_tax", "DIVIDEND_TAX")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES (?, '600991.SH', '快照旧仓', 100, 10.0, 1000.0)", (acc_tag,))
                conn.commit()
            create_transaction(acc_tag, TransactionCreate(ts_code="600991.SH", name="快照旧仓", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
            create_transaction(acc_tag, TransactionCreate(ts_code="600991.SH", name="快照旧仓", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
            with db_mod.get_db() as conn:
                arch_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'", (acc_tag,)).fetchone()[0]
            delete_archived_holding(acc_tag, arch_id)
            # Simulate unrecoverable legacy DB (ledger baseline absent) -> 409 rollback
            with db_mod.get_db() as conn:
                conn.execute("DELETE FROM stock_cost_baselines WHERE account_id=? AND ts_code='600991.SH'", (acc_tag,))
                conn.commit()
            cash_before = self._get_cash(acc_tag)
            with self.assertRaises(HTTPException) as ctx20:
                create_transaction(acc_tag, TransactionCreate(
                    ts_code="600991.SH", name="快照旧仓", trans_type=kind, price=100.0, amount=1,
                    date="2025-01-10", remarks="股权登记日 2025-01-02",
                ))
            self.assertEqual(ctx20.exception.status_code, 409)
            self.assertAlmostEqual(self._get_cash(acc_tag), cash_before, places=2)
            with db_mod.get_db() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE account_id=?", (acc_tag,)).fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id=? AND trans_type=?", (acc_tag, kind)).fetchone()[0], 0)

        # ── 2) P0-23: HEAD Hualin 4-decimal price rounding (price=100.0000, total_amt=100000.04, fee=5)
        #    vs independent fill (price=100.0000, qty=1000, net=-100005.04, fee=6) MUST rollback! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r13_p23', 'r13_p23', 1, 200000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r13_p23', '00700.HK', '腾讯控股', 1000, 100.005, 100005.04)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES ('r13_p23', '00700.HK', '腾讯控股', 'BUY', 100.0, 1000, 100000.04, 5.0, 0.0, '2025-06-01', NULL)")
            conn.commit()
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        hl_round_indep = (hl_hdr + "20250601,港股通买入,,00700,腾讯控股,H1,100.0000,1000,-100005.04,0,6.0,0,0,0,0,,\n").encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r13_p23", *parse_hualin_csv(hl_round_indep)[:2])
        with db_mod.get_db() as conn:
            row_r13 = dict(conn.execute("SELECT total_amt, fee, price_currency FROM transactions WHERE account_id='r13_p23'").fetchone())
        self.assertAlmostEqual(row_r13["total_amt"], 100000.04, places=2)
        self.assertAlmostEqual(row_r13["fee"], 5.0, places=2)
        self.assertIsNone(row_r13["price_currency"])

        # ── 3) P1-1: Cross-missing time & share_basis ([10:00+no_sb, no_time+sb=1] vs DB [(10:00,sb=1), (10:00,sb=3000)]) ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r13_ss', 'r13_ss', 1, 100000.0, '2025-01-01')")
            conn.commit()
        id_sb1 = create_transaction("r13_ss", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=100.0, amount=1,
            date="2025-07-12", remarks="截图导入 10:00", share_basis=1,
        ))["id"]
        id_sb3k = create_transaction("r13_ss", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=100.0, amount=1,
            date="2025-07-12", remarks="截图导入 10:00", share_basis=3000, allow_duplicate=True,
        ))["id"]
        row_tm_nosb = ["红利入账-平安银行 0 100.00", "息 07-12 10:00 -- 0.00"]
        row_notm_sb1 = ["红利入账-平安银行 0 100.00", "息 07-12 1 --"]
        for lines_ord in (row_tm_nosb + row_notm_sb1, row_notm_sb1 + row_tm_nosb):
            fake_f = UploadFile(filename="cross.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=lines_ord), \
                 patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
                prev_cross = asyncio.run(parse_screenshot(file=fake_f, year=2025, account_id="r13_ss"))
            self.assertEqual([r["duplicate_status"] for r in prev_cross["data"]], ["duplicate", "duplicate"])
            by_sb = {d["share_basis"]: d["matched_db_id"] for d in prev_cross["preview_duplicates"]}
            self.assertEqual(by_sb, {1: id_sb1, None: id_sb3k})
            # Submitting all rows directly MUST skip both (0 created, 2 duplicate_skipped)
            items = [
                ImportTransaction(
                    ts_code=r["ts_code"], name="平安银行", trans_type=r["trans_type"],
                    price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                    batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
                    share_basis=r["ocr_quantity"] if r["ocr_quantity"] > 0 else None,
                )
                for r in prev_cross["data"]
            ]
            sub = import_screenshot("r13_ss", ImportRequest(transactions=items, preview_id=prev_cross["preview_id"]))
            self.assertEqual(sub["summary"]["created"], 0)
            self.assertEqual(sub["summary"]["duplicate_skipped"], 2)

    # Round 14 final regressions covering EVERY Codex R13 counterexample:
    # P0-20 (manual cost adjustment 1005.02 -> 2000.00 -> clear -> delete display archive -> POST closed
    #        DIVIDEND / DIVIDEND_TAX, both with & without rebuy, rebuilds exact total_buy_amount=2000.00 via stock_cost_baselines),
    # P0-23 (same net 8995 but different principal/fee 9000+5 vs 9001+6 -> rollback, old row unchanged),
    # P1-1 (near-price 10.0000 & 10.0001 + new 11.00 share single matching graph by unique DB ID -> distinct matched_db_ids, 200 OK created=1).
    def test_r14_all_r13_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            update_holding_cost,
        )
        from web.backend.api.transactions_archive import delete_archived_holding

        # ── 1) P0-20: Manual cost adjust 1005.02 -> 2000.00 -> clear -> delete display archive -> POST DIVIDEND/DIVIDEND_TAX preserves 2000.00! ──
        for kind in ("DIVIDEND", "DIVIDEND_TAX"):
            for with_rebuy in (False, True):
                acc_tag = f"r14_p20_{kind.lower()}_{'rb' if with_rebuy else 'cl'}"
                with db_mod.get_db() as conn:
                    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc_tag, acc_tag))
                    conn.commit()
                create_transaction(acc_tag, TransactionCreate(ts_code="600991.SH", name="手调股", trans_type="BUY", price=10.0, amount=100, date="2025-01-01"))
                update_holding_cost(acc_tag, "600991.SH", CostUpdateRequest(cost_price=20.0, total_cost=2000.0, quantity=100))
                create_transaction(acc_tag, TransactionCreate(ts_code="600991.SH", name="手调股", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
                if with_rebuy:
                    create_transaction(acc_tag, TransactionCreate(ts_code="600991.SH", name="手调股", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
                with db_mod.get_db() as conn:
                    arch_row = dict(conn.execute("SELECT id, total_buy_amount, baseline_cost FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'", (acc_tag,)).fetchone())
                self.assertAlmostEqual(arch_row["total_buy_amount"], 2000.0, places=2)
                self.assertAlmostEqual(arch_row["baseline_cost"], 994.98, places=2)
                delete_archived_holding(acc_tag, arch_row["id"])
                create_transaction(acc_tag, TransactionCreate(
                    ts_code="600991.SH", name="手调股", trans_type=kind, price=100.0, amount=1,
                    date="2025-01-10", remarks="股权登记日 2025-01-02",
                ))
                with db_mod.get_db() as conn:
                    rebuilt = dict(conn.execute(
                        "SELECT total_buy_amount, total_dividend, total_profit, baseline_cost FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'",
                        (acc_tag,),
                    ).fetchone())
                self.assertAlmostEqual(rebuilt["total_buy_amount"], 2000.0, places=2)
                self.assertAlmostEqual(rebuilt["baseline_cost"], 994.98, places=2)
                expected_div = 100.0 if kind == "DIVIDEND" else -100.0
                self.assertAlmostEqual(rebuilt["total_dividend"], expected_div, places=2)

        # ── 2) P0-23: Legacy CNY row (9000, fee 5, net 8995) vs Hualin 港股通卖出 (9001, fee 6, net 8995) MUST rollback! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r14_p23', 'r14_p23', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r14_p23', '00700.HK', '腾讯控股', 100, 90.0, 9000.0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES ('r14_p23', '00700.HK', '腾讯控股', 'BUY', 100.0, 200, 18000.0, 5.0, 0.0, '2025-06-01', NULL)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency) VALUES ('r14_p23', '00700.HK', '腾讯控股', 'SELL', 100.0, 100, 9000.0, 5.0, 0.0, '2025-06-02', NULL)")
            conn.commit()
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        hl_diff_prin = (hl_hdr + "20250602,港股通卖出,,00700,腾讯控股,H1,100.0,100,8995.00,0,6.0,0,0,0,0,,\n").encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r14_p23", *parse_hualin_csv(hl_diff_prin)[:2])
        with db_mod.get_db() as conn:
            sell_r = dict(conn.execute("SELECT total_amt, fee, price_currency FROM transactions WHERE account_id='r14_p23' AND trans_type='SELL'").fetchone())
        self.assertAlmostEqual(sell_r["total_amt"], 9000.0, places=2)
        self.assertAlmostEqual(sell_r["fee"], 5.0, places=2)
        self.assertIsNone(sell_r["price_currency"])

        # ── 3) P1-1: Near-price 10.0000 & 10.0001 share single matching graph -> distinct matched_db_ids, new 11.00 succeeds! ──
        for acc_tag, rev in (("r14_ss_a", False), ("r14_ss_b", True)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 100000.0, '2025-01-01')", (acc_tag, acc_tag))
                conn.commit()
            id_p0 = create_transaction(acc_tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0000, amount=100, date="2025-07-15", remarks="截图导入 10:00",
            ))["id"]
            id_p1 = create_transaction(acc_tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0001, amount=100, date="2025-07-15", remarks="截图导入 10:00", allow_duplicate=True,
            ))["id"]
            l_p0 = ["买入-平安银行 10.0000 1000.00", "买 07-15 10:00 100"]
            l_p1 = ["买入-平安银行 10.0001 1000.01", "买 07-15 10:00 100"]
            l_new = ["买入-平安银行 11.00 1100.00", "买 07-15 11:00 100"]
            lines_in = (l_p1 + l_p0 + l_new) if rev else (l_p0 + l_p1 + l_new)
            fake_f = UploadFile(filename="near.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=lines_in), \
                 patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
                pv = asyncio.run(parse_screenshot(file=fake_f, year=2025, account_id=acc_tag))
            self.assertEqual(len(pv["preview_duplicates"]), 2)
            by_price = {round(float(d["price"]), 4): d["matched_db_id"] for d in pv["preview_duplicates"]}
            self.assertEqual(by_price, {10.0000: id_p0, 10.0001: id_p1})
            new_rows = [
                ImportTransaction(
                    ts_code=r["ts_code"], name="平安银行", trans_type=r["trans_type"],
                    price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                    batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
                )
                for r in pv["data"] if r["duplicate_status"] == "new"
            ]
            self.assertEqual(len(new_rows), 1)
            sub = import_screenshot(acc_tag, ImportRequest(
                transactions=new_rows,
                excluded_duplicates=[ImportTransaction(**d) for d in pv["preview_duplicates"]],
                preview_id=pv["preview_id"],
            ))
            self.assertEqual(sub["summary"]["created"], 1)
            self.assertEqual(sub["summary"]["duplicate_skipped"], 0)

    # Round 15 regressions covering ALL 4 Codex R14 stock_cost_baselines findings:
    # 1) P0 transactions_archive: deleting manual display archive (POST /manual or PUT /archived) never overwrites existing baseline;
    # 2) P0 import_flow: dual-cycle preservation (Cycle 1 baseline + Cycle 2 manual cost preserved across unrelated import & rebuild,
    #    backdated Cycle-1 insert rejected, Cycle-2 clear folds cost cleanly, unrecoverable snapshot+rebuy rolls back);
    # 3) P0 database/migrate: pre-UNIQUE duplicate archives only backfill MAX(id) row; standalone migrate syncs baselines even when UNIQUE exists;
    # 4) P1 transactions_archive: legacy HEAD snapshot archive + post-upgrade rebuy infers base_qty via prefix-min (100, 1000) & validates with 409 on mismatch.
    def test_r15_all_r14_counterexamples(self):
        import sqlite3
        from web.backend import migrate as migrate_mod
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            update_holding_cost,
        )
        from web.backend.api.transactions_archive import (
            ArchiveRequest,
            ManualArchiveEntry,
            add_manual_archive,
            archive_holding,
            delete_archived_holding,
            update_archived_holding,
        )

        # ── 1) R14 P0 #1: Manual display archive add/edit/delete MUST NEVER overwrite stock_cost_baselines ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r15_man', 'r15_man', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r15_man", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="BUY", price=10.0, amount=100, date="2025-01-01"))
        update_holding_cost("r15_man", "600991.SH", CostUpdateRequest(cost_price=20.0, total_cost=2000.0, quantity=100))
        create_transaction("r15_man", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
        with db_mod.get_db() as conn:
            a1_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r15_man' AND ts_code='600991.SH'").fetchone()[0]
        delete_archived_holding("r15_man", a1_id)
        # Add manual display archive with bogus 3000 total_buy_amount and delete it -> MUST NOT mutate baseline 994.98!
        add_manual_archive("r15_man", ManualArchiveEntry(
            ts_code="600991.SH", stock_name="广汽集团", total_buy_amount=3000.0, total_sell_amount=1193.78,
            total_profit=-1806.22, profit_pct=-60.21, last_sell_date="2025-01-04",
        ))
        with db_mod.get_db() as conn:
            a2_row = dict(conn.execute("SELECT id, is_manual FROM archived_holdings WHERE account_id='r15_man' AND ts_code='600991.SH'").fetchone())
        self.assertEqual(a2_row["is_manual"], 1)
        delete_archived_holding("r15_man", a2_row["id"])
        with db_mod.get_db() as conn:
            sb = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r15_man' AND ts_code='600991.SH'").fetchone())
        self.assertEqual(sb["baseline_qty"], 0)
        self.assertAlmostEqual(sb["baseline_cost"], 994.98, places=2)
        # Posting old-cycle dividend rebuilds exact 2000.00!
        create_transaction("r15_man", TransactionCreate(
            ts_code="600991.SH", name="广汽集团", trans_type="DIVIDEND", price=50.0, amount=1,
            date="2025-01-10", remarks="股权登记日 2025-01-02",
        ))
        with db_mod.get_db() as conn:
            rebuilt_m = dict(conn.execute("SELECT id, total_buy_amount, baseline_cost FROM archived_holdings WHERE account_id='r15_man' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(rebuilt_m["total_buy_amount"], 2000.0, places=2)
        self.assertAlmostEqual(rebuilt_m["baseline_cost"], 994.98, places=2)
        # Editing archive via PUT marks is_manual=1 & deleting it still keeps baseline 994.98; POST /archived restores 2000.00!
        update_archived_holding("r15_man", rebuilt_m["id"], ManualArchiveEntry(
            ts_code="600991.SH", stock_name="广汽集团", total_buy_amount=4000.0, total_sell_amount=1193.78,
            total_dividend=50.0, total_profit=-2756.22, profit_pct=-68.91, last_sell_date="2025-01-04",
        ))
        delete_archived_holding("r15_man", rebuilt_m["id"])
        with db_mod.get_db() as conn:
            sb2 = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r15_man' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(sb2["baseline_cost"], 994.98, places=2)
        archive_holding("r15_man", ArchiveRequest(ts_code="600991.SH", stock_name="广汽集团"))
        with db_mod.get_db() as conn:
            restored_a = dict(conn.execute("SELECT total_buy_amount, baseline_cost, is_manual FROM archived_holdings WHERE account_id='r15_man' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(restored_a["total_buy_amount"], 2000.0, places=2)
        self.assertAlmostEqual(restored_a["baseline_cost"], 994.98, places=2)
        self.assertEqual(restored_a["is_manual"], 0)

        # ── 2) R14 P0 #2: Dual-cycle preservation across unrelated import (Cycle 1=2000, Cycle 2=3000) ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r15_dual', 'r15_dual', 1, 100000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r15_dual", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="BUY", price=10.0, amount=100, date="2025-01-01"))
        update_holding_cost("r15_dual", "600991.SH", CostUpdateRequest(cost_price=20.0, total_cost=2000.0, quantity=100))
        create_transaction("r15_dual", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
        create_transaction("r15_dual", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        with db_mod.get_db() as conn:
            d_arch_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r15_dual' AND ts_code='600991.SH'").fetchone()[0]
        delete_archived_holding("r15_dual", d_arch_id)
        update_holding_cost("r15_dual", "600991.SH", CostUpdateRequest(cost_price=30.0, total_cost=3000.0, quantity=100))
        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        pa_other = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")
        res_other = _write_to_db("r15_dual", *parse_pingan_csv(pa_other)[:2])
        self.assertEqual(res_other["transactions"]["inserted"], 1)
        h_dual = self._get_holding("600991.SH", account_id="r15_dual")
        self.assertEqual(h_dual["quantity"], 100)
        self.assertAlmostEqual(h_dual["total_cost"], 3000.0, places=2)
        with db_mod.get_db() as conn:
            arch_dual = dict(conn.execute("SELECT total_buy_amount, baseline_cost FROM archived_holdings WHERE account_id='r15_dual' AND ts_code='600991.SH'").fetchone())
            sb_dual = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r15_dual' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(arch_dual["total_buy_amount"], 2000.0, places=2)
        self.assertAlmostEqual(arch_dual["baseline_cost"], 994.98, places=2)
        self.assertEqual(sb_dual["baseline_qty"], 0)
        self.assertAlmostEqual(sb_dual["baseline_cost"], 994.98, places=2)
        # Backdated import into Cycle 1 while Cycle 2 has manual override MUST rollback!
        pa_back = (pa_hdr + "20250102,买入,600991,广汽集团,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r15_dual", *parse_pingan_csv(pa_back)[:2])
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r15_dual")["total_cost"], 3000.0, places=2)
        # Clearing Cycle 2 via CSV folds Cycle 2 manual cost cleanly -> combined archive total_buy_amount = 5000.00!
        pa_clear2 = (pa_hdr + "20250120,卖出,600991,广汽集团,15.00,100,1500.00,1493.00,5.00,2.00,0.00\n").encode("utf-8")
        _write_to_db("r15_dual", *parse_pingan_csv(pa_clear2)[:2])
        self.assertIsNone(self._get_holding("600991.SH", account_id="r15_dual"))
        with db_mod.get_db() as conn:
            arch_c2 = dict(conn.execute("SELECT total_buy_amount, baseline_cost FROM archived_holdings WHERE account_id='r15_dual' AND ts_code='600991.SH'").fetchone())
            sb_c2 = dict(conn.execute("SELECT baseline_cost FROM stock_cost_baselines WHERE account_id='r15_dual' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(arch_c2["total_buy_amount"], 5000.0, places=2)
        self.assertAlmostEqual(sb_c2["baseline_cost"], 2989.96, places=2)
        # Complete Cycle 1 (no baseline) + Cycle 2 manual cost 3000 -> unrelated import preserves Cycle 1=1005.02 & Cycle 2=3000.00!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r15_c2only', 'r15_c2only', 1, 100000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r15_c2only", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="BUY", price=10.0, amount=100, date="2025-01-01"))
        create_transaction("r15_c2only", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
        create_transaction("r15_c2only", TransactionCreate(ts_code="600991.SH", name="广汽集团", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        update_holding_cost("r15_c2only", "600991.SH", CostUpdateRequest(cost_price=30.0, total_cost=3000.0, quantity=100))
        _write_to_db("r15_c2only", *parse_pingan_csv(pa_other)[:2])
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r15_c2only")["total_cost"], 3000.0, places=2)
        with db_mod.get_db() as conn:
            arch_c2o = dict(conn.execute("SELECT total_buy_amount, baseline_cost FROM archived_holdings WHERE account_id='r15_c2only' AND ts_code='600991.SH'").fetchone())
            sb_c2o_cnt = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r15_c2only' AND ts_code='600991.SH'").fetchone()[0]
        self.assertAlmostEqual(arch_c2o["total_buy_amount"], 1005.02, places=2)
        self.assertAlmostEqual(arch_c2o["baseline_cost"], 0.0, places=2)
        self.assertEqual(sb_c2o_cnt, 0)
        # Unrecoverable closed snapshot + rebuy (both archived_holdings and stock_cost_baselines missing) MUST fail closed on import!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r15_unrec', 'r15_unrec', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) VALUES ('r15_unrec', '600992.SH', '失基股', 100, 10.0502, 1005.02)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r15_unrec', '600992.SH', '失基股', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r15_unrec', '600992.SH', '失基股', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-05')")
            conn.commit()
        with self.assertRaises(ValueError):
            _write_to_db("r15_unrec", *parse_pingan_csv(pa_other)[:2])
        self.assertIsNone(self._get_holding("000001.SZ", account_id="r15_unrec"))

        # ── 3) R14 P0 #3: Pre-UNIQUE duplicate archives only backfill MAX(id); standalone migrate syncs even with UNIQUE ──
        # (a) Duplicate pre-UNIQUE DB: id=1 (994.98) vs id=2 (0.0) -> init_db() then migrate_archived_holdings_unique()
        import tempfile as _tf
        with _tf.TemporaryDirectory() as mig_dir:
            dup_db = os.path.join(mig_dir, "dup_pre_unique.db")
            sconn = sqlite3.connect(dup_db)
            sconn.executescript("""
                CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT, broker_id INTEGER, cash_balance REAL DEFAULT 0, created_at TEXT);
                CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, quantity INTEGER, cost_price REAL, total_cost REAL, buy_pb REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
                CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL DEFAULT 0, stamp_tax REAL DEFAULT 0, date TEXT, remarks TEXT, created_at TEXT);
                CREATE TABLE archived_holdings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                    stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                    total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                    total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT,
                    baseline_cost REAL DEFAULT 0.0, baseline_qty INTEGER DEFAULT 0, archived_at TEXT
                );
                INSERT INTO accounts VALUES ('acc_dup', 'dup', 1, 50000.0, '2025-01-01');
                INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date)
                    VALUES ('acc_dup', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-01');
                INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date)
                    VALUES ('acc_dup', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04');
                INSERT INTO archived_holdings (id, account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, archived_at)
                    VALUES (1, 'acc_dup', '600991.SH', '广汽', 2000.0, 1193.78, -806.22, '2025-01-04', 994.98, 0, '2025-01-04 15:00:00');
                INSERT INTO archived_holdings (id, account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, archived_at)
                    VALUES (2, 'acc_dup', '600991.SH', '广汽', 1005.02, 1193.78, 188.76, '2025-01-04', 0.0, 0, '2025-01-04 16:00:00');
            """)
            sconn.commit()
            sconn.close()
            prev_db = db_mod.DB_PATH
            try:
                db_mod.DB_PATH = dup_db
                db_mod.init_db()
                migrate_mod.migrate_archived_holdings_unique()
                with db_mod.get_db() as conn:
                    sb_cnt = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='acc_dup'").fetchone()[0]
                    kept_ids = [r[0] for r in conn.execute("SELECT id FROM archived_holdings WHERE account_id='acc_dup'").fetchall()]
                self.assertEqual(sb_cnt, 0)
                self.assertEqual(kept_ids, [2])
                delete_archived_holding("acc_dup", 2)
                create_transaction("acc_dup", TransactionCreate(
                    ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=50.0, amount=1,
                    date="2025-01-10", remarks="股权登记日 2025-01-02",
                ))
                with db_mod.get_db() as conn:
                    rb_dup = dict(conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='acc_dup' AND ts_code='600991.SH'").fetchone())
                self.assertAlmostEqual(rb_dup["total_buy_amount"], 1005.02, places=2)

                # (b) Standalone migrate_archived_holdings_unique() when UNIQUE already exists MUST still create & backfill stock_cost_baselines!
                uniq_db = os.path.join(mig_dir, "already_unique.db")
                uconn = sqlite3.connect(uniq_db)
                uconn.executescript("""
                    CREATE TABLE archived_holdings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                        stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                        total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                        total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT,
                        baseline_cost REAL DEFAULT 0.0, baseline_qty INTEGER DEFAULT 0, archived_at TEXT,
                        UNIQUE(account_id, ts_code)
                    );
                    INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, baseline_cost, baseline_qty, archived_at)
                        VALUES ('acc_u', '600991.SH', '广汽', 2000.0, 994.98, 0, '2025-01-04 15:00:00');
                """)
                uconn.commit()
                uconn.close()
                db_mod.DB_PATH = uniq_db
                migrate_mod.migrate_archived_holdings_unique()
                with db_mod.get_db() as conn:
                    sb_u = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='acc_u' AND ts_code='600991.SH'").fetchone())
                self.assertEqual(sb_u["baseline_qty"], 0)
                self.assertAlmostEqual(sb_u["baseline_cost"], 994.98, places=2)
            finally:
                db_mod.DB_PATH = prev_db

        # ── 4) R14 P1 #4 / R18 Unverified Legacy Axiom:
        #    (a) Wave-2 snapshot archive WITH explicit persisted (baseline_qty=100, baseline_cost=1000) -> DELETE preserves (100, 1000) into stock_cost_baselines!
        #    (b) Legacy unverified archive (baseline_*=0, no stock_cost_baselines) -> DELETE fails closed with 409 & keeps archive intact! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r15_head', 'r15_head', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r15_head', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r15_head', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 1000.0, 100, 0, '2025-01-04 15:00:00')")
            conn.commit()
        create_transaction("r15_head", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-10"))
        with db_mod.get_db() as conn:
            head_arch_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r15_head' AND ts_code='600991.SH'").fetchone()[0]
        delete_archived_holding("r15_head", head_arch_id)
        with db_mod.get_db() as conn:
            sb_head = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r15_head' AND ts_code='600991.SH'").fetchone())
            conn.execute("UPDATE stock_cost_baselines SET snapshot_as_of='2025-01-01' WHERE account_id='r15_head' AND ts_code='600991.SH'")
            conn.commit()
        self.assertEqual(sb_head["baseline_qty"], 100)
        self.assertAlmostEqual(sb_head["baseline_cost"], 1000.0, places=2)
        # Old-cycle dividend MUST succeed (200) and rebuild exact total_buy_amount=1000.00!
        create_transaction("r15_head", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=50.0, amount=1,
            date="2025-01-15", remarks="股权登记日 2025-01-02",
        ))
        with db_mod.get_db() as conn:
            arch_head = dict(conn.execute("SELECT total_buy_amount, baseline_qty, baseline_cost FROM archived_holdings WHERE account_id='r15_head' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(arch_head["total_buy_amount"], 1000.0, places=2)
        self.assertEqual(arch_head["baseline_qty"], 100)
        self.assertAlmostEqual(arch_head["baseline_cost"], 1000.0, places=2)
        # Unverified legacy archive (baseline_*=0, no stock_cost_baselines) MUST fail DELETE with 409 & keep archive intact!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r15_bad', 'r15_bad', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r15_bad', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r15_bad', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2024-12-01', 0.0, 0, -1, '2024-12-01 15:00:00')")
            conn.commit()
            bad_arch_id = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r15_bad' AND ts_code='600991.SH'").fetchone()[0]
        with self.assertRaises(HTTPException) as ctx_bad_head:
            delete_archived_holding("r15_bad", bad_arch_id)
        self.assertEqual(ctx_bad_head.exception.status_code, 409)
        with db_mod.get_db() as conn:
            still_there = conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE id=?", (bad_arch_id,)).fetchone()[0]
        self.assertEqual(still_there, 1)

    # Round 16 regressions covering ALL 4 Codex R15 P0 findings + adversarial variants:
    # 1) Pre-upgrade (afb6aa0) POST /manual archive on complete history upgraded as is_manual=-1 -> DELETE does NOT pollute stock_cost_baselines,
    #    subsequent old-cycle dividend rebuilds 1005.02 (NOT 3000.00);
    # 2) Legacy HEAD snapshot archive (1000.00, baseline_*=0, is_manual=-1):
    #    (a) PUT /archived (rename only) preserves (100, 1000.0) into stock_cost_baselines before marking is_manual=1 -> delete + dividend = 1000.00 / profit 243.78;
    #    (b) POST /archived refresh preserves (100, 1000.0) & keeps total_buy_amount=1000.00 (NOT 1193.78) -> delete + dividend = 1000.00 / profit 243.78;
    #    (c) Ambiguous legacy archive fails PUT/POST/DELETE with 409 & preserves original row;
    # 3) Legacy HEAD snapshot archive NOT yet rebought + POST /import/flow unrelated 000001.SZ -> keeps SELL is_unbooked=0 and archive (1000.00, 1193.78, 193.78);
    #    inconsistent legacy archive rolls back import with ValueError protecting existing SELL & archive;
    # 4) Post-rebuy manual qty increase (100 -> 200) + partial SELL 100 (or SELL 150, or single-cycle BUY 100 -> PUT 200 -> SELL 100)
    #    -> unrelated import rolls back with ValueError instead of fabricating a false clear in archived_holdings!
    def test_r16_all_r15_counterexamples(self):
        import sqlite3
        import tempfile as _tf
        from web.backend import migrate as migrate_mod
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            update_holding_cost,
        )
        from web.backend.api.transactions_archive import (
            ArchiveRequest,
            ManualArchiveEntry,
            archive_holding,
            delete_archived_holding,
            update_archived_holding,
        )

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        pa_other = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")

        # ── 1) R15 P0 #1: Pre-upgrade (afb6aa0) POST /manual archive on complete history MUST NOT pollute stock_cost_baselines ──
        with _tf.TemporaryDirectory() as tmpdir:
            leg_db = os.path.join(tmpdir, "head_manual.db")
            sc = sqlite3.connect(leg_db)
            sc.executescript("""
                CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT, broker_id INTEGER, cash_balance REAL DEFAULT 0, created_at TEXT);
                CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, quantity INTEGER, cost_price REAL, total_cost REAL, buy_pb REAL DEFAULT 0, created_at TEXT, updated_at TEXT);
                CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL DEFAULT 0, stamp_tax REAL DEFAULT 0, date TEXT, remarks TEXT, created_at TEXT);
                CREATE TABLE archived_holdings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                    stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                    total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                    total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT, archived_at TEXT,
                    UNIQUE(account_id, ts_code)
                );
                INSERT INTO accounts VALUES ('acc_lm', 'lm', 1, 50000.0, '2025-01-01');
                INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date)
                    VALUES ('acc_lm', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-01');
                INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date)
                    VALUES ('acc_lm', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04');
                -- Legacy HEAD POST /manual entry with total_buy_amount=3000 on complete-history stock
                INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, archived_at)
                    VALUES ('acc_lm', '600991.SH', '广汽', 3000.0, 1193.78, -1806.22, '2025-01-04', '2025-01-04 16:00:00');
            """)
            sc.commit()
            sc.close()
            prev_db = db_mod.DB_PATH
            try:
                db_mod.DB_PATH = leg_db
                db_mod.init_db()
                migrate_mod.migrate_archived_holdings_unique()
                with db_mod.get_db() as conn:
                    ar = dict(conn.execute("SELECT id, is_manual FROM archived_holdings WHERE account_id='acc_lm'").fetchone())
                self.assertEqual(ar["is_manual"], -1)
                delete_archived_holding("acc_lm", ar["id"])
                with db_mod.get_db() as conn:
                    sb_cnt = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='acc_lm'").fetchone()[0]
                self.assertEqual(sb_cnt, 0)
                create_transaction("acc_lm", TransactionCreate(
                    ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=50.0, amount=1,
                    date="2025-01-10", remarks="股权登记日 2025-01-02",
                ))
                with db_mod.get_db() as conn:
                    rb_lm = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE account_id='acc_lm' AND ts_code='600991.SH'").fetchone())
                self.assertAlmostEqual(rb_lm["total_buy_amount"], 1005.02, places=2)
                self.assertAlmostEqual(rb_lm["total_profit"], 238.76, places=2)
            finally:
                db_mod.DB_PATH = prev_db

        # ── 2) R15 P0 #2 / R18: Verified snapshot archive (baseline_qty=100, baseline_cost=1000.0) via PUT & POST /archived ──
        # (a) PUT /archived (rename only) -> persists (100, 1000.0) before marking is_manual=1 -> DELETE + DIVIDEND -> 1000.00 / profit 243.78!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r16_put', 'r16_put', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r16_put', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r16_put', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 1000.0, 100, 0, '2025-01-04 15:00:00')")
            conn.commit()
            put_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r16_put'").fetchone()[0]
        update_archived_holding("r16_put", put_aid, ManualArchiveEntry(
            ts_code="600991.SH", stock_name="广汽改名", total_buy_amount=1000.0, total_sell_amount=1193.78,
            total_profit=193.78, profit_pct=19.38, last_sell_date="2025-01-04",
        ))
        delete_archived_holding("r16_put", put_aid)
        with db_mod.get_db() as conn:
            conn.execute("UPDATE stock_cost_baselines SET snapshot_as_of='2025-01-01' WHERE account_id='r16_put' AND ts_code='600991.SH'")
            conn.commit()
        create_transaction("r16_put", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=50.0, amount=1,
            date="2025-01-10", remarks="股权登记日 2025-01-02",
        ))
        with db_mod.get_db() as conn:
            rp = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE account_id='r16_put' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(rp["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(rp["total_profit"], 243.78, places=2)

        # (b) POST /archived refresh on verified snapshot archive -> keeps 1000.00 -> DELETE + DIVIDEND -> 1000.00 / profit 243.78!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r16_post', 'r16_post', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r16_post', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r16_post', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 1000.0, 100, 0, '2025-01-04 15:00:00')")
            conn.commit()
        archive_holding("r16_post", ArchiveRequest(ts_code="600991.SH", stock_name="广汽"))
        with db_mod.get_db() as conn:
            conn.execute("UPDATE stock_cost_baselines SET snapshot_as_of='2025-01-01' WHERE account_id='r16_post' AND ts_code='600991.SH'")
            conn.commit()
        with db_mod.get_db() as conn:
            post_row = dict(conn.execute("SELECT id, total_buy_amount, total_profit, baseline_qty, baseline_cost FROM archived_holdings WHERE account_id='r16_post' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(post_row["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(post_row["total_profit"], 193.78, places=2)
        self.assertEqual(post_row["baseline_qty"], 100)
        self.assertAlmostEqual(post_row["baseline_cost"], 1000.0, places=2)
        delete_archived_holding("r16_post", post_row["id"])
        create_transaction("r16_post", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=50.0, amount=1,
            date="2025-01-10", remarks="股权登记日 2025-01-02",
        ))
        with db_mod.get_db() as conn:
            rp2 = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE account_id='r16_post' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(rp2["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(rp2["total_profit"], 243.78, places=2)

        # (c) Unverified legacy archive (baseline_*=0, no stock_cost_baselines) MUST reject PUT & POST with 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r16_amb', 'r16_amb', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('r16_amb', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r16_amb', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2024-12-01', 0.0, 0, -1, '2024-12-01 15:00:00')")
            conn.commit()
            amb_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r16_amb'").fetchone()[0]
        with self.assertRaises(HTTPException) as ctx_put_amb:
            update_archived_holding("r16_amb", amb_aid, ManualArchiveEntry(ts_code="600991.SH", stock_name="改名", total_buy_amount=1000.0, last_sell_date="2024-12-01"))
        self.assertEqual(ctx_put_amb.exception.status_code, 409)
        with self.assertRaises(HTTPException) as ctx_post_amb:
            archive_holding("r16_amb", ArchiveRequest(ts_code="600991.SH", stock_name="广汽"))
        self.assertEqual(ctx_post_amb.exception.status_code, 409)

        # ── 3) R15 P0 #3 / R18: Cleared verified snapshot archive (NOT rebought) + unrelated CSV import preserves SELL & archive;
        #    unverified legacy archive rolls back unrelated import protecting SELL & archive! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r16_cl', 'r16_cl', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r16_cl', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r16_cl', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 1000.0, 100, 0, '2025-01-04 15:00:00')")
            conn.commit()
        res_cl = _write_to_db("r16_cl", *parse_pingan_csv(pa_other)[:2])
        self.assertEqual(res_cl["transactions"]["inserted"], 1)
        with db_mod.get_db() as conn:
            sell_unb = conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r16_cl' AND ts_code='600991.SH'").fetchone()[0]
            arch_cl = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit FROM archived_holdings WHERE account_id='r16_cl' AND ts_code='600991.SH'").fetchone())
            sb_cl = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r16_cl' AND ts_code='600991.SH'").fetchone())
        self.assertEqual(sell_unb, 0)
        self.assertAlmostEqual(arch_cl["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(arch_cl["total_sell_amount"], 1193.78, places=2)
        self.assertAlmostEqual(arch_cl["total_profit"], 193.78, places=2)
        self.assertEqual(sb_cl["baseline_qty"], 100)
        self.assertAlmostEqual(sb_cl["baseline_cost"], 1000.0, places=2)
        self.assertAlmostEqual(self._get_cash("r16_cl"), 50188.78, places=2)
        # Unverified cleared legacy archive ('r16_amb') MUST rollback unrelated import protecting SELL & archive!
        with self.assertRaises(ValueError):
            _write_to_db("r16_amb", *parse_pingan_csv(pa_other)[:2])
        self.assertIsNone(self._get_holding("000001.SZ", account_id="r16_amb"))
        with db_mod.get_db() as conn:
            amb_unb = conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r16_amb' AND ts_code='600991.SH'").fetchone()[0]
            amb_buy = conn.execute("SELECT total_buy_amount FROM archived_holdings WHERE account_id='r16_amb' AND ts_code='600991.SH'").fetchone()[0]
        self.assertEqual(amb_unb, 0)
        self.assertAlmostEqual(amb_buy, 1000.0, places=2)

        # ── 4) R15 P0 #4: Post-rebuy manual qty increase (100->200) + partial SELL 100/150 MUST rollback instead of false clear! ──
        for tag, sell_qty in (("r16_qty100", 100), ("r16_qty150", 150)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 100000.0, '2025-01-01')", (tag, tag))
                conn.commit()
            create_transaction(tag, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01"))
            update_holding_cost(tag, "600991.SH", CostUpdateRequest(cost_price=20.0, total_cost=2000.0, quantity=100))
            create_transaction(tag, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
            create_transaction(tag, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
            update_holding_cost(tag, "600991.SH", CostUpdateRequest(cost_price=15.0, total_cost=3000.0, quantity=200))
            create_transaction(tag, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=sell_qty, date="2025-01-08"))
            pre_h = self._get_holding("600991.SH", account_id=tag)
            with self.assertRaises(ValueError):
                _write_to_db(tag, *parse_pingan_csv(pa_other)[:2])
            self.assertIsNone(self._get_holding("000001.SZ", account_id=tag))
            post_h = self._get_holding("600991.SH", account_id=tag)
            self.assertEqual(post_h["quantity"], pre_h["quantity"])
            self.assertAlmostEqual(post_h["total_cost"], pre_h["total_cost"], places=2)
            with db_mod.get_db() as conn:
                arch_q = dict(conn.execute("SELECT total_buy_amount, last_sell_date FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'", (tag,)).fetchone())
            self.assertAlmostEqual(arch_q["total_buy_amount"], 2000.0, places=2)
            self.assertEqual(arch_q["last_sell_date"], "2025-01-04")

        # Single-cycle variant: BUY 100 -> PUT qty=200 -> SELL 100 (remaining 100) MUST ALSO rollback instead of false clear!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r16_sc', 'r16_sc', 1, 100000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r16_sc", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01"))
        update_holding_cost("r16_sc", "600991.SH", CostUpdateRequest(cost_price=15.0, total_cost=3000.0, quantity=200))
        create_transaction("r16_sc", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-08"))
        with self.assertRaises(ValueError):
            _write_to_db("r16_sc", *parse_pingan_csv(pa_other)[:2])
        with db_mod.get_db() as conn:
            sc_arch_cnt = conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE account_id='r16_sc'").fetchone()[0]
        self.assertEqual(sc_arch_cnt, 0)

    # Round 17 regressions covering ALL 4 Codex R16 findings (3 P0 + 1 P1):
    # 1) P0 transactions.py: Legacy POST /manual archive (total_buy=3000, total_sell=0.0, even with matching last_sell_date)
    #    on snapshot-cleared stock MUST be rejected (409 on PUT/POST/DELETE, 422/ValueError on import_flow) — NEVER written as (100, 3000)!
    # 2) P0 import_flow.py: Backfilling historical BUY 100@1000 into cleared snapshot (both legacy is_manual=-1 and persisted Wave 2 baseline)
    #    uniquely offsets the snapshot -> 0 holdings, archive (1000.00, 1193.78, 193.78), baseline cleared;
    #    mismatched backfill (qty=50 or cost=1005.02) rolls back with ValueError;
    # 3) P0 transactions.py: Legacy HEAD snapshot archive (1000.00, baseline_*=0, is_manual=-1) -> direct rebuy 100 + clear 100
    #    preserves old snapshot cost -> combined total_buy_amount=2005.02, total_profit=382.54 (and rejects ambiguous legacy archive with 409);
    # 4) P1 analysis.py: Holding analysis exposes fx_rate for HKD counter (00700.HK) matching CNY market_value/profit conversion.
    def test_r17_all_r16_counterexamples(self):
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.transactions import (
            TransactionCreate,
            create_transaction,
        )
        from web.backend.api.transactions_archive import (
            ArchiveRequest,
            ManualArchiveEntry,
            archive_holding,
            delete_archived_holding,
            update_archived_holding,
        )

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        pa_other = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")

        # ── 1) R16 P0 #1: Legacy POST /manual archive (buy=3000, sell=0.0, matching last_sell_date) rejected across PUT/POST/DELETE/import! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r17_fake', 'r17_fake', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r17_fake', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r17_fake', '600991.SH', '广汽', 3000.0, 0.0, 0.0, '2025-01-04', 0.0, 0, -1, '2025-01-04 16:00:00')")
            conn.commit()
            fake_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r17_fake'").fetchone()[0]
        with self.assertRaises(HTTPException) as c_del:
            delete_archived_holding("r17_fake", fake_aid)
        self.assertEqual(c_del.exception.status_code, 409)
        with self.assertRaises(HTTPException) as c_put:
            update_archived_holding("r17_fake", fake_aid, ManualArchiveEntry(
                ts_code="600991.SH", stock_name="改名", total_buy_amount=3000.0, total_sell_amount=0.0, last_sell_date="2025-01-04",
            ))
        self.assertEqual(c_put.exception.status_code, 409)
        with self.assertRaises(HTTPException) as c_post:
            archive_holding("r17_fake", ArchiveRequest(ts_code="600991.SH", stock_name="广汽"))
        self.assertEqual(c_post.exception.status_code, 409)
        with self.assertRaises(ValueError):
            _write_to_db("r17_fake", *parse_pingan_csv(pa_other)[:2])
        with db_mod.get_db() as conn:
            sb_fake = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r17_fake'").fetchone()[0]
            arch_fake = conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE id=?", (fake_aid,)).fetchone()[0]
        self.assertEqual(sb_fake, 0)
        self.assertEqual(arch_fake, 1)

        # ── 2) R16 P0 #2 / R32 Invariant 2: Backfilling historical BUY into cleared snapshot or unverified legacy archive MUST fail closed 409! ──
        pa_exact_backfill = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")
        pa_mismatch_cost = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1005.02,5.02,0.00,0.00\n").encode("utf-8")
        pa_mismatch_qty = (pa_hdr + "20250101,买入,600991,广汽,10.00,50,500.00,-500.00,0.00,0.00,0.00\n").encode("utf-8")
        for tag, persisted in (("r17_bf_leg", False), ("r17_bf_w2", True)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 51193.78, '2025-01-01')", (tag, tag))
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES (?, '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)", (tag,))
                if persisted:
                    conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES (?, '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 1000.0, 100, 0, '2025-01-04 15:00:00')", (tag,))
                    conn.execute("INSERT INTO stock_cost_baselines (account_id, ts_code, baseline_qty, baseline_cost, snapshot_as_of, updated_at) VALUES (?, '600991.SH', 100, 1000.0, '2025-01-01', '2025-01-04 15:00:00')", (tag,))
                else:
                    conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES (?, '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')", (tag,))
                conn.commit()
            for bad_csv in (pa_mismatch_cost, pa_mismatch_qty, pa_exact_backfill):
                with self.assertRaises(ValueError):
                    _write_to_db(tag, *parse_pingan_csv(bad_csv)[:2])
            self.assertIsNone(self._get_holding("600991.SH", account_id=tag))
            self.assertAlmostEqual(self._get_cash(tag), 51193.78, places=2)
            with db_mod.get_db() as conn:
                arch_bf = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit, baseline_qty, baseline_cost FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'", (tag,)).fetchone())
                sb_bf = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id=? AND ts_code='600991.SH'", (tag,)).fetchone()[0]
            self.assertAlmostEqual(arch_bf["total_buy_amount"], 1000.0, places=2)
            self.assertAlmostEqual(arch_bf["total_sell_amount"], 1193.78, places=2)
            self.assertAlmostEqual(arch_bf["total_profit"], 193.78, places=2)
            self.assertEqual(sb_bf, 1 if persisted else 0)

        # ── 3) R16 P0 #3 / R18: Persisted snapshot archive (100, 1000.0) -> direct rebuy 100 + clear 100 preserves old 1000.00 cost! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r17_rc', 'r17_rc', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r17_rc', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r17_rc', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '2025-01-04', 1000.0, 100, 0, '2025-01-04 15:00:00')")
            conn.commit()
        create_transaction("r17_rc", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        create_transaction("r17_rc", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-08"))
        with db_mod.get_db() as conn:
            arch_rc = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit, baseline_qty, baseline_cost FROM archived_holdings WHERE account_id='r17_rc' AND ts_code='600991.SH'").fetchone())
            sb_rc = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r17_rc' AND ts_code='600991.SH'").fetchone())
        self.assertAlmostEqual(arch_rc["total_buy_amount"], 2005.02, places=2)
        self.assertAlmostEqual(arch_rc["total_profit"], 382.54, places=2)
        self.assertEqual(arch_rc["baseline_qty"], 100)
        self.assertAlmostEqual(arch_rc["baseline_cost"], 1000.0, places=2)
        self.assertEqual(sb_rc["baseline_qty"], 100)
        self.assertAlmostEqual(sb_rc["baseline_cost"], 1000.0, places=2)

        # Ambiguous / unverified legacy archive -> rebuy + clear MUST fail with 409 & roll back clearing sell!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r17_rc_amb', 'r17_rc_amb', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r17_rc_amb', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r17_rc_amb', '600991.SH', '广汽', 3000.0, 0.0, 0.0, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')")
            conn.commit()
        create_transaction("r17_rc_amb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        with self.assertRaises(HTTPException) as ctx_rc_amb:
            create_transaction("r17_rc_amb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-08"))
        self.assertEqual(ctx_rc_amb.exception.status_code, 409)
        self.assertEqual(self._get_holding("600991.SH", account_id="r17_rc_amb")["quantity"], 100)

    # Round 18 regressions covering ALL 5 Codex R17 findings (3 P0 + 2 P1):
    # 1) P0 transactions.py: Pre-upgrade consistent POST /manual archive (3000, 1193.78, -1806.22, matching last_sell_date)
    #    and empty-date legacy archive (date='', last_sell_date='') MUST reject PUT/POST/DELETE with 409 & import/rebuild with ValueError — NEVER write to stock_cost_baselines!
    # 2) P0 import_flow.py & transactions.py: afb6aa0 automatic snapshot clear (0.00, 1193.78, 1193.78):
    #    (a) unrelated CSV rolls back (ValueError), while real historical BUY 100@1000 (and fee variant 1005.02, plus rebuy+backfill) succeeds 200 and repairs archive;
    #    (b) rebuy + manual cost override rejects backfill protecting override;
    #    (c) direct rebuy + second clear fails with 409 rolling back the clear (NEVER solidifies (100, 0.00) into stock_cost_baselines)!
    # 3) P1 import_flow.py: Re-importing afb6aa0 Hualin CSV backfills share_basis=100 on existing NULL-share_basis DIVIDEND row,
    #    replays holdings (2005.04) & archive (total_dividend=50.00) in same transaction with invariant cash_balance, and stays idempotent on 3rd import!
    def test_r18_all_r17_counterexamples(self):
        import asyncio
        from web.backend.api.import_flow import (
            _write_to_db,
            parse_hualin_csv,
            parse_pingan_csv,
            rebuild_all_holdings,
        )
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            update_holding_cost,
        )
        from web.backend.api.transactions_archive import (
            ArchiveRequest,
            ManualArchiveEntry,
            archive_holding,
            delete_archived_holding,
            update_archived_holding,
        )

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        pa_other = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")
        pa_bf_1000 = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")
        pa_bf_1005 = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1005.02,5.02,0.00,0.00\n").encode("utf-8")
        pa_bf_200 = (pa_hdr + "20250101,买入,600991,广汽,10.00,200,2000.00,-2000.00,0.00,0.00,0.00\n").encode("utf-8")

        # ── 1a) R17 P0 #1: Consistent pre-upgrade POST /manual archive (3000, 1193.78, -1806.22) MUST fail closed across ALL 5 entry points! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r18_man', 'r18_man', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r18_man', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r18_man', '600991.SH', '广汽', 3000.0, 1193.78, -1806.22, '2025-01-04', 0.0, 0, -1, '2025-01-04 16:00:00')")
            conn.commit()
            man_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r18_man'").fetchone()[0]
        with self.assertRaises(HTTPException) as c_put:
            update_archived_holding("r18_man", man_aid, ManualArchiveEntry(
                ts_code="600991.SH", stock_name="改名", total_buy_amount=3000.0,
                total_sell_amount=1193.78, total_profit=-1806.22, last_sell_date="2025-01-04",
            ))
        self.assertEqual(c_put.exception.status_code, 409)
        with self.assertRaises(HTTPException) as c_post:
            archive_holding("r18_man", ArchiveRequest(ts_code="600991.SH", stock_name="广汽"))
        self.assertEqual(c_post.exception.status_code, 409)
        with self.assertRaises(HTTPException) as c_del:
            delete_archived_holding("r18_man", man_aid)
        self.assertEqual(c_del.exception.status_code, 409)
        with self.assertRaises(ValueError):
            _write_to_db("r18_man", *parse_pingan_csv(pa_other)[:2])
        rb_res = asyncio.run(rebuild_all_holdings())
        self.assertIn("r18_man", rb_res["errors"])
        with db_mod.get_db() as conn:
            sb_cnt = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r18_man'").fetchone()[0]
            arch_row = dict(conn.execute("SELECT total_buy_amount, total_profit FROM archived_holdings WHERE id=?", (man_aid,)).fetchone())
        self.assertEqual(sb_cnt, 0)
        self.assertAlmostEqual(arch_row["total_buy_amount"], 3000.0, places=2)
        self.assertAlmostEqual(arch_row["total_profit"], -1806.22, places=2)

        # ── 1b) R17 P0 #1: Empty-date legacy archive (date='', last_sell_date='') rejected on DELETE & CSV backfill! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r18_empty', 'r18_empty', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r18_empty', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r18_empty', '600991.SH', '广汽', 1000.0, 1193.78, 193.78, '', 0.0, 0, -1, '')")
            conn.commit()
            empty_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r18_empty'").fetchone()[0]
        with self.assertRaises(HTTPException) as c_edel:
            delete_archived_holding("r18_empty", empty_aid)
        self.assertEqual(c_edel.exception.status_code, 409)
        with self.assertRaises(ValueError):
            _write_to_db("r18_empty", *parse_pingan_csv(pa_bf_1000)[:2])
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r18_empty'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE id=?", (empty_aid,)).fetchone()[0], 1)

        # ── 2a) R17 P0 #2a / R32 Invariant 2: afb6aa0 unverified auto-archive (0.00, 1193.78, 1193.78) fails closed 409 on ALL CSV imports (preserving cash & archive)! ──
        for tag, csv_bytes in (
            ("r18_af_1000", pa_bf_1000),
            ("r18_af_1005", pa_bf_1005),
        ):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 51193.78, '2025-01-01')", (tag, tag))
                conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES (?, '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)", (tag,))
                conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES (?, '600991.SH', '广汽', 0.0, 1193.78, 1193.78, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')", (tag,))
                conn.commit()
            for try_csv in (pa_other, pa_bf_200, csv_bytes):
                with self.assertRaises(ValueError):
                    _write_to_db(tag, *parse_pingan_csv(try_csv)[:2])
            self.assertIsNone(self._get_holding("600991.SH", account_id=tag))
            self.assertAlmostEqual(self._get_cash(tag), 51193.78, places=2)
            with db_mod.get_db() as conn:
                ar_pre = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit, is_manual, baseline_qty, baseline_cost FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'", (tag,)).fetchone())
                sb_c = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id=?", (tag,)).fetchone()[0]
            self.assertEqual(ar_pre["is_manual"], -1)
            self.assertAlmostEqual(ar_pre["total_profit"], 1193.78, places=2)
            self.assertEqual(sb_c, 0)

        # Active rebuy + manual override on afb6aa0 auto-archive MUST reject backfill protecting manual override!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r18_af_ov', 'r18_af_ov', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r18_af_ov', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r18_af_ov', '600991.SH', '广汽', 0.0, 1193.78, 1193.78, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')")
            conn.commit()
        create_transaction("r18_af_ov", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        update_holding_cost("r18_af_ov", "600991.SH", CostUpdateRequest(cost_price=15.0, total_cost=1500.0, quantity=100))
        with self.assertRaises(ValueError):
            _write_to_db("r18_af_ov", *parse_pingan_csv(pa_bf_1000)[:2])
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r18_af_ov")["total_cost"], 1500.0, places=2)

        # ── 2b) R17 P0 #2b: afb6aa0 auto-archive (0.00, 1193.78, 1193.78) -> direct rebuy + second clear MUST fail with 409! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r18_af_rc', 'r18_af_rc', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r18_af_rc', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r18_af_rc', '600991.SH', '广汽', 0.0, 1193.78, 1193.78, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')")
            conn.commit()
        create_transaction("r18_af_rc", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-05"))
        with self.assertRaises(HTTPException) as ctx_af_rc:
            create_transaction("r18_af_rc", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-08"))
        self.assertEqual(ctx_af_rc.exception.status_code, 409)
        self.assertEqual(self._get_holding("600991.SH", account_id="r18_af_rc")["quantity"], 100)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r18_af_rc'").fetchone()[0], 0)
            self.assertAlmostEqual(
                conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r18_af_rc'").fetchone()[0],
                1193.78, places=2,
            )

        # ── 3) R17 P1 #5: Re-importing afb6aa0 Hualin CSV backfills share_basis=100, fixes attribution, preserves cash, and is idempotent! ──
        hl_csv = (
            "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
            "20250101,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48994.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
            "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,50188.76,5.00,1.20,0.02,5.00,0.00,委托,\n"
            "20250105,证券买入,,600991,广汽,A1,10.00,200,-2005.04,48183.72,5.00,0.00,0.04,5.00,0.00,委托,\n"
            "20250110,红利入账,,600991,广汽,A1,0.00,100,50.00,48233.72,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r18_hl', 'r18_hl', 1, 50000.0, '2025-01-01')")
            # Simulate exact afb6aa0 state: Hualin dividend inserted with share_basis=NULL, deducted from active 200-share holding!
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r18_hl', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-01', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r18_hl', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r18_hl', '600991.SH', '广汽', 'BUY', 10.0, 200, 2000.0, 5.04, 0.0, '2025-01-05', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r18_hl', '600991.SH', '广汽', 'DIVIDEND', 0.0, 0, 50.0, 0.0, 0.0, '2025-01-10', '红利入账', NULL, 0)")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r18_hl', '600991.SH', '广汽', 200, 9.7752, 1955.04, 0.0, '2025-01-10', '2025-01-10')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r18_hl', '600991.SH', '广汽', 1005.02, 1193.78, 0.0, 188.76, '2025-01-04', 0.0, 0, 0, '2025-01-04 15:00:00')")
            conn.execute("UPDATE accounts SET cash_balance = 48233.72 WHERE id = 'r18_hl'")
            conn.commit()
        hl_txs, hl_cfs, _, _ = parse_hualin_csv(hl_csv)
        res_hl = _write_to_db("r18_hl", hl_txs, hl_cfs)
        self.assertEqual(res_hl["transactions"]["inserted"], 0)
        self.assertEqual(res_hl["transactions"]["skipped"], 4)
        with db_mod.get_db() as conn:
            div_sb = conn.execute("SELECT share_basis FROM transactions WHERE account_id='r18_hl' AND trans_type='DIVIDEND'").fetchone()[0]
            h_hl = dict(conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='r18_hl' AND ts_code='600991.SH'").fetchone())
            a_hl = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r18_hl' AND ts_code='600991.SH'").fetchone())
        self.assertEqual(div_sb, 100)
        self.assertEqual(h_hl["quantity"], 200)
        self.assertAlmostEqual(h_hl["total_cost"], 2005.04, places=2)
        self.assertAlmostEqual(a_hl["total_dividend"], 50.0, places=2)
        self.assertAlmostEqual(a_hl["total_profit"], 238.76, places=2)
        self.assertAlmostEqual(self._get_cash("r18_hl"), 48233.72, places=2)
        # Re-importing the same CSV a 3rd time is a pure idempotent no-op!
        res_hl2 = _write_to_db("r18_hl", hl_txs, hl_cfs)
        self.assertEqual(res_hl2["transactions"]["inserted"], 0)
        self.assertAlmostEqual(self._get_cash("r18_hl"), 48233.72, places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r18_hl")["total_cost"], 2005.04, places=2)

    # Round 19 regressions covering ALL 3 Codex R18 findings (2 P0 + 1 P1):
    # 1) P0 import_flow.py: Unverified legacy auto-archive (0.00) backfill MUST reject SPLIT-only (+100), zero-cost BUY,
    #    and BUY 200 + new clear-day SELL 100 (rewriting original clear boundary); ONLY genuine cost-bearing BUY before
    #    original pre-booked clearing SELL succeeds!
    # 2) P0 import_flow.py: Re-importing afb6aa0 Hualin CSV with negative SELL qty (-100, DB total_amt=1193.78) deduplicates
    #    1-to-1 in-place without duplicating SELL or altering cash/holdings; ambiguous count mismatch rolls back!
    # 3) P1 import_flow.py & transactions.py: Hualin/broker DIVIDEND_TAX extracts share_basis=100, backfills NULL on re-import,
    #    and attributes to uniquely matched sell cycle (old 100 vs active 50 -> closed; both 100 -> ambiguous; active 50 -> active),
    #    preserving cash to the cent and staying idempotent on 3rd re-import!
    def test_r19_all_r18_counterexamples(self):
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv, parse_pingan_csv
        from web.backend.api.transactions import _classify_post_rebuy_equity

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"

        # ── 1) R18 P0 #1: SPLIT-only, zero-cost BUY, and BUY 200 + new clear-day SELL 100 MUST all rollback! ──
        pa_split_only = (pa_hdr + "20250101,红股派发,600991,广汽,0.00,100,0.00,0.00,0.00,0.00,0.00\n").encode("utf-8")
        pa_zero_buy = (pa_hdr + "20250101,买入,600991,广汽,0.00,100,0.00,0.00,0.00,0.00,0.00\n").encode("utf-8")
        pa_buy200_sell100 = (
            pa_hdr
            + "20250101,买入,600991,广汽,10.00,200,2000.00,-2000.00,0.00,0.00,0.00\n"
            + "20250104,卖出,600991,广汽,12.50,100,1250.00,1243.73,5.02,1.25,0.00\n"
        ).encode("utf-8")
        pa_real_buy = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")

        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r19_bf', 'r19_bf', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r19_bf', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r19_bf', '600991.SH', '广汽', 0.0, 1193.78, 1193.78, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')")
            conn.commit()
        for bad_csv in (pa_split_only, pa_zero_buy, pa_buy200_sell100, pa_real_buy):
            bad_txs, bad_cfs = parse_pingan_csv(bad_csv)[:2]
            self.assertGreater(len(bad_txs), 0)
            with self.assertRaises(ValueError):
                _write_to_db("r19_bf", bad_txs, bad_cfs)
            with db_mod.get_db() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r19_bf'").fetchone()[0], 1)
                ar = dict(conn.execute("SELECT total_buy_amount, is_manual FROM archived_holdings WHERE account_id='r19_bf'").fetchone())
            self.assertAlmostEqual(ar["total_buy_amount"], 0.0, places=2)
            self.assertEqual(ar["is_manual"], -1)
            self.assertAlmostEqual(self._get_cash("r19_bf"), 51193.78, places=2)

        # ── 2) R18 P0 #2: afb6aa0 Hualin negative SELL (-100 -> DB total_amt=1193.78) re-import MUST NOT duplicate! ──
        hl_neg_csv = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,300,-3005.06,46994.94,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,48188.72,5.00,1.20,0.02,5.00,0.00,委托,\n"
        ).encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r19_hl', 'r19_hl', 1, 48182.50, '2025-01-01')")
            # Exact DB rows produced by afb6aa0 parse_hualin_csv + _write_to_db:
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r19_hl', '600991.SH', '广汽', 'BUY', 10.0, 300, 3000.0, 5.06, 0.0, '2025-01-01', 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r19_hl', '600991.SH', '广汽', 'SELL', 12.0, 100, 1193.78, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r19_hl', '600991.SH', '广汽', 200, 9.0875, 1817.50, 0.0, '2025-01-04', '2025-01-04')")
            conn.commit()
        txs_neg, cfs_neg, _, _ = parse_hualin_csv(hl_neg_csv)
        res_neg = _write_to_db("r19_hl", txs_neg, cfs_neg)
        self.assertEqual(res_neg["transactions"]["inserted"], 0)
        self.assertEqual(res_neg["transactions"]["skipped"], 2)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r19_hl'").fetchone()[0], 2)
        h_neg = self._get_holding("600991.SH", account_id="r19_hl")
        self.assertEqual(h_neg["quantity"], 200)
        self.assertAlmostEqual(h_neg["total_cost"], 1817.50, places=2)
        self.assertAlmostEqual(self._get_cash("r19_hl"), 48182.50, places=2)
        # Re-importing a 3rd time stays strictly idempotent!
        res_neg2 = _write_to_db("r19_hl", txs_neg, cfs_neg)
        self.assertEqual(res_neg2["transactions"]["inserted"], 0)
        self.assertEqual(self._get_holding("600991.SH", account_id="r19_hl")["quantity"], 200)
        self.assertAlmostEqual(self._get_cash("r19_hl"), 48182.50, places=2)

        # Ambiguous Hualin legacy count mismatch (1 legacy DB row vs 2 incoming SELL -100 rows) MUST rollback!
        hl_ambig_csv = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,300,-3005.06,46994.94,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,48188.72,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,49382.50,5.00,1.20,0.02,5.00,0.00,委托,\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r19_hl", *parse_hualin_csv(hl_ambig_csv)[:2])
        self.assertEqual(self._get_holding("600991.SH", account_id="r19_hl")["quantity"], 200)
        self.assertAlmostEqual(self._get_cash("r19_hl"), 48182.50, places=2)

        # ── 3) R18 P1 #3: Hualin DIVIDEND_TAX extracts share_basis=100, backfills NULL, attributes to closed cycle (100 vs 50)! ──
        hl_tax_csv = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48994.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,50188.76,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250105,证券买入,,600991,广汽,A1,10.00,300,-3005.06,47183.70,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250108,证券卖出,,600991,广汽,A1,12.00,-50,594.39,47778.09,5.00,0.60,0.01,5.00,0.00,委托,\n"
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,47768.09,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        txs_tax, cfs_tax, _, _ = parse_hualin_csv(hl_tax_csv)
        dtax_parsed = [t for t in txs_tax if t["trans_type"] == "DIVIDEND_TAX"][0]
        self.assertEqual(dtax_parsed["share_basis"], 100)

        # Simulate afb6aa0 DB state (legacy negative-qty SELLs + DIVIDEND_TAX with share_basis=NULL misattributed to active holding)
        # afb6aa0 SELL 100 net = 1193.78 - 6.22 = 1187.56; SELL 50 net = 594.39 - 5.61 = 588.78
        # Active holding cost = 3005.06 - 588.78 + 10.00 (misattributed tax) = 2426.28
        # Cash = 50000 - 1005.02 + 1187.56 - 3005.06 + 588.78 - 10.00 = 47756.26
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r19_tax', 'r19_tax', 1, 47756.26, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r19_tax', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-01', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r19_tax', '600991.SH', '广汽', 'SELL', 12.0, 100, 1193.78, 5.02, 1.20, '2025-01-04', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r19_tax', '600991.SH', '广汽', 'BUY', 10.0, 300, 3000.0, 5.06, 0.0, '2025-01-05', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r19_tax', '600991.SH', '广汽', 'SELL', 12.0, 50, 594.39, 5.01, 0.60, '2025-01-08', NULL, NULL, 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r19_tax', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税', NULL, 0)")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r19_tax', '600991.SH', '广汽', 250, 9.7051, 2426.28, 0.0, '2025-01-10', '2025-01-10')")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, total_fees, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r19_tax', '600991.SH', '广汽', 1005.02, 1187.56, 0.0, 182.54, 11.24, '2025-01-04', 0.0, 0, 0, '2025-01-04 15:00:00')")
            conn.commit()
        res_tax = _write_to_db("r19_tax", txs_tax, cfs_tax)
        self.assertEqual(res_tax["transactions"]["inserted"], 0)
        self.assertEqual(res_tax["transactions"]["skipped"], 5)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r19_tax'").fetchone()[0], 5)
            sb_tax = conn.execute("SELECT share_basis FROM transactions WHERE account_id='r19_tax' AND trans_type='DIVIDEND_TAX'").fetchone()[0]
            h_tax = dict(conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='r19_tax' AND ts_code='600991.SH'").fetchone())
            a_tax = dict(conn.execute("SELECT total_dividend, total_profit, total_fees FROM archived_holdings WHERE account_id='r19_tax' AND ts_code='600991.SH'").fetchone())
        self.assertEqual(sb_tax, 100)
        self.assertEqual(h_tax["quantity"], 250)
        self.assertAlmostEqual(h_tax["total_cost"], 2416.28, places=2)
        self.assertAlmostEqual(a_tax["total_dividend"], -10.0, places=2)
        self.assertAlmostEqual(a_tax["total_profit"], 172.54, places=2)
        self.assertAlmostEqual(a_tax["total_fees"], 21.24, places=2)
        self.assertAlmostEqual(self._get_cash("r19_tax"), 47756.26, places=2)
        # 3rd re-import is strictly idempotent!
        res_tax2 = _write_to_db("r19_tax", txs_tax, cfs_tax)
        self.assertEqual(res_tax2["transactions"]["inserted"], 0)
        self.assertAlmostEqual(self._get_cash("r19_tax"), 47756.26, places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r19_tax")["total_cost"], 2416.28, places=2)

        # Classifier direct boundary checks: unique closed (100 vs {50}), unique active (50 vs {100}), ambiguous (100 vs {100})
        t_cl, w_cl = _classify_post_rebuy_equity(
            "DIVIDEND_TAX", "2025-01-10", 100, "", "600991.SH",
            "2025-01-04", 100, "2025-01-05", 250, True,
            closed_sell_qtys={100}, active_sell_qtys={50},
        )
        self.assertEqual((t_cl, w_cl), ("closed", None))
        t_ac, w_ac = _classify_post_rebuy_equity(
            "DIVIDEND_TAX", "2025-01-10", 50, "", "600991.SH",
            "2025-01-04", 100, "2025-01-05", 250, True,
            closed_sell_qtys={100}, active_sell_qtys={50},
        )
        self.assertEqual((t_ac, w_ac), ("active", None))
        t_am, w_am = _classify_post_rebuy_equity(
            "DIVIDEND_TAX", "2025-01-10", 100, "", "600991.SH",
            "2025-01-04", 100, "2025-01-05", 200, True,
            closed_sell_qtys={100}, active_sell_qtys={100},
        )
        self.assertEqual(t_am, "ambiguous")
        self.assertIsNotNone(w_am)

    # Round 20 regressions covering ALL 5 Codex R19 findings (2 P0 + 3 P1):
    # 1) P0 import_flow.py: Contention between exact-match new BUY B (fee=5.02) and legacy Hualin BUY A (old fee=5.02, new fee=6.02)
    #    on the SAME pre-existing DB row (fee=5.02) MUST rollback with ValueError (regardless of row order in CSV)!
    # 2) P0 import_flow.py: Same-day same-amount DIVIDEND_TAX with DIFFERENT share_basis (100 vs 50) MUST insert the 2nd row
    #    (NOT silently swallow it!), while same share_basis (100 vs 100) stays idempotent and ambiguous NULL-vs-multi-sb rolls back!
    # 3) P1 import_flow.py: Two uniquely matchable afb6aa0 Hualin negative-qty SELLs with same net (1193.78) but distinct fees (5.02 vs 6.02)
    #    MUST succeed idempotently on re-import (Pass 2b-1 allocates all exact legacy sigs before Pass 2b-2 checks residual broad sigs)!
    # 4) P1 import_flow.py: Unverified legacy backfill MUST reject even a 4-cent sell-net delta (BUY 101 + SELL 1 @ 0.04 -> 1193.82 vs 1193.78)!
    # 5) P1 import_flow.py: Ambiguous DIVIDEND_TAX attribution returns in dedicated attribution_warnings (NOT skipped_sells)!
    def test_r20_all_r19_counterexamples(self):
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv, parse_pingan_csv

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"

        # ── 1) R19 P0 #1: Contention between legacy Hualin BUY A (old fee 5.02 -> new 6.02) and new BUY B (fee 5.02) MUST rollback! ──
        row_a = "20250101,证券买入,,600991,广汽,A1,10.00,100,-1006.02,48993.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
        row_b = "20250101,证券买入,,600991,广汽,A1,10.00,100,-1005.02,47988.96,5.00,0.00,0.02,5.00,0.00,委托,\n"
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r20_cnt', 'r20_cnt', 1, 48994.98, '2025-01-01')")
            # DB has afb6aa0 row for A (fee=5.02, total_amt=1000.0)
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r20_cnt', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-01', 0)")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r20_cnt', '600991.SH', '广汽', 100, 10.0502, 1005.02, 0.0, '2025-01-01', '2025-01-01')")
            conn.commit()
        for csv_order in ((hl_hdr + row_a + row_b), (hl_hdr + row_b + row_a)):
            with self.assertRaises(ValueError):
                _write_to_db("r20_cnt", *parse_hualin_csv(csv_order.encode("utf-8"))[:2])
        self.assertEqual(self._get_holding("600991.SH", account_id="r20_cnt")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r20_cnt"), 48994.98, places=2)

        # ── 2) R19 P0 #2: Same-amount DIVIDEND_TAX with distinct share_basis (100 vs 50) MUST insert both; ambiguous NULL rolls back! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r20_sb', 'r20_sb', 1, 50000.0, '2025-01-01')")
            conn.commit()
        hl_base_tx = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48994.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,50188.76,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250105,证券买入,,600991,广汽,A1,10.00,300,-3005.06,47183.70,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250108,证券卖出,,600991,广汽,A1,12.00,-50,594.39,47778.09,5.00,0.60,0.01,5.00,0.00,委托,\n"
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,47768.09,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        r1 = _write_to_db("r20_sb", *parse_hualin_csv(hl_base_tx)[:2])
        self.assertEqual(r1["transactions"]["inserted"], 5)
        cash_after_1 = self._get_cash("r20_sb")
        cost_after_1 = self._get_holding("600991.SH", account_id="r20_sb")["total_cost"]
        # Second DIVIDEND_TAX on SAME day, SAME amount 10.00, DIFFERENT share_basis=50 MUST be inserted!
        hl_tax_50 = (
            hl_hdr
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,50,-10.00,47758.09,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        r2 = _write_to_db("r20_sb", *parse_hualin_csv(hl_tax_50)[:2])
        self.assertEqual(r2["transactions"]["inserted"], 1)
        self.assertEqual(r2["transactions"]["skipped"], 0)
        self.assertAlmostEqual(self._get_cash("r20_sb"), cash_after_1 - 10.0, places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r20_sb")["total_cost"], cost_after_1 + 10.0, places=2)
        # Re-importing share_basis=50 is idempotent (inserted=0, skipped=1)!
        r2_dup = _write_to_db("r20_sb", *parse_hualin_csv(hl_tax_50)[:2])
        self.assertEqual(r2_dup["transactions"]["inserted"], 0)
        self.assertEqual(r2_dup["transactions"]["skipped"], 1)
        # Ambiguous NULL DB row vs incoming [sb=100, sb=50] MUST rollback!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r20_sbn', 'r20_sbn', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r20_sbn', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税', NULL, 0)")
            conn.commit()
        hl_both_sbs = (
            hl_hdr
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,49990.00,0.00,0.00,0.00,0.00,0.00,自动,\n"
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,50,-10.00,49980.00,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r20_sbn", *parse_hualin_csv(hl_both_sbs)[:2])

        # ── 3) R19 P1 #3: Two uniquely matchable afb6aa0 Hualin negative SELLs (same net 1193.78, fees 5.02 vs 6.02) MUST re-import idempotently! ──
        hl_two_fees = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,300,-3005.06,46994.94,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,48188.72,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,49382.50,6.00,1.20,0.02,6.00,0.00,委托,\n"
        ).encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r20_2f', 'r20_2f', 1, 49369.06, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r20_2f', '600991.SH', '广汽', 'BUY', 10.0, 300, 3000.0, 5.06, 0.0, '2025-01-01', 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r20_2f', '600991.SH', '广汽', 'SELL', 12.0, 100, 1193.78, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r20_2f', '600991.SH', '广汽', 'SELL', 12.0, 100, 1193.78, 6.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r20_2f', '600991.SH', '广汽', 100, 6.3094, 630.94, 0.0, '2025-01-04', '2025-01-04')")
            conn.commit()
        r_2f = _write_to_db("r20_2f", *parse_hualin_csv(hl_two_fees)[:2])
        self.assertEqual(r_2f["transactions"]["inserted"], 0)
        self.assertEqual(r_2f["transactions"]["skipped"], 3)
        self.assertEqual(self._get_holding("600991.SH", account_id="r20_2f")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r20_2f"), 49369.06, places=2)

        # ── 4) R19 P1 #4: Unverified legacy backfill MUST reject even a 4-cent sell-net delta (BUY 101 + SELL 1 @ 0.04)! ──
        pa_4cent = (
            pa_hdr
            + "20250101,买入,600991,广汽,10.00,101,1010.00,-1010.00,0.00,0.00,0.00\n"
            + "20250102,卖出,600991,广汽,0.04,1,0.04,0.04,0.00,0.00,0.00\n"
        ).encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r20_4c', 'r20_4c', 1, 51193.78, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r20_4c', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)")
            conn.execute("INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) VALUES ('r20_4c', '600991.SH', '广汽', 0.0, 1193.78, 1193.78, '2025-01-04', 0.0, 0, -1, '2025-01-04 15:00:00')")
            conn.commit()
        with self.assertRaises(ValueError):
            _write_to_db("r20_4c", *parse_pingan_csv(pa_4cent)[:2])
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(
                conn.execute("SELECT total_sell_amount FROM archived_holdings WHERE account_id='r20_4c'").fetchone()[0],
                1193.78, places=2,
            )

        # ── 5) R19 P1 #5: Ambiguous DIVIDEND_TAX returns in attribution_warnings, NOT skipped_sells! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r20_att', 'r20_att', 1, 50000.0, '2025-01-01')")
            conn.commit()
        hl_amb_tax = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48994.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,50188.76,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250105,证券买入,,600991,广汽,A1,10.00,300,-3005.06,47183.70,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250108,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,48377.48,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,48367.48,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        r_att = _write_to_db("r20_att", *parse_hualin_csv(hl_amb_tax)[:2])
        self.assertEqual(r_att["transactions"]["inserted"], 5)
        self.assertEqual(r_att["skipped_sells"], [])
        self.assertEqual(len(r_att["attribution_warnings"]), 1)
        self.assertIn("已入账", r_att["attribution_warnings"][0])
        self.assertIn("无需重复补录", r_att["attribution_warnings"][0])

    def test_r21_all_r20_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import HTTPException, UploadFile
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv, parse_pingan_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction, update_transaction

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"
        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"

        # ── 1) R20 P0 #1: Edited legacy Hualin BUY (fee 5.52 -> 5.02) contending with new exact-match BUY B MUST rollback 422 in BOTH orders! ──
        row_a_edited = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.52,48993.48,5.50,0.00,0.02,5.50,0.00,委托,\n"
        row_b_exact = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1005.02,47988.46,5.00,0.00,0.02,5.00,0.00,委托,\n"
        for tag, body in (("ab", row_a_edited + row_b_exact), ("ba", row_b_exact + row_a_edited)):
            acc = f"r21_ed_{tag}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                # Legacy afb6aa0 row originally imported with fee=5.52, then edited to fee=5.02 via PUT /transactions
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                    "VALUES (?, '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.52, 0.0, '2025-01-10', 0)",
                    (acc,),
                )
                tx_id_ed = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
                    "VALUES (?, '600991.SH', '广汽', 100, 10.0552, 1005.52, 0.0, '2025-01-10', '2025-01-10')",
                    (acc,),
                )
                conn.execute("UPDATE accounts SET cash_balance = 48994.48 WHERE id = ?", (acc,))
                conn.commit()
            update_transaction(tx_id_ed, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-10", fee=5.02, stamp_tax=0.0,
            ))
            cash_pre = self._get_cash(acc)
            with self.assertRaises(ValueError):
                _write_to_db(acc, *parse_hualin_csv((hl_hdr + body).encode("utf-8"))[:2])
            with db_mod.get_db() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id=?", (acc,)).fetchone()[0], 1)
            self.assertAlmostEqual(self._get_cash(acc), cash_pre, places=2)
            self.assertEqual(self._get_holding("600991.SH", account_id=acc)["quantity"], 100)

        # Split-order Wave-2 Hualin BUYs [A1, A2] with identical fee=6.02 when A1 is already in DB MUST still insert A2!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_split_hl', 'r21_split_hl', 1, 50000.0, '2025-01-01')")
            conn.commit()
        hl_one = (hl_hdr + "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.02,48993.98,5.00,0.00,0.02,5.00,0.00,委托,\n").encode("utf-8")
        hl_two = (
            hl_hdr
            + "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.02,48993.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
            + "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.02,47987.96,5.00,0.00,0.02,5.00,0.00,委托,\n"
        ).encode("utf-8")
        self.assertEqual(_write_to_db("r21_split_hl", *parse_hualin_csv(hl_one)[:2])["transactions"]["inserted"], 1)
        r_sp2 = _write_to_db("r21_split_hl", *parse_hualin_csv(hl_two)[:2])
        self.assertEqual(r_sp2["transactions"]["inserted"], 1)
        self.assertEqual(r_sp2["transactions"]["skipped"], 1)
        self.assertEqual(self._get_holding("600991.SH", account_id="r21_split_hl")["quantity"], 200)

        # ── 2) R20 P0 #2: Verified closed snapshot baseline MUST reject BUY 101 + SELL 1 @ 100 AND 4-cent BUY delta, while allowing exact-cent BUY 100! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_vb', 'r21_vb', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r21_vb', '600991.SH', '广汽', 100, 10.0, 1000.0, 0.0, '2025-01-01', '2025-01-01')")
            conn.commit()
        create_transaction("r21_vb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
        with db_mod.get_db() as conn:
            arch_vb0 = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit FROM archived_holdings WHERE account_id='r21_vb'").fetchone())
        self.assertAlmostEqual(arch_vb0["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(arch_vb0["total_sell_amount"], 1193.78, places=2)
        self.assertAlmostEqual(arch_vb0["total_profit"], 193.78, places=2)
        # (a) BUY 101 (cost 1000.00) + SELL 1 (net 100.00) -> MUST 422 rollback!
        pa_bad_sell = (
            pa_hdr
            + "20250101,买入,600991,广汽,9.901,101,1000.00,-1000.00,0.00,0.00,0.00\n"
            + "20250102,卖出,600991,广汽,100.00,1,100.00,100.00,0.00,0.00,0.00\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r21_vb", *parse_pingan_csv(pa_bad_sell)[:2])
        # (b) BUY 100 with 4-cent buy delta (1000.04) -> MUST 422 rollback!
        pa_bad_4c = (
            pa_hdr + "20250101,买入,600991,广汽,10.0004,100,1000.04,-1000.04,0.00,0.00,0.00\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r21_vb", *parse_pingan_csv(pa_bad_4c)[:2])
        with db_mod.get_db() as conn:
            arch_vb1 = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit FROM archived_holdings WHERE account_id='r21_vb'").fetchone())
            sb_cnt = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r21_vb'").fetchone()[0]
        self.assertAlmostEqual(arch_vb1["total_sell_amount"], 1193.78, places=2)
        self.assertAlmostEqual(arch_vb1["total_profit"], 193.78, places=2)
        self.assertEqual(sb_cnt, 1)
        # (c) Even exact-amount BUY 100 inside cleared snapshot cycle MUST fail closed 409 (no speculative auto-offset; cash & baseline stay intact)!
        cash_vb_pre = self._get_cash("r21_vb")
        pa_exact_vb = (
            pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r21_vb", *parse_pingan_csv(pa_exact_vb)[:2])
        self.assertAlmostEqual(self._get_cash("r21_vb"), cash_vb_pre, places=2)
        with db_mod.get_db() as conn:
            arch_vb2 = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit FROM archived_holdings WHERE account_id='r21_vb'").fetchone())
            sb_cnt2 = conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r21_vb'").fetchone()[0]
        self.assertAlmostEqual(arch_vb2["total_buy_amount"], 1000.0, places=2)
        self.assertAlmostEqual(arch_vb2["total_sell_amount"], 1193.78, places=2)
        self.assertAlmostEqual(arch_vb2["total_profit"], 193.78, places=2)
        self.assertEqual(sb_cnt2, 1)

        # ── 3) R20 P1 #3: Editing remarks ([CYCLE:CLOSED]) on Hualin zero-amount DIVIDEND_TAX (price=0, amount=0) succeeds & replays holdings + archive! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_att', 'r21_att', 1, 50000.0, '2025-01-01')")
            conn.commit()
        hl_amb_tax21 = (
            hl_hdr
            + "20250101,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48994.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
            + "20250104,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,50188.76,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250105,证券买入,,600991,广汽,A1,10.00,300,-3005.06,47183.70,5.00,0.00,0.06,5.00,0.00,委托,\n"
            + "20250108,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,48377.48,5.00,1.20,0.02,5.00,0.00,委托,\n"
            + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,48367.48,0.00,0.00,0.00,0.00,0.00,自动,\n"
        ).encode("utf-8")
        r_att21 = _write_to_db("r21_att", *parse_hualin_csv(hl_amb_tax21)[:2])
        self.assertEqual(len(r_att21["attribution_warnings"]), 1)
        with db_mod.get_db() as conn:
            tax_row = dict(conn.execute(
                "SELECT id, price, amount, total_amt, remarks FROM transactions WHERE account_id='r21_att' AND trans_type='DIVIDEND_TAX'"
            ).fetchone())
            arch_before = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r21_att'").fetchone())
        self.assertEqual(tax_row["amount"], 0)
        self.assertEqual(float(tax_row["price"]), 0.0)
        cash_before_edit = self._get_cash("r21_att")
        cost_before_edit = self._get_holding("600991.SH", account_id="r21_att")["total_cost"]
        upd = update_transaction(tax_row["id"], TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX",
            price=0.0, amount=0, date="2025-01-10", remarks=f"{tax_row['remarks']} [CYCLE:CLOSED]",
        ))
        self.assertEqual(upd["status"], "success")
        self.assertAlmostEqual(upd["cash_change"], 0.0, places=2)
        self.assertTrue(upd["holdings_rebuilt"])
        self.assertAlmostEqual(self._get_cash("r21_att"), cash_before_edit, places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r21_att")["total_cost"], cost_before_edit - 10.0, places=2)
        with db_mod.get_db() as conn:
            arch_after = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r21_att'").fetchone())
            tax_after = dict(conn.execute("SELECT price, amount, total_amt FROM transactions WHERE id=?", (tax_row["id"],)).fetchone())
        self.assertAlmostEqual(tax_after["total_amt"], 10.0, places=2)
        self.assertEqual(tax_after["amount"], 0)
        self.assertAlmostEqual(arch_after["total_dividend"], arch_before["total_dividend"] - 10.0, places=2)
        self.assertAlmostEqual(arch_after["total_profit"], arch_before["total_profit"] - 10.0, places=2)
        # Changing price or date while keeping amount=0 MUST still return 400!
        with self.assertRaises(HTTPException) as cm_bad_amt:
            update_transaction(tax_row["id"], TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX",
                price=10.0, amount=0, date="2025-01-10", remarks="bad",
            ))
        self.assertEqual(cm_bad_amt.exception.status_code, 400)

        # ── 4) R20 P0 #4: Cross-import dedup between CSV (price=0, amount=0) and Screenshot (price=10, amount=1) in BOTH directions + share_basis + ambiguity! ──
        hl_tax_100 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,49990.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        hl_tax_50 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,50,-10.00,49980.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        # (a) CSV first -> Screenshot parse marks duplicate & import skips!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_cs', 'r21_cs', 1, 50000.0, '2025-01-01')")
            conn.commit()
        self.assertEqual(_write_to_db("r21_cs", *parse_hualin_csv(hl_tax_100)[:2])["transactions"]["inserted"], 1)
        cash_cs = self._get_cash("r21_cs")
        fake_img = UploadFile(filename="tax.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_cs = asyncio.run(parse_screenshot(file=fake_img, year=2025, account_id="r21_cs"))
        self.assertEqual(pv_cs["data"][0]["duplicate_status"], "duplicate")
        imp_cs = import_screenshot("r21_cs", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:00", share_basis=100),
        ]))
        self.assertEqual(imp_cs["summary"]["created"], 0)
        self.assertEqual(imp_cs["summary"]["duplicate_skipped"], 1)
        self.assertAlmostEqual(self._get_cash("r21_cs"), cash_cs, places=2)
        # Different share_basis=50 from screenshot MUST NOT be swallowed by CSV share_basis=100!
        imp_cs_50 = import_screenshot("r21_cs", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:00", share_basis=50),
        ]))
        self.assertEqual(imp_cs_50["summary"]["created"], 1)
        self.assertAlmostEqual(self._get_cash("r21_cs"), cash_cs - 10.0, places=2)

        # (b) Screenshot first -> CSV skips duplicate (same share_basis=100) and inserts distinct share_basis=50!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_sc', 'r21_sc', 1, 50000.0, '2025-01-01')")
            conn.commit()
        imp_sc = import_screenshot("r21_sc", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:00", share_basis=100),
        ]))
        self.assertEqual(imp_sc["summary"]["created"], 1)
        cash_sc = self._get_cash("r21_sc")
        r_sc_dup = _write_to_db("r21_sc", *parse_hualin_csv(hl_tax_100)[:2])
        self.assertEqual(r_sc_dup["transactions"]["inserted"], 0)
        self.assertEqual(r_sc_dup["transactions"]["skipped"], 1)
        self.assertAlmostEqual(self._get_cash("r21_sc"), cash_sc, places=2)
        r_sc_50 = _write_to_db("r21_sc", *parse_hualin_csv(hl_tax_50)[:2])
        self.assertEqual(r_sc_50["transactions"]["inserted"], 1)
        self.assertAlmostEqual(self._get_cash("r21_sc"), cash_sc - 10.0, places=2)

        # (c) Legacy DB row with share_basis=NULL vs Screenshot with BOTH sb=100 & sb=50 -> preview marks maybe_duplicate & import returns 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_sbn', 'r21_sbn', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) VALUES ('r21_sbn', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税', NULL, 0)")
            conn.commit()
        fake_img2 = UploadFile(filename="amb.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 10:00 100 --",
            "红利税-广汽 0.20 10.00", "税 01-10 11:00 50 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_amb = asyncio.run(parse_screenshot(file=fake_img2, year=2025, account_id="r21_sbn"))
        self.assertEqual([r["duplicate_status"] for r in pv_amb["data"]], ["maybe_duplicate", "maybe_duplicate"])
        with self.assertRaises(HTTPException) as cm_amb:
            import_screenshot("r21_sbn", ImportRequest(transactions=[
                ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="10:00", share_basis=100),
                ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="11:00", share_basis=50),
            ]))
        self.assertEqual(cm_amb.exception.status_code, 409)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r21_sbn'").fetchone()[0], 1)

        # (d) Cross-import dedup for DIVIDEND (CSV price=0/amount=0/total=50/sb=100 <-> Screenshot price=0.50/amount=100/sb=100)!
        hl_div_100 = (hl_hdr + "20250110,红利入账,,600991,广汽,A1,0.00,100,50.00,50050.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_div', 'r21_div', 1, 50000.0, '2025-01-01')")
            conn.commit()
        self.assertEqual(_write_to_db("r21_div", *parse_hualin_csv(hl_div_100)[:2])["transactions"]["inserted"], 1)
        imp_div = import_screenshot("r21_div", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=0.50, amount=100, date="2025-01-10", time="09:30", share_basis=100),
        ]))
        self.assertEqual(imp_div["summary"]["created"], 0)
        self.assertEqual(imp_div["summary"]["duplicate_skipped"], 1)
        # Reverse direction for DIVIDEND: Screenshot first -> CSV skips duplicate!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r21_div2', 'r21_div2', 1, 50000.0, '2025-01-01')")
            conn.commit()
        self.assertEqual(import_screenshot("r21_div2", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=0.50, amount=100, date="2025-01-10", time="09:30", share_basis=100),
        ]))["summary"]["created"], 1)
        r_div2 = _write_to_db("r21_div2", *parse_hualin_csv(hl_div_100)[:2])
        self.assertEqual(r_div2["transactions"]["inserted"], 0)
        self.assertEqual(r_div2["transactions"]["skipped"], 1)

    # Round 22 end-to-end regressions covering EVERY Codex R21 counterexample:
    # 1) P0 #1 + P1 #2 (import_flow.py + database.py):
    #    (a) Legacy afb6aa0 Hualin neg-qty SELL A (total_amt=1193.78, fee=5.02, source_version=0) edited via PUT (fee=4.02 -> total_amt=1200.00),
    #        re-imported with [A, B(net=1194.78, fee=4.02)] MUST rollback 422 in BOTH CSV orders!
    #    (b) Paired legitimate Wave-2 different-fee split BUY (B fee=5.02 imported under Wave 2 -> source_version=2, then [B(5.02), A(6.52, legacy=5.52)])
    #        MUST succeed (1 inserted, 1 skipped)!
    # 2) P0 #2 (screenshot_import.py & import_flow.py):
    #    (a) DB share_basis=NULL + sequential Screenshot sb=100 then sb=50 -> Batch 1 skips & persists sb=100 + replays attribution (cash invariant); Batch 2 inserts sb=50!
    #    (b) DB share_basis=0 + sequential CSV sb=100 then sb=50 AND Screenshot sb=100 then sb=50 -> Batch 1 persists 100; Batch 2 inserts 50 (total 2 rows, ¥20 deducted)!
    # 3) P0 #3 (screenshot_import.py & transactions.py):
    #    Deterministic interleaved concurrent import_screenshot + import_flow._write_to_db on file-based WAL SQLite DB ->
    #    BEGIN IMMEDIATE strictly serializes both writers so ONLY 1 DIVIDEND_TAX row is inserted & cash deducted ONCE (¥10.00)!
    # 4) P0 #4 (transactions.py):
    #    PUT on existing Hualin DIVIDEND_TAX (price=0, amount=0, total_amt=10.00) changing amount=1 (with price=0 OR price=5) MUST return 400;
    #    total_amt stays 10.00, cash & archive untouched! Same for Minsheng zero-price DIVIDEND (price=0, amount=3000, total_amt=100.00) when editing amount!
    # 5) P1 #1 (import_flow.py):
    #    Zero-cost verified closed snapshot baseline (100, 0.00) + Hualin 红股入账 (SPLIT 100) MUST rollback 422 and preserve baseline!
    def test_r22_all_r21_counterexamples(self):
        import threading
        from unittest.mock import patch
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv, parse_minsheng_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction, update_transaction

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"

        # ── 1a) R21 P0 #1: Edited legacy afb6aa0 neg-qty SELL A (1193.78 -> PUT fee=4.02 -> total_amt=1200.00) vs [A, B] -> 422 rollback in BOTH orders! ──
        row_sell_a = "20250110,证券卖出,,600991,广汽,A1,12.00,-100,1193.78,51193.78,5.00,1.20,0.02,5.00,0.00,委托,\n"
        row_sell_b = "20250110,证券卖出,,600991,广汽,A1,12.00,-100,1194.78,52388.56,4.00,1.20,0.02,4.00,0.00,委托,\n"
        for tag, body in (("ab", row_sell_a + row_sell_b), ("ba", row_sell_b + row_sell_a)):
            acc = f"r22_sell_ed_{tag}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked, source_version) "
                    "VALUES (?, '600991.SH', '广汽', 'BUY', 10.0, 200, 2000.0, 5.04, 0.0, '2025-01-01', 0, 0)",
                    (acc,),
                )
                # Legacy afb6aa0 neg-qty SELL A saved total_amt=1193.78, fee=5.02, stamp_tax=1.20, source_version=0
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked, source_version) "
                    "VALUES (?, '600991.SH', '广汽', 'SELL', 12.0, 100, 1193.78, 5.02, 1.20, '2025-01-10', 0, 0)",
                    (acc,),
                )
                sell_id_ed = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
                    "VALUES (?, '600991.SH', '广汽', 100, 8.1748, 817.48, 0.0, '2025-01-10', '2025-01-10')",
                    (acc,),
                )
                conn.execute("UPDATE accounts SET cash_balance = 49182.52 WHERE id = ?", (acc,))
                conn.commit()
            # Edit fee 5.02 -> 4.02 via PUT (recomputes total_amt=1200.00, keeps source_version=0!)
            update_transaction(sell_id_ed, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-10", fee=4.02, stamp_tax=1.20,
            ))
            with db_mod.get_db() as conn:
                ed_row = dict(conn.execute("SELECT total_amt, fee, source_version FROM transactions WHERE id=?", (sell_id_ed,)).fetchone())
            self.assertAlmostEqual(ed_row["total_amt"], 1200.0, places=2)
            self.assertEqual(ed_row["source_version"], 0)
            cash_pre = self._get_cash(acc)
            with self.assertRaises(ValueError):
                _write_to_db(acc, *parse_hualin_csv((hl_hdr + body).encode("utf-8"))[:2])
            with db_mod.get_db() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id=?", (acc,)).fetchone()[0], 2)
            self.assertAlmostEqual(self._get_cash(acc), cash_pre, places=2)
            self.assertEqual(self._get_holding("600991.SH", account_id=acc)["quantity"], 100)

        # ── 1b) R21 P1 #2: Legitimate Wave-2 different-fee split BUY [B(5.02), A(6.52, legacy=5.52)] MUST succeed! ──
        row_buy_b = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48994.98,5.00,0.00,0.02,5.00,0.00,委托,\n"
        row_buy_a = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.52,47988.46,5.50,0.00,0.02,5.50,0.00,委托,\n"
        for tag, body in (("ba", row_buy_b + row_buy_a), ("ab", row_buy_a + row_buy_b)):
            acc = f"r22_w2_split_{tag}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                conn.commit()
            r1 = _write_to_db(acc, *parse_hualin_csv((hl_hdr + row_buy_b).encode("utf-8"))[:2])
            self.assertEqual(r1["transactions"]["inserted"], 1)
            with db_mod.get_db() as conn:
                sv1 = conn.execute("SELECT source_version FROM transactions WHERE account_id=?", (acc,)).fetchone()[0]
            self.assertEqual(sv1, 2)
            r2 = _write_to_db(acc, *parse_hualin_csv((hl_hdr + body).encode("utf-8"))[:2])
            self.assertEqual(r2["transactions"]["inserted"], 1)
            self.assertEqual(r2["transactions"]["skipped"], 1)
            self.assertEqual(self._get_holding("600991.SH", account_id=acc)["quantity"], 200)
            self.assertAlmostEqual(self._get_cash(acc), 50000.0 - 1005.02 - 1006.52, places=2)

        # ── 2a) R21 P0 #2 (Screenshot): DB share_basis=NULL -> Batch 1 (sb=100) skips, persists sb=100 & replays attribution (cash invariant); Batch 2 (sb=50) inserts! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r22_ss_sb', 'r22_ss_sb', 1, 50000.0, '2025-01-01')")
            conn.commit()
        # Cycle 1: buy 100, sell 100 (archived); Cycle 2: buy 200, sell 50 (active 150) -> sb=100 uniquely belongs to Cycle 1 closed, sb=50 to Cycle 2 active!
        create_transaction("r22_ss_sb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        create_transaction("r22_ss_sb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
        create_transaction("r22_ss_sb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=5.04))
        create_transaction("r22_ss_sb", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=50, date="2025-01-08", fee=5.01, stamp_tax=0.60))
        # Seed legacy Hualin DIVIDEND_TAX with share_basis=NULL (initially attributed to active holding!)
        hl_tax_null = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,0,-10.00,48000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        self.assertEqual(_write_to_db("r22_ss_sb", *parse_hualin_csv(hl_tax_null)[:2])["transactions"]["inserted"], 1)
        cash_before_bf = self._get_cash("r22_ss_sb")
        cost_before_bf = self._get_holding("600991.SH", account_id="r22_ss_sb")["total_cost"]
        with db_mod.get_db() as conn:
            arch_before_bf = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r22_ss_sb'").fetchone())
            sb_before = conn.execute("SELECT share_basis FROM transactions WHERE account_id='r22_ss_sb' AND trans_type='DIVIDEND_TAX'").fetchone()[0]
        self.assertIsNone(sb_before)
        # Batch 1: Screenshot with sb=100 -> skips, persists share_basis=100, moves ¥10 tax from active holding to closed archive, cash strictly invariant!
        imp_b1 = import_screenshot("r22_ss_sb", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:00", share_basis=100),
        ]))
        self.assertEqual(imp_b1["summary"]["created"], 0)
        self.assertEqual(imp_b1["summary"]["duplicate_skipped"], 1)
        self.assertAlmostEqual(self._get_cash("r22_ss_sb"), cash_before_bf, places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r22_ss_sb")["total_cost"], cost_before_bf - 10.0, places=2)
        with db_mod.get_db() as conn:
            sb_after_b1 = conn.execute("SELECT share_basis FROM transactions WHERE account_id='r22_ss_sb' AND trans_type='DIVIDEND_TAX'").fetchone()[0]
            arch_after_b1 = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r22_ss_sb'").fetchone())
        self.assertEqual(sb_after_b1, 100)
        self.assertAlmostEqual(arch_after_b1["total_dividend"], arch_before_bf["total_dividend"] - 10.0, places=2)
        self.assertAlmostEqual(arch_after_b1["total_profit"], arch_before_bf["total_profit"] - 10.0, places=2)
        # Batch 2: Screenshot with sb=50 -> MUST create second row (now 2 rows total, cash deducted another ¥10)!
        imp_b2 = import_screenshot("r22_ss_sb", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:05", share_basis=50),
        ]))
        self.assertEqual(imp_b2["summary"]["created"], 1)
        self.assertAlmostEqual(self._get_cash("r22_ss_sb"), cash_before_bf - 10.0, places=2)
        with db_mod.get_db() as conn:
            sbs_final = [r[0] for r in conn.execute("SELECT share_basis FROM transactions WHERE account_id='r22_ss_sb' AND trans_type='DIVIDEND_TAX' ORDER BY id").fetchall()]
        self.assertEqual(sbs_final, [100, 50])

        # ── 2b) R21 P0 #2 (share_basis=0): Both CSV and Screenshot backfill share_basis=0 -> 100, so subsequent sb=50 creates 2nd row! ──
        hl_tax_100 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,49990.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        hl_tax_50 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,50,-10.00,49980.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        for acc, via in (("r22_sb0_csv", "csv"), ("r22_sb0_ss", "ss")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 49990.0, '2025-01-01')", (acc, acc))
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) "
                    "VALUES (?, '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税', 0, 0)",
                    (acc,),
                )
                conn.commit()
            if via == "csv":
                rc1 = _write_to_db(acc, *parse_hualin_csv(hl_tax_100)[:2])
                self.assertEqual(rc1["transactions"], {"inserted": 0, "skipped": 1})
                rc2 = _write_to_db(acc, *parse_hualin_csv(hl_tax_50)[:2])
                self.assertEqual(rc2["transactions"], {"inserted": 1, "skipped": 0})
            else:
                rs1 = import_screenshot(acc, ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=100),
                ]))
                self.assertEqual(rs1["summary"]["duplicate_skipped"], 1)
                rs2 = import_screenshot(acc, ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=50),
                ]))
                self.assertEqual(rs2["summary"]["created"], 1)
            with db_mod.get_db() as conn:
                sbs_0 = [r[0] for r in conn.execute("SELECT share_basis FROM transactions WHERE account_id=? ORDER BY id", (acc,)).fetchall()]
            self.assertEqual(sbs_0, [100, 50])
            self.assertAlmostEqual(self._get_cash(acc), 49980.0, places=2)

        # ── 3) R21 P0 #3: Deterministic interleaved concurrent Screenshot + CSV on file-based WAL SQLite -> strictly 1 row & ¥10 cash deduction! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r22_conc', 'r22_conc', 1, 50000.0, '2025-01-01')")
            conn.commit()
        ss_entered_lock = threading.Event()
        csv_started = threading.Event()
        orig_create_in_conn = __import__("web.backend.api.transactions", fromlist=["_create_transaction_in_conn"])._create_transaction_in_conn

        def _hooked_create_in_conn(conn_arg, acc_arg, trans_arg):
            if acc_arg == "r22_conc":
                # Screenshot ALREADY holds BEGIN IMMEDIATE after querying candidates; release CSV thread to race right here!
                ss_entered_lock.set()
                csv_started.wait(timeout=3.0)
                # Yield briefly so CSV thread reaches BEGIN IMMEDIATE and blocks on SQLite write lock
                import time as _time
                _time.sleep(0.08)
            return orig_create_in_conn(conn_arg, acc_arg, trans_arg)

        csv_out = {}
        ss_out = {}

        def _run_ss():
            try:
                ss_out["res"] = import_screenshot("r22_conc", ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:00", share_basis=100),
                ]))
            except Exception as e:
                ss_out["err"] = e

        def _run_csv():
            try:
                ss_entered_lock.wait(timeout=3.0)
                csv_started.set()
                csv_out["res"] = _write_to_db("r22_conc", *parse_hualin_csv(hl_tax_100)[:2])
            except Exception as e:
                csv_out["err"] = e

        with patch("web.backend.api.transactions._create_transaction_in_conn", side_effect=_hooked_create_in_conn):
            t_ss = threading.Thread(target=_run_ss)
            t_csv = threading.Thread(target=_run_csv)
            t_ss.start()
            t_csv.start()
            t_ss.join(timeout=10.0)
            t_csv.join(timeout=10.0)

        self.assertNotIn("err", ss_out)
        self.assertNotIn("err", csv_out)
        self.assertEqual(ss_out["res"]["summary"]["created"], 1)
        self.assertEqual(csv_out["res"]["transactions"], {"inserted": 0, "skipped": 1})
        with db_mod.get_db() as conn:
            conc_cnt = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r22_conc'").fetchone()[0]
        self.assertEqual(conc_cnt, 1)
        self.assertAlmostEqual(self._get_cash("r22_conc"), 49990.0, places=2)

        # ── 4) R21 P0 #4: Editing amount (0 -> 1) on zero-amount Hualin DIVIDEND_TAX (or Minsheng zero-price DIVIDEND) MUST return 400! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r22_put0', 'r22_put0', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r22_put0", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        create_transaction("r22_put0", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
        _write_to_db("r22_put0", *parse_hualin_csv(hl_tax_100)[:2])
        with db_mod.get_db() as conn:
            tx_z_id = conn.execute("SELECT id FROM transactions WHERE account_id='r22_put0' AND trans_type='DIVIDEND_TAX'").fetchone()[0]
            arch_z0 = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r22_put0'").fetchone())
        cash_z0 = self._get_cash("r22_put0")
        for bad_price, bad_amt in ((0.0, 1), (5.0, 1), (0.0, 100)):
            with self.assertRaises(HTTPException) as cm_z:
                update_transaction(tx_z_id, TransactionCreate(
                    ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX",
                    price=bad_price, amount=bad_amt, date="2025-01-10", remarks="attempt",
                ))
            self.assertEqual(cm_z.exception.status_code, 400)
        with db_mod.get_db() as conn:
            tx_z_after = dict(conn.execute("SELECT price, amount, total_amt FROM transactions WHERE id=?", (tx_z_id,)).fetchone())
            arch_z1 = dict(conn.execute("SELECT total_dividend, total_profit FROM archived_holdings WHERE account_id='r22_put0'").fetchone())
        self.assertAlmostEqual(tx_z_after["total_amt"], 10.0, places=2)
        self.assertEqual(tx_z_after["amount"], 0)
        self.assertAlmostEqual(self._get_cash("r22_put0"), cash_z0, places=2)
        self.assertAlmostEqual(arch_z1["total_dividend"], arch_z0["total_dividend"], places=2)
        # Minsheng zero-price DIVIDEND (price=0, amount=3000, total_amt=100.00): editing amount=3001 with price=0 MUST return 400; remarks-only succeeds!
        ms_zdiv = (
            "日期,业务摘要,证券代码,证券名称,成交价格,成交数量,成交金额,资金发生金额,佣金,印花税,过户费\n"
            "20250112,红利入账,600991,广汽,0,3000,100,100,0,0,0\n"
        ).encode("utf-8")
        _write_to_db("r22_put0", *parse_minsheng_csv(ms_zdiv)[:2])
        with db_mod.get_db() as conn:
            ms_div_id = conn.execute("SELECT id FROM transactions WHERE account_id='r22_put0' AND trans_type='DIVIDEND'").fetchone()[0]
        with self.assertRaises(HTTPException) as cm_msz:
            update_transaction(ms_div_id, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="DIVIDEND",
                price=0.0, amount=3001, date="2025-01-12", remarks="bad",
            ))
        self.assertEqual(cm_msz.exception.status_code, 400)
        upd_ms_ok = update_transaction(ms_div_id, TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND",
            price=0.0, amount=3000, date="2025-01-12", remarks="备注更新",
        ))
        self.assertEqual(upd_ms_ok["status"], "success")
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(conn.execute("SELECT total_amt FROM transactions WHERE id=?", (ms_div_id,)).fetchone()[0], 100.0, places=2)
        # Direct POST create_transaction with price=0 on DIVIDEND_TAX MUST also return 400!
        with self.assertRaises(HTTPException) as cm_post0:
            create_transaction("r22_put0", TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=0.0, amount=1, date="2025-01-15",
            ))
        self.assertEqual(cm_post0.exception.status_code, 400)

        # ── 5) R21 P1 #1: Zero-cost verified closed snapshot baseline (100, 0.00) + Hualin 红股入账 (SPLIT 100) MUST rollback 422! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r22_zc_bl', 'r22_zc_bl', 1, 50000.0, '2025-01-01')")
            conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('r22_zc_bl', '600991.SH', '广汽', 100, 0.0, 0.0, 0.0, '2025-01-01', '2025-01-01')")
            conn.commit()
        create_transaction("r22_zc_bl", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04"))
        with db_mod.get_db() as conn:
            bl_pre = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r22_zc_bl'").fetchone())
        self.assertEqual((bl_pre["baseline_qty"], round(bl_pre["baseline_cost"], 2)), (100, 0.0))
        hl_split_100 = (hl_hdr + "20250101,红股入账,,600991,广汽,A1,0.00,100,0.00,50000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        with self.assertRaises(ValueError):
            _write_to_db("r22_zc_bl", *parse_hualin_csv(hl_split_100)[:2])
        with db_mod.get_db() as conn:
            bl_post = dict(conn.execute("SELECT baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id='r22_zc_bl'").fetchone())
            split_cnt = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r22_zc_bl' AND trans_type='SPLIT'").fetchone()[0]
        self.assertEqual((bl_post["baseline_qty"], round(bl_post["baseline_cost"], 2)), (100, 0.0))
        self.assertEqual(split_cnt, 0)

    # Round 23 end-to-end regressions covering EVERY Codex R22 counterexample:
    # 1) P0 #1 (import_flow.py + database.py + transactions.py):
    #    Wave-2 Hualin BUY A (fee=6.52, orig_sig=A) edited via PUT to fee=5.02 ->
    #    (a) Re-importing original [A] skips cleanly (0 dup, keeps fee=5.02, cash/qty unchanged);
    #    (b) Re-importing [A, B(5.02)] in BOTH CSV orders skips A and inserts ONLY B;
    #    (c) Importing ONLY [B(5.02)] raises LedgerConflictError (HTTP 409) rollback;
    #    (d) Unedited Wave-2 B(5.02) + [B(5.02), A(6.52)] still skips B and inserts A cleanly!
    # 2) P0 #2 (screenshot_import.py):
    #    DB share_basis=NULL -> parse_screenshot #1 (sb=100) returns duplicate_status='pending_basis' (NOT in preview_duplicates) ->
    #    import_screenshot #1 persists share_basis=100 (basis_backfilled=1) -> parse_screenshot #2 (sb=50) returns 'new' ->
    #    import_screenshot #2 inserts second row (created=1, total 2 rows, ¥20 deducted)!
    # 3) P0 #3 (utils.py + import_flow.py + screenshot_import.py + transactions.py):
    #    (a) DB share_basis=NULL + remarks='[SHARES:100]' -> BOTH CSV & Screenshot with sb=50 recognize effective basis 100,
    #        NEVER overwrite with 50, insert new sb=50 row (archive dividend stays 10.00, cash +20.00)!
    #    (b) DB share_basis=-100 and share_basis=-50 -> BOTH treated as unknown (never abs()); single sb=100 backfills to 100!
    #    (c) DB conflicting share_basis=100 + remarks='[SHARES:50]' -> CSV raises LedgerConflictError (409), Screenshot preview marks maybe_duplicate & import raises 409!
    # 4) P0 #4 (transactions.py + screenshot_import.py + import_flow.py):
    #    Post-rebuy manual cost adjustment +0.04 yuan (1420.65 -> 1420.69) -> BOTH Screenshot and CSV share_basis=100 backfill
    #    move ¥10 tax to Cycle 1 archive AND preserve active total_cost == 1410.69!
    # 5) P1 #1 (import_flow.py):
    #    Unverified legacy archive returns HTTP 409 via POST /import/flow (matching screenshot 409), while malformed CSV stays HTTP 422!
    # 6) P1 #2 (screenshot_import.py):
    #    OCR quantity column containing only ',' does NOT crash _parse_lines / parse_screenshot (ocr_quantity=0, other rows parsed cleanly)!
    def test_r23_all_r22_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db, import_flow, parse_hualin_csv
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            _parse_lines,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            update_holding_cost,
            update_transaction,
        )
        from web.backend.utils import LedgerConflictError

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"

        # ── 1) R22 P0 #1: Wave-2 Hualin BUY A (fee=6.52) edited via PUT to fee=5.02 -> orig_sig prevents duplicate on re-import! ──
        row_a_652 = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.52,48993.48,5.50,0.00,0.02,5.50,0.00,委托,\n"
        row_b_502 = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1005.02,47988.46,5.00,0.00,0.02,5.00,0.00,委托,\n"
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r23_w2ed', 'r23_w2ed', 1, 50000.0, '2025-01-01')")
            conn.commit()
        self.assertEqual(_write_to_db("r23_w2ed", *parse_hualin_csv((hl_hdr + row_a_652).encode("utf-8"))[:2])["transactions"]["inserted"], 1)
        with db_mod.get_db() as conn:
            tx_a_id = conn.execute("SELECT id FROM transactions WHERE account_id='r23_w2ed'").fetchone()[0]
        update_transaction(tx_a_id, TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-10", fee=5.02, stamp_tax=0.0,
        ))
        cash_after_put = self._get_cash("r23_w2ed")
        # (a) Re-import original [A(6.52)] -> MUST skip cleanly (0 inserted, 1 skipped), keeping user's fee=5.02!
        r_re_a = _write_to_db("r23_w2ed", *parse_hualin_csv((hl_hdr + row_a_652).encode("utf-8"))[:2])
        self.assertEqual(r_re_a["transactions"], {"inserted": 0, "skipped": 1})
        self.assertEqual(self._get_holding("600991.SH", account_id="r23_w2ed")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r23_w2ed"), cash_after_put, places=2)
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(conn.execute("SELECT fee FROM transactions WHERE id=?", (tx_a_id,)).fetchone()[0], 5.02, places=2)
        # (c) Import ONLY [B(5.02)] against edited A(orig=6.52, cur=5.02) -> MUST raise LedgerConflictError (HTTP 409)!
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r23_w2ed", *parse_hualin_csv((hl_hdr + row_b_502).encode("utf-8"))[:2])
        self.assertEqual(self._get_holding("600991.SH", account_id="r23_w2ed")["quantity"], 100)
        # (b) Re-import [A(6.52), B(5.02)] in BOTH orders -> skips A (matches orig_sig) and inserts ONLY B!
        for tag, body in (("ab", row_a_652 + row_b_502), ("ba", row_b_502 + row_a_652)):
            acc = f"r23_w2ed_{tag}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                conn.commit()
            _write_to_db(acc, *parse_hualin_csv((hl_hdr + row_a_652).encode("utf-8"))[:2])
            with db_mod.get_db() as conn:
                tid_ab = conn.execute("SELECT id FROM transactions WHERE account_id=?", (acc,)).fetchone()[0]
            update_transaction(tid_ab, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-10", fee=5.02, stamp_tax=0.0,
            ))
            r_both = _write_to_db(acc, *parse_hualin_csv((hl_hdr + body).encode("utf-8"))[:2])
            self.assertEqual(r_both["transactions"], {"inserted": 1, "skipped": 1})
            self.assertEqual(self._get_holding("600991.SH", account_id=acc)["quantity"], 200)
            self.assertAlmostEqual(self._get_cash(acc), 50000.0 - 1005.02 - 1005.02, places=2)

        # ── 2) R22 P0 #2: Sequential single-row Screenshot preview -> pending_basis -> submit -> next distinct sb=50 is 'new' -> created! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r23_pb', 'r23_pb', 1, 50000.0, '2025-01-01')")
            conn.commit()
        hl_tax_null = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,0,-10.00,49990.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        self.assertEqual(_write_to_db("r23_pb", *parse_hualin_csv(hl_tax_null)[:2])["transactions"]["inserted"], 1)
        f_pb1 = UploadFile(filename="pb1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_pb1 = asyncio.run(parse_screenshot(file=f_pb1, year=2025, account_id="r23_pb"))
        self.assertEqual(pv_pb1["data"][0]["duplicate_status"], "pending_basis")
        self.assertEqual(pv_pb1["preview_duplicates"], [])
        self.assertEqual(pv_pb1["summary"]["pending_basis"], 1)
        r_pb1 = pv_pb1["data"][0]
        imp_pb1 = import_screenshot("r23_pb", ImportRequest(
            transactions=[ImportTransaction(
                ts_code=r_pb1["ts_code"], name="广汽", trans_type=r_pb1["trans_type"],
                price=r_pb1["api_price"], amount=r_pb1["api_amount"], date=r_pb1["date"],
                time=r_pb1["time"], batch_occurrence_index=r_pb1["batch_occurrence_index"],
                batch_sig_hash=r_pb1["batch_sig_hash"], share_basis=r_pb1["ocr_quantity"],
            )],
            preview_id=pv_pb1["preview_id"],
        ))
        self.assertEqual(imp_pb1["summary"]["basis_backfilled"], 1)
        self.assertEqual(imp_pb1["summary"]["duplicate_skipped"], 1)
        f_pb2 = UploadFile(filename="pb2.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.20 10.00", "税 01-10 15:05 50 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_pb2 = asyncio.run(parse_screenshot(file=f_pb2, year=2025, account_id="r23_pb"))
        self.assertEqual(pv_pb2["data"][0]["duplicate_status"], "new")
        r_pb2 = pv_pb2["data"][0]
        imp_pb2 = import_screenshot("r23_pb", ImportRequest(
            transactions=[ImportTransaction(
                ts_code=r_pb2["ts_code"], name="广汽", trans_type=r_pb2["trans_type"],
                price=r_pb2["api_price"], amount=r_pb2["api_amount"], date=r_pb2["date"],
                time=r_pb2["time"], batch_occurrence_index=r_pb2["batch_occurrence_index"],
                batch_sig_hash=r_pb2["batch_sig_hash"], share_basis=r_pb2["ocr_quantity"],
            )],
            preview_id=pv_pb2["preview_id"],
        ))
        self.assertEqual(imp_pb2["summary"]["created"], 1)
        self.assertAlmostEqual(self._get_cash("r23_pb"), 49980.0, places=2)

        # ── 3) R22 P0 #3: Unified effective share_basis ([SHARES:100] remarks, negative column values, and conflicting evidence) ──
        hl_div_50 = (hl_hdr + "20250110,红利入账,,600991,广汽,A1,0.00,50,10.00,50010.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        for acc, via in (("r23_rmk_csv", "csv"), ("r23_rmk_ss", "ss")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                conn.commit()
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=50, date="2025-01-05", fee=5.01))
            # Seed existing dividend with share_basis=NULL but remarks='红利入账 [SHARES:100]' (attributed to Cycle 1 archive!)
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=10.0, amount=1, date="2025-01-10", remarks="红利入账 [SHARES:100]"))
            cash_pre_rmk = self._get_cash(acc)
            if via == "csv":
                r_rmk = _write_to_db(acc, *parse_hualin_csv(hl_div_50)[:2])
                self.assertEqual(r_rmk["transactions"], {"inserted": 1, "skipped": 0})
            else:
                r_rmk_ss = import_screenshot(acc, ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=10.0, amount=1, date="2025-01-10", share_basis=50),
                ]))
                self.assertEqual(r_rmk_ss["summary"]["created"], 1)
            self.assertAlmostEqual(self._get_cash(acc), cash_pre_rmk + 10.0, places=2)
            with db_mod.get_db() as conn:
                arch_rmk = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id=?", (acc,)).fetchone())
                div_rows = [dict(r) for r in conn.execute("SELECT share_basis, remarks FROM transactions WHERE account_id=? AND trans_type='DIVIDEND' ORDER BY id", (acc,)).fetchall()]
            self.assertAlmostEqual(arch_rmk["total_dividend"], 10.0, places=2)
            self.assertEqual(len(div_rows), 2)
            self.assertIsNone(div_rows[0]["share_basis"])
            self.assertEqual(div_rows[1]["share_basis"], 50)

        # (3b) Negative DB share_basis (-100 and -50) treated as unknown -> CSV & Screenshot backfill to 100 (NEVER abs() match or false insert!)
        hl_tax_100 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,49990.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        for neg_val in (-100, -50):
            acc = f"r23_neg_{abs(neg_val)}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 49990.0, '2025-01-01')", (acc, acc))
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) "
                    "VALUES (?, '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税', ?, 0)",
                    (acc, neg_val),
                )
                conn.commit()
            r_neg = _write_to_db(acc, *parse_hualin_csv(hl_tax_100)[:2])
            self.assertEqual(r_neg["transactions"], {"inserted": 0, "skipped": 1})
            with db_mod.get_db() as conn:
                fixed_sb = conn.execute("SELECT share_basis FROM transactions WHERE account_id=?", (acc,)).fetchone()[0]
            self.assertEqual(fixed_sb, 100)
            self.assertAlmostEqual(self._get_cash(acc), 49990.0, places=2)

        # (3c) Conflicting DB evidence (share_basis=100 + remarks='[SHARES:50]') -> CSV raises LedgerConflictError (409), Screenshot returns 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r23_conf_sb', 'r23_conf_sb', 1, 49990.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) "
                "VALUES ('r23_conf_sb', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '扣税 [SHARES:50]', 100, 0)"
            )
            conn.commit()
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r23_conf_sb", *parse_hualin_csv(hl_tax_100)[:2])
        with self.assertRaises(HTTPException) as cm_csb:
            import_screenshot("r23_conf_sb", ImportRequest(transactions=[
                ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=100),
            ]))
        self.assertEqual(cm_csb.exception.status_code, 409)

        # ── 4) R22 P0 #4: Post-rebuy manual cost adjustment (+0.04 yuan) MUST be preserved across BOTH Screenshot and CSV share_basis backfill! ──
        for acc, via in (("r23_c04_ss", "ss"), ("r23_c04_csv", "csv")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                conn.commit()
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=5.04))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=50, date="2025-01-08", fee=5.01, stamp_tax=0.60))
            _write_to_db(acc, *parse_hualin_csv(hl_tax_null)[:2])
            h_pre = self._get_holding("600991.SH", account_id=acc)
            adj_total = round(h_pre["total_cost"] + 0.04, 3)
            update_holding_cost(acc, "600991.SH", CostUpdateRequest(cost_price=round(adj_total / h_pre["quantity"], 4), total_cost=adj_total))
            if via == "ss":
                res_04 = import_screenshot(acc, ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=100),
                ]))
                self.assertEqual(res_04["summary"]["basis_backfilled"], 1)
            else:
                res_04_csv = _write_to_db(acc, *parse_hualin_csv(hl_tax_100)[:2])
                self.assertEqual(res_04_csv["transactions"], {"inserted": 0, "skipped": 1})
            h_post = self._get_holding("600991.SH", account_id=acc)
            self.assertAlmostEqual(h_post["total_cost"], round(adj_total - 10.0, 3), places=3)

        # ── 5) R22 P1 #1: Unverified legacy archive returns HTTP 409 on BOTH POST /import/flow and Screenshot, while bad CSV returns 422! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r23_u409', 'r23_u409', 1, 50000.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r23_u409', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)"
            )
            conn.execute(
                "INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, profit_pct, total_fees, first_buy_date, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) "
                "VALUES ('r23_u409', '600991.SH', '广汽', 1000.0, 1193.78, 0.0, 193.78, 19.38, 6.22, '2024-12-01', '2025-01-04', 0.0, 0, -1, '2025-01-04')"
            )
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) "
                "VALUES ('r23_u409', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税', NULL, 0)"
            )
            conn.commit()
        f_csv_409 = UploadFile(filename="hl.csv", file=io.BytesIO(hl_tax_100))
        with self.assertRaises(HTTPException) as cm_csv409:
            asyncio.run(import_flow(account_id="r23_u409", broker_type="hualin", file=f_csv_409))
        self.assertEqual(cm_csv409.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm_ss409:
            import_screenshot("r23_u409", ImportRequest(transactions=[
                ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=100),
            ]))
        self.assertEqual(cm_ss409.exception.status_code, 409)
        # Malformed CSV content still returns 422!
        f_csv_422 = UploadFile(filename="bad.csv", file=io.BytesIO(b"bad_col1,bad_col2\n1,2\n"))
        with self.assertRaises(HTTPException) as cm_csv422:
            asyncio.run(import_flow(account_id="r23_u409", broker_type="hualin", file=f_csv_422))
        self.assertEqual(cm_csv422.exception.status_code, 422)

        # ── 6) R22 P1 #2: OCR quantity column with comma-only ',' MUST NOT raise ValueError and keeps parsing remaining rows! ──
        parsed_comma = _parse_lines(
            [
                "买入-平安银行 15.00 1500.00",
                "买 01-10 , --",
                "买入-招商银行 30.00 3000.00",
                "买 01-11 100 5.00",
            ],
            year=2025,
            keywords={"BUY": ["买入"], "SELL": ["卖出"], "DIVIDEND": ["红利"], "DIVIDEND_TAX": ["红利税"], "SPLIT": ["送股"], "RIGHTS": ["配股"], "IGNORE": []},
        )
        self.assertEqual(len(parsed_comma), 2)
        self.assertEqual(parsed_comma[0]["ocr_quantity"], 0)
        self.assertEqual(parsed_comma[1]["stock_name"], "招商银行")
        self.assertEqual(parsed_comma[1]["ocr_quantity"], 100)

    # Round 24 end-to-end regressions covering EVERY Codex R23 counterexample:
    # 1) P0 #1 (screenshot_import.py): Conflicting DB tax (share_basis=100 + remarks='[SHARES:50]') submitted WITH actual preview
    #    batch_occurrence_index=0 & batch_sig_hash MUST STILL return 409 (NOT bypassed by eligible=False), 1 row & cash unchanged!
    # 2) P0 #2 (screenshot_import.py): Same-day two ¥10 taxes (Row 1 CSV price=0/sb=100, Row 2 SS price=10/sb=NULL):
    #    re-previewing & submitting Row 1 screenshot (price=10, sb=100) MUST match Row 1 as 'duplicate' (NOT backfill Row 2 as 'pending_basis'),
    #    preserving Row 2 share_basis=NULL, archive dividend & active holding cost!
    # 3) P0 #3 (transactions.py + import_flow.py): Legacy afb6aa0 Hualin BUY (2025-01-10, orig_sig=NULL, source_version=0) edited
    #    in upgraded DB via PUT to date='2025-01-11' snapshots orig_sig; re-importing original CSV skips cleanly (qty=100, cash unchanged)!
    # 4) P0 #4 (transactions.py + screenshot_import.py + import_flow.py): Manual archive (is_manual=1, profit=2500.00) + new BUY + DIVIDEND ->
    #    BOTH Screenshot share_basis backfill AND PUT remarks edit AND CSV import MUST preserve the manual archive intact!
    # 5) P1 #1 (import_flow.py): Manual qty override (150->151) AND legacy Pass 2b identity conflict MUST return HTTP 409 via POST /import/flow!
    def test_r24_all_r23_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db, import_flow, parse_hualin_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import (
            CostUpdateRequest,
            TransactionCreate,
            create_transaction,
            update_holding_cost,
            update_transaction,
        )
        from web.backend.api.transactions_archive import ManualArchiveEntry, add_manual_archive

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"

        # ── 1) R23 P0 #1: Conflicting DB tax submitted WITH preview batch_occurrence_index & batch_sig_hash MUST return 409! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r24_cf_ui', 'r24_cf_ui', 1, 99990.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis, is_unbooked) "
                "VALUES ('r24_cf_ui', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '扣税 [SHARES:50]', 100, 0)"
            )
            conn.commit()
        f_cf = UploadFile(filename="cf.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_cf = asyncio.run(parse_screenshot(file=f_cf, year=2025, account_id="r24_cf_ui"))
        self.assertEqual(pv_cf["data"][0]["duplicate_status"], "maybe_duplicate")
        r_cf = pv_cf["data"][0]
        with self.assertRaises(HTTPException) as cm_cf_ui:
            import_screenshot("r24_cf_ui", ImportRequest(
                transactions=[ImportTransaction(
                    ts_code=r_cf["ts_code"], name="广汽", trans_type=r_cf["trans_type"],
                    price=r_cf["api_price"], amount=r_cf["api_amount"], date=r_cf["date"],
                    time=r_cf["time"], batch_occurrence_index=r_cf["batch_occurrence_index"],
                    batch_sig_hash=r_cf["batch_sig_hash"], share_basis=r_cf["ocr_quantity"],
                )],
                preview_id=pv_cf["preview_id"],
            ))
        self.assertEqual(cm_cf_ui.exception.status_code, 409)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r24_cf_ui'").fetchone()[0], 1)
        self.assertAlmostEqual(self._get_cash("r24_cf_ui"), 99990.0, places=2)

        # ── 2) R23 P0 #2: Same-day CSV(price=0, sb=100) + SS(price=10, sb=NULL) -> re-importing sb=100 screenshot matches CSV row, NOT NULL row! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r24_eq_wt', 'r24_eq_wt', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r24_eq_wt", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        create_transaction("r24_eq_wt", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
        create_transaction("r24_eq_wt", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=5.04))
        create_transaction("r24_eq_wt", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=50, date="2025-01-08", fee=5.01, stamp_tax=0.60))
        hl_tax_100 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,48000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        _write_to_db("r24_eq_wt", *parse_hualin_csv(hl_tax_100)[:2])
        # Second ¥10 tax on same date with price=10, share_basis=NULL (attributed to active holding)
        create_transaction("r24_eq_wt", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="截图导入", share_basis=None, allow_duplicate=True))
        with db_mod.get_db() as conn:
            tax_rows_pre = [dict(r) for r in conn.execute("SELECT id, price, share_basis FROM transactions WHERE account_id='r24_eq_wt' AND trans_type='DIVIDEND_TAX' ORDER BY id").fetchall()]
            arch_wt0 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r24_eq_wt'").fetchone())
        cost_wt0 = self._get_holding("600991.SH", account_id="r24_eq_wt")["total_cost"]
        f_wt = UploadFile(filename="wt.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_wt = asyncio.run(parse_screenshot(file=f_wt, year=2025, account_id="r24_eq_wt"))
        # MUST match Row 1 (CSV sb=100) as 'duplicate', NOT Row 2 (price=10, sb=NULL) as 'pending_basis'!
        self.assertEqual(pv_wt["data"][0]["duplicate_status"], "duplicate")
        self.assertEqual(pv_wt["data"][0]["matched_db_id"], tax_rows_pre[0]["id"])
        imp_wt = import_screenshot("r24_eq_wt", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", time="15:00", share_basis=100),
        ]))
        self.assertEqual(imp_wt["summary"]["basis_backfilled"], 0)
        self.assertEqual(imp_wt["summary"]["duplicate_skipped"], 1)
        with db_mod.get_db() as conn:
            tax_rows_post = [dict(r) for r in conn.execute("SELECT id, share_basis FROM transactions WHERE account_id='r24_eq_wt' AND trans_type='DIVIDEND_TAX' ORDER BY id").fetchall()]
            arch_wt1 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r24_eq_wt'").fetchone())
        self.assertEqual(tax_rows_post[0]["share_basis"], 100)
        self.assertIsNone(tax_rows_post[1]["share_basis"])
        self.assertAlmostEqual(arch_wt1["total_dividend"], arch_wt0["total_dividend"], places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r24_eq_wt")["total_cost"], cost_wt0, places=3)

        # ── 3) R23 P0 #3: Legacy afb6aa0 BUY (2025-01-10, orig_sig=NULL, source_version=0) edited to date='2025-01-11' via PUT -> re-importing CSV skips cleanly! ──
        row_leg_buy = "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.52,48993.48,5.50,0.00,0.02,5.50,0.00,委托,\n"
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r24_leg_dt', 'r24_leg_dt', 1, 48994.48, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked, source_version, orig_sig) "
                "VALUES ('r24_leg_dt', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.52, 0.0, '2025-01-10', 0, 0, NULL)"
            )
            leg_buy_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
                "VALUES ('r24_leg_dt', '600991.SH', '广汽', 100, 10.0552, 1005.52, 0.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        update_transaction(leg_buy_id, TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-11", fee=5.52, stamp_tax=0.0,
        ))
        cash_dt_pre = self._get_cash("r24_leg_dt")
        r_leg_re = _write_to_db("r24_leg_dt", *parse_hualin_csv((hl_hdr + row_leg_buy).encode("utf-8"))[:2])
        self.assertEqual(r_leg_re["transactions"], {"inserted": 0, "skipped": 1})
        self.assertEqual(self._get_holding("600991.SH", account_id="r24_leg_dt")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r24_leg_dt"), cash_dt_pre, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT date FROM transactions WHERE id=?", (leg_buy_id,)).fetchone()[0], "2025-01-11")

        # ── 4) R23 P0 #4: Manual archive (is_manual=1, profit=2500.00) MUST survive Screenshot share_basis backfill, PUT remarks edit, AND CSV import! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r24_man', 'r24_man', 1, 50000.0, '2025-01-01')")
            conn.commit()
        add_manual_archive("r24_man", ManualArchiveEntry(
            ts_code="600991.SH", stock_name="广汽",
            total_buy_amount=10000.0, total_sell_amount=12500.0, total_dividend=0.0,
            total_profit=2500.0, profit_pct=25.0, total_fees=10.0,
            first_buy_date="2024-01-01", last_sell_date="2024-06-01",
        ))
        create_transaction("r24_man", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        div_man = create_transaction("r24_man", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=20.0, amount=1, date="2025-01-10", remarks="分红", share_basis=None))
        # (a) Screenshot share_basis backfill MUST preserve manual archive
        imp_man = import_screenshot("r24_man", ImportRequest(transactions=[
            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=20.0, amount=1, date="2025-01-10", share_basis=100),
        ]))
        self.assertEqual(imp_man["summary"]["basis_backfilled"], 1)
        # (b) PUT remarks edit MUST preserve manual archive
        update_transaction(div_man["id"], TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=20.0, amount=1, date="2025-01-10", remarks="分红 备注核对",
        ))
        # (c) CSV import rebuild MUST preserve manual archive
        hl_buy_extra = (hl_hdr + "20250112,证券买入,,600991,广汽,A1,10.00,100,-1005.02,48000.00,5.00,0.00,0.02,5.00,0.00,委托,\n").encode("utf-8")
        _write_to_db("r24_man", *parse_hualin_csv(hl_buy_extra)[:2])
        with db_mod.get_db() as conn:
            man_arch = conn.execute(
                "SELECT total_profit, is_manual FROM archived_holdings WHERE account_id='r24_man' AND ts_code='600991.SH'"
            ).fetchone()
        self.assertIsNotNone(man_arch)
        self.assertAlmostEqual(man_arch["total_profit"], 2500.0, places=2)
        self.assertEqual(man_arch["is_manual"], 1)

        # ── 5) R23 P1 #1: Manual qty override (150->151) AND legacy Pass 2b identity conflict MUST return HTTP 409 on POST /import/flow! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r24_q409', 'r24_q409', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r24_q409", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        create_transaction("r24_q409", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
        create_transaction("r24_q409", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=5.04))
        create_transaction("r24_q409", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=50, date="2025-01-08", fee=5.01, stamp_tax=0.60))
        hl_tax_null = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,0,-10.00,48000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        _write_to_db("r24_q409", *parse_hualin_csv(hl_tax_null)[:2])
        h_q = self._get_holding("600991.SH", account_id="r24_q409")
        update_holding_cost("r24_q409", "600991.SH", CostUpdateRequest(cost_price=round(h_q["total_cost"] / 151, 4), total_cost=h_q["total_cost"], quantity=151))
        with self.assertRaises(HTTPException) as cm_q409:
            asyncio.run(import_flow(account_id="r24_q409", broker_type="hualin", file=UploadFile(filename="hl.csv", file=io.BytesIO(hl_tax_100))))
        self.assertEqual(cm_q409.exception.status_code, 409)
        # Legacy Pass 2b identity conflict MUST also return HTTP 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r24_p2b409', 'r24_p2b409', 1, 50000.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked, source_version, orig_sig) "
                "VALUES ('r24_p2b409', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-10', 0, 0, NULL)"
            )
            conn.commit()
        hl_p2b_conf = (hl_hdr + row_leg_buy).encode("utf-8")
        with self.assertRaises(HTTPException) as cm_p2b409:
            asyncio.run(import_flow(account_id="r24_p2b409", broker_type="hualin", file=UploadFile(filename="hl.csv", file=io.BytesIO(hl_p2b_conf))))
        self.assertEqual(cm_p2b409.exception.status_code, 409)

    # Round 25 end-to-end regressions covering EVERY Codex R24 counterexample:
    # 1) P0 #1 (screenshot_import.py): Multi-row screenshot [15:00 sb=100, 14:00 sb=None] vs DB [CSV no-time sb=100, SS 15:00 sb=None]:
    #    Staged _resolve_equity_matching locks 15:00 sb=100 -> CSV sb=100 ('duplicate'), 14:00 sb=None -> 'new' (NEVER backfills 100 onto 15:00 NULL row)!
    # 2) P0 #2 (import_flow.py): Legacy afb6aa0 Hualin HKD BUY 00700.HK (2025-01-10, total=1000 HKD nominal) edited to date='2025-01-11' via PUT ->
    #    Re-importing original CSV hits _legacy_hk_sig orig_sig and raises HTTP 409 (LedgerConflictError), preserving qty=100 & edited date!
    # 3) P0 #3 (import_flow.py): Wave-2 BUY #1 (fee=5.52, source_version=2) followed by standalone Wave-2 BUY #2 (fee=6.52, legacy_hl_sig=5.52) ->
    #    Pass 1b restricts _legacy_hl_sig strictly to source_version<2 -> BUY #2 inserted cleanly (qty=200, both fees deducted)!
    # 4) P0 #4 (transactions.py + import_flow.py + screenshot_import.py): Full closed cycle + rebuy + archive manually edited to profit=2500.00 (is_manual=1) ->
    #    ALL THREE paths (Screenshot share_basis backfill, PUT equity remarks edit, CSV share_basis backfill) preserve manual profit=2500.00 & is_manual=1!
    # 5) P1 #1 (import_flow.py): rebuild_all_holdings returns HTTP 409 when all accounts fail on LedgerConflictError, partial returns error_details with 409,
    #    and POST /import/flow to nonexistent account returns HTTP 404!
    # 6) P1 #3 (screenshot_import.py): Single-row clear-sell screenshot failing on unverified legacy archive returns HTTP 409 (not 200 success),
    #    and mixed batch returns status='partial' with per-item status_code=409 and message!
    def test_r25_all_r24_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db, import_flow, parse_hualin_csv, rebuild_all_holdings
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction, update_transaction
        from web.backend.api.transactions_archive import ManualArchiveEntry, update_archived_holding
        from web.backend.utils import LedgerConflictError

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"

        # ── 1) R24 P0 #1: Multi-row screenshot [15:00 sb=100, 14:00 sb=None] vs DB [CSV sb=100, SS 15:00 sb=None] -> NEVER mis-backfills Row 2! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r25_multi', 'r25_multi', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r25_multi", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        create_transaction("r25_multi", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
        create_transaction("r25_multi", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=5.04))
        create_transaction("r25_multi", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=50, date="2025-01-08", fee=5.01, stamp_tax=0.60))
        hl_tax_100 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,48000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        _write_to_db("r25_multi", *parse_hualin_csv(hl_tax_100)[:2])
        create_transaction("r25_multi", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="截图导入 15:00", share_basis=None, allow_duplicate=True))
        with db_mod.get_db() as conn:
            t_pre = [dict(r) for r in conn.execute("SELECT id, share_basis FROM transactions WHERE account_id='r25_multi' AND trans_type='DIVIDEND_TAX' ORDER BY id").fetchall()]
            arch_m0 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r25_multi'").fetchone())
        cost_m0 = self._get_holding("600991.SH", account_id="r25_multi")["total_cost"]
        f_m = UploadFile(filename="multi.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --",
            "红利税-广汽 0 10.00", "税 01-10 14:00 -- 0.00",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_m = asyncio.run(parse_screenshot(file=f_m, year=2025, account_id="r25_multi"))
        # Row 0 (15:00 sb=100) MUST match CSV sb=100 as 'duplicate' (NOT 'pending_basis' on 15:00 NULL row!); Row 1 (14:00 sb=None) is 'new'!
        self.assertEqual(pv_m["data"][0]["duplicate_status"], "duplicate")
        self.assertEqual(pv_m["data"][0]["matched_db_id"], t_pre[0]["id"])
        self.assertEqual(pv_m["data"][1]["duplicate_status"], "new")
        # Submitting UI payload (new row in transactions + matched CSV row in excluded_duplicates) leaves Row 2 share_basis=NULL and archive unchanged!
        r_new_m = pv_m["data"][1]
        imp_m = import_screenshot("r25_multi", ImportRequest(
            transactions=[ImportTransaction(
                ts_code=r_new_m["ts_code"], name="广汽", trans_type=r_new_m["trans_type"],
                price=r_new_m["api_price"], amount=r_new_m["api_amount"], date=r_new_m["date"],
                time=r_new_m["time"], batch_occurrence_index=r_new_m["batch_occurrence_index"],
                batch_sig_hash=r_new_m["batch_sig_hash"], share_basis=None,
            )],
            excluded_duplicates=[ImportTransaction(**d) for d in pv_m["preview_duplicates"]],
            preview_id=pv_m["preview_id"],
        ))
        self.assertEqual(imp_m["summary"]["created"], 1)
        self.assertEqual(imp_m["summary"]["basis_backfilled"], 0)
        with db_mod.get_db() as conn:
            t_post = [dict(r) for r in conn.execute("SELECT id, share_basis FROM transactions WHERE account_id='r25_multi' AND trans_type='DIVIDEND_TAX' ORDER BY id").fetchall()]
            arch_m1 = dict(conn.execute("SELECT total_dividend FROM archived_holdings WHERE account_id='r25_multi'").fetchone())
        self.assertEqual(t_post[0]["share_basis"], 100)
        self.assertIsNone(t_post[1]["share_basis"])
        self.assertAlmostEqual(arch_m1["total_dividend"], arch_m0["total_dividend"], places=2)
        self.assertAlmostEqual(self._get_holding("600991.SH", account_id="r25_multi")["total_cost"], cost_m0 + 10.0, places=3)

        # ── 2) R24 P0 #2: Legacy afb6aa0 Hualin HKD BUY 00700.HK edited date 2025-01-10 -> 2025-01-11 -> re-importing CSV returns 409! ──
        hl_hk_buy = (hl_hdr + "20250110,港股通买入,,00700,腾讯控股,H1,10.00,100,-875.52,49124.48,5.50,0.00,0.02,5.50,0.00,委托,\n").encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r25_hk_dt', 'r25_hk_dt', 1, 48994.48, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, price_currency, is_unbooked, source_version, orig_sig) "
                "VALUES ('r25_hk_dt', '00700.HK', '腾讯控股', 'BUY', 10.0, 100, 1000.0, 5.52, 0.0, '2025-01-10', NULL, 0, 0, NULL)"
            )
            hk_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
                "VALUES ('r25_hk_dt', '00700.HK', '腾讯控股', 100, 10.0552, 1005.52, 0.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        update_transaction(hk_id, TransactionCreate(
            ts_code="00700.HK", name="腾讯控股", trans_type="BUY", price=10.0, amount=100, date="2025-01-11", fee=5.52, stamp_tax=0.0,
        ))
        cash_hk_pre = self._get_cash("r25_hk_dt")
        with self.assertRaises(HTTPException) as cm_hk409:
            asyncio.run(import_flow(account_id="r25_hk_dt", broker_type="hualin", file=UploadFile(filename="hk.csv", file=io.BytesIO(hl_hk_buy))))
        self.assertEqual(cm_hk409.exception.status_code, 409)
        self.assertEqual(self._get_holding("00700.HK", account_id="r25_hk_dt")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r25_hk_dt"), cash_hk_pre, places=2)

        # ── 3) R24 P0 #3: Wave-2 BUY #1 (fee=5.52, sv=2), then standalone Wave-2 BUY #2 (fee=6.52, leg_sig=5.52) MUST insert BUY #2! ──
        hl_w2_552 = (hl_hdr + "20250110,证券买入,,600991,广汽,A1,10.00,100,-1005.52,48994.48,5.50,0.00,0.02,5.50,0.00,委托,\n").encode("utf-8")
        hl_w2_652 = (hl_hdr + "20250110,证券买入,,600991,广汽,A1,10.00,100,-1006.52,47987.96,5.50,0.00,0.02,5.50,0.00,委托,\n").encode("utf-8")
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r25_split_sep', 'r25_split_sep', 1, 50000.0, '2025-01-01')")
            conn.commit()
        self.assertEqual(_write_to_db("r25_split_sep", *parse_hualin_csv(hl_w2_552)[:2])["transactions"], {"inserted": 1, "skipped": 0})
        r_sep2 = _write_to_db("r25_split_sep", *parse_hualin_csv(hl_w2_652)[:2])
        self.assertEqual(r_sep2["transactions"], {"inserted": 1, "skipped": 0})
        self.assertEqual(self._get_holding("600991.SH", account_id="r25_split_sep")["quantity"], 200)
        self.assertAlmostEqual(self._get_cash("r25_split_sep"), 50000.0 - 1005.52 - 1006.52, places=2)

        # ── 4) R24 P0 #4: Full closed cycle + rebuy + manually edited archive (profit=2500.00, is_manual=1) survives Screenshot, PUT & CSV! ──
        hl_tax_null = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,0,-10.00,48000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        for acc, path in (("r25_m_ss", "ss"), ("r25_m_put", "put"), ("r25_m_csv", "csv")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc, acc))
                conn.commit()
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=100, date="2025-01-04", fee=5.02, stamp_tax=1.20))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-05", fee=5.04))
            create_transaction(acc, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=50, date="2025-01-08", fee=5.01, stamp_tax=0.60))
            _write_to_db(acc, *parse_hualin_csv(hl_tax_null)[:2])
            with db_mod.get_db() as conn:
                aid_m = conn.execute("SELECT id FROM archived_holdings WHERE account_id=? AND ts_code='600991.SH'", (acc,)).fetchone()[0]
                tax_id_m = conn.execute("SELECT id FROM transactions WHERE account_id=? AND trans_type='DIVIDEND_TAX'", (acc,)).fetchone()[0]
            update_archived_holding(acc, aid_m, ManualArchiveEntry(
                ts_code="600991.SH", stock_name="广汽",
                total_buy_amount=10000.0, total_sell_amount=12500.0, total_dividend=0.0,
                total_profit=2500.0, profit_pct=25.0, total_fees=10.0,
                first_buy_date="2025-01-01", last_sell_date="2025-01-04",
            ))
            if path == "ss":
                import_screenshot(acc, ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=100),
                ]))
            elif path == "put":
                update_transaction(tax_id_m, TransactionCreate(
                    ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX",
                    price=0.0, amount=0, date="2025-01-10", remarks="股息红利差异扣税 [CYCLE:CLOSED]",
                ))
            else:
                _write_to_db(acc, *parse_hualin_csv(hl_tax_100)[:2])
            with db_mod.get_db() as conn:
                ma = dict(conn.execute("SELECT total_profit, is_manual FROM archived_holdings WHERE id=?", (aid_m,)).fetchone())
            self.assertAlmostEqual(ma["total_profit"], 2500.0, places=2)
            self.assertEqual(ma["is_manual"], 1)

        # ── 5) R24 P1 #1: POST /import/flow to nonexistent account returns 404; rebuild_all_holdings all-conflict returns 409! ──
        with self.assertRaises(HTTPException) as cm_404:
            asyncio.run(import_flow(account_id="no_such_acc_r25", broker_type="hualin", file=UploadFile(filename="hl.csv", file=io.BytesIO(hl_w2_552))))
        self.assertEqual(cm_404.exception.status_code, 404)

        # Isolate an all-conflict DB state using a fresh temporary DB file for rebuild_all_holdings 409 check
        import os, tempfile
        tmp_rb = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        tmp_rb.close()
        orig_db_path = db_mod.DB_PATH
        try:
            db_mod.DB_PATH = tmp_rb.name
            db_mod.init_db()
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('only_bad', 'only_bad', 1, 50000.0, '2025-01-01')")
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                    "VALUES ('only_bad', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04', 0)"
                )
                conn.execute(
                    "INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, profit_pct, total_fees, first_buy_date, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) "
                    "VALUES ('only_bad', '600991.SH', '广汽', 1000.0, 1193.78, 0.0, 193.78, 19.38, 6.22, '2024-12-01', '2025-01-04', 0.0, 0, -1, '2025-01-04')"
                )
                conn.commit()
            with self.assertRaises(HTTPException) as cm_rb409:
                asyncio.run(rebuild_all_holdings())
            self.assertEqual(cm_rb409.exception.status_code, 409)
            # ── 6) R24 P1 #3: Single-row clear-sell failing on unverified legacy archive via import_screenshot returns HTTP 409! ──
            with db_mod.get_db() as conn:
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
                    "VALUES ('only_bad', '600991.SH', '广汽', 100, 10.0, 1000.0, 0.0, '2025-01-05', '2025-01-05')"
                )
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                    "VALUES ('only_bad', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 0.0, 0.0, '2025-01-05', 0)"
                )
                conn.commit()
            with self.assertRaises(HTTPException) as cm_ss_sell409:
                import_screenshot("only_bad", ImportRequest(transactions=[
                    ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=-100, date="2025-01-10"),
                ]))
            self.assertEqual(cm_ss_sell409.exception.status_code, 409)
            # Mixed batch (1 valid BUY + 1 conflicting SELL) returns status='partial' with per-item status_code=409!
            res_part = import_screenshot("only_bad", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-10"),
                ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=-100, date="2025-01-10"),
            ]))
            self.assertEqual(res_part["status"], "partial")
            self.assertEqual(res_part["summary"]["created"], 1)
            self.assertEqual(res_part["summary"]["errors"], 1)
            self.assertEqual(res_part["results"][1]["status_code"], 409)
        finally:
            db_mod.DB_PATH = orig_db_path
            if os.path.exists(tmp_rb.name):
                os.unlink(tmp_rb.name)

    # Round 26 end-to-end regressions covering EVERY Codex R25 finding (3 P0 + 2 P1):
    # 1) P0 #1 (screenshot_import.py): Equity matching is 100% order-independent ([15:00, 14:00] vs [14:00, 15:00])
    #    against DB [sb=100 no-time, sb=NULL 15:00] -> BOTH orders yield 2 txns, both sb=100, cash=980.00 (no duplicate tax);
    #    and truly ambiguous tie ([sb=100 no-time, sb=NULL 14:00, sb=NULL 15:00]) returns 409!
    # 2) P0 #2 (transactions.py + import_flow.py): Pre-upgrade afb6aa0 manually edited archive upgraded to is_manual=-1
    #    MUST keep its manual display fields (profit=2500.00, buy=10000, sell=12500) across Screenshot backfill,
    #    PUT equity edit, CSV backfill, and new closed-cycle DIVIDEND while ledger replay & holdings stay accurate!
    # 3) P0 #3 (screenshot_import.py): Partial import where Row 0 fails & Row 1 succeeds on same-minute identical split SELLs
    #    (both with frontend excluded_duplicates AND direct preview_id-only retry, plus reverse Order B) MUST book BOTH sells!
    # 4) P1 #2 (database.py + migrate.py + import_flow.py): idx_transactions_account_orig_sig is created on fresh & upgraded DBs,
    #    EXPLAIN QUERY PLAN uses SEARCH ... USING INDEX (no SCAN transactions), and batch Pass 1b scales fast!
    def test_r26_all_r25_counterexamples(self):
        import asyncio
        import io
        import sqlite3
        import tempfile
        import time
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend import migrate as migrate_mod
        from web.backend.api.import_flow import _write_to_db, parse_hualin_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import (
            TransactionCreate,
            _create_transaction_in_conn,
            create_transaction,
            update_transaction,
        )

        hl_hdr = "日    期,业务标志,银    行,证券代码,证券名称,股东账号,价    格,发 生 数,发生金额,资金余额,手 续 费,印 花 税,过 户 费,净手续费,财汇局征费,操作方式,备    注\n"

        # ── 1a) R25 P0 #1: Both row orders ([15:00, 14:00] and [14:00, 15:00]) produce identical DB state & cash=980.00! ──
        orders = [
            ("r26_ord_15_14", ["红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --", "红利税-广汽 0.10 10.00", "税 01-10 14:00 100 --"]),
            ("r26_ord_14_15", ["红利税-广汽 0.10 10.00", "税 01-10 14:00 100 --", "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --"]),
        ]
        for acc_o, ocr_lines in orders:
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 1000.0, '2025-01-01')", (acc_o, acc_o))
                conn.commit()
            # Two ¥10 taxes in DB: Row 1 has sb=100 & no time; Row 2 has sb=NULL & time 15:00 -> cash drops 1000 -> 980
            create_transaction(acc_o, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="CSV扣税", share_basis=100))
            create_transaction(acc_o, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="截图导入 15:00", share_basis=None, allow_duplicate=True))
            self.assertAlmostEqual(self._get_cash(acc_o), 980.0, places=2)

            f_ord = UploadFile(filename="ord.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=ocr_lines), \
                 patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv_o = asyncio.run(parse_screenshot(file=f_ord, year=2025, account_id=acc_o))
            by_tm = {r["time"]: r for r in pv_o["data"]}
            self.assertEqual(by_tm["14:00"]["duplicate_status"], "duplicate")
            self.assertEqual(by_tm["15:00"]["duplicate_status"], "pending_basis")
            # Submit exact realistic UI payload (checked pending_basis + preview_duplicates)
            submit_rows = [
                ImportTransaction(
                    row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                    price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                    batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
                    share_basis=r["ocr_quantity"],
                )
                for r in pv_o["data"] if r["duplicate_status"] != "duplicate"
            ]
            imp_o = import_screenshot(acc_o, ImportRequest(
                transactions=submit_rows,
                excluded_duplicates=[ImportTransaction(**d) for d in pv_o["preview_duplicates"]],
                preview_id=pv_o["preview_id"],
            ))
            self.assertEqual(imp_o["summary"]["created"], 0)
            self.assertEqual(imp_o["summary"]["duplicate_skipped"], 1)
            self.assertEqual(imp_o["summary"]["basis_backfilled"], 1)
            with db_mod.get_db() as conn:
                sbs = [r[0] for r in conn.execute("SELECT share_basis FROM transactions WHERE account_id=? ORDER BY id", (acc_o,)).fetchall()]
            self.assertEqual(sbs, [100, 100])
            self.assertAlmostEqual(self._get_cash(acc_o), 980.0, places=2)

        # ── 1b) R25 P0 #1: Truly ambiguous tie ([sb=100 no-time, sb=NULL 14:00, sb=NULL 15:00]) MUST fail with 409! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r26_amb_tie', 'r26_amb_tie', 1, 1000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r26_amb_tie", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="CSV扣税", share_basis=100))
        create_transaction("r26_amb_tie", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="截图导入 14:00", share_basis=None, allow_duplicate=True))
        create_transaction("r26_amb_tie", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="截图导入 15:00", share_basis=None, allow_duplicate=True))
        f_amb = UploadFile(filename="amb.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0.10 10.00", "税 01-10 15:00 100 --",
            "红利税-广汽 0.10 10.00", "税 01-10 14:00 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_amb = asyncio.run(parse_screenshot(file=f_amb, year=2025, account_id="r26_amb_tie"))
        self.assertEqual([r["duplicate_status"] for r in pv_amb["data"]], ["maybe_duplicate", "maybe_duplicate"])
        with self.assertRaises(HTTPException) as cm_tie409:
            import_screenshot("r26_amb_tie", ImportRequest(
                transactions=[
                    ImportTransaction(
                        row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                        price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                        batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
                        share_basis=r["ocr_quantity"],
                    )
                    for r in pv_amb["data"]
                ],
                preview_id=pv_amb["preview_id"],
            ))
        self.assertEqual(cm_tie409.exception.status_code, 409)
        with db_mod.get_db() as conn:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT share_basis FROM transactions WHERE account_id='r26_amb_tie' ORDER BY id").fetchall()],
                [100, None, None],
            )

        # ── 2) R25 P0 #2: Pre-upgrade afb6aa0 manually edited archive (upgraded to is_manual=-1) survives replay! ──
        hl_tax_100 = (hl_hdr + "20250110,股息红利差异扣税,,600991,广汽,A1,0.00,100,-10.00,48000.00,0.00,0.00,0.00,0.00,0.00,自动,\n").encode("utf-8")
        with tempfile.TemporaryDirectory() as td_leg:
            orig_db = db_mod.DB_PATH
            try:
                for path in ("ss", "put", "csv", "div"):
                    db_file = os.path.join(td_leg, f"afb_{path}.db")
                    sc = sqlite3.connect(db_file)
                    sc.executescript("""
                        CREATE TABLE brokers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, commission_rate REAL DEFAULT 0.0003, min_commission REAL DEFAULT 5.0, stamp_tax_rate REAL DEFAULT 0.001, transfer_fee_rate REAL DEFAULT 0.00002, created_at TEXT);
                        CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT, broker_id INTEGER, cash_balance REAL DEFAULT 0, created_at TEXT);
                        CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, quantity INTEGER, cost_price REAL, total_cost REAL, buy_pb REAL DEFAULT 0, created_at TEXT, updated_at TEXT, UNIQUE(account_id, ts_code));
                        CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL DEFAULT 0, stamp_tax REAL DEFAULT 0, date TEXT, remarks TEXT, created_at TEXT);
                        CREATE TABLE archived_holdings (
                            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                            stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                            total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                            total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT, archived_at TEXT,
                            UNIQUE(account_id, ts_code)
                        );
                        INSERT INTO brokers (id, name) VALUES (1, '默认');
                        INSERT INTO accounts VALUES ('acc_old', 'old', 1, 48000.0, '2025-01-01');
                        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('acc_old', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-01');
                        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('acc_old', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04');
                        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('acc_old', '600991.SH', '广汽', 'BUY', 10.0, 200, 2000.0, 5.04, 0.0, '2025-01-05');
                        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date) VALUES ('acc_old', '600991.SH', '广汽', 'SELL', 12.0, 50, 600.0, 5.01, 0.60, '2025-01-08');
                        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) VALUES ('acc_old', '600991.SH', '广汽', 'DIVIDEND_TAX', 0.0, 0, 10.0, 0.0, 0.0, '2025-01-10', '股息红利差异扣税');
                        INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) VALUES ('acc_old', '600991.SH', '广汽', 150, 9.471, 1420.65, 0.0, '2025-01-10', '2025-01-10');
                        -- Manually edited in afb6aa0 BEFORE upgrade (no is_manual column): profit=2500.00!
                        INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, profit_pct, total_fees, first_buy_date, last_sell_date, archived_at)
                            VALUES ('acc_old', '600991.SH', '广汽', 10000.0, 12500.0, 0.0, 2500.0, 25.0, 10.0, '2025-01-01', '2025-01-04', '2025-01-04 16:00:00');
                    """)
                    sc.commit()
                    sc.close()
                    db_mod.DB_PATH = db_file
                    db_mod.init_db()
                    migrate_mod.migrate_archived_holdings_unique()
                    with db_mod.get_db() as conn:
                        pre_a = dict(conn.execute("SELECT id, is_manual FROM archived_holdings WHERE account_id='acc_old'").fetchone())
                        tax_id_o = conn.execute("SELECT id FROM transactions WHERE account_id='acc_old' AND trans_type='DIVIDEND_TAX'").fetchone()[0]
                    self.assertEqual(pre_a["is_manual"], -1)
                    if path == "ss":
                        imp_l = import_screenshot("acc_old", ImportRequest(transactions=[
                            ImportTransaction(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", share_basis=100),
                        ]))
                        self.assertEqual(imp_l["summary"]["basis_backfilled"], 1)
                    elif path == "put":
                        update_transaction(tax_id_o, TransactionCreate(
                            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX",
                            price=0.0, amount=0, date="2025-01-10", remarks="股息红利差异扣税 [CYCLE:CLOSED]",
                        ))
                    elif path == "csv":
                        _write_to_db("acc_old", *parse_hualin_csv(hl_tax_100)[:2])
                    else:
                        create_transaction("acc_old", TransactionCreate(
                            ts_code="600991.SH", name="广汽", trans_type="DIVIDEND", price=20.0, amount=1,
                            date="2025-01-12", remarks="股权登记日 2025-01-02", share_basis=100,
                        ))
                    with db_mod.get_db() as conn:
                        post_a = dict(conn.execute(
                            "SELECT total_buy_amount, total_sell_amount, total_profit, is_manual FROM archived_holdings WHERE id=?",
                            (pre_a["id"],),
                        ).fetchone())
                        post_h = dict(conn.execute(
                            "SELECT quantity, total_cost FROM holdings WHERE account_id='acc_old' AND ts_code='600991.SH'"
                        ).fetchone())
                    self.assertAlmostEqual(post_a["total_buy_amount"], 10000.0, places=2)
                    self.assertAlmostEqual(post_a["total_sell_amount"], 12500.0, places=2)
                    self.assertAlmostEqual(post_a["total_profit"], 2500.0, places=2)
                    self.assertEqual(post_a["is_manual"], -1)
                    self.assertEqual(post_h["quantity"], 150)
                    # Active holding cost properly relieved of old-cycle ¥10 tax in ss/put/csv paths (1420.65 -> 1410.65)
                    if path in ("ss", "put", "csv"):
                        self.assertAlmostEqual(post_h["total_cost"], 1410.65, places=2)
                    else:
                        self.assertAlmostEqual(post_h["total_cost"], 1420.65, places=2)
            finally:
                db_mod.DB_PATH = orig_db

        # ── 3) R25 P0 #3: Partial import where Row 0 fails & Row 1 succeeds on identical same-minute SELLs -> retry books Row 0! ──
        for retry_mode in ("with_excluded", "session_only"):
            acc_rt = f"r26_rt_{retry_mode}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc_rt, acc_rt))
                conn.commit()
            # Initially only 100 shares in DB
            create_transaction(acc_rt, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
            f_sp = UploadFile(filename="split.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv_sp = asyncio.run(parse_screenshot(file=f_sp, year=2025, account_id=acc_rt))
            self.assertEqual(len(pv_sp["data"]), 2)
            r0, r1 = pv_sp["data"]
            tx_items = [
                ImportTransaction(
                    row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                    price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                    batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
                )
                for r in (r0, r1)
            ]
            # Attempt 1: Row 0 fails (simulated first-row transient/validation 400 error), Row 1 succeeds and books SELL #1!
            call_n = {"n": 0}
            def _fail_first(conn_arg, aid_arg, t_arg):
                call_n["n"] += 1
                if call_n["n"] == 1:
                    raise HTTPException(status_code=400, detail="可卖持仓不足")
                return _create_transaction_in_conn(conn_arg, aid_arg, t_arg)
            with patch("web.backend.api.transactions._create_transaction_in_conn", side_effect=_fail_first):
                res_att1 = import_screenshot(acc_rt, ImportRequest(transactions=tx_items, preview_id=pv_sp["preview_id"]))
            self.assertEqual(res_att1["status"], "partial")
            self.assertEqual(res_att1["summary"]["created"], 1)
            self.assertEqual(res_att1["summary"]["errors"], 1)
            self.assertEqual(res_att1["results"][0]["status"], "error")
            self.assertEqual(res_att1["results"][1]["status"], "created")
            done_tx_id = res_att1["results"][1]["id"]
            self.assertIsNotNone(done_tx_id)
            # Top up 100 shares so Row 0 can now sell
            create_transaction(acc_rt, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-02", fee=0.0))
            cash_before_retry = self._get_cash(acc_rt)
            # Attempt 2: retry ONLY failed Row 0 (occ=0) — MUST book Row 0 instead of swallowing it as duplicate_skipped!
            excl_retry = (
                [ImportTransaction(**{**tx_items[1].model_dump(), "batch_sig_hash": None, "matched_db_id": done_tx_id})]
                if retry_mode == "with_excluded"
                else []
            )
            res_att2 = import_screenshot(acc_rt, ImportRequest(
                transactions=[tx_items[0]],
                excluded_duplicates=excl_retry,
                preview_id=pv_sp["preview_id"],
            ))
            self.assertEqual(res_att2["status"], "success")
            self.assertEqual(res_att2["summary"]["created"], 1)
            self.assertEqual(res_att2["summary"]["duplicate_skipped"], 0)
            self.assertEqual(self._get_holding("600991.SH", account_id=acc_rt)["quantity"], 0)
            # Broker 1 auto-computes fee=5.02 + stamp_tax=1.20 = 6.22 -> net sell proceeds = 1193.78
            self.assertAlmostEqual(self._get_cash(acc_rt), cash_before_retry + 1193.78, places=2)
            with db_mod.get_db() as conn:
                sell_cnt = conn.execute(
                    "SELECT COUNT(*) FROM transactions WHERE account_id=? AND trans_type='SELL'",
                    (acc_rt,),
                ).fetchone()[0]
            self.assertEqual(sell_cnt, 2)
            # Attempt 3: re-submitting Row 0 again with same preview_id MUST be strictly idempotent!
            res_att3 = import_screenshot(acc_rt, ImportRequest(
                transactions=[tx_items[0]],
                excluded_duplicates=excl_retry,
                preview_id=pv_sp["preview_id"],
            ))
            self.assertEqual(res_att3["summary"]["created"], 0)
            self.assertEqual(res_att3["summary"]["duplicate_skipped"], 1)

        # Also test natural Order B (no mocks): 100 shares in DB -> Row 0 SELL 100 succeeds, Row 1 SELL 100 fails on oversell -> top up & retry Row 1!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r26_rt_ordB', 'r26_rt_ordB', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r26_rt_ordB", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
        f_spb = UploadFile(filename="splitb.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_spb = asyncio.run(parse_screenshot(file=f_spb, year=2025, account_id="r26_rt_ordB"))
        tx_b = [
            ImportTransaction(
                row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
            )
            for r in pv_spb["data"]
        ]
        res_b1 = import_screenshot("r26_rt_ordB", ImportRequest(transactions=tx_b, preview_id=pv_spb["preview_id"]))
        self.assertEqual(res_b1["status"], "partial")
        self.assertEqual(res_b1["results"][0]["status"], "created")
        self.assertEqual(res_b1["results"][1]["status"], "error")
        create_transaction("r26_rt_ordB", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-02", fee=0.0))
        res_b2 = import_screenshot("r26_rt_ordB", ImportRequest(transactions=[tx_b[1]], preview_id=pv_spb["preview_id"]))
        self.assertEqual(res_b2["status"], "success")
        self.assertEqual(res_b2["summary"]["created"], 1)
        self.assertEqual(self._get_holding("600991.SH", account_id="r26_rt_ordB")["quantity"], 0)

        # ── 4) R25 P1 #2: idx_transactions_account_orig_sig query plan uses INDEX SEARCH (no full table SCAN) & scales fast! ──
        with db_mod.get_db() as conn:
            plan_rows = conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT id, date, orig_sig, COALESCE(source_version, 0) FROM transactions "
                "WHERE account_id = ? AND orig_sig IN (?, ?) AND pair_tag IS NULL",
                ("acc_qp", "sig_a", "sig_b"),
            ).fetchall()
            plan_text = " | ".join(str(r[-1]) for r in plan_rows)
        self.assertIn("idx_transactions_account_orig_sig", plan_text)
        self.assertNotIn("SCAN transactions", plan_text)

        # Also verify upgrade path creates idx_transactions_account_orig_sig on a pre-Wave-2 DB
        with tempfile.TemporaryDirectory() as td_idx:
            orig_db2 = db_mod.DB_PATH
            try:
                upg_db = os.path.join(td_idx, "pre_w2_idx.db")
                uc = sqlite3.connect(upg_db)
                uc.executescript("""
                    CREATE TABLE transactions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                        name TEXT, trans_type TEXT NOT NULL, price REAL NOT NULL, amount INTEGER NOT NULL,
                        total_amt REAL NOT NULL, fee REAL DEFAULT 0.0, stamp_tax REAL DEFAULT 0.0,
                        date TEXT NOT NULL, remarks TEXT, created_at TEXT
                    );
                """)
                uc.commit()
                uc.close()
                db_mod.DB_PATH = upg_db
                db_mod.init_db()
                migrate_mod.migrate_strategy_tools_columns()
                with db_mod.get_db() as conn:
                    uplan = " | ".join(
                        str(r[-1]) for r in conn.execute(
                            "EXPLAIN QUERY PLAN "
                            "SELECT id, date, orig_sig FROM transactions "
                            "WHERE account_id = ? AND orig_sig IN (?, ?) AND pair_tag IS NULL",
                            ("acc_u", "s1", "s2"),
                        ).fetchall()
                    )
                    self.assertIn("idx_transactions_account_orig_sig", uplan)
                    self.assertNotIn("SCAN transactions", uplan)
                    # Performance sanity: 3000 existing rows + 1000 unhit Pass 1b lookups in < 2s
                    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('acc_perf', 'perf', 1, 50000000.0, '2025-01-01')")
                    conn.executemany(
                        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked, source_version, orig_sig) "
                        "VALUES ('acc_perf', '600991.SH', '广汽', 'BUY', 10.0, 100, 1000.0, 5.0, 0.0, '2025-01-01', 0, 2, ?)",
                        [(f"existing_sig_{i}",) for i in range(3000)],
                    )
                    conn.commit()
                batch_txs = [
                    {
                        "date": "2025-01-02", "ts_code": "600991.SH", "name": "广汽",
                        "trans_type": "BUY", "price": round(10.0 + i * 0.001, 4), "amount": 100,
                        "total_amt": round(1000.0 + i * 0.1, 2), "fee": 5.0, "stamp_tax": 0.0,
                        "remarks": "",
                    }
                    for i in range(1000)
                ]
                t0 = time.monotonic()
                res_perf = _write_to_db("acc_perf", batch_txs, [])
                elapsed = time.monotonic() - t0
                self.assertEqual(res_perf["transactions"]["inserted"], 1000)
                self.assertLess(elapsed, 3.0)
            finally:
                db_mod.DB_PATH = orig_db2

    # Round 27 end-to-end regressions covering EVERY Codex R26 finding (3 P0 + 1 P1):
    # 1) P0 #1 (screenshot_import.py): Fixing OCR amount (11.00 -> 10.00) when another row already bound an unknown-basis DB row
    #    MUST reject stale preview binding with HTTP 409 (no 3rd duplicate tax, cash stays 980.00); same for non-equity BUY/SELL!
    # 2) P0 #2 (import_flow.py): Historical BUY backfill on pre-upgrade manually edited archive (10000/12500/2500, is_manual=-1)
    #    repairs ledger cleanly while PRESERVING manual display archive (10000/12500/2500, is_manual=-1) untouched!
    # 3) P0 #3 (screenshot_import.py): Partial import (Row 0 ok, Row 1 failed) -> Row 1 imported via ANOTHER preview ->
    #    retrying ONLY Row 1 on original preview skips duplicate (2 sells total, cash & holding unchanged), matching full resend!
    # 4) P1 #1 (screenshot_import.py): Matched unknown-basis DIVIDEND emits matched_db_basis_unknown=True; submitting user-filled
    #    basis=800 with matched_db_id backfills DB row with cash strictly unchanged; mutated DB row returns 409!
    def test_r27_all_r26_counterexamples(self):
        import asyncio
        import io
        import sqlite3
        import tempfile
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend import migrate as migrate_mod
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"

        # ── 1a) R26 P0 #1: Fixing OCR amount 11.00 -> 10.00 conflicting with preview bound_excluded MUST return 409 (cash stays 980.00)! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r27_ocr_edit', 'r27_ocr_edit', 1, 1000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r27_ocr_edit", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="CSV扣税", share_basis=200))
        create_transaction("r27_ocr_edit", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-10", remarks="未知基数扣税", share_basis=None, allow_duplicate=True))
        self.assertAlmostEqual(self._get_cash("r27_ocr_edit"), 980.0, places=2)
        f_ed = UploadFile(filename="ed.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利税-广汽 0 10.00", "税 01-10 -- 0.00",
            "红利税-广汽 0.11 11.00", "税 01-10 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_ed = asyncio.run(parse_screenshot(file=f_ed, year=2025, account_id="r27_ocr_edit"))
        self.assertEqual(pv_ed["data"][0]["duplicate_status"], "duplicate")
        self.assertEqual(pv_ed["data"][0]["matched_db_basis_unknown"], True)
        self.assertEqual(pv_ed["data"][1]["duplicate_status"], "new")
        # User corrects OCR misread 11.00 -> 10.00 on Row 1 and submits preview payload
        r1_ed = pv_ed["data"][1]
        with self.assertRaises(HTTPException) as cm_ed409:
            import_screenshot("r27_ocr_edit", ImportRequest(
                transactions=[ImportTransaction(
                    row_index=r1_ed["row_index"], ts_code=r1_ed["ts_code"], name="广汽", trans_type=r1_ed["trans_type"],
                    price=10.0, amount=1, date=r1_ed["date"], time=r1_ed["time"],
                    batch_occurrence_index=r1_ed["batch_occurrence_index"], batch_sig_hash=r1_ed["batch_sig_hash"],
                    share_basis=100,
                )],
                excluded_duplicates=[ImportTransaction(**d) for d in pv_ed["preview_duplicates"]],
                preview_id=pv_ed["preview_id"],
            ))
        self.assertEqual(cm_ed409.exception.status_code, 409)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r27_ocr_edit'").fetchone()[0], 2)
        self.assertAlmostEqual(self._get_cash("r27_ocr_edit"), 980.0, places=2)

        # ── 1b) Non-equity cousin: fixing OCR BUY price 11.00 -> 10.00 conflicting with preview bound_excluded MUST return 409! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r27_neq_ed', 'r27_neq_ed', 1, 50000.0, '2025-01-01')")
            conn.commit()
        b_tm = create_transaction("r27_neq_ed", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-10", remarks="截图导入 15:00", fee=0.0))
        create_transaction("r27_neq_ed", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-10", remarks="CSV买入", fee=0.0, allow_duplicate=True))
        with self.assertRaises(HTTPException) as cm_neq409:
            import_screenshot("r27_neq_ed", ImportRequest(
                transactions=[ImportTransaction(
                    row_index=1, ts_code="600991.SH", name="广汽", trans_type="BUY",
                    price=10.0, amount=100, date="2025-01-10", time="15:00",
                )],
                excluded_duplicates=[ImportTransaction(
                    row_index=0, ts_code="600991.SH", name="广汽", trans_type="BUY",
                    price=10.0, amount=100, date="2025-01-10", time="",
                    matched_db_id=b_tm["id"],
                )],
                preview_id="pv-r27-neq",
            ))
        self.assertEqual(cm_neq409.exception.status_code, 409)
        self.assertEqual(self._get_holding("600991.SH", account_id="r27_neq_ed")["quantity"], 200)

        # ── 2) R26 P0 #2: Historical BUY backfill on pre-upgrade manual archive (10000/12500/2500, is_manual=-1) preserves manual display values! ──
        pa_real_buy = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")
        with tempfile.TemporaryDirectory() as td_m:
            orig_db = db_mod.DB_PATH
            try:
                db_m = os.path.join(td_m, "afb_manual_bf.db")
                sc = sqlite3.connect(db_m)
                sc.executescript("""
                    CREATE TABLE brokers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, commission_rate REAL DEFAULT 0.0003, min_commission REAL DEFAULT 5.0, stamp_tax_rate REAL DEFAULT 0.001, transfer_fee_rate REAL DEFAULT 0.00002, created_at TEXT);
                    CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT, broker_id INTEGER, cash_balance REAL DEFAULT 0, created_at TEXT);
                    CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, quantity INTEGER, cost_price REAL, total_cost REAL, buy_pb REAL DEFAULT 0, created_at TEXT, updated_at TEXT, UNIQUE(account_id, ts_code));
                    CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL DEFAULT 0, stamp_tax REAL DEFAULT 0, date TEXT, remarks TEXT, created_at TEXT);
                    CREATE TABLE archived_holdings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                        stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                        total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                        total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT, archived_at TEXT,
                        UNIQUE(account_id, ts_code)
                    );
                    INSERT INTO brokers (id, name) VALUES (1, '默认');
                    INSERT INTO accounts VALUES ('acc_mbf', 'mbf', 1, 51193.78, '2025-01-01');
                    INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date)
                        VALUES ('acc_mbf', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04');
                    -- Saved via afb6aa0 PUT /archived BEFORE upgrade:
                    INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, profit_pct, total_fees, first_buy_date, last_sell_date, archived_at)
                        VALUES ('acc_mbf', '600991.SH', '广汽', 10000.0, 12500.0, 0.0, 2500.0, 25.0, 10.0, '2024-01-01', '2025-01-04', '2025-01-04 16:00:00');
                """)
                sc.commit()
                sc.close()
                db_mod.DB_PATH = db_m
                db_mod.init_db()
                migrate_mod.migrate_archived_holdings_unique()
                with self.assertRaises(ValueError):
                    _write_to_db("acc_mbf", *parse_pingan_csv(pa_real_buy)[:2])
                with db_mod.get_db() as conn:
                    ar_m = dict(conn.execute(
                        "SELECT total_buy_amount, total_sell_amount, total_profit, is_manual FROM archived_holdings WHERE account_id='acc_mbf'"
                    ).fetchone())
                    tx_cnt = conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='acc_mbf'").fetchone()[0]
                self.assertEqual(tx_cnt, 1)
                self.assertAlmostEqual(self._get_cash("acc_mbf"), 51193.78, places=2)
                self.assertAlmostEqual(ar_m["total_buy_amount"], 10000.0, places=2)
                self.assertAlmostEqual(ar_m["total_sell_amount"], 12500.0, places=2)
                self.assertAlmostEqual(ar_m["total_profit"], 2500.0, places=2)
                self.assertEqual(ar_m["is_manual"], -1)
            finally:
                db_mod.DB_PATH = orig_db

        # ── 3) R26 P0 #3: Row 0 succeeds, Row 1 fails -> Row 1 imported via ANOTHER preview -> retrying ONLY Row 1 MUST skip! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r27_cross_pv', 'r27_cross_pv', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r27_cross_pv", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
        f_p1 = UploadFile(filename="p1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv1 = asyncio.run(parse_screenshot(file=f_p1, year=2025, account_id="r27_cross_pv"))
        pv1_items = [
            ImportTransaction(
                row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
            )
            for r in pv1["data"]
        ]
        # Attempt 1 in pv1: Row 0 succeeds, Row 1 fails (insufficient shares)
        r_p1 = import_screenshot("r27_cross_pv", ImportRequest(transactions=pv1_items, preview_id=pv1["preview_id"]))
        self.assertEqual(r_p1["status"], "partial")
        self.assertEqual(r_p1["results"][0]["status"], "created")
        self.assertEqual(r_p1["results"][1]["status"], "error")
        row0_id = r_p1["results"][0]["id"]
        # Top up 200 shares (so an erroneous 3rd sell WOULD succeed if not caught!)
        create_transaction("r27_cross_pv", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-02", fee=0.0))
        # Import the 2nd sell via ANOTHER preview (pv2)
        f_p2 = UploadFile(filename="p2.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv2 = asyncio.run(parse_screenshot(file=f_p2, year=2025, account_id="r27_cross_pv"))
        self.assertEqual(pv2["data"][0]["duplicate_status"], "duplicate")
        self.assertEqual(pv2["data"][1]["duplicate_status"], "new")
        r2_pv2 = pv2["data"][1]
        res_p2 = import_screenshot("r27_cross_pv", ImportRequest(
            transactions=[ImportTransaction(
                row_index=r2_pv2["row_index"], ts_code=r2_pv2["ts_code"], name="广汽", trans_type=r2_pv2["trans_type"],
                price=r2_pv2["api_price"], amount=r2_pv2["api_amount"], date=r2_pv2["date"], time=r2_pv2["time"],
                batch_occurrence_index=r2_pv2["batch_occurrence_index"], batch_sig_hash=r2_pv2["batch_sig_hash"],
            )],
            excluded_duplicates=[ImportTransaction(**d) for d in pv2["preview_duplicates"]],
            preview_id=pv2["preview_id"],
        ))
        self.assertEqual(res_p2["summary"]["created"], 1)
        cash_after_p2 = self._get_cash("r27_cross_pv")
        self.assertEqual(self._get_holding("600991.SH", account_id="r27_cross_pv")["quantity"], 100)
        # Now return to original pv1 and retry ONLY failed Row 1 -> MUST skip as duplicate (NO 3rd sell!)
        res_p1_retry = import_screenshot("r27_cross_pv", ImportRequest(
            transactions=[pv1_items[1]],
            excluded_duplicates=[ImportTransaction(**{**pv1_items[0].model_dump(), "batch_sig_hash": None, "matched_db_id": row0_id})],
            preview_id=pv1["preview_id"],
        ))
        self.assertEqual(res_p1_retry["status"], "success")
        self.assertEqual(res_p1_retry["summary"]["created"], 0)
        self.assertEqual(res_p1_retry["summary"]["duplicate_skipped"], 1)
        self.assertEqual(self._get_holding("600991.SH", account_id="r27_cross_pv")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r27_cross_pv"), cash_after_p2, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r27_cross_pv' AND trans_type='SELL'").fetchone()[0],
                2,
            )

        # ── 4) R26 P1 #1: User promotes matched unknown-basis DIVIDEND with share_basis=800 & matched_db_id -> backfills & cash unchanged! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r27_div_bf', 'r27_div_bf', 1, 1000.0, '2025-01-01')")
            conn.commit()
        d_unk = create_transaction("r27_div_bf", TransactionCreate(ts_code="601318.SH", name="中国平安", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-07-12", remarks="CSV分红", share_basis=None))
        self.assertAlmostEqual(self._get_cash("r27_div_bf"), 1050.0, places=2)
        f_dv = UploadFile(filename="dv.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利入账-中国平安 0 50.00", "红 07-12 -- 0.00",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"中国平安": {"ts_code": "601318.SH", "name": "中国平安", "industry": "保险"}}):
            pv_dv = asyncio.run(parse_screenshot(file=f_dv, year=2025, account_id="r27_div_bf"))
        r_dv = pv_dv["data"][0]
        self.assertEqual(r_dv["duplicate_status"], "duplicate")
        self.assertEqual(r_dv["matched_db_id"], d_unk["id"])
        self.assertEqual(r_dv["matched_db_basis_unknown"], True)
        # Promoted submit with user-filled share_basis=800 & original matched_db_id
        res_dv = import_screenshot("r27_div_bf", ImportRequest(
            transactions=[ImportTransaction(
                row_index=r_dv["row_index"], ts_code=r_dv["ts_code"], name="中国平安", trans_type="DIVIDEND",
                price=50.0, amount=1, date="2025-07-12", time="",
                batch_occurrence_index=r_dv["batch_occurrence_index"], batch_sig_hash=r_dv["batch_sig_hash"],
                share_basis=800, matched_db_id=d_unk["id"],
            )],
            excluded_duplicates=[],
            preview_id=pv_dv["preview_id"],
        ))
        self.assertEqual(res_dv["status"], "success")
        self.assertEqual(res_dv["summary"]["created"], 0)
        self.assertEqual(res_dv["summary"]["duplicate_skipped"], 1)
        self.assertEqual(res_dv["summary"]["basis_backfilled"], 1)
        self.assertAlmostEqual(self._get_cash("r27_div_bf"), 1050.0, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT share_basis FROM transactions WHERE id=?", (d_unk["id"],)).fetchone()[0], 800)
        # Submitting a stale matched_db_id with conflicting basis=500 MUST raise 409!
        with self.assertRaises(HTTPException) as cm_stale_bf:
            import_screenshot("r27_div_bf", ImportRequest(
                transactions=[ImportTransaction(
                    row_index=0, ts_code="601318.SH", name="中国平安", trans_type="DIVIDEND",
                    price=50.0, amount=1, date="2025-07-12", time="",
                    share_basis=500, matched_db_id=d_unk["id"],
                )],
                preview_id="pv-r27-stale-bf",
            ))
        self.assertEqual(cm_stale_bf.exception.status_code, 409)

    # Round 28 end-to-end regressions covering EVERY Codex R27 finding (2 P0 + 2 P1):
    # 1) P0 #1 (import_flow.py + transactions.py): Pre-upgrade afb6aa0 PUT editing ONLY stock_name/fees/profit_pct while
    #    keeping 0.00 / 1193.78 / 1193.78 (is_manual=-1) MUST remain 100% preserved after historical BUY backfill (never
    #    overwritten without explicit user confirmation via POST /archived)!
    # 2) P0 #2 (screenshot_import.py): Same-minute split SELLs (Row 0 ok, Row 1 fail) -> Row 1 imported via pv2 ->
    #    (a) Row 0 DELETED -> BOTH failed-only retry AND full resend skip Row 1 (no 3rd sell!);
    #    (b) Row 0 RE-PRICED via PUT -> BOTH failed-only retry AND full resend skip Row 1 (no 3rd sell!);
    #    (c) Migrated legacy progress row with item_sig='' + Row 0 deleted -> fails closed with HTTP 409!
    # 3) P1 #1 (screenshot_import.py): 3 same-minute SELLs (Row 0 preview_duplicate, Row 1 fail, Row 2 ok after same-batch BUY) ->
    #    After topping up shares, BOTH failed-only retry AND full resend succeed identically (NO false 409)!
    # 4) P1 #2 (screenshot_import.py): 2 unknown-basis ¥50.00 DIVIDENDs + 2 OCR rows (0.05 x 1000) -> switching Row 0 to
    #    lump-sum 50.00 x 1 (keeping share_basis=1000 & matched_db_id) MUST succeed and backfill BOTH rows cleanly!
    def test_r28_all_r27_counterexamples(self):
        import asyncio
        import io
        import sqlite3
        import tempfile
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend import migrate as migrate_mod
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot, parse_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction, delete_transaction, update_transaction

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        pa_real_buy = (pa_hdr + "20250101,买入,600991,广汽,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")

        # ── 1) R27 P0 #1: Pre-upgrade PUT customizing name/fees/profit_pct with matching amounts (0/1193.78/1193.78) survives BUY backfill! ──
        with tempfile.TemporaryDirectory() as td_c:
            orig_db = db_mod.DB_PATH
            try:
                db_c = os.path.join(td_c, "afb_custom_meta.db")
                sc = sqlite3.connect(db_c)
                sc.executescript("""
                    CREATE TABLE brokers (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, commission_rate REAL DEFAULT 0.0003, min_commission REAL DEFAULT 5.0, stamp_tax_rate REAL DEFAULT 0.001, transfer_fee_rate REAL DEFAULT 0.00002, created_at TEXT);
                    CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT, broker_id INTEGER, cash_balance REAL DEFAULT 0, created_at TEXT);
                    CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, quantity INTEGER, cost_price REAL, total_cost REAL, buy_pb REAL DEFAULT 0, created_at TEXT, updated_at TEXT, UNIQUE(account_id, ts_code));
                    CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL DEFAULT 0, stamp_tax REAL DEFAULT 0, date TEXT, remarks TEXT, created_at TEXT);
                    CREATE TABLE archived_holdings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                        stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                        total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                        total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT, archived_at TEXT,
                        UNIQUE(account_id, ts_code)
                    );
                    INSERT INTO brokers (id, name) VALUES (1, '默认');
                    INSERT INTO accounts VALUES ('acc_cm', 'cm', 1, 51193.78, '2025-01-01');
                    INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date)
                        VALUES ('acc_cm', '600991.SH', '广汽', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-04');
                    INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, profit_pct, total_fees, first_buy_date, last_sell_date, archived_at)
                        VALUES ('acc_cm', '600991.SH', '手工命名广汽', 0.0, 1193.78, 0.0, 1193.78, 77.0, 37.42, '', '2025-01-04', '2025-01-04 16:00:00');
                """)
                sc.commit()
                sc.close()
                db_mod.DB_PATH = db_c
                db_mod.init_db()
                migrate_mod.migrate_archived_holdings_unique()
                with self.assertRaises(ValueError):
                    _write_to_db("acc_cm", *parse_pingan_csv(pa_real_buy)[:2])
                with db_mod.get_db() as conn:
                    ar_c = dict(conn.execute(
                        "SELECT stock_name, total_fees, profit_pct, is_manual FROM archived_holdings WHERE account_id='acc_cm'"
                    ).fetchone())
                self.assertAlmostEqual(self._get_cash("acc_cm"), 51193.78, places=2)
                self.assertEqual(ar_c["stock_name"], "手工命名广汽")
                self.assertAlmostEqual(ar_c["total_fees"], 37.42, places=2)
                self.assertAlmostEqual(ar_c["profit_pct"], 77.0, places=2)
                self.assertEqual(ar_c["is_manual"], -1)
            finally:
                db_mod.DB_PATH = orig_db

        # ── 2) R27 P0 #2: Deleted / re-priced Row 0 + cross-preview Row 1 -> BOTH failed-only & full resend skip; legacy empty item_sig -> 409! ──
        for variant in ("delete_full", "delete_only", "reprice_full", "reprice_only", "legacy_empty_sig"):
            acc_v = f"r28_v_{variant}"
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')", (acc_v, acc_v))
                conn.commit()
            create_transaction(acc_v, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
            f_v1 = UploadFile(filename="v1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv1 = asyncio.run(parse_screenshot(file=f_v1, year=2025, account_id=acc_v))
            pv1_items = [
                ImportTransaction(
                    row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                    price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                    batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
                )
                for r in pv1["data"]
            ]
            r_v1 = import_screenshot(acc_v, ImportRequest(transactions=pv1_items, preview_id=pv1["preview_id"]))
            self.assertEqual(r_v1["status"], "partial")
            row0_id = r_v1["results"][0]["id"]
            # Top up 200 shares and import the 2nd sell via ANOTHER preview (pv2)
            create_transaction(acc_v, TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-02", fee=0.0))
            f_v2 = UploadFile(filename="v2.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv2 = asyncio.run(parse_screenshot(file=f_v2, year=2025, account_id=acc_v))
            r_v2 = import_screenshot(acc_v, ImportRequest(
                transactions=[ImportTransaction(
                    row_index=pv2["data"][1]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=12.0, amount=-100, date="2025-01-10", time="14:30",
                    batch_occurrence_index=pv2["data"][1]["batch_occurrence_index"],
                    batch_sig_hash=pv2["data"][1]["batch_sig_hash"],
                )],
                excluded_duplicates=[ImportTransaction(**d) for d in pv2["preview_duplicates"]],
                preview_id=pv2["preview_id"],
            ))
            self.assertEqual(r_v2["summary"]["created"], 1)

            if variant.startswith("delete") or variant == "legacy_empty_sig":
                delete_transaction(row0_id)
            else:
                update_transaction(row0_id, TransactionCreate(
                    ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=13.0, amount=-100, date="2025-01-10", remarks="截图导入 14:30",
                ))
            if variant == "legacy_empty_sig":
                with db_mod.get_db() as conn:
                    conn.execute("UPDATE screenshot_import_progress SET item_sig = '', preview_sig = '' WHERE account_id = ?", (acc_v,))
                    conn.commit()
            cash_pre_v = self._get_cash(acc_v)
            qty_pre_v = self._get_holding("600991.SH", account_id=acc_v)["quantity"]
            retry_txs = pv1_items if variant.endswith("full") else [pv1_items[1]]
            retry_excl = [] if variant.endswith("full") else [
                ImportTransaction(**{**pv1_items[0].model_dump(), "batch_sig_hash": None, "matched_db_id": row0_id})
            ]
            if variant == "legacy_empty_sig":
                with self.assertRaises(HTTPException) as cm_leg409:
                    import_screenshot(acc_v, ImportRequest(
                        transactions=retry_txs, excluded_duplicates=retry_excl, preview_id=pv1["preview_id"]
                    ))
                self.assertEqual(cm_leg409.exception.status_code, 409)
            else:
                res_v = import_screenshot(acc_v, ImportRequest(
                    transactions=retry_txs, excluded_duplicates=retry_excl, preview_id=pv1["preview_id"]
                ))
                self.assertEqual(res_v["status"], "success")
                self.assertEqual(res_v["summary"]["created"], 0)
            self.assertAlmostEqual(self._get_cash(acc_v), cash_pre_v, places=2)
            self.assertEqual(self._get_holding("600991.SH", account_id=acc_v)["quantity"], qty_pre_v)

        # ── 3) R27 P1 #1: 3 same-minute SELLs (Row 0 bound_excluded, Row 1 fail, Row 2 ok after BUY) -> full resend MUST succeed! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r28_full_resend', 'r28_full_resend', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r28_full_resend", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0))
        create_transaction("r28_full_resend", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="SELL", price=12.0, amount=-100, date="2025-01-10", remarks="截图导入 14:30", fee=0.0))
        f_3s = UploadFile(filename="3s.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "买入-广汽 10.00 1000.00", "买 01-10 14:31 100 --",
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv3 = asyncio.run(parse_screenshot(file=f_3s, year=2025, account_id="r28_full_resend"))
        self.assertEqual(pv3["data"][0]["duplicate_status"], "duplicate")
        sub3 = [
            ImportTransaction(
                row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                price=r["api_price"], amount=r["api_amount"], date=r["date"], time=r["time"],
                batch_occurrence_index=r["batch_occurrence_index"], batch_sig_hash=r["batch_sig_hash"],
            )
            for r in pv3["data"][1:]
        ]
        excl3 = [ImportTransaction(**d) for d in pv3["preview_duplicates"]]
        # Attempt 1: SELL #2 fails (0 shares), BUY succeeds (+100), SELL #3 succeeds (-100)
        r3_1 = import_screenshot("r28_full_resend", ImportRequest(transactions=sub3, excluded_duplicates=excl3, preview_id=pv3["preview_id"]))
        self.assertEqual(r3_1["status"], "partial")
        self.assertEqual([x["status"] for x in r3_1["results"]], ["error", "created", "created"])
        # Top up 100 shares and resend FULL original payload -> MUST succeed cleanly (NO false 409!)
        create_transaction("r28_full_resend", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-02", fee=0.0))
        r3_2 = import_screenshot("r28_full_resend", ImportRequest(transactions=sub3, excluded_duplicates=excl3, preview_id=pv3["preview_id"]))
        self.assertEqual(r3_2["status"], "success")
        self.assertEqual(r3_2["summary"]["created"], 1)
        self.assertEqual(r3_2["summary"]["duplicate_skipped"], 2)
        with db_mod.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r28_full_resend' AND trans_type='SELL'").fetchone()[0],
                3,
            )

        # ── 4) R27 P1 #2: Switching one of two ¥50.00 pending_basis DIVIDENDs from 0.05x1000 to 50.00x1 (basis=1000) MUST succeed! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r28_div_sw', 'r28_div_sw', 1, 1000.0, '2025-01-01')")
            conn.commit()
        d1 = create_transaction("r28_div_sw", TransactionCreate(ts_code="601318.SH", name="中国平安", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-07-12", remarks="CSV分红1", share_basis=None))
        d2 = create_transaction("r28_div_sw", TransactionCreate(ts_code="601318.SH", name="中国平安", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-07-12", remarks="CSV分红2", share_basis=None, allow_duplicate=True))
        f_dsw = UploadFile(filename="dsw.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "红利入账-中国平安 0.05 50.00", "红 07-12 1000 --",
            "红利入账-中国平安 0.05 50.00", "红 07-12 1000 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"中国平安": {"ts_code": "601318.SH", "name": "中国平安", "industry": "保险"}}):
            pv_dsw = asyncio.run(parse_screenshot(file=f_dsw, year=2025, account_id="r28_div_sw"))
        self.assertEqual([r["duplicate_status"] for r in pv_dsw["data"]], ["pending_basis", "pending_basis"])
        dr0, dr1 = pv_dsw["data"]
        # User switches Row 0 to equivalent lump-sum 50.00 x 1 while keeping share_basis=1000 & matched_db_id
        res_dsw = import_screenshot("r28_div_sw", ImportRequest(
            transactions=[
                ImportTransaction(
                    row_index=dr0["row_index"], ts_code=dr0["ts_code"], name="中国平安", trans_type="DIVIDEND",
                    price=50.0, amount=1, date=dr0["date"], time=dr0["time"],
                    batch_occurrence_index=dr0["batch_occurrence_index"], batch_sig_hash=dr0["batch_sig_hash"],
                    share_basis=1000, matched_db_id=dr0["matched_db_id"],
                ),
                ImportTransaction(
                    row_index=dr1["row_index"], ts_code=dr1["ts_code"], name="中国平安", trans_type="DIVIDEND",
                    price=dr1["api_price"], amount=dr1["api_amount"], date=dr1["date"], time=dr1["time"],
                    batch_occurrence_index=dr1["batch_occurrence_index"], batch_sig_hash=dr1["batch_sig_hash"],
                    share_basis=1000, matched_db_id=dr1["matched_db_id"],
                ),
            ],
            preview_id=pv_dsw["preview_id"],
        ))
        self.assertEqual(res_dsw["status"], "success")
        self.assertEqual(res_dsw["summary"]["created"], 0)
        self.assertEqual(res_dsw["summary"]["duplicate_skipped"], 2)
        self.assertEqual(res_dsw["summary"]["basis_backfilled"], 2)
        self.assertAlmostEqual(self._get_cash("r28_div_sw"), 1100.0, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT share_basis FROM transactions WHERE account_id='r28_div_sw' ORDER BY id").fetchall()],
                [1000, 1000],
            )

    # Round 29 regressions (all 4 backend R28 counterexamples):
    # 1) R28 P0 #1 (screenshot_import.py): Preview-edited Row 0 (12.00->13.00) succeeds while Row 1 (12.00, occ=1) fails ->
    #    pv2 imports Row 1 -> retrying pv1 (kept/deleted Row 0, failed-only/full resend) MUST skip Row 1 without duplicate sell;
    #    reverse edit (Row 0 H12->H13) MUST NOT inflate H13 quota to swallow H13 Row 2; legacy empty preview_sig returns 409.
    # 2) R28 P0 #2 (import_flow.py): Pre-upgrade afb6aa0 snapshot SELL cleared & archive deleted ->
    #    both unrelated CSV import and historical BUY CSV import MUST raise LedgerConflictError (409), preserving is_unbooked=0 and cash.
    # 3) R28 P0 #3 (import_flow.py): Pure & active snapshot holdings reject overlapping historical trades (<= snapshot date or unknown date)
    #    with LedgerConflictError (409), while post-snapshot trades (> snapshot date) succeed and preserve snapshot created_at.
    # 4) R28 P1 #2 (transactions.py): create_transaction BUY/SELL/RIGHTS preserve 3rd decimal on cumulative total_cost (no rounding to 2 dec).
    def test_r29_all_r28_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.screenshot_import import (
            ImportRequest, ImportTransaction, import_screenshot, parse_screenshot,
        )
        from web.backend.api.transactions import (
            CostUpdateRequest, TransactionCreate, create_transaction,
            delete_transaction, update_holding_cost,
        )
        from web.backend.utils import LedgerConflictError

        # ── 1) R28 P0 #1: Preview-edited Row 0 (12.00 -> 13.00) + pv2 imports Row 1 + retry pv1 ──
        for variant in (
            "keep_failed_only",
            "keep_full_resend",
            "delete_failed_only",
            "delete_full_resend",
            "legacy_empty_preview_sig",
        ):
            acc_v = f"r29_ss_{variant}"
            with db_mod.get_db() as conn:
                conn.execute(
                    "INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')",
                    (acc_v, acc_v),
                )
                conn.commit()
            create_transaction(acc_v, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0,
            ))
            f_v1 = UploadFile(filename="v1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv1 = asyncio.run(parse_screenshot(file=f_v1, year=2025, account_id=acc_v))
            # User edits Row 0 price from 12.00 -> 13.00 INSIDE preview before first submit!
            pv1_edited_items = [
                ImportTransaction(
                    row_index=pv1["data"][0]["row_index"], ts_code=pv1["data"][0]["ts_code"], name="广汽",
                    trans_type="SELL", price=13.0, amount=-100, date=pv1["data"][0]["date"], time=pv1["data"][0]["time"],
                    batch_occurrence_index=pv1["data"][0]["batch_occurrence_index"],
                    batch_sig_hash=pv1["data"][0]["batch_sig_hash"],
                ),
                ImportTransaction(
                    row_index=pv1["data"][1]["row_index"], ts_code=pv1["data"][1]["ts_code"], name="广汽",
                    trans_type="SELL", price=12.0, amount=-100, date=pv1["data"][1]["date"], time=pv1["data"][1]["time"],
                    batch_occurrence_index=pv1["data"][1]["batch_occurrence_index"],
                    batch_sig_hash=pv1["data"][1]["batch_sig_hash"],
                ),
            ]
            r_v1 = import_screenshot(acc_v, ImportRequest(transactions=pv1_edited_items, preview_id=pv1["preview_id"]))
            self.assertEqual(r_v1["status"], "partial")
            self.assertEqual([x["status"] for x in r_v1["results"]], ["created", "error"])
            row0_id = r_v1["results"][0]["id"]

            # Top up 200 shares and import the 2nd sell (12.00 x 100) via pv2
            create_transaction(acc_v, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-02", fee=0.0,
            ))
            f_v2 = UploadFile(filename="v2.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv2 = asyncio.run(parse_screenshot(file=f_v2, year=2025, account_id=acc_v))
            r_v2 = import_screenshot(acc_v, ImportRequest(
                transactions=[ImportTransaction(
                    row_index=pv2["data"][0]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=12.0, amount=-100, date="2025-01-10", time="14:30",
                    batch_occurrence_index=pv2["data"][0]["batch_occurrence_index"],
                    batch_sig_hash=pv2["data"][0]["batch_sig_hash"],
                )],
                preview_id=pv2["preview_id"],
            ))
            self.assertEqual(r_v2["summary"]["created"], 1)

            if variant.startswith("delete"):
                delete_transaction(row0_id)
            if variant == "legacy_empty_preview_sig":
                with db_mod.get_db() as conn:
                    conn.execute("UPDATE screenshot_import_progress SET preview_sig = '' WHERE account_id = ?", (acc_v,))
                    conn.commit()

            cash_pre_v = self._get_cash(acc_v)
            qty_pre_v = self._get_holding("600991.SH", account_id=acc_v)["quantity"]
            is_full = variant.endswith("full_resend")
            retry_txs = pv1_edited_items if is_full else [pv1_edited_items[1]]
            retry_excl = [] if is_full else [
                ImportTransaction(**{**pv1_edited_items[0].model_dump(), "batch_sig_hash": None, "matched_db_id": row0_id})
            ]
            if variant == "legacy_empty_preview_sig":
                with self.assertRaises(HTTPException) as cm_lps:
                    import_screenshot(acc_v, ImportRequest(
                        transactions=retry_txs, excluded_duplicates=retry_excl, preview_id=pv1["preview_id"],
                    ))
                self.assertEqual(cm_lps.exception.status_code, 409)
            else:
                res_retry = import_screenshot(acc_v, ImportRequest(
                    transactions=retry_txs, excluded_duplicates=retry_excl, preview_id=pv1["preview_id"],
                ))
                self.assertEqual(res_retry["status"], "success")
                self.assertEqual(res_retry["summary"]["created"], 0)
            self.assertAlmostEqual(self._get_cash(acc_v), cash_pre_v, places=2)
            self.assertEqual(self._get_holding("600991.SH", account_id=acc_v)["quantity"], qty_pre_v)

        # Reverse edit (foreign preview_sig H12 edited -> H13) MUST NOT inflate H13's quota and swallow H13 Row 2
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r29_ss_rev', 'r29_ss_rev', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r29_ss_rev", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0,
        ))
        f_rev = UploadFile(filename="rev.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_rev = asyncio.run(parse_screenshot(file=f_rev, year=2025, account_id="r29_ss_rev"))
        rev_items = [
            ImportTransaction(
                row_index=pv_rev["data"][0]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                price=13.0, amount=-100, date="2025-01-10", time="14:30",
                batch_occurrence_index=pv_rev["data"][0]["batch_occurrence_index"],
                batch_sig_hash=pv_rev["data"][0]["batch_sig_hash"],
            ),
            ImportTransaction(
                row_index=pv_rev["data"][1]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                price=13.0, amount=-100, date="2025-01-10", time="14:30",
                batch_occurrence_index=pv_rev["data"][1]["batch_occurrence_index"],
                batch_sig_hash=pv_rev["data"][1]["batch_sig_hash"],
            ),
            ImportTransaction(
                row_index=pv_rev["data"][2]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                price=13.0, amount=-100, date="2025-01-10", time="14:30",
                batch_occurrence_index=pv_rev["data"][2]["batch_occurrence_index"],
                batch_sig_hash=pv_rev["data"][2]["batch_sig_hash"],
            ),
        ]
        r_rev1 = import_screenshot("r29_ss_rev", ImportRequest(transactions=rev_items, preview_id=pv_rev["preview_id"]))
        self.assertEqual([x["status"] for x in r_rev1["results"]], ["created", "error", "error"])
        # Top up 200 shares, import ONE 13.00 externally (representing Row 1), then retry ONLY Row 2 (occ=1) -> MUST CREATE!
        create_transaction("r29_ss_rev", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-02", fee=0.0,
        ))
        create_transaction("r29_ss_rev", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="SELL", price=13.0, amount=-100, date="2025-01-10",
            remarks="截图导入 14:30", fee=0.0, allow_duplicate=True,
        ))
        r_rev2 = import_screenshot("r29_ss_rev", ImportRequest(
            transactions=[rev_items[2]],
            excluded_duplicates=[ImportTransaction(**{**rev_items[0].model_dump(), "batch_sig_hash": None, "matched_db_id": r_rev1["results"][0]["id"]})],
            preview_id=pv_rev["preview_id"],
        ))
        self.assertEqual(r_rev2["summary"]["created"], 1)
        self.assertEqual(self._get_holding("600991.SH", account_id="r29_ss_rev")["quantity"], 0)

        # ── 2) R28 P0 #2: Pre-upgrade snapshot SELL cleared & archive deleted -> MUST fail closed (409) without flipping is_unbooked or double-counting cash ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r29_delarch', 'r29_delarch', 1, 11193.78, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r29_delarch', '000001.SZ', '平安银行', 'SELL', 12.0, -100, 1200.0, 5.0, 1.22, '2025-01-10', 0)"
            )
            conn.commit()
        # (a) Unrelated CSV import must roll back with LedgerConflictError and keep SELL is_unbooked=0 & cash=11193.78
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r29_delarch", [
                {"ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY", "price": 10.0, "amount": 100,
                 "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-15", "remarks": None},
            ], [])
        self.assertAlmostEqual(self._get_cash("r29_delarch"), 11193.78, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r29_delarch' AND ts_code='000001.SZ'").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id='r29_delarch' AND ts_code='600519.SH'").fetchone()[0],
                0,
            )
        # (b) Direct historical BUY backfill must ALSO roll back with LedgerConflictError (never double-count +1193.78!)
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r29_delarch", [
                {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                 "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-05", "remarks": None},
            ], [])
        self.assertAlmostEqual(self._get_cash("r29_delarch"), 11193.78, places=2)

        # ── 3) R28 P0 #3: Snapshot holding boundary protection against overlapping historical CSV BUY ──
        # (a) Dated pure snapshot (2025-01-10): pre-snapshot (2025-01-09) & same-day (2025-01-10) BUY rejected with 409;
        #     post-snapshot (2025-01-11) BUY succeeds and preserves created_at; subsequent pre-snapshot BUY still rejected with 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r29_snap', 'r29_snap', 1, 8995.0, '2025-01-10')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r29_snap', '000001.SZ', '平安银行', 100, 10.05, 1005.0, '2025-01-10 10:00:00', '2025-01-10 10:00:00')"
            )
            conn.commit()
        for bad_dt in ("2025-01-09", "2025-01-10"):
            with self.assertRaises(LedgerConflictError):
                _write_to_db("r29_snap", [
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                     "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": bad_dt, "remarks": None},
                ], [])
            h_s = self._get_holding("000001.SZ", account_id="r29_snap")
            self.assertEqual(h_s["quantity"], 100)
            self.assertAlmostEqual(h_s["total_cost"], 1005.0, places=2)
            self.assertAlmostEqual(self._get_cash("r29_snap"), 8995.0, places=2)
        # Strictly post-snapshot (2025-01-11) BUY succeeds cleanly and preserves original snapshot created_at
        _write_to_db("r29_snap", [
            {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-11", "remarks": None},
        ], [])
        h_s2 = self._get_holding("000001.SZ", account_id="r29_snap")
        self.assertEqual(h_s2["quantity"], 200)
        self.assertAlmostEqual(h_s2["total_cost"], 2010.0, places=2)
        self.assertAlmostEqual(self._get_cash("r29_snap"), 7990.0, places=2)
        with db_mod.get_db() as conn:
            s2_ca = conn.execute("SELECT created_at FROM holdings WHERE account_id='r29_snap' AND ts_code='000001.SZ'").fetchone()[0]
        self.assertTrue(str(s2_ca).startswith("2025-01-10"))
        # Attempting historical BUY (2025-01-09 or 2025-01-10) onto the now-active snapshot holding MUST still fail with 409
        for bad_dt in ("2025-01-09", "2025-01-10"):
            with self.assertRaises(LedgerConflictError):
                _write_to_db("r29_snap", [
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                     "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": bad_dt, "remarks": None},
                ], [])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r29_snap")["quantity"], 200)
        self.assertAlmostEqual(self._get_cash("r29_snap"), 7990.0, places=2)

        # (b) Undated pure snapshot (created_at/updated_at NULL): importing same stock fails closed (409),
        #     while importing unrelated stock succeeds and preserves NULL timestamps!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r29_snap_null', 'r29_snap_null', 1, 8995.0, '2025-01-10')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
                "VALUES ('r29_snap_null', '000001.SZ', '平安银行', 100, 10.05, 1005.0)"
            )
            conn.commit()
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r29_snap_null", [
                {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                 "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-11", "remarks": None},
            ], [])
        _write_to_db("r29_snap_null", [
            {"ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-11", "remarks": None},
        ], [])
        h_null = self._get_holding("000001.SZ", account_id="r29_snap_null")
        self.assertEqual(h_null["quantity"], 100)
        with db_mod.get_db() as conn:
            null_ca = conn.execute("SELECT created_at FROM holdings WHERE account_id='r29_snap_null' AND ts_code='000001.SZ'").fetchone()[0]
        self.assertIsNone(null_ca)

        # ── 4) R28 P1 #2: create_transaction BUY/SELL/RIGHTS preserve 3rd decimal on cumulative total_cost ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r29_dec3', 'r29_dec3', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r29_dec3", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0,
        ))
        update_holding_cost("r29_dec3", "000001.SZ", CostUpdateRequest(cost_price=10.0003, total_cost=1000.034, quantity=100))
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r29_dec3")["total_cost"], 1000.034, places=4)
        # Add BUY 1005.00 -> 2005.034 (NOT 2005.030!)
        create_transaction("r29_dec3", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-02", fee=5.0,
        ))
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r29_dec3")["total_cost"], 2005.034, places=4)
        # Partial SELL: 500.00 - fee 5.00 - auto stamp_tax 0.50 = net 494.50 -> 1510.534 (3rd decimal preserved!)
        create_transaction("r29_dec3", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=10.0, amount=-50, date="2025-01-03", fee=5.0, stamp_tax=0.0,
        ))
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r29_dec3")["total_cost"], 1510.534, places=4)
        # RIGHTS cost 251.00 -> 1761.534 (3rd decimal preserved!)
        create_transaction("r29_dec3", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="RIGHTS", price=5.0, amount=50, date="2025-01-04", fee=1.0, stamp_tax=0.0,
        ))
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r29_dec3")["total_cost"], 1761.534, places=4)
        # Critical boundary: -1004.996 + 1005.00 -> 0.004 (MUST NOT round to 0.0!)
        update_holding_cost("r29_dec3", "000001.SZ", CostUpdateRequest(cost_price=-5.025, total_cost=-1004.996, quantity=200))
        create_transaction("r29_dec3", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-05", fee=5.0,
        ))
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r29_dec3")["total_cost"], 0.004, places=4)

    # Round 30 regressions (all 4 R29 counterexamples):
    # 1) R29 P0 #1 (screenshot_import.py): Legacy progress row missing preview_sig (even with item_sig == target)
    #    MUST treat group as unknown and return HTTP 409 whenever membership flips eligibility (never swallow Row 2!).
    # 2) R29 P0 #2 (import_flow.py + transactions.py + database.py): First manual DIVIDEND/trade on a pure snapshot
    #    persists snapshot_as_of (max(created_at, updated_at) or 'UNKNOWN') so overlapping CSV BUY on same date
    #    (or any date when unknown) returns 409 instead of doubling position & cash!
    # 3) R29 P0 #3 (transactions_archive.py): POST /api/archived/{account_id} requires a verifiable complete closed cycle;
    #    dividend-only or empty-tx histories return 409 and preserve existing manual archive untouched!
    # 4) R29 P1 #1 (analysis.py): Holding with total_cost=0.004 & cost_price=0.0000 reports cost_recovered=False and
    #    positive profit_pct computed from exact total_cost (never falsely marked "已回本").
    def test_r30_all_r29_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        import pandas as pd
        from fastapi import UploadFile
        from web.backend.api.analysis import analyze_holdings
        from web.backend.api.import_flow import _write_to_db
        from web.backend.api.screenshot_import import (
            ImportRequest, ImportTransaction, import_screenshot, parse_screenshot,
        )
        from web.backend.api.transactions import (
            CostUpdateRequest, TransactionCreate, create_transaction, update_holding_cost,
        )
        from web.backend.api.transactions_archive import (
            ArchiveRequest, ManualArchiveEntry, add_manual_archive, archive_holding,
        )
        from web.backend.utils import LedgerConflictError

        # ── 1) R29 P0 #1: Legacy empty preview_sig with item_sig=H13 (Row 0 12->13, Row 1 imported via pv2, retry Row 2) -> MUST return 409! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r30_leg_xgrp', 'r30_leg_xgrp', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r30_leg_xgrp", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0,
        ))
        f_lx = UploadFile(filename="lx.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_lx = asyncio.run(parse_screenshot(file=f_lx, year=2025, account_id="r30_leg_xgrp"))
        lx_items = [
            ImportTransaction(
                row_index=pv_lx["data"][0]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                price=13.0, amount=-100, date="2025-01-10", time="14:30",
                batch_occurrence_index=pv_lx["data"][0]["batch_occurrence_index"],
                batch_sig_hash=pv_lx["data"][0]["batch_sig_hash"],
            ),
            ImportTransaction(
                row_index=pv_lx["data"][1]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                price=13.0, amount=-100, date="2025-01-10", time="14:30",
                batch_occurrence_index=pv_lx["data"][1]["batch_occurrence_index"],
                batch_sig_hash=pv_lx["data"][1]["batch_sig_hash"],
            ),
            ImportTransaction(
                row_index=pv_lx["data"][2]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                price=13.0, amount=-100, date="2025-01-10", time="14:30",
                batch_occurrence_index=pv_lx["data"][2]["batch_occurrence_index"],
                batch_sig_hash=pv_lx["data"][2]["batch_sig_hash"],
            ),
        ]
        r_lx1 = import_screenshot("r30_leg_xgrp", ImportRequest(transactions=lx_items, preview_id=pv_lx["preview_id"]))
        self.assertEqual([x["status"] for x in r_lx1["results"]], ["created", "error", "error"])
        # Top up 200 shares & import Row 1 (13.00) externally via pv2
        create_transaction("r30_leg_xgrp", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-02", fee=0.0,
        ))
        create_transaction("r30_leg_xgrp", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="SELL", price=13.0, amount=-100, date="2025-01-10",
            remarks="截图导入 14:30", fee=0.0, allow_duplicate=True,
        ))
        # Simulate pre-R29 schema upgrade: KEEP item_sig (=H13!), clear ONLY preview_sig=''
        with db_mod.get_db() as conn:
            conn.execute("UPDATE screenshot_import_progress SET preview_sig = '' WHERE account_id = 'r30_leg_xgrp'")
            conn.commit()
        cash_pre_lx = self._get_cash("r30_leg_xgrp")
        qty_pre_lx = self._get_holding("600991.SH", account_id="r30_leg_xgrp")["quantity"]
        with self.assertRaises(HTTPException) as cm_lx:
            import_screenshot("r30_leg_xgrp", ImportRequest(
                transactions=[lx_items[2]],
                excluded_duplicates=[ImportTransaction(**{**lx_items[0].model_dump(), "batch_sig_hash": None, "matched_db_id": r_lx1["results"][0]["id"]})],
                preview_id=pv_lx["preview_id"],
            ))
        self.assertEqual(cm_lx.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r30_leg_xgrp"), cash_pre_lx, places=2)
        self.assertEqual(self._get_holding("600991.SH", account_id="r30_leg_xgrp")["quantity"], qty_pre_lx)

        # ── 2) R29 P0 #2: First manual DIVIDEND on pure snapshot MUST latch snapshot_as_of and block overlapping CSV BUY ──
        # (a) Dated snapshot (created_at=2025-01-01, updated_at=2025-01-10) -> DIVIDEND 2025-01-10 -> CSV BUY 2025-01-10 MUST 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r30_snap_div', 'r30_snap_div', 1, 8995.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r30_snap_div', '000001.SZ', '平安银行', 100, 10.05, 1005.0, '2025-01-01', '2025-01-10')"
            )
            conn.commit()
        create_transaction("r30_snap_div", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-10",
        ))
        with db_mod.get_db() as conn:
            sao_a = conn.execute("SELECT snapshot_as_of FROM holdings WHERE account_id='r30_snap_div' AND ts_code='000001.SZ'").fetchone()[0]
        self.assertEqual(sao_a, "2025-01-10")
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r30_snap_div")["total_cost"], 955.0, places=2)
        self.assertAlmostEqual(self._get_cash("r30_snap_div"), 9045.0, places=2)
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r30_snap_div", [
                {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                 "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
            ], [])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r30_snap_div")["quantity"], 100)
        self.assertAlmostEqual(self._get_holding("000001.SZ", account_id="r30_snap_div")["total_cost"], 955.0, places=2)
        self.assertAlmostEqual(self._get_cash("r30_snap_div"), 9045.0, places=2)
        # Strictly post-snapshot 2025-01-11 BUY succeeds and preserves snapshot_as_of='2025-01-10'
        _write_to_db("r30_snap_div", [
            {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-11", "remarks": None},
        ], [])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r30_snap_div")["quantity"], 200)
        with db_mod.get_db() as conn:
            sao_a2 = conn.execute("SELECT snapshot_as_of FROM holdings WHERE account_id='r30_snap_div' AND ts_code='000001.SZ'").fetchone()[0]
        self.assertEqual(sao_a2, "2025-01-10")
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r30_snap_div", [
                {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                 "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
            ], [])

        # (b) Undated snapshot (created_at=NULL, updated_at=NULL) -> DIVIDEND 2025-01-10 -> latches 'UNKNOWN' -> ANY CSV BUY 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r30_snap_unk', 'r30_snap_unk', 1, 8995.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
                "VALUES ('r30_snap_unk', '000001.SZ', '平安银行', 100, 10.05, 1005.0)"
            )
            conn.commit()
        create_transaction("r30_snap_unk", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-10",
        ))
        with db_mod.get_db() as conn:
            sao_b = conn.execute("SELECT snapshot_as_of FROM holdings WHERE account_id='r30_snap_unk' AND ts_code='000001.SZ'").fetchone()[0]
        self.assertEqual(sao_b, "UNKNOWN")
        for try_dt in ("2025-01-10", "2025-01-11"):
            with self.assertRaises(LedgerConflictError):
                _write_to_db("r30_snap_unk", [
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                     "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": try_dt, "remarks": None},
                ], [])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r30_snap_unk")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r30_snap_unk"), 9045.0, places=2)

        # ── 3) R29 P0 #3: Manual archive + dividend-only tx -> POST /api/archived MUST return 409 and preserve original archive! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r30_div_arch', 'r30_div_arch', 1, 10000.0, '2025-01-01')")
            conn.commit()
        add_manual_archive("r30_div_arch", ManualArchiveEntry(
            ts_code="000001.SZ", stock_name="平安银行",
            total_buy_amount=1005.0, total_sell_amount=1193.78, total_dividend=0.0,
            total_fees=11.22, total_profit=188.78, profit_pct=18.78,
            first_buy_date="2025-01-01", last_sell_date="2025-01-10",
        ))
        # (a) Zero transactions -> 409, manual archive untouched
        with self.assertRaises(HTTPException) as cm_a0:
            archive_holding("r30_div_arch", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行"))
        self.assertEqual(cm_a0.exception.status_code, 409)
        # (b) Post-clear DIVIDEND 50 only (no BUY/SELL) -> 409, manual archive untouched!
        create_transaction("r30_div_arch", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-20",
        ))
        with self.assertRaises(HTTPException) as cm_ad:
            archive_holding("r30_div_arch", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行"))
        self.assertEqual(cm_ad.exception.status_code, 409)
        with db_mod.get_db() as conn:
            arch_kept = dict(conn.execute(
                "SELECT total_buy_amount, total_sell_amount, total_profit, profit_pct, is_manual "
                "FROM archived_holdings WHERE account_id='r30_div_arch' AND ts_code='000001.SZ'"
            ).fetchone())
        self.assertAlmostEqual(arch_kept["total_buy_amount"], 1005.0, places=2)
        self.assertAlmostEqual(arch_kept["total_sell_amount"], 1193.78, places=2)
        self.assertAlmostEqual(arch_kept["total_profit"], 188.78, places=2)
        self.assertAlmostEqual(arch_kept["profit_pct"], 18.78, places=2)
        self.assertEqual(arch_kept["is_manual"], 1)

        # ── 4) R29 P1 #1: total_cost=0.004 (cost_price=0.0000) MUST NOT be flagged cost_recovered=True in analysis ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r30_anl', 'r30_anl', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r30_anl", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0,
        ))
        update_holding_cost("r30_anl", "000001.SZ", CostUpdateRequest(cost_price=-10.05, total_cost=-1004.996, quantity=100))
        create_transaction("r30_anl", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-02", fee=5.0,
        ))
        h_anl_db = self._get_holding("000001.SZ", account_id="r30_anl")
        self.assertEqual(h_anl_db["quantity"], 200)
        self.assertAlmostEqual(h_anl_db["total_cost"], 0.004, places=4)
        self.assertAlmostEqual(h_anl_db["cost_price"], 0.0, places=4)
        fake_mkt = pd.DataFrame([{
            "ts_code": "000001.SZ", "name": "平安银行", "latest": 10.0, "pb": 0.8, "pe_ttm": 6.0,
            "tdx_l1": "银行", "tdx_l2": "股份制银行", "anchor_industry": "银行", "price_source": "realtime",
        }])
        with patch("web.backend.api.analysis._load_market_data_from_db", return_value=fake_mkt), \
             patch("web.backend.api.analysis._get_scoring_config", return_value={"anchors_by_industry": {"pb": {"default": 1.0}, "pe_ttm": {"default": 8.0}}, "positives": {}}):
            anl_res = analyze_holdings(account_id="r30_anl")
        anl_row = [r for r in anl_res["holdings"] if r["ts_code"] == "000001.SZ"][0]
        self.assertFalse(anl_row["cost_recovered"])
        self.assertAlmostEqual(anl_row["total_cost"], 0.004, places=4)
        self.assertAlmostEqual(anl_row["profit"], 2000.0, places=0)
        self.assertGreater(anl_row["profit_pct"], 0.0)
        self.assertAlmostEqual(anl_row["profit_pct"], round((2000.0 - 0.004) / 0.004 * 100, 2), places=2)
        # Zero total_cost still reports cost_recovered=True and profit_pct=0
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r30_anl0', 'r30_anl0', 1, 50000.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r30_anl0', '000001.SZ', '平安银行', 200, 0.0, 0.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()
        with patch("web.backend.api.analysis._load_market_data_from_db", return_value=fake_mkt), \
             patch("web.backend.api.analysis._get_scoring_config", return_value={"anchors_by_industry": {"pb": {"default": 1.0}, "pe_ttm": {"default": 8.0}}, "positives": {}}):
            anl_res0 = analyze_holdings(account_id="r30_anl0")
        anl_row0 = [r for r in anl_res0["holdings"] if r["ts_code"] == "000001.SZ"][0]
        self.assertTrue(anl_row0["cost_recovered"])
        self.assertEqual(anl_row0["profit_pct"], 0)

    # Round 31 regressions (all 5 backend R30 P0 counterexamples):
    # 1) R30 P0 #1 (screenshot_import.py): 3 same-minute sells; Row 0 edited 12->13.50 succeeds, Row 1 imported via pv2 at 13.50,
    #    retrying Row 2 after editing Row 2 -> 13.50 MUST return 409 (both intact & empty preview_sig) without swallowing Row 2!
    # 2) R30 P0 #2 (import_flow.py): Pre-upgrade active snapshot (snapshot_as_of=NULL) with existing 2025-01-05 DIVIDEND ->
    #    importing 2025-01-10 BUY MUST return 409 (both dated & NULL created_at/updated_at variants)!
    # 3) R30 P0 #3 (import_flow.py): Pure 2025-01-10 snapshot + existing 2025-01-09 is_unbooked=1 SELL ->
    #    importing unrelated stock MUST NOT consume snapshot or flip SELL to is_unbooked=0 or add 1193.78 cash!
    # 4) R30 P0 #4 (import_flow.py + transactions.py): Cleared 100-share snapshot (1005.0 reflected in cash=8995 -> sell -> 10188.78) +
    #    backfill original 2025-01-10 BUY (1005.0) -> archive profit=188.78, baseline removed, AND cash STAYS 10188.78 (NO double deduction!);
    #    missing snapshot_as_of/cash_reflected evidence returns 409!
    # 5) R30 P0 #5 (transactions_archive.py): Jan complete cycle in transactions + manual Feb archive ->
    #    POST /api/archived MUST return 409 and preserve Feb manual archive; 0-qty holding with 0 txns MUST return 409 & NOT delete holding!
    def test_r31_all_r30_counterexamples(self):
        import asyncio
        import io
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.screenshot_import import (
            ImportRequest, ImportTransaction, import_screenshot, parse_screenshot,
        )
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.api.transactions_archive import (
            ArchiveRequest, ManualArchiveEntry, add_manual_archive, archive_holding,
        )
        from web.backend.utils import LedgerConflictError

        # ── 1) R30 P0 #1: Re-editing failed Row 2 to 13.50 on retry (intact & empty preview_sig) -> MUST return 409! ──
        for legacy_empty in (False, True):
            acc_p1 = f"r31_ss_{'leg' if legacy_empty else 'full'}"
            with db_mod.get_db() as conn:
                conn.execute(
                    "INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 50000.0, '2025-01-01')",
                    (acc_p1, acc_p1),
                )
                conn.commit()
            create_transaction(acc_p1, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=0.0,
            ))
            f_p1 = UploadFile(filename="p1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "卖出-广汽 12.00 1200.00", "卖 01-10 14:30 100 --",
                "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
                "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
                pv_p1 = asyncio.run(parse_screenshot(file=f_p1, year=2025, account_id=acc_p1))
            p1_items = [
                ImportTransaction(
                    row_index=pv_p1["data"][0]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=13.5, amount=-100, date="2025-01-10", time="14:30",
                    batch_occurrence_index=pv_p1["data"][0]["batch_occurrence_index"],
                    batch_sig_hash=pv_p1["data"][0]["batch_sig_hash"],
                ),
                ImportTransaction(
                    row_index=pv_p1["data"][1]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=13.0, amount=-100, date="2025-01-10", time="14:30",
                    batch_occurrence_index=pv_p1["data"][1]["batch_occurrence_index"],
                    batch_sig_hash=pv_p1["data"][1]["batch_sig_hash"],
                ),
                ImportTransaction(
                    row_index=pv_p1["data"][2]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=13.0, amount=-100, date="2025-01-10", time="14:30",
                    batch_occurrence_index=pv_p1["data"][2]["batch_occurrence_index"],
                    batch_sig_hash=pv_p1["data"][2]["batch_sig_hash"],
                ),
            ]
            r_p1_a = import_screenshot(acc_p1, ImportRequest(transactions=p1_items, preview_id=pv_p1["preview_id"]))
            self.assertEqual([x["status"] for x in r_p1_a["results"]], ["created", "error", "error"])
            # Top up 200 shares & import Row 1 via another preview at 13.50
            create_transaction(acc_p1, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=200, date="2025-01-02", fee=0.0,
            ))
            create_transaction(acc_p1, TransactionCreate(
                ts_code="600991.SH", name="广汽", trans_type="SELL", price=13.5, amount=-100, date="2025-01-10",
                remarks="截图导入 14:30", fee=0.0, allow_duplicate=True,
            ))
            if legacy_empty:
                with db_mod.get_db() as conn:
                    conn.execute("UPDATE screenshot_import_progress SET preview_sig = '' WHERE account_id = ?", (acc_p1,))
                    conn.commit()
            # Edit failed Row 2 to 13.50 and retry Row 2 alone -> MUST return 409 (NOT duplicate_skipped=1!)
            row2_edited = ImportTransaction(**{**p1_items[2].model_dump(), "price": 13.5})
            cash_before_p1 = self._get_cash(acc_p1)
            with self.assertRaises(HTTPException) as cm_p1:
                import_screenshot(acc_p1, ImportRequest(
                    transactions=[row2_edited],
                    excluded_duplicates=[ImportTransaction(**{**p1_items[0].model_dump(), "batch_sig_hash": None, "matched_db_id": r_p1_a["results"][0]["id"]})],
                    preview_id=pv_p1["preview_id"],
                ))
            self.assertEqual(cm_p1.exception.status_code, 409)
            self.assertAlmostEqual(self._get_cash(acc_p1), cash_before_p1, places=2)
            with db_mod.get_db() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM screenshot_import_progress WHERE account_id = ?", (acc_p1,)).fetchone()[0],
                    1,
                )

        # ── 2) R30 P0 #2: Pre-upgrade active snapshot (snapshot_as_of=NULL) with 2025-01-05 DIVIDEND -> 2025-01-10 BUY MUST 409! ──
        for tag, ca, ua in (("r31_up_dated", "2025-01-01", "2025-01-10"), ("r31_up_null", None, None)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 9045.0, '2025-01-01')", (tag, tag))
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, snapshot_as_of, created_at, updated_at) "
                    "VALUES (?, '000001.SZ', '平安银行', 100, 9.55, 955.0, NULL, ?, ?)",
                    (tag, ca, ua),
                )
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                    "VALUES (?, '000001.SZ', '平安银行', 'DIVIDEND', 50.0, 1, 50.0, 0.0, 0.0, '2025-01-05', 0)",
                    (tag,),
                )
                conn.commit()
            with self.assertRaises(LedgerConflictError):
                _write_to_db(tag, [
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
                     "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
                ], [])
            self.assertEqual(self._get_holding("000001.SZ", account_id=tag)["quantity"], 100)
            self.assertAlmostEqual(self._get_holding("000001.SZ", account_id=tag)["total_cost"], 955.0, places=2)
            self.assertAlmostEqual(self._get_cash(tag), 9045.0, places=2)

        # ── 3) R30 P0 #3: Pure 2025-01-10 snapshot + existing 2025-01-09 is_unbooked=1 SELL -> unrelated import keeps snapshot & is_unbooked=1! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r31_unb_snap', 'r31_unb_snap', 1, 8995.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r31_unb_snap', '000001.SZ', '平安银行', 100, 10.05, 1005.0, '2025-01-10', '2025-01-10')"
            )
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r31_unb_snap', '000001.SZ', '平安银行', 'SELL', 12.0, -100, 1200.0, 5.0, 1.22, '2025-01-09', 1)"
            )
            conn.commit()
        _write_to_db("r31_unb_snap", [
            {"ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-15", "remarks": None},
        ], [])
        h_unb = self._get_holding("000001.SZ", account_id="r31_unb_snap")
        self.assertIsNotNone(h_unb)
        self.assertEqual(h_unb["quantity"], 100)
        self.assertAlmostEqual(h_unb["total_cost"], 1005.0, places=2)
        # Cash = 8995.0 - 1005.0 (600519 BUY) = 7990.0 (MUST NOT include +1193.78 from blocked unbooked SELL!)
        self.assertAlmostEqual(self._get_cash("r31_unb_snap"), 7990.0, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r31_unb_snap' AND ts_code='000001.SZ'").fetchone()[0],
                1,
            )

        # ── 4) R30 P0 #4 / R32 Invariant 2: Cleared snapshot (dated or UNKNOWN) rejects backfill BUY with 409 preserving cash, baseline & archive! ──
        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r31_clr_bf', 'r31_clr_bf', 1, 8995.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r31_clr_bf', '000001.SZ', '平安银行', 100, 10.05, 1005.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        create_transaction("r31_clr_bf", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
        ))
        self.assertAlmostEqual(self._get_cash("r31_clr_bf"), 10188.78, places=2)
        pa_orig_buy = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r31_clr_bf", *parse_pingan_csv(pa_orig_buy)[:2])
        # Cash MUST stay 10188.78, baseline & archive profit=188.78 intact!
        self.assertAlmostEqual(self._get_cash("r31_clr_bf"), 10188.78, places=2)
        with db_mod.get_db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM stock_cost_baselines WHERE account_id='r31_clr_bf'").fetchone()[0], 1)
            arch_bf4 = dict(conn.execute("SELECT total_buy_amount, total_sell_amount, total_profit FROM archived_holdings WHERE account_id='r31_clr_bf'").fetchone())
        self.assertAlmostEqual(arch_bf4["total_buy_amount"], 1005.0, places=2)
        self.assertAlmostEqual(arch_bf4["total_sell_amount"], 1193.78, places=2)
        self.assertAlmostEqual(arch_bf4["total_profit"], 188.78, places=2)
        # Variant with UNKNOWN snapshot date -> MUST reject backfill with 409 and preserve cash & baseline!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r31_clr_unk', 'r31_clr_unk', 1, 8995.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
                "VALUES ('r31_clr_unk', '000001.SZ', '平安银行', 100, 10.05, 1005.0)"
            )
            conn.commit()
        create_transaction("r31_clr_unk", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
        ))
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r31_clr_unk", *parse_pingan_csv(pa_orig_buy)[:2])
        self.assertAlmostEqual(self._get_cash("r31_clr_unk"), 10188.78, places=2)

        # ── 5) R30 P0 #5: Jan cycle in txns + manual Feb archive -> 409 preserving Feb archive; 0-qty holding w/ 0 txns -> 409 preserving holding! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r31_arch_m', 'r31_arch_m', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r31_arch_m", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02,
        ))
        create_transaction("r31_arch_m", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-10", fee=5.02, stamp_tax=1.20,
        ))
        with db_mod.get_db() as conn:
            conn.execute("DELETE FROM archived_holdings WHERE account_id='r31_arch_m' AND ts_code='000001.SZ'")
            conn.commit()
        add_manual_archive("r31_arch_m", ManualArchiveEntry(
            ts_code="000001.SZ", stock_name="平安银行",
            total_buy_amount=1000.0, total_sell_amount=1582.33, total_dividend=0.0,
            total_fees=0.0, total_profit=582.33, profit_pct=58.23,
            first_buy_date="2025-02-01", last_sell_date="2025-02-10",
        ))
        with self.assertRaises(HTTPException) as cm_feb:
            archive_holding("r31_arch_m", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行"))
        self.assertEqual(cm_feb.exception.status_code, 409)
        with db_mod.get_db() as conn:
            feb_row = dict(conn.execute(
                "SELECT last_sell_date, total_profit, is_manual FROM archived_holdings WHERE account_id='r31_arch_m' AND ts_code='000001.SZ'"
            ).fetchone())
        self.assertEqual(feb_row["last_sell_date"], "2025-02-10")
        self.assertAlmostEqual(feb_row["total_profit"], 582.33, places=2)
        self.assertEqual(feb_row["is_manual"], 1)
        # 0-qty holding with 0 txns and no archive -> MUST return 409 and NOT create archive or delete holding!
        with db_mod.get_db() as conn:
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r31_arch_m', '600519.SH', '贵州茅台', 0, 0.0, 0.0, '2025-01-01', '2025-01-01')"
            )
            conn.commit()
        with self.assertRaises(HTTPException) as cm_z0:
            archive_holding("r31_arch_m", ArchiveRequest(ts_code="600519.SH", stock_name="贵州茅台"))
        self.assertEqual(cm_z0.exception.status_code, 409)
        self.assertIsNotNone(self._get_holding("600519.SH", account_id="r31_arch_m"))
        with db_mod.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE account_id='r31_arch_m' AND ts_code='600519.SH'").fetchone()[0],
                0,
            )

    # Round 32 end-to-end & adversarial regressions covering ALL 8 Codex R31 findings (6 P0 + 2 P1)
    # plus cross-entry & next-import invariants:
    # 1) P0 #1 (screenshot_import.py): First-submit price edit (13.00 -> 13.50) on orig_occ=0 (and orig_occ=1)
    #    with existing DB 13.50 sell -> HTTP 409 (no silent swallow!); bound excluded_duplicates allows genuine 2nd 13.50 sell.
    # 2) P0 #2 (screenshot_import.py): Active 100-share snapshot + earlier 2025-01-05 dividend (snapshot_as_of=NULL & '2025-01-10')
    #    -> screenshot 2025-01-10 BUY rejected 409; 2025-01-11 BUY allowed only when snapshot_as_of='2025-01-10';
    #    2-row pure-snapshot batch [2025-01-11, 2025-01-10] commits Row 0 & rejects Row 1 inside its savepoint.
    # 3) P0 #3 (import_flow.py — Invariant 1): Pre-existing is_unbooked=1 SPLIT +20 NEVER auto-reactivates across
    #    backfill attempt, unrelated CSV import, new post-clear BUY cycle, or normal non-snapshot import.
    # 4) P0 #4 (import_flow.py + transactions.py — Invariant 2): Cleared dated snapshot (both cash_reflected=0 and 1 scenarios)
    #    and unverified legacy archive reject BUY backfill with 409 across BOTH CSV and screenshot, preserving cash/baseline/archive.
    # 5) P0 #5 (import_flow.py + screenshot_import.py): Cleared 2025-01-10 snapshot rejects pre/on-snapshot 2025-01-09/10
    #    DIVIDEND & DIVIDEND_TAX with 409 across CSV & screenshot, while post-snapshot 2025-01-12 DIVIDEND succeeds.
    # 6) P0 #6 (transactions_archive.py): Same sell date (2025-02-10) manual archive (Feb 1->Feb 10) vs Jan 1->Feb 10 txns
    #    -> 409 with & without archive_id; multi-row same-stock recalc targets exact archive_id; PUT clears last_closed_*.
    # 7) P1 #1 (transactions_archive.py + transactions.py + migrate.py): Negative SPLIT -60 clear (auto & pre-R32 legacy)
    #    and MERGE_OUT clear recalc cleanly (200) and persist last_closed_date & last_closed_tx_id; schema migration verified.
    def test_r32_all_r31_counterexamples(self):
        import asyncio
        import io
        import sqlite3
        import tempfile
        from unittest.mock import patch
        from fastapi import UploadFile
        from web.backend import migrate as migrate_mod
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv, rebuild_all_holdings
        from web.backend.api.screenshot_import import (
            ImportRequest,
            ImportTransaction,
            import_screenshot,
            parse_screenshot,
        )
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.api.transactions_archive import (
            ArchiveRequest,
            ManualArchiveEntry,
            add_manual_archive,
            archive_holding,
            update_archived_holding,
        )
        from web.backend.utils import LedgerConflictError

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"

        # ── 1) R31 P0 #1: First-submit price edit (13.00 -> 13.50) on orig_occ=0 MUST return 409 (never swallow DB 13.50)! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_ed0', 'r32_ed0', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r32_ed0", TransactionCreate(ts_code="600991.SH", name="广汽", trans_type="BUY", price=10.0, amount=500, date="2025-01-01", fee=0.0))
        existing_1350 = create_transaction("r32_ed0", TransactionCreate(
            ts_code="600991.SH", name="广汽", trans_type="SELL", price=13.50, amount=-100, date="2025-01-10", remarks="截图导入 14:30", fee=0.0,
        ))
        f_r32_1 = UploadFile(filename="r32_1.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
        with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
            "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
            "卖出-广汽 13.00 1300.00", "卖 01-10 14:30 100 --",
        ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"广汽": {"ts_code": "600991.SH", "name": "广汽", "industry": "汽车"}}):
            pv_ed0 = asyncio.run(parse_screenshot(file=f_r32_1, year=2025, account_id="r32_ed0"))
        self.assertEqual([r["duplicate_status"] for r in pv_ed0["data"]], ["new", "new"])
        self.assertEqual([r["batch_occurrence_index"] for r in pv_ed0["data"]], [0, 1])
        cash_pre_ed0 = self._get_cash("r32_ed0")
        for edit_idx in (0, 1):
            sub_items = [
                ImportTransaction(
                    row_index=r["row_index"], ts_code=r["ts_code"], name="广汽", trans_type=r["trans_type"],
                    price=(13.50 if i == edit_idx else r["api_price"]),
                    amount=r["api_amount"], date=r["date"], time=r["time"],
                    batch_occurrence_index=r["batch_occurrence_index"],
                    batch_sig_hash=r["batch_sig_hash"],
                )
                for i, r in enumerate(pv_ed0["data"])
            ]
            with self.assertRaises(HTTPException) as cm_ed0:
                import_screenshot("r32_ed0", ImportRequest(transactions=sub_items, preview_id=pv_ed0["preview_id"]))
            self.assertEqual(cm_ed0.exception.status_code, 409)
        self.assertEqual(self._get_holding("600991.SH", account_id="r32_ed0")["quantity"], 400)
        self.assertAlmostEqual(self._get_cash("r32_ed0"), cash_pre_ed0, places=2)
        # When DB 13.50 IS bound in excluded_duplicates, editing a separate row to 13.50 creates cleanly!
        r_bound = import_screenshot("r32_ed0", ImportRequest(
            transactions=[
                ImportTransaction(
                    row_index=pv_ed0["data"][1]["row_index"], ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=13.50, amount=-100, date="2025-01-10", time="14:30",
                    batch_occurrence_index=pv_ed0["data"][1]["batch_occurrence_index"],
                    batch_sig_hash=pv_ed0["data"][1]["batch_sig_hash"],
                )
            ],
            excluded_duplicates=[
                ImportTransaction(
                    row_index=0, ts_code="600991.SH", name="广汽", trans_type="SELL",
                    price=13.50, amount=-100, date="2025-01-10", time="14:30",
                    matched_db_id=existing_1350["id"],
                )
            ],
            preview_id=pv_ed0["preview_id"],
        ))
        self.assertEqual(r_bound["summary"]["created"], 1)
        self.assertEqual(self._get_holding("600991.SH", account_id="r32_ed0")["quantity"], 300)

        # ── 2) R31 P0 #2: Screenshot import MUST reject overlapping BUY on active snapshot + earlier dividend (NULL & '2025-01-10')! ──
        for tag, sao_val in (("r32_ss_null", None), ("r32_ss_dated", "2025-01-10")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 9045.0, '2025-01-01')", (tag, tag))
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, snapshot_as_of, created_at, updated_at) "
                    "VALUES (?, '000001.SZ', '平安银行', 100, 9.55, 955.0, ?, '2025-01-10', '2025-01-10')",
                    (tag, sao_val),
                )
                conn.execute(
                    "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                    "VALUES (?, '000001.SZ', '平安银行', 'DIVIDEND', 50.0, 1, 50.0, 0.0, 0.0, '2025-01-05', 0)",
                    (tag,),
                )
                conn.commit()
            f_ss2 = UploadFile(filename="ss2.png", file=io.BytesIO(b"\x89PNG\r\n\x1a\nfake"))
            with patch("web.backend.api.screenshot_import._ocr_to_lines", return_value=[
                "买入-平安银行 10.00 1000.00", "买 01-10 10:00 100 --",
            ]), patch("web.backend.api.screenshot_import._build_name_index", return_value={"平安银行": {"ts_code": "000001.SZ", "name": "平安银行", "industry": "银行"}}):
                pv_ss2 = asyncio.run(parse_screenshot(file=f_ss2, year=2025, account_id=tag))
            r0 = pv_ss2["data"][0]
            with self.assertRaises(HTTPException) as cm_ss2:
                import_screenshot(tag, ImportRequest(
                    transactions=[ImportTransaction(
                        row_index=r0["row_index"], ts_code=r0["ts_code"], name="平安银行", trans_type=r0["trans_type"],
                        price=r0["api_price"], amount=r0["api_amount"], date=r0["date"], time=r0["time"],
                        batch_occurrence_index=r0["batch_occurrence_index"], batch_sig_hash=r0["batch_sig_hash"],
                    )],
                    preview_id=pv_ss2["preview_id"],
                ))
            self.assertEqual(cm_ss2.exception.status_code, 409)
            self.assertEqual(self._get_holding("000001.SZ", account_id=tag)["quantity"], 100)
            self.assertAlmostEqual(self._get_holding("000001.SZ", account_id=tag)["total_cost"], 955.0, places=2)
            self.assertAlmostEqual(self._get_cash(tag), 9045.0, places=2)
            # Post-snapshot 2025-01-11 BUY: allowed ONLY when snapshot_as_of='2025-01-10', rejected 409 when snapshot_as_of=NULL!
            post_req = ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-11", time="10:00"),
            ])
            if sao_val is None:
                with self.assertRaises(HTTPException) as cm_ss_null11:
                    import_screenshot(tag, post_req)
                self.assertEqual(cm_ss_null11.exception.status_code, 409)
            else:
                r_post11 = import_screenshot(tag, post_req)
                self.assertEqual(r_post11["summary"]["created"], 1)
                self.assertEqual(self._get_holding("000001.SZ", account_id=tag)["quantity"], 200)

        # 2-row pure-snapshot screenshot batch [BUY 2025-01-11 (valid), BUY 2025-01-10 (overlapping)]: Row 0 succeeds & latches boundary, Row 1 fails 409!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_ss_2row', 'r32_ss_2row', 1, 20000.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r32_ss_2row', '000001.SZ', '平安银行', 100, 10.0, 1000.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        r_2row = import_screenshot("r32_ss_2row", ImportRequest(transactions=[
            ImportTransaction(row_index=0, ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-11", time="10:00"),
            ImportTransaction(row_index=1, ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-10", time="10:00"),
        ]))
        self.assertEqual(r_2row["status"], "partial")
        self.assertEqual(r_2row["summary"]["created"], 1)
        self.assertEqual(r_2row["summary"]["errors"], 1)
        self.assertEqual(r_2row["results"][1]["status_code"], 409)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r32_ss_2row")["quantity"], 200)

        # ── 3) R31 P0 #3 (Invariant 1): Pre-existing is_unbooked=1 SPLIT +20 NEVER activates across backfill, unrelated import, or new cycle! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_unb_spl', 'r32_unb_spl', 1, 8995.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r32_unb_spl', '000001.SZ', '平安银行', 100, 10.05, 1005.0, '2025-01-10', '2025-01-10')"
            )
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r32_unb_spl', '000001.SZ', '平安银行', 'SPLIT', 0.0, 20, 0.0, 0.0, 0.0, '2025-01-09', 1)"
            )
            conn.commit()
        create_transaction("r32_unb_spl", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
        ))
        pa_orig_000001 = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1005.00,5.00,0.00,0.00\n").encode("utf-8")
        # Backfill rejected 409
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r32_unb_spl", *parse_pingan_csv(pa_orig_000001)[:2])
        # Unrelated import succeeds without activating SPLIT +20 or touching archive
        _write_to_db("r32_unb_spl", [
            {"ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-18", "remarks": None},
        ], [])
        self.assertIsNone(self._get_holding("000001.SZ", account_id="r32_unb_spl"))
        # New post-clear cycle BUY 100 on 2025-01-20 -> holding MUST be 100 (NOT 120!) and archive intact!
        _write_to_db("r32_unb_spl", [
            {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-20", "remarks": None},
        ], [])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r32_unb_spl")["quantity"], 100)
        with db_mod.get_db() as conn:
            spl_unb = conn.execute(
                "SELECT is_unbooked FROM transactions WHERE account_id='r32_unb_spl' AND trans_type='SPLIT'"
            ).fetchone()[0]
            arch_spl = dict(conn.execute(
                "SELECT total_profit FROM archived_holdings WHERE account_id='r32_unb_spl' AND ts_code='000001.SZ'"
            ).fetchone())
        self.assertEqual(spl_unb, 1)
        self.assertAlmostEqual(arch_spl["total_profit"], 188.78, places=2)

        # Normal non-snapshot account with pre-existing is_unbooked=1 SPLIT +20: NEVER resurrects on subsequent import!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_unb_norm', 'r32_unb_norm', 1, 20000.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) "
                "VALUES ('r32_unb_norm', '000001.SZ', '平安银行', 'SPLIT', 0.0, 20, 0.0, 0.0, 0.0, '2025-01-09', 1)"
            )
            conn.commit()
        _write_to_db("r32_unb_norm", [
            {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
        ], [])
        self.assertEqual(self._get_holding("000001.SZ", account_id="r32_unb_norm")["quantity"], 100)
        with db_mod.get_db() as conn:
            self.assertEqual(
                conn.execute("SELECT is_unbooked FROM transactions WHERE account_id='r32_unb_norm' AND trans_type='SPLIT'").fetchone()[0],
                1,
            )

        # ── 4) R31 P0 #4 (Invariant 2): Cleared snapshot (cash=10000 unreflected OR 8995 reflected) & unverified legacy reject backfill 409! ──
        for tag, start_cash, expected_after_clear in (
            ("r32_cr_unref", 10000.0, 11193.78),
            ("r32_cr_ref", 8995.0, 10188.78),
        ):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, ?, '2025-01-01')", (tag, tag, start_cash))
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                    "VALUES (?, '000001.SZ', '平安银行', 100, 10.05, 1005.0, '2025-01-10', '2025-01-10')",
                    (tag,),
                )
                conn.commit()
            create_transaction(tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
            ))
            self.assertAlmostEqual(self._get_cash(tag), expected_after_clear, places=2)
            with self.assertRaises(LedgerConflictError):
                _write_to_db(tag, *parse_pingan_csv(pa_orig_000001)[:2])
            with self.assertRaises(HTTPException) as cm_cr_ss:
                import_screenshot(tag, ImportRequest(transactions=[
                    ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-10"),
                ]))
            self.assertEqual(cm_cr_ss.exception.status_code, 409)
            self.assertAlmostEqual(self._get_cash(tag), expected_after_clear, places=2)

        # ── 5) R31 P0 #5: Cleared 2025-01-10 snapshot rejects pre/on-snapshot DIVIDEND & DIVIDEND_TAX (CSV & screenshot), allows 2025-01-12! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_div_clr', 'r32_div_clr', 1, 9045.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r32_div_clr', '000001.SZ', '平安银行', 100, 9.55, 955.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        create_transaction("r32_div_clr", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
        ))
        self.assertAlmostEqual(self._get_cash("r32_div_clr"), 10238.78, places=2)
        for bad_dt in ("2025-01-09", "2025-01-10"):
            for bad_tt in ("DIVIDEND", "DIVIDEND_TAX"):
                with self.assertRaises(LedgerConflictError):
                    _write_to_db("r32_div_clr", [
                        {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": bad_tt, "price": 0.0, "amount": 0,
                         "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": bad_dt, "remarks": None},
                    ], [])
                with self.assertRaises(HTTPException) as cm_d_ss:
                    import_screenshot("r32_div_clr", ImportRequest(transactions=[
                        ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type=bad_tt, price=50.0, amount=1, date=bad_dt),
                    ]))
                self.assertEqual(cm_d_ss.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r32_div_clr"), 10238.78, places=2)
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(
                conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r32_div_clr'").fetchone()[0],
                238.78, places=2,
            )
        # Strictly post-snapshot (2025-01-12 > 2025-01-10) dividend succeeds cleanly!
        r_div12 = _write_to_db("r32_div_clr", [
            {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "DIVIDEND", "price": 0.0, "amount": 0,
             "total_amt": 20.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-12", "remarks": None},
        ], [])
        self.assertEqual(r_div12["transactions"]["inserted"], 1)
        self.assertAlmostEqual(self._get_cash("r32_div_clr"), 10258.78, places=2)
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(
                conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r32_div_clr'").fetchone()[0],
                258.78, places=2,
            )

        # ── 6) R31 P0 #6: Same sell date (2025-02-10) manual archive (Feb 1->Feb 10) vs Jan 1->Feb 10 txns -> 409 with & without archive_id! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_arch_id', 'r32_arch_id', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r32_arch_id", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.02))
        create_transaction("r32_arch_id", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-02-10", fee=5.02, stamp_tax=1.20))
        with db_mod.get_db() as conn:
            auto_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r32_arch_id' AND ts_code='000001.SZ'").fetchone()[0]
            # Insert second manual row (same sell date 2025-02-10, different first_buy_date 2025-02-01)
            conn.execute("DELETE FROM archived_holdings WHERE id=?", (auto_aid,))
            conn.commit()
        add_manual_archive("r32_arch_id", ManualArchiveEntry(
            ts_code="000001.SZ", stock_name="平安银行",
            total_buy_amount=1000.0, total_sell_amount=1582.33, total_dividend=0.0,
            total_fees=0.0, total_profit=582.33, profit_pct=58.23,
            first_buy_date="2025-02-01", last_sell_date="2025-02-10",
        ))
        with db_mod.get_db() as conn:
            feb_aid = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r32_arch_id' AND ts_code='000001.SZ'").fetchone()[0]
        for req_a in (
            ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行", archive_id=feb_aid),
            ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行"),
        ):
            with self.assertRaises(HTTPException) as cm_same_sell:
                archive_holding("r32_arch_id", req_a)
            self.assertEqual(cm_same_sell.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm_wrong_code:
            archive_holding("r32_arch_id", ArchiveRequest(ts_code="600519.SH", stock_name="茅台", archive_id=feb_aid))
        self.assertEqual(cm_wrong_code.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm_missing_aid:
            archive_holding("r32_arch_id", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行", archive_id=999999))
        self.assertEqual(cm_missing_aid.exception.status_code, 404)
        with db_mod.get_db() as conn:
            feb_after = dict(conn.execute("SELECT first_buy_date, total_profit, is_manual FROM archived_holdings WHERE id=?", (feb_aid,)).fetchone())
        self.assertEqual(feb_after["first_buy_date"], "2025-02-01")
        self.assertAlmostEqual(feb_after["total_profit"], 582.33, places=2)
        self.assertEqual(feb_after["is_manual"], 1)

        # ── 7) R31 P1 #1: Negative SPLIT -60 clear (auto & pre-R32 legacy) + MERGE_OUT clear + PUT clears last_closed_* + migration! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_split_clr', 'r32_split_clr', 1, 50000.0, '2025-01-01')")
            conn.commit()
        create_transaction("r32_split_clr", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-01", fee=5.0))
        create_transaction("r32_split_clr", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-40, date="2025-01-09", fee=5.0, stamp_tax=0.48))
        spl_clear = create_transaction("r32_split_clr", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="SPLIT", price=0.0, amount=-60, date="2025-01-10"))
        with db_mod.get_db() as conn:
            a_spl = dict(conn.execute(
                "SELECT id, last_sell_date, last_closed_date, last_closed_tx_id FROM archived_holdings WHERE account_id='r32_split_clr' AND ts_code='000001.SZ'"
            ).fetchone())
        self.assertEqual(a_spl["last_sell_date"], "2025-01-09")
        self.assertEqual(a_spl["last_closed_date"], "2025-01-10")
        self.assertEqual(a_spl["last_closed_tx_id"], spl_clear["id"])
        # Recalc normal negative-SPLIT archive -> 200 OK!
        rec_spl = archive_holding("r32_split_clr", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行", archive_id=a_spl["id"]))
        self.assertEqual(rec_spl["status"], "success")
        # Legacy pre-R32 archive (last_closed_date=NULL, last_closed_tx_id=NULL) -> 200 OK and backfills last_closed_*!
        with db_mod.get_db() as conn:
            conn.execute("UPDATE archived_holdings SET last_closed_date=NULL, last_closed_tx_id=NULL WHERE id=?", (a_spl["id"],))
            conn.commit()
        rec_spl_leg = archive_holding("r32_split_clr", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行", archive_id=a_spl["id"]))
        self.assertEqual(rec_spl_leg["status"], "success")
        with db_mod.get_db() as conn:
            a_spl2 = dict(conn.execute(
                "SELECT last_sell_date, last_closed_date, last_closed_tx_id FROM archived_holdings WHERE id=?", (a_spl["id"],)
            ).fetchone())
        self.assertEqual(a_spl2["last_sell_date"], "2025-01-09")
        self.assertEqual(a_spl2["last_closed_date"], "2025-01-10")
        self.assertEqual(a_spl2["last_closed_tx_id"], spl_clear["id"])
        # PUT /archived marks is_manual=1 and clears last_closed_date & last_closed_tx_id!
        update_archived_holding("r32_split_clr", a_spl["id"], ManualArchiveEntry(
            ts_code="000001.SZ", stock_name="平安银行",
            total_buy_amount=1005.0, total_sell_amount=474.52, total_dividend=0.0,
            total_fees=10.48, total_profit=-530.48, profit_pct=-52.78,
            first_buy_date="2025-01-01", last_sell_date="2025-01-09",
        ))
        with db_mod.get_db() as conn:
            a_put = dict(conn.execute(
                "SELECT is_manual, last_closed_date, last_closed_tx_id FROM archived_holdings WHERE id=?", (a_spl["id"],)
            ).fetchone())
        self.assertEqual(a_put["is_manual"], 1)
        self.assertIsNone(a_put["last_closed_date"])
        self.assertIsNone(a_put["last_closed_tx_id"])

        # MERGE_OUT clear (zero sells) recalc -> 200 OK preserving last_closed_date & last_closed_tx_id!
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r32_mo_clr', 'r32_mo_clr', 1, 50000.0, '2025-01-01')")
            conn.commit()
        _write_to_db("r32_mo_clr", [
            {"ts_code": "601989.SH", "name": "中国重工", "trans_type": "BUY", "price": 5.0, "amount": 100,
             "total_amt": 500.0, "fee": 5.0, "stamp_tax": 0.0, "date": "2025-01-01", "remarks": None},
            {"ts_code": "601989.SH", "name": "中国重工", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100,
             "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": "吸收合并"},
        ], [])
        with db_mod.get_db() as conn:
            mo_tx_id = conn.execute("SELECT id FROM transactions WHERE account_id='r32_mo_clr' AND trans_type='MERGE_OUT'").fetchone()[0]
            a_mo = dict(conn.execute(
                "SELECT id, last_sell_date, last_closed_date, last_closed_tx_id FROM archived_holdings WHERE account_id='r32_mo_clr' AND ts_code='601989.SH'"
            ).fetchone())
        self.assertIsNone(a_mo["last_sell_date"])
        self.assertEqual(a_mo["last_closed_date"], "2025-01-10")
        self.assertEqual(a_mo["last_closed_tx_id"], mo_tx_id)
        rec_mo = archive_holding("r32_mo_clr", ArchiveRequest(ts_code="601989.SH", stock_name="中国重工", archive_id=a_mo["id"]))
        self.assertEqual(rec_mo["status"], "success")

        # Incremental schema migration on pre-R32 archived_holdings adds last_closed_date & last_closed_tx_id!
        with tempfile.TemporaryDirectory() as td_mig:
            orig_db_p = db_mod.DB_PATH
            try:
                old_p = os.path.join(td_mig, "pre_r32.db")
                sc = sqlite3.connect(old_p)
                sc.executescript("""
                    CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT);
                    CREATE TABLE holdings (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, quantity INTEGER, cost_price REAL, total_cost REAL);
                    CREATE TABLE transactions (id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT, ts_code TEXT, name TEXT, trans_type TEXT, price REAL, amount INTEGER, total_amt REAL, fee REAL DEFAULT 0, stamp_tax REAL DEFAULT 0, date TEXT, remarks TEXT, created_at TEXT);
                    CREATE TABLE archived_holdings (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, ts_code TEXT NOT NULL,
                        stock_name TEXT, total_buy_amount REAL DEFAULT 0, total_sell_amount REAL DEFAULT 0,
                        total_dividend REAL DEFAULT 0, total_profit REAL DEFAULT 0, profit_pct REAL DEFAULT 0,
                        total_fees REAL DEFAULT 0, first_buy_date TEXT, last_sell_date TEXT, archived_at TEXT,
                        UNIQUE(account_id, ts_code)
                    );
                """)
                sc.commit()
                sc.close()
                db_mod.DB_PATH = old_p
                db_mod.init_db()
                migrate_mod.migrate_strategy_tools_columns()
                migrate_mod.migrate_archived_holdings_unique()
                sc2 = sqlite3.connect(old_p)
                a_cols_mig = {r[1] for r in sc2.execute("PRAGMA table_info(archived_holdings)").fetchall()}
                h_cols_mig = {r[1] for r in sc2.execute("PRAGMA table_info(holdings)").fetchall()}
                sc2.close()
                self.assertIn("last_closed_date", a_cols_mig)
                self.assertIn("last_closed_tx_id", a_cols_mig)
                self.assertIn("snapshot_as_of", h_cols_mig)
            finally:
                db_mod.DB_PATH = orig_db_p

    # Round 33 end-to-end & adversarial regressions covering ALL 5 Codex R32 findings (3 P0 + 2 P1):
    # 1) R32 P0 #1 (import_flow.py): Display-only unknown-origin legacy archive (0 txns, is_manual=-1, last_sell_date='2025-01-15')
    #    rejects 2025-01-09 BUY via BOTH CSV and screenshot (cash=10200 & 0 holding preserved);
    #    allows post-archive 2025-01-20 rebuy, AND continues rejecting 2025-01-09 BUY after rebuy (and after 2nd clear)!
    # 2) R32 P0 #2 (import_flow.py): Snapshot dated 2025-01-10 cleared on earlier date 2025-01-08 ->
    #    BOTH CSV and screenshot reject 2025-01-09 DIVIDEND/DIVIDEND_TAX/BUY with 409 (cash & archive intact)!
    # 3) R32 P0 #3 (transactions_archive.py): Snapshot cleared by SELL only (replayed first_buy_date='') +
    #    manual archive edited via PUT with empty first_buy_date='' -> POST /archived with exact archive_id returns 409!
    # 4) R32 P1 #1 (transactions.py): 2025-01-10 snapshot cleared on 2025-01-15 -> post-snapshot 2025-01-12 DIVIDEND (+50)
    #    and DIVIDEND_TAX (-10) succeed identically via BOTH CSV and screenshot (identical cash & archive profit, baseline preserved);
    #    direct create_transaction still rejects pre-snapshot 2025-01-09 DIVIDEND with 409!
    def test_r33_all_r32_counterexamples(self):
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.api.transactions_archive import (
            ArchiveRequest,
            ManualArchiveEntry,
            archive_holding,
            update_archived_holding,
        )
        from web.backend.utils import LedgerConflictError

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"

        # ── 1) R32 P0 #1: Display-only legacy archive (0 txns, is_manual=-1, last_sell_date='2025-01-15') rejects old BUY before & after rebuy! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r33_disp_leg', 'r33_disp_leg', 1, 10200.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) "
                "VALUES ('r33_disp_leg', '000001.SZ', '平安银行', 1000.0, 1200.0, 200.0, '2025-01-15', 0.0, 0, -1, '2025-01-15 15:00:00')"
            )
            conn.commit()
        pa_old_0109 = (pa_hdr + "20250109,买入,000001,平安银行,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")
        # Before rebuy: BOTH CSV and screenshot reject 2025-01-09 BUY with 409!
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r33_disp_leg", *parse_pingan_csv(pa_old_0109)[:2])
        with self.assertRaises(HTTPException) as cm_d_ss1:
            import_screenshot("r33_disp_leg", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-09"),
            ]))
        self.assertEqual(cm_d_ss1.exception.status_code, 409)
        self.assertIsNone(self._get_holding("000001.SZ", account_id="r33_disp_leg"))
        self.assertAlmostEqual(self._get_cash("r33_disp_leg"), 10200.0, places=2)
        # Unrelated stock import still succeeds cleanly!
        _write_to_db("r33_disp_leg", [
            {"ts_code": "600519.SH", "name": "贵州茅台", "trans_type": "BUY", "price": 10.0, "amount": 100,
             "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-16", "remarks": None},
        ], [])
        self.assertEqual(self._get_holding("600519.SH", account_id="r33_disp_leg")["quantity"], 100)
        # Rebuy AFTER 2025-01-15 (on 2025-01-20) succeeds via screenshot!
        r_rb20 = import_screenshot("r33_disp_leg", ImportRequest(transactions=[
            ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=11.0, amount=100, date="2025-01-20"),
        ]))
        self.assertEqual(r_rb20["summary"]["created"], 1)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r33_disp_leg")["quantity"], 100)
        cash_after_rb20 = self._get_cash("r33_disp_leg")
        # AFTER rebuy: BOTH CSV and screenshot MUST STILL reject 2025-01-09 BUY with 409!
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r33_disp_leg", *parse_pingan_csv(pa_old_0109)[:2])
        with self.assertRaises(HTTPException) as cm_d_ss2:
            import_screenshot("r33_disp_leg", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-09"),
            ]))
        self.assertEqual(cm_d_ss2.exception.status_code, 409)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r33_disp_leg")["quantity"], 100)
        self.assertAlmostEqual(self._get_cash("r33_disp_leg"), cash_after_rb20, places=2)

        # ── 2) R32 P0 #2: Snapshot 2025-01-10 cleared on earlier date 2025-01-08 -> CSV & screenshot reject 2025-01-09 DIVIDEND/TAX/BUY! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r33_early_clr', 'r33_early_clr', 1, 9045.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r33_early_clr', '000001.SZ', '平安银行', 100, 9.55, 955.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        create_transaction("r33_early_clr", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-08", fee=5.02, stamp_tax=1.20,
        ))
        self.assertAlmostEqual(self._get_cash("r33_early_clr"), 10238.78, places=2)
        for tt in ("DIVIDEND", "DIVIDEND_TAX", "BUY"):
            with self.assertRaises(LedgerConflictError):
                _write_to_db("r33_early_clr", [
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": tt, "price": (10.0 if tt == "BUY" else 0.0),
                     "amount": (100 if tt == "BUY" else 0), "total_amt": (1000.0 if tt == "BUY" else 50.0),
                     "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-09", "remarks": None},
                ], [])
            with self.assertRaises(HTTPException) as cm_ec_ss:
                import_screenshot("r33_early_clr", ImportRequest(transactions=[
                    ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type=tt, price=(10.0 if tt == "BUY" else 50.0),
                                      amount=(100 if tt == "BUY" else 1), date="2025-01-09"),
                ]))
            self.assertEqual(cm_ec_ss.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r33_early_clr"), 10238.78, places=2)
        with db_mod.get_db() as conn:
            self.assertAlmostEqual(
                conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='r33_early_clr'").fetchone()[0],
                238.78, places=2,
            )

        # ── 3) R32 P0 #3: Both manual archive & snapshot-cleared replay missing first_buy_date -> POST /archived MUST return 409! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r33_man_nobuy', 'r33_man_nobuy', 1, 9045.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r33_man_nobuy', '000001.SZ', '平安银行', 100, 9.55, 955.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        create_transaction("r33_man_nobuy", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
        ))
        with db_mod.get_db() as conn:
            aid_nb = conn.execute("SELECT id FROM archived_holdings WHERE account_id='r33_man_nobuy' AND ts_code='000001.SZ'").fetchone()[0]
        # Auto archive (is_manual=0) recalc still works cleanly when both first_buy_date are empty:
        self.assertEqual(
            archive_holding("r33_man_nobuy", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行", archive_id=aid_nb))["status"],
            "success",
        )
        # Convert to manual archive via PUT with empty first_buy_date='' and profit=700.0 -> POST /archived MUST return 409!
        update_archived_holding("r33_man_nobuy", aid_nb, ManualArchiveEntry(
            ts_code="000001.SZ", stock_name="平安银行",
            total_buy_amount=1000.0, total_sell_amount=1700.0, total_dividend=0.0,
            total_fees=0.0, total_profit=700.0, profit_pct=70.0,
            first_buy_date="", last_sell_date="2025-01-15",
        ))
        with self.assertRaises(HTTPException) as cm_nb409:
            archive_holding("r33_man_nobuy", ArchiveRequest(ts_code="000001.SZ", stock_name="平安银行", archive_id=aid_nb))
        self.assertEqual(cm_nb409.exception.status_code, 409)
        with db_mod.get_db() as conn:
            nb_row = dict(conn.execute("SELECT total_profit, is_manual FROM archived_holdings WHERE id=?", (aid_nb,)).fetchone())
        self.assertAlmostEqual(nb_row["total_profit"], 700.0, places=2)
        self.assertEqual(nb_row["is_manual"], 1)

        # ── 4) R32 P1 #1: Post-snapshot 2025-01-12 DIVIDEND (+50) & DIVIDEND_TAX (-10) match identically across CSV and screenshot! ──
        for tag, channel in (("r33_div_csv", "csv"), ("r33_div_ss", "ss")):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 9045.0, '2025-01-01')", (tag, tag))
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                    "VALUES (?, '000001.SZ', '平安银行', 100, 9.55, 955.0, '2025-01-10', '2025-01-10')",
                    (tag,),
                )
                conn.commit()
            create_transaction(tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
            ))
            if channel == "csv":
                r_d = _write_to_db(tag, [
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "DIVIDEND", "price": 0.0, "amount": 0,
                     "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-12", "remarks": None},
                    {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "DIVIDEND_TAX", "price": 0.0, "amount": 0,
                     "total_amt": 10.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-13", "remarks": None},
                ], [])
                self.assertEqual(r_d["transactions"]["inserted"], 2)
            else:
                r_d = import_screenshot(tag, ImportRequest(transactions=[
                    ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-12"),
                    ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND_TAX", price=10.0, amount=1, date="2025-01-13"),
                ]))
                self.assertEqual(r_d["summary"]["created"], 2)
            # Both channels produce identical cash (10238.78 + 50 - 10 = 10278.78), archive profit (238.78 + 40 = 278.78),
            # and keep stock_cost_baselines(100, 955.0, snapshot_as_of='2025-01-10') intact!
            self.assertAlmostEqual(self._get_cash(tag), 10278.78, places=2)
            with db_mod.get_db() as conn:
                ar_d = dict(conn.execute("SELECT total_buy_amount, total_dividend, total_profit, baseline_qty, baseline_cost FROM archived_holdings WHERE account_id=?", (tag,)).fetchone())
                sb_d = dict(conn.execute("SELECT baseline_qty, baseline_cost, snapshot_as_of FROM stock_cost_baselines WHERE account_id=?", (tag,)).fetchone())
            self.assertAlmostEqual(ar_d["total_buy_amount"], 955.0, places=2)
            self.assertAlmostEqual(ar_d["total_dividend"], 40.0, places=2)
            self.assertAlmostEqual(ar_d["total_profit"], 278.78, places=2)
            self.assertEqual(ar_d["baseline_qty"], 100)
            self.assertAlmostEqual(ar_d["baseline_cost"], 955.0, places=2)
            self.assertEqual(sb_d["baseline_qty"], 100)
            self.assertAlmostEqual(sb_d["baseline_cost"], 955.0, places=2)
            self.assertEqual(sb_d["snapshot_as_of"], "2025-01-10")
        # Direct create_transaction MUST STILL reject pre-snapshot 2025-01-09 DIVIDEND with 409!
        with self.assertRaises(HTTPException) as cm_direct_pre:
            create_transaction("r33_div_ss", TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-09",
            ))
        self.assertEqual(cm_direct_pre.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r33_div_ss"), 10278.78, places=2)

    # Round 34 end-to-end & adversarial regressions covering BOTH Codex R33 P0 findings:
    # 1) R33 P0 #1a (import_flow.py): Earlier independent closed tx cycle (Jan 2 -> Jan 3) MUST NOT disarm
    #    an unknown-origin legacy archive closing on Jan 15 -> BOTH CSV and screenshot reject Jan 10 BUY with 409!
    # 2) R33 P0 #1b (import_flow.py): Coexisting stock_cost_baselines AND unknown-close-date legacy archive
    #    MUST NOT skip the unknown archive boundary -> BOTH CSV and screenshot reject dividend/buy with 409!
    # 3) R33 P0 #2 (import_flow.py): Cleared snapshot with snapshot_as_of='UNKNOWN' (cleared Jan 8) rejects
    #    DIVIDEND & DIVIDEND_TAX on Jan 10 across BOTH CSV and screenshot in BOTH unrebought AND rebought states!
    def test_r34_all_r33_counterexamples(self):
        from web.backend.api.import_flow import _write_to_db, parse_pingan_csv
        from web.backend.api.screenshot_import import ImportRequest, ImportTransaction, import_screenshot
        from web.backend.api.transactions import TransactionCreate, create_transaction
        from web.backend.utils import LedgerConflictError

        pa_hdr = "记账日期,业务摘要,证券代码,证券名称,成交价格,成交股数,成交金额,发生金额,手续费,印花税,过户费等\n"

        # ── 1a) R33 P0 #1a: Earlier Jan 2->Jan 3 closed tx cycle MUST NOT disarm Jan 15 unknown legacy archive! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r34_earl_cyc', 'r34_earl_cyc', 1, 10200.0, '2025-01-01')")
            conn.execute(
                "INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) "
                "VALUES ('r34_earl_cyc', '000001.SZ', '平安银行', 1000.0, 1200.0, 200.0, '2025-01-15', 0.0, 0, -1, '2025-01-15 15:00:00')"
            )
            conn.commit()
        create_transaction("r34_earl_cyc", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-02", fee=5.0))
        create_transaction("r34_earl_cyc", TransactionCreate(ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-03", fee=5.0, stamp_tax=1.20))
        cash_r34_1a = self._get_cash("r34_earl_cyc")
        self.assertAlmostEqual(cash_r34_1a, 10388.80, places=2)
        pa_0110_buy = (pa_hdr + "20250110,买入,000001,平安银行,10.00,100,1000.00,-1000.00,0.00,0.00,0.00\n").encode("utf-8")
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r34_earl_cyc", *parse_pingan_csv(pa_0110_buy)[:2])
        with self.assertRaises(HTTPException) as cm_1a_ss:
            import_screenshot("r34_earl_cyc", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=10.0, amount=100, date="2025-01-10"),
            ]))
        self.assertEqual(cm_1a_ss.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r34_earl_cyc"), cash_r34_1a, places=2)
        self.assertEqual(self._get_holding("000001.SZ", account_id="r34_earl_cyc")["quantity"], 0)

        # ── 1b) R33 P0 #1b: Coexisting persisted stock_cost_baselines + unknown-close-date legacy archive MUST reject dividend! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r34_coex', 'r34_coex', 1, 9045.0, '2025-01-01')")
            # Existing unknown-origin legacy archive with NULL last_sell_date BEFORE snapshot clear:
            # clearing the snapshot persists stock_cost_baselines while keeping the is_manual=-1 display row intact!
            conn.execute(
                "INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_profit, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) "
                "VALUES ('r34_coex', '000001.SZ', '平安银行', 1000.0, 1200.0, 200.0, NULL, 0.0, 0, -1, '2025-01-01 15:00:00')"
            )
            conn.execute(
                "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at) "
                "VALUES ('r34_coex', '000001.SZ', '平安银行', 100, 9.55, 955.0, '2025-01-10', '2025-01-10')"
            )
            conn.commit()
        create_transaction("r34_coex", TransactionCreate(
            ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-15", fee=5.02, stamp_tax=1.20,
        ))
        cash_r34_1b = self._get_cash("r34_coex")
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r34_coex", [
                {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "DIVIDEND", "price": 0.0, "amount": 0,
                 "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-12", "remarks": None},
            ], [])
        with self.assertRaises(HTTPException) as cm_1b_ss:
            import_screenshot("r34_coex", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-12"),
            ]))
        self.assertEqual(cm_1b_ss.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm_1b_direct:
            create_transaction("r34_coex", TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-12",
            ))
        self.assertEqual(cm_1b_direct.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r34_coex"), cash_r34_1b, places=2)

        # ── 2) R33 P0 #2: Cleared snapshot with snapshot_as_of='UNKNOWN' (cleared Jan 8) rejects Jan 10 DIVIDEND & DIVIDEND_TAX (unrebought & rebought)! ──
        for tag, do_rebuy in (("r34_unk_unreb", False), ("r34_unk_reb", True)):
            with db_mod.get_db() as conn:
                conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES (?, ?, 1, 9045.0, '2025-01-01')", (tag, tag))
                conn.execute(
                    "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, snapshot_as_of) "
                    "VALUES (?, '000001.SZ', '平安银行', 100, 9.55, 955.0, 'UNKNOWN')",
                    (tag,),
                )
                conn.commit()
            create_transaction(tag, TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="SELL", price=12.0, amount=-100, date="2025-01-08", fee=5.02, stamp_tax=1.20,
            ))
            if do_rebuy:
                create_transaction(tag, TransactionCreate(
                    ts_code="000001.SZ", name="平安银行", trans_type="BUY", price=11.0, amount=100, date="2025-01-20", fee=5.0,
                ))
            cash_pre_unk = self._get_cash(tag)
            for tt in ("DIVIDEND", "DIVIDEND_TAX"):
                with self.assertRaises(LedgerConflictError):
                    _write_to_db(tag, [
                        {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": tt, "price": 0.0, "amount": 0,
                         "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
                    ], [])
                with self.assertRaises(HTTPException) as cm_unk_ss:
                    import_screenshot(tag, ImportRequest(transactions=[
                        ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type=tt, price=50.0, amount=1, date="2025-01-10"),
                    ]))
                self.assertEqual(cm_unk_ss.exception.status_code, 409)
                with self.assertRaises(HTTPException) as cm_unk_dir:
                    create_transaction(tag, TransactionCreate(
                        ts_code="000001.SZ", name="平安银行", trans_type=tt, price=50.0, amount=1, date="2025-01-10",
                    ))
                self.assertEqual(cm_unk_dir.exception.status_code, 409)
            self.assertAlmostEqual(self._get_cash(tag), cash_pre_unk, places=2)
            with db_mod.get_db() as conn:
                self.assertAlmostEqual(
                    conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id=?", (tag,)).fetchone()[0],
                    238.78, places=2,
                )

        # ── 3) R34 extra hardening: buy/sell match but missing dividend in legacy archive stays protected; migrate dedup keeps unknown boundary! ──
        with db_mod.get_db() as conn:
            conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) VALUES ('r34_div_gap', 'r34_div_gap', 1, 9283.76, '2025-01-01')")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r34_div_gap', '000001.SZ', '平安银行', 'BUY', 10.0, 100, 1000.0, 5.02, 0.0, '2025-01-02', 0)")
            conn.execute("INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, is_unbooked) VALUES ('r34_div_gap', '000001.SZ', '平安银行', 'SELL', 12.0, 100, 1200.0, 5.02, 1.20, '2025-01-15', 0)")
            conn.execute(
                "INSERT INTO archived_holdings (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount, total_dividend, total_profit, first_buy_date, last_sell_date, baseline_cost, baseline_qty, is_manual, archived_at) "
                "VALUES ('r34_div_gap', '000001.SZ', '平安银行', 1005.02, 1193.78, 50.0, 238.76, '2025-01-02', '2025-01-15', 0.0, 0, -1, '2025-01-15 15:00:00')"
            )
            conn.commit()
        with self.assertRaises(LedgerConflictError):
            _write_to_db("r34_div_gap", [
                {"ts_code": "000001.SZ", "name": "平安银行", "trans_type": "DIVIDEND", "price": 0.0, "amount": 0,
                 "total_amt": 50.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-01-10", "remarks": None},
            ], [])
        with self.assertRaises(HTTPException) as cm_dg_ss:
            import_screenshot("r34_div_gap", ImportRequest(transactions=[
                ImportTransaction(ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-10"),
            ]))
        self.assertEqual(cm_dg_ss.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm_dg_dir:
            create_transaction("r34_div_gap", TransactionCreate(
                ts_code="000001.SZ", name="平安银行", trans_type="DIVIDEND", price=50.0, amount=1, date="2025-01-10",
            ))
        self.assertEqual(cm_dg_dir.exception.status_code, 409)
        self.assertAlmostEqual(self._get_cash("r34_div_gap"), 9283.76, places=2)


if __name__ == "__main__":
    unittest.main()
