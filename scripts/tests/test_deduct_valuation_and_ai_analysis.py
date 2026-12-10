"""Tests for deduct PE_TTM valuation enrichment and canonical ai_analysis queries."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sqlite3
import struct
import zipfile

from scripts.etl.tdx_sync.formats import parse_financial
from web.backend.api import ai_analysis
from web.backend.services import deduct_valuation


def _build_gpcw_zip(
    path: Path,
    period_yyyymmdd: str,
    entries: list[tuple[str, dict[int, float]]],
) -> Path:
    width = 320 * 4
    count = len(entries)
    blob = bytearray(struct.pack("<hIHIII", 1, int(period_yyyymmdd), count, 0, width, 0))
    for idx, (code, _) in enumerate(entries):
        blob.extend(struct.pack("<6scI", code.encode("ascii"), b"\0", 20 + 11 * count + idx * width))
    for _, fields in entries:
        values = [0.0] * 320
        for field_no, val in fields.items():
            values[field_no - 1] = val
        blob.extend(struct.pack("<320f", *values))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"gpcw{period_yyyymmdd}.dat", blob)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())
    return path


class _ConnCtx:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        return False


def test_parse_financial_extracts_deduct_profit_fields(tmp_path):
    zp = _build_gpcw_zip(
        tmp_path / "gpcw20260930.zip",
        "20260930",
        [
            (
                "600841",
                {
                    4: 4.668,
                    96: 1.0e8,
                    206: 0.96e8,
                    238: 13.88e8,
                    308: 332197.0,
                    309: -25000.0,
                    314: 261029,
                },
            )
        ],
    )
    rows, _ = parse_financial(zp, "20260930")
    assert len(rows) == 1
    assert rows[0]["deduct_profit_ytd"] == 0.96e8
    assert rows[0]["deduct_profit_ttm"] == -2.5e8
    assert "deduct_profit_ttm_wanyuan" not in rows[0]


def test_load_deduct_metrics_records_flags_and_boundaries():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE market_valuation (
            ts_code TEXT, trade_date TEXT, close REAL, pe_status TEXT, details TEXT
        );
        CREATE TABLE records (
            source TEXT, source_key TEXT, record_key TEXT, ts_code TEXT, effective_date TEXT, payload TEXT
        );
        """
    )
    mv_rows = [
        # Normal: deduct/parent = 80%
        ("000001.SZ", "2026-12-09", 10.0, "verified", {"period_end": "2026-09-30", "parent_profit_ttm": 1000.0, "total_market_cap": 8000.0}),
        # Boundary exact 50.0%: NOT flagged
        ("000002.SZ", "2026-12-09", 10.0, "verified", {"period_end": "2026-09-30", "parent_profit_ttm": 1000.0, "total_market_cap": 8000.0}),
        # Boundary 49.96% (rounds to 50.0%): MUST still be flagged low_ratio
        ("000003.SZ", "2026-12-09", 10.0, "verified", {"period_end": "2026-09-30", "parent_profit_ttm": 1000.0, "total_market_cap": 4996.0}),
        # Negative deduct TTM: loss
        ("600841.SH", "2026-12-09", 4.63, "verified", {"period_end": "2026-09-30", "parent_profit_ttm": 3322.0, "total_market_cap": 6426.0}),
        # Exact zero deduct TTM with prior quarters summing to 0: loss
        ("600005.SH", "2026-12-09", 5.0, "verified", {"period_end": "2026-09-30", "parent_profit_ttm": 500.0, "total_market_cap": 5000.0}),
        # Newly listed FN309 == 0.0 sentinel with missing prior quarters: omitted (not false loss)
        ("001232.SZ", "2026-12-09", 20.0, "verified", {"period_end": "2026-09-30", "parent_profit_ttm": 2200.0, "total_market_cap": 20000.0}),
    ]
    for ts, day, close, status, det in mv_rows:
        conn.execute("INSERT INTO market_valuation VALUES (?,?,?,?,?)", (ts, day, close, status, json.dumps(det)))

    rec_rows = [
        ("20260930", "000001.SZ", {"parent_profit_ytd": 700.0, "deduct_profit_ytd": 600.0, "deduct_profit_ttm": 800.0}),
        ("20260930", "000002.SZ", {"parent_profit_ytd": 700.0, "deduct_profit_ytd": 400.0, "deduct_profit_ttm": 500.0}),
        ("20260930", "000003.SZ", {"parent_profit_ytd": 700.0, "deduct_profit_ytd": 400.0, "deduct_profit_ttm": 499.6}),
        ("20260930", "600841.SH", {"parent_profit_ytd": 100.0, "deduct_profit_ytd": 96.0, "deduct_profit_ttm": -250.0}),
        ("20260930", "600005.SH", {"parent_profit_ytd": 300.0, "deduct_profit_ytd": 100.0, "deduct_profit_ttm": 0.0}),
        ("20251231", "600005.SH", {"parent_profit_ytd": 400.0, "deduct_profit_ytd": 50.0, "deduct_profit_ttm": 50.0}),
        ("20250930", "600005.SH", {"parent_profit_ytd": 200.0, "deduct_profit_ytd": 150.0, "deduct_profit_ttm": 150.0}),
        ("20260930", "001232.SZ", {"parent_profit_ytd": 1800.0, "deduct_profit_ytd": 1790.0, "deduct_profit_ttm": 0.0}),
    ]
    for sk, ts, payload in rec_rows:
        conn.execute(
            "INSERT INTO records VALUES ('financial', ?, ?, ?, '2026-10-30', ?)",
            (sk, ts, ts, json.dumps(payload)),
        )

    codes = [r[0] for r in mv_rows]
    res = deduct_valuation.load_deduct_metrics(conn, codes, valuation_dates={c: "2026-12-09" for c in codes})

    assert res["000001.SZ"]["pe_deduct_ttm"] == 10.0
    assert res["000001.SZ"]["deduct_profit_flag"] is None
    assert res["000002.SZ"]["pe_deduct_ttm"] == 16.0
    assert res["000002.SZ"]["deduct_profit_flag"] is None
    assert res["000003.SZ"]["pe_deduct_ttm"] == 10.0
    assert res["000003.SZ"]["deduct_profit_flag"] == "low_ratio"
    assert res["000003.SZ"]["deduct_profit_ratio_exact"] < 0.5
    assert res["600841.SH"]["pe_deduct_ttm"] is None
    assert res["600841.SH"]["deduct_is_loss"] is True
    assert res["600841.SH"]["deduct_profit_flag"] == "loss"
    assert res["600005.SH"]["pe_deduct_ttm"] is None
    assert res["600005.SH"]["deduct_is_loss"] is True
    assert res["600005.SH"]["deduct_profit_ttm"] == 0.0
    assert res["600005.SH"]["deduct_profit_flag"] == "loss"
    assert "001232.SZ" not in res
    conn.close()


