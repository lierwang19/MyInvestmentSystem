# -*- coding: utf-8 -*-
"""
score_candidates.py — 行业锚点驱动的“台阶打分”
- PB/PE：按行业锚点 + tiers 自动生成分数桶
- 距一年低点：沿用固定桶
- 三负 / 一重大 / 硬性规则 / 三张输出表
"""
import os
import sys
import math
import argparse
import pandas as pd

try:
    import yaml
except ModuleNotFoundError:
    raise SystemExit("请先安装依赖： pip install pyyaml pandas")

_SCORING_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCORING_DIR not in sys.path:
    sys.path.insert(0, _SCORING_DIR)

from scoring import (  # noqa: E402
    compute_weighted_score,
    get_config_l2_aliases,
    is_st_name,
    resolve_industry_anchor_detail,
    score_anchor_tiers,
    score_buckets,
    to_float,
)


def load_yaml(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def read_csv(path: str) -> pd.DataFrame:
    if not path or not os.path.exists(path):
        return pd.DataFrame()
    return pd.read_csv(path, dtype={"ts_code": str})


def _coalesce_merged_columns(df: pd.DataFrame, cols=("name", "tdx_l1", "tdx_l2", "anchor_industry")) -> pd.DataFrame:
    """规范化 base 与 enriched 合并后的重名列（避免产生 name_x/name_y 后访问失败）。"""
    for col in cols:
        en_col = f"{col}_en"
        if col not in df.columns and en_col in df.columns:
            df[col] = df[en_col]
        elif col in df.columns and en_col in df.columns:
            base_s = df[col].replace({"": None, "nan": None, "NaN": None})
            en_s = df[en_col].replace({"": None, "nan": None, "NaN": None})
            df[col] = base_s.combine_first(en_s)
        elif col not in df.columns:
            df[col] = ""
    return df


def to_bool(x):
    if isinstance(x, bool):
        return x
    if isinstance(x, (int, float)):
        return math.isfinite(x) and x != 0
    if isinstance(x, str):
        return x.strip().lower() in ("1", "true", "yes", "y", "t", "是")
    return False


# -------- negatives / major --------
def apply_three_negatives(row, cfg_neg: dict, industry_medians: dict) -> tuple[bool, list[str]]:
    reasons = []
    ok = True

    def fail(msg):
        nonlocal ok
        ok = False
        reasons.append(msg)

    pass_missing = bool(cfg_neg.get("treat_missing_as_pass", False))

    # 资产负债率 <= 行业中位数（与 scoring.py 保持一致）
    dr = cfg_neg.get("debt_ratio") or {}
    if dr and dr.get("condition", "below_industry_median") == "below_industry_median":
        dr_field = dr.get("field_pct", "debt_ratio_pct")
        by_ind = dr.get("by_industry_field", "tdx_l1")
        val = to_float(row.get(dr_field))
        ind = row.get(by_ind)
        med = industry_medians.get(ind) if ind in industry_medians else None
        if val is None or med is None:
            if not pass_missing:
                fail("资产负债率/行业中位数缺失")
        elif val > med:
            fail(f"资产负债率高于行业中位数({val:.1f}% > {med:.1f}%)")

    # 商誉+无形占比
    gi = cfg_neg.get("goodwill_intangibles") or {}
    if gi and "field_pct" in gi and "max_pct" in gi:
        v = to_float(row.get(gi["field_pct"]))
        if v is None:
            if not pass_missing:
                fail("商誉及无形资产占比缺失")
        elif v > float(gi["max_pct"]):
            fail(f"商誉及无形资产占比 {v:.1f}% 超阈值 {float(gi['max_pct']):.1f}%")

    # 质押/担保率
    pl = cfg_neg.get("controller_pledge") or {}
    if pl and "field_pct" in pl and "max_pct" in pl:
        v = to_float(row.get(pl["field_pct"]))
        if v is None:
            if not pass_missing:
                fail("控股股东质押/担保率缺失")
        elif v > float(pl["max_pct"]):
            fail(f"控股股东质押/担保率 {v:.1f}% 超阈值 {float(pl['max_pct']):.1f}%")

    return ok, reasons


def apply_major_events(row, cfg_major: dict) -> tuple[bool, list[str]]:
    reasons = []
    ok = True

    def fail(msg):
        nonlocal ok
        ok = False
        reasons.append(msg)

    if to_bool(row.get(cfg_major.get("st_flag_field", "st_flag"))):
        fail("ST/风险警示")
    if to_bool(row.get(cfg_major.get("major_flag_field", "major_event_flag"))):
        fail("重大事项标记")

    kws = [str(x).strip() for x in (cfg_major.get("keywords") or []) if str(x or "").strip()]
    if kws:
        text_fields = cfg_major.get("text_fields") or (
            "major_event_text",
            "major_event_desc",
            "event_desc",
            "risk_notes",
            "notes",
            "remarks",
            "name",
        )
        combined = " ".join(str(row.get(c, "") or "") for c in text_fields)
        for kw in kws:
            if kw in combined:
                fail(f"重大事项关键字命中:{kw}")
                break
    return ok, reasons


def score_dataframe(base: pd.DataFrame, enriched: pd.DataFrame, cfg: dict, risk: pd.DataFrame = None) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, list]:
    """复用生产打分规则（统一锚点、十进制分档、PB>0 守卫与候选准入）执行离线评分。"""
    base = base.copy()
    enriched = enriched.copy()
    base["ts_code"] = base["ts_code"].astype(str)
    enriched["ts_code"] = enriched["ts_code"].astype(str)

    df = base.merge(enriched, on="ts_code", how="inner", suffixes=("", "_en"))
    df = _coalesce_merged_columns(df)

    if risk is not None and not risk.empty:
        risk_c = risk.copy()
        risk_c["ts_code"] = risk_c["ts_code"].astype(str)
        df = df.merge(risk_c, on="ts_code", how="left", suffixes=("", "_risk"))

    # 硬性剔除
    excl = cfg.get("exclusions", {}) or {}
    keep = [True] * len(df)
    rejects = []
    if excl.get("exclude_if_st_in_name", True) and "name" in df.columns:
        idx = df["name"].apply(is_st_name)
        for i in df[idx].index:
            keep[i] = False
            rejects.append((df.at[i, "ts_code"], "名称含ST或退市"))
    min_price = float(excl.get("min_price", 0) or 0)
    if min_price > 0 and "latest" in df.columns:
        prices = df["latest"].map(to_float)
        idx = prices.notna() & (prices < min_price)
        for i in df[idx].index:
            keep[i] = False
            rejects.append((df.at[i, "ts_code"], f"价格<{min_price}"))
    min_mkt_cap = float(excl.get("min_market_cap", 0) or 0)
    if min_mkt_cap > 0:
        mkt_cols = [c for c in ("market_cap", "total_mv", "cir_mv", "流通市值") if c in df.columns]
        if mkt_cols:
            col = mkt_cols[0]
            vals = df[col].map(to_float)
            idx = vals.notna() & (vals < min_mkt_cap)
            for i in df[idx].index:
                keep[i] = False
                rejects.append((df.at[i, "ts_code"], f"{col}<{min_mkt_cap}"))

    # —— 三正打分（统一复用 scoring.py 锚点解析 + 十进制分档 + 归一化加权） ——
    pos = cfg.get("positives", {}) or {}
    weights = pos.get("weights", {}) or {}
    l2_aliases = get_config_l2_aliases(cfg)

    pb_cfg = pos.get("pb", {}) or {}
    pe_cfg = pos.get("pe_ttm", {}) or {}
    low_cfg = pos.get("distance_from_1y_low", {}) or {}

    pb_field = pb_cfg.get("field", "pb")
    pb_dir = pb_cfg.get("direction", "lower_better")
    pb_anchor_default = float(pb_cfg.get("anchor_default", 1.0))
    pb_ind_field = pb_cfg.get("industry_field_for_anchor", "anchor_industry")
    pb_anchors = pb_cfg.get("anchors_by_industry") or {}
    pb_tiers_mode = pb_cfg.get("tiers_mode", "ratio")
    pb_ignore_le_zero = bool(pb_cfg.get("ignore_if_le_zero", True))

    pe_field = pe_cfg.get("field", "pe_ttm")
    pe_dir = pe_cfg.get("direction", "lower_better")
    pe_anchor_default = float(pe_cfg.get("anchor_default", 8.0))
    pe_ind_field = pe_cfg.get("industry_field_for_anchor", "anchor_industry")
    pe_anchors = pe_cfg.get("anchors_by_industry") or {}
    pe_tiers_mode = pe_cfg.get("tiers_mode", "ratio")
    pe_ignore_le_zero = bool(pe_cfg.get("ignore_if_le_zero", True))

    low_field = low_cfg.get("field", "rise_from_1y_low_pct")
    low_dir = low_cfg.get("direction", "lower_better")
    low_buckets = low_cfg.get("buckets", [])

    totals, pb_s, pe_s, low_s = [], [], [], []
    anchor_pbs, anchor_pes = [], []

    for _, row in df.iterrows():
        pb_anchor, _, _ = resolve_industry_anchor_detail(
            row, pb_ind_field, pb_anchors, l2_aliases, pb_anchor_default
        )
        pb_val = to_float(row.get(pb_field))
        score_pb = score_anchor_tiers(
            row.get(pb_field) if (pb_val is not None and pb_val > 0) else None,
            pb_anchor,
            pb_cfg.get("tiers", []),
            direction=pb_dir,
            tiers_mode=pb_tiers_mode,
            ignore_if_le_zero=pb_ignore_le_zero,
        )

        pe_anchor, _, _ = resolve_industry_anchor_detail(
            row, pe_ind_field, pe_anchors, l2_aliases, pe_anchor_default
        )
        pe_val = to_float(row.get(pe_field))
        pe_is_loss = str(row.get("pe_is_loss", "")).strip().lower() in ("true", "1") or (
            pe_val is not None and pe_val <= 0
        )
        score_pe = (
            0.0
            if pe_is_loss
            else score_anchor_tiers(
                row.get(pe_field),
                pe_anchor,
                pe_cfg.get("tiers", []),
                direction=pe_dir,
                tiers_mode=pe_tiers_mode,
                ignore_if_le_zero=pe_ignore_le_zero,
            )
        )

        score_low = score_buckets(row.get(low_field), low_buckets, direction=low_dir)

        total = compute_weighted_score(
            {"pb": score_pb, "pe_ttm": score_pe, "distance_from_1y_low": score_low},
            weights,
            round_digits=2,
        )
        totals.append(total)
        pb_s.append(score_pb)
        pe_s.append(score_pe)
        low_s.append(score_low)
        anchor_pbs.append(pb_anchor)
        anchor_pes.append(pe_anchor)

    df["score_total"] = totals
    df["score_pb"] = pb_s
    df["score_pe_ttm"] = pe_s
    df["score_distance_from_1y_low"] = low_s
    df["anchor_pb"] = anchor_pbs
    df["anchor_pe"] = anchor_pes

    # —— 三负 / 一重大 ——
    neg = cfg.get("negatives", {}) or {}
    maj = cfg.get("major_events", {}) or {}
    med = {}
    dr_cfg = neg.get("debt_ratio") or {}
    dr_field = dr_cfg.get("field_pct", "debt_ratio_pct")
    by_ind = dr_cfg.get("by_industry_field", "tdx_l1")
    if dr_field and by_ind and dr_field in df.columns and by_ind in df.columns:
        sub = df[[by_ind, dr_field]].copy()
        sub[dr_field] = sub[dr_field].map(to_float)
        med = sub.groupby(by_ind)[dr_field].median().dropna().to_dict()

    pass_neg, neg_rea, pass_maj, maj_rea = [], [], [], []
    for _, row in df.iterrows():
        ok1, r1 = apply_three_negatives(row, neg, med)
        ok2, r2 = apply_major_events(row, maj)
        pass_neg.append(ok1)
        neg_rea.append(";".join(r1))
        pass_maj.append(ok2)
        maj_rea.append(";".join(r2))
    df["pass_negatives"] = pass_neg
    df["neg_reasons"] = neg_rea
    df["pass_major"] = pass_maj
    df["major_reasons"] = maj_rea

    # —— 汇总筛选（对齐生产准入：要求 PB 分和 PE 分均有效） ——
    out = cfg.get("outputs", {}) or {}
    raw_min = out.get("min_total_score")
    min_total = 70.0 if raw_min is None else float(raw_min)

    final_ok = []
    for pos_idx, (idx_label, row) in enumerate(df.iterrows()):
        k = keep[pos_idx]
        has_val = pd.notna(row["score_pb"]) and pd.notna(row["score_pe_ttm"]) and pd.notna(row["score_total"])
        score_ok = has_val and (float(row["score_total"]) >= min_total)
        ok = k and bool(row["pass_negatives"]) and bool(row["pass_major"]) and score_ok
        final_ok.append(ok)
        if not ok:
            reason = []
            if not k:
                reason.append("硬性剔除")
            if not row["pass_negatives"]:
                reason.append(row["neg_reasons"])
            if not row["pass_major"]:
                reason.append(row["major_reasons"])
            if not has_val:
                reason.append("PB/PE估值分项缺失")
            elif float(row["score_total"]) < min_total:
                reason.append(f"总分<{min_total}")
            rejects.append((row["ts_code"], ";".join([r for r in reason if r])))

    cols_ok = [
        "ts_code", "name", "tdx_l1", "tdx_l2", "anchor_industry",
        "latest", "pb", "pe_ttm", "anchor_pb", "anchor_pe", "rise_from_1y_low_pct",
        "score_total", "score_pb", "score_pe_ttm", "score_distance_from_1y_low",
        "pass_negatives", "pass_major",
    ]
    df_ok = df[final_ok].copy()
    for c in cols_ok:
        if c not in df_ok.columns:
            df_ok[c] = None
    df_ok = df_ok[cols_ok].sort_values(["score_total", "tdx_l1"], ascending=[False, True])

    three_cols = [
        "ts_code", "name", "tdx_l1", "pb", "pe_ttm", "rise_from_1y_low_pct",
        "score_pb", "score_pe_ttm", "score_distance_from_1y_low", "score_total",
    ]
    for c in three_cols:
        if c not in df.columns:
            df[c] = None
    df_three = df[three_cols].sort_values(["tdx_l1", "score_total"], ascending=[True, False])
    return df, df_ok, df_three, rejects


