# -*- coding: utf-8 -*-
"""估值选股全链路 P0 + P1 回归测试。"""
import sqlite3
import pandas as pd
import pytest
import yaml
from fastapi import HTTPException

from scripts.etl import etl_financials
from scripts.etl import make_market_enriched_from_db as enriched
from scripts.scoring.scoring import resolve_industry_anchor, run_scoring
from web.backend.api import stock_pool


def _init_user_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE stock_pool (
            ts_code TEXT PRIMARY KEY,
            name TEXT,
            industry TEXT,
            pb REAL,
            pe REAL,
            anchor_pb REAL,
            anchor_pe REAL,
            score REAL,
            pb_score REAL,
            pe_score REAL,
            dist_score REAL,
            updated_at TEXT
        );
        CREATE TABLE risk_flags (
            ts_code TEXT PRIMARY KEY,
            name TEXT,
            industry TEXT,
            debt_ratio_pct REAL,
            industry_debt_median REAL,
            ok_debt INTEGER DEFAULT 1,
            goodwill_intangibles_pct REAL,
            ok_goodwill INTEGER DEFAULT 1,
            controller_pledge_pct REAL,
            ok_pledge INTEGER DEFAULT 1,
            is_st INTEGER DEFAULT 0,
            has_major_event INTEGER DEFAULT 0,
            risk_level TEXT DEFAULT 'low',
            negative_count INTEGER DEFAULT 0,
            updated_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def test_negative_pb_is_ignored_and_not_scored_100(tmp_path):
    db_path = tmp_path / "user.db"
    _init_user_db(db_path)

    cfg = {
        "positives": {
            "weights": {"pb": 0.4, "pe_ttm": 0.4, "distance_from_1y_low": 0.2},
            "pb": {
                "field": "pb",
                "direction": "lower_better",
                "anchor_default": 1.0,
                "tiers_mode": "additive",
                "tiers": [{"delta": 0.0, "score": 100}, {"else": 25}],
            },
            "pe_ttm": {
                "field": "pe_ttm",
                "direction": "lower_better",
                "ignore_if_le_zero": True,
                "anchor_default": 8.0,
                "tiers_mode": "additive",
                "tiers": [{"delta": 0, "score": 100}, {"else": 25}],
            },
            "distance_from_1y_low": {
                "field": "rise_from_1y_low_pct",
                "buckets": [{"max": 3, "score": 100}, {"else": 25}],
            },
        },
        "outputs": {"min_total_score": 70},
    }
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    base_path = tmp_path / "base.csv"
    pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ"],
            "name": ["负净资产股", "正常低估股"],
            "tdx_l1": ["银行", "银行"],
            "tdx_l2": ["全国性银行", "全国性银行"],
            "anchor_industry": ["全国性银行", "全国性银行"],
        }
    ).to_csv(base_path, index=False)

    enriched_path = tmp_path / "enriched.csv"
    pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ"],
            "pb": [-0.5, 0.8],
            "pe_ttm": [5.0, 5.0],
            "rise_from_1y_low_pct": [1.0, 1.0],
        }
    ).to_csv(enriched_path, index=False)

    res = run_scoring(str(cfg_path), str(base_path), str(enriched_path), str(db_path), write_csv=False)
    assert [r["ts_code"] for r in res["data"]] == ["000002.SZ"]


