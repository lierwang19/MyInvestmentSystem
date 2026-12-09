# -*- coding: utf-8 -*-
"""Wave 3 comprehensive & adversarial regression tests (all 24 audit findings: 2 P0, 16 P1, 6 P2)."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
import yaml
from fastapi import HTTPException

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for extra in (
    str(PROJECT_ROOT),
    str(PROJECT_ROOT / "scripts" / "scoring"),
    str(PROJECT_ROOT / "scripts" / "etl"),
):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import build_portfolio
import score_candidates
import score_universe
import scoring
from scripts.scoring import make_scoring_l1_primary, update_scoring_anchors_from_tdx
from web.backend import database as db_mod
from web.backend import migrate as migrate_mod
from web.backend.api import (
    analysis as analysis_api,
    industry_valuation as iv_api,
    market as market_api,
    settings as settings_api,
    stock_pool as stock_pool_api,
    strategy as strategy_api,
    transactions as tx_api,
)
from web.backend.services import (
    dashu_inspector,
    industry_valuation as iv_svc,
    production_market,
    valuation_data,
)
from web.backend.utils import calc_roe_ttm, valid_float


@pytest.fixture(autouse=True)
def _isolate_workspace_dbs(tmp_path, monkeypatch):
    """隔离所有默认 SQLite 路径至临时目录，确保独立运行或全套运行绝不触碰真实生产库。"""
    from web.backend import config as cfg_mod

    iso_user = str(tmp_path / "_isolated_user_data.db")
    iso_ref = str(tmp_path / "_isolated_reference_data.db")
    iso_mkt = str(tmp_path / "_isolated_market.db")
    monkeypatch.setattr(db_mod, "DB_PATH", iso_user)
    monkeypatch.setattr(db_mod, "REFERENCE_DB_PATH", iso_ref)
    monkeypatch.setattr(db_mod, "MARKET_DB_PATH", iso_mkt)
    monkeypatch.setattr(cfg_mod, "USER_DB_PATH", iso_user)
    monkeypatch.setattr(cfg_mod, "REFERENCE_DB_PATH", iso_ref)
    monkeypatch.setattr(cfg_mod, "MARKET_DB_PATH", iso_mkt)


@contextmanager
def _ctx(val):
    yield val


def _minimal_scoring_cfg(*, min_total_score=70.0) -> dict:
    return {
        "universe": {
            "base_file": "stock_industry_base.csv",
            "enriched_file": "market_enriched.csv",
            "risk_file": "risk_metrics.csv",
        },
        "l2_aliases": {
            "住宅开发": "房地产开发",
        },
        "positives": {
            "weights": {"pb": 0.4, "pe_ttm": 0.4, "distance_from_1y_low": 0.2},
            "pb": {
                "field": "pb",
                "direction": "lower_better",
                "industry_field_for_anchor": "anchor_industry",
                "anchor_default": 1.0,
                "ignore_if_le_zero": True,
                "tiers_mode": "additive",
                "tiers": [
                    {"delta": 0.0, "score": 100},
                    {"delta": 0.1, "score": 90},
                    {"delta": 0.3, "score": 75},
                    {"else": 25},
                ],
                "anchors_by_industry": {
                    "银行": 0.5,
                    "房地产开发": 0.8,
                },
            },
            "pe_ttm": {
                "field": "pe_ttm",
                "direction": "lower_better",
                "industry_field_for_anchor": "anchor_industry",
                "anchor_default": 8.0,
                "ignore_if_le_zero": True,
                "tiers_mode": "additive",
                "tiers": [
                    {"delta": 0.0, "score": 100},
                    {"delta": 2.0, "score": 90},
                    {"delta": 5.0, "score": 75},
                    {"else": 25},
                ],
                "anchors_by_industry": {
                    "建材": 5.0,
                    "银行": 4.0,
                    "房地产开发": 6.0,
                },
            },
            "distance_from_1y_low": {
                "field": "rise_from_1y_low_pct",
                "direction": "lower_better",
                "buckets": [
                    {"max": 5.0, "score": 100},
                    {"max": 15.0, "score": 80},
                    {"else": 25},
                ],
            },
        },
        "negatives": {
            "treat_missing_as_pass": True,
            "debt_ratio": {"field_pct": "debt_ratio_pct", "condition": "below_industry_median"},
            "goodwill_intangibles": {"field_pct": "goodwill_intangibles_pct", "max_pct": 30.0},
            "controller_pledge": {"field_pct": "controller_pledge_pct", "max_pct": 30.0},
        },
        "major_events": {
            "st_flag_field": "is_st",
            "major_flag_field": "has_major_event",
            "keywords": ["财务造假", "立案调查"],
        },
        "exclusions": {
            "exclude_if_st_in_name": True,
            "min_price": 1.0,
            "min_market_cap": 0.0,
        },
        "outputs": {
            "min_total_score": min_total_score,
            "file_scored": "scored.csv",
            "file_three_pos": "three.csv",
            "file_rejected": "rejected.csv",
        },
    }


def _create_canonical_market_db(
    db_path: Path,
    *,
    day: str = "2026-11-25",
    stocks: list[dict],
    tamper_signature_codes: set[str] | None = None,
    no_trade_codes: set[str] | None = None,
    financial_cutoff: str | None = None,
) -> dict[str, str]:
    """构建带真实 valuation_data.signature 校验表的 canonical market.db，返回 {code: valid_sig}。"""
    tamper = tamper_signature_codes or set()
    no_trade = no_trade_codes or set()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE market_raw_daily (
            ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL,
            volume REAL, amount REAL, priority INTEGER DEFAULT 10,
            PRIMARY KEY (ts_code, trade_date)
        );
        CREATE TABLE records (
            source TEXT, source_key TEXT, ts_code TEXT, effective_date TEXT, payload TEXT
        );
        CREATE TABLE imports (
            source TEXT, source_key TEXT, sha256 TEXT,
            PRIMARY KEY (source, source_key)
        );
        CREATE TABLE market_metadata (
            key TEXT PRIMARY KEY, value TEXT
        );
        """
        + valuation_data.SCHEMA
    )
    conn.execute("INSERT INTO imports VALUES ('financial', '20260930', 'sha_fin')")
    conn.execute("INSERT INTO imports VALUES ('gbbq', 'current', 'sha_gbbq')")
    conn.execute(
        "INSERT INTO market_metadata VALUES ('financial_receipt', ?)",
        (json.dumps({"as_of": day, "sha": "r1"}),),
    )
    conn.execute(
        "INSERT INTO market_metadata VALUES ('capital_receipt', ?)",
        (json.dumps({"as_of": day, "sha": "r2"}),),
    )
    conn.execute(
        "INSERT INTO market_metadata VALUES ('corporate_actions_receipt', ?)",
        (json.dumps({"as_of": day, "sha": "r3"}),),
    )

    day_key = day.replace("-", "")
    for s in stocks:
        code = s["ts_code"]
        close = s.get("close", 10.0)
        low_1y = s.get("low_1y", close)
        if code not in no_trade:
            conn.execute(
                "INSERT INTO market_raw_daily VALUES (?, ?, ?, ?, ?, ?, 1000, 10000, 10)",
                (code, day, close, close, close, close),
            )
            if low_1y is not None:
                conn.execute(
                    "INSERT INTO market_raw_daily VALUES (?, ?, ?, ?, ?, ?, 1000, 10000, 10)",
                    (code, "2026-06-01", low_1y, low_1y, low_1y, low_1y),
                )
        daily_payload = {"ts_code": code, "status": "no_trade" if code in no_trade else "ok"}
        conn.execute(
            "INSERT INTO records VALUES ('daily', ?, ?, ?, ?)",
            (day_key, code, day, json.dumps(daily_payload)),
        )
        fin_payload = {
            "ts_code": code,
            "period_end": "2026-09-30",
            "announce_date": "2026-10-28",
            "bvps": s.get("bvps", 10.0),
            "parent_profit_ttm": s.get("profit_ttm", 1e9),
        }
        conn.execute(
            "INSERT INTO records VALUES ('financial', '20260930', ?, '2026-10-28', ?)",
            (code, json.dumps(fin_payload)),
        )
        conn.execute(
            "INSERT INTO market_capital_observation VALUES (?, ?, '100000000', ?, ?, 'sha_cap', 'run1')",
            (code, day, day, day),
        )
    conn.commit()

    codes = [s["ts_code"] for s in stocks]
    snap = valuation_data.snapshot(conn, codes, day, financial_cutoff=financial_cutoff)
    sigs: dict[str, str] = {}
    for s in stocks:
        code = s["ts_code"]
        sig = valuation_data.signature(snap, code, day)
        sigs[code] = sig
        stored_sig = "TAMPERED_SIG" if code in tamper else sig
        conn.execute(
            """
            INSERT INTO market_valuation
                (ts_code, trade_date, close, pb, pe_ttm, pb_candidate, pe_candidate,
                 pb_status, pe_status, input_signature, details, calculated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                code,
                day,
                s.get("close", 10.0),
                s.get("pb"),
                s.get("pe_ttm"),
                s.get("pb"),
                s.get("pe_ttm"),
                s.get("pb_status", "verified"),
                s.get("pe_status", "verified"),
                stored_sig,
                json.dumps({"ok": True}),
                day,
            ),
        )
    conn.commit()
    conn.close()
    return sigs


# =====================================================================
# P0 #1: Unified industry anchor resolution across ALL entry points
# =====================================================================

def test_p0_1_unified_anchor_resolution_cement_across_all_modules(tmp_path, monkeypatch):
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "config" / "scoring.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    # 水泥 (tdx_l1=建材, tdx_l2=水泥, anchor_industry=水泥):
    # PB 未配置水泥/建材 -> 走默认 1.0；PE 未配置水泥但配置了建材=5.0 -> 必须统一回退到 建材: 5.0！
    base_df = pd.DataFrame([
        {"ts_code": "600585.SH", "name": "海螺水泥", "tdx_l1": "建材", "tdx_l2": "水泥", "anchor_industry": "水泥"},
    ])
    enriched_df = pd.DataFrame([
        {"ts_code": "600585.SH", "pb": 1.0, "pe_ttm": 7.0, "rise_from_1y_low_pct": 0.0},
    ])
    base_csv = tmp_path / "base.csv"
    enriched_csv = tmp_path / "enriched.csv"
    base_df.to_csv(base_csv, index=False)
    enriched_df.to_csv(enriched_csv, index=False)

    # 1. scoring.py
    sc_res = scoring.run_scoring(
        str(cfg_path), str(base_csv), str(enriched_csv), str(tmp_path / "missing.db"),
        min_score=0.0, write_csv=False,
    )
    sc_row = sc_res["data"][0]
    assert sc_row["anchor_pb"] == 1.0
    assert sc_row["anchor_pe"] == 5.0
    assert sc_row["pb_score"] == 100.0
    assert sc_row["pe_score"] == 90.0  # PE=7 vs anchor=5 -> delta=2 -> 90 (NOT 100!)
    assert sc_row["score"] == 96.0     # 0.4*100 + 0.4*90 + 0.2*100 = 96.0

    # 2. build_portfolio.py (reused by watchlist.py & analysis.py)
    ind_ctx = {
        "anchor_industry": "水泥",
        "tdx_l2": "水泥",
        "tdx_l1": "建材",
        "_l2_aliases": cfg["l2_aliases"],
    }
    bp_detail = build_portfolio.calc_three_good_score_detail(
        pb=1.0, pe=7.0, rise_from_1y_low_pct=0.0,
        anchor_industry=ind_ctx, pos_cfg=cfg["positives"],
    )
    assert bp_detail["anchor_pb"] == 1.0
    assert bp_detail["anchor_pb_source"] == "default"
    assert bp_detail["anchor_pe"] == 5.0
    assert bp_detail["anchor_pe_key"] == "建材"
    assert bp_detail["anchor_pe_source"] == "tdx_l1"
    assert bp_detail["pe_score"] == 90.0
    assert bp_detail["score"] == 96.0

    # 3. score_candidates.py
    cand_df, cand_ok, _, _ = score_candidates.score_dataframe(base_df, enriched_df, cfg)
    assert float(cand_df.iloc[0]["anchor_pe"]) == 5.0
    assert float(cand_df.iloc[0]["score_pe_ttm"]) == 90.0
    assert float(cand_df.iloc[0]["score_total"]) == 96.0
    assert len(cand_ok) == 1

    # 4. settings.py get_scoring_config (anchor source must be 'fallback', NOT 'explicit' or 'default')
    uconn = sqlite3.connect(":memory:")
    uconn.row_factory = sqlite3.Row
    uconn.execute("CREATE TABLE stock_industry (ts_code TEXT, tdx_l1 TEXT, tdx_l2 TEXT, anchor_industry TEXT)")
    uconn.execute("INSERT INTO stock_industry VALUES ('600585.SH', '建材', '水泥', '水泥')")
    with patch.object(settings_api, "PROJECT_ROOT", str(tmp_path)), patch.object(
        settings_api, "get_db", lambda: _ctx(uconn)
    ):
        cfg_resp = settings_api.get_scoring_config()["data"]
        cement = cfg_resp["industries"][0]["children"][0]
        assert cement["anchor_key"] == "水泥"
        assert cement["pe_anchor"] == 5.0
        assert cement["pe_source"] == "fallback"
        assert cement["pe_matched_key"] == "建材"
        assert cement["pe_fallback_source"] == "tdx_l1"
        assert cement["pb_anchor"] == 1.0
        assert cement["pb_source"] == "default"

    # 5. industry_valuation.py summary & history
    ref_db = tmp_path / "reference_data.db"
    db_mod.init_reference_db(str(ref_db))
    rconn = sqlite3.connect(str(ref_db))
    rconn.execute(
        """
        INSERT INTO industry_valuation_summary
            (level, industry, parent_l1, window_years, asof_date, sample_days, stock_count,
             pb_current, pb_p0, pb_p10, pb_p20, pb_p50, pb_p80, pb_pct,
             pe_current, pe_p0, pe_p10, pe_p20, pe_p50, pe_p80, pe_pct, updated_at)
        VALUES ('l2', '水泥', '建材', 5, '2026-11-25', 100, 10,
                1.0, 0.8, 0.9, 1.0, 1.2, 1.5, 20.0,
                7.0, 4.0, 5.0, 6.0, 8.0, 12.0, 40.0, '2026-11-25 18:00:00')
        """
    )
    rconn.commit()
    rconn.close()

    with patch.object(iv_svc, "PROJECT_ROOT", str(tmp_path)), patch.object(
        iv_svc, "get_db", lambda: _ctx(uconn)
    ), patch.object(db_mod, "REFERENCE_DB_PATH", str(ref_db)):
        summary = iv_svc.get_industry_valuation_summary(level="l2", window_years=5)
        assert summary["config_hash"]
        it = summary["items"][0]
        assert it["pe_anchor"] == 5.0
        assert it["pe_anchor_source"] == "fallback"
        assert it["pe_anchor_key"] == "建材"
        assert it["pe_anchor_fallback_source"] == "tdx_l1"

        hist = iv_svc.get_industry_valuation_history(level="l2", industry="水泥", window_years=5)
        assert hist["config_hash"] == summary["config_hash"]
        assert hist["summary"]["pe_anchor"] == 5.0
        assert hist["summary"]["pe_anchor_source"] == "fallback"
    uconn.close()


# =====================================================================
# P0 #2: Exact Decimal boundary comparison (zero float drift)
# =====================================================================

def test_p0_2_exact_decimal_tier_boundaries():
    tiers = [
        {"delta": 0.0, "score": 100},
        {"delta": 0.1, "score": 90},
        {"delta": 0.2, "score": 75},
        {"else": 25},
    ]
    # Classic IEEE-754 trap: 1.10 - 1.00 = 0.10000000000000009 > 0.1
    assert scoring.score_anchor_tiers(1.10, 1.00, tiers, tiers_mode="additive") == 90.0
    assert scoring.score_anchor_tiers(1.100001, 1.00, tiers, tiers_mode="additive") == 75.0
    assert scoring.score_anchor_tiers(1.00, 1.00, tiers, tiers_mode="additive") == 100.0
    assert scoring.score_anchor_tiers(0.60, 0.50, tiers, tiers_mode="additive") == 90.0
    assert scoring.score_anchor_tiers(1.20, 1.00, tiers, tiers_mode="additive") == 75.0
    assert scoring.score_anchor_tiers(1.200001, 1.00, tiers, tiers_mode="additive") == 25.0

    # Ratio mode exact Decimal boundary: 0.77 - 0.70 == 0.07 == 0.1 * 0.70
    assert scoring.score_anchor_tiers(0.77, 0.70, tiers, tiers_mode="ratio") == 90.0
    assert scoring.score_anchor_tiers(0.770001, 0.70, tiers, tiers_mode="ratio") == 75.0

    # score_universe re-export matches identically
    assert score_universe.score_anchor_tiers(1.10, 1.00, tiers, tiers_mode="additive") == 90.0


# =====================================================================
# P1 #1 & P2 #1: Finite / bool / overflow parsing & unrounded ROE
# =====================================================================

def test_p1_1_and_p2_1_non_finite_bool_overflow_and_exact_roe():
    bad_inputs = [None, "", "  ", "nan", "NaN", "inf", "-inf", "+Infinity",
                  float("nan"), float("inf"), float("-inf"), True, False, 10**400]
    for bad in bad_inputs:
        assert scoring.to_float(bad) is None, f"to_float failed on {bad!r}"
        assert valid_float(bad, default=None) is None, f"valid_float failed on {bad!r}"
        assert valid_float(bad) == 0.0, f"valid_float default failed on {bad!r}"

    tiers = [{"delta": 0.0, "score": 100}, {"else": 25}]
    buckets = [{"max": 5.0, "score": 100}, {"else": 25}]
    assert scoring.score_anchor_tiers(float("inf"), 1.0, tiers) is None
    assert scoring.score_anchor_tiers("nan", 1.0, tiers) is None
    assert scoring.score_anchor_tiers(True, 1.0, tiers) is None
    assert scoring.score_buckets(float("-inf"), buckets) is None
    assert scoring.score_buckets("nan", buckets) is None

    # P2 #1: overflow caught + unrounded exact threshold check
    assert calc_roe_ttm(10**400, 10) is None
    assert calc_roe_ttm(1.0, 10**400) is None
    assert calc_roe_ttm(0.999999, 10.0, round_digits=4) == 10.0
    exact_roe = calc_roe_ttm(0.999999, 10.0, round_digits=None)
    assert exact_roe is not None and exact_roe < 10.0


# =====================================================================
# P1 #2: Offline scripts (score_candidates merge + PB<=0, score_universe mask)
# =====================================================================

def test_p1_2_score_candidates_merge_collision_and_negative_pb():
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    # Both DataFrames contain overlapping 'name' and 'tdx_l1' columns (audit regression!)
    base_df = pd.DataFrame([
        {"ts_code": "600001.SH", "name": "负资产股", "tdx_l1": "建材", "tdx_l2": "水泥", "anchor_industry": "水泥"},
        {"ts_code": "600002.SH", "name": "正常股", "tdx_l1": "建材", "tdx_l2": "水泥", "anchor_industry": "水泥"},
    ])
    enriched_df = pd.DataFrame([
        {"ts_code": "600001.SH", "name": "负资产股", "tdx_l1": "建材", "pb": -0.5, "pe_ttm": 5.0, "rise_from_1y_low_pct": 1.0},
        {"ts_code": "600002.SH", "name": "正常股", "tdx_l1": "建材", "pb": 1.10, "pe_ttm": 7.0, "rise_from_1y_low_pct": 1.0},
    ])
    df_all, df_ok, _, _ = score_candidates.score_dataframe(base_df, enriched_df, cfg)
    out = df_all.set_index("ts_code")
    ok_codes = set(df_ok["ts_code"].tolist())
    assert out.loc["600001.SH", "name"] == "负资产股"
    assert pd.isna(out.loc["600001.SH", "score_pb"])  # PB <= 0 must NOT score 100!
    assert "600001.SH" not in ok_codes
    assert float(out.loc["600002.SH", "score_pb"]) == 90.0  # Exact decimal 1.10 - 1.00 = 0.1
    assert float(out.loc["600002.SH", "score_pe_ttm"]) == 90.0  # Cement -> 建材: 5.0
    assert "600002.SH" in ok_codes


# =====================================================================
# P1 #3 & P1 #4: Risk priority DB > CSV, keywords, min_total_score=0, YAML validation
# =====================================================================

def test_p1_3_risk_db_priority_keywords_and_zero_min_score(tmp_path):
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["negatives"]["treat_missing_as_pass"] = False
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    base_csv = tmp_path / "base.csv"
    enriched_csv = tmp_path / "enriched.csv"
    risk_csv = tmp_path / "risk.csv"
    cfg["universe"]["risk_file"] = str(risk_csv)
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    user_db = tmp_path / "user_data.db"

    pd.DataFrame([
        {"ts_code": "600001.SH", "name": "库高质押", "tdx_l1": "银行", "tdx_l2": "银行", "anchor_industry": "银行"},
        {"ts_code": "600002.SH", "name": "安全标的", "tdx_l1": "银行", "tdx_l2": "银行", "anchor_industry": "银行"},
        {"ts_code": "600003.SH", "name": "关键词雷", "tdx_l1": "银行", "tdx_l2": "银行", "anchor_industry": "银行"},
        {"ts_code": "600004.SH", "name": "高估零门槛", "tdx_l1": "银行", "tdx_l2": "银行", "anchor_industry": "银行"},
    ]).to_csv(base_csv, index=False)

    pd.DataFrame([
        {"ts_code": "600001.SH", "pb": 0.5, "pe_ttm": 4.0, "rise_from_1y_low_pct": 1.0, "major_event_text": ""},
        {"ts_code": "600002.SH", "pb": 0.5, "pe_ttm": 4.0, "rise_from_1y_low_pct": 1.0, "major_event_text": ""},
        {"ts_code": "600003.SH", "pb": 0.5, "pe_ttm": 4.0, "rise_from_1y_low_pct": 1.0, "major_event_text": "公司涉嫌立案调查"},
        {"ts_code": "600004.SH", "pb": 5.0, "pe_ttm": 40.0, "rise_from_1y_low_pct": 80.0, "major_event_text": ""},
    ]).to_csv(enriched_csv, index=False)

    # Stale CSV says 600001 is safe and 600002 is risky — DB MUST override CSV!
    pd.DataFrame([
        {"ts_code": "600001.SH", "debt_ratio_pct": 50.0, "goodwill_intangibles_pct": 1.0, "controller_pledge_pct": 0.0, "is_st": 0, "has_major_event": 0},
        {"ts_code": "600002.SH", "debt_ratio_pct": 50.0, "goodwill_intangibles_pct": 1.0, "controller_pledge_pct": 80.0, "is_st": 0, "has_major_event": 0},
    ]).to_csv(risk_csv, index=False)

    conn = sqlite3.connect(str(user_db))
    db_mod._create_tables(conn)
    conn.executemany(
        """
        INSERT INTO risk_flags (ts_code, name, industry, debt_ratio_pct, goodwill_intangibles_pct,
                                controller_pledge_pct, is_st, has_major_event, risk_level)
        VALUES (?, ?, '银行', ?, ?, ?, 0, 0, 'low')
        """,
        [
            ("600001.SH", "库高质押", 50.0, 1.0, 60.0),
            ("600002.SH", "安全标的", 50.0, 1.0, 5.0),
            ("600003.SH", "关键词雷", 50.0, 1.0, 5.0),
            ("600004.SH", "高估零门槛", 50.0, 1.0, 5.0),
        ],
    )
    conn.commit()
    conn.close()

    res = scoring.run_scoring(
        str(cfg_path), str(base_csv), str(enriched_csv), str(user_db),
        min_score=None, write_csv=False,
    )
    assert res["risk_source"] == "risk_flags"
    assert res["min_score"] == 0.0  # min_total_score=0 preserved (not coerced to 70!)
    codes = {r["ts_code"] for r in res["data"]}
    assert "600001.SH" not in codes  # DB high pledge caught despite stale CSV
    assert "600003.SH" not in codes  # major_events.keywords '立案调查' caught
    assert "600002.SH" in codes      # DB safe overrides stale CSV
    assert "600004.SH" in codes      # score=25.0 admitted because min_total_score=0.0!


def test_p1_4_and_p1_14_scoring_yaml_validation_and_mandatory_hash(tmp_path):
    cfg = _minimal_scoring_cfg()
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    yaml_path = cfg_dir / "scoring.yaml"
    yaml_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    with patch.object(settings_api, "PROJECT_ROOT", str(tmp_path)):
        rules_resp = settings_api.get_scoring_rules()
        cur_hash = rules_resp["config_hash"]
        assert cur_hash

        # Missing expected_hash -> 409
        with pytest.raises(HTTPException) as exc:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(content=rules_resp["content"])
            )
        assert exc.value.status_code == 409

        # Stale expected_hash -> 409
        with pytest.raises(HTTPException) as exc:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(content=rules_resp["content"], expected_hash="deadbeef")
            )
        assert exc.value.status_code == 409

        # Non-dict factor section -> 400
        bad_cfg = yaml.safe_load(rules_resp["content"])
        bad_cfg["positives"]["pb"] = "not-a-dict"
        with pytest.raises(HTTPException) as exc:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(
                    content=yaml.safe_dump(bad_cfg, allow_unicode=True),
                    expected_hash=cur_hash,
                )
            )
        assert exc.value.status_code == 400

        # anchor_default = 0 -> 400
        bad_anchor = yaml.safe_load(rules_resp["content"])
        bad_anchor["positives"]["pb"]["anchor_default"] = 0
        with pytest.raises(HTTPException) as exc:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(
                    content=yaml.safe_dump(bad_anchor, allow_unicode=True),
                    expected_hash=cur_hash,
                )
            )
        assert exc.value.status_code == 400

        # Non-monotonic tiers -> 400
        bad_tiers = yaml.safe_load(rules_resp["content"])
        bad_tiers["positives"]["pb"]["tiers"] = [
            {"delta": 0.2, "score": 90},
            {"delta": 0.1, "score": 100},
            {"else": 25},
        ]
        with pytest.raises(HTTPException) as exc:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(
                    content=yaml.safe_dump(bad_tiers, allow_unicode=True),
                    expected_hash=cur_hash,
                )
            )
        assert exc.value.status_code == 400

        # Missing else -> 400
        no_else = yaml.safe_load(rules_resp["content"])
        no_else["positives"]["pb"]["tiers"] = [{"delta": 0.0, "score": 100}]
        with pytest.raises(HTTPException) as exc:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(
                    content=yaml.safe_dump(no_else, allow_unicode=True),
                    expected_hash=cur_hash,
                )
            )
        assert exc.value.status_code == 400

        # apply-anchor without expected_hash -> 409; with valid expected_hash -> 200
        with pytest.raises(HTTPException) as exc:
            iv_api.api_apply_industry_anchor(
                iv_api.ApplyAnchorRequest(anchor_key="电力", metric="pb", value=1.15)
            )
        assert exc.value.status_code == 409

        ok = iv_api.api_apply_industry_anchor(
            iv_api.ApplyAnchorRequest(
                anchor_key="电力", metric="pb", value=1.15, expected_hash=cur_hash
            )
        )
        assert ok["status"] == "success"
        assert ok["data"]["config_hash"] != cur_hash
        assert (cfg_dir / "scoring.yaml.bak").exists()


# =====================================================================
# P1 #15: Strategy rollback/save mandatory expected_hash, single-lock & clone guard
# =====================================================================

def test_p1_15_strategy_mandatory_hash_rollback_and_clone_guard(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    conn = sqlite3.connect(str(user_db))
    db_mod._create_tables(conn)
    conn.execute(
        """
        INSERT OR REPLACE INTO strategies (id, name, description, strategy_type, selector_type, allocator_type, status, config_path, created_at, updated_at)
        VALUES ('dashu_v1', '大数投资', 'desc', 'value', 'scoring', 'dashu', 'active', 'config/strategies/dashu_v1.yaml', '2026-11-25', '2026-11-25')
        """
    )
    conn.commit()
    conn.close()

    cfg_dir = tmp_path / "config" / "strategies"
    cfg_dir.mkdir(parents=True)
    cfg_file = cfg_dir / "dashu_v1.yaml"
    base_cfg = {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 90.0},
        },
        "sell_rules": {
            "method": "from_1y_low",
            "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]},
            "from_buy_pb": {"thresholds": [{"buy_pb_max": 1.0, "rise_pct": 100.0, "sell_ratio": 0.5}]},
        },
        "other_rules": {
            "no_stop_loss": True,
            "no_chase_rise": True,
            "max_chase_rise_pct": 50.0,
            "reinvest_sell_proceeds": True,
        },
    }
    cfg_file.write_text(yaml.safe_dump(base_cfg, allow_unicode=True), encoding="utf-8")

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))

    d0 = strategy_api.get_strategy_config("dashu_v1")["data"]
    h0 = d0["config_hash"]

    # Missing expected_hash on save -> 409
    mod_cfg = yaml.safe_load(d0["config_yaml"])
    mod_cfg["sell_rules"]["method"] = "from_buy_pb"
    with pytest.raises(HTTPException) as exc:
        strategy_api.update_strategy_config(
            "dashu_v1", strategy_api.StrategyConfigUpdate(config=mod_cfg)
        )
    assert exc.value.status_code == 409

    # Valid save creates .bak and changes hash
    r1 = strategy_api.update_strategy_config(
        "dashu_v1", strategy_api.StrategyConfigUpdate(config=mod_cfg, expected_hash=h0)
    )["data"]
    h1 = r1["config_hash"]
    assert h1 != h0
    assert (cfg_dir / "dashu_v1.yaml.bak").exists()

    # Rollback without expected_hash -> 409
    with pytest.raises(HTTPException) as exc:
        strategy_api.rollback_strategy_config(
            "dashu_v1", strategy_api.StrategyRollbackRequest(mode="backup")
        )
    assert exc.value.status_code == 409

    # Rollback with stale h0 -> 409
    with pytest.raises(HTTPException) as exc:
        strategy_api.rollback_strategy_config(
            "dashu_v1", strategy_api.StrategyRollbackRequest(mode="backup", expected_hash=h0)
        )
    assert exc.value.status_code == 409

    # Rollback with current h1 -> succeeds and restores from_1y_low
    rb = strategy_api.rollback_strategy_config(
        "dashu_v1", strategy_api.StrategyRollbackRequest(mode="backup", expected_hash=h1)
    )["data"]
    assert rb["config"]["sell_rules"]["method"] == "from_1y_low"

    # Clone refuses overwriting existing target file on disk
    (cfg_dir / "taken.yaml").write_text("existing: true\n", encoding="utf-8")
    with pytest.raises(HTTPException) as exc:
        strategy_api.clone_strategy(
            strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="taken", name="Taken")
        )
    assert exc.value.status_code == 409


# =====================================================================
# P1 #16: Maintenance scripts refuse live scoring.yaml & keep l2_aliases
# =====================================================================

def test_p1_16_maintenance_scripts_safety_and_l2_aliases(tmp_path):
    live_path = PROJECT_ROOT / "config" / "scoring.yaml"
    # Refuse directly overwriting live config/scoring.yaml
    with pytest.raises(ValueError):
        update_scoring_anchors_from_tdx.assert_safe_staging_output(str(live_path), str(tmp_path / "in.yaml"))
    with pytest.raises(ValueError):
        make_scoring_l1_primary.assert_safe_staging_output(str(live_path), str(tmp_path / "in.yaml"))
    # Refuse in-place overwrite of input
    sample_in = tmp_path / "sample_in.yaml"
    sample_in.write_text("l2_aliases: {}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        make_scoring_l1_primary.assert_safe_staging_output(str(sample_in), str(sample_in))

    # Staging run preserves canonical l2_aliases key (never renames to l2_alias_map)
    cfg_in = _minimal_scoring_cfg()
    cfg_in["l2_alias_map"] = {"旧别名": "新行业"}
    sample_in.write_text(yaml.safe_dump(cfg_in, allow_unicode=True), encoding="utf-8")
    staging_out = tmp_path / "staging_out.yaml"
    transformed = make_scoring_l1_primary.unify_anchors_and_aliases(
        make_scoring_l1_primary.load_yaml(sample_in), l2_from_sources=set()
    )
    make_scoring_l1_primary.dump_yaml(transformed, staging_out)
    saved = yaml.safe_load(staging_out.read_text(encoding="utf-8"))
    assert "l2_aliases" in saved
    assert "l2_alias_map" not in saved
    assert saved["l2_aliases"].get("旧别名") == "新行业"
    assert saved["l2_aliases"].get("住宅开发") == "房地产开发"


# =====================================================================
# P1 #6 & P2 #5: production_market single-stock isolation & strict read_only
# =====================================================================

def test_p1_6_and_p2_5_production_market_isolation_and_readonly(tmp_path, monkeypatch):
    ref_db = tmp_path / "reference_data.db"
    db_mod.init_reference_db(str(ref_db))
    monkeypatch.setattr(db_mod, "REFERENCE_DB_PATH", str(ref_db))

    # Create base CSV with 301661.SZ having empty list_date (unlisted)
    csv_path = tmp_path / "stock_industry_base.csv"
    csv_path.write_text(
        "ts_code,name,tdx_l1,tdx_l2,list_date\n"
        "600036.SH,招商银行,银行,全国性银行,20020409\n"
        "301661.SZ,未上市新股,机械,专用设备,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(production_market, "ROOT", tmp_path)
    production_market._REF_CACHE_KEY = None
    production_market._REF_CACHE_DATA.clear()

    class _FakeRepo:
        def latest(self, stock, day):
            if stock == "600036.SH":
                return {"trade_date": day, "close": 35.0, "source": "official"}
            return None

    class _FakeAdapter:
        def reference_metrics(self, stock, day):
            if stock == "600036.SH":
                return {
                    "data": {
                        "latest": 35.0,
                        "trade_date": day,
                        "pct_chg": 1.0,
                        "low_252d": 30.0,
                        "low_756d": 28.0,
                        "low_all": 20.0,
                    }
                }
            raise HTTPException(503, f"missing {stock}")

    @contextmanager
    def _fake_repository():
        yield _FakeRepo(), "2026-11-25", True

    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda cfg=None: "2026-11-25")
    monkeypatch.setattr(production_market, "reference_cache_token", lambda: ("tok-1",))
    monkeypatch.setattr(production_market, "repository", _fake_repository)
    monkeypatch.setattr(production_market, "LocalMarketAdapter", lambda repo: _FakeAdapter())

    excluded: dict[str, str] = {}
    out = production_market.reference_prices(
        ["600036.SH", "301661.SZ", "600999.SH"],
        read_only=True,
        isolate_missing=True,
        excluded_out=excluded,
    )
    assert "600036.SH" in out
    assert out["600036.SH"]["latest"] == 35.0
    assert excluded.get("301661.SZ") == "unlisted_stock_no_trade_history"
    assert excluded.get("600999.SH") == "missing_local_raw_close"

    # read_only=True MUST NOT write anything into reference_price_cache or L1 cache
    conn = sqlite3.connect(str(ref_db))
    cnt = conn.execute("SELECT COUNT(*) FROM reference_price_cache").fetchone()[0]
    conn.close()
    assert cnt == 0
    assert len(production_market._REF_CACHE_DATA) == 0


# =====================================================================
# P1 #8: Rebuy refreshes buy_pb; cycle replay handles MERGE & SPLIT
# =====================================================================

def test_p1_8_rebuy_refreshes_buy_pb_and_cycle_replay(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    conn = sqlite3.connect(str(user_db))
    db_mod._create_tables(conn)
    conn.execute("INSERT INTO brokers (id, name, commission_rate, min_commission, stamp_tax_rate, transfer_fee_rate) VALUES (1, 'B1', 0.0003, 5.0, 0.001, 0.00002)")
    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash) VALUES ('acc1', '主账户', 1, 100000.0, 0.0)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))

    # 1. Buy cycle 1 with buy_pb=0.85 -> Sell all -> Rebuy cycle 2 with buy_pb=1.25
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招商银行",
        trans_type="BUY", price=30.0, amount=100, date="2026-01-10", buy_pb=0.85,
    ))
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招商银行",
        trans_type="SELL", price=36.0, amount=100, date="2026-03-10",
    ))
    conn = sqlite3.connect(str(user_db))
    row_after_clear = conn.execute(
        "SELECT quantity, buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600036.SH'"
    ).fetchone()
    assert row_after_clear[0] == 0
    assert row_after_clear[1] == 0.0
    conn.close()

    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招商银行",
        trans_type="BUY", price=32.0, amount=100, date="2026-06-10", buy_pb=1.25,
    ))
    conn = sqlite3.connect(str(user_db))
    row_rebuy = conn.execute(
        "SELECT quantity, buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600036.SH'"
    ).fetchone()
    assert row_rebuy[0] == 100
    assert row_rebuy[1] == pytest.approx(1.25)

    # 2. MERGE_OUT clears prior cycle + SPLIT scales last_buy_price to current share basis
    conn.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb) "
        "VALUES ('acc1', '600519.SH', '测试合并送转', 2000, 10.0, 20000.0, 1.0)"
    )
    conn.executemany(
        """
        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks)
        VALUES ('acc1', '600519.SH', '测试合并送转', ?, ?, ?, ?, 5.0, 0.0, ?, ?)
        """,
        [
            ("BUY", 100.0, 100, 10000.0, "2025-01-10", ""),
            ("SELL", 180.0, -50, 9000.0, "2025-04-10", "[SELL_TIER:100]"),
            ("MERGE_OUT", 0.0, -50, 0.0, "2025-06-10", "吸收合并转出"),
            ("BUY", 20.0, 1000, 20000.0, "2026-01-15", "新周期建仓"),
            ("SPLIT", 0.0, 1000, 0.0, "2026-05-15", "10送10"),
        ],
    )
    conn.commit()
    conn.close()

    last_buy_map, cycle_sells_map = dashu_inspector._get_holding_trade_history("acc1")
    h519 = last_buy_map["600519.SH"]
    assert cycle_sells_map.get("600519.SH", []) == []  # Old cycle sell cleared by MERGE_OUT!
    assert h519["last_buy_date"] == "2026-01-15"
    # 20.0 adjusted for 1000 -> 2000 share split => 10.0!
    assert h519["last_buy_price"] == pytest.approx(10.0, abs=1e-4)
    assert h519["last_buy_price_cny"] == pytest.approx(10.0, abs=1e-4)


# =====================================================================
# P1 #5, #7, #9, #10 & P2 #1, #2, #4: Full Dashu 4-Step Inspector invariants
# =====================================================================

def test_dashu_inspector_fee_budget_hkd_sell_tiers_pb_guard_freshness_and_median(tmp_path, monkeypatch):
    # 1. P1 #10: Fee + min_commission budget check (audit exact sample: 2001.01 @ 20 -> 0 lots!)
    rates = {"commission_rate": 0.0003, "min_commission": 5.0, "stamp_tax_rate": 0.001, "transfer_fee_rate": 0.00002}
    lots, total_outlay, net_mv, fee_cny = dashu_inspector._suggest_lots_cny(
        2001.01, 2001.01, 20.0, ts_code="600036.SH", broker_rates=rates
    )
    assert lots == 0 and net_mv == 0.0 and total_outlay == 0.0 and fee_cny == 0.0

    # HKD conversion check: 100 HKD * 100 shares * 0.92 = 9200 CNY + min_commission 5.0 = 9205.0
    monkeypatch.setattr(
        dashu_inspector, "to_cny_factor", lambda code: 0.92 if str(code).upper().endswith(".HK") else 1.0
    )
    hk_lots, hk_outlay, hk_mv, hk_fee = dashu_inspector._suggest_lots_cny(
        9500.0, 9500.0, 100.0, ts_code="00700.HK", broker_rates=rates
    )
    assert hk_lots == 1
    assert hk_mv == pytest.approx(9200.0, abs=0.01)
    assert hk_outlay == pytest.approx(9205.0, abs=0.05)
    assert hk_fee == pytest.approx(5.0, abs=0.05)

    # 2. Full end-to-end inspect_account() test covering P1 #5, #7, #9, #10 & P2 #1, #2, #4
    user_db = tmp_path / "user_data.db"
    conn = sqlite3.connect(str(user_db))
    db_mod._create_tables(conn)
    conn.execute("INSERT INTO brokers (id, name, commission_rate, min_commission, stamp_tax_rate, transfer_fee_rate) VALUES (1, 'B1', 0.0003, 5.0, 0.001, 0.00002)")
    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash) VALUES ('acc1', '测试户', 1, 50000.0, 0.0)")
    # Two ordinary partial sells at 11 and 12 (NOT reaching +100% from 10) for 600001.SH!
    conn.executemany(
        """
        INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks)
        VALUES ('acc1', '600001.SH', '普通减仓股', ?, ?, ?, ?, 5.0, 0.0, ?, '')
        """,
        [
            ("BUY", 10.0, 1000, 10000.0, "2026-01-10"),
            ("SELL", 11.0, -100, 1100.0, "2026-03-10"),
            ("SELL", 12.0, -100, 1200.0, "2026-04-10"),
            # Negative PB holding with BUY @ 20.0 (dropped to 15.0 = -25%)
        ],
    )
    conn.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
        "VALUES ('acc1', '600002.SH', '负PB股', 'BUY', 20.0, 500, 10000.0, 5.0, 0.0, '2026-02-01', '')"
    )
    conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb) VALUES ('acc1', '600001.SH', '普通减仓股', 800, 10.0, 8000.0, 0.8)")
    conn.execute("INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb) VALUES ('acc1', '600002.SH', '负PB股', 500, 20.0, 10000.0, 0.0)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))

    # Historical 1Y low on 2026-03-10 and 2026-04-10 was 10.0 -> sells at 11 (+10%) & 12 (+20%) did NOT trigger +100%
    monkeypatch.setattr(
        dashu_inspector,
        "_lookup_historical_sell_1y_lows",
        lambda pairs: {("600001.SH", "2026-03-10"): 10.0, ("600001.SH", "2026-04-10"): 10.0},
    )

    fake_cfg = {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {
                "max_industry_pct": 5.0,
                "max_total_position_pct": 90.0,
                "min_portfolio_count": 30,
            },
        },
        "sell_rules": {
            "method": "from_1y_low",
            "reinvest_sell_proceeds": True,
            "from_1y_low": {
                "thresholds": [
                    {"rise_pct": 100.0, "sell_ratio": 0.5},
                    {"rise_pct": 200.0, "sell_ratio": 0.5},
                    {"rise_pct": 400.0, "sell_ratio": 0.5},
                ],
            },
        },
        "other_rules": {
            "no_stop_loss": True,
            "no_chase_rise": True,
            "max_chase_rise_pct": 50.0,
            "reinvest_sell_proceeds": True,
        },
    }
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: fake_cfg)
    monkeypatch.setattr(
        dashu_inspector,
        "_get_latest_market_pb",
        lambda: {
            "market_pb": 1.5,
            "trade_date": "2026-11-25",
            "expected_trade_date": "2026-11-25",
            "stale": False,
            "warnings": [],
            "source": "market_aggregate_current",
        },
    )

    # Holdings:
    # - 600001.SH: price=30, rise_from_1y_low_pct=200.0 (low=10), PB=0.8, PE=10 (ROE=8%)
    # - 600002.SH: price=15 (dropped 25% from 20), PB=-1.0, PE=8.0 -> MUST NOT add even with min_roe_add=0!
    # - 600003.SH: PB=1.2, PE=10.0 (ROE=12%) -> even-count ROE median of [8%, 12%] MUST be 10.0%!
    fake_holdings_resp = {
        "status": "success",
        "account_name": "测试户",
        "total_assets": 82500.0,
        "total_market_value": 32500.0,
        "cash_balance": 50000.0,
        "reserve_cash": 0.0,
        "data": [
            {
                "ts_code": "600001.SH", "name": "普通减仓股", "industry": "银行", "industry_l1": "银行",
                "quantity": 800, "price": 30.0, "cost": 10.0, "market_value": 24000.0,
                "pb": 0.8, "pe": 10.0, "rise_from_1y_low_pct": 200.0, "buy_pb": 0.8,
            },
            {
                "ts_code": "600002.SH", "name": "负PB股", "industry": "煤炭", "industry_l1": "煤炭",
                "quantity": 500, "price": 15.0, "cost": 20.0, "market_value": 7500.0,
                "pb": -1.0, "pe": 8.0, "rise_from_1y_low_pct": 5.0, "buy_pb": 0.0,
            },
            {
                "ts_code": "600003.SH", "name": "高ROE股", "industry": "电力", "industry_l1": "电力",
                "quantity": 100, "price": 10.0, "cost": 10.0, "market_value": 1000.0,
                "pb": 1.2, "pe": 10.0, "rise_from_1y_low_pct": 10.0, "buy_pb": 1.2,
            },
        ],
    }

    # Stock pool candidates:
    # - 600010.SH: stale price_date (2026-11-01 < 2026-11-25) -> pending_verification
    # - 600011.SH: missing 1Y low (rise_from_1y_low_pct=None) with no_chase_rise=True -> pending_verification
    # - 600012.SH: boundary ROE PB=0.999999, PE=10 -> exact 9.99999% < 10.0% -> rejected!
    # - 600013.SH: valid fresh candidate PB=1.2, PE=10 (ROE=12%), price=10.0, rise=10% -> admitted!
    fake_pool_resp = {
        "status": "success",
        "data": [
            {
                "ts_code": "600010.SH", "name": "旧价标的", "tdx_l1": "化工", "industry": "化工",
                "latest": 10.0, "price_date": "2026-11-01", "valuation_date": "2026-11-25",
                "pb": 1.2, "pe": 10.0, "rise_from_1y_low_pct": 5.0, "score": 90.0,
            },
            {
                "ts_code": "600011.SH", "name": "缺低点标的", "tdx_l1": "钢铁", "industry": "钢铁",
                "latest": 10.0, "price_date": "2026-11-25", "valuation_date": "2026-11-25",
                "pb": 1.2, "pe": 10.0, "rise_from_1y_low_pct": None, "score": 90.0,
            },
            {
                "ts_code": "600012.SH", "name": "临界ROE标的", "tdx_l1": "有色", "industry": "有色",
                "latest": 10.0, "price_date": "2026-11-25", "valuation_date": "2026-11-25",
                "pb": 0.999999, "pe": 10.0, "rise_from_1y_low_pct": 5.0, "score": 90.0,
            },
            {
                "ts_code": "600013.SH", "name": "合格首仓", "tdx_l1": "医药", "industry": "医药",
                "latest": 10.0, "price_date": "2026-11-25", "valuation_date": "2026-11-25",
                "pb": 1.2, "pe": 10.0, "rise_from_1y_low_pct": 10.0, "score": 92.0,
            },
        ],
    }

    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda cands, dt: (False, {}, set()))
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda account_id: fake_holdings_resp)
    monkeypatch.setattr(stock_pool_api, "get_stock_pool", lambda: fake_pool_resp)

    report = dashu_inspector.inspect_account("acc1", min_roe_buy=10.0, min_roe_add=0.0)
    ov = report["overview"]

    # P1 #7: Two ordinary sells at 11 & 12 MUST NOT suppress the +200% sell tier!
    sells = {s["ts_code"]: s for s in report["sell_candidates"]}
    assert "600001.SH" in sells
    assert "200%" in str(sells["600001.SH"]["stage_label"])

    # P1 #9: Negative PB holding MUST NOT be added even when min_roe_add=0.0!
    assert all(a["ts_code"] != "600002.SH" for a in report["add_candidates"])
    assert any(f["ts_code"] == "600002.SH" for f in report["frozen_holdings"])

    # P1 #5: Stale price_date & missing 1Y low routed to pending_verification; 600013 admitted in primary tier
    new_buy_map = {c["ts_code"]: c for c in report["new_buy_candidates"]}
    pending_codes = {p["ts_code"] for p in report["pending_verification"]}
    assert "600010.SH" not in new_buy_map and "600010.SH" in pending_codes
    assert "600011.SH" not in new_buy_map and "600011.SH" in pending_codes
    assert "600013.SH" in new_buy_map
    # 600012.SH (PB=0.999999, PE=10 -> 9.99999% < 10.0%) must NOT pass the primary 10% tier!
    if "600012.SH" in new_buy_map:
        assert new_buy_map["600012.SH"].get("tier") != "primary"

    # P2 #1: With both min_roe_buy=10.0 & min_roe_add=10.0, 9.99999% ROE is completely excluded!
    report_strict_roe = dashu_inspector.inspect_account("acc1", min_roe_buy=10.0, min_roe_add=10.0)
    strict_codes = [c["ts_code"] for c in report_strict_roe["new_buy_candidates"]]
    assert "600013.SH" in strict_codes
    assert "600012.SH" not in strict_codes

    # P2 #4: Even-count ROE median of [8.0, 12.0] MUST be 10.0 (not 12.0!)
    assert ov["roe_median"] == 10.0

    # P2 #2: min_portfolio_count gap & conditional sell reinvest budget surfaced
    assert ov["min_portfolio_count"] == 30
    assert ov["portfolio_count_gap"] == 27
    assert report["params"]["reinvest_sell_proceeds"] is True
    assert ov["conditional_sell_proceeds"] > 0
    assert ov["conditional_reinvest_budget"] > 0

    # P1 #9b: from_buy_pb with missing buy_pb & negative current PB -> pending_verification (NOT smallest bucket!)
    fake_cfg_pb = dict(fake_cfg)
    fake_cfg_pb["sell_rules"] = {
        "method": "from_buy_pb",
        "from_buy_pb": {
            "thresholds": [
                {"buy_pb_max": 1.0, "rise_pct": 100.0, "sell_ratio": 0.5},
                {"buy_pb_max": 1.5, "rise_pct": 75.0, "sell_ratio": 0.5},
            ],
        },
    }
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: fake_cfg_pb)
    # Give 600002.SH +120% gain from cost but buy_pb=0 & current pb=-1.0
    fake_holdings_resp["data"][1]["price"] = 44.0
    fake_holdings_resp["data"][1]["market_value"] = 22000.0
    report_pb = dashu_inspector.inspect_account("acc1", min_roe_buy=10.0, min_roe_add=0.0)
    assert all(s["ts_code"] != "600002.SH" for s in report_pb["sell_candidates"])
    assert any(p["ts_code"] == "600002.SH" and "sell" in str(p["stage"]) for p in report_pb["pending_verification"])


# =====================================================================
# P1 #11, #12 & P2 #5: industry_valuation finite filter, per-stock/factor
# switching, canonical signature check, explicit asof_missing & zero-write GET
# =====================================================================

def test_p1_11_p1_12_p2_5_industry_valuation_invariants(tmp_path, monkeypatch):
    # 1. P1 #12: +inf excluded from median, count, and window quantiles
    df = pd.DataFrame([
        {"ts_code": "000001.SZ", "trade_date": "2026-11-24", "pb": 0.5, "pe_ttm": 5.0},
        {"ts_code": "000002.SZ", "trade_date": "2026-11-24", "pb": 0.7, "pe_ttm": 9.0},
        {"ts_code": "000003.SZ", "trade_date": "2026-11-24", "pb": float("inf"), "pe_ttm": float("inf")},
    ])
    ind = pd.DataFrame([
        {"ts_code": "000001.SZ", "l1": "银行", "l2": "全国性银行"},
        {"ts_code": "000002.SZ", "l1": "银行", "l2": "全国性银行"},
        {"ts_code": "000003.SZ", "l1": "银行", "l2": "全国性银行"},
    ])
    parts = iv_svc._aggregate_chunk(df, ind, {"全国性银行": "银行"})
    l2 = [p for p in parts if p["level"].iloc[0] == "l2"][0]
    assert int(l2["pb_count"].iloc[0]) == 2
    assert float(l2["pb_median"].iloc[0]) == pytest.approx(0.6)
    assert int(l2["pe_count"].iloc[0]) == 2
    assert float(l2["pe_median"].iloc[0]) == pytest.approx(7.0)

    cur, p0, p10, p20, p50, p80, pct = iv_svc._compute_window_stats(
        pd.Series([1.0, 2.0, float("inf"), 3.0])
    )
    assert cur == 3.0 and p0 == 1.0 and p50 == 2.0 and math.isfinite(p80) and p80 <= 3.0

    # 2. P1 #11: Per-stock/per-factor historical merge + canonical signature rejection -> asof_missing=True
    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.executemany(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES (?, ?, ?, ?, ?)",
        [
            ("600036.SH", "招商银行", "银行", "全国性银行", "全国性银行"),
            ("600585.SH", "海螺水泥", "建材", "水泥", "水泥"),
        ],
    )
    uconn.commit()
    uconn.close()

    market_db = tmp_path / "market.db"
    # Build canonical DB for 2026-11-25 with TAMPERED signatures for both stocks
    _create_canonical_market_db(
        market_db,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 35.0, "pb": 0.9, "pe_ttm": 6.0},
            {"ts_code": "600585.SH", "close": 25.0, "pb": 1.1, "pe_ttm": 10.0},
        ],
        tamper_signature_codes={"600036.SH", "600585.SH"},
    )
    # Add historical 2026-11-24: daily_valuation has BOTH industries & BOTH factors;
    # market_valuation on 2026-11-24 ONLY has 600036.SH verified PB (unverified PE) and NO 600585.SH!
    mconn = sqlite3.connect(str(market_db))
    mconn.execute("CREATE TABLE daily_valuation (ts_code TEXT, trade_date TEXT, pb REAL, pe_ttm REAL)")
    mconn.executemany(
        "INSERT INTO daily_valuation VALUES (?, '2026-11-24', ?, ?)",
        [
            ("600036.SH", 0.80, 5.5),
            ("600585.SH", 1.20, 11.0),
        ],
    )
    mconn.execute(
        """
        INSERT INTO market_valuation
            (ts_code, trade_date, close, pb, pe_ttm, pb_status, pe_status, input_signature, details, calculated_at)
        VALUES ('600036.SH', '2026-11-24', 34.0, 0.75, 99.0, 'verified', 'pending_capital_validation', 'h1', '{}', '2026-11-24')
        """
    )
    mconn.commit()
    mconn.close()

    ref_db = tmp_path / "reference_data.db"
    db_mod.init_reference_db(str(ref_db))

    @contextmanager
    def _fake_market_db():
        c = sqlite3.connect(str(market_db))
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))
    monkeypatch.setattr(db_mod, "REFERENCE_DB_PATH", str(ref_db))
    monkeypatch.setattr(iv_svc, "get_market_db", _fake_market_db)
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda cfg=None: "2026-11-25")

    res = iv_svc.rebuild_industry_valuation(start_year=2026)
    # Canonical day 2026-11-25 had tampered signatures -> asof_date stays locked to 2026-11-25 with asof_missing=True!
    assert res["asof_date"] == "2026-11-25"
    assert res["asof_missing"] is True
    assert res["asof_locked_canonical"] is True

    # Historical 2026-11-24 must preserve per-stock/per-factor switching:
    # - 银行: pb=0.75 (from mv), pe=5.5 (retained from dv!)
    # - 建材: pb=1.20, pe=11.0 (NOT wiped out by partial mv on same day!)
    rconn = sqlite3.connect(str(ref_db))
    rconn.row_factory = sqlite3.Row
    hist_l1 = {
        r["industry"]: dict(r)
        for r in rconn.execute(
            "SELECT * FROM industry_valuation_daily WHERE level='l1' AND trade_date='2026-11-24'"
        ).fetchall()
    }
    assert hist_l1["银行"]["pb_median"] == pytest.approx(0.75)
    assert hist_l1["银行"]["pe_median"] == pytest.approx(5.5)
    assert hist_l1["建材"]["pb_median"] == pytest.approx(1.20)
    assert hist_l1["建材"]["pe_median"] == pytest.approx(11.0)
    rconn.close()

    # 3. P2 #5: Strict read-only GET on chmod 0444 legacy schema DB (missing pb_p0/pe_p0/pb_p10/pe_p10)
    ro_ref = tmp_path / "legacy_ro_ref.db"
    lconn = sqlite3.connect(str(ro_ref))
    lconn.execute(
        """
        CREATE TABLE industry_valuation_summary (
            level TEXT, industry TEXT, parent_l1 TEXT, window_years INTEGER, asof_date TEXT,
            sample_days INTEGER, stock_count INTEGER,
            pb_current REAL, pb_p20 REAL, pb_p50 REAL, pb_p80 REAL, pb_pct REAL,
            pe_current REAL, pe_p20 REAL, pe_p50 REAL, pe_p80 REAL, pe_pct REAL, updated_at TEXT
        )
        """
    )
    lconn.execute(
        """
        INSERT INTO industry_valuation_summary VALUES
            ('l2', '水泥', '建材', 5, '2026-11-25', 10, 0, NULL, 1.0, 1.2, 1.5, NULL, NULL, 8.0, 10.0, 14.0, NULL, '2026-11-25')
        """
    )
    lconn.commit()
    lconn.close()
    os.chmod(ro_ref, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    try:
        monkeypatch.setattr(db_mod, "REFERENCE_DB_PATH", str(ro_ref))
        ro_summary = iv_svc.get_industry_valuation_summary(level="l2", window_years=5)
        assert ro_summary["asof_missing"] is True
        assert len(ro_summary["items"]) == 1
        assert ro_summary["items"][0]["pb_p0"] is None
    finally:
        os.chmod(ro_ref, stat.S_IRUSR | stat.S_IWUSR)


# =====================================================================
# P1 #13: build_portfolio canonical signature check, date-bounded prices & pool reuse guard
# =====================================================================

def test_p1_13_build_portfolio_canonical_signature_and_pool_reuse_guard(tmp_path, monkeypatch):
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "scoring.yaml"
    cfg_raw = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_path.write_text(cfg_raw, encoding="utf-8")
    cfg_hash = hashlib.sha256(cfg_raw.encode("utf-8")).hexdigest()[:16]

    market_db = tmp_path / "market.db"
    sigs = _create_canonical_market_db(
        market_db,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 30.0, "low_1y": 30.0, "pb": 0.5, "pe_ttm": 4.0},
            {"ts_code": "600585.SH", "close": 20.0, "low_1y": 20.0, "pb": 1.0, "pe_ttm": 7.0},
        ],
        tamper_signature_codes={"600585.SH"},  # 600585 tampered -> must be rejected!
        financial_cutoff="2026-11-25",
    )
    # Add a later price on 2026-11-26 (999.0) — date-bounded lookup for 2026-11-25 MUST ignore it!
    mconn = sqlite3.connect(str(market_db))
    mconn.execute(
        "INSERT INTO market_raw_daily VALUES ('600036.SH', '2026-11-26', 999.0, 999.0, 999.0, 999.0, 1000, 10000, 10)"
    )
    mconn.commit()
    mconn.close()

    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.executemany(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES (?, ?, ?, ?, ?)",
        [
            ("600036.SH", "招商银行", "银行", "银行", "银行"),
            ("600585.SH", "海螺水泥", "建材", "水泥", "水泥"),
        ],
    )
    # Put a STALE stock_pool score (42.0) with wrong config_hash -> MUST NOT be reused!
    uconn.execute(
        """
        INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score,
                                pb_score, pe_score, dist_score, valuation_date, valuation_signature,
                                scoring_config_hash, updated_at)
        VALUES ('600036.SH', '招商银行', '银行', 0.5, 4.0, 0.5, 4.0, 42.0, 40.0, 40.0, 50.0,
                '2026-11-25', ?, 'OLD_HASH', '2026-11-25')
        """,
        (sigs["600036.SH"],),
    )
    uconn.commit()
    uconn.close()

    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
    )
    assert plan["status"] == "success"
    assert plan["summary"]["valuation_mode"] == "official_canonical"
    assert plan["summary"]["signature_verified"] is True
    assert plan["summary"]["pool_scores_reused_count"] == 0
    codes = [r["ts_code"] for r in plan["data"]]
    assert codes == ["600036.SH"]  # 600585.SH rejected due to tampered signature!
    row = plan["data"][0]
    assert row["pool_score_reused"] is False
    assert row["score"] == 100.0   # Recomputed live (NOT stale 42.0!)
    assert row["close_price"] == 30.0  # Ignored 2026-11-26 price 999.0!

    # Update stock_pool row to matching date + signature + config_hash + low_252d + scores -> MUST reuse;
    # mismatched score (88.5) or low_252d=NULL MUST NOT reuse!
    uconn = sqlite3.connect(str(user_db))
    uconn.execute(
        "UPDATE stock_pool SET score = 88.5, low_252d = 30.0, dist_score = 100.0, scoring_config_hash = ? WHERE ts_code = '600036.SH'",
        (cfg_hash,),
    )
    uconn.commit()
    uconn.close()
    plan_mismatch = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
    )
    assert plan_mismatch["summary"]["pool_scores_reused_count"] == 0
    assert plan_mismatch["data"][0]["score"] == 100.0

    uconn = sqlite3.connect(str(user_db))
    uconn.execute(
        "UPDATE stock_pool SET score = 100.0, pb_score = 100.0, pe_score = 100.0, dist_score = 100.0, low_252d = NULL, scoring_config_hash = ? WHERE ts_code = '600036.SH'",
        (cfg_hash,),
    )
    uconn.commit()
    uconn.close()
    plan_null_low = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
    )
    assert plan_null_low["summary"]["pool_scores_reused_count"] == 0

    uconn = sqlite3.connect(str(user_db))
    uconn.execute(
        "UPDATE stock_pool SET low_252d = 30.0 WHERE ts_code = '600036.SH'",
    )
    uconn.commit()
    uconn.close()
    plan2 = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
    )
    assert plan2["summary"]["pool_scores_reused_count"] == 1
    assert plan2["data"][0]["pool_score_reused"] is True
    assert plan2["data"][0]["score"] == 100.0

    # Missing canonical date refuses silent fallback to stock_pool and reports signature_verified=False!
    plan_missing = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-26",
    )
    assert plan_missing["status"] == "error"
    assert plan_missing["summary"]["valuation_mode"] == "official_canonical"
    assert plan_missing["summary"]["signature_verified"] is False


# =====================================================================
# P2 #3: stock_pool 3Y bucket respects direction, sorting, fractional scores
# =====================================================================

def test_p2_3_stock_pool_3y_bucket_direction_and_fractional_scores():
    # Unsorted lower_better with fractional score
    buckets_lb = [{"max": 15.0, "score": 75.5}, {"max": 5.0, "score": 98.5}, {"else": 20.5}]
    assert stock_pool_api._apply_dist_buckets(4.0, buckets_lb, direction="lower_better") == 98.5
    assert stock_pool_api._apply_dist_buckets(10.0, buckets_lb, direction="lower_better") == 75.5
    assert stock_pool_api._apply_dist_buckets(25.0, buckets_lb, direction="lower_better") == 20.5

    # higher_better direction respected (no longer hardcoded <=!)
    buckets_hb = [{"min": 20.0, "score": 95.5}, {"min": 10.0, "score": 70.5}, {"else": 15.0}]
    assert stock_pool_api._apply_dist_buckets(25.0, buckets_hb, direction="higher_better") == 95.5
    assert stock_pool_api._apply_dist_buckets(12.0, buckets_hb, direction="higher_better") == 70.5
    assert stock_pool_api._apply_dist_buckets(5.0, buckets_hb, direction="higher_better") == 15.0


# =====================================================================
# P2 #6: Dynamic /market/target-position formula & parameter provenance
# =====================================================================

def test_p2_6_market_target_position_dynamic_formula_and_params(monkeypatch):
    custom_settings = {"pb_bottom": 1.2, "pb_average": 2.2, "max_position": 0.80}
    monkeypatch.setattr(market_api, "get_pb_settings", lambda: custom_settings)
    monkeypatch.setattr(
        market_api,
        "get_current_market",
        lambda: {
            "status": "success",
            "data": {"pb": 1.7, "target_position": 0.4, "target_position_pct": "40.0%", "signal_usable": True},
        },
    )

    resp = market_api.get_target_position()
    assert resp["status"] == "success"
    d = resp["data"]
    assert d["pb"] == 1.7
    assert d["target_position"] == pytest.approx(0.4)
    assert d["target_position_pct"] == "40.0%"
    assert d["formula"] == "clamp((2.2 - PB) / 1 * 80%, 0%, 80%)"
    assert d["formula_params"]["pb_bottom"] == 1.2
    assert d["formula_params"]["pb_average"] == 2.2
    assert d["formula_params"]["max_position"] == 0.80
    assert d["formula_params"]["max_position_pct"] == 80.0
    assert d["params_source"] == "system_settings"


# =====================================================================
# Migration sync check: init_db() & migrate.py stock_pool columns
# =====================================================================

def test_stock_pool_migration_sync_with_init_db(tmp_path, monkeypatch):
    old_db = tmp_path / "old_user.db"
    conn = sqlite3.connect(str(old_db))
    conn.execute("CREATE TABLE stock_pool (ts_code TEXT PRIMARY KEY, name TEXT, score REAL)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(old_db))
    migrate_mod.migrate_stock_pool_score_columns()

    conn = sqlite3.connect(str(old_db))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(stock_pool)").fetchall()}
    conn.close()
    for expected_col in ("anchor_pe", "pb_score", "pe_score", "dist_score",
                         "valuation_date", "valuation_signature", "scoring_config_hash"):
        assert expected_col in cols


# =====================================================================
# Round 2 Comprehensive Regression Tests (all 21 Codex Round 1 findings)
# =====================================================================

def test_r2_p0_01_cli_merge_l2_and_steel_compound_and_dual_alias_maps(tmp_path):
    """P0-01: CLI generate_portfolio merges tdx_l2/anchor_industry even when tdx_l1 exists;
    compound 钢铁-普钢 resolves to 4.0; dual alias maps stay consistent."""
    cfg = _minimal_scoring_cfg()
    cfg["positives"]["pb"]["anchors_by_industry"] = {"全国性银行": 0.5, "普钢": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"全国性银行": 5.0, "钢铁-普钢": 4.0}
    cfg["l2_aliases"] = {"旧水泥": "水泥"}
    cfg["l2_alias_map"] = {"旧银行": "全国性银行"}

    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    # enriched CSV already has tdx_l1, but lacks tdx_l2 and anchor_industry (just like worktree CSV)
    enriched_csv = tmp_path / "market_enriched.csv"
    enriched_csv.write_text(
        "ts_code,name,tdx_l1,pb,pe_ttm\n000001.SZ,平安银行,银行,0.60,5.0\n",
        encoding="utf-8",
    )
    base_csv = tmp_path / "stock_industry_base.csv"
    base_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n000001.SZ,平安银行,银行,全国性银行,全国性银行\n",
        encoding="utf-8",
    )

    df = build_portfolio.generate_portfolio(
        1_000_000,
        0.03,
        config_path=str(cfg_path),
        enriched_path=str(enriched_csv),
        base_path=str(base_csv),
    )
    assert len(df) == 1
    assert float(df.iloc[0]["anchor_pb"]) == pytest.approx(0.5)

    # Compound L1-L2 match for 钢铁-普钢
    aliases = scoring.get_config_l2_aliases(cfg)
    assert aliases["旧水泥"] == "水泥" and aliases["旧银行"] == "全国性银行"
    pe_val, pe_key, pe_src = scoring.resolve_industry_anchor_detail(
        {"tdx_l1": "钢铁", "tdx_l2": "普钢", "anchor_industry": "普钢"},
        "anchor_industry",
        cfg["positives"]["pe_ttm"]["anchors_by_industry"],
        aliases,
        8.0,
    )
    assert pe_val == pytest.approx(4.0)
    assert pe_key == "钢铁-普钢"
    assert pe_src == "l1_l2_compound"

    # Alias map merge hits l2_alias_map even when l2_aliases is non-empty
    pb_val, pb_key, _ = scoring.resolve_industry_anchor_detail(
        {"tdx_l1": "银行", "tdx_l2": "旧银行", "anchor_industry": "旧银行"},
        "anchor_industry",
        cfg["positives"]["pb"]["anchors_by_industry"],
        aliases,
        1.0,
    )
    assert pb_val == pytest.approx(0.5)
    assert pb_key == "全国性银行"


def test_r2_p0_02_unrounded_pb_in_portfolio_plan_and_high_precision_decimal(tmp_path):
    """P0-02: generate_portfolio_plan never re-scores using 3-decimal rounded PB (1.1004 -> 75, NOT 90);
    Decimal comparison handles 30+ digit boundary strings."""
    tiers = [
        {"delta": 0.0, "score": 100},
        {"delta": 0.1, "score": 90},
        {"delta": 0.2, "score": 75},
        {"else": 25},
    ]
    assert scoring.score_anchor_tiers("1.100000000000000000000000000001", "1.0", tiers, tiers_mode="additive") == 75.0
    assert scoring.score_anchor_tiers("1.100000000000000000000000000000", "1.0", tiers, tiers_mode="additive") == 90.0

    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["tiers_mode"] = "additive"
    cfg["positives"]["pb"]["tiers"] = tiers
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    market_db = tmp_path / "market.db"
    _create_canonical_market_db(
        market_db,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600585.SH", "close": 20.0, "low_1y": 19.5, "pb": 1.1004, "pe_ttm": 5.0},
        ],
    )
    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600585.SH', '海螺水泥', '建材', '水泥', '水泥')"
    )
    uconn.commit()
    uconn.close()

    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
    )
    assert plan["status"] == "success"
    row = plan["data"][0]
    assert row["pb"] == 1.1  # display rounded
    assert row["pb_score"] == 75.0  # scored from unrounded 1.1004, NOT 90.0!


def test_r2_p1_01_reject_numpy_bool_and_pydantic_bool_json():
    """P1-01: numpy.bool_ rejected in scoring.py; JSON bool rejected by Pydantic models."""
    import numpy as np
    from pydantic import ValidationError
    from web.backend.api import industry_valuation as iv_api

    assert scoring.to_float(np.bool_(True)) is None
    assert scoring.to_float(np.bool_(False)) is None
    tiers = [{"delta": 0.0, "score": 100}, {"else": 25}]
    assert scoring.score_anchor_tiers(np.bool_(True), 1.0, tiers, tiers_mode="additive") is None

    with pytest.raises(ValidationError):
        settings_api.PbAnchorsUpdate(anchor_default=True)
    with pytest.raises(ValidationError):
        settings_api.PbAnchorsUpdate(anchors_by_industry={"银行": True})
    with pytest.raises(ValidationError):
        settings_api.ScoringConfigUpdate(min_total_score=True)
    with pytest.raises(ValidationError):
        iv_api.ApplyAnchorRequest(industry="银行", metric="pb", value=True, expected_hash="abc")


def test_r2_p1_02_score_candidates_min_market_cap_and_default_ratio_mode(tmp_path):
    """P1-02: score_candidates filters exclusions.min_market_cap and defaults tiers_mode to ratio."""
    import score_candidates

    enriched_csv = tmp_path / "enriched.csv"
    enriched_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,market_cap\n"
        "600001.SH,小市值股,银行,银行,银行,0.50,4.0,1.0,100\n"
        "600002.SH,大市值股,银行,银行,银行,0.60,4.0,1.0,300\n",
        encoding="utf-8",
    )
    out_csv = tmp_path / "out.csv"

    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    # Deliberately omit tiers_mode to verify default is "ratio" (matching scoring.py)
    cfg["positives"]["pb"].pop("tiers_mode", None)
    cfg["positives"]["pe_ttm"].pop("tiers_mode", None)
    cfg["exclusions"] = {"min_market_cap": 200}
    cfg["universe"] = {"base_file": str(enriched_csv), "enriched_file": str(enriched_csv)}
    cfg["outputs"]["file_scored"] = str(out_csv)
    cfg["outputs"]["file_three_pos"] = str(tmp_path / "three.csv")
    cfg["outputs"]["file_rejected"] = str(tmp_path / "rejected.csv")
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    old_argv = sys.argv
    try:
        sys.argv = ["score_candidates.py", "--cfg", str(cfg_path)]
        score_candidates.main()
    finally:
        sys.argv = old_argv

    res = pd.read_csv(out_csv)
    assert list(res["ts_code"]) == ["600002.SH"]
    assert float(res.iloc[0]["score_pb"]) == 75.0  # ratio mode: (0.60 - 0.50) / 0.50 = 0.20 -> 75


def test_r2_p1_03_db_risk_flags_plus_csv_major_event_text_supplement(tmp_path):
    """P1-03: DB risk_flags priority preserved while matching major_event_text from DB AND CSV supplement."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["major_events"] = {
        "st_flag_field": "is_st",
        "major_flag_field": "has_major_event",
        "keywords": ["立案调查"],
        "source_file": "risk_flags.csv",
    }
    cfg["negatives"] = {
        "treat_missing_as_pass": False,
        "debt_ratio": {"field_pct": "debt_ratio_pct", "condition": "below_industry_median"},
    }
    cfg_path = cfg_dir / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    base_csv = tmp_path / "base.csv"
    base_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600001.SH,正常甲,建材,水泥,水泥\n"
        "600002.SH,正常乙,建材,水泥,水泥\n"
        "600003.SH,正常丙,建材,水泥,水泥\n",
        encoding="utf-8",
    )
    enriched_csv = tmp_path / "enriched.csv"
    enriched_csv.write_text(
        "ts_code,pb,pe_ttm,rise_from_1y_low_pct\n"
        "600001.SH,0.8,5.0,2.0\n"
        "600002.SH,0.8,5.0,2.0\n"
        "600003.SH,0.8,5.0,2.0\n",
        encoding="utf-8",
    )
    # Risk CSV has conflicting ok_debt=0 for 600003 (DB ok_debt=1 must win!) AND major_event_text for 600001
    risk_csv = cfg_dir / "risk_flags.csv"
    risk_csv.write_text(
        "ts_code,ok_debt,major_event_text\n"
        "600001.SH,1,公司因信息披露违法收到立案调查通知书\n"
        "600002.SH,1,\n"
        "600003.SH,0,\n",
        encoding="utf-8",
    )

    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.executemany(
        """
        INSERT INTO risk_flags
            (ts_code, ok_debt, ok_goodwill, ok_pledge, is_st, has_major_event, major_event_text, risk_level)
        VALUES (?, 1, 1, 1, 0, 0, ?, 'low')
        """,
        [
            ("600001.SH", ""),
            ("600002.SH", "收到证监会立案调查决定书"),
            ("600003.SH", ""),
        ],
    )
    uconn.commit()
    uconn.close()

    res = scoring.run_scoring(
        config_path=str(cfg_path),
        base_path=str(base_csv),
        enriched_path=str(enriched_csv),
        user_db_path=str(user_db),
        write_csv=False,
    )
    assert res["risk_source"] == "risk_flags"
    # 600001 excluded via CSV text supplement; 600002 excluded via DB major_event_text;
    # 600003 KEPT because DB ok_debt=1 overrides CSV ok_debt=0!
    assert res["pool_count"] == 1
    uconn = sqlite3.connect(str(user_db))
    codes = [r[0] for r in uconn.execute("SELECT ts_code FROM stock_pool").fetchall()]
    uconn.close()
    assert codes == ["600003.SH"]


def test_r2_p1_04_settings_schema_completeness_and_overflow_400(tmp_path, monkeypatch):
    """P1-04: _validate_scoring_yaml rejects missing positives.pb, missing distance_from_1y_low,
    null negatives/outputs, and overflowing ints -> HTTP 400 via API, not 500."""
    base = _minimal_scoring_cfg()

    for mutate in (
        lambda c: c["positives"].pop("pb"),
        lambda c: c["positives"].pop("distance_from_1y_low"),
        lambda c: c.__setitem__("negatives", None),
        lambda c: c.__setitem__("outputs", None),
        lambda c: c["positives"]["pb"].__setitem__("anchor_default", 10**400),
    ):
        cand = yaml.safe_load(yaml.safe_dump(base))
        mutate(cand)
        with pytest.raises(ValueError):
            settings_api._validate_scoring_yaml(cand)

    # Also verify HTTP 400 (not 500 OverflowError) through update_scoring_rules endpoint!
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    live_text = yaml.safe_dump(base, allow_unicode=True)
    (cfg_dir / "scoring.yaml").write_text(live_text, encoding="utf-8")
    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(tmp_path))
    h = settings_api._scoring_yaml_hash(live_text)
    bad_yaml = live_text.replace("anchor_default: 1.0", f"anchor_default: {10**400}")
    with pytest.raises(HTTPException) as exc:
        settings_api.update_scoring_rules(settings_api.ScoringRulesUpdate(content=bad_yaml, expected_hash=h))
    assert exc.value.status_code == 400


def test_r2_p1_05_dashu_fail_closed_canonical_and_strict_dates(tmp_path, monkeypatch):
    """P1-05: canonical verification fails closed on missing DB/tables; empty/invalid/stale/future dates go to pending."""
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(db_mod, "MARKET_DB_PATH", str(tmp_path / "nonexistent_market.db"))

    active, verified, no_trade_codes = dashu_inspector._verify_pool_candidates_canonical(
        [{"ts_code": "600036.SH"}], "2026-11-25"
    )
    assert active is True  # Fail-closed! NEVER False!
    assert verified == {}
    assert no_trade_codes == set()

    # Empty market.db missing canonical tables -> ALSO fail-closed!
    empty_mdb = tmp_path / "empty_market.db"
    sqlite3.connect(str(empty_mdb)).close()
    monkeypatch.setattr(db_mod, "MARKET_DB_PATH", str(empty_mdb))
    active2, verified2, no_trade2 = dashu_inspector._verify_pool_candidates_canonical(
        [{"ts_code": "600036.SH"}], "2026-11-25"
    )
    assert active2 is True
    assert verified2 == {}
    assert no_trade2 == set()

    # Strict date checks in inspect_account Step 4
    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.execute(
        "INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_p105', '测试户', 200000, 0)"
    )
    uconn.commit()
    uconn.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": False, "canonical_valuation": False})
    monkeypatch.setattr(
        dashu_inspector,
        "_get_latest_market_pb",
        lambda: {"market_pb": 1.4, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [], "source": "test"},
    )
    monkeypatch.setattr(
        analysis_api,
        "_analyze_holdings_impl",
        lambda acc_id, **kw: {
            "status": "success",
            "holdings": [],
            "total_assets": 200000.0,
            "effective_total_assets": 200000.0,
            "total_market_value": 0.0,
            "cash_balance": 200000.0,
            "reserve_cash": 0.0,
        },
    )
    # 4 candidates with empty, invalid, stale, and future price_date -> ALL must go to pending_verification!
    monkeypatch.setattr(
        stock_pool_api,
        "load_stock_pool",
        lambda **kw: {
            "status": "success",
            "data": [
                {"ts_code": "600001.SH", "name": "空日期", "tdx_l1": "银行", "pb": 0.6, "pe": 5.0, "score": 95, "latest": 10.0, "rise_from_1y_low_pct": 5.0, "price_date": "", "valuation_date": "2026-11-25"},
                {"ts_code": "600002.SH", "name": "坏日期", "tdx_l1": "煤炭", "pb": 0.6, "pe": 5.0, "score": 95, "latest": 10.0, "rise_from_1y_low_pct": 5.0, "price_date": "not-a-date", "valuation_date": "2026-11-25"},
                {"ts_code": "600003.SH", "name": "旧日期", "tdx_l1": "建材", "pb": 0.6, "pe": 5.0, "score": 95, "latest": 10.0, "rise_from_1y_low_pct": 5.0, "price_date": "2026-11-24", "valuation_date": "2026-11-25"},
                {"ts_code": "600004.SH", "name": "未来日", "tdx_l1": "医药", "pb": 0.6, "pe": 5.0, "score": 95, "latest": 10.0, "rise_from_1y_low_pct": 5.0, "price_date": "2026-11-26", "valuation_date": "2026-11-25"},
                {"ts_code": "600005.SH", "name": "空估日", "tdx_l1": "钢铁", "pb": 0.6, "pe": 5.0, "score": 95, "latest": 10.0, "rise_from_1y_low_pct": 5.0, "price_date": "2026-11-25", "valuation_date": ""},
            ],
        },
    )
    res = dashu_inspector.inspect_account("acc_p105")
    assert res["new_buy_candidates"] == []
    pending_codes = {p["ts_code"] for p in res["pending_verification"]}
    assert {"600001.SH", "600002.SH", "600003.SH", "600004.SH", "600005.SH"}.issubset(pending_codes)


def test_r2_p1_06_production_market_unlisted_blocked_before_cache(monkeypatch):
    """P1-06: unlisted stock excluded BEFORE L1 cache & repository lookup even if bar exists."""
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_database": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda cfg=None: "2026-11-25")
    monkeypatch.setattr(production_market, "reference_cache_token", lambda: ("2026-11-25", "tok"))
    monkeypatch.setattr(production_market, "_unlisted_codes_as_of", lambda day: {"603999.SH"})

    tok_hash = production_market._token_digest(("2026-11-25", "tok"))
    old_key = production_market._REF_CACHE_KEY
    old_data = dict(production_market._REF_CACHE_DATA)
    try:
        # Pre-seed L1 cache with BOTH listed and unlisted stocks!
        production_market._REF_CACHE_KEY = ("2026-11-25", tok_hash)
        production_market._REF_CACHE_DATA = {
            "600036.SH": {"latest": 35.0, "trade_date": "2026-11-25"},
            "603999.SH": {"latest": 12.0, "trade_date": "2026-11-25"},
        }
        excluded = {}
        out = production_market.reference_prices(
            ["600036.SH", "603999.SH"],
            read_only=True,
            isolate_missing=True,
            excluded_out=excluded,
        )
        assert "600036.SH" in out
        assert "603999.SH" not in out
        assert excluded["603999.SH"] == "unlisted_stock_no_trade_history"
    finally:
        production_market._REF_CACHE_KEY = old_key
        production_market._REF_CACHE_DATA = old_data


def test_r2_p1_07_dashu_sell_evidence_scoping_and_sell_threshold_pct(tmp_path, monkeypatch):
    """P1-07: strategy_decisions reads sell_threshold_pct & sell_method, strictly scoped by account_id & strategy_id."""
    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc_a', '账户A', 10000)")
    uconn.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_a', '600036.SH', '招商银行', 1000, 20.0, 20000.0)"
    )
    uconn.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, date, price, amount, total_amt, fee, stamp_tax) "
        "VALUES ('acc_a', '600036.SH', '招商银行', 'BUY', '2026-01-10', 20.0, 1000, 20000.0, 5.0, 0.0)"
    )
    # Run 1: SAME account + SAME strategy (dashu_v1) + sell_threshold_pct=100, sell_method=from_1y_low
    uconn.execute(
        "INSERT INTO strategy_runs (id, strategy_id, account_id, run_date, status) "
        "VALUES (1, 'dashu_v1', 'acc_a', '2026-06-01', 'completed')"
    )
    uconn.execute(
        "INSERT INTO strategy_decisions (run_id, strategy_id, account_id, run_date, ts_code, action, status, explain_json) "
        "VALUES (1, 'dashu_v1', 'acc_a', '2026-06-01', '600036.SH', 'SELL', 'executed', ?)",
        (json.dumps({"sell_threshold_pct": 100, "sell_method": "from_1y_low"}),),
    )
    # Run 2: DIFFERENT strategy + account_id IS NULL + sell_threshold_pct=400 -> MUST BE IGNORED!
    uconn.execute(
        "INSERT INTO strategy_runs (id, strategy_id, account_id, run_date, status) "
        "VALUES (2, 'other_strat', NULL, '2026-06-02', 'completed')"
    )
    uconn.execute(
        "INSERT INTO strategy_decisions (run_id, strategy_id, account_id, run_date, ts_code, action, status, explain_json) "
        "VALUES (2, 'other_strat', NULL, '2026-06-02', '600036.SH', 'SELL', 'executed', ?)",
        (json.dumps({"sell_threshold_pct": 400, "sell_method": "from_1y_low"}),),
    )
    uconn.commit()
    uconn.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))
    last_buy, _ = dashu_inspector._get_holding_trade_history("acc_a", strategy_id="dashu_v1")
    h = last_buy["600036.SH"]
    assert h["executed_decisions"] == [
        {"run_date": "2026-06-01", "tier_pct": 100.0, "sell_method": "from_1y_low"}
    ]
    assert h["executed_decision_tiers"] == [100.0]  # 400 from other_strat/NULL account is NOT included!


def test_r2_p1_08_backdated_clear_restores_cycle2_buy_pb_and_merge_in_and_sell_fee(tmp_path, monkeypatch):
    """P1-08 + Extra P2: backdated SELL clearing cycle 1 restores cycle 2 buy_pb=1.25;
    MERGE_IN reads inherited_cost; sell fee on 524.99 rounds to 5.53."""
    from web.backend.api import transactions as txn_api

    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc_pb', '回放户', 100000)")
    uconn.commit()
    uconn.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))
    # 1. Jan BUY PB=0.85
    txn_api.create_transaction(
        "acc_pb",
        txn_api.TransactionCreate(
            ts_code="600036.SH", name="招商银行",
            trans_type="BUY", date="2026-01-10", price=10.0, amount=100, buy_pb=0.85,
        ),
    )
    # 2. Jun BUY PB=1.25
    txn_api.create_transaction(
        "acc_pb",
        txn_api.TransactionCreate(
            ts_code="600036.SH", name="招商银行",
            trans_type="BUY", date="2026-06-10", price=12.0, amount=100, buy_pb=1.25,
        ),
    )
    # 3. Backdated Mar SELL 100 -> clears Cycle 1 (Jan BUY); active cycle starts at Jun BUY (buy_pb=1.25)!
    txn_api.create_transaction(
        "acc_pb",
        txn_api.TransactionCreate(
            ts_code="600036.SH", name="招商银行",
            trans_type="SELL", date="2026-03-10", price=11.0, amount=100,
        ),
    )
    uconn = sqlite3.connect(str(user_db))
    uconn.row_factory = sqlite3.Row
    hrow = uconn.execute(
        "SELECT quantity, buy_pb FROM holdings WHERE account_id='acc_pb' AND ts_code='600036.SH'"
    ).fetchone()
    assert int(hrow["quantity"]) == 100
    assert float(hrow["buy_pb"]) == pytest.approx(1.25)

    # MERGE_IN inherited_cost in dashu_inspector._get_holding_trade_history
    uconn.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_pb', '601398.SH', '工商银行', 200, 6.0, 1200.0)"
    )
    uconn.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, date, price, amount, total_amt, fee, stamp_tax, inherited_cost) "
        "VALUES ('acc_pb', '601398.SH', '工商银行', 'MERGE_IN', '2026-05-01', 0.0, 200, 0.0, 0.0, 0.0, 1200.0)"
    )
    uconn.commit()
    uconn.close()

    last_buy, _ = dashu_inspector._get_holding_trade_history("acc_pb")
    assert last_buy["601398.SH"]["last_buy_price_cny"] == pytest.approx(6.0)  # 1200 / 200

    # Extra P2: sell fee separate rounding matches transactions.py (524.99 -> 5.53, NOT 5.54!)
    rates = {
        "commission_rate": 0.00025,
        "min_commission": 5.0,
        "stamp_tax_rate": 0.001,
        "transfer_fee_rate": 0.00001,
    }
    net_cny, gross_cny, fees_cny = dashu_inspector._calc_sell_net_cny(
        100, 5.2499, ts_code="600036.SH", broker_rates=rates
    )
    assert gross_cny == pytest.approx(524.99)
    assert fees_cny == pytest.approx(5.53)
    assert net_cny == pytest.approx(519.46)


def test_r2_p1_11_single_factor_pb_pe_and_stale_get_invalidation(tmp_path, monkeypatch):
    """P1-11: PB-only and PE-only _aggregate_chunk succeed; GET invalidates cache when day or stamp changes."""
    ind = pd.DataFrame([{"ts_code": "600036.SH", "l1": "银行", "l2": "全国性银行"}])
    # PB-only (all PE NaN)
    pb_only = pd.DataFrame([{"ts_code": "600036.SH", "trade_date": "2026-11-25", "pb": 0.7, "pe_ttm": float("nan")}])
    parts_pb = iv_svc._aggregate_chunk(pb_only, ind, {"全国性银行": "银行"})
    assert len(parts_pb) == 2
    assert float(parts_pb[0]["pb_median"].iloc[0]) == pytest.approx(0.7)
    assert int(parts_pb[0]["pe_count"].iloc[0]) == 0

    # PE-only (all PB NaN)
    pe_only = pd.DataFrame([{"ts_code": "600036.SH", "trade_date": "2026-11-25", "pb": float("nan"), "pe_ttm": 5.5}])
    parts_pe = iv_svc._aggregate_chunk(pe_only, ind, {"全国性银行": "银行"})
    assert len(parts_pe) == 2
    assert float(parts_pe[0]["pe_median"].iloc[0]) == pytest.approx(5.5)
    assert int(parts_pe[0]["pb_count"].iloc[0]) == 0

    # Rebuild on 2026-11-25, verify fresh GET, then advance official day & mutate input -> GET marks stale!
    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600036.SH', '招商银行', '银行', '全国性银行', '全国性银行')"
    )
    uconn.commit()
    uconn.close()

    market_db = tmp_path / "market.db"
    _create_canonical_market_db(
        market_db,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 35.0, "pb": 0.85, "pe_ttm": 5.8}],
    )
    ref_db = tmp_path / "reference_data.db"
    db_mod.init_reference_db(str(ref_db))

    @contextmanager
    def _fake_market_db():
        c = sqlite3.connect(str(market_db))
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    current_day = {"day": "2026-11-25"}
    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))
    monkeypatch.setattr(db_mod, "REFERENCE_DB_PATH", str(ref_db))
    monkeypatch.setattr(iv_svc, "get_market_db", _fake_market_db)
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda cfg=None: current_day["day"])

    res = iv_svc.rebuild_industry_valuation(start_year=2026)
    assert res["source_stamp"]
    assert res["available_factors"] == ["pb", "pe"]

    fresh = iv_svc.get_industry_valuation_summary(level="l2", window_years=5)
    assert fresh["asof_stale"] is False
    assert fresh["asof_missing"] is False
    assert fresh["items"][0]["pb_current"] == pytest.approx(0.85)

    # Official day advances -> GET marks stale & clears current values while preserving P50!
    current_day["day"] = "2026-11-26"
    stale_day = iv_svc.get_industry_valuation_summary(level="l2", window_years=5)
    assert stale_day["asof_stale"] is True
    assert stale_day["asof_missing"] is True
    assert stale_day["stale_reason"] == "asof_date_changed"
    assert stale_day["items"][0]["pb_current"] is None
    assert stale_day["items"][0]["pb_p50"] == pytest.approx(0.85)

    hist_stale = iv_svc.get_industry_valuation_history(level="l2", industry="全国性银行", window_years=5)
    assert hist_stale["asof_stale"] is True
    assert hist_stale["summary"]["pb_current"] is None

    # Same day, mutate market_raw_daily.close -> source_stamp changes -> GET marks stale!
    current_day["day"] = "2026-11-25"
    mconn = sqlite3.connect(str(market_db))
    mconn.execute("UPDATE market_raw_daily SET close = 36.0 WHERE ts_code='600036.SH' AND trade_date='2026-11-25'")
    mconn.commit()
    mconn.close()
    stale_sig = iv_svc.get_industry_valuation_summary(level="l2", window_years=5)
    assert stale_sig["asof_stale"] is True
    assert stale_sig["stale_reason"] == "source_signature_changed"
    assert stale_sig["items"][0]["pb_current"] is None


def test_r2_p1_13_official_mode_no_downgrade_qfq_1y_low_before_top_n_and_export_sig(tmp_path):
    """P1-13: official_mode refuses silent downgrade; QFQ 1Y low computed BEFORE min_score & Top-N;
    exact-date close enforced; valuation_export emits valuation_date & valuation_signature."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    user_db = tmp_path / "user_data.db"
    uconn = sqlite3.connect(str(user_db))
    db_mod._create_tables(uconn)
    uconn.executemany(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES (?, ?, ?, ?, ?)",
        [
            ("600036.SH", "拆股低位", "银行", "银行", "银行"),
            ("601398.SH", "高位股", "银行", "银行", "银行"),
        ],
    )
    uconn.commit()
    uconn.close()

    # 1. Missing market.db with official_mode=True -> MUST error (never downgrade to stock_pool/CSV!)
    err_plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(tmp_path / "missing_market.db"),
        official_mode=True,
    )
    assert err_plan["status"] == "error"
    assert err_plan["summary"]["valuation_mode"] == "official_canonical"

    # 2. QFQ 1Y low with 10-for-10 split + ranking BEFORE Top-N=1!
    # 600036.SH: PB=0.55 (pb_score=90), PE=4.0 (pe_score=100), pre-split low=19.8 on 2026-06-01,
    #            10-for-10 split on 2026-09-01 -> QFQ low=9.90, close=10.0 on 2026-11-25 -> rise=1.01% (dist=100)
    #            => full score = 0.4*90 + 0.4*100 + 0.2*100 = 96.0!
    #            (Without 1Y low: 95.0, which is LOWER than 601398.SH's 97.5!)
    # 601398.SH: PB=0.50 (pb_score=100), PE=4.4 (pe_score=90), low=5.0, close=10.0 -> rise=100% (dist=25)
    #            => full score = 0.4*100 + 0.4*90 + 0.2*25 = 81.0!
    #            (Without 1Y low: 95.0, or with PB=0.50, PE=4.0 -> 100.0 vs 95.0, so 600036 would be DROPPED!)
    # Let's make 601398.SH have PB=0.50(100), PE=4.0(100), rise=100%(dist=25) -> full score = 85.0,
    # whereas WITHOUT 1Y low it had 100.0 > 600036.SH's 95.0!
    market_db = tmp_path / "market.db"
    _create_canonical_market_db(
        market_db,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 10.0, "low_1y": 10.0, "pb": 0.55, "pe_ttm": 4.0},
            {"ts_code": "601398.SH", "close": 10.0, "low_1y": 5.0, "pb": 0.50, "pe_ttm": 4.0},
        ],
    )
    mconn = sqlite3.connect(str(market_db))
    # Replace pre-split bar on 2026-06-01 (raw low=19.8, close=20.0) and insert 10-for-10 split (category=1, value3=10.0)
    mconn.execute(
        "INSERT OR REPLACE INTO market_raw_daily VALUES ('600036.SH', '2026-06-01', 20.0, 20.5, 19.8, 20.0, 1000, 20000, 10)"
    )
    gbbq_ev = {
        "ts_code": "600036.SH",
        "event_date": "2026-09-01",
        "effective_date": "2026-09-01",
        "category": 1,
        "value1": 0.0,
        "value2": 0.0,
        "value3": 10.0,
        "value4": 0.0,
    }
    mconn.execute(
        "INSERT INTO records (source, source_key, ts_code, effective_date, payload) VALUES ('gbbq', 'current', '600036.SH', '2026-09-01', ?)",
        (json.dumps(gbbq_ev),),
    )
    # Also insert a prior-day-only bar for 600000.SH (NO 2026-11-25 bar)
    mconn.execute(
        "INSERT INTO market_raw_daily VALUES ('600000.SH', '2026-11-24', 8.0, 8.0, 8.0, 8.0, 1000, 8000, 10)"
    )
    mconn.commit()
    mconn.close()

    # Exact-date close check rejects 600000.SH (only has 2026-11-24 bar)
    exact_px = build_portfolio._fetch_prices_and_1y_low(
        str(market_db),
        ["600036.SH", "600000.SH"],
        as_of_date="2026-11-25",
        require_exact_date=True,
        use_qfq_1y_low=True,
    )
    assert "600000.SH" not in exact_px
    assert exact_px["600036.SH"]["min_1y_low"] == pytest.approx(9.9)
    assert exact_px["600036.SH"]["rise_from_1y_low_pct"] == pytest.approx(1.01)

    # Full plan with top_n=1 and min_score=90 -> 600036.SH (96.0) MUST beat 601398.SH (85.0)!
    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(user_db),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
        top_n_per_industry=1,
        min_score=90.0,
        official_mode=True,
    )
    assert plan["status"] == "success"
    assert [r["ts_code"] for r in plan["data"]] == ["600036.SH"]
    assert plan["data"][0]["score"] == 96.0


def test_r2_p1_14_crlf_lf_hash_parity(tmp_path):
    """P1-14: CRLF and LF YAML produce identical config_hash across all modules."""
    lf_text = yaml.safe_dump(_minimal_scoring_cfg(), allow_unicode=True)
    crlf_text = lf_text.replace("\n", "\r\n")
    h_lf = scoring.compute_yaml_hash(lf_text.encode("utf-8"))
    h_crlf = scoring.compute_yaml_hash(crlf_text.encode("utf-8"))
    assert h_lf == h_crlf
    assert settings_api._scoring_yaml_hash(crlf_text) == h_lf

    p_crlf = tmp_path / "config" / "scoring.yaml"
    p_crlf.parent.mkdir(parents=True)
    p_crlf.write_bytes(crlf_text.encode("utf-8"))
    with patch.object(iv_svc, "PROJECT_ROOT", str(tmp_path)):
        _, _, _, _, _, _, iv_hash, _, _ = iv_svc._load_scoring_anchors()
    assert iv_hash == h_lf


def test_r2_p1_15_atomic_replace_failure_preserves_live_and_bak(tmp_path, monkeypatch):
    """P1-15: fault-injected os.replace failure during rollback/save preserves BOTH original live and original .bak."""
    # 1. Strategy rollback failure
    live_path = tmp_path / "dashu.yaml"
    bak_path = tmp_path / "dashu.yaml.bak"
    live_path.write_text("live: A\n", encoding="utf-8")
    bak_path.write_text("bak: B\n", encoding="utf-8")

    real_replace = os.replace

    def _fail_live_replace(src, dst):
        if str(dst) == str(live_path):
            raise OSError("injected disk error on live replace")
        return real_replace(src, dst)

    monkeypatch.setattr(strategy_api.os, "replace", _fail_live_replace)
    with pytest.raises(OSError):
        strategy_api._atomic_replace_with_backup(str(live_path), "bak: B\n", "live: A\n")
    assert live_path.read_text(encoding="utf-8") == "live: A\n"
    assert bak_path.read_text(encoding="utf-8") == "bak: B\n"

    # 2. Settings save failure
    s_live = tmp_path / "scoring.yaml"
    s_bak = tmp_path / "scoring.yaml.bak"
    s_live.write_text("live: S1\n", encoding="utf-8")
    s_bak.write_text("bak: S0\n", encoding="utf-8")

    def _fail_settings_replace(src, dst):
        if str(dst) == str(s_live):
            raise OSError("injected disk error on scoring replace")
        return real_replace(src, dst)

    monkeypatch.setattr(settings_api.os, "replace", _fail_settings_replace)
    with pytest.raises(OSError):
        settings_api._atomic_replace_with_backup(str(s_live), "new: S2\n", "live: S1\n")
    assert s_live.read_text(encoding="utf-8") == "live: S1\n"
    assert s_bak.read_text(encoding="utf-8") == "bak: S0\n"


def test_r2_p2_01_p2_03_stock_pool_exact_roe_and_direction(monkeypatch):
    """P2-01 & P2-03: stock_pool emits unrounded roe_ttm_exact and exposes distance_direction."""
    monkeypatch.setattr(production_market, "enabled", lambda: False)
    monkeypatch.setattr(stock_pool_api, "_get_l1_map", lambda: {"600036.SH": "银行"})
    rows = [{"ts_code": "600036.SH", "name": "招商银行", "pb": 1.0, "pe": 10.00001, "pb_score": 90, "pe_score": 90}]
    enriched = stock_pool_api._enrich_pool_rows(rows, read_only=True)
    assert enriched[0]["roe_ttm"] == 10.0  # display 4-decimal rounded
    assert enriched[0]["roe_ttm_exact"] < 10.0  # exact unrounded value fails >= 10% threshold!

    cfg_resp = stock_pool_api.get_scoring_config()
    assert cfg_resp["distance_direction"] in ("lower_better", "higher_better")


def test_r2_p2_05_readonly_db_and_no_retry_dropping_read_only(tmp_path, monkeypatch):
    """P2-05: runtime TypeError in reference_prices is NOT retried without read_only=True;
    fx_rates.get_hkd_cny_rate works strictly read-only on chmod 0444 DBs."""
    from web.backend.services import fx_rates

    calls = []

    class _FakePM:
        def reference_prices(self, codes, *, read_only=False, isolate_missing=False, excluded_out=None):
            calls.append(read_only)
            raise TypeError("runtime bug inside reference_prices")

    with pytest.raises(TypeError):
        analysis_api._call_prod_reference_prices(_FakePM(), ["600036.SH"], read_only=True)
    assert calls == [True]  # called ONCE, NEVER retried with read_only=False!

    calls.clear()
    with pytest.raises(TypeError):
        stock_pool_api._call_reference_prices(_FakePM(), ["600036.SH"], read_only=True)
    assert calls == [True]

    # Strict read-only fx_rates on chmod 0444 reference_data.db & user_data.db
    ref_db = tmp_path / "ro_ref.db"
    db_mod.init_reference_db(str(ref_db))
    rconn = sqlite3.connect(str(ref_db))
    rconn.execute(
        "INSERT INTO fx_rates (trade_date, pair, settle_buy, settle_sell, mid_rate, source, updated_at) "
        "VALUES ('20261125', 'HKDCNY', 0.91, 0.93, 0.92, 'sse', '2026-11-25')"
    )
    rconn.commit()
    rconn.close()
    os.chmod(ref_db, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    try:
        monkeypatch.setattr(db_mod, "REFERENCE_DB_PATH", str(ref_db))
        assert fx_rates.get_hkd_cny_rate("2026-11-25") == pytest.approx(0.92)
    finally:
        os.chmod(ref_db, stat.S_IRUSR | stat.S_IWUSR)


def test_r2_p2_06_market_formula_unrounded_span_and_clamp():
    """P2-06: unrounded span 4e-7 and 14-digit span pick exact fixed-point decimal formula."""
    tiny_span_cfg = {"pb_bottom": 1.0, "pb_average": 1.0000004, "max_position": 0.95}
    pos = market_api.calculate_target_position(1.0000002, settings=tiny_span_cfg)
    assert pos == pytest.approx(0.475)
    meta = market_api.get_target_position_formula_meta(settings=tiny_span_cfg)
    assert meta["formula"] == "clamp((1.0000004 - PB) / 0.0000004 * 95%, 0%, 95%)"
    assert meta["formula_params"]["pb_span"] == pytest.approx(4e-7)

    # 14-digit precision span (Codex R2 repro)
    hi_prec_cfg = {"pb_bottom": 1.0000000000001, "pb_average": 1.0000000000005, "max_position": 0.95}
    assert market_api.calculate_target_position(1.0000000000003, settings=hi_prec_cfg) == pytest.approx(0.475)
    hi_meta = market_api.get_target_position_formula_meta(settings=hi_prec_cfg)
    assert "1.0000000000005" in hi_meta["formula"]
    assert "0.0000000000004" in hi_meta["formula"]

    # Degenerate pb_average <= pb_bottom matches calculate_target_position branch PB < pb_average
    deg_cfg = {"pb_bottom": 1.5, "pb_average": 1.0, "max_position": 0.95}
    assert market_api.calculate_target_position(0.9, settings=deg_cfg) == pytest.approx(0.95)
    assert market_api.calculate_target_position(1.0, settings=deg_cfg) == pytest.approx(0.0)
    deg_meta = market_api.get_target_position_formula_meta(settings=deg_cfg)
    assert deg_meta["formula"] == "PB < 1 ? 95% : 0%"


# ---------------------------------------------------------------------------
# Wave 3 Round 3 Adversarial Regression Tests (all 17 Codex R2 findings)
# ---------------------------------------------------------------------------

@contextmanager
def _sqlite_ctx(db_path):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def test_r3_asgi_nan_inf_overflow_returns_422_never_500():
    """R2 new regression: NaN/Infinity/1e400 over ASGI returns 422 on all 3 routers (even bare FastAPI)."""
    import asyncio
    from fastapi import FastAPI
    from web.backend.security import require_admin_token

    app = FastAPI()
    app.dependency_overrides[require_admin_token] = lambda: None
    app.include_router(iv_api.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")
    app.include_router(strategy_api.router, prefix="/api")

    async def _send(path: str, body: bytes, method: str = "PUT") -> int:
        sent = False
        status_holder = []

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            if msg["type"] == "http.response.start":
                status_holder.append(msg["status"])

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        await app(scope, receive, send)
        return status_holder[0]

    for payload in (
        b'{"anchor_key": "bank", "metric": "pb", "value": NaN}',
        b'{"anchor_key": "bank", "metric": "pb", "value": Infinity}',
        b'{"anchor_key": "bank", "metric": "pb", "value": 1e400}',
    ):
        assert asyncio.run(_send("/api/industry-valuation/apply-anchor", payload, method="PUT")) == 422

    for payload in (
        b'{"anchor_default": NaN, "anchors": {"bank": 0.5}}',
        b'{"anchor_default": 1.0, "anchors": {"bank": Infinity}}',
        b'{"anchor_default": 1e400, "anchors": {"bank": 0.5}}',
    ):
        assert asyncio.run(_send("/api/settings/pb-anchors", payload, method="PUT")) == 422

    for payload in (
        b'{"config": NaN}',
        b'{"config": 1e400}',
    ):
        assert asyncio.run(_send("/api/strategy/dashu_v1/preview", payload, method="POST")) == 422


def test_r3_settings_validation_direction_list_field_list_and_zero_weight_distance():
    """R2 P1-03: direction=[], field=[pb], and zero-weight missing distance_from_1y_low all return 400 (never 500)."""
    base = _minimal_scoring_cfg()

    bad_dir = copy.deepcopy(base)
    bad_dir["positives"]["pb"]["direction"] = []
    with pytest.raises(HTTPException) as e1:
        settings_api.update_scoring_rules(settings_api.ScoringRulesUpdate(content=yaml.safe_dump(bad_dir, allow_unicode=True)))
    assert e1.value.status_code == 400

    bad_field = copy.deepcopy(base)
    bad_field["positives"]["pb"]["field"] = ["pb"]
    with pytest.raises(HTTPException) as e2:
        settings_api.update_scoring_rules(settings_api.ScoringRulesUpdate(content=yaml.safe_dump(bad_field, allow_unicode=True)))
    assert e2.value.status_code == 400

    no_dist = copy.deepcopy(base)
    no_dist["positives"]["weights"]["distance_from_1y_low"] = 0
    no_dist["positives"].pop("distance_from_1y_low")
    with pytest.raises(HTTPException) as e3:
        settings_api.update_scoring_rules(settings_api.ScoringRulesUpdate(content=yaml.safe_dump(no_dist, allow_unicode=True)))
    assert e3.value.status_code == 400


def test_r3_atomic_replace_second_bak_failure_rolls_back_live(tmp_path, monkeypatch):
    """R2 P1-15: failing the 2nd os.replace (.bak) rolls back live target so (live=A, bak=B) stays intact."""
    for mod in (settings_api, strategy_api):
        live = tmp_path / f"{mod.__name__}_live.yaml"
        bak = tmp_path / f"{mod.__name__}_live.yaml.bak"
        live.write_text("A", encoding="utf-8")
        bak.write_text("B", encoding="utf-8")

        real_replace = os.replace
        calls = {"n": 0}

        def _flaky_replace(src, dst):
            calls["n"] += 1
            if str(dst) == str(bak):
                raise OSError("simulated bak replace failure")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", _flaky_replace)
        with pytest.raises(OSError):
            mod._atomic_replace_with_backup(str(live), "C", "A")
        monkeypatch.setattr(os, "replace", real_replace)
        assert live.read_text(encoding="utf-8") == "A"
        assert bak.read_text(encoding="utf-8") == "B"


def test_r3_strategy_clone_db_failure_cleans_up_and_partial_structured_save(tmp_path, monkeypatch):
    """R2 new regressions: clone DB failure rolls back newly created YAML so retry succeeds; partial structured save merges."""
    sdir = tmp_path / "config" / "strategies"
    sdir.mkdir(parents=True)
    src_yaml = sdir / "src_v1.yaml"
    src_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    src_cfg["strategy"]["id"] = "src_v1"
    src_cfg["strategy"]["name"] = "Src"
    src_cfg["other_rules"]["keep_me"] = True
    src_yaml.write_text(yaml.safe_dump(src_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    udb = tmp_path / "user.db"
    uconn = sqlite3.connect(str(udb))
    db_mod._create_tables(uconn)
    uconn.execute(
        "INSERT INTO strategies (id, name, description, config_path, status) VALUES (?, ?, ?, ?, 'active')",
        ("src_v1", "Src", "desc", "config/strategies/src_v1.yaml"),
    )
    uconn.commit()
    uconn.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    # Partial structured save with only other_rules MUST succeed (merges with disk config first)
    cur_hash = strategy_api._config_hash(src_yaml.read_text(encoding="utf-8"))
    resp = strategy_api.update_strategy_config(
        "src_v1",
        strategy_api.StrategyConfigUpdate(
            config={"other_rules": {"no_stop_loss": True, "no_chase_rise": True, "max_chase_rise_pct": 35, "keep_me": False}},
            expected_hash=cur_hash,
        ),
    )
    assert resp["status"] == "success"
    saved = yaml.safe_load(src_yaml.read_text(encoding="utf-8"))
    assert saved["other_rules"]["max_chase_rise_pct"] == 35
    assert saved["buy_rules"]["position_limits"]["max_total_position_pct"] == 66.7

    # Clone where DB INSERT fails must unlink target YAML so retry succeeds (no stuck 409)
    class _FailInsertConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, params=()):
            if "INSERT INTO strategies" in sql:
                raise sqlite3.OperationalError("simulated db failure")
            return self._real.execute(sql, params)

        def cursor(self):
            real_cur = self._real.cursor()

            class _FailCursor:
                def execute(self_c, sql, params=()):
                    if "INSERT INTO strategies" in sql:
                        raise sqlite3.OperationalError("simulated db failure")
                    return real_cur.execute(sql, params)

                def __getattr__(self_c, name):
                    return getattr(real_cur, name)

            return _FailCursor()

        def commit(self):
            return self._real.commit()

        def rollback(self):
            return self._real.rollback()

        def close(self):
            return self._real.close()

        def __setattr__(self, name, value):
            if name == "_real":
                super().__setattr__(name, value)
            else:
                setattr(self._real, name, value)

        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _fail_db():
        c = sqlite3.connect(str(udb))
        c.row_factory = sqlite3.Row
        try:
            yield _FailInsertConn(c)
        finally:
            c.close()

    monkeypatch.setattr(strategy_api, "get_db", _fail_db)
    with pytest.raises(sqlite3.OperationalError):
        strategy_api.clone_strategy(strategy_api.StrategyCloneRequest(source_id="src_v1", new_id="clone_ok", name="Clone"))
    assert not (sdir / "clone_ok.yaml").exists()

    # Retry after DB recovers -> succeeds cleanly!
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))
    ok = strategy_api.clone_strategy(strategy_api.StrategyCloneRequest(source_id="src_v1", new_id="clone_ok", name="Clone"))
    assert ok["status"] == "success"
    assert (sdir / "clone_ok.yaml").exists()


def test_r3_scoring_higher_better_tiny_delta_and_etl_major_event_preserved(tmp_path):
    """R2 P1-04 & P1-01: higher_better delta=1e-65 scores correctly; ETL preserves major_event_text on full refresh."""
    tiers = [{"delta": 1e-65, "score": 100}, {"else": 40}]
    assert scoring.score_anchor_tiers(1.0, 1.0, tiers, direction="higher_better", tiers_mode="additive") == 40.0
    assert scoring.score_anchor_tiers(1.0 + 1e-12, 1.0, tiers, direction="higher_better", tiers_mode="additive") == 100.0

    # ETL _write_risk_flags_db preserves major_event_text across full refresh
    import scripts.etl.etl_financials as etl_fin
    udb = tmp_path / "etl_risk.db"
    c = sqlite3.connect(str(udb))
    c.execute(
        "CREATE TABLE risk_flags (ts_code TEXT PRIMARY KEY, name TEXT, industry TEXT, debt_ratio_pct REAL, "
        "industry_debt_median REAL, ok_debt INTEGER DEFAULT 1, goodwill_intangibles_pct REAL, ok_goodwill INTEGER DEFAULT 1, "
        "controller_pledge_pct REAL, ok_pledge INTEGER DEFAULT 1, is_st INTEGER DEFAULT 0, has_major_event INTEGER DEFAULT 0, "
        "major_event_text TEXT DEFAULT '', risk_level TEXT DEFAULT 'low', negative_count INTEGER DEFAULT 0, updated_at TEXT)"
    )
    c.execute(
        "INSERT INTO risk_flags (ts_code, name, debt_ratio_pct, has_major_event, major_event_text, risk_level, updated_at) "
        "VALUES ('600000.SH', '浦发', 50.0, 1, '重大诉讼风险', 'high', '2026-11-24')"
    )
    c.commit()
    c.close()

    df_in = pd.DataFrame([{
        "ts_code": "600000.SH", "name": "浦发", "industry": "银行", "debt_ratio_pct": 52.0,
        "ok_debt": 1, "ok_goodwill": 1, "ok_pledge": 1, "is_st": 0, "has_major_event": 1, "risk_level": "high", "negative_count": 1,
    }])
    etl_fin._write_risk_flags_db(str(udb), df_in, pool_only=False)
    c2 = sqlite3.connect(str(udb))
    row = c2.execute("SELECT debt_ratio_pct, major_event_text FROM risk_flags WHERE ts_code='600000.SH'").fetchone()
    c2.close()
    assert row[0] == pytest.approx(52.0)
    assert row[1] == "重大诉讼风险"


def test_r3_build_portfolio_30digit_csv_exact_rise_and_unrounded_sort(tmp_path):
    """R2 P0-01/P0-02/P1-13: 30-digit offline CSV PB, exact 10.3004/10 rise -> 90, unrounded pb_rel sort, low_1y change invalidates cache."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"]["银行"] = 1.0
    cfg["positives"]["pb"]["anchors_by_industry"]["水泥"] = 1.0
    cfg["positives"]["distance_from_1y_low"]["buckets"] = [
        {"max": 3.0, "score": 100},
        {"max": 6.0, "score": 90},
        {"else": 25},
    ]
    cfg_raw = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_hash = hashlib.sha256(cfg_raw.encode("utf-8")).hexdigest()[:16]
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(cfg_raw, encoding="utf-8")

    # 30-digit PB just above 1.10 threshold (1.0 + 0.10 = 1.10 -> score 90, 1.1000...001 -> score 75)
    csv_path = tmp_path / "enriched.csv"
    csv_path.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,close\n"
        "600001.SH,A,银行,银行,银行,1.100000000000000000000000000001,4.0,0.0,10.0\n"
        "600002.SH,B,建材,水泥,水泥,0.998,4.0,0.0,10.0\n"
        "600003.SH,C,建材,水泥,水泥,0.999,4.0,0.0,10.0\n",
        encoding="utf-8",
    )

    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        enriched_path=str(csv_path),
        base_path="",
        top_n_per_industry=1,
        rank_by="pb_rel",
        official_mode=False,
        allow_offline_fallback=True,
    )
    by_code = {r["ts_code"]: r for r in plan["data"]}
    assert by_code["600001.SH"]["pb_score"] == 75.0
    # Cement industry picks 600002 (pb_rel=0.998) over 600003 (pb_rel=0.999) despite both rounding to 1.00
    assert "600002.SH" in by_code and "600003.SH" not in by_code

    # Exact rise 10.3004 / 10.0 = 3.004% -> dist_score 90 (not 100 from rounded 3.00%)
    market_db = tmp_path / "m_exact.db"
    sigs = _create_canonical_market_db(
        market_db,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 10.3004, "low_1y": 10.0, "pb": 1.0, "pe_ttm": 4.0}],
    )
    udb = tmp_path / "u_exact.db"
    uconn = sqlite3.connect(str(udb))
    db_mod._create_tables(uconn)
    uconn.execute("INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES ('600036.SH', '招行', '银行', '银行', '银行')")
    # Pre-seed pool score with OLD low_252d=10.30 (dist_score=100) — must NOT be reused when live low_252d is 10.0!
    uconn.execute(
        """
        INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, low_252d, score,
                                pb_score, pe_score, dist_score, valuation_date, valuation_signature,
                                scoring_config_hash, updated_at)
        VALUES ('600036.SH', '招行', '银行', 1.0, 4.0, 1.0, 8.0, 10.30, 88.8, 100.0, 100.0, 100.0,
                '2026-11-25', ?, ?, '2026-11-25')
        """,
        (sigs["600036.SH"], cfg_hash),
    )
    uconn.commit()
    uconn.close()
    plan_ex = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(market_db),
        expected_trade_date="2026-11-25",
        base_path=str(tmp_path / "no_base.csv"),
    )
    assert plan_ex["summary"]["pool_scores_reused_count"] == 0
    assert plan_ex["data"][0]["dist_score"] == 90.0


def test_r3_transactions_three_buy_pb_paths(tmp_path, monkeypatch):
    """R2 P1-08: add-on BUY never fills missing opening buy_pb; legacy closed cycle preserves buy_pb; symbol change clears buy_pb."""
    # Path 1: opening BUY has buy_pb=None, add-on BUY has 1.25 -> active_first_buy_pb stays None
    cyc = tx_api._replay_stock_cycles(
        [
            {"trans_type": "BUY", "amount": 100, "total_amt": 1000, "fee": 5, "stamp_tax": 0, "date": "2026-01-01", "buy_pb": None},
            {"trans_type": "BUY", "amount": 100, "total_amt": 1100, "fee": 5, "stamp_tax": 0, "date": "2026-01-02", "buy_pb": 1.25},
        ],
        ts_code="600000.SH",
    )
    assert cyc["active_first_buy_pb"] is None

    # Path 2: legacy DB with historical closed cycle (transactions.buy_pb NULL) + existing holding buy_pb=1.25 -> preserved on rebuild
    udb = tmp_path / "tx_pb.db"
    c = sqlite3.connect(str(udb))
    c.row_factory = sqlite3.Row
    db_mod._create_tables(c)
    c.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc1', 'A', 100000)")
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600000.SH', '浦发', 100, 10.0, 1000.0, 1.25, '2026-01-01', '2026-01-01')"
    )
    c.executemany(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, buy_pb) "
        "VALUES ('acc1', '600000.SH', '浦发', ?, 10.0, 100, 1000.0, 0, 0, ?, NULL)",
        [("BUY", "2025-01-01"), ("SELL", "2025-06-01"), ("BUY", "2026-01-01")],
    )
    c.commit()
    tx_api._rebuild_single_stock_holdings(c, "acc1", "600000.SH")
    c.commit()
    assert c.execute("SELECT buy_pb FROM holdings WHERE ts_code='600000.SH'").fetchone()[0] == pytest.approx(1.25)
    c.close()

    # Path 3: update_transaction changing ts_code from 600000.SH to 600036.SH clears buy_pb=0.85
    monkeypatch.setattr(tx_api, "get_db", lambda: _sqlite_ctx(udb))
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600585.SH", name="海螺", trans_type="BUY", price=20.0, amount=100, date="2026-01-02", buy_pb=0.85,
    ))
    c2 = sqlite3.connect(str(udb))
    tx_id = c2.execute("SELECT id FROM transactions WHERE ts_code='600585.SH'").fetchone()[0]
    c2.close()
    tx_api.update_transaction(tx_id, tx_api.TransactionCreate(
        ts_code="601398.SH", name="工行", trans_type="BUY", price=20.0, amount=100, date="2026-01-02",
    ))
    c3 = sqlite3.connect(str(udb))
    tx_bpb = c3.execute("SELECT buy_pb FROM transactions WHERE id=?", (tx_id,)).fetchone()[0]
    h_bpb = c3.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='601398.SH'").fetchone()[0]
    c3.close()
    assert tx_bpb is None
    assert h_bpb == 0.0

    # Path 4 (date-only edit on same symbol): clears BOTH transactions.buy_pb AND holdings.buy_pb
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=30.0, amount=100, date="2026-01-03", buy_pb=0.85,
    ))
    c4 = sqlite3.connect(str(udb))
    tx_id_date = c4.execute("SELECT id FROM transactions WHERE ts_code='600036.SH'").fetchone()[0]
    assert c4.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600036.SH'").fetchone()[0] == pytest.approx(0.85)
    c4.close()
    tx_api.update_transaction(tx_id_date, tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=30.0, amount=100, date="2026-02-03",
    ))
    c5 = sqlite3.connect(str(udb))
    assert c5.execute("SELECT buy_pb FROM transactions WHERE id=?", (tx_id_date,)).fetchone()[0] is None
    assert c5.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600036.SH'").fetchone()[0] == 0.0
    c5.close()


def test_r3_industry_valuation_missing_canonical_tables_is_stale(tmp_path, monkeypatch):
    """R2 P1-11: removing required canonical tables returns asof_stale=True AND drops invalidated current series point."""
    import web.backend.services.production_market as pm

    mdb = tmp_path / "broken_market.db"
    c = sqlite3.connect(str(mdb))
    c.execute("CREATE TABLE daily_valuation (ts_code TEXT, trade_date TEXT, pb REAL, pe_ttm REAL)")
    c.commit()
    c.close()

    monkeypatch.setattr(pm, "policy", lambda: {"enabled": True, "canonical_valuation": True, "as_of_date": "2026-11-25"})
    monkeypatch.setattr(pm, "as_of_day", lambda pol=None: "2026-11-25")
    monkeypatch.setattr(iv_svc, "get_market_db", lambda: _sqlite_ctx(mdb))

    fr = iv_svc._check_canonical_cache_freshness("2026-11-25", "abc123")
    assert fr["canonical_active"] is True
    assert fr["asof_stale"] is True
    assert fr["stale_reason"] == "canonical_tables_missing"

    # Also verify get_industry_valuation_history strips invalidated current asof_date from series when stale
    ref_db = tmp_path / "ref_stale.db"
    db_mod.init_reference_db(str(ref_db))
    rc = sqlite3.connect(str(ref_db))
    rc.execute(
        "INSERT INTO industry_valuation_summary "
        "(level, industry, parent_l1, window_years, asof_date, source_stamp, sample_days, stock_count, "
        "pb_current, pb_p0, pb_p10, pb_p20, pb_p50, pb_p80, pb_pct, pe_current, pe_p0, pe_p10, pe_p20, pe_p50, pe_p80, pe_pct, updated_at) "
        "VALUES ('l2', '银行', '银行', 5, '2026-11-25', 'abc123', 2, 1, 0.5, 0.5, 0.5, 0.5, 0.5, 0.5, 10.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 10.0, '2026-11-25')"
    )
    rc.executemany(
        "INSERT INTO industry_valuation_daily (level, industry, parent_l1, trade_date, pb_median, pb_count, pe_median, pe_count) "
        "VALUES ('l2', '银行', '银行', ?, ?, 1, ?, 1)",
        [("2026-11-24", 0.52, 4.2), ("2026-11-25", 0.50, 4.0)],
    )
    rc.commit()
    rc.close()
    monkeypatch.setattr(iv_svc, "get_reference_db_readonly", lambda: _sqlite_ctx(ref_db))
    hist = iv_svc.get_industry_valuation_history("l2", "银行", 5)
    assert hist["asof_stale"] is True
    assert hist["summary"]["pb_current"] is None
    assert [pt["trade_date"] for pt in hist["series"]] == ["2026-11-24"]


def test_r3_dashu_dividend_cost_same_day_rebuy_and_mode_aware_remark(tmp_path, monkeypatch):
    """R2 P1-07/P1-05/P1-06: dividend cost replay, same-day reopen ambiguity, mode-tagged remark, empty list_date, bad date/exact ROE/rise."""
    udb = tmp_path / "dashu_r3.db"
    c = sqlite3.connect(str(udb))
    db_mod._create_tables(c)
    c.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc1', 'A', 100000)")
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600000.SH', '浦发', 500, 8.0, 4000.0, 0.8, '2026-01-01', '2026-01-01')"
    )
    # Buy 1000 @ 10 (cost 10000), DIVIDEND 2000 -> cost 8000 (avg 8.0), SELL 500 @ 16 (100% gain vs 8.0, only 60% vs 10.0)
    c.executemany(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
        "VALUES ('acc1', '600000.SH', '浦发', ?, ?, ?, ?, 0, 0, ?, ?)",
        [
            ("BUY", 10.0, 1000, 10000.0, "2026-01-01", ""),
            ("DIVIDEND", 0.0, 0, 2000.0, "2026-02-01", "现金分红"),
            ("SELL", 16.0, 500, 8000.0, "2026-03-01", "[SELL_TIER:100] 减仓"),
        ],
    )
    # Same-day clear + rebuy on 600036.SH with executed SELL decision on that same date -> sell_method downgraded to ''
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600036.SH', '招行', 100, 30.0, 3000.0, 0.9, '2026-04-01', '2026-04-01')"
    )
    c.executemany(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks) "
        "VALUES ('acc1', '600036.SH', '招行', ?, ?, ?, ?, 0, 0, ?, '')",
        [
            ("BUY", 30.0, 100, 3000.0, "2026-03-01"),
            ("SELL", 32.0, 100, 3200.0, "2026-04-01"),
            ("BUY", 30.0, 100, 3000.0, "2026-04-01"),
        ],
    )
    c.execute(
        "INSERT INTO strategy_runs (id, strategy_id, account_id, run_date, status) VALUES (1, 'dashu_v1', 'acc1', '2026-04-01', 'completed')"
    )
    c.execute(
        "INSERT INTO strategy_decisions (run_id, strategy_id, account_id, run_date, ts_code, action, status, explain_json) "
        "VALUES (1, 'dashu_v1', 'acc1', '2026-04-01', '600036.SH', 'SELL', 'executed', '{\"sell_method\":\"from_1y_low\",\"sell_threshold_pct\":100}')"
    )
    c.commit()
    c.close()

    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    lb, sells = dashu_inspector._get_holding_trade_history("acc1")
    assert sells["600000.SH"][0]["cycle_avg_cost_cny"] == pytest.approx(8.0)
    # Bare "[SELL_TIER:100]" without mode tag -> explicit_tier_mode is None (does not cross-mode suppress)
    assert sells["600000.SH"][0]["explicit_tier"] == 100.0
    assert sells["600000.SH"][0]["explicit_tier_mode"] is None
    assert dashu_inspector._parse_explicit_sell_tier_with_mode("1年低点 [SELL_TIER:100] 减半") == (100.0, "from_1y_low")
    assert dashu_inspector._parse_explicit_sell_tier_with_mode("首买PB≤1.0 [SELL_TIER:100] 减仓") == (100.0, "from_buy_pb")
    # Same-day clear + rebuy strips confirmed sell_method from executed decision
    assert lb["600036.SH"]["same_day_reopened_date"] == "2026-04-01"
    assert lb["600036.SH"]["executed_decisions"][0]["sell_method"] == ""
    assert lb["600036.SH"]["executed_decision_tiers"] == []

    # Empty list_date is NOT pre-excluded by _unlisted_codes_as_of unless include_empty_list_date=True
    base_csv = tmp_path / "stock_industry_base.csv"
    base_csv.write_text("ts_code,name,list_date\n600000.SH,浦发,\n688999.SH,新股,20261201\n", encoding="utf-8")
    monkeypatch.setattr(production_market, "ROOT", tmp_path)
    assert production_market._unlisted_codes_as_of("2026-11-25") == {"688999.SH"}
    assert production_market._unlisted_codes_as_of("2026-11-25", include_empty_list_date=True) == {"600000.SH", "688999.SH"}

    # Step 3 exact ROE (7.999992% < 8%) & Step 4 malformed date ("2026-11-25x") & exact no-chase rise (50.003333%)
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success",
        "total_assets": 200000.0,
        "cash_balance": 196000.0,
        "reserve_cash": 0.0,
        "holdings": [{
            "ts_code": "600000.SH",
            "name": "浦发",
            "industry_l1": "银行",
            "quantity": 500,
            "price": 8.0,
            "cost": 10.0,
            "profit_pct": -20.0,
            "market_value": 4000.0,
            "pb": 0.80,
            "pe": 10.0,
            "pb_exact": 0.7999992,
            "pe_exact": 10.0,
            "roe_ttm": 8.0,
            "roe_ttm_exact": 7.999992,
            "rise_from_1y_low_pct": 0.0,
        }],
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(stock_pool_api, "get_stock_pool", lambda: {
        "status": "success",
        "data": [
            {
                "ts_code": "601166.SH", "name": "兴业", "tdx_l1": "地产", "industry": "地产",
                "pb": 0.6, "pe": 5.0, "score": 90.0, "latest": 10.0, "low_252d": 10.0,
                "rise_from_1y_low_pct": 0.0, "price_date": "2026-11-25x", "valuation_date": "2026-11-25",
            },
            {
                "ts_code": "601288.SH", "name": "农行", "tdx_l1": "化工", "industry": "化工",
                "pb": 0.6, "pe": 5.0, "score": 90.0, "latest": 15.0003333, "low_252d": 10.0,
                "rise_from_1y_low_pct": 50.0, "rise_from_1y_low_pct_exact": 50.003333,
                "price_date": "2026-11-25", "valuation_date": "2026-11-25",
            },
        ],
        "excluded_prices": {},
    })
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))

    insp = dashu_inspector.inspect_account("acc1")
    frozen_codes = [f["ts_code"] for f in insp["frozen_holdings"]]
    assert "600000.SH" in frozen_codes
    assert [b["ts_code"] for b in insp["new_buy_candidates"]] == []
    pending_codes = {p["ts_code"]: p["stage"] for p in insp["pending_verification"]}
    assert pending_codes.get("601166.SH") == "new_buy_freshness"


# =====================================================================
# Round 4 Adversarial Regression Tests (All 12 R3 REOPEN + New P1)
# =====================================================================


def test_r4_p0_01_cli_base_empty_anchor_and_missing_anchor_col_override_enriched(tmp_path):
    """P0-01: base CSV with empty anchor_industry OR omitted anchor_industry column overrides stale enriched classification."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    # Enriched CSV carries stale real-estate classification (anchor=0.8), PB=0.5
    enriched_csv = tmp_path / "enriched.csv"
    enriched_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,latest\n"
        "600036.SH,招商银行,房地产,房地产开发,房地产开发,0.5,4.0,0.0,30.0\n",
        encoding="utf-8",
    )

    # Case A: base CSV has explicit empty anchor_industry and tdx_l1=tdx_l2=银行 (anchor=0.5)
    base_empty = tmp_path / "base_empty.csv"
    base_empty.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600036.SH,招商银行,银行,银行,\n",
        encoding="utf-8",
    )
    udb_a = tmp_path / "u_a.db"
    c_a = sqlite3.connect(str(udb_a))
    db_mod._create_tables(c_a)
    c_a.close()

    res_cli_a = build_portfolio.generate_portfolio(
        capital=100_000, ind_cap=0.1, config_path=str(cfg_path),
        enriched_path=str(enriched_csv), base_path=str(base_empty),
    )
    assert float(res_cli_a.iloc[0]["anchor_pb"]) == pytest.approx(0.5)

    res_sc_a = scoring.run_scoring(
        config_path=str(cfg_path), base_path=str(base_empty),
        enriched_path=str(enriched_csv), user_db_path=str(udb_a), write_csv=False,
    )
    assert res_sc_a["data"][0]["anchor_pb"] == pytest.approx(0.5)

    # Case B: base CSV omits anchor_industry column completely while providing tdx_l1/tdx_l2
    base_nocol = tmp_path / "base_nocol.csv"
    base_nocol.write_text(
        "ts_code,name,tdx_l1,tdx_l2\n"
        "600036.SH,招商银行,银行,银行\n",
        encoding="utf-8",
    )
    udb_b = tmp_path / "u_b.db"
    c_b = sqlite3.connect(str(udb_b))
    db_mod._create_tables(c_b)
    c_b.close()

    res_cli_b = build_portfolio.generate_portfolio(
        capital=100_000, ind_cap=0.1, config_path=str(cfg_path),
        enriched_path=str(enriched_csv), base_path=str(base_nocol),
    )
    assert float(res_cli_b.iloc[0]["anchor_pb"]) == pytest.approx(0.5)

    res_sc_b = scoring.run_scoring(
        config_path=str(cfg_path), base_path=str(base_nocol),
        enriched_path=str(enriched_csv), user_db_path=str(udb_b), write_csv=False,
    )
    assert res_sc_b["data"][0]["anchor_pb"] == pytest.approx(0.5)


def test_r4_p0_02_exact_score_min_score_and_30digit_pb_rel_tiebreak(tmp_path):
    """P0-02: exact unrounded score governs min_score & sort across build_portfolio and scoring; 30-digit pb_rel breaks ties."""
    cfg = _minimal_scoring_cfg(min_total_score=99.97)
    cfg["positives"]["pb"]["anchors_by_industry"]["银行"] = 1.0
    cfg["positives"]["pb"]["anchors_by_industry"]["地产"] = 1.0
    cfg["positives"]["pe_ttm"]["anchors_by_industry"]["地产"] = 4.0
    cfg["positives"]["distance_from_1y_low"]["buckets"] = [
        {"max": 2.0, "score": 99.8},   # weighted: 40 + 40 + 0.2*99.8  = 99.96 (rounds to 100.0 in 1dp, < 99.97!)
        {"max": 4.0, "score": 99.83},  # weighted: 40 + 40 + 0.2*99.83 = 99.966 (rounds to 99.97 in 2dp, < 99.97!)
        {"max": 6.0, "score": 99.9},   # weighted: 40 + 40 + 0.2*99.9  = 99.98 (>= 99.97!)
        {"else": 25},
    ]
    cfg_raw = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_hash = hashlib.sha256(cfg_raw.encode("utf-8")).hexdigest()[:16]
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(cfg_raw, encoding="utf-8")

    # 1. Canonical build_portfolio_plan with pre-seeded rounded 100.0 in stock_pool rejects raw 99.96 (< 99.97)
    mdb = tmp_path / "m_p002.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600001.SH", "close": 10.10, "low_1y": 10.0, "pb": 1.0, "pe_ttm": 4.0},  # 1% -> 99.96
            {"ts_code": "600002.SH", "close": 10.50, "low_1y": 10.0, "pb": 1.0, "pe_ttm": 4.0},  # 5% -> 99.98
        ],
    )
    udb = tmp_path / "u_p002.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.executemany(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES (?, ?, ?, ?, ?)",
        [("600001.SH", "A", "银行", "银行", "银行"), ("600002.SH", "B", "地产", "地产", "地产")],
    )
    # Seed rounded pool score=100.0 with matching metadata -> exact guard must still exclude 99.96 < 99.97!
    uc.execute(
        """
        INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, low_252d, score,
                                pb_score, pe_score, dist_score, valuation_date, valuation_signature,
                                scoring_config_hash, updated_at)
        VALUES ('600001.SH', 'A', '银行', 1.0, 4.0, 1.0, 4.0, 10.0, 100.0, 100.0, 100.0, 99.8,
                '2026-11-25', ?, ?, '2026-11-25')
        """,
        (sigs["600001.SH"], cfg_hash),
    )
    uc.commit()
    uc.close()

    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        expected_trade_date="2026-11-25",
        min_score=99.97,
        base_path=str(tmp_path / "no_base.csv"),
    )
    assert [r["ts_code"] for r in plan["data"]] == ["600002.SH"]
    assert plan["summary"]["filtered_stats"]["min_score"] == 1

    # 2. 30-digit pb_rel tie-breaking orders ...0001 before ...0002 even though both become identical float 1.0!
    en_tie = tmp_path / "en_tie.csv"
    en_tie.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,close\n"
        "600011.SH,T2,银行,银行,银行,1.000000000000000000000000000002,4.0,5.0,10.5\n"
        "600012.SH,T1,银行,银行,银行,1.000000000000000000000000000001,4.0,5.0,10.5\n",
        encoding="utf-8",
    )
    plan_tie = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        enriched_path=str(en_tie),
        base_path="",
        top_n_per_industry=2,
        rank_by="pb_rel",
        min_score=0.0,
        official_mode=False,
        allow_offline_fallback=True,
    )
    assert [r["ts_code"] for r in plan_tie["data"][0]["alternatives"]] == ["600012.SH", "600011.SH"]

    # 3. scoring.run_scoring uses unrounded total_score_exact for min_score=99.97 (rejects 99.966 even though round(...,2)==99.97)
    base_sc = tmp_path / "base_sc.csv"
    base_sc.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600021.SH,S966,银行,银行,银行\n"
        "600022.SH,S980,地产,地产,地产\n",
        encoding="utf-8",
    )
    en_sc = tmp_path / "en_sc.csv"
    en_sc.write_text(
        "ts_code,name,pb,pe_ttm,rise_from_1y_low_pct,latest\n"
        "600021.SH,S966,1.0,4.0,3.0,10.30\n"
        "600022.SH,S980,1.0,4.0,5.0,10.50\n",
        encoding="utf-8",
    )
    udb_sc = tmp_path / "u_sc.db"
    uc_sc = sqlite3.connect(str(udb_sc))
    db_mod._create_tables(uc_sc)
    uc_sc.close()
    res_sc = scoring.run_scoring(
        config_path=str(cfg_path), base_path=str(base_sc),
        enriched_path=str(en_sc), user_db_path=str(udb_sc),
        min_score=99.97, write_csv=False,
    )
    assert [r["ts_code"] for r in res_sc["data"]] == ["600022.SH"]


def test_r4_p1_04_yaml_higher_better_scalar_buckets_returns_400():
    """P1-04: direction='higher_better' with non-list buckets (buckets: 1) returns HTTP 400 (never unhandled TypeError)."""
    bad = _minimal_scoring_cfg()
    bad["positives"]["distance_from_1y_low"] = {
        "field": "rise_from_1y_low_pct",
        "direction": "higher_better",
        "buckets": 1,
    }
    with pytest.raises(HTTPException) as exc_info:
        settings_api.update_scoring_rules(
            settings_api.ScoringRulesUpdate(content=yaml.safe_dump(bad, allow_unicode=True))
        )
    assert exc_info.value.status_code == 400


def test_r4_p1_03_full_refresh_preserves_omitted_stock_major_event_text(tmp_path):
    """P1-03: full-refresh risk_flags write omitting a stock keeps its existing major_event_text across omission & re-insertion."""
    import scripts.etl.etl_financials as etl_fin

    udb = tmp_path / "etl_r4.db"
    c = sqlite3.connect(str(udb))
    c.execute(
        "CREATE TABLE risk_flags (ts_code TEXT PRIMARY KEY, name TEXT, industry TEXT, debt_ratio_pct REAL, "
        "industry_debt_median REAL, ok_debt INTEGER DEFAULT 1, goodwill_intangibles_pct REAL, ok_goodwill INTEGER DEFAULT 1, "
        "controller_pledge_pct REAL, ok_pledge INTEGER DEFAULT 1, is_st INTEGER DEFAULT 0, has_major_event INTEGER DEFAULT 0, "
        "major_event_text TEXT DEFAULT '', risk_level TEXT DEFAULT 'low', negative_count INTEGER DEFAULT 0, updated_at TEXT)"
    )
    c.execute(
        "INSERT INTO risk_flags (ts_code, name, debt_ratio_pct, has_major_event, major_event_text, risk_level, updated_at) "
        "VALUES ('600000.SH', '浦发', 50.0, 1, '立案调查公告原文', 'high', '2026-11-24')"
    )
    c.execute(
        "INSERT INTO risk_flags (ts_code, name, debt_ratio_pct, has_major_event, major_event_text, risk_level, updated_at) "
        "VALUES ('600036.SH', '招行', 40.0, 0, '   ', 'low', '2026-11-24')"
    )
    c.commit()
    c.close()

    # Batch omits BOTH 600000.SH (has text -> MUST survive) and 600036.SH (whitespace-only -> purged)
    df_batch = pd.DataFrame([{
        "ts_code": "601398.SH", "name": "工行", "industry": "银行", "debt_ratio_pct": 30.0,
        "ok_debt": 1, "ok_goodwill": 1, "ok_pledge": 1, "is_st": 0, "has_major_event": 0, "risk_level": "low", "negative_count": 0,
    }])
    etl_fin._write_risk_flags_db(str(udb), df_batch, pool_only=False)

    c2 = sqlite3.connect(str(udb))
    kept = c2.execute("SELECT major_event_text FROM risk_flags WHERE ts_code='600000.SH'").fetchone()
    purged = c2.execute("SELECT major_event_text FROM risk_flags WHERE ts_code='600036.SH'").fetchone()
    c2.close()
    assert kept is not None and kept[0] == "立案调查公告原文"
    assert purged is None

    # Re-inserting 600000.SH later with empty major_event_text preserves the retained text
    df_readd = pd.DataFrame([{
        "ts_code": "600000.SH", "name": "浦发", "industry": "银行", "debt_ratio_pct": 48.0,
        "ok_debt": 1, "ok_goodwill": 1, "ok_pledge": 1, "is_st": 0, "has_major_event": 0,
        "major_event_text": "", "risk_level": "low", "negative_count": 0,
    }])
    etl_fin._write_risk_flags_db(str(udb), df_readd, pool_only=False)
    c3 = sqlite3.connect(str(udb))
    row_after = c3.execute("SELECT debt_ratio_pct, major_event_text FROM risk_flags WHERE ts_code='600000.SH'").fetchone()
    c3.close()
    assert row_after[0] == pytest.approx(48.0)
    assert row_after[1] == "立案调查公告原文"


def test_r4_p1_07_dashu_deferred_dividend_attributed_to_closed_cycle(tmp_path, monkeypatch):
    """P1-07: deferred dividend of prior closed cycle (800 CNY) never reduces new cycle cost (remains 10.0, 19.0 sell = 90% < 100%)."""
    udb = tmp_path / "dashu_r4_p07.db"
    c = sqlite3.connect(str(udb))
    db_mod._create_tables(c)
    c.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc1', 'A', 100000)")
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600000.SH', '浦发', 300, 10.0, 3000.0, 0.8, '2026-03-01', '2026-04-01')"
    )
    # Cycle 1: 400 shares bought & cleared; Cycle 2: 400 shares @ 10.0 -> total 4000 (avg 10.0);
    # Deferred 800 dividend tagged [CYCLE:CLOSED] from Cycle 1 must NOT shrink Cycle 2 cost from 4000 -> 3200 (avg 8.0)
    c.executemany(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, remarks, share_basis) "
        "VALUES ('acc1', '600000.SH', '浦发', ?, ?, ?, ?, 0, 0, ?, ?, ?)",
        [
            ("BUY", 10.0, 400, 4000.0, "2026-01-01", "", None),
            ("SELL", 12.0, 400, 4800.0, "2026-02-01", "", None),
            ("BUY", 10.0, 400, 4000.0, "2026-03-01", "", None),
            ("DIVIDEND", 0.0, 0, 800.0, "2026-03-10", "[CYCLE:CLOSED] 2026-01-20股权登记日分红", 400),
            ("SELL", 19.0, 100, 1900.0, "2026-04-01", "", None),
        ],
    )
    c.commit()
    c.close()

    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    _lb, sells = dashu_inspector._get_holding_trade_history("acc1")
    sell_ev = sells["600000.SH"][0]
    assert sell_ev["cycle_avg_cost_cny"] == pytest.approx(10.0)
    gain_pct = (sell_ev["price_cny"] - sell_ev["cycle_avg_cost_cny"]) / sell_ev["cycle_avg_cost_cny"] * 100.0
    assert gain_pct == pytest.approx(90.0)


def test_r4_p1_08_update_transaction_only_clearing_buy_pb_and_addon_preservation(tmp_path, monkeypatch):
    """P1-08: PUT with ONLY buy_pb=None clears opening BUY & holdings.buy_pb=0.0, while clearing add-on BUY preserves legacy holding buy_pb."""
    udb = tmp_path / "tx_r4_p08.db"
    c = sqlite3.connect(str(udb))
    db_mod._create_tables(c)
    c.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc1', 'A', 100000)")
    c.commit()
    c.close()

    monkeypatch.setattr(tx_api, "get_db", lambda: _sqlite_ctx(udb))

    # Case A: Opening BUY has buy_pb=0.85, edit payload changes ONLY buy_pb=None
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600000.SH", name="浦发", trans_type="BUY", price=10.0, amount=100, date="2026-01-10", buy_pb=0.85,
    ))
    c1 = sqlite3.connect(str(udb))
    open_id = c1.execute("SELECT id FROM transactions WHERE ts_code='600000.SH'").fetchone()[0]
    assert c1.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600000.SH'").fetchone()[0] == pytest.approx(0.85)
    c1.close()

    tx_api.update_transaction(open_id, tx_api.TransactionCreate(
        ts_code="600000.SH", name="浦发", trans_type="BUY", price=10.0, amount=100, date="2026-01-10", buy_pb=None,
    ))
    c2 = sqlite3.connect(str(udb))
    assert c2.execute("SELECT buy_pb FROM transactions WHERE id=?", (open_id,)).fetchone()[0] is None
    assert c2.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600000.SH'").fetchone()[0] == 0.0
    c2.close()

    # Case B: Legacy holding (buy_pb=1.25 from closed-cycle migration) + opening BUY (buy_pb=None) + add-on BUY (buy_pb=0.95);
    # clearing ONLY add-on BUY's buy_pb=None MUST NOT wipe legacy holding buy_pb=1.25
    c3 = sqlite3.connect(str(udb))
    c3.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600036.SH', '招行', 200, 30.0, 6000.0, 1.25, '2026-01-01', '2026-01-02')"
    )
    c3.executemany(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, buy_pb) "
        "VALUES ('acc1', '600036.SH', '招行', ?, 30.0, 100, 3000.0, 0, 0, ?, ?)",
        [
            ("BUY", "2025-01-01", None),
            ("SELL", "2025-06-01", None),
            ("BUY", "2026-01-01", None),
            ("BUY", "2026-01-02", 0.95),
        ],
    )
    addon_id = c3.execute("SELECT id FROM transactions WHERE ts_code='600036.SH' AND date='2026-01-02'").fetchone()[0]
    c3.commit()
    c3.close()

    tx_api.update_transaction(addon_id, tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=30.0, amount=100, date="2026-01-02", buy_pb=None,
    ))
    c4 = sqlite3.connect(str(udb))
    assert c4.execute("SELECT buy_pb FROM transactions WHERE id=?", (addon_id,)).fetchone()[0] is None
    assert c4.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600036.SH'").fetchone()[0] == pytest.approx(1.25)
    c4.close()


def test_r4_p1_11_industry_valuation_stale_quantiles_partial_factor_and_covering_stamp(tmp_path, monkeypatch):
    """P1-11: single-factor PE missing sets summary asof_missing=True; stale history nulls P0..P80; covering-index stamp detects changes."""
    mdb = tmp_path / "m_iv_r4.db"
    _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 35.0, "pb": 0.85, "pe_ttm": 5.8}],
    )
    # Add record_key column matching production records schema
    mc = sqlite3.connect(str(mdb))
    mc.execute("ALTER TABLE records ADD COLUMN record_key TEXT DEFAULT 'k1'")
    mc.execute(
        "INSERT INTO records (source, source_key, record_key, ts_code, effective_date, payload) "
        "VALUES ('financial', 's1', 'rk1', '600036.SH', '2026-11-10', '{\"huge\":true}')"
    )
    mc.commit()
    stamp_1 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")
    mc.execute("UPDATE records SET record_key = 'rk2' WHERE source_key = 's1'")
    mc.commit()
    stamp_2 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")
    mc.close()
    assert stamp_1 != stamp_2

    ref_db = tmp_path / "ref_iv_r4.db"
    db_mod.init_reference_db(str(ref_db))
    rc = sqlite3.connect(str(ref_db))
    rc.execute(
        "INSERT INTO industry_valuation_summary "
        "(level, industry, parent_l1, window_years, asof_date, source_stamp, sample_days, stock_count, "
        "pb_current, pb_p0, pb_p10, pb_p20, pb_p50, pb_p80, pb_pct, "
        "pe_current, pe_p0, pe_p10, pe_p20, pe_p50, pe_p80, pe_pct, updated_at) "
        "VALUES ('l2', '银行', '银行', 5, '2026-11-25', ?, 2, 1, "
        "0.85, 0.50, 0.60, 0.70, 0.85, 1.00, 50.0, "
        "NULL, NULL, NULL, NULL, NULL, NULL, NULL, '2026-11-25')",
        (stamp_2,),
    )
    rc.commit()
    rc.close()

    current_day = {"day": "2026-11-25"}
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda cfg=None: current_day["day"])
    monkeypatch.setattr(iv_svc, "get_market_db", lambda: _sqlite_ctx(mdb))
    monkeypatch.setattr(iv_svc, "get_reference_db_readonly", lambda: _sqlite_ctx(ref_db))

    # 1. Partial single-factor (only PB, no PE) marks asof_missing=True with available_factors=['pb']
    summary_partial = iv_svc.get_industry_valuation_summary("l2", 5)
    assert summary_partial["asof_stale"] is False
    assert summary_partial["available_factors"] == ["pb"]
    assert summary_partial["asof_missing"] is True

    # 2. Stale history masks P0..P80 to None (while keeping system anchors)
    current_day["day"] = "2026-11-26"
    hist_stale = iv_svc.get_industry_valuation_history("l2", "银行", 5)
    assert hist_stale["asof_stale"] is True
    for k in ("pb_current", "pb_p0", "pb_p10", "pb_p20", "pb_p50", "pb_p80", "pe_current", "pe_p0", "pe_p10", "pe_p20", "pe_p50", "pe_p80"):
        assert hist_stale["summary"][k] is None
    assert hist_stale["summary"]["pb_anchor"] is not None


def test_r4_p1_13_decimal_3pct_boundary_and_tiny_low_change_invalidates_pool(tmp_path, monkeypatch):
    """P1-13: 10.30/10.00 -> 100.0, 10.3004/10.00 -> 90.0; low_1y revision by 1e-7 (< 1e-6) invalidates pool reuse."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"]["银行"] = 1.0
    cfg["positives"]["pb"]["anchors_by_industry"]["地产"] = 1.0
    cfg["positives"]["pb"]["anchors_by_industry"]["建材"] = 1.0
    cfg["positives"]["pe_ttm"]["anchors_by_industry"]["地产"] = 4.0
    cfg["positives"]["pe_ttm"]["anchors_by_industry"]["建材"] = 4.0
    cfg["positives"]["distance_from_1y_low"]["buckets"] = [
        {"max": 3.0, "score": 100},
        {"max": 6.0, "score": 90},
        {"else": 25},
    ]
    cfg_raw = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_hash = hashlib.sha256(cfg_raw.encode("utf-8")).hexdigest()[:16]
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(cfg_raw, encoding="utf-8")

    # 10.30 / 10.00 exact 3.0% -> dist_score=100; 10.3004 / 10.00 -> 90; also pool has low_252d=9.9999999 vs live 10.0 (diff=1e-7 < 1e-6)
    mdb = tmp_path / "m_p113.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 10.30, "low_1y": 10.00, "pb": 1.0, "pe_ttm": 4.0},
            {"ts_code": "600000.SH", "close": 10.3004, "low_1y": 10.00, "pb": 1.0, "pe_ttm": 4.0},
            {"ts_code": "601398.SH", "close": 10.30, "low_1y": 10.00, "pb": 1.0, "pe_ttm": 4.0},
        ],
    )
    udb = tmp_path / "u_p113.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.executemany(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES (?, ?, ?, ?, ?)",
        [
            ("600036.SH", "招行", "银行", "银行", "银行"),
            ("600000.SH", "浦发", "地产", "地产", "地产"),
            ("601398.SH", "工行", "建材", "建材", "建材"),
        ],
    )
    # Pool cached low_252d=9.9999999, dist_score=90.0; live QFQ low_1y=10.00 (diff=1e-7 < 1e-6) MUST invalidate cache!
    uc.execute(
        """
        INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, low_252d, score,
                                pb_score, pe_score, dist_score, valuation_date, valuation_signature,
                                scoring_config_hash, updated_at)
        VALUES ('600036.SH', '招行', '银行', 1.0, 4.0, 1.0, 4.0, 9.9999999, 95.5, 100.0, 100.0, 90.0,
                '2026-11-25', ?, ?, '2026-11-25')
        """,
        (sigs["600036.SH"], cfg_hash),
    )
    uc.commit()
    uc.close()

    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        expected_trade_date="2026-11-25",
        base_path=str(tmp_path / "no_base.csv"),
    )
    by_code = {r["ts_code"]: r for r in plan["data"]}
    assert plan["summary"]["pool_scores_reused_count"] == 0
    assert by_code["601398.SH"]["dist_score"] == 100.0
    assert by_code["600000.SH"]["dist_score"] == 90.0
    assert by_code["600036.SH"]["dist_score"] == 100.0
    assert by_code["600036.SH"]["pool_score_reused"] is False

    # Reverse direction: stock_pool cached low_252d=10.0, dist_score=100.0; live price map returns low_1y=9.9999999
    uc2 = sqlite3.connect(str(udb))
    uc2.execute("UPDATE stock_pool SET low_252d = 10.0, dist_score = 100.0 WHERE ts_code = '600036.SH'")
    uc2.commit()
    uc2.close()
    orig_fetch = build_portfolio._fetch_prices_and_1y_low

    def _fetch_9999(*args, **kwargs):
        res = orig_fetch(*args, **kwargs)
        if "600036.SH" in res:
            res["600036.SH"]["min_1y_low"] = 9.9999999
            res["600036.SH"]["rise_from_1y_low_pct_exact"] = scoring.calc_exact_rise_pct_decimal(10.30, 9.9999999)
        return res

    monkeypatch.setattr(build_portfolio, "_fetch_prices_and_1y_low", _fetch_9999)
    plan2 = build_portfolio.generate_portfolio_plan(
        capital=1_000_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        expected_trade_date="2026-11-25",
        base_path=str(tmp_path / "no_base.csv"),
    )
    assert plan2["summary"]["pool_scores_reused_count"] == 0
    by_code2 = {r["ts_code"]: r for r in plan2["data"]}
    assert by_code2["600036.SH"]["dist_score"] == 90.0


def test_r4_p1_15_journal_recovery_both_pre_live_crash_and_double_fault(tmp_path, monkeypatch):
    """P1-15: double-fault recovery restores prev_content into .bak; pre-live crash cleans journal without touching .bak."""
    # Setup isolated strategy DB for strategy_api read path
    s_root = tmp_path / "proj"
    (s_root / "config" / "strategies").mkdir(parents=True)
    s_live = s_root / "config" / "scoring.yaml"
    st_live = s_root / "config" / "strategies" / "dashu_v1.yaml"
    udb = tmp_path / "p15.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status) VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    valid_sc_a = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=65.0), allow_unicode=True)
    valid_sc_c = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=75.0), allow_unicode=True)
    valid_st_a = yaml.safe_dump(copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE), allow_unicode=True)
    cfg_st_c = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    cfg_st_c["strategy"]["name"] = "大数C"
    valid_st_c = yaml.safe_dump(cfg_st_c, allow_unicode=True)

    for label, mod, live_path, old_txt, new_txt, reader in (
        ("settings", settings_api, s_live, valid_sc_a, valid_sc_c, lambda: settings_api.get_scoring_rules()),
        ("strategy", strategy_api, st_live, valid_st_a, valid_st_c, lambda: strategy_api.get_strategy_config("dashu_v1")),
    ):
        bak_path = Path(str(live_path) + ".bak")
        pend_path = Path(str(live_path) + ".bak.pending")

        # 1. Double-fault (both .bak replace AND rollback live replace fail): leaves .bak.pending journal; read recovers .bak=A
        live_path.write_text(old_txt, encoding="utf-8")
        bak_path.write_text("bak: B\n", encoding="utf-8")
        real_replace = os.replace

        def _double_fault(src, dst, _real=real_replace, _bak=bak_path, _live=live_path):
            if str(dst) == str(_bak):
                raise OSError("fail bak replace")
            if str(dst) == str(_live) and ".restore.tmp" in str(src):
                raise OSError("fail rollback replace")
            return _real(src, dst)

        monkeypatch.setattr(os, "replace", _double_fault)
        with pytest.raises(OSError):
            mod._atomic_replace_with_backup(str(live_path), new_txt, old_txt)
        monkeypatch.setattr(os, "replace", real_replace)
        assert live_path.read_text(encoding="utf-8") == new_txt, label
        assert bak_path.read_text(encoding="utf-8") == "bak: B\n", label
        assert pend_path.exists(), label

        reader()
        assert live_path.read_text(encoding="utf-8") == new_txt, label
        assert bak_path.read_text(encoding="utf-8") == old_txt, label
        assert not pend_path.exists(), label

        # 2. Pre-live crash (journal expects H(C), but live is STILL A and .bak is B): recovery MUST keep .bak=B untouched!
        live_path.write_text(old_txt, encoding="utf-8")
        bak_path.write_text("bak: B\n", encoding="utf-8")
        pend_path.write_text(
            json.dumps({
                "prev_content": old_txt,
                "expected_live_sha256": hashlib.sha256(new_txt.encode("utf-8")).hexdigest(),
            }),
            encoding="utf-8",
        )
        reader()
        assert live_path.read_text(encoding="utf-8") == old_txt, label
        assert bak_path.read_text(encoding="utf-8") == "bak: B\n", label
        assert not pend_path.exists(), label


def test_r4_p2_03_and_p2_06_stock_pool_3y_exact_and_market_decimal_target_pos(monkeypatch):
    """P2-03 & P2-06: stock_pool 3Y dist uses exact (latest, low_756d); market target_position uses Decimal matching formula."""
    monkeypatch.setattr(stock_pool_api, "_get_l1_map", lambda: {"600000.SH": "银行", "600036.SH": "银行"})
    monkeypatch.setattr(stock_pool_api, "_load_scoring_params", lambda: (
        0.4, 0.4, 0.2, [{"max": 3.0, "score": 100}, {"max": 6.0, "score": 90}, {"else": 25}], 70.0, "lower_better"
    ))
    monkeypatch.setattr(production_market, "enabled", lambda: True)
    monkeypatch.setattr(
        production_market,
        "reference_prices",
        lambda codes, **kw: {
            "600000.SH": {
                "latest": 10.30, "low_252d": 10.00, "low_756d": 10.00, "low_all": 10.00,
                "rise_from_1y_low_pct": 3.0, "rise_from_3y_low_pct": 3.0, "rise_from_all_low_pct": 3.0,
            },
            "600036.SH": {
                "latest": 10.3004, "low_252d": 10.00, "low_756d": 10.00, "low_all": 10.00,
                # Rounded display is 3.0, exact cross-mult (10.3004 - 10)*100 > 3*10 -> 90!
                "rise_from_1y_low_pct": 3.0, "rise_from_3y_low_pct": 3.0, "rise_from_all_low_pct": 3.0,
            },
        },
    )
    enriched = stock_pool_api._enrich_pool_rows([
        {"ts_code": "600000.SH", "name": "浦发", "pb": 1.0, "pe": 5.0, "pb_score": 100, "pe_score": 100},
        {"ts_code": "600036.SH", "name": "招行", "pb": 1.0, "pe": 5.0, "pb_score": 100, "pe_score": 100},
    ], read_only=True)
    by_code = {r["ts_code"]: r for r in enriched}
    assert by_code["600000.SH"]["dist_score_3y"] == 100.0
    assert by_code["600036.SH"]["dist_score_3y"] == 90.0

    # P2-06 Decimal target position on tiny span matches exposed formula
    cfg = {"pb_bottom": 2.0, "pb_average": 2.000000000000001, "max_position": 0.95}
    meta = market_api.get_target_position_formula_meta(cfg)
    pos = market_api.calculate_target_position(2.0000000000000004, cfg)
    assert pos == pytest.approx(0.57)
    assert "0.000000000000001" in meta["formula"]


def test_r4_new_p1_backup_store_atomic_staging_prune_and_ensure_backup(tmp_path, monkeypatch):
    """New P1: staging backup leaves no orphan dirs on failure; same-second collisions avoided; incomplete dirs never evict valid snapshots; ensure_backup verifies hash/marker."""
    from operations import backup_store, data_center_worker

    proj = tmp_path / "proj"
    data_dir = proj / "data"
    (data_dir / "data_center").mkdir(parents=True)
    for name in ("market.db", "user_data.db"):
        conn = sqlite3.connect(str(data_dir / name))
        conn.execute("CREATE TABLE t (x INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

    b_root = tmp_path / "backups"
    b_root.mkdir()
    monkeypatch.setattr(backup_store, "BACKUP_ROOT", b_root)
    monkeypatch.setattr(data_center_worker, "ROOT", proj)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**12, 0, 10**12))

    # 1. Failed backup cleans .staging-* and leaves zero data-center-* / before-* directories
    monkeypatch.setattr(data_center_worker, "write_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("injected write failure")))
    with pytest.raises(OSError):
        data_center_worker.backup()
    assert [p for p in b_root.iterdir() if not p.name.startswith(".")] == []

    # 2. Restore real write_json & freeze time -> two same-second backups both succeed cleanly without collision
    from web.backend.services.data_center import write_json as real_write_json
    monkeypatch.setattr(data_center_worker, "write_json", real_write_json)
    fixed_dt = data_center_worker.datetime(2026, 11, 30, 12, 0, 0, tzinfo=data_center_worker.ZoneInfo("Asia/Shanghai"))

    class _FrozenDateTime:
        @staticmethod
        def now(_tz=None):
            return fixed_dt

        @staticmethod
        def strptime(s, fmt):
            return fixed_dt.strptime(s, fmt)

    monkeypatch.setattr(data_center_worker, "datetime", _FrozenDateTime)
    monkeypatch.setattr(backup_store, "datetime", _FrozenDateTime)

    r1 = data_center_worker.backup()
    d1 = Path(r1["directory"])
    assert d1.name == "data-center-20261130T120000-000002"
    assert backup_store.is_complete_backup(d1, verify_hash=True)

    # Second backup in the same wall-clock second gets -000003 suffix cleanly; prune keeps newest complete backup
    r2 = data_center_worker.backup()
    d2 = Path(r2["directory"])
    assert d2.name == "data-center-20261130T120000-000003"
    assert backup_store.is_complete_backup(d2, verify_hash=True)
    assert not d1.exists()  # prune() kept newer same-day d2

    # 3. Incomplete newer same-day dir MUST be deleted and MUST NOT evict d2
    incomplete = b_root / "data-center-20261130T235959"
    incomplete.mkdir()
    (incomplete / "market.db").write_bytes(b"corrupt")
    removed = backup_store.prune(b_root, now=fixed_dt)
    assert "data-center-20261130T235959" in removed
    assert not incomplete.exists()
    assert d2.exists()

    # 4. ensure_backup verifies hash & marker: intact -> no-op; tampered DB -> re-runs backup; corrupted marker -> re-runs backup
    marker = proj / "data/data_center/prepublication-backup.json"
    real_write_json(marker, {"as_of": "2026-11-30", "result": r2})
    calls = {"n": 0}
    orig_backup = data_center_worker.backup

    def _spy_backup():
        calls["n"] += 1
        return orig_backup()

    monkeypatch.setattr(data_center_worker, "backup", _spy_backup)
    data_center_worker.ensure_backup("2026-11-30")
    assert calls["n"] == 0  # hash verified -> skipped

    os.chmod(d2 / "user_data.db", 0o644)
    (d2 / "user_data.db").write_bytes(b"tampered")
    os.chmod(d2 / "user_data.db", 0o444)
    data_center_worker.ensure_backup("2026-11-30")
    assert calls["n"] == 1  # hash mismatch detected -> refreshed!

    marker.write_text("{corrupt-json", encoding="utf-8")
    data_center_worker.ensure_backup("2026-11-30")
    assert calls["n"] == 2  # corrupted marker handled gracefully -> refreshed!


# =====================================================================
# Round 5 Adversarial Regression Tests (All 7 Remaining R4 Findings)
# =====================================================================


def test_r5_p0_01_base_only_tdx_l1_clears_stale_enriched_l2_and_anchor(tmp_path):
    """P0-01: base CSV containing ONLY tdx_l1 clears stale tdx_l2/anchor_industry from enriched CSV across CLI, run_scoring, and plan."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    # Base CSV only provides tdx_l1=银行 (no tdx_l2 column and no anchor_industry column)
    base_only_l1 = tmp_path / "base_l1_only.csv"
    base_only_l1.write_text(
        "ts_code,name,tdx_l1\n"
        "600036.SH,招商银行,银行\n",
        encoding="utf-8",
    )
    # Enriched CSV carries stale real-estate classification & anchor_industry (anchor=0.8)
    enriched_csv = tmp_path / "enriched.csv"
    enriched_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,latest\n"
        "600036.SH,招商银行,房地产,房地产开发,房地产开发,0.5,4.0,0.0,30.0\n",
        encoding="utf-8",
    )

    res_cli = build_portfolio.generate_portfolio(
        capital=100_000, ind_cap=0.1, config_path=str(cfg_path),
        enriched_path=str(enriched_csv), base_path=str(base_only_l1),
    )
    assert float(res_cli.iloc[0]["anchor_pb"]) == pytest.approx(0.5)

    udb = tmp_path / "u_r5_p01.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.close()
    res_sc = scoring.run_scoring(
        config_path=str(cfg_path), base_path=str(base_only_l1),
        enriched_path=str(enriched_csv), user_db_path=str(udb), write_csv=False,
    )
    assert res_sc["data"][0]["anchor_pb"] == pytest.approx(0.5)

    # Plan offline mode: base CSV with empty anchor_industry and tdx_l2=水泥 (no anchor=0.8 override from stale tdx_l1) -> uses Cement PE anchor 5.0
    cfg2 = _minimal_scoring_cfg(min_total_score=0.0)
    cfg2["positives"]["pb"]["anchors_by_industry"]["银行"] = 0.5
    cfg2["positives"]["pb"]["anchors_by_industry"]["水泥"] = 2.0
    cfg2_path = tmp_path / "scoring2.yaml"
    cfg2_path.write_text(yaml.safe_dump(cfg2, allow_unicode=True), encoding="utf-8")
    base_l2_cement = tmp_path / "base_l2.csv"
    base_l2_cement.write_text("ts_code,name,tdx_l1,tdx_l2\n600585.SH,海螺水泥,银行,水泥\n", encoding="utf-8")
    en_cement = tmp_path / "en_cement.csv"
    en_cement.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,latest\n"
        "600585.SH,海螺水泥,银行,银行,银行,2.0,5.0,0.0,20.0\n",
        encoding="utf-8",
    )
    plan_off = build_portfolio.generate_portfolio_plan(
        capital=100_000, config_path=str(cfg2_path), enriched_path=str(en_cement),
        base_path=str(base_l2_cement), official_mode=False, allow_offline_fallback=True,
    )
    assert plan_off["data"][0]["anchor_pb"] == pytest.approx(2.0)


def test_r5_p0_02_and_p1_13_mismatched_pool_null_low_offline_csv_exact_and_scoring_tiebreak(tmp_path, monkeypatch):
    """P0-02 & P1-13: mismatched pool 100.0 vs live 99.94 rejected; low_252d=NULL rejected; offline CSV uses raw close+low_252d; run_scoring breaks ties by Decimal pb_rel; dashu offline recomputes score_exact."""
    cfg = _minimal_scoring_cfg(min_total_score=99.97)
    cfg["positives"]["pb"]["anchors_by_industry"]["银行"] = 1.0
    cfg["positives"]["pb"]["anchors_by_industry"]["地产"] = 1.0
    cfg["positives"]["pe_ttm"]["anchors_by_industry"]["地产"] = 4.0
    cfg["positives"]["distance_from_1y_low"]["buckets"] = [
        {"max": 3.0, "score": 100.0},
        {"max": 6.0, "score": 99.7},  # live exact: 40 + 40 + 0.2*99.7 = 99.94 (< 99.97!)
        {"else": 25.0},
    ]
    cfg_raw = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_hash = hashlib.sha256(cfg_raw.encode("utf-8")).hexdigest()[:16]
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(cfg_raw, encoding="utf-8")

    # 1. Canonical pool row claims score=100.0 while live exact score=99.94 (rise=4.0% -> dist=99.7) -> MUST reject!
    mdb = tmp_path / "m_r5.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600001.SH", "close": 10.40, "low_1y": 10.0, "pb": 1.0, "pe_ttm": 4.0},
            {"ts_code": "600002.SH", "close": 10.30, "low_1y": 10.0, "pb": 1.0, "pe_ttm": 4.0},
        ],
    )
    udb = tmp_path / "u_r5.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.executemany(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES (?, ?, ?, ?, ?)",
        [("600001.SH", "Low994", "银行", "银行", "银行"), ("600002.SH", "NullLow", "地产", "地产", "地产")],
    )
    uc.executemany(
        """
        INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, low_252d, score,
                                pb_score, pe_score, dist_score, valuation_date, valuation_signature,
                                scoring_config_hash, updated_at)
        VALUES (?, ?, ?, 1.0, 4.0, 1.0, 4.0, ?, ?, 100.0, 100.0, ?, '2026-11-25', ?, ?, '2026-11-25')
        """,
        [
            ("600001.SH", "Low994", "银行", 10.0, 100.0, 99.7, sigs["600001.SH"], cfg_hash),
            ("600002.SH", "NullLow", "地产", None, 100.0, 100.0, sigs["600002.SH"], cfg_hash),
        ],
    )
    uc.commit()
    uc.close()

    plan = build_portfolio.generate_portfolio_plan(
        capital=1_000_000, config_path=str(cfg_path),
        user_db_path=str(udb), market_db_path=str(mdb),
        expected_trade_date="2026-11-25", min_score=99.97,
        base_path=str(tmp_path / "no_base.csv"),
    )
    assert [r["ts_code"] for r in plan["data"]] == ["600002.SH"]
    assert plan["summary"]["pool_scores_reused_count"] == 0  # Neither 99.94 mismatch nor NULL low_252d reused!

    # 2. Offline CSV with rounded rise=3.00% YET exact latest=10.3004 & low_252d=10.00 -> dist_score=90 vs 100
    cfg_3 = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_3["positives"]["pb"]["anchors_by_industry"]["银行"] = 1.0
    cfg_3["positives"]["pb"]["anchors_by_industry"]["地产"] = 1.0
    cfg_3["positives"]["pe_ttm"]["anchors_by_industry"]["地产"] = 4.0
    cfg_3["positives"]["distance_from_1y_low"]["buckets"] = [
        {"max": 3.0, "score": 100}, {"max": 6.0, "score": 90}, {"else": 25},
    ]
    cfg_3_path = tmp_path / "scoring_3.yaml"
    cfg_3_path.write_text(yaml.safe_dump(cfg_3, allow_unicode=True), encoding="utf-8")
    off_csv = tmp_path / "offline_exact.csv"
    off_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,latest,low_252d,rise_from_1y_low_pct\n"
        "600010.SH,Exact3,银行,银行,银行,1.0,4.0,10.30,10.00,3.00\n"
        "600011.SH,Over3,地产,地产,地产,1.0,4.0,10.3004,10.00,3.00\n",
        encoding="utf-8",
    )
    plan_off = build_portfolio.generate_portfolio_plan(
        capital=100_000, config_path=str(cfg_3_path), enriched_path=str(off_csv),
        base_path="", official_mode=False, allow_offline_fallback=True,
    )
    by_off = {r["ts_code"]: r for r in plan_off["data"]}
    assert by_off["600010.SH"]["dist_score"] == 100.0
    assert by_off["600011.SH"]["dist_score"] == 90.0

    # 3. run_scoring breaks exact score ties using 30-digit Decimal pb_rel (regardless of CSV row order)
    tie_base = tmp_path / "tie_base.csv"
    tie_base.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600021.SH,Hi,银行,银行,银行\n"
        "600022.SH,Lo,银行,银行,银行\n",
        encoding="utf-8",
    )
    tie_en = tmp_path / "tie_en.csv"
    tie_en.write_text(
        "ts_code,name,pb,pe_ttm,rise_from_1y_low_pct,latest\n"
        "600021.SH,Hi,1.000000000000000000000000000002,4.0,1.0,10.1\n"
        "600022.SH,Lo,1.000000000000000000000000000001,4.0,1.0,10.1\n",
        encoding="utf-8",
    )
    udb_tie = tmp_path / "u_tie.db"
    ut = sqlite3.connect(str(udb_tie))
    db_mod._create_tables(ut)
    ut.close()
    res_tie = scoring.run_scoring(
        config_path=str(cfg_3_path), base_path=str(tie_base),
        enriched_path=str(tie_en), user_db_path=str(udb_tie), min_score=0.0, write_csv=False,
    )
    assert [r["ts_code"] for r in res_tie["data"]] == ["600022.SH", "600021.SH"]

    # 4. dashu_inspector Step 4 offline mode recomputes exact score when min_score=99.97 and pool shows rounded 99.97 (raw=99.966)
    cfg_off = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_off["positives"]["pb"]["anchors_by_industry"]["银行"] = 1.0
    cfg_off["positives"]["distance_from_1y_low"]["buckets"] = [
        {"max": 3.0, "score": 99.83},  # weighted: 40 + 40 + 0.2*99.83 = 99.966 -> rounded 99.97
        {"else": 25.0},
    ]
    u_dash = tmp_path / "u_dash_off.db"
    udc = sqlite3.connect(str(u_dash))
    db_mod._create_tables(udc)
    udc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_off', 'Off', 200000, 0)")
    udc.commit()
    udc.close()
    monkeypatch.setattr(db_mod, "DB_PATH", str(u_dash))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(u_dash))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 99.97, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: cfg_off)
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))
    monkeypatch.setattr(stock_pool_api, "get_stock_pool", lambda: {
        "status": "success",
        "data": [{
            "ts_code": "600036.SH", "name": "招行", "tdx_l1": "银行", "industry": "银行",
            "pb": 1.0, "pe": 4.0, "score": 99.97, "latest": 10.2, "low_252d": 10.0,
            "rise_from_1y_low_pct": 2.0, "price_date": "2026-11-25", "valuation_date": "2026-11-25",
        }],
        "excluded_prices": {},
    })
    insp_off = dashu_inspector.inspect_account("acc_off")
    assert insp_off["new_buy_candidates"] == []  # Raw 99.966 < 99.97 excluded even in offline mode!


def test_r5_p1_08_legacy_null_tx_clear_and_manual_cost_buy_pb_edit(tmp_path, monkeypatch):
    """P1-08: explicit buy_pb=None on legacy tx where tx.buy_pb is NULL clears holdings.buy_pb=0.0; manual-cost holding allows buy_pb PUT (200)."""
    udb = tmp_path / "tx_r5_p08.db"
    c = sqlite3.connect(str(udb))
    db_mod._create_tables(c)
    c.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc1', 'A', 100000)")
    # Case 1: Legacy holding has holdings.buy_pb=0.85, tx.buy_pb IS ALREADY NULL
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600000.SH', '浦发', 100, 10.0, 1000.0, 0.85, '2026-01-01', '2026-01-01')"
    )
    c.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, buy_pb) "
        "VALUES ('acc1', '600000.SH', '浦发', 'BUY', 10.0, 100, 1000.0, 0, 0, '2026-01-01', NULL)"
    )
    legacy_tx_id = c.execute("SELECT id FROM transactions WHERE ts_code='600000.SH'").fetchone()[0]

    # Case 2: Incomplete-history holding with manual cost adjustment (older SELL oversell before opening BUY + manual cost)
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600036.SH', '招行', 200, 15.5, 3100.0, 1.10, '2026-01-01', '2026-01-01')"
    )
    c.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, buy_pb) "
        "VALUES ('acc1', '600036.SH', '招行', 'BUY', 20.0, 100, 2000.0, 0, 0, '2026-01-01', 1.10)"
    )
    manual_tx_id = c.execute("SELECT id FROM transactions WHERE ts_code='600036.SH'").fetchone()[0]
    # Add an earlier SELL oversell (500) -> net_delta=-400 -> inferred base_qty = 200 - (-400) = 600; after SELL 500 pre-qty is 100 != 0? Wait:
    # Make SELL 500 + BUY 100 leave 0 after SELL 500 (snapshot base_qty=500 -> SELL 500 clears to 0 -> BUY 100? Then qty=100 != 200).
    # Instead: snapshot base_qty=100 -> prior cycle SELL 100 (cleared) -> active opening BUY 200 (200 shares), with holdings total_cost manually adjusted to 3100.0!
    c.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, buy_pb, remarks) "
        "VALUES ('acc1', '600036.SH', '招行', 'SELL', 22.0, 500, 11000.0, 0, 0, '2025-12-01', NULL, '历史未录')"
    )
    c.execute("UPDATE transactions SET amount = 200, total_amt = 4000.0 WHERE id = ?", (manual_tx_id,))
    c.commit()
    c.close()

    monkeypatch.setattr(tx_api, "get_db", lambda: _sqlite_ctx(udb))
    res1 = tx_api.update_transaction(legacy_tx_id, tx_api.TransactionCreate(
        ts_code="600000.SH", name="浦发", trans_type="BUY", price=10.0, amount=100, date="2026-01-01", buy_pb=None,
    ))
    assert res1["status"] == "success"
    c2 = sqlite3.connect(str(udb))
    assert c2.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600000.SH'").fetchone()[0] == 0.0
    c2.close()

    # Pure buy_pb edit on manual/incomplete history holding MUST return 200 and update holdings.buy_pb WITHOUT disturbing cost_price!
    res2 = tx_api.update_transaction(manual_tx_id, tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=20.0, amount=200, date="2026-01-01", buy_pb=0.92,
    ))
    assert res2["status"] == "success"
    c3 = sqlite3.connect(str(udb))
    h_row = c3.execute("SELECT cost_price, total_cost, buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600036.SH'").fetchone()
    assert c3.execute("SELECT buy_pb FROM transactions WHERE id=?", (manual_tx_id,)).fetchone()[0] == pytest.approx(0.92)
    c3.close()
    assert h_row[0] == pytest.approx(15.5)
    assert h_row[1] == pytest.approx(3100.0)
    assert h_row[2] == pytest.approx(0.92)


def test_r5_p1_11_middle_row_financial_mutation_invalidates_stamp_and_hot_cache_skips_payload(tmp_path):
    """P1-11: mutating a middle non-max records row changes _compute_canonical_source_stamp across same-conn and WAL cross-conn reads, while repeated unchanged GET hits cache with zero records query."""
    mdb = tmp_path / "m_stamp.db"
    _create_canonical_market_db(
        mdb, day="2026-11-25", stocks=[{"ts_code": "600036.SH", "close": 35.0, "pb": 0.85, "pe_ttm": 5.8}],
    )
    mc = sqlite3.connect(str(mdb))
    mc.execute("PRAGMA journal_mode=WAL")
    mc.execute("ALTER TABLE records ADD COLUMN record_key TEXT DEFAULT 'k0'")
    mc.executemany(
        "INSERT INTO records (source, source_key, record_key, ts_code, effective_date, payload) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("financial", "s1", "rk1", "600000.SH", "2026-11-01", '{"bvps": 5.0}'),
            ("financial", "s2", "rk2", "600036.SH", "2026-11-05", '{"bvps": 10.0}'),
            ("financial", "s3", "rk3", "601398.SH", "2026-11-10", '{"bvps": 8.0}'),
        ],
    )
    mc.commit()

    from web.backend.services import production_market

    with production_market.connect_readonly(mdb) as ro1:
        s1 = iv_svc._compute_canonical_source_stamp(ro1, "2026-11-25")

    # Repeated read on a fresh bound read-only connection on unchanged WAL DB MUST hit _CANONICAL_STAMP_CACHE with zero SQL against records!
    with production_market.connect_readonly(mdb) as ro2:
        traced_sql: list[str] = []
        ro2.set_trace_callback(traced_sql.append)
        s1_hot = iv_svc._compute_canonical_source_stamp(ro2, "2026-11-25")
        ro2.set_trace_callback(None)
        assert s1_hot == s1
        assert not any("FROM records" in q for q in traced_sql)

        # Mutate ONLY middle row (s2/rk2 -> s2/rk2_mod & payload) -> same-conn AND second WAL ro-conn MUST both observe changed stamp!
        mc.execute("UPDATE records SET record_key='rk2_mod', payload='{\"bvps\": 12.0}' WHERE source_key='s2'")
        mc.commit()
        s2_same = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")
        s2_ro = iv_svc._compute_canonical_source_stamp(ro2, "2026-11-25")
    mc.close()
    assert s2_same != s1
    assert s2_ro == s2_same


def test_r5_p1_15_same_content_save_and_journal_preserve_existing_bak(tmp_path, monkeypatch):
    """P1-15: saving identical content preserves previous .bak='B'; crafted same-content .bak.pending cleans itself without touching .bak."""
    s_root = tmp_path / "proj_same"
    (s_root / "config" / "strategies").mkdir(parents=True)
    s_live = s_root / "config" / "scoring.yaml"
    st_live = s_root / "config" / "strategies" / "dashu_v1.yaml"
    udb = tmp_path / "p15_same.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status) VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    sc_a = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=65.0), allow_unicode=True)
    st_a = yaml.safe_dump(copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE), allow_unicode=True)
    for mod, live_path, content_a, reader in (
        (settings_api, s_live, sc_a, lambda: settings_api.get_scoring_rules()),
        (strategy_api, st_live, st_a, lambda: strategy_api.get_strategy_config("dashu_v1")),
    ):
        bak_path = Path(str(live_path) + ".bak")
        pend_path = Path(str(live_path) + ".bak.pending")

        # 1. Identical save A -> A leaves existing .bak = B untouched and creates no journal
        live_path.write_text(content_a, encoding="utf-8")
        bak_path.write_text("bak: B\n", encoding="utf-8")
        mod._atomic_replace_with_backup(str(live_path), content_a, content_a)
        assert live_path.read_text(encoding="utf-8") == content_a
        assert bak_path.read_text(encoding="utf-8") == "bak: B\n"
        assert not pend_path.exists()

        # 2. Pre-live crash on same-content journal (prev_content=A, exp=H(A)) leaves .bak=B untouched
        pend_path.write_text(
            json.dumps({
                "prev_content": content_a,
                "expected_live_sha256": hashlib.sha256(content_a.encode("utf-8")).hexdigest(),
            }),
            encoding="utf-8",
        )
        reader()
        assert bak_path.read_text(encoding="utf-8") == "bak: B\n"
        assert not pend_path.exists()


def test_r5_backup_same_length_corruption_bad_marker_type_and_checkpoint_unique_tag(tmp_path, monkeypatch):
    """Backup P1: same-length DB corruption cannot evict earlier intact backup; {"result":"bad"} marker rebuilds; same-second checkpoints produce unique Docker tags."""
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    proj = tmp_path / "proj"
    data_dir = proj / "data"
    (data_dir / "data_center").mkdir(parents=True)
    for name in ("market.db", "user_data.db"):
        conn = sqlite3.connect(str(data_dir / name))
        conn.execute("CREATE TABLE t (x INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

    b_root = tmp_path / "backups"
    b_root.mkdir()
    monkeypatch.setattr(backup_store, "BACKUP_ROOT", b_root)
    monkeypatch.setattr(data_center_worker, "ROOT", proj)
    monkeypatch.setattr(save_deployment_checkpoint, "BACKUP_ROOT", b_root)
    monkeypatch.setattr(save_deployment_checkpoint, "ROOT", proj)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**12, 0, 10**12))

    # 1. ensure_backup handles {"result": "bad"} without AttributeError
    marker = proj / "data/data_center/prepublication-backup.json"
    marker.write_text(json.dumps({"as_of": "2026-11-30", "result": "bad"}), encoding="utf-8")
    data_center_worker.ensure_backup("2026-11-30")
    loaded = json.loads(marker.read_text(encoding="utf-8"))
    assert isinstance(loaded.get("result"), dict)
    first_dir = Path(loaded["result"]["directory"])
    assert backup_store.is_complete_backup(first_dir, verify_hash=True)

    # 2. Same-second checkpoints emit unique folder suffixes AND unique Docker rollback tags
    for rel in (
        "compose.workstation.yml", "web/backend/Dockerfile.workstation",
        "web/frontend/Dockerfile.workstation", "web/frontend/nginx.workstation.conf",
        "web/backend/requirements.workstation.lock.txt",
    ):
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("# test\n", encoding="utf-8")

    fixed_utc = save_deployment_checkpoint.datetime(2026, 11, 30, 8, 0, 0, tzinfo=save_deployment_checkpoint.timezone.utc)

    class _FrozenUTC:
        @staticmethod
        def now(_tz=None):
            return fixed_utc

    tagged_cmds: list[list[str]] = []

    def _fake_check_output(cmd, **kw):
        if cmd[:2] == ["git", "rev-parse"]:
            return "deadbeef\n"
        if cmd[:2] == ["git", "diff"]:
            return b""
        if cmd[:2] == ["docker", "inspect"]:
            return json.dumps([{"Image": f"img-{cmd[2]}"}])
        raise AssertionError(f"unexpected check_output: {cmd}")

    def _fake_run(cmd, **kw):
        tagged_cmds.append(cmd)
        return None

    monkeypatch.setattr(save_deployment_checkpoint, "datetime", _FrozenUTC)
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, "check_output", _fake_check_output)
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, "run", _fake_run)

    save_deployment_checkpoint.main()
    save_deployment_checkpoint.main()

    cp1 = b_root / "before-tdx-20261130T080000Z-000002"
    cp2 = b_root / "before-tdx-20261130T080000Z-000003"
    assert cp1.is_dir() and cp2.is_dir()
    assert backup_store.is_complete_backup(cp1, verify_hash=True)
    assert backup_store.is_complete_backup(cp2, verify_hash=True)
    all_tags = [cmd[-1] for cmd in tagged_cmds]
    assert len(all_tags) == 4 and len(set(all_tags)) == 4
    assert any(t.endswith(":before-tdx-20261130t080000z-000003") for t in all_tags)


# =====================================================================
# Round 6 Adversarial Regression Tests (All 6 Remaining R5 REOPEN Probes)
# =====================================================================


def test_r6_p0_01_plan_group_by_anchor_ignores_stale_pool_industry(tmp_path):
    """P0-01: group_by='anchor_industry' with base CSV having only tdx_l1='银行' ignores stale stock_pool.industry='旧地产开发'."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"银行": 0.5, "旧地产开发": 0.8}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 5.0, "旧地产开发": 10.0}
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    mdb = tmp_path / "m_r6_p01.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 30.0, "pb": 0.5, "pe_ttm": 5.0, "low_252d": 30.0}],
    )
    udb = tmp_path / "u_r6_p01.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, valuation_signature) "
        "VALUES ('600036.SH', '招行', '旧地产开发', 0.5, 5.0, 0.8, 10.0, 90.0, '2026-11-25', ?)",
        (sigs["600036.SH"],),
    )
    uc.commit()
    uc.close()

    base_csv = tmp_path / "base_r6_p01.csv"
    base_csv.write_text("ts_code,name,tdx_l1\n600036.SH,招行,银行\n", encoding="utf-8")

    plan = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        base_path=str(base_csv),
        expected_trade_date="2026-11-25",
        group_by="anchor_industry",
    )
    assert plan["status"] == "success"
    row = plan["data"][0]
    assert row["industry"] == "银行"
    assert row["anchor_industry"] == "银行"
    assert row["tdx_l1"] == "银行"
    assert row["anchor_pb"] == pytest.approx(0.5)


def test_r6_p0_02_offline_inspector_fail_closed_when_config_or_rescore_fails(tmp_path, monkeypatch):
    """P0-02: offline dashu_inspector with entry_min_score=99.97 MUST fail closed (pending_verification) when config/rescore fails."""
    udb = tmp_path / "u_r6_p02.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_fc', 'FC', 200000, 0)")
    uc.commit()
    uc.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 99.97, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))
    monkeypatch.setattr(stock_pool_api, "get_stock_pool", lambda: {
        "status": "success",
        "data": [{
            "ts_code": "600036.SH", "name": "招行", "tdx_l1": "银行", "tdx_l2": "银行", "anchor_industry": "",
            "industry": "银行", "pb": 1.0, "pe": 4.0, "score": 99.97,
            "latest": 10.2, "low_252d": 10.0, "rise_from_1y_low_pct": 2.0,
            "price_date": "2026-11-25", "valuation_date": "2026-11-25",
        }],
        "excluded_prices": {},
    })

    # (a) _get_scoring_config returns None -> fail closed
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: None)
    r_none = dashu_inspector.inspect_account("acc_fc")
    assert r_none["new_buy_candidates"] == []
    assert any(p["ts_code"] == "600036.SH" and p["stage"] == "new_buy_score_unavailable" for p in r_none["pending_verification"])

    # (b) _get_scoring_config raises -> fail closed
    def _boom():
        raise RuntimeError("config unreadable")
    monkeypatch.setattr(analysis_api, "_get_scoring_config", _boom)
    r_err = dashu_inspector.inspect_account("acc_fc")
    assert r_err["new_buy_candidates"] == []
    assert any(p["ts_code"] == "600036.SH" and p["stage"] == "new_buy_score_unavailable" for p in r_err["pending_verification"])

    # (c) calc_three_good_score_detail raises -> fail closed
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: _minimal_scoring_cfg(min_total_score=0.0))
    monkeypatch.setattr(analysis_api.build_portfolio, "calc_three_good_score_detail", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rescore boom")))
    r_rescore = dashu_inspector.inspect_account("acc_fc")
    assert r_rescore["new_buy_candidates"] == []
    assert any(p["ts_code"] == "600036.SH" and p["stage"] == "new_buy_score_unavailable" for p in r_rescore["pending_verification"])


def test_r6_p1_08_snapshot_addon_buy_pb_clear_preserves_opening_pb(tmp_path, monkeypatch):
    """P1-08: clearing buy_pb=None on an add-on BUY after a snapshot opening holding preserves holdings.buy_pb=0.85, while clearing a true post-sell rebuy sets 0.0."""
    from web.backend.api import transactions as tx_api

    udb = tmp_path / "tx_r6_p08.db"
    c = sqlite3.connect(str(udb))
    db_mod._create_tables(c)
    c.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc1', 'A', 100000)")
    c.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at) "
        "VALUES ('acc1', '600004.SH', 'Sample', 100, 15.0, 1500.0, 0.85, '2026-01-01', '2026-01-01')"
    )
    c.commit()
    c.close()

    monkeypatch.setattr(tx_api, "get_db", lambda: _sqlite_ctx(udb))

    # 1. Add-on BUY on top of snapshot holding (100 -> 200), then clear add-on buy_pb=None -> holdings.buy_pb stays 0.85!
    r_add = tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="BUY", price=10.0, amount=100, date="2026-01-02", buy_pb=1.1,
    ))
    assert r_add["status"] == "success"
    addon_tx_id = r_add["id"]

    r_clear_addon = tx_api.update_transaction(addon_tx_id, tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="BUY", price=10.0, amount=100, date="2026-01-02", buy_pb=None,
    ))
    assert r_clear_addon["status"] == "success"
    c_chk = sqlite3.connect(str(udb))
    assert c_chk.execute("SELECT buy_pb FROM transactions WHERE id=?", (addon_tx_id,)).fetchone()[0] is None
    h1 = c_chk.execute("SELECT buy_pb, quantity FROM holdings WHERE account_id='acc1' AND ts_code='600004.SH'").fetchone()
    c_chk.close()
    assert h1[0] == pytest.approx(0.85)
    assert h1[1] == 200

    # 2. Partial SELL 50 then another add-on BUY, clear its buy_pb=None -> holdings.buy_pb still stays 0.85!
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="SELL", price=12.0, amount=50, date="2026-01-03",
    ))
    r_add2 = tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="BUY", price=11.0, amount=50, date="2026-01-04", buy_pb=1.2,
    ))
    r_clear_add2 = tx_api.update_transaction(r_add2["id"], tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="BUY", price=11.0, amount=50, date="2026-01-04", buy_pb=None,
    ))
    assert r_clear_add2["status"] == "success"
    c_chk2 = sqlite3.connect(str(udb))
    assert c_chk2.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600004.SH'").fetchone()[0] == pytest.approx(0.85)
    c_chk2.close()

    # 3. Full SELL 200 (clear cycle) -> true re-buy BUY 100 (buy_pb=1.3) -> clear buy_pb=None -> MUST clear holdings.buy_pb to 0.0!
    tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="SELL", price=13.0, amount=200, date="2026-01-05",
    ))
    r_rebuy = tx_api.create_transaction("acc1", tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="BUY", price=12.0, amount=100, date="2026-01-06", buy_pb=1.3,
    ))
    r_clear_rebuy = tx_api.update_transaction(r_rebuy["id"], tx_api.TransactionCreate(
        ts_code="600004.SH", name="Sample", trans_type="BUY", price=12.0, amount=100, date="2026-01-06", buy_pb=None,
    ))
    assert r_clear_rebuy["status"] == "success"
    c_chk3 = sqlite3.connect(str(udb))
    assert c_chk3.execute("SELECT buy_pb FROM holdings WHERE account_id='acc1' AND ts_code='600004.SH'").fetchone()[0] == pytest.approx(0.0)
    c_chk3.close()


def test_r6_p1_11_stamp_detects_imports_reader_version_metadata_and_capital_run_id(tmp_path, monkeypatch):
    """P1-11: _compute_canonical_source_stamp & _check_canonical_cache_freshness detect imports.reader_version, imports.metadata, and market_capital_observation.run_id."""
    mdb = tmp_path / "m_r6_stamp.db"
    _create_canonical_market_db(
        mdb, day="2026-11-25", stocks=[{"ts_code": "600036.SH", "close": 35.0, "pb": 0.85, "pe_ttm": 5.8}],
    )
    mc = sqlite3.connect(str(mdb))
    mc.execute("ALTER TABLE imports ADD COLUMN metadata TEXT")
    mc.execute("ALTER TABLE imports ADD COLUMN reader_version TEXT")
    mc.execute(
        "INSERT OR REPLACE INTO imports (source, source_key, sha256, metadata, reader_version) "
        "VALUES ('financial', '20260930', 'sha_fin', '{\"pack\":1}', 'r1')"
    )
    mc.execute(
        "INSERT OR REPLACE INTO market_capital_observation (ts_code, trade_date, total_shares, cache_updated, captured_at, source_sha256, run_id) "
        "VALUES ('600036.SH', '2026-11-25', '25219845601', '2026-11-25', '2026-11-25T15:00:00', 'csha', 'run-1')"
    )
    mc.commit()
    s0 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")

    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda _p=None: "2026-11-25")
    monkeypatch.setattr(iv_svc, "get_market_db", lambda: _sqlite_ctx(mdb))

    # 1. imports.reader_version changes -> stamp changes & freshness flags stale
    mc.execute("UPDATE imports SET reader_version = 'r2' WHERE source = 'financial'")
    mc.commit()
    s1 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")
    assert s1 != s0
    assert iv_svc._check_canonical_cache_freshness("2026-11-25", s0)["asof_stale"] is True

    # 2. imports.metadata changes -> stamp changes & freshness flags stale
    mc.execute("UPDATE imports SET metadata = '{\"pack\":2}' WHERE source = 'financial'")
    mc.commit()
    s2 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")
    assert s2 != s1
    assert iv_svc._check_canonical_cache_freshness("2026-11-25", s1)["asof_stale"] is True

    # 3. market_capital_observation.run_id changes -> stamp changes & freshness flags stale
    mc.execute("UPDATE market_capital_observation SET run_id = 'run-2' WHERE ts_code = '600036.SH'")
    mc.commit()
    s3 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25")
    mc.close()
    assert s3 != s2
    assert iv_svc._check_canonical_cache_freshness("2026-11-25", s2)["asof_stale"] is True


def test_r6_p1_13_null_low_rejected_both_modes_and_stock_pool_passes_l2_to_inspector(tmp_path, monkeypatch):
    """P1-13: pool reuse requires non-null equal low_252d in BOTH official and offline modes; load_stock_pool supplies tdx_l2/anchor_industry to dashu_inspector."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"银行": 1.0, "全国性银行": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 8.0, "全国性银行": 5.0}
    cfg_raw = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_hash = hashlib.sha256(cfg_raw.encode("utf-8")).hexdigest()[:16]
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(cfg_raw, encoding="utf-8")

    # (a) Official canonical mode: BOTH pool.low_252d=NULL and live low_252d=NULL -> MUST NOT reuse!
    mdb = tmp_path / "m_r6_p13.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 30.0, "pb": 1.0, "pe_ttm": 8.0, "low_1y": None}],
    )
    mc = sqlite3.connect(str(mdb))
    mc.execute("DELETE FROM market_raw_daily WHERE ts_code='600036.SH' AND trade_date != '2026-11-25'")
    mc.commit()
    mc.close()
    # Keep only 2026-11-25? Then MIN(low) on 2026-11-25 would be 30.0! Use two dates where low=NULL on both or mock NULL low_1y:
    udb = tmp_path / "u_r6_p13.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES ('600036.SH', '招行', '银行', '全国性银行', '')"
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, pb_score, pe_score, dist_score, low_252d, valuation_date, valuation_signature, scoring_config_hash) "
        "VALUES ('600036.SH', '招行', '银行', 1.0, 8.0, 0.5, 5.0, 40.0, 50.0, 50.0, NULL, NULL, '2026-11-25', ?, ?)",
        (sigs["600036.SH"], cfg_hash),
    )
    uc.commit()
    uc.close()
    orig_fetch_1y = build_portfolio._fetch_prices_and_1y_low
    monkeypatch.setattr(
        build_portfolio,
        "_fetch_prices_and_1y_low",
        lambda *a, **k: {"600036.SH": {"close": 30.0, "min_1y_low": None, "rise_from_1y_low_pct": None, "rise_from_1y_low_pct_exact": None}},
    )
    plan_offi = build_portfolio.generate_portfolio_plan(
        capital=100_000, config_path=str(cfg_path), user_db_path=str(udb),
        market_db_path=str(mdb), expected_trade_date="2026-11-25",
    )
    assert plan_offi["summary"]["pool_scores_reused_count"] == 0
    monkeypatch.setattr(build_portfolio, "_fetch_prices_and_1y_low", orig_fetch_1y)

    # (b) Offline CSV mode: pool.low_252d=NULL or != live_low -> MUST NOT reuse!
    en_csv = tmp_path / "en_r6_p13.csv"
    en_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,pb,pe_ttm,latest,low_252d,rise_from_1y_low_pct\n"
        "600036.SH,招行,银行,全国性银行,1.0,8.0,30.0,30.0,0.0\n",
        encoding="utf-8",
    )
    uc = sqlite3.connect(str(udb))
    uc.execute(
        "UPDATE stock_pool SET pb_score=50.0, pe_score=50.0, dist_score=100.0, score=60.0, low_252d=NULL WHERE ts_code='600036.SH'"
    )
    uc.commit()
    uc.close()
    plan_off_null = build_portfolio.generate_portfolio_plan(
        capital=100_000, config_path=str(cfg_path), user_db_path=str(udb),
        enriched_path=str(en_csv), official_mode=False, allow_offline_fallback=True,
    )
    assert plan_off_null["summary"]["pool_scores_reused_count"] == 0

    uc = sqlite3.connect(str(udb))
    uc.execute("UPDATE stock_pool SET low_252d=29.0 WHERE ts_code='600036.SH'")
    uc.commit()
    uc.close()
    plan_off_diff = build_portfolio.generate_portfolio_plan(
        capital=100_000, config_path=str(cfg_path), user_db_path=str(udb),
        enriched_path=str(en_csv), official_mode=False, allow_offline_fallback=True,
    )
    assert plan_off_diff["summary"]["pool_scores_reused_count"] == 0

    # (c) Real load_stock_pool(read_only=True) preserves tdx_l2/anchor_industry and dashu_inspector uses L2 anchor (0.5 -> pb=0.5 scores 100 vs L1=1.0)
    cfg_l2 = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_l2["positives"]["pb"]["anchors_by_industry"] = {"银行": 1.0, "全国性银行": 0.5}
    cfg_l2["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 8.0, "全国性银行": 5.0}
    uc = sqlite3.connect(str(udb))
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_l2', 'L2', 200000, 0)")
    uc.execute(
        "UPDATE stock_pool SET pb=0.5, pe=5.0, score=90.0 WHERE ts_code='600036.SH'"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(stock_pool_api, "_DEFAULT_GET_DB", stock_pool_api.get_db)
    monkeypatch.setattr(stock_pool_api, "get_db", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(stock_pool_api, "_get_industry_map", lambda: {})
    monkeypatch.setattr(production_market, "enabled", lambda: True)
    monkeypatch.setattr(
        production_market,
        "reference_prices",
        lambda codes, **kw: {
            "600036.SH": {
                "latest": 30.0, "trade_date": "2026-11-25", "pct_chg": 0.0,
                "low_252d": 30.0, "low_756d": 25.0, "low_all": 20.0,
                "rise_from_1y_low_pct": 0.0, "rise_from_1y_low_pct_exact": 0.0,
                "rise_from_3y_low_pct": 20.0, "rise_from_all_low_pct": 50.0,
                "price_source": "canonical",
            }
        },
    )
    pool_loaded = stock_pool_api.load_stock_pool(read_only=True)
    assert len(pool_loaded["data"]) == 1
    assert pool_loaded["data"][0]["tdx_l1"] == "银行"
    assert pool_loaded["data"][0]["tdx_l2"] == "全国性银行"
    assert pool_loaded["data"][0]["anchor_industry"] == ""

    # With PB=1.0, PE=8.0 -> under L1('银行', anchor=1.0/8.0) score=100, under L2('全国性银行', anchor=0.5/5.0) score=68.0 (< 95.0)
    uc = sqlite3.connect(str(udb))
    uc.execute("UPDATE stock_pool SET pb=1.0, pe=8.0, score=100.0 WHERE ts_code='600036.SH'")
    uc.commit()
    uc.close()
    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 95.0, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: cfg_l2)
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))
    insp_l2 = dashu_inspector.inspect_account("acc_l2")
    assert insp_l2["new_buy_candidates"] == []  # Correctly resolved L2 ('全国性银行', score 68 < 95) instead of stale L1 ('银行', score 100)!


def test_r6_backup_five_same_second_checkpoints_oserror_preservation_and_concurrent_prune(tmp_path, monkeypatch):
    """Backup P1: 5 same-second checkpoints across prune keep unique tags & latest dir intact; OSError never deletes intact backup; concurrent backup()+checkpoint() never raises FileNotFoundError."""
    import threading
    from operations import backup_store, data_center_worker, save_deployment_checkpoint

    proj = tmp_path / "proj"
    data_dir = proj / "data"
    (data_dir / "data_center").mkdir(parents=True)
    for name in ("market.db", "user_data.db"):
        conn = sqlite3.connect(str(data_dir / name))
        conn.execute("CREATE TABLE t (x INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()
    for rel in (
        "compose.workstation.yml", "web/backend/Dockerfile.workstation",
        "web/frontend/Dockerfile.workstation", "web/frontend/nginx.workstation.conf",
        "web/backend/requirements.workstation.lock.txt",
    ):
        fp = proj / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("# test\n", encoding="utf-8")

    b_root = tmp_path / "backups"
    b_root.mkdir()
    monkeypatch.setattr(backup_store, "BACKUP_ROOT", b_root)
    monkeypatch.setattr(data_center_worker, "ROOT", proj)
    monkeypatch.setattr(save_deployment_checkpoint, "BACKUP_ROOT", b_root)
    monkeypatch.setattr(save_deployment_checkpoint, "ROOT", proj)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**12, 0, 10**12))

    fixed_utc = save_deployment_checkpoint.datetime(2026, 11, 30, 8, 0, 0, tzinfo=save_deployment_checkpoint.timezone.utc)

    class _FrozenUTC:
        @staticmethod
        def now(_tz=None):
            return fixed_utc

    tagged_cmds: list[list[str]] = []
    tagged_lock = threading.Lock()

    def _fake_check_output(cmd, **kw):
        if cmd[:2] == ["git", "rev-parse"]:
            return "deadbeef\n"
        if cmd[:2] == ["git", "diff"]:
            return b""
        if cmd[:2] == ["docker", "inspect"]:
            return json.dumps([{"Image": f"img-{cmd[2]}"}])
        raise AssertionError(f"unexpected check_output: {cmd}")

    def _fake_run(cmd, **kw):
        with tagged_lock:
            tagged_cmds.append(cmd)

    monkeypatch.setattr(save_deployment_checkpoint, "datetime", _FrozenUTC)
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, "check_output", _fake_check_output)
    monkeypatch.setattr(save_deployment_checkpoint.subprocess, "run", _fake_run)

    # 1. 5 same-second checkpoints across prune -> 10 unique tags, latest -000004 kept and valid
    for _ in range(5):
        save_deployment_checkpoint.main()

    all_tags = [cmd[-1] for cmd in tagged_cmds]
    assert len(all_tags) == 10 and len(set(all_tags)) == 10
    fifth_cp = b_root / "before-tdx-20261130T080000Z-000005"
    assert fifth_cp.is_dir()
    assert backup_store.is_complete_backup(fifth_cp, verify_hash=True)

    # 2. Concurrent backup() + checkpoint() with extra old checkpoints/dailies to prune simultaneously
    errs: list[Exception] = []

    def _run_daily():
        try:
            for _ in range(3):
                data_center_worker.backup()
        except Exception as exc:
            errs.append(exc)

    def _run_ckpt():
        try:
            for _ in range(3):
                save_deployment_checkpoint.main()
        except Exception as exc:
            errs.append(exc)

    t1 = threading.Thread(target=_run_daily)
    t2 = threading.Thread(target=_run_ckpt)
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert errs == []
    kept_cps = [p for p in b_root.iterdir() if p.is_dir() and p.name.startswith("before-")]
    assert len(kept_cps) == 3
    assert all(backup_store.is_complete_backup(p, verify_hash=True) for p in kept_cps)


# =====================================================================
# Round 7 Adversarial Regression Tests (All 7 Remaining R6 Findings)
# =====================================================================


def test_r7_p0_01_base_path_loaded_with_market_db_and_holdings_aligned(tmp_path):
    """P0-01: base_path loads BEFORE valuation source selection so market.db / stock_pool modes AND held_by_industry match base_path instead of stale stock_pool.industry."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"银行": 0.5, "旧地产开发": 0.8}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 5.0, "旧地产开发": 10.0}
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    mdb = tmp_path / "m_r7_p01.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 10.0, "pb": 0.5, "pe_ttm": 5.0, "low_1y": 10.0}],
    )
    udb = tmp_path / "u_r7_p01.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance) VALUES ('acc_r7', 'R7', 100000)")
    uc.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb) "
        "VALUES ('acc_r7', '600036.SH', '招行', 100, 10.0, 1000.0, 0.5)"
    )
    # Note: stock_industry table is intentionally empty; base_path carries authoritative tdx_l1='银行',
    # while stale stock_pool carries industry='旧地产开发'!
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, valuation_signature) "
        "VALUES ('600036.SH', '招行', '旧地产开发', 0.5, 5.0, 0.8, 10.0, 90.0, '2026-11-25', ?)",
        (sigs["600036.SH"],),
    )
    uc.commit()
    uc.close()

    base_csv = tmp_path / "base_r7.csv"
    base_csv.write_text("ts_code,name,tdx_l1\n600036.SH,招行,银行\n", encoding="utf-8")

    plan_mkt = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        base_path=str(base_csv),
        account_id="acc_r7",
        expected_trade_date="2026-11-25",
        group_by="anchor_industry",
    )
    assert plan_mkt["status"] == "success"
    row_mkt = plan_mkt["data"][0]
    assert row_mkt["industry"] == "银行"
    assert row_mkt["anchor_industry"] == "银行"
    assert row_mkt["tdx_l1"] == "银行"
    assert row_mkt["anchor_pb"] == pytest.approx(0.5)
    assert row_mkt["current_mv"] > 0
    assert row_mkt["rebalance_status"] != "new"

    # Also verify offline CSV fallback aligns BOTH candidate and holding into '银行'
    en_csv = tmp_path / "en_r7.csv"
    en_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,latest,low_252d,rise_from_1y_low_pct\n"
        "600036.SH,招行,旧地产,旧地产开发,旧地产开发,0.5,5.0,10.0,10.0,0.0\n",
        encoding="utf-8",
    )
    plan_csv = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        base_path=str(base_csv),
        enriched_path=str(en_csv),
        account_id="acc_r7",
        official_mode=False,
        allow_offline_fallback=True,
        group_by="anchor_industry",
    )
    row_csv = plan_csv["data"][0]
    assert row_csv["industry"] == "银行"
    assert row_csv["anchor_pb"] == pytest.approx(0.5)
    assert row_csv["current_mv"] > 0


def test_r7_p0_02_offline_inspector_ignores_prepopulated_score_exact_when_config_missing(tmp_path, monkeypatch):
    """P0-02: even if a pool row injects score_exact=100.0, offline inspect_account with min_score=99.97 MUST fail closed when scoring config is missing."""
    udb = tmp_path / "u_r7_p02.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r7_02', 'R702', 200000, 0)")
    uc.commit()
    uc.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 99.97, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: None)
    monkeypatch.setattr(stock_pool_api, "get_stock_pool", lambda: {
        "status": "success",
        "data": [{
            "ts_code": "600036.SH", "name": "招行", "tdx_l1": "银行", "tdx_l2": "银行", "anchor_industry": "",
            "industry": "银行", "pb": 1.0, "pe": 4.0, "score": 100.0, "score_exact": 100.0,
            "latest": 10.2, "low_252d": 10.0, "rise_from_1y_low_pct": 2.0,
            "price_date": "2026-11-25", "valuation_date": "2026-11-25",
        }],
        "excluded_prices": {},
    })

    rep = dashu_inspector.inspect_account("acc_r7_02")
    assert rep["new_buy_candidates"] == []
    assert any(p["ts_code"] == "600036.SH" and p["stage"] == "new_buy_score_unavailable" for p in rep["pending_verification"])


def test_r7_p1_13_authoritative_l2_without_l1_never_falls_back_to_stale_pool_industry(tmp_path, monkeypatch):
    """P1-13: authoritative stock_industry with L2/anchor but empty tdx_l1 NEVER borrows stale stock_pool.industry as L1 (routes to pending_verification when L2->L1 unknown, or resolves unambiguous L2->L1)."""
    cfg = _minimal_scoring_cfg(min_total_score=80.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"银行": 1.0, "未知锚点": 0.5, "全国性银行": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 8.0, "未知锚点": 4.0, "全国性银行": 4.0}

    udb = tmp_path / "u_r7_p13.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r7_13', 'R713', 200000, 0)")
    # Authoritative row has empty tdx_l1 and L2/anchor not mapped to any L1; stale stock_pool.industry='银行' gives score 100 if leaked!
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600036.SH', '招行', '', '未知二级', '未知锚点')"
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date) "
        "VALUES ('600036.SH', '招行', '银行', 1.0, 8.0, 1.0, 8.0, 100.0, '2026-11-25')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(stock_pool_api, "_DEFAULT_GET_DB", stock_pool_api.get_db)
    monkeypatch.setattr(stock_pool_api, "get_db", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(stock_pool_api, "_get_industry_map", lambda: {})
    monkeypatch.setattr(production_market, "enabled", lambda: True)
    monkeypatch.setattr(
        production_market,
        "reference_prices",
        lambda codes, **kw: {
            "600036.SH": {
                "latest": 30.0, "trade_date": "2026-11-25", "pct_chg": 0.0,
                "low_252d": 30.0, "low_756d": 25.0, "low_all": 20.0,
                "rise_from_1y_low_pct": 0.0, "rise_from_1y_low_pct_exact": 0.0,
                "rise_from_3y_low_pct": 20.0, "rise_from_all_low_pct": 50.0,
                "price_source": "canonical",
            }
        },
    )
    pool_out = stock_pool_api.load_stock_pool(read_only=True)
    assert pool_out["data"][0]["tdx_l1"] == ""

    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 80.0, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: cfg)
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))

    rep1 = dashu_inspector.inspect_account("acc_r7_13")
    assert rep1["new_buy_candidates"] == []
    assert any(p["ts_code"] == "600036.SH" and p["stage"] == "new_buy_industry_missing" for p in rep1["pending_verification"])

    # When an unambiguous L2->L1 mapping exists in stock_industry ('全国性银行' -> '银行'), tdx_l1 resolves cleanly without stale pool leak
    uc = sqlite3.connect(str(udb))
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('601398.SH', '工行', '银行', '全国性银行', '')"
    )
    uc.execute("UPDATE stock_industry SET tdx_l2='全国性银行', anchor_industry='' WHERE ts_code='600036.SH'")
    uc.execute("UPDATE stock_pool SET industry='旧地产开发' WHERE ts_code='600036.SH'")
    uc.commit()
    uc.close()
    pool_out2 = stock_pool_api.load_stock_pool(read_only=True)
    assert pool_out2["data"][0]["tdx_l1"] == "银行"


def test_r7_p1_11_stamp_covers_gbbq_quote_ref_evidence_and_zero_sql_hot_hit(tmp_path, monkeypatch):
    """P1-11: _compute_canonical_source_stamp covers gbbq, valuation_quote_reference, and market_valuation_evidence, and hot cache hit executes 0 SQL queries."""
    mdb = tmp_path / "m_r7_stamp.db"
    _create_canonical_market_db(
        mdb, day="2026-11-25", stocks=[{"ts_code": "600036.SH", "close": 35.0, "pb": 0.85, "pe_ttm": 5.8}],
    )
    mc = sqlite3.connect(str(mdb))
    mc.execute("INSERT INTO records VALUES ('gbbq', 'current', '600036.SH', '2026-11-20', '{\"bonus\":0}')")
    mc.execute("INSERT INTO valuation_quote_reference VALUES ('600036.SH', '2026-11-25', '{\"q\":1}', 'sha_q1')")
    mc.execute(
        "INSERT INTO market_valuation_evidence VALUES ('600036.SH', 'indicator', 'tushare.fina_indicator', '2026-11-25', '{\"ok\":1}', 'sha_e1')"
    )
    mc.commit()

    from web.backend.services import production_market

    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda _p=None: "2026-11-25")
    monkeypatch.setattr(iv_svc, "get_market_db", lambda: production_market.connect_readonly(mdb))

    with production_market.connect_readonly(mdb) as rc0:
        s0 = iv_svc._compute_canonical_source_stamp(rc0, "2026-11-25", db_path=str(mdb))

    # Hot hit on a fresh bound readonly connection with db_path passed executes LITERAL 0 SQL queries when dynamic SQLite binding is active!
    with production_market.connect_readonly(mdb) as rc_hot:
        traced_sql: list[str] = []
        rc_hot.set_trace_callback(traced_sql.append)
        s0_hot = iv_svc._compute_canonical_source_stamp(rc_hot, "2026-11-25", db_path=str(mdb))
        rc_hot.set_trace_callback(None)
        assert s0_hot == s0
        if db_mod._get_libsqlite3() is not None:
            assert traced_sql == []
        else:
            assert db_mod.get_bound_market_db_entry(rc_hot) is None

    # 1. gbbq mutation changes stamp & flags stale
    mc.execute("UPDATE records SET payload='{\"bonus\":1}' WHERE source='gbbq'")
    mc.commit()
    s1 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25", db_path=str(mdb))
    assert s1 != s0
    assert iv_svc._check_canonical_cache_freshness("2026-11-25", s0)["asof_stale"] is True

    # 2. valuation_quote_reference mutation changes stamp & flags stale
    mc.execute("UPDATE valuation_quote_reference SET payload='{\"q\":2}', sha256='sha_q2' WHERE ts_code='600036.SH'")
    mc.commit()
    s2 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25", db_path=str(mdb))
    assert s2 != s1
    assert iv_svc._check_canonical_cache_freshness("2026-11-25", s1)["asof_stale"] is True

    # 3. market_valuation_evidence mutation (including corrupt payload) changes stamp & flags stale
    mc.execute("UPDATE market_valuation_evidence SET payload='{bad-json' WHERE ts_code='600036.SH'")
    mc.commit()
    s3 = iv_svc._compute_canonical_source_stamp(mc, "2026-11-25", db_path=str(mdb))
    mc.close()
    assert s3 != s2
    assert iv_svc._check_canonical_cache_freshness("2026-11-25", s2)["asof_stale"] is True


def test_r7_p1_15_pending_journal_read_oserror_preserves_journal_and_raises(tmp_path, monkeypatch):
    """P1-15: OSError while reading .bak.pending preserves the journal file and raises instead of deleting recovery data."""
    import builtins
    from web.backend.api import settings as settings_api
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r7_p15"
    (s_root / "config" / "strategies").mkdir(parents=True)
    s_live = s_root / "config" / "scoring.yaml"
    st_live = s_root / "config" / "strategies" / "dashu_v1.yaml"

    for mod, live_path in ((settings_api, s_live), (strategy_api, st_live)):
        bak_path = Path(str(live_path) + ".bak")
        pend_path = Path(str(live_path) + ".bak.pending")
        live_path.write_text("live: V2\n", encoding="utf-8")
        bak_path.write_text("live: V0\n", encoding="utf-8")
        pend_path.write_text(
            json.dumps({
                "prev_content": "live: V1\n",
                "expected_live_sha256": hashlib.sha256(b"live: V2\n").hexdigest(),
            }),
            encoding="utf-8",
        )

        real_open = builtins.open

        def _err_open(file, *args, **kwargs):
            if str(file) == str(pend_path):
                raise OSError("simulated transient EIO on pending journal")
            return real_open(file, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(builtins, "open", _err_open)
            with pytest.raises(OSError):
                mod._recover_pending_publish(str(live_path))

        # Journal MUST still exist and .bak untouched; next normal recovery succeeds -> V1
        assert pend_path.exists()
        assert bak_path.read_text(encoding="utf-8") == "live: V0\n"
        assert mod._recover_pending_publish(str(live_path)) is True
        assert bak_path.read_text(encoding="utf-8") == "live: V1\n"
        assert not pend_path.exists()


def test_r7_ensure_backup_fingerprint_skips_redundant_full_reads(tmp_path, monkeypatch):
    """Worker regression: 3 consecutive ensure_backup() calls perform 0 DB reads once fingerprinted, while file edits re-hash & rebuild."""
    from operations import backup_store, data_center_worker

    proj = tmp_path / "proj_worker"
    data_dir = proj / "data"
    (data_dir / "data_center").mkdir(parents=True)
    for name in ("market.db", "user_data.db"):
        conn = sqlite3.connect(str(data_dir / name))
        conn.execute("CREATE TABLE t (x INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

    b_root = tmp_path / "backups"
    b_root.mkdir()
    monkeypatch.setattr(backup_store, "BACKUP_ROOT", b_root)
    monkeypatch.setattr(data_center_worker, "ROOT", proj)
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: shutil._ntuple_diskusage(10**12, 0, 10**12))

    # First ensure_backup creates backup & persists verified_fingerprint
    data_center_worker.ensure_backup("2026-11-30")
    marker = proj / "data/data_center/prepublication-backup.json"
    m1 = json.loads(marker.read_text(encoding="utf-8"))
    bdir = Path(m1["result"]["directory"])
    assert isinstance(m1.get("verified_fingerprint"), dict)

    # 3 consecutive ensure_backup() calls MUST trigger ZERO opens of market.db/user_data.db!
    db_opens = 0
    real_path_open = Path.open

    def _spy_open(self, *args, **kwargs):
        nonlocal db_opens
        if self.name in ("market.db", "user_data.db") and self.parent == bdir and ("rb" in args or kwargs.get("mode") == "rb"):
            db_opens += 1
        return real_path_open(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", _spy_open)
        for _ in range(3):
            data_center_worker.ensure_backup("2026-11-30")
        assert db_opens == 0

        # Legacy marker (without verified_fingerprint) performs ONE hash verification then persists fingerprint -> 0 reads thereafter
        m1.pop("verified_fingerprint", None)
        marker.write_text(json.dumps(m1), encoding="utf-8")
        data_center_worker.ensure_backup("2026-11-30")
        assert db_opens == 2
        db_opens = 0
        data_center_worker.ensure_backup("2026-11-30")
        data_center_worker.ensure_backup("2026-11-30")
        assert db_opens == 0

    # Tampering DB file changes fingerprint -> triggers re-hash & backup rebuild (still inside isolated tmp_path)!
    os.chmod(bdir / "user_data.db", 0o644)
    (bdir / "user_data.db").write_bytes(b"corrupted-bytes")
    os.chmod(bdir / "user_data.db", 0o444)
    data_center_worker.ensure_backup("2026-11-30")
    m2 = json.loads(marker.read_text(encoding="utf-8"))
    assert Path(m2["result"]["directory"]) != bdir
    assert Path(m2["result"]["directory"]).parent == b_root
    assert backup_store.is_complete_backup(Path(m2["result"]["directory"]), verify_hash=True)


# =====================================================================
# Round 8 Adversarial Regression Tests (All 5 R7 P1 Root Causes)
# =====================================================================


def test_r8_p0_01_empty_base_csv_falls_back_to_db_industry_without_stale_pool_fallback(tmp_path, monkeypatch):
    """P0-01: transient 0-byte or EIO base CSV uses DB stock_industry for matched stocks, blocks stale stock_pool.industry for unmatched candidates/holdings, emits warning, and returns clean error on empty enriched CSV."""
    from scripts.scoring import scoring as sc_mod

    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "cfg_r8_p0_01.yaml"
    cfg_text = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg_hash = sc_mod.compute_yaml_hash(cfg_text)

    mdb = tmp_path / "m_r8_p0_01.db"
    _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 30.0, "pb": 0.5, "pe_ttm": 4.0},
            {"ts_code": "600000.SH", "close": 20.0, "pb": 0.6, "pe_ttm": 5.0},
        ],
    )

    udb = tmp_path / "u_r8_p0_01.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r8_01', 'R801', 100000, 0)")
    # DB stock_industry has 600036.SH ONLY; 600000.SH is missing from stock_industry and only has stale stock_pool.industry='旧化工'
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600036.SH', '招行', '银行', '全国性银行', '银行')"
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, low_252d, scoring_config_hash) "
        "VALUES ('600036.SH', '招行', '银行', 0.5, 4.0, 0.5, 4.0, 100.0, '2026-11-25', 30.0, ?)",
        (cfg_hash,),
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, low_252d, scoring_config_hash) "
        "VALUES ('600000.SH', '浦发', '旧化工', 0.6, 5.0, 1.0, 8.0, 95.0, '2026-11-25', 20.0, ?)",
        (cfg_hash,),
    )
    uc.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_r8_01', '600000.SH', '浦发', 100, 10.0, 1000.0)"
    )
    uc.commit()
    uc.close()

    empty_base = tmp_path / "empty_base.csv"
    empty_base.write_text("", encoding="utf-8")
    empty_enriched = tmp_path / "empty_enriched.csv"
    empty_enriched.write_text("", encoding="utf-8")

    # 1. Official market.db mode with 0-byte base CSV: 600036.SH uses DB stock_industry, 600000.SH excluded & held as '未分类'
    plan_mkt = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        base_path=str(empty_base),
        expected_trade_date="2026-11-25",
        account_id="acc_r8_01",
    )
    assert plan_mkt["status"] == "success"
    assert [r["ts_code"] for r in plan_mkt["data"]] == ["600036.SH"]
    assert plan_mkt["summary"]["filtered_stats"]["missing_industry"] == 1
    assert "industry_base_warning" in plan_mkt["summary"]
    extra_inds = {e["industry"] for e in plan_mkt["summary"]["account_comparison"]["extra_held_industries"]}
    assert "旧化工" not in extra_inds
    assert "未分类" in extra_inds

    # 2. Offline stock_pool fallback with 0-byte base CSV
    plan_pool = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(tmp_path / "missing_mdb.db"),
        base_path=str(empty_base),
        official_mode=False,
        allow_offline_fallback=True,
    )
    assert plan_pool["status"] == "success"
    assert [r["ts_code"] for r in plan_pool["data"]] == ["600036.SH"]
    assert plan_pool["summary"]["filtered_stats"]["missing_industry"] == 1
    assert "industry_base_warning" in plan_pool["summary"]

    # 3. Offline market_enriched.csv fallback with 0-byte enriched CSV returns structured error dict
    plan_err = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        enriched_path=str(empty_enriched),
        base_path=str(empty_base),
        official_mode=False,
        allow_offline_fallback=True,
    )
    assert plan_err["status"] == "error"
    assert plan_err["data"] == []

    # 4. Transient EIO during pd.read_csv(base_path) triggers warning and blocks stale pool_row['industry']
    import errno
    real_read_csv = build_portfolio.pd.read_csv

    def _eio_base_read(path, *args, **kwargs):
        if str(path) == str(empty_base):
            raise OSError(errno.EIO, "simulated base CSV EIO")
        return real_read_csv(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(build_portfolio.pd, "read_csv", _eio_base_read)
        plan_eio = build_portfolio.generate_portfolio_plan(
            capital=100_000,
            config_path=str(cfg_path),
            user_db_path=str(udb),
            market_db_path=str(mdb),
            base_path=str(empty_base),
            expected_trade_date="2026-11-25",
            account_id="acc_r8_01",
        )
    assert plan_eio["status"] == "success"
    assert [r["ts_code"] for r in plan_eio["data"]] == ["600036.SH"]
    assert plan_eio["summary"]["filtered_stats"]["missing_industry"] == 1
    assert "industry_base_warning" in plan_eio["summary"]
    assert "旧化工" not in {e["industry"] for e in plan_eio["summary"]["account_comparison"]["extra_held_industries"]}


def test_r8_p1_13_sql_null_tdx_l1_and_anchor_collision_never_leak_none_or_l1(tmp_path, monkeypatch):
    """P1-13: SQL NULL tdx_l1 NEVER becomes string 'None' in auth_l2_to_l1, anchor_industry NEVER resolves tdx_l1, and sqlite3.Row loads DB stock_industry cleanly."""
    from web.backend.api import analysis as analysis_api
    from web.backend.api import stock_pool as stock_pool_api
    from web.backend.services import dashu_inspector, production_market

    cfg = _minimal_scoring_cfg(min_total_score=80.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"白酒": 0.5, "建筑": 0.5, "全国性银行": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"白酒": 4.0, "建筑": 4.0, "全国性银行": 4.0}

    udb = tmp_path / "u_r8_p13.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r8_13', 'R813', 200000, 0)")
    # Row 1: SQL NULL tdx_l1 (triggers operator-precedence bug before fix -> 'None')
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600036.SH', '招行', NULL, '股份制银行', '银行')"
    )
    # Row 2: authoritative mapping for tdx_l2='白酒' -> tdx_l1='食品饮料'
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600519.SH', '茅台', '食品饮料', '白酒', '白酒')"
    )
    # Row 3: SQL NULL tdx_l1, unknown tdx_l2, BUT anchor_industry='白酒' (collides with Row 2 L2!) and stale pool industry='建筑'
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600999.SH', '招商证券', NULL, '未知二级', '白酒')"
    )
    for code, name in (("600036.SH", "招行"), ("600999.SH", "招商证券")):
        uc.execute(
            "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date) "
            "VALUES (?, ?, '建筑', 0.5, 4.0, 0.5, 4.0, 100.0, '2026-11-25')",
            (code, name),
        )
    uc.commit()
    uc.close()

    monkeypatch.setattr(stock_pool_api, "_DEFAULT_GET_DB", stock_pool_api.get_db)
    monkeypatch.setattr(stock_pool_api, "get_db", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(stock_pool_api, "_get_industry_map", lambda: {})
    monkeypatch.setattr(production_market, "enabled", lambda: True)
    monkeypatch.setattr(
        production_market,
        "reference_prices",
        lambda codes, **kw: {
            c: {
                "latest": 30.0, "trade_date": "2026-11-25", "pct_chg": 0.0,
                "low_252d": 30.0, "low_756d": 25.0, "low_all": 20.0,
                "rise_from_1y_low_pct": 0.0, "rise_from_1y_low_pct_exact": 0.0,
                "rise_from_3y_low_pct": 20.0, "rise_from_all_low_pct": 50.0,
                "price_source": "canonical",
            }
            for c in codes
        },
    )

    pool_out = stock_pool_api.load_stock_pool(read_only=True)
    by_code = {r["ts_code"]: r for r in pool_out["data"]}
    # Both NULL tdx_l1 rows must stay '' (NEVER 'None' and NEVER '食品饮料' via anchor_industry='白酒')
    assert by_code["600036.SH"]["tdx_l1"] == ""
    assert by_code["600999.SH"]["tdx_l1"] == ""

    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 80.0, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: cfg)
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))

    rep = dashu_inspector.inspect_account("acc_r8_13")
    assert rep["new_buy_candidates"] == []
    pending_codes = {
        p["ts_code"]: p for p in rep["pending_verification"] if p.get("stage") == "new_buy_industry_missing"
    }
    assert {"600036.SH", "600999.SH"}.issubset(pending_codes.keys())
    assert all(p.get("industry_l1") == "" for p in pending_codes.values())


def test_r8_p1_11_mismatched_conn_or_swapped_db_never_poisons_cache_and_records_plan_has_no_temp_btree(tmp_path):
    """P1-11: open-time fd binding prevents conn_A+db_path=B or swapped MARKET_DB_PATH from poisoning B's cache, and PK records queries execute with zero TEMP B-TREE."""
    from web.backend.services import production_market

    def _make_pk_mdb(path: Path, *, close_px: float, pb_val: float, fin_bvps: float):
        _create_canonical_market_db(
            path,
            day="2026-11-25",
            stocks=[{"ts_code": "600036.SH", "close": close_px, "pb": pb_val, "pe_ttm": 5.8}],
        )
        mc = sqlite3.connect(str(path))
        mc.executescript(
            """
            DROP TABLE records;
            CREATE TABLE records (
                source TEXT, source_key TEXT, record_key TEXT,
                ts_code TEXT, effective_date TEXT, payload TEXT NOT NULL,
                PRIMARY KEY (source, source_key, record_key)
            );
            """
        )
        mc.execute(
            "INSERT INTO records VALUES ('financial', '20260930', '600036.SH', '600036.SH', '2026-10-30', ?)",
            (json.dumps({"bvps": fin_bvps}),),
        )
        mc.execute(
            "INSERT INTO records VALUES ('gbbq', 'current', '600036.SH', '600036.SH', '2026-11-20', '{\"bonus\":0}')"
        )
        mc.execute(
            "INSERT INTO records VALUES ('daily', '20261125', '600036.SH', '600036.SH', '2026-11-25', '{\"close\":35}')"
        )
        mc.commit()
        mc.close()

    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    db_b_copy = tmp_path / "b_copy.db"
    _make_pk_mdb(db_a, close_px=35.0, pb_val=0.85, fin_bvps=10.0)
    _make_pk_mdb(db_b, close_px=99.0, pb_val=2.50, fin_bvps=20.0)
    shutil.copyfile(db_b, db_b_copy)

    # 1. Passing conn_A with wrong db_path=db_b returns conn_A's true stamp without poisoning db_b's cache key!
    with production_market.connect_readonly(db_a) as ca:
        stamp_mismatch = iv_svc._compute_canonical_source_stamp(ca, "2026-11-25", db_path=str(db_b))
        assert iv_svc._market_db_version_token(ca, db_path=str(db_b)) is None
    with production_market.connect_readonly(db_b) as cb:
        stamp_b = iv_svc._compute_canonical_source_stamp(cb, "2026-11-25", db_path=str(db_b))
    with production_market.connect_readonly(db_a) as ca2:
        stamp_a = iv_svc._compute_canonical_source_stamp(ca2, "2026-11-25")
    assert stamp_mismatch == stamp_a
    assert stamp_a != stamp_b

    # 2. Unbound raw sqlite3.connect(db_a) with db_path=db_b refuses token binding and cannot poison cache
    raw_ca = sqlite3.connect(f"file:{db_a}?mode=ro", uri=True)
    assert iv_svc._market_db_version_token(raw_ca, db_path=str(db_b)) is None
    assert iv_svc._compute_canonical_source_stamp(raw_ca, "2026-11-25", db_path=str(db_b)) == stamp_a
    raw_ca.close()

    # 3. Atomic os.replace(db_b_copy, db_a) while ca is still open invalidates ca's token & new conn sees stamp_b
    with production_market.connect_readonly(db_a) as ca_open:
        os.replace(db_b_copy, db_a)
        assert iv_svc._market_db_version_token(ca_open) is None
        assert iv_svc._compute_canonical_source_stamp(ca_open, "2026-11-25") == stamp_a
    with production_market.connect_readonly(db_a) as ca_reopened:
        assert iv_svc._compute_canonical_source_stamp(ca_reopened, "2026-11-25") == stamp_b

    # 4. Records PK queries emitted inside _compute_canonical_source_stamp use index order with zero TEMP B-TREE
    iv_svc._CANONICAL_STAMP_CACHE.clear()
    executed_records_sql: list[str] = []
    with production_market.connect_readonly(db_b) as cb_plan:
        cb_plan.set_trace_callback(executed_records_sql.append)
        iv_svc._compute_canonical_source_stamp(cb_plan, "2026-11-25")
        cb_plan.set_trace_callback(None)
        rec_queries = [q for q in executed_records_sql if 'FROM "records"' in q]
        assert len(rec_queries) == 3
        for q in rec_queries:
            plan_rows = cb_plan.execute(f"EXPLAIN QUERY PLAN {q}").fetchall()
            plan_txt = " | ".join(str(r[-1]) for r in plan_rows)
            assert "TEMP B-TREE" not in plan_txt.upper(), plan_txt


def test_r8_p1_15_eio_on_stat_or_live_read_preserves_pending_journal_and_raises(tmp_path, monkeypatch):
    """P1-15: EIO on os.stat(.bak.pending) or reading live YAML preserves .bak.pending and propagates OSError instead of swallowing."""
    import builtins
    import errno
    from web.backend.api import settings as settings_api
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r8_p15"
    (s_root / "config" / "strategies").mkdir(parents=True)
    s_live = s_root / "config" / "scoring.yaml"
    st_live = s_root / "config" / "strategies" / "dashu_v1.yaml"

    udb = tmp_path / "u_r8_p15.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status) VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(s_root))

    for idx, (mod, live_path) in enumerate(((settings_api, s_live), (strategy_api, st_live))):
        bak_path = Path(str(live_path) + ".bak")
        pend_path = Path(str(live_path) + ".bak.pending")
        live_path.write_text("live: V2\n", encoding="utf-8")
        bak_path.write_text("live: V0\n", encoding="utf-8")
        pend_path.write_text(
            json.dumps({
                "prev_content": "live: V1\n",
                "expected_live_sha256": hashlib.sha256(b"live: V2\n").hexdigest(),
            }),
            encoding="utf-8",
        )

        # 1. os.stat(pend_path) raises EIO -> both _recover_pending_publish and GET /strategy/dashu_v1/config propagate OSError
        real_stat = os.stat

        def _stat_eio(p, *args, **kwargs):
            if str(p) == str(pend_path):
                raise OSError(errno.EIO, "simulated stat EIO")
            return real_stat(p, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(os, "stat", _stat_eio)
            with pytest.raises(OSError):
                mod._recover_pending_publish(str(live_path))
            if idx == 1:
                with pytest.raises(OSError):
                    strategy_api.get_strategy_config("dashu_v1")

        assert pend_path.exists()
        assert bak_path.read_text(encoding="utf-8") == "live: V0\n"

        # 2. Reading live YAML during recovery raises EIO -> raises and preserves .bak.pending (never marks live_sha='')
        real_open = builtins.open

        def _live_open_eio(file, *args, **kwargs):
            if str(file) == str(live_path):
                raise OSError(errno.EIO, "simulated live read EIO")
            return real_open(file, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(builtins, "open", _live_open_eio)
            with pytest.raises(OSError):
                mod._recover_pending_publish(str(live_path))

        assert pend_path.exists()
        assert bak_path.read_text(encoding="utf-8") == "live: V0\n"

        # 3. Once I/O recovers, pending recovery restores .bak='live: V1\n' cleanly
        assert mod._recover_pending_publish(str(live_path)) is True
        assert bak_path.read_text(encoding="utf-8") == "live: V1\n"
        assert not pend_path.exists()


# =====================================================================
# Round 9 Adversarial Regression Tests (All 4 R8 P1 Gaps)
# =====================================================================


def test_r9_p0_01_header_only_bad_cols_zero_valid_and_enoent_base_csv_block_stale_pool(tmp_path):
    """P0-01: header-only, wrong-column, zero-valid-row, or ENOENT base CSV degrades to DB stock_industry, blocks stale stock_pool.industry, marks holdings '未分类', and emits warning."""
    from scripts.scoring import scoring as sc_mod

    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "cfg_r9_p0_01.yaml"
    cfg_text = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg_hash = sc_mod.compute_yaml_hash(cfg_text)

    mdb = tmp_path / "m_r9_p0_01.db"
    _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 30.0, "pb": 0.5, "pe_ttm": 4.0},
            {"ts_code": "600000.SH", "close": 20.0, "pb": 0.6, "pe_ttm": 5.0},
        ],
    )

    udb = tmp_path / "u_r9_p0_01.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r9_01', 'R901', 100000, 0)")
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600036.SH', '招行', '银行', '全国性银行', '银行')"
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, low_252d, scoring_config_hash) "
        "VALUES ('600036.SH', '招行', '银行', 0.5, 4.0, 0.5, 4.0, 100.0, '2026-11-25', 30.0, ?)",
        (cfg_hash,),
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, low_252d, scoring_config_hash) "
        "VALUES ('600000.SH', '浦发', '旧化工', 0.6, 5.0, 1.0, 8.0, 95.0, '2026-11-25', 20.0, ?)",
        (cfg_hash,),
    )
    uc.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_r9_01', '600000.SH', '浦发', 100, 10.0, 1000.0)"
    )
    uc.commit()
    uc.close()

    header_only = tmp_path / "header_only.csv"
    header_only.write_text("ts_code,name,tdx_l1,tdx_l2,anchor_industry\n", encoding="utf-8")
    wrong_cols = tmp_path / "wrong_cols.csv"
    wrong_cols.write_text("ts_code,name\n600000.SH,浦发\n", encoding="utf-8")
    blank_rows = tmp_path / "blank_rows.csv"
    blank_rows.write_text("ts_code,name,tdx_l1,tdx_l2,anchor_industry\n600000.SH,浦发,,,\n", encoding="utf-8")
    missing_base = tmp_path / "configured_missing.csv"

    for bp in (header_only, wrong_cols, blank_rows, missing_base):
        for off in (False, True):
            plan = build_portfolio.generate_portfolio_plan(
                capital=100_000,
                config_path=str(cfg_path),
                user_db_path=str(udb),
                market_db_path=str(tmp_path / "no_mkt.db") if off else str(mdb),
                base_path=str(bp),
                expected_trade_date=None if off else "2026-11-25",
                account_id="acc_r9_01",
                official_mode=not off,
                allow_offline_fallback=off,
            )
            assert plan["status"] == "success"
            assert [r["ts_code"] for r in plan["data"]] == ["600036.SH"]
            assert plan["summary"]["filtered_stats"]["missing_industry"] == 1
            assert "industry_base_warning" in plan["summary"]
            extra_inds = {e["industry"] for e in plan["summary"]["account_comparison"]["extra_held_industries"]}
            assert "旧化工" not in extra_inds
            assert "未分类" in extra_inds

    # Corrupt existing base CSV also blocks stale industry in offline enriched CSV fallback
    enriched_csv = tmp_path / "en_r9.csv"
    enriched_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,latest,low_252d,rise_from_1y_low_pct\n"
        "600036.SH,招行,银行,银行,银行,0.5,4.0,30.0,30.0,0.0\n"
        "600000.SH,浦发,旧化工,旧化工,旧化工,0.6,5.0,20.0,20.0,0.0\n",
        encoding="utf-8",
    )
    plan_corrupt_en = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(tmp_path / "no_mkt.db"),
        enriched_path=str(enriched_csv),
        base_path=str(header_only),
        official_mode=False,
        allow_offline_fallback=True,
    )
    assert plan_corrupt_en["status"] == "success"
    assert [r["ts_code"] for r in plan_corrupt_en["data"]] == ["600036.SH"]


def test_r9_p1_13_inspector_and_stock_pool_share_per_code_db_over_csv_merge(tmp_path, monkeypatch):
    """P1-13: when DB stock_industry overrides the sole CSV stock providing L2->L1 ('白酒'->'食品饮料' reclassified to '综合/其他'), BOTH stock_pool and dashu_inspector reject the superseded CSV L2->L1 mapping."""
    from web.backend.api import analysis as analysis_api
    from web.backend.api import stock_pool as stock_pool_api
    from web.backend.services import dashu_inspector, production_market

    cfg = _minimal_scoring_cfg(min_total_score=80.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"白酒": 0.5, "食品饮料": 0.5, "综合": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"白酒": 4.0, "食品饮料": 4.0, "综合": 4.0}

    udb = tmp_path / "u_r9_p13.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r9_13', 'R913', 200000, 0)")
    # DB reclassifies 600519.SH away from CSV ('食品饮料', '白酒') to ('综合', '其他')
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600519.SH', '茅台', '综合', '其他', '其他')"
    )
    # Candidate 600999.SH has NULL tdx_l1 and tdx_l2='白酒' with stale pool.industry='食品饮料'
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600999.SH', '候补股', NULL, '白酒', '白酒')"
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date) "
        "VALUES ('600999.SH', '候补股', '食品饮料', 0.5, 4.0, 0.5, 4.0, 100.0, '2026-11-25')"
    )
    uc.commit()
    uc.close()

    # CSV still claims 600519.SH -> ('食品饮料', '白酒', '白酒')
    monkeypatch.setattr(stock_pool_api, "_DEFAULT_GET_DB", stock_pool_api.get_db)
    monkeypatch.setattr(stock_pool_api, "get_db", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(
        stock_pool_api,
        "_get_industry_map",
        lambda: {"600519.SH": {"tdx_l1": "食品饮料", "tdx_l2": "白酒", "anchor_industry": "白酒"}},
    )
    monkeypatch.setattr(production_market, "enabled", lambda: True)
    monkeypatch.setattr(
        production_market,
        "reference_prices",
        lambda codes, **kw: {
            c: {
                "latest": 30.0, "trade_date": "2026-11-25", "pct_chg": 0.0,
                "low_252d": 30.0, "low_756d": 25.0, "low_all": 20.0,
                "rise_from_1y_low_pct": 0.0, "rise_from_1y_low_pct_exact": 0.0,
                "rise_from_3y_low_pct": 20.0, "rise_from_all_low_pct": 50.0,
                "price_source": "canonical",
            }
            for c in codes
        },
    )

    pool_out = stock_pool_api.load_stock_pool(read_only=True)
    assert pool_out["data"][0]["tdx_l1"] == ""

    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(dashu_inspector, "_open_user_db_ro", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(dashu_inspector, "_load_dashu_strategy_config", lambda: {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "min_score": 80.0, "market_pb_halt": 3.0},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 95.0, "min_portfolio_count": 30},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100.0, "sell_ratio": 0.5}]}},
        "other_rules": {"no_stop_loss": True, "no_chase_rise": False},
    })
    monkeypatch.setattr(dashu_inspector, "_get_latest_market_pb", lambda: {
        "market_pb": 1.2, "trade_date": "2026-11-25", "expected_trade_date": "2026-11-25", "stale": False, "warnings": [],
    })
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda _acc: {
        "status": "success", "total_assets": 200000.0, "cash_balance": 200000.0, "reserve_cash": 0.0, "holdings": [],
    })
    monkeypatch.setattr(analysis_api, "_get_scoring_config", lambda: cfg)
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda rows, day: (False, {}, set()))

    rep = dashu_inspector.inspect_account("acc_r9_13")
    assert rep["new_buy_candidates"] == []
    assert any(
        p["ts_code"] == "600999.SH" and p["stage"] == "new_buy_industry_missing" and p.get("industry_l1") == ""
        for p in rep["pending_verification"]
    )


def test_r9_p1_11_aba_swap_and_memory_connect_never_poison_cache_and_get_freshness_zero_sql(tmp_path, monkeypatch):
    """P1-11: ABA A->B->A swap during connect() never binds B's fd under A's token or poisons cache, and GET freshness hot path hits with 0 sqlite3.connect and 0 SQL."""
    from web.backend.services import production_market

    def _make_mdb(path: Path, *, close_px: float, pb_val: float, fin_bvps: float):
        _create_canonical_market_db(
            path,
            day="2026-11-25",
            stocks=[{"ts_code": "600036.SH", "close": close_px, "pb": pb_val, "pe_ttm": 5.8}],
        )
        mc = sqlite3.connect(str(path))
        mc.executescript(
            """
            DROP TABLE records;
            CREATE TABLE records (
                source TEXT, source_key TEXT, record_key TEXT,
                ts_code TEXT, effective_date TEXT, payload TEXT NOT NULL,
                PRIMARY KEY (source, source_key, record_key)
            );
            """
        )
        mc.execute(
            "INSERT INTO records VALUES ('financial', '20260930', '600036.SH', '600036.SH', '2026-10-30', ?)",
            (json.dumps({"bvps": fin_bvps}),),
        )
        mc.commit()
        mc.close()

    db_a = tmp_path / "aba_a.db"
    db_b = tmp_path / "aba_b.db"
    db_a_bak = tmp_path / "aba_a.db.bak"
    _make_mdb(db_a, close_px=35.0, pb_val=0.85, fin_bvps=10.0)
    _make_mdb(db_b, close_px=99.0, pb_val=2.50, fin_bvps=20.0)
    shutil.copyfile(db_a, db_a_bak)

    with production_market.connect_readonly(db_a) as ca0:
        stamp_a = iv_svc._compute_canonical_source_stamp(ca0, "2026-11-25")
    with production_market.connect_readonly(db_b) as cb0:
        stamp_b = iv_svc._compute_canonical_source_stamp(cb0, "2026-11-25")
    assert stamp_a != stamp_b
    iv_svc._CANONICAL_STAMP_CACHE.clear()
    iv_svc._CANONICAL_FRESHNESS_CACHE.clear()

    # 1. Simulate real ABA (A -> B -> A) file swap inside sqlite3.connect() window for BOTH openers
    real_sqlite_connect = sqlite3.connect
    monkeypatch.setattr(db_mod, "MARKET_DB_PATH", str(db_a))

    def _aba_swap_connect(*args, **kwargs):
        a_hold = tmp_path / "a_hold_tmp.db"
        b_copy = tmp_path / "b_swap_tmp.db"
        shutil.copyfile(db_b, b_copy)
        os.replace(db_a, a_hold)
        os.replace(b_copy, db_a)
        conn = real_sqlite_connect(*args, **kwargs)
        os.replace(a_hold, db_a)
        return conn

    for ctx_factory in (db_mod.get_market_db, lambda: production_market.connect_readonly(db_a)):
        with monkeypatch.context() as mp:
            mp.setattr(db_mod.sqlite3, "connect", _aba_swap_connect)
            mp.setattr(production_market.sqlite3, "connect", _aba_swap_connect)
            with ctx_factory() as aba_conn:
                assert db_mod.get_bound_market_db_entry(aba_conn) is None
                # Must read B's true stamp without caching B under A's path token!
                got = iv_svc._compute_canonical_source_stamp(aba_conn, "2026-11-25", db_path=str(db_a))
                assert got == stamp_b

        # Next clean A connection MUST compute A's true stamp (not poisoned by B)
        iv_svc._CANONICAL_STAMP_CACHE.clear()
        with db_mod.get_market_db() as real_a:
            if db_mod._get_libsqlite3() is not None:
                assert db_mod.get_bound_market_db_entry(real_a) is not None
            else:
                assert db_mod.get_bound_market_db_entry(real_a) is None
            assert iv_svc._compute_canonical_source_stamp(real_a, "2026-11-25") == stamp_a

    # 2. Simulate connect() returning an independent :memory: DB (Codex R8 probe) -> unbound & uncached
    def _mem_connect(*args, **kwargs):
        mem = real_sqlite_connect(":memory:")
        mc_src = real_sqlite_connect(str(db_b))
        mc_src.backup(mem)
        mc_src.close()
        return mem

    iv_svc._CANONICAL_STAMP_CACHE.clear()
    with monkeypatch.context() as mp:
        mp.setattr(db_mod.sqlite3, "connect", _mem_connect)
        with db_mod.get_market_db() as mem_conn:
            assert db_mod.get_bound_market_db_entry(mem_conn) is None
            assert iv_svc._compute_canonical_source_stamp(mem_conn, "2026-11-25") == stamp_b
    with db_mod.get_market_db() as real_a2:
        assert iv_svc._compute_canonical_source_stamp(real_a2, "2026-11-25") == stamp_a

    # 3. GET freshness hot path executes literal 0 sqlite3.connect calls and 0 SQL after cold warmup
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda _p=None: "2026-11-25")
    iv_svc._CANONICAL_FRESHNESS_CACHE.clear()
    iv_svc._CANONICAL_STAMP_CACHE.clear()

    cold_fresh = iv_svc._check_canonical_cache_freshness("2026-11-25", stamp_a)
    assert cold_fresh["asof_stale"] is False
    assert cold_fresh["live_source_stamp"] == stamp_a

    connect_calls = 0

    def _spy_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return real_sqlite_connect(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(db_mod.sqlite3, "connect", _spy_connect)
        hot_ok = iv_svc._check_canonical_cache_freshness("2026-11-25", stamp_a)
        hot_stale = iv_svc._check_canonical_cache_freshness("2026-11-25", "stale_sig")
        if db_mod._get_libsqlite3() is not None:
            assert connect_calls == 0
        assert hot_ok["asof_stale"] is False and hot_ok["live_source_stamp"] == stamp_a
        assert hot_stale["asof_stale"] is True and hot_stale["stale_reason"] == "source_signature_changed"

    # Mutating db_a immediately invalidates freshness cache without false hot hit
    mc_mut = sqlite3.connect(str(db_a))
    mc_mut.execute("UPDATE records SET payload='{\"bvps\": 99.0}' WHERE source='financial'")
    mc_mut.commit()
    mc_mut.close()
    mutated_fresh = iv_svc._check_canonical_cache_freshness("2026-11-25", stamp_a)
    assert mutated_fresh["asof_stale"] is True
    assert mutated_fresh["live_source_stamp"] != stamp_a


# =====================================================================
# Round 10 Adversarial Regression Tests (All 8 R9 P1 Findings)
# =====================================================================


def test_r10_p0_01_enoent_base_blocks_enriched_and_empty_candidates_keeps_warning_and_holdings(tmp_path):
    """P0-01: configured missing base_path (ENOENT) blocks stale enriched CSV industry, and empty-candidate warning still returns full summary with industry_base_warning and unclassified holdings."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg_path = tmp_path / "cfg_r10_p0_01.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    udb = tmp_path / "u_r10_p0_01.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r10_01', 'R1001', 100000, 0)")
    # Only 600000.SH is held and in enriched CSV, with NO row in DB stock_industry and ENOENT base_path
    uc.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_r10_01', '600000.SH', '浦发', 100, 10.0, 1000.0)"
    )
    uc.execute(
        "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date) "
        "VALUES ('600000.SH', '浦发', '旧化工', 0.6, 5.0, 1.0, 8.0, 95.0, '2026-11-25')"
    )
    uc.commit()
    uc.close()

    enriched_csv = tmp_path / "en_r10.csv"
    enriched_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,latest,low_252d,rise_from_1y_low_pct\n"
        "600000.SH,浦发,旧化工,旧化工,旧化工,0.6,5.0,20.0,20.0,0.0\n",
        encoding="utf-8",
    )
    missing_base = tmp_path / "missing_base_r10.csv"

    plan = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(tmp_path / "missing_mkt.db"),
        enriched_path=str(enriched_csv),
        base_path=str(missing_base),
        account_id="acc_r10_01",
        official_mode=False,
        allow_offline_fallback=True,
    )
    assert plan["status"] == "warning"
    assert plan["data"] == []
    assert plan["summary"] is not None
    assert "industry_base_warning" in plan["summary"]
    assert plan["summary"]["filtered_stats"]["missing_industry"] == 1
    extra_inds = {e["industry"] for e in plan["summary"]["account_comparison"]["extra_held_industries"]}
    assert "旧化工" not in extra_inds
    assert "未分类" in extra_inds


def test_r10_p1_11_unrelated_open_fd_during_connect_cannot_poison_cache(tmp_path, monkeypatch):
    """P1-11: an unrelated real FD opened for db_a inside connect() window while returning :memory: or db_b NEVER binds or poisons db_a's cache."""
    from web.backend.services import production_market

    def _make_mdb(path: Path, *, close_px: float, pb_val: float):
        _create_canonical_market_db(
            path,
            day="2026-11-25",
            stocks=[{"ts_code": "600036.SH", "close": close_px, "pb": pb_val, "pe_ttm": 5.8}],
        )

    db_a = tmp_path / "fd_a.db"
    db_b = tmp_path / "fd_b.db"
    _make_mdb(db_a, close_px=35.0, pb_val=0.85)
    _make_mdb(db_b, close_px=99.0, pb_val=2.50)

    with production_market.connect_readonly(db_a) as ca:
        stamp_a = iv_svc._compute_canonical_source_stamp(ca, "2026-11-25")
    with production_market.connect_readonly(db_b) as cb:
        stamp_b = iv_svc._compute_canonical_source_stamp(cb, "2026-11-25")
    assert stamp_a != stamp_b
    iv_svc._CANONICAL_STAMP_CACHE.clear()
    iv_svc._CANONICAL_FRESHNESS_CACHE.clear()

    real_sqlite_connect = sqlite3.connect
    monkeypatch.setattr(db_mod, "MARKET_DB_PATH", str(db_a))
    monkeypatch.setattr(production_market, "policy", lambda: {"enabled": True, "canonical_valuation": True})
    monkeypatch.setattr(production_market, "as_of_day", lambda _p=None: "2026-11-25")

    opened_unrelated_fds: list[int] = []

    def _unrelated_fd_plus_mem_connect(*args, **kwargs):
        # Distractor: genuine kernel FD pointing to db_a opened inside connect() window!
        extra_fd = os.open(str(db_a), os.O_RDONLY)
        opened_unrelated_fds.append(extra_fd)
        mem = real_sqlite_connect(":memory:")
        src = real_sqlite_connect(str(db_b))
        src.backup(mem)
        src.close()
        return mem

    def _unrelated_fd_plus_db_b_connect(*args, **kwargs):
        extra_fd = os.open(str(db_a), os.O_RDONLY)
        opened_unrelated_fds.append(extra_fd)
        return real_sqlite_connect(Path(db_b).resolve().as_uri() + "?mode=ro", uri=True, timeout=10)

    try:
        for evil_fn in (_unrelated_fd_plus_mem_connect, _unrelated_fd_plus_db_b_connect):
            for ctx_factory in (db_mod.get_market_db, lambda: production_market.connect_readonly(db_a)):
                with monkeypatch.context() as mp:
                    mp.setattr(db_mod.sqlite3, "connect", evil_fn)
                    with ctx_factory() as conn:
                        assert db_mod.get_bound_market_db_entry(conn) is None
                        got = iv_svc._compute_canonical_source_stamp(conn, "2026-11-25", db_path=str(db_a))
                        assert got == stamp_b
                    with ctx_factory() as _:
                        pass

            # Subsequent real db_a freshness check MUST NOT see cached stamp_b as stale!
            iv_svc._CANONICAL_STAMP_CACHE.clear()
            iv_svc._CANONICAL_FRESHNESS_CACHE.clear()
            fresh = iv_svc._check_canonical_cache_freshness("2026-11-25", stamp_a)
            assert fresh["asof_stale"] is False
            assert fresh["live_source_stamp"] == stamp_a
    finally:
        for fd in opened_unrelated_fds:
            try:
                os.close(fd)
            except OSError:
                pass


def test_r10_p1_08_addon_date_edit_preserves_opening_pb_and_deleting_opening_buy_clears_inherited_pb(tmp_path, monkeypatch):
    """P1-08: date-only edit on add-on buy preserves holding's 1.25 buy_pb when opening buy has buy_pb=NULL; deleting opening buy (1.25) clears inherited PB on remaining NULL buy."""
    user_db = tmp_path / "u_r10_p08.db"
    conn = sqlite3.connect(str(user_db))
    db_mod._create_tables(conn)
    conn.execute("INSERT INTO brokers (id, name, commission_rate, min_commission, stamp_tax_rate, transfer_fee_rate) VALUES (1, 'B1', 0.0003, 5.0, 0.001, 0.00002)")
    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash) VALUES ('acc_edit', '编辑', 1, 100000.0, 0.0)")
    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash) VALUES ('acc_del', '删除', 1, 100000.0, 0.0)")
    # Case 1 seed: opening buy has buy_pb=NULL, holding has opening buy_pb=1.25
    conn.execute(
        "INSERT INTO transactions (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, buy_pb) "
        "VALUES ('acc_edit', '600036.SH', '招行', 'BUY', 10.0, 100, 1000.0, 5.0, 0.0, '2026-01-02', NULL)"
    )
    conn.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb) "
        "VALUES ('acc_edit', '600036.SH', '招行', 100, 10.05, 1005.0, 1.25)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(db_mod, "DB_PATH", str(user_db))

    # Case 1: add-on BUY with buy_pb=0.95 -> date-only PUT (omitting buy_pb) MUST preserve holdings.buy_pb=1.25 while clearing add-on tx buy_pb=NULL
    add_res = tx_api.create_transaction("acc_edit", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=9.0, amount=100, date="2026-01-05", buy_pb=0.95,
    ))
    tx2_id = add_res["id"]
    tx_api.update_transaction(tx2_id, tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=9.0, amount=100, date="2026-01-06",
    ))
    c1 = sqlite3.connect(str(user_db))
    h1 = c1.execute("SELECT quantity, buy_pb FROM holdings WHERE account_id='acc_edit' AND ts_code='600036.SH'").fetchone()
    tx2_pb = c1.execute("SELECT buy_pb FROM transactions WHERE id=?", (tx2_id,)).fetchone()[0]
    c1.close()
    assert h1[0] == 200 and h1[1] == pytest.approx(1.25)
    assert tx2_pb is None

    # Case 2: opening buy (1.25) + add-on buy (NULL) -> deleting opening buy resets holdings.buy_pb=0.0
    b1 = tx_api.create_transaction("acc_del", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=10.0, amount=100, date="2026-01-02", buy_pb=1.25,
    ))
    tx_api.create_transaction("acc_del", tx_api.TransactionCreate(
        ts_code="600036.SH", name="招行", trans_type="BUY", price=9.0, amount=100, date="2026-01-05",
    ))
    tx_api.delete_transaction(b1["id"])
    c2 = sqlite3.connect(str(user_db))
    h2 = c2.execute("SELECT quantity, buy_pb FROM holdings WHERE account_id='acc_del' AND ts_code='600036.SH'").fetchone()
    c2.close()
    assert h2[0] == 100 and h2[1] == 0.0


def test_r10_p1_04_yaml_null_numeric_fields_rejected_and_p1_15_save_stat_eio_preserves_live_and_bak(tmp_path, monkeypatch):
    """P1-04 & P1-15: explicit YAML null on numeric rules (e.g. max_pct: null) rejected with 400; stat/open EIO during save endpoints never bypasses expected_hash or skips .bak."""
    import builtins
    import errno
    from fastapi import HTTPException
    from web.backend.api import settings as settings_api
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r10_s"
    (s_root / "config" / "strategies").mkdir(parents=True)
    s_live = s_root / "config" / "scoring.yaml"
    st_live = s_root / "config" / "strategies" / "dashu_v1.yaml"

    udb = tmp_path / "u_r10_s.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status) VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    base_cfg = _minimal_scoring_cfg(min_total_score=70.0)
    base_cfg["negatives"] = {
        "treat_missing_as_pass": True,
        "goodwill_intangibles": {"field_pct": "goodwill_intangibles_pct", "max_pct": 30.0},
        "controller_pledge": {"field_pct": "controller_pledge_pct", "max_pct": 30.0},
    }
    base_cfg["exclusions"] = {"exclude_if_st_in_name": True, "min_price": 0.0}
    orig_scoring_yaml = yaml.safe_dump(base_cfg, allow_unicode=True)
    s_live.write_text(orig_scoring_yaml, encoding="utf-8")
    Path(str(s_live) + ".bak").write_text("backup: V0\n", encoding="utf-8")

    # 1. P1-04: explicit null on required numeric/enum fields MUST be rejected with 400
    bad_mutations = [
        lambda d: d["negatives"]["goodwill_intangibles"].__setitem__("max_pct", None),
        lambda d: d["negatives"]["controller_pledge"].__setitem__("max_pct", None),
        lambda d: d["outputs"].__setitem__("min_total_score", None),
        lambda d: d["exclusions"].__setitem__("min_price", None),
        lambda d: d["positives"]["pb"].__setitem__("direction", None),
        lambda d: d["positives"]["pb"].__setitem__("anchor_default", None),
    ]
    good_hash = settings_api._scoring_yaml_hash(orig_scoring_yaml)
    for mut in bad_mutations:
        d = copy.deepcopy(base_cfg)
        mut(d)
        with pytest.raises(HTTPException) as exc_info:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(content=yaml.safe_dump(d, allow_unicode=True), expected_hash=good_hash)
            )
        assert exc_info.value.status_code == 400

    # 2. P1-15: open/stat EIO on live scoring.yaml or dashu_v1.yaml during save with stale hash raises & never overwrites live or skips .bak
    st_text = yaml.safe_dump(copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE), allow_unicode=True)
    st_live.write_text(st_text, encoding="utf-8")
    Path(str(st_live) + ".bak").write_text("strategy_bak: V0\n", encoding="utf-8")

    real_open = builtins.open
    real_stat = os.stat
    for live_path, save_fn in (
        (
            s_live,
            lambda: settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(content=orig_scoring_yaml, expected_hash="stale-hash")
            ),
        ),
        (
            st_live,
            lambda: strategy_api.update_strategy_config(
                "dashu_v1", strategy_api.StrategyConfigUpdate(config_yaml=st_text, expected_hash="stale-hash")
            ),
        ),
    ):
        def _eio_open(file, *args, **kwargs):
            if str(file) == str(live_path):
                raise OSError(errno.EIO, "simulated live open EIO")
            return real_open(file, *args, **kwargs)

        def _eio_stat(p, *args, **kwargs):
            if str(p) == str(live_path):
                raise OSError(errno.EIO, "simulated live stat EIO")
            return real_stat(p, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(builtins, "open", _eio_open)
            mp.setattr(os, "stat", _eio_stat)
            with pytest.raises(OSError):
                save_fn()

        assert live_path.exists()
        assert Path(str(live_path) + ".bak").exists()


# =====================================================================
# Round 11 Adversarial Regression Tests (All 5 Remaining R10 P1 Probes)
# =====================================================================


def test_r11_p1_11_sqlite_instance_proof_and_static_fallback(tmp_path, monkeypatch):
    """P1-11: _get_libsqlite3() proves same live SQLite instance + unix VFS layout; static/mismatched SQLite safely degrades to None without crashing."""
    import _sqlite3
    from types import SimpleNamespace
    from web.backend.services import production_market

    mdb = tmp_path / "r11_p11.db"
    _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[{"ts_code": "600036.SH", "close": 35.0, "pb": 0.85, "pe_ttm": 5.8}],
    )
    resolved = os.path.realpath(str(mdb))

    # 1. Mismatched C library mock (wrong version / zero allocator delta) fails _verify_sqlite_library cleanly
    bad_lib = SimpleNamespace(
        sqlite3_libversion=lambda: b"3.99.99",
        sqlite3_libversion_number=lambda: 3099099,
        sqlite3_sourceid=lambda: b"wrong",
        sqlite3_compileoption_get=lambda _i: None,
        sqlite3_memory_used=lambda: 0,
        sqlite3_vfs_find=lambda _n: 0,
        sqlite3_db_filename=lambda _db, _name: b"",
        sqlite3_file_control=lambda _db, _name, _op, _arg: 1,
        sqlite3_get_autocommit=lambda _db: 1,
    )
    assert db_mod._verify_sqlite_library(bad_lib) is False

    # 2. Static/builtin _sqlite3 (__file__ missing) cleanly falls back to None with zero SIGSEGV
    orig_loaded = db_mod._SQLITE_LIB_LOADED
    orig_handle = db_mod._SQLITE_LIB_HANDLE
    try:
        with monkeypatch.context() as mp:
            mp.setattr(db_mod, "_SQLITE_LIB_LOADED", False)
            mp.setattr(db_mod, "_SQLITE_LIB_HANDLE", None)
            mp.setattr(_sqlite3, "__file__", None, raising=False)
            assert db_mod._get_libsqlite3() is None
            conn = db_mod.open_and_bind_readonly_sqlite(resolved, timeout=10, connect_fn=sqlite3.connect)
            try:
                assert db_mod.get_bound_market_db_entry(conn) is None
                assert db_mod.verify_bound_market_db_connection(conn, db_path=resolved) is None
                assert conn.execute("SELECT COUNT(*) FROM market_raw_daily").fetchone()[0] == 2
            finally:
                db_mod.unbind_market_db_token(conn)
                conn.close()

        # Also test non-cpython / unsupported ABI guard cleanly disables native binding
        with monkeypatch.context() as mp:
            mp.setattr(db_mod, "_SQLITE_LIB_LOADED", False)
            mp.setattr(db_mod, "_SQLITE_LIB_HANDLE", None)
            mp.setattr(db_mod.sys, "platform", "darwin")
            assert db_mod._get_libsqlite3() is None

        # 3. Dynamic _sqlite3 in current runtime passes proof, binds real fd, and passes production_market verification
        if getattr(_sqlite3, "__file__", None):
            db_mod._SQLITE_LIB_LOADED = False
            db_mod._SQLITE_LIB_HANDLE = None
            lib = db_mod._get_libsqlite3()
            assert lib is not None
            with production_market.connect_readonly(mdb) as pconn:
                assert db_mod.get_bound_market_db_entry(pconn) is not None
                assert db_mod.verify_bound_market_db_connection(pconn, db_path=resolved) is not None
    finally:
        db_mod._SQLITE_LIB_LOADED = orig_loaded
        db_mod._SQLITE_LIB_HANDLE = orig_handle


def test_r11_p1_04_scoring_paths_null_rejected_and_e2e_score_universe(tmp_path, monkeypatch):
    """P1-04: explicit null on universe.db_path / outputs.file_* / major_events.text_fields rejected with 400; omitted passes save -> reload -> score_universe."""
    from fastapi import HTTPException
    from web.backend.api import settings as settings_api
    import score_universe

    s_root = tmp_path / "proj_r11_paths"
    (s_root / "config").mkdir(parents=True)
    s_live = s_root / "config" / "scoring.yaml"

    base_cfg = _minimal_scoring_cfg(min_total_score=50.0)
    base_cfg["universe"] = {
        "base_file": str(s_root / "base.csv"),
        "enriched_file": str(s_root / "enriched.csv"),
        "db_path": str(s_root / "market.db"),
    }
    base_cfg["outputs"] = {
        "min_total_score": 50.0,
        "file_scored": str(s_root / "scored.csv"),
        "file_three_pos": str(s_root / "three.csv"),
        "file_rejected": str(s_root / "rejected.csv"),
    }
    base_cfg["major_events"] = {
        "keywords": ["退市"],
        "text_fields": ["name", "risk_notes"],
    }
    orig_text = yaml.safe_dump(base_cfg, allow_unicode=True)
    s_live.write_text(orig_text, encoding="utf-8")
    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(s_root))

    h0 = settings_api._scoring_yaml_hash(orig_text)
    bad_nulls = [
        lambda d: d["universe"].__setitem__("db_path", None),
        lambda d: d["universe"].__setitem__("db_path", "   "),
        lambda d: d["outputs"].__setitem__("file_scored", None),
        lambda d: d["outputs"].__setitem__("file_three_pos", None),
        lambda d: d["outputs"].__setitem__("file_rejected", None),
        lambda d: d["major_events"].__setitem__("text_fields", None),
        lambda d: d["major_events"].__setitem__("text_fields", ["ok", None]),
    ]
    for mut in bad_nulls:
        d = copy.deepcopy(base_cfg)
        mut(d)
        with pytest.raises(HTTPException) as exc_info:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(content=yaml.safe_dump(d, allow_unicode=True), expected_hash=h0)
            )
        assert exc_info.value.status_code == 400

    # Omitted optional path keys pass save & run score_universe.py end-to-end without AttributeError
    omitted = copy.deepcopy(base_cfg)
    del omitted["universe"]["db_path"]
    del omitted["outputs"]["file_three_pos"]
    del omitted["outputs"]["file_rejected"]
    omitted_text = yaml.safe_dump(omitted, allow_unicode=True)
    save_res = settings_api.update_scoring_rules(
        settings_api.ScoringRulesUpdate(content=omitted_text, expected_hash=h0)
    )
    assert save_res["status"] == "success"

    (s_root / "base.csv").write_text("ts_code,name,tdx_l1,tdx_l2\n600036.SH,招商银行,银行,全国性银行\n", encoding="utf-8")
    (s_root / "enriched.csv").write_text("ts_code,latest,pb,pe_ttm,rise_from_1y_low_pct\n600036.SH,35.0,0.8,5.5,10.0\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["score_universe.py", "--config", str(s_live)])
    score_universe.main()
    assert (s_root / "scored.csv").exists()
    assert (s_root / "config" / "three_positives_table.csv").exists()
    assert (s_root / "config" / "rejected_with_reasons.csv").exists()


def test_r11_p1_15_clone_strategy_and_has_backup_eio_propagation(tmp_path, monkeypatch):
    """P1-15: clone_strategy target/src EIO and GET/PUT/rollback .bak stat EIO propagate without overwriting or masking has_backup=False."""
    import builtins
    import errno
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r11_st"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r11_st.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status) VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    src_yaml = s_dir / "dashu_v1.yaml"
    src_text = yaml.safe_dump(copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE), allow_unicode=True)
    src_yaml.write_text(src_text, encoding="utf-8")
    src_bak = Path(str(src_yaml) + ".bak")
    src_bak.write_text(src_text, encoding="utf-8")

    # 1. Existing target YAML + os.stat EIO -> clone aborts & NEVER calls publish or overwrites file
    existing_target = s_dir / "taken_eio.yaml"
    existing_target.write_text("precious: keep_me\n", encoding="utf-8")
    real_stat = os.stat
    real_open = builtins.open
    publish_calls: list[str] = []
    real_replace = strategy_api._atomic_replace_with_backup

    def _spy_replace(tpath, new_c, old_c):
        publish_calls.append(str(tpath))
        return real_replace(tpath, new_c, old_c)

    def _stat_eio_target(p, *args, **kwargs):
        if str(p) == str(existing_target):
            raise OSError(errno.EIO, "simulated target stat EIO")
        return real_stat(p, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(strategy_api, "_atomic_replace_with_backup", _spy_replace)
        mp.setattr(os, "stat", _stat_eio_target)
        with pytest.raises(OSError):
            strategy_api.clone_strategy(
                strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="taken_eio", name="Clone EIO")
            )
    assert publish_calls == []
    assert existing_target.read_text(encoding="utf-8") == "precious: keep_me\n"

    # 2. Source YAML open EIO -> clone raises OSError instead of falling back to DEFAULT_DASHU_TEMPLATE
    def _open_eio_src(file, *args, **kwargs):
        if str(file) == str(src_yaml):
            raise OSError(errno.EIO, "simulated source open EIO")
        return real_open(file, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(strategy_api, "_atomic_replace_with_backup", _spy_replace)
        mp.setattr(builtins, "open", _open_eio_src)
        with pytest.raises(OSError):
            strategy_api.clone_strategy(
                strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="fresh_eio", name="Fresh EIO")
            )
    assert publish_calls == []

    # 3. GET / PUT / rollback propagate .bak stat EIO BEFORE writing YAML or committing strategies DB
    def _stat_eio_bak(p, *args, **kwargs):
        if str(p) == str(src_bak):
            raise OSError(errno.EIO, "simulated .bak stat EIO")
        return real_stat(p, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", _stat_eio_bak)
        with pytest.raises(OSError):
            strategy_api.get_strategy_config("dashu_v1")

    cur_hash = strategy_api.get_strategy_config("dashu_v1")["data"]["config_hash"]
    before_yaml = src_yaml.read_text(encoding="utf-8")
    before_bak = src_bak.read_text(encoding="utf-8")
    c_chk = sqlite3.connect(str(udb))
    c_chk.execute("UPDATE strategies SET updated_at = '2026-01-01 00:00:00' WHERE id = 'dashu_v1'")
    c_chk.commit()
    before_updated_at = c_chk.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0]
    c_chk.close()

    upd_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    upd_cfg["other_rules"]["max_chase_rise_pct"] = 47
    upd_text = yaml.safe_dump(upd_cfg, allow_unicode=True)

    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", _stat_eio_bak)
        with pytest.raises(OSError):
            strategy_api.update_strategy_config(
                "dashu_v1", strategy_api.StrategyConfigUpdate(config_yaml=upd_text, expected_hash=cur_hash)
            )
    assert src_yaml.read_text(encoding="utf-8") == before_yaml
    assert src_bak.read_text(encoding="utf-8") == before_bak
    c_chk = sqlite3.connect(str(udb))
    assert c_chk.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0] == before_updated_at
    c_chk.close()

    # Rollback on .bak stat EIO ALSO aborts before mutating live YAML, .bak, or DB
    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", _stat_eio_bak)
        with pytest.raises(OSError):
            strategy_api.rollback_strategy_config(
                "dashu_v1", strategy_api.StrategyRollbackRequest(mode="backup", expected_hash=cur_hash)
            )
    assert src_yaml.read_text(encoding="utf-8") == before_yaml
    assert src_bak.read_text(encoding="utf-8") == before_bak
    c_chk = sqlite3.connect(str(udb))
    assert c_chk.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0] == before_updated_at
    c_chk.close()

    # Without EIO fault, both save and rollback succeed with accurate has_backup=True
    saved_ok = strategy_api.update_strategy_config(
        "dashu_v1", strategy_api.StrategyConfigUpdate(config_yaml=upd_text, expected_hash=cur_hash)
    )
    assert saved_ok["data"]["has_backup"] is True
    rb_ok = strategy_api.rollback_strategy_config(
        "dashu_v1", strategy_api.StrategyRollbackRequest(mode="backup", expected_hash=saved_ok["data"]["config_hash"])
    )
    assert rb_ok["data"]["has_backup"] is True
    assert yaml.safe_load(src_yaml.read_text(encoding="utf-8"))["other_rules"]["max_chase_rise_pct"] == 50


def test_r13_p1_15_pending_journal_preserved_when_bak_stat_eio(tmp_path, monkeypatch):
    """P1-15: when both .bak.pending AND .bak stat EIO exist, GET/PUT/rollback raise EIO BEFORE mutating .bak, .bak.pending, live YAML, or DB."""
    import errno
    import hashlib
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r13_pending"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r13_pending.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    src_yaml = s_dir / "dashu_v1.yaml"
    live_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    live_cfg["other_rules"]["max_chase_rise_pct"] = 50
    live_text = yaml.safe_dump(live_cfg, allow_unicode=True)
    src_yaml.write_text(live_text, encoding="utf-8")
    cur_hash = strategy_api._config_hash(live_text)

    prev_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    prev_cfg["other_rules"]["max_chase_rise_pct"] = 49
    prev_text = yaml.safe_dump(prev_cfg, allow_unicode=True)

    upd_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    upd_cfg["other_rules"]["max_chase_rise_pct"] = 47
    upd_text = yaml.safe_dump(upd_cfg, allow_unicode=True)

    src_bak = Path(str(src_yaml) + ".bak")
    src_bak.write_text(live_text, encoding="utf-8")

    pend_path = Path(str(src_yaml) + ".bak.pending")
    norm_live = strategy_api._normalize_yaml_newlines(live_text)
    pend_payload = json.dumps(
        {
            "prev_content": strategy_api._normalize_yaml_newlines(prev_text),
            "expected_live_sha256": hashlib.sha256(norm_live.encode("utf-8")).hexdigest(),
        },
        ensure_ascii=False,
    )
    pend_path.write_text(pend_payload, encoding="utf-8")

    real_stat = os.stat

    def _stat_eio_bak(p, *args, **kwargs):
        if str(p) == str(src_bak):
            raise OSError(errno.EIO, "simulated .bak stat EIO")
        return real_stat(p, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "stat", _stat_eio_bak)
        for op in (
            lambda: strategy_api.get_strategy_config("dashu_v1"),
            lambda: strategy_api.update_strategy_config(
                "dashu_v1", strategy_api.StrategyConfigUpdate(config=upd_cfg, expected_hash=cur_hash)
            ),
            lambda: strategy_api.update_strategy_config(
                "dashu_v1", strategy_api.StrategyConfigUpdate(config_yaml=upd_text, expected_hash=cur_hash)
            ),
            lambda: strategy_api.rollback_strategy_config(
                "dashu_v1", strategy_api.StrategyRollbackRequest(mode="backup", expected_hash=cur_hash)
            ),
            lambda: strategy_api.rollback_strategy_config(
                "dashu_v1", strategy_api.StrategyRollbackRequest(mode="default", expected_hash=cur_hash)
            ),
        ):
            with pytest.raises(OSError):
                op()
            assert src_yaml.read_text(encoding="utf-8") == live_text
            assert src_bak.read_text(encoding="utf-8") == live_text
            assert pend_path.exists() and pend_path.read_text(encoding="utf-8") == pend_payload
            c_chk = sqlite3.connect(str(udb))
            assert c_chk.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0] == "2026-01-01 00:00:00"
            c_chk.close()

    # Once .bak stat recovers, pending journal completes safely and reports has_backup=True
    got = strategy_api.get_strategy_config("dashu_v1")["data"]
    assert got["has_backup"] is True
    assert not pend_path.exists()
    assert yaml.safe_load(src_bak.read_text(encoding="utf-8"))["other_rules"]["max_chase_rise_pct"] == 49


def test_r14_p1_15_get_strategy_config_atomic_lock_bak_eio_and_concurrent_save(tmp_path, monkeypatch):
    """P1-15: GET /strategy/{id}/config checks .bak, recovers .bak.pending, and reads live YAML inside the SAME file lock."""
    import errno
    import fcntl
    import hashlib
    import threading
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r14_get"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r14_get.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    src_yaml = s_dir / "dashu_v1.yaml"
    src_bak = Path(str(src_yaml) + ".bak")
    pend_path = Path(str(src_yaml) + ".bak.pending")

    live_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    live_cfg["other_rules"]["max_chase_rise_pct"] = 50
    live_text = yaml.safe_dump(live_cfg, allow_unicode=True)

    bak_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    bak_cfg["other_rules"]["max_chase_rise_pct"] = 48
    bak_text = yaml.safe_dump(bak_cfg, allow_unicode=True)

    prev_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    prev_cfg["other_rules"]["max_chase_rise_pct"] = 49
    prev_text = yaml.safe_dump(prev_cfg, allow_unicode=True)

    src_yaml.write_text(live_text, encoding="utf-8")
    src_bak.write_text(bak_text, encoding="utf-8")
    pend_payload = json.dumps(
        {
            "prev_content": strategy_api._normalize_yaml_newlines(prev_text),
            "expected_live_sha256": hashlib.sha256(strategy_api._normalize_yaml_newlines(live_text).encode("utf-8")).hexdigest(),
        },
        ensure_ascii=False,
    )
    pend_path.write_text(pend_payload, encoding="utf-8")

    # 1. Inject .bak stat EIO ONLY once LOCK_EX is acquired (simulates transient/race fault at lock acquisition)
    real_flock = fcntl.flock
    real_stat = os.stat
    fault_active = {"arm": False}

    def _spy_flock(fd, op):
        res = real_flock(fd, op)
        if op == fcntl.LOCK_EX:
            fault_active["arm"] = True
        return res

    def _stat_eio_after_lock(p, *args, **kwargs):
        if fault_active["arm"] and str(p) == str(src_bak):
            raise OSError(errno.EIO, "simulated post-lock .bak stat EIO")
        return real_stat(p, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(fcntl, "flock", _spy_flock)
        mp.setattr(os, "stat", _stat_eio_after_lock)
        with pytest.raises(OSError):
            strategy_api.get_strategy_config("dashu_v1")

    assert src_bak.read_text(encoding="utf-8") == bak_text
    assert pend_path.exists() and pend_path.read_text(encoding="utf-8") == pend_payload
    assert src_yaml.read_text(encoding="utf-8") == live_text

    # Clean up pending and remove .bak to test concurrent first save vs GET consistency
    got_rec = strategy_api.get_strategy_config("dashu_v1")["data"]
    assert got_rec["has_backup"] is True
    assert not pend_path.exists()

    # 2. Concurrent first save while GET runs repeatedly -> GET NEVER observes new hash with has_backup=False
    src_bak.unlink()
    h0 = got_rec["config_hash"]
    new_cfg = copy.deepcopy(live_cfg)
    new_cfg["other_rules"]["max_chase_rise_pct"] = 33
    new_yaml = yaml.safe_dump(new_cfg, allow_unicode=True)
    h_new = strategy_api._config_hash(new_yaml)

    observed: list[tuple[str, bool]] = []
    stop_flag = threading.Event()
    errs: list[Exception] = []

    def _reader():
        try:
            while not stop_flag.is_set():
                d = strategy_api.get_strategy_config("dashu_v1")["data"]
                observed.append((d["config_hash"], d["has_backup"]))
        except Exception as exc:
            errs.append(exc)

    t = threading.Thread(target=_reader)
    t.start()
    try:
        strategy_api.update_strategy_config(
            "dashu_v1", strategy_api.StrategyConfigUpdate(config_yaml=new_yaml, expected_hash=h0)
        )
        for _ in range(10):
            d_after = strategy_api.get_strategy_config("dashu_v1")["data"]
            observed.append((d_after["config_hash"], d_after["has_backup"]))
    finally:
        stop_flag.set()
        t.join(timeout=10)

    assert errs == []
    assert any(h == h_new and hb is True for h, hb in observed)
    assert not any(h == h_new and hb is False for h, hb in observed)


def test_r15_p1_15_clone_source_bak_stat_eio_after_lock_preserves_source_and_aborts_clone(tmp_path, monkeypatch):
    """P1-15: clone_strategy uses single-lock _locked_strategy_yaml_read so post-lock source .bak stat EIO aborts BEFORE mutating source .bak/.bak.pending or creating target YAML/DB row."""
    import errno
    import fcntl
    import hashlib
    from web.backend.api import settings as settings_api
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r15_clone"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r15_clone.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))
    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(s_root))

    src_yaml = s_dir / "dashu_v1.yaml"
    src_bak = Path(str(src_yaml) + ".bak")
    src_pend = Path(str(src_yaml) + ".bak.pending")

    live_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    live_cfg["other_rules"]["max_chase_rise_pct"] = 50
    live_text = yaml.safe_dump(live_cfg, allow_unicode=True)

    bak_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    bak_cfg["other_rules"]["max_chase_rise_pct"] = 48
    bak_text = yaml.safe_dump(bak_cfg, allow_unicode=True)

    prev_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    prev_cfg["other_rules"]["max_chase_rise_pct"] = 49
    prev_text = yaml.safe_dump(prev_cfg, allow_unicode=True)

    src_yaml.write_text(live_text, encoding="utf-8")
    src_bak.write_text(bak_text, encoding="utf-8")
    pend_payload = json.dumps(
        {
            "prev_content": strategy_api._normalize_yaml_newlines(prev_text),
            "expected_live_sha256": hashlib.sha256(strategy_api._normalize_yaml_newlines(live_text).encode("utf-8")).hexdigest(),
        },
        ensure_ascii=False,
    )
    src_pend.write_text(pend_payload, encoding="utf-8")

    # Also seed scoring.yaml with valid .bak + .bak.pending to cover settings.py GET/PUT pre-recovery guard
    sc_yaml = s_root / "config" / "scoring.yaml"
    sc_bak = Path(str(sc_yaml) + ".bak")
    sc_pend = Path(str(sc_yaml) + ".bak.pending")
    sc_live = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=65.0), allow_unicode=True)
    sc_bak_txt = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=55.0), allow_unicode=True)
    sc_prev_txt = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=60.0), allow_unicode=True)
    sc_upd_txt = yaml.safe_dump(_minimal_scoring_cfg(min_total_score=70.0), allow_unicode=True)
    sc_yaml.write_text(sc_live, encoding="utf-8")
    sc_bak.write_text(sc_bak_txt, encoding="utf-8")
    sc_pend_payload = json.dumps(
        {
            "prev_content": settings_api._normalize_yaml_newlines(sc_prev_txt),
            "expected_live_sha256": hashlib.sha256(settings_api._normalize_yaml_newlines(sc_live).encode("utf-8")).hexdigest(),
        },
        ensure_ascii=False,
    )
    sc_pend.write_text(sc_pend_payload, encoding="utf-8")
    sc_hash = settings_api._scoring_yaml_hash(sc_live)

    real_flock = fcntl.flock
    real_stat = os.stat
    fault_active = {"arm": False}

    def _spy_flock(fd, op):
        res = real_flock(fd, op)
        if op == fcntl.LOCK_EX:
            fault_active["arm"] = True
        return res

    def _stat_eio_after_lock(p, *args, **kwargs):
        if fault_active["arm"] and str(p) in (str(src_bak), str(sc_bak)):
            raise OSError(errno.EIO, "simulated post-lock .bak stat EIO")
        return real_stat(p, *args, **kwargs)

    # 1. clone_strategy MUST abort before overwriting source .bak, deleting .bak.pending, writing target YAML, or inserting DB row
    with monkeypatch.context() as mp:
        mp.setattr(fcntl, "flock", _spy_flock)
        mp.setattr(os, "stat", _stat_eio_after_lock)
        with pytest.raises(OSError):
            strategy_api.clone_strategy(
                strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="cloned_eio", name="Cloned EIO")
            )

    assert src_yaml.read_text(encoding="utf-8") == live_text
    assert src_bak.read_text(encoding="utf-8") == bak_text
    assert src_pend.exists() and src_pend.read_text(encoding="utf-8") == pend_payload
    assert not (s_dir / "cloned_eio.yaml").exists()
    c_chk = sqlite3.connect(str(udb))
    assert c_chk.execute("SELECT 1 FROM strategies WHERE id = 'cloned_eio'").fetchone() is None
    c_chk.close()

    # 2. settings.py get_scoring_rules & update_scoring_rules preserve scoring.yaml.bak and .bak.pending on post-lock .bak stat EIO
    for sc_op in (
        settings_api.get_scoring_rules,
        lambda: settings_api.update_scoring_rules(
            settings_api.ScoringRulesUpdate(content=sc_upd_txt, expected_hash=sc_hash)
        ),
    ):
        fault_active["arm"] = False
        with monkeypatch.context() as mp:
            mp.setattr(fcntl, "flock", _spy_flock)
            mp.setattr(os, "stat", _stat_eio_after_lock)
            with pytest.raises(OSError):
                sc_op()
        assert sc_yaml.read_text(encoding="utf-8") == sc_live
        assert sc_bak.read_text(encoding="utf-8") == sc_bak_txt
        assert sc_pend.exists() and sc_pend.read_text(encoding="utf-8") == sc_pend_payload

    # 3. Removing the EIO fault allows clone_strategy to recover source .bak=49 cleanly and create target + DB row
    res = strategy_api.clone_strategy(
        strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="cloned_eio", name="Cloned EIO")
    )
    assert res["status"] == "success"
    assert not src_pend.exists()
    assert yaml.safe_load(src_bak.read_text(encoding="utf-8"))["other_rules"]["max_chase_rise_pct"] == 49
    assert (s_dir / "cloned_eio.yaml").exists()
    c_chk = sqlite3.connect(str(udb))
    assert c_chk.execute("SELECT 1 FROM strategies WHERE id = 'cloned_eio'").fetchone() is not None
    c_chk.close()


def test_r16_clone_rejects_falsy_non_mapping_yaml_and_falls_back_only_on_missing_or_empty(tmp_path, monkeypatch):
    """R16: clone_strategy rejects explicit falsy/non-mapping/corrupt YAML (HTTP 400, 0 writes) and falls back to DEFAULT_DASHU_TEMPLATE ONLY on missing/empty YAML streams."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s_root = tmp_path / "proj_r16_clone"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r16_clone.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    app = FastAPI()
    app.include_router(strategy_api.router, prefix="/api")
    client = TestClient(app)

    src_yaml = s_dir / "dashu_v1.yaml"
    src_bak = Path(str(src_yaml) + ".bak")

    def _db_strategy_ids() -> list[str]:
        with sqlite3.connect(str(udb)) as c:
            return [r[0] for r in c.execute("SELECT id FROM strategies ORDER BY id").fetchall()]

    # 1. Explicit falsy/non-mapping/empty-dict/corrupt/syntax-error/multi-doc YAML -> MUST return 400 with ZERO writes
    valid_minimal_body = {
        "buy_rules": copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE["buy_rules"]),
        "sell_rules": copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE["sell_rules"]),
    }
    bad_strategy_list_yaml = yaml.safe_dump({"strategy": [], **valid_minimal_body}, allow_unicode=True)
    bad_strategy_null_yaml = yaml.safe_dump({"strategy": None, **valid_minimal_body}, allow_unicode=True)
    nested_non_dict_yaml = "buy_rules:\n  entry: [1]\nsell_rules:\n  method: from_1y_low\n"

    invalid_cases = [
        ("empty_list", "[]\n"),
        ("false_bool", "false\n"),
        ("zero_int", "0\n"),
        ("empty_str", '""\n'),
        ("null_kw", "null\n"),
        ("tilde_null", "~\n"),
        ("explicit_empty_doc", "---\n"),
        ("truthy_list", "[1]\n"),
        ("truthy_int", "1\n"),
        ("truthy_str", '"str"\n'),
        ("explicit_empty_map", "{}\n"),
        ("bad_strategy_list", bad_strategy_list_yaml),
        ("bad_strategy_null", bad_strategy_null_yaml),
        ("nested_non_dict", nested_non_dict_yaml),
        ("syntax_error", "a: [1, 2\n"),
        ("multi_doc", "---\na: 1\n---\nb: 2\n"),
    ]
    for label, bad_text in invalid_cases:
        src_yaml.write_text(bad_text, encoding="utf-8")
        new_id = f"bad_{label}"
        resp = client.post(
            "/api/strategy/clone",
            json={"source_id": "dashu_v1", "new_id": new_id, "name": f"Bad {label}"},
        )
        assert resp.status_code == 400, f"{label} expected 400, got {resp.status_code}: {resp.text}"
        assert not (s_dir / f"{new_id}.yaml").exists(), f"{label} leaked target YAML"
        assert _db_strategy_ids() == ["dashu_v1"], f"{label} mutated strategies table"

    # 2. Missing source file, 0-byte, YAML whitespace-only, comment-only -> MUST return 200 with DEFAULT_DASHU_TEMPLATE
    fallback_cases = [
        ("missing_file", None),
        ("zero_bytes", ""),
        ("whitespace_only", "   \n  \n"),
        ("comment_only", "# comment only\n"),
    ]
    expected_ids = ["dashu_v1"]
    for label, content in fallback_cases:
        if content is None:
            if src_yaml.exists():
                src_yaml.unlink()
        else:
            src_yaml.write_text(content, encoding="utf-8")
        new_id = f"ok_{label}"
        resp = client.post(
            "/api/strategy/clone",
            json={"source_id": "dashu_v1", "new_id": new_id, "name": f"OK {label}"},
        )
        assert resp.status_code == 200, f"{label} expected 200, got {resp.status_code}: {resp.text}"
        target_yaml = s_dir / f"{new_id}.yaml"
        assert target_yaml.exists(), f"{label} missing target YAML"
        loaded = yaml.safe_load(target_yaml.read_text(encoding="utf-8"))
        assert loaded["strategy"]["id"] == new_id
        assert loaded["buy_rules"]["position_limits"]["max_industry_pct"] == (
            strategy_api.DEFAULT_DASHU_TEMPLATE["buy_rules"]["position_limits"]["max_industry_pct"]
        )
        expected_ids.append(new_id)
        assert _db_strategy_ids() == sorted(expected_ids)

    # 3. Valid mapping without optional strategy section clones cleanly preserving parameters
    custom_cfg = copy.deepcopy(valid_minimal_body)
    custom_cfg["buy_rules"]["entry"]["max_pb"] = 1.75
    src_yaml.write_text(yaml.safe_dump(custom_cfg, allow_unicode=True), encoding="utf-8")
    resp = client.post(
        "/api/strategy/clone",
        json={"source_id": "dashu_v1", "new_id": "ok_no_strategy_hdr", "name": "Custom Clone"},
    )
    assert resp.status_code == 200, resp.text
    cloned_custom = yaml.safe_load((s_dir / "ok_no_strategy_hdr.yaml").read_text(encoding="utf-8"))
    assert cloned_custom["strategy"]["id"] == "ok_no_strategy_hdr"
    assert cloned_custom["buy_rules"]["entry"]["max_pb"] == 1.75

    # 4. GET config remains resilient (200 with config={}, raw config_yaml & hash); rollback rejects non-mapping/empty .bak with 400
    for disk_text in ("[]\n", "a: [1, 2\n"):
        src_yaml.write_text(disk_text, encoding="utf-8")
        g_resp = client.get("/api/strategy/dashu_v1/config")
        assert g_resp.status_code == 200, g_resp.text
        g_data = g_resp.json()["data"]
        assert g_data["config"] == {}
        assert g_data["config_yaml"] == disk_text
        assert g_data["config_hash"] == strategy_api._config_hash(disk_text)

    valid_src_text = yaml.safe_dump(strategy_api.DEFAULT_DASHU_TEMPLATE, allow_unicode=True)
    src_yaml.write_text(valid_src_text, encoding="utf-8")
    cur_hash = strategy_api._config_hash(valid_src_text)
    for bad_bak in ("[]\n", ""):
        src_bak.write_text(bad_bak, encoding="utf-8")
        rb_resp = client.post(
            "/api/strategy/dashu_v1/rollback",
            json={"mode": "backup", "expected_hash": cur_hash},
        )
        assert rb_resp.status_code == 400, f"bad_bak={bad_bak!r} expected 400, got {rb_resp.status_code}: {rb_resp.text}"
        assert src_yaml.read_text(encoding="utf-8") == valid_src_text


def test_r17_strategy_null_consistency_and_corrupt_nan_utf8_resilience(tmp_path, monkeypatch):
    """R17: unify strategy:null rejection across PUT/rollback/clone/preview, keep GET 200 on .nan/inf/binary/cycles/invalid-UTF-8 (never 500), reject invalid-UTF-8 clone/rollback with 400, and preserve real OSError(EIO)."""
    import errno
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s_root = tmp_path / "proj_r17"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r17.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    app = FastAPI()
    app.include_router(strategy_api.router, prefix="/api")
    client = TestClient(app)

    live_yaml = s_dir / "dashu_v1.yaml"
    bak_yaml = Path(str(live_yaml) + ".bak")

    valid_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    valid_text = strategy_api._dump_strategy_yaml(valid_cfg)
    live_yaml.write_text(valid_text, encoding="utf-8")
    valid_hash = strategy_api._config_hash(valid_text)

    no_hdr_cfg = {
        "buy_rules": copy.deepcopy(valid_cfg["buy_rules"]),
        "sell_rules": copy.deepcopy(valid_cfg["sell_rules"]),
        "other_rules": copy.deepcopy(valid_cfg["other_rules"]),
    }
    no_hdr_cfg["buy_rules"]["entry"]["max_pb"] = 1.65
    no_hdr_text = yaml.safe_dump(no_hdr_cfg, allow_unicode=True)

    null_hdr_cfg = {"strategy": None, **copy.deepcopy(no_hdr_cfg)}
    null_hdr_text = yaml.safe_dump(null_hdr_cfg, allow_unicode=True)

    def _get_updated_at() -> str:
        with sqlite3.connect(str(udb)) as c:
            return c.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0]

    def _get_ids() -> list[str]:
        with sqlite3.connect(str(udb)) as c:
            return [r[0] for r in c.execute("SELECT id FROM strategies ORDER BY id").fetchall()]

    # 1. strategy: null rejected uniformly (400) on raw PUT, structured PUT, rollback, preview (keeping live YAML, .bak, updated_at)
    put_raw_resp = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config_yaml": null_hdr_text, "expected_hash": valid_hash},
    )
    assert put_raw_resp.status_code == 400, put_raw_resp.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert _get_updated_at() == "2026-01-01 00:00:00"

    put_struct_resp = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config": null_hdr_cfg, "expected_hash": valid_hash},
    )
    assert put_struct_resp.status_code == 400, put_struct_resp.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert _get_updated_at() == "2026-01-01 00:00:00"

    bak_yaml.write_text(null_hdr_text, encoding="utf-8")
    rb_null_resp = client.post(
        "/api/strategy/dashu_v1/rollback",
        json={"mode": "backup", "expected_hash": valid_hash},
    )
    assert rb_null_resp.status_code == 400, rb_null_resp.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert bak_yaml.read_text(encoding="utf-8") == null_hdr_text
    assert _get_updated_at() == "2026-01-01 00:00:00"

    prev_resp = client.post("/api/strategy/dashu_v1/preview", json={"config": null_hdr_cfg})
    assert prev_resp.status_code == 400, prev_resp.text

    # Control: omitted strategy works end-to-end across rollback -> clone
    bak_yaml.write_text(no_hdr_text, encoding="utf-8")
    rb_ok = client.post(
        "/api/strategy/dashu_v1/rollback",
        json={"mode": "backup", "expected_hash": valid_hash},
    )
    assert rb_ok.status_code == 200, rb_ok.text
    assert live_yaml.read_text(encoding="utf-8") == no_hdr_text
    clone_after_rb = client.post(
        "/api/strategy/clone",
        json={"source_id": "dashu_v1", "new_id": "cloned_no_hdr", "name": "No Hdr Clone"},
    )
    assert clone_after_rb.status_code == 200, clone_after_rb.text
    cloned_data = yaml.safe_load((s_dir / "cloned_no_hdr.yaml").read_text(encoding="utf-8"))
    assert cloned_data["buy_rules"]["entry"]["max_pb"] == 1.65

    # Restore clean valid live file + hash
    live_yaml.write_text(valid_text, encoding="utf-8")
    bak_yaml.write_text(valid_text, encoding="utf-8")

    # 2. Non-finite (.nan, .inf, -.inf), !!binary invalid UTF-8, and circular YAML anchors -> GET 200 w/ config={}, clone 400, PUT 400, rollback 400
    nan_max_pb_yaml = valid_text.replace("max_pb: 2.0", "max_pb: .nan")
    inf_extra_yaml = valid_text + "\nextra_inf: .inf\n"
    ninf_extra_yaml = valid_text + "\nextra_ninf: -.inf\n"
    bin_extra_yaml = valid_text + "\nextra_bin: !!binary /+8=\n"
    cycle_extra_yaml = valid_text + "\ncycle: &cy\n  self: *cy\n"

    for label, bad_yaml in (
        ("nan_max_pb", nan_max_pb_yaml),
        ("inf_extra", inf_extra_yaml),
        ("ninf_extra", ninf_extra_yaml),
        ("binary_extra", bin_extra_yaml),
        ("cycle_anchor", cycle_extra_yaml),
    ):
        live_yaml.write_text(bad_yaml, encoding="utf-8")
        g_resp = client.get("/api/strategy/dashu_v1/config")
        assert g_resp.status_code == 200, f"{label} GET failed: {g_resp.status_code} {g_resp.text}"
        gd = g_resp.json()["data"]
        assert gd["config"] == {}
        assert gd["config_readable"] is False
        assert gd["config_error"]
        assert gd["config_yaml"] == bad_yaml
        assert gd["config_hash"] == strategy_api._config_hash(bad_yaml)

        c_resp = client.post(
            "/api/strategy/clone",
            json={"source_id": "dashu_v1", "new_id": f"c_{label}", "name": f"C {label}"},
        )
        assert c_resp.status_code == 400, f"{label} clone expected 400: {c_resp.status_code} {c_resp.text}"
        assert not (s_dir / f"c_{label}.yaml").exists()
        assert _get_ids() == ["cloned_no_hdr", "dashu_v1"]

    live_yaml.write_text(valid_text, encoding="utf-8")
    for label, bad_yaml in (
        ("put_nan", nan_max_pb_yaml),
        ("put_inf", inf_extra_yaml),
        ("put_binary", bin_extra_yaml),
        ("put_cycle", cycle_extra_yaml),
    ):
        p_resp = client.put(
            "/api/strategy/dashu_v1/config",
            json={"config_yaml": bad_yaml, "expected_hash": valid_hash},
        )
        assert p_resp.status_code == 400, f"{label} expected 400: {p_resp.status_code} {p_resp.text}"
        assert live_yaml.read_text(encoding="utf-8") == valid_text

        bak_yaml.write_text(bad_yaml, encoding="utf-8")
        r_resp = client.post(
            "/api/strategy/dashu_v1/rollback",
            json={"mode": "backup", "expected_hash": valid_hash},
        )
        assert r_resp.status_code == 400, f"{label} rollback expected 400: {r_resp.status_code} {r_resp.text}"
        assert live_yaml.read_text(encoding="utf-8") == valid_text

    # 3. Invalid UTF-8 bytes lifecycle: GET 200 + raw bytes hash, clone 400, stale PUT 409, rollback/PUT repair preserves valid .bak
    raw_bad = b"\xff\xfe\x80invalid"
    raw_bad_hash = hashlib.sha256(raw_bad).hexdigest()[:16]
    live_yaml.write_bytes(raw_bad)
    bak_yaml.write_text(no_hdr_text, encoding="utf-8")

    g_bad = client.get("/api/strategy/dashu_v1/config")
    assert g_bad.status_code == 200, g_bad.text
    g_bad_data = g_bad.json()["data"]
    assert g_bad_data["config"] == {}
    assert g_bad_data["config_yaml"] == ""
    assert g_bad_data["config_hash"] == raw_bad_hash
    assert g_bad_data["has_backup"] is True
    assert g_bad_data["config_readable"] is False
    assert g_bad_data["config_error"]

    c_bad = client.post(
        "/api/strategy/clone",
        json={"source_id": "dashu_v1", "new_id": "bad_utf8_clone", "name": "Bad UTF8"},
    )
    assert c_bad.status_code == 400, c_bad.text
    assert not (s_dir / "bad_utf8_clone.yaml").exists()
    assert _get_ids() == ["cloned_no_hdr", "dashu_v1"]

    put_stale = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config_yaml": valid_text, "expected_hash": "0000000000000000"},
    )
    assert put_stale.status_code == 409, put_stale.text
    assert live_yaml.read_bytes() == raw_bad

    rb_repair = client.post(
        "/api/strategy/dashu_v1/rollback",
        json={"mode": "backup", "expected_hash": raw_bad_hash},
    )
    assert rb_repair.status_code == 200, rb_repair.text
    assert live_yaml.read_text(encoding="utf-8") == no_hdr_text
    assert bak_yaml.read_text(encoding="utf-8") == no_hdr_text

    # PUT repair (raw YAML and structured JSON) from invalid UTF-8 live file also preserves valid .bak
    for repair_payload in (
        {"config_yaml": valid_text, "expected_hash": raw_bad_hash},
        {"config": valid_cfg, "expected_hash": raw_bad_hash},
    ):
        live_yaml.write_bytes(raw_bad)
        bak_yaml.write_text(no_hdr_text, encoding="utf-8")
        repaired = client.put("/api/strategy/dashu_v1/config", json=repair_payload)
        assert repaired.status_code == 200, repaired.text
        assert yaml.safe_load(live_yaml.read_text(encoding="utf-8"))["strategy"]["id"] == "dashu_v1"
        assert bak_yaml.read_text(encoding="utf-8") == no_hdr_text

    # Invalid UTF-8 in .bak returns 400 on rollback without touching live YAML or updated_at
    live_yaml.write_text(valid_text, encoding="utf-8")
    bak_yaml.write_bytes(raw_bad)
    ts_before = _get_updated_at()
    rb_bad_bak = client.post(
        "/api/strategy/dashu_v1/rollback",
        json={"mode": "backup", "expected_hash": valid_hash},
    )
    assert rb_bad_bak.status_code == 400, rb_bad_bak.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert _get_updated_at() == ts_before

    # 4. Real OSError(EIO) reading dashu_v1.yaml still propagates untouched on GET and clone
    real_open = open

    def _eio_open(path, *args, **kwargs):
        if str(path) == str(live_yaml):
            raise OSError(errno.EIO, "simulated live config EIO")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _eio_open)
        with pytest.raises(OSError) as e_get:
            strategy_api.get_strategy_config("dashu_v1")
        assert e_get.value.errno == errno.EIO
        with pytest.raises(OSError) as e_clone:
            strategy_api.clone_strategy(
                strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="eio_src", name="EIO Src")
            )
        assert e_clone.value.errno == errno.EIO


def test_r18_p0_build_portfolio_blocks_stale_pool_industry_when_authoritative_blank_or_missing(tmp_path):
    """R18 P0: when authoritative stock_industry/base_csv are valid overall, blank DB rows or stocks absent from both NEVER fall back to stale stock_pool.industry."""
    from scripts.scoring import scoring as sc_mod

    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"银行": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 4.0}
    cfg_path = tmp_path / "cfg_r18_p0.yaml"
    cfg_text = yaml.safe_dump(cfg, allow_unicode=True)
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg_hash = sc_mod.compute_yaml_hash(cfg_text)

    mdb = tmp_path / "m_r18_p0.db"
    sigs = _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 10.0, "pb": 0.5, "pe_ttm": 4.0},
            {"ts_code": "600001.SH", "close": 10.0, "pb": 0.4, "pe_ttm": 3.5},
            {"ts_code": "600002.SH", "close": 10.0, "pb": 0.4, "pe_ttm": 3.5},
            {"ts_code": "600003.SH", "close": 10.0, "pb": 0.4, "pe_ttm": 3.5},
        ],
    )

    udb = tmp_path / "u_r18_p0.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r18_p0', 'R18', 100000, 0)")
    # 600036.SH: valid in DB + CSV; 600001.SH: all-blank in DB; 600002.SH: absent from BOTH DB & CSV;
    # 600003.SH: all-blank in DB (overrides stale CSV '银行' per ts_code!).
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES "
        "('600036.SH', '招行', '银行', '银行', '银行'),"
        "('600001.SH', '空行Db', '', '', ''),"
        "('600003.SH', '覆盖Csv空行', '', '', '')"
    )
    for code, nm in (("600036.SH", "招行"), ("600001.SH", "空行Db"), ("600002.SH", "缺失股"), ("600003.SH", "覆盖Csv空行")):
        uc.execute(
            "INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, valuation_date, low_252d, valuation_signature, scoring_config_hash) "
            "VALUES (?, ?, '银行', 0.4, 3.5, 0.5, 4.0, 92.0, '2026-11-25', 10.0, ?, ?)",
            (code, nm, sigs[code], cfg_hash),
        )
    uc.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_r18_p0', '600001.SH', '空行Db', 100, 10.0, 1000.0)"
    )
    uc.commit()
    uc.close()

    base_csv = tmp_path / "base_r18_p0.csv"
    base_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600036.SH,招行,银行,银行,银行\n"
        "600001.SH,空行Db,,,\n"
        "600003.SH,覆盖Csv空行,银行,银行,银行\n",
        encoding="utf-8",
    )

    for grp in ("tdx_l1", "anchor_industry"):
        plan = build_portfolio.generate_portfolio_plan(
            capital=100_000,
            config_path=str(cfg_path),
            user_db_path=str(udb),
            market_db_path=str(mdb),
            base_path=str(base_csv),
            account_id="acc_r18_p0",
            expected_trade_date="2026-11-25",
            group_by=grp,
            official_mode=True,
            allow_offline_fallback=False,
        )
        assert plan["status"] == "success"
        assert [r["ts_code"] for r in plan["data"]] == ["600036.SH"]
        assert plan["summary"]["filtered_stats"]["missing_industry"] == 3
        held_inds = {
            e["industry"]: [s["ts_code"] for s in e["stocks"]]
            for e in plan["summary"]["account_comparison"]["extra_held_industries"]
        }
        assert "600001.SH" in held_inds.get("未分类", [])
        assert plan["data"][0]["current_mv"] == 0.0
        assert plan["data"][0]["current_holdings"] == []


def test_r18_p1_strategy_surrogate_and_yaml_constructor_value_error(tmp_path, monkeypatch):
    """R18 P1: lone surrogates (\\uD800) and PyYAML constructor ValueError (2026-02-30) keep GET 200 diagnostic+raw+hash and return 400 before mutating disk/DB, while real EIO propagates."""
    import errno
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s_root = tmp_path / "proj_r18"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r18_s.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    app = FastAPI()
    app.include_router(strategy_api.router, prefix="/api")
    client = TestClient(app)

    live_yaml = s_dir / "dashu_v1.yaml"
    bak_yaml = Path(str(live_yaml) + ".bak")
    valid_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    valid_text = strategy_api._dump_strategy_yaml(valid_cfg)
    live_yaml.write_text(valid_text, encoding="utf-8")
    valid_hash = strategy_api._config_hash(valid_text)

    def _get_updated_at() -> str:
        with sqlite3.connect(str(udb)) as c:
            return c.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0]

    def _get_ids() -> list[str]:
        with sqlite3.connect(str(udb)) as c:
            return [r[0] for r in c.execute("SELECT id FROM strategies ORDER BY id").fetchall()]

    surr_val_yaml = valid_text + 'note: "\\uD800"\n'
    surr_key_yaml = valid_text + '"\\uD800": 1\n'
    bad_date_yaml = valid_text + "as_of: 2026-02-30\n"

    # 1. GET returns 200 diagnostic+raw+hash; clone returns 400 with 0 writes; raw PUT & rollback return 400 preserving live/bak/updated_at
    for label, bad_yaml in (
        ("surr_val", surr_val_yaml),
        ("surr_key", surr_key_yaml),
        ("bad_date", bad_date_yaml),
    ):
        live_yaml.write_text(bad_yaml, encoding="utf-8")
        g_resp = client.get("/api/strategy/dashu_v1/config")
        assert g_resp.status_code == 200, f"{label} GET failed: {g_resp.status_code} {g_resp.text}"
        gd = g_resp.json()["data"]
        assert gd["config"] == {}
        assert gd["config_readable"] is False
        assert gd["config_error"]
        assert gd["config_yaml"] == bad_yaml
        assert gd["config_hash"] == strategy_api._config_hash(bad_yaml)

        c_resp = client.post(
            "/api/strategy/clone",
            json={"source_id": "dashu_v1", "new_id": f"c_{label}", "name": f"C {label}"},
        )
        assert c_resp.status_code == 400, f"{label} clone expected 400: {c_resp.status_code} {c_resp.text}"
        assert not (s_dir / f"c_{label}.yaml").exists()
        assert _get_ids() == ["dashu_v1"]

    live_yaml.write_text(valid_text, encoding="utf-8")
    for label, bad_yaml in (
        ("surr_val", surr_val_yaml),
        ("surr_key", surr_key_yaml),
        ("bad_date", bad_date_yaml),
    ):
        p_resp = client.put(
            "/api/strategy/dashu_v1/config",
            json={"config_yaml": bad_yaml, "expected_hash": valid_hash},
        )
        assert p_resp.status_code == 400, f"{label} PUT expected 400: {p_resp.status_code} {p_resp.text}"
        assert live_yaml.read_text(encoding="utf-8") == valid_text
        assert _get_updated_at() == "2026-01-01 00:00:00"

        bak_yaml.write_text(bad_yaml, encoding="utf-8")
        rb_resp = client.post(
            "/api/strategy/dashu_v1/rollback",
            json={"mode": "backup", "expected_hash": valid_hash},
        )
        assert rb_resp.status_code == 400, f"{label} rollback expected 400: {rb_resp.status_code} {rb_resp.text}"
        assert live_yaml.read_text(encoding="utf-8") == valid_text
        assert bak_yaml.read_text(encoding="utf-8") == bad_yaml
        assert _get_updated_at() == "2026-01-01 00:00:00"

    # Structured PUT & preview also reject lone surrogates cleanly with 400 (escaped \ud800 over JSON transport)
    surr_payload = copy.deepcopy(valid_cfg)
    surr_payload["other_rules"]["note"] = "\ud800"
    p_struct_body = json.dumps({"config": surr_payload, "expected_hash": valid_hash}, ensure_ascii=True)
    p_struct = client.put(
        "/api/strategy/dashu_v1/config",
        content=p_struct_body,
        headers={"content-type": "application/json"},
    )
    assert p_struct.status_code == 400, p_struct.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert _get_updated_at() == "2026-01-01 00:00:00"

    prev_surr_body = json.dumps({"config": surr_payload}, ensure_ascii=True)
    prev_surr = client.post(
        "/api/strategy/dashu_v1/preview",
        content=prev_surr_body,
        headers={"content-type": "application/json"},
    )
    assert prev_surr.status_code == 400, prev_surr.text

    # Structured PUT repairs disk file with bad_date using hash from GET
    live_yaml.write_text(bad_date_yaml, encoding="utf-8")
    g_bad_date = client.get("/api/strategy/dashu_v1/config").json()["data"]
    repaired = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config": valid_cfg, "expected_hash": g_bad_date["config_hash"]},
    )
    assert repaired.status_code == 200, repaired.text
    assert "as_of:" not in live_yaml.read_text(encoding="utf-8")

    # Real EIO still propagates on GET and clone
    real_open = open

    def _eio_open(path, *args, **kwargs):
        if str(path) == str(live_yaml):
            raise OSError(errno.EIO, "simulated EIO")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr("builtins.open", _eio_open)
        with pytest.raises(OSError) as eg:
            strategy_api.get_strategy_config("dashu_v1")
        assert eg.value.errno == errno.EIO
        with pytest.raises(OSError) as ec:
            strategy_api.clone_strategy(
                strategy_api.StrategyCloneRequest(source_id="dashu_v1", new_id="eio_r18", name="EIO")
            )
        assert ec.value.errno == errno.EIO


def test_r18_p1_backdated_earlier_buy_without_pb_clears_stale_first_buy_pb(tmp_path, monkeypatch):
    """R18 P1: backdating an earlier opening BUY with buy_pb=NULL clears stale buy_pb (0.0) so dashu_inspector routes from_buy_pb sells to pending_verification, while middle NULL add-on preserves true opener PB."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from web.backend.api import strategy as strategy_api

    s_root = tmp_path / "proj_r18_tx"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)
    strat_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    strat_cfg["sell_rules"]["method"] = "from_buy_pb"
    (s_dir / "dashu_v1.yaml").write_text(strategy_api._dump_strategy_yaml(strat_cfg), encoding="utf-8")

    udb = tmp_path / "u_r18_tx.db"
    conn = sqlite3.connect(str(udb))
    db_mod._create_tables(conn)
    conn.execute("INSERT INTO brokers (id, name, commission_rate, min_commission, stamp_tax_rate, transfer_fee_rate) VALUES (1, 'B1', 0.0003, 5.0, 0.001, 0.00002)")
    conn.execute("INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash) VALUES ('acc_r18', 'R18', 1, 200000.0, 0.0)")
    conn.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) "
        "VALUES ('600036.SH', '招行', '银行', '银行', '银行')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(db_mod, "DB_PATH", str(udb))
    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(dashu_inspector, "PROJECT_ROOT", str(s_root))

    app = FastAPI()
    app.include_router(tx_api.router, prefix="/api")
    client = TestClient(app)

    # 1. Later BUY on 2026-01-10 with buy_pb=1.25
    r1 = client.post(
        "/api/transactions/acc_r18",
        json={
            "ts_code": "600036.SH",
            "name": "招行",
            "trans_type": "BUY",
            "price": 10.0,
            "amount": 200,
            "date": "2026-01-10",
            "buy_pb": 1.25,
        },
    )
    assert r1.status_code == 200, r1.text
    with sqlite3.connect(str(udb)) as c:
        assert c.execute("SELECT buy_pb FROM holdings WHERE account_id='acc_r18' AND ts_code='600036.SH'").fetchone()[0] == pytest.approx(1.25)

    # 2. Backdate earlier BUY on 2026-01-05 without buy_pb -> opening buy changes to 2026-01-05 (NULL) -> holding buy_pb MUST clear to 0.0
    r2 = client.post(
        "/api/transactions/acc_r18",
        json={
            "ts_code": "600036.SH",
            "name": "招行",
            "trans_type": "BUY",
            "price": 9.0,
            "amount": 200,
            "date": "2026-01-05",
        },
    )
    assert r2.status_code == 200, r2.text
    with sqlite3.connect(str(udb)) as c:
        h_row = c.execute("SELECT quantity, buy_pb FROM holdings WHERE account_id='acc_r18' AND ts_code='600036.SH'").fetchone()
        assert h_row[0] == 400
        assert h_row[1] == 0.0

    # Verify dashu_inspector (from_buy_pb) routes 600036.SH to pending_verification instead of recommending sell with 1.25
    fake_holdings_resp = {
        "status": "success",
        "account_name": "R18",
        "total_assets": 206000.0,
        "total_market_value": 10000.0,
        "cash_balance": 196000.0,
        "reserve_cash": 0.0,
        "data": [{
            "ts_code": "600036.SH",
            "name": "招行",
            "industry": "银行",
            "industry_l1": "银行",
            "industry_l2": "银行",
            "anchor_industry": "银行",
            "quantity": 400,
            "cost": 9.5,
            "price": 25.0,
            "current_price": 25.0,
            "market_value": 10000.0,
            "pb": 2.0,
            "pe": 10.0,
            "pe_ttm": 10.0,
            "pe_is_loss": False,
            "rise_from_1y_low_pct": 10.0,
        }],
    }
    monkeypatch.setattr(
        dashu_inspector,
        "_get_latest_market_pb",
        lambda: {
            "market_pb": 1.5,
            "trade_date": "2026-11-25",
            "expected_trade_date": "2026-11-25",
            "stale": False,
            "warnings": [],
            "source": "market_aggregate_current",
        },
    )
    monkeypatch.setattr(analysis_api, "analyze_holdings", lambda account_id: fake_holdings_resp)
    monkeypatch.setattr(stock_pool_api, "get_stock_pool", lambda: {"status": "success", "data": []})
    monkeypatch.setattr(dashu_inspector, "_verify_pool_candidates_canonical", lambda cands, dt: (False, {}, set()))

    report = dashu_inspector.inspect_account("acc_r18", min_roe_buy=0.0, min_roe_add=0.0)
    assert [s["ts_code"] for s in report["sell_candidates"]] == []
    pend_sells = [p for p in report["pending_verification"] if p.get("ts_code") == "600036.SH" and p.get("stage") == "sell_from_buy_pb"]
    assert len(pend_sells) == 1

    # 3. Control: backdate earlier BUY on 2026-01-01 WITH buy_pb=0.95 -> updates opening PB to 0.95; then backdate middle BUY on 2026-01-07 (NULL) -> preserves 0.95!
    r3 = client.post(
        "/api/transactions/acc_r18",
        json={
            "ts_code": "600036.SH",
            "name": "招行",
            "trans_type": "BUY",
            "price": 8.5,
            "amount": 100,
            "date": "2026-01-01",
            "buy_pb": 0.95,
        },
    )
    assert r3.status_code == 200, r3.text
    r4 = client.post(
        "/api/transactions/acc_r18",
        json={
            "ts_code": "600036.SH",
            "name": "招行",
            "trans_type": "BUY",
            "price": 9.5,
            "amount": 100,
            "date": "2026-01-07",
        },
    )
    assert r4.status_code == 200, r4.text
    with sqlite3.connect(str(udb)) as c:
        h_ctrl = c.execute("SELECT quantity, buy_pb FROM holdings WHERE account_id='acc_r18' AND ts_code='600036.SH'").fetchone()
        assert h_ctrl[0] == 600
        assert h_ctrl[1] == pytest.approx(0.95)


def test_r19_p0_build_portfolio_db_explicit_blank_anchor_industry_excluded_and_unclassified(tmp_path):
    """R19 P0: explicit blank/NULL anchor_industry in DB stock_industry NEVER falls back to tdx_l2/tdx_l1 under group_by='anchor_industry'."""
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["positives"]["pb"]["anchors_by_industry"] = {"银行": 0.5, "全国性银行": 0.5}
    cfg["positives"]["pe_ttm"]["anchors_by_industry"] = {"银行": 4.0, "全国性银行": 4.0}
    cfg_path = tmp_path / "cfg_r19_p0.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    mdb = tmp_path / "m_r19_p0.db"
    _create_canonical_market_db(
        mdb,
        day="2026-11-25",
        stocks=[
            {"ts_code": "600036.SH", "close": 10.0, "pb": 0.5, "pe_ttm": 4.0},
            {"ts_code": "600001.SH", "close": 10.0, "pb": 0.4, "pe_ttm": 3.5},
            {"ts_code": "600002.SH", "close": 10.0, "pb": 0.4, "pe_ttm": 3.5},
            {"ts_code": "600004.SH", "close": 10.0, "pb": 0.4, "pe_ttm": 3.5},
        ],
    )

    udb = tmp_path / "u_r19_p0.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute("INSERT INTO accounts (id, name, cash_balance, reserve_cash) VALUES ('acc_r19', 'R19', 100000, 0)")
    uc.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES "
        "('600036.SH', '招行', '银行', '全国性银行', '全国性银行'),"
        "('600001.SH', '空锚点', '银行', '全国性银行', ''),"
        "('600002.SH', 'NULL锚点', '银行', '全国性银行', NULL),"
        "('600004.SH', '空L1', NULL, '全国性银行', '全国性银行')"
    )
    uc.execute(
        "INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost) "
        "VALUES ('acc_r19', '600001.SH', '空锚点', 100, 10.0, 1000.0)"
    )
    uc.commit()
    uc.close()

    base_csv = tmp_path / "base_r19_p0.csv"
    base_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600036.SH,招行,银行,全国性银行,全国性银行\n"
        "600001.SH,空锚点,银行,全国性银行,银行\n",
        encoding="utf-8",
    )

    plan_anc = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        base_path=str(base_csv),
        account_id="acc_r19",
        expected_trade_date="2026-11-25",
        group_by="anchor_industry",
        top_n_per_industry=3,
        official_mode=True,
        allow_offline_fallback=False,
    )
    assert plan_anc["status"] == "success"
    assert len(plan_anc["data"]) == 1
    assert [c["ts_code"] for c in plan_anc["data"][0]["alternatives"]] == ["600004.SH", "600036.SH"]
    assert plan_anc["summary"]["filtered_stats"]["missing_industry"] == 2  # 600001 & 600002 excluded (600004 has anchor)
    extra_held = {
        e["industry"]: [s["ts_code"] for s in e["stocks"]]
        for e in plan_anc["summary"]["account_comparison"]["extra_held_industries"]
    }
    assert "600001.SH" in extra_held.get("未分类", [])
    assert plan_anc["data"][0]["current_mv"] == 0.0

    # Control: group_by='tdx_l1' admits 600036/600001/600002 ('银行') and excludes 600004 (tdx_l1 IS NULL)
    plan_l1 = build_portfolio.generate_portfolio_plan(
        capital=100_000,
        config_path=str(cfg_path),
        user_db_path=str(udb),
        market_db_path=str(mdb),
        base_path=str(base_csv),
        account_id="acc_r19",
        expected_trade_date="2026-11-25",
        group_by="tdx_l1",
        official_mode=True,
        allow_offline_fallback=False,
    )
    assert plan_l1["status"] == "success"
    assert {r["ts_code"] for r in plan_l1["data"][0]["alternatives"]} == {"600036.SH", "600001.SH", "600002.SH"}
    assert plan_l1["summary"]["filtered_stats"]["missing_industry"] == 1


def test_r19_p1_strategy_surrogate_extra_keys_clone_meta_timestamp_invalid_and_write_eio(tmp_path, monkeypatch):
    """R19 P1: full-payload surrogate check on structured PUT & pre-override check on clone; !!timestamp invalid normalized across all endpoints; write OSError(EIO) preserved."""
    import errno
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    s_root = tmp_path / "proj_r19_s"
    s_dir = s_root / "config" / "strategies"
    s_dir.mkdir(parents=True)

    udb = tmp_path / "u_r19_s.db"
    uc = sqlite3.connect(str(udb))
    db_mod._create_tables(uc)
    uc.execute(
        "INSERT OR REPLACE INTO strategies (id, name, description, config_path, status, updated_at) "
        "VALUES ('dashu_v1', '大数', '', 'config/strategies/dashu_v1.yaml', 'active', '2026-01-01 00:00:00')"
    )
    uc.commit()
    uc.close()

    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(s_root))
    monkeypatch.setattr(strategy_api, "get_db", lambda: _sqlite_ctx(udb))

    app = FastAPI()
    app.include_router(strategy_api.router, prefix="/api")
    client = TestClient(app)

    live_yaml = s_dir / "dashu_v1.yaml"
    bak_yaml = Path(str(live_yaml) + ".bak")
    valid_cfg = copy.deepcopy(strategy_api.DEFAULT_DASHU_TEMPLATE)
    valid_text = strategy_api._dump_strategy_yaml(valid_cfg)
    live_yaml.write_text(valid_text, encoding="utf-8")
    valid_hash = strategy_api._config_hash(valid_text)

    def _get_updated_at() -> str:
        with sqlite3.connect(str(udb)) as c:
            return c.execute("SELECT updated_at FROM strategies WHERE id = 'dashu_v1'").fetchone()[0]

    # 1. Structured PUT with extra top-level lone surrogate key/value -> 400 (not 200!), updated_at unchanged
    for extra_cfg in (
        {**copy.deepcopy(valid_cfg), "extra": "\ud800"},
        {**copy.deepcopy(valid_cfg), "\ud800": "badkey"},
    ):
        body_s = json.dumps({"config": extra_cfg, "expected_hash": valid_hash}, ensure_ascii=True)
        resp_s = client.put(
            "/api/strategy/dashu_v1/config",
            content=body_s,
            headers={"content-type": "application/json"},
        )
        assert resp_s.status_code == 400, resp_s.text
        assert live_yaml.read_text(encoding="utf-8") == valid_text
        assert _get_updated_at() == "2026-01-01 00:00:00"

    # 2. Source YAML with strategy.name lone surrogate -> GET unreadable, clone returns 400 with 0 target YAML/DB row
    bad_name_yaml = valid_text.replace("name: 大数投资", 'name: "\\uD800"')
    live_yaml.write_text(bad_name_yaml, encoding="utf-8")
    g_bn = client.get("/api/strategy/dashu_v1/config").json()["data"]
    assert g_bn["config_readable"] is False and g_bn["config"] == {}
    c_bn = client.post(
        "/api/strategy/clone",
        json={"source_id": "dashu_v1", "new_id": "cloned_bad_name", "name": "Clean Override"},
    )
    assert c_bn.status_code == 400, c_bn.text
    assert not (s_dir / "cloned_bad_name.yaml").exists()
    with sqlite3.connect(str(udb)) as c:
        assert [r[0] for r in c.execute("SELECT id FROM strategies").fetchall()] == ["dashu_v1"]

    # 3. as_of: !!timestamp invalid -> GET 200 diagnostic+raw+hash, clone/raw PUT/rollback 400, structured PUT repairs 200
    bad_ts_yaml = valid_text + "as_of: !!timestamp invalid\n"
    live_yaml.write_text(bad_ts_yaml, encoding="utf-8")
    g_ts = client.get("/api/strategy/dashu_v1/config")
    assert g_ts.status_code == 200, g_ts.text
    gd_ts = g_ts.json()["data"]
    assert gd_ts["config"] == {}
    assert gd_ts["config_readable"] is False
    assert gd_ts["config_error"]
    assert gd_ts["config_yaml"] == bad_ts_yaml
    assert gd_ts["config_hash"] == strategy_api._config_hash(bad_ts_yaml)

    c_ts = client.post("/api/strategy/clone", json={"source_id": "dashu_v1", "new_id": "c_ts", "name": "TS"})
    assert c_ts.status_code == 400, c_ts.text
    assert not (s_dir / "c_ts.yaml").exists()

    live_yaml.write_text(valid_text, encoding="utf-8")
    p_ts = client.put("/api/strategy/dashu_v1/config", json={"config_yaml": bad_ts_yaml, "expected_hash": valid_hash})
    assert p_ts.status_code == 400, p_ts.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text

    bak_yaml.write_text(bad_ts_yaml, encoding="utf-8")
    rb_ts = client.post("/api/strategy/dashu_v1/rollback", json={"mode": "backup", "expected_hash": valid_hash})
    assert rb_ts.status_code == 400, rb_ts.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text

    live_yaml.write_text(bad_ts_yaml, encoding="utf-8")
    repaired_ts = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config": valid_cfg, "expected_hash": gd_ts["config_hash"]},
    )
    assert repaired_ts.status_code == 200, repaired_ts.text
    assert "as_of:" not in live_yaml.read_text(encoding="utf-8")

    # 4. Write-side OSError(errno.EIO) on os.replace preserves original OSError(errno=EIO) in both strategy.py and settings.py
    cur_text = live_yaml.read_text(encoding="utf-8")
    cur_hash = strategy_api._config_hash(cur_text)
    updated_cfg = copy.deepcopy(valid_cfg)
    updated_cfg["buy_rules"]["entry"]["max_pb"] = 1.9
    real_replace = strategy_api.os.replace

    def _eio_replace(src, dst):
        if str(dst) == str(live_yaml):
            raise OSError(errno.EIO, "simulated write replace EIO")
        return real_replace(src, dst)

    ts_before = _get_updated_at()
    with monkeypatch.context() as mp:
        mp.setattr(strategy_api.os, "replace", _eio_replace)
        with pytest.raises(OSError) as w_err:
            strategy_api.update_strategy_config(
                "dashu_v1",
                strategy_api.StrategyConfigUpdate(config=updated_cfg, expected_hash=cur_hash),
            )
        assert w_err.value.errno == errno.EIO
    assert live_yaml.read_text(encoding="utf-8") == cur_text
    assert _get_updated_at() == ts_before


def test_r19_p1_etl_full_refresh_preserves_major_event_text_without_stale_debt_polluting_median(tmp_path):
    """R19 P1: full risk refresh keeps historical major_event_text for un-scanned stocks while nulling stale financial ratios so they do NOT skew industry_debt_median."""
    import etl_financials
    from scripts.scoring import scoring as sc_mod

    udb = tmp_path / "u_r19_etl.db"
    conn = sqlite3.connect(str(udb))
    db_mod._create_tables(conn)
    conn.execute(
        "INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES "
        "('600001.SH', '漏扫旧股', '机械', '机械', '机械'),"
        "('600002.SH', '新扫标的', '机械', '机械', '机械')"
    )
    conn.execute(
        "INSERT INTO risk_flags "
        "(ts_code, name, industry, debt_ratio_pct, industry_debt_median, ok_debt, goodwill_intangibles_pct, ok_goodwill, controller_pledge_pct, ok_pledge, is_st, has_major_event, major_event_text, risk_level, negative_count, updated_at) "
        "VALUES ('600001.SH', '漏扫旧股', '机械', 10.0, 25.0, 1, 5.0, 1, 5.0, 1, 0, 0, '历史重大公告原文', 'low', 0, '2026-10-01 00:00:00')"
    )
    conn.commit()
    conn.close()

    df_new = pd.DataFrame([{
        "ts_code": "600002.SH",
        "name": "新扫标的",
        "industry": "机械",
        "debt_ratio_pct": 40.0,
        "industry_debt_median": 40.0,
        "ok_debt": 1,
        "goodwill_intangibles_pct": 5.0,
        "ok_goodwill": 1,
        "controller_pledge_pct": 5.0,
        "ok_pledge": 1,
        "is_st": 0,
        "has_major_event": 0,
        "major_event_text": "",
        "risk_level": "low",
        "negative_count": 0,
    }])
    etl_financials._write_risk_flags_db(str(udb), df_new, pool_only=False)

    with sqlite3.connect(str(udb)) as chk:
        r1 = chk.execute(
            "SELECT debt_ratio_pct, goodwill_intangibles_pct, controller_pledge_pct, ok_debt, risk_level, major_event_text "
            "FROM risk_flags WHERE ts_code='600001.SH'"
        ).fetchone()
        assert r1 == (None, None, None, None, None, "历史重大公告原文")

    p_root = tmp_path / "proj_r19_etl"
    (p_root / "config").mkdir(parents=True)
    base_csv = p_root / "stock_industry_base.csv"
    base_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry\n"
        "600001.SH,漏扫旧股,机械,机械,机械\n"
        "600002.SH,新扫标的,机械,机械,机械\n",
        encoding="utf-8",
    )
    en_csv = p_root / "market_enriched.csv"
    en_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,anchor_industry,pb,pe_ttm,rise_from_1y_low_pct,latest,low_252d\n"
        "600001.SH,漏扫旧股,机械,机械,机械,0.5,5.0,0.0,10.0,10.0\n"
        "600002.SH,新扫标的,机械,机械,机械,0.5,5.0,0.0,10.0,10.0\n",
        encoding="utf-8",
    )
    cfg = _minimal_scoring_cfg(min_total_score=0.0)
    cfg["negatives"] = {
        "treat_missing_as_pass": True,
        "debt_ratio": {"field_pct": "debt_ratio_pct", "by_industry_field": "tdx_l1", "condition": "below_industry_median"},
    }
    cfg["major_events"] = {"exclude_keywords": ["立案调查"], "text_fields": ["major_event_text"]}
    cfg_path = p_root / "config" / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    sc_res = sc_mod.run_scoring(
        config_path=str(cfg_path),
        base_path=str(base_csv),
        enriched_path=str(en_csv),
        user_db_path=str(udb),
        write_csv=False,
    )
    assert sc_res["risk_source"] == "risk_flags"
    pool_codes = {d["ts_code"] for d in sc_res["data"]}
    assert pool_codes == {"600001.SH", "600002.SH"}


def test_r20_p1_settings_invalid_timestamp_and_surrogate_return_400(tmp_path, monkeypatch):
    """R20 P1: scoring settings reject malformed !!timestamp/dates, raw & YAML-escaped lone surrogates, .nan, !!binary, and cycles with HTTP 400 and zero disk writes."""
    import errno
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    live_yaml = cfg_dir / "scoring.yaml"
    bak_yaml = cfg_dir / "scoring.yaml.bak"

    valid_cfg = _minimal_scoring_cfg()
    valid_text = yaml.safe_dump(valid_cfg, allow_unicode=True)
    live_yaml.write_text(valid_text, encoding="utf-8")
    bak_yaml.write_text("ORIGINAL_BAK\n", encoding="utf-8")
    valid_hash = settings_api._scoring_yaml_hash(valid_text)

    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(tmp_path))

    app = FastAPI()
    app.include_router(settings_api.router, prefix="/api")
    app.dependency_overrides[settings_api.require_admin_token] = lambda: None
    client = TestClient(app)

    bad_yaml_payloads = [
        valid_text + "as_of: !!timestamp invalid\n",
        valid_text + "as_of: 2026-02-30\n",
        valid_text + "# \ud800\n",
        valid_text + 'note: "\\uD800"\n',
        valid_text + "note: .nan\n",
        valid_text + "note: !!binary R0lGODlh\n",
        valid_text + "cycle: &a [*a]\n",
    ]
    for bad_content in bad_yaml_payloads:
        body = json.dumps({"content": bad_content, "expected_hash": valid_hash}, ensure_ascii=True)
        resp = client.put(
            "/api/settings/scoring-rules",
            content=body,
            headers={"content-type": "application/json"},
        )
        assert resp.status_code == 400, f"expected 400 for {bad_content!r}, got {resp.status_code}: {resp.text}"
        assert live_yaml.read_text(encoding="utf-8") == valid_text
        assert bak_yaml.read_text(encoding="utf-8") == "ORIGINAL_BAK\n"

    # Structured pb-anchors PUT with lone surrogate anchor key -> 400, files untouched
    pb_body = json.dumps(
        {"anchor_default": 1.0, "anchors": {"\ud800": 1.2}, "expected_hash": valid_hash},
        ensure_ascii=True,
    )
    resp_pb = client.put(
        "/api/settings/pb-anchors",
        content=pb_body,
        headers={"content-type": "application/json"},
    )
    assert resp_pb.status_code == 400, resp_pb.text
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert bak_yaml.read_text(encoding="utf-8") == "ORIGINAL_BAK\n"

    # Write-side OSError(errno.EIO) on scoring.yaml os.replace preserves original EIO
    real_replace = settings_api.os.replace

    def _eio_replace(src, dst):
        if str(dst) == str(live_yaml):
            raise OSError(errno.EIO, "simulated settings write EIO")
        return real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(settings_api.os, "replace", _eio_replace)
        with pytest.raises(OSError) as err:
            settings_api.update_scoring_rules(
                settings_api.ScoringRulesUpdate(
                    content=yaml.safe_dump(_minimal_scoring_cfg(min_total_score=75.0), allow_unicode=True),
                    expected_hash=valid_hash,
                )
            )
        assert err.value.errno == errno.EIO
    assert live_yaml.read_text(encoding="utf-8") == valid_text
    assert bak_yaml.read_text(encoding="utf-8") == "ORIGINAL_BAK\n"


def test_r21_p1_settings_corrupt_ondisk_rejected_400_across_get_and_locked_update(tmp_path, monkeypatch):
    """R21 P1: malformed/non-JSON-safe on-disk scoring.yaml (including extra fields with surrogates/.nan/.inf/!!binary/cycles or invalid UTF-8) returns HTTP 400 on GET & locked_scoring_yaml_update before mutator runs, preserving .yaml & .bak."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    live_yaml = cfg_dir / "scoring.yaml"
    bak_yaml = cfg_dir / "scoring.yaml.bak"

    valid_cfg = _minimal_scoring_cfg()
    valid_text = yaml.safe_dump(valid_cfg, allow_unicode=True)
    bak_bytes = b"ORIGINAL_BAK\n"

    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(tmp_path))

    app = FastAPI()
    app.include_router(settings_api.router, prefix="/api")
    app.dependency_overrides[settings_api.require_admin_token] = lambda: None
    client = TestClient(app)

    bad_texts = [
        valid_text + "as_of: !!timestamp invalid\n",
        valid_text + "as_of: 2026-02-30\n",
        valid_text + 'extra_note: "\\uD800"\n',
        valid_text + "extra_nan: .nan\n",
        valid_text + "extra_inf: .inf\n",
        valid_text + "extra_bin: !!binary R0lGODlh\n",
        valid_text + "extra_cycle: &a [*a]\n",
        "{}\n",
        "# comment only\n",
        "- item\n",
    ]
    for bad_txt in bad_texts:
        raw_bytes = bad_txt.encode("utf-8")
        live_yaml.write_bytes(raw_bytes)
        bak_yaml.write_bytes(bak_bytes)
        cur_hash = settings_api._scoring_yaml_hash(bad_txt)

        r_pb = client.get("/api/settings/pb-anchors")
        assert r_pb.status_code == 400, f"pb-anchors expected 400 for {bad_txt!r}, got {r_pb.status_code}: {r_pb.text}"

        r_sc = client.get("/api/settings/scoring-config")
        assert r_sc.status_code == 400, f"scoring-config expected 400 for {bad_txt!r}, got {r_sc.status_code}: {r_sc.text}"

        mutator_calls = 0

        def _cleanup_mutator(cfg_dict):
            nonlocal mutator_calls
            mutator_calls += 1
            for k in list(cfg_dict.keys()):
                if k.startswith("extra_") or k == "as_of":
                    cfg_dict.pop(k, None)

        with pytest.raises(HTTPException) as exc_info:
            settings_api.locked_scoring_yaml_update(_cleanup_mutator, expected_hash=cur_hash)
        assert exc_info.value.status_code == 400
        assert mutator_calls == 0, "mutator MUST NOT run on corrupt/invalid on-disk scoring.yaml"
        assert live_yaml.read_bytes() == raw_bytes
        assert bak_yaml.read_bytes() == bak_bytes

    # Invalid raw UTF-8 bytes on disk -> GET rules / GET pb-anchors / GET scoring-config / locked update all return 400
    bad_utf8 = b"\xff\xfeinvalid"
    live_yaml.write_bytes(bad_utf8)
    bak_yaml.write_bytes(bak_bytes)
    assert client.get("/api/settings/scoring-rules").status_code == 400
    assert client.get("/api/settings/pb-anchors").status_code == 400
    assert client.get("/api/settings/scoring-config").status_code == 400
    with pytest.raises(HTTPException) as utf_err:
        settings_api.locked_scoring_yaml_update(lambda c: None, expected_hash="deadbeefdeadbeef")
    assert utf_err.value.status_code == 400
    assert live_yaml.read_bytes() == bad_utf8
    assert bak_yaml.read_bytes() == bak_bytes


def test_r22_p1_settings_validates_ondisk_before_hash_conflict_and_pending_recovery(tmp_path, monkeypatch):
    """R22 P1: on-disk malformed scoring.yaml returns 400 BEFORE optimistic-hash 409 check and BEFORE .bak.pending overwrites .bak across GETs & locked update."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    live_yaml = cfg_dir / "scoring.yaml"
    bak_yaml = cfg_dir / "scoring.yaml.bak"
    pend_yaml = cfg_dir / "scoring.yaml.bak.pending"

    valid_cfg = _minimal_scoring_cfg()
    valid_text = yaml.safe_dump(valid_cfg, allow_unicode=True)
    valid_hash = settings_api._scoring_yaml_hash(valid_text)
    orig_bak = b"ORIGINAL_BAK\n"

    monkeypatch.setattr(settings_api, "PROJECT_ROOT", str(tmp_path))

    app = FastAPI()
    app.include_router(settings_api.router, prefix="/api")
    app.dependency_overrides[settings_api.require_admin_token] = lambda: None
    client = TestClient(app)

    bad_texts = [
        valid_text + "as_of: !!timestamp invalid\n",
        valid_text + "as_of: 2026-02-30\n",
        valid_text + 'extra_note: "\\uD800"\n',
        valid_text + "extra_nan: .nan\n",
        valid_text + "extra_inf: .inf\n",
        valid_text + "extra_bin: !!binary R0lGODlh\n",
        valid_text + "extra_cycle: &a [*a]\n",
        "positives: []\n",
    ]
    for bad_txt in bad_texts:
        raw_bytes = bad_txt.encode("utf-8")
        live_yaml.write_bytes(raw_bytes)
        bak_yaml.write_bytes(orig_bak)
        corrupt_hash = settings_api._scoring_yaml_hash(bad_txt)
        pend_payload = json.dumps(
            {
                "prev_content": "SHOULD_NOT_OVERWRITE_BAK\n",
                "expected_live_sha256": hashlib.sha256(
                    settings_api._normalize_yaml_newlines(bad_txt).encode("utf-8")
                ).hexdigest(),
            },
            ensure_ascii=False,
        )
        pend_yaml.write_text(pend_payload, encoding="utf-8")

        mutator_calls = 0

        def _cleanup_mutator(cfg_dict):
            nonlocal mutator_calls
            mutator_calls += 1
            for k in list(cfg_dict.keys()):
                if k.startswith("extra_") or k == "as_of":
                    cfg_dict.pop(k, None)

        # Previous valid expected_hash MUST return 400 (NOT 409) and NOT trigger .bak.pending recovery
        with pytest.raises(HTTPException) as err_prev:
            settings_api.locked_scoring_yaml_update(_cleanup_mutator, expected_hash=valid_hash)
        assert err_prev.value.status_code == 400
        assert mutator_calls == 0
        assert bak_yaml.read_bytes() == orig_bak
        assert pend_yaml.read_text(encoding="utf-8") == pend_payload

        # Matching corrupt expected_hash ALSO returns 400 without mutator or overwriting .bak
        with pytest.raises(HTTPException) as err_cur:
            settings_api.locked_scoring_yaml_update(_cleanup_mutator, expected_hash=corrupt_hash)
        assert err_cur.value.status_code == 400
        assert mutator_calls == 0
        assert bak_yaml.read_bytes() == orig_bak
        assert pend_yaml.read_text(encoding="utf-8") == pend_payload

        # GET /pb-anchors & GET /scoring-config return 400 WITHOUT overwriting .bak
        assert client.get("/api/settings/pb-anchors").status_code == 400
        assert client.get("/api/settings/scoring-config").status_code == 400
        assert bak_yaml.read_bytes() == orig_bak
        assert pend_yaml.read_text(encoding="utf-8") == pend_payload

        # GET /scoring-rules still returns raw text for repair WITHOUT overwriting .bak
        r_raw = client.get("/api/settings/scoring-rules")
        assert r_raw.status_code == 200
        assert r_raw.json()["content"] == bad_txt
        assert bak_yaml.read_bytes() == orig_bak
        assert pend_yaml.read_text(encoding="utf-8") == pend_payload
        assert live_yaml.read_bytes() == raw_bytes

    # Control: valid scoring.yaml with stale hash STILL returns 409
    pend_yaml.unlink()
    live_yaml.write_text(valid_text, encoding="utf-8")
    bak_yaml.write_bytes(orig_bak)
    with pytest.raises(HTTPException) as err_stale:
        settings_api.locked_scoring_yaml_update(lambda c: None, expected_hash="0000000000000000")
    assert err_stale.value.status_code == 409
    assert bak_yaml.read_bytes() == orig_bak