def test_load_deduct_metrics_tdx_zip_fallback_and_traversal_guard(tmp_path):
    data_dir = tmp_path / "data 目录"
    tdx_root = data_dir / "tdx_local"
    outside_zip = _build_gpcw_zip(
        tmp_path / "evil.zip",
        "20260930",
        [("600841", {96: 1e8, 206: 1e8, 308: 10000.0, 309: 99999.0, 314: 261029})],
    )
    assert outside_zip.is_file()

    # Valid fallback zip inside raw/financial/20260930, pinned by imports.sha256
    valid_zip = _build_gpcw_zip(
        tdx_root / "raw" / "financial" / "20260930" / "pkg.zip",
        "20260930",
        [("000672", {96: 33.12e8, 206: 1.51e8, 308: 342100.0, 309: 11000.0, 314: 261029})],
    )
    valid_sha = hashlib.sha256(valid_zip.read_bytes()).hexdigest()
    # catalog.sqlite attempting path traversal must be ignored in favor of raw/financial inside tdx_root
    cat = sqlite3.connect(tdx_root / "catalog.sqlite")
    cat.executescript(
        """
        CREATE TABLE current_downloads (source TEXT, source_key TEXT, sha256 TEXT);
        CREATE TABLE downloads (source TEXT, source_key TEXT, sha256 TEXT, local_path TEXT);
        """
    )
    cat.execute("INSERT INTO current_downloads VALUES ('financial', '20260930', ?)", (valid_sha,))
    cat.execute("INSERT INTO downloads VALUES ('financial', '20260930', ?, '../../evil.zip')", (valid_sha,))
    cat.commit()
    cat.close()

    mdb = data_dir / "market.db"
    conn = sqlite3.connect(mdb)
    conn.executescript(
        """
        CREATE TABLE market_valuation (ts_code TEXT, trade_date TEXT, pe_status TEXT, details TEXT);
        CREATE TABLE imports (source TEXT, source_key TEXT, sha256 TEXT);
        """
    )
    conn.execute("INSERT INTO imports VALUES ('financial', '20260930', ?)", (valid_sha,))
    conn.execute(
        "INSERT INTO market_valuation VALUES (?,?,?,?)",
        (
            "000672.SZ",
            "2026-12-09",
            "verified",
            json.dumps({"period_end": "2026-09-30", "parent_profit_ttm": 34.21e8, "total_market_cap": 117.48e8}),
        ),
    )
    conn.commit()

    # Also covers undated market_valuation query without a `close` column
    res = deduct_valuation.load_deduct_metrics(conn, ["000672.SZ", "600841.SH"])
    conn.close()

    assert "600841.SH" not in res
    assert res["000672.SZ"]["pe_deduct_ttm"] == 106.8
    assert res["000672.SZ"]["deduct_profit_flag"] == "low_ratio"
    assert res["000672.SZ"]["deduct_period_end"] == "2026-09-30"