def test_anchor_resolution_uses_aliases_and_l1_fallback_and_persists_anchor_pe(tmp_path):
    row = {"anchor_industry": "煤炭开采", "tdx_l2": "动力煤", "tdx_l1": "煤炭"}
    assert resolve_industry_anchor(row, "anchor_industry", {"煤炭": 5}, {}, 8.0) == 5.0

    row_alias = {"anchor_industry": "住宅开发", "tdx_l2": "住宅开发", "tdx_l1": "房地产"}
    assert (
        resolve_industry_anchor(
            row_alias,
            "anchor_industry",
            {"房地产开发": 6},
            {"住宅开发": "房地产开发"},
            8.0,
        )
        == 6.0
    )

    db_path = tmp_path / "user.db"
    _init_user_db(db_path)

    cfg = {
        "positives": {
            "weights": {"pb": 0.4, "pe_ttm": 0.4, "distance_from_1y_low": 0.2},
            "pb": {
                "field": "pb",
                "industry_field_for_anchor": "anchor_industry",
                "anchor_default": 1.0,
                "tiers_mode": "additive",
                "tiers": [{"delta": 0.0, "score": 100}, {"else": 25}],
                "anchors_by_industry": {"煤炭开采": 0.5},
            },
            "pe_ttm": {
                "field": "pe_ttm",
                "industry_field_for_anchor": "anchor_industry",
                "anchor_default": 8.0,
                "tiers_mode": "additive",
                "tiers": [{"delta": 0, "score": 100}, {"else": 25}],
                "anchors_by_industry": {"煤炭": 5},
            },
            "distance_from_1y_low": {
                "field": "rise_from_1y_low_pct",
                "buckets": [{"max": 3, "score": 100}, {"else": 25}],
            },
        },
        "outputs": {"min_total_score": 70},
    }
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    base_path = tmp_path / "base.csv"
    pd.DataFrame(
        {
            "ts_code": ["601088.SH"],
            "name": ["中国神华"],
            "tdx_l1": ["煤炭"],
            "tdx_l2": ["动力煤"],
            "anchor_industry": ["煤炭开采"],
        }
    ).to_csv(base_path, index=False)

    enriched_path = tmp_path / "enriched.csv"
    pd.DataFrame(
        {
            "ts_code": ["601088.SH"],
            "pb": [0.5],
            "pe_ttm": [5.0],
            "rise_from_1y_low_pct": [1.0],
        }
    ).to_csv(enriched_path, index=False)

    res = run_scoring(str(cfg_path), str(base_path), str(enriched_path), str(db_path), write_csv=False)
    assert len(res["data"]) == 1
    assert res["data"][0]["anchor_pb"] == 0.5
    assert res["data"][0]["anchor_pe"] == 5.0

    conn = sqlite3.connect(db_path)
    saved = conn.execute("SELECT anchor_pb, anchor_pe FROM stock_pool WHERE ts_code='601088.SH'").fetchone()
    conn.close()
    assert saved == (0.5, 5.0)


def test_run_scoring_reads_risk_flags_from_db(tmp_path):
    db_path = tmp_path / "user.db"
    _init_user_db(db_path)

    conn = sqlite3.connect(db_path)
    conn.executemany(
        """
        INSERT INTO risk_flags (
            ts_code, name, industry, debt_ratio_pct, industry_debt_median,
            ok_debt, goodwill_intangibles_pct, ok_goodwill, controller_pledge_pct,
            ok_pledge, is_st, has_major_event, risk_level, negative_count, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-11-22 10:00:00')
        """,
        [
            ("000001.SZ", "安全股", "银行", 40.0, 60.0, 1, 5.0, 1, 5.0, 1, 0, 0, "low", 0),
            ("000002.SZ", "高商誉股", "银行", 40.0, 60.0, 1, 45.0, 0, 5.0, 1, 0, 0, "medium", 1),
            ("000003.SZ", "高负债股", "银行", 80.0, 60.0, 0, 5.0, 1, 5.0, 1, 0, 0, "medium", 1),
            ("000004.SZ", "重大事件股", "银行", 40.0, 60.0, 1, 5.0, 1, 5.0, 1, 0, 1, "high", 0),
        ],
    )
    conn.commit()
    conn.close()

    cfg = {
        "positives": {
            "weights": {"pb": 0.4, "pe_ttm": 0.4, "distance_from_1y_low": 0.2},
            "pb": {"field": "pb", "anchor_default": 1.0, "tiers": [{"delta": 0, "score": 100}, {"else": 25}]},
            "pe_ttm": {"field": "pe_ttm", "anchor_default": 8.0, "tiers": [{"delta": 0, "score": 100}, {"else": 25}]},
            "distance_from_1y_low": {"field": "rise_from_1y_low_pct", "buckets": [{"max": 3, "score": 100}, {"else": 25}]},
        },
        "negatives": {
            "treat_missing_as_pass": True,
            "debt_ratio": {"source_file": "risk_basics.csv", "field_pct": "debt_ratio_pct", "by_industry_field": "tdx_l1"},
            "goodwill_intangibles": {"field_pct": "goodwill_intangibles_pct", "max_pct": 30},
            "controller_pledge": {"field_pct": "controller_pledge_pct", "max_pct": 30},
        },
        "major_events": {"source_file": "risk_basics.csv", "st_flag_field": "st_flag", "major_flag_field": "major_event_flag"},
        "outputs": {"min_total_score": 70},
    }
    cfg_path = tmp_path / "scoring.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")

    base_path = tmp_path / "base.csv"
    # 包含一只未在 risk_flags 中的 000005.SZ，制造左连接 NaN 使 major_event_flag 转为 float(1.0)
    pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"],
            "name": ["安全股", "高商誉股", "高负债股", "重大事件股", "未扫描股"],
            "tdx_l1": ["银行", "银行", "银行", "银行", "银行"],
            "anchor_industry": ["全国性银行"] * 5,
        }
    ).to_csv(base_path, index=False)

    enriched_path = tmp_path / "enriched.csv"
    pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"],
            "pb": [0.5] * 5,
            "pe_ttm": [5.0] * 5,
            "rise_from_1y_low_pct": [1.0] * 5,
        }
    ).to_csv(enriched_path, index=False)

    res = run_scoring(str(cfg_path), str(base_path), str(enriched_path), str(db_path), write_csv=False)
    assert res["risk_source"] == "risk_flags"
    assert {r["ts_code"] for r in res["data"]} == {"000001.SZ", "000005.SZ"}


