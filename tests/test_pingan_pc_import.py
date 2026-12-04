# -*- coding: utf-8 -*-
"""Unit and regression tests for Pingan PC client (22-col .xls / .xlsx / .csv) flow import."""
import asyncio
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime

import openpyxl
from fastapi import HTTPException, UploadFile

from web.backend import database as db_mod
from web.backend.api.import_flow import (
    _infer_pingan_pc_ts_code,
    _parse_date,
    _write_to_db,
    import_flow,
    parse_pingan,
    parse_pingan_csv,
    parse_pingan_xls,
)


class PinganPcImportTests(unittest.TestCase):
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
                "VALUES ('acc_pa', 'A-02', 2, 1000000.0, '2025-01-01 00:00:00')"
            )
            conn.commit()

    def tearDown(self):
        db_mod.DB_PATH = self._orig_db_path
        db_mod.USER_DB_PATH = self._orig_user_db
        db_mod.REFERENCE_DB_PATH = self._orig_ref_db
        self._tmpdir.cleanup()

    def test_parse_date_boundaries(self):
        self.assertEqual(_parse_date("2026/11/2"), "2026-11-02")
        self.assertEqual(_parse_date("2026/1/12"), "2026-01-12")
        self.assertEqual(_parse_date("2026/1/5"), "2026-01-05")
        self.assertEqual(_parse_date("2026-1-5"), "2026-01-05")
        self.assertEqual(_parse_date("2026.1.5"), "2026-01-05")
        self.assertEqual(_parse_date("20261102"), "2026-11-02")
        self.assertEqual(_parse_date("20261102.0"), "2026-11-02")
        self.assertEqual(_parse_date("2026-11-02 09:30:00"), "2026-11-02")
        self.assertEqual(_parse_date(datetime(2026, 11, 5, 0, 0)), "2026-11-05")

    def test_infer_pingan_pc_ts_code(self):
        self.assertEqual(_infer_pingan_pc_ts_code("600057"), "600057.SH")
        self.assertEqual(_infer_pingan_pc_ts_code("002091"), "002091.SZ")
        self.assertEqual(_infer_pingan_pc_ts_code("920419"), "920419.BJ")
        self.assertEqual(_infer_pingan_pc_ts_code("00700"), "00700.HK")
        self.assertEqual(_infer_pingan_pc_ts_code(50), "000050.SZ")
        self.assertEqual(_infer_pingan_pc_ts_code(685), "000685.SZ")
        self.assertEqual(_infer_pingan_pc_ts_code(2091), "002091.SZ")
        self.assertEqual(_infer_pingan_pc_ts_code(2091.0), "002091.SZ")
        self.assertEqual(_infer_pingan_pc_ts_code(700, currency="港币"), "00700.HK")
        self.assertEqual(_infer_pingan_pc_ts_code(700, currency="HKD"), "00700.HK")

    def test_dividend_red_share_vs_pure_split_and_dedup(self):
        header = (
            "发生日期", "业务名称", "证券代码", "证券名称", "成交均价", "成交数量",
            "成交金额", "股份余额", "手续费", "印花税", "过户费", "其他费",
            "发生金额", "资金余额", "委托编号", "成交编号", "委托价格", "委托数量",
            "股东代码", "资金帐号", "币种", "备注",
        )
        rows = [
            header,
            # 沪市现金分红：成交数量填的是股份余额 1300，发生金额 143 -> 仅记 DIVIDEND，不记 SPLIT
            ("2026/11/5", "红股派息", "601319", "中国人保", 0, 1300, 143, 1300, 0, 0, 0, 0, 143, 807286, "", "", 0, 0, "A304", "3090", "人民币", ""),
            # 深市现金分红：成交数量为 0，发生金额 359.99 -> DIVIDEND
            ("2026/11/12", "红股派息", 2091, "江苏国泰", 0, 0, 359.99, 1800, 0, 0, 0, 0, 359.99, 892.21, "", "", 0, 0, "1317", "3090", "人民币", ""),
            # 纯送股：发生金额=0，成交金额=0，成交数量=400 -> SPLIT
            ("2026/6/1", "红股派息", "600668", "尖峰集团", 0, 400, 0, 2400, 0, 0, 0, 0, 0, 1000, "", "", 0, 0, "A304", "3090", "人民币", ""),
            # 逆回购应静默忽略
            ("2026/11/2", "通用回购逆回购", "131810", "Ｒ-001", 1.11, 8070, 807000, 0, 8.07, 0, 0, 0, -807008.07, 76.56, "", "", 1.11, 8070, "1317", "3090", "人民币", ""),
        ]
        tsv_text = "\r\n".join("\t".join(str(c) for c in r) for r in rows)
        txs, cfs, warns, _ = parse_pingan_xls(tsv_text.encode("gbk"))
        self.assertEqual(warns, [])
        self.assertEqual(cfs, [])
        self.assertEqual(len(txs), 3)

        self.assertEqual(txs[0]["trans_type"], "DIVIDEND")
        self.assertEqual(txs[0]["ts_code"], "601319.SH")
        self.assertEqual(txs[0]["amount"], 1300)
        self.assertEqual(txs[0]["share_basis"], 1300)
        self.assertEqual(txs[0]["total_amt"], 143.0)

        self.assertEqual(txs[1]["trans_type"], "DIVIDEND")
        self.assertEqual(txs[1]["ts_code"], "002091.SZ")
        self.assertEqual(txs[1]["amount"], 0)
        self.assertIsNone(txs[1]["share_basis"])
        self.assertEqual(txs[1]["total_amt"], 359.99)

        self.assertEqual(txs[2]["trans_type"], "SPLIT")
        self.assertEqual(txs[2]["ts_code"], "600668.SH")
        self.assertEqual(txs[2]["amount"], 400)

        # 写入后，与旧版平安双语 CSV 的「股息派发」重叠导入应精确去重
        res1 = _write_to_db("acc_pa", txs[:1], [])
        self.assertEqual(res1["transactions"]["inserted"], 1)

        bilingual_csv = (
            '"记账日期\nDate","业务摘要\nSummary","资产账户\nAcct","股东帐号\nHolder","证券代码\nCode","证券名称\nName",'
            '"成交股数\nQty","成交价格\nPrice","成交金额\nAmt","利息金额\nInt","发生金额\nFund","资金余额\nBal",'
            '"手续费\nFee","印花税\nTax","过户费等\nXfer"\n'
            "20261105,股息派发,3090,A304,601319,中国人保,1300,0,143,0,143,807286,0,0,0\n"
        ).encode("utf-8-sig")
        old_txs, old_cfs, old_warns, _ = parse_pingan_csv(bilingual_csv)
        self.assertEqual(old_warns, [])
        res2 = _write_to_db("acc_pa", old_txs, old_cfs)
        self.assertEqual(res2["transactions"]["inserted"], 0)
        self.assertEqual(res2["transactions"]["skipped"], 1)

    def test_pc_csv_and_legacy_statement_xlsx(self):
        # 1) Comma-separated 22-col CSV
        pc_csv = (
            "发生日期,业务名称,证券代码,证券名称,成交均价,成交数量,成交金额,股份余额,手续费,印花税,过户费,其他费,发生金额,资金余额\n"
            "2026/11/23,证券买入清算,000050,深天马Ａ,5.21,1000,5210,3400,5,0,0.05,0,-5215.05,790441.49\n"
        ).encode("utf-8-sig")
        txs, cfs, warns, _ = parse_pingan_csv(pc_csv)
        self.assertEqual(warns, [])
        self.assertEqual(len(txs), 1)
        self.assertEqual(txs[0]["ts_code"], "000050.SZ")
        self.assertEqual(txs[0]["fee"], 5.05)

        # 2) Legacy 18-col xlsx still works
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append([
            "记账日期", "业务摘要", "资产账户", "股东帐号", "证券代码", "证券名称",
            "成交股数", "成交价格", "成交金额", "利息金额", "发生金额", "资金余额",
            "手续费", "印花税", "过户费等",
        ])
        ws.append(["20261123", "证券买入清算", "3090", "A304", "600057", "厦门象屿", 1000, 5.89, -5890, 0, -5895.06, 800000, 5, 0, 0.06])
        buf = io.BytesIO()
        wb.save(buf)
        l_txs, l_cfs, l_warns, _ = parse_pingan(buf.getvalue())
        self.assertEqual(l_warns, [])
        self.assertEqual(len(l_txs), 1)
        self.assertEqual(l_txs[0]["ts_code"], "600057.SH")
        self.assertEqual(l_txs[0]["fee"], 5.06)

    def test_import_flow_routing_and_error_codes(self):
        # Unsupported .xls for minsheng -> HTTP 400
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(import_flow(
                account_id="acc_pa",
                broker_type="minsheng",
                file=UploadFile(filename="flow.xls", file=io.BytesIO(b"dummy")),
            ))
        self.assertEqual(ctx.exception.status_code, 400)

        # Invalid .xls content for hualin -> HTTP 422
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(import_flow(
                account_id="acc_pa",
                broker_type="hualin",
                file=UploadFile(filename="flow.xls", file=io.BytesIO(b"dummy")),
            ))
        self.assertEqual(ctx.exception.status_code, 422)

        # Bad .xlsx content for pingan -> HTTP 422 (not 500 BadZipFile)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(import_flow(
                account_id="acc_pa",
                broker_type="pingan",
                file=UploadFile(filename="broken.xlsx", file=io.BytesIO(b"not a zip")),
            ))
        self.assertEqual(ctx.exception.status_code, 422)

    def test_real_1204_samples_and_temp_db_dry_run(self):
        samples_dir = os.environ.get("MIS_REAL_SAMPLES_DIR", "")
        xls_path = os.path.join(samples_dir, "1.xls") if samples_dir else ""
        xlsx_path = os.path.join(samples_dir, "1.xlsx") if samples_dir else ""
        if not (xls_path and os.path.exists(xls_path) and os.path.exists(xlsx_path)):
            self.skipTest("MIS_REAL_SAMPLES_DIR samples not mounted")

        with open(xls_path, "rb") as f:
            xls_bytes = f.read()
        with open(xlsx_path, "rb") as f:
            xlsx_bytes = f.read()

        tx_xls, cf_xls, warn_xls, skip_xls = parse_pingan_xls(xls_bytes)
        tx_xlsx, cf_xlsx, warn_xlsx, skip_xlsx = parse_pingan(xlsx_bytes)

        self.assertEqual(warn_xls, [])
        self.assertEqual(warn_xlsx, [])
        self.assertEqual(cf_xls, [])
        self.assertEqual(cf_xlsx, [])
        self.assertEqual(skip_xls, [])
        self.assertEqual(skip_xlsx, [])
        self.assertEqual(len(tx_xls), 32)
        self.assertEqual(tx_xls, tx_xlsx)

        buy_count = sum(1 for t in tx_xls if t["trans_type"] == "BUY")
        div_count = sum(1 for t in tx_xls if t["trans_type"] == "DIVIDEND")
        split_count = sum(1 for t in tx_xls if t["trans_type"] == "SPLIT")
        self.assertEqual(buy_count, 24)
        self.assertEqual(div_count, 8)
        self.assertEqual(split_count, 0)

        # Seed clean test account acc_pa with initial BUY holdings for the 8 dividend stocks
        initial_holdings = {
            "601319.SH": 1300,
            "600551.SH": 940,
            "002091.SZ": 1800,
            "600894.SH": 1000,
            "000690.SZ": 1200,
            "000685.SZ": 3000,
            "600057.SH": 1000,
            "603187.SH": 2400,
        }
        seed_txs = [
            {
                "ts_code": code,
                "name": code,
                "trans_type": "BUY",
                "price": 5.0,
                "amount": qty,
                "total_amt": round(5.0 * qty, 2),
                "fee": 5.0,
                "stamp_tax": 0.0,
                "date": "2026-01-05",
                "remarks": "seed",
            }
            for code, qty in initial_holdings.items()
        ]
        seed_res = _write_to_db("acc_pa", seed_txs, [])
        self.assertEqual(seed_res["transactions"]["inserted"], len(initial_holdings))

        res1 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="1.xls", file=io.BytesIO(xls_bytes)),
        ))
        self.assertEqual(res1["result"]["transactions"]["inserted"], 32)
        self.assertEqual(res1["result"]["transactions"]["skipped"], 0)
        self.assertEqual(res1["warnings"], [])

        div_codes = tuple(initial_holdings.keys())
        with db_mod.get_db() as conn:
            after_qty = {
                r["ts_code"]: int(r["quantity"])
                for r in conn.execute(
                    f"SELECT ts_code, quantity FROM holdings WHERE account_id = 'acc_pa' AND ts_code IN {div_codes}"
                ).fetchall()
            }
        # Only 600057.SH had a real BUY (+1000) in 1.xls; none of the 8 dividend stocks gained phantom split shares
        for code, before_q in initial_holdings.items():
            expected_delta = 1000 if code == "600057.SH" else 0
            self.assertEqual(after_qty[code] - before_q, expected_delta, msg=f"qty mismatch for {code}")

        # Re-importing 1.xlsx must be 100% idempotent
        res2 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="1.xlsx", file=io.BytesIO(xlsx_bytes)),
        ))
        self.assertEqual(res2["result"]["transactions"]["inserted"], 0)
        self.assertEqual(res2["result"]["transactions"]["skipped"], 32)

    def test_real_2026_05_both_paths_identical_and_red_share(self):
        samples_dir = os.environ.get("MIS_REAL_SAMPLES_DIR", "")
        p_full = os.path.join(samples_dir, "2026-05.xls") if samples_dir else ""
        p_partial = os.path.join(samples_dir, "2026-05A.xls") if samples_dir else ""
        if not (p_full and os.path.exists(p_full) and os.path.exists(p_partial)):
            self.skipTest("MIS_REAL_SAMPLES_DIR 2026-05*.xls samples not mounted")

        with open(p_full, "rb") as f:
            b_full = f.read()
        with open(p_partial, "rb") as f:
            b_partial = f.read()

        tx1, cf1, w1, sk1 = parse_pingan_xls(b_full)
        tx2, cf2, w2, sk2 = parse_pingan_xls(b_partial)
        self.assertEqual(w1, [])
        self.assertEqual(w2, [])
        self.assertEqual(cf1, [])
        self.assertEqual(cf2, [])
        self.assertEqual(sk1, [])
        self.assertEqual(sk2, [])
        self.assertEqual(len(tx1), 21)
        self.assertEqual(tx1, tx2)

        buys = [t for t in tx1 if t["trans_type"] == "BUY"]
        divs = [t for t in tx1 if t["trans_type"] == "DIVIDEND"]
        splits = [t for t in tx1 if t["trans_type"] == "SPLIT"]
        self.assertEqual(len(buys), 3)
        self.assertEqual(len(divs), 17)
        self.assertEqual(len(splits), 1)

        buy_fees = {t["ts_code"]: t["fee"] for t in buys}
        self.assertEqual(buy_fees, {"601800.SH": 5.07, "600668.SH": 5.04, "002440.SZ": 5.05})

        self.assertEqual(splits[0]["ts_code"], "600694.SH")
        self.assertEqual(splits[0]["date"], "2026-05-28")
        self.assertEqual(splits[0]["amount"], 116)
        self.assertEqual(splits[0]["remarks"], "红股")

        ds_divs = [d for d in divs if d["ts_code"] == "600694.SH" and d["date"] == "2026-05-28"]
        self.assertEqual(len(ds_divs), 1)
        self.assertEqual(ds_divs[0]["amount"], 1160)
        self.assertEqual(ds_divs[0]["share_basis"], 1160)
        self.assertEqual(ds_divs[0]["total_amt"], 1160.0)

    def test_pc_invalid_code_warns_instead_of_silent_skip(self):
        tsv = (
            "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
            "2026-05-11\t证券买入清算\tABC\t无效标的\t6.90\t1000\t6900\t1000\t5\t0\t0.07\t0\t-6905.07\t800000\r\n"
        ).encode("gb18030")
        tx, cf, warns, _ = parse_pingan_xls(tsv)
        self.assertEqual(tx, [])
        self.assertEqual(cf, [])
        self.assertEqual(len(warns), 1)
        self.assertIn("证券代码无法识别", warns[0])

    def test_fund_subscription_fee_not_double_counted(self):
        from web.backend.utils import tx_cash_cents
        tsv = (
            "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
            "2026-01-26\t基金申购清算\t=\"161226\"\t国投白银LOF\t2.7173\t36\t98.81\t36\t0.99\t0.00\t0.00\t0.000\t-98.81\t848.43\r\n"
            "2026-04-08\t新股申购\t732280\t新股申购\t10.00\t500\t0.00\t0\t0.00\t0.00\t0.00\t0.000\t0.00\t1000.00\r\n"
            "2026-04-10\t申购还款\t732280\t新股还款\t0.00\t0\t0.00\t0\t0.00\t0.00\t0.00\t0.000\t0.00\t1000.00\r\n"
        ).encode("gb18030")
        tx, cf, warns, _ = parse_pingan_xls(tsv)
        self.assertEqual(warns, [])
        self.assertEqual(cf, [])
        self.assertEqual(len(tx), 1)
        self.assertEqual(tx[0]["trans_type"], "BUY")
        self.assertEqual(tx[0]["ts_code"], "161226.SH")
        self.assertEqual(tx[0]["total_amt"], 97.82)
        self.assertEqual(tx[0]["fee"], 0.99)
        self.assertEqual(tx[0]["remarks"], "基金申购清算")
        self.assertEqual(tx_cash_cents("BUY", tx[0]["total_amt"], tx[0]["fee"], tx[0]["stamp_tax"]), -9881)

    def test_real_2026_full_year_zero_warnings(self):
        samples_dir = os.environ.get("MIS_REAL_SAMPLES_DIR", "")
        monthly_files = [os.path.join(samples_dir, f"2026{m:02d} 对账单查询.xls") for m in range(1, 13)] if samples_dir else []
        if not monthly_files or not all(os.path.exists(p) for p in monthly_files):
            self.skipTest("full 2026 monthly files not mounted")
        for p in monthly_files:
            with open(p, "rb") as f:
                tx, cf, warns, skipped = parse_pingan_xls(f.read())
            self.assertEqual(warns, [], msg=f"unexpected warnings in {p}: {warns}")
            self.assertEqual(skipped, [], msg=f"unexpected skipped in {p}: {skipped}")
            self.assertGreater(len(tx), 0, msg=f"no transactions in {p}")

    def test_ipo_debits_bond_arrival_non_stock_dividend_and_merger_vs_neeq(self):
        from web.backend.services.quote_fetchers.tencent_fetcher import TencentFetcher

        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"

        # 1) 同月有代码 & 无代码市值认购资金扣收 + 新股登记；同月配股缴款+配股到帐；跨月转债面值兜底；现金宝红利发放
        tsv1 = (
            header
            + "2021-03-23\t红利发放\tA40006\t现金宝\t0\t0\t0\t0\t0\t0\t0\t0\t211.45\t211.45\r\n"
            + "2022-09-26\t市值认购资金扣收\t\t\t0\t0\t0\t0\t0\t0\t0\t0\t-34995.00\t0\r\n"
            + "2022-09-30\t新股登记\t688409\t富创精密\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
            + "2025-07-09\t市值认购资金扣收\t730930\t\t0\t500\t0\t0\t0\t0\t0\t0\t-1590.00\t0\r\n"
            + "2025-07-15\t新股登记\t600930\t华电新能\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
            + "2025-10-10\t配股权证到帐\t704483\t福能配债\t0\t10\t0\t10\t0\t0\t0\t0\t0\t0\r\n"
            + "2025-10-13\t配股缴款\t704483\t福能配债\t0\t10\t1000\t10\t0\t0\t0\t0\t-1000.00\t0\r\n"
            + "2025-10-29\t配股到帐\t110099\t福能转债\t0\t10\t0\t10\t0\t0\t0\t0\t0\t0\r\n"
            + "2023-04-04\t股份上市\t127084\t柳工转2\t0\t15\t0\t15\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        res1 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="hist1.xls", file=io.BytesIO(tsv1)),
        ))
        self.assertEqual(
            res1["warnings"],
            ["ℹ️ 已移除可转债重复到账记录：福能转债（110099.SH） 2025-10-29 配股到帐 qty=10"],
        )
        self.assertEqual(res1["result"]["transactions"]["inserted"], 5)
        with db_mod.get_db() as conn:
            cash_bal = float(conn.execute("SELECT cash_balance FROM accounts WHERE id = 'acc_pa'").fetchone()[0])
            h_map = {
                r["ts_code"]: (int(r["quantity"]), round(float(r["total_cost"]), 2))
                for r in conn.execute("SELECT ts_code, quantity, total_cost FROM holdings WHERE account_id = 'acc_pa'").fetchall()
            }
            arch_a4 = conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE account_id = 'acc_pa' AND ts_code = 'A40006'").fetchone()[0]
        self.assertAlmostEqual(cash_bal, 1000000.0 + 211.45 - 34995.0 - 1590.0 - 1000.0 - 1500.0, places=2)
        self.assertEqual(h_map["688409.SH"], (500, 34995.0))
        self.assertEqual(h_map["600930.SH"], (500, 1590.0))
        self.assertEqual(h_map["110099.SH"], (10, 1000.0))
        self.assertEqual(h_map["127084.SZ"], (15, 1500.0))
        self.assertNotIn("A40006", h_map)
        self.assertEqual(arch_a4, 0)

        # 2) 吸收合并（600837.SH -> 601211.SH 承接成本）vs 退市转老三板（002087.SZ 摘牌/注销 归档亏损 + 400218.NQ 0成本）
        tsv2 = (
            header
            + "2024-01-18\t证券买入清算\t600837\t海通证券\t8.64\t1200\t10368.00\t1200\t5.00\t0\t0.10\t0\t-10373.10\t0\r\n"
            + "2025-03-03\t摘牌\t600837\t海通证券\t0\t1200\t0\t0\t0\t0\t0\t0\t0\t0\r\n"
            + "2025-03-14\t新股登记\t601211\t国泰君安\t0\t744\t0\t744\t0\t0\t0\t0\t0\t0\r\n"
            + "2022-09-26\t证券买入清算\t002087\t新野纺织\t3.00\t1200\t3600.00\t1200\t5.00\t0\t0\t0\t-3605.00\t0\r\n"
            + "2024-06-28\t摘牌/注销\t002087\t新纺退\t0\t1200\t0\t0\t0\t0\t0\t0\t0\t0\r\n"
            + "2024-07-29\t新股登记\t400218\t新纺3\t0\t1200\t0\t1200\t0\t0\t0\t0\t0\t0\r\n"
            + "2024-08-01\t转托管转入\t400218\t新纺3\t0\t1200\t0\t2400\t0\t0\t0\t0\t0\t0\r\n"
            + "2024-08-01\t转托管转出\t400218\t新纺3\t0\t1200\t0\t1200\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        res2 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="hist2.xls", file=io.BytesIO(tsv2)),
        ))
        self.assertEqual(res2["warnings"], [])
        self.assertEqual(res2["result"]["skipped_sells"], [])
        with db_mod.get_db() as conn:
            h2 = {
                r["ts_code"]: (int(r["quantity"]), round(float(r["total_cost"]), 2))
                for r in conn.execute("SELECT ts_code, quantity, total_cost FROM holdings WHERE account_id = 'acc_pa'").fetchall()
            }
            arch_002087 = conn.execute(
                "SELECT total_profit FROM archived_holdings WHERE account_id = 'acc_pa' AND ts_code = '002087.SZ'"
            ).fetchone()
        self.assertNotIn("600837.SH", h2)
        self.assertNotIn("002087.SZ", h2)
        self.assertEqual(h2["601211.SH"], (744, 10373.10))
        self.assertEqual(h2["400218.NQ"], (1200, 0.0))
        self.assertIsNotNone(arch_002087)
        self.assertAlmostEqual(float(arch_002087["total_profit"]), -3605.0, places=2)

        # 3) TencentFetcher 老三板 .NQ 行情转换与解析 & 111/118 正式转债识别
        from web.backend.utils import is_formal_bond_code
        self.assertTrue(is_formal_bond_code("111021.SH"))
        self.assertTrue(is_formal_bond_code("118030.SH"))
        self.assertEqual(TencentFetcher._to_sina("400218.NQ"), "nq400218")
        sample_q = 'v_nq400218="61~R新纺1~400218~0.19~0.19~0.00~0~0~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~0.00~0~~20261204120528~0.00~0.00~0.00~0.00~0.19/0/0~0~0.00~0.00~~S~0.00~0.00~0.00~1.09~1.55~0.00~0.20~0.18~0.00~0~0.00";'
        parsed_q = TencentFetcher._parse(sample_q)
        self.assertIn("400218.NQ", parsed_q)
        self.assertAlmostEqual(parsed_q["400218.NQ"]["price"], 0.19, places=2)

    def test_p0_3_cross_month_ipo_reconciliation_and_no_double_shares(self):
        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"

        # Case A: Arrival imported first (zero-cost) -> warning emitted; then full file with debit+arrival -> in-place reconcile, still 500 shares!
        tsv_arr = (
            header
            + "2025-07-15\t新股登记\t600930\t华电新能\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        r1 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="arr_only.xls", file=io.BytesIO(tsv_arr)),
        ))
        self.assertTrue(any("600930.SH" in w for w in r1["result"]["attribution_warnings"]))

        tsv_full = (
            header
            + "2025-07-09\t市值认购资金扣收\t730930\t\t0\t500\t0\t0\t0\t0\t0\t0\t-1590.00\t0\r\n"
            + "2025-07-15\t新股登记\t600930\t华电新能\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        r2 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="full_ipo.xls", file=io.BytesIO(tsv_full)),
        ))
        self.assertEqual(r2["result"]["transactions"]["inserted"], 0)
        self.assertEqual(r2["result"]["reconciled"], 1)
        self.assertFalse(any("600930.SH" in w for w in r2["result"]["attribution_warnings"]))

        # Case B: Cross-month debit-only file imported FIRST -> persisted in ipo_debits; then arrival-only next month -> matched!
        tsv_deb_only = (
            header
            + "2025-08-29\t市值认购资金扣收\t730888\t\t0\t500\t0\t0\t0\t0\t0\t0\t-2500.00\t0\r\n"
        ).encode("gb18030")
        asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="deb_only.xls", file=io.BytesIO(tsv_deb_only)),
        ))
        tsv_arr_next = (
            header
            + "2025-09-02\t新股登记\t600888\t测试新股\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        r4 = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="arr_next.xls", file=io.BytesIO(tsv_arr_next)),
        ))
        self.assertFalse(any("600888.SH" in w for w in r4["result"]["attribution_warnings"]))

        with db_mod.get_db() as conn:
            h_map = {
                r["ts_code"]: (int(r["quantity"]), round(float(r["total_cost"]), 2))
                for r in conn.execute("SELECT ts_code, quantity, total_cost FROM holdings WHERE account_id = 'acc_pa'").fetchall()
            }
            cash_bal = float(conn.execute("SELECT cash_balance FROM accounts WHERE id = 'acc_pa'").fetchone()[0])
            open_deb = conn.execute("SELECT COUNT(*) FROM ipo_debits WHERE account_id = 'acc_pa' AND status = 'OPEN'").fetchone()[0]
        self.assertEqual(h_map["600930.SH"], (500, 1590.0))
        self.assertEqual(h_map["600888.SH"], (500, 2500.0))
        self.assertAlmostEqual(cash_bal, 1000000.0 - 1590.0 - 2500.0, places=2)
        self.assertEqual(open_deb, 0)

    def test_p0_4_bond_arrival_never_steals_stock_ipo_debit(self):
        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
        # Bond 110099.SH (10张) arrives BEFORE stock 600930.SH (500股), while stock debit 730930 is 1000.00
        tsv = (
            header
            + "2025-07-09\t市值认购资金扣收\t730930\t\t0\t500\t0\t0\t0\t0\t0\t0\t-1000.00\t0\r\n"
            + "2025-07-10\t股份上市\t110099\t福能转债\t0\t10\t0\t10\t0\t0\t0\t0\t0\t0\r\n"
            + "2025-07-15\t新股登记\t600930\t华电新能\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="bond_vs_stock.xls", file=io.BytesIO(tsv)),
        ))
        with db_mod.get_db() as conn:
            h_map = {
                r["ts_code"]: (int(r["quantity"]), round(float(r["total_cost"]), 2))
                for r in conn.execute("SELECT ts_code, quantity, total_cost FROM holdings WHERE account_id = 'acc_pa'").fetchall()
            }
        self.assertEqual(h_map["600930.SH"], (500, 1000.0))
        self.assertEqual(h_map["110099.SH"], (10, 1000.0))

    def test_p0_5_delisting_and_unrelated_ipo_never_transfer_cost(self):
        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
        tsv = (
            header
            + "2025-01-10\t证券买入清算\t600999\t测试退市\t5.00\t1000\t5000.00\t1000\t5.00\t0\t0\t0\t-5005.00\t0\r\n"
            + "2025-03-01\t摘牌\t600999\t测试退市\t0\t1000\t0\t0\t0\t0\t0\t0\t0\t0\r\n"
            + "2025-03-10\t新股登记\t600888\t无关新股\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        res = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="delist_vs_ipo.xls", file=io.BytesIO(tsv)),
        ))
        self.assertTrue(any("600999.SH" in s for s in res["result"]["skipped_sells"]))
        self.assertTrue(any("600888.SH" in w for w in res["result"]["attribution_warnings"]))
        with db_mod.get_db() as conn:
            h = conn.execute(
                "SELECT quantity, total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600888.SH'"
            ).fetchone()
            tx_peer = conn.execute(
                "SELECT merge_peer_id FROM transactions WHERE account_id='acc_pa' AND ts_code='600888.SH'"
            ).fetchone()[0]
        self.assertEqual((int(h["quantity"]), round(float(h["total_cost"]), 2)), (500, 0.0))
        self.assertIsNone(tx_peer)

    def test_p1_8_neeq_nq_manual_create_update_delete(self):
        from web.backend.api.transactions import (
            TransactionCreate,
            create_transaction,
            update_transaction,
            delete_transaction,
        )

        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
        tsv = (
            header
            + "2024-07-29\t新股登记\t400218\t新纺3\t0\t1200\t0\t1200\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="nq_only.xls", file=io.BytesIO(tsv)),
        ))
        with db_mod.get_db() as conn:
            tx_id = conn.execute(
                "SELECT id FROM transactions WHERE account_id='acc_pa' AND ts_code='400218.NQ'"
            ).fetchone()[0]
        # Edit imported .NQ zero-price BUY remarks (must not fail 400 invalid ts_code)
        upd = update_transaction(tx_id, TransactionCreate(
            account_id="acc_pa",
            ts_code="400218.NQ",
            name="新纺3",
            trans_type="BUY",
            price=0.0,
            amount=1200,
            fee=0.0,
            stamp_tax=0.0,
            date="2024-07-29",
            remarks="老三板确权",
        ))
        self.assertEqual(upd["status"], "success")

        # Manual create & delete .NQ transaction
        created = create_transaction("acc_pa", TransactionCreate(
            account_id="acc_pa",
            ts_code="400218.NQ",
            name="新纺3",
            trans_type="BUY",
            price=0.20,
            amount=100,
            fee=0.0,
            stamp_tax=0.0,
            date="2024-08-05",
            remarks="手工补录",
        ))
        self.assertEqual(created["status"], "success")
        del_res = delete_transaction(created["id"])
        self.assertEqual(del_res["status"], "success")

    def test_p2_9_non_security_cash_dividend_delete_no_archive_row(self):
        from web.backend.api.transactions import delete_transaction

        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
        tsv = (
            header
            + "2021-03-23\t红利发放\tA40006\t现金宝\t0\t0\t0\t0\t0\t0\t0\t0\t10.00\t10.00\r\n"
            + "2021-03-24\t红利发放\tA40006\t现金宝\t0\t0\t0\t0\t0\t0\t0\t0\t10.00\t20.00\r\n"
        ).encode("gb18030")
        asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="cash_div.xls", file=io.BytesIO(tsv)),
        ))
        with db_mod.get_db() as conn:
            tx_id = conn.execute(
                "SELECT id FROM transactions WHERE account_id='acc_pa' AND ts_code='A40006' ORDER BY date DESC LIMIT 1"
            ).fetchone()[0]
        delete_transaction(tx_id)
        with db_mod.get_db() as conn:
            cash_bal = float(conn.execute("SELECT cash_balance FROM accounts WHERE id = 'acc_pa'").fetchone()[0])
            arch_cnt = conn.execute(
                "SELECT COUNT(*) FROM archived_holdings WHERE account_id='acc_pa' AND ts_code='A40006'"
            ).fetchone()[0]
        self.assertAlmostEqual(cash_bal, 1000010.0, places=2)
        self.assertEqual(arch_cnt, 0)

    def test_r2_p0_3_to_7_ipo_and_persisted_merger_counterexamples(self):
        from web.backend.api.import_flow import (
            _debit_edge_kind,
            _is_stock_candidate_debit,
            _match_ipo_debits,
            _rebuild_holdings,
        )
        from datetime import date as _d

        # R2-P0 #3: 1000-yuan stock debit with explicit code 730930 must persist and match cross-file
        self.assertTrue(_is_stock_candidate_debit({"code": "730930", "name": "", "qty": 500, "amt": 1000.0}))

        # R2-P0 #6: Full market subscription mapping + strict name conflict check
        self.assertIsNone(_debit_edge_kind(
            {"ts_code": "600930.SH", "name": "华电新能", "amount": 500},
            {"code": "730930", "name": "另一家发行人", "qty": 500, "amt": 1590.0},
            _d(2025, 7, 15), _d(2025, 7, 9),
        ))
        self.assertIsNone(_debit_edge_kind(
            {"ts_code": "300930.SZ", "name": "深市新股", "amount": 500},
            {"code": "730930", "name": "", "qty": 500, "amt": 1590.0},
            _d(2025, 7, 15), _d(2025, 7, 9),
        ))

        # R2-P0 #5: Connected-component ambiguity A->d1, B->{d1,d2}, C->d2 must return []
        txs_amb = [
            {"ts_code": "600101.SH", "name": "甲新股", "amount": 500, "date": "2025-07-10"},
            {"ts_code": "600102.SH", "name": "乙新股", "amount": 500, "date": "2025-07-25"},
            {"ts_code": "600103.SH", "name": "丙新股", "amount": 500, "date": "2025-08-10"},
        ]
        debs_amb = [
            {"code": "", "name": "", "qty": 0, "amt": 5000.0, "date": "2025-07-05"},  # matches A(gap=5), B(gap=20)
            {"code": "", "name": "", "qty": 0, "amt": 6000.0, "date": "2025-07-20"},  # matches B(gap=5), C(gap=21)
        ]
        self.assertEqual(_match_ipo_debits(txs_amb, debs_amb), [])

        # R2-P0 #4: Full file consumes 1590 debit -> recorded as MATCHED in ipo_debits; re-importing debit does NOT double-fill another zero-cost arrival
        header = "发生日期\t业务名称\t证券代码\t证券名称\t成交均价\t成交数量\t成交金额\t股份余额\t手续费\t印花税\t过户费\t其他费\t发生金额\t资金余额\r\n"
        tsv_full = (
            header
            + "2025-07-09\t市值认购资金扣收\t730930\t\t0\t500\t0\t0\t0\t0\t0\t0\t-1590.00\t0\r\n"
            + "2025-07-15\t新股登记\t600930\t华电新能\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="full1590.xls", file=io.BytesIO(tsv_full)),
        ))
        # Import SAME 1590 debit + SAME stock 600930.SH on a DIFFERENT arrival date (2025-07-16) -> must NOT double-consume!
        tsv_re = (
            header
            + "2025-07-09\t市值认购资金扣收\t730930\t\t0\t500\t0\t0\t0\t0\t0\t0\t-1590.00\t0\r\n"
            + "2025-07-16\t新股登记\t600930\t华电新能\t0\t500\t0\t500\t0\t0\t0\t0\t0\t0\r\n"
        ).encode("gb18030")
        r_re = asyncio.run(import_flow(
            account_id="acc_pa",
            broker_type="pingan",
            file=UploadFile(filename="re_deb_same_code.xls", file=io.BytesIO(tsv_re)),
        ))
        self.assertTrue(any("600930.SH" in w and "2025-07-16" in w for w in r_re["result"]["attribution_warnings"]))
        with db_mod.get_db() as conn:
            deb_rows = [dict(r) for r in conn.execute("SELECT status, amount, matched_tx_id FROM ipo_debits WHERE account_id='acc_pa'").fetchall()]
            tx_16 = conn.execute("SELECT total_amt FROM transactions WHERE account_id='acc_pa' AND ts_code='600930.SH' AND date='2025-07-16'").fetchone()
            h_600930 = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600930.SH'").fetchone()
        self.assertEqual(len(deb_rows), 1)
        self.assertEqual(deb_rows[0]["status"], "MATCHED")
        self.assertAlmostEqual(float(tx_16["total_amt"]), 0.0, places=2)
        self.assertEqual((int(h_600930["quantity"]), round(float(h_600930["total_cost"]), 2)), (1000, 1590.0))

        # R2-P0 #7: Legacy invalid persisted merge_peer_id (including 摘牌/注销/退出结算系统 -> 新股入账) must be blocked & cleared on rebuild
        with db_mod.get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600999.SH', '退市甲', 'BUY', 10.0, 500, 5000.0, 0.0, 0.0, '2025-01-05', '买入')"
            )
            c = conn.cursor()
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600999.SH', '退市甲', 'MERGE_OUT', 0.0, 500, 0.0, 0.0, 0.0, '2025-02-01', '摘牌/注销/退出结算系统')"
            )
            out_id = c.lastrowid
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600888.SH', '无关新股', 'BUY', 0.0, 500, 0.0, 0.0, 0.0, '2025-02-10', '新股入账')"
            )
            in_id = c.lastrowid
            c.execute("UPDATE transactions SET merge_peer_id = ?, inherited_cost = -5000.0 WHERE id = ?", (in_id, out_id))
            c.execute("UPDATE transactions SET merge_peer_id = ?, inherited_cost = 5000.0 WHERE id = ?", (out_id, in_id))
            sk, _ = _rebuild_holdings("acc_pa", conn, pre_tx_baselines={}, cash_baseline=1000000.0)
            conn.commit()
            h_888 = conn.execute("SELECT total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600888.SH'").fetchone()
            peers = conn.execute("SELECT merge_peer_id, inherited_cost FROM transactions WHERE id IN (?, ?)", (out_id, in_id)).fetchall()
        self.assertTrue(any("600999.SH" in s and "600888.SH" in s for s in sk))
        self.assertAlmostEqual(float(h_888["total_cost"]), 0.0, places=2)
        for p in peers:
            self.assertIsNone(p["merge_peer_id"])
            self.assertAlmostEqual(float(p["inherited_cost"] or 0.0), 0.0, places=2)

        # R4-P0 #1: Direct _write_to_db mixed [orig, new] and [new, orig] carrying same already-MATCHED _ipo_debit
        from web.backend.api.import_flow import _write_to_db
        shared_deb = {"date": "2025-07-09", "code": "730930", "name": "", "qty": 500, "amt": 1590.0}
        for order_tag, dt_new, rev in [("orig_first", "2025-07-17", False), ("new_first", "2025-07-18", True)]:
            orig_tx = {
                "ts_code": "600930.SH", "name": "华电新能", "trans_type": "BUY",
                "price": 3.18, "amount": 500, "total_amt": 1590.0, "fee": 0.0, "stamp_tax": 0.0,
                "date": "2025-07-15", "remarks": "新股登记", "_ipo_debit": dict(shared_deb),
            }
            new_tx = {
                "ts_code": "600930.SH", "name": "华电新能", "trans_type": "BUY",
                "price": 3.18, "amount": 500, "total_amt": 1590.0, "fee": 0.0, "stamp_tax": 0.0,
                "date": dt_new, "remarks": "新股登记", "_ipo_debit": dict(shared_deb),
            }
            batch = [new_tx, orig_tx] if rev else [orig_tx, new_tx]
            wres = _write_to_db("acc_pa", batch, [])
            self.assertTrue(any("600930.SH" in w and dt_new in w for w in wres["attribution_warnings"]), msg=order_tag)
            self.assertNotIn("_ipo_debit", new_tx)
            with db_mod.get_db() as conn:
                t_new = conn.execute(
                    "SELECT total_amt FROM transactions WHERE account_id='acc_pa' AND ts_code='600930.SH' AND date=?",
                    (dt_new,),
                ).fetchone()
                deb_cnt = conn.execute("SELECT COUNT(*) FROM ipo_debits WHERE account_id='acc_pa'").fetchone()[0]
            self.assertAlmostEqual(float(t_new["total_amt"]), 0.0, places=2)
            self.assertEqual(deb_cnt, 1)

        # R4-P0 #2 / R5-P0: 4-node persisted reverse-pointer conflict (O1<->I1 valid, O2->I2 with I2->O1)
        # Must evict O1->I1 too, transfer 0 cost to both I1 & I2, and clear all 4 nodes across 1st and 2nd rebuilds
        with db_mod.get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600111.SH', '甲合并', 'BUY', 10.0, 500, 5000.0, 0.0, 0.0, '2025-01-05', '买入')"
            )
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600111.SH', '甲合并', 'MERGE_OUT', 0.0, 500, 0.0, 0.0, 0.0, '2025-02-01', '吸收合并')"
            )
            o1_id = c.lastrowid
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600222.SH', '乙到账', 'BUY', 0.0, 500, 0.0, 0.0, 0.0, '2025-02-10', '新股入账')"
            )
            i1_id = c.lastrowid
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600333.SH', '丙合并', 'BUY', 8.0, 500, 4000.0, 0.0, 0.0, '2025-01-06', '买入')"
            )
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600333.SH', '丙合并', 'MERGE_OUT', 0.0, 500, 0.0, 0.0, 0.0, '2025-02-02', '吸收合并')"
            )
            o2_id = c.lastrowid
            c.execute(
                "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
                "VALUES ('acc_pa', '600444.SH', '丁到账', 'BUY', 0.0, 500, 0.0, 0.0, 0.0, '2025-02-11', '新股入账')"
            )
            i2_id = c.lastrowid
            c.execute("UPDATE transactions SET merge_peer_id = ?, inherited_cost = -5000.0 WHERE id = ?", (i1_id, o1_id))
            c.execute("UPDATE transactions SET merge_peer_id = ?, inherited_cost = 5000.0 WHERE id = ?", (o1_id, i1_id))
            c.execute("UPDATE transactions SET merge_peer_id = ?, inherited_cost = -4000.0 WHERE id = ?", (i2_id, o2_id))
            c.execute("UPDATE transactions SET merge_peer_id = ?, inherited_cost = 4000.0 WHERE id = ?", (o1_id, i2_id))
            sk1, _ = _rebuild_holdings("acc_pa", conn, pre_tx_baselines={}, cash_baseline=1000000.0)
            h_222_1 = conn.execute("SELECT total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600222.SH'").fetchone()
            h_444_1 = conn.execute("SELECT total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600444.SH'").fetchone()
            self.assertAlmostEqual(float(h_222_1["total_cost"]), 0.0, places=2)
            self.assertAlmostEqual(float(h_444_1["total_cost"]), 0.0, places=2)
            # Second rebuild must ALSO not auto-re-pair any of the 4 nodes
            _rebuild_holdings("acc_pa", conn, pre_tx_baselines={}, cash_baseline=1000000.0)
            conn.commit()
            h_222_2 = conn.execute("SELECT total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600222.SH'").fetchone()
            h_444_2 = conn.execute("SELECT total_cost FROM holdings WHERE account_id='acc_pa' AND ts_code='600444.SH'").fetchone()
            rows_all = conn.execute(
                "SELECT merge_peer_id, inherited_cost, merger_unpaired FROM transactions WHERE id IN (?, ?, ?, ?)",
                (o1_id, i1_id, o2_id, i2_id),
            ).fetchall()
        self.assertTrue(any("600333.SH" in s and "600444.SH" in s for s in sk1))
        self.assertAlmostEqual(float(h_222_2["total_cost"]), 0.0, places=2)
        self.assertAlmostEqual(float(h_444_2["total_cost"]), 0.0, places=2)
        for r in rows_all:
            self.assertIsNone(r["merge_peer_id"])
            self.assertAlmostEqual(float(r["inherited_cost"] or 0.0), 0.0, places=2)
            self.assertEqual(int(r["merger_unpaired"] or 0), 1)


if __name__ == "__main__":
    unittest.main()
