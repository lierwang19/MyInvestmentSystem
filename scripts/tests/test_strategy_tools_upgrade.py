# -*- coding: utf-8 -*-
"""
策略工具四大模块升级验收测试：
  1. 操作建议与策略引擎（priority 排序修复、正式表优先、risk_flags 排雷、no_chase_rise / reinvest_sell_proceeds、Dry-run preview、决策状态更新、多账户防空跑）
  2. 策略配置管理（结构化校验、并发 expected_hash 409、.bak 回滚、克隆与删除保护）
  3. 投资组合规划器（DB 驱动、anchor_industry 锚点、Top-3 备选、整百股数、账户持仓缺口对比、超限等比缩放）
  4. 全市场 PIT 回测中心（tdx_financial_history + market_raw_daily 无未来函数、基准与水下回撤、持仓快照、个股/行业归因、参数覆写与异步执行）
"""

from __future__ import annotations

import json
import os
import sqlite3
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from scripts.scoring import build_portfolio
from scripts.strategy import backtest as bt
from scripts.strategy import engine as strategy_engine
from web.backend import database, migrate
from web.backend.api import backtest as backtest_api
from web.backend.api import portfolio as portfolio_api
from web.backend.api import strategy as strategy_api


# ─────────────────────────────────────────────────────────────
# 1. 策略引擎核心修复验收
# ─────────────────────────────────────────────────────────────

def test_priority_order_higher_score_ranks_first():
    """修复 priority 排序反转：高分标的应获得更高的 priority 并排在前面。"""
    cfg = {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20, "low_pb_drop_pct": 10},
            "position_limits": {"max_industry_pct": 10.0, "max_total_position_pct": 80.0},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100, "sell_ratio": 0.5}]}},
    }
    market_data = [
        {"ts_code": "000001.SZ", "name": "低分股", "industry": "行业A", "pb": 1.2, "pe": 12.0, "anchor_pb": 1.0, "score": 71.0, "close_price": 10.0, "rise_from_1y_low_pct": 10.0},
        {"ts_code": "000002.SZ", "name": "高分股", "industry": "行业B", "pb": 0.6, "pe": 6.0, "anchor_pb": 1.0, "score": 95.0, "close_price": 10.0, "rise_from_1y_low_pct": 5.0},
    ]
    signals = strategy_engine.generate_signals(cfg, market_data, {})
    decisions = strategy_engine.make_decisions(cfg, signals, [], {"cash_balance": 500_000, "total_assets": 500_000})
    buys = [d for d in decisions if d.action == "BUY"]
    assert [d.ts_code for d in buys] == ["000002.SZ", "000001.SZ"]
    assert buys[0].priority > buys[1].priority


def test_risk_flags_and_no_chase_rise_filter():
    """高风险排雷股与超过不追涨上限的标的应被拦截为 SKIP。"""
    cfg = {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20, "low_pb_drop_pct": 10},
            "position_limits": {"max_industry_pct": 3.0, "max_total_position_pct": 66.7},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100, "sell_ratio": 0.5}]}},
        "other_rules": {"no_chase_rise": True, "max_chase_rise_pct": 40},
    }
    market_data = [
        {"ts_code": "000001.SZ", "name": "雷股", "industry": "银行", "pb": 0.6, "pe": 6.0, "anchor_pb": 0.5, "score": 90, "close_price": 10.0, "rise_from_1y_low_pct": 5.0},
        {"ts_code": "000002.SZ", "name": "涨高股", "industry": "煤炭", "pb": 0.8, "pe": 7.0, "anchor_pb": 0.5, "score": 85, "close_price": 15.0, "rise_from_1y_low_pct": 55.0},
        {"ts_code": "000003.SZ", "name": "健康低估", "industry": "电力", "pb": 0.8, "pe": 8.0, "anchor_pb": 0.8, "score": 88, "close_price": 10.0, "rise_from_1y_low_pct": 12.0},
    ]
    risk_map = {"000001.SZ": {"risk_level": "high", "is_st": 0, "has_major_event": 0}}
    signals = strategy_engine.generate_signals(cfg, market_data, {}, risk_map=risk_map)
    smap = {s.ts_code: s for s in signals}
    assert smap["000001.SZ"].signal == "SKIP" and smap["000001.SZ"].reason_code == "risk_rejected"
    assert smap["000002.SZ"].signal == "SKIP" and smap["000002.SZ"].reason_code == "no_chase_rise"
    assert smap["000003.SZ"].signal == "BUY_CANDIDATE"


