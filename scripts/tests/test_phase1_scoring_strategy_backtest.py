# -*- coding: utf-8 -*-
"""第四批修复验收测试：打分引擎 / 实盘策略引擎 / 历史回测引擎

覆盖：
  打分引擎
    1. PB <= 0（资不抵债）不参与估值打分，不再落入 v<=anchor 拿 100 分
    2. 无 risk_basics.csv 时自动只读回退 user_data.db.risk_flags 表
    3. 风险数据整体缺失 + treat_missing_as_pass=false 时保护既有 stock_pool 不被清空
  实盘策略引擎
    4. 持仓股掉出 stock_pool 后仍能触发止盈卖出信号（补构造行情行）
    5. from_buy_pb 以较持仓成本价涨幅为判定基准
    6. from_1y_low 同档位不重复减半（max_triggered_sell_tier 门控）
    7. 不足一手时不得越过行业/总仓位上限强买
    8. _fetch_market_prices 一年低点窗口以库内 MAX(trade_date) 为基准
  回测引擎
    9. 停牌日沿用 last_price 估值，净值不回跳成本价
   10. 横盘多月不重复减半砍仓
   11. 拦截负 PB / 负 PE / ST 股买入；market_halted 同步暂停分批加仓
"""

import sqlite3

import pandas as pd
import pytest
import yaml

from scripts.scoring import scoring as scoring_mod
from scripts.strategy import engine as strategy_engine
from scripts.strategy import backtest as bt


# ─────────────────────────────────────────────────────────────
# 打分引擎
# ─────────────────────────────────────────────────────────────

def _write_scoring_config(tmp_path, with_negatives: bool) -> str:
    config = {
        "positives": {
            "weights": {"pb": .4, "pe_ttm": .4, "distance_from_1y_low": .2},
            # 注意：pb 段刻意不写 ignore_if_le_zero，验证代码默认值已改为 True
            "pb": {"field": "pb", "anchor_default": 1.0,
                   "tiers": [{"delta": 0, "score": 100}, {"else": 25}]},
            "pe_ttm": {"field": "pe_ttm", "ignore_if_le_zero": True, "anchor_default": 8,
                       "tiers": [{"delta": 0, "score": 100}, {"else": 25}]},
            "distance_from_1y_low": {"field": "rise_from_1y_low_pct",
                                     "buckets": [{"max": 3, "score": 100}, {"else": 25}]},
        },
    }
    if with_negatives:
        config["negatives"] = {
            "treat_missing_as_pass": False,
            "debt_ratio": {"source_file": "phase1_missing_risk.csv",
                           "field_pct": "debt_ratio_pct", "by_industry_field": "tdx_l1",
                           "condition": "below_industry_median"},
            "goodwill_intangibles": {"field_pct": "goodwill_intangibles_pct", "max_pct": 30},
            "controller_pledge": {"field_pct": "controller_pledge_pct", "max_pct": 30},
        }
        config["major_events"] = {
            "source_file": "phase1_missing_risk.csv",
            "st_flag_field": "st_flag", "major_flag_field": "major_event_flag",
        }
    path = tmp_path / "scoring.yaml"
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    return str(path)


def _write_universe_csvs(tmp_path, codes):
    base = tmp_path / "base.csv"
    pd.DataFrame({
        "ts_code": codes,
        "name": [f"测试{c}" for c in codes],
        "anchor_industry": ["银行"] * len(codes),
        "tdx_l1": ["银行"] * len(codes),
    }).to_csv(base, index=False)
    enriched = tmp_path / "enriched.csv"
    pd.DataFrame({
        "ts_code": codes,
        "pb": [0.5] * len(codes),
        "pe_ttm": [5.0] * len(codes),
        "rise_from_1y_low_pct": [1.0] * len(codes),
    }).to_csv(enriched, index=False)
    return str(base), str(enriched)