def test_pool_only_risk_scan_preserves_other_risk_flags(tmp_path):
    db_path = tmp_path / "user.db"
    _init_user_db(db_path)

    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO stock_pool (ts_code, name, score) VALUES ('000001.SZ', '平安银行', 90)")
    conn.execute(
        """
        INSERT INTO risk_flags (ts_code, name, industry, risk_level, negative_count, updated_at)
        VALUES ('600519.SH', '贵州茅台', '白酒', 'low', 0, '2026-11-20 10:00:00')
        """
    )
    conn.commit()
    conn.close()

    base_path = tmp_path / "base.csv"
    pd.DataFrame(
        {
            "ts_code": ["000001.SZ", "600519.SH"],
            "name": ["平安银行", "贵州茅台"],
            "tdx_l1": ["银行", "食品饮料"],
        }
    ).to_csv(base_path, index=False)

    etl_financials.run_etl(
        base_path=str(base_path),
        user_db_path=str(db_path),
        source="offline",
        pool_only=True,
    )

    conn = sqlite3.connect(db_path)
    codes = {row[0] for row in conn.execute("SELECT ts_code FROM risk_flags").fetchall()}
    conn.close()
    assert codes == {"000001.SZ", "600519.SH"}


def test_pool_only_risk_scan_empty_pool_does_not_keyerror(tmp_path):
    db_path = tmp_path / "user.db"
    _init_user_db(db_path)

    base_path = tmp_path / "base.csv"
    pd.DataFrame(
        {
            "ts_code": ["000001.SZ"],
            "name": ["平安银行"],
            "tdx_l1": ["银行"],
        }
    ).to_csv(base_path, index=False)

    res = etl_financials.run_etl(
        base_path=str(base_path),
        user_db_path=str(db_path),
        source="offline",
        pool_only=True,
    )
    assert res["total"] == 0
    assert "优选池为空" in res.get("message", "")


