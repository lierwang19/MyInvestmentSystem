# -*- coding: utf-8 -*-
"""Tests for account top-bar visibility (show_in_header) and custom ordering (display_order)."""

import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.backend.api import accounts_db
from web.backend.database import init_db


def _make_client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "user_data.db")
    monkeypatch.setattr("web.backend.database.DB_PATH", db_path)
    init_db()

    @contextmanager
    def _get_db():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    monkeypatch.setattr(accounts_db, "get_db", _get_db)
    monkeypatch.setattr(accounts_db, "_calc_holdings_market_values", lambda _ids=None: {})

    app = FastAPI()
    app.include_router(accounts_db.router, prefix="/api")
    return TestClient(app), db_path


def test_account_header_visibility_and_custom_order_lifecycle(tmp_path, monkeypatch):
    client, _ = _make_client(tmp_path, monkeypatch)

    # Create three accounts; default show_in_header=True, alphabetical order before custom reorder
    r_c = client.post("/api/accounts-db", json={"name": "C-账户"})
    assert r_c.status_code == 200
    id_c = r_c.json()["id"]

    r_a = client.post("/api/accounts-db", json={"name": "A-账户"})
    assert r_a.status_code == 200
    id_a = r_a.json()["id"]

    r_b = client.post("/api/accounts-db", json={"name": "B-账户", "show_in_header": False})
    assert r_b.status_code == 200
    id_b = r_b.json()["id"]

    listed = client.get("/api/accounts-db").json()["data"]
    assert [x["id"] for x in listed] == [id_a, id_b, id_c]
    assert {x["id"]: x["show_in_header"] for x in listed} == {
        id_a: True,
        id_b: False,
        id_c: True,
    }
    assert all(x["display_order"] is None for x in listed)

    # Toggle show_in_header via PUT /api/accounts-db/{id}
    upd = client.put(f"/api/accounts-db/{id_a}", json={"show_in_header": False})
    assert upd.status_code == 200
    upd_b = client.put(f"/api/accounts-db/{id_b}", json={"show_in_header": True})
    assert upd_b.status_code == 200

    listed2 = client.get("/api/accounts-db").json()["data"]
    assert {x["id"]: x["show_in_header"] for x in listed2} == {
        id_a: False,
        id_b: True,
        id_c: True,
    }

    # Reorder accounts via PUT /api/accounts-db/order (must not collide with /{account_id})
    ord_res = client.put("/api/accounts-db/order", json={"account_ids": [id_c, id_b, id_a]})
    assert ord_res.status_code == 200
    assert ord_res.json()["data"] == [id_c, id_b, id_a]

    listed3 = client.get("/api/accounts-db").json()["data"]
    assert [x["id"] for x in listed3] == [id_c, id_b, id_a]
    assert [x["display_order"] for x in listed3] == [0, 1, 2]

    # Newly created account after custom ordering should append to the end
    r_d = client.post("/api/accounts-db", json={"name": "00-新建账户"})
    assert r_d.status_code == 200
    id_d = r_d.json()["id"]

    listed4 = client.get("/api/accounts-db").json()["data"]
    assert [x["id"] for x in listed4] == [id_c, id_b, id_a, id_d]
    assert listed4[-1]["display_order"] == 3


def test_account_order_validation_and_partial_concurrent_append(tmp_path, monkeypatch):
    client, _ = _make_client(tmp_path, monkeypatch)

    id_1 = client.post("/api/accounts-db", json={"name": "A1"}).json()["id"]
    id_2 = client.post("/api/accounts-db", json={"name": "A2"}).json()["id"]
    id_3 = client.post("/api/accounts-db", json={"name": "A3"}).json()["id"]

    # Reject duplicates
    assert client.put("/api/accounts-db/order", json={"account_ids": [id_1, id_1]}).status_code == 400
    # Reject unknown ID
    assert client.put("/api/accounts-db/order", json={"account_ids": [id_1, "acc_missing"]}).status_code == 400
    # Reject empty when accounts exist
    assert client.put("/api/accounts-db/order", json={"account_ids": []}).status_code == 400

    # Partial list (e.g. id_3 created concurrently in another tab) appends id_3 at the end
    res = client.put("/api/accounts-db/order", json={"account_ids": [id_2, id_1]})
    assert res.status_code == 200
    assert res.json()["data"] == [id_2, id_1, id_3]

    listed = client.get("/api/accounts-db").json()["data"]
    assert [x["id"] for x in listed] == [id_2, id_1, id_3]


def test_init_db_migrates_legacy_accounts_table(tmp_path, monkeypatch):
    db_path = str(tmp_path / "legacy_user.db")
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            broker_id INTEGER,
            remarks TEXT,
            cash_balance REAL DEFAULT 0.0,
            reserve_cash REAL DEFAULT 0.0,
            migrated INTEGER DEFAULT 0,
            created_at TEXT
        )
        """
    )
    conn.execute("INSERT INTO accounts (id, name, created_at) VALUES ('acc_old', '老账户', '2025-01-01')")
    conn.commit()
    conn.close()

    monkeypatch.setattr("web.backend.database.DB_PATH", db_path)
    init_db()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT show_in_header, display_order FROM accounts WHERE id = 'acc_old'").fetchone()
    conn.close()
    assert row["show_in_header"] == 1
    assert row["display_order"] is None