def test_ai_analysis_prefers_canonical_tables_over_stale_legacy(monkeypatch):
    user_conn = sqlite3.connect(":memory:")
    user_conn.row_factory = sqlite3.Row
    user_conn.executescript(
        """
        CREATE TABLE risk_flags (ts_code TEXT, industry TEXT, risk_level TEXT);
        CREATE TABLE stock_pool (ts_code TEXT, industry TEXT, pb REAL, pe REAL, score REAL);
        INSERT INTO stock_pool VALUES
            ('600841.SH', '汽车零部件', 0.99, 1.93, 95),
            ('600777.SH', '化工', 0.80, 12.34, 75);
        """
    )

    market_conn = sqlite3.connect(":memory:")
    market_conn.row_factory = sqlite3.Row
    market_conn.executescript(
        """
        CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, close REAL);
        CREATE TABLE daily_valuation (ts_code TEXT, trade_date TEXT, pb REAL, pe_ttm REAL);
        CREATE TABLE fin_indicators_q (ts_code TEXT, period_end TEXT, bvps REAL, eps_ttm REAL);
        CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL);
        CREATE TABLE market_valuation (
            ts_code TEXT, trade_date TEXT, close REAL, pb REAL, pe_ttm REAL,
            pb_status TEXT, pe_status TEXT, details TEXT
        );
        CREATE TABLE tdx_financial_history (
            ts_code TEXT, period_end TEXT, bvps REAL, parent_profit REAL, report_shares REAL
        );
        INSERT INTO daily_price VALUES ('600841.SH', '2026-10-28', 5.30);
        INSERT INTO daily_valuation VALUES ('600841.SH', '2026-10-28', 2.33, NULL);
        INSERT INTO fin_indicators_q VALUES ('600841.SH', '2025-09-30', 2.28, -0.78);
        INSERT INTO market_raw_daily VALUES ('600841.SH', '2026-12-09', 4.63);
        INSERT INTO market_valuation VALUES (
            '600841.SH', '2026-12-09', 4.63, 0.99, 1.93, 'verified', 'verified',
            '{"period_end": "2026-09-30", "bvps": 4.67, "parent_profit_ttm": 3322000000.0, "capital": {"total_shares": 1387821700.0}}'
        );
        -- Canonical DB present, stock missing from market_valuation, must compute from tdx_financial_history and never fall back to fin_indicators_q/daily_valuation
        INSERT INTO daily_valuation VALUES ('600999.SH', '2026-10-28', 9.99, 88.0);
        INSERT INTO fin_indicators_q VALUES ('600999.SH', '2025-09-30', 1.11, 5.55);
        INSERT INTO tdx_financial_history VALUES
            ('600999.SH', '2026-09-30', 8.0, 200.0, 100.0),
            ('600999.SH', '2025-12-31', 7.5, -100.0, 100.0),
            ('600999.SH', '2025-09-30', 7.0, 300.0, 100.0);
        -- Loss stock in market_valuation must display 亏损 instead of stale stock_pool PE
        INSERT INTO market_valuation VALUES (
            '600777.SH', '2026-12-09', 4.0, 0.80, -5.0, 'verified', 'not_applicable',
            '{"period_end": "2026-09-30", "bvps": 5.0, "parent_profit_ttm": -80.0, "capital": {"total_shares": 100.0}}'
        );
        """
    )

    monkeypatch.setattr(ai_analysis, "get_db", lambda: _ConnCtx(user_conn))
    monkeypatch.setattr(ai_analysis, "get_market_db", lambda: _ConnCtx(market_conn))
    monkeypatch.setattr("web.backend.services.production_market.enabled", lambda: False)

    d1 = ai_analysis._fetch_db_data("600841.SH")
    assert d1["prices"][0]["close"] == 4.63
    assert d1["valuation"]["pb"] == 0.99
    assert d1["valuation"]["pe_ttm"] == 1.93
    assert d1["fin"]["bvps"] == 4.67
    assert round(d1["fin"]["eps_ttm"], 2) == 2.39
    p1 = ai_analysis._build_prompt("600841.SH", "动力新科", d1, [])
    assert "估值日期: 2026-12-09 | 财报期: 2026-09-30" in p1
    assert "- 每股收益(EPS_TTM): 2.39 元" in p1
    assert "-0.78" not in p1

    d2 = ai_analysis._fetch_db_data("600999.SH")
    assert d2["valuation"].get("pb") is None
    assert d2["valuation"].get("pe_is_loss") is True
    assert d2["fin"]["bvps"] == 8.0
    assert d2["fin"]["eps_ttm"] == -2.0
    p2 = ai_analysis._build_prompt("600999.SH", "测试股", d2, [])
    assert "PE_TTM(滚动市盈率): 亏损" in p2
    assert "9.99" not in p2 and "5.55" not in p2

    d3 = ai_analysis._fetch_db_data("600777.SH")
    p3 = ai_analysis._build_prompt("600777.SH", "亏损股", d3, [])
    assert "PE_TTM(滚动市盈率): 亏损" in p3
    assert "12.34" not in p3

    user_conn.close()
    market_conn.close()


