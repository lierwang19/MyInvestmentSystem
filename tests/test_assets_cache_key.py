import sqlite3
import unittest

import web.backend.api.assets as assets_api


class AssetsCacheKeyTest(unittest.TestCase):
    def test_cache_key_changes_when_transaction_date_edited_in_place(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE accounts (id TEXT, cash_balance REAL)")
        conn.execute("INSERT INTO accounts VALUES ('acc1', 10000.0)")
        conn.execute(
            "CREATE TABLE transactions (id INTEGER PRIMARY KEY, account_id TEXT, date TEXT, ts_code TEXT, amount REAL)"
        )
        conn.execute("INSERT INTO transactions VALUES (1, 'acc1', '2026-01-10', '600519.SH', 100)")
        conn.execute("CREATE TABLE holdings (account_id TEXT, ts_code TEXT, quantity REAL, cost REAL)")
        conn.execute("INSERT INTO holdings VALUES ('acc1', '600519.SH', 100, 1400.0)")
        conn.execute("CREATE TABLE capital_flows (id INTEGER PRIMARY KEY, account_id TEXT, flow_date TEXT, amount REAL)")

        k1 = assets_api._reconstruct_cache_key(conn, "acc1", 365)

        # 仅修改已有交易的日期（ID、笔数、现金、持仓数量均不变）
        conn.execute("UPDATE transactions SET date = '2026-02-15' WHERE id = 1")
        k2 = assets_api._reconstruct_cache_key(conn, "acc1", 365)

        self.assertNotEqual(k1, k2)
        conn.close()


if __name__ == "__main__":
    unittest.main()
