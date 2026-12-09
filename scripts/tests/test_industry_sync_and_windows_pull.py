# -*- coding: utf-8 -*-
"""Tests for Windows incon/tdxhy pull, market alignment check, local fallback sync, and APIs."""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from scripts.etl import sync_industry_pytdx3 as sync_mod
from scripts.etl import windows_industry_pull as pull_mod
from web.backend.api import system as system_api


def _sample_incon_bytes(extra_lines: str = "") -> bytes:
    text = (
        "#TDXNHY\n"
        "T01|农林牧渔\n"
        "######\n"
        "#TDXRSHY\n"
        "X10|金融\n"
        "X1001|银行\n"
        "X100101|全国性银行\n"
        "X20|半导体\n"
        "X2001|芯片设计\n"
        "X200101|数字芯片\n"
        f"{extra_lines}"
        "######\n"
    )
    return text.encode("gbk")


def _sample_tdxhy_bytes(rows_count: int = 4100) -> bytes:
    lines = [
        "0|000001|T0101|000001||X100101",
        "1|600000|T0101|600000||X100101",
        "0|001381|T0201|001381||X200101",
    ]
    for i in range(rows_count):
        code = f"{300000 + i:06d}"
        lines.append(f"0|{code}|T0101|{code}||X100101")
    return ("\r\n".join(lines) + "\r\n").encode("gbk")


def _make_remote_entry(path: str, raw: bytes) -> dict:
    return {
        "path": path,
        "length": len(raw),
        "mtime": "2026-11-24 16:00:00",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "b64": base64.b64encode(raw).decode("ascii"),
    }