def test_load_price_metrics_from_db_batch():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE daily_price (
            ts_code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL,
            PRIMARY KEY (ts_code, trade_date)
        );
        INSERT INTO daily_price VALUES
            ('000001.SZ', '2025-04-16', 10, 10, 5, 10, 0, 0),
            ('000001.SZ', '2025-04-17', 10, 10, 6, 11, 0, 0),
            ('000001.SZ', '2026-04-16', 12, 12, 7, 12, 0, 0);
        """
    )
    metrics = enriched.load_price_metrics_from_db(
        conn,
        ts_codes=["000001.SZ", "999999.SZ"],
        low_window_start="2025-04-17",
        yearly_start="2025-04-16",
    )
    conn.close()

    m1 = metrics["000001.SZ"]
    assert m1["latest"] == 12.0
    assert m1["low_252d"] == 6.0
    assert m1["low_252d_date"] == "2025-04-17"
    assert m1["close_252d"] == 11.0
    assert m1["close_1y"] == 10.0
    assert metrics["999999.SZ"]["latest"] is None


def test_scan_stock_pool_rejects_concurrent_run():
    assert stock_pool._SCAN_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(HTTPException) as exc:
            stock_pool.scan_stock_pool()
        assert exc.value.status_code == 409
    finally:
        stock_pool._SCAN_LOCK.release()


def test_rshy_three_layer_dict_merge_and_unknown_and_changes(tmp_path):
    import json
    import sys
    from pathlib import Path
    # 兼容 worktree 未初始化 pytdx3 子模块的环境
    pytdx_main = Path(__file__).resolve().parents[2] / "pytdx3"
    if pytdx_main.exists() and str(pytdx_main) not in sys.path:
        sys.path.insert(0, str(pytdx_main))
    from scripts.etl import sync_industry_pytdx3 as sync_mod

    builtin = tmp_path / "builtin.json"
    builtin.write_text(
        json.dumps({"l1": {"X50": "银行"}, "l2": {"X5001": "全国性银行"}, "l3": {"X500102": "股份制银行"}}),
        encoding="utf-8",
    )
    overrides = tmp_path / "overrides.json"
    overrides.write_text(
        json.dumps({"l1": {}, "l2": {}, "l3": {"X500102": "股份制银行(覆盖)", "X500109": "新银行子类"}}),
        encoding="utf-8",
    )
    incon = tmp_path / "incon.dat"
    incon.write_bytes("#TDXRSHY\nX50|银行(incon)\n######\n".encode("gbk"))

    l1, l2, l3, sources = sync_mod.load_merged_rshy_maps(
        incon_path=str(incon),
        overrides_path=str(overrides),
        builtin_path=str(builtin),
    )
    assert sources == ["builtin", "overrides", "incon.dat"]
    assert l1["X50"] == "银行(incon)"
    assert l3["X500102"] == "股份制银行(覆盖)"
    assert l3["X500109"] == "新银行子类"

    # 未知 X 编码检测
    df_res = pd.DataFrame(
        [
            {"ts_code": "000001.SZ", "name": "平安银行", "tdx_code": "X500102"},
            {"ts_code": "688001.SH", "name": "新科技股", "tdx_code": "X500199"},
        ]
    )
    unknowns = sync_mod.detect_unknown_x_codes(df_res, l1, l2, l3)
    assert len(unknowns) == 1
    assert unknowns[0]["code"] == "X500199"
    assert unknowns[0]["level"] == "l3"
    assert unknowns[0]["parent_l1"] == "银行(incon)"
    assert unknowns[0]["parent_l2"] == "全国性银行"
    assert unknowns[0]["stock_count"] == 1

    # 个股行业变更检测
    old_csv = tmp_path / "old.csv"
    pd.DataFrame(
        [
            {"ts_code": "000001.SZ", "name": "平安银行", "tdx_l1": "银行", "tdx_l2": "全国性银行", "tdx_l3": "股份制银行"},
            {"ts_code": "000002.SZ", "name": "转型股", "tdx_l1": "房地产", "tdx_l2": "房地产开发", "tdx_l3": "住宅开发"},
        ]
    ).to_csv(old_csv, index=False)
    df_new = pd.DataFrame(
        [
            {"ts_code": "000001.SZ", "name": "平安银行", "tdx_l1": "银行", "tdx_l2": "全国性银行", "tdx_l3": "股份制银行"},
            {"ts_code": "000002.SZ", "name": "转型股", "tdx_l1": "电力设备", "tdx_l2": "电池", "tdx_l3": "锂电池"},
            {"ts_code": "688999.SH", "name": "新上市", "tdx_l1": "电子", "tdx_l2": "半导体", "tdx_l3": "半导体制造"},
        ]
    )
    diff = sync_mod.detect_industry_changes(df_new, str(old_csv))
    assert diff["added_count"] == 1
    assert diff["changed_count"] == 1
    assert diff["changes"][0]["ts_code"] == "000002.SZ"
    assert diff["changes"][0]["old_l2"] == "房地产开发"
    assert diff["changes"][0]["new_l2"] == "电池"


def test_confirm_unknown_industry_codes_api(tmp_path, monkeypatch):
    import json
    from web.backend.api import system

    overrides_path = tmp_path / "tdx_rshy_overrides.json"
    report_path = tmp_path / "industry_sync_report.json"
    report_path.write_text(
        json.dumps({"unknown_codes": [{"code": "X500199", "level": "l3", "stock_count": 2}]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(system, "_get_rshy_overrides_path", lambda: str(overrides_path))
    monkeypatch.setattr(system, "_get_industry_sync_report_path", lambda: str(report_path))

    res = system.confirm_unknown_industry_codes({"mappings": [{"code": "X500199", "name": "数字银行"}]})
    assert res["status"] == "success"
    assert res["confirmed_count"] == 1
    assert res["remaining_unknown_count"] == 0

    saved_overrides = json.loads(overrides_path.read_text(encoding="utf-8"))
    assert saved_overrides["l3"]["X500199"] == "数字银行"
    saved_report = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved_report["unknown_codes"] == []

    with pytest.raises(HTTPException) as exc:
        system.confirm_unknown_industry_codes({"mappings": [{"code": "INVALID", "name": "测试"}]})
    assert exc.value.status_code == 400
