# -*- coding: utf-8 -*-
"""
build_portfolio.py — 大数投资组合构建器
基于《大数投资》的“绝对胜算”策略，自动生成建议持仓清单。

核心逻辑：
1. 分层抽样：在每个 TDX L1 行业中，选出估值（PB/PB_Anchor）最低的 1 只股票。
2. 胜算计算（《大数投资》原著标准版口径，表4-1/4-2 + 第四章 PB+PE 均值）：
   - Anchor = positives.pb 的绝对低估底线 pb_low（普通行业 1.0，银行/煤炭等为配置值如 0.5）
   - PB 胜算：PB <= Anchor -> 95%；PB >= 2.5 * Anchor -> 50%；中间线性插值
   - PE 胜算：PE <= 10*Anchor -> 95%；PE >= 25*Anchor -> 50%；亏损股(PE<=0)固定 50%（防倒挂）
   - P = (PB胜算 + PE胜算) / 2；PE 缺失时回退纯 PB 胜算
3. 资金配置：
   - 配置比例 Ratio = 2 * P - 1
   - 建议金额 = 总资金 * 单行业上限(3%) * Ratio

用法：
  python build_portfolio.py --total-capital 1000000
"""

import hashlib
import logging
import math
import os
import sys
import argparse
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import yaml
import numpy as np

# -------- 1. 配置与辅助函数 --------