def test_negative_pb_never_gets_full_score(tmp_path):
    """PB<=0 的股票不得参与估值打分：既不拿 100 分，也不得进入优选池。"""
    # 函数级守卫：ignore_if_le_zero=True 时 v<=0 返回 None；False 时才暴露旧隐患
    tiers = [{"delta": 0, "score": 100}, {"else": 25}]
    assert scoring_mod.score_anchor_tiers(-1.0, 0.5, tiers, direction="lower_better",
                                          ignore_if_le_zero=True) is None
    assert scoring_mod.score_anchor_tiers(0.0, 0.5, tiers, direction="lower_better",
                                          ignore_if_le_zero=True) is None
    # 旧行为对照（仅证明危害存在，不代表线上仍如此）
    assert scoring_mod.score_anchor_tiers(-1.0, 0.5, tiers, direction="lower_better",
                                          ignore_if_le_zero=False) == 100

    config_path = _write_scoring_config(tmp_path, with_negatives=False)
    codes = ["A01.SH", "A02.SH"]
    base_path, enriched_path = _write_universe_csvs(tmp_path, codes)
    # 覆盖 A01 为资不抵债（pb=-0.5）：默认 ignore_if_le_zero=True 应把它踢出候选
    pd.DataFrame({
        "ts_code": codes,
        "pb": [-0.5, 0.5],
        "pe_ttm": [5.0, 5.0],
        "rise_from_1y_low_pct": [1.0, 1.0],
    }).to_csv(enriched_path, index=False)

    result = scoring_mod.run_scoring(config_path, base_path, enriched_path,
                                     str(tmp_path / "nope.db"), min_score=70, write_csv=False)
    assert {row["ts_code"] for row in result["data"]} == {"A02.SH"}, \
        "负 PB 股票不得进入优选池（此前会因 v<=anchor 拿满分入池）"


def test_risk_flags_table_used_when_csv_missing(tmp_path):
    """risk_basics.csv 缺失时只读回退 user_data.db.risk_flags；未匹配/NaN 行不得静默放行。"""
    config_path = _write_scoring_config(tmp_path, with_negatives=True)
    codes = ["A01.SH", "A02.SH", "A03.SH"]
    base_path, enriched_path = _write_universe_csvs(tmp_path, codes)

    db_path = str(tmp_path / "user_data.db")  # autouse fixture 已建全表（含 risk_flags）
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO risk_flags(ts_code, name, industry, debt_ratio_pct, "
            "goodwill_intangibles_pct, controller_pledge_pct, is_st, has_major_event) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("A01.SH", "测试一", "银行", 20.0, 5.0, 5.0, 0, 0),   # 全部通过
                ("A02.SH", "测试二", "银行", 20.0, 5.0, 5.0, 1, 0),   # is_st → 重大事件剔除
                # A03.SH 无风险记录：行级缺失必须被标记为不通过，而不是 NaN>max 静默放行
            ],
        )
        conn.commit()

    result = scoring_mod.run_scoring(config_path, base_path, enriched_path,
                                     db_path, min_score=70, write_csv=False)
    assert {row["ts_code"] for row in result["data"]} == {"A01.SH"}, \
        "risk_flags 回退：ST 股与无风险记录行都应被排除"
    assert result["pool_preserved"] is False


def test_missing_risk_source_preserves_existing_stock_pool(tmp_path):
    """风险数据完全缺失时不得清空库内原有优选池，并返回 pool_preserved=True。"""
    config_path = _write_scoring_config(tmp_path, with_negatives=True)
    base_path, enriched_path = _write_universe_csvs(tmp_path, ["A01.SH"])

    db_path = str(tmp_path / "user_data.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO stock_pool(ts_code, name, industry, pb, pe, anchor_pb, score, updated_at) "
            "VALUES ('OLD.SH', '旧股票', '银行', 0.5, 5, 1, 99, '2026-01-01 00:00:00')"
        )
        conn.commit()

    result = scoring_mod.run_scoring(config_path, base_path, enriched_path,
                                     db_path, min_score=70, write_csv=False)
    assert result["pool_count"] == 0
    assert result["pool_preserved"] is True
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT ts_code FROM stock_pool").fetchall()
    assert [r[0] for r in rows] == ["OLD.SH"], "候选为空不得清空原池"


# ─────────────────────────────────────────────────────────────
# 实盘策略引擎（单元层）
# ─────────────────────────────────────────────────────────────

def _engine_config(method="from_1y_low", thresholds=None, limits=None):
    return {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": limits or {"max_industry_pct": 3.0, "max_total_position_pct": 66.7},
        },
        "sell_rules": {
            "method": method,
            method: {"thresholds": thresholds if thresholds is not None else [
                {"rise_pct": 100, "sell_ratio": 0.5},
                {"rise_pct": 200, "sell_ratio": 0.5},
            ]},
        },
    }


