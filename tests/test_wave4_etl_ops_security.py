# -*- coding: utf-8 -*-
"""Wave 4 behavioral regression tests covering Domain 4 (ETL, Ops, Bridge, Worker, Scheduler, Security)."""
from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from fastapi import HTTPException

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ── P1 #1: sync_official financial_index fault isolation & market_store acceptance ──

def test_p1_1_sync_official_financial_index_failure_does_not_abort_daily(tmp_path):
    from scripts.etl.tdx_sync import sync_official

    args = SimpleNamespace(
        root=tmp_path,
        start="20261028",
        end="20261028",
        dates="20261028",
        financial_since="20241231",
        offline=False,
        recheck_all=False,
        financial_only=False,
        proxy=None,
    )

    class _FakeArchive:
        def __init__(self, *a, **kw): pass
        def fetch(self, source, key, url, **kw):
            if source == "financial_index":
                raise OSError("tdxfin down")
            p = tmp_path / f"{source}_{key}.bin"
            p.write_bytes(b"ok")
            return {"sha256": f"sha-{source}-{key}", "transfer": "downloaded", "local_path": str(p.relative_to(tmp_path))}
        def close(self): pass

    class _FakeShadow:
        def __init__(self, *a, **kw):
            self.conn = sqlite3.connect(":memory:")
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("CREATE TABLE imports(source TEXT, source_key TEXT, sha256 TEXT, row_count INTEGER, reader_version INTEGER DEFAULT 2)")
        def imported(self, source, key, sha): return False
        def replace(self, source, key, sha, rows, meta):
            self.conn.execute("INSERT INTO imports VALUES(?,?,?,?,2)", (source, key, sha, len(rows)))
            return True
        def valuation_candidates(self, day): return []
        def close(self): self.conn.close()

    with patch.object(sync_official, "ArchiveStore", _FakeArchive), \
         patch.object(sync_official, "ShadowStore", _FakeShadow), \
         patch.object(sync_official, "parse_daily_index", return_value={"20261028": "https://example.invalid/20261028.zip"}), \
         patch.object(sync_official, "parse_daily", return_value=([("600000.SH",)], {})), \
         patch.object(sync_official, "parse_gbbq", return_value=([("600000.SH",)], {})):
        rc = sync_official.run(args)

    assert rc == 0
    report = json.loads((tmp_path / "reports" / "latest-run.json").read_text(encoding="utf-8"))
    assert report["daily_ok"] is True
    assert report["financial_ok"] is False
    assert any(f.get("source") == "financial_index" for f in report["failures"])


def test_p1_1_market_store_accepted_official_ignores_financial_index_failure(tmp_path):
    from scripts.etl import market_store

    obs_dir = tmp_path / "data/tdx_observation"
    run_folder = obs_dir / "runs" / "official-20261028"
    run_folder.mkdir(parents=True)
    (run_folder / "run.json").write_text(json.dumps({"passed": True, "as_of": "2026-10-28"}), encoding="utf-8")
    (run_folder / "source-report.json").write_text(
        json.dumps({
            "database_check": "ok",
            "daily_ok": True,
            "financial_ok": False,
            "runtime_version": "b" * 64,
            "failures": [{"source": "financial_index", "key": "listing", "error": "timeout"}],
            "not_ready": [{"source": "financial", "key": "20260930"}],
            "packages": [{"source": "daily", "key": "20261028", "sha256": "sha-daily", "reader_version": 2}],
        }),
        encoding="utf-8",
    )
    with sqlite3.connect(obs_dir / "observation.sqlite") as conn:
        conn.execute("CREATE TABLE runs(id TEXT, channel TEXT, status TEXT, baseline INTEGER, target_date TEXT, output TEXT, finished_at TEXT)")
        conn.execute(
            "INSERT INTO runs VALUES('run-1','official','passed',0,'2026-10-28','data/tdx_observation/runs/official-20261028','2026-10-28T17:00:00+08:00')"
        )
        conn.commit()
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    source.execute("CREATE TABLE imports(source TEXT, source_key TEXT, sha256 TEXT, reader_version INTEGER)")
    source.execute("INSERT INTO imports VALUES('daily','20261028','sha-daily',2)")
    source.commit()

    rep = market_store.accepted_official(tmp_path, source, "2026-10-28")
    source.close()
    assert rep["daily_ok"] is True
    assert rep["runtime_version"] == "b" * 64


# ── P1 #2 & #6: market_store same-day gbbq monotonic timestamp guard & runtime_version provenance ──

def test_p1_2_and_p1_6_market_store_gbbq_same_day_older_revision_rejected():
    src = (PROJECT_ROOT / "scripts/etl/market_store.py").read_text(encoding="utf-8")
    assert "existing_ca_checked_at" in src
    assert "new_ca_checked_at > existing_ca_checked_at" in src
    assert "effective_runtime_version='unknown'" in src


# ── P1 #3 & P1 #4: get_market_data_db_robust middle-gap merge & OHLC validation ──

def test_p1_3_and_4_market_data_robust_merges_middle_gap_across_sources():
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl"))
    import get_market_data_db_robust as robust

    assert robust._normalize_iso_date("20261028") == "2026-10-28"
    assert robust._normalize_iso_date("2026-10-28") == "2026-10-28"

    dirty_df = pd.DataFrame([
        {"日期": "2026-11-23", "开盘": -1.0, "最高": 5.0, "最低": 1.0, "收盘": 2.0, "成交量": 100},
    ])
    assert robust.normalize_and_validate_hist_df(dirty_df, start="2026-11-23", end="2026-11-25").empty

    # First source returns 23 and 25 (missing middle trading day 24); fallback has 24 -> MUST merge!
    gap_tx = pd.DataFrame([
        {"日期": "2026-11-23", "开盘": 10.0, "最高": 11.0, "最低": 9.5, "收盘": 10.5, "成交量": 1000},
        {"日期": "2026-11-25", "开盘": 10.8, "最高": 11.4, "最低": 10.3, "收盘": 11.2, "成交量": 1100},
    ])
    full_sina = pd.DataFrame([
        {"日期": "2026-11-23", "开盘": 10.0, "最高": 11.0, "最低": 9.5, "收盘": 10.5, "成交量": 1000},
        {"日期": "2026-11-24", "开盘": 10.5, "最高": 11.0, "最低": 10.1, "收盘": 10.8, "成交量": 1050},
        {"日期": "2026-11-25", "开盘": 10.8, "最高": 11.4, "最低": 10.3, "收盘": 11.2, "成交量": 1100},
    ])
    with patch.object(robust, "fetch_hist_tx", return_value=gap_tx), \
         patch.object(robust, "fetch_hist_sina", return_value=full_sina):
        out_df, src_used = robust.fetch_hist_with_fallback(
            "600000.SH", "sh600000", "2026-11-23", "2026-11-25", None, ["tx", "sina"], 1, 0.0
        )

    assert sorted(out_df["日期"].tolist()) == ["2026-11-23", "2026-11-24", "2026-11-25"]
    assert "sina" in src_used


# ── P1 #5: build_stock_rps revoking latest day & revoking ALL days to empty purges old cross-sections ──

