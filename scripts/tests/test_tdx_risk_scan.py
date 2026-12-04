# -*- coding: utf-8 -*-
"""Tdx + CSDC full-market risk scan tests (no Tushare/AkShare required)."""
from pathlib import Path
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
from unittest.mock import patch

from scripts.etl import etl_financials as ef
from web.backend.api import risk as risk_api


def _build_gpcw_zip(zip_path: Path, period: str, stock_values: dict[str, dict[int, float]]) -> None:
    nf = 320
    width = nf * 4
    count = len(stock_values)
    blob = bytearray(struct.pack("<hIHIII", 1, int(period), count, 0, width, 0))
    data_start = 20 + count * 11
    codes = list(stock_values.keys())
    for idx, code6 in enumerate(codes):
        blob.extend(struct.pack("<6scI", code6.encode("ascii"), b"\0", data_start + idx * width))
    for code6 in codes:
        vals = [0.0] * nf
        for col1, val in stock_values[code6].items():
            vals[col1 - 1] = float(val)
        blob.extend(struct.pack(f"<{nf}f", *vals))
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"gpcw{period}.dat", bytes(blob))
    zip_path.write_bytes(buf.getvalue())


def _setup_tdx_fixture(tmp_path: Path, active_padding: int = 4000):
    base_csv = tmp_path / "base.csv"
    base_csv.write_text(
        "ts_code,name,tdx_l1\n"
        "600000.SH,正常银行,银行\n"
        "600001.SH,商誉双高,建筑\n"
        "600002.SH,质押戴帽,化工\n"
        "600099.SH,退市老股,其他\n",
        encoding="utf-8",
    )

    tdx_dir = tmp_path / "tdx_local"
    rel_zip = "raw/financial/20260930/pkg.zip"
    _build_gpcw_zip(
        tdx_dir / rel_zip,
        "20260930",
        {
            "600000": {40: 1000.0, 63: 400.0, 33: 50.0, 35: 50.0, 314: 261030},
            "600001": {40: 1000.0, 63: 800.0, 33: 100.0, 35: 250.0, 314: 261030},
            "600002": {40: 1000.0, 63: 300.0, 33: 10.0, 35: 0.0, 314: 261030},
            "601234": {40: 1000.0, 63: 500.0, 33: 20.0, 35: 0.0, 314: 261030},
        },
    )
    cat = sqlite3.connect(tdx_dir / "catalog.sqlite")
    cat.execute("CREATE TABLE downloads (source TEXT, source_key TEXT, sha256 TEXT, local_path TEXT)")
    cat.execute("CREATE TABLE current_downloads (source TEXT, source_key TEXT, sha256 TEXT)")
    cat.execute("INSERT INTO downloads VALUES ('financial', '20260930', 'sha1', ?)", (rel_zip,))
    cat.execute("INSERT INTO current_downloads VALUES ('financial', '20260930', 'sha1')")
    cat.commit()
    cat.close()

    market_db = tmp_path / "market.db"
    mdb = sqlite3.connect(market_db)
    mdb.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
    mdb.execute(
        "CREATE TABLE records (source TEXT, source_key TEXT, record_key TEXT, "
        "ts_code TEXT, effective_date TEXT, payload TEXT)"
    )
    daily_rows = [
        ("600000.SH", "2026-11-24", 10.0),
        ("600001.SH", "2026-11-24", 10.0),
        ("600002.SH", "2026-11-24", 10.0),
        ("601234.SH", "2026-11-24", 10.0),
    ]
    for idx in range(active_padding):
        daily_rows.append((f"60{2000 + idx:04d}.SH", "2026-11-24", 10.0))
    mdb.executemany("INSERT INTO market_raw_daily VALUES (?, ?, ?)", daily_rows)
    mdb.executemany(
        "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("daily", "20261124", "1", "600000.SH", "2026-11-24", json.dumps({"name": "正常银行"})),
            ("daily", "20261124", "2", "600001.SH", "2026-11-24", json.dumps({"name": "商誉双高"})),
            ("daily", "20261124", "3", "600002.SH", "2026-11-24", json.dumps({"name": "*ST戴帽"})),
            ("daily", "20261124", "4", "601234.SH", "2026-11-24", json.dumps({"name": "新股甲"})),
        ],
    )
    mdb.commit()
    mdb.close()

    user_db = tmp_path / "user_data.db"
    udb = sqlite3.connect(user_db)
    udb.execute(
        "CREATE TABLE stock_industry (ts_code TEXT PRIMARY KEY, name TEXT, tdx_l1 TEXT, anchor_industry TEXT)"
    )
    udb.execute("INSERT INTO stock_industry VALUES ('601234.SH', '新股甲', '半导体', '半导体')")
    udb.commit()
    udb.close()

    cache_path = tmp_path / "csdc-pledge-cache.json"
    return base_csv, user_db, market_db, tdx_dir, cache_path