def _stock(ts_code, industry="消费", pb=0.8, pe=8.0, close_price=10.0, rise_pct=20.0):
    return {
        "ts_code": ts_code, "name": ts_code, "industry": industry,
        "pb": pb, "pe": pe, "anchor_pb": 1.0, "score": 70.0,
        "close_price": close_price, "rise_from_1y_low_pct": rise_pct,
    }


def test_from_buy_pb_uses_cost_gain_basis():
    """from_buy_pb 应以较成本价涨幅判定：距一年低点高位建仓后下跌不得误止盈。"""
    cfg = _engine_config(
        method="from_buy_pb",
        thresholds=[{"buy_pb_max": 1.0, "rise_pct": 50, "sell_ratio": 0.5}],
    )
    # 场景1：一年低点涨幅 52% ≥ 50%，但较成本价(30→28)实际下跌 → HOLD，不得误触发
    row = _stock("600000.SH", close_price=28.0, rise_pct=52.0)
    holdings_map = {"600000.SH": {"quantity": 1000, "cost_price": 30.0, "buy_pb": 0.8}}
    signals = strategy_engine.generate_signals(cfg, [row], holdings_map)
    assert signals[0].signal == "HOLD", "较成本价亏损时不得按一年低点涨幅误止盈"

    # 场景2：较成本价(20→32)涨 60% ≥ 50% → 触发止盈（即使一年低点涨幅只有 10%）
    row2 = _stock("600001.SH", close_price=32.0, rise_pct=10.0)
    holdings_map2 = {"600001.SH": {"quantity": 1000, "cost_price": 20.0, "buy_pb": 0.8}}
    signals2 = strategy_engine.generate_signals(cfg, [row2], holdings_map2)
    assert signals2[0].signal == "SELL_CANDIDATE"

    # 场景3：无有效成本价时回退 rise_pct（兼容历史持仓）
    row3 = _stock("600002.SH", close_price=15.0, rise_pct=60.0)
    holdings_map3 = {"600002.SH": {"quantity": 1000, "buy_pb": 0.8}}
    signals3 = strategy_engine.generate_signals(cfg, [row3], holdings_map3)
    assert signals3[0].signal == "SELL_CANDIDATE"


def test_from_1y_low_tier_gate_prevents_repeat_halving():
    """from_1y_low：已触发档位不重复触发；更高档位仍可继续减仓。"""
    cfg = _engine_config()
    # 涨幅 150% 落在 100 档：默认（无 max_triggered_sell_tier）→ 触发，保持旧行为兼容
    row = _stock("600000.SH", close_price=25.0, rise_pct=150.0)
    base_holdings = {"quantity": 1000, "cost_price": 10.0}
    signals = strategy_engine.generate_signals(cfg, [row], {"600000.SH": dict(base_holdings)})
    assert signals[0].signal == "SELL_CANDIDATE"

    # 已触发过 100 档：横盘在 150% → 不得再次减半
    gated = dict(base_holdings, max_triggered_sell_tier=100.0)
    signals2 = strategy_engine.generate_signals(cfg, [row], {"600000.SH": gated})
    assert signals2[0].signal == "HOLD", "同一档位横盘不得重复触发止盈"

    # 涨到 250% 命中更高的 200 档 → 仍应触发
    row3 = _stock("600000.SH", close_price=35.0, rise_pct=250.0)
    signals3 = strategy_engine.generate_signals(cfg, [row3], {"600000.SH": gated})
    assert signals3[0].signal == "SELL_CANDIDATE"


def test_one_lot_buy_cannot_break_industry_cap():
    """预算不足一手时，强买一手会突破行业上限 → NO_ACTION/blocked_by_industry。"""
    cfg = _engine_config(limits={"max_industry_pct": 3.0, "max_total_position_pct": 95.0})
    market_data = [_stock("000001.SZ", industry="地产", close_price=100.0)]
    signals = strategy_engine.generate_signals(cfg, market_data, {})
    assert signals[0].signal == "BUY_CANDIDATE"

    # 总资产 10 万：他行业持仓 8.8 万（总仓位 88% < 95% 不挡），现金 1.2 万 ≥ 一手(1 万)
    holdings = [{"ts_code": "600000.SH", "name": "600000.SH", "industry": "银行",
                 "quantity": 880, "cost_price": 100.0, "market_value": 88_000.0,
                 "current_price": 100.0}]
    account = {"cash_balance": 12_000, "total_assets": 100_000}
    decisions = strategy_engine.make_decisions(cfg, signals, holdings, account)
    d = decisions[0]
    assert d.action == "NO_ACTION" and d.blocked_by == "industry_limit", \
        "行业预算仅 3000 元，不得强买一手(10000 元)突破上限"


