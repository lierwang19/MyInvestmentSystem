import json
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import operations.data_center_worker as worker
import scripts.tools.tdx_observation as tdx_obs


def _seed_market_db(path: Path, dates_with_counts: dict[str, int]):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE market_raw_daily("
        "ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, "
        "volume REAL, amount REAL, source TEXT, priority INTEGER, PRIMARY KEY(ts_code, trade_date))"
    )
    conn.execute("CREATE INDEX market_raw_date ON market_raw_daily(trade_date)")
    for d, cnt in dates_with_counts.items():
        rows = [(f"{i:06d}.SZ", d, 10.0, 11.0, 9.0, 10.5, 1000, 10000.0, "official", 30) for i in range(cnt)]
        conn.executemany("INSERT INTO market_raw_daily VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


class OfficialSmartSyncTest(unittest.TestCase):
    def _config(self):
        return {
            "start_date": "2026-10-27",
            "official_root": "data/tdx_local",
            "calendar": "config/tdx_trading_calendar.json",
        }

    def test_plan_starts_from_market_db_max_date_instead_of_hardcoded_start(self):
        real_cal = (Path(__file__).resolve().parents[1] / "config/tdx_trading_calendar.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir(parents=True)
            (root / "config/tdx_trading_calendar.json").write_text(real_cal, encoding="utf-8")
            _seed_market_db(root / "data/market.db", {"2026-12-04": 1200})

            with patch.object(tdx_obs, "PROJECT", root):
                result = tdx_obs.plan(self._config(), "official", date(2026, 12, 8))

            self.assertEqual(result["dates"], ["20261204", "20261207", "20261208"])

    def test_plan_only_targets_day_when_market_db_already_at_day(self):
        real_cal = (Path(__file__).resolve().parents[1] / "config/tdx_trading_calendar.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir(parents=True)
            (root / "config/tdx_trading_calendar.json").write_text(real_cal, encoding="utf-8")
            _seed_market_db(root / "data/market.db", {"2026-12-08": 1200})

            with patch.object(tdx_obs, "PROJECT", root):
                result = tdx_obs.plan(self._config(), "official", date(2026, 12, 8))

            self.assertEqual(result["dates"], ["20261208"])

    def test_plan_falls_back_to_config_start_when_market_db_absent(self):
        real_cal = (Path(__file__).resolve().parents[1] / "config/tdx_trading_calendar.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir(parents=True)
            (root / "config/tdx_trading_calendar.json").write_text(real_cal, encoding="utf-8")

            with patch.object(tdx_obs, "PROJECT", root):
                result = tdx_obs.plan(self._config(), "official", date(2026, 11, 3))

            self.assertEqual(result["dates"][0], "20261027")
            self.assertEqual(result["dates"][-1], "20261103")

    def test_execute_official_skips_when_market_db_already_up_to_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_market_db(root / "data/market.db", {"2026-12-08": 1500})

            with (
                patch.object(worker, "ROOT", root),
                patch.object(worker, "ensure_backup", MagicMock()),
                patch.object(worker, "_launch_tdx_runtime") as mock_launch,
            ):
                res = worker.execute({"kind": "official", "target_day": "2026-12-08"})

            mock_launch.assert_not_called()
            self.assertTrue(res["already_up_to_date"])
            self.assertEqual(res["as_of"], "2026-12-08")
            self.assertEqual(res["rows"], 1500)
            self.assertIn("已是最新交易日", res["message"])

    def test_execute_official_force_still_runs_even_when_up_to_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_market_db(root / "data/market.db", {"2026-12-08": 1500})
            fake_proc = MagicMock(returncode=0)

            with (
                patch.object(worker, "ROOT", root),
                patch.object(worker, "ensure_backup", MagicMock()),
                patch.object(worker, "_launch_tdx_runtime", return_value=("v1", fake_proc)) as mock_launch,
                patch.object(worker, "publish", return_value={"as_of": "2026-12-08", "rows": 1500}) as mock_pub,
            ):
                res = worker.execute({"kind": "official", "target_day": "2026-12-08", "force": True})

            mock_launch.assert_called_once()
            self.assertIn("--full-backfill", mock_launch.call_args.args[1])
            mock_pub.assert_called_once()
            self.assertFalse(res.get("already_up_to_date", False))

    def test_legacy_daily_price_only_does_not_suppress_raw_collection(self):
        """Legacy adjusted daily_price must NEVER satisfy raw market_raw_daily completeness."""
        real_cal = (Path(__file__).resolve().parents[1] / "config/tdx_trading_calendar.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir(parents=True)
            (root / "config/tdx_trading_calendar.json").write_text(real_cal, encoding="utf-8")
            mdb = root / "data/market.db"
            mdb.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(mdb)
            conn.execute("CREATE TABLE market_raw_daily(ts_code TEXT, trade_date TEXT)")
            conn.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT)")
            conn.executemany("INSERT INTO daily_price VALUES(?,?)", [(f"{i:06d}.SZ", "2026-12-08") for i in range(1500)])
            conn.commit()
            conn.close()

            with patch.object(tdx_obs, "PROJECT", root):
                self.assertIsNone(tdx_obs._production_market_max_date(root))
                planned = tdx_obs.plan(self._config(), "official", date(2026, 11, 3))
            self.assertEqual(planned["dates"][0], "20261027")

            self.assertIsNone(worker._production_market_day_status(root, "2026-12-08"))

    def test_partial_rows_below_threshold_do_not_skip_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_market_db(root / "data/market.db", {"2026-12-08": 500})
            fake_proc = MagicMock(returncode=0)

            with (
                patch.object(worker, "ROOT", root),
                patch.object(worker, "ensure_backup", MagicMock()),
                patch.object(worker, "_launch_tdx_runtime", return_value=("v1", fake_proc)) as mock_launch,
                patch.object(worker, "publish", return_value={"as_of": "2026-12-08", "rows": 5500}),
            ):
                res = worker.execute({"kind": "official", "target_day": "2026-12-08"})

            mock_launch.assert_called_once()
            self.assertFalse(res.get("already_up_to_date", False))

    def test_plan_full_backfill_ignores_market_db_watermark(self):
        real_cal = (Path(__file__).resolve().parents[1] / "config/tdx_trading_calendar.json").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir(parents=True)
            (root / "config/tdx_trading_calendar.json").write_text(real_cal, encoding="utf-8")
            _seed_market_db(root / "data/market.db", {"2026-11-03": 1500})

            with patch.object(tdx_obs, "PROJECT", root):
                normal = tdx_obs.plan(self._config(), "official", date(2026, 11, 3), full_backfill=False)
                full = tdx_obs.plan(self._config(), "official", date(2026, 11, 3), full_backfill=True)

            self.assertEqual(normal["dates"], ["20261103"])
            self.assertEqual(full["dates"][0], "20261027")
            self.assertEqual(full["dates"][-1], "20261103")


if __name__ == "__main__":
    unittest.main()
