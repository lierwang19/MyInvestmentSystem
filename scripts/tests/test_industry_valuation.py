# -*- coding: utf-8 -*-
"""Tests for industry valuation aggregation and percentile calculation."""
import unittest
import pandas as pd

from web.backend.services import industry_valuation as iv


class TestIndustryValuation(unittest.TestCase):
    def test_compute_window_stats_percentiles(self):
        # 1..100 均匀序列，当前值 20 -> P20 ≈ 20.8, P50 = 50.5, P80 ≈ 80.2, pct = 20%
        s = pd.Series(list(range(1, 100)) + [20], dtype=float)
        cur, p0, p10, p20, p50, p80, pct = iv._compute_window_stats(s)
        self.assertEqual(cur, 20.0)
        self.assertEqual(p0, 1.0)
        self.assertLess(p0, p10)
        self.assertLess(p10, p20)
        self.assertAlmostEqual(p50, 50.0, delta=1.0)
        self.assertLess(p20, p50)
        self.assertLess(p50, p80)
        self.assertGreaterEqual(pct, 19.0)
        self.assertLessEqual(pct, 22.0)

    def test_aggregate_chunk_ignores_non_positive_values(self):
        df = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "trade_date": "2026-11-24", "pb": 0.5, "pe_ttm": 5.0},
                {"ts_code": "000002.SZ", "trade_date": "2026-11-24", "pb": 0.7, "pe_ttm": -3.0},
                {"ts_code": "000003.SZ", "trade_date": "2026-11-24", "pb": -1.0, "pe_ttm": 9.0},
            ]
        )
        ind = pd.DataFrame(
            [
                {"ts_code": "000001.SZ", "l1": "银行", "l2": "全国性银行"},
                {"ts_code": "000002.SZ", "l1": "银行", "l2": "全国性银行"},
                {"ts_code": "000003.SZ", "l1": "银行", "l2": "全国性银行"},
            ]
        )
        parts = iv._aggregate_chunk(df, ind, {"全国性银行": "银行"})
        self.assertEqual(len(parts), 2)
        l2 = [p for p in parts if p["level"].iloc[0] == "l2"][0]
        # PB 有效值 [0.5, 0.7] -> median=0.6, count=2
        self.assertAlmostEqual(float(l2["pb_median"].iloc[0]), 0.6, places=4)
        self.assertEqual(int(l2["pb_count"].iloc[0]), 2)
        # PE 有效值 [5.0, 9.0] -> median=7.0, count=2
        self.assertAlmostEqual(float(l2["pe_median"].iloc[0]), 7.0, places=4)
        self.assertEqual(int(l2["pe_count"].iloc[0]), 2)

    def test_build_tdx_financial_panel_ttm_and_statutory_date(self):
        fin_df = pd.DataFrame(
            [
                {"ts_code": "600036.SH", "period_end": "2010-03-31", "announce_date": None, "bvps": 5.0, "parent_profit": 100.0, "report_shares": 100.0},
                {"ts_code": "600036.SH", "period_end": "2010-12-31", "announce_date": "2011-03-30", "bvps": 6.0, "parent_profit": 400.0, "report_shares": 100.0},
                {"ts_code": "600036.SH", "period_end": "2011-03-31", "announce_date": None, "bvps": 6.5, "parent_profit": 150.0, "report_shares": 100.0},
            ]
        )
        panel = iv._build_tdx_financial_panel(fin_df)
        row_q1 = panel[panel["eff_dt"] == pd.Timestamp("2011-04-30")].iloc[0]
        # TTM = 150 + 400 - 100 = 450; eps_ttm = 450 / 100 = 4.5
        self.assertAlmostEqual(float(row_q1["bvps"]), 6.5, places=4)
        self.assertAlmostEqual(float(row_q1["eps_ttm"]), 4.5, places=4)

    def test_ttm_blocks_lookahead_when_q1_precedes_annual_report(self):
        # 一季报 2011-04-20 披露，上年年报 2011-04-28 才披露 -> 2011-04-20 时不能提前用年报算 TTM
        fin_df = pd.DataFrame(
            [
                {"ts_code": "600000.SH", "period_end": "2010-03-31", "announce_date": "2010-04-25", "bvps": 5.0, "parent_profit": 100.0, "report_shares": 100.0},
                {"ts_code": "600000.SH", "period_end": "2010-12-31", "announce_date": "2011-04-28", "bvps": 6.0, "parent_profit": 400.0, "report_shares": 100.0},
                {"ts_code": "600000.SH", "period_end": "2011-03-31", "announce_date": "2011-04-20", "bvps": 6.2, "parent_profit": 120.0, "report_shares": 100.0},
            ]
        )
        panel = iv._build_tdx_financial_panel(fin_df)
        row_q1 = panel[panel["eff_dt"] == pd.Timestamp("2011-04-20")].iloc[0]
        self.assertTrue(pd.isna(row_q1["eps_ttm"]))
        # 2011-04-28 年报后披露时：不得倒退回 2010 年报 BVPS(6.0)，应保持一季报 BVPS(6.2) 并解锁一季报 TTM(420/100=4.2)
        row_ar_late = panel[panel["eff_dt"] == pd.Timestamp("2011-04-28")].iloc[0]
        self.assertAlmostEqual(float(row_ar_late["bvps"]), 6.2, places=4)
        self.assertAlmostEqual(float(row_ar_late["eps_ttm"]), 4.2, places=4)

    def test_invalid_new_financial_row_terminates_stale_positive_values(self):
        # 2010 年报正净资产正盈利，2011 一季报转为负净资产且亏损 -> 必须保留 NaN 行以终止旧正值
        fin_df = pd.DataFrame(
            [
                {"ts_code": "600001.SH", "period_end": "2010-12-31", "announce_date": "2011-03-20", "bvps": 5.0, "parent_profit": 200.0, "report_shares": 100.0},
                {"ts_code": "600001.SH", "period_end": "2011-03-31", "announce_date": "2011-04-20", "bvps": -1.0, "parent_profit": -50.0, "report_shares": 100.0},
            ]
        )
        panel = iv._build_tdx_financial_panel(fin_df)
        self.assertEqual(len(panel), 2)
        last = panel.iloc[-1]
        self.assertTrue(pd.isna(last["bvps"]))
        self.assertTrue(pd.isna(last["eps_ttm"]))

    def test_window_stats_returns_none_current_when_latest_day_missing(self):
        s = pd.Series([1.0, 2.0, 3.0, None], dtype=float)
        cur, p0, p10, p20, p50, p80, pct = iv._compute_window_stats(s)
        self.assertIsNone(cur)
        self.assertIsNone(pct)
        self.assertEqual(p0, 1.0)
        self.assertEqual(p50, 2.0)


if __name__ == "__main__":
    unittest.main()
