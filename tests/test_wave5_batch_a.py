import json
import sqlite3
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from web.backend.api import accounts_db
from web.backend.api.accounts_db import AccountCreate, AccountUpdate


def _init_min_accounts_db(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE brokers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL
        );
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            broker_id INTEGER,
            migrated INTEGER DEFAULT 0,
            remarks TEXT,
            cash_balance REAL DEFAULT 0.0,
            reserve_cash REAL DEFAULT 0.0,
            created_at TEXT
        );
        CREATE TABLE holdings (account_id TEXT, ts_code TEXT, quantity INTEGER);
        CREATE TABLE transactions (account_id TEXT, id INTEGER PRIMARY KEY);
        CREATE TABLE capital_flows (account_id TEXT, id INTEGER PRIMARY KEY, flow_type TEXT, amount REAL, date TEXT, remarks TEXT, created_at TEXT);
        CREATE TABLE asset_history (account_id TEXT);
        CREATE TABLE archived_holdings (account_id TEXT);
        CREATE TABLE t_trading_items (account_id TEXT);
        CREATE TABLE strategy_runs (account_id TEXT);
        CREATE TABLE strategy_signals (account_id TEXT);
        CREATE TABLE strategy_decisions (account_id TEXT);
        INSERT INTO brokers (id, name) VALUES (1, '测试券商');
        """
    )
    conn.commit()


def test_create_account_decouples_url_safe_id_from_special_chars_name(tmp_path):
    db_path = tmp_path / "user.db"
    conn = sqlite3.connect(db_path)
    _init_min_accounts_db(conn)

    @contextmanager
    def _db():
        yield conn

    with patch.object(accounts_db, "get_db", _db), \
         patch.object(accounts_db, "PROJECT_ROOT", str(tmp_path)):
        created = accounts_db.create_account_db(
            AccountCreate(name="测试?/账户#1% ", broker_id=1, remarks="special")
        )
        acc_id = created["id"]
        assert acc_id.startswith("acc_")
        assert not any(ch in acc_id for ch in "?#/% ")

        # Duplicate display name rejected
        with pytest.raises(HTTPException) as dup_exc:
            accounts_db.create_account_db(AccountCreate(name="测试?/账户#1%", broker_id=1))
        assert dup_exc.value.status_code == 400

        # CRUD works using decoupled URL-safe ID
        accounts_db.update_account_db(acc_id, AccountUpdate(remarks="updated"))
        row = conn.execute("SELECT name, remarks FROM accounts WHERE id = ?", (acc_id,)).fetchone()
        assert row["name"] == "测试?/账户#1%"
        assert row["remarks"] == "updated"

        accounts_db.delete_account_db(acc_id)
        assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    conn.close()


def test_update_account_409_returns_structured_baseline_and_allows_retry(tmp_path):
    db_path = tmp_path / "user.db"
    conn = sqlite3.connect(db_path)
    _init_min_accounts_db(conn)
    conn.execute(
        "INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash, created_at) "
        "VALUES ('acc_1', '主账户', 1, 1500.0, 200.0, '2026-11-26 10:00:00')"
    )
    conn.commit()

    @contextmanager
    def _db():
        yield conn

    with patch.object(accounts_db, "get_db", _db):
        with pytest.raises(HTTPException) as exc:
            accounts_db.update_account_db(
                "acc_1",
                AccountUpdate(cash_balance=3000.0, expected_cash_balance=1000.0),
            )
        conn.rollback()
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["code"] == "ACCOUNT_BALANCE_CONFLICT"
        assert detail["current_cash_balance"] == 1500.0
        assert detail["current_reserve_cash"] == 200.0

        # Retry with refreshed server baseline succeeds
        res = accounts_db.update_account_db(
            "acc_1",
            AccountUpdate(cash_balance=3000.0, expected_cash_balance=1500.0),
        )
        assert res["status"] == "success"
        assert conn.execute("SELECT cash_balance FROM accounts WHERE id = 'acc_1'").fetchone()[0] == 3000.0
    conn.close()


def test_concurrent_duplicate_account_name_rejected_in_transaction(tmp_path):
    db_path = tmp_path / "concurrent_user.db"
    init_c = sqlite3.connect(db_path)
    _init_min_accounts_db(init_c)
    init_c.close()

    @contextmanager
    def _new_conn_db():
        c = sqlite3.connect(db_path, timeout=5)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    with patch.object(accounts_db, "get_db", _new_conn_db), \
         patch.object(accounts_db, "PROJECT_ROOT", str(tmp_path)):
        r1 = accounts_db.create_account_db(AccountCreate(name="并发账户", broker_id=1))
        assert r1["status"] == "success"
        with pytest.raises(HTTPException) as exc:
            accounts_db.create_account_db(AccountCreate(name="并发账户", broker_id=1))
        assert exc.value.status_code == 400
    with sqlite3.connect(db_path) as check_c:
        assert check_c.execute("SELECT COUNT(*) FROM accounts WHERE name = '并发账户'").fetchone()[0] == 1


def test_update_account_409_checks_expected_broker_id_and_partial_update_preserves_concurrent_broker(tmp_path):
    db_path = tmp_path / "broker_conflict.db"
    conn = sqlite3.connect(db_path)
    _init_min_accounts_db(conn)
    conn.execute("INSERT INTO brokers (id, name) VALUES (2, '新券商')")
    conn.execute(
        "INSERT INTO accounts (id, name, broker_id, cash_balance, reserve_cash, remarks, created_at) "
        "VALUES ('acc_1', '主账户', 2, 1000.0, 300.0, 'new', '2026-11-26 10:00:00')"
    )
    conn.commit()

    @contextmanager
    def _db():
        yield conn

    with patch.object(accounts_db, "get_db", _db):
        # 只提交修改后的 reserve_cash 与新 expected_reserve_cash，不传 broker_id -> 并发改过的 broker_id=2 保留
        res = accounts_db.update_account_db(
            "acc_1",
            AccountUpdate(reserve_cash=500.0, expected_reserve_cash=300.0),
        )
        assert res["status"] == "success"
        row = conn.execute("SELECT broker_id, reserve_cash FROM accounts WHERE id = 'acc_1'").fetchone()
        assert row["broker_id"] == 2
        assert row["reserve_cash"] == 500.0

        # 两个页面同时修改 broker_id -> 旧 expected_broker_id=1 触发 409
        with pytest.raises(HTTPException) as exc:
            accounts_db.update_account_db(
                "acc_1",
                AccountUpdate(broker_id=1, expected_broker_id=1),
            )
        conn.rollback()
        assert exc.value.status_code == 409
        assert exc.value.detail["current_broker_id"] == 2

        # NULL -> broker 并发冲突：显式传 expected_broker_id=None 时，数据库已改为 broker_id=2 必须返回 409
        with pytest.raises(HTTPException) as null_exc:
            accounts_db.update_account_db(
                "acc_1",
                AccountUpdate(broker_id=1, expected_broker_id=None),
            )
        conn.rollback()
        assert null_exc.value.status_code == 409
        assert null_exc.value.detail["current_broker_id"] == 2

        # 历史账户名称含首尾空格（如 ' 主账户 '）：用原值 expected_name=' 主账户 ' 可成功改名为 '新主账户'
        conn.execute("UPDATE accounts SET name = ' 主账户 ' WHERE id = 'acc_1'")
        conn.commit()
        rename_res = accounts_db.update_account_db(
            "acc_1",
            AccountUpdate(name=" 新主账户 ", expected_name=" 主账户 "),
        )
        assert rename_res["status"] == "success"
        assert conn.execute("SELECT name FROM accounts WHERE id = 'acc_1'").fetchone()[0] == "新主账户"
    conn.close()