def _create_temp_market_db(path: Path, *, day: str = "2026-11-24") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE market_raw_daily (
                ts_code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL,
                PRIMARY KEY (ts_code, trade_date)
            );
            CREATE TABLE records (
                source TEXT NOT NULL,
                source_key TEXT NOT NULL,
                ts_code TEXT NOT NULL,
                payload TEXT
            );
            CREATE TABLE daily_price (
                ts_code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL
            );
            """
        )
        # Active stocks on 2026-11-24: 000001.SZ, 600000.SH, 001381.SZ (new)
        conn.execute("INSERT INTO market_raw_daily VALUES ('000001.SZ', '2020-01-02', 10.0)")
        conn.execute("INSERT INTO market_raw_daily VALUES ('000001.SZ', ?, 11.5)", (day,))
        conn.execute("INSERT INTO market_raw_daily VALUES ('600000.SH', '2020-01-02', 8.0)")
        conn.execute("INSERT INTO market_raw_daily VALUES ('600000.SH', ?, 9.5)", (day,))
        conn.execute("INSERT INTO market_raw_daily VALUES ('001381.SZ', ?, 25.0)", (day,))
        # Delisted stock with historical prices, absent on latest day
        conn.execute("INSERT INTO market_raw_daily VALUES ('300344.SZ', '2026-04-21', 1.2)")

        key = day.replace("-", "")
        conn.execute(
            "INSERT INTO records VALUES ('daily', ?, '000001.SZ', ?)",
            (key, json.dumps({"ts_code": "000001.SZ", "name": "平安银行", "status": "traded"})),
        )
        conn.execute(
            "INSERT INTO records VALUES ('daily', ?, '600000.SH', ?)",
            (key, json.dumps({"ts_code": "600000.SH", "name": "浦发银行", "status": "traded"})),
        )
        conn.execute(
            "INSERT INTO records VALUES ('daily', ?, '001381.SZ', ?)",
            (key, json.dumps({"ts_code": "001381.SZ", "name": "皇冠新材", "status": "traded"})),
        )
        conn.commit()
    finally:
        conn.close()


def test_pull_from_windows_success_and_meta(tmp_path, monkeypatch):
    incon_raw = _sample_incon_bytes()
    hy_raw = _sample_tdxhy_bytes(4100)
    payload = {
        "incon": _make_remote_entry(r"D:\Stocks\TDX\incon.dat", incon_raw),
        "tdxhy_cfg": _make_remote_entry(r"D:\Stocks\TDX\T0002\hq_cache\tdxhy.cfg", hy_raw),
    }
    monkeypatch.setattr(pull_mod, "_run_windows_powershell", lambda host, script, timeout=25: json.dumps(payload))

    res = pull_mod.pull_from_windows(tmp_path)
    assert res["status"] == "success"
    assert res["incon"]["rshy_counts"] == {"l1": 2, "l2": 2, "l3": 2}
    assert res["tdxhy_cfg"]["row_count"] == 4103
    assert (tmp_path / "data" / "incon.dat").read_bytes() == incon_raw
    assert (tmp_path / "data" / "tdxhy.cfg").read_bytes() == hy_raw

    meta = json.loads((tmp_path / "data" / "incon_meta.json").read_text(encoding="utf-8"))
    assert meta["source"] == "windows_auto"
    assert meta["incon"]["sha256"] == hashlib.sha256(incon_raw).hexdigest()
    assert meta["tdxhy_cfg"]["row_count"] == 4103


def test_pull_from_windows_rejects_invalid_incon_without_overwriting(tmp_path, monkeypatch):
    valid_incon = _sample_incon_bytes()
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "incon.dat").write_bytes(valid_incon)

    bad_incon = b"#TDXNHY\nT01|OnlyNHY\n######\n"
    payload = {
        "incon": _make_remote_entry(r"D:\Stocks\TDX\incon.dat", bad_incon),
        "tdxhy_cfg": None,
    }
    monkeypatch.setattr(pull_mod, "_run_windows_powershell", lambda host, script, timeout=25: json.dumps(payload))

    with pytest.raises(ValueError, match="TDXRSHY"):
        pull_mod.pull_from_windows(tmp_path)

    assert (tmp_path / "data" / "incon.dat").read_bytes() == valid_incon


def test_pull_from_windows_ssh_failure_raises_clear_error(tmp_path, monkeypatch):
    def fail_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 255, stdout="", stderr="ssh: connect to host windows timed out")

    monkeypatch.setattr(pull_mod.subprocess, "run", fail_run)
    with pytest.raises(RuntimeError, match="连接 Windows 主机"):
        pull_mod.pull_from_windows(tmp_path)


def test_compute_industry_market_alignment_distinguishes_new_delisted_and_pending(tmp_path):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    _create_temp_market_db(tmp_path / "data" / "market.db")

    user_db = tmp_path / "data" / "user_data.db"
    uconn = sqlite3.connect(user_db)
    try:
        uconn.execute(
            "CREATE TABLE stock_industry (ts_code TEXT PRIMARY KEY, name TEXT, synced_at TEXT)"
        )
        uconn.executemany(
            "INSERT INTO stock_industry VALUES (?, ?, ?)",
            [
                ("000001.SZ", "平安银行", "2026-04-09 15:51:46"),
                ("600000.SH", "浦发银行", "2026-04-09 15:51:46"),
                ("300344.SZ", "立方退", "2026-04-09 15:51:46"),   # has historical price -> delisted
                ("301661.SZ", "待上市新股", "2026-04-09 15:51:46"),  # no price history -> pending IPO
            ],
        )
        uconn.commit()
    finally:
        uconn.close()

    res = pull_mod.compute_industry_market_alignment(tmp_path)
    assert res["available"] is True
    assert res["latest_trade_date"] == "2026-11-24"
    assert res["industry_count"] == 4
    assert res["market_active_count"] == 3
    assert res["data_center_union_count"] == 5
    assert res["aligned"] is False
    assert res["missing_new_count"] == 1
    assert res["missing_new_samples"][0]["ts_code"] == "001381.SZ"
    assert res["stale_delisted_count"] == 1
    assert res["stale_delisted_samples"][0]["ts_code"] == "300344.SZ"
    assert res["pending_ipo_count"] == 1
    assert res["pending_ipo_samples"][0]["ts_code"] == "301661.SZ"


def test_sync_industry_local_fallback_bind_mount_safe_and_anti_regression(tmp_path, monkeypatch):
    market_db = tmp_path / "market.db"
    _create_temp_market_db(market_db)

    incon_path = tmp_path / "incon.dat"
    incon_path.write_bytes(_sample_incon_bytes())

    # 600000.SH uses unknown X000101 in tdxhy.cfg to verify anti-regression keeps old CSV industry
    hy_path = tmp_path / "tdxhy.cfg"
    hy_path.write_bytes(
        (
            "0|000001|T0101|000001||X100101\r\n"
            "1|600000|T0001|600000||X000101\r\n"
            "0|001381|T0201|001381||X200101\r\n"
        ).encode("gbk")
    )

    out_csv = tmp_path / "stock_industry_base.csv"
    out_csv.write_text(
        "ts_code,name,tdx_l1,tdx_l2,tdx_l3,anchor_industry,list_date\n"
        "000001.SZ,平安银行,金融,银行,全国性银行,银行,19910403\n"
        "600000.SH,浦发银行,金融,银行,全国性银行,银行,\n"
        "300344.SZ,立方退,软件,软件服务,基础软件,软件服务,20130101\n",
        encoding="utf-8-sig",
    )

    # Force online pytdx3 to fail -> must fallback to market.db + tdxhy.cfg
    monkeypatch.setattr(sync_mod, "_fetch_online_pytdx3", lambda **kwargs: (_ for _ in ()).throw(ConnectionError("offline")))

    # Simulate Docker single-file bind mount EBUSY on os.replace(tmp, out_csv)
    real_replace = os.replace

    def ebusy_replace(src, dst, *args, **kwargs):
        if str(dst) == str(out_csv):
            raise OSError(errno.EBUSY, "Device or resource busy")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(sync_mod.os, "replace", ebusy_replace)

    report_path = tmp_path / "report.json"
    res = sync_mod.sync_industry(
        incon_path=str(incon_path),
        output_path=str(out_csv),
        builtin_path=str(tmp_path / "no_builtin.json"),
        report_path=str(report_path),
        tdxhy_fallback_path=str(hy_path),
        market_db_path=str(market_db),
        min_stocks=1,
    )
    assert res["status"] == "success"
    assert res["roster_source"] == "local_fallback"
    assert res["added_count"] == 1
    assert res["added_stocks"][0]["ts_code"] == "001381.SZ"
    assert res["removed_count"] == 1
    assert res["removed_stocks"][0]["ts_code"] == "300344.SZ"
    assert len(res["unknown_codes"]) >= 1
    assert not (tmp_path / "stock_industry_base.csv.tmp").exists()

    import pandas as pd
    df = pd.read_csv(out_csv, dtype=str).fillna("")
    row_600000 = df[df["ts_code"] == "600000.SH"].iloc[0]
    assert row_600000["tdx_l1"] == "金融"  # anti-regression kept old industry
    assert row_600000["list_date"] == "20200102"  # backfilled from market.db
    row_001381 = df[df["ts_code"] == "001381.SZ"].iloc[0]
    assert row_001381["tdx_l1"] == "半导体"
    assert row_001381["list_date"] == "20261124"


def test_sync_industry_min_stocks_guard_prevents_overwrite(tmp_path, monkeypatch):
    market_db = tmp_path / "market.db"
    _create_temp_market_db(market_db)
    incon_path = tmp_path / "incon.dat"
    incon_path.write_bytes(_sample_incon_bytes())
    hy_path = tmp_path / "tdxhy.cfg"
    hy_path.write_bytes(_sample_tdxhy_bytes(10))

    out_csv = tmp_path / "stock_industry_base.csv"
    original = "ts_code,name,tdx_l1,tdx_l2,tdx_l3,anchor_industry,list_date\n000001.SZ,平安银行,金融,银行,全国性银行,银行,19910403\n"
    out_csv.write_text(original, encoding="utf-8-sig")

    monkeypatch.setattr(sync_mod, "_fetch_online_pytdx3", lambda **kwargs: (_ for _ in ()).throw(ConnectionError("offline")))
    res = sync_mod.sync_industry(
        incon_path=str(incon_path),
        output_path=str(out_csv),
        tdxhy_fallback_path=str(hy_path),
        market_db_path=str(market_db),
        min_stocks=4500,
    )
    assert res["status"] == "error"
    assert "安全下限" in res["message"]
    assert out_csv.read_text(encoding="utf-8-sig") == original


def test_write_csv_bind_mount_safe_handles_readonly_parent_dir(tmp_path):
    import pandas as pd

    ro_dir = tmp_path / "ro_app"
    ro_dir.mkdir()
    target = ro_dir / "stock_industry_base.csv"
    target.write_text("stale\n", encoding="utf-8")

    # Lock parent dir to 0o555 while keeping target file writable (like Docker /app bind mount)
    os.chmod(ro_dir, 0o555)
    try:
        df = pd.DataFrame([{"ts_code": "000001.SZ", "name": "平安银行"}])
        sync_mod._write_csv_bind_mount_safe(df, str(target))
        content = target.read_text(encoding="utf-8-sig")
        assert "000001.SZ" in content
        assert "平安银行" in content
    finally:
        os.chmod(ro_dir, 0o755)


def test_industry_api_routes_upload_sync_and_windows_pull(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "tdx_rshy_dict.json").write_text(
        json.dumps({"l1": {"X10": "金融"}, "l2": {"X1001": "银行"}, "l3": {"X100101": "全国性银行"}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(system_api, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(system_api, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(system_api, "MARKET_DB_PATH", str(data_dir / "market.db"))
    monkeypatch.setitem(system_api.SYNC_INDUSTRY_STATE, "status", "idle")
    monkeypatch.setitem(system_api.SYNC_INDUSTRY_STATE, "last_error", None)

    sync_calls = []
    monkeypatch.setattr(system_api, "run_sync_industry_script", lambda: sync_calls.append("ran"))

    from web.backend.main import app
    with TestClient(app) as client:
        # 1. Even without incon.dat, builtin dict allows /api/system/sync-industry
        res_sync = client.post("/api/system/sync-industry")
        assert res_sync.status_code == 200
        assert res_sync.json()["status"] == "success"
        assert sync_calls == ["ran"]

        # Reset state after mocked sync task
        system_api.SYNC_INDUSTRY_STATE["status"] = "idle"
        sync_calls.clear()

        # 2. Upload valid incon.dat -> saves & auto-triggers sync
        valid_incon = _sample_incon_bytes()
        res_up = client.post(
            "/api/system/upload-industry-mapping",
            files={"file": ("incon.dat", valid_incon, "application/octet-stream")},
        )
        assert res_up.status_code == 200
        body = res_up.json()
        assert body["status"] == "success"
        assert body["auto_sync_started"] is True
        assert (data_dir / "incon.dat").read_bytes() == valid_incon
        assert sync_calls == ["ran"]

        system_api.SYNC_INDUSTRY_STATE["status"] = "idle"

        # 3. Upload invalid .dat -> must warn and NOT overwrite existing valid incon.dat
        res_bad = client.post(
            "/api/system/upload-industry-mapping",
            files={"file": ("incon.dat", b"INVALID_FILE", "application/octet-stream")},
        )
        assert res_bad.status_code == 200
        assert res_bad.json()["status"] == "warning"
        assert res_bad.json()["auto_sync_started"] is False
        assert (data_dir / "incon.dat").read_bytes() == valid_incon

        # 4. Pull Windows industry -> queues request & status endpoint tracks request_id lifecycle
        res_pull = client.post("/api/system/pull-windows-industry", json={"auto_sync": True})
        assert res_pull.status_code == 200
        pull_body = res_pull.json()
        assert pull_body["status"] == "success"
        req_id = pull_body["data"]["id"]

        st1 = client.get(f"/api/system/sync-industry/status?request_id={req_id}").json()["data"]
        assert st1["status"] == "running"
        assert st1["stage"] == "queued"

        req_path = data_dir / "data_center" / "industry-pull-request.json"
        req_obj = json.loads(req_path.read_text(encoding="utf-8"))
        req_obj.update({"status": "done", "stage": "done", "message": "Windows 拉取与同步完成", "finished_at": "2026-11-24 18:40:00"})
        req_path.write_text(json.dumps(req_obj), encoding="utf-8")

        st2 = client.get(f"/api/system/sync-industry/status?request_id={req_id}").json()["data"]
        assert st2["status"] == "idle"
        assert st2["stage"] == "done"
        assert st2["message"] == "Windows 拉取与同步完成"

        # 5. Incon status reflects metadata
        inc_st = client.get("/api/system/incon-status").json()
        assert inc_st["exists"] is True
        assert inc_st["source"] == "manual_upload"
        assert inc_st["rshy_counts"] == {"l1": 2, "l2": 2, "l3": 2}


def test_online_industry_priority_over_local_tdxhy_cache(tmp_path, monkeypatch):
    import pandas as pd

    incon_path = tmp_path / "incon.dat"
    incon_path.write_bytes(_sample_incon_bytes())

    # 30 stocks where both online (X200101 -> 半导体) and local (X100101 -> 金融)
    # have non-empty but different tdx_code, plus 1 stock where online is empty
    # and must be filled from local cache.
    online_rows = [
        {"market": 0, "code": f"{i:06d}", "tdx_code": "X200101"}
        for i in range(1, 31)
    ] + [
        {"market": 0, "code": "000031", "tdx_code": ""},
    ]
    local_lines = [
        f"0|{i:06d}|T0101|{i:06d}||X100101" for i in range(1, 32)
    ]
    hy_path = tmp_path / "tdxhy.cfg"
    hy_path.write_bytes(("\r\n".join(local_lines) + "\r\n").encode("gbk"))

    df_a_online = pd.DataFrame(
        [{"market": 0, "code": f"{i:06d}", "name": f"股票{i}"} for i in range(1, 32)]
    )
    df_ind_online = pd.DataFrame(online_rows)
    monkeypatch.setattr(
        sync_mod,
        "_fetch_online_pytdx3",
        lambda **kwargs: (df_a_online, df_ind_online),
    )

    out_csv = tmp_path / "stock_industry_base.csv"
    res = sync_mod.sync_industry(
        incon_path=str(incon_path),
        output_path=str(out_csv),
        builtin_path=str(tmp_path / "no_builtin.json"),
        report_path=str(tmp_path / "report.json"),
        tdxhy_fallback_path=str(hy_path),
        market_db_path=str(tmp_path / "missing_market.db"),
        min_stocks=1,
    )
    assert res["status"] == "success"
    assert res["roster_source"] == "pytdx3_online"

    df = pd.read_csv(out_csv, dtype=str).fillna("")
    by_code = {r["ts_code"]: r["tdx_l1"] for _, r in df.iterrows()}
    for i in range(1, 31):
        assert by_code[f"{i:06d}.SZ"] == "半导体", f"stock {i:06d}.SZ regressed to local cache"
    assert by_code["000031.SZ"] == "金融"