def test_fetch_market_prices_window_relative_to_db_max(tmp_path):
    """一年低点窗口以库内 MAX(trade_date) 回推 365 天，而非 SQLite UTC date('now')。"""
    db = tmp_path / "market.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, low REAL, close REAL)")
        conn.executemany(
            "INSERT INTO daily_price VALUES (?, ?, ?, ?)",
            [
                ("601098.SH", "2019-06-01", 1.0, 1.0),    # 窗口外（基准日前 >365 天）
                ("601098.SH", "2020-06-01", 5.0, 6.0),    # 窗口内最低 5
                ("601098.SH", "2020-12-31", 15.0, 20.0),  # 最新收盘 20 → 涨幅 300%
            ],
        )
        conn.commit()

    result = strategy_engine._fetch_market_prices(str(db), ["601098.SH"])
    info = result["601098.SH"]
    assert info["close_price"] == 20.0
    assert info["min_1y_low"] == 5.0, "窗口外的 1 元低点不得污染一年低点"
    assert info["rise_from_1y_low_pct"] == 300.0


# ─────────────────────────────────────────────────────────────
# 实盘策略引擎（run_strategy 端到端）
# ─────────────────────────────────────────────────────────────

@pytest.fixture
def strategy_project(tmp_path):
    """构造一次性项目根：data/ 双库 + config/dashu_v1.yaml + config/scoring.yaml。"""
    from web.backend import database

    root = tmp_path
    (root / "data").mkdir()
    (root / "config").mkdir()
    user_db = root / "data" / "user_data.db"
    market_db = root / "data" / "market.db"

    conn = sqlite3.connect(user_db)
    database._create_tables(conn)
    conn.execute(
        "INSERT OR REPLACE INTO strategies(id, name, config_path) "
        "VALUES ('dashu_v1', '大数v1', 'config/dashu_v1.yaml')"
    )
    conn.executescript("""
        INSERT INTO accounts(id, name, cash_balance) VALUES ('acct', '测试账户', 50000);
        INSERT INTO stock_industry(ts_code, name, tdx_l1, anchor_industry)
            VALUES ('601098.SH', '测试煤炭', '煤炭开采', '煤炭');
        INSERT INTO holdings(account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb)
            VALUES ('acct', '601098.SH', '测试煤炭', 1000, 5.0, 5000.0, 0.4);
    """)
    conn.commit()
    conn.close()

    with sqlite3.connect(market_db) as mconn:
        mconn.executescript("""
            CREATE TABLE daily_price(ts_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL);
            CREATE TABLE daily_valuation(ts_code TEXT, trade_date TEXT, pb REAL, pe_ttm REAL, method TEXT,
                                         PRIMARY KEY(ts_code, trade_date));
            CREATE TABLE market_monthly(year_month TEXT PRIMARY KEY, pb_close REAL);
        """)
        mconn.executemany(
            "INSERT INTO daily_price VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("601098.SH", "2024-06-01", 1, 1, 1, 1),      # 窗口外低 1
                ("601098.SH", "2025-12-01", 5, 6, 5, 6),      # 窗口内低 5
                ("601098.SH", "2026-11-17", 19, 20, 15, 20),  # 最新收盘 20 → 涨 300%
            ],
        )
        mconn.execute("INSERT INTO daily_valuation VALUES ('601098.SH', '2026-11-17', 0.4, 6.0, 'test')")
        mconn.execute("INSERT INTO market_monthly VALUES ('2026-11', 1.2)")
        mconn.commit()

    strategy_cfg = {
        "buy_rules": {
            "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
            "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
            "position_limits": {"max_industry_pct": 3.0, "max_total_position_pct": 66.7},
        },
        "sell_rules": {"method": "from_1y_low",
                       "from_1y_low": {"thresholds": [{"rise_pct": 100, "sell_ratio": 0.5}]}},
    }
    (root / "config" / "dashu_v1.yaml").write_text(
        yaml.safe_dump(strategy_cfg, allow_unicode=True), encoding="utf-8")
    scoring_cfg = {"positives": {"pb": {"anchor_default": 1.0,
                                        "anchors_by_industry": {"煤炭": 0.5}}}}
    (root / "config" / "scoring.yaml").write_text(
        yaml.safe_dump(scoring_cfg, allow_unicode=True), encoding="utf-8")

    return str(root)


