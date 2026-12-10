# -*- coding: utf-8 -*-
"""Unit and regression tests for Hualin PC client (A-share & HK Connect TSV .xls) flow import."""
import asyncio
import io
import os
import tempfile
import unittest

from fastapi import HTTPException, UploadFile

from web.backend import database as db_mod
from web.backend.api.import_flow import (
    _bond_name_root,
    _debit_edge_kind,
    _normalize_bond_subscription_codes,
    _write_to_db,
    import_flow,
    parse_hualin_csv,
    parse_hualin_xls,
)
from web.backend.api.transactions import (
    TransactionCreate,
    _replay_stock_cycles,
    delete_transaction,
    get_stock_summary,
    update_transaction,
)
from web.backend.services.asset_history import quantity_delta


def _hl_a_tsv(rows) -> bytes:
    header = (
        '="成交日期"\t="业务名称"\t="证券代码"\t="证券名称"\t="成交价格"\t="成交数量"\t="剩余数量"\t'
        '="成交金额"\t="清算金额"\t="剩余金额"\t="佣金"\t="印花税"\t="过户费"\t="结算费"\t="附加费"\t="成交编号"\t="股东代码"\r\n'
    )
    body = "".join("\t".join(r) + "\r\n" for r in rows)
    return (header + body).encode("gb18030")


def _hl_hk_tsv(rows) -> bytes:
    header = (
        '="成交日期"\t="业务名称"\t="证券代码"\t="证券名称"\t="成交价格"\t="成交数量"\t="剩余数量"\t="结算汇率"\t'
        '="成交金额"\t="清算金额"\t="剩余金额"\t="手续费"\t="印花税"\t="交易征费"\t="交易费"\t="交易系统使用费"\t'
        '="股份交收费"\t="其他费"\t="财汇局征费"\t="成交编号"\t="股东代码"\r\n'
    )
    body = "".join("\t".join(r) + "\r\n" for r in rows)
    return (header + body).encode("gb18030")


