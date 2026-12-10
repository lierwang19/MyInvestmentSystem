import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import web.backend.database as db_module
from web.backend.api.system import get_system_status


def _make_market_conn(with_canonical: bool = True):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE daily_price (trade_date TEXT)")
    conn.execute("INSERT INTO daily_price VALUES ('2026-10-28')")
    if with_canonical:
        conn.execute("CREATE TABLE market_raw_daily (trade_date TEXT)")
        conn.execute("INSERT INTO market_raw_daily VALUES ('2026-11-23')")
        conn.execute("CREATE TABLE market_valuation (trade_date TEXT)")
        conn.execute("INSERT INTO market_valuation VALUES ('2026-11-22')")
    return conn


class SystemStatusDatesTest(unittest.TestCase):
    def test_prefers_canonical_tdx_tables(self):
        conn = _make_market_conn(with_canonical=True)

        @contextmanager
        def fake_market_db():
            yield conn

        with patch.object(db_module, "get_market_db", fake_market_db):
            status = get_system_status()
        self.assertEqual(status["db_date"], "2026-11-23")
        self.assertEqual(status["data_date"], "2026-11-22")
        conn.close()

    def test_falls_back_when_canonical_tables_missing(self):
        conn = _make_market_conn(with_canonical=False)

        @contextmanager
        def fake_market_db():
            yield conn

        with patch.object(db_module, "get_market_db", fake_market_db):
            status = get_system_status()
        self.assertEqual(status["db_date"], "2026-10-28")
        conn.close()


if __name__ == "__main__":
    unittest.main()