def test_holding_dropped_from_pool_still_gets_sell_signal(strategy_project):
    """持仓股掉出 stock_pool：仍补构造行情行并触发止盈，pb/anchor_pb 从估值与锚点补齐。"""
    result = strategy_engine.run_strategy(
        strategy_id="dashu_v1", account_id="acct", run_date="2026-11-17",
        project_root=strategy_project)
    assert result.error is None, f"策略运行失败: {result.error}"

    sm = {s.ts_code: s for s in result.signals}
    assert "601098.SH" in sm, "掉出优选池的在持股仍必须被监控"
    sig = sm["601098.SH"]
    assert sig.signal == "SELL_CANDIDATE", "大涨持仓股不得因不在池内而漏报止盈信号"
    assert sig.rise_from_1y_low_pct == 300.0
    assert sig.pb == 0.4, "补构造行应从 daily_valuation 补齐最新 pb"
    assert sig.pb_anchor == 0.5, "补构造行应按 scoring.yaml 行业锚点补齐 anchor_pb"

    dm = {d.ts_code: d for d in result.decisions}
    assert dm["601098.SH"].action == "SELL"
    assert dm["601098.SH"].quantity == 500


def test_empty_pool_and_no_holdings_reports_new_error(strategy_project, tmp_path):
    """stock_pool 空且账户无在持仓才报错，文案区分两种成因。"""
    db = f"{strategy_project}/data/user_data.db"
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM holdings")
        conn.commit()

    result = strategy_engine.run_strategy(
        strategy_id="dashu_v1", account_id="acct", run_date="2026-11-17",
        project_root=strategy_project)
    assert result.error == "stock_pool is empty and account has no active holdings."


# ─────────────────────────────────────────────────────────────
# 回测引擎
# ─────────────────────────────────────────────────────────────

@pytest.fixture
def bt_params():
    return {
        "buy_pb_max": 2.0, "buy_pe_max": 20.0, "market_pb_halt": 2.5,
        "sell_method": "from_1y_low", "sell_rise_pct": 100.0,
        "sell_thresholds": [{"rise_pct": 100, "sell_ratio": 0.5},
                            {"rise_pct": 200, "sell_ratio": 0.5}],
        "anchors_by_industry": {}, "default_pb_anchor": 1.0,
        "high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0,
        "max_industry_pct": 3.0, "max_total_pct": 66.7,
        "per_stock_pct": 3.0, "max_stocks": 60,
    }


def _bt_row(ts_code, pb=0.8, pe_ttm=8.0, close_price=10.0, min_1y_low=5.0):
    return {"ts_code": ts_code, "pb": pb, "pe_ttm": pe_ttm,
            "close_price": close_price, "min_1y_low": min_1y_low}


def test_backtest_suspended_day_keeps_last_price():
    """停牌日无当日报价：沿用最近一次 last_price 估值，不回跳历史成本价。"""
    state = bt.BTState(cash=0.0, holdings={
        "000001.SZ": bt.BTHolding(ts_code="000001.SZ", quantity=1000,
                                  avg_cost=10.0, total_cost=10000.0),
    })
    assert state.market_value({"000001.SZ": 20.0}) == 20_000.0
    assert state.holdings["000001.SZ"].last_price == 20.0, "有报价时必须刷新 last_price"

    # 停牌日：prices 缺失该股票 → 用最近报价 20 估值（旧实现会回跳成本 10）
    assert state.market_value({}) == 20_000.0

    # 从未有过报价的新持仓 → 回退 avg_cost
    fresh = bt.BTHolding(ts_code="600000.SH", quantity=100, avg_cost=7.0, total_cost=700.0)
    s2 = bt.BTState(cash=0.0, holdings={"600000.SH": fresh})
    assert s2.market_value({}) == 700.0


