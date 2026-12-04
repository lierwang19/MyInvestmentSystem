# -*- coding: utf-8 -*-
"""持仓买卖建议（严格对齐《大数投资》原著）单元测试。

覆盖 web.backend.api.analysis._decide_suggestion 纯函数与 analyze_holdings 输出的
industry_overweight / suggestion_reason 字段：
- 距1年低点 ≥100% → SELL1；≥200% → SELL2（原著减半卖出线）
- 亏损股即使有加仓空间也不标 BUY、不误标 SELL
- 一级行业 ≥5% 标记 industry_overweight=True 且不标 BUY
- 现价>成本 且 距1年低点涨>20% 拦截追涨 → HOLD
- 五项纪律全部满足 → BUY
- t < a*0.8 且未翻倍时不再机械 SELL（HOLD，防底部割肉/小涨误卖）
"""
import sqlite3
from contextlib import contextmanager
from unittest.mock import patch

from fastapi import HTTPException

from web.backend.api import analysis

CAP = 0.05


def decide(**overrides):
    """默认构造「五项纪律全部满足」的可 BUY 场景，按需覆盖单项条件。"""
    args = dict(
        valuation_actionable=True,
        is_cleared=False,
        quantity=100,
        target_weight=0.03,
        actual_weight=0.01,      # t > a*1.2 → 有加仓空间
        pe_is_loss=False,
        score=85.0,
        pb=1.2,
        pe=12.0,                 # <20 合格
        l1_actual=0.02,          # <5% 未超配
        sector_cap=CAP,
        cost=10.0,
        price=9.0,               # 现价≤成本 → 降成本加仓
        yearly_growth=15.0,      # ≤20% 低位区间
    )
    args.update(overrides)
    return analysis._decide_suggestion(**args)


# ---------- 纯函数：原著买卖纪律 ----------

def test_all_five_disciplines_met_buy():
    suggestion, reason = decide()
    assert suggestion == "BUY"
    assert "符合大数加仓标准" in reason


def test_double_low_return_triggers_original_sell_lines():
    # 原著减半卖出线：每涨 100% 再减一份
    for growth, expected in [(99.9, "HOLD"), (100.0, "SELL1"), (150.0, "SELL1"),
                             (200.0, "SELL2"), (260.0, "SELL2")]:
        suggestion, reason = decide(yearly_growth=growth)
        if expected == "HOLD":
            assert suggestion == "BUY"  # 99.9% 未触发卖出线，仍满足 BUY
        else:
            assert suggestion == expected
            assert "原著减半卖出线" in reason


def test_loss_stock_never_buy_even_with_room():
    # 亏损股即使 t > a*1.2、评分估值全合格也不 BUY；未翻倍不误标 SELL
    for growth in (0.0, 50.0):
        suggestion, reason = decide(pe_is_loss=True, yearly_growth=growth)
        assert suggestion == "HOLD"
        assert "亏损股" in reason


def test_industry_overweight_blocks_buy():
    # 一级行业 ≥5%：即使其余四项全满足也不 BUY，原因清晰
    for l1 in (0.05, 0.08):
        suggestion, reason = decide(l1_actual=l1)
        assert suggestion == "HOLD"
        assert "一级行业超配" in reason and "暂停加仓" in reason


def test_chase_high_blocked():
    # 现价高于成本且距1年低点涨>20%：拦截追涨 → HOLD
    suggestion, reason = decide(cost=10.0, price=13.0, yearly_growth=45.0)
    assert suggestion == "HOLD"
    assert "不追涨" in reason
    # 现价≤成本时即使涨幅超 20% 也允许（降成本加仓）
    assert decide(cost=10.0, price=9.5, yearly_growth=45.0)[0] == "BUY"


def test_below_target_no_mechanical_sell():
    # 旧规则 t < a*0.8 → SELL 已取消：仓位远超目标但未翻倍时标 HOLD，防底部割肉
    suggestion, reason = decide(target_weight=0.01, actual_weight=0.05)
    assert suggestion == "HOLD"
    assert "接近或达到目标权重" in reason


def test_score_or_valuation_below_standard_hold():
    for overrides in ({"score": 69.9}, {"score": None}, {"pb": 2.3}, {"pb": None},
                      {"pb": -1.0}, {"pe": 25.0}):
        suggestion, reason = decide(**overrides)
        assert suggestion == "HOLD"
        assert "评分/估值未达买入标准" in reason