def test_ai_analysis_annual_hist_and_no_old_fallback_on_empty_mv(monkeypatch):
    user_conn = sqlite3.connect(":memory:")
    user_conn.row_factory = sqlite3.Row
    user_conn.executescript(
        """
        CREATE TABLE risk_flags (ts_code TEXT);
        CREATE TABLE stock_pool (ts_code TEXT, pb REAL, pe REAL);
        INSERT INTO stock_pool VALUES ('600519.SH', 5.0, 20.0);
        """
    )
    market_conn = sqlite3.connect(":memory:")
    market_conn.row_factory = sqlite3.Row
    market_conn.executescript(
        """
        CREATE TABLE market_valuation (
            ts_code TEXT, trade_date TEXT, close REAL, pb REAL, pe_ttm REAL,
            pb_status TEXT, pe_status TEXT, details TEXT
        );
        CREATE TABLE tdx_financial_history (
            ts_code TEXT, period_end TEXT, bvps REAL, parent_profit REAL, report_shares REAL
        );
        INSERT INTO tdx_financial_history VALUES ('600519.SH', '2025-12-31', 200.0, 800.0, 10.0);
        """
    )
    monkeypatch.setattr(ai_analysis, "get_db", lambda: _ConnCtx(user_conn))
    monkeypatch.setattr(ai_analysis, "get_market_db", lambda: _ConnCtx(market_conn))
    monkeypatch.setattr("web.backend.services.production_market.enabled", lambda: False)

    data = ai_analysis._fetch_db_data("600519.SH")
    assert data["fin"] == {"bvps": 200.0, "eps_ttm": 80.0, "period_end": "2025-12-31"}
    prompt = ai_analysis._build_prompt("600519.SH", "测试年报", data, [])
    assert "- 财报期: 2025-12-31" in prompt
    assert "- PB(市净率): —" in prompt
    assert "- PE_TTM(滚动市盈率): —" in prompt
    user_conn.close()
    market_conn.close()


