import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from scripts.etl.import_tdx_day_to_db import _assert_not_production_market_db, connect_db
from scripts.etl.windows_industry_pull import _validate_windows_host, load_windows_pull_config
from web.backend.api.system import _normalize_restore_member_name
from web.backend.database import init_reference_db, migrate_legacy_reference_tables
from web.backend.security import validate_strict_admin_token


class Wave1SecurityAndDataGuardsTests(unittest.TestCase):
    def test_strict_admin_token_fails_closed_even_in_single_user_mode(self):
        with patch.dict(
            os.environ,
            {"SINGLE_USER_MODE": "true", "ADMIN_TOKEN": "", "ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS": ""},
            clear=False,
        ):
            with self.assertRaises(HTTPException) as ctx:
                validate_strict_admin_token(None)
            self.assertEqual(ctx.exception.status_code, 503)

        with patch.dict(
            os.environ,
            {"SINGLE_USER_MODE": "true", "ADMIN_TOKEN": "s3cr3t", "ALLOW_UNAUTHENTICATED_PRIVILEGED_OPS": ""},
            clear=False,
        ):
            with self.assertRaises(HTTPException) as ctx:
                validate_strict_admin_token("wrong")
            self.assertEqual(ctx.exception.status_code, 401)
            validate_strict_admin_token("s3cr3t")

    def test_restore_whitelist_blocks_host_config_and_ssh_host_validation(self):
        self.assertEqual(_normalize_restore_member_name("user_data.db"), "data/user_data.db")
        self.assertEqual(_normalize_restore_member_name("config/scoring.yaml"), "config/scoring.yaml")
        self.assertIsNone(_normalize_restore_member_name("config/industry_sync.json"))
        self.assertIsNone(_normalize_restore_member_name("config/tdx_production.json"))
        self.assertIsNone(_normalize_restore_member_name("../.env"))

        self.assertEqual(_validate_windows_host("windows"), "windows")
        with self.assertRaises(ValueError):
            _validate_windows_host("-oProxyCommand=id")
        with self.assertRaises(ValueError):
            _validate_windows_host("evil.example.com")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "industry_sync.json").write_text('{"windows_host": "-oProxyCommand=id"}', encoding="utf-8")
            loaded = load_windows_pull_config(tmp)
            self.assertEqual(loaded["windows_host"], "windows")

    def test_reference_db_migration_all_key_schemas_and_ipo_id_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_db = os.path.join(tmp, "user_data.db")
            ref_db = os.path.join(tmp, "reference_data.db")
            init_reference_db(ref_db)

            # 目标库已有 id=1 的不同业务键记录
            rcon = sqlite3.connect(ref_db)
            rcon.execute(
                "INSERT INTO ipo_calendar (id, ts_code, name, market, subscribe_date) VALUES (1, '000001.SZ', '已有股', 'SZ', '2026-11-20')"
            )
            rcon.commit()
            rcon.close()

            # 源库包含真实列名的 fx_rates / industry_valuation_daily / industry_valuation_summary / ipo_calendar
            ucon = sqlite3.connect(user_db)
            ucon.execute(
                """
                CREATE TABLE fx_rates (
                    trade_date TEXT NOT NULL,
                    pair TEXT NOT NULL DEFAULT 'HKDCNY',
                    mid_rate REAL NOT NULL,
                    PRIMARY KEY (trade_date, pair)
                )
                """
            )
            ucon.execute("INSERT INTO fx_rates (trade_date, pair, mid_rate) VALUES ('2026-11-25', 'HKDCNY', 0.85)")
            ucon.execute(
                """
                CREATE TABLE industry_valuation_daily (
                    trade_date TEXT NOT NULL,
                    level TEXT NOT NULL,
                    industry TEXT NOT NULL,
                    parent_l1 TEXT NOT NULL DEFAULT '',
                    pb_median REAL,
                    PRIMARY KEY (level, industry, trade_date)
                )
                """
            )
            ucon.execute(
                "INSERT INTO industry_valuation_daily (trade_date, level, industry, parent_l1, pb_median) VALUES ('2026-11-25', 'L1', '银行', '', 0.65)"
            )
            ucon.execute(
                """
                CREATE TABLE industry_valuation_summary (
                    level TEXT NOT NULL,
                    industry TEXT NOT NULL,
                    parent_l1 TEXT NOT NULL DEFAULT '',
                    window_years INTEGER NOT NULL,
                    asof_date TEXT NOT NULL,
                    PRIMARY KEY (level, industry, window_years)
                )
                """
            )
            ucon.execute(
                "INSERT INTO industry_valuation_summary (level, industry, parent_l1, window_years, asof_date) VALUES ('L1', '银行', '', 10, '2026-11-25')"
            )
            ucon.execute(
                """
                CREATE TABLE ipo_calendar (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    market TEXT NOT NULL,
                    subscribe_date TEXT NOT NULL,
                    UNIQUE(ts_code, subscribe_date)
                )
                """
            )
            ucon.execute(
                "INSERT INTO ipo_calendar (id, ts_code, name, market, subscribe_date) VALUES (1, '301999.SZ', '新股A', 'SZ', '2026-11-26')"
            )
            ucon.commit()
            ucon.close()

            res = migrate_legacy_reference_tables(user_db_path=user_db, ref_db_path=ref_db, drop_old=True)
            self.assertEqual(res["fx_rates"]["verified_keys"], 1)
            self.assertEqual(res["industry_valuation_daily"]["verified_keys"], 1)
            self.assertEqual(res["industry_valuation_summary"]["verified_keys"], 1)
            self.assertEqual(res["ipo_calendar"]["verified_keys"], 1)

            rcon = sqlite3.connect(ref_db)
            rows = rcon.execute("SELECT ts_code, subscribe_date FROM ipo_calendar ORDER BY ts_code").fetchall()
            rcon.close()
            self.assertEqual(rows, [("000001.SZ", "2026-11-20"), ("301999.SZ", "2026-11-26")])

    def test_reference_db_migration_aborts_on_same_key_different_value_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_db = os.path.join(tmp, "user_data.db")
            ref_db = os.path.join(tmp, "reference_data.db")
            init_reference_db(ref_db)

            rcon = sqlite3.connect(ref_db)
            rcon.execute(
                "INSERT INTO fx_rates (trade_date, pair, mid_rate) VALUES ('2026-11-25', 'HKDCNY', 0.85)"
            )
            rcon.commit()
            rcon.close()

            ucon = sqlite3.connect(user_db)
            ucon.execute(
                "CREATE TABLE fx_rates (trade_date TEXT NOT NULL, pair TEXT NOT NULL, mid_rate REAL NOT NULL)"
            )
            ucon.execute(
                "INSERT INTO fx_rates (trade_date, pair, mid_rate) VALUES ('2026-11-25', 'HKDCNY', 0.91)"
            )
            ucon.commit()
            ucon.close()

            with self.assertRaises(RuntimeError):
                migrate_legacy_reference_tables(user_db_path=user_db, ref_db_path=ref_db, drop_old=True)

            # 同键异值冲突时源表必须保留，不静默丢弃
            ucon = sqlite3.connect(user_db)
            cnt = ucon.execute("SELECT COUNT(*) FROM fx_rates").fetchone()[0]
            ucon.close()
            self.assertEqual(cnt, 1)

    def test_legacy_day_importer_blocks_production_market_db_at_connect_db(self):
        root = Path(__file__).resolve().parents[1]
        with self.assertRaises(ValueError):
            _assert_not_production_market_db(root / "data" / "market.db")
        with self.assertRaises(ValueError):
            connect_db(str(root / "data" / "market.db"))
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect_db(str(Path(tmp) / "staging_market.db"))
            conn.close()


if __name__ == "__main__":
    unittest.main()
