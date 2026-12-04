import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from scripts.etl.build_stock_rps import _load_cat15_ratios, build_rps
import web.backend.api.market_kline as kline_api


class StockRpsPipelineTest(unittest.TestCase):
    def test_load_cat15_ratios_parses_real_entries_schema(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "cat15.json"
            cfg.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entries": {
                            "000430.SZ|2025-12-29": {
                                "ts_code": "000430.SZ",
                                "event_date": "2025-12-29",
                                "price_ratio": "0.8696",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ratios = _load_cat15_ratios(cfg)
            self.assertAlmostEqual(ratios[("000430.SZ", "2025-12-29")], 0.8696, places=4)

    def test_build_rps_and_api_endpoint_with_listing_filter_and_split_adjustment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "market.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
            conn.execute("CREATE TABLE records (source TEXT, ts_code TEXT, payload TEXT)")

            # Generate 260 trading days (indices 0..259)
            # 600001.SH: steady strong uptrend (+1% per day -> highest RPS = 100.0)
            # 600002.SH: flat (+0% per day, with a 10-for-10 split on day 255 -> still flat ~50.0)
            # 000001.SZ: steady downtrend (-0.3% per day -> lowest RPS = 0.0)
            # 600999.SH: newly listed stock (only 100 bars -> excluded by BARSCOUNT > 250)
            dates = [f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(260)]
            rows = []
            for i, dt in enumerate(dates):
                rows.append(("600001.SH", dt, round(10.0 * (1.01 ** i), 4)))
                c2 = 10.0 if i < 255 else 5.0  # 10送10 除权后腰斩，前复权应保持平稳
                rows.append(("600002.SH", dt, c2))
                rows.append(("000001.SZ", dt, round(20.0 * (0.997 ** i), 4)))
                if i >= 160:
                    rows.append(("600999.SH", dt, round(10.0 * (1.05 ** (i - 160)), 4)))

            conn.executemany("INSERT INTO market_raw_daily VALUES (?, ?, ?)", rows)
            conn.execute(
                "INSERT INTO records VALUES ('gbbq', '600002.SH', ?)",
                (json.dumps({"event_date": dates[255], "category": 1, "value1": 0, "value2": 0, "value3": 10.0, "value4": 0}),),
            )
            conn.commit()
            conn.close()

            stats = build_rps(db_path=db_path)
            self.assertGreater(stats["rows_written"], 0)

            ro = sqlite3.connect(str(db_path))
            ro.row_factory = sqlite3.Row

            @contextmanager
            def fake_market_db():
                yield ro

            with patch.object(kline_api, "get_market_db", fake_market_db):
                r_strong = kline_api.get_stock_rps("600001.SH", days=100)
                r_flat = kline_api.get_stock_rps("600002.SH", days=100)
                r_weak = kline_api.get_stock_rps("000001.SZ", days=100)
                r_new = kline_api.get_stock_rps("600999.SH", days=100)

            # New stock (< 250 bars) must be excluded
            self.assertEqual(r_new["data"], [])

            # Eligible stocks have 10 rows (indices 250..259)
            self.assertEqual(len(r_strong["data"]), 10)
            last_s = r_strong["data"][-1]
            last_f = r_flat["data"][-1]
            last_w = r_weak["data"][-1]

            for field in ("rps_10", "rps_20", "rps_50", "rps_120", "rps_250"):
                self.assertEqual(last_s[field], 100.0)
                self.assertEqual(last_f[field], 50.0)
                self.assertEqual(last_w[field], 0.0)

            ro.close()


if __name__ == "__main__":
    unittest.main()