def test_stock_pool_enrich_includes_deduct_fields(monkeypatch):
    from web.backend.api import stock_pool

    user_conn = sqlite3.connect(":memory:")
    user_conn.row_factory = sqlite3.Row
    user_conn.executescript(
        """
        CREATE TABLE stock_pool (
            ts_code TEXT, name TEXT, industry TEXT, pb REAL, pe REAL,
            anchor_pb REAL, anchor_pe REAL, score REAL, pb_score REAL, pe_score REAL,
            dist_score REAL, valuation_date TEXT
        );
        INSERT INTO stock_pool VALUES
            ('600841.SH', '动力新科', '汽车零部件', 0.99, 1.93, 1.0, 8.0, 95, 100, 100, 75, '2026-12-09');
        """
    )
    market_conn = sqlite3.connect(":memory:")
    market_conn.row_factory = sqlite3.Row
    market_conn.executescript(
        """
        CREATE TABLE market_valuation (
            ts_code TEXT, trade_date TEXT, close REAL, pe_status TEXT, details TEXT
        );
        CREATE TABLE records (
            source TEXT, source_key TEXT, record_key TEXT, ts_code TEXT, effective_date TEXT, payload TEXT
        );
        INSERT INTO market_valuation VALUES (
            '600841.SH', '2026-12-09', 4.63, 'verified',
            '{"period_end": "2026-09-30", "parent_profit_ttm": 3322.0, "total_market_cap": 6426.0}'
        );
        INSERT INTO records VALUES (
            'financial', '20260930', '1', '600841.SH', '2026-10-29',
            '{"parent_profit_ytd": 100.0, "deduct_profit_ytd": 96.0, "deduct_profit_ttm": -250.0}'
        );
        """
    )
    monkeypatch.setattr(stock_pool, "get_db", lambda: _ConnCtx(user_conn))
    monkeypatch.setattr("web.backend.database.get_market_db", lambda: _ConnCtx(market_conn))
    monkeypatch.setattr("web.backend.services.production_market.enabled", lambda: True)
    monkeypatch.setattr("web.backend.services.production_market.reference_prices", lambda codes, **kw: {"600841.SH": {"latest": 4.63}})
    monkeypatch.setattr(stock_pool, "_STOCK_POOL_RESPONSE_CACHE", {"key": None, "value": None})

    rows = stock_pool.load_stock_pool(read_only=True)["data"]
    assert len(rows) == 1
    assert rows[0]["pe_deduct_ttm"] is None
    assert rows[0]["deduct_is_loss"] is True
    assert rows[0]["deduct_profit_flag"] == "loss"
    assert rows[0]["deduct_period_end"] == "2026-09-30"
    user_conn.close()
    market_conn.close()


def test_parse_financial_deduct_only_conflict_preserves_core_record(tmp_path):
    base = {4: 5.0, 96: 1.0e8, 206: 0.8e8, 238: 1.0e8, 308: 10000.0, 309: 8000.0, 314: 261029}
    alt = {**base, 206: 0.5e8, 309: 5000.0}
    zp = _build_gpcw_zip(tmp_path / "dup.zip", "20260930", [("600000", base), ("600000", alt)])
    rows, meta = parse_financial(zp, "20260930")
    assert len(rows) == 1
    assert rows[0]["parent_profit_ttm"] == 1.0e8
    assert rows[0]["deduct_profit_ytd"] is None
    assert rows[0]["deduct_profit_ttm"] is None
    issue_types = {i["type"] for i in meta["issues"]}
    assert "conflicting_financial_deduct" in issue_types
    assert "duplicate_financial_core_deduplicated" in issue_types
    assert "conflicting_financial_core" not in issue_types