class HualinPcImportTests(unittest.TestCase):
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
                "VALUES (1, '华林证券', 0.00015, 5.0, 0.0005, 0.00001)"
            )
            conn.execute(
                "INSERT INTO accounts (id, name, broker_id, cash_balance, created_at) "
                "VALUES ('acc_hl', 'A-01', 1, 0.0, '2025-01-01 00:00:00')"
            )
            conn.commit()

    def tearDown(self):
        db_mod.DB_PATH = self._orig_db_path
        db_mod.USER_DB_PATH = self._orig_user_db
        db_mod.REFERENCE_DB_PATH = self._orig_ref_db
        self._tmpdir.cleanup()

    def _cash(self) -> float:
        with db_mod.get_db() as conn:
            return round(float(conn.execute("SELECT cash_balance FROM accounts WHERE id='acc_hl'").fetchone()[0]), 2)

    def test_error_codes_and_invalid_inputs(self):
        # Legacy binary OLE .xls -> 422
        ole_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
        with self.assertRaises(HTTPException) as ctx1:
            asyncio.run(import_flow(
                account_id="acc_hl",
                broker_type="hualin",
                file=UploadFile(filename="legacy.xls", file=io.BytesIO(ole_bytes)),
            ))
        self.assertEqual(ctx1.exception.status_code, 422)

        # Mismatched header -> 422
        with self.assertRaises(HTTPException) as ctx2:
            asyncio.run(import_flow(
                account_id="acc_hl",
                broker_type="hualin",
                file=UploadFile(filename="bad.xls", file=io.BytesIO("colA\tcolB\r\n1\t2\r\n".encode("gb18030"))),
            ))
        self.assertEqual(ctx2.exception.status_code, 422)

        # Compatibility: parse_hualin_csv 4-tuple return intact on legacy comma CSV and TSV
        csv_raw = (
            "日    期,业务标志,证券代码,证券名称,价    格,发 生 数,发生金额,手 续 费,印 花 税,过 户 费,财汇局征费\n"
            "20260105,证券买入,000001,平安银行,10.00,100,-1005.00,5.00,0.00,0.00,0.00\n"
        ).encode("utf-8")
        self.assertEqual(len(parse_hualin_csv(csv_raw)), 4)

    def test_a_share_repo_ipo_rights_lof_fund_split_claim_and_merger(self):
        self.assertEqual(_bond_name_root("新代码"), "")

        # Batch 1 (out-of-order dates, 股份认领->同日卖出, 基金上折->下折, 同日LOF申购+股份转入, 跨月扣款, 吸收合并, 退市, 逆回购)
        xls1 = _hl_a_tsv([
            # Unsorted: SELL listed BEFORE 股份认领 on 2009-03-03!
            ('="20090303"', '="证券卖出"', '="002196"', '="方正电机"', '9.500', '2000', '0', '19000.000', '18946.800', '0', '34.20', '19.000', '0.000', '0.00', '0.00', '="S1"', '="G1"'),
            ('="20090303"', '="股份认领"', '="002196"', '="方正电机"', '0.000', '0', '2000', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            # Deposit + repo buy & return + open repo
            ('="20250102"', '="银行转证券"', '', '', '0.000', '0', '0', '0.000', '200000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', ''),
            ('="20250105"', '="通用回购逆回购"', '="131810"', '="Ｒ-001"', '2.000', '100', '0', '10000.000', '-10000.100', '0', '0.10', '0.000', '0.000', '0.00', '0.00', '="R100"', '="G1"'),
            ('="20250106"', '="通用回购逆回购购回"', '="131810"', '="Ｒ-001"', '2.000', '100', '0', '10000.550', '10000.550', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R100"', '="G1"'),
            # 基金下折 listed BEFORE 基金上折 on 2016-02-01!
            ('="20150601"', '="证券买入"', '="150182"', '="军工B"', '1.000', '2876', '2876', '2876.000', '-2881.000', '0', '5.00', '0.000', '0.000', '0.00', '0.00', '="B1"', '="G1"'),
            ('="20160201"', '="基金下折"', '="150182"', '="军工B"', '0.000', '3900', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ('="20160201"', '="基金上折"', '="150182"', '="军工B"', '0.000', '1024', '1024', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            # LOF 申购 + 同日零现金 股份转入 (must NOT double shares)
            ('="20260129"', '="上证LOF申购"', '="501220"', '="行业轮动"', '1.755', '564', '0', '989.590', '-999.490', '0', '9.90', '0.000', '0.000', '0.00', '0.00', '="L1"', '="G2"'),
            ('="20260129"', '="股份转入"', '="501220"', '="行业轮动"', '2.133', '564', '564', '1203.010', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            # 同月 华新申购 -> 华电新能 (ordered subseq match)
            ('="20250709"', '="配售缴款"', '="730930"', '="华新申购"', '3.180', '500', '0', '1590.000', '-1590.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="I1"', '="G2"'),
            ('="20250715"', '="新股入账"', '="600930"', '="华电新能"', '3.180', '500', '500', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            # 吸收合并 600837 -> 601211 vs 退市 600978 *ST宜生
            ('="20240118"', '="证券买入"', '="600837"', '="海通证券"', '8.640', '1200', '1200', '10368.000', '-10373.100', '0', '5.00', '0.000', '0.100', '0.00', '0.00', '="M1"', '="G2"'),
            ('="20250303"', '="股份转出"', '="600837"', '="海通证券"', '0.000', '1200', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            ('="20250314"', '="新股入账"', '="601211"', '="国泰君安"', '18.350', '744', '744', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            ('="20200601"', '="证券买入"', '="600978"', '="*ST宜生"', '1.000', '1000', '1000', '1000.000', '-1005.000', '0', '5.00', '0.000', '0.000', '0.00', '0.00', '="D1"', '="G2"'),
            ('="20210319"', '="股份转出"', '="600978"', '="*ST宜生"', '0.000', '1000', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            # 跨月配股缴款 (Month 1 only debit)
            ('="20181031"', '="配股缴款"', '="700219"', '="南山配股"', '1.700', '1650', '0', '2805.000', '-2805.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="P1"', '="G2"'),
            # 过期配债转出忽略
            ('="20200107"', '="股份转出"', '="082567"', '="唐人配债"', '0.000', '3', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])
        r1 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="hl_2025.xls", file=io.BytesIO(xls1)),
        ))
        self.assertEqual(r1["result"]["skipped_sells"], [])
        self.assertTrue(any("501220.SH" in w for w in r1["warnings"]))
        self.assertEqual(r1["result"]["repo"]["matched"], 1)
        self.assertAlmostEqual(r1["result"]["repo"]["net_profit"], 0.45, places=2)

        # Month 2: 配股入账 + 跨月转债 + 12/03 在途逆回购
        xls2 = _hl_a_tsv([
            ('="20181108"', '="配股入账"', '="600219"', '="南山铝业"', '1.700', '1650', '1650', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            ('="20210209"', '="新股入账"', '="113042"', '="新代码"', '100.000', '10', '10', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G2"'),
            ('="20261203"', '="通用回购逆回购"', '="131810"', '="Ｒ-001"', '1.135', '500', '0', '50000.000', '-50000.500', '0', '0.50', '0.000', '0.000', '0.00', '0.00', '="R_OPEN"', '="G2"'),
        ])
        r2 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="hl_2026.xls", file=io.BytesIO(xls2)),
        ))
        self.assertEqual(r2["result"]["skipped_sells"], [])
        self.assertEqual(r2["result"]["repo"]["opened"], 1)

        # Idempotent re-import
        r2_re = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="hl_2026.xls", file=io.BytesIO(xls2)),
        ))
        self.assertEqual(r2_re["result"]["transactions"]["inserted"], 0)
        self.assertEqual(r2_re["result"]["repo"]["opened"], 0)

        with db_mod.get_db() as conn:
            h_map = {
                r["ts_code"]: (int(r["quantity"]), round(float(r["total_cost"]), 2))
                for r in conn.execute("SELECT ts_code, quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND quantity > 0").fetchall()
            }
            arch_delist = conn.execute(
                "SELECT total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600978.SH'"
            ).fetchone()
            open_debs = conn.execute("SELECT COUNT(*) FROM ipo_debits WHERE account_id='acc_hl' AND status='OPEN'").fetchone()[0]

        self.assertNotIn("002196.SZ", h_map)
        self.assertNotIn("150182.SZ", h_map)
        self.assertNotIn("600837.SH", h_map)
        self.assertNotIn("600978.SH", h_map)
        self.assertEqual(h_map["501220.SH"], (564, 999.49))
        self.assertEqual(h_map["600930.SH"], (500, 1590.0))
        self.assertEqual(h_map["601211.SH"], (744, 10373.10))
        self.assertEqual(h_map["600219.SH"], (1650, 2805.0))
        self.assertEqual(h_map["113042.SH"], (10, 1000.0))
        self.assertAlmostEqual(float(arch_delist["total_profit"]), -1005.0, places=2)
        self.assertEqual(open_debs, 0)
        expected_cash = (
            200000.0 + 18946.80 + 0.45
            - 2881.0 - 999.49 - 1590.0 - 10373.10 - 1005.0 - 2805.0 - 1000.0
        )
        self.assertAlmostEqual(self._cash(), expected_cash, places=2)

    def test_hk_connect_tsv_currency_fees_dividend_and_portfolio_fee(self):
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()

        hk_xls = _hl_hk_tsv([
            ('="20260323"', '="港股通买入"', '="09988"', '="阿里巴巴"', '="105.2558"', '="100"', '="100"', '="0.87933"', '="10525.58"', '="-10541.87"', '="0"', '="4.40"', '="10.55"', '="0.28"', '="0.59"', '="0.00"', '="0.44"', '="0.00"', '="0.03"', '="HK1"', '="G1"'),
            ('="20260507"', '="港股通卖出"', '="09988"', '="阿里巴巴"', '="122.0652"', '="100"', '="0"', '="0.86941"', '="12206.52"', '="12187.58"', '="0"', '="4.35"', '="13.04"', '="0.33"', '="0.68"', '="0.00"', '="0.52"', '="0.00"', '="0.02"', '="HK2"', '="G1"'),
            ('="20260608"', '="港股通买入"', '="09988"', '="阿里巴巴"', '="102.2550"', '="100"', '="100"', '="0.86437"', '="10225.50"', '="-10241.49"', '="0"', '="4.32"', '="10.37"', '="0.27"', '="0.57"', '="0.00"', '="0.43"', '="0.00"', '="0.03"', '="HK3"', '="G1"'),
            ('="20260707"', '="港股通红利发放"', '="09988"', '="阿里巴巴"', '=".1050"', '="0"', '="0"', '="6.78750"', '="71.26"', '="71.26"', '="0"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '=""', '="G1"'),
            ('="20261201"', '="港股通组合费"', '=""', '=""', '=".0000"', '="0"', '="0"', '="0.00000"', '="0.02"', '="-0.02"', '="0"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '="0.00"', '=""', '="G1"'),
        ])
        r1 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="hk.xls", file=io.BytesIO(hk_xls)),
        ))
        self.assertEqual(r1["result"]["transactions"]["inserted"], 4)
        self.assertEqual(r1["result"]["capital_flows"]["inserted"], 1)
        self.assertEqual(r1["result"]["skipped_sells"], [])

        # Idempotent re-import
        r2 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="hk.xls", file=io.BytesIO(hk_xls)),
        ))
        self.assertEqual(r2["result"]["transactions"]["inserted"], 0)
        self.assertEqual(r2["result"]["capital_flows"]["inserted"], 0)

        with db_mod.get_db() as conn:
            tx_b = conn.execute(
                "SELECT price, price_currency, fx_rate, total_amt, fee, stamp_tax FROM transactions WHERE account_id='acc_hl' AND date='2026-03-23'"
            ).fetchone()
            h_hk = conn.execute(
                "SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='09988.HK'"
            ).fetchone()
        self.assertEqual(tx_b["price_currency"], "HKD")
        self.assertAlmostEqual(float(tx_b["fx_rate"]), 0.87933, places=5)
        self.assertAlmostEqual(float(tx_b["price"]), round(105.2558 / 0.87933, 4), places=3)
        self.assertAlmostEqual(float(tx_b["total_amt"]) + float(tx_b["fee"]) + float(tx_b["stamp_tax"]), 10541.87, places=2)
        self.assertAlmostEqual(self._cash(), 50000.0 - 10541.87 + 12187.58 - 10241.49 + 71.26 - 0.02, places=2)
        self.assertEqual(int(h_hk["quantity"]), 100)
        # 港股通组合费归类为独立 flow_type='FEE'，不计入 WITHDRAW 且幂等迁移正常生效
        with db_mod.get_db() as conn:
            cf_fee = conn.execute(
                "SELECT flow_type, amount, remarks FROM capital_flows WHERE account_id='acc_hl'"
            ).fetchone()
        self.assertEqual((cf_fee["flow_type"], round(float(cf_fee["amount"]), 2), cf_fee["remarks"]), ("FEE", 0.02, "港股通组合费"))
        from web.backend.api.accounts_db import list_capital_flows
        from web.backend.migrate import migrate_capital_flows_hk_portfolio_fee
        cf_resp = list_capital_flows("acc_hl")
        self.assertEqual(cf_resp["fee_summary"], {"total_fee": 0.02, "count": 1})
        with db_mod.get_db() as conn:
            conn.execute("UPDATE capital_flows SET flow_type = 'WITHDRAW' WHERE account_id='acc_hl' AND remarks='港股通组合费'")
            conn.commit()
        migrate_capital_flows_hk_portfolio_fee()
        with db_mod.get_db() as conn:
            migrated_type = conn.execute(
                "SELECT flow_type FROM capital_flows WHERE account_id='acc_hl' AND remarks='港股通组合费'"
            ).fetchone()[0]
        self.assertEqual(migrated_type, "FEE")
        # 手工新增与删除 FEE 流水：扣减/冲销现金、忽略 sync_reserve_cash、不改变 total_withdraw
        from web.backend.api.accounts_db import CapitalFlowCreate, add_capital_flow, delete_capital_flow
        cash_before_fee = self._cash()
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET reserve_cash = 500.0 WHERE id = 'acc_hl'")
            conn.commit()
        add_res = add_capital_flow("acc_hl", CapitalFlowCreate(
            flow_type="FEE", amount=1.25, date="2026-12-02", remarks="港股通组合费", sync_reserve_cash=True
        ))
        self.assertEqual(add_res["status"], "success")
        self.assertEqual(add_res["reserve_cash_delta"], 0.0)
        self.assertAlmostEqual(self._cash(), cash_before_fee - 1.25, places=2)
        with db_mod.get_db() as conn:
            res_cash = conn.execute("SELECT reserve_cash FROM accounts WHERE id='acc_hl'").fetchone()[0]
        self.assertAlmostEqual(float(res_cash), 500.0, places=2)
        delete_capital_flow(add_res["id"])
        self.assertAlmostEqual(self._cash(), cash_before_fee, places=2)
        # 截图导入旧关键词配置（含 DEPOSIT/WITHDRAW 但缺 FEE）必须自动补齐 FEE 且不覆盖用户显式 IGNORE 规则
        from web.backend.api.screenshot_import import _classify_op, _normalize_keywords_map
        old_kw = {"BUY": ["买入"], "DEPOSIT": ["银行转证券"], "WITHDRAW": ["证券转银行"], "IGNORE": []}
        norm_kw = _normalize_keywords_map(old_kw)
        self.assertEqual(_classify_op("港股通组合费", norm_kw), "FEE")
        custom_ignore_kw = {"BUY": ["买入"], "DEPOSIT": ["银行转证券"], "WITHDRAW": ["证券转银行"], "IGNORE": ["港股通组合费"]}
        norm_custom = _normalize_keywords_map(custom_ignore_kw)
        self.assertEqual(_classify_op("港股通组合费", norm_custom), "IGNORE")
        # 子串忽略规则（如 IGNORE: ["组合费"]）也不得被自动补齐的 FEE 覆盖
        substr_ignore_kw = {"BUY": ["买入"], "DEPOSIT": ["银行转证券"], "WITHDRAW": ["证券转银行"], "IGNORE": ["组合费"]}
        norm_substr = _normalize_keywords_map(substr_ignore_kw)
        self.assertEqual(_classify_op("港股通组合费", norm_substr), "IGNORE")
        # 用户显式清空 FEE: [] 时，保留空列表不自动回填
        explicit_empty_fee = {"BUY": ["买入"], "DEPOSIT": ["银行转证券"], "WITHDRAW": ["证券转银行"], "FEE": [], "IGNORE": []}
        self.assertEqual(_normalize_keywords_map(explicit_empty_fee)["FEE"], [])

    def test_codex_round1_regressions_all_six_counterexamples(self):
        from datetime import date as _date

        # P0 #1: 普通「股份转出」映射为 TRANSFER_OUT 按数量扣减，绝不误清零剩余持仓或进入吸收合并候选池
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()
        xls_transfer = _hl_a_tsv([
            ('="20250105"', '="证券买入"', '="600000"', '="浦发银行"', '10.000', '1000', '1000', '10000.000', '-10000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="T1"', '="G1"'),
            ('="20250110"', '="股份转出"', '="600000"', '="浦发银行"', '0.000', '100', '900', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ('="20250115"', '="新股入账"', '="600999"', '="招商证券"', '0.000', '500', '500', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])
        r_tr = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="xfer_out.xls", file=io.BytesIO(xls_transfer)),
        ))
        self.assertEqual(r_tr["result"]["skipped_sells"], [])
        with db_mod.get_db() as conn:
            tx_tr = conn.execute(
                "SELECT trans_type, amount FROM transactions WHERE account_id='acc_hl' AND ts_code='600000.SH' AND date='2025-01-10'"
            ).fetchone()
            h_pf = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600000.SH'").fetchone()
            h_new = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600999.SH'").fetchone()
            rows_pf = conn.execute("SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600000.SH' ORDER BY date, id").fetchall()
        self.assertEqual(tx_tr["trans_type"], "TRANSFER_OUT")
        self.assertEqual(int(tx_tr["amount"]), 100)
        self.assertEqual((int(h_pf["quantity"]), round(float(h_pf["total_cost"]), 2)), (900, 9000.0))
        self.assertEqual((int(h_new["quantity"]), round(float(h_new["total_cost"]), 2)), (500, 0.0))
        self.assertEqual(quantity_delta({"trans_type": "TRANSFER_OUT", "amount": 100}), -100)
        cyc_pf = _replay_stock_cycles(rows_pf, ts_code="600000.SH")
        self.assertEqual((cyc_pf["quantity"], round(cyc_pf["total_cost"], 2)), (900, 9000.0))

        # Oversell 股份转出 (> current holding 900) must be quarantined and preserve 900 shares
        r_tr_ov = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="xfer_ov.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250120"', '="股份转出"', '="600000"', '="浦发银行"', '0.000', '950', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        self.assertEqual(len(r_tr_ov["result"]["skipped_sells"]), 1)
        with db_mod.get_db() as conn:
            h_pf2 = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600000.SH'").fetchone()
        self.assertEqual((int(h_pf2["quantity"]), round(float(h_pf2["total_cost"]), 2)), (900, 9000.0))

        # P0 #2: LOF/开放基金申购防翻倍覆盖 跨日(同文件)、跨文件正序、跨文件逆序、以及多笔候选歧义不翻倍
        # (a) 同文件跨日 (01-05 申购 + 01-06 股份转入) -> 解析器层只生成 1 笔 BUY (100 份)
        xls_lof_crossday = _hl_a_tsv([
            ('="20260105"', '="上证LOF申购"', '="501220"', '="行业轮动"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="L1"', '="G1"'),
            ('="20260106"', '="股份转入"', '="501220"', '="行业轮动"', '1.000', '100', '100', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])
        l_txs, _, l_warns, _ = parse_hualin_xls(xls_lof_crossday)
        self.assertEqual(len(l_txs), 1)
        self.assertEqual(int(l_txs[0]["amount"]), 100)
        self.assertTrue(any("501220.SH" in w for w in l_warns))

        # (b) 跨文件正序 + 幂等重导 + 跨文件逆序 + 歧义防护
        f_sub1 = _hl_a_tsv([
            ('="20260202"', '="开放基金申购"', '="162411"', '="华宝油气"', '0.770', '129', '0', '99.330', '-99.830', '0', '0.50', '0.000', '0.000', '0.00', '0.00', '="F1"', '="G1"'),
        ])
        f_xfer1 = _hl_a_tsv([
            ('="20260204"', '="股份转入"', '="162411"', '="华宝油气"', '0.770', '129', '129', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="f1.xls", file=io.BytesIO(f_sub1))))
        rx1 = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="f2.xls", file=io.BytesIO(f_xfer1))))
        rx1_re = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="f2.xls", file=io.BytesIO(f_xfer1))))
        self.assertEqual(rx1["result"]["transactions"]["inserted"], 0)
        self.assertEqual(rx1_re["result"]["transactions"]["inserted"], 0)

        # Reverse order (with real Hualin non-zero nominal amt_val=1203.01 & fund_chg=0.00):
        # file with 股份转入 first, then file with 上证LOF申购 -> removes duplicate BUY & coupled DEPOSIT CF
        f_rev_xfer = _hl_a_tsv([
            ('="20260305"', '="股份转入"', '="160723"', '="嘉实原油"', '2.133', '69', '69', '1203.010', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])
        f_rev_sub = _hl_a_tsv([
            ('="20260303"', '="上证LOF申购"', '="160723"', '="嘉实原油"', '1.430', '69', '0', '98.670', '-99.680', '0', '1.01', '0.000', '0.000', '0.00', '0.00', '="F2"', '="G1"'),
        ])
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="rf1.xls", file=io.BytesIO(f_rev_xfer))))
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="rf2.xls", file=io.BytesIO(f_rev_sub))))

        # Ambiguous in-file: 2 identical unlinked subs + 1 股份转入 -> must NOT double to 300 shares & must warn
        amb_txs, _, amb_warns, _ = parse_hualin_xls(_hl_a_tsv([
            ('="20260401"', '="开放基金申购"', '="161226"', '="白银基金"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="A1"', '="G1"'),
            ('="20260402"', '="开放基金申购"', '="161226"', '="白银基金"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="A2"', '="G1"'),
            ('="20260403"', '="股份转入"', '="161226"', '="白银基金"', '1.000', '100', '200', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ]))
        self.assertEqual(len(amb_txs), 2)
        self.assertTrue(any("多笔候选申购" in w for w in amb_warns))

        # Ambiguous cross-file: 1 unlinked sub in DB (05-01) + 2 股份转入 in File 2 (05-02, 05-03) -> both blocked & warn
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="cf_amb1.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260501"', '="开放基金申购"', '="160416"', '="石油基金"', '1.000', '54', '0', '54.000', '-55.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="S51"', '="G1"'),
        ])))))
        r_cf_amb = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="cf_amb2.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260502"', '="股份转入"', '="160416"', '="石油基金"', '1.000', '54', '54', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ('="20260503"', '="股份转入"', '="160416"', '="石油基金"', '1.000', '54', '54', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])))))
        self.assertEqual(r_cf_amb["result"]["transactions"]["inserted"], 0)
        self.assertTrue(any("歧义" in w for w in r_cf_amb["result"]["attribution_warnings"]))

        with db_mod.get_db() as conn:
            h_hb = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='162411.SH'").fetchone()
            h_js = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='160723.SH'").fetchone()
            h_sy = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='160416.SH'").fetchone()
            js_cf = conn.execute("SELECT COUNT(*) FROM capital_flows WHERE account_id='acc_hl' AND remarks='转入持仓(嘉实原油)'").fetchone()[0]
            fsl_cnt = conn.execute("SELECT COUNT(*) FROM fund_sub_links WHERE account_id='acc_hl'").fetchone()[0]
        self.assertEqual((int(h_hb["quantity"]), round(float(h_hb["total_cost"]), 2)), (129, 99.83))
        self.assertEqual((int(h_js["quantity"]), round(float(h_js["total_cost"]), 2)), (69, 99.68))
        self.assertEqual((int(h_sy["quantity"]), round(float(h_sy["total_cost"]), 2)), (54, 55.0))
        self.assertEqual(js_cf, 0)
        self.assertGreaterEqual(fsl_cnt, 2)

        # P1 #3: 拒绝通用子序列「中国」误配「中国中铁」，同时保留已核验简称「华新 -> 华电新能」
        self.assertIsNone(_debit_edge_kind(
            {"ts_code": "600150.SH", "name": "中国中铁", "amount": 500},
            {"code": "730150", "name": "中国申购", "qty": 500, "amt": 5000.0},
            _date(2025, 7, 15), _date(2025, 7, 9),
        ))
        self.assertEqual(_debit_edge_kind(
            {"ts_code": "600930.SH", "name": "华电新能", "amount": 500},
            {"code": "730930", "name": "华新申购", "qty": 500, "amt": 1590.0},
            _date(2025, 7, 15), _date(2025, 7, 9),
        ), "strong")

        # P1 #4: 债券期次隔离：兴业转债01 vs 兴业转债02 绝不碰撞；柳工配债 -> 柳工转2 可按唯一弱匹配配对
        self.assertNotEqual(_bond_name_root("兴业转债01"), _bond_name_root("兴业转债02"))
        self.assertIsNone(_debit_edge_kind(
            {"ts_code": "113002.SH", "name": "兴业转债02", "amount": 10},
            {"code": "783001", "name": "兴业转债01", "qty": 10, "amt": 1000.0},
            _date(2025, 7, 15), _date(2025, 7, 9),
        ))
        self.assertEqual(_debit_edge_kind(
            {"ts_code": "127084.SZ", "name": "柳工转2", "amount": 5},
            {"code": "080528", "name": "柳工配债", "qty": 5, "amt": 500.0},
            _date(2023, 4, 4), _date(2023, 3, 27),
        ), "weak")

        # P1 #5: 逆回购缺少成交编号不得静默丢弃（必须输出 warning 和 skipped）
        repo_events = []
        r_txs, r_cfs, r_warns, r_skip = parse_hualin_xls(_hl_a_tsv([
            ('="20250105"', '="通用回购逆回购"', '="131810"', '="Ｒ-001"', '2.000', '100', '0', '10000.000', '-10000.100', '0', '0.10', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ]), repo_events_out=repo_events)
        self.assertEqual((r_txs, r_cfs, repo_events), ([], [], []))
        self.assertEqual(len(r_warns), 1)
        self.assertIn("缺少成交编号", r_warns[0])
        self.assertEqual(len(r_skip), 1)
        self.assertEqual(r_skip[0]["reason"], "逆回购缺少成交编号")

        # P2 #6: UTF-8 编码的 .xls 制表符文件即使也能被 GB18030 解码也不乱码拒收
        utf8_xls = (
            "成交日期\t业务名称\t证券代码\t证券名称\t成交价格\t成交数量\t剩余数量\t"
            "成交金额\t清算金额\t剩余金额\t佣金\t印花税\t过户费\t结算费\t附加费\t成交编号\t股东代码\r\n"
            "20250105\t证券买入\t000001\t平安银行\t10.00\t100\t100\t1000.00\t-1005.00\t0\t5.00\t0.00\t0.00\t0.00\t0.00\tU1\tG1\r\n"
        ).encode("utf-8")
        u_txs, _, u_warns, _ = parse_hualin_xls(utf8_xls)
        self.assertEqual(u_warns, [])
        self.assertEqual(len(u_txs), 1)
        self.assertEqual((u_txs[0]["ts_code"], u_txs[0]["name"]), ("000001.SZ", "平安银行"))

    def test_codex_round2_regressions_all_six_counterexamples(self):
        # R2 P0 #1: TRANSFER_OUT 个股统计与 _replay_stock_cycles、archived_holdings 移动平均成本口径完全一致
        # 1a) 仅部分转出（无卖出）：realized_pnl 必须为 0.0（不得误计为亏损 -900）、avg_cost = 10.0
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="x1.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250105"', '="证券买入"', '="600010"', '="包钢股份"', '10.000', '1000', '1000', '10000.000', '-10000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="B1"', '="G1"'),
                ('="20250110"', '="股份转出"', '="600010"', '="包钢股份"', '0.000', '100', '900', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        sum_partial = get_stock_summary("acc_hl", "600010.SH")["data"]
        self.assertEqual(sum_partial["current_quantity"], 900)
        self.assertAlmostEqual(sum_partial["avg_cost"], 10.0, places=2)
        self.assertAlmostEqual(sum_partial["realized_pnl"], 0.0, places=2)

        # 1b) 卖出 -> 转出 -> 清仓：买入1000@10000 -> 卖500收6000 -> 转出250 -> 卖250收3000 => 全部口径一致 = 1500.00
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="x2.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250201"', '="证券买入"', '="600016"', '="民生银行"', '10.000', '1000', '1000', '10000.000', '-10000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="B2"', '="G1"'),
                ('="20250205"', '="证券卖出"', '="600016"', '="民生银行"', '12.000', '500', '500', '6000.000', '6000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="S1"', '="G1"'),
                ('="20250210"', '="股份转出"', '="600016"', '="民生银行"', '0.000', '250', '250', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20250215"', '="证券卖出"', '="600016"', '="民生银行"', '12.000', '250', '0', '3000.000', '3000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="S2"', '="G1"'),
            ]))),
        ))
        sum_closed = get_stock_summary("acc_hl", "600016.SH")["data"]
        with db_mod.get_db() as conn:
            rows_600016 = conn.execute("SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600016.SH' ORDER BY date, id").fetchall()
            arch_600016 = conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600016.SH'").fetchone()
        cyc_600016 = _replay_stock_cycles(rows_600016, ts_code="600016.SH")
        self.assertEqual(sum_closed["current_quantity"], 0)
        self.assertAlmostEqual(sum_closed["realized_pnl"], 1500.0, places=2)
        self.assertAlmostEqual(cyc_600016["closed_stats"]["total_profit"], 1500.0, places=2)
        self.assertAlmostEqual(float(arch_600016["total_profit"]), 1500.0, places=2)

        # R2 P0 #2: 跨文件 + 文件内统一建图：
        # 文件A 01-01 申购100；文件B 01-10 申购100 + 01-11 转入100（不能脱离库内01-01私自绑定）；文件C 01-20 转入100 -> 最终200份（绝非300）
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="fa.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260101"', '="开放基金申购"', '="161226"', '="白银基金"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="FA1"', '="G1"'),
        ])))))
        rb = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="fb.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260110"', '="开放基金申购"', '="161226"', '="白银基金"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="FB1"', '="G1"'),
            ('="20260111"', '="股份转入"', '="161226"', '="白银基金"', '1.000', '100', '200', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])))))
        self.assertEqual(rb["result"]["transactions"]["inserted"], 1)
        rc = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="fc.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260120"', '="股份转入"', '="161226"', '="白银基金"', '1.000', '100', '200', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])))))
        self.assertEqual(rc["result"]["transactions"]["inserted"], 0)
        with db_mod.get_db() as conn:
            qty_161226 = conn.execute("SELECT quantity FROM holdings WHERE account_id='acc_hl' AND ts_code='161226.SH'").fetchone()[0]
        self.assertEqual(int(qty_161226), 200)

        # R2 P0 #3: 逆序多笔候选歧义必须 409 回滚阻断，绝不能两边同时入股变成 400 份
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="rev_multi1.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260103"', '="股份转入"', '="501220"', '="行业轮动"', '1.000', '100', '100', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ('="20260104"', '="股份转入"', '="501220"', '="行业轮动"', '1.000', '100', '200', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])))))
        with self.assertRaises(HTTPException) as ctx_rev:
            asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="rev_multi2.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20260101"', '="上证LOF申购"', '="501220"', '="行业轮动"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="L1"', '="G1"'),
                ('="20260102"', '="上证LOF申购"', '="501220"', '="行业轮动"', '1.000', '100', '0', '100.000', '-101.000', '0', '1.00', '0.000', '0.000', '0.00', '0.00', '="L2"', '="G1"'),
            ])))))
        self.assertEqual(ctx_rev.exception.status_code, 409)
        with db_mod.get_db() as conn:
            qty_501220 = conn.execute("SELECT quantity FROM holdings WHERE account_id='acc_hl' AND ts_code='501220.SH'").fetchone()[0]
        self.assertEqual(int(qty_501220), 200)

        # R2 P1 #4: 删除或修改已核销申购时必须清理 fund_sub_links 并同步复核
        # 4a) 申购100 + 转入100 -> 删除申购 -> 再导原转入100 -> 必须正常入账 100 份（绝不能被孤儿关联吞掉）
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="crud_sub.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260601"', '="开放基金申购"', '="162411"', '="华宝油气"', '1.000', '100', '0', '100.000', '-100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="C1"', '="G1"'),
        ])))))
        xfer_162411 = _hl_a_tsv([
            ('="20260603"', '="股份转入"', '="162411"', '="华宝油气"', '1.000', '100', '100', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="crud_xfer.xls", file=io.BytesIO(xfer_162411))))
        with db_mod.get_db() as conn:
            sub_id_162411 = conn.execute("SELECT id FROM transactions WHERE account_id='acc_hl' AND ts_code='162411.SH' AND remarks='开放基金申购'").fetchone()[0]
        delete_transaction(sub_id_162411)
        with db_mod.get_db() as conn:
            fsl_after_del = conn.execute("SELECT COUNT(*) FROM fund_sub_links WHERE account_id='acc_hl' AND ts_code='162411.SH'").fetchone()[0]
        self.assertEqual(fsl_after_del, 0)
        rx_after_del = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="crud_xfer_re.xls", file=io.BytesIO(xfer_162411))))
        self.assertEqual(rx_after_del["result"]["transactions"]["inserted"], 1)

        # 4b) 申购100 + 转入100 核销后，将申购修改为200，再导入更正后的200份转入 -> 应清洗旧关联并唯一核销新200份（最终200，绝非400）
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="crud_upd_sub.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260701"', '="开放基金申购"', '="160723"', '="嘉实原油"', '1.000', '100', '0', '100.000', '-100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="U1"', '="G1"'),
        ])))))
        asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="crud_upd_xfer100.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260703"', '="股份转入"', '="160723"', '="嘉实原油"', '1.000', '100', '100', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])))))
        with db_mod.get_db() as conn:
            sub_160723_id = conn.execute("SELECT id FROM transactions WHERE account_id='acc_hl' AND ts_code='160723.SH'").fetchone()[0]
        update_transaction(sub_160723_id, TransactionCreate(
            ts_code="160723.SH", name="嘉实原油", trans_type="BUY", price=1.0, amount=200, date="2026-07-01", fee=0.0, stamp_tax=0.0, remarks="开放基金申购"
        ))
        ru2 = asyncio.run(import_flow(account_id="acc_hl", broker_type="hualin", file=UploadFile(filename="crud_upd_xfer200.xls", file=io.BytesIO(_hl_a_tsv([
            ('="20260703"', '="股份转入"', '="160723"', '="嘉实原油"', '1.000', '200', '200', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ])))))
        self.assertEqual(ru2["result"]["transactions"]["inserted"], 0)
        with db_mod.get_db() as conn:
            qty_160723 = conn.execute("SELECT quantity FROM holdings WHERE account_id='acc_hl' AND ts_code='160723.SH'").fetchone()[0]
        self.assertEqual(int(qty_160723), 200)

        # R2 P1 #5: 同时存在「兴业转债」和「兴业转债02」时，无期次「兴业发债」不得强行归并到其中之一
        bond_txs = [
            {"ts_code": "113052.SH", "name": "兴业转债", "trans_type": "BUY", "price": 100.0, "amount": 10, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2026-01-10", "remarks": None},
            {"ts_code": "113099.SH", "name": "兴业转债02", "trans_type": "BUY", "price": 100.0, "amount": 10, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2026-01-12", "remarks": None},
            {"ts_code": "783166.SH", "name": "兴业发债", "trans_type": "RIGHTS", "price": 100.0, "amount": 10, "total_amt": 1000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2026-01-05", "remarks": "配债认购"},
        ]
        b_warns: list = []
        b_skipped: list = []
        _normalize_bond_subscription_codes(bond_txs, b_warns, b_skipped)
        self.assertEqual(len(bond_txs), 2)
        self.assertEqual(len(b_skipped), 1)
        self.assertTrue(any("兴业发债" in w for w in b_warns))

        # R2 P1 #6: update_transaction 支持修改已导入 TRANSFER_OUT（改备注、改数量及超转拦截、非零价 400）
        with db_mod.get_db() as conn:
            xout_row = conn.execute("SELECT id, date FROM transactions WHERE account_id='acc_hl' AND ts_code='600010.SH' AND trans_type='TRANSFER_OUT'").fetchone()
        upd_rmk = update_transaction(xout_row["id"], TransactionCreate(
            ts_code="600010.SH", name="包钢股份", trans_type="TRANSFER_OUT", price=0.0, amount=100, date=xout_row["date"], remarks="已核对转托管"
        ))
        self.assertEqual(upd_rmk["status"], "success")
        upd_qty = update_transaction(xout_row["id"], TransactionCreate(
            ts_code="600010.SH", name="包钢股份", trans_type="TRANSFER_OUT", price=0.0, amount=200, date=xout_row["date"], remarks="已核对转托管"
        ))
        self.assertEqual(upd_qty["status"], "success")
        with db_mod.get_db() as conn:
            h_600010 = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600010.SH'").fetchone()
        self.assertEqual((int(h_600010["quantity"]), round(float(h_600010["total_cost"]), 2)), (800, 8000.0))
        with self.assertRaises(HTTPException) as ctx_ov:
            update_transaction(xout_row["id"], TransactionCreate(
                ts_code="600010.SH", name="包钢股份", trans_type="TRANSFER_OUT", price=0.0, amount=1500, date=xout_row["date"], remarks="超转"
            ))
        self.assertEqual(ctx_ov.exception.status_code, 409)
        with self.assertRaises(HTTPException) as ctx_price:
            update_transaction(xout_row["id"], TransactionCreate(
                ts_code="600010.SH", name="包钢股份", trans_type="TRANSFER_OUT", price=10.0, amount=200, date=xout_row["date"], remarks="非法非零价"
            ))
        self.assertEqual(ctx_price.exception.status_code, 400)

    def test_codex_round3_regressions_cost_basis_parity(self):
        # R3 P0: 卖出减仓后紧跟股份转出，get_stock_summary / _replay_stock_cycles / archived_holdings 必须分毫不差
        # Buy 833 @ 211.16 -> Sell 21 @ 100 -> TransferOut 465 -> Sell 347 @ 100
        # 211.16 * 812 / 833 = 205.837; 205.837 * 465 / 812 = 117.875 -> 117.88; total_buy = 93.28, realized_pnl = 106.72
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r3_p0.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250301"', '="证券买入"', '="600030"', '="中信证券"', '0.253', '833', '833', '211.160', '-211.160', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R3B1"', '="G1"'),
                ('="20250305"', '="证券卖出"', '="600030"', '="中信证券"', '4.762', '21', '812', '100.000', '100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R3S1"', '="G1"'),
                ('="20250310"', '="股份转出"', '="600030"', '="中信证券"', '0.000', '465', '347', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20250315"', '="证券卖出"', '="600030"', '="中信证券"', '0.288', '347', '0', '100.000', '100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R3S2"', '="G1"'),
            ]))),
        ))
        sum_r3_p0 = get_stock_summary("acc_hl", "600030.SH")["data"]
        with db_mod.get_db() as conn:
            rows_r3_p0 = conn.execute(
                "SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600030.SH' ORDER BY date, id"
            ).fetchall()
            arch_r3_p0 = conn.execute(
                "SELECT total_buy_amount, total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600030.SH'"
            ).fetchone()
        cyc_r3_p0 = _replay_stock_cycles(rows_r3_p0, ts_code="600030.SH")
        self.assertEqual(sum_r3_p0["current_quantity"], 0)
        self.assertAlmostEqual(sum_r3_p0["total_buy_amount"], 93.28, places=2)
        self.assertAlmostEqual(sum_r3_p0["realized_pnl"], 106.72, places=2)
        self.assertAlmostEqual(cyc_r3_p0["closed_stats"]["total_buy_amount"], 93.28, places=2)
        self.assertAlmostEqual(cyc_r3_p0["closed_stats"]["total_profit"], 106.72, places=2)
        self.assertAlmostEqual(float(arch_r3_p0["total_buy_amount"]), 93.28, places=2)
        self.assertAlmostEqual(float(arch_r3_p0["total_profit"]), 106.72, places=2)

        # R3 P1: 送转股/扩股 (SPLIT) 后再部分 TRANSFER_OUT，total_buy_qty 必须计入 SPLIT 增量，avg_cost 不得归 0
        # Buy 1000 @ 10000 -> SPLIT +1000 -> TRANSFER_OUT 1000 => qty 1000 / buy_amt 5000.0 / avg_cost 5.0 / realized_pnl 0.0
        r3_p1 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r3_p1.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250401"', '="证券买入"', '="600036"', '="招商银行"', '10.000', '1000', '1000', '10000.000', '-10000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R3B2"', '="G1"'),
                ('="20250405"', '="红股入账"', '="600036"', '="招商银行"', '0.000', '1000', '2000', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20250410"', '="股份转出"', '="600036"', '="招商银行"', '0.000', '1000', '1000', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        self.assertEqual(r3_p1["result"]["transactions"]["inserted"], 3)
        sum_r3_p1 = get_stock_summary("acc_hl", "600036.SH")["data"]
        with db_mod.get_db() as conn:
            h_r3_p1 = conn.execute(
                "SELECT quantity, cost_price, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600036.SH'"
            ).fetchone()
        self.assertEqual(sum_r3_p1["current_quantity"], 1000)
        self.assertAlmostEqual(sum_r3_p1["total_buy_amount"], 5000.0, places=2)
        self.assertAlmostEqual(sum_r3_p1["avg_cost"], 5.0, places=2)
        self.assertAlmostEqual(sum_r3_p1["realized_pnl"], 0.0, places=2)
        self.assertEqual(int(h_r3_p1["quantity"]), 1000)
        self.assertAlmostEqual(float(h_r3_p1["total_cost"]), 5000.0, places=2)
        self.assertAlmostEqual(float(h_r3_p1["cost_price"]), 5.0, places=2)

        # R4 P0: 缩股(SPLIT=-100)归零后复买再部分 TRANSFER_OUT 与卖出清仓，必须重置上一周期投入成本且保留上周期亏损
        # Buy 100 @ 1000 -> SPLIT -100 -> Buy 100 @ 2000 -> TRANSFER_OUT 50 -> Sell 50 @ 1000
        # => 未清仓时: qty=50, total_buy_amount=2000.0, realized_pnl=-1000.0
        # => 清仓后:   qty=0,  total_buy_amount=2000.0, realized_pnl/total_profit=-1000.0（汇总、重放、归档完全一致）
        r4_b1 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r4_p0_1.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250501"', '="证券买入"', '="501019"', '="军工基金"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R4B1"', '="G1"'),
                ('="20250505"', '="基金下折"', '="501019"', '="军工基金"', '0.000', '100', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20250510"', '="证券买入"', '="501019"', '="军工基金"', '20.000', '100', '100', '2000.000', '-2000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R4B2"', '="G1"'),
                ('="20250515"', '="股份转出"', '="501019"', '="军工基金"', '0.000', '50', '50', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        self.assertEqual(r4_b1["result"]["transactions"]["inserted"], 4)
        sum_r4_open = get_stock_summary("acc_hl", "501019.SH")["data"]
        self.assertEqual(sum_r4_open["current_quantity"], 50)
        self.assertAlmostEqual(sum_r4_open["total_buy_amount"], 2000.0, places=2)
        self.assertAlmostEqual(sum_r4_open["realized_pnl"], -1000.0, places=2)

        r4_b2 = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r4_p0_2.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250520"', '="证券卖出"', '="501019"', '="军工基金"', '20.000', '50', '0', '1000.000', '1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R4S1"', '="G1"'),
            ]))),
        ))
        self.assertEqual(r4_b2["result"]["transactions"]["inserted"], 1)
        sum_r4_closed = get_stock_summary("acc_hl", "501019.SH")["data"]
        with db_mod.get_db() as conn:
            rows_r4 = conn.execute(
                "SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='501019.SH' ORDER BY date, id"
            ).fetchall()
            arch_r4 = conn.execute(
                "SELECT total_buy_amount, total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='501019.SH'"
            ).fetchone()
        cyc_r4 = _replay_stock_cycles(rows_r4, ts_code="501019.SH")
        self.assertEqual(sum_r4_closed["current_quantity"], 0)
        self.assertAlmostEqual(sum_r4_closed["total_buy_amount"], 2000.0, places=2)
        self.assertAlmostEqual(sum_r4_closed["realized_pnl"], -1000.0, places=2)
        self.assertAlmostEqual(cyc_r4["closed_stats"]["total_buy_amount"], 2000.0, places=2)
        self.assertAlmostEqual(cyc_r4["closed_stats"]["total_profit"], -1000.0, places=2)
        self.assertAlmostEqual(float(arch_r4["total_buy_amount"]), 2000.0, places=2)
        self.assertAlmostEqual(float(arch_r4["total_profit"]), -1000.0, places=2)

    def test_codex_round5_regressions_st_transfer_and_cycle_cent_parity(self):
        # R5 P0 #1a: 名称含 ST 但有剩余数量（部分转出）绝不能判为 MERGE_OUT 退市清零；必须按 TRANSFER_OUT 扣减并保留剩余持仓
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()
        r_st = asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r5_st_partial.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250601"', '="证券买入"', '="600555"', '="ST测试"', '10.000', '1000', '1000', '10000.000', '-10000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5B1"', '="G1"'),
                ('="20250605"', '="股份转出"', '="600555"', '="ST测试"', '0.000', '100', '900', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        self.assertEqual(r_st["result"]["transactions"]["inserted"], 2)
        with db_mod.get_db() as conn:
            txs_st = conn.execute(
                "SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600555.SH' ORDER BY date, id"
            ).fetchall()
            h_st = conn.execute(
                "SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600555.SH'"
            ).fetchone()
            arch_st = conn.execute(
                "SELECT COUNT(*) FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600555.SH'"
            ).fetchone()[0]
        self.assertEqual(txs_st[1]["trans_type"], "TRANSFER_OUT")
        self.assertEqual((int(h_st["quantity"]), round(float(h_st["total_cost"]), 2)), (900, 9000.0))
        self.assertEqual(arch_st, 0)
        sum_st = get_stock_summary("acc_hl", "600555.SH")["data"]
        cyc_st = _replay_stock_cycles(txs_st, ts_code="600555.SH")
        self.assertEqual(sum_st["current_quantity"], 900)
        self.assertAlmostEqual(sum_st["avg_cost"], 10.0, places=2)
        self.assertAlmostEqual(sum_st["realized_pnl"], 0.0, places=2)
        self.assertIsNone(cyc_st["first_oversell"])
        self.assertEqual((cyc_st["quantity"], round(float(cyc_st["total_cost"]), 2)), (900, 9000.0))

        # Verify explicit delisted/retiring suffixes ("…退" with 剩余数量=0) still parse as MERGE_OUT 摘牌/注销
        delist_txs, _, d_warns, _ = parse_hualin_xls(_hl_a_tsv([
            ('="20240628"', '="股份转出"', '="002087"', '="新纺退"', '0.000', '500', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ]))
        self.assertEqual(d_warns, [])
        self.assertEqual((delist_txs[0]["trans_type"], delist_txs[0]["remarks"]), ("MERGE_OUT", "摘牌/注销"))

        # R5 P0 #1b: _rebuild_holdings 对数量不一致的 MERGE_OUT 必须隔离拦截，绝不能清空持仓记为全额亏损
        _write_to_db("acc_hl", [
            {"ts_code": "600556.SH", "name": "部分测试", "trans_type": "BUY", "price": 10.0, "amount": 1000, "total_amt": 10000.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-07-01", "remarks": None},
        ], [])
        res_bad_mo = _write_to_db("acc_hl", [
            {"ts_code": "600556.SH", "name": "部分测试", "trans_type": "MERGE_OUT", "price": 0.0, "amount": 100, "total_amt": 0.0, "fee": 0.0, "stamp_tax": 0.0, "date": "2025-07-05", "remarks": "摘牌/注销"},
        ], [])
        self.assertTrue(len(res_bad_mo["skipped_sells"]) >= 1)
        with db_mod.get_db() as conn:
            mo_cnt = conn.execute(
                "SELECT COUNT(*) FROM transactions WHERE account_id='acc_hl' AND ts_code='600556.SH' AND trans_type='MERGE_OUT'"
            ).fetchone()[0]
            h_556 = conn.execute(
                "SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600556.SH'"
            ).fetchone()
            arch_556 = conn.execute(
                "SELECT COUNT(*) FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600556.SH'"
            ).fetchone()[0]
        self.assertEqual(mo_cnt, 0)
        self.assertEqual((int(h_556["quantity"]), round(float(h_556["total_cost"]), 2)), (1000, 10000.0))
        self.assertEqual(arch_556, 0)

        # R5 P0 #2: 周期关闭按整数分结转已实现盈亏，全额 TRANSFER_OUT 清仓后再复买/再清仓/第二周期不得出现 1 分偏差
        # Cycle 1: Buy 1000@100.01 -> Sell 500@100.00 -> TransferOut 500 => closed pnl = 50.00
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r5_c1.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250801"', '="证券买入"', '="600060"', '="海信视像"', '0.100', '1000', '1000', '100.010', '-100.010', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5C1B"', '="G1"'),
                ('="20250805"', '="证券卖出"', '="600060"', '="海信视像"', '0.200', '500', '500', '100.000', '100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5C1S"', '="G1"'),
                ('="20250810"', '="股份转出"', '="600060"', '="海信视像"', '0.000', '500', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        sum_s3 = get_stock_summary("acc_hl", "600060.SH")["data"]
        self.assertEqual(sum_s3["current_quantity"], 0)
        self.assertAlmostEqual(sum_s3["realized_pnl"], 50.00, places=2)

        # Rebuy open phase: Buy 100 @ 2000.00 => must keep realized_pnl == 50.00 (not 49.99)
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r5_c2_rebuy.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250815"', '="证券买入"', '="600060"', '="海信视像"', '20.000', '100', '100', '2000.000', '-2000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5C2B"', '="G1"'),
            ]))),
        ))
        sum_s4 = get_stock_summary("acc_hl", "600060.SH")["data"]
        with db_mod.get_db() as conn:
            rows_s4 = conn.execute("SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600060.SH' ORDER BY date, id").fetchall()
            arch_s4 = conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600060.SH'").fetchone()
        cyc_s4 = _replay_stock_cycles(rows_s4, ts_code="600060.SH")
        self.assertEqual(sum_s4["current_quantity"], 100)
        self.assertAlmostEqual(sum_s4["realized_pnl"], 50.00, places=2)
        self.assertAlmostEqual(cyc_s4["closed_stats"]["total_profit"], 50.00, places=2)
        self.assertAlmostEqual(float(arch_s4["total_profit"]), 50.00, places=2)

        # Close rebuy + execute 2nd cycle: Sell 100@2000.00, then Buy 100@1000.00 -> Sell 100@1100.00 => 150.00 across all 3 paths
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r5_c2_close.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250820"', '="证券卖出"', '="600060"', '="海信视像"', '20.000', '100', '0', '2000.000', '2000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5C2S"', '="G1"'),
            ]))),
        ))
        self.assertAlmostEqual(get_stock_summary("acc_hl", "600060.SH")["data"]["realized_pnl"], 50.00, places=2)

        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r5_c3.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250901"', '="证券买入"', '="600060"', '="海信视像"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5C3B"', '="G1"'),
                ('="20250905"', '="证券卖出"', '="600060"', '="海信视像"', '11.000', '100', '0', '1100.000', '1100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R5C3S"', '="G1"'),
            ]))),
        ))
        sum_s6 = get_stock_summary("acc_hl", "600060.SH")["data"]
        with db_mod.get_db() as conn:
            rows_s6 = conn.execute("SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600060.SH' ORDER BY date, id").fetchall()
            arch_s6 = conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600060.SH'").fetchone()
        cyc_s6 = _replay_stock_cycles(rows_s6, ts_code="600060.SH")
        self.assertEqual(sum_s6["current_quantity"], 0)
        self.assertAlmostEqual(sum_s6["realized_pnl"], 150.00, places=2)
        self.assertAlmostEqual(cyc_s6["closed_stats"]["total_profit"], 150.00, places=2)
        self.assertAlmostEqual(float(arch_s6["total_profit"]), 150.00, places=2)

    def test_codex_round6_regressions_same_day_order_and_strict_remaining_qty(self):
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()
        # R6 P0 #1: 同日「先卖清、后复买」必须保持文件内真实顺序，不得被类型排序合并成单一周期
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r6_same_day.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20250901"', '="证券买入"', '="600070"', '="浙江富润"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R6B1"', '="G1"'),
                ('="20250902"', '="证券卖出"', '="600070"', '="浙江富润"', '20.000', '100', '0', '2000.000', '2000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R6S1"', '="G1"'),
                ('="20250902"', '="证券买入"', '="600070"', '="浙江富润"', '30.000', '100', '100', '3000.000', '-3000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R6B2"', '="G1"'),
            ]))),
        ))
        with db_mod.get_db() as conn:
            rows_r6 = conn.execute("SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600070.SH' ORDER BY date, COALESCE(source_seq, id), id").fetchall()
            h_r6 = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600070.SH'").fetchone()
            arch_r6 = conn.execute("SELECT total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600070.SH'").fetchone()
        sum_r6 = get_stock_summary("acc_hl", "600070.SH")["data"]
        cyc_r6 = _replay_stock_cycles(rows_r6, ts_code="600070.SH")
        self.assertEqual((int(h_r6["quantity"]), round(float(h_r6["total_cost"]), 2)), (100, 3000.0))
        self.assertAlmostEqual(sum_r6["realized_pnl"], 1000.0, places=2)
        self.assertAlmostEqual(cyc_r6["closed_stats"]["total_profit"], 1000.0, places=2)
        self.assertAlmostEqual(float(arch_r6["total_profit"]), 1000.0, places=2)

        # R6 P0 #1b: 同日基金下折先于基金上折时，上折提前，持仓不被瞬时归零
        fold_txs, _, _, _ = parse_hualin_xls(_hl_a_tsv([
            ('="20160201"', '="基金下折"', '="150182"', '="军工B"', '0.000', '3900', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ('="20160201"', '="基金上折"', '="150182"', '="军工B"', '0.000', '1024', '1024', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ]))
        self.assertEqual([t["remarks"] for t in fold_txs], ["基金上折", "基金下折"])

        # R6 P0 #2: 剩余数量空白 / -- / 未知 / NaN 均不得当作明确归零；只有可解析的 0 才是 MERGE_OUT
        for bad_rem in ("", "--", "未知", "NaN", "inf"):
            bad_txs, _, bad_warns, _ = parse_hualin_xls(_hl_a_tsv([
                ('="20240628"', '="股份转出"', '="002087"', '="新纺退"', '0.000', '1000', bad_rem, '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))
            self.assertEqual(bad_txs[0]["trans_type"], "TRANSFER_OUT", msg=repr(bad_rem))
            self.assertTrue(any("剩余数量无法识别" in w for w in bad_warns), msg=repr(bad_rem))
        ok_txs, _, ok_warns, _ = parse_hualin_xls(_hl_a_tsv([
            ('="20240628"', '="股份转出"', '="002087"', '="新纺退"', '0.000', '1000', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
        ]))
        self.assertEqual((ok_txs[0]["trans_type"], ok_txs[0]["remarks"]), ("MERGE_OUT", "摘牌/注销"))
        self.assertEqual(ok_warns, [])

    def test_codex_round7_regressions_all_four_counterexamples(self):
        with db_mod.get_db() as conn:
            conn.execute("UPDATE accounts SET cash_balance = 50000.0 WHERE id = 'acc_hl'")
            conn.commit()

        # R7 P0 #1: 同日「先卖清、后股份转入（含 pair_tag）」绝不可把转入提前到卖出之前；跨股东代码同日记录须显式告警
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r7_sell_then_xferin.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20251001"', '="证券买入"', '="600075"', '="新疆天业"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R7B1"', '="G1"'),
                ('="20251002"', '="证券卖出"', '="600075"', '="新疆天业"', '20.000', '100', '0', '2000.000', '2000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="R7S1"', '="G1"'),
                ('="20251002"', '="股份转入"', '="600075"', '="新疆天业"', '30.000', '100', '100', '3000.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        with db_mod.get_db() as conn:
            rows_r7 = conn.execute(
                "SELECT * FROM transactions WHERE account_id='acc_hl' AND ts_code='600075.SH' ORDER BY date, COALESCE(source_seq, id), id"
            ).fetchall()
            h_r7 = conn.execute(
                "SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='600075.SH'"
            ).fetchone()
            arch_r7 = conn.execute(
                "SELECT total_profit FROM archived_holdings WHERE account_id='acc_hl' AND ts_code='600075.SH'"
            ).fetchone()
        sum_r7 = get_stock_summary("acc_hl", "600075.SH")["data"]
        cyc_r7 = _replay_stock_cycles(rows_r7, ts_code="600075.SH")
        self.assertEqual((int(h_r7["quantity"]), round(float(h_r7["total_cost"]), 2)), (100, 3000.0))
        self.assertAlmostEqual(sum_r7["realized_pnl"], 1000.0, places=2)
        self.assertAlmostEqual(cyc_r7["closed_stats"]["total_profit"], 1000.0, places=2)
        self.assertAlmostEqual(float(arch_r7["total_profit"]), 1000.0, places=2)

        # 跨股东代码同日同标的记录必须告警
        _, _, sh_warns, _ = parse_hualin_xls(_hl_a_tsv([
            ('="20251003"', '="证券买入"', '="600075"', '="新疆天业"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="S1"', '="G1"'),
            ('="20251003"', '="证券卖出"', '="600075"', '="新疆天业"', '11.000', '100', '0', '1100.000', '1100.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="S2"', '="G2"'),
        ]))
        self.assertTrue(any("多个股东代码" in w for w in sh_warns))

        # R7 P0 #2: 同日多标的交错折算（A下折 -> B下折 -> B上折 -> A上折）各自独立重排，绝不因索引失效误清零 B
        asyncio.run(import_flow(
            account_id="acc_hl",
            broker_type="hualin",
            file=UploadFile(filename="r7_interleaved_fold.xls", file=io.BytesIO(_hl_a_tsv([
                ('="20251010"', '="证券买入"', '="150181"', '="基金A"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="FA"', '="G1"'),
                ('="20251010"', '="证券买入"', '="150183"', '="基金B"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="FB"', '="G1"'),
                ('="20251011"', '="基金下折"', '="150181"', '="基金A"', '0.000', '100', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20251011"', '="基金下折"', '="150183"', '="基金B"', '0.000', '100', '0', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20251011"', '="基金上折"', '="150183"', '="基金B"', '0.000', '50', '50', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20251011"', '="基金上折"', '="150181"', '="基金A"', '0.000', '50', '50', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
            ]))),
        ))
        with db_mod.get_db() as conn:
            h_fa = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='150181.SZ'").fetchone()
            h_fb = conn.execute("SELECT quantity, total_cost FROM holdings WHERE account_id='acc_hl' AND ts_code='150183.SZ'").fetchone()
            arch_ab = conn.execute("SELECT COUNT(*) FROM archived_holdings WHERE account_id='acc_hl' AND ts_code IN ('150181.SZ', '150183.SZ')").fetchone()[0]
        self.assertEqual((int(h_fa["quantity"]), round(float(h_fa["total_cost"]), 2)), (50, 1000.0))
        self.assertEqual((int(h_fb["quantity"]), round(float(h_fb["total_cost"]), 2)), (50, 1000.0))
        self.assertEqual(arch_ab, 0)

        # R7 P0 #3: 真正旧版逗号 CSV 必须走同一严格剩余数量分类函数，-- / 缺失列均不得映射为 MERGE_OUT
        csv_bad_rem = (
            "日    期,业务标志,证券代码,证券名称,价    格,发 生 数,发生金额,手 续 费,印 花 税,过 户 费,财汇局征费,剩余数量\n"
            "20240628,股份转出,002087,新纺退,0.0,1000,0.0,0,0,0,0,--\n"
        ).encode("utf-8")
        c_txs1, _, c_warns1, _ = parse_hualin_csv(csv_bad_rem)
        self.assertEqual(c_txs1[0]["trans_type"], "TRANSFER_OUT")
        self.assertTrue(any("剩余数量无法识别或缺失" in w for w in c_warns1))

        csv_no_rem_col = (
            "日    期,业务标志,证券代码,证券名称,价    格,发 生 数,发生金额,手 续 费,印 花 税,过 户 费,财汇局征费\n"
            "20240628,股份转出,002087,新纺退,0.0,1000,0.0,0,0,0,0\n"
        ).encode("utf-8")
        c_txs2, _, c_warns2, _ = parse_hualin_csv(csv_no_rem_col)
        self.assertEqual(c_txs2[0]["trans_type"], "TRANSFER_OUT")
        self.assertTrue(any("剩余数量无法识别或缺失" in w for w in c_warns2))

        csv_zero_rem = (
            "日    期,业务标志,证券代码,证券名称,价    格,发 生 数,发生金额,手 续 费,印 花 税,过 户 费,财汇局征费,剩余数量\n"
            "20240628,股份转出,002087,新纺退,0.0,1000,0.0,0,0,0,0,0\n"
        ).encode("utf-8")
        c_txs3, _, c_warns3, _ = parse_hualin_csv(csv_zero_rem)
        self.assertEqual((c_txs3[0]["trans_type"], c_txs3[0]["remarks"]), ("MERGE_OUT", "摘牌/注销"))
        self.assertEqual(c_warns3, [])

        # R7 P1: 股份认领 成交数量=0 且 剩余数量 为 NaN/inf/--/负数 时绝不抛异常，告警跳过且同文件正常行保留
        for bad_fb in ("NaN", "inf", "-100", "--"):
            fb_txs, _, fb_warns, _ = parse_hualin_xls(_hl_a_tsv([
                ('="20251020"', '="股份认领"', '="600075"', '="新疆天业"', '0.000', '0', bad_fb, '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ('="20251020"', '="证券买入"', '="600000"', '="浦发银行"', '10.000', '100', '100', '1000.000', '-1000.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '="OK1"', '="G1"'),
            ]))
            self.assertEqual(len(fb_txs), 1, msg=repr(bad_fb))
            self.assertEqual(fb_txs[0]["ts_code"], "600000.SH", msg=repr(bad_fb))
            self.assertTrue(any("数量/剩余数量无效" in w for w in fb_warns), msg=repr(bad_fb))

        # R8 P1: 指定入账 / 股份认领 / 股份转入 若成交数量为 NaN/inf/--/负数，即使剩余数量有效(=100)也必须告警跳过，绝不借用剩余数量或取绝对值入股
        for xbiz in ("指定入账", "股份认领", "股份转入"):
            for bad_q in ("NaN", "inf", "--", "-100"):
                q_txs, _, q_warns, _ = parse_hualin_xls(_hl_a_tsv([
                    ('="20251021"', f'="{xbiz}"', '="600075"', '="新疆天业"', '0.000', bad_q, '100', '0.000', '0.000', '0', '0.00', '0.000', '0.000', '0.00', '0.00', '', '="G1"'),
                ]))
                self.assertEqual(q_txs, [], msg=f"{xbiz}/{bad_q}")
                self.assertTrue(any("成交数量无效" in w for w in q_warns), msg=f"{xbiz}/{bad_q}")


if __name__ == "__main__":
    unittest.main()