def test_p1_5_build_stock_rps_purges_revoked_latest_day_and_empty_input(tmp_path):
    from scripts.etl import build_stock_rps as rps

    db_path = tmp_path / "market.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
    conn.execute("CREATE TABLE market_metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE imports (source TEXT, source_key TEXT, sha256 TEXT, reader_version TEXT)")
    dates = [f"2025-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(260)]
    rows = []
    for i, d in enumerate(dates):
        rows.append(("600000.SH", d, round(10 + i * 0.01, 4)))
        rows.append(("000001.SZ", d, round(20 + i * 0.02, 4)))
    conn.executemany("INSERT INTO market_raw_daily VALUES (?,?,?)", rows)
    last_day = dates[-1]
    conn.execute("INSERT INTO imports VALUES ('daily', ?, 'sha-d1', 'v1')", (last_day.replace("-", ""),))
    conn.commit()
    conn.close()

    rps.build_rps(db_path=db_path, incremental=True)
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM stock_rps_daily WHERE trade_date=?", (last_day,)).fetchone()[0] == 2

    # 1. Revoke latest day -> latest day purged
    conn.execute("DELETE FROM market_raw_daily WHERE trade_date=?", (last_day,))
    conn.execute("DELETE FROM imports WHERE source='daily' AND source_key=?", (last_day.replace("-", ""),))
    conn.commit()
    conn.close()

    rps.build_rps(db_path=db_path, incremental=True)
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM stock_rps_daily WHERE trade_date=?", (last_day,)).fetchone()[0] == 0

    # 2. Revoke ALL market_raw_daily rows -> entire stock_rps_daily purged
    conn.execute("DELETE FROM market_raw_daily")
    conn.commit()
    conn.close()

    rps.build_rps(db_path=db_path, incremental=True)
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM stock_rps_daily").fetchone()[0] == 0
    conn.close()


# ── P1 #7: sync_ipo_calendar rejects None, missing columns, and mixed bad-date rows ──

def test_p1_7_sync_ipo_calendar_rejects_mixed_bad_dates_and_preserves_existing(tmp_path):
    from scripts.etl import sync_ipo_calendar as ipo

    fake_ak = MagicMock()
    def _fake_fetch(symbol):
        if symbol == "沪市主板":
            return None
        if symbol == "科创板":
            return pd.DataFrame([{"foo": "bar"}])
        if symbol == "深市主板":
            # Out-of-window valid row mixed with unparseable date row -> MUST fail board!
            return pd.DataFrame([
                {"股票代码": "001001", "申购日期": "2026-01-01", "股票简称": "窗口外正常"},
                {"股票代码": "001002", "申购日期": "NOT_A_DATE", "股票简称": "坏日期"},
            ])
        return pd.DataFrame(columns=["股票代码", "申购日期", "股票简称"])

    fake_ak.stock_xgsglb_em.side_effect = _fake_fetch
    with patch.dict(sys.modules, {"akshare": fake_ak}):
        df, succeeded, failed = ipo.fetch_ipo_calendar_with_status(date(2026, 10, 28), date(2026, 10, 28))

    assert "沪市主板" in failed and "沪市主板" not in succeeded
    assert "科创板" in failed and "科创板" not in succeeded
    assert "深市主板" in failed and "深市主板" not in succeeded
    assert "创业板" in succeeded


# ── P1 #6: fx_rates partial feed tolerance & per-account snapshot fx persistence + scheduler ok status ──

def test_p1_6_fx_rates_and_scheduler_asset_snapshot_persistence(tmp_path):
    from web.backend.services import fx_rates
    from web.backend import scheduler as sched

    ref_db = tmp_path / "ref.db"
    fake_ak = MagicMock()
    fake_ak.stock_sgt_settlement_exchange_rate_sse.side_effect = RuntimeError("settle down")
    fake_ak.stock_sgt_reference_exchange_rate_sse.return_value = pd.DataFrame([{
        "货币种类": "HKD",
        "适用日期": "2026-10-28",
        "参考汇率买入价": 0.9100,
        "参考汇率卖出价": 0.9200,
    }])

    @contextmanager
    def _ref_db():
        conn = sqlite3.connect(ref_db)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    with patch.dict(sys.modules, {"akshare": fake_ak}), \
         patch("web.backend.database.get_reference_db", _ref_db), \
         patch("web.backend.database.get_reference_db_readonly", _ref_db):
        res = fx_rates.sync_sse_hk_fx_rates()
        info = fx_rates.get_hkd_cny_rate_info(trade_date="2026-10-28")

    assert res["partial_failure"] is True
    assert info["rate"] == pytest.approx(0.915, rel=1e-4)

    # Scheduler asset snapshot keeps status="ok" even with fx_warning so catchup doesn't overwrite
    sched._market_update_done.set()
    sched._valuation_done.set()
    with patch("web.backend.services.trading_calendar.is_a_trading_day", return_value=True), \
         patch("web.backend.services.trading_calendar.is_hk_trading_day", return_value=True), \
         patch.object(sched, "_wait_for_upstream", return_value=True), \
         patch("web.backend.services.fx_rates.sync_sse_hk_fx_rates", return_value={"effective_rate": 0.915, "synced_rows": 1, "partial_failure": True, "warnings": ["settle"]}), \
         patch("web.backend.api.assets.snapshot_assets", return_value={
             "status": "success",
             "data": [{"account_id": "acc1", "total_assets": 1000.0}],
             "fx_info": {"rate": 0.915, "fx_trade_date": "20261027", "source": "sse"},
             "fx_warning": "汇率日期较早",
         }), \
         patch.object(sched, "_persist_last_run"):
        sched.run_daily_asset_snapshot()

    last = sched.SCHEDULER_LAST_RUN["asset_snapshot"]
    assert last["status"] == "ok"
    assert last["fx_warning"] == "汇率日期较早"
    assert last["fx_info"]["rate"] == 0.915


# ── P1 #8 & #9: industry sync staged CSV/report validation & online unconfirmed delisted retention ──

def test_p1_8_and_9_industry_sync_staged_and_delisted_check(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl"))
    import sync_industry_pytdx3 as ind
    from web.backend.api import system as sys_api

    # 1. Online merge uses real market_aggregate_run.confirmed_delisted (does not blindly drop delisting_period)
    mdb = tmp_path / "market.db"
    conn = sqlite3.connect(mdb)
    conn.execute("CREATE TABLE market_aggregate_run (trade_date TEXT, payload TEXT)")
    conn.execute(
        "INSERT INTO market_aggregate_run VALUES ('2026-10-28', ?)",
        (json.dumps({
            "confirmed_delisted": ["600002.SH"],
            "excluded_delisting": [{"ts_code": "600001.SH", "reason": "delisting_period"}],
        }),),
    )
    conn.commit()
    conn.close()

    existing_csv = tmp_path / "existing.csv"
    pd.DataFrame([
        {"ts_code": "600000.SH", "name": "浦发银行", "tdx_l1": "银行", "tdx_l2": "股份制银行", "tdx_l3": "股份行", "anchor_industry": "银行"},
        {"ts_code": "600001.SH", "name": "停牌股", "tdx_l1": "医药", "tdx_l2": "化学制药", "tdx_l3": "化药", "anchor_industry": "医药"},
        {"ts_code": "600002.SH", "name": "已退市", "tdx_l1": "地产", "tdx_l2": "开发", "tdx_l3": "开发", "anchor_industry": "地产"},
    ]).to_csv(existing_csv, index=False)
    incoming = pd.DataFrame([
        {"ts_code": "600000.SH", "name": "浦发银行", "tdx_l1": "银行", "tdx_l2": "", "tdx_l3": "", "anchor_industry": ""},
    ])
    merged = ind.merge_existing_data(incoming, str(existing_csv), market_db_path=str(mdb))
    codes = set(merged["ts_code"].tolist())
    assert "600000.SH" in codes
    assert "600001.SH" in codes  # unconfirmed delisted -> preserved!
    assert "600002.SH" not in codes  # confirmed delisted -> removed!
    row0 = merged[merged["ts_code"] == "600000.SH"].iloc[0]
    assert row0["tdx_l2"] == "股份制银行"

    # 2. execute_industry_sync uses explicit tmp_path and never touches live CSV/report on DB failure
    data_dir = tmp_path / "proj" / "data"
    data_dir.mkdir(parents=True)
    proj_root = tmp_path / "proj"
    live_csv = proj_root / "stock_industry_base.csv"
    live_csv.write_text("ts_code,name\n600000.SH,旧版\n", encoding="utf-8")
    report_path = data_dir / "industry_sync_report.json"
    report_path.write_text(json.dumps({"previous": True}), encoding="utf-8")

    def _fake_run(cmd, **kwargs):
        out_idx = cmd.index("--out")
        rep_idx = cmd.index("--report")
        assert Path(cmd[out_idx + 1]) != live_csv
        Path(cmd[out_idx + 1]).write_text("ts_code,name\n600000.SH,新版\n", encoding="utf-8")
        Path(cmd[rep_idx + 1]).write_text(json.dumps({"new": True}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    with patch("subprocess.run", side_effect=_fake_run), \
         patch.object(sys_api, "_save_industry_csv_to_db", side_effect=RuntimeError("db locked")):
        res = sys_api.execute_industry_sync(project_root=proj_root)

    assert res["status"] == "error"
    assert json.loads(report_path.read_text(encoding="utf-8")) == {"previous": True}
    assert "旧版" in live_csv.read_text(encoding="utf-8")


# ── P1 #10: antigravity_bridge loopback, auth requirement, deadlines ──

def test_p1_10_antigravity_bridge_auth_and_loopback():
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/tools"))
    import antigravity_bridge as bridge

    assert bridge._validate_loopback_host("127.0.0.1") == "127.0.0.1"
    with pytest.raises(ValueError):
        bridge._validate_loopback_host("0.0.0.0")

    with patch.object(bridge, "BRIDGE_TOKEN", ""), patch.dict(os.environ, {}, clear=False):
        os.environ.pop("AGY_BRIDGE_ALLOW_UNAUTHENTICATED", None)
        with pytest.raises(ValueError, match="AGY_BRIDGE_TOKEN"):
            bridge._validate_auth_config()


# ── P1 #11, #12, #13: worker cleanup confirmation, empty receipt rejection & runtime version pinning ──

def test_p1_11_worker_empty_kill_receipt_blocks_retries(tmp_path):
    from operations import data_center_worker as worker

    (tmp_path / "data/data_center").mkdir(parents=True)

    # Empty stdout from --kill-run-id MUST NOT be treated as confirmed exit
    def _fake_empty_kill(cmd, **kwargs):
        if "--kill-run-id" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(cmd, timeout=5)

    with patch.object(worker, "ROOT", tmp_path), patch("subprocess.run", side_effect=_fake_empty_kill):
        with pytest.raises(RuntimeError, match="清理未确认"):
            worker._run_container_compute(["--auto-market-pb", "2026-10-28"], timeout=5)
        assert (tmp_path / "data/data_center/cleanup-blocked.json").is_file()
        with pytest.raises(RuntimeError, match="阻断并发重试"):
            worker._run_container_compute(["--auto-market-pb", "2026-10-28"], timeout=5)


def test_p1_13_worker_launch_pins_verified_version(tmp_path):
    from operations import data_center_worker as worker
    from operations import tdx_runtime

    ver = "a" * 64
    captured = []
    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            captured.append(cmd)
            self.pid = 99999
        def wait(self, timeout=None):
            return 0

    with patch.object(worker, "ROOT", tmp_path), \
         patch.object(tdx_runtime, "verified_release", return_value=(ver, tmp_path / "rel")), \
         patch("subprocess.Popen", _FakePopen), \
         patch("os.killpg", side_effect=ProcessLookupError):
        v, proc = worker._launch_tdx_runtime("official", ["--date", "2026-10-28", "--no-notify"], timeout=60)

    assert v == ver
    assert "--version" in captured[0]
    assert captured[0][captured[0].index("--version") + 1] == ver


# ── P1 #14, #17 & P2 #2: dir_fd symlink protection, truncated big log, atomic holdings commit ──

def test_p1_14_and_p2_2_dir_fd_symlink_rejection_and_large_log(tmp_path):
    from web.backend.api import system as sys_api
    from web.backend.upload_security import ensure_within_root, open_verified_dir_fd

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.log").write_text("SECRET\n", encoding="utf-8")

    # 1. Symlinked logs/ root rejected via dir_fd
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "logs").symlink_to(outside)
    with patch.object(sys_api, "PROJECT_ROOT", str(proj)):
        assert sys_api._list_recent_log_files() == []
        assert sys_api.read_log_file("secret.log")["status"] == "error"

    # 2. Symlinked upload root rejected
    sym_up = tmp_path / "sym_up"
    sym_up.symlink_to(outside)
    with pytest.raises(HTTPException):
        ensure_within_root(str(sym_up), str(sym_up / "a.csv"))
    with pytest.raises(HTTPException):
        open_verified_dir_fd(str(sym_up), ())

    # 3. Large log returns total_lines=None, truncated=True, scanned_lines>=10
    proj2 = tmp_path / "proj2"
    (proj2 / "logs").mkdir(parents=True)
    (proj2 / "logs" / "big.log").write_text("".join(f"line-{i}\n" for i in range(400)), encoding="utf-8")
    with patch.object(sys_api, "PROJECT_ROOT", str(proj2)), \
         patch.object(sys_api, "_LOG_TAIL_MAX_SCAN_BYTES", 512):
        res = sys_api.read_log_file("big.log", tail=10)
    assert res["status"] == "success"
    assert res["truncated"] is True
    assert res["total_lines"] is None
    assert res["scanned_lines"] >= 10
    assert len(res["lines"]) == 10


def test_p1_17_holdings_upload_db_failure_cleans_archive_and_preserves_status(tmp_path):
    from web.backend.api import upload as upload_api

    up_dir = tmp_path / "uploads"
    up_dir.mkdir()
    csv_bytes = "证券代码,证券名称,证券数量,成本价\n600000.SH,浦发银行,100,10.0\n".encode("utf-8")

    class _FakeUpload:
        filename = "holdings.csv"
        async def read(self, size=-1):
            return csv_bytes

    with patch.object(upload_api, "UPLOAD_DIR", str(up_dir)), \
         patch.object(upload_api, "_commit_holdings_rows_to_db", side_effect=RuntimeError("db failed")):
        res = asyncio.run(upload_api.upload_file("holdings", _FakeUpload(), account_id="acc1"))

    assert res["status"] == "warning"
    acc_dir = up_dir / "holdings" / "acc1"
    remaining = [f for f in os.listdir(acc_dir) if not f.startswith(".")]
    assert remaining == []


# ── P1 #15: import_tdx_sync underlying stream cap, PAX cap, duplicate dir/file rejection ──

def test_p1_15_import_tdx_sync_stream_cap_and_member_limits(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl/tdx_sync"))
    import import_tdx_sync as imp

    ok_tar = tmp_path / "ok.tar.gz"
    with tarfile.open(ok_tar, "w:gz") as tar:
        data = b"\x00" * 1024
        ti = tarfile.TarInfo("vipdoc/sh/lday/sh600000.day")
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))

    assert imp.list_validated_day_codes(ok_tar) == {"600000.SH"}

    # Underlying decompressed stream cap triggers before tarfile finishes reading
    with patch.object(imp, "MAX_ARCHIVE_STREAM_BYTES", 256):
        with pytest.raises(ValueError, match="解压字节流超限"):
            imp.list_validated_day_codes(ok_tar)

    dup_dir_tar = tmp_path / "dup_dir.tar.gz"
    with tarfile.open(dup_dir_tar, "w:gz") as tar:
        for _ in range(2):
            ti = tarfile.TarInfo("vipdoc/sh/lday")
            ti.type = tarfile.DIRTYPE
            tar.addfile(ti)
    with pytest.raises(ValueError, match="重复目录路径"):
        imp.list_validated_day_codes(dup_dir_tar)


# ── P1 #16 & #18: scheduler config rollback report & lock release on setup error ──

def test_p1_16_and_18_scheduler_config_rollback_and_lock_release():
    from web.backend.api import system as sys_api
    from web.backend import scheduler as sched
    from web.backend.drip_sync import market_db_write_lock

    orig = {"scoring": {"hour": 17, "minute": 30, "enabled": True}}
    applied = []

    def _fake_apply(config_override=None, **kw):
        applied.append(json.loads(json.dumps(config_override)))

    with patch("web.backend.services.production_market.policy", return_value={"canonical_valuation": False}), \
         patch("web.backend.scheduler.get_schedule_config", return_value=orig), \
         patch("web.backend.scheduler.apply_schedule", side_effect=_fake_apply), \
         patch("web.backend.scheduler.save_schedule_config", return_value=False):
        res = sys_api.update_scheduler_config({"config": {"scoring": {"hour": 19, "minute": 0}}})

    assert res["status"] == "error"
    assert res["rollback_ok"] is True
    assert applied[0]["scoring"]["hour"] == 19
    assert applied[1]["scoring"]["hour"] == 17

    # P1 #18 lock release
    with patch("web.backend.services.production_market.policy", return_value={"canonical_database": False}), \
         patch("web.backend.services.trading_calendar.is_a_trading_day", return_value=True), \
         patch("os.makedirs", side_effect=OSError("disk full")):
        sched.run_daily_market_update()

    assert market_db_write_lock.acquire(blocking=False) is True
    market_db_write_lock.release()
    assert sched._market_update_done.is_set()


# ── P2 #3: Dockerfile.workstation multi-stage source build ──

def test_p2_3_dockerfile_workstation_builds_from_source():
    content = (PROJECT_ROOT / "web/frontend/Dockerfile.workstation").read_text(encoding="utf-8")
    assert "AS build-stage" in content
    assert "RUN npm run build" in content
    assert "COPY --from=build-stage /app/dist/" in content
    assert "COPY web/frontend/dist/" not in content


# ── R4 End-to-End Real SQLite Behavioral Tests ──

def test_r4_snapshot_assets_per_account_fx_audit_separates_hkd_and_cny_accounts(tmp_path):
    from web.backend.api import assets as assets_api

    user_db = tmp_path / "user.db"
    market_db = tmp_path / "market.db"
    with sqlite3.connect(user_db) as uconn:
        uconn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, cash_balance REAL)")
        uconn.execute("CREATE TABLE holdings (account_id TEXT, ts_code TEXT, quantity INTEGER, total_cost REAL)")
        uconn.execute("CREATE TABLE asset_history (date TEXT, account_id TEXT, total_assets REAL, total_market_value REAL, cash_balance REAL, updated_at TEXT, PRIMARY KEY (date, account_id))")
        uconn.execute("INSERT INTO accounts VALUES ('acc_cn', 1000.0)")
        uconn.execute("INSERT INTO accounts VALUES ('acc_hk', 2000.0)")
        uconn.execute("INSERT INTO holdings VALUES ('acc_cn', '600000.SH', 100, 1000.0)")
        uconn.execute("INSERT INTO holdings VALUES ('acc_hk', '00700.HK', 10, 3000.0)")
        uconn.commit()

    with sqlite3.connect(market_db) as mconn:
        mconn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
        mconn.execute("CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, close REAL)")
        mconn.execute("INSERT INTO market_raw_daily VALUES ('600000.SH', '2026-10-28', 12.0)")
        mconn.execute("INSERT INTO daily_price VALUES ('00700.HK', '2026-10-28', 400.0)")
        mconn.commit()

    @contextmanager
    def _u_db():
        c = sqlite3.connect(user_db)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def _m_db():
        c = sqlite3.connect(market_db)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    with patch.object(assets_api, "get_db", _u_db), \
         patch.object(assets_api, "get_market_db", _m_db), \
         patch.object(assets_api, "sh_date_str", return_value="2026-10-28"), \
         patch.object(assets_api, "sh_today", return_value=date(2026, 10, 28)), \
         patch.object(assets_api, "get_hkd_cny_rate_info", return_value={"rate": 0.92, "trade_date": None, "source": "default", "is_default": True}), \
         patch("web.backend.services.trading_calendar.is_a_trading_day", return_value=True), \
         patch("web.backend.services.trading_calendar.is_hk_trading_day", return_value=True):
        res = assets_api.snapshot_assets(account_id="all")

    assert res["status"] == "success"
    with sqlite3.connect(user_db) as uconn:
        cn_audit = json.loads(uconn.execute("SELECT value FROM system_settings WHERE key='asset_snapshot_fx:acc_cn:2026-10-28'").fetchone()[0])
        hk_audit = json.loads(uconn.execute("SELECT value FROM system_settings WHERE key='asset_snapshot_fx:acc_hk:2026-10-28'").fetchone()[0])

    assert cn_audit["has_hkd_holdings"] is False
    assert cn_audit["warning"] is None
    assert cn_audit["source"] == "cny_only"
    assert hk_audit["has_hkd_holdings"] is True
    assert hk_audit["is_default"] is True
    assert hk_audit["warning"] is not None


def test_r4_holdings_status_rejects_uncommitted_new_files_and_missing_committed_file(tmp_path):
    from web.backend.api import upload as upload_api

    user_db = tmp_path / "user.db"
    up_dir = tmp_path / "uploads"
    acc_dir = up_dir / "holdings" / "acc1"
    acc_dir.mkdir(parents=True)
    # Uncommitted new-format file (with 8-char random suffix) MUST NOT be returned when DB has no committed record
    (acc_dir / "holdings_20261028_120000_deadbeef.csv").write_text("x", encoding="utf-8")

    with sqlite3.connect(user_db) as uconn:
        uconn.execute("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT)")
        uconn.commit()

    @contextmanager
    def _ro_db():
        c = sqlite3.connect(user_db)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    with patch.object(upload_api, "UPLOAD_DIR", str(up_dir)), \
         patch("web.backend.database.get_db_readonly", _ro_db):
        assert upload_api.get_holdings_status("acc1") is None

        # Insert committed record pointing to missing file -> MUST raise 500 instead of falling back
        with sqlite3.connect(user_db) as uconn:
            uconn.execute(
                "INSERT INTO system_settings VALUES ('holdings_latest_import:acc1', ?)",
                (json.dumps({"latest_file": "holdings_20261028_130000_11223344.csv", "upload_time": "20261028"}),),
            )
            uconn.commit()
        with pytest.raises(HTTPException) as exc_info:
            upload_api.get_holdings_status("acc1")
        assert exc_info.value.status_code == 500


def test_r4_import_tdx_sync_blocks_oversized_raw_pax_header_before_tarfile_parses(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl/tdx_sync"))
    import import_tdx_sync as imp

    pax_tar = tmp_path / "big_pax.tar.gz"
    with tarfile.open(pax_tar, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        data = b"\x00" * 32
        ti = tarfile.TarInfo("vipdoc/sh/lday/sh600000.day")
        ti.size = len(data)
        ti.pax_headers = {"comment": "A" * 5000}
        tar.addfile(ti, io.BytesIO(data))

    with pytest.raises(ValueError, match="原始扩展头超限"):
        imp.list_validated_day_codes(pax_tar)


def test_r4_apply_schedule_propagates_non_lookup_remove_job_errors():
    from web.backend import scheduler as sched

    fake_sched = MagicMock()
    fake_sched.remove_job.side_effect = RuntimeError("store io error")
    cfg = {"scoring": {"hour": 17, "minute": 30, "enabled": False}}
    with pytest.raises(RuntimeError, match="store io error"):
        sched.apply_schedule(scheduler=fake_sched, config_override=cfg)


def test_r5_ipo_integer_date_parsed_strictly_not_unix_epoch():
    from scripts.etl import sync_ipo_calendar as ipo

    fake_ak = MagicMock()
    def _fake_fetch(symbol):
        if symbol == "沪市主板":
            return pd.DataFrame([{
                "股票代码": "600001",
                "申购日期": 20261028,
                "股票简称": "整数日期新股",
                "申购代码": "732001",
            }])
        return pd.DataFrame(columns=["股票代码", "申购日期", "股票简称"])

    fake_ak.stock_xgsglb_em.side_effect = _fake_fetch
    with patch.dict(sys.modules, {"akshare": fake_ak}):
        df, succeeded, failed = ipo.fetch_ipo_calendar_with_status(date(2026, 10, 28), date(2026, 10, 28))

    assert "沪市主板" in succeeded
    assert not failed
    assert len(df) == 1
    assert df.iloc[0]["subscribe_date"] == "2026-10-28"


def test_r5_import_tdx_sync_rejects_solaris_xhdtype_in_raw_header(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl/tdx_sync"))
    import import_tdx_sync as imp

    sol_tar = tmp_path / "solaris.tar.gz"
    with tarfile.open(sol_tar, "w:gz") as tar:
        ti = tarfile.TarInfo("PaxHeader/sh600000.day")
        ti.type = tarfile.SOLARIS_XHDTYPE
        payload = b"12 comment=abc\n"
        ti.size = len(payload)
        tar.addfile(ti, io.BytesIO(payload))

    with pytest.raises(ValueError, match="禁止的原始成员头类型"):
        imp.list_validated_day_codes(sol_tar)


def test_r5_snapshot_assets_rolls_back_when_audit_write_fails(tmp_path):
    from web.backend.api import assets as assets_api

    user_db = tmp_path / "user.db"
    market_db = tmp_path / "market.db"
    with sqlite3.connect(user_db) as uconn:
        uconn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, cash_balance REAL)")
        uconn.execute("CREATE TABLE holdings (account_id TEXT, ts_code TEXT, quantity INTEGER, total_cost REAL)")
        uconn.execute("CREATE TABLE asset_history (date TEXT, account_id TEXT, total_assets REAL, total_market_value REAL, cash_balance REAL, updated_at TEXT, PRIMARY KEY (date, account_id))")
        uconn.execute("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT)")
        uconn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON system_settings BEGIN SELECT RAISE(ABORT, 'audit_failed'); END;")
        uconn.execute("INSERT INTO accounts VALUES ('acc1', 1000.0)")
        uconn.execute("INSERT INTO holdings VALUES ('acc1', '600000.SH', 100, 1000.0)")
        uconn.commit()
    with sqlite3.connect(market_db) as mconn:
        mconn.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT, close REAL)")
        mconn.execute("INSERT INTO market_raw_daily VALUES ('600000.SH', '2026-10-28', 12.0)")
        mconn.commit()

    @contextmanager
    def _u_db():
        c = sqlite3.connect(user_db)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def _m_db():
        c = sqlite3.connect(market_db)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    with patch.object(assets_api, "get_db", _u_db), \
         patch.object(assets_api, "get_market_db", _m_db), \
         patch.object(assets_api, "sh_date_str", return_value="2026-10-28"), \
         patch.object(assets_api, "sh_today", return_value=date(2026, 10, 28)), \
         patch("web.backend.services.trading_calendar.is_a_trading_day", return_value=True), \
         patch("web.backend.services.trading_calendar.is_hk_trading_day", return_value=True):
        with pytest.raises(sqlite3.IntegrityError, match="audit_failed"):
            assets_api.snapshot_assets(account_id="all")

    # asset_history must be rolled back completely!
    with sqlite3.connect(user_db) as uconn:
        assert uconn.execute("SELECT COUNT(*) FROM asset_history").fetchone()[0] == 0


def test_r6_market_store_same_day_cross_publish_monotonic_real_sqlite(tmp_path):
    from scripts.etl import market_store

    # Build minimal staging + target DBs to exercise real publish() gbbq monotonic guard
    (tmp_path / "data/tdx_local/validation").mkdir(parents=True)
    (tmp_path / "data/tdx_local/reports").mkdir(parents=True)
    (tmp_path / "data/tdx_observation/runs/r-late").mkdir(parents=True)
    (tmp_path / "data/tdx_observation/runs/r-early").mkdir(parents=True)
    sqlite3.connect(tmp_path / "data/market.db").close()

    staging_db = tmp_path / "data/tdx_local/validation/market.db"
    with sqlite3.connect(staging_db) as scon:
        market_store.initialize(scon)
        scon.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
        scon.execute("INSERT INTO daily_price VALUES('600000.SH','2026-10-28',10,11,9,10.5,100,1000)")
        scon.execute(
            "INSERT INTO imports (source, source_key, sha256, imported_at, row_count, metadata, reader_version) "
            "VALUES('daily','20261028','sha-d','2026-10-28T17:00:00+08:00',1,'{}',1)"
        )
        scon.execute(
            "INSERT INTO imports (source, source_key, sha256, imported_at, row_count, metadata, reader_version) "
            "VALUES('gbbq','current','sha-new','2026-10-28T18:00:00+08:00',1,'{}',1)"
        )
        scon.execute(
            "INSERT INTO imports (source, source_key, sha256, imported_at, row_count, metadata, reader_version) "
            "VALUES('financial','20260930','sha-fin','2026-10-28T19:00:00+08:00',1,'{}',1)"
        )
        scon.execute("INSERT INTO records VALUES('gbbq','current','600000.SH','600000.SH','2026-10-28','{\"v\":\"new\"}')")
        scon.execute("INSERT INTO records VALUES('financial','20260930','600000.SH','600000.SH','2026-10-28','{\"bvps\":10}')")
        scon.commit()

    def _write_run(folder: Path, finished_at: str, gbbq_sha: str, rv: str):
        (folder / "run.json").write_text(json.dumps({"passed": True, "as_of": "2026-10-28"}), encoding="utf-8")
        (folder / "source-report.json").write_text(
            json.dumps({
                "database_check": "ok",
                "finished_at": finished_at,
                "runtime_version": rv,
                "failures": [],
                "not_ready": [],
                "packages": [
                    {"source": "daily", "key": "20261028", "sha256": "sha-d", "reader_version": 1},
                    {"source": "gbbq", "key": "current", "sha256": gbbq_sha, "reader_version": 1},
                ],
            }),
            encoding="utf-8",
        )

    _write_run(tmp_path / "data/tdx_observation/runs/r-late", "2026-10-28T18:00:00+08:00", "sha-new", "ver-late")
    with sqlite3.connect(tmp_path / "data/tdx_observation/observation.sqlite") as lcon:
        lcon.execute("CREATE TABLE runs(id TEXT, channel TEXT, status TEXT, baseline INTEGER, target_date TEXT, output TEXT, finished_at TEXT)")
        lcon.execute("INSERT INTO runs VALUES('r-late','official','passed',0,'2026-10-28','data/tdx_observation/runs/r-late','2026-10-28T18:00:00+08:00')")
        lcon.commit()

    market_store.publish(tmp_path, "2026-10-28", channel="official")

    # Now attempt to re-publish an EARLIER gbbq revision on the SAME day -> must NOT downgrade gbbq!
    with sqlite3.connect(staging_db) as scon:
        scon.execute("UPDATE imports SET sha256='sha-old' WHERE source='gbbq'")
        scon.execute("UPDATE records SET payload='{\"v\":\"old\"}' WHERE source='gbbq'")
        scon.commit()
    _write_run(tmp_path / "data/tdx_observation/runs/r-early", "2026-10-28T17:00:00+08:00", "sha-old", "ver-early")
    with sqlite3.connect(tmp_path / "data/tdx_observation/observation.sqlite") as lcon:
        lcon.execute("DELETE FROM runs")
        lcon.execute("INSERT INTO runs VALUES('r-early','official','passed',0,'2026-10-28','data/tdx_observation/runs/r-early','2026-10-28T17:00:00+08:00')")
        lcon.commit()

    market_store.publish(tmp_path, "2026-10-28", channel="official")

    # Also test financial_only publish with unrelated/newer timestamp: must NOT overwrite gbbq watermark!
    (tmp_path / "data/tdx_local/reports/current-financial.json").write_text(
        json.dumps({
            "schema_version": 1,
            "database_check": "ok",
            "as_of": "2026-10-29",
            "checked_at": "2026-10-29T10:00:00+08:00",
            "runtime_version": "ver-fin",
            "gbbq_sha256": "sha-unrelated",
            "gbbq_reader_version": 1,
            "packages": [{"source": "financial", "key": "20260930", "sha256": "sha-fin", "reader_version": 1}],
        }),
        encoding="utf-8",
    )
    market_store.publish(tmp_path, "2026-10-29", channel="official", financial_only=True)

    with sqlite3.connect(tmp_path / "data/market.db") as tcon:
        ca_rec = json.loads(tcon.execute("SELECT value FROM market_metadata WHERE key='corporate_actions_receipt'").fetchone()[0])
        gbbq_sha = tcon.execute("SELECT sha256 FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()[0]
    assert ca_rec["sha256"] == "sha-new"
    assert ca_rec["runtime_version"] == "ver-late"
    assert ca_rec["as_of"] == "2026-10-28"
    assert gbbq_sha == "sha-new"


def test_r6_holdings_upload_e2e_success_and_status_consistency(tmp_path):
    from web.backend.api import upload as upload_api

    user_db = tmp_path / "user.db"
    up_dir = tmp_path / "uploads"
    up_dir.mkdir()
    with sqlite3.connect(user_db) as uconn:
        uconn.execute("CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT)")
        uconn.execute(
            "CREATE TABLE holdings (account_id TEXT, ts_code TEXT, name TEXT, quantity INTEGER, cost_price REAL, total_cost REAL, buy_pb REAL, created_at TEXT, updated_at TEXT)"
        )
        uconn.execute("INSERT INTO accounts VALUES ('acc1', '主账户')")
        uconn.commit()

    @contextmanager
    def _u_db():
        c = sqlite3.connect(user_db)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    csv_bytes = "证券代码,证券名称,证券数量,成本价\n600000.SH,浦发银行,100,10.0\n".encode("utf-8")

    class _FakeUpload:
        filename = "holdings.csv"
        async def read(self, size=-1):
            return csv_bytes

    with patch.object(upload_api, "UPLOAD_DIR", str(up_dir)), \
         patch("web.backend.database.get_db", _u_db), \
         patch("web.backend.database.get_db_readonly", _u_db):
        res = asyncio.run(upload_api.upload_file("holdings", _FakeUpload(), account_id="acc1"))
        assert res["status"] == "success"
        assert res["migrated_to_db"] == 1
        st = upload_api.get_holdings_status("acc1")
        assert st is not None
        assert st["latest_file"] == res["filename"]
        assert st["migrated_count"] == 1


def test_r7_scheduler_coverage_not_masked_by_out_of_universe_stocks(tmp_path):
    from web.backend import scheduler as sched

    base_csv = tmp_path / "base.csv"
    base_csv.write_text("ts_code,name\n600000.SH,浦发\n000001.SZ,平安\n", encoding="utf-8")
    mdb = tmp_path / "market.db"
    with sqlite3.connect(mdb) as conn:
        conn.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, close REAL)")
        # Target day 2026-10-28 full; middle day 2026-10-27 missing 000001.SZ but has out-of-universe 999999.SH
        conn.execute("INSERT INTO daily_price VALUES('600000.SH','2026-10-28',10)")
        conn.execute("INSERT INTO daily_price VALUES('000001.SZ','2026-10-28',20)")
        conn.execute("INSERT INTO daily_price VALUES('600000.SH','2026-10-27',10)")
        conn.execute("INSERT INTO daily_price VALUES('999999.SH','2026-10-27',99)")
        conn.commit()

    with patch.object(sched, "sh_date_str", return_value="2026-10-28"), \
         patch("web.backend.services.trading_calendar.is_a_trading_day", return_value=True):
        ok, cov, miss, msg = sched._check_daily_price_coverage_readonly(str(base_csv), str(mdb))

    assert ok is False
    assert "2026-10-27(1/2)" in msg


def test_r7_industry_delisted_pointer_matches_run_id_to_id(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl"))
    import sync_industry_pytdx3 as ind

    mdb = tmp_path / "market.db"
    with sqlite3.connect(mdb) as conn:
        conn.execute("CREATE TABLE market_aggregate_run (id INTEGER PRIMARY KEY, trade_date TEXT, payload TEXT)")
        conn.execute("CREATE TABLE market_aggregate_current (trade_date TEXT, run_id INTEGER)")
        conn.execute("INSERT INTO market_aggregate_run VALUES (1, '2026-10-27', ?)", (json.dumps({"confirmed_delisted": ["600001.SH"]}),))
        conn.execute("INSERT INTO market_aggregate_run VALUES (2, '2026-10-28', ?)", (json.dumps({"confirmed_delisted": ["600002.SH"]}),))
        # Current official pointer points to id=1 (600001.SH), NOT unpointed id=2!
        conn.execute("INSERT INTO market_aggregate_current VALUES ('2026-10-27', 1)")
        conn.commit()

    delisted = ind._load_confirmed_delisted_codes(str(mdb))
    assert delisted == {"600001.SH"}


def test_r10_scheduler_and_etl_unified_gaps_exclude_pre_listing_and_verified_suspension(tmp_path):
    from web.backend import scheduler as sched
    from web.backend.services.trading_calendar import compute_daily_price_gaps

    base_csv = tmp_path / "base.csv"
    base_csv.write_text(
        "ts_code,name,list_date\n"
        "600000.SH,浦发,19991110\n"
        "688999.SH,新股,20261027\n"
        "000831.SZ,停牌股,20000101\n",
        encoding="utf-8",
    )
    mdb = tmp_path / "market.db"
    # 模拟 30 天窗口内的几个交易日：2026-10-12, 2026-10-26, 2026-10-27, 2026-10-28
    trading_days = {"2026-10-12", "2026-10-26", "2026-10-27", "2026-10-28"}
    with sqlite3.connect(mdb) as conn:
        conn.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, close REAL)")
        conn.execute(
            "CREATE TABLE market_aggregate_suspension(ts_code TEXT PRIMARY KEY, since TEXT, name TEXT, source TEXT, valid_through TEXT)"
        )
        conn.execute(
            "INSERT INTO market_aggregate_suspension VALUES('000831.SZ', '2026-10-26', '停牌股', 'cninfo', '2026-10-28')"
        )
        # 600000.SH 全齐
        for d in trading_days:
            conn.execute("INSERT INTO daily_price VALUES('600000.SH', ?, 10.0)", (d,))
        # 688999.SH 上市日 2026-10-27 起全齐（10-12、10-26 属上市前，不应算缺口）
        for d in ("2026-10-27", "2026-10-28"):
            conn.execute("INSERT INTO daily_price VALUES('688999.SH', ?, 20.0)", (d,))
        # 000831.SZ 10-12 有价格，10-26..10-28 已核实停牌（不应算缺口）
        conn.execute("INSERT INTO daily_price VALUES('000831.SZ', '2026-10-12', 15.0)")
        conn.commit()

    def _fake_is_td(d=None):
        if d is None:
            return True
        return d.isoformat() in trading_days

    with patch.object(sched, "sh_date_str", return_value="2026-10-28"), \
         patch("web.backend.services.trading_calendar.is_a_trading_day", side_effect=_fake_is_td):
        ok_fill, fill_path, _ = sched._build_calibrator_base(str(base_csv), str(mdb))
        assert ok_fill is True and fill_path is None
        post_ok, cov, miss, _ = sched._check_daily_price_coverage_readonly(str(base_csv), str(mdb))
        assert post_ok is True and miss == 0

        # 删掉 600000.SH 在 16 天前（超出旧 5 天窗口但在统一 30 天窗口内）的 2026-10-12，应被调度和验收同时检出
        with sqlite3.connect(mdb) as conn:
            conn.execute("DELETE FROM daily_price WHERE ts_code='600000.SH' AND trade_date='2026-10-12'")
            conn.commit()
        ok_fill2, fill_path2, _ = sched._build_calibrator_base(str(base_csv), str(mdb))
        assert ok_fill2 is True and fill_path2 is not None
        try:
            content = Path(fill_path2).read_text(encoding="utf-8")
            assert "600000.SH" in content
            assert "688999.SH" not in content
            assert "000831.SZ" not in content
        finally:
            Path(fill_path2).unlink(missing_ok=True)
        post_ok2, _, miss2, _ = sched._check_daily_price_coverage_readonly(str(base_csv), str(mdb))
        assert post_ok2 is False and miss2 == 1
        with sqlite3.connect(mdb) as conn:
            gaps = compute_daily_price_gaps(
                conn,
                {"600000.SH": "19991110", "688999.SH": "20261027", "000831.SZ": "20000101"},
                "2026-10-28",
            )
        assert gaps["gaps_by_code"] == {"600000.SH": ["2026-10-12"]}


def test_r10_reader_version_mismatch_rejected_and_legacy_financial_only_verified_by_current_pb(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from scripts.etl import market_store
    from scripts.etl.tdx_sync.shadow import ShadowStore, READER_VERSION
    from web.backend.services import current_pb, production_market

    root = tmp_path / "repo"
    (root / "data/tdx_local/reports").mkdir(parents=True)
    (root / "data/tdx_observation/runs/run-1").mkdir(parents=True)
    canonical = root / "data/market.db"
    with sqlite3.connect(canonical) as conn:
        market_store.initialize(conn)
        # 模拟旧正式库：已有官方发布的 gbbq/current 与旧 financial_receipt，但尚未写入 corporate_actions_receipt
        conn.execute(
            "INSERT INTO imports VALUES('gbbq','current','gbbq-old','2026-10-27T18:00:00+08:00',0,'{}',?)",
            (READER_VERSION,),
        )
        conn.execute(
            "INSERT INTO market_publications(source, as_of, published_at, receipt) VALUES('official','2026-10-27','2026-10-27T18:00:00+08:00','{}')"
        )
        conn.execute(
            "INSERT INTO market_metadata VALUES('financial_receipt', ?)",
            (json.dumps({"schema_version": 1, "as_of": "2026-10-27", "checked_at": "2026-10-27T18:00:00+08:00", "gbbq_sha256": "gbbq-old", "database_check": "ok", "packages": []}),),
        )
        conn.commit()

    staging = ShadowStore(root / "data/tdx_local/validation/market.db")
    staging.replace(
        "daily", "20261028", "daily-28",
        [dict(ts_code="600000.SH", trade_date="2026-10-28", open=10, high=10, low=10, close=10, volume=100, amount=1000, status="traded")],
        dict(trade_date="2026-10-28"),
    )
    staging.replace("gbbq", "current", "gbbq-new-unaccepted", [], {})
    staging.replace(
        "financial", "20260930", "fin-q3",
        [dict(ts_code="600000.SH", period_end="2026-09-30", announce_date="2026-10-28", bvps=9.5)],
        {},
    )

    # 1) 同 SHA 升级 reader_version 后，旧验收证据（reader_version=READER_VERSION）必须拒绝
    staging.conn.execute(
        "UPDATE imports SET reader_version=? WHERE source='gbbq' AND source_key='current'",
        (READER_VERSION + 1,),
    )
    staging.conn.commit()
    (root / "data/tdx_observation/runs/run-1/source-report.json").write_text(
        json.dumps(
            {
                "database_check": "ok",
                "failures": [],
                "not_ready": [],
                "packages": [
                    {"source": "daily", "key": "20261028", "sha256": "daily-28", "reader_version": READER_VERSION},
                    {"source": "gbbq", "key": "current", "sha256": "gbbq-new-unaccepted", "reader_version": READER_VERSION},
                ],
            }
        ),
        encoding="utf-8",
    )
    with sqlite3.connect(root / "data/tdx_observation/observation.sqlite") as conn:
        conn.execute("CREATE TABLE runs(output,target_date,channel,status,baseline,finished_at)")
        conn.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)", ("run-1", "2026-10-28", "official", "passed", 0, "2026-10-28T18:00:00+08:00"))
        conn.commit()
    with pytest.raises(ValueError, match="No accepted official run"):
        market_store.accepted_official(root, staging.conn, "2026-10-28")

    # 2) 旧正式库上执行 financial_only 发布后，真实 current_pb._verify() 必须校验通过且保留 gbbq-old
    fin_receipt = {
        "schema_version": 1,
        "checked_at": "2026-10-28T18:05:00+08:00",
        "as_of": "2026-10-28",
        "index_sha256": "idx-1",
        "gbbq_sha256": "gbbq-new-unaccepted",
        "gbbq_reader_version": READER_VERSION + 1,
        "database_check": "ok",
        "packages": [{"source": "financial", "key": "20260930", "sha256": "fin-q3", "reader_version": READER_VERSION}],
    }
    (root / "data/tdx_local/reports/current-financial.json").write_text(json.dumps(fin_receipt), encoding="utf-8")
    staging.close()

    res = market_store.publish(root, "2026-10-28", financial_only=True)
    assert res["financial_only"] is True
    with market_store.readonly(canonical) as conn:
        gbbq_sha = conn.execute("SELECT sha256 FROM imports WHERE source='gbbq' AND source_key='current'").fetchone()[0]
        assert gbbq_sha == "gbbq-old"
        saved_fin = json.loads(conn.execute("SELECT value FROM market_metadata WHERE key='financial_receipt'").fetchone()[0])
        with patch.object(production_market, "sh_now", return_value=datetime(2026, 10, 28, 19, 0, tzinfo=ZoneInfo("Asia/Shanghai"))), \
             patch.object(production_market, "as_of_day", return_value="2026-10-28"):
            verified = current_pb._verify(conn, saved_fin)
        assert verified == {"20260930": "fin-q3"}


def test_r10_legacy_container_industry_pointer_remapped_and_producer_delisting_consumed(tmp_path):
    from web.backend.api import market as market_api
    from scripts.etl import market_aggregate, market_store
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl"))
    import sync_industry_pytdx3 as ind
    import pandas as pd

    root = tmp_path / "repo"
    rel_dir = root / "data/industry_releases/v_legacy"
    rel_dir.mkdir(parents=True)
    # 根目录 CSV 故意写旧行业，release CSV 写新行业
    (root / "stock_industry_base.csv").write_text(
        "ts_code,name,tdx_l1\n600000.SH,浦发银行,旧行业\n", encoding="utf-8"
    )
    release_csv = rel_dir / "stock_industry_base.csv"
    release_csv.write_text(
        "ts_code,name,tdx_l1\n600000.SH,浦发银行,银行\n", encoding="utf-8"
    )
    # 旧指针仅有容器内绝对路径，无 csv_rel
    legacy_ptr = {"version": "v_legacy", "csv_path": "/app/data/industry_releases/v_legacy/stock_industry_base.csv"}
    assert market_api._resolve_industry_pointer_csv(legacy_ptr, str(root)) == str(release_csv.resolve())

    # 写入 user_data.db 指针
    user_db = root / "data/user_data.db"
    with sqlite3.connect(user_db) as ucon:
        ucon.execute("CREATE TABLE system_settings(key TEXT PRIMARY KEY, value TEXT)")
        ucon.execute("INSERT INTO system_settings VALUES('industry_sync_version', ?)", (json.dumps(legacy_ptr),))
        ucon.commit()

    # 配置已核实摘牌（000003.SZ 已生效；000002.SZ 仅处退市整理期、生效日在未来）
    (root / "config").mkdir(parents=True)
    (root / "config/market_aggregate_metadata.json").write_text(
        json.dumps(
            {
                "delistings": {
                    "000003.SZ": {"name": "退市样本", "effective_date": "2026-10-20", "source": "szse"},
                    "000002.SZ": {"name": "退市整理", "effective_date": "2026-11-15", "source": "szse"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    mdb = root / "data/market.db"
    with sqlite3.connect(mdb) as conn:
        market_store.initialize(conn)
        conn.execute(
            "INSERT INTO records VALUES('daily','20261028','600000.SH','600000.SH','2026-10-28',?)",
            (json.dumps({"ts_code": "600000.SH", "name": "浦发银行", "status": "traded"}),),
        )
        conn.execute(
            "INSERT INTO records VALUES('daily','20261028','000002.SZ','000002.SZ','2026-10-28',?)",
            (json.dumps({"ts_code": "000002.SZ", "name": "退市整理", "status": "traded"}),),
        )
        conn.execute(
            "INSERT INTO market_raw_daily VALUES('600000.SH','2026-10-28',10,10,10,10,100,1000,'official',100)"
        )
        conn.execute(
            "INSERT INTO market_raw_daily VALUES('000002.SZ','2026-10-28',1,1,1,1,100,100,'official',100)"
        )
        conn.execute(
            "INSERT INTO records VALUES('financial','20260930','600000.SH:2026-09-30','600000.SH','2026-09-30',?)",
            (json.dumps({"ts_code": "600000.SH", "period_end": "2026-09-30", "announce_date": "2026-10-20", "parent_equity": 1000, "bvps": 10, "report_shares": 100}),),
        )
        conn.commit()

    # 运行真实 market_aggregate.calculate 生产端
    res = market_aggregate.calculate(root, "2026-10-28")
    # 校验旧容器绝对指针成功映射到宿主机 release CSV（识别为银行，而非根目录“旧行业”）
    with sqlite3.connect(mdb) as conn:
        ind_val = conn.execute("SELECT industry FROM market_aggregate_stock WHERE ts_code='600000.SH'").fetchone()[0]
    assert ind_val == "银行"
    # 校验生产端输出结构化摘牌回执与退市整理期分离
    assert [e["ts_code"] for e in res["confirmed_delisted"]] == ["000003.SZ"]
    assert res["confirmed_delisted"][0]["effective_date"] == "2026-10-20"
    delisting_period_items = [e for e in res["excluded_delisting"] if e["ts_code"] == "000002.SZ"]
    assert delisting_period_items and delisting_period_items[0]["delisting_confirmed"] is False

    # 将真实生产端产出的 market.db 直接交由 sync_industry_pytdx3 消费
    old_csv = tmp_path / "existing.csv"
    old_csv.write_text(
        "ts_code,name,tdx_l1,list_date\n"
        "600000.SH,浦发银行,银行,19991110\n"
        "000002.SZ,退市整理,地产,19910129\n"
        "000003.SZ,退市样本,综合,19910101\n",
        encoding="utf-8",
    )
    df_new = pd.DataFrame([{"ts_code": "600000.SH", "name": "浦发银行", "tdx_l1": "银行"}])
    merged = ind.merge_existing_data(df_new, str(old_csv), market_db_path=str(mdb))
    codes = set(merged["ts_code"].tolist())
    assert "600000.SH" in codes
    assert "000002.SZ" in codes  # 退市整理期（未到生效日）必须保留
    assert "000003.SZ" not in codes  # 已核实摘牌必须移除


def test_r10_worker_owns_marker_and_blocks_next_run_when_grandchild_survives(tmp_path):
    from operations import data_center_worker as dcw

    root = tmp_path / "repo"
    (root / "data/data_center/running").mkdir(parents=True)

    # 模拟容器内直接子进程已退出（returncode=1），但 marker 保留且同组后代仍存活（_confirm_kill_container_run 返回 False）
    def _fake_run(cmd, **kwargs):
        run_id = cmd[cmd.index("--run-id") + 1]
        marker = root / "data/data_center/running" / f"{run_id}.json"
        marker.write_text(json.dumps({"run_id": run_id, "pid": 100, "pgid": 100, "child_pgids": []}), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    with patch.object(dcw, "ROOT", root), \
         patch("subprocess.run", side_effect=_fake_run), \
         patch.object(dcw, "_confirm_kill_container_run", return_value=False):
        with pytest.raises(RuntimeError, match="残留进程树未确认清空"):
            dcw._run_container_compute(["--auto-valuation", "2026-10-28"], timeout=10)
        assert (root / "data/data_center/cleanup-blocked.json").is_file()
        # 下一轮启动必须被阻断
        with pytest.raises(RuntimeError, match="清理未确认退出，已阻断并发重试"):
            dcw._run_container_compute(["--auto-valuation", "2026-10-28"], timeout=10)


def test_r11_legacy_receipt_without_reader_version_is_rejected(tmp_path):
    from scripts.etl import market_store
    from scripts.etl.tdx_sync.shadow import ShadowStore

    root = tmp_path / "repo"
    (root / "data/tdx_local/reports").mkdir(parents=True)
    (root / "data/tdx_observation/runs/run-old").mkdir(parents=True)
    staging = ShadowStore(root / "data/tdx_local/validation/market.db")
    staging.replace(
        "daily", "20261028", "daily-28",
        [dict(ts_code="600000.SH", trade_date="2026-10-28", open=10, high=10, low=10, close=10, volume=100, amount=1000, status="traded")],
        dict(trade_date="2026-10-28"),
    )
    staging.replace("gbbq", "current", "gbbq-sha", [], {})
    staging.replace(
        "financial", "20260930", "fin-sha",
        [dict(ts_code="600000.SH", period_end="2026-09-30", announce_date="2026-10-28", bvps=9.5)],
        {},
    )
    # 缺少 reader_version 的旧日线报告必须被 accepted_official 拒绝
    (root / "data/tdx_observation/runs/run-old/source-report.json").write_text(
        json.dumps({
            "database_check": "ok",
            "failures": [],
            "not_ready": [],
            "packages": [
                {"source": "daily", "key": "20261028", "sha256": "daily-28"},
                {"source": "gbbq", "key": "current", "sha256": "gbbq-sha"},
            ],
        }),
        encoding="utf-8",
    )
    with sqlite3.connect(root / "data/tdx_observation/observation.sqlite") as conn:
        conn.execute("CREATE TABLE runs(output,target_date,channel,status,baseline,finished_at)")
        conn.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)", ("run-old", "2026-10-28", "official", "passed", 0, "2026-10-28T18:00:00+08:00"))
        conn.commit()
    with pytest.raises(ValueError, match="No accepted official run"):
        market_store.accepted_official(root, staging.conn, "2026-10-28")

    # 缺少 reader_version 的旧财务回执必须被 _financial_receipt 拒绝
    (root / "data/tdx_local/reports/current-financial.json").write_text(
        json.dumps({
            "schema_version": 1,
            "database_check": "ok",
            "as_of": "2026-10-28",
            "gbbq_sha256": "gbbq-sha",
            "packages": [{"source": "financial", "key": "20260930", "sha256": "fin-sha"}],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="reader_version"):
        market_store._financial_receipt(root, staging.conn, check_gbbq=True)
    staging.close()


def test_r11_worker_startup_reclaims_orphan_marker_and_blocks_if_alive(tmp_path):
    from operations import data_center_worker as dcw

    root = tmp_path / "repo"
    running_dir = root / "data/data_center/running"
    running_dir.mkdir(parents=True)
    orphan_marker = running_dir / "orphan_run_001.json"
    orphan_marker.write_text(json.dumps({"run_id": "orphan_run_001", "pid": 99999, "pgid": 99999}), encoding="utf-8")

    # 无 cleanup-blocked.json，但遗留了 running/orphan_run_001.json 且容器进程仍存活
    with patch.object(dcw, "ROOT", root), \
         patch.object(dcw, "_confirm_kill_container_run", return_value=False):
        with pytest.raises(RuntimeError, match="遗留容器任务 orphan_run_001"):
            dcw._ensure_no_unreaped_container_run()
        assert (root / "data/data_center/cleanup-blocked.json").is_file()

        # main() 启动接管也应直接标记 worker.json=blocked 而不推进后续任务
        dcw.main()
        wstate = json.loads((root / "data/data_center/worker.json").read_text(encoding="utf-8"))
        assert wstate["status"] == "blocked"


def test_r11_auto_market_pb_recomputes_when_active_industry_pointer_changes_without_root_csv_change(tmp_path):
    from operations import data_center_worker as dcw
    from scripts.etl import market_store

    root = tmp_path / "repo"
    (root / "data/data_center").mkdir(parents=True)
    (root / "scripts/etl").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "scripts/etl/market_aggregate.py").write_text("# stub\n", encoding="utf-8")
    (root / "config/market_aggregate_metadata.json").write_text("{}", encoding="utf-8")
    (root / "stock_industry_base.csv").write_text("ts_code,name,tdx_l1\n600000.SH,浦发,旧行业\n", encoding="utf-8")

    rel1 = root / "data/industry_releases/v1/stock_industry_base.csv"
    rel2 = root / "data/industry_releases/v2/stock_industry_base.csv"
    rel1.parent.mkdir(parents=True)
    rel2.parent.mkdir(parents=True)
    rel1.write_text("ts_code,name,tdx_l1\n600000.SH,浦发,行业A\n", encoding="utf-8")
    rel2.write_text("ts_code,name,tdx_l1\n600000.SH,浦发,银行\n", encoding="utf-8")

    with sqlite3.connect(root / "data/market.db") as mcon:
        market_store.initialize(mcon)
        mcon.commit()
    user_db = root / "data/user_data.db"
    with sqlite3.connect(user_db) as ucon:
        ucon.execute("CREATE TABLE system_settings(key TEXT PRIMARY KEY, value TEXT)")
        ucon.execute(
            "INSERT INTO system_settings VALUES('industry_sync_version', ?)",
            (json.dumps({"version": "v1", "csv_rel": "industry_releases/v1/stock_industry_base.csv"}),),
        )
        ucon.commit()

    calls = []
    with patch.object(dcw, "ROOT", root), \
         patch.object(dcw, "_run_container_compute", side_effect=lambda args, **kw: calls.append(list(args))):
        dcw.auto_market_pb("2026-10-28", {"signature": "pub-1"})
        assert len(calls) == 1
        # 同日无变化应跳过
        dcw.auto_market_pb("2026-10-28", {"signature": "pub-1"})
        assert len(calls) == 1
        # 切换活动行业指针到 v2（根目录 stock_industry_base.csv 故意不变，模拟兼容导出失败）-> 必须触发同日重算！
        with sqlite3.connect(user_db) as ucon:
            ucon.execute(
                "UPDATE system_settings SET value=? WHERE key='industry_sync_version'",
                (json.dumps({"version": "v2", "csv_rel": "industry_releases/v2/stock_industry_base.csv"}),),
            )
            ucon.commit()
        dcw.auto_market_pb("2026-10-28", {"signature": "pub-1"})
        assert len(calls) == 2


def test_r11_enrich_missing_metadata_ingests_delisting_end_to_end_to_industry_sync(tmp_path):
    from scripts.etl import market_aggregate, market_store
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl"))
    import sync_industry_pytdx3 as ind
    import pandas as pd

    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    # 故意不配置任何手工 delistings，完全走正常 enrich_missing_metadata 在线核验链路！
    (root / "config/market_aggregate_metadata.json").write_text("{}", encoding="utf-8")
    (root / "stock_industry_base.csv").write_text(
        "ts_code,name,tdx_l1\n600000.SH,浦发银行,银行\n000003.SZ,旧退市,综合\n000002.SZ,退市整理,地产\n",
        encoding="utf-8",
    )
    mdb = root / "data/market.db"
    with sqlite3.connect(mdb) as conn:
        market_store.initialize(conn)
        conn.executescript(market_aggregate.SCHEMA)
        # 000003.SZ 与 000002.SZ 均为历史在册成员，但 2026-10-28 已从当日行情清单消失
        conn.execute("INSERT INTO market_aggregate_stock VALUES('600000.SH','浦发银行','银行','tdx','2026-10-01','2026-10-28')")
        conn.execute("INSERT INTO market_aggregate_stock VALUES('000003.SZ','旧退市','综合','tdx','2026-10-01','2026-10-15')")
        conn.execute("INSERT INTO market_aggregate_stock VALUES('000002.SZ','退市整理','地产','tdx','2026-10-01','2026-10-27')")
        conn.execute(
            "INSERT INTO records VALUES('daily','20261028','600000.SH','600000.SH','2026-10-28',?)",
            (json.dumps({"ts_code": "600000.SH", "name": "浦发银行", "status": "traded"}),),
        )
        conn.execute(
            "INSERT INTO market_raw_daily VALUES('600000.SH','2026-10-28',10,10,10,10,100,1000,'official',100)"
        )
        conn.execute(
            "INSERT INTO records VALUES('financial','20260930','600000.SH:2026-09-30','600000.SH','2026-09-30',?)",
            (json.dumps({"ts_code": "600000.SH", "period_end": "2026-09-30", "announce_date": "2026-10-20", "parent_equity": 1000, "bvps": 10, "report_shares": 100}),),
        )
        conn.commit()

    def _fake_em(code):
        if code == "000003.SZ":
            return {"data": {"f57": "000003", "f58": "旧退市", "delist_date": "2026-10-20", "listing_status": "终止上市"}}
        return {"data": {"f57": "000002", "f58": "退市整理", "delist_date": None, "listing_status": "退市整理期"}}

    enr = market_aggregate.enrich_missing_metadata(
        root, "2026-10-28",
        fetch_tencent=lambda syms: "",
        fetch_eastmoney=_fake_em,
    )
    assert "000003.SZ" in enr["verified_delistings"]
    assert "000002.SZ" not in enr["verified_delistings"]

    calc = market_aggregate.calculate(root, "2026-10-28")
    assert [e["ts_code"] for e in calc["confirmed_delisted"]] == ["000003.SZ"]

    old_csv = tmp_path / "existing.csv"
    old_csv.write_text(
        "ts_code,name,tdx_l1,list_date\n"
        "600000.SH,浦发银行,银行,19991110\n"
        "000002.SZ,退市整理,地产,19910129\n"
        "000003.SZ,旧退市,综合,19910101\n",
        encoding="utf-8",
    )
    merged = ind.merge_existing_data(
        pd.DataFrame([{"ts_code": "600000.SH", "name": "浦发银行", "tdx_l1": "银行"}]),
        str(old_csv),
        market_db_path=str(mdb),
    )
    codes = set(merged["ts_code"].tolist())
    assert "600000.SH" in codes
    assert "000002.SZ" in codes
    assert "000003.SZ" not in codes


def test_r11_standalone_etl_gap_error_fails_loudly_instead_of_skipping(tmp_path):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/etl"))
    import get_market_data_db_robust as etl_mod

    base_csv = tmp_path / "base.csv"
    base_csv.write_text("ts_code,name,tdx_l1,list_date\n600000.SH,浦发,银行,19991110\n", encoding="utf-8")
    mdb = tmp_path / "market.db"
    with sqlite3.connect(mdb) as conn:
        conn.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL, PRIMARY KEY(ts_code, trade_date))")
        conn.execute("INSERT INTO daily_price VALUES('600000.SH','2026-10-28',10,10,10,10,100,1000)")
        conn.commit()

    # 1) 缺口计算失败必须直接抛错，不能静默跳过
    with patch("web.backend.services.trading_calendar.compute_daily_price_gaps", side_effect=RuntimeError("gap_db_broken")), \
         patch.object(sys, "argv", ["get_market_data_db_robust.py", "--base", str(base_csv), "--db", str(mdb), "--skip-spot", "1", "--end-target", "date", "--end-date", "2026-10-28", "--out", str(tmp_path / "out.csv"), "--log-dir", str(tmp_path / "logs")]):
        with pytest.raises(RuntimeError, match="gap_db_broken"):
            etl_mod.main()

    # 2) 真实入口遇到历史缺口时必须将缺口日期推进到 fetch_hist_with_fallback 的 start 参数
    fetched = []
    def _fake_fetch(*, ts_code, symbol, start, end, **kw):
        fetched.append((ts_code, start, end))
        import pandas as pd
        return pd.DataFrame([{"date": "2026-10-12", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 100.0, "amount": 1000.0}]), "tx"

    with patch("web.backend.services.trading_calendar.compute_daily_price_gaps", return_value={"gaps_by_code": {"600000.SH": ["2026-10-12"]}}), \
         patch.object(etl_mod, "fetch_hist_with_fallback", side_effect=_fake_fetch), \
         patch.object(sys, "argv", ["get_market_data_db_robust.py", "--base", str(base_csv), "--db", str(mdb), "--skip-spot", "1", "--sleep", "0", "--end-target", "date", "--end-date", "2026-10-28", "--out", str(tmp_path / "out.csv"), "--log-dir", str(tmp_path / "logs")]):
        etl_mod.main()
    assert fetched == [("600000.SH", "20261012", "20261028")]


def test_r12_raw_eastmoney_f10_delisting_strict_validation():
    import urllib.request
    from scripts.etl import market_aggregate

    class _FakeResp:
        def __init__(self, payload: dict):
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        def read(self):
            return self._raw
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    # 1) 普通股票仅带 END_DATE，不得误判摘牌
    f10_normal = {"jbzl": [{"EM2016": "金融-银行", "SECURITY_NAME_ABBR": "浦发银行", "END_DATE": "2026-09-30", "LISTING_STATE": "正常上市"}]}
    with patch.object(urllib.request, "urlopen", return_value=_FakeResp(f10_normal)):
        r1 = market_aggregate._fetch_eastmoney_industry("600000.SH")["data"]
    assert r1["delisting_confirmed"] is False
    assert r1["delist_date"] is None

    # 2) 退市整理期即使有日期也不得误判已摘牌
    f10_period = {"jbzl": [{"EM2016": "地产-开发", "SECURITY_NAME_ABBR": "退市整理", "DELIST_DATE": "2026-10-20", "LISTING_STATE": "退市整理期"}]}
    with patch.object(urllib.request, "urlopen", return_value=_FakeResp(f10_period)):
        r2 = market_aggregate._fetch_eastmoney_industry("000002.SZ")["data"]
    assert r2["delisting_confirmed"] is False
    assert r2["delist_date"] is None

    # 3) 拟终止上市、未终止上市、非法日期（2026-02-30）、非法后缀或越界时分秒（99:99:99 / 24:00:00 / 12:60:00）均不得入库
    for bad_status, bad_date in (
        ("拟终止上市", "2026-10-20"),
        ("未终止上市", "2026-10-20"),
        ("终止上市", "2026-02-30"),
        ("终止上市", "2026-10-20-invalid"),
        ("终止上市", "2026-10-20 99:99:99"),
        ("终止上市", "2026-10-20T24:00:00"),
        ("终止上市", "2026-10-20 12:60:00"),
    ):
        f10_bad = {"jbzl": [{"EM2016": "综合", "SECURITY_NAME_ABBR": "异常样本", "DELIST_DATE": bad_date, "LISTING_STATE": bad_status}]}
        with patch.object(urllib.request, "urlopen", return_value=_FakeResp(f10_bad)):
            rb = market_aggregate._fetch_eastmoney_industry("000004.SZ")["data"]
        assert rb["delisting_confirmed"] is False
        assert rb["delist_date"] is None

    # 4) 终止上市 + 合法完整日期或合法时间戳 -> 确认为正式摘牌
    for good_date in ("2026-10-20", "2026-10-20 09:30:00", "2026-10-20T15:00:00"):
        f10_delisted = {"jbzl": [{"EM2016": "综合", "SECURITY_NAME_ABBR": "正式摘牌", "DELIST_DATE": good_date, "LISTING_STATE": "终止上市"}]}
        with patch.object(urllib.request, "urlopen", return_value=_FakeResp(f10_delisted)):
            r4 = market_aggregate._fetch_eastmoney_industry("000003.SZ")["data"]
        assert r4["delisting_confirmed"] is True
        assert r4["delist_date"] == "2026-10-20"


def test_r12_pre_arm_interruption_cancels_delayed_container_launch(tmp_path):
    from operations import data_center_compute as dcc

    root = tmp_path / "repo"
    run_dir = root / "data/data_center/running"
    run_dir.mkdir(parents=True)
    run_id = "prearm_run_0001"
    marker = run_dir / f"{run_id}.json"
    # 模拟 worker 在提交 docker exec 前写入的 starting 意图，此时容器尚未写 pgid
    marker.write_text(json.dumps({
        "run_id": run_id, "state": "starting", "pid": None, "pgid": None, "child_pgids": [], "killing": False
    }), encoding="utf-8")

    # 模拟 /proc 中仍有未登记进程时，_kill_tracked_run 返回 exited=False 并保留 killing=True 标记
    with patch.object(dcc, "_terminate_pre_arm_run_id", return_value=False):
        res = dcc._kill_tracked_run(root, run_id)
    assert res["exited"] is False
    saved = json.loads(marker.read_text(encoding="utf-8"))
    assert saved["killing"] is True
    assert saved["state"] == "cancelled"

    # 延迟启动的容器稍后进入 _arm_run_tracking 时必须立即拒启动！
    with pytest.raises(RuntimeError, match="RUN_CANCELLED_BEFORE_START"):
        dcc._arm_run_tracking(root, run_id, 60)

    # 当进程确认退出后，_kill_tracked_run 清除 marker 并返回 exited=True
    with patch.object(dcc, "_terminate_pre_arm_run_id", return_value=True):
        res2 = dcc._kill_tracked_run(root, run_id)
    assert res2["exited"] is True
    assert not marker.exists()

    # 即使取消记录已被清除（首次 /proc 为空后删 marker），延迟到达的同一 run_id 仍必须被拒绝启动！
    with pytest.raises(RuntimeError, match="RUN_CANCELLED_BEFORE_START"):
        dcc._arm_run_tracking(root, run_id, 60)


def test_r12_auto_industry_sync_reruns_same_day_after_new_delisting_evidence(tmp_path):
    from operations import data_center_worker as dcw
    from scripts.etl import market_aggregate

    root = tmp_path / "repo"
    (root / "data/data_center").mkdir(parents=True)
    mdb = root / "data/market.db"
    with sqlite3.connect(mdb) as conn:
        conn.executescript(market_aggregate.SCHEMA)
        conn.commit()

    sync_calls = []
    fake_align = {"available": True, "aligned": False, "missing_new_count": 0, "stale_delisted_count": 1}
    with patch.object(dcw, "ROOT", root), \
         patch.object(dcw, "compute_industry_market_alignment", return_value=fake_align), \
         patch.object(dcw, "pull_from_windows", return_value={}), \
         patch.object(dcw, "_run_container_sync_industry", side_effect=lambda: (sync_calls.append(1) or {"ok": True})):
        # 第 1 次同步（尚无摘牌证据）
        dcw.auto_industry_sync("2026-10-28", {"signature": "pub-same"})
        assert len(sync_calls) == 1
        # 同日无新证据应跳过
        dcw.auto_industry_sync("2026-10-28", {"signature": "pub-same"})
        assert len(sync_calls) == 1
        # 新摘牌证据入库后，同日相同发布签名仍必须重新触发行业同步！
        with sqlite3.connect(mdb) as conn:
            conn.execute("INSERT INTO market_aggregate_delisting VALUES('000003.SZ','2026-10-20','已退市','eastmoney_f10_delisting_verified')")
            conn.commit()
        dcw.auto_industry_sync("2026-10-28", {"signature": "pub-same"})
        assert len(sync_calls) == 2


def test_r12_auto_valuation_risk_scan_uses_active_committed_industry_csv(tmp_path):
    from web.backend.api import market as market_api
    from contextlib import contextmanager

    root = tmp_path / "repo"
    rel_csv = root / "data/industry_releases/v_active/stock_industry_base.csv"
    rel_csv.parent.mkdir(parents=True)
    rel_csv.write_text("ts_code,name,tdx_l1\n600000.SH,浦发银行,银行\n", encoding="utf-8")
    (root / "stock_industry_base.csv").write_text("ts_code,name,tdx_l1\n600000.SH,浦发银行,旧分类\n", encoding="utf-8")

    udb = root / "data/user_data.db"
    with sqlite3.connect(udb) as ucon:
        ucon.execute("CREATE TABLE system_settings(key TEXT PRIMARY KEY, value TEXT)")
        ucon.execute(
            "INSERT INTO system_settings VALUES('industry_sync_version', ?)",
            (json.dumps({"version": "v_active", "csv_rel": "industry_releases/v_active/stock_industry_base.csv"}),),
        )
        ucon.commit()

    @contextmanager
    def _fake_ro():
        c = sqlite3.connect(udb)
        try:
            yield c
        finally:
            c.close()

    from web.backend import scheduler as sched
    from scripts.etl import etl_financials

    captured = {}
    def _fake_run_etl(**kw):
        captured.update(kw)
        return {"ok": True}

    with patch.object(market_api, "PROJECT_ROOT", str(root)), \
         patch("web.backend.database.get_db_readonly", _fake_ro), \
         patch.object(etl_financials, "run_etl", side_effect=_fake_run_etl):
        resolved = market_api.resolve_committed_industry_csv(str(root / "stock_industry_base.csv"))
        sched.run_canonical_risk_scan(root=root, user_db_path=str(udb), market_db_path=str(root / "data/market.db"))
    assert resolved == str(rel_csv.resolve())
    assert captured["base_path"] == str(rel_csv.resolve())
    assert captured["expand_universe"] is True


def test_r14_bridge_shared_0600_token_file_end_to_end(tmp_path, monkeypatch):
    import stat
    import threading
    import urllib.error
    import urllib.request
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/tools"))
    import antigravity_bridge as bridge
    from web.backend.services import dashu_inspector as insp

    monkeypatch.delenv("ANTIGRAVITY_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_ALLOW_UNAUTHENTICATED", raising=False)
    token_file = tmp_path / "data/data_center/antigravity-bridge.token"
    monkeypatch.setenv("AGY_BRIDGE_TOKEN_FILE", str(token_file))

    with patch.object(bridge, "WORKDIR", str(tmp_path)):
        tok = bridge._load_bridge_token(auto_create=True)
    assert len(tok) >= 32
    assert token_file.is_file()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600

    # 权限过宽（0644）的令牌文件必须被桥接端拒收
    token_file.chmod(0o644)
    with patch.object(bridge, "WORKDIR", str(tmp_path)):
        assert bridge._load_bridge_token(auto_create=False) == ""
    token_file.chmod(0o600)

    # 启动真实本地回环 BoundedHTTPServer，通过真实 HTTP 链路完成后端 -> 桥接端到端鉴权诊断验收
    server = bridge.BoundedHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler, max_workers=2)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("ANTIGRAVITY_BRIDGE_URL", f"http://127.0.0.1:{port}/diagnose")
        with patch.object(bridge, "BRIDGE_TOKEN", tok), \
             patch.object(bridge, "_run_agy", return_value="# 端到端诊断成功"):
            # 1) 无令牌请求必须被桥接 401 拒绝
            unauth_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/diagnose",
                data=json.dumps({"prompt": "hi"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(unauth_req, timeout=5)
            assert exc_info.value.code == 401

            # 2) 真实 dashu_inspector._call_ai_engine 读取 0600 共享令牌文件并经真实 HTTP 拿到 antigravity_bridge 结果
            res = insp._call_ai_engine("sys", "user", "fallback")
            assert res["engine"] == "antigravity_bridge"
            assert res["content"] == "# 端到端诊断成功"
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2)


@pytest.mark.parametrize(
    "raw_ndjson,expected_match",
    [
        # ERROR 状态 + 空白 error + 同时携带 response/delta，必须拒绝
        (
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"partial"}}\n'
            '{"event":"result","result":{"status":"ERROR","response":"should not leak","error":"   "}}\n',
            "agy stream error",
        ),
        # ERROR 状态 + 具体错误信息
        (
            '{"event":"result","result":{"status":"ERROR","response":"","error":"bad input"}}\n',
            "bad input",
        ),
        # 仅有 step_update delta 缺少终态 result（中断流），必须拒绝
        (
            '{"event":"init","conversation_id":"c1"}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"unfinished report"}}\n',
            "missing terminal SUCCESS result",
        ),
        # 畸形/非 JSON 协议输出，绝不回退为普通报告
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"broken\n',
            "malformed JSON",
        ),
        # 非标准 JSON 常量（NaN / Infinity / -Infinity）必须拒绝
        (
            '{"event":"init","bad":NaN}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"report"}}\n',
            "malformed JSON",
        ),
        (
            '{"event":"init","bad":Infinity}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"report"}}\n',
            "malformed JSON",
        ),
        # 非对象 JSON 帧必须拒绝
        (
            '["not-an-object"]\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"report"}}\n',
            "non-object JSON frame",
        ),
        # SUCCESS 之后出现尾随 delta 或截断 JSON，必须拒绝（SUCCESS 必须是终态）
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"old report"}}\n'
            '{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"trailing"}}\n',
            "trailing event after terminal result",
        ),
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"old report"}}\n'
            '{"event":"result","result":{"status":"SUCCESS","response":"truncated\n',
            "malformed JSON",
        ),
        # SUCCESS 但 response 与 delta 均为空
        (
            '{"event":"result","result":{"status":"SUCCESS","response":"   "}}\n',
            "empty output",
        ),
    ],
)
def test_antigravity_bridge_stream_parser_rejects_invalid_streams(raw_ndjson, expected_match):
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/tools"))
    import antigravity_bridge as bridge

    with pytest.raises(RuntimeError, match=expected_match):
        bridge._parse_agy_stream_output(raw_ndjson)