def load_yaml(path: str) -> dict:
    if not os.path.exists(path):
        raise FileNotFoundError(f"Config not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)

def clean_data(df: pd.DataFrame, exclude_st=True, min_list_days=365) -> pd.DataFrame:
    """简单清洗：剔除ST、上市不足一年、停牌等（如有状态字段）"""
    # 假设 enriched 中已有 basic cols
    # 这里主要依赖 score_candidates 的逻辑，或者简单过滤
    if "name" in df.columns and exclude_st:
        df = df[~df["name"].str.contains("ST|退市", na=False)].copy()
    
    # 确保 PB 为有限正数 (PB<=0/NaN/Inf 均剔除，大数投资不碰负资产或脏数据)
    pb_num = pd.to_numeric(df["pb"], errors="coerce")
    df = df[np.isfinite(pb_num) & (pb_num > 0)].copy()
    
    return df

def _load_scoring():
    """惰性导入 scoring（统一打分、锚点解析与十进制分档单一事实源）。"""
    try:
        import scoring as scoring_mod
    except ModuleNotFoundError:
        scoring_dir = os.path.dirname(os.path.abspath(__file__))
        if scoring_dir not in sys.path:
            sys.path.append(scoring_dir)
        import scoring as scoring_mod
    return scoring_mod


def _build_anchor_row(
    industry,
    *,
    tdx_l2: Optional[str] = None,
    tdx_l1: Optional[str] = None,
    l2_aliases: Optional[dict] = None,
) -> tuple[dict, dict]:
    if isinstance(industry, dict):
        row = dict(industry)
        aliases = l2_aliases if isinstance(l2_aliases, dict) else (row.get("_l2_aliases") or {})
        if tdx_l2 and not row.get("tdx_l2"):
            row["tdx_l2"] = tdx_l2
        if tdx_l1 and not row.get("tdx_l1"):
            row["tdx_l1"] = tdx_l1
        return row, aliases
    return {
        "anchor_industry": industry,
        "tdx_l2": tdx_l2 or industry,
        "tdx_l1": tdx_l1 or "",
    }, (l2_aliases if isinstance(l2_aliases, dict) else {})


def get_anchor_detail(
    industry,
    cfg_pos: dict,
    *,
    factor: str = "pb",
    tdx_l2: Optional[str] = None,
    tdx_l1: Optional[str] = None,
    l2_aliases: Optional[dict] = None,
) -> tuple[float, Optional[str], str]:
    """统一行业锚点解析（复用于主打分、持仓、自选、组合规划与行业估值）。

    返回 (anchor_value, matched_key, source)。
    """
    sc = _load_scoring()
    factor_cfg = (cfg_pos or {}).get(factor, {}) or {}
    default_fallback = 1.0 if factor == "pb" else 8.0
    if factor == "pb" and "anchor_default" not in factor_cfg and not cfg_pos:
        default_fallback = 2.5
    default_val = float(factor_cfg.get("anchor_default", default_fallback))
    ind_field = factor_cfg.get("industry_field_for_anchor", "anchor_industry")
    anchors = factor_cfg.get("anchors_by_industry") or {}
    row, aliases = _build_anchor_row(industry, tdx_l2=tdx_l2, tdx_l1=tdx_l1, l2_aliases=l2_aliases)
    return sc.resolve_industry_anchor_detail(row, ind_field, anchors, aliases, default_val)


def get_anchor(industry, cfg_pos: dict) -> float:
    """返回 config/scoring.yaml 中 positives.pb 的行业绝对低估底线 pb_low。

    支持传入行业名称字符串或含 anchor_industry/tdx_l2/tdx_l1/_l2_aliases 的上下文 dict，
    内部复用 scoring.resolve_industry_anchor_detail 保证全站口径完全一致。
    """
    val, _, _ = get_anchor_detail(industry, cfg_pos, factor="pb")
    return float(val)

# -------- 2. 核心算法 --------

def _calc_metric_prob(val: float, low: float, high: float) -> float:
    """单一估值指标相对区间的胜算：low 及以下 95%，high 及以上 50%，中间线性插值。"""
    if val <= low:
        return 0.95
    if val >= high:
        return 0.50
    return 0.95 - ((val - low) / (high - low)) * 0.45


def calc_win_prob_detail(pb: float, anchor: float, pe: Optional[float] = None,
                         pe_is_loss: bool = False) -> dict:
    """绝对胜算概率明细（《大数投资》原著标准版口径）。

    - PB 胜算：pb_low = anchor，pb_high = anchor * 2.5
    - PE 胜算：pe_low = anchor * 10，pe_high = anchor * 25；亏损股固定 0.50，
      防止亏损股胜算高于微利股的倒挂（原著第四章）
    - 亏损判定：pe_is_loss=True（canonical 估值 pe_warning=not_applicable、
      腾讯港股负 PE 等上游显式标记），或 pe<=0；此时 P = (PB胜算 + 0.50) / 2
    - P = (PB胜算 + PE胜算) / 2；PE 缺失/非有限值且未标亏损时回退纯 PB 胜算

    返回 {"win_prob": ..., "win_prob_pb": ..., "win_prob_pe": ..., "pe_is_loss": bool}，
    供 API tooltip 展示。
    """
    is_loss = bool(pe_is_loss) or (pe is not None and math.isfinite(pe) and pe <= 0)

    if pb <= 0 or anchor <= 0:
        return {"win_prob": 0.50, "win_prob_pb": 0.50, "win_prob_pe": None,
                "pe_is_loss": is_loss}

    p_pb = _calc_metric_prob(pb, anchor, anchor * 2.5)
    p_pe = None
    if is_loss:
        # 亏损股：盈利归零风险未出清，胜算按原著保守取 50%（防倒挂）
        p_pe = 0.50
        p = (p_pb + 0.50) / 2.0
    elif pe is not None and math.isfinite(pe):
        # 此处 pe > 0：正常按区间计算 PE 胜算
        p_pe = _calc_metric_prob(pe, anchor * 10.0, anchor * 25.0)
        p = (p_pb + p_pe) / 2.0
    else:
        # PE 缺失且未标亏损：回退纯 PB 胜算
        p = p_pb

    return {
        "win_prob": round(p, 4),
        "win_prob_pb": round(p_pb, 4),
        "win_prob_pe": round(p_pe, 4) if p_pe is not None else None,
        "pe_is_loss": is_loss,
    }


def calc_win_prob(pb: float, anchor: float, pe: Optional[float] = None,
                  pe_is_loss: bool = False) -> float:
    """绝对胜算概率 P（原著表4-1/4-2 + 第四章 PB+PE 均值口径）。

    pe 默认为 None 保持向后兼容：不传 PE 时回退纯 PB 胜算。
    pe_is_loss=True 显式标记亏损股（如 pe_warning=not_applicable），PE 缺失也按 50% 计。
    """
    return calc_win_prob_detail(pb, anchor, pe, pe_is_loss)["win_prob"]


def _load_score_universe():
    """惰性导入 score_universe，脚本目录不在 sys.path 时自动补路径。

    API 上下文经 analysis.py 已把 scripts/scoring 加入 sys.path；CLI/测试上下文
    可能没有，这里兜底，保证两种上下文都能复用同一套打分函数。
    """
    try:
        import score_universe
    except ModuleNotFoundError:
        scoring_dir = os.path.dirname(os.path.abspath(__file__))
        if scoring_dir not in sys.path:
            sys.path.append(scoring_dir)
        import score_universe
    return score_universe


def calc_three_good_score_detail(
    pb,
    pe,
    rise_from_1y_low_pct,
    anchor_industry,
    pos_cfg: dict,
    pe_is_loss: bool = False,
    *,
    tdx_l2: Optional[str] = None,
    tdx_l1: Optional[str] = None,
    l2_aliases: Optional[dict] = None,
    close_price: Any = None,
    low_1y: Any = None,
) -> dict:
    """三好学生综合分及分项明细（PB×40% + PE_TTM×40% + 距低点×20%）。

    统一复用 scoring.py 的行业锚点解析（返回命中键与来源）、十进制分档与有效权重归一化。
    """
    sc = _load_scoring()
    cfg_pos = pos_cfg or {}
    weights = cfg_pos.get("weights", {}) or {}
    pb_cfg = cfg_pos.get("pb", {}) or {}
    pe_cfg = cfg_pos.get("pe_ttm", {}) or {}
    dist_cfg = cfg_pos.get("distance_from_1y_low", {}) or {}

    pb_anchor, pb_anchor_key, pb_anchor_source = get_anchor_detail(
        anchor_industry, cfg_pos, factor="pb", tdx_l2=tdx_l2, tdx_l1=tdx_l1, l2_aliases=l2_aliases
    )
    pe_anchor, pe_anchor_key, pe_anchor_source = get_anchor_detail(
        anchor_industry, cfg_pos, factor="pe_ttm", tdx_l2=tdx_l2, tdx_l1=tdx_l1, l2_aliases=l2_aliases
    )

    pb_score = sc.score_anchor_tiers(
        pb,
        pb_anchor,
        pb_cfg.get("tiers", []),
        direction=pb_cfg.get("direction", "lower_better"),
        tiers_mode=pb_cfg.get("tiers_mode", "ratio"),
        ignore_if_le_zero=bool(pb_cfg.get("ignore_if_le_zero", True)),
    )
    pe_score = sc.score_anchor_tiers(
        pe,
        pe_anchor,
        pe_cfg.get("tiers", []),
        direction=pe_cfg.get("direction", "lower_better"),
        tiers_mode=pe_cfg.get("tiers_mode", "ratio"),
        ignore_if_le_zero=bool(pe_cfg.get("ignore_if_le_zero", True)),
    )
    dist_buckets = dist_cfg.get("buckets", [])
    dist_dir = dist_cfg.get("direction", "lower_better")
    dist_score = None
    if close_price is not None and low_1y is not None:
        dist_score = sc.score_rise_from_low_buckets(
            close_price, low_1y, dist_buckets, direction=dist_dir
        )
    if dist_score is None:
        dist_score = sc.score_buckets(
            rise_from_1y_low_pct, dist_buckets, direction=dist_dir
        )

    # 亏损防倒挂：显式亏损标记优先于残留正 PE；pe<=0 同样视为亏损。
    _pe_f = sc.to_float(pe)
    is_loss = bool(pe_is_loss) or (_pe_f is not None and _pe_f <= 0)
    if is_loss:
        pe_score = 0.0

    # 与 scoring.py 相同：缺失/非有限分项剔除后按有效权重归一化；保留未舍入 exact 供排序与 min_score 筛选
    score_inputs = {
        "pb": pb_score,
        "pe_ttm": pe_score,
        "distance_from_1y_low": dist_score,
    }
    total_score_exact = sc.compute_weighted_score(score_inputs, weights, round_digits=None)
    total_score = round(total_score_exact, 1) if total_score_exact is not None else None

    return {
        "score": total_score,
        "score_exact": total_score_exact,
        "pb_score": round(float(pb_score), 1) if pb_score is not None and math.isfinite(float(pb_score)) else None,
        "pe_score": round(float(pe_score), 1) if pe_score is not None and math.isfinite(float(pe_score)) else None,
        "dist_score": round(float(dist_score), 1) if dist_score is not None and math.isfinite(float(dist_score)) else None,
        "anchor_pb": pb_anchor,
        "anchor_pe": pe_anchor,
        "anchor_pb_key": pb_anchor_key,
        "anchor_pb_source": pb_anchor_source,
        "anchor_pe_key": pe_anchor_key,
        "anchor_pe_source": pe_anchor_source,
    }


def calc_three_good_score(
    pb,
    pe,
    rise_from_1y_low_pct,
    anchor_industry,
    pos_cfg: dict,
    pe_is_loss: bool = False,
) -> Optional[float]:
    """三好学生综合分（与大数优选池 scoring/score_universe.py 完全同口径）。"""
    return calc_three_good_score_detail(
        pb, pe, rise_from_1y_low_pct, anchor_industry, pos_cfg, pe_is_loss=pe_is_loss
    )["score"]

def calc_allocation_ratio(prob: float) -> float:
    """
    计算资金配置比例 X (Kelly-like)
    X = 2 * P - 1
    """
    x = 2 * prob - 1
    return max(0.0, x)

# -------- 3. 核心业务逻辑 (Refactored) --------

def _clean_str(val) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    try:
        if pd.isna(val):
            return ""
    except (TypeError, ValueError):
        pass
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null") else s


def generate_portfolio(
    capital: float, 
    ind_cap: float, 
    config_path: str = "config/scoring.yaml",
    enriched_path: str = "market_enriched.csv",
    base_path: str = "stock_industry_base.csv"
) -> pd.DataFrame:
    """
    核心计算函数，供 API 和 CLI 共用。
    返回: result_df (包含 ts_code, name, win_prob, alloc_ratio, suggested_amt 等)
    """
    # 1. 加载数据
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Config not found: {config_path}")
    cfg = load_yaml(config_path)
    
    # 路径处理：如果是相对路径，且调用方可能是 API，需确保路径正确
    # 这里简单处理：如果传入的 enriched_path 存在就用，不存在则尝试从 config 读
    real_enriched = enriched_path
    if not os.path.exists(real_enriched):
        # 尝试从 config 读取
        universe_cfg = cfg.get("universe", {})
        real_enriched = universe_cfg.get("enriched_file", "market_enriched.csv")
        
    if not os.path.exists(real_enriched):
        raise FileNotFoundError(f"Enriched data not found: {real_enriched}")

    df = pd.read_csv(real_enriched, dtype={"ts_code": str})
    
    # 始终尝试从基础表补齐完整行业上下文（name / tdx_l1 / tdx_l2 / anchor_industry），
    # 即使估值 CSV 已含 tdx_l1 也不跳过，防止丢失 tdx_l2 与 anchor_industry 导致锚点分叉。
    real_base = base_path
    if not os.path.exists(real_base):
        universe_cfg = cfg.get("universe") or {}
        real_base = universe_cfg.get("base_file", "stock_industry_base.csv")

    if real_base and os.path.exists(real_base):
        base = pd.read_csv(real_base, dtype={"ts_code": str})
        cols_to_use = ["ts_code", "name", "tdx_l1", "tdx_l2", "anchor_industry"]
        merge_cols = [c for c in cols_to_use if c in base.columns]
        if "ts_code" in merge_cols and len(merge_cols) > 1:
            base_dedup = base[merge_cols].drop_duplicates(subset=["ts_code"], keep="last")
            df = df.merge(base_dedup, on="ts_code", how="left", suffixes=("", "_base"), indicator="_in_base")
            # 与主打分 scoring.py 保持一致：基表命中标的无条件以基表行业字段（含空 anchor_industry）为准，
            # 清除 enriched.csv 中残留的旧分类避免锚点漂移
            in_base = df["_in_base"] == "both"
            merge_col_set = set(merge_cols)
            has_base_ind_cls = any(c in base.columns for c in ("tdx_l1", "tdx_l2", "anchor_industry"))
            for col in ("name", "tdx_l1", "tdx_l2", "anchor_industry"):
                bcol = f"{col}_base"
                if bcol in df.columns:
                    if col not in df.columns:
                        df[col] = df[bcol]
                    elif col == "name":
                        bval = df[bcol]
                        valid_base = bval.notna() & (~bval.astype(str).str.strip().str.lower().isin(["", "nan", "none"]))
                        cur = df[col]
                        empty_cur = cur.isna() | (cur.astype(str).str.strip().str.lower().isin(["", "nan", "none"]))
                        df.loc[empty_cur & valid_base, col] = df.loc[empty_cur & valid_base, bcol]
                    else:
                        df.loc[in_base, col] = df.loc[in_base, bcol]
                    df = df.drop(columns=[bcol])
                elif col in merge_col_set:
                    pass
                elif col != "name" and has_base_ind_cls and col in df.columns:
                    df.loc[in_base, col] = ""
            df = df.drop(columns=["_in_base"])

    # 2. 清洗
    df_clean = clean_data(df)
    
    # 3. 分层抽样 & 计算
    sc = _load_scoring()
    pos_cfg = cfg.get("positives", {})
    l2_aliases = sc.get_config_l2_aliases(cfg)
    results = []
    
    grouped = df_clean.groupby("tdx_l1")
    for industry, group in grouped:
        ind_l1 = _clean_str(industry)
        if not ind_l1:
            continue
        
        group = group.copy()
        group["pb_val"] = pd.to_numeric(group["pb"], errors="coerce")
        group = group[np.isfinite(group["pb_val"]) & (group["pb_val"] > 0)]
        
        if group.empty:
            continue
        
        # 排序选 Top 1
        top_stock = group.sort_values("pb_val", ascending=True).iloc[0]
        ind_l2 = _clean_str(top_stock.get("tdx_l2"))
        anchor_ind = _clean_str(top_stock.get("anchor_industry"))
        ind_ctx = {
            "anchor_industry": anchor_ind,
            "tdx_l2": ind_l2,
            "tdx_l1": ind_l1,
            "_l2_aliases": l2_aliases,
        }
        anchor = get_anchor(ind_ctx, pos_cfg)
        
        pb = top_stock["pb_val"]
        # PE 列存在时一并传入（原著口径 PB+PE 均值胜算）；缺失或 NaN 回退纯 PB
        pe_raw = None
        for _pe_col in ("pe_ttm", "pe"):
            if _pe_col in top_stock.index:
                _pe_val = pd.to_numeric(top_stock[_pe_col], errors="coerce")
                if pd.notna(_pe_val):
                    pe_raw = float(_pe_val)
                    break
        pe_is_loss = str(top_stock.get("pe_is_loss", "")).strip().lower() in ("true", "1")
        win_prob = calc_win_prob(pb, anchor, pe=pe_raw, pe_is_loss=pe_is_loss)
        alloc_ratio = calc_allocation_ratio(win_prob)
        
        suggested_amt = capital * ind_cap * alloc_ratio
        
        results.append({
            "ts_code": top_stock["ts_code"],
            "name": top_stock["name"],
            "industry": industry,
            "pb": pb,
            "anchor_pb": anchor,
            "pb_rel": round(pb / anchor, 2),
            "win_prob": win_prob,
            "alloc_ratio": round(alloc_ratio, 4),
            "suggested_amt": int(suggested_amt)
        })

    if not results:
        return pd.DataFrame()

    res_df = pd.DataFrame(results)
    return res_df.sort_values("alloc_ratio", ascending=False)


# -------- 3b. 新一代数据库驱动组合规划引擎（支持全市场排雷、备选切换、整手测算与持仓对比） --------

def _open_ro(db_path: str):
    import sqlite3
    from pathlib import Path
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)


def _is_canonical_valuation_db(conn) -> bool:
    """检查 market.db 是否具备正式 canonical 估值所需的完整输入与签名表。"""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    required = {"market_valuation", "market_raw_daily", "records", "imports", "market_metadata"}
    if not required.issubset(tables):
        return False
    mv_cols = {r[1] for r in conn.execute("PRAGMA table_info(market_valuation)").fetchall()}
    return "input_signature" in mv_cols