def test_pe_missing_is_not_a_valuation_failure():
    # PE 缺失（None）不算估值不达标：PB<2、高分仍可 BUY
    assert decide(pe=None)[0] == "BUY"


def test_valuation_unavailable_returns_none():
    # 估值不可用优先于一切买卖判定（包括翻倍卖出线）
    suggestion, reason = decide(valuation_actionable=False, yearly_growth=300.0)
    assert suggestion is None
    assert reason == "估值数据暂不可用"


def test_cleared_holding_fixed_hold():
    for quantity in (0, -1):
        suggestion, reason = decide(quantity=quantity, yearly_growth=300.0)
        assert suggestion == "HOLD" and reason == "已清仓"


# ---------- 集成：analyze_holdings 输出新字段与超配口径 ----------

def test_analyze_holdings_exposes_overweight_flag_and_reason():
    from scripts.tests.test_accounts_db_performance import _init_user_db
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_user_db(conn)
    # 'ow'：无现金、单持仓 → 实际权重 100% ≥5%，一级行业超配
    conn.execute("INSERT INTO accounts(id,name,cash_balance) VALUES('ow','ow',0)")
    # 'light'：高现金摊薄 → 权重 <5%，不超配
    conn.execute("INSERT INTO accounts(id,name,cash_balance) VALUES('light','light',24000)")
    for acc in ("ow", "light"):
        conn.execute(
            "INSERT INTO holdings(account_id,ts_code,name,quantity,cost_price,total_cost)"
            " VALUES(?,'600000.SH','fixture',100,10,1000)", (acc,))
    conn.commit()

    @contextmanager
    def user_db():
        yield conn

    @contextmanager
    def no_market():
        yield None

    from web.backend.services.production_market import sh_now
    stamp = sh_now().strftime("%Y%m%d%H%M%S")
    finance = {"600000.SH": dict(pb_source="tdx_financial_current", pb_bvps=60,
                                 pb_period_end="2026-06-30", pb_announce_date="2026-08-20")}
    # pb_reference 必须与 price/pb_bvps=12/60=0.2 一致，否则 current_pb.evaluate
    # 的一致性守卫会拒绝 pb（independent_pb_basis_mismatch → 估值不可用）
    quote = {"600000.SH": dict(price=12, pb_reference=.2, source="tencent_a", quote_time=stamp)}
    reference = {"600000.SH": dict(latest=10, low_252d=8, low_756d=5, low_all=8)}
    try:
        with patch("web.backend.services.current_pb.policy", return_value=dict(enabled=False)), \
             patch("web.backend.database.get_db", user_db), \
             patch("web.backend.database.get_market_db", no_market), \
             patch.object(analysis, "_get_industry_base_map",
                          return_value={"600000.SH": dict(tdx_l1="金融", tdx_l2="公路铁路", anchor_industry="公路铁路")}), \
             patch("web.backend.services.production_market.cache_token", side_effect=HTTPException(503)), \
             patch("web.backend.services.production_market.enabled", return_value=True), \
             patch("web.backend.services.production_market.reference_prices", return_value=reference), \
             patch("web.backend.services.current_pb.financials", return_value=finance), \
             patch("web.backend.services.holding_prices.live_prices", return_value=quote):
            analysis._HOLDINGS_RESPONSE_CACHE.clear()
            ow = analysis.analyze_holdings("ow")["holdings"][0]
            assert ow["industry_overweight"] is True
            assert ow["suggestion"] == "HOLD"
            assert "一级行业超配" in ow["suggestion_reason"]

            analysis._HOLDINGS_RESPONSE_CACHE.clear()
            light = analysis.analyze_holdings("light")["holdings"][0]
            # 权重 1200/25200≈4.8% <5%：不超配；现价>成本且涨50%>20%，追涨拦截不标 BUY
            assert light["industry_overweight"] is False
            assert light["suggestion"] != "BUY"
            assert isinstance(light["suggestion_reason"], str) and light["suggestion_reason"]
    finally:
        analysis._HOLDINGS_RESPONSE_CACHE.clear()
        conn.close()
