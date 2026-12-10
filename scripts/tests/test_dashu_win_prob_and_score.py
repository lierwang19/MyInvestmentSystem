# -*- coding: utf-8 -*-
"""绝对胜算概率（《大数投资》原著标准版口径）与三好学生综合分单元测试。

覆盖 build_portfolio.calc_win_prob / calc_win_prob_detail / calc_three_good_score：
- 原著表4-1/4-2 普通行业 PB 节点
- 原著第四章 PB+PE 均值例子
- 特殊行业低锚点（银行/煤炭等 pb_low=0.5~0.6）
- 亏损股不倒挂、PE 缺失回退纯 PB
- 三好学生综合分权重归一化与边界值（与 score_universe.py 同口径）
"""
import math

import build_portfolio as bp


# ---------- 绝对胜算概率 ----------

def test_metric_prob_boundaries():
    f = bp._calc_metric_prob
    assert f(1.0, 1.0, 2.5) == 0.95        # val <= low
    assert f(0.8, 1.0, 2.5) == 0.95
    assert f(2.5, 1.0, 2.5) == 0.50        # val >= high
    assert f(3.0, 1.0, 2.5) == 0.50
    assert math.isclose(f(1.75, 1.0, 2.5), 0.95 - (0.75 / 1.5) * 0.45)


def test_book_tables_pb_nodes_normal_industry():
    # 原著表4-1/4-2：普通行业 anchor(pb_low)=1.0，PE 缺失回退纯 PB 胜算
    for pb, expected in [(2.5, 0.50), (2.0, 0.65), (1.5, 0.80), (1.0, 0.95), (0.8, 0.95)]:
        assert bp.calc_win_prob(pb, 1.0) == expected


def test_book_chapter_pb_pe_average_example():
    # 原著第四章均值例子：PB=1.2 → PB胜算0.89；PE=18（区间10~25）→ PE胜算0.71；均值 0.80
    assert bp.calc_win_prob(1.2, 1.0, pe=18.0) == 0.80
    detail = bp.calc_win_prob_detail(1.2, 1.0, pe=18.0)
    assert detail["win_prob_pb"] == 0.89
    assert detail["win_prob_pe"] == 0.71


def test_book_special_industry_lower_anchor():
    # 特殊行业锚点 0.6：pb_high = 0.6*2.5 = 1.5，节点整体下移
    assert bp.calc_win_prob(0.6, 0.6) == 0.95
    assert bp.calc_win_prob(1.2, 0.6) == 0.65
    assert bp.calc_win_prob(1.5, 0.6) == 0.50


def test_loss_stock_no_inversion():
    # 亏损股（PE<=0）p_pe 固定 0.50，不得高于微利股，防止倒挂
    loss = bp.calc_win_prob_detail(1.0, 1.0, pe=-5.0)
    zero = bp.calc_win_prob_detail(1.0, 1.0, pe=0.0)
    slight = bp.calc_win_prob_detail(1.0, 1.0, pe=10.0)  # pe_low → p_pe = 0.95
    assert loss["win_prob_pe"] == 0.50
    assert zero["win_prob_pe"] == 0.50
    assert slight["win_prob_pe"] == 0.95
    assert loss["win_prob"] < slight["win_prob"]


def test_pe_is_loss_flag_precise_loss_identification():
    # pe_warning='not_applicable'（TTM 归母净利润为负）场景：pe 缺失但显式标记亏损，
    # PE胜算固定 0.50 → P=(PB胜算+0.50)/2，不得回退纯 PB 而拿到虚高胜算（防倒挂）
    detail = bp.calc_win_prob_detail(1.0, 1.0, pe=None, pe_is_loss=True)
    assert detail["win_prob_pe"] == 0.50
    assert detail["pe_is_loss"] is True
    assert detail["win_prob"] == 0.725  # (0.95 + 0.50) / 2
    assert bp.calc_win_prob(1.0, 1.0, pe=None, pe_is_loss=True) == 0.725
    # 亏损标记优先于残留的正 PE（canonical not_applicable 但行情缓存仍有正值）
    flagged = bp.calc_win_prob_detail(1.0, 1.0, pe=18.0, pe_is_loss=True)
    assert flagged["win_prob_pe"] == 0.50 and flagged["win_prob"] == 0.725
    # 亏损胜算必须低于微利股（PE=10 → p_pe=0.95），不得倒挂
    slight = bp.calc_win_prob_detail(1.0, 1.0, pe=10.0)
    assert detail["win_prob"] < slight["win_prob"]


def test_pe_is_loss_defaults_keep_legacy_behaviour():
    # 不传 pe_is_loss 的旧调用：正 PE 正常计算、缺失回退纯 PB，且不带亏损标记
    normal = bp.calc_win_prob_detail(1.0, 1.0, pe=18.0)
    assert normal["win_prob_pe"] == 0.71 and normal["pe_is_loss"] is False
    missing = bp.calc_win_prob_detail(2.0, 1.0)
    assert missing["win_prob_pe"] is None and missing["pe_is_loss"] is False


def test_pe_is_loss_invalid_pb_or_anchor_returns_half():
    for pb, anchor in [(-1.0, 1.0), (0.0, 1.0), (1.0, 0.0), (1.0, -2.0)]:
        detail = bp.calc_win_prob_detail(pb, anchor, pe=None, pe_is_loss=True)
        assert detail["win_prob"] == 0.50
        assert detail["win_prob_pb"] == 0.50
        assert detail["pe_is_loss"] is True