def _probe_policy_official_mode() -> tuple[bool, Optional[dict], Optional[str]]:
    """读取 production_market.policy() 判定正式 canonical 模式；配置损坏或异常时 fail-closed。"""
    try:
        from web.backend.services import production_market
        pol = production_market.policy()
    except Exception:
        return True, None, "production_policy_unavailable"
    if pol.get("enabled") and pol.get("canonical_valuation"):
        return True, pol, None
    return False, pol, None


def _resolve_official_canonical_mode(
    conn,
    *,
    expected_trade_date: Optional[str] = None,
    force_offline: bool = False,
    official_mode: Optional[bool] = None,
) -> tuple[bool, Optional[str], Optional[str]]:
    """判定是否运行在正式 canonical 估值模式，返回 (is_canonical, target_day, err_reason)。

    - official_mode=True 时严格锁定正式模式，缺表/缺库/缺日绝不降级；
    - official_mode=None 且未 force_offline 时：
      - 若显式传入 expected_trade_date 且库具备 canonical 表，锁定该日；
      - 否则读取 production_market.policy()（异常时 fail-closed 视为正式模式故障，绝不静默降级）。
    """
    if force_offline or official_mode is False:
        return False, None, None

    pol: Optional[dict] = None
    if official_mode is True:
        is_official = True
    elif expected_trade_date and conn is not None and _is_canonical_valuation_db(conn):
        return True, str(expected_trade_date)[:10], None
    else:
        is_official, pol, pol_err = _probe_policy_official_mode()
        if pol_err:
            return True, str(expected_trade_date)[:10] if expected_trade_date else None, pol_err
        if not is_official:
            return False, None, None

    if conn is None or not _is_canonical_valuation_db(conn):
        return True, str(expected_trade_date)[:10] if expected_trade_date else None, "canonical_tables_missing"

    if expected_trade_date:
        return True, str(expected_trade_date)[:10], None

    try:
        from web.backend.services import production_market
        pol_use = pol if pol is not None else production_market.policy()
        day = production_market.as_of_day(pol_use)
        return True, day, None
    except Exception:
        return True, None, "missing_official_trade_date"


def _fetch_latest_valuations_from_market_db(
    market_db_path: str,
    *,
    expected_trade_date: Optional[str] = None,
    ts_codes: Optional[list[str]] = None,
    force_offline: bool = False,
    official_mode: Optional[bool] = None,
    return_meta: bool = False,
):
    """从 market.db 单日截面读取全市场正 PB 估值（零全表扫描）。

    - 正式 canonical 模式下：锁定正式交易日并经 valuation_data.results() 重验 input_signature，
      缺库、缺表、缺日或策略异常时均 fail-closed 返回 official_canonical 错误，绝不静默降级；
    - 历史/离线模式下：显式标记 valuation_mode='offline_historical', signature_verified=False。
    """
    sc = _load_scoring()
    empty_meta = {
        "valuation_mode": "unavailable",
        "signature_verified": False,
        "expected_trade_date": expected_trade_date,
        "table": "",
    }
    if not market_db_path or not os.path.exists(market_db_path):
        is_official = False
        reason = "market_db_missing"
        if not force_offline and official_mode is not False:
            if official_mode is True:
                is_official = True
            else:
                pol_off, _, pol_err = _probe_policy_official_mode()
                if pol_off or pol_err:
                    is_official = True
                    if pol_err:
                        reason = pol_err
        if is_official:
            meta = {
                "valuation_mode": "official_canonical",
                "signature_verified": False,
                "expected_trade_date": str(expected_trade_date)[:10] if expected_trade_date else None,
                "table": "market_valuation",
                "reason": reason,
            }
            return ({}, "", meta) if return_meta else ({}, "")
        return ({}, "", empty_meta) if return_meta else ({}, "")

    import sqlite3
    conn = _open_ro(market_db_path)
    conn.row_factory = sqlite3.Row
    try:
        canonical_mode, target_day, err_reason = _resolve_official_canonical_mode(
            conn,
            expected_trade_date=expected_trade_date,
            force_offline=force_offline,
            official_mode=official_mode,
        )
        if canonical_mode:
            meta = {
                "valuation_mode": "official_canonical",
                "signature_verified": False,
                "expected_trade_date": target_day,
                "table": "market_valuation",
            }
            if err_reason:
                meta["reason"] = err_reason
                return ({}, target_day or "", meta) if return_meta else ({}, target_day or "")
            if not target_day:
                meta["reason"] = "missing_official_trade_date"
                return ({}, "", meta) if return_meta else ({}, "")

            if ts_codes is not None:
                codes = list(dict.fromkeys(str(c) for c in ts_codes if c))
            else:
                codes = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT ts_code FROM market_valuation WHERE trade_date = ?",
                        (target_day,),
                    ).fetchall()
                ]
            if not codes:
                meta["verified_count"] = 0
                meta["raw_candidate_count"] = 0
                return ({}, target_day, meta) if return_meta else ({}, target_day)

            from web.backend.services import valuation_data
            verified_map = valuation_data.results(conn, codes, target_day)
            out = {}
            for code, row in verified_map.items():
                if str(row.get("pb_status") or "") != "verified":
                    continue
                pb_v = sc.to_float(row.get("pb"))
                if pb_v is None or pb_v <= 0:
                    continue
                pe_status = str(row.get("pe_status") or "")
                pe_raw = sc.to_float(row.get("pe_ttm"))
                pe_is_loss = (pe_status == "not_applicable") or (pe_raw is not None and pe_raw <= 0)
                pe_out = pe_raw if (pe_status == "verified" and pe_raw is not None and pe_raw > 0 and not pe_is_loss) else None
                close_v = sc.to_float(row.get("close"))
                out[str(code)] = {
                    "pb": pb_v,
                    "pe_ttm": pe_out,
                    "pe_is_loss": pe_is_loss,
                    "close": close_v if (close_v is not None and close_v > 0) else None,
                    "input_signature": str(row.get("input_signature") or ""),
                }
            meta["signature_verified"] = bool(out)
            meta["verified_count"] = len(out)
            meta["raw_candidate_count"] = len(codes)
            return (out, target_day, meta) if return_meta else (out, target_day)

        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table in ("market_valuation", "daily_valuation", "daily_snapshot"):
            if table not in tables:
                continue
            max_row = conn.execute(f"SELECT MAX(trade_date) FROM {table}").fetchone()
            if not max_row or not max_row[0]:
                continue
            latest_date = str(max_row[0])[:10]
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            has_close = "close" in cols
            has_pb_status = "pb_status" in cols
            has_pe_status = "pe_status" in cols
            has_sig = "input_signature" in cols
            sel = ["ts_code", "pb", "pe_ttm"]
            if has_close:
                sel.append("close")
            if has_pb_status:
                sel.append("pb_status")
            if has_pe_status:
                sel.append("pe_status")
            if has_sig:
                sel.append("input_signature")
            rows = conn.execute(
                f"SELECT {', '.join(sel)} FROM {table} WHERE trade_date = ? AND pb > 0",
                (latest_date,),
            ).fetchall()
            out = {}
            for r in rows:
                if has_pb_status:
                    pb_st = str(r["pb_status"] or "")
                    if pb_st and pb_st != "verified":
                        continue
                pb_v = sc.to_float(r["pb"])
                if pb_v is None or pb_v <= 0:
                    continue
                pe_v = sc.to_float(r["pe_ttm"])
                pe_status = str(r["pe_status"] or "") if has_pe_status else ""
                pe_is_loss = (pe_status == "not_applicable") or (pe_v is not None and pe_v <= 0)
                if has_pe_status and pe_status and pe_status != "verified":
                    pe_out = None
                else:
                    pe_out = pe_v if (pe_v is not None and pe_v > 0 and not pe_is_loss) else None
                close_v = sc.to_float(r["close"]) if has_close else None
                out[str(r["ts_code"])] = {
                    "pb": pb_v,
                    "pe_ttm": pe_out,
                    "pe_is_loss": pe_is_loss,
                    "close": close_v if (close_v is not None and close_v > 0) else None,
                    "input_signature": str(r["input_signature"] or "") if has_sig else "",
                }
            if out:
                meta = {
                    "valuation_mode": "offline_historical",
                    "signature_verified": False,
                    "expected_trade_date": expected_trade_date,
                    "table": table,
                }
                return (out, latest_date, meta) if return_meta else (out, latest_date)
    finally:
        conn.close()
    return ({}, "", empty_meta) if return_meta else ({}, "")


def _one_year_boundary_iso(bound_date: str) -> str:
    """与 LocalMarketAdapter.reference_metrics 完全一致的 1 年窗口起点。"""
    from datetime import date, timedelta
    anchor = date.fromisoformat(bound_date)
    try:
        boundary = anchor.replace(year=anchor.year - 1)
    except ValueError:
        boundary = anchor.replace(year=anchor.year - 1, day=28)
    return (boundary + timedelta(days=1)).isoformat()