def test_canonical_signature_mismatch_rejected_by_deduct_and_ai_analysis(monkeypatch, tmp_path):
    from web.backend.services import valuation_data

    user_conn = sqlite3.connect(":memory:")
    user_conn.row_factory = sqlite3.Row
    user_conn.executescript(
        """
        CREATE TABLE risk_flags (ts_code TEXT);
        CREATE TABLE stock_pool (ts_code TEXT, pb REAL, pe REAL);
        INSERT INTO stock_pool VALUES ('600000.SH', 1.0, 10.0);
        """
    )

    mdb = tmp_path / "market.db"
    conn = sqlite3.connect(mdb)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        valuation_data.SCHEMA
        + """
        CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL, PRIMARY KEY (ts_code, trade_date));
        CREATE TABLE records (
            source TEXT, source_key TEXT, record_key TEXT, ts_code TEXT, effective_date TEXT, payload TEXT,
            PRIMARY KEY (source, source_key, record_key)
        );
        CREATE TABLE imports (
            source TEXT, source_key TEXT, sha256 TEXT, imported_at TEXT, row_count INT, metadata TEXT, reader_version TEXT,
            PRIMARY KEY (source, source_key)
        );
        CREATE TABLE market_metadata (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    day = "2026-12-09"
    report_v1 = {
        "ts_code": "600000.SH",
        "period_end": "2026-09-30",
        "announce_date": "2026-10-29",
        "bvps": 10.0,
        "parent_profit_ytd": 80.0,
        "parent_profit_ttm": 100.0,
        "deduct_profit_ytd": 70.0,
        "deduct_profit_ttm": 80.0,
    }
    conn.execute("INSERT INTO market_raw_daily VALUES ('600000.SH', ?, 10.0)", (day,))
    conn.execute(
        "INSERT INTO records VALUES ('daily', '20261209', '600000.SH', '600000.SH', ?, '{\"status\":\"traded\"}')",
        (day,),
    )
    conn.execute(
        "INSERT INTO records VALUES ('financial', '20260930', '1', '600000.SH', '2026-10-29', ?)",
        (json.dumps(report_v1),),
    )
    conn.execute(
        "INSERT INTO imports VALUES ('financial', '20260930', 'sha_v1', '2026-10-30', 1, '{}', 'v1')"
    )
    snap = valuation_data.snapshot(conn, ["600000.SH"], day)
    sig = valuation_data.signature(snap, "600000.SH", day)
    details = {
        "period_end": "2026-09-30",
        "announce_date": "2026-10-29",
        "bvps": 10.0,
        "parent_profit_ttm": 100.0,
        "total_market_cap": 1000.0,
        "capital": {"total_shares": 100.0},
    }
    conn.execute(
        "INSERT INTO market_valuation VALUES ('600000.SH', ?, 10.0, 1.0, 10.0, 1.0, 10.0, 'verified', 'verified', ?, ?, '2026-12-09T16:00:00')",
        (day, sig, json.dumps(details)),
    )
    conn.commit()

    monkeypatch.setattr(ai_analysis, "get_db", lambda: _ConnCtx(user_conn))
    monkeypatch.setattr(ai_analysis, "get_market_db", lambda: _ConnCtx(conn))
    monkeypatch.setattr("web.backend.services.production_market.enabled", lambda: False)

    # Valid signature passes both helpers
    ok_deduct = deduct_valuation.load_deduct_metrics(conn, ["600000.SH"], valuation_dates={"600000.SH": day})
    assert ok_deduct["600000.SH"]["pe_deduct_ttm"] == 12.5
    assert ok_deduct["600000.SH"]["deduct_profit_flag"] is None
    ok_ai = ai_analysis._fetch_db_data("600000.SH")
    assert ok_ai["valuation"]["pb"] == 1.0
    assert ok_ai["valuation"]["pe_ttm"] == 10.0

    # Revise parent_profit_ttm 100 -> 200 without recomputing market_valuation: signature becomes stale
    report_v2 = dict(report_v1, parent_profit_ttm=200.0)
    conn.execute(
        "UPDATE records SET payload=? WHERE source='financial' AND source_key='20260930'",
        (json.dumps(report_v2),),
    )
    conn.commit()

    assert deduct_valuation.load_deduct_metrics(conn, ["600000.SH"], valuation_dates={"600000.SH": day}) == {}
    stale_ai = ai_analysis._fetch_db_data("600000.SH")
    assert stale_ai["valuation"].get("pb") is None
    assert stale_ai["valuation"].get("pe_ttm") is None
    assert stale_ai["fin"] == {"bvps": None, "eps_ttm": None, "period_end": None}

    conn.close()
    user_conn.close()


def test_load_deduct_metrics_rejects_mismatched_zip_sha_and_parent_profit(tmp_path):
    tdx_root = tmp_path / "tdx_local"
    zp_cur = _build_gpcw_zip(
        tdx_root / "raw" / "financial" / "20260930" / "revised.zip",
        "20260930",
        [
            ("600000", {96: 150.0, 206: 70.0, 308: 0.02, 309: 0.008, 314: 261029}),
            ("600001", {96: 150.0, 206: 70.0, 308: 0.02, 309: 0.0, 314: 261029}),
        ],
    )
    zp_fy = _build_gpcw_zip(
        tdx_root / "raw" / "financial" / "20251231" / "fy.zip",
        "20251231",
        [("600001", {96: 200.0, 206: 100.0, 308: 0.02, 309: 0.01, 314: 260420})],
    )
    zp_sq = _build_gpcw_zip(
        tdx_root / "raw" / "financial" / "20250930" / "sq.zip",
        "20250930",
        [("600001", {96: 100.0, 206: 50.0, 308: 0.01, 309: 0.005, 314: 251029})],
    )
    sha_cur = hashlib.sha256(zp_cur.read_bytes()).hexdigest()
    sha_fy = hashlib.sha256(zp_fy.read_bytes()).hexdigest()

    conn = sqlite3.connect(tmp_path / "market.db")
    conn.executescript(
        """
        CREATE TABLE market_valuation (ts_code TEXT, trade_date TEXT, pe_status TEXT, details TEXT);
        CREATE TABLE imports (source TEXT, source_key TEXT, sha256 TEXT);
        """
    )
    conn.execute(
        "INSERT INTO market_valuation VALUES ('600000.SH', '2026-12-09', 'verified', ?)",
        (json.dumps({"period_end": "2026-09-30", "parent_profit_ttm": 200.0, "total_market_cap": 1000.0}),),
    )
    conn.execute(
        "INSERT INTO market_valuation VALUES ('600001.SH', '2026-12-09', 'verified', ?)",
        (json.dumps({"period_end": "2026-09-30", "parent_profit_ttm": 200.0, "total_market_cap": 1000.0}),),
    )
    # 1. Mismatched SHA-256 rejected
    conn.execute("INSERT INTO imports VALUES ('financial', '20260930', 'deadbeef')")
    conn.commit()
    assert deduct_valuation.load_deduct_metrics(conn, ["600000.SH"]) == {}

    # 2. Missing imports SHA-256 for current period rejected (no unpinned ZIP fallback)
    conn.execute("DELETE FROM imports")
    conn.commit()
    assert deduct_valuation.load_deduct_metrics(conn, ["600000.SH"]) == {}

    # 3. Missing imports SHA-256 for a prior recomputation period (2025-09-30) also rejected
    conn.execute("INSERT INTO imports VALUES ('financial', '20260930', ?)", (sha_cur,))
    conn.execute("INSERT INTO imports VALUES ('financial', '20251231', ?)", (sha_fy,))
    conn.commit()
    assert "600001.SH" not in deduct_valuation.load_deduct_metrics(conn, ["600001.SH"])

    # 4. Even when imports.sha256 matches, mismatched parent_profit_ttm (200 vs 100) is rejected
    conn.execute(
        "UPDATE market_valuation SET details=? WHERE ts_code='600000.SH'",
        (json.dumps({"period_end": "2026-09-30", "parent_profit_ttm": 100.0, "total_market_cap": 1000.0}),),
    )
    conn.commit()
    assert deduct_valuation.load_deduct_metrics(conn, ["600000.SH"]) == {}
    conn.close()


def test_cache_token_detects_add_replace_and_inplace_overwrite(tmp_path):
    mdb = tmp_path / "market.db"
    mdb.touch()
    tdx_root = tmp_path / "tdx_local"
    pdir = tdx_root / "raw" / "financial" / "20260930"
    pdir.mkdir(parents=True)
    cat = sqlite3.connect(tdx_root / "catalog.sqlite")
    cat.executescript(
        """
        CREATE TABLE current_downloads (source TEXT, source_key TEXT, sha256 TEXT);
        CREATE TABLE downloads (source TEXT, source_key TEXT, sha256 TEXT, local_path TEXT);
        """
    )
    cat.commit()
    cat.close()

    t0 = deduct_valuation.cache_token(mdb)
    zp1 = pdir / "a.zip"
    zp1.write_bytes(b"zip-v1")
    t1 = deduct_valuation.cache_token(mdb)
    assert t1 != t0

    # In-place overwrite with updated content and size
    zp1.write_bytes(b"zip-v2-longer")
    t2 = deduct_valuation.cache_token(mdb)
    assert t2 != t1

    # Add a second zip without touching catalog.sqlite
    zp2 = pdir / "b.zip"
    zp2.write_bytes(b"zip-b")
    t3 = deduct_valuation.cache_token(mdb)
    assert t3 != t2

    # Remove original zip (replace)
    zp1.unlink()
    t4 = deduct_valuation.cache_token(mdb)
    assert t4 != t3


def test_load_deduct_metrics_annual_and_q1_cross_year_recompute():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE market_valuation (ts_code TEXT, trade_date TEXT, close REAL, pe_status TEXT, details TEXT);
        CREATE TABLE records (
            source TEXT, source_key TEXT, record_key TEXT, ts_code TEXT, effective_date TEXT, payload TEXT
        );
        """
    )
    # Annual 12-31 with FN309 == 0.0 falls back to deduct_profit_ytd; market cap derived from close * total_shares (e.g. A+B total shares)
    conn.execute(
        "INSERT INTO market_valuation VALUES ('600010.SH', '2026-04-30', 5.0, 'verified', ?)",
        (json.dumps({"period_end": "2025-12-31", "parent_profit_ttm": 1000.0, "capital": {"total_shares": 2000.0}}),),
    )
    conn.execute(
        "INSERT INTO records VALUES ('financial', '20251231', '1', '600010.SH', '2026-04-20', ?)",
        (json.dumps({"parent_profit_ytd": 1000.0, "parent_profit_ttm": 1000.0, "deduct_profit_ytd": 400.0, "deduct_profit_ttm": 0.0}),),
    )
    # Q1 03-31 with FN309 == 0.0 recomputes 300 + 800 - 200 = 900
    conn.execute(
        "INSERT INTO market_valuation VALUES ('600011.SH', '2026-04-30', 9.0, 'verified', ?)",
        (json.dumps({"period_end": "2026-03-31", "parent_profit_ttm": 1000.0, "total_market_cap": 9000.0}),),
    )
    for sk, d_ytd, d_ttm in [("20260331", 300.0, 0.0), ("20251231", 800.0, 800.0), ("20250331", 200.0, 500.0)]:
        conn.execute(
            "INSERT INTO records VALUES ('financial', ?, '1', '600011.SH', '2026-04-25', ?)",
            (sk, json.dumps({"parent_profit_ytd": 400.0, "parent_profit_ttm": 1000.0, "deduct_profit_ytd": d_ytd, "deduct_profit_ttm": d_ttm})),
        )
    res = deduct_valuation.load_deduct_metrics(conn, ["600010.SH", "600011.SH"])
    assert res["600010.SH"]["pe_deduct_ttm"] == 25.0
    assert res["600010.SH"]["deduct_profit_flag"] == "low_ratio"
    assert res["600011.SH"]["pe_deduct_ttm"] == 10.0
    assert res["600011.SH"]["deduct_profit_ttm"] == 900.0
    assert res["600011.SH"]["deduct_profit_flag"] is None
    conn.close()