def test_reinvest_sell_proceeds_funds_buy():
    """开启 reinvest_sell_proceeds 后，同轮止盈卖出的回笼资金可用于买入新低估标的。"""
    cfg = {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20, "low_pb_drop_pct": 10},
            "position_limits": {"max_industry_pct": 20.0, "max_total_position_pct": 90.0},
        },
        "sell_rules": {"method": "from_1y_low", "from_1y_low": {"thresholds": [{"rise_pct": 100, "sell_ratio": 0.5}]}},
        "other_rules": {"reinvest_sell_proceeds": True},
    }
    market_data = [
        {"ts_code": "600000.SH", "name": "止盈股", "industry": "银行", "pb": 1.5, "pe": 10.0, "anchor_pb": 0.5, "score": 60, "close_price": 20.0, "rise_from_1y_low_pct": 120.0},
        {"ts_code": "600001.SH", "name": "新低估", "industry": "电力", "pb": 0.7, "pe": 7.0, "anchor_pb": 0.8, "score": 92, "close_price": 10.0, "rise_from_1y_low_pct": 8.0},
    ]
    holdings = [{"ts_code": "600000.SH", "name": "止盈股", "industry": "银行", "quantity": 1000, "cost_price": 10.0, "market_value": 20_000.0, "current_price": 20.0}]
    signals = strategy_engine.generate_signals(cfg, market_data, {"600000.SH": holdings[0]})
    decisions = strategy_engine.make_decisions(cfg, signals, holdings, {"cash_balance": 0.0, "total_assets": 100_000.0})
    dmap = {d.ts_code: d for d in decisions}
    assert dmap["600000.SH"].action == "SELL" and dmap["600000.SH"].quantity == 500
    assert dmap["600001.SH"].action == "BUY" and dmap["600001.SH"].quantity > 0


# ─────────────────────────────────────────────────────────────
# 2. 端到端测试夹具（双库 + 策略配置 + 全市场 PIT 数据）
# ─────────────────────────────────────────────────────────────