def test_backtest_sideways_does_not_repeat_halving(bt_params):
    """股价在 100%~199% 横盘：首个档位触发一次后不得每月重复砍半直至卖空。"""
    state = bt.BTState(cash=50_000.0, holdings={
        "000001.SZ": bt.BTHolding(ts_code="000001.SZ", name="平安", industry="金融",
                                  quantity=1000, avg_cost=10.0, total_cost=10000.0),
    })
    industry_map = {"000001.SZ": {"industry": "金融", "name": "平安"}}
    # close=15, low=6 → rise 150%，落在 [100, 200) 档位
    snapshot = [_bt_row("000001.SZ", close_price=15.0, min_1y_low=6.0)]
    prices = {"000001.SZ": 15.0}
    trade_records = []

    for month in ("2025-01-31", "2025-02-28", "2025-03-31"):
        signals = bt._compute_signals(snapshot, state.holdings, industry_map, bt_params)
        bt._apply_decisions(state, signals, month, bt_params, trade_records, prices)

    sells = [t for t in trade_records if t["action"] == "SELL"]
    assert len(sells) == 1, f"横盘三个月只应触发一次减仓，实际 {len(sells)} 次"
    assert sells[0]["quantity"] == 500
    assert state.holdings["000001.SZ"].quantity == 500
    assert state.holdings["000001.SZ"].max_triggered_sell_tier == 100.0


def test_backtest_blocks_negative_valuation_and_st_buys(bt_params):
    """负 PB / 负 PE / ST 股严禁在回测中被买入。"""
    snapshot = [
        _bt_row("NEGPB.SH", pb=-1.0, pe_ttm=8.0, close_price=10.0, min_1y_low=8.0),
        _bt_row("NEGPE.SH", pb=0.8, pe_ttm=-5.0, close_price=10.0, min_1y_low=8.0),
        _bt_row("NULLPB.SH", pb=None, pe_ttm=8.0, close_price=10.0, min_1y_low=8.0),
        _bt_row("STK001.SH", pb=0.8, pe_ttm=8.0, close_price=10.0, min_1y_low=8.0),
    ]
    industry_map = {
        "NEGPB.SH": {"industry": "钢铁", "name": "钢铁股"},
        "NEGPE.SH": {"industry": "钢铁", "name": "亏损股"},
        "NULLPB.SH": {"industry": "钢铁", "name": "缺估值股"},
        "STK001.SH": {"industry": "钢铁", "name": "ST康达"},
    }
    signals = bt._compute_signals(snapshot, {}, industry_map, bt_params)
    sig_map = {s["ts_code"]: s for s in signals}

    assert all(s["signal"] != "BUY_CANDIDATE" for s in signals), "负/缺 PB 不得产生买入候选"
    assert "NEGPB.SH" not in sig_map and "NULLPB.SH" not in sig_map
    assert sig_map["NEGPE.SH"]["signal"] == "SKIP" and "PE" in sig_map["NEGPE.SH"]["reason"]
    assert sig_map["STK001.SH"]["signal"] == "SKIP" and "ST" in sig_map["STK001.SH"]["reason"]


def test_backtest_market_halt_blocks_add_position(bt_params):
    """market_pb_halt 时分批加仓同样不得买入（与首买语义一致）。"""
    params = {**bt_params, "max_industry_pct": 10.0}
    state = bt.BTState(cash=5_000_000.0, holdings={
        "600036.SH": bt.BTHolding(ts_code="600036.SH", name="招行", industry="银行",
                                  quantity=1000, avg_cost=50.0, total_cost=50000.0),
    })
    # close=42.5 较均价跌 15% ≥ 10%（偏低入场）→ HOLD 信号满足加仓条件
    snapshot = [_bt_row("600036.SH", pb=1.2, pe_ttm=8.0, close_price=42.5, min_1y_low=40.0)]
    industry_map = {"600036.SH": {"industry": "银行", "name": "招行"}}
    prices = {"600036.SH": 42.5}

    signals = bt._compute_signals(snapshot, state.holdings, industry_map, params)
    assert signals[0]["signal"] == "HOLD"

    halted_records = []
    bt._apply_decisions(state, signals, "2025-01-31", params, halted_records, prices,
                        market_halted=True)
    assert [t for t in halted_records if t["action"] == "BUY"] == [], \
        "市场 PB 超暂停线时不得分批加仓"

    normal_records = []
    bt._apply_decisions(state, signals, "2025-01-31", params, normal_records, prices)
    assert len([t for t in normal_records if t["action"] == "BUY"]) == 1, \
        "未暂停时同样条件应正常加仓（默认参数向后兼容）"