class TdxRiskScanTests(unittest.TestCase):
    def test_incomplete_pledge_pages_preserve_cache_and_do_not_report_online_success(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "pledge.json"
            saved = {"fetched_date": "2026-11-20", "trade_date": "2026-11-20",
                     "ratios": {"600002.SH": 42.0}}
            cache.write_text(json.dumps(saved), encoding="utf-8")

            def response(url, timeout=12):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                if query["pageSize"] == ["1"]:
                    return {"result": {"data": [{"TRADE_DATE": "2026-11-20"}]}}
                rows = [{"SECURITY_CODE": f"{600000 + i:06d}", "TRADE_DATE": "2026-11-20", "PLEDGE_RATIO": 4}
                        for i in range(500)] if query["pageNumber"] == ["1"] else []
                return {"result": {"pages": 2, "count": 1000, "data": rows}}

            with patch.object(ef, "_http_get_json", side_effect=response):
                ratios, _, source, warnings = ef.fetch_csdc_pledge_map(cache, Path(td) / "user.db")
            self.assertNotEqual(source, "csdc_online")
            self.assertTrue(warnings)
            self.assertEqual(ratios, saved["ratios"])
            self.assertEqual(json.loads(cache.read_text()), saved)

    def test_missing_gpcw_fields_are_unknown_and_delisting_name_is_detected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "financial.zip"
            _build_gpcw_zip(path, "20260930", {"600001": {
                33: float("nan"), 35: float("nan"), 40: 100, 63: 60, 314: 261030,
            }})
            with zipfile.ZipFile(path) as archive:
                rows = ef._parse_gpcw_risk_blob(archive.read("gpcw20260930.dat"), "20260930", "2026-11-24")
            self.assertIsNone(rows["600001.SH"]["goodwill_intangibles_pct"])
            self.assertTrue(ef.is_st_name("萃华退"))

    def test_risk_scan_rejects_market_database_as_write_target(self):
        with tempfile.TemporaryDirectory() as td:
            market = Path(td) / "market.db"
            sqlite3.connect(market).close()
            before = market.read_bytes()
            with self.assertRaisesRegex(ValueError, "market.db"):
                ef.run_etl(base_path=str(Path(td) / "missing.csv"), user_db_path=str(market), market_db_path=str(market),
                           tdx_local_dir=str(Path(td) / "tdx"), pledge_cache_path=str(Path(td) / "cache.json"))
            self.assertEqual(market.read_bytes(), before)
            alias = Path(td) / "cache-alias.json"
            alias.symlink_to(market)
            for cache_path in (market, alias):
                with self.subTest(cache=str(cache_path)), self.assertRaisesRegex(ValueError, "market.db"):
                    ef.run_etl(base_path=str(Path(td) / "missing.csv"), user_db_path=str(Path(td) / "user.db"),
                               market_db_path=str(market), pledge_cache_path=str(cache_path))
                self.assertEqual(market.read_bytes(), before)

    def test_scan_lock_is_shared_between_module_names_and_released_after_errors(self):
        import etl_financials as alias
        with tempfile.TemporaryDirectory() as td:
            user = Path(td) / "user_data.db"
            with ef._risk_scan_lock(user), patch.object(alias, "_run_etl_unlocked") as run:
                with self.assertRaises(alias.RiskScanBusy):
                    alias.run_etl(user_db_path=str(user), source="offline")
                run.assert_not_called()
            with patch.object(ef, "_run_etl_unlocked", side_effect=RuntimeError("failed")):
                with self.assertRaisesRegex(RuntimeError, "failed"):
                    ef.run_etl(user_db_path=str(user), source="offline")
            with ef._risk_scan_lock(user):
                pass

    def test_scan_lock_excludes_a_separate_worker_process(self):
        with tempfile.TemporaryDirectory() as td:
            user = Path(td) / "user_data.db"
            probe = (
                "import fcntl,sys\n"
                "with open(sys.argv[1], 'a') as lock:\n"
                " try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                " except BlockingIOError: sys.exit(9)\n"
            )
            args = [sys.executable, "-c", probe, str(user) + ".risk-scan.lock"]
            with ef._risk_scan_lock(user):
                self.assertEqual(subprocess.run(args, timeout=10, capture_output=True).returncode, 9)
            self.assertEqual(subprocess.run(args, timeout=10, capture_output=True).returncode, 0)

    def test_pledge_metadata_duplicates_and_dirty_database_values_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            user = Path(td) / "user_data.db"
            with sqlite3.connect(user) as conn:
                conn.execute("CREATE TABLE risk_flags(ts_code TEXT, controller_pledge_pct REAL)")
                conn.executemany("INSERT INTO risk_flags VALUES(?, ?)", [
                    ("600001.SH", "bad"), ("600002.SH", float("inf")),
                    ("600003.SH", -4), ("600004.SH", 40),
                ])
            rows = [{"SECURITY_CODE": f"{600000 + i:06d}", "TRADE_DATE": "2026-11-20", "PLEDGE_RATIO": 4}
                    for i in range(500)]
            cases = [
                {"pages": 1, "data": rows},
                {"pages": 21, "count": 10500, "data": rows},
                {"pages": 1, "count": 500, "data": rows[:-1] + [rows[0]]},
            ]
            for payload in cases:
                with self.subTest(metadata=tuple(k for k in payload if k != "data")):
                    def response(url, timeout=12):
                        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                        return {"result": {"data": [{"TRADE_DATE": "2026-11-20"}]}} if query["pageSize"] == ["1"] else {"result": payload}
                    with patch.object(ef, "_http_get_json", side_effect=response):
                        ratios, _, source, warnings = ef.fetch_csdc_pledge_map(Path(td) / "cache.json", user)
                    self.assertEqual(source, "db_fallback")
                    self.assertEqual(ratios, {"600004.SH": 40.0})
                    self.assertTrue(warnings)

    def test_failed_full_snapshot_rolls_back_and_limited_scan_preserves_other_stocks(self):
        import pandas as pd
        with tempfile.TemporaryDirectory() as td:
            base, user, market, local, cache = _setup_tdx_fixture(Path(td), active_padding=0)
            ef._write_risk_flags_db(str(user), pd.DataFrame([{"ts_code": "600099.SH", "name": "原风险股", "risk_level": "high"}]), False)
            with sqlite3.connect(user) as conn:
                conn.execute("CREATE TRIGGER reject_bad BEFORE INSERT ON risk_flags WHEN NEW.ts_code='bad' BEGIN SELECT RAISE(ABORT, 'rejected'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                ef._write_risk_flags_db(str(user), pd.DataFrame([{"ts_code": "600001.SH"}, {"ts_code": "bad"}]), False)
            with sqlite3.connect(user) as conn:
                self.assertEqual(conn.execute("SELECT ts_code, risk_level FROM risk_flags").fetchall(), [("600099.SH", "high")])
            ef.run_etl(base_path=str(base), user_db_path=str(user), market_db_path=str(market),
                       tdx_local_dir=str(local), pledge_cache_path=str(cache), source="offline", max_stocks=1)
            with sqlite3.connect(user) as conn:
                self.assertEqual(conn.execute("SELECT risk_level FROM risk_flags WHERE ts_code='600099.SH'").fetchone(), ("high",))

    def test_all_api_sources_respect_running_scan_and_invalid_source_is_rejected(self):
        from fastapi import HTTPException
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "stock_industry_base.csv").write_text("ts_code,name,tdx_l1\n", encoding="utf-8")
            with patch.object(risk_api, "PROJECT_ROOT", td), patch("etl_financials.run_etl") as run:
                with risk_api._SCAN_LOCK:
                    risk_api._SCAN_STATE["status"] = "running"
                try:
                    self.assertEqual(risk_api.scan_risk_flags(source="offline")["status"], "running")
                    self.assertEqual(risk_api.scan_risk_flags(source="akshare")["status"], "running")
                    with self.assertRaises(HTTPException) as caught:
                        risk_api.scan_risk_flags(source="typo")
                    self.assertEqual(caught.exception.status_code, 400)
                    run.assert_not_called()
                finally:
                    with risk_api._SCAN_LOCK:
                        risk_api._SCAN_STATE["status"] = "idle"

    def test_tdx_risk_scan_computes_all_indicators_and_handles_new_and_delisted(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            base_csv, user_db, market_db, tdx_dir, cache_path = _setup_tdx_fixture(tmp_path, active_padding=4000)
            market_before = market_db.read_bytes()

            mock_rows = [{"SECURITY_CODE": "600002", "TRADE_DATE": "2026-11-20 00:00:00", "PLEDGE_RATIO": 35.5}]
            for i in range(510):
                mock_rows.append({
                    "SECURITY_CODE": f"60{2000 + i:04d}",
                    "TRADE_DATE": "2026-11-20 00:00:00",
                    "PLEDGE_RATIO": 5.0,
                })

            def fake_http_get(url: str, timeout: int = 12):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                if query["pageSize"] == ["1"]:
                    return {"result": {"data": [{"TRADE_DATE": "2026-11-20 00:00:00"}]}}
                page = int(query["pageNumber"][0])
                return {"result": {"pages": 2, "count": len(mock_rows), "data": mock_rows[(page - 1) * 500:page * 500]}}

            with patch.object(ef, "_http_get_json", side_effect=fake_http_get), patch.object(
                ef, "sh_date_str", return_value="2026-11-24"
            ):
                res = ef.run_etl(
                    base_path=str(base_csv),
                    user_db_path=str(user_db),
                    source="tdx",
                    pool_only=False,
                    market_db_path=str(market_db),
                    tdx_local_dir=str(tdx_dir),
                    pledge_cache_path=str(cache_path),
                    expand_universe=True,
                )

            self.assertEqual(res["source"], "tdx")
            self.assertEqual(res["pledge_source"], "csdc_online")
            self.assertTrue(cache_path.is_file())
            self.assertEqual(market_db.read_bytes(), market_before)

            conn = sqlite3.connect(user_db)
            conn.row_factory = sqlite3.Row
            rows = {r["ts_code"]: dict(r) for r in conn.execute("SELECT * FROM risk_flags").fetchall()}
            conn.close()

            r0 = rows["600000.SH"]
            self.assertEqual(r0["debt_ratio_pct"], 40.0)
            self.assertEqual(r0["goodwill_intangibles_pct"], 10.0)
            self.assertEqual(r0["controller_pledge_pct"], 0.0)
            self.assertEqual(r0["risk_level"], "low")

            r1 = rows["600001.SH"]
            self.assertEqual(r1["goodwill_intangibles_pct"], 35.0)
            self.assertEqual(r1["ok_goodwill"], 0)

            r2 = rows["600002.SH"]
            self.assertEqual(r2["name"], "*ST戴帽")
            self.assertEqual(r2["is_st"], 1)
            self.assertEqual(r2["controller_pledge_pct"], 35.5)
            self.assertEqual(r2["ok_pledge"], 0)
            self.assertEqual(r2["risk_level"], "high")

            self.assertIn("601234.SH", rows)
            self.assertEqual(rows["601234.SH"]["industry"], "半导体")
            self.assertEqual(rows["600099.SH"]["has_major_event"], 1)
            self.assertEqual(rows["600099.SH"]["risk_level"], "high")

    def test_tdx_risk_scan_falls_back_to_cached_pledge_on_network_error(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            base_csv, user_db, market_db, tdx_dir, cache_path = _setup_tdx_fixture(tmp_path, active_padding=0)
            cached_ratios = {f"60{2000 + i:04d}.SH": 4.0 for i in range(510)}
            cached_ratios["600002.SH"] = 41.2
            cache_path.write_text(
                json.dumps({
                    "fetched_date": "2026-11-20",
                    "trade_date": "2026-11-20",
                    "ratios": cached_ratios,
                    "count": len(cached_ratios),
                    "complete": True,
                }),
                encoding="utf-8",
            )

            with patch.object(ef, "_http_get_json", side_effect=urllib.error.URLError("offline")), patch.object(
                ef, "sh_date_str", return_value="2026-11-24"
            ):
                res = ef.run_etl(
                    base_path=str(base_csv),
                    user_db_path=str(user_db),
                    source="tdx",
                    pool_only=False,
                    market_db_path=str(market_db),
                    tdx_local_dir=str(tdx_dir),
                    pledge_cache_path=str(cache_path),
                    expand_universe=False,
                )

            self.assertEqual(res["pledge_source"], "cache_fallback")
            self.assertTrue(res["warnings"])
            conn = sqlite3.connect(user_db)
            val = conn.execute("SELECT controller_pledge_pct, ok_pledge FROM risk_flags WHERE ts_code='600002.SH'").fetchone()
            unknown = conn.execute("SELECT controller_pledge_pct, ok_pledge, risk_level FROM risk_flags WHERE ts_code='600000.SH'").fetchone()
            conn.close()
            self.assertEqual(val, (41.2, 0))
            self.assertEqual(unknown, (None, None, None))
            self.assertGreater(res["unknown"], 0)

    def test_risk_scan_endpoint_runs_tdx_without_tushare_token(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            base_csv = tmp_path / "stock_industry_base.csv"
            base_csv.write_text("ts_code,name,tdx_l1\n600000.SH,正常银行,银行\n", encoding="utf-8")
            user_db = tmp_path / "user_data.db"
            sqlite3.connect(user_db).close()

            fake_res = {
                "total": 5245,
                "high": 120,
                "medium": 1800,
                "low": 3325,
                "source": "tdx",
                "pool_only": False,
                "pledge_trade_date": "2026-11-20",
                "pledge_source": "csdc_online",
                "fetch_stats": {"debt_ratio_pct": 5223, "goodwill_intangibles_pct": 5223, "controller_pledge_pct": 5224},
                "fetch_errors": {},
                "warnings": [],
            }
            with risk_api._SCAN_LOCK:
                risk_api._SCAN_STATE.update({"status": "idle", "progress": 0, "total": 0, "message": "", "result": None})

            env_patch = {k: v for k, v in os.environ.items() if k != "TUSHARE_TOKEN"}
            with patch.dict(os.environ, env_patch, clear=True), patch.object(
                risk_api, "PROJECT_ROOT", str(tmp_path)
            ), patch.object(risk_api, "USER_DB_PATH", str(user_db)), patch(
                "etl_financials.run_etl", return_value=fake_res
            ) as mocked_run:
                body = risk_api.scan_risk_flags(skip_online=False, source="tdx", pool_only=False)

            self.assertEqual(body["status"], "success")
            self.assertEqual(body["total"], 5245)
            self.assertIn("全市场风险扫描完成", body["message"])
            self.assertTrue(mocked_run.called)
            with risk_api._SCAN_LOCK:
                self.assertEqual(risk_api._SCAN_STATE["status"], "done")
                risk_api._SCAN_STATE.update({"status": "idle", "progress": 0, "total": 0, "message": "", "result": None})


if __name__ == "__main__":
    unittest.main()
