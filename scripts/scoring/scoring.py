# -*- coding: utf-8 -*-
"""
scoring.py — 统一打分入口
--------------------------
封装 score_universe.py 的核心逻辑，支持：
  1. 命令行独立运行
  2. 被 Web API (scan_stock_pool) 调用
  3. 结果写入 user_data.db 的 stock_pool 表

用法：
  python scoring.py
  python scoring.py --config config/scoring.yaml --min-score 70
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import math
import os
import sqlite3
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple

import numpy as np
import pandas as pd
import yaml

def _resolve_user_db(root):
    """data/user_data.db 优先；兼容给定 root 下的旧位置。"""
    new = os.path.join(root, "data", "user_data.db")
    if os.path.exists(new):
        return new
    old = os.path.join(root, "user_data.db")
    return old if os.path.exists(old) else new

try:
    from web.backend.time_utils import sh_timestamp_str
except ImportError:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    def sh_timestamp_str() -> str:
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


# ===================== 核心打分函数（从 score_universe.py 提取） =====================

def load_yaml(path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _valid_score(x) -> bool:
    """分项分数是否可参与加权：None / bool / NaN / Inf 均视为缺失。"""
    v = to_float(x)
    return v is not None and math.isfinite(v)


def _is_bool_like(x) -> bool:
    return isinstance(x, (bool, np.bool_))


def normalize_yaml_text(raw: Any) -> str:
    """统一归一化 YAML 换行符（CRLF/CR -> LF），保证文本读与字节读哈希完全一致。"""
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8")
    else:
        text = str(raw or "")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def compute_yaml_hash(raw: Any) -> str:
    """全站统一的 YAML 版本哈希（归一化换行后 SHA256 前 16 位）。"""
    return hashlib.sha256(normalize_yaml_text(raw).encode("utf-8")).hexdigest()[:16]


def to_float(x) -> Optional[float]:
    """将输入转为有限 float；None / bool / np.bool_ / NaN / ±Inf / Overflow 一律返回 None。"""
    if x is None or _is_bool_like(x):
        return None
    try:
        if pd.isna(x):
            return None
    except (TypeError, ValueError):
        pass
    try:
        f = float(x)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f):
        return None
    return f


def _to_decimal(x) -> Optional[Decimal]:
    """将有限数值转为精确 Decimal，消除二进制浮点边界误差（支持高精度十进制字符串与整数）。"""
    if x is None or _is_bool_like(x):
        return None
    try:
        if pd.isna(x):
            return None
    except (TypeError, ValueError):
        pass
    try:
        if isinstance(x, Decimal):
            return x if x.is_finite() else None
        if isinstance(x, (int, np.integer)):
            return Decimal(int(x))
        if isinstance(x, str):
            s = x.strip()
            if not s:
                return None
            d = Decimal(s)
            return d if d.is_finite() else None
        f = float(x)
        if not math.isfinite(f):
            return None
        d = Decimal(str(f))
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def get_config_l2_aliases(cfg: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """统一读取行业别名表（规范键 l2_aliases，兼容历史键 l2_alias_map）。"""
    if not isinstance(cfg, dict):
        return {}
    out: Dict[str, str] = {}
    legacy = cfg.get("l2_alias_map")
    if isinstance(legacy, dict):
        for k, v in legacy.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs and ks != vs:
                out[ks] = vs
    primary = cfg.get("l2_aliases")
    if isinstance(primary, dict):
        for k, v in primary.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs and ks != vs:
                out[ks] = vs
    return out


def compute_weighted_score(
    scores_by_factor: Dict[str, Any],
    weights: Dict[str, Any],
    *,
    round_digits: Optional[int] = 2,
) -> Optional[float]:
    """统一有效权重归一化加权总分：缺失/非有限分项不参与加权，其余按配置权重归一化。"""
    if not isinstance(weights, dict):
        return None
    parts: List[Tuple[float, float]] = []
    for key, raw_score in scores_by_factor.items():
        s = to_float(raw_score)
        if s is None:
            continue
        w = to_float(weights.get(key))
        if w is None or w <= 0:
            continue
        parts.append((w, s))
    if not parts:
        return None
    w_sum = sum(w for w, _ in parts)
    if not math.isfinite(w_sum) or w_sum <= 0:
        return None
    total = sum(w * s for w, s in parts) / w_sum
    if not math.isfinite(total):
        return None
    if round_digits is None:
        return total
    return round(total, round_digits)


def score_anchor_tiers(
    value: Optional[float],
    anchor: Optional[float],
    tiers: List[Dict[str, Any]],
    direction: str = "lower_better",
    tiers_mode: str = "ratio",
    ignore_if_le_zero: bool = False,
) -> Optional[float]:
    """PB/PE 行业锚点 + 精确十进制分档打分（零二进制浮点边界漂移）。

    tiers_mode:
      - 'ratio'    : 等价比较 (v - a) <= delta * a（避免除法舍入误差）
      - 'additive' : 精确比较 (v - a) <= delta

    ignore_if_le_zero:
      True 时，若 value <= 0 则返回 None（PE/PB 为负无意义，YAML ignore_if_le_zero: true）
    """
    dv = _to_decimal(value)
    da = _to_decimal(anchor)
    if dv is None or da is None or da <= 0:
        return None
    if ignore_if_le_zero and dv <= 0:
        return None

    else_score: Optional[float] = None
    norm_tiers: List[Tuple[Decimal, float]] = []
    for t in tiers or []:
        if not isinstance(t, dict):
            continue
        if "else" in t:
            es = to_float(t["else"])
            if es is not None:
                else_score = es
        elif "delta" in t and "score" in t:
            dd = _to_decimal(t["delta"])
            sc = to_float(t["score"])
            if dd is not None and sc is not None:
                norm_tiers.append((dd, sc))
    norm_tiers.sort(key=lambda x: x[0])

    is_additive = tiers_mode == "additive"
    all_decs = [dv, da, *(dd for dd, _ in norm_tiers)]
    max_digits = max(
        *(len(d.as_tuple().digits) for d in all_decs),
        16,
    )
    nonzero_exps = [d.adjusted() for d in all_decs if d != 0]
    exp_span = (max(nonzero_exps) - min(nonzero_exps)) if len(nonzero_exps) >= 2 else 0
    cmp_prec = min(10000, max(64, max_digits * 2 + exp_span + 32))

    with localcontext() as ctx:
        ctx.prec = cmp_prec
        diff = dv - da
        if direction == "lower_better":
            if diff <= 0:
                return norm_tiers[0][1] if norm_tiers else else_score
            for d_delta, score in norm_tiers:
                thresh = d_delta if is_additive else (d_delta * da)
                if diff <= thresh:
                    return score
            return else_score
        else:
            norm_tiers_desc = sorted(norm_tiers, key=lambda x: x[0], reverse=True)
            for d_delta, score in norm_tiers_desc:
                thresh = d_delta if is_additive else (d_delta * da)
                if diff >= thresh:
                    return score
            return else_score


def score_buckets(
    value: Optional[float],
    buckets: List[Dict[str, Any]],
    direction: str = "lower_better",
) -> Optional[float]:
    """距一年/三年低点等精确十进制分桶打分。"""
    dv = _to_decimal(value)
    if dv is None:
        return None

    else_score: Optional[float] = None
    norm_buckets: List[Tuple[Decimal, float]] = []
    for b in buckets or []:
        if not isinstance(b, dict):
            continue
        if "else" in b:
            es = to_float(b["else"])
            if es is not None:
                else_score = es
        else:
            bound_key = "min" if (direction != "lower_better" and "min" in b) else "max"
            if bound_key in b and "score" in b:
                dm = _to_decimal(b[bound_key])
                sc = to_float(b["score"])
                if dm is not None and sc is not None:
                    norm_buckets.append((dm, sc))
    norm_buckets.sort(key=lambda x: x[0])

    if direction == "lower_better":
        for dm, s in norm_buckets:
            if dv <= dm:
                return s
        return else_score
    else:
        norm_buckets_desc = sorted(norm_buckets, key=lambda x: x[0], reverse=True)
        for dm, s in norm_buckets_desc:
            if dv >= dm:
                return s
        return else_score


def calc_exact_rise_pct_decimal(close_val: Any, low_val: Any) -> Optional[Decimal]:
    """用高精度 Decimal 计算相对低点涨幅 (%) = (close - low) * 100 / low，避免二进制浮点偏移。"""
    dc = _to_decimal(close_val)
    dl = _to_decimal(low_val)
    if dc is None or dl is None or dc <= 0 or dl <= 0:
        return None
    digits = max(len(dc.as_tuple().digits), len(dl.as_tuple().digits), 16)
    with localcontext() as ctx:
        ctx.prec = min(10000, max(40, digits * 2 + 16))
        return (dc - dl) * Decimal(100) / dl


def score_rise_from_low_buckets(
    close_val: Any,
    low_val: Any,
    buckets: List[Dict[str, Any]],
    direction: str = "lower_better",
) -> Optional[float]:
    """根据现价与低点精确十进制交叉相乘比较 (close - low) * 100 与 threshold * low。

    杜绝 (10.30/10.00 - 1)*100 == 3.000000000000007 或 (10.30/9.9999999 - 1)*100 的浮点除法越界/漏判。
    """
    dc = _to_decimal(close_val)
    dl = _to_decimal(low_val)
    if dc is None or dl is None or dc <= 0 or dl <= 0:
        return None

    else_score: Optional[float] = None
    norm_buckets: List[Tuple[Decimal, float]] = []
    for b in buckets or []:
        if not isinstance(b, dict):
            continue
        if "else" in b:
            es = to_float(b["else"])
            if es is not None:
                else_score = es
        else:
            bound_key = "min" if (direction != "lower_better" and "min" in b) else "max"
            if bound_key in b and "score" in b:
                dm = _to_decimal(b[bound_key])
                sc = to_float(b["score"])
                if dm is not None and sc is not None:
                    norm_buckets.append((dm, sc))
    norm_buckets.sort(key=lambda x: x[0])

    all_decs = [dc, dl, *(dm for dm, _ in norm_buckets)]
    max_digits = max(*(len(d.as_tuple().digits) for d in all_decs), 16)
    nonzero_exps = [d.adjusted() for d in all_decs if d != 0]
    exp_span = (max(nonzero_exps) - min(nonzero_exps)) if len(nonzero_exps) >= 2 else 0
    cmp_prec = min(10000, max(64, max_digits * 2 + exp_span + 32))

    with localcontext() as ctx:
        ctx.prec = cmp_prec
        rise_num = (dc - dl) * Decimal(100)
        if direction == "lower_better":
            for dm, s in norm_buckets:
                if rise_num <= dm * dl:
                    return s
            return else_score
        norm_buckets_desc = sorted(norm_buckets, key=lambda x: x[0], reverse=True)
        for dm, s in norm_buckets_desc:
            if rise_num >= dm * dl:
                return s
        return else_score


def is_st_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    s = name.upper()
    return ("ST" in s) or ("退市" in name)


def _clean_industry_str(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, float) and not math.isfinite(val):
        return ""
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "unknown"):
        return ""
    return s


def resolve_industry_anchor_detail(
    row: Any,
    ind_field: str,
    anchors_map: Optional[Dict[str, Any]],
    aliases: Optional[Dict[str, str]],
    default_anchor: float,
) -> Tuple[float, Optional[str], str]:
    """统一行业锚点解析：anchor_industry → alias → tdx_l2 → alias → tdx_l1 → alias → default。

    返回 (anchor_value, matched_key, source):
      - anchor_value: 命中正有限锚点或 default_anchor
      - matched_key : 命中的 anchors_by_industry 键名；走默认时为 None
      - source      : 命中来源（如 'anchor_industry' / 'alias:anchor_industry' / 'tdx_l2' / 'tdx_l1' / 'default'）
    """
    anchors = anchors_map if isinstance(anchors_map, dict) else {}
    alias_map = aliases if isinstance(aliases, dict) else {}
    row_dict = {ind_field: row} if isinstance(row, str) else row

    fields_to_check: List[str] = []
    for f in (ind_field or "anchor_industry", "anchor_industry", "tdx_l2", "tdx_l1"):
        if f and f not in fields_to_check:
            fields_to_check.append(f)

    candidates: List[Tuple[str, str]] = []
    seen_names: set = set()
    l1_val = _clean_industry_str(row_dict.get("tdx_l1") if hasattr(row_dict, "get") else None)
    l2_val = _clean_industry_str(row_dict.get("tdx_l2") if hasattr(row_dict, "get") else None)
    ak_val = _clean_industry_str(row_dict.get("anchor_industry") if hasattr(row_dict, "get") else None)

    def _push(name_s: str, src_s: str) -> None:
        if name_s and name_s not in seen_names:
            seen_names.add(name_s)
            candidates.append((name_s, src_s))
        mapped = _clean_industry_str(alias_map.get(name_s))
        if mapped and mapped not in seen_names:
            seen_names.add(mapped)
            candidates.append((mapped, f"alias:{src_s}"))

    for field in fields_to_check:
        if field == "tdx_l1":
            # 在纯 L1 兜底之前，先尝试 L1-L2 复合键（如 钢铁-普钢 / 钢铁-钢加工）
            if l1_val:
                for sub_name in (ak_val, l2_val):
                    if sub_name and sub_name != l1_val:
                        _push(f"{l1_val}-{sub_name}", "l1_l2_compound")
        val = row_dict.get(field) if hasattr(row_dict, "get") else None
        s = _clean_industry_str(val)
        if not s:
            continue
        _push(s, field)

    for name, source in candidates:
        if name in anchors:
            v = to_float(anchors[name])
            if v is not None and v > 0:
                return v, name, source

    def_v = to_float(default_anchor)
    return (def_v if def_v is not None and def_v > 0 else float(default_anchor)), None, "default"


def resolve_industry_anchor(
    row: Any,
    ind_field: str,
    anchors_map: Dict[str, Any],
    aliases: Optional[Dict[str, str]],
    default_anchor: float,
) -> float:
    """按优先级匹配行业锚点：anchor_industry → l2_aliases → tdx_l2 → tdx_l1 → default。"""
    val, _, _ = resolve_industry_anchor_detail(row, ind_field, anchors_map, aliases, default_anchor)
    return val


# risk_flags 表列名 → YAML 配置字段名（debt_ratio_pct 等列已与 YAML 对齐，无需映射）
_RISK_FLAGS_COLUMN_RENAME = {
    "debt_ratio": "debt_ratio_pct",
    "goodwill_ratio": "goodwill_intangibles_pct",
    "pledge_ratio": "controller_pledge_pct",
    "is_st": "st_flag",
    "has_major_event": "major_event_flag",
}


def _load_risk_flags_from_db(user_db_path: str) -> Optional[pd.DataFrame]:
    """只读加载 user_data.db 的 risk_flags 表，作为 risk_basics.csv 缺失时的回退。

    表不存在、为空或读取失败时返回 None（调用方按 treat_missing_as_pass 处理）。
    """
    if not user_db_path or not os.path.exists(user_db_path):
        return None
    try:
        conn = sqlite3.connect(
            Path(user_db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15
        )
    except sqlite3.Error as e:
        print(f"警告：无法只读打开 {user_db_path}：{e}")
        return None
    try:
        table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='risk_flags'"
        ).fetchone()
        if not table:
            return None
        cur = conn.execute("SELECT * FROM risk_flags")
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description]
    except sqlite3.Error as e:
        print(f"警告：读取 risk_flags 表失败：{e}")
        return None
    finally:
        conn.close()
    if not rows:
        return None
    risk_df = pd.DataFrame.from_records(rows, columns=cols)
    risk_df = risk_df.rename(
        columns={k: v for k, v in _RISK_FLAGS_COLUMN_RENAME.items() if k in risk_df.columns}
    )
    # 标志列统一为 "1"/"0" 字符串：left-merge 后 NaN 会把整列变 float，
    # 直接 astype(str) 会得到 "1.0" 导致 YAML st/重大事件名单匹配失效。
    for col in ("st_flag", "major_event_flag"):
        if col in risk_df.columns:
            risk_df[col] = risk_df[col].map(_flag_to_str)
    risk_df["ts_code"] = risk_df["ts_code"].astype(str)
    return risk_df


def _flag_to_str(v) -> str:
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return ""
    try:
        f = float(v)
        if math.isfinite(f):
            return str(int(f))
    except (TypeError, ValueError):
        pass
    return str(v)


# ===================== 主打分流程 =====================

def run_scoring(
    config_path: str = None,
    base_path: str = None,
    enriched_path: str = None,
    user_db_path: str = None,
    min_score: Optional[float] = None,
    write_csv: bool = True,
) -> dict:
    """
    执行全市场打分，结果写入 stock_pool 表。

    返回：
        {
            "total": int,          # 总标的数
            "candidates": int,     # 候选数(通过全部过滤)
            "pool_count": int,     # 写入优选池的数量(score >= min_score)
            "data": list[dict],    # 优选池详情
            "pool_preserved": bool,  # 风险数据缺失导致候选为空时是否保留了库内原有 stock_pool
        }
    """
    # 路径默认值
    # 路径默认值：打包桌面版优先 MIS_PROJECT_ROOT，否则 __file__ 上两级到项目根
    env_root = os.environ.get("MIS_PROJECT_ROOT", "").strip()
    project_root = os.path.abspath(os.path.expanduser(env_root)) if env_root else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if config_path is None:
        config_path = os.path.join(project_root, "config", "scoring.yaml")
    # 数据文件默认放在项目根目录（与 score_universe.py 从 cfg_dir 解析保持一致）
    cfg_dir_for_defaults = Path(config_path).resolve().parent.parent  # config/ -> project_root
    if base_path is None:
        base_path = str(cfg_dir_for_defaults / "stock_industry_base.csv")
    if enriched_path is None:
        enriched_path = str(cfg_dir_for_defaults / "market_enriched.csv")
    if user_db_path is None:
        user_db_path = _resolve_user_db(project_root)

    raw_cfg_text = Path(config_path).read_text(encoding="utf-8")
    scoring_config_hash = compute_yaml_hash(raw_cfg_text)
    cfg = yaml.safe_load(raw_cfg_text) or {}
    cfg_dir = Path(config_path).resolve().parent
    if min_score is None:
        raw_min = (cfg.get("outputs") or {}).get("min_total_score")
        min_score = 70.0 if raw_min is None else float(raw_min)
    l2_aliases = get_config_l2_aliases(cfg)

    # ========== 1. 读入基础数据 ==========
    df_base = pd.read_csv(base_path, dtype=str)
    df_en = pd.read_csv(enriched_path, dtype=str)

    if any(c in df_base.columns for c in ("tdx_l1", "tdx_l2", "anchor_industry")):
        stale_ind_cols = [
            c
            for c in ("tdx_l1", "tdx_l2", "anchor_industry")
            if c not in df_base.columns and c in df_en.columns
        ]
        if stale_ind_cols:
            df_en = df_en.drop(columns=stale_ind_cols)

    df_base["ts_code"] = df_base["ts_code"].astype(str)
    df_en["ts_code"] = df_en["ts_code"].astype(str)

    df = pd.merge(df_base, df_en, on="ts_code", how="inner", suffixes=("", "_en"))
    print(f"合并后标的数: {len(df)}")

    # ========== 2. 正向三项打分 ==========
    positives = cfg.get("positives") or {}
    weights = positives.get("weights") or {}

    pb_cfg = positives.get("pb") or {}
    pe_cfg = positives.get("pe_ttm") or {}
    dist_cfg = positives.get("distance_from_1y_low") or {}

    pb_field = pb_cfg.get("field", "pb")
    pb_dir = pb_cfg.get("direction", "lower_better")
    pb_anchor_default = float(pb_cfg.get("anchor_default", 1.0))
    pb_ind_field = pb_cfg.get("industry_field_for_anchor", "tdx_l1")
    pb_anchors = pb_cfg.get("anchors_by_industry", {})

    pe_field = pe_cfg.get("field", "pe_ttm")
    pe_dir = pe_cfg.get("direction", "lower_better")
    pe_anchor_default = float(pe_cfg.get("anchor_default", 8.0))
    pe_ind_field = pe_cfg.get("industry_field_for_anchor", "tdx_l1")
    pe_anchors = pe_cfg.get("anchors_by_industry", {})

    dist_field = dist_cfg.get("field", "rise_from_1y_low_pct")
    dist_dir = dist_cfg.get("direction", "lower_better")
    dist_buckets = dist_cfg.get("buckets", [])

    pb_tiers_mode = pb_cfg.get("tiers_mode", "ratio")
    # 默认 True：PB <= 0（资不抵债）不参与估值打分，杜绝其落入 v<=anchor 拿满分。
    pb_ignore_le_zero = bool(pb_cfg.get("ignore_if_le_zero", True))
    pe_tiers_mode = pe_cfg.get("tiers_mode", "ratio")
    pe_ignore_le_zero = bool(pe_cfg.get("ignore_if_le_zero", True))

    pb_scores = []
    pe_scores = []
    dist_scores = []
    anchor_pb_list = []
    anchor_pe_list = []
    anchor_pb_keys = []
    anchor_pb_sources = []
    anchor_pe_keys = []
    anchor_pe_sources = []

    for _, row in df.iterrows():
        anc_pb, anc_pb_key, anc_pb_src = resolve_industry_anchor_detail(
            row, pb_ind_field, pb_anchors, l2_aliases, pb_anchor_default
        )
        anchor_pb_list.append(to_float(anc_pb))
        anchor_pb_keys.append(anc_pb_key)
        anchor_pb_sources.append(anc_pb_src)
        pb_val_f = to_float(row.get(pb_field))
        pb_scores.append(
            score_anchor_tiers(
                row.get(pb_field) if (pb_val_f is not None and pb_val_f > 0) else None,
                anc_pb,
                pb_cfg.get("tiers", []),
                direction=pb_dir,
                tiers_mode=pb_tiers_mode,
                ignore_if_le_zero=pb_ignore_le_zero,
            )
        )

        anc_pe, anc_pe_key, anc_pe_src = resolve_industry_anchor_detail(
            row, pe_ind_field, pe_anchors, l2_aliases, pe_anchor_default
        )
        anchor_pe_list.append(to_float(anc_pe))
        anchor_pe_keys.append(anc_pe_key)
        anchor_pe_sources.append(anc_pe_src)
        pe_value = to_float(row.get(pe_field))
        # 已知亏损仍占 PE 权重；只有真正缺失/非有限的数据才能参与缺项归一化。
        pe_is_loss = str(row.get("pe_is_loss", "")).strip().lower() in ("true", "1") or (
            pe_value is not None and pe_value <= 0
        )
        pe_scores.append(
            0.0 if pe_is_loss else score_anchor_tiers(
                row.get(pe_field), anc_pe, pe_cfg.get("tiers", []),
                direction=pe_dir,
                tiers_mode=pe_tiers_mode,
                ignore_if_le_zero=pe_ignore_le_zero,
            )
        )

        # 若同表含精确现价 latest 与近 1 年低点 low_252d，用交叉相乘避免浮点除法边界误判
        d_sc = None
        if to_float(row.get("latest")) is not None and to_float(row.get("low_252d")) is not None:
            d_sc = score_rise_from_low_buckets(
                row.get("latest"),
                row.get("low_252d"),
                dist_buckets,
                direction=dist_dir,
            )
        if d_sc is None:
            d_sc = score_buckets(row.get(dist_field), dist_buckets, direction=dist_dir)
        dist_scores.append(d_sc)

    df["pb_score"] = pb_scores
    df["pe_score"] = pe_scores
    df["dist_score"] = dist_scores
    df["anchor_pb"] = anchor_pb_list
    df["anchor_pe"] = anchor_pe_list
    df["anchor_pb_key"] = anchor_pb_keys
    df["anchor_pb_source"] = anchor_pb_sources
    df["anchor_pe_key"] = anchor_pe_keys
    df["anchor_pe_source"] = anchor_pe_sources

    # 加权总分（统一复用 compute_weighted_score；保留未舍入 exact 供 min_score 边界判定和排序）
    total_scores_exact = [
        compute_weighted_score(
            {
                "pb": row["pb_score"],
                "pe_ttm": row["pe_score"],
                "distance_from_1y_low": row["dist_score"],
            },
            weights,
            round_digits=None,
        )
        for _, row in df.iterrows()
    ]
    df["total_score_exact"] = total_scores_exact
    df["total_score"] = [
        round(float(v), 2) if v is not None else None for v in total_scores_exact
    ]

    # ========== 3. 负面条件 & 重大事件（优先 user_data.db.risk_flags，再回退 CSV；支持字段级补充重大事项文本） ==========
    negatives_cfg = cfg.get("negatives") or {}
    treat_missing_as_pass = bool(negatives_cfg.get("treat_missing_as_pass", True))

    # 收集全部配置的 risk / 公告 CSV 文件路径（按各自配置逐文件加载，绝不被先找到的 CSV 遮住独立公告 CSV）
    neg_file_set: List[str] = []
    for key, rule in negatives_cfg.items():
        if key == "treat_missing_as_pass":
            continue
        if isinstance(rule, dict) and "source_file" in rule:
            sf = str(rule["source_file"]).strip()
            if sf and sf not in neg_file_set:
                neg_file_set.append(sf)
    major_cfg = cfg.get("major_events") or {}
    major_file_list: List[str] = []
    if isinstance(major_cfg, dict) and "source_file" in major_cfg:
        sf = str(major_cfg["source_file"]).strip()
        if sf:
            major_file_list.append(sf)
    risk_file_set: List[str] = list(dict.fromkeys([*neg_file_set, *major_file_list]))
    text_supp_files: List[str] = list(dict.fromkeys([*major_file_list, *neg_file_set]))

    def _resolve_existing_csvs(file_names: List[str]) -> List[Path]:
        found: List[Path] = []
        seen_resolved: set[str] = set()
        for rf_name in file_names:
            for cand in (cfg_dir / rf_name, Path(project_root) / rf_name):
                if cand.exists():
                    rk = str(cand.resolve())
                    if rk not in seen_resolved:
                        seen_resolved.add(rk)
                        found.append(cand)
                    break
        return found

    risk_df = None
    risk_source = "none"
    # 1) 优先只读查询 user_data.db 的 risk_flags 表（与 scoring.yaml 注释声明一致）
    db_risk = _load_risk_flags_from_db(user_db_path)
    if db_risk is not None and not db_risk.empty:
        print(f"从 user_data.db.risk_flags 加载风险数据：{len(db_risk)} 条")
        risk_df = db_risk
        risk_source = "risk_flags"

    # 2) DB 缺失或为空时回退合并全部配置的 CSV 风险文件（按字段合并，避免独立公告文件被遮住）
    if risk_df is None and risk_file_set:
        csv_paths = _resolve_existing_csvs(risk_file_set)
        if csv_paths:
            merged_csv: Optional[pd.DataFrame] = None
            loaded_names: List[str] = []
            for rp in csv_paths:
                try:
                    part = pd.read_csv(str(rp), dtype=str)
                except Exception as e:
                    print(f"⚠ 读取 CSV 风险文件 {rp} 失败（跳过）: {e}")
                    continue
                if "ts_code" not in part.columns:
                    continue
                part["ts_code"] = part["ts_code"].astype(str)
                part = part.drop_duplicates(subset=["ts_code"], keep="last")
                loaded_names.append(rp.name)
                if merged_csv is None:
                    merged_csv = part
                else:
                    merged_csv = merged_csv.merge(part, on="ts_code", how="outer", suffixes=("", "_extra"))
                    for col in list(merged_csv.columns):
                        if col.endswith("_extra"):
                            base_col = col[:-6]
                            cur_s = merged_csv[base_col].fillna("").astype(str).str.strip()
                            ext_s = merged_csv[col].fillna("").astype(str).str.strip()
                            merged_csv[base_col] = cur_s.where(cur_s != "", ext_s)
                            merged_csv = merged_csv.drop(columns=[col])
            if merged_csv is not None:
                print(f"回退加载 CSV 风险数据：{', '.join(loaded_names)}")
                risk_df = merged_csv
                risk_source = f"csv:{','.join(loaded_names)}"
        if risk_df is None:
            print(f"警告：未找到风险数据（risk_flags 为空且缺失 {risk_file_set[0]}），"
                  f"treat_missing_as_pass={treat_missing_as_pass}")

    if risk_df is not None:
        df = df.merge(risk_df, on="ts_code", how="left", suffixes=("", "_risk"))

    # 3) 当 DB 为主风险源时，从全部配置的公告/风险 CSV 按标的、按字段直接向全市场 df 补充缺失的重大事项文本，
    #    绝不覆盖 DB 风险标记或财务比例，且即使标的尚未写入 risk_flags 表也能命中独立公告 CSV 关键词。
    if risk_source == "risk_flags" and text_supp_files:
        text_field_order = list(dict.fromkeys([
            *(major_cfg.get("text_fields") or []),
            "major_event_text",
            "major_event_desc",
            "event_desc",
            "risk_notes",
            "notes",
            "remarks",
        ]))
        for csv_supp_path in _resolve_existing_csvs(text_supp_files):
            try:
                csv_supp = pd.read_csv(str(csv_supp_path), dtype=str)
                if "ts_code" not in csv_supp.columns:
                    continue
                csv_supp["ts_code"] = csv_supp["ts_code"].astype(str)
                text_candidates = [c for c in text_field_order if c in csv_supp.columns]
                if not text_candidates:
                    continue
                supp_sub = csv_supp[["ts_code", *text_candidates]].drop_duplicates(subset=["ts_code"], keep="last")
                df = df.merge(supp_sub, on="ts_code", how="left", suffixes=("", "_csvsupp"))
                for tc in text_candidates:
                    csv_col = f"{tc}_csvsupp"
                    if csv_col in df.columns:
                        cur_s = df[tc].fillna("").astype(str).str.strip()
                        csv_s = df[csv_col].fillna("").astype(str).str.strip()
                        df[tc] = cur_s.where(cur_s != "", csv_s)
                        df = df.drop(columns=[csv_col])
            except Exception as e:
                print(f"⚠ 补充读取 CSV 重大事项文本 {csv_supp_path} 失败（忽略）: {e}")

    df["pass_negatives"] = True
    df["negative_reasons"] = ""

    # 1) 负债率 < 行业中位数
    debt_rule = negatives_cfg.get("debt_ratio")
    if isinstance(debt_rule, dict) and "field_pct" in debt_rule and "by_industry_field" in debt_rule:
        if risk_df is not None:
            field_pct = debt_rule["field_pct"]
            ind_field = debt_rule["by_industry_field"]
            cond = debt_rule.get("condition", "below_industry_median")
            if field_pct in df.columns and ind_field in df.columns and cond == "below_industry_median":
                tmp = df[[ind_field, field_pct]].copy()
                tmp[field_pct] = tmp[field_pct].map(to_float)
                med = tmp.groupby(ind_field)[field_pct].median().rename("debt_median")
                df = df.merge(med, left_on=ind_field, right_index=True, how="left")
                val_num = df[field_pct].map(to_float)
                mask_fail = (
                    (val_num > df["debt_median"])
                    & val_num.notna()
                    & df["debt_median"].notna()
                )
                df.loc[mask_fail, "pass_negatives"] = False
                df.loc[mask_fail, "negative_reasons"] = (
                    df.loc[mask_fail, "negative_reasons"].astype(str) + "; debt_ratio>industry_median"
                )
                # 行级缺失一致性：未匹配到风险记录或数值为 NaN/Inf 时不得静默放行
                if not treat_missing_as_pass:
                    mask_missing = val_num.isna() & ~mask_fail
                    df.loc[mask_missing, "pass_negatives"] = False
                    df.loc[mask_missing, "negative_reasons"] = (
                        df.loc[mask_missing, "negative_reasons"].astype(str) + "; missing_risk_debt_ratio"
                    )
        else:
            if not treat_missing_as_pass:
                df["pass_negatives"] = False
                df["negative_reasons"] = df["negative_reasons"].astype(str) + "; missing_risk_debt_ratio"

    # 2) 商誉+无形资产占比
    goodwill_rule = negatives_cfg.get("goodwill_intangibles")
    if isinstance(goodwill_rule, dict) and "field_pct" in goodwill_rule and "max_pct" in goodwill_rule:
        field_pct = goodwill_rule["field_pct"]
        max_pct = float(goodwill_rule["max_pct"])
        if risk_df is not None and field_pct in df.columns:
            val = df[field_pct].map(to_float)
            mask_fail = val > max_pct
            df.loc[mask_fail, "pass_negatives"] = False
            df.loc[mask_fail, "negative_reasons"] = (
                df.loc[mask_fail, "negative_reasons"].astype(str) + "; goodwill_intangibles_too_high"
            )
            if not treat_missing_as_pass:
                mask_missing = val.isna() & ~mask_fail
                df.loc[mask_missing, "pass_negatives"] = False
                df.loc[mask_missing, "negative_reasons"] = (
                    df.loc[mask_missing, "negative_reasons"].astype(str) + "; missing_goodwill_intangibles"
                )
        else:
            if not treat_missing_as_pass:
                df["pass_negatives"] = False
                df["negative_reasons"] = df["negative_reasons"].astype(str) + "; missing_goodwill_intangibles"

    # 3) 控股股东质押比例
    pledge_rule = negatives_cfg.get("controller_pledge")
    if isinstance(pledge_rule, dict) and "field_pct" in pledge_rule and "max_pct" in pledge_rule:
        field_pct = pledge_rule["field_pct"]
        max_pct = float(pledge_rule["max_pct"])
        if risk_df is not None and field_pct in df.columns:
            val = df[field_pct].map(to_float)
            mask_fail = val > max_pct
            df.loc[mask_fail, "pass_negatives"] = False
            df.loc[mask_fail, "negative_reasons"] = (
                df.loc[mask_fail, "negative_reasons"].astype(str) + "; controller_pledge_too_high"
            )
            if not treat_missing_as_pass:
                mask_missing = val.isna() & ~mask_fail
                df.loc[mask_missing, "pass_negatives"] = False
                df.loc[mask_missing, "negative_reasons"] = (
                    df.loc[mask_missing, "negative_reasons"].astype(str) + "; missing_controller_pledge"
                )
        else:
            if not treat_missing_as_pass:
                df["pass_negatives"] = False
                df["negative_reasons"] = df["negative_reasons"].astype(str) + "; missing_controller_pledge"

    # ========== 4. 重大事件 / ST / 退市 / 关键词 ==========
    df["has_major_event"] = False
    df["major_event_reasons"] = ""

    excl_cfg = cfg.get("exclusions") or {}
    if excl_cfg.get("exclude_if_st_in_name", True) and "name" in df.columns:
        mask_st = df["name"].apply(is_st_name)
        df.loc[mask_st, "has_major_event"] = True
        df.loc[mask_st, "major_event_reasons"] = (
            df.loc[mask_st, "major_event_reasons"].astype(str) + "; name_contains_ST_or_退市"
        )

    if isinstance(major_cfg, dict):
        if risk_df is not None:
            st_field = major_cfg.get("st_flag_field")
            major_field = major_cfg.get("major_flag_field")
            if st_field and st_field in df.columns:
                mask = df[st_field].astype(str).isin(["1", "True", "true", "是", "Y", "y"])
                df.loc[mask, "has_major_event"] = True
                df.loc[mask, "major_event_reasons"] = (
                    df.loc[mask, "major_event_reasons"].astype(str) + "; st_flag_from_risk"
                )
            if major_field and major_field in df.columns:
                mask = df[major_field].astype(str).isin(["1", "True", "true", "是", "Y", "y"])
                df.loc[mask, "has_major_event"] = True
                df.loc[mask, "major_event_reasons"] = (
                    df.loc[mask, "major_event_reasons"].astype(str) + "; major_event_flag"
                )

        # 接入 major_events.keywords：扫描重大事项文本列与证券名称，确保设置页关键词真实生效
        major_keywords = [
            str(kw).strip()
            for kw in (major_cfg.get("keywords") or [])
            if str(kw or "").strip()
        ]
        if major_keywords:
            cfg_text_fields = major_cfg.get("text_fields")
            if isinstance(cfg_text_fields, list) and cfg_text_fields:
                candidate_text_cols = [str(c) for c in cfg_text_fields if c in df.columns]
            else:
                candidate_text_cols = [
                    c for c in (
                        "major_event_text",
                        "major_event_desc",
                        "event_desc",
                        "risk_notes",
                        "notes",
                        "remarks",
                        "name",
                    )
                    if c in df.columns
                ]
            if candidate_text_cols:
                combined_text = df[candidate_text_cols].fillna("").astype(str).agg(" ".join, axis=1)
                for kw in major_keywords:
                    mask_kw = combined_text.str.contains(kw, regex=False, na=False)
                    if mask_kw.any():
                        df.loc[mask_kw, "has_major_event"] = True
                        df.loc[mask_kw, "major_event_reasons"] = (
                            df.loc[mask_kw, "major_event_reasons"].astype(str)
                            + f"; major_event_keyword:{kw}"
                        )

    # pass_all_filters = 通过 negatives & 无重大事件 & 硬性剔除
    df["pass_exclusions"] = True
    df["exclusion_reasons"] = ""

    # ========== 4b. 硬性剔除（价格、市值）—— 对齐 score_universe.py ==========
    min_price = float(excl_cfg.get("min_price", 0) or 0)
    min_mkt_cap = float(excl_cfg.get("min_market_cap", 0) or 0)

    if min_price > 0 and "latest" in df.columns:
        price = df["latest"].map(to_float)
        mask = price < min_price
        df.loc[mask, "pass_exclusions"] = False
        df.loc[mask, "exclusion_reasons"] = (
            df.loc[mask, "exclusion_reasons"].astype(str) + f"; price<{min_price}"
        )

    if min_mkt_cap > 0:
        mkt_cols = [c for c in ["market_cap", "total_mv", "cir_mv", "流通市值"] if c in df.columns]
        if mkt_cols:
            col = mkt_cols[0]
            val = df[col].map(to_float)
            mask = val < min_mkt_cap
            df.loc[mask, "pass_exclusions"] = False
            df.loc[mask, "exclusion_reasons"] = (
                df.loc[mask, "exclusion_reasons"].astype(str) + f"; {col}<{min_mkt_cap}"
            )

    df["pass_all_filters"] = df["pass_negatives"] & (~df["has_major_event"]) & df["pass_exclusions"]

    # ========== 5. 筛选候选池 ==========
    # 要求 pb_score 和 pe_score 都不为空，阻断"只有 dist_score 的混合口径"进入优选池
    mask_candidate = (
        df["pass_all_filters"]
        & df["total_score_exact"].notna()
        & (df["total_score_exact"] >= min_score)
        & df["pb_score"].notna()
        & df["pe_score"].notna()
    )
    df_pool = df[mask_candidate].copy()
    if not df_pool.empty:
        def _calc_pb_rel_dec(row):
            d_pb = _to_decimal(row.get(pb_field))
            d_anc = _to_decimal(row.get("anchor_pb"))
            if d_pb is None or d_anc is None or d_pb <= 0 or d_anc <= 0:
                return Decimal("999999")
            digits = max(len(d_pb.as_tuple().digits), len(d_anc.as_tuple().digits), 16)
            with localcontext() as ctx:
                ctx.prec = min(10000, max(64, digits * 2 + 32))
                return d_pb / d_anc

        df_pool["_neg_score_sort"] = -df_pool["total_score_exact"].astype(float)
        df_pool["_pb_rel_sort"] = [_calc_pb_rel_dec(r) for _, r in df_pool.iterrows()]
        df_pool = df_pool.sort_values(
            ["_neg_score_sort", "_pb_rel_sort", "ts_code"],
            ascending=[True, True, True],
            kind="mergesort",
        ).drop(columns=["_neg_score_sort", "_pb_rel_sort"])

    no_val = int((df["pb_score"].isna() | df["pe_score"].isna()).sum())
    no_neg = int((~df["pass_negatives"]).sum())
    no_major = int(df["has_major_event"].sum())
    print(f"风险数据源: {risk_source}")
    print(f"总标的数: {len(df)}")
    print(f"因 PB/PE 缺失被排除: {no_val}")
    print(f"因 negatives 被排除: {no_neg}")
    print(f"因 major_events/ST 被排除: {no_major}")
    print(f"候选数(score≥{min_score} & 通过全部过滤 & PB/PE可用): {len(df_pool)}")

    # ========== 5. 写入 stock_pool 表 ==========
    pool_records = []
    for _, row in df_pool.iterrows():
        pb_val = to_float(row.get(pb_field))
        pe_val = to_float(row.get(pe_field))
        anc_pb = to_float(row.get("anchor_pb"))
        anc_pe = to_float(row.get("anchor_pe"))
        industry = row.get(pb_ind_field) or row.get("tdx_l1", "")
        def _clean_row_str(val):
            if val is None or (isinstance(val, float) and math.isnan(val)):
                return ""
            try:
                if pd.isna(val):
                    return ""
            except (TypeError, ValueError):
                pass
            s = str(val).strip()
            return "" if s.lower() in ("nan", "none") else s

        if "valuation_date" in df_pool.columns:
            val_date = _clean_row_str(row.get("valuation_date"))[:10]
        else:
            val_date = (_clean_row_str(row.get("snapshot_trade_date")) or _clean_row_str(row.get("trade_date")))[:10]
        val_sig = _clean_row_str(row.get("valuation_signature")) or _clean_row_str(row.get("input_signature"))

        pool_records.append({
            "ts_code": row["ts_code"],
            "name": row.get("name", ""),
            "industry": industry,
            "pb": pb_val,
            "pe": pe_val,
            "anchor_pb": anc_pb,
            "anchor_pe": anc_pe,
            "score": row["total_score"],
            "pb_score": row.get("pb_score"),
            "pe_score": row.get("pe_score"),
            "dist_score": row.get("dist_score"),
            "low_252d": to_float(row.get("low_252d")),
            "valuation_date": val_date or None,
            "valuation_signature": val_sig or None,
            "scoring_config_hash": scoring_config_hash,
        })

    # 原池保护：风险数据源整体缺失（无 risk_flags 也无 CSV）且 treat_missing_as_pass=false
    # 导致全市场候选为空时，这是数据缺失而非"真的没有候选"，不得清空库内原有优选池。
    pool_preserved = False
    if os.path.exists(user_db_path):
        if not pool_records and risk_df is None and not treat_missing_as_pass:
            pool_preserved = True
            print("⚠ 风险数据缺失导致候选为空，保留库内原有 stock_pool（不清空、不写入）")
        else:
            conn = sqlite3.connect(user_db_path, timeout=15)
            try:
                c = conn.cursor()

                # 确保 stock_pool 表有扩展列
                for col_name, col_type in (
                    ("anchor_pe", "REAL"),
                    ("pb_score", "REAL"),
                    ("pe_score", "REAL"),
                    ("dist_score", "REAL"),
                    ("low_252d", "REAL"),
                    ("valuation_date", "TEXT"),
                    ("valuation_signature", "TEXT"),
                    ("scoring_config_hash", "TEXT"),
                ):
                    try:
                        c.execute(f"ALTER TABLE stock_pool ADD COLUMN {col_name} {col_type}")
                    except sqlite3.OperationalError:
                        pass

                # 清空旧数据，写入新数据
                c.execute("DELETE FROM stock_pool")
                now_ts = sh_timestamp_str()
                for rec in pool_records:
                    rec["updated_at"] = now_ts
                c.executemany('''
                    INSERT INTO stock_pool (ts_code, name, industry, pb, pe, anchor_pb, anchor_pe, score,
                                            pb_score, pe_score, dist_score, low_252d, valuation_date,
                                            valuation_signature, scoring_config_hash, updated_at)
                    VALUES (:ts_code, :name, :industry, :pb, :pe, :anchor_pb, :anchor_pe, :score,
                            :pb_score, :pe_score, :dist_score, :low_252d, :valuation_date,
                            :valuation_signature, :scoring_config_hash, :updated_at)
                ''', pool_records)

                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            print(f"✅ 已写入 stock_pool 表: {len(pool_records)} 条")

    # ========== 6. 可选：输出 CSV ==========
    if write_csv:
        outputs = cfg.get("outputs") or {}
        scored_file = outputs.get("file_scored", "config/scored_candidates.csv")
        scored_path = os.path.join(os.path.dirname(config_path), os.path.basename(scored_file))
        df_pool.to_csv(scored_path, index=False, encoding="utf-8-sig")
        print(f"CSV 输出: {scored_path}")

    return {
        "total": len(df),
        "candidates": len(df_pool),
        "pool_count": len(pool_records),
        "min_score": min_score,
        "risk_source": risk_source,
        "scoring_config_hash": scoring_config_hash,
        "data": pool_records,
        "pool_preserved": pool_preserved,
    }


# ===================== CLI 入口 =====================

def main():
    parser = argparse.ArgumentParser(description="统一打分入口 — 写入 stock_pool 表")
    parser.add_argument("--config", default=None, help="YAML 配置路径 (默认: config/scoring.yaml)")
    parser.add_argument("--base", default=None, help="base CSV 路径")
    parser.add_argument("--enriched", default=None, help="enriched CSV 路径")
    parser.add_argument("--db", default=None, help="user_data.db 路径")
    parser.add_argument("--min-score", type=float, default=None, help="最低入池分数 (默认读取 YAML outputs.min_total_score)")
    parser.add_argument("--no-csv", action="store_true", help="不输出 CSV")
    args = parser.parse_args()

    result = run_scoring(
        config_path=args.config,
        base_path=args.base,
        enriched_path=args.enriched,
        user_db_path=args.db,
        min_score=args.min_score,
        write_csv=not args.no_csv,
    )

    print(f"\n=== 打分完成 ===")
    print(f"总标的: {result['total']}  |  入池: {result['pool_count']}  |  风险源: {result['risk_source']}")


if __name__ == "__main__":
    main()