def _compute_qfq_1y_lows_from_conn(
    conn,
    price_table: str,
    codes: list[str],
    bound_date: str,
    has_priority: bool,
) -> dict[str, Optional[float]]:
    """基于与 LocalRepository 完全一致的前复权 affine 口径批量计算 1 年最低价。

    遇到未验收特殊除权（UnsupportedCorporateAction）或问题事件时返回 None，
    绝不静默退回未复权最低价。
    """
    if not codes:
        return {}
    import json as _json
    from scripts.etl.tdx_sync.adjust_prices import (
        CorporateAction,
        DailyBar,
        UnsupportedCorporateAction,
        dec,
        forward_adjust,
        rounded_price,
    )
    from scripts.etl.tdx_sync.formats import date_key
    from scripts.etl.tdx_sync.repository import load_category15_adjustments

    win_start = _one_year_boundary_iso(bound_date)
    as_of_int = int(date_key(bound_date))
    cutoff_int = int(date_key(win_start))
    cat15 = load_category15_adjustments()
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({price_table})").fetchall()}
    sel_open = "open" if "open" in cols else "close AS open"
    sel_high = "high" if "high" in cols else "close AS high"
    sel_vol = "volume" if "volume" in cols else "0 AS volume"
    sel_amt = "amount" if "amount" in cols else "0 AS amount"
    sel_prio = "priority" if has_priority else "0 AS priority"

    lows: dict[str, Optional[float]] = {}
    for off in range(0, len(codes), 200):
        batch = codes[off:off + 200]
        marks = ",".join("?" * len(batch))
        bars_by_code: dict[str, dict[str, tuple]] = {}
        for r in conn.execute(
            f"SELECT ts_code, trade_date, {sel_open}, {sel_high}, low, close, {sel_vol}, {sel_amt}, {sel_prio} "
            f"FROM {price_table} "
            f"WHERE ts_code IN ({marks}) AND trade_date >= ? AND trade_date <= ? AND close > 0 AND low > 0 "
            f"ORDER BY ts_code ASC, trade_date ASC, {('priority DESC' if has_priority else 'trade_date ASC')}",
            [*batch, win_start, bound_date],
        ).fetchall():
            code_s = str(r[0])
            dt_s = str(r[1])[:10]
            per_day = bars_by_code.setdefault(code_s, {})
            if dt_s not in per_day:
                per_day[dt_s] = r

        events_by_code: dict[str, list[dict]] = {}
        for code_r, payload_s in conn.execute(
            f"SELECT ts_code, payload FROM records "
            f"WHERE source = 'gbbq' AND ts_code IN ({marks}) AND effective_date <= ? "
            f"ORDER BY ts_code ASC, effective_date ASC",
            [*batch, bound_date],
        ).fetchall():
            try:
                events_by_code.setdefault(str(code_r), []).append(_json.loads(payload_s))
            except Exception:
                continue

        for code_s in batch:
            per_day = bars_by_code.get(code_s)
            if not per_day:
                lows[code_s] = None
                continue
            sorted_days = sorted(per_day.keys())
            first_day = sorted_days[0]
            try:
                bars = []
                for dt_s in sorted_days:
                    r = per_day[dt_s]
                    c_v = r[5]
                    l_v = r[4]
                    o_v = r[2] if r[2] is not None else c_v
                    h_v = r[3] if r[3] is not None else c_v
                    vol_v = int(r[6] or 0)
                    amt_v = r[7] if r[7] is not None else 0
                    bars.append(
                        DailyBar(
                            int(date_key(dt_s)),
                            dec(o_v),
                            dec(h_v),
                            dec(l_v),
                            dec(c_v),
                            vol_v,
                            dec(amt_v),
                        )
                    )
                events = []
                for ev in events_by_code.get(code_s, []):
                    ev_eff = str(ev.get("effective_date") or ev.get("event_date") or "")[:10]
                    if not ev_eff or ev_eff <= first_day or ev_eff > bound_date:
                        continue
                    if ev.get("problem"):
                        raise ValueError("Quarantined corporate action for " + code_s)
                    kwargs = {}
                    if ev.get("category") == 15:
                        entry = (
                            cat15.get(f"{code_s}|{ev['event_date']}")
                            or cat15.get((code_s, ev["event_date"]))
                        )
                        if entry is not None:
                            kwargs["price_ratio"] = dec(entry["price_ratio"])
                    events.append(
                        CorporateAction(
                            int(date_key(ev["event_date"])),
                            *(dec(ev[f"value{i}"]) for i in range(1, 5)),
                            category=ev["category"],
                            **kwargs,
                        )
                    )
                adj = forward_adjust(bars, events, mode="affine", as_of=as_of_int)
                eligible = [b.low for b in adj.bars if b.raw.date >= cutoff_int]
                lows[code_s] = float(rounded_price(min(eligible))) if eligible else None
            except (UnsupportedCorporateAction, ValueError, KeyError, TypeError):
                lows[code_s] = None
    return lows


