# -*- coding: utf-8 -*-
"""Docker 单文件 bind mount 兼容性回归。

挂载点上的 os.replace 会抛 EBUSY/EXDEV，必须回退 shutil.copyfile 覆盖并清理 .tmp；
宿主机缺失文件被 Docker 误建成目录时，必须显式报错而不是把临时文件移进目录。
"""
import errno
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from scripts.etl import make_market_enriched_from_db as enriched
from web.backend.api import stock_pool


def _patch_replace_busy(monkeypatch, target: Path):
    """让针对 target 的 os.replace 抛 EBUSY（模拟挂载点），其余调用走真实实现。"""
    real_replace = os.replace

    def busy_replace(src, dst, *args, **kwargs):
        if str(dst) == str(target):
            raise OSError(errno.EBUSY, "Device or resource busy")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", busy_replace)


def _fake_rebuild_run(fresh: str):
    def fake_run(cmd, **kwargs):
        Path(cmd[cmd.index("--out") + 1]).write_text(fresh, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    return fake_run


def test_rebuild_enriched_csv_ebusy_falls_back_to_copyfile(tmp_path, monkeypatch):
    base = tmp_path / "stock_industry_base.csv"
    base.write_text("ts_code\n000001.SZ\n", encoding="utf-8")
    db_file = tmp_path / "market.db"
    db_file.write_bytes(b"")
    enriched_path = tmp_path / "market_enriched.csv"
    enriched_path.write_text("stale-content\n", encoding="utf-8")
    fresh = "ts_code,name\n000001.SZ,Ping An Bank\n"

    monkeypatch.setattr(stock_pool, "MARKET_DB_PATH", str(db_file))
    monkeypatch.setattr(stock_pool, "subprocess", SimpleNamespace(run=_fake_rebuild_run(fresh)))
    _patch_replace_busy(monkeypatch, enriched_path)

    stock_pool._rebuild_enriched_csv(str(base), str(enriched_path))

    assert enriched_path.read_text(encoding="utf-8") == fresh
    assert not (tmp_path / "market_enriched.csv.tmp").exists()


def test_rebuild_enriched_csv_rejects_directory_mount(tmp_path, monkeypatch):
    base = tmp_path / "stock_industry_base.csv"
    base.write_text("ts_code\n000001.SZ\n", encoding="utf-8")
    db_file = tmp_path / "market.db"
    db_file.write_bytes(b"")
    enriched_dir = tmp_path / "market_enriched.csv"
    enriched_dir.mkdir()

    monkeypatch.setattr(stock_pool, "MARKET_DB_PATH", str(db_file))
    monkeypatch.setattr(stock_pool, "subprocess", SimpleNamespace(run=_fake_rebuild_run("fresh\n")))

    with pytest.raises(HTTPException) as exc:
        stock_pool._rebuild_enriched_csv(str(base), str(enriched_dir))

    assert exc.value.status_code == 500
    assert "误挂载为目录" in exc.value.detail
    # finally 必须清掉残留临时文件，且目录本身保持为空。
    assert not (tmp_path / "market_enriched.csv.tmp").exists()
    assert list(enriched_dir.iterdir()) == []


def _prepare_etl_inputs(tmp_path: Path):
    base = tmp_path / "base.csv"
    base.write_text("ts_code,name,tdx_l1\n000001.SZ,Ping An Bank,Banking\n", encoding="utf-8")
    db = tmp_path / "market.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE daily_price (ts_code TEXT, trade_date TEXT, open REAL, high REAL,"
        " low REAL, close REAL, volume REAL, amount REAL)"
    )
    conn.execute("INSERT INTO daily_price VALUES ('000001.SZ','2026-11-17',10,11,9,10.5,100,1000)")
    conn.commit()
    conn.close()
    return base, db


def test_etl_main_ebusy_falls_back_to_copyfile(tmp_path, monkeypatch):
    base, db = _prepare_etl_inputs(tmp_path)
    out = tmp_path / "market_enriched.csv"
    out.write_text("stale-content\n", encoding="utf-8")

    monkeypatch.setattr(
        sys, "argv",
        ["make_market_enriched_from_db.py", "--base", str(base), "--db", str(db),
         "--out", str(out), "--use-tushare", "0"],
    )
    _patch_replace_busy(monkeypatch, out)

    enriched.main()

    content = out.read_text(encoding="utf-8-sig")
    assert content.startswith("ts_code")
    assert "000001.SZ" in content
    assert list(tmp_path.glob("market_enriched.csv.tmp*")) == []


def test_etl_main_rejects_directory_output(tmp_path, monkeypatch):
    base, db = _prepare_etl_inputs(tmp_path)
    out_dir = tmp_path / "market_enriched.csv"
    out_dir.mkdir()

    monkeypatch.setattr(
        sys, "argv",
        ["make_market_enriched_from_db.py", "--base", str(base), "--db", str(db),
         "--out", str(out_dir), "--use-tushare", "0"],
    )

    with pytest.raises(IsADirectoryError) as exc:
        enriched.main()

    assert "Docker" in str(exc.value)
    assert list(out_dir.iterdir()) == []