# -------- main --------
def main():
    ap = argparse.ArgumentParser(description="三正/三负/一重大（行业锚点自动分桶）")
    ap.add_argument("--cfg", default="scoring.yaml")
    args = ap.parse_args()

    cfg = load_yaml(args.cfg)
    base = read_csv(cfg["universe"]["base_file"])
    enriched = read_csv(cfg["universe"]["enriched_file"])
    if base.empty or enriched.empty:
        raise SystemExit("缺少基础/估值数据，请先生成 market_enriched.csv")

    risk_path = ((cfg.get("negatives") or {}).get("debt_ratio") or {}).get("source_file", "")
    if not risk_path:
        risk_path = (cfg.get("major_events") or {}).get("source_file", "")
    risk = read_csv(risk_path) if risk_path else pd.DataFrame()

    _, df_ok, df_three, rejects = score_dataframe(base, enriched, cfg, risk=risk)

    out = cfg.get("outputs", {}) or {}
    file_scored = out.get("file_scored", "scored_candidates.csv")
    file_three = out.get("file_three_pos", "three_positives_table.csv")
    file_rej = out.get("file_rejected", "rejected_with_reasons.csv")

    df_ok.to_csv(file_scored, index=False, encoding="utf-8-sig")
    df_three.to_csv(file_three, index=False, encoding="utf-8-sig")

    if rejects:
        pd.DataFrame(rejects, columns=["ts_code", "reason"]).drop_duplicates().to_csv(
            file_rej, index=False, encoding="utf-8-sig"
        )

    print(f"✅ 完成：{file_scored}；✅ 三正明细：{file_three}")
    if rejects:
        print(f"⚠️ 剔除清单：{file_rej}（{len(rejects)} 条）")


if __name__ == "__main__":
    main()
