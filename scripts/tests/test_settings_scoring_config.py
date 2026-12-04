# -*- coding: utf-8 -*-
"""Tests for structured scoring-config API and global settings range validation."""
import os
import pathlib
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import yaml
from fastapi import HTTPException

from web.backend.api import settings as settings_api


def _make_temp_project(tmp_dir: str):
    tmp_path = pathlib.Path(tmp_dir)
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    src_yaml = os.path.join(settings_api.PROJECT_ROOT, "config", "scoring.yaml")
    dst_yaml = cfg_dir / "scoring.yaml"
    shutil.copy2(src_yaml, dst_yaml)
    return str(tmp_path), str(dst_yaml)


def _make_industry_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE stock_industry (ts_code TEXT, tdx_l1 TEXT, tdx_l2 TEXT, anchor_industry TEXT)"
    )
    conn.executemany(
        "INSERT INTO stock_industry VALUES (?, ?, ?, ?)",
        [
            ("601398.SH", "银行", "全国性银行", "全国性银行"),
            ("600900.SH", "公用事业", "电力", "电力"),
            ("000001.SZ", "银行", "地方性银行", "地方性银行"),
        ],
    )
    conn.commit()
    return conn


class TestSettingsScoringConfig(unittest.TestCase):
    def test_get_and_update_scoring_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_root, dst_yaml = _make_temp_project(tmp_dir)
            conn = _make_industry_db()

            @contextmanager
            def fake_get_db():
                yield conn

            with patch.object(settings_api, "PROJECT_ROOT", temp_root), patch.object(
                settings_api, "get_db", fake_get_db
            ):
                res = settings_api.get_scoring_config()
                self.assertEqual(res["status"], "success")
                data = res["data"]
                self.assertAlmostEqual(sum(data["weights"].values()), 1.0, places=5)
                self.assertEqual(data["min_total_score"], 70.0)
                self.assertEqual(len(data["industries"]), 2)

                payload = settings_api.ScoringConfigUpdate(
                    weights=settings_api.ScoringWeightsModel(pb=0.5, pe_ttm=0.3, distance_from_1y_low=0.2),
                    min_total_score=75,
                    pb=settings_api.ScoringFactorConfigModel(
                        anchor_default=1.1,
                        tiers=[
                            settings_api.ScoringTierItem(delta=0.0, score=100),
                            settings_api.ScoringTierItem(delta=0.2, score=80),
                        ],
                        else_score=20,
                        anchors_by_industry={"全国性银行": 0.55},
                    ),
                    pe_ttm=settings_api.ScoringFactorConfigModel(
                        anchor_default=9.0,
                        tiers=[
                            settings_api.ScoringTierItem(delta=0.0, score=100),
                            settings_api.ScoringTierItem(delta=3.0, score=80),
                        ],
                        else_score=20,
                        anchors_by_industry={"全国性银行": 5.5},
                    ),
                    distance_from_1y_low=settings_api.ScoringDistanceConfigModel(
                        buckets=[settings_api.ScoringBucketItem(max=5.0, score=100)],
                        else_score=30,
                    ),
                    negatives=settings_api.ScoringNegativesModel(
                        treat_missing_as_pass=False,
                        debt_ratio_condition="below_industry_median",
                        goodwill_max_pct=25.0,
                        pledge_max_pct=20.0,
                    ),
                    exclusions=settings_api.ScoringExclusionsModel(
                        exclude_if_st_in_name=True,
                        min_price=2.0,
                        min_market_cap=30.0,
                    ),
                    major_events_keywords=["退市", "造假", "退市"],
                    expected_hash=data["config_hash"],
                )

                upd = settings_api.update_scoring_config(payload)
                self.assertEqual(upd["status"], "success")
                self.assertTrue(os.path.exists(dst_yaml + ".bak"))

                with open(dst_yaml, "r", encoding="utf-8") as f:
                    saved = yaml.safe_load(f)
                self.assertEqual(saved["positives"]["weights"]["pb"], 0.5)
                self.assertEqual(saved["positives"]["pb"]["anchors_by_industry"]["全国性银行"], 0.55)
                self.assertEqual(saved["positives"]["pe_ttm"]["anchors_by_industry"]["全国性银行"], 5.5)
                self.assertEqual(saved["negatives"]["goodwill_intangibles"]["max_pct"], 25.0)
                self.assertEqual(saved["major_events"]["keywords"], ["退市", "造假"])
                self.assertIn("universe", saved)
                self.assertIn("l2_aliases", saved)
            conn.close()

    def test_update_scoring_config_rejects_invalid_weight_sum(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_root, _ = _make_temp_project(tmp_dir)
            payload = settings_api.ScoringConfigUpdate(
                weights=settings_api.ScoringWeightsModel(pb=0.5, pe_ttm=0.5, distance_from_1y_low=0.2),
                min_total_score=70,
                pb=settings_api.ScoringFactorConfigModel(
                    anchor_default=1.0,
                    tiers=[settings_api.ScoringTierItem(delta=0.0, score=100)],
                    else_score=25,
                    anchors_by_industry={},
                ),
                pe_ttm=settings_api.ScoringFactorConfigModel(
                    anchor_default=8.0,
                    tiers=[settings_api.ScoringTierItem(delta=0.0, score=100)],
                    else_score=25,
                    anchors_by_industry={},
                ),
                distance_from_1y_low=settings_api.ScoringDistanceConfigModel(
                    buckets=[settings_api.ScoringBucketItem(max=5.0, score=100)],
                    else_score=25,
                ),
                negatives=settings_api.ScoringNegativesModel(),
                exclusions=settings_api.ScoringExclusionsModel(),
                major_events_keywords=[],
            )
            with patch.object(settings_api, "PROJECT_ROOT", temp_root):
                with self.assertRaises(HTTPException) as ctx:
                    settings_api.update_scoring_config(payload)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_validate_batch_settings_guards(self):
        settings_api._validate_batch_settings(
            {"pb_bottom": "1.2", "pb_average": "2.5", "max_position": "0.95", "hkd_cny_rate": "0.92"}
        )
        with self.assertRaises(HTTPException):
            settings_api._validate_batch_settings({"pb_bottom": "2.5", "pb_average": "2.0"})
        with self.assertRaises(HTTPException):
            settings_api._validate_batch_settings({"hkd_cny_rate": "3.0"})
        with self.assertRaises(HTTPException):
            settings_api._validate_batch_settings({"max_position": "1.5"})

    def test_scoring_config_hash_conflict_returns_409(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_root, _ = _make_temp_project(tmp_dir)
            with patch.object(settings_api, "PROJECT_ROOT", temp_root):
                with self.assertRaises(HTTPException) as ctx:
                    settings_api.locked_scoring_yaml_update(lambda cfg: None, expected_hash="stale-hash-0000")
                self.assertEqual(ctx.exception.status_code, 409)

    def test_fx_rates_upsert_preserves_settle_mid_on_ref_only_resync(self):
        import ast
        from pathlib import Path
        fx_src = Path(settings_api.PROJECT_ROOT) / "web" / "backend" / "services" / "fx_rates.py"
        tree = ast.parse(fx_src.read_text(encoding="utf-8"))
        sql = next(
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and "ON CONFLICT(trade_date, pair)" in n.value
        )
        conn = sqlite3.connect(":memory:")
        conn.execute(
            "CREATE TABLE fx_rates(trade_date TEXT, pair TEXT, settle_buy REAL, settle_sell REAL, "
            "ref_buy REAL, ref_sell REAL, mid_rate REAL, source TEXT, updated_at TEXT, PRIMARY KEY(trade_date, pair))"
        )
        conn.execute(sql, ("20261124", "HKDCNY", 0.84, 0.86, None, None, 0.85, "sse", "t1"))
        conn.execute(sql, ("20261124", "HKDCNY", None, None, 0.80, 0.92, 0.86, "sse", "t2"))
        sb, ss, mid = conn.execute("SELECT settle_buy, settle_sell, mid_rate FROM fx_rates").fetchone()
        self.assertAlmostEqual(sb, 0.84)
        self.assertAlmostEqual(ss, 0.86)
        self.assertAlmostEqual(mid, 0.85, places=5)
        conn.close()


if __name__ == "__main__":
    unittest.main()