def test_ai_analysis_does_not_mix_history_when_mv_lacks_period_end(monkeypatch):
    user_conn = sqlite3.connect(":memory:")
    user_conn.row_factory = sqlite3.Row
    user_conn.executescript("CREATE TABLE risk_flags (ts_code TEXT); CREATE TABLE stock_pool (ts_code TEXT, pb REAL, pe REAL);")
    market_conn = sqlite3.connect(":memory:")
    market_conn.row_factory = sqlite3.Row
    market_conn.executescript(
        """
        CREATE TABLE market_valuation (
            ts_code TEXT, trade_date TEXT, close REAL, pb REAL, pe_ttm REAL,
            pb_status TEXT, pe_status TEXT, details TEXT
        );
        CREATE TABLE tdx_financial_history (
            ts_code TEXT, period_end TEXT, bvps REAL, parent_profit REAL, report_shares REAL
        );
        INSERT INTO market_valuation VALUES ('600123.SH', '2026-12-09', 10.0, 2.0, 10.0, 'verified', 'verified', '{}');
        INSERT INTO tdx_financial_history VALUES ('600123.SH', '2025-12-31', 9.0, 90.0, 10.0);
        """
    )
    monkeypatch.setattr(ai_analysis, "get_db", lambda: _ConnCtx(user_conn))
    monkeypatch.setattr(ai_analysis, "get_market_db", lambda: _ConnCtx(market_conn))
    monkeypatch.setattr("web.backend.services.production_market.enabled", lambda: False)

    data = ai_analysis._fetch_db_data("600123.SH")
    assert data["valuation"]["pb"] == 2.0
    assert data["fin"] == {"bvps": None, "eps_ttm": None, "period_end": None}
    user_conn.close()
    market_conn.close()
