import json
import sqlite3
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import web.backend.api.market as market_api


def _make_unified_db(with_backfill: bool = True):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE market_monthly (
            id INTEGER PRIMARY KEY,
            year_month TEXT,
            total_mv_high REAL,
            total_mv_low REAL,
            pb_high REAL,
            pb_low REAL,
            pb_close REAL,
            net_assets REAL
        )
        """
    )
    conn.execute("INSERT INTO market_monthly VALUES (1, '2020-03', 53.09, 53.09, 1.475, 1.475, 1.475, 36.0)")

    if with_backfill:
        conn.execute(
            """
            CREATE TABLE csindex_history_monthly (
                year_month TEXT PRIMARY KEY,
                total_mv_high REAL,
                total_mv_low REAL,
                pb_high REAL,
                pb_low REAL,
                pb_close REAL,
                net_assets REAL
            )
            """
        )
        conn.execute("INSERT INTO csindex_history_monthly VALUES ('2003-10', 1.20, 1.10, 2.50, 2.40, 2.45, 0.50)")
        conn.execute("INSERT INTO csindex_history_monthly VALUES ('2003-11', 3.16, 2.95, 2.78, 2.62, 2.68, 1.18)")
        conn.execute("INSERT INTO csindex_history_monthly VALUES ('2014-01', 23.10, 21.80, 1.68, 1.59, 1.65, 13.50)")
        conn.execute("INSERT INTO csindex_history_monthly VALUES ('2026-10', 99.10, 95.20, 1.66, 1.58, 1.61, 62.10)")

        conn.execute("CREATE TABLE csindex_official_pb (trade_date TEXT PRIMARY KEY, pb REAL)")
        conn.execute("INSERT INTO csindex_official_pb VALUES ('2014-01-02', 1.70)")
        conn.execute("INSERT INTO csindex_official_pb VALUES ('2014-01-30', 1.69)")
        conn.execute("INSERT INTO csindex_official_pb VALUES ('2026-10-30', 1.62)")
        conn.execute("INSERT INTO csindex_official_pb VALUES ('2026-11-23', 1.54)")

    conn.execute("CREATE TABLE market_aggregate_current (trade_date TEXT PRIMARY KEY, run_id INTEGER)")
    conn.execute(
        """
        CREATE TABLE market_aggregate_run (
            id INTEGER PRIMARY KEY,
            trade_date TEXT,
            status TEXT,
            payload TEXT
        )
        """
    )
    runs = [
        (1, "2026-11-04", "blocked", {"method": "a-share-common-equity-pb-v3-with-csindex", "pb": None, "signal_usable": False}),
        (2, "2026-11-20", "warning", {
            "method": "a-share-common-equity-pb-v3-with-csindex",
            "pb": 1.6233,
            "signal_usable": True,
            "all_market": {"market_value": "95690000000000", "parent_equity": "58950000000000"},
            "csindex": {
                "pb": 1.5293,
                "all_market": {"market_value": "95560000000000", "parent_equity": "62490000000000"},
            },
        }),
        (3, "2026-11-23", "warning", {
            "method": "a-share-common-equity-pb-v3-with-csindex",
            "pb": 1.6397,
            "signal_usable": True,
            "all_market": {"market_value": "96660000000000", "parent_equity": "58950000000000"},
            "csindex": {
                "pb": 1.5448,
                "all_market": {"market_value": "96540000000000", "parent_equity": "62490000000000"},
            },
        }),
    ]
    for rid, td, st, payload in runs:
        conn.execute("INSERT INTO market_aggregate_run VALUES (?, ?, ?, ?)", (rid, td, st, json.dumps(payload)))
        conn.execute("INSERT INTO market_aggregate_current VALUES (?, ?)", (td, rid))
    return conn


class MarketMonthlyHistoryTest(unittest.TestCase):
    def setUp(self):
        with market_api._MONTHLY_HISTORY_CACHE_LOCK:
            market_api._MONTHLY_HISTORY_CACHE.clear()

    def tearDown(self):
        with market_api._MONTHLY_HISTORY_CACHE_LOCK:
            market_api._MONTHLY_HISTORY_CACHE.clear()

    def test_uses_unified_csindex_backfill_plus_official_pb(self):
        conn = _make_unified_db(with_backfill=True)

        @contextmanager
        def fake_market_db():
            yield conn

        with patch.object(market_api, "get_market_db", fake_market_db):
            res = market_api.get_monthly_history(years=0)

        self.assertEqual(res["status"], "success")
        self.assertEqual(res["caliber_split_month"], "2014-01")
        self.assertEqual([d["year_month"] for d in res["data"]], ["2003-11", "2014-01", "2026-10", "2026-11"])
        self.assertEqual(res["data"][0]["caliber"], "csindex_backfill")
        self.assertEqual(res["data"][1]["caliber"], "csindex_official")
        self.assertEqual(res["data"][1]["pb_high"], 1.70)
        self.assertEqual(res["data"][1]["pb_close"], 1.69)
        nov = res["data"][-1]
        self.assertEqual(nov["caliber"], "csindex_official")
        self.assertEqual(nov["total_mv_high"], 96.54)
        self.assertEqual(nov["net_assets"], 62.49)
        self.assertEqual(nov["pb_close"], 1.54)
        conn.close()

    def test_falls_back_to_legacy_when_backfill_absent(self):
        conn = _make_unified_db(with_backfill=False)

        @contextmanager
        def fake_market_db():
            yield conn

        with patch.object(market_api, "get_market_db", fake_market_db):
            res = market_api.get_monthly_history(years=0)

        self.assertEqual([d["year_month"] for d in res["data"]], ["2020-03", "2026-11"])
        self.assertEqual(res["data"][0]["caliber"], "legacy_monthly")
        conn.close()


if __name__ == "__main__":
    unittest.main()
