# -*- coding: utf-8 -*-
"""Tests for /api/brokers account_count aggregation and update rate validation."""
from __future__ import annotations

from fastapi.testclient import TestClient


def test_list_brokers_includes_account_count_and_update_validates_rates():
    from web.backend.main import app

    with TestClient(app) as client:
        r1 = client.post("/api/brokers", json={"name": "平安证券", "commission_rate": 0.00025, "min_commission": 5.0})
        assert r1.status_code == 200
        broker_id = r1.json()["id"]

        r2 = client.post("/api/brokers", json={"name": "闲置券商", "commission_rate": 0.0003, "min_commission": 5.0})
        assert r2.status_code == 200
        idle_id = r2.json()["id"]

        # Create two accounts linked to 平安证券
        for acc_name in ("A-01", "A-02"):
            ra = client.post("/api/accounts-db", json={"name": acc_name, "broker_id": broker_id})
            assert ra.status_code == 200

        listing = client.get("/api/brokers").json()
        assert listing["status"] == "success"
        by_id = {item["id"]: item for item in listing["data"]}
        assert by_id[broker_id]["account_count"] == 2
        assert by_id[idle_id]["account_count"] == 0

        # Negative rate in PUT /api/brokers/{id} must be rejected with 400
        bad_upd = client.put(f"/api/brokers/{broker_id}", json={"commission_rate": -0.001})
        assert bad_upd.status_code == 400
        assert "非负" in bad_upd.json()["detail"]

        # Valid update succeeds
        ok_upd = client.put(f"/api/brokers/{broker_id}", json={"commission_rate": 0.00015})
        assert ok_upd.status_code == 200
