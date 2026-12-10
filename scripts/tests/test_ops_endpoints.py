# -*- coding: utf-8 -*-
"""后端数据与运维接口及三库迁移单元测试：data-health、scheduler-config、logs、legacy migration。"""
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime

from web.backend.api import system as system_api
from web.backend.database import migrate_legacy_reference_tables


def test_data_health_reads_canonical_tables_and_sorts_logs_by_mtime(tmp_path, monkeypatch):
    market_db = tmp_path / "market.db"
    user_db = tmp_path / "user_data.db"
    ref_db = tmp_path / "reference_data.db"
    logs_dir = tmp_path / "logs"
    config_dir = tmp_path / "config"
    logs_dir.mkdir()
    config_dir.mkdir()
    (config_dir / "scoring.yaml").write_text("positives: {}\n", encoding="utf-8")

    # 构建正式表 market_raw_daily / market_valuation / stock_rps_daily
    mcon = sqlite3.connect(market_db)
    mcon.execute("CREATE TABLE market_raw_daily (ts_code TEXT, trade_date TEXT)")
    mcon.executemany(
        "INSERT INTO market_raw_daily VALUES (?, ?)",
        [("000001.SZ", "2020-01-02"), ("000001.SZ", "2026-11-25"), ("600000.SH", "2026-11-25")],
    )
    mcon.execute("CREATE TABLE market_valuation (ts_code TEXT, trade_date TEXT)")
    mcon.execute("INSERT INTO market_valuation VALUES ('000001.SZ', '2026-11-25')")
    mcon.execute("CREATE TABLE stock_rps_daily (ts_code TEXT, trade_date TEXT)")
    mcon.execute("INSERT INTO stock_rps_daily VALUES ('000001.SZ', '2026-11-25')")
    mcon.commit()
    mcon.close()

    # 构建最小 user_data.db
    ucon = sqlite3.connect(user_db)
    for tbl in ["accounts", "brokers", "holdings"]:
        ucon.execute(f"CREATE TABLE {tbl} (id INTEGER)")
    ucon.execute("INSERT INTO accounts VALUES (1)")
    ucon.commit()
    ucon.close()

    # 构建独立 reference_data.db
    rcon = sqlite3.connect(ref_db)
    for tbl in ["fx_rates", "hk_stocks", "industry_valuation_daily", "industry_valuation_summary", "ipo_calendar", "reference_price_cache"]:
        rcon.execute(f"CREATE TABLE {tbl} (id INTEGER)")
    rcon.execute("INSERT INTO fx_rates VALUES (1), (2)")
    rcon.commit()
    rcon.close()

    # 构建两个日志：字母序靠前的更新、字母序靠后的更旧
    older = logs_dir / "z_old.log"
    newer = logs_dir / "a_new.log"
    older.write_text("old\n", encoding="utf-8")
    newer.write_text("new1\nnew2\n", encoding="utf-8")
    now = time.time()
    os.utime(older, (now - 3600, now - 3600))
    os.utime(newer, (now, now))

    @contextmanager
    def fake_market_db():
        c = sqlite3.connect(market_db)
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def fake_user_db():
        c = sqlite3.connect(user_db)
        try:
            yield c
        finally:
            c.close()

    @contextmanager
    def fake_ref_db():
        c = sqlite3.connect(ref_db)
        try:
            yield c
        finally:
            c.close()

    monkeypatch.setattr(system_api, "PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(system_api, "MARKET_DB_PATH", str(market_db))
    monkeypatch.setattr(system_api, "USER_DB_PATH", str(user_db))
    monkeypatch.setattr(system_api, "REFERENCE_DB_PATH", str(ref_db))
    monkeypatch.setattr("web.backend.database.get_market_db", fake_market_db)
    monkeypatch.setattr("web.backend.database.get_db", fake_user_db)
    monkeypatch.setattr("web.backend.database.get_reference_db", fake_ref_db)

    res = system_api.get_data_health()
    assert res["status"] == "success"
    data = res["data"]
    assert data["market_db"]["canonical_table"] is True
    assert data["market_db"]["daily_price_earliest"] == "2020-01-02"
    assert data["market_db"]["daily_price_latest"] == "2026-11-25"
    assert data["market_db"]["daily_price_stocks"] == 2
    assert data["market_db"]["market_valuation_latest"] == "2026-11-25"
    assert data["market_db"]["market_valuation_stocks"] == 1
    assert data["market_db"]["stock_rps_latest"] == "2026-11-25"
    assert data["user_data_db"]["tables"]["accounts"] == 1
    assert data["reference_db"]["exists"] is True
    assert data["reference_db"]["tables"]["fx_rates"] == 2
    assert data["recent_logs"] == ["a_new.log", "z_old.log"]
    assert data["log_files"][0]["name"] == "a_new.log"
    assert data["pending_restore"] is False


def test_list_and_read_logs_security_and_tail(tmp_path, monkeypatch):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    log_file = logs_dir / "app.log"
    log_file.write_text("".join(f"line-{i}\n" for i in range(30)), encoding="utf-8")

    monkeypatch.setattr(system_api, "PROJECT_ROOT", str(tmp_path))

    listed = system_api.list_log_files(limit=10)
    assert listed["status"] == "success"
    assert len(listed["data"]) == 1
    assert listed["data"][0]["name"] == "app.log"

    tail_res = system_api.read_log_file("app.log", tail=10)
    assert tail_res["status"] == "success"
    assert tail_res["total_lines"] == 30
    assert len(tail_res["lines"]) == 10
    assert tail_res["lines"][-1] == "line-29\n"

    bad = system_api.read_log_file("../secret.log")
    assert bad["status"] == "error"


def test_scheduler_config_includes_last_run_and_next_run(monkeypatch):
    class FakeJob:
        next_run_time = datetime(2026, 11, 26, 17, 0)

    class FakeScheduler:
        def get_job(self, job_id):
            return FakeJob() if job_id == "market_update" else None

    monkeypatch.setattr(
        "web.backend.scheduler.get_schedule_config",
        lambda: {
            "market_update": {
                "name": "行情数据入库",
                "hour": 17,
                "minute": 0,
                "enabled": True,
                "description": "test",
            }
        },
    )
    monkeypatch.setattr(
        "web.backend.scheduler.SCHEDULER_LAST_RUN",
        {"market_update": {"time": "17:00", "date": "20261125", "status": "ok", "detail": "done"}},
    )
    monkeypatch.setattr("web.backend.scheduler._scheduler", FakeScheduler())

    res = system_api.get_scheduler_config()
    assert res["status"] == "success"
    job = res["data"]["market_update"]
    assert job["last_run"]["status"] == "ok"
    assert job["next_run"] == "2026-11-26 17:00"


def test_migrate_legacy_reference_tables_isolated_and_non_destructive(tmp_path):
    user_db = tmp_path / "user_data.db"
    ref_db = tmp_path / "reference_data.db"

    ucon = sqlite3.connect(user_db)
    ucon.execute(
        "CREATE TABLE fx_rates (trade_date TEXT NOT NULL, pair TEXT NOT NULL, mid_rate REAL NOT NULL, PRIMARY KEY (trade_date, pair))"
    )
    ucon.execute("INSERT INTO fx_rates VALUES ('20261124', 'HKDCNY', 0.85)")
    ucon.commit()
    ucon.close()

    res = migrate_legacy_reference_tables(str(user_db), str(ref_db), drop_old=True)
    assert res["fx_rates"]["src_rows"] == 1
    assert res["fx_rates"]["dst_rows"] == 1

    # 旧表已清理，目标库有数据
    ucon = sqlite3.connect(user_db)
    assert ucon.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='fx_rates'").fetchone() is None
    ucon.close()

    rcon = sqlite3.connect(ref_db)
    assert rcon.execute("SELECT mid_rate FROM fx_rates WHERE trade_date='20261124'").fetchone()[0] == 0.85
    rcon.close()