def test_pe_missing_or_invalid_falls_back_to_pure_pb():
    for pe in (None, float("nan"), float("inf")):
        detail = bp.calc_win_prob_detail(2.0, 1.0, pe=pe)
        assert detail["win_prob_pe"] is None
        assert detail["win_prob"] == 0.65
        # 旧调用签名（不传 pe）保持向后兼容，结果一致
        assert bp.calc_win_prob(2.0, 1.0) == 0.65


def test_invalid_pb_or_anchor_returns_half():
    for pb, anchor in [(-1.0, 1.0), (0.0, 1.0), (1.0, 0.0), (1.0, -2.0)]:
        assert bp.calc_win_prob(pb, anchor) == 0.50
        detail = bp.calc_win_prob_detail(pb, anchor, pe=12.0)
        assert detail["win_prob"] == 0.50
        assert detail["win_prob_pb"] == 0.50


# ---------- 三好学生综合分（与大数优选池同口径） ----------

POS_CFG = {
    "weights": {"pb": 0.4, "pe_ttm": 0.4, "distance_from_1y_low": 0.2},
    "pb": {
        "anchor_default": 1.0,
        "tiers_mode": "additive",
        "anchors_by_industry": {"银行": 0.5},
        "tiers": [{"delta": 0, "score": 100}, {"delta": 0.2, "score": 90}, {"else": 25}],
    },
    "pe_ttm": {
        "anchor_default": 8,
        "ignore_if_le_zero": True,
        "tiers_mode": "additive",
        "tiers": [{"delta": 0, "score": 100}, {"delta": 2, "score": 90}, {"else": 25}],
    },
    "distance_from_1y_low": {
        "buckets": [{"max": 3, "score": 100}, {"max": 6, "score": 90}, {"else": 25}],
    },
}


def test_three_good_full_weights():
    # 三项齐全且全部满分：(0.4*100 + 0.4*100 + 0.2*100) / 1.0 = 100.0
    assert bp.calc_three_good_score(0.8, 6, 2, "普通行业", POS_CFG) == 100.0


def test_three_good_missing_pe_renormalizes():
    # PE 缺失 → PB(100)*0.4 + 距低点(50%→25)*0.2 按 0.6 归一化 = 75.0
    assert bp.calc_three_good_score(0.8, None, 50, "普通行业", POS_CFG) == 75.0


def test_three_good_loss_pe_scores_zero_no_inversion():
    # 亏损防倒挂：pe<=0 或显式 pe_is_loss=True → PE 分项计 0 分、以完整 40% 权重参与加权，
    # 不再当成“数据缺失”跳过归一化。PB=满分100、距低点=满分100 时亏损股总分 =
    # (0.4*100 + 0.4*0 + 0.2*100) / 1.0 = 60.0，不得再得 100.0 压过健康盈利股。
    assert bp.calc_three_good_score(0.8, -10, 2, "普通行业", POS_CFG) == 60.0
    assert bp.calc_three_good_score(0.8, None, 2, "普通行业", POS_CFG, pe_is_loss=True) == 60.0
    # 亏损标记优先于残留正 PE（canonical not_applicable 但行情缓存仍有正值）
    assert bp.calc_three_good_score(0.8, 6, 2, "普通行业", POS_CFG, pe_is_loss=True) == 60.0
    # 亏损股总分必须低于三项齐全的健康盈利股（100.0），不倒挂
    healthy = bp.calc_three_good_score(0.8, 6, 2, "普通行业", POS_CFG)
    assert healthy == 100.0


def test_three_good_pe_truly_missing_still_renormalizes():
    # PE 真正缺失（pe=None 且未标亏损）→ 仍按有效权重归一化，不受亏损计 0 分影响
    no_pe = bp.calc_three_good_score(0.8, None, 2, "普通行业", POS_CFG)
    assert no_pe == 100.0
    # NaN 同义于缺失（未标亏损时不按亏损计 0 分）
    assert bp.calc_three_good_score(0.8, float("nan"), 2, "普通行业", POS_CFG) == 100.0


def test_three_good_anchor_by_industry_and_tier_boundary():
    # 银行锚点 0.5：pb=0.5 → delta0(100)；pb=0.7 diff=0.2 → 90；pb=2 diff=1.5 → else 25
    common = (8, 2)  # pe=8 满分锚点、rise=2 满分桶
    assert bp.calc_three_good_score(0.5, *common, "银行", POS_CFG) == 100.0
    assert bp.calc_three_good_score(0.7, *common, "银行", POS_CFG) == 96.0
    assert bp.calc_three_good_score(2.0, *common, "银行", POS_CFG) == 70.0


def test_three_good_nan_treated_as_missing():
    # NaN 分项与 None 同义：按有效权重归一化
    assert bp.calc_three_good_score(0.8, 6, float("nan"), "普通行业", POS_CFG) == 100.0


def test_three_good_rounds_to_one_decimal():
    # 等权 (100 + 90 + 25)/3 = 71.666… → 保留 1 位小数 71.7
    cfg = dict(POS_CFG, weights={"pb": 1 / 3, "pe_ttm": 1 / 3, "distance_from_1y_low": 1 / 3})
    assert bp.calc_three_good_score(0.8, 10, 50, "普通行业", cfg) == 71.7


def test_three_good_all_missing_returns_none():
    assert bp.calc_three_good_score(None, None, None, "普通行业", POS_CFG) is None
    # 权重全部缺失 → 有效权重和为 0，同样返回 None（持仓分析对空 positives 的行为）
    assert bp.calc_three_good_score(0.8, 6, 2, "普通行业", {}) is None
