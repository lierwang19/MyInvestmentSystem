# -*- coding: utf-8 -*-
"""
验收测试：持仓分析 / 资金流水 / 已清仓归档 三个模块的最近记录日期接口字段。
"""

from __future__ import annotations

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.backend import database
from web.backend.api import accounts_db, analysis, transactions_archive


def _make_client():
    app = FastAPI()
    app.include_router(analysis.router, prefix="/api")
    app.include_router(accounts_db.router, prefix="/api")
    app.include_router(transactions_archive.router, prefix="/api")
    return TestClient(app)


def test_latest_transaction_date_includes_buy_sell_dividend_and_empty_holdings(monkeypatch, tmp_path):
    """持仓分析最近交易日期应涵盖买入/卖出/分红等全部交易类型，且空持仓时也能返回。"""
    db_path = database.DB_PATH
    monkeypatch.setattr(analysis, "USER_DB_PATH", db_path)
    monkeypatch.setattr(analysis, "UPLOAD_DIR", str(tmp_path / "uploads"))
    analysis._HOLDINGS_RESPONSE_CACHE.clear()

    conn = sqlite3.connect(db_path)
    conn.executescript("""
        INSERT INTO accounts (id, name, cash_balance, created_at)
            VALUES ('acc1', '测试账户', 50000, '2026-01-01 00:00:00');
        INSERT INTO transactions
            (account_id, ts_code, name, trans_type, price, amount, total_amt, fee, stamp_tax, date, created_at)
        VALUES
            ('acc1', '600000.SH', '浦发银行', 'BUY', 10.0, 1000, 10000, 5.0, 0.0, '2026-11-01', '2026-11-01 10:00:00'),
            ('acc1', '600000.SH', '浦发银行', 'SELL', 11.0, -500, 5500, 5.0, 2.75, '2026-11-10', '2026-11-10 14:00:00'),
            ('acc1', '600000.SH', '浦发银行', 'DIVIDEND', 0.4, 500, 200, 0.0, 0.0, '2026-11-24', '2026-11-24 09:00:00');
    """)
    conn.commit()
    conn.close()

    # 1. 直接验证 helper 查询结果（最新一条为 2026-11-24 分红）
    with database.get_db() as gconn:
        meta = analysis._fetch_latest_transaction_meta(gconn, "acc1")
        assert meta == {
            "date": "2026-11-24",
            "trans_type": "DIVIDEND",
            "ts_code": "600000.SH",
            "name": "浦发银行",
        }
        assert analysis._fetch_latest_transaction_meta(gconn, "acc_empty") is None

    # 2. 空持仓时 /api/analysis/holdings/{id} 返回 warning，同时携带 latest_transaction_date
    client = _make_client()
    resp = client.get("/api/analysis/holdings/acc1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["latest_transaction_date"] == "2026-11-24"
    assert body["latest_transaction"]["trans_type"] == "DIVIDEND"


def test_capital_flows_and_archived_latest_dates():
    """资金流水与已清仓归档接口返回精准的最近业务日期。"""
    db_path = database.DB_PATH
    conn = sqlite3.connect(db_path)
    conn.executescript("""
        INSERT INTO accounts (id, name, cash_balance, created_at)
            VALUES ('acc1', '测试账户', 50000, '2026-01-01 00:00:00');
        INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, created_at) VALUES
            ('acc1', 'DEPOSIT', 100000, '2026-11-05', '初始转入', '2026-11-05 10:00:00'),
            ('acc1', 'WITHDRAW', 5000, '2026-11-21', '取出', '2026-11-21 16:00:00');
        INSERT INTO archived_holdings
            (account_id, ts_code, stock_name, total_buy_amount, total_sell_amount,
             total_dividend, total_profit, profit_pct, total_fees, first_buy_date, last_sell_date, archived_at)
        VALUES
            ('acc1', '600000.SH', '浦发银行', 10000, 12000, 0, 1990, 19.9, 10, '2025-01-01', '2026-10-12', '2026-11-25 10:00:00'),
            ('acc1', '601398.SH', '工商银行', 20000, 23000, 500, 3480, 17.4, 20, '2025-02-01', '2026-11-19', '2026-11-19 15:00:00'),
            ('acc1', '600900.SH', '长江电力', 15000, 16000, 0, 990, 6.6, 10, '2025-03-01', '', '2026-11-15 11:00:00');
    """)
    conn.commit()
    conn.close()

    client = _make_client()

    r_flow = client.get("/api/accounts-db/acc1/capital-flows")
    assert r_flow.status_code == 200
    fbody = r_flow.json()
    assert fbody["latest_flow_date"] == "2026-11-21"
    assert fbody["latest_flow"]["flow_type"] == "WITHDRAW"

    r_arch = client.get("/api/archived/acc1")
    assert r_arch.status_code == 200
    abody = r_arch.json()
    assert abody["latest_archived_date"] == "2026-11-19"
    assert abody["latest_archived"]["ts_code"] == "601398.SH"
    assert abody["latest_archived"]["date_source"] == "last_sell_date"

    # 若仅有缺少 last_sell_date 的手动归档记录，则回退 archived_at 日期
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM archived_holdings WHERE ts_code IN ('600000.SH', '601398.SH')")
    conn.commit()
    conn.close()

    r_arch2 = client.get("/api/archived/acc1")
    assert r_arch2.status_code == 200
    abody2 = r_arch2.json()
    assert abody2["latest_archived_date"] == "2026-11-15"
    assert abody2["latest_archived"]["date_source"] == "archived_at"
