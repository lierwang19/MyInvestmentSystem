import json
import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import web.backend.api.market_kline as kline_api


def _make_val_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
    conn.executemany(
        "INSERT INTO market_raw_daily VALUES (?, ?, ?)",
        [
            ("600894.SH", "2003-10-24", 4.90),
            ("600894.SH", "2004-06-01", 2.45),  # 10送10 除权后价格腰斩
            ("600894.SH", "2026-11-23", 10.34),
        ],
    )
    conn.execute(
        """
        CREATE TABLE tdx_financial_history (
            ts_code TEXT, period_end TEXT, announce_date TEXT,
            bvps REAL, parent_equity REAL, parent_profit REAL, report_shares REAL
        )
        """
    )
    conn.executemany(
        "INSERT INTO tdx_financial_history VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            ("600894.SH", "2003-09-30", "2003-10-22", 2.45, 2.45e8, 5e7, 1e8),
            ("600894.SH", "2026-09-30", "2026-10-28", 10.34, 8.6e9, 6e8, 8.3e8),
        ],
    )
    conn.execute("CREATE TABLE records (source TEXT, ts_code TEXT, payload TEXT)")
    conn.executemany(
        "INSERT INTO records VALUES (?, ?, ?)",
        [
            ("gbbq", "600894.SH", json.dumps({"event_date": "2003-01-01", "category": 5, "value4": 10000.0})),
            ("gbbq", "600894.SH", json.dumps({"event_date": "2004-05-20", "category": 5, "value4": 20000.0})),
        ],
    )
    conn.execute("CREATE TABLE market_valuation (ts_code TEXT, trade_date TEXT, pb REAL, pe_ttm REAL, close REAL)")
    conn.execute("INSERT INTO market_valuation VALUES ('600894.SH', '2026-11-23', 1.005, 14.2, 10.34)")
    return conn


class StockValuationFullHistoryTest(unittest.TestCase):
    def test_computes_full_tdx_history_with_split_adjustment_and_canonical_override(self):
        conn = _make_val_db()

        @contextmanager
        def fake_market_db():
            yield conn

        with patch.object(kline_api, "get_market_db", fake_market_db):
            res = kline_api.get_stock_valuation("600894.SH", days=10000)

        self.assertEqual(res["status"], "success")
        self.assertEqual(res["metadata"]["source"], "tdx_canonical_full")
        self.assertEqual([d["date"] for d in res["data"]], ["2003-10-24", "2004-06-01", "2026-11-23"])
        # 2003-10-24: close 4.90 / bvps 2.45 = 2.0
        self.assertAlmostEqual(res["data"][0]["pb"], 2.0, places=3)
        # 2004-06-01: 送股翻倍后 bvps 折半为 1.225，close 2.45 / 1.225 = 2.0（平滑无跳变）
        self.assertAlmostEqual(res["data"][1]["pb"], 2.0, places=3)
        # 2026-11-23: 优先采用 market_valuation 正式值
        self.assertAlmostEqual(res["data"][2]["pb"], 1.005, places=3)
        conn.close()

    def test_stale_gbbq_event_before_period_end_does_not_override_report_shares(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
        conn.execute("INSERT INTO market_raw_daily VALUES ('600000.SH', '2026-11-01', 10.0)")
        conn.execute(
            """
            CREATE TABLE tdx_financial_history (
                ts_code TEXT, period_end TEXT, announce_date TEXT,
                bvps REAL, parent_equity REAL, parent_profit REAL, report_shares REAL
            )
            """
        )
        conn.execute(
            "INSERT INTO tdx_financial_history VALUES ('600000.SH', '2025-12-31', '2026-03-01', 5.0, 1e9, 1e8, 2e8)"
        )
        conn.execute("CREATE TABLE records (source TEXT, ts_code TEXT, payload TEXT)")
        # 旧股本事件（2020-01-01, 1亿股）早于 2025-12-31 财报（2亿股），不应覆盖较新财报股数
        conn.execute(
            "INSERT INTO records VALUES ('gbbq', '600000.SH', ?)",
            (json.dumps({"event_date": "2020-01-01", "category": 5, "value4": 10000.0}),),
        )

        rows = kline_api._compute_tdx_valuation_history(conn, "600000.SH", 252)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["pb"], 2.0, places=3)
        self.assertAlmostEqual(rows[0]["pe"], 20.0, places=3)
        conn.close()


if __name__ == "__main__":
    unittest.main()