@pytest.fixture
def full_env(tmp_path, monkeypatch):
    root = tmp_path
    (root / "data").mkdir()
    (root / "config" / "strategies").mkdir(parents=True)

    user_db = str(root / "data" / "user_data.db")
    market_db = str(root / "data" / "market.db")

    # 初始化 user_data.db
    conn = sqlite3.connect(user_db)
    database._create_tables(conn)
    conn.executescript("""
        INSERT OR REPLACE INTO strategies (id, name, description, status, config_path, created_at, updated_at)
            VALUES ('dashu_v1', '大数投资', '测试策略', 'active', 'config/strategies/dashu_v1.yaml', '2026-01-01 00:00:00', '2026-01-01 00:00:00');
        INSERT INTO accounts (id, name, cash_balance, created_at)
            VALUES ('acc1', '主账户', 80000, '2026-01-01 00:00:00');
        INSERT INTO capital_flows (account_id, flow_type, amount, date, created_at)
            VALUES ('acc1', 'DEPOSIT', 100000, '2026-01-01', '2026-01-01 00:00:00');
        INSERT INTO stock_industry (ts_code, name, tdx_l1, tdx_l2, anchor_industry) VALUES
            ('600000.SH', '浦发银行', '银行', '全国性银行', '全国性银行'),
            ('601398.SH', '工商银行', '银行', '全国性银行', '全国性银行'),
            ('600900.SH', '长江电力', '公用事业', '电力', '电力'),
            ('601088.SH', '中国神华', '煤炭', '煤炭开采', '煤炭开采'),
            ('000002.SZ', '雷股地产', '房地产', '房地产开发', '房地产开发');
        INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb)
            VALUES ('acc1', '600000.SH', '浦发银行', 2000, 10.0, 20000.0, 0.45);
        INSERT INTO risk_flags (ts_code, name, industry, risk_level, is_st, has_major_event) VALUES
            ('600000.SH', '浦发银行', '银行', 'low', 0, 0),
            ('601398.SH', '工商银行', '银行', 'low', 0, 0),
            ('600900.SH', '长江电力', '公用事业', 'low', 0, 0),
            ('601088.SH', '中国神华', '煤炭', 'low', 0, 0),
            ('000002.SZ', '雷股地产', '房地产', 'high', 0, 1);
        INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score, pb_score, pe_score, dist_score, updated_at) VALUES
            ('601398.SH', '工商银行', '全国性银行', 0.48, 5.2, 0.5, 5.0, 92.0, 100, 90, 80, '2026-06-30'),
            ('600900.SH', '长江电力', '电力', 0.78, 7.8, 0.8, 8.0, 90.0, 100, 100, 50, '2026-06-30'),
            ('601088.SH', '中国神华', '煤炭开采', 0.49, 6.0, 0.5, 5.0, 88.0, 100, 90, 60, '2026-06-30'),
            ('000002.SZ', '雷股地产', '房地产开发', 0.35, 5.0, 0.5, 6.0, 95.0, 100, 100, 75, '2026-06-30');
    """)
    conn.commit()
    conn.close()

    # 初始化 market.db（含正式表 market_raw_daily / market_valuation / tdx_financial_history / market_monthly）
    mconn = sqlite3.connect(market_db)
    mconn.executescript("""
        CREATE TABLE market_raw_daily (
            ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, priority INTEGER DEFAULT 10
        );
        CREATE TABLE market_valuation (
            ts_code TEXT, trade_date TEXT, close REAL, pb REAL, pe_ttm REAL, pe_status TEXT DEFAULT 'verified'
        );
        CREATE TABLE tdx_financial_history (
            ts_code TEXT, period_end TEXT, announce_date TEXT, bvps REAL, parent_profit REAL, report_shares REAL
        );
        CREATE TABLE market_monthly (
            year_month TEXT PRIMARY KEY, pb_close REAL, total_mv_high REAL, trade_date TEXT
        );
    """)

    # 写入 2024-01 ~ 2025-06 月度日线与 2023 年起财报（支持 PIT 回测与近一年低点涨幅验证）
    months = [
        ("2024-01-31", 10.0, 10.0, 10.0, 10.0),
        ("2024-06-28", 11.0, 9.0, 9.5, 8.0),
        ("2024-09-30", 10.5, 8.8, 10.0, 9.2),
        ("2024-12-31", 12.0, 8.5, 11.0, 10.5),
        ("2025-03-31", 16.0, 9.5, 12.0, 12.0),
        ("2025-06-30", 22.0, 10.0, 13.0, 14.0),
    ]
    px_rows = []
    for td, p1, p2, p3, p4 in months:
        px_rows.extend([
            ("600000.SH", td, p1, p1 * 1.02, p1 * 0.98, p1, 10),
            ("601398.SH", td, p2, p2 * 1.02, p2 * 0.98, p2, 10),
            ("600900.SH", td, p3, p3 * 1.02, p3 * 0.98, p3, 10),
            ("601088.SH", td, p4, p4 * 1.02, p4 * 0.98, p4, 10),
            ("000002.SZ", td, 6.0, 6.2, 5.8, 6.0, 10),
            ("000300.SH", td, 3500, 3600, 3400, 3500 + (p1 - 10) * 50, 10),
        ])
    mconn.executemany("INSERT INTO market_raw_daily VALUES (?,?,?,?,?,?,?)", px_rows)

    mconn.executemany(
        "INSERT INTO market_valuation VALUES (?,?,?,?,?,?)",
        [
            ("600000.SH", "2025-06-30", 22.0, 0.9, 7.0, "verified"),
            ("601398.SH", "2025-06-30", 10.0, 0.48, 5.2, "verified"),
            ("600900.SH", "2025-06-30", 13.0, 0.78, 7.8, "verified"),
            ("601088.SH", "2025-06-30", 14.0, 0.49, 6.0, "verified"),
            ("000002.SZ", "2025-06-30", 6.0, 0.35, -3.0, "not_applicable"),
        ],
    )

    mconn.executemany(
        "INSERT INTO tdx_financial_history VALUES (?,?,?,?,?,?)",
        [
            ("600000.SH", "2023-12-31", "2024-03-20", 22.0, 2000.0, 1000.0),
            ("601398.SH", "2023-12-31", "2024-03-20", 22.0, 2000.0, 1000.0),
            ("600900.SH", "2023-12-31", "2024-03-20", 16.0, 1800.0, 1000.0),
            ("601088.SH", "2023-12-31", "2024-03-20", 30.0, 2500.0, 1000.0),
            ("000002.SZ", "2023-12-31", "2024-03-20", 18.0, -500.0, 1000.0),
        ],
    )

    mconn.executemany(
        "INSERT INTO market_monthly VALUES (?,?,?,?)",
        [
            ("2024-01", 1.35, 80e12, "2024-01-31"),
            ("2024-06", 1.30, 78e12, "2024-06-28"),
            ("2024-12", 1.45, 85e12, "2024-12-31"),
            ("2025-03", 1.50, 88e12, "2025-03-31"),
            ("2025-06", 1.55, 90e12, "2025-06-30"),
        ],
    )
    mconn.commit()
    mconn.close()

    # 写入策略与打分 YAML
    (root / "config" / "strategies" / "dashu_v1.yaml").write_text(
        yaml.dump(strategy_api.DEFAULT_DASHU_TEMPLATE, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    scoring_cfg = {
        "positives": {
            "weights": {"pb": 0.4, "pe_ttm": 0.4, "distance_from_1y_low": 0.2},
            "pb": {
                "field": "pb", "direction": "lower_better", "ignore_if_le_zero": True,
                "anchor_default": 1.0, "tiers_mode": "additive",
                "tiers": [{"delta": 0.0, "score": 100}, {"delta": 0.2, "score": 80}, {"else": 40}],
                "anchors_by_industry": {"全国性银行": 0.5, "电力": 0.8, "煤炭开采": 0.5, "房地产开发": 0.5},
            },
            "pe_ttm": {
                "field": "pe_ttm", "direction": "lower_better", "ignore_if_le_zero": True,
                "anchor_default": 8.0, "tiers_mode": "additive",
                "tiers": [{"delta": 0, "score": 100}, {"delta": 4, "score": 80}, {"else": 40}],
                "anchors_by_industry": {"全国性银行": 5.0, "电力": 8.0, "煤炭开采": 5.0},
            },
            "distance_from_1y_low": {
                "field": "rise_from_1y_low_pct", "direction": "lower_better",
                "buckets": [{"max": 10, "score": 100}, {"max": 30, "score": 75}, {"else": 40}],
            },
        },
        "outputs": {"min_total_score": 70},
    }
    (root / "config" / "scoring.yaml").write_text(
        yaml.dump(scoring_cfg, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    # Monkeypatch DB & root 路径
    monkeypatch.setattr(database, "DB_PATH", user_db)
    monkeypatch.setattr(database, "MARKET_DB_PATH", market_db)
    monkeypatch.setattr(strategy_api, "PROJECT_ROOT", str(root))
    monkeypatch.setattr(strategy_api, "MARKET_DB_PATH", market_db)
    monkeypatch.setattr(portfolio_api, "PROJECT_ROOT", str(root))
    monkeypatch.setattr(portfolio_api, "USER_DB_PATH", user_db)
    monkeypatch.setattr(portfolio_api, "MARKET_DB_PATH", market_db)
    monkeypatch.setattr(backtest_api, "PROJECT_ROOT", str(root))
    monkeypatch.setattr(backtest_api, "USER_DB_PATH", user_db)
    monkeypatch.setattr(backtest_api, "MARKET_DB_PATH", market_db)
    monkeypatch.setenv("SINGLE_USER_MODE", "true")

    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(strategy_api.router, prefix="/api")
    app.include_router(portfolio_api.router, prefix="/api")
    app.include_router(backtest_api.router, prefix="/api")

    return {"root": str(root), "user_db": user_db, "market_db": market_db, "client": TestClient(app)}


# ─────────────────────────────────────────────────────────────
# 3. 策略配置结构化校验 / 并发冲突 / 克隆 / 回滚 / Dry-run
# ─────────────────────────────────────────────────────────────

def test_strategy_config_structured_save_conflict_rollback_and_clone(full_env):
    client = full_env["client"]

    r = client.get("/api/strategy/dashu_v1/config")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["config_hash"]
    assert "linked_global_params" in d

    # 1. 非法结构应 400 拦截（偏高阈值 > PB 上限）
    bad_cfg = json.loads(json.dumps(d["config"]))
    bad_cfg["buy_rules"]["batch"]["high_pb_threshold"] = 5.0
    r_bad = client.put("/api/strategy/dashu_v1/config", json={"config": bad_cfg})
    assert r_bad.status_code == 400

    # 2. 合法结构化保存（切换至 from_buy_pb）
    good_cfg = json.loads(json.dumps(d["config"]))
    good_cfg["sell_rules"]["method"] = "from_buy_pb"
    r_ok = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config": good_cfg, "expected_hash": d["config_hash"]},
    )
    assert r_ok.status_code == 200
    new_hash = r_ok.json()["data"]["config_hash"]
    assert new_hash != d["config_hash"]
    assert r_ok.json()["data"]["has_backup"] is True

    # 3. 旧 hash 并发写入应返 409
    r_conflict = client.put(
        "/api/strategy/dashu_v1/config",
        json={"config": good_cfg, "expected_hash": d["config_hash"]},
    )
    assert r_conflict.status_code == 409

    # 4. Dry-run preview（不写库）
    r_pv = client.post("/api/strategy/dashu_v1/preview", json={"config": d["config"], "account_id": "acc1"})
    assert r_pv.status_code == 200
    pv = r_pv.json()["data"]
    assert "current" in pv and "preview" in pv and "diff" in pv

    # 5. 从 .bak 回滚（需携带当前 config_hash）
    r_rb = client.post(
        "/api/strategy/dashu_v1/rollback",
        json={"mode": "backup", "expected_hash": new_hash},
    )
    assert r_rb.status_code == 200
    assert r_rb.json()["data"]["config"]["sell_rules"]["method"] == "from_1y_low"

    # 6. 克隆策略 + 启停 + 删除保护
    r_clone = client.post("/api/strategy/clone", json={"source_id": "dashu_v1", "new_id": "dashu_v2", "name": "大数稳健"})
    assert r_clone.status_code == 200
    assert client.patch("/api/strategy/dashu_v2", json={"status": "paused"}).json()["data"]["status"] == "paused"
    assert client.delete("/api/strategy/dashu_v1").status_code == 400
    assert client.delete("/api/strategy/dashu_v2").status_code == 200


def test_strategy_run_and_decision_status_flow(full_env):
    client = full_env["client"]
    r_run = client.post("/api/strategy/dashu_v1/run?account_id=acc1")
    assert r_run.status_code == 200
    run_data = r_run.json()["data"]
    assert run_data["meta"]["account_id"] == "acc1"
    assert run_data["meta"]["market_pb"] == pytest.approx(1.55, abs=0.01)

    r_dec = client.get("/api/strategy/dashu_v1/decisions?account_id=acc1")
    assert r_dec.status_code == 200
    decs = r_dec.json()["data"]
    assert len(decs) > 0
    # 雷股 000002.SZ 已被排雷拦截，不得出现在可执行买入里
    assert all(d["ts_code"] != "000002.SZ" for d in decs if d["action"] == "BUY")
    # 浦发银行涨超 100% 应产生 SELL 决策且排第一位
    assert decs[0]["action"] == "SELL" and decs[0]["ts_code"] == "600000.SH"

    dec_id = decs[0]["id"]
    r_st = client.patch(f"/api/strategy/decisions/{dec_id}", json={"status": "executed"})
    assert r_st.status_code == 200
    assert r_st.json()["data"]["status"] == "executed"


# ─────────────────────────────────────────────────────────────
# 4. 投资组合规划器（DB 驱动 + 备选 + 账户缺口 + 等比缩放）
# ─────────────────────────────────────────────────────────────

def test_portfolio_planner_db_alternatives_and_account_gap(full_env):
    client = full_env["client"]
    r_def = client.get("/api/portfolio/defaults?account_id=acc1")
    assert r_def.status_code == 200
    assert r_def.json()["data"]["account"]["total_assets"] > 0

    r_gen = client.post(
        "/api/portfolio/generate",
        json={
            "capital": 1_000_000,
            "industry_cap": 0.03,
            "rank_by": "score",
            "exclude_loss": True,
            "exclude_high_risk": True,
            "top_n_per_industry": 3,
            "account_id": "acc1",
        },
    )
    assert r_gen.status_code == 200
    body = r_gen.json()
    assert body["status"] == "success"
    rows = body["data"]
    # 000002.SZ 亏损+高风险被过滤，其余 3 个行业各出代表
    codes = {r["ts_code"] for r in rows}
    assert "000002.SZ" not in codes
    assert len(rows) == 3

    bank_row = next(r for r in rows if r["industry"] == "银行")
    assert bank_row["anchor_pb"] == 0.5  # 命中 L2 锚点「全国性银行」而非回退 1.0！
    assert len(bank_row["alternatives"]) == 2  # 工商银行 + 浦发银行
    assert bank_row["current_mv"] == pytest.approx(44000.0, abs=1.0)
    assert bank_row["suggested_shares"] % 100 == 0
    assert body["summary"]["account_comparison"]["enabled"] is True


# ─────────────────────────────────────────────────────────────
# 5. 全市场 PIT 回测引擎 + 异步进度 + 持仓快照 + 盈亏归因
# ─────────────────────────────────────────────────────────────

def test_pit_backtest_positions_attribution_and_async(full_env):
    client = full_env["client"]

    r_range = client.get("/api/backtest/data-range")
    assert r_range.status_code == 200
    dr = r_range.json()["data"]
    assert dr["pit_available"] is True
    assert dr["recommended_mode"] == "pit_full"

    # 同步跑一次全市场 PIT 回测并覆写行业上限到 25% 触发交易
    r_bt = client.post(
        "/api/backtest/run",
        json={
            "strategy_id": "dashu_v1",
            "name": "PIT 测试",
            "start_date": "2024-05-01",
            "end_date": "2025-06-30",
            "init_cash": 1_000_000,
            "rebalance_freq": "monthly",
            "data_mode": "pit_full",
            "params_override": {
                "buy_rules": {
                    "position_limits": {"max_industry_pct": 25.0, "max_total_position_pct": 80.0}
                }
            },
            "async_mode": False,
        },
    )
    assert r_bt.status_code == 200
    res = r_bt.json()["data"]
    bt_id = res["backtest_id"]
    assert res["data_mode_used"] == "pit_full"
    assert res["trade_count"] > 0
    assert res["benchmark_name"] == "沪深300"

    # 验证 NAV 含基准与回撤字段
    nav_rows = client.get(f"/api/backtest/{bt_id}/nav").json()["data"]
    assert len(nav_rows) >= 3
    assert nav_rows[0]["benchmark_nav"] == 100.0
    assert nav_rows[-1]["drawdown_pct"] is not None

    # 验证持仓快照已写入
    pos = client.get(f"/api/backtest/{bt_id}/positions").json()["data"]
    assert len(pos["dates"]) > 0
    assert len(pos["positions"]) > 0
    assert len(pos["industries"]) > 0

    # 验证盈亏归因
    attr = client.get(f"/api/backtest/{bt_id}/attribution").json()["data"]
    assert len(attr["by_stock"]) > 0
    assert len(attr["by_industry"]) > 0

    # 验证参数快照落库
    detail = client.get(f"/api/backtest/{bt_id}").json()["data"]
    assert detail["params"]["data_mode_used"] == "pit_full"

    # 验证异步模式轮询完成
    r_async = client.post(
        "/api/backtest/run",
        json={
            "strategy_id": "dashu_v1",
            "name": "异步测试",
            "start_date": "2024-05-01",
            "end_date": "2025-06-30",
            "init_cash": 1_000_000,
            "async_mode": True,
        },
    )
    assert r_async.status_code == 200
    async_id = r_async.json()["data"]["backtest_id"]
    final_status = "running"
    for _ in range(40):
        st = client.get(f"/api/backtest/{async_id}/status").json()["data"]
        final_status = st["status"]
        if final_status != "running":
            break
        time.sleep(0.1)
    assert final_status == "completed"

    # 验证删除清理
    assert client.delete(f"/api/backtest/{bt_id}").status_code == 200
    assert client.get(f"/api/backtest/{bt_id}").status_code == 404


def test_migrate_strategy_tools_columns_idempotent_and_multi_account_guard(full_env):
    """验证增量迁移幂等性及多账户未选账户时策略运行防空跑拦截。"""
    # 1. 两次执行迁移应幂等成功
    migrate.migrate_strategy_tools_columns()
    migrate.migrate_strategy_tools_columns()

    # 2. 新增第二个账户后，未传 account_id 运行策略应返回 400 防空跑
    conn = sqlite3.connect(full_env["user_db"])
    conn.execute(
        "INSERT INTO accounts (id, name, cash_balance, created_at) VALUES ('acc2', '副账户', 50000, '2026-01-02 00:00:00')"
    )
    conn.commit()
    conn.close()

    client = full_env["client"]
    r_guard = client.post("/api/strategy/dashu_v1/run")
    assert r_guard.status_code == 400
    assert "账户" in r_guard.json()["detail"]
