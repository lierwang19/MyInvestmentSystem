"""Regression tests for SQLite durability, read-only separation, graceful stop, and backup tooling."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from scripts.tools import backup_user_db
from scripts.tools.backup_user_db import create_user_backup, verify_backup_archive
from web.backend import database, scheduler


def _init_minimal_user_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT, cash_balance REAL, created_at TEXT);
            CREATE TABLE brokers (id TEXT PRIMARY KEY, name TEXT);
            CREATE TABLE holdings (account_id TEXT, ts_code TEXT, quantity REAL, cost_price REAL);
            CREATE TABLE transactions (account_id TEXT, ts_code TEXT, trans_type TEXT, date TEXT);
            CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO accounts (id, name, cash_balance, created_at) VALUES ('acc-1', 'Main', 10000.0, '2026-01-01');
            INSERT INTO brokers (id, name) VALUES ('brk-1', 'Default');
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_user_db_uses_synchronous_full_and_readonly_has_busy_timeout(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)
    monkeypatch.setattr(database, "DB_PATH", str(user_db))

    with database.get_db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000

    with database.get_db_readonly() as rconn:
        assert rconn is not None
        assert rconn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert rconn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
        with pytest.raises(sqlite3.OperationalError):
            rconn.execute("INSERT INTO system_settings(key, value) VALUES ('x', 'y')")


def test_reference_db_keeps_synchronous_normal(tmp_path, monkeypatch):
    ref_db = tmp_path / "reference_data.db"
    monkeypatch.setattr(database, "REFERENCE_DB_PATH", str(ref_db))

    with database.get_reference_db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL

    with database.get_reference_db_readonly() as rconn:
        assert rconn is not None
        assert rconn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert rconn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000


def test_market_db_readonly_applies_performance_pragmas_and_keeps_fd_binding(tmp_path, monkeypatch):
    market_db = tmp_path / "market.db"
    conn = sqlite3.connect(market_db)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(database, "MARKET_DB_PATH", str(market_db))
    monkeypatch.setenv("MARKET_DB_CACHE_KB", "16384")
    monkeypatch.setenv("MARKET_DB_MMAP_BYTES", "0")
    with database.get_market_db() as baseline_conn:
        assert baseline_conn is not None
        baseline_verified = database.verify_bound_market_db_connection(baseline_conn, db_path=str(market_db))

    monkeypatch.setenv("MARKET_DB_MMAP_BYTES", "67108864")
    with database.get_market_db() as mconn:
        assert mconn is not None
        assert mconn.execute("PRAGMA query_only").fetchone()[0] == 1
        assert mconn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
        assert mconn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
        assert mconn.execute("PRAGMA cache_size").fetchone()[0] == -16384
        assert mconn.execute("PRAGMA mmap_size").fetchone()[0] == 67108864
        assert mconn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
        verified = database.verify_bound_market_db_connection(mconn, db_path=str(market_db))
        assert (verified is not None) == (baseline_verified is not None)


def test_scheduler_readonly_queries_strictly_use_get_db_readonly(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)
    monkeypatch.setattr(database, "DB_PATH", str(user_db))

    job_id = next(iter(scheduler.DEFAULT_SCHEDULES))
    assert scheduler.save_schedule_config(
        {job_id: {"enabled": True, "hour": 17, "minute": 15}}
    )

    persisted = {
        job_id: {
            "date": "20261206",
            "time": "17:15",
            "updated_at": "2026-12-06T17:15:01+08:00",
            "status": "ok",
            "detail": "persisted-ok",
        }
    }
    with database.get_db() as wconn:
        wconn.execute(
            "INSERT OR REPLACE INTO system_settings(key, value) VALUES ('scheduler_last_run', ?)",
            (json.dumps(persisted, ensure_ascii=False),),
        )
        wconn.commit()

    monkeypatch.setattr(scheduler, "SCHEDULER_LAST_RUN", {})
    rw_calls = 0

    def _forbid_rw():
        nonlocal rw_calls
        rw_calls += 1
        raise AssertionError("readonly scheduler path must not call get_db()")

    with patch("web.backend.database.get_db", side_effect=_forbid_rw):
        cfg = scheduler.get_schedule_config()
        assert cfg[job_id]["hour"] == 17
        assert cfg[job_id]["minute"] == 15

        snap = scheduler.get_last_run_snapshot()
        assert snap[job_id]["detail"] == "persisted-ok"

    assert rw_calls == 0


def test_backup_user_db_creates_verified_archive_and_rotates_deterministically(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)

    fake_root = tmp_path / "repo"
    (fake_root / "config").mkdir(parents=True)
    (fake_root / "config" / "scoring.yaml").write_text("version: 1\n", encoding="utf-8")

    timestamps = iter(["20261206_100001", "20261206_100002", "20261206_100003"])
    monkeypatch.setattr(backup_user_db, "sh_compact_timestamp", lambda: next(timestamps))

    out_dir = tmp_path / "backups"
    res1 = create_user_backup(db_path=user_db, out_dir=out_dir, project_root=fake_root, keep=2, prefix="b_")
    assert res1["verified"] is True
    assert res1["integrity_verified"] is True
    assert "data/user_data.db" in res1["members"]
    assert "config/scoring.yaml" in res1["members"]

    create_user_backup(db_path=user_db, out_dir=out_dir, project_root=fake_root, keep=2, prefix="b_")
    res3 = create_user_backup(db_path=user_db, out_dir=out_dir, project_root=fake_root, keep=2, prefix="b_")

    remaining = sorted(p.name for p in out_dir.glob("b_*.zip"))
    assert remaining == ["b_20261206_100002.zip", "b_20261206_100003.zip"]
    assert len(res3["removed"]) == 1
    assert Path(res3["removed"][0]).name == "b_20261206_100001.zip"
    assert verify_backup_archive(Path(res3["archive"]))["integrity_verified"] is True


def test_backup_same_second_keep_one_preserves_newest_archive(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)
    monkeypatch.setattr(backup_user_db, "sh_compact_timestamp", lambda: "20261206_120000")

    out_dir = tmp_path / "backups"
    last_res = None
    for i in range(1, 4):
        conn = sqlite3.connect(user_db)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO system_settings(key, value) VALUES ('backup_seq', ?)",
                (str(i),),
            )
            conn.commit()
        finally:
            conn.close()
        last_res = create_user_backup(db_path=user_db, out_dir=out_dir, project_root=tmp_path, keep=1, prefix="b_")
        archive_path = Path(last_res["archive"])
        assert archive_path.is_file()
        assert len(list(out_dir.glob("b_*.zip"))) == 1

    assert last_res is not None
    final_archive = Path(last_res["archive"])
    assert verify_backup_archive(final_archive)["integrity_verified"] is True
    with zipfile.ZipFile(final_archive, "r") as zf:
        extracted = tmp_path / "latest.db"
        extracted.write_bytes(zf.read("data/user_data.db"))
    check = sqlite3.connect(extracted)
    try:
        assert check.execute("SELECT value FROM system_settings WHERE key = 'backup_seq'").fetchone() == ("3",)
    finally:
        check.close()


def test_backup_captures_uncheckpointed_wal_commits(tmp_path):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)

    # Pin an open read transaction so new WAL commits stay uncheckpointed.
    reader = sqlite3.connect(user_db.resolve().as_uri() + "?mode=ro", uri=True)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM accounts").fetchone()
    try:
        writer = sqlite3.connect(user_db)
        try:
            writer.execute(
                "INSERT INTO accounts (id, name, cash_balance, created_at) VALUES ('acc-wal', 'WAL', 8888.0, '2026-12-06')"
            )
            writer.commit()
        finally:
            writer.close()

        out_dir = tmp_path / "backups"
        res = create_user_backup(db_path=user_db, out_dir=out_dir, project_root=tmp_path, keep=5)
        with zipfile.ZipFile(res["archive"], "r") as zf:
            extracted = tmp_path / "restored.db"
            extracted.write_bytes(zf.read("data/user_data.db"))
        check = sqlite3.connect(extracted)
        try:
            row = check.execute("SELECT cash_balance FROM accounts WHERE id = 'acc-wal'").fetchone()
            assert row == (8888.0,)
        finally:
            check.close()
    finally:
        reader.close()


def test_backup_skips_symlinked_config_even_inside_project(tmp_path):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)

    fake_root = tmp_path / "repo"
    (fake_root / "config").mkdir(parents=True)
    secret = fake_root / "config" / "secret_host.json"
    secret.write_text('{"token": "do-not-export"}\n', encoding="utf-8")
    (fake_root / "config" / "scoring.yaml").symlink_to(secret)

    res = create_user_backup(db_path=user_db, out_dir=tmp_path / "backups", project_root=fake_root, keep=5)
    assert "config/scoring.yaml" not in res["members"]


def test_verify_backup_rejects_corrupted_zip_and_manifest_mismatch(tmp_path):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)
    fake_root = tmp_path / "repo"
    (fake_root / "config").mkdir(parents=True)
    (fake_root / "config" / "scoring.yaml").write_text("version: 1\n", encoding="utf-8")

    res = create_user_backup(db_path=user_db, out_dir=tmp_path / "backups", project_root=fake_root, keep=5)
    archive = Path(res["archive"])

    # Build an archive whose manifest omits an existing config member.
    mismatched = tmp_path / "mismatch.zip"
    with zipfile.ZipFile(archive, "r") as src, zipfile.ZipFile(mismatched, "w") as dst:
        for item in src.infolist():
            if item.filename == "backup_manifest.json":
                dst.writestr(item.filename, json.dumps({"included_configs": []}))
            else:
                dst.writestr(item.filename, src.read(item.filename))
    with pytest.raises(ValueError, match="Manifest config list mismatch"):
        verify_backup_archive(mismatched)

    # Corrupt a byte inside the compressed payload to trigger CRC failure.
    corrupted = tmp_path / "corrupted.zip"
    raw = bytearray(archive.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    corrupted.write_bytes(bytes(raw))
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        verify_backup_archive(corrupted)


def test_backup_cleans_first_temp_file_when_second_mkstemp_fails(tmp_path, monkeypatch):
    user_db = tmp_path / "user_data.db"
    _init_minimal_user_db(user_db)
    out_dir = tmp_path / "backups"

    real_mkstemp = tempfile.mkstemp
    calls = 0

    def _flaky_mkstemp(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated ENOSPC")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(backup_user_db.tempfile, "mkstemp", _flaky_mkstemp)
    with pytest.raises(OSError, match="simulated ENOSPC"):
        create_user_backup(db_path=user_db, out_dir=out_dir, project_root=tmp_path, keep=5)

    leftovers = [p.name for p in out_dir.iterdir() if p.name != ".backup_user_db.lock"]
    assert leftovers == []


def test_compose_workstation_sets_backend_stop_grace_period():
    compose_path = Path(__file__).resolve().parents[1] / "compose.workstation.yml"
    compose_data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    assert compose_data["services"]["backend"]["stop_grace_period"] == "45s"