def test_antigravity_bridge_stream_parser_preserves_unicode_line_separators():
    """合法 JSON 字符串内包含未转义 U+2028/U+2029 时，按 '\\n' 分割不得破坏 NDJSON。"""
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/tools"))
    import antigravity_bridge as bridge

    # 手工构造包含原始 U+2028 和 U+2029 的合法 JSON 行
    raw = '{"event":"result","result":{"status":"SUCCESS","response":"第一行\u2028第二行\u2029第三行"}}\n'
    assert bridge._parse_agy_stream_output(raw) == "第一行\u2028第二行\u2029第三行"


def test_antigravity_bridge_real_subprocess_lifecycle(tmp_path):
    """使用真实 Python 子进程验证 _run_agy 的命令行参数、stdin NDJSON、非零退出、溢出、空输出与超时进程组清理。"""
    sys.path.insert(0, str(PROJECT_ROOT / "scripts/tools"))
    import antigravity_bridge as bridge

    def _make_fake_agy(name: str, body: str) -> Path:
        p = tmp_path / name
        p.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
        p.chmod(0o755)
        return p

    # 1) 正常成功路径：校验 argv 含 -p= 与 stream-json，stdin 为合法 user NDJSON
    capture_file = tmp_path / "captured.json"
    ok_bin = _make_fake_agy(
        "agy_ok.py",
        f"""
import json, sys
stdin_text = sys.stdin.read()
with open({str(capture_file)!r}, "w", encoding="utf-8") as f:
    json.dump({{"argv": sys.argv[1:], "stdin": stdin_text}}, f, ensure_ascii=False)
print(json.dumps({{"event": "init", "conversation_id": "c1"}}))
print(json.dumps({{"event": "step_update", "step_update": {{"step_type": "agent_response", "text_delta": "# 诊断"}}}}))
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "response": "# 诊断报告\\n内容"}}}}, ensure_ascii=False))
""",
    )
    with patch.object(bridge, "AGY_BIN", str(ok_bin)), \
         patch.object(bridge, "WORKDIR", str(tmp_path)):
        out = bridge._run_agy("系统提示词", "用户快照")

    assert out == "# 诊断报告\n内容"
    cap = json.loads(capture_file.read_text(encoding="utf-8"))
    assert "-p=" in cap["argv"]
    assert cap["argv"][cap["argv"].index("--input-format") + 1] == "stream-json"
    assert cap["argv"][cap["argv"].index("--output-format") + 1] == "stream-json"
    sent = json.loads(cap["stdin"].strip())
    assert sent["event"] == "user"
    assert "系统提示词" in sent["message"]["content"]
    assert "用户快照" in sent["message"]["content"]

    # 2) 非零退出码：即使已输出部分 delta 甚至 result，也必须报错
    nonzero_bin = _make_fake_agy(
        "agy_nonzero.py",
        """
import json, sys
_ = sys.stdin.read()
print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "unfinished"}}))
sys.stderr.write("fatal failure\\n")
sys.exit(1)
""",
    )
    with patch.object(bridge, "AGY_BIN", str(nonzero_bin)), \
         patch.object(bridge, "WORKDIR", str(tmp_path)):
        with pytest.raises(RuntimeError, match="non-zero status \\(1\\)"):
            bridge._run_agy("sys", "user")

    # 3) 空输出：退出码为 0 但 stdout 为空必须报错
    empty_bin = _make_fake_agy(
        "agy_empty.py",
        """
import sys
_ = sys.stdin.read()
sys.exit(0)
""",
    )
    with patch.object(bridge, "AGY_BIN", str(empty_bin)), \
         patch.object(bridge, "WORKDIR", str(tmp_path)):
        with pytest.raises(RuntimeError, match="empty output"):
            bridge._run_agy("sys", "user")

    # 4) 超长输出溢出：超过 MAX_OUTPUT_BYTES 必须报错
    overflow_bin = _make_fake_agy(
        "agy_overflow.py",
        """
import sys
_ = sys.stdin.read()
sys.stdout.write("A" * 4096)
sys.stdout.flush()
""",
    )
    with patch.object(bridge, "AGY_BIN", str(overflow_bin)), \
         patch.object(bridge, "WORKDIR", str(tmp_path)), \
         patch.object(bridge, "MAX_OUTPUT_BYTES", 512):
        with pytest.raises(RuntimeError, match="exceeded size limit"):
            bridge._run_agy("sys", "user")

    # 5) 超时与真实进程组清理：子进程派生后台孙进程并原子落盘 PID，超时后强制断言孙进程已启动且被进程组终止
    child_pid_file = tmp_path / "grandchild.pid"
    child_pid_tmp = tmp_path / "grandchild.pid.tmp"
    timeout_bin = _make_fake_agy(
        "agy_timeout.py",
        f"""
import os, subprocess, sys, time
_ = sys.stdin.read()
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(child_pid_tmp)!r}, "w", encoding="utf-8") as f:
    f.write(str(gc.pid))
os.replace({str(child_pid_tmp)!r}, {str(child_pid_file)!r})
time.sleep(60)
""",
    )
    with patch.object(bridge, "AGY_BIN", str(timeout_bin)), \
         patch.object(bridge, "WORKDIR", str(tmp_path)), \
         patch.object(bridge, "TIMEOUT_SEC", -13):  # TIMEOUT_SEC + 15 == 2s
        with pytest.raises(TimeoutError, match="timed out"):
            bridge._run_agy("sys", "user")

    assert child_pid_file.is_file(), "grandchild pid file was not created before timeout"
    gc_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    with pytest.raises(ProcessLookupError):
        os.kill(gc_pid, 0)