def _fetch_prices_and_1y_low(
    market_db_path: str,
    ts_codes: list[str],
    *,
    as_of_date: Optional[str] = None,
    require_exact_date: bool = False,
    use_qfq_1y_low: bool = False,
) -> dict:
    """查截至 as_of_date 的收盘价与近 1 年低点。

    - require_exact_date=True（正式 canonical 模式）：收盘价严格要求 trade_date == as_of_date，
      不借用决策日前旧收盘；
    - use_qfq_1y_low=True（正式 canonical 模式）：使用与 LocalMarketAdapter 同口径的
      前复权（qfq_affine）1 年最低价，绝不用未复权最低价算涨幅。
    """
    if not market_db_path or not os.path.exists(market_db_path) or not ts_codes:
        return {}
    from datetime import datetime, timedelta
    sc = _load_scoring()
    codes = list(dict.fromkeys(str(c) for c in ts_codes if c))
    conn = _open_ro(market_db_path)
    out: dict = {}
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        price_table = None
        has_priority = False
        base_date = ""
        for candidate in ("market_raw_daily", "daily_price"):
            if candidate in tables:
                if as_of_date:
                    mr = conn.execute(
                        f"SELECT MAX(trade_date) FROM {candidate} WHERE trade_date <= ?",
                        (str(as_of_date)[:10],),
                    ).fetchone()
                else:
                    mr = conn.execute(f"SELECT MAX(trade_date) FROM {candidate}").fetchone()
                if mr and mr[0]:
                    price_table = candidate
                    base_date = str(mr[0])[:10]
                    has_priority = "priority" in {r[1] for r in conn.execute(f"PRAGMA table_info({candidate})").fetchall()}
                    break
        if not price_table:
            return {}

        bound_date = str(as_of_date)[:10] if as_of_date else base_date
        try:
            win_start = (datetime.strptime(bound_date, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
        except ValueError:
            win_start = "1900-01-01"

        can_use_qfq = bool(use_qfq_1y_low and price_table == "market_raw_daily" and "records" in tables)

        # 若指向 live data/market.db 且使用 QFQ 口径，优先命中只读参考价缓存（零写入，且严核 trade_date == bound_date）
        remaining_for_qfq: list[str] = []
        cached_ref_hits: dict = {}
        if can_use_qfq:
            try:
                from web.backend.config import MARKET_DB_PATH
                from web.backend.services import production_market
                if (
                    MARKET_DB_PATH
                    and Path(market_db_path).resolve() == Path(MARKET_DB_PATH).resolve()
                    and production_market.enabled()
                ):
                    pol = production_market.policy()
                    if production_market.as_of_day(pol) == bound_date:
                        tok_hash = production_market._token_digest(production_market.reference_cache_token())
                        cached_ref_hits = production_market._load_ref_cache_db(
                            bound_date, tok_hash, codes, read_only=True
                        )
            except Exception:
                cached_ref_hits = {}

        for off in range(0, len(codes), 400):
            batch = codes[off:off + 400]
            marks = ",".join("?" * len(batch))
            if require_exact_date:
                if has_priority:
                    rows = conn.execute(f"""
                        SELECT ts_code, close FROM (
                            SELECT ts_code, close,
                                   ROW_NUMBER() OVER (PARTITION BY ts_code ORDER BY priority DESC) AS rn
                            FROM {price_table}
                            WHERE ts_code IN ({marks}) AND trade_date = ? AND close > 0
                        ) WHERE rn = 1
                    """, [*batch, bound_date]).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT ts_code, close FROM {price_table} "
                        f"WHERE ts_code IN ({marks}) AND trade_date = ? AND close > 0",
                        [*batch, bound_date],
                    ).fetchall()
            elif has_priority:
                rows = conn.execute(f"""
                    SELECT ts_code, close FROM (
                        SELECT ts_code, close,
                               ROW_NUMBER() OVER (PARTITION BY ts_code ORDER BY trade_date DESC, priority DESC) AS rn
                        FROM {price_table}
                        WHERE ts_code IN ({marks}) AND trade_date <= ? AND close > 0
                    ) WHERE rn = 1
                """, [*batch, bound_date]).fetchall()
            else:
                rows = conn.execute(f"""
                    SELECT p.ts_code, p.close
                    FROM {price_table} p
                    INNER JOIN (
                        SELECT ts_code, MAX(trade_date) AS md
                        FROM {price_table} WHERE ts_code IN ({marks}) AND trade_date <= ? GROUP BY ts_code
                    ) m ON p.ts_code = m.ts_code AND p.trade_date = m.md
                """, [*batch, bound_date]).fetchall()
            for code, close_v in rows:
                cf = sc.to_float(close_v)
                if cf is not None and cf > 0:
                    code_s = str(code)
                    out[code_s] = {"close": cf, "price_date": bound_date if require_exact_date else None}
                    if can_use_qfq:
                        hit = cached_ref_hits.get(code_s)
                        if hit and str(hit.get("trade_date") or "")[:10] == bound_date:
                            lf = sc.to_float(hit.get("low_252d"))
                            if lf is not None and lf > 0:
                                exact_rise_dec = sc.calc_exact_rise_pct_decimal(cf, lf)
                                out[code_s]["min_1y_low"] = lf
                                out[code_s]["rise_from_1y_low_pct_exact"] = exact_rise_dec
                                out[code_s]["rise_from_1y_low_pct"] = round(float(exact_rise_dec), 2) if exact_rise_dec is not None else None
                                continue
                        remaining_for_qfq.append(code_s)

            if not can_use_qfq and not use_qfq_1y_low:
                low_rows = conn.execute(
                    f"SELECT ts_code, MIN(low) FROM {price_table} "
                    f"WHERE ts_code IN ({marks}) AND trade_date >= ? AND trade_date <= ? AND low > 0 GROUP BY ts_code",
                    [*batch, win_start, bound_date],
                ).fetchall()
                for code, low_v in low_rows:
                    code_s = str(code)
                    lf = sc.to_float(low_v)
                    if code_s in out and lf is not None and lf > 0:
                        c_val = out[code_s]["close"]
                        exact_rise_dec = sc.calc_exact_rise_pct_decimal(c_val, lf)
                        out[code_s]["min_1y_low"] = lf
                        out[code_s]["rise_from_1y_low_pct_exact"] = exact_rise_dec
                        out[code_s]["rise_from_1y_low_pct"] = round(float(exact_rise_dec), 2) if exact_rise_dec is not None else None

        if can_use_qfq and remaining_for_qfq:
            qfq_lows = _compute_qfq_1y_lows_from_conn(conn, price_table, remaining_for_qfq, bound_date, has_priority)
            for code_s, lf in qfq_lows.items():
                if code_s in out and lf is not None and lf > 0:
                    c_val = out[code_s]["close"]
                    exact_rise_dec = sc.calc_exact_rise_pct_decimal(c_val, lf)
                    out[code_s]["min_1y_low"] = lf
                    out[code_s]["rise_from_1y_low_pct_exact"] = exact_rise_dec
                    out[code_s]["rise_from_1y_low_pct"] = round(float(exact_rise_dec), 2) if exact_rise_dec is not None else None
    finally:
        conn.close()
    return out


def _resolve_group_key(meta: Optional[dict], group_by: str) -> str:
    """按 group_by 解析权威分组键；DB stock_industry 或含 anchor_industry 列的基表显式置空时不回退至 L2/L1。"""
    if not meta:
        return ""
    l1 = _clean_str(meta.get("tdx_l1"))
    l2 = _clean_str(meta.get("tdx_l2"))
    anc = _clean_str(meta.get("anchor_industry"))
    if group_by == "anchor_industry":
        if meta.get("_from_db") or meta.get("_anchor_col_present"):
            key = anc
        else:
            key = anc or l2 or l1
    else:
        key = l1
    return "" if (not key or key.lower() in ("nan", "none", "null")) else key


def generate_portfolio_plan(
    *,
    capital: float,
    ind_cap: float = 0.03,
    config_path: str = "config/scoring.yaml",
    user_db_path: str = "",
    market_db_path: str = "",
    enriched_path: str = "market_enriched.csv",
    base_path: str = "stock_industry_base.csv",
    group_by: str = "tdx_l1",             # tdx_l1 | anchor_industry
    rank_by: str = "score",               # score | win_prob | pb_rel
    exclude_loss: bool = True,
    exclude_high_risk: bool = True,
    min_score: float = 0.0,
    top_n_per_industry: int = 3,
    scale_to_cap: bool = False,
    max_total_ratio: float = 0.667,
    target_ratio_by_market_pb: Optional[float] = None,
    account_id: Optional[str] = None,
    expected_trade_date: Optional[str] = None,
    allow_offline_fallback: bool = False,
    official_mode: Optional[bool] = None,
) -> dict:
    """新一代大数投资组合规划器：
    - 正式模式下直连 market.db 校验当日正式估值输入签名，不静默回退旧表或缓存；
    - 离线/历史模式显式标注 valuation_mode 与 signature_verified=False；
    - 仅当优选池行的估值日期、估值签名与打分配置哈希全部一致时才复用池内分数；
    - 先对齐当日价格与前复权 1Y 低点完成未舍入原值评分，再执行 min_score 筛选与 Top-N 截取。
    """
    import sqlite3

    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Config not found: {config_path}")
    sc = _load_scoring()
    cfg_raw = Path(config_path).read_bytes()
    scoring_config_hash = sc.compute_yaml_hash(cfg_raw)
    cfg = yaml.safe_load(sc.normalize_yaml_text(cfg_raw)) or {}
    pos_cfg = cfg.get("positives", {}) or {}
    l2_aliases = sc.get_config_l2_aliases(cfg)

    if group_by not in ("tdx_l1", "anchor_industry"):
        group_by = "tdx_l1"
    if rank_by not in ("score", "win_prob", "pb_rel"):
        rank_by = "score"
    top_n = max(1, min(int(top_n_per_industry or 3), 5))

    # 1. 从 user_data.db 读取 stock_industry / stock_pool / risk_flags / holdings
    db_ind_map: dict = {}
    pool_map: dict = {}
    risk_map: dict = {}
    account_holdings: list[dict] = []
    account_meta: dict = {}

    if user_db_path and os.path.exists(user_db_path):
        uconn = _open_ro(user_db_path)
        uconn.row_factory = sqlite3.Row
        try:
            utables = {r[0] for r in uconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "stock_industry" in utables:
                si_cols = {
                    str(c_info[1])
                    for c_info in uconn.execute("PRAGMA table_info(stock_industry)").fetchall()
                }
                si_has_anchor_col = "anchor_industry" in si_cols
                for r in uconn.execute("SELECT ts_code, name, tdx_l1, tdx_l2, anchor_industry FROM stock_industry").fetchall():
                    dcode = _clean_str(r["ts_code"])
                    if dcode:
                        db_ind_map[dcode] = {
                            "ts_code": dcode,
                            "name": _clean_str(r["name"]),
                            "tdx_l1": _clean_str(r["tdx_l1"]),
                            "tdx_l2": _clean_str(r["tdx_l2"]),
                            "anchor_industry": _clean_str(r["anchor_industry"]),
                            "_from_db": True,
                            "_anchor_col_present": si_has_anchor_col,
                        }
            if "stock_pool" in utables:
                for r in uconn.execute("SELECT * FROM stock_pool").fetchall():
                    pool_map[str(r["ts_code"])] = dict(r)
            if "risk_flags" in utables:
                for r in uconn.execute("SELECT * FROM risk_flags").fetchall():
                    risk_map[str(r["ts_code"])] = dict(r)
            if account_id and "accounts" in utables and "holdings" in utables:
                arow = uconn.execute(
                    "SELECT id, name, cash_balance FROM accounts WHERE id = ?",
                    (account_id,),
                ).fetchone()
                if arow:
                    account_meta = dict(arow)
                hrows = uconn.execute("""
                    SELECT h.ts_code, h.name, h.quantity, h.cost_price, h.total_cost,
                           si.tdx_l1, si.tdx_l2, si.anchor_industry
                    FROM holdings h
                    LEFT JOIN stock_industry si ON h.ts_code = si.ts_code
                    WHERE h.account_id = ? AND h.quantity > 0
                """, (account_id,)).fetchall()
                account_holdings = [dict(r) for r in hrows]
        finally:
            uconn.close()

    # 在选择估值源（market.db / stock_pool / CSV）之前统一按 ts_code 合并权威行业上下文（DB stock_industry 覆盖基表 CSV），
    # 保证候选评分、输出字段与 held_by_industry 始终共用同一权威行业上下文，不被旧池陈旧 industry 或旧 CSV 污染。
    _logger = logging.getLogger(__name__)
    base_ind_map: dict = {}
    base_read_failed = False
    base_read_warning = ""
    has_configured_base = bool(str(base_path or "").strip())
    if has_configured_base:
        dfb = None
        try:
            dfb = pd.read_csv(base_path, dtype=str)
        except FileNotFoundError:
            base_read_failed = True
            base_read_warning = (
                f"行业基表 {os.path.basename(str(base_path))} 缺失（FileNotFoundError），"
                "已仅使用库内权威行业映射，未匹配股票不回退旧池或快照陈旧行业。"
            )
            _logger.warning("行业基表 %s 不存在，阻断未匹配股票回退旧池或快照行业", base_path)
        except (pd.errors.EmptyDataError, pd.errors.ParserError, OSError, UnicodeDecodeError) as exc:
            base_read_failed = True
            base_read_warning = (
                f"行业基表 {os.path.basename(str(base_path))} 读取异常（{type(exc).__name__}），"
                "已仅使用库内权威行业映射，未匹配股票不回退旧池或快照陈旧行业。"
            )
            _logger.warning("读取行业基表 %s 失败: %s", base_path, exc)
        if dfb is not None:
            has_ts_code_col = "ts_code" in dfb.columns
            has_base_ind_cls = any(c in dfb.columns for c in ("tdx_l1", "tdx_l2", "anchor_industry"))
            if dfb.empty or not has_ts_code_col or not has_base_ind_cls:
                base_read_failed = True
                base_read_warning = (
                    f"行业基表 {os.path.basename(str(base_path))} 缺少有效表头或分类数据，"
                    "已仅使用库内权威行业映射，未匹配股票不回退旧池或快照陈旧行业。"
                )
                _logger.warning("行业基表 %s 仅表头/缺必需列或无有效记录，进入 DB 权威映射降级模式", base_path)
            else:
                dfb = dfb.drop_duplicates(subset=["ts_code"], keep="last")
                base_has_anchor_col = "anchor_industry" in dfb.columns
                valid_base_cls_rows = 0
                for _, br in dfb.iterrows():
                    bcode = _clean_str(br.get("ts_code"))
                    if not bcode:
                        continue
                    b_l1 = _clean_str(br.get("tdx_l1"))
                    b_l2 = _clean_str(br.get("tdx_l2"))
                    b_anc = _clean_str(br.get("anchor_industry"))
                    if b_l1 or b_l2 or b_anc:
                        valid_base_cls_rows += 1
                    base_ind_map[bcode] = {
                        "ts_code": bcode,
                        "name": _clean_str(br.get("name")),
                        "tdx_l1": b_l1,
                        "tdx_l2": b_l2,
                        "anchor_industry": b_anc,
                        "_from_db": False,
                        "_anchor_col_present": base_has_anchor_col,
                    }
                if valid_base_cls_rows == 0:
                    base_read_failed = True
                    base_read_warning = (
                        f"行业基表 {os.path.basename(str(base_path))} 无任何有效行业分类记录，"
                        "已仅使用库内权威行业映射，未匹配股票不回退旧池或快照陈旧行业。"
                    )
                    _logger.warning("行业基表 %s 有效分类行数为 0，进入 DB 权威映射降级模式", base_path)

    ind_map: dict = dict(base_ind_map)
    for dcode, dmeta in db_ind_map.items():
        bmeta = base_ind_map.get(dcode)
        ind_map[dcode] = {
            "ts_code": dcode,
            "name": _clean_str(dmeta.get("name")) or (_clean_str(bmeta.get("name")) if bmeta else ""),
            "tdx_l1": _clean_str(dmeta.get("tdx_l1")),
            "tdx_l2": _clean_str(dmeta.get("tdx_l2")),
            "anchor_industry": _clean_str(dmeta.get("anchor_industry")),
            "_from_db": True,
            "_anchor_col_present": bool(dmeta.get("_anchor_col_present")),
        }

    # 2. 获取全市场估值截面（正式模式严格签名校验；仅非正式或显式允许离线回退时走缓存/CSV）
    val_map, data_date, val_meta = _fetch_latest_valuations_from_market_db(
        market_db_path,
        expected_trade_date=expected_trade_date,
        official_mode=official_mode,
        return_meta=True,
    )
    valuation_mode = str(val_meta.get("valuation_mode") or "unavailable")
    signature_verified = bool(val_meta.get("signature_verified", False))
    data_source = "market_db" if val_map else ""

    if valuation_mode == "official_canonical" and not val_map and not allow_offline_fallback:
        reason = val_meta.get("reason") or "no_verified_valuations"
        return {
            "status": "error",
            "message": f"正式交易日 {data_date or val_meta.get('expected_trade_date') or '未知'} 暂无通过签名校验的官方估值（原因: {reason}），已拒绝回退至历史/缓存数据。",
            "summary": {
                "data_date": data_date or val_meta.get("expected_trade_date") or "",
                "data_source": "market_db",
                "valuation_mode": "official_canonical",
                "signature_verified": False,
                "reason": reason,
                "scoring_config_hash": scoring_config_hash,
            },
            "data": [],
        }

    if not val_map and pool_map:
        for code, p in pool_map.items():
            pb_v = sc.to_float(p.get("pb"))
            if pb_v is not None and pb_v > 0:
                pe_f = sc.to_float(p.get("pe"))
                val_map[code] = {
                    "pb": pb_v,
                    "pe_ttm": pe_f if (pe_f is not None and pe_f > 0) else None,
                    "pe_is_loss": pe_f is not None and pe_f <= 0,
                    "close": None,
                    "input_signature": str(p.get("valuation_signature") or ""),
                }
                if not data_date and p.get("valuation_date"):
                    data_date = str(p.get("valuation_date"))[:10]
        data_source = "stock_pool"
        valuation_mode = "offline_cache"
        signature_verified = False

    if not val_map and enriched_path:
        # 以原始字符串读取估值数值列，避免 30+ 位高精度 PB/PE/价格/低点 在 CSV 读取阶段提前舍入为 float
        df_csv = None
        try:
            df_csv = pd.read_csv(
                enriched_path,
                dtype={
                    "ts_code": str,
                    "pb": str,
                    "pe_ttm": str,
                    "pe": str,
                    "rise_from_1y_low_pct": str,
                    "latest": str,
                    "close": str,
                    "low_252d": str,
                    "min_1y_low": str,
                },
            )
        except FileNotFoundError:
            df_csv = None
        except (pd.errors.EmptyDataError, pd.errors.ParserError, OSError, UnicodeDecodeError) as exc:
            _logger.warning("读取估值快照 %s 失败: %s", enriched_path, exc)
            return {
                "status": "error",
                "message": f"估值快照文件读取失败（{type(exc).__name__}），请稍后重试或先同步行情与估值数据。",
                "summary": None,
                "data": [],
            }
        if df_csv is not None and not df_csv.empty and "ts_code" in df_csv.columns:
            if "snapshot_trade_date" in df_csv.columns and not df_csv["snapshot_trade_date"].dropna().empty:
                data_date = str(df_csv["snapshot_trade_date"].dropna().iloc[0])[:10]
            for _, cr in df_csv.iterrows():
                code = str(cr["ts_code"])
                pb_str = _clean_str(cr.get("pb"))
                pb_v = sc.to_float(pb_str)
                if pb_v is None or pb_v <= 0:
                    continue
                pe_raw = None
                pe_str = ""
                for col in ("pe_ttm", "pe"):
                    if col in cr.index:
                        s_pe = _clean_str(cr.get(col))
                        v = sc.to_float(s_pe)
                        if v is not None:
                            pe_raw = v
                            pe_str = s_pe
                            break
                pe_is_loss = str(cr.get("pe_is_loss", "")).strip().lower() in ("true", "1") or (pe_raw is not None and pe_raw <= 0)
                close_str = _clean_str(cr.get("latest")) or _clean_str(cr.get("close"))
                close_v = sc.to_float(close_str)
                low_str = _clean_str(cr.get("low_252d")) or _clean_str(cr.get("min_1y_low"))
                low_v = sc.to_float(low_str)
                rise_str = _clean_str(cr.get("rise_from_1y_low_pct"))
                rise_v = sc.to_float(rise_str)
                val_map[code] = {
                    "pb": pb_v,
                    "pb_raw_input": pb_str or pb_v,
                    "pe_ttm": pe_raw if (pe_raw is not None and pe_raw > 0 and not pe_is_loss) else None,
                    "pe_raw_input": pe_str if (pe_raw is not None and pe_raw > 0 and not pe_is_loss) else None,
                    "pe_is_loss": pe_is_loss,
                    "close": close_v if (close_v is not None and close_v > 0) else None,
                    "close_raw_input": close_str if (close_v is not None and close_v > 0) else None,
                    "low_252d": low_v if (low_v is not None and low_v > 0) else None,
                    "low_1y_raw_input": low_str if (low_v is not None and low_v > 0) else None,
                    "rise_from_1y_low_pct": rise_v,
                    "rise_raw_input": rise_str if rise_v is not None else None,
                    "input_signature": str(cr.get("input_signature") or cr.get("valuation_signature") or ""),
                }
                if code not in ind_map and not base_read_failed:
                    ind_map[code] = {
                        "ts_code": code,
                        "name": _clean_str(cr.get("name")),
                        "tdx_l1": _clean_str(cr.get("tdx_l1")),
                        "tdx_l2": _clean_str(cr.get("tdx_l2")),
                        "anchor_industry": _clean_str(cr.get("anchor_industry")),
                        "_from_db": False,
                        "_anchor_col_present": "anchor_industry" in df_csv.columns,
                    }
                elif code in ind_map and not ind_map[code].get("name") and _clean_str(cr.get("name")):
                    ind_map[code]["name"] = _clean_str(cr.get("name"))
            data_source = "market_enriched_csv"
            valuation_mode = "offline_csv"
            signature_verified = False

    if not val_map:
        return {"status": "error", "message": "暂无可用估值数据，请先同步行情与估值数据。", "summary": None, "data": []}

    # 3. 先完成基础过滤并确定候选集合；对齐当日收盘价与前复权 1Y 低点（同时校验池内低点/行业锚点版本），
    #    以未舍入的原始十进制 PB / PE 与原始涨幅一次性算完三好分，再执行 min_score 筛选与原始精度排序截取。
    filtered_out_stats = {"st_or_delist": 0, "loss": 0, "high_risk": 0, "min_score": 0, "missing_industry": 0}
    pool_scores_reused_count = 0
    is_official = valuation_mode == "official_canonical"

    preliminary: list[dict] = []
    need_1y_codes: list[str] = []

    for code, v in val_map.items():
        meta = ind_map.get(code)
        pool_row = pool_map.get(code) or {}
        name = _clean_str(meta.get("name") if meta else "") or _clean_str(pool_row.get("name"))
        tdx_l1 = _clean_str(meta.get("tdx_l1") if meta else "")
        tdx_l2 = _clean_str(meta.get("tdx_l2") if meta else "")
        anchor_ind = _clean_str(meta.get("anchor_industry") if meta else "")
        group_key = _resolve_group_key(meta, group_by)
        group_anchor = group_key if group_by == "anchor_industry" else (anchor_ind or tdx_l2 or tdx_l1)
        if not group_key:
            filtered_out_stats["missing_industry"] += 1
            continue

        upper_name = name.upper()
        if "ST" in upper_name or "退市" in name:
            filtered_out_stats["st_or_delist"] += 1
            continue

        risk = risk_map.get(code) or {}
        risk_level = str(risk.get("risk_level") or "unknown")
        is_high_risk = bool(risk.get("is_st") or risk.get("has_major_event") or risk_level == "high")
        if exclude_high_risk and is_high_risk:
            filtered_out_stats["high_risk"] += 1
            continue

        pb_raw = float(v["pb"])
        pb_score_input = v.get("pb_raw_input") if v.get("pb_raw_input") is not None else pb_raw
        pe_raw = v.get("pe_ttm")
        pe_score_input = v.get("pe_raw_input") if v.get("pe_raw_input") is not None else pe_raw
        pe_is_loss = bool(v.get("pe_is_loss", False)) or (pe_raw is not None and pe_raw <= 0)
        if exclude_loss and pe_is_loss:
            filtered_out_stats["loss"] += 1
            continue

        # 初步核验池分元数据（估值日期、配置哈希、正式估值签名）；最终复用还需核验实时 1Y 低点与行业锚点一致
        pool_score_val = sc.to_float(pool_row.get("score")) if pool_row else None
        pool_val_date = str(pool_row.get("valuation_date") or "").strip()[:10] if pool_row else ""
        pool_val_sig = str(pool_row.get("valuation_signature") or "").strip() if pool_row else ""
        pool_cfg_hash = str(pool_row.get("scoring_config_hash") or "").strip() if pool_row else ""
        live_val_sig = str(v.get("input_signature") or "").strip()

        pool_meta_matches = (
            pool_score_val is not None
            and bool(data_date)
            and pool_val_date == data_date
            and bool(pool_cfg_hash)
            and pool_cfg_hash == scoring_config_hash
            and (
                (not signature_verified)
                or (bool(pool_val_sig) and bool(live_val_sig) and pool_val_sig == live_val_sig)
            )
        )
        # 只要依赖 market.db 行情，非复用候选、缺低点候选或待校验低点版本的池候选都需提前拉取当日价与 1Y 低点
        if (v.get("rise_from_1y_low_pct") is None and not pool_meta_matches) or (
            v.get("low_252d") is None
        ) or is_official:
            need_1y_codes.append(code)

        preliminary.append({
            "code": code,
            "v": v,
            "pool_row": pool_row,
            "name": name,
            "tdx_l1": tdx_l1,
            "tdx_l2": tdx_l2,
            "anchor_ind": anchor_ind,
            "group_anchor": group_anchor,
            "group_key": group_key,
            "risk_level": risk_level,
            "pb_raw": pb_raw,
            "pb_score_input": pb_score_input,
            "pe_raw": pe_raw,
            "pe_score_input": pe_score_input,
            "pe_is_loss": pe_is_loss,
            "pool_meta_matches": pool_meta_matches,
            "pool_score_val": pool_score_val,
        })

    # 3b. 筛选与 Top-N 之前，先批量对齐候选的当日收盘价与前复权 1Y 低点
    px_map = (
        _fetch_prices_and_1y_low(
            market_db_path,
            need_1y_codes,
            as_of_date=data_date or None,
            require_exact_date=is_official,
            use_qfq_1y_low=is_official,
        )
        if need_1y_codes
        else {}
    )

    grouped_candidates: dict[str, list[dict]] = {}
    for entry in preliminary:
        code = entry["code"]
        v = entry["v"]
        pool_row = entry["pool_row"]
        pb_raw = entry["pb_raw"]
        pb_score_input = entry["pb_score_input"]
        pe_raw = entry["pe_raw"]
        pe_score_input = entry["pe_score_input"]
        pe_is_loss = entry["pe_is_loss"]
        group_key = entry["group_key"]
        tdx_l1 = entry["tdx_l1"]
        tdx_l2 = entry["tdx_l2"]
        anchor_ind = entry["anchor_ind"]

        pinfo = px_map.get(code) or {}
        close_p = pinfo.get("close") if pinfo.get("close") is not None else v.get("close")
        close_raw_in = pinfo.get("close") if pinfo.get("close") is not None else (v.get("close_raw_input") or v.get("close"))
        low_1y_in = pinfo.get("min_1y_low") if pinfo.get("min_1y_low") is not None else (v.get("low_1y_raw_input") or v.get("low_252d"))
        rise_1y_exact = pinfo.get("rise_from_1y_low_pct_exact")
        rise_1y_disp = pinfo.get("rise_from_1y_low_pct")
        if not is_official and rise_1y_exact is None:
            exact_csv_dec = sc.calc_exact_rise_pct_decimal(close_raw_in, low_1y_in) if (close_raw_in is not None and low_1y_in is not None) else None
            if exact_csv_dec is not None:
                rise_1y_exact = exact_csv_dec
                rise_1y_disp = round(float(exact_csv_dec), 2) if rise_1y_disp is None else rise_1y_disp
            else:
                rise_1y_exact = v.get("rise_raw_input") if v.get("rise_raw_input") is not None else v.get("rise_from_1y_low_pct")
                rise_1y_disp = v.get("rise_from_1y_low_pct")

        ind_ctx = {
            "anchor_industry": anchor_ind,
            "tdx_l2": tdx_l2,
            "tdx_l1": tdx_l1,
            "_l2_aliases": l2_aliases,
        }
        anchor_pb, anchor_pb_key, anchor_pb_source = get_anchor_detail(ind_ctx, pos_cfg, factor="pb")
        wp = calc_win_prob_detail(pb_raw, anchor_pb, pe=pe_raw, pe_is_loss=pe_is_loss)

        # 使用未舍入的原始 PB / PE 与 (close, low_1y) 交叉相乘一次性计算完整三好分
        score_detail = calc_three_good_score_detail(
            pb=pb_score_input,
            pe=pe_score_input,
            rise_from_1y_low_pct=rise_1y_exact,
            anchor_industry=ind_ctx,
            pos_cfg=pos_cfg,
            pe_is_loss=pe_is_loss,
            close_price=close_raw_in,
            low_1y=low_1y_in,
        )

        # 最终池分复用守卫：除估值日/估值签名/配置哈希外，精确核对行业锚点、分项分、总分一致与低点非空等值（不掩盖 1e-7 修订或陈旧池分）
        can_reuse_pool_score = bool(entry["pool_meta_matches"])
        pool_score_val = sc.to_float(entry["pool_score_val"])
        if pool_score_val is None:
            can_reuse_pool_score = False
        if can_reuse_pool_score:
            pool_anc_pb = sc.to_float(pool_row.get("anchor_pb"))
            pool_anc_pe = sc.to_float(pool_row.get("anchor_pe"))
            if pool_anc_pb is None or abs(pool_anc_pb - float(anchor_pb)) > 1e-6:
                can_reuse_pool_score = False
            elif score_detail.get("anchor_pe") is not None and score_detail.get("pe_score") is not None and (
                pool_anc_pe is None or abs(pool_anc_pe - float(score_detail["anchor_pe"])) > 1e-6
            ):
                can_reuse_pool_score = False
            else:
                for p_col, s_key in (("pb_score", "pb_score"), ("pe_score", "pe_score"), ("dist_score", "dist_score")):
                    live_comp = score_detail.get(s_key)
                    pool_comp = sc.to_float(pool_row.get(p_col))
                    if (live_comp is None) != (pool_comp is None) or (
                        live_comp is not None and abs(float(live_comp) - float(pool_comp)) > 1e-9
                    ):
                        can_reuse_pool_score = False
                        break
            if can_reuse_pool_score:
                exact_score_live = score_detail.get("score_exact")
                if exact_score_live is None or not (
                    abs(round(float(exact_score_live), 1) - pool_score_val) <= 1e-9
                    or abs(round(float(exact_score_live), 2) - pool_score_val) <= 1e-9
                ):
                    can_reuse_pool_score = False
            if can_reuse_pool_score:
                live_low_dec = sc._to_decimal(low_1y_in)
                pool_low_dec = sc._to_decimal(pool_row.get("low_252d"))
                if (
                    live_low_dec is None
                    or live_low_dec <= 0
                    or pool_low_dec is None
                    or pool_low_dec <= 0
                    or live_low_dec != pool_low_dec
                ):
                    can_reuse_pool_score = False

        if can_reuse_pool_score:
            pool_scores_reused_count += 1
            exact_score_live = score_detail.get("score_exact")
            eff_score_exact = float(exact_score_live) if exact_score_live is not None else float(pool_score_val)
            eff_pb_score = sc.to_float(pool_row.get("pb_score"))
            eff_pe_score = sc.to_float(pool_row.get("pe_score"))
            eff_dist_score = sc.to_float(pool_row.get("dist_score"))
            if eff_pb_score is None:
                eff_pb_score = score_detail["pb_score"]
            if eff_pe_score is None:
                eff_pe_score = score_detail["pe_score"]
            if eff_dist_score is None:
                eff_dist_score = score_detail["dist_score"]
        else:
            eff_score_exact = float(score_detail["score_exact"]) if score_detail.get("score_exact") is not None else 0.0
            eff_pb_score = score_detail["pb_score"]
            eff_pe_score = score_detail["pe_score"]
            eff_dist_score = score_detail["dist_score"]

        if min_score > 0 and eff_score_exact < min_score:
            filtered_out_stats["min_score"] += 1
            continue

        alloc_ratio = calc_allocation_ratio(wp["win_prob"])
        pb_rel_raw = (pb_raw / anchor_pb) if anchor_pb > 0 else 99.0
        d_pb_in = sc._to_decimal(pb_score_input)
        d_anc_in = sc._to_decimal(anchor_pb)
        if d_pb_in is not None and d_anc_in is not None and d_anc_in > 0:
            digits_rel = max(len(d_pb_in.as_tuple().digits), len(d_anc_in.as_tuple().digits), 16)
            with localcontext() as ctx:
                ctx.prec = min(10000, max(64, digits_rel * 2 + 32))
                pb_rel_sort_dec = d_pb_in / d_anc_in
        else:
            pb_rel_sort_dec = Decimal("99")

        grouped_candidates.setdefault(group_key, []).append({
            "ts_code": code,
            "name": entry["name"] or code,
            "industry": group_key,
            "tdx_l1": tdx_l1 or group_key,
            "tdx_l2": tdx_l2,
            "anchor_industry": anchor_ind or entry.get("group_anchor") or group_key,
            "pb": round(pb_raw, 3),
            "pe_ttm": round(pe_raw, 2) if (pe_raw is not None and math.isfinite(pe_raw) and not pe_is_loss) else None,
            "pe_is_loss": pe_is_loss,
            "anchor_pb": round(anchor_pb, 3),
            "anchor_pb_key": anchor_pb_key,
            "anchor_pb_source": anchor_pb_source,
            "anchor_pe": score_detail["anchor_pe"],
            "anchor_pe_key": score_detail["anchor_pe_key"],
            "anchor_pe_source": score_detail["anchor_pe_source"],
            "pb_rel": round(pb_rel_raw, 2),
            "_pb_rel_sort": pb_rel_sort_dec,
            "_score_sort": eff_score_exact,
            "win_prob": wp["win_prob"],
            "win_prob_pb": wp["win_prob_pb"],
            "win_prob_pe": wp["win_prob_pe"],
            "alloc_ratio": round(alloc_ratio, 4),
            "score": round(eff_score_exact, 1),
            "pb_score": eff_pb_score,
            "pe_score": eff_pe_score,
            "dist_score": eff_dist_score,
            "risk_level": entry["risk_level"],
            "close_price": close_p,
            "rise_from_1y_low_pct": rise_1y_disp,
            "in_stock_pool": code in pool_map,
            "pool_score_reused": can_reuse_pool_score,
        })

    def _sort_key(item: dict):
        pb_rel_k = item.get("_pb_rel_sort", item["pb_rel"])
        score_k = item.get("_score_sort", item["score"])
        if rank_by == "win_prob":
            return (-item["win_prob"], -score_k, pb_rel_k)
        if rank_by == "pb_rel":
            return (pb_rel_k, -item["win_prob"], -score_k)
        # default: score
        return (-score_k, -item["win_prob"], pb_rel_k)

    # 4. 每行业按完整评分与原始精度取 Top-N，并补查 Top-N 中复用池分但尚缺收盘价/1Y展示值的标的及账户持仓最新收盘价
    industry_top: dict[str, list[dict]] = {}
    extra_cand_codes: list[str] = []
    for ind, items in grouped_candidates.items():
        items.sort(key=_sort_key)
        top_items = items[:top_n]
        industry_top[ind] = top_items
        for it in top_items:
            if it["ts_code"] not in px_map and (it.get("close_price") is None or it.get("rise_from_1y_low_pct") is None):
                extra_cand_codes.append(it["ts_code"])

    if extra_cand_codes:
        px_map.update(
            _fetch_prices_and_1y_low(
                market_db_path,
                extra_cand_codes,
                as_of_date=data_date or None,
                require_exact_date=is_official,
                use_qfq_1y_low=is_official,
            )
        )

    holding_codes = [h["ts_code"] for h in account_holdings if h["ts_code"] not in px_map]
    holding_px_map = dict(px_map)
    if holding_codes:
        holding_px_map.update(
            _fetch_prices_and_1y_low(
                market_db_path,
                holding_codes,
                as_of_date=data_date or None,
                require_exact_date=False,
                use_qfq_1y_low=False,
            )
        )

    # 计算单行业金额与整百股数（不再用展示舍入后的 PB/PE 二次重算分数，并剥离内部排序键）
    def _hydrate_candidate(cand: dict, scale_factor: float = 1.0) -> dict:
        pinfo = px_map.get(cand["ts_code"]) or {}
        close_p = pinfo.get("close") if pinfo.get("close") is not None else cand.get("close_price")
        rise_1y = pinfo.get("rise_from_1y_low_pct")
        if rise_1y is None:
            rise_1y = cand.get("rise_from_1y_low_pct")

        raw_amt = capital * ind_cap * cand["alloc_ratio"] * scale_factor
        suggested_shares = 0
        actual_amt = 0.0
        if close_p and close_p > 0 and raw_amt > 0:
            suggested_shares = int(raw_amt / close_p / 100) * 100
            actual_amt = round(suggested_shares * close_p, 2)

        out_cand = {k: val for k, val in cand.items() if not k.startswith("_")}
        return {
            **out_cand,
            "close_price": round(float(close_p), 2) if close_p else None,
            "rise_from_1y_low_pct": round(float(rise_1y), 2) if rise_1y is not None else None,
            "suggested_amt": int(round(raw_amt)),
            "suggested_shares": suggested_shares,
            "actual_amt": actual_amt,
        }

    # 先算未缩放的理论总投入，决定是否触发等比缩放
    raw_total_invest = sum(capital * ind_cap * items[0]["alloc_ratio"] for items in industry_top.values())
    raw_total_ratio = (raw_total_invest / capital) if capital > 0 else 0.0

    effective_cap_ratio = max_total_ratio
    if target_ratio_by_market_pb is not None and target_ratio_by_market_pb >= 0:
        effective_cap_ratio = min(max_total_ratio, target_ratio_by_market_pb)

    scale_factor = 1.0
    was_scaled = False
    if scale_to_cap and raw_total_ratio > effective_cap_ratio and raw_total_ratio > 0:
        scale_factor = effective_cap_ratio / raw_total_ratio
        was_scaled = True

    # 5. 聚合账户当前持仓（与候选共用同一 ind_map 及 tdx_l1 / anchor_industry 分组口径）
    held_by_industry: dict[str, dict] = {}
    account_total_mv = 0.0
    for h in account_holdings:
        h_code = str(h["ts_code"])
        pinfo = holding_px_map.get(h_code) or {}
        price = pinfo.get("close") or float(h.get("cost_price") or 0.0)
        mv = float(h.get("quantity") or 0) * price
        account_total_mv += mv
        h_meta = ind_map.get(h_code)
        if h_meta is None:
            h_meta = {
                "tdx_l1": _clean_str(h.get("tdx_l1")),
                "tdx_l2": _clean_str(h.get("tdx_l2")),
                "anchor_industry": _clean_str(h.get("anchor_industry")),
                "_from_db": True,
                "_anchor_col_present": True,
            }
        gkey = _resolve_group_key(h_meta, group_by) or "未分类"
        bucket = held_by_industry.setdefault(gkey, {"mv": 0.0, "stocks": []})
        bucket["mv"] += mv
        bucket["stocks"].append({
            "ts_code": h_code,
            "name": h.get("name") or h_code,
            "quantity": int(h.get("quantity") or 0),
            "market_value": round(mv, 2),
        })

    account_cash = float(account_meta.get("cash_balance") or 0.0)
    account_total_assets = round(account_cash + account_total_mv, 2)

    # 6. 组装最终组合行
    rows = []
    for ind, top_items in industry_top.items():
        hydrated_list = [_hydrate_candidate(it, scale_factor) for it in top_items]
        primary = hydrated_list[0]
        held_info = held_by_industry.get(ind) or {"mv": 0.0, "stocks": []}
        cur_mv = round(held_info["mv"], 2)
        cur_ratio = round(cur_mv / capital, 4) if capital > 0 else 0.0
        gap_amt = round(primary["suggested_amt"] - cur_mv, 2)
        ind_cap_amt = capital * ind_cap

        if cur_mv <= 0:
            rebalance_status = "new"
        elif cur_mv > ind_cap_amt * 1.05:
            rebalance_status = "overweight"
        elif gap_amt > max(ind_cap_amt * 0.15, 2000):
            rebalance_status = "underweight"
        elif gap_amt < -max(ind_cap_amt * 0.15, 2000):
            rebalance_status = "overweight"
        else:
            rebalance_status = "balanced"

        rows.append({
            **primary,
            "alternatives": hydrated_list,
            "current_mv": cur_mv,
            "current_ratio": cur_ratio,
            "current_holdings": held_info["stocks"],
            "gap_amt": gap_amt,
            "rebalance_status": rebalance_status,
        })

    rows.sort(key=lambda r: (-r["alloc_ratio"], -r["score"]))

    total_invest = sum(r["suggested_amt"] for r in rows)
    total_actual_invest = round(sum(r["actual_amt"] for r in rows), 2)
    total_ratio = round(total_invest / capital, 4) if capital > 0 else 0.0
    avg_win_prob = round(sum(r["win_prob"] for r in rows) / len(rows), 4) if rows else 0.0
    avg_score = round(sum(r["score"] for r in rows) / len(rows), 1) if rows else 0.0

    # 统计未出现在组合推荐中但账户已持仓的行业（例如被排雷/亏损全部剔除的行业）
    extra_held_industries = []
    for ind, hinfo in held_by_industry.items():
        if ind not in industry_top and hinfo["mv"] > 0:
            extra_held_industries.append({
                "industry": ind,
                "current_mv": round(hinfo["mv"], 2),
                "current_ratio": round(hinfo["mv"] / capital, 4) if capital > 0 else 0.0,
                "stocks": hinfo["stocks"],
            })

    summary = {
        "total_capital": capital,
        "total_invested": int(total_invest),
        "total_actual_invested": total_actual_invest,
        "invest_ratio": total_ratio,
        "raw_invest_ratio": round(raw_total_ratio, 4),
        "cash_reserved": round(capital - total_invest, 2),
        "industries_count": len(rows),
        "min_industries_target": 30,
        "is_compliant": total_ratio <= max_total_ratio + 1e-4,
        "max_total_ratio": round(max_total_ratio, 4),
        "target_ratio_by_market_pb": round(target_ratio_by_market_pb, 4) if target_ratio_by_market_pb is not None else None,
        "effective_cap_ratio": round(effective_cap_ratio, 4),
        "was_scaled": was_scaled,
        "scale_factor": round(scale_factor, 4),
        "avg_win_prob": avg_win_prob,
        "avg_score": avg_score,
        "data_date": data_date,
        "data_source": data_source,
        "valuation_mode": valuation_mode,
        "signature_verified": signature_verified,
        "scoring_config_hash": scoring_config_hash,
        "pool_scores_reused_count": pool_scores_reused_count,
        "filtered_stats": filtered_out_stats,
        "account_comparison": {
            "enabled": bool(account_id and account_meta),
            "account_id": account_id,
            "account_name": account_meta.get("name", ""),
            "total_assets": account_total_assets,
            "cash_balance": round(account_cash, 2),
            "current_market_value": round(account_total_mv, 2),
            "current_position_ratio": round(account_total_mv / account_total_assets, 4) if account_total_assets > 0 else 0.0,
            "underweight_count": sum(1 for r in rows if r["rebalance_status"] in ("new", "underweight")),
            "overweight_count": sum(1 for r in rows if r["rebalance_status"] == "overweight"),
            "balanced_count": sum(1 for r in rows if r["rebalance_status"] == "balanced"),
            "extra_held_industries": extra_held_industries,
        },
    }
    if base_read_failed:
        summary["industry_base_warning"] = base_read_warning

    if not rows:
        warn_msg = (
            base_read_warning
            if base_read_failed
            else "当前筛选条件下暂无符合标准的标的，可尝试放宽最低评分或排雷过滤。"
        )
        return {"status": "warning", "message": warn_msg, "summary": summary, "data": []}

    return {"status": "success", "summary": summary, "data": rows}

# -------- 4. CLI 入口 --------

def main():
    parser = argparse.ArgumentParser(description="Build Portfolio based on Law of Large Numbers")
    parser.add_argument("--capital", type=float, default=1_000_000, help="Total Capital")
    parser.add_argument("--ind-cap", type=float, default=0.03, help="Max capital ratio per industry (default 3%)")
    parser.add_argument("--config", default="config/scoring.yaml", help="Path to parsing config")
    args = parser.parse_args()

    # 调用通用逻辑
    res_df = generate_portfolio(
        capital=args.capital,
        ind_cap=args.ind_cap,
        config_path=args.config
    )

    if res_df.empty:
        print("No valid stocks found for portfolio.")
        return
    
    # 统计
    total_invest = res_df["suggested_amt"].sum()
    total_ratio = total_invest / args.capital
    
    print("\n" + "="*40)
    print(f"PORTFOLIO BUILDER REPORT (Capital: {args.capital:,.0f})")
    print("="*40)
    print(f"Industries Covered : {len(res_df)}")
    print(f"Total Invested     : {total_invest:,.0f} ({total_ratio:.1%})")
    print(f"Cash Reserved      : {args.capital - total_invest:,.0f} ({1-total_ratio:.1%})")
    print("-" * 40)
    
    if total_ratio > 0.67:
        print(f"⚠️ WARNING: Total assignment {total_ratio:.1%} exceeds 2/3 limit.")
    else:
        print("✅ Portfolio adheres to the < 2/3 capital limit.")

    out_file = "data/portfolio_suggestion.csv"
    os.makedirs("data", exist_ok=True)
    res_df.to_csv(out_file, index=False, encoding="utf-8-sig")
    print(f"\nDetailed suggestion saved to: {out_file}")
    
    print("\nTop 10 High Conviction Picks:")
    print(res_df[["industry", "name", "pb", "anchor_pb", "win_prob", "alloc_ratio"]].head(10).to_string(index=False))


if __name__ == "__main__":
    main()
