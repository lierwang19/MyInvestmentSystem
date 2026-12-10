# -*- coding: utf-8 -*-
"""行业估值历史中位数与分位预计算服务（仅读 market.db，缓存写入 user_data.db）。

口径说明：
- 行业分类：实时关联 user_data.db 的 stock_industry 表（通达信一级/二级行业）；
- 每日行业估值：取当日行业内所有有效正估值个股（PB > 0、PE_TTM > 0）的截面中位数，
  消除单只极端高估值或微利股对均值的扭曲；
- 历史分位（P20 / P50 / P80）：基于近 3 / 5 / 10 年行业每日中位数序列计算：
  - P20（低估参考线）：历史上仅有 20% 的交易日估值低于此值；
  - P50（历史中位数）：历史上 50% 的交易日低于此值，代表行业长期估值中枢；
  - P80（高估警戒线）：历史上 80% 的交易日低于此值，高于此值通常处于历史高位。
"""
from datetime import datetime
import hashlib
import math
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yaml

from web.backend import database as db_mod
from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT
from web.backend.database import (
    get_db,
    get_market_db,
    get_reference_db,
    get_reference_db_readonly,
    market_db_file_token,
    verify_bound_market_db_connection,
)
from web.backend.time_utils import sh_timestamp_str

VALID_LEVELS = ("l1", "l2")
VALID_WINDOWS = (3, 5, 10, 15, 20)
_REBUILD_LOCK = threading.Lock()
_DEFAULT_GET_DB = get_db
_DEFAULT_GET_MARKET_DB = get_market_db
_CANONICAL_STAMP_CACHE_LOCK = threading.Lock()
_CANONICAL_STAMP_CACHE: Dict[tuple, str] = {}
_CANONICAL_FRESHNESS_CACHE: Dict[tuple, tuple] = {}
_CANONICAL_STAMP_CACHE_MAX = 16


def _market_db_version_token(mconn, *, db_path: Optional[str] = None) -> Optional[tuple]:
    """提取只读 market.db（含 WAL/SHM）的文件变化版本令牌；校验连接绑定内核 fd，热命中零 SQL 查询。"""
    if mconn is None or getattr(mconn, "in_transaction", False):
        return None
    return verify_bound_market_db_connection(mconn, db_path=db_path)


_DEFAULT_VERSION_TOKEN_FN = _market_db_version_token


def _load_scoring_module():
    """惰性导入 scoring.py，复用统一行业锚点解析与别名读取。"""
    try:
        import scoring as scoring_mod
    except ModuleNotFoundError:
        from web.backend.config import resolve_bundled_path
        scoring_dir = resolve_bundled_path("scripts", "scoring")
        if scoring_dir not in sys.path:
            sys.path.append(scoring_dir)
        import scoring as scoring_mod
    return scoring_mod


def _to_finite_positive_series(series: pd.Series) -> pd.Series:
    """将任意序列清洗为有限正浮点（拒绝 NaN / ±Inf / bool / 溢出 / <=0）。"""
    if series.empty:
        return pd.Series(dtype=float, index=series.index)
    if series.dtype.kind in ("f", "i", "u"):
        arr = series.astype(float, copy=False)
        return arr.where(np.isfinite(arr) & (arr > 0), np.nan)

    def _clean(v):
        if v is None or isinstance(v, (bool, np.bool_)):
            return np.nan
        try:
            f = float(v)
        except (ValueError, TypeError, OverflowError):
            return np.nan
        return f if (math.isfinite(f) and f > 0) else np.nan

    return series.map(_clean).astype(float)


def _finite_float_opt(val) -> Optional[float]:
    if val is None or isinstance(val, (bool, np.bool_)):
        return None
    try:
        f = float(val)
    except (ValueError, TypeError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _ensure_tables(conn) -> None:
    """仅由 rebuild_industry_valuation() 写入路径调用；只读查询入口绝不调用。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS industry_valuation_daily (
            trade_date TEXT NOT NULL,
            level TEXT NOT NULL,
            industry TEXT NOT NULL,
            parent_l1 TEXT DEFAULT '',
            pb_median REAL,
            pb_count INTEGER DEFAULT 0,
            pe_median REAL,
            pe_count INTEGER DEFAULT 0,
            PRIMARY KEY (level, industry, trade_date)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ind_val_daily_date
        ON industry_valuation_daily(level, trade_date)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_ind_val_daily_lookup
        ON industry_valuation_daily(level, industry, trade_date)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS industry_valuation_summary (
            level TEXT NOT NULL,
            industry TEXT NOT NULL,
            parent_l1 TEXT DEFAULT '',
            window_years INTEGER NOT NULL,
            asof_date TEXT NOT NULL,
            sample_days INTEGER DEFAULT 0,
            stock_count INTEGER DEFAULT 0,
            pb_current REAL,
            pb_p0 REAL,
            pb_p10 REAL,
            pb_p20 REAL,
            pb_p50 REAL,
            pb_p80 REAL,
            pb_pct REAL,
            pe_current REAL,
            pe_p0 REAL,
            pe_p10 REAL,
            pe_p20 REAL,
            pe_p50 REAL,
            pe_p80 REAL,
            pe_pct REAL,
            source_stamp TEXT DEFAULT '',
            updated_at TEXT,
            PRIMARY KEY (level, industry, window_years)
        )
        """
    )
    existing_cols = {
        r[1] for r in conn.execute("PRAGMA table_info(industry_valuation_summary)").fetchall()
    }
    for col in ("pb_p0", "pe_p0", "pb_p10", "pe_p10"):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE industry_valuation_summary ADD COLUMN {col} REAL")
    if "source_stamp" not in existing_cols:
        conn.execute("ALTER TABLE industry_valuation_summary ADD COLUMN source_stamp TEXT DEFAULT ''")


def _round_opt(val, digits: int = 3) -> Optional[float]:
    f = _finite_float_opt(val)
    if f is None:
        return None
    return round(f, digits)


def _aggregate_chunk(df: pd.DataFrame, ind_df: pd.DataFrame, l2_to_l1: Dict[str, str]) -> List[pd.DataFrame]:
    """对单批个股估值记录按 (trade_date, l1/l2) 聚合截面中位数（严格过滤非有限值与非正值）。"""
    if df.empty:
        return []
    merged = df.merge(ind_df, on="ts_code", how="inner")
    if merged.empty:
        return []

    merged = merged.assign(
        pb=_to_finite_positive_series(merged["pb"]),
        pe_ttm=_to_finite_positive_series(merged["pe_ttm"]),
    )
    pb_valid = merged[merged["pb"].notna()]
    pe_valid = merged[merged["pe_ttm"].notna()]

    out: List[pd.DataFrame] = []
    for lvl in ("l1", "l2"):
        a = (
            pb_valid.groupby(["trade_date", lvl])["pb"]
            .agg(pb_median="median", pb_count="size")
            if not pb_valid.empty
            else pd.DataFrame(columns=["pb_median", "pb_count"])
        )
        b = (
            pe_valid.groupby(["trade_date", lvl])["pe_ttm"]
            .agg(pe_median="median", pe_count="size")
            if not pe_valid.empty
            else pd.DataFrame(columns=["pe_median", "pe_count"])
        )
        if a.empty and b.empty:
            continue
        if a.empty:
            joined = b.reset_index().rename(columns={lvl: "industry"})
            joined["pb_median"] = np.nan
            joined["pb_count"] = 0
        elif b.empty:
            joined = a.reset_index().rename(columns={lvl: "industry"})
            joined["pe_median"] = np.nan
            joined["pe_count"] = 0
        else:
            joined = a.join(b, how="outer").reset_index().rename(columns={lvl: "industry"})
        joined["pb_count"] = joined["pb_count"].fillna(0).astype(int)
        joined["pe_count"] = joined["pe_count"].fillna(0).astype(int)
        joined["level"] = lvl
        if lvl == "l2":
            joined["parent_l1"] = joined["industry"].map(lambda x: l2_to_l1.get(x, ""))
        else:
            joined["parent_l1"] = joined["industry"]
        out.append(
            joined[
                ["trade_date", "industry", "pb_median", "pb_count", "pe_median", "pe_count", "level", "parent_l1"]
            ]
        )
    return out


def _compute_window_stats(series: pd.Series) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], Optional[float]]:
    """计算窗口内分位线与截至日当前值。

    注意：current 严格取窗口最后一日原始有限正值（不跳过缺失往前借旧值）；若截至日缺失、非有限或 <=0，
    则 current 与 pct 返回 None，而 P0/P10/P20/P50/P80 仍由窗口内全部有效有限正值计算。
    """
    if series.empty:
        return None, None, None, None, None, None, None

    cleaned_all = _to_finite_positive_series(series)
    latest_clean = cleaned_all.iloc[-1]
    cur: Optional[float] = float(latest_clean) if pd.notna(latest_clean) else None

    clean = cleaned_all.dropna()
    if clean.empty:
        return cur, None, None, None, None, None, None

    p0 = float(clean.min())
    p10 = float(clean.quantile(0.10))
    p20 = float(clean.quantile(0.20))
    p50 = float(clean.quantile(0.50))
    p80 = float(clean.quantile(0.80))
    pct = float((clean <= cur).mean() * 100.0) if cur is not None else None
    return cur, p0, p10, p20, p50, p80, pct


def _statutory_effective_date(period_end: str, announce_date: Optional[str]) -> str:
    """财报已知生效日：优先 announce_date，缺失时用法定最晚披露日，杜绝未来函数。"""
    ann = str(announce_date or "").strip()
    if len(ann) >= 10 and ann[:4].isdigit():
        return ann[:10]
    pe = str(period_end or "").strip()
    if len(pe) < 10:
        return ""
    year = int(pe[:4])
    mmdd = pe[5:10]
    if mmdd == "03-31":
        return f"{year:04d}-04-30"
    if mmdd == "06-30":
        return f"{year:04d}-08-31"
    if mmdd == "09-30":
        return f"{year:04d}-10-31"
    if mmdd == "12-31":
        return f"{year + 1:04d}-04-30"
    return pe[:10]


def _build_tdx_financial_panel(fin_df: pd.DataFrame) -> pd.DataFrame:
    """由 tdx_financial_history 构建按披露日生效的 (ts_code, eff_dt, bvps, eps_ttm) 面板。

    严格口径（状态机按披露日单调推进）：
    1. 每个披露事件按“截至该披露日已公开的最新报告期（max period_end）”确定当期状态，
       绝不因上年年报晚于一季报披露而发生报告期倒退；
    2. TTM 净利润仅使用截至该披露日已公开的比较期报告（上年年报、上年同期），杜绝未来函数；
    3. 即使最新报告期的 bvps 与 eps_ttm 均无效（亏损且负净资产），也保留该生效行（置为 None），
       确保 merge_asof 覆盖并终止旧的正估值。
    """
    if fin_df.empty:
        return pd.DataFrame(columns=["ts_code", "eff_dt", "bvps", "eps_ttm"])

    # 按股票分组，按披露生效日推进状态机
    by_code: Dict[str, List[Tuple[str, str, Optional[float], Optional[float], Optional[float]]]] = {}
    for r in fin_df.itertuples(index=False):
        code = str(r.ts_code)
        pe = str(r.period_end)
        eff = _statutory_effective_date(pe, r.announce_date)
        if not eff:
            continue
        bvps_f = _finite_float_opt(r.bvps)
        bvps = bvps_f if (bvps_f is not None and bvps_f > 0) else None
        profit = _finite_float_opt(r.parent_profit)
        shares_f = _finite_float_opt(r.report_shares)
        shares = shares_f if (shares_f is not None and shares_f > 0) else None
        by_code.setdefault(code, []).append((eff, pe, bvps, profit, shares))

    records = []
    for code, events in by_code.items():
        # 按披露日分组，同一披露日可能同时披露多份报告
        events_by_date: Dict[str, List[Tuple[str, Optional[float], Optional[float], Optional[float]]]] = {}
        for eff, pe, bvps, profit, shares in events:
            events_by_date.setdefault(eff, []).append((pe, bvps, profit, shares))

        disclosed: Dict[str, Tuple[Optional[float], Optional[float], Optional[float]]] = {}
        for eff in sorted(events_by_date.keys()):
            for pe, bvps, profit, shares in events_by_date[eff]:
                disclosed[pe] = (bvps, profit, shares)

            # 始终取截至当前披露日已公开的最新报告期，杜绝报告期倒退
            latest_pe = max(disclosed.keys())
            cur_bvps, cur_profit, cur_shares = disclosed[latest_pe]

            eps_ttm = None
            if cur_profit is not None and cur_shares is not None and cur_shares > 0:
                year = int(latest_pe[:4])
                mmdd = latest_pe[5:10]
                if mmdd == "12-31":
                    ttm_p = cur_profit
                else:
                    prev_ar = disclosed.get(f"{year - 1:04d}-12-31")
                    prev_same = disclosed.get(f"{year - 1:04d}-{mmdd}")
                    if prev_ar is not None and prev_same is not None and prev_ar[1] is not None and prev_same[1] is not None:
                        ttm_p = cur_profit + prev_ar[1] - prev_same[1]
                    else:
                        ttm_p = None
                if ttm_p is not None and ttm_p > 0:
                    eps_ttm = ttm_p / cur_shares

            records.append((code, eff, cur_bvps, eps_ttm))

    if not records:
        return pd.DataFrame(columns=["ts_code", "eff_dt", "bvps", "eps_ttm"])

    panel = pd.DataFrame(records, columns=["ts_code", "eff_date", "bvps", "eps_ttm"])
    panel["eff_dt"] = pd.to_datetime(panel["eff_date"])
    return panel[["ts_code", "eff_dt", "bvps", "eps_ttm"]].sort_values("eff_dt").reset_index(drop=True)


def _compute_early_history_chunks(
    mconn,
    ind_df: pd.DataFrame,
    l2_to_l1: Dict[str, str],
    start_year: int = 2006,
    end_year: int = 2014,
) -> List[pd.DataFrame]:
    """用 market_raw_daily（原始未复权收盘价）+ tdx_financial_history 回算 2006~2014 年行业估值中位数。"""
    if start_year > end_year:
        return []
    fin_df = pd.read_sql_query(
        """
        SELECT ts_code, period_end, announce_date, bvps, parent_profit, report_shares
        FROM tdx_financial_history
        WHERE period_end >= ? AND period_end <= ?
        """,
        mconn,
        params=(f"{start_year - 2}-01-01", f"{end_year}-12-31"),
    )
    fin_panel = _build_tdx_financial_panel(fin_df)
    if fin_panel.empty:
        return []

    ind_codes = set(ind_df["ts_code"].tolist())
    fin_panel = fin_panel[fin_panel["ts_code"].isin(ind_codes)].copy()
    if fin_panel.empty:
        return []

    parts: List[pd.DataFrame] = []
    for year in range(start_year, end_year + 1):
        # 严格使用 market_raw_daily 未复权原始收盘价，避免前复权口径失真
        px = pd.read_sql_query(
            "SELECT ts_code, trade_date, close, priority FROM market_raw_daily "
            "WHERE trade_date >= ? AND trade_date < ? AND close > 0",
            mconn,
            params=(f"{year}-01-01", f"{year + 1}-01-01"),
        )
        if px.empty:
            continue
        px = px[px["ts_code"].isin(ind_codes)].copy()
        if px.empty:
            continue
        # 同一标的同一交易日多源时按 priority 降序保留唯一原始价
        px = px.sort_values(["trade_date", "ts_code", "priority"], ascending=[True, True, False]).drop_duplicates(
            subset=["trade_date", "ts_code"], keep="first"
        )
        px["trade_dt"] = pd.to_datetime(px["trade_date"])
        px = px.sort_values("trade_dt")

        merged = pd.merge_asof(
            px[["ts_code", "trade_date", "trade_dt", "close"]],
            fin_panel,
            left_on="trade_dt",
            right_on="eff_dt",
            by="ts_code",
            direction="backward",
        )
        merged["pb"] = merged["close"] / merged["bvps"]
        merged.loc[merged["bvps"].isna() | (merged["bvps"] <= 0), "pb"] = None
        merged["pe_ttm"] = merged["close"] / merged["eps_ttm"]
        merged.loc[merged["eps_ttm"].isna() | (merged["eps_ttm"] <= 0), "pe_ttm"] = None
        parts.extend(_aggregate_chunk(merged[["ts_code", "trade_date", "pb", "pe_ttm"]], ind_df, l2_to_l1))
    return parts


def _open_user_db_readonly():
    """以只读方式读取 user_data.db（测试若 monkeypatch get_db 则遵循 patch）。"""
    from contextlib import nullcontext
    if get_db is not _DEFAULT_GET_DB:
        return get_db()
    from web.backend import database as db_mod
    db_path = db_mod.DB_PATH
    if not db_path or not os.path.exists(db_path):
        return nullcontext(None)
    from web.backend.services import production_market
    return production_market.connect_readonly(db_path)


def _resolve_canonical_context(mconn) -> Tuple[bool, Optional[str], Optional[str]]:
    """判断当前是否处于正式 canonical 估值模式，并锁定正式交易日与缺失原因。

    返回 (canonical_enabled, official_day, error_reason)：
    - 先读取 production_market.policy() 锁定正式模式，绝不因缺表静默降级为非正式模式。
    """
    try:
        from web.backend.services import production_market
        pol = production_market.policy()
    except Exception:
        return True, None, "production_policy_unavailable"

    if not (pol.get("enabled") and pol.get("canonical_valuation")):
        return False, None, None

    try:
        day = production_market.as_of_day(pol)
    except Exception:
        day = None

    try:
        tables = {
            r[0]
            for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    except Exception:
        return True, day, "market_db_check_failed"

    required = {"market_valuation", "market_raw_daily", "records", "imports", "market_metadata"}
    if not required.issubset(tables):
        return True, day, "canonical_tables_missing"
    mv_cols = {
        r[1] for r in mconn.execute("PRAGMA table_info(market_valuation)").fetchall()
    }
    if "input_signature" not in mv_cols:
        return True, day, "canonical_tables_missing"
    if not day:
        return True, None, "missing_official_trade_date"
    return True, day, None


def _compute_canonical_source_stamp(
    mconn,
    day: str,
    *,
    db_path: Optional[str] = None,
) -> str:
    """计算正式交易日 canonical 估值输入与产出的只读版本摘要。

    覆盖 valuation_data.snapshot() 与 valuation_verification.load() 的全部 10 项输入
    （日线价格、财报/公司行为/每日记录、imports 包、market_metadata 回执、股本观测、
    报价参考、校验证据及当日 market_valuation 行）；先判定文件版本令牌缓存，热读零 SQL 查询。
    """
    if not day or mconn is None:
        return ""
    from web.backend.services import valuation_data

    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    ver_fn = _market_db_version_token
    ver_tok = ver_fn(mconn) if ver_fn is not _DEFAULT_VERSION_TOKEN_FN else ver_fn(mconn, db_path=db_path)
    cache_key = (ver_tok, str(day), today_sh) if ver_tok is not None else None
    if cache_key is not None:
        with _CANONICAL_STAMP_CACHE_LOCK:
            cached_digest = _CANONICAL_STAMP_CACHE.get(cache_key)
        if cached_digest:
            return cached_digest

    tables = {
        r[0]
        for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    try:
        basis_day = valuation_data.financial_as_of(mconn, day)
    except Exception:
        basis_day = day

    h = hashlib.sha256()
    h.update(f"v={valuation_data.MODEL_VERSION}|day={day}|basis={basis_day}|".encode("utf-8"))

    def _table_cols(tbl: str) -> List[str]:
        return sorted(str(r[1]) for r in mconn.execute(f'PRAGMA table_info("{tbl}")').fetchall())

    def _quote_cols(cols: List[str]) -> str:
        return ", ".join(f'"{c}"' for c in cols)

    if "market_raw_daily" in tables:
        raw_cols = _table_cols("market_raw_daily")
        if raw_cols:
            order_sql = ' ORDER BY "ts_code"' if "ts_code" in raw_cols else f" ORDER BY {_quote_cols(raw_cols)}"
            h.update(f"|raw:{','.join(raw_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(raw_cols)} FROM "market_raw_daily" WHERE "trade_date" = ?{order_sql}',
                (day,),
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

    if "market_valuation" in tables:
        mv_cols = _table_cols("market_valuation")
        if mv_cols:
            order_sql = ' ORDER BY "ts_code"' if "ts_code" in mv_cols else f" ORDER BY {_quote_cols(mv_cols)}"
            h.update(f"|mv:{','.join(mv_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(mv_cols)} FROM "market_valuation" WHERE "trade_date" = ?{order_sql}',
                (day,),
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

    if "imports" in tables:
        imp_cols = _table_cols("imports")
        if imp_cols:
            order_cols = [c for c in ("source", "source_key") if c in imp_cols] or imp_cols
            where_sql = ' WHERE "source" IN (\'financial\', \'gbbq\')' if "source" in imp_cols else ""
            h.update(f"|imp:{','.join(imp_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(imp_cols)} FROM "imports"{where_sql} ORDER BY {_quote_cols(order_cols)}'
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

    if "market_metadata" in tables:
        meta_cols = _table_cols("market_metadata")
        if meta_cols:
            order_sql = ' ORDER BY "key"' if "key" in meta_cols else f" ORDER BY {_quote_cols(meta_cols)}"
            h.update(f"|meta:{','.join(meta_cols)}|".encode("utf-8"))
            for r in mconn.execute(f'SELECT {_quote_cols(meta_cols)} FROM "market_metadata"{order_sql}'):
                h.update(repr(tuple(r)).encode("utf-8"))

    if "records" in tables:
        # 缓存未命中时按 PRAGMA table_info 全列摘要 financial / gbbq / daily，与 valuation_data.snapshot() 完全同源；
        # 当存在 PRIMARY KEY(source, source_key, record_key) 时直接按主键列排序以利用主键索引，避免 payload 临时 B 树。
        rec_cols = _table_cols("records")
        if rec_cols:
            rec_has_pk = False
            try:
                for idx_info in mconn.execute('PRAGMA index_list("records")').fetchall():
                    is_unique = idx_info[2] if len(idx_info) >= 3 else 0
                    if is_unique:
                        idx_name = str(idx_info[1]).replace('"', '""')
                        idx_cols = [str(ic[2]) for ic in mconn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()]
                        if idx_cols == ["source", "source_key", "record_key"]:
                            rec_has_pk = True
                            break
            except Exception:
                rec_has_pk = False
            rec_order_sql = '"source", "source_key", "record_key"' if rec_has_pk else _quote_cols(rec_cols)

            where_eff = ' AND "effective_date" <= ?' if "effective_date" in rec_cols else ""
            params_eff = (basis_day,) if where_eff else ()
            h.update(f"|fin:{','.join(rec_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(rec_cols)} FROM "records" WHERE "source" = \'financial\'{where_eff} ORDER BY {rec_order_sql}',
                params_eff,
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

            h.update(f"|gbbq:{','.join(rec_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(rec_cols)} FROM "records" WHERE "source" = \'gbbq\'{where_eff} ORDER BY {rec_order_sql}',
                params_eff,
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

            if "source_key" in rec_cols:
                h.update(f"|daily_rec:{','.join(rec_cols)}|".encode("utf-8"))
                for r in mconn.execute(
                    f'SELECT {_quote_cols(rec_cols)} FROM "records" WHERE "source" = \'daily\' AND "source_key" = ? ORDER BY {rec_order_sql}',
                    (str(day).replace("-", ""),),
                ):
                    h.update(repr(tuple(r)).encode("utf-8"))

    if "market_capital_observation" in tables:
        cap_cols = _table_cols("market_capital_observation")
        if cap_cols:
            order_sql = ' ORDER BY "ts_code"' if "ts_code" in cap_cols else f" ORDER BY {_quote_cols(cap_cols)}"
            where_sql = ' WHERE "trade_date" = ?' if "trade_date" in cap_cols else ""
            params_cap = (day,) if where_sql else ()
            h.update(f"|cap:{','.join(cap_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(cap_cols)} FROM "market_capital_observation"{where_sql}{order_sql}',
                params_cap,
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

    if "valuation_quote_reference" in tables:
        vqr_cols = _table_cols("valuation_quote_reference")
        if vqr_cols:
            order_sql = ' ORDER BY "ts_code"' if "ts_code" in vqr_cols else f" ORDER BY {_quote_cols(vqr_cols)}"
            where_sql = ' WHERE "trade_date" = ?' if "trade_date" in vqr_cols else ""
            params_vqr = (day,) if where_sql else ()
            h.update(f"|vqr:{','.join(vqr_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(vqr_cols)} FROM "valuation_quote_reference"{where_sql}{order_sql}',
                params_vqr,
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

    if "market_valuation_evidence" in tables:
        ev_cols = _table_cols("market_valuation_evidence")
        if ev_cols:
            order_cols = [c for c in ("ts_code", "kind", "provider") if c in ev_cols] or ev_cols
            h.update(f"|ev:{','.join(ev_cols)}|".encode("utf-8"))
            for r in mconn.execute(
                f'SELECT {_quote_cols(ev_cols)} FROM "market_valuation_evidence" ORDER BY {_quote_cols(order_cols)}'
            ):
                h.update(repr(tuple(r)).encode("utf-8"))

    digest = h.hexdigest()[:32]
    if cache_key is not None and not getattr(mconn, "in_transaction", False):
        ver_fn = _market_db_version_token
        ver_after = ver_fn(mconn) if ver_fn is not _DEFAULT_VERSION_TOKEN_FN else ver_fn(mconn, db_path=db_path)
        if ver_after == ver_tok:
            with _CANONICAL_STAMP_CACHE_LOCK:
                if len(_CANONICAL_STAMP_CACHE) >= _CANONICAL_STAMP_CACHE_MAX:
                    _CANONICAL_STAMP_CACHE.pop(next(iter(_CANONICAL_STAMP_CACHE)))
                _CANONICAL_STAMP_CACHE[cache_key] = digest
    return digest


def _eval_freshness_state(
    canonical_mode: bool,
    expected_day: Optional[str],
    ctx_err: Optional[str],
    live_stamp: str,
    cached_asof_date: str,
    cached_source_stamp: str,
) -> dict:
    if not canonical_mode:
        return {
            "canonical_active": False,
            "expected_asof_date": None,
            "asof_stale": False,
            "stale_reason": None,
            "live_source_stamp": "",
        }
    out = {
        "canonical_active": True,
        "expected_asof_date": expected_day,
        "asof_stale": False,
        "stale_reason": None,
        "live_source_stamp": live_stamp or "",
    }
    if ctx_err:
        out["asof_stale"] = True
        out["stale_reason"] = ctx_err
        return out
    if not expected_day:
        out["asof_stale"] = True
        out["stale_reason"] = "missing_official_trade_date"
        return out
    if str(cached_asof_date or "") != str(expected_day):
        out["asof_stale"] = True
        out["stale_reason"] = "asof_date_changed"
        return out
    if not str(cached_source_stamp or "").strip():
        out["asof_stale"] = True
        out["stale_reason"] = "missing_source_stamp"
        return out
    if str(cached_source_stamp).strip() != str(live_stamp or "").strip():
        out["asof_stale"] = True
        out["stale_reason"] = "source_signature_changed"
    return out


def _check_canonical_cache_freshness(cached_asof_date: str, cached_source_stamp: str) -> dict:
    """只读检查行业估值缓存是否与当前正式交易日及 canonical 输入摘要一致；同一文件版本热命中零开库与零 SQL。"""
    result = {
        "canonical_active": False,
        "expected_asof_date": None,
        "asof_stale": False,
        "stale_reason": None,
        "live_source_stamp": "",
    }
    try:
        from web.backend.services import production_market
        pol = production_market.policy()
    except Exception:
        return {
            "canonical_active": True,
            "expected_asof_date": None,
            "asof_stale": True,
            "stale_reason": "production_policy_unavailable",
            "live_source_stamp": "",
        }
    if not (pol.get("enabled") and pol.get("canonical_valuation")):
        return result

    try:
        policy_day = production_market.as_of_day(pol)
    except Exception:
        policy_day = None
    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    ver_fn = _market_db_version_token

    def _lookup_fresh_cache(ver_tok_val: Optional[tuple]) -> Optional[tuple]:
        if ver_tok_val is None or not policy_day:
            return None
        with _CANONICAL_STAMP_CACHE_LOCK:
            cached_fresh = _CANONICAL_FRESHNESS_CACHE.get((ver_tok_val, str(policy_day), today_sh))
            if cached_fresh is None:
                return None
            c_mode, c_day, c_err, c_stamp = cached_fresh
            if c_mode and not c_err and c_day:
                if not c_stamp or _CANONICAL_STAMP_CACHE.get((ver_tok_val, str(c_day), today_sh)) != c_stamp:
                    return None
        return cached_fresh

    if (
        get_market_db is _DEFAULT_GET_MARKET_DB
        and db_mod.get_market_db is _DEFAULT_GET_MARKET_DB
        and ver_fn is _DEFAULT_VERSION_TOKEN_FN
        and policy_day
    ):
        file_tok = market_db_file_token(db_mod.MARKET_DB_PATH)
        if file_tok is not None:
            hot_entry = _lookup_fresh_cache(file_tok + (0,))
            if hot_entry is not None:
                return _eval_freshness_state(*hot_entry, cached_asof_date, cached_source_stamp)

    try:
        with get_market_db() as mconn:
            if mconn is None:
                return {
                    "canonical_active": True,
                    "expected_asof_date": None,
                    "asof_stale": True,
                    "stale_reason": "market_db_unavailable",
                    "live_source_stamp": "",
                }
            known_db_path = db_mod.MARKET_DB_PATH if (get_market_db is _DEFAULT_GET_MARKET_DB) else None
            ver_tok = ver_fn(mconn) if ver_fn is not _DEFAULT_VERSION_TOKEN_FN else ver_fn(mconn, db_path=known_db_path)
            hot_conn_entry = _lookup_fresh_cache(ver_tok)
            if hot_conn_entry is not None:
                return _eval_freshness_state(*hot_conn_entry, cached_asof_date, cached_source_stamp)

            canonical_mode, expected_day, ctx_err = _resolve_canonical_context(mconn)
            live_stamp = ""
            if (
                canonical_mode
                and not ctx_err
                and expected_day
                and str(cached_asof_date or "") == str(expected_day)
                and str(cached_source_stamp or "").strip()
            ):
                live_stamp = _compute_canonical_source_stamp(mconn, expected_day, db_path=known_db_path)

            can_cache = (
                ver_tok is not None
                and bool(policy_day)
                and not getattr(mconn, "in_transaction", False)
                and ((not canonical_mode) or bool(ctx_err) or (bool(expected_day) and bool(live_stamp)))
            )
            if can_cache:
                ver_after = ver_fn(mconn) if ver_fn is not _DEFAULT_VERSION_TOKEN_FN else ver_fn(mconn, db_path=known_db_path)
                if ver_after == ver_tok:
                    with _CANONICAL_STAMP_CACHE_LOCK:
                        if len(_CANONICAL_FRESHNESS_CACHE) >= _CANONICAL_STAMP_CACHE_MAX:
                            _CANONICAL_FRESHNESS_CACHE.pop(next(iter(_CANONICAL_FRESHNESS_CACHE)))
                        _CANONICAL_FRESHNESS_CACHE[(ver_tok, str(policy_day), today_sh)] = (
                            canonical_mode,
                            expected_day,
                            ctx_err,
                            live_stamp,
                        )
            return _eval_freshness_state(
                canonical_mode,
                expected_day,
                ctx_err,
                live_stamp,
                cached_asof_date,
                cached_source_stamp,
            )
    except Exception:
        return {
            "canonical_active": True,
            "expected_asof_date": None,
            "asof_stale": True,
            "stale_reason": "market_db_check_failed",
            "live_source_stamp": "",
        }


def _coalesce_stock_valuations(dv_df: pd.DataFrame, mv_df: pd.DataFrame) -> pd.DataFrame:
    """按 (ts_code, trade_date) 逐标的、逐因子合并 daily_valuation 与已验证 market_valuation。

    仅在对应 (ts_code, trade_date) 上用 verified 的 mv.pb / mv.pe_ttm 覆盖 dv，
    绝不因某日部分标的出现 market_valuation 而整日丢弃其他行业或另一因子的同日数据。
    """
    cols = ["ts_code", "trade_date", "pb", "pe_ttm"]
    dv_clean = dv_df[cols].copy() if not dv_df.empty else pd.DataFrame(columns=cols)
    mv_clean = mv_df[cols].copy() if not mv_df.empty else pd.DataFrame(columns=cols)

    if not dv_clean.empty:
        dv_clean["pb"] = _to_finite_positive_series(dv_clean["pb"])
        dv_clean["pe_ttm"] = _to_finite_positive_series(dv_clean["pe_ttm"])
        dv_clean = dv_clean.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")
    if not mv_clean.empty:
        mv_clean["pb"] = _to_finite_positive_series(mv_clean["pb"])
        mv_clean["pe_ttm"] = _to_finite_positive_series(mv_clean["pe_ttm"])
        mv_clean = mv_clean.drop_duplicates(subset=["ts_code", "trade_date"], keep="last")

    if mv_clean.empty:
        return dv_clean
    if dv_clean.empty:
        return mv_clean

    merged = dv_clean.merge(
        mv_clean,
        on=["ts_code", "trade_date"],
        how="outer",
        suffixes=("_dv", "_mv"),
    )
    merged["pb"] = merged["pb_mv"].combine_first(merged["pb_dv"])
    merged["pe_ttm"] = merged["pe_ttm_mv"].combine_first(merged["pe_ttm_dv"])
    return merged[cols]


def _record_daily_coverage(
    coverage_by_date: Dict[str, dict],
    df: pd.DataFrame,
    ind_codes: set,
    source: str,
) -> None:
    """统计每日有效 PB/PE 覆盖标的数与来源。"""
    if df.empty:
        return
    sub = df[df["ts_code"].isin(ind_codes)]
    if sub.empty:
        return
    pb_ok = _to_finite_positive_series(sub["pb"]).notna()
    pe_ok = _to_finite_positive_series(sub["pe_ttm"]).notna()
    tmp = pd.DataFrame({
        "trade_date": sub["trade_date"].astype(str),
        "pb_ok": pb_ok.astype(int),
        "pe_ok": pe_ok.astype(int),
    })
    agg = tmp.groupby("trade_date", sort=False).agg(
        pb_stocks=("pb_ok", "sum"),
        pe_stocks=("pe_ok", "sum"),
    )
    total_n = max(len(ind_codes), 1)
    for dt, row in agg.iterrows():
        dt_s = str(dt)
        pb_n = int(row["pb_stocks"])
        pe_n = int(row["pe_stocks"])
        existing = coverage_by_date.get(dt_s)
        if existing is None:
            coverage_by_date[dt_s] = {
                "trade_date": dt_s,
                "source": source,
                "pb_stocks": pb_n,
                "pe_stocks": pe_n,
                "pb_coverage_pct": round(pb_n / total_n * 100.0, 2),
                "pe_coverage_pct": round(pe_n / total_n * 100.0, 2),
            }
        else:
            existing["source"] = source
            existing["pb_stocks"] = pb_n
            existing["pe_stocks"] = pe_n
            existing["pb_coverage_pct"] = round(pb_n / total_n * 100.0, 2)
            existing["pe_coverage_pct"] = round(pe_n / total_n * 100.0, 2)


def rebuild_industry_valuation(start_year: int = 2006) -> dict:
    """全量重算一/二级行业历史每日估值中位数及 3/5/10/15/20 年分位汇总。"""
    if not _REBUILD_LOCK.acquire(blocking=False):
        raise RuntimeError("行业估值统计正在刷新中，请稍候再试")

    t0 = time.time()
    try:
        # 1. 只读读取最新行业分类（绝不往 user_data.db 建表）
        with _open_user_db_readonly() as uconn:
            if uconn is None:
                raise RuntimeError("user_data.db 不存在，请先初始化数据库并同步行业分类")
            ind_rows = uconn.execute(
                "SELECT ts_code, tdx_l1, tdx_l2 FROM stock_industry "
                "WHERE tdx_l1 != '' AND tdx_l2 != ''"
            ).fetchall()

        if not ind_rows:
            raise RuntimeError("stock_industry 表为空，请先同步行业分类数据")

        ind_df = pd.DataFrame(
            [(r["ts_code"], r["tdx_l1"], r["tdx_l2"]) for r in ind_rows],
            columns=["ts_code", "l1", "l2"],
        )
        all_ind_codes = ind_df["ts_code"].astype(str).tolist()
        ind_code_set = set(all_ind_codes)
        l2_to_l1: Dict[str, str] = (
            ind_df.drop_duplicates("l2").set_index("l2")["l1"].to_dict()
        )

        # 2. 只读扫描 market.db：
        #    - 2006~2014 回算；
        #    - 历史日按 (ts_code, trade_date) 逐标的逐因子合并 daily_valuation 与 market_valuation；
        #    - 正式 canonical 模式下锁定 formal as_of_day 并逐标的校验 input_signature，
        #      未通过签名校验或截至日缺失时绝不静默回退旧日或旧表。
        parts: List[pd.DataFrame] = []
        coverage_by_date: Dict[str, dict] = {}
        canonical_mode = False
        canonical_day: Optional[str] = None
        canonical_verified_count = 0
        canonical_source_stamp = ""

        with get_market_db() as mconn:
            if mconn is None:
                raise RuntimeError("market.db 不存在，无法计算行业估值")

            mconn.row_factory = sqlite3.Row
            tables = {
                r[0]
                for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            canonical_mode, canonical_day, canonical_err = _resolve_canonical_context(mconn)
            if canonical_mode and canonical_err:
                raise RuntimeError(f"正式估值模式不可用（{canonical_err}），拒绝静默降级重算行业估值")

            # 2a. 2006~2014 年基于未复权日线 + 通达信财报按披露日回算（不修改 market.db）
            if (
                start_year <= 2014
                and "tdx_financial_history" in tables
                and "market_raw_daily" in tables
            ):
                early_parts = _compute_early_history_chunks(
                    mconn, ind_df, l2_to_l1, start_year=start_year, end_year=2014
                )
                parts.extend(early_parts)
                for ep in early_parts:
                    if not ep.empty and "level" in ep.columns:
                        l1_ep = ep[ep["level"] == "l1"]
                        if not l1_ep.empty:
                            grp_dt = l1_ep.groupby("trade_date").agg(
                                pb_stocks=("pb_count", "sum"),
                                pe_stocks=("pe_count", "sum"),
                            )
                            total_n = max(len(ind_code_set), 1)
                            for dt, row in grp_dt.iterrows():
                                dt_s = str(dt)
                                pb_n = int(row["pb_stocks"])
                                pe_n = int(row["pe_stocks"])
                                coverage_by_date[dt_s] = {
                                    "trade_date": dt_s,
                                    "source": "tdx_early_history",
                                    "pb_stocks": pb_n,
                                    "pe_stocks": pe_n,
                                    "pb_coverage_pct": round(pb_n / total_n * 100.0, 2),
                                    "pe_coverage_pct": round(pe_n / total_n * 100.0, 2),
                                }

            # 2b. 预读取历史 market_valuation（正式模式下排除 >= canonical_day，留给 2d 签名校验）
            mv_hist_by_year: Dict[int, pd.DataFrame] = {}
            if "market_valuation" in tables:
                mv_sql = (
                    "SELECT ts_code, trade_date, pb, pe_ttm, pb_status, pe_status "
                    "FROM market_valuation "
                    "WHERE (pb_status = 'verified' OR pe_status = 'verified')"
                )
                mv_params: list = []
                if canonical_mode and canonical_day:
                    mv_sql += " AND trade_date < ?"
                    mv_params.append(canonical_day)
                mv_raw = pd.read_sql_query(mv_sql, mconn, params=mv_params)
                if not mv_raw.empty:
                    mv_raw["pb"] = _to_finite_positive_series(mv_raw["pb"])
                    mv_raw["pe_ttm"] = _to_finite_positive_series(mv_raw["pe_ttm"])
                    mv_raw.loc[mv_raw["pb_status"] != "verified", "pb"] = np.nan
                    mv_raw.loc[mv_raw["pe_status"] != "verified", "pe_ttm"] = np.nan
                    mv_raw = mv_raw[mv_raw["pb"].notna() | mv_raw["pe_ttm"].notna()].copy()
                    if not mv_raw.empty:
                        mv_raw["_year"] = mv_raw["trade_date"].astype(str).str[:4].astype(int)
                        for yr, grp_y in mv_raw.groupby("_year", sort=True):
                            mv_hist_by_year[int(yr)] = grp_y[["ts_code", "trade_date", "pb", "pe_ttm"]].copy()

            # 2c. 2015 年至今逐年读取 daily_valuation，并与同年历史 market_valuation 按标的/因子逐格合并
            processed_mv_years = set()
            if "daily_valuation" in tables:
                dv_start = max(start_year, 2015)
                if canonical_mode and canonical_day:
                    rng = mconn.execute(
                        "SELECT MIN(trade_date), MAX(trade_date) FROM daily_valuation "
                        "WHERE trade_date >= ? AND trade_date < ?",
                        (f"{dv_start}-01-01", canonical_day),
                    ).fetchone()
                else:
                    rng = mconn.execute(
                        "SELECT MIN(trade_date), MAX(trade_date) FROM daily_valuation WHERE trade_date >= ?",
                        (f"{dv_start}-01-01",),
                    ).fetchone()
                dv_max = rng[1] if rng and rng[1] else None
                if dv_max:
                    end_year = int(str(dv_max)[:4])
                    for year in range(dv_start, end_year + 1):
                        y_start = f"{year}-01-01"
                        y_end = f"{year + 1}-01-01"
                        if canonical_mode and canonical_day and y_end > canonical_day:
                            y_end = canonical_day
                        if y_start >= y_end:
                            continue
                        dv_chunk = pd.read_sql_query(
                            "SELECT ts_code, trade_date, pb, pe_ttm FROM daily_valuation "
                            "WHERE trade_date >= ? AND trade_date < ?",
                            mconn,
                            params=(y_start, y_end),
                        )
                        mv_year_df = mv_hist_by_year.get(year, pd.DataFrame(columns=["ts_code", "trade_date", "pb", "pe_ttm"]))
                        if not mv_year_df.empty:
                            processed_mv_years.add(year)
                        combined = _coalesce_stock_valuations(dv_chunk, mv_year_df)
                        if not combined.empty:
                            parts.extend(_aggregate_chunk(combined, ind_df, l2_to_l1))
                            dv_dates = set(dv_chunk["trade_date"].astype(str).unique()) if not dv_chunk.empty else set()
                            mv_dates = set(mv_year_df["trade_date"].astype(str).unique()) if not mv_year_df.empty else set()
                            overlap = dv_dates & mv_dates
                            only_dv = dv_dates - overlap
                            only_mv = mv_dates - overlap
                            if only_dv:
                                _record_daily_coverage(
                                    coverage_by_date,
                                    combined[combined["trade_date"].isin(only_dv)],
                                    ind_code_set,
                                    "daily_valuation",
                                )
                            if only_mv:
                                _record_daily_coverage(
                                    coverage_by_date,
                                    combined[combined["trade_date"].isin(only_mv)],
                                    ind_code_set,
                                    "market_valuation",
                                )
                            if overlap:
                                _record_daily_coverage(
                                    coverage_by_date,
                                    combined[combined["trade_date"].isin(overlap)],
                                    ind_code_set,
                                    "mixed_mv_dv",
                                )

            # 补充落在 daily_valuation 年份范围之外的历史 market_valuation（例如最新几日或纯 mv 库）
            for yr in sorted(mv_hist_by_year.keys()):
                if yr in processed_mv_years or yr < start_year:
                    continue
                mv_only = mv_hist_by_year[yr]
                if not mv_only.empty:
                    parts.extend(_aggregate_chunk(mv_only, ind_df, l2_to_l1))
                    _record_daily_coverage(coverage_by_date, mv_only, ind_code_set, "market_valuation")

            # 2d. 正式模式当前截面：严格锁定 canonical_day 并经 valuation_data.results() 重验 input_signature
            if canonical_mode and canonical_day:
                from web.backend.services import valuation_data

                canonical_source_stamp = _compute_canonical_source_stamp(mconn, canonical_day)
                verified_map = valuation_data.results(mconn, all_ind_codes, canonical_day)
                canon_rows = []
                for code, vrow in verified_map.items():
                    pb_v = (
                        _finite_float_opt(vrow.get("pb"))
                        if str(vrow.get("pb_status") or "") == "verified"
                        else None
                    )
                    if pb_v is not None and pb_v <= 0:
                        pb_v = None
                    pe_v = (
                        _finite_float_opt(vrow.get("pe_ttm"))
                        if str(vrow.get("pe_status") or "") == "verified"
                        else None
                    )
                    if pe_v is not None and pe_v <= 0:
                        pe_v = None
                    if pb_v is not None or pe_v is not None:
                        canon_rows.append(
                            {
                                "ts_code": code,
                                "trade_date": canonical_day,
                                "pb": pb_v,
                                "pe_ttm": pe_v,
                            }
                        )
                canonical_verified_count = len(canon_rows)
                if canon_rows:
                    canon_df = pd.DataFrame(canon_rows)
                    parts.extend(_aggregate_chunk(canon_df, ind_df, l2_to_l1))
                    _record_daily_coverage(coverage_by_date, canon_df, ind_code_set, "canonical_verified")
                else:
                    coverage_by_date[canonical_day] = {
                        "trade_date": canonical_day,
                        "source": "canonical_missing",
                        "pb_stocks": 0,
                        "pe_stocks": 0,
                        "pb_coverage_pct": 0.0,
                        "pe_coverage_pct": 0.0,
                    }

        if not parts:
            raise RuntimeError("未找到可用的历史估值数据")

        daily_df = pd.concat(parts, ignore_index=True)
        daily_df["pb_count"] = daily_df["pb_count"].fillna(0).astype(int)
        daily_df["pe_count"] = daily_df["pe_count"].fillna(0).astype(int)
        daily_df = daily_df.drop_duplicates(subset=["level", "industry", "trade_date"], keep="last")
        daily_df = daily_df.sort_values(["level", "industry", "trade_date"])

        # 正式模式下 asof_date 严格锁定 canonical_day，绝不因当日缺失回退至旧日冒充最新值
        if canonical_mode and canonical_day:
            asof_date = canonical_day
            asof_missing = canonical_verified_count == 0
        else:
            asof_date = str(daily_df["trade_date"].max())
            asof_missing = False

        end_ts = pd.Timestamp(asof_date)
        now_str = sh_timestamp_str()

        # 3. 预聚合 3 / 5 / 10 / 15 / 20 年分位汇总（严格对齐全局 asof_date）
        summary_rows = []
        for (lvl, ind_name), grp in daily_df.groupby(["level", "industry"], sort=False):
            parent_l1 = str(grp["parent_l1"].iloc[-1] or "")
            has_asof = (not asof_missing) and (str(grp["trade_date"].iloc[-1]) == asof_date)
            if has_asof:
                pb_c = int(grp["pb_count"].iloc[-1])
                pe_c = int(grp["pe_count"].iloc[-1])
                stock_count = pb_c if pb_c > 0 else pe_c
            else:
                stock_count = 0
            for yrs in VALID_WINDOWS:
                cutoff = (end_ts - pd.DateOffset(years=yrs)).strftime("%Y-%m-%d")
                win = grp[(grp["trade_date"] >= cutoff) & (grp["trade_date"] <= asof_date)]
                if win.empty:
                    continue
                pb_cur, pb_p0, pb_p10, pb_p20, pb_p50, pb_p80, pb_pct = _compute_window_stats(win["pb_median"])
                pe_cur, pe_p0, pe_p10, pe_p20, pe_p50, pe_p80, pe_pct = _compute_window_stats(win["pe_median"])
                # 若该行业在全局截至日 asof_date 无有效数据，禁止用历史旧日冒充当前值
                if not has_asof:
                    pb_cur = pb_pct = None
                    pe_cur = pe_pct = None
                summary_rows.append(
                    (
                        lvl,
                        ind_name,
                        parent_l1,
                        yrs,
                        asof_date,
                        int(len(win)),
                        stock_count,
                        _round_opt(pb_cur, 3),
                        _round_opt(pb_p0, 3),
                        _round_opt(pb_p10, 3),
                        _round_opt(pb_p20, 3),
                        _round_opt(pb_p50, 3),
                        _round_opt(pb_p80, 3),
                        _round_opt(pb_pct, 1),
                        _round_opt(pe_cur, 2),
                        _round_opt(pe_p0, 2),
                        _round_opt(pe_p10, 2),
                        _round_opt(pe_p20, 2),
                        _round_opt(pe_p50, 2),
                        _round_opt(pe_p80, 2),
                        _round_opt(pe_pct, 1),
                        canonical_source_stamp,
                        now_str,
                    )
                )

        daily_tuples = [
            (
                str(r.trade_date),
                str(r.level),
                str(r.industry),
                str(r.parent_l1 or ""),
                _round_opt(r.pb_median, 4),
                int(r.pb_count),
                _round_opt(r.pe_median, 3),
                int(r.pe_count),
            )
            for r in daily_df.itertuples(index=False)
        ]

        # 4. 原子写入 reference_data.db 公共基础缓存表
        with get_reference_db() as rconn:
            _ensure_tables(rconn)
            rconn.execute("DELETE FROM industry_valuation_daily")
            rconn.executemany(
                """
                INSERT INTO industry_valuation_daily
                    (trade_date, level, industry, parent_l1, pb_median, pb_count, pe_median, pe_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                daily_tuples,
            )
            rconn.execute("DELETE FROM industry_valuation_summary")
            rconn.executemany(
                """
                INSERT INTO industry_valuation_summary
                    (level, industry, parent_l1, window_years, asof_date, sample_days, stock_count,
                     pb_current, pb_p0, pb_p10, pb_p20, pb_p50, pb_p80, pb_pct,
                     pe_current, pe_p0, pe_p10, pe_p20, pe_p50, pe_p80, pe_pct, source_stamp, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                summary_rows,
            )
            rconn.commit()

        l1_cnt = int(daily_df[daily_df["level"] == "l1"]["industry"].nunique())
        l2_cnt = int(daily_df[daily_df["level"] == "l2"]["industry"].nunique())
        sorted_cov = [coverage_by_date[d] for d in sorted(coverage_by_date.keys())]
        asof_cov = coverage_by_date.get(asof_date) or {
            "trade_date": asof_date,
            "source": "canonical_missing" if asof_missing else "unknown",
            "pb_stocks": 0,
            "pe_stocks": 0,
            "pb_coverage_pct": 0.0,
            "pe_coverage_pct": 0.0,
        }
        avail_factors = []
        if int(asof_cov.get("pb_stocks") or 0) > 0:
            avail_factors.append("pb")
        if int(asof_cov.get("pe_stocks") or 0) > 0:
            avail_factors.append("pe")
        return {
            "asof_date": asof_date,
            "asof_missing": asof_missing,
            "asof_locked_canonical": bool(canonical_mode and canonical_day),
            "source_stamp": canonical_source_stamp,
            "available_factors": avail_factors,
            "asof_coverage": {
                **asof_cov,
                "total_stocks": len(ind_code_set),
                "signature_verified": bool(canonical_mode and canonical_day),
            },
            "daily_coverage_recent": sorted_cov[-10:],
            "l1_count": l1_cnt,
            "l2_count": l2_cnt,
            "daily_rows": len(daily_tuples),
            "summary_rows": len(summary_rows),
            "elapsed_sec": round(time.time() - t0, 2),
            "updated_at": now_str,
        }
    finally:
        _REBUILD_LOCK.release()


def _load_scoring_anchors() -> Tuple[
    float,
    Dict[str, float],
    float,
    Dict[str, float],
    Dict[str, str],
    Dict[str, str],
    str,
    str,
    str,
]:
    """只读读取 scoring.yaml 锚点/别名/版本哈希，以及 stock_industry 的 l2 -> anchor_key 映射。"""
    sc = _load_scoring_module()
    pb_default = 1.0
    pb_anchors: Dict[str, float] = {}
    pe_default = 8.0
    pe_anchors: Dict[str, float] = {}
    l2_aliases: Dict[str, str] = {}
    config_hash = ""
    pb_ind_field = "anchor_industry"
    pe_ind_field = "anchor_industry"

    yaml_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    if os.path.exists(yaml_path):
        raw_bytes = Path(yaml_path).read_bytes()
        config_hash = sc.compute_yaml_hash(raw_bytes)
        cfg = yaml.safe_load(sc.normalize_yaml_text(raw_bytes)) or {}
        pos = cfg.get("positives") or {}
        pb_cfg = pos.get("pb") or {}
        pe_cfg = pos.get("pe_ttm") or {}
        pb_default = float(pb_cfg.get("anchor_default", 1.0))
        pb_anchors = {str(k): float(v) for k, v in (pb_cfg.get("anchors_by_industry") or {}).items()}
        pe_default = float(pe_cfg.get("anchor_default", 8.0))
        pe_anchors = {str(k): float(v) for k, v in (pe_cfg.get("anchors_by_industry") or {}).items()}
        pb_ind_field = str(pb_cfg.get("industry_field_for_anchor") or "anchor_industry")
        pe_ind_field = str(pe_cfg.get("industry_field_for_anchor") or "anchor_industry")
        l2_aliases = sc.get_config_l2_aliases(cfg)

    l2_to_ak: Dict[str, str] = {}
    try:
        with _open_user_db_readonly() as conn:
            if conn is not None:
                rows = conn.execute(
                    "SELECT DISTINCT tdx_l2, anchor_industry FROM stock_industry WHERE tdx_l2 != ''"
                ).fetchall()
                for r in rows:
                    l2_to_ak[r["tdx_l2"]] = r["anchor_industry"] or r["tdx_l2"]
    except Exception:
        pass

    return (
        pb_default,
        pb_anchors,
        pe_default,
        pe_anchors,
        l2_to_ak,
        l2_aliases,
        config_hash,
        pb_ind_field,
        pe_ind_field,
    )


def _classify_anchor_source(matched_key: Optional[str], ak: str, anchors_map: Dict[str, float]) -> str:
    if ak in anchors_map:
        return "explicit"
    if matched_key is not None:
        return "fallback"
    return "default"


def _select_summary_columns_sql(conn) -> Optional[str]:
    """只读探测 industry_valuation_summary 列集合（兼容未迁移旧只读库，绝不执行 ALTER TABLE）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(industry_valuation_summary)").fetchall()}
    if not cols:
        return None
    wanted = [
        "level", "industry", "parent_l1", "window_years", "asof_date", "sample_days", "stock_count",
        "pb_current", "pb_p0", "pb_p10", "pb_p20", "pb_p50", "pb_p80", "pb_pct",
        "pe_current", "pe_p0", "pe_p10", "pe_p20", "pe_p50", "pe_p80", "pe_pct",
        "source_stamp", "updated_at",
    ]
    return ", ".join(c if c in cols else f"NULL AS {c}" for c in wanted)


def get_industry_valuation_summary(level: str = "l2", window_years: int = 5) -> dict:
    """获取一/二级行业在指定窗口期（3/5/10/15/20年）的估值统计与当前锚点对照（严格只读，零 DDL 写入）。"""
    if level not in VALID_LEVELS:
        raise ValueError(f"非法层级: {level}")
    if window_years not in VALID_WINDOWS:
        raise ValueError(f"非法统计窗口: {window_years}")

    sc = _load_scoring_module()
    (
        pb_default,
        pb_anchors,
        pe_default,
        pe_anchors,
        l2_to_ak,
        l2_aliases,
        config_hash,
        pb_ind_field,
        pe_ind_field,
    ) = _load_scoring_anchors()

    rows = []
    with get_reference_db_readonly() as conn:
        if conn is not None:
            try:
                sel_sql = _select_summary_columns_sql(conn)
                if sel_sql:
                    rows = conn.execute(
                        f"""
                        SELECT {sel_sql}
                        FROM industry_valuation_summary
                        WHERE level = ? AND window_years = ?
                        ORDER BY COALESCE(pb_pct, 999) ASC, industry ASC
                        """,
                        (level, window_years),
                    ).fetchall()
            except sqlite3.OperationalError:
                rows = []

    asof_date = ""
    updated_at = ""
    cached_source_stamp = ""
    for r in rows:
        if not asof_date and r["asof_date"]:
            asof_date = r["asof_date"]
        if not updated_at and r["updated_at"]:
            updated_at = r["updated_at"]
        if not cached_source_stamp and r["source_stamp"]:
            cached_source_stamp = str(r["source_stamp"])

    freshness = _check_canonical_cache_freshness(asof_date, cached_source_stamp) if rows else {
        "canonical_active": False,
        "expected_asof_date": None,
        "asof_stale": False,
        "stale_reason": None,
        "live_source_stamp": "",
    }
    is_stale = bool(freshness.get("asof_stale"))

    items = []
    for r in rows:
        ind = r["industry"]
        parent_l1 = r["parent_l1"] or ind

        ak = l2_to_ak.get(ind, ind) if level == "l2" else ind
        row_ctx = {
            "anchor_industry": ak,
            "tdx_l2": ind if level == "l2" else "",
            "tdx_l1": parent_l1,
        }
        pb_anchor, pb_anchor_key, pb_raw_src = sc.resolve_industry_anchor_detail(
            row_ctx, pb_ind_field, pb_anchors, l2_aliases, pb_default
        )
        pe_anchor, pe_anchor_key, pe_raw_src = sc.resolve_industry_anchor_detail(
            row_ctx, pe_ind_field, pe_anchors, l2_aliases, pe_default
        )
        pb_anchor_source = _classify_anchor_source(pb_anchor_key, ak, pb_anchors)
        pe_anchor_source = _classify_anchor_source(pe_anchor_key, ak, pe_anchors)

        # 若正式交易日已推进或底层 canonical 输入摘要失效，禁止将过期缓存截面冒充当前值
        pb_cur = None if is_stale else r["pb_current"]
        pe_cur = None if is_stale else r["pe_current"]
        pb_pct = None if is_stale else r["pb_pct"]
        pe_pct = None if is_stale else r["pe_pct"]
        pb_vs_anchor_pct = (
            round((pb_cur - pb_anchor) / pb_anchor * 100.0, 1)
            if (pb_cur is not None and pb_anchor and pb_anchor > 0)
            else None
        )
        pe_vs_anchor_pct = (
            round((pe_cur - pe_anchor) / pe_anchor * 100.0, 1)
            if (pe_cur is not None and pe_anchor and pe_anchor > 0)
            else None
        )

        items.append(
            {
                "level": level,
                "industry": ind,
                "parent_l1": parent_l1,
                "anchor_key": ak,
                "sample_days": r["sample_days"],
                "stock_count": 0 if is_stale else r["stock_count"],
                "pb_current": pb_cur,
                "pb_p0": r["pb_p0"],
                "pb_p10": r["pb_p10"],
                "pb_p20": r["pb_p20"],
                "pb_p50": r["pb_p50"],
                "pb_p80": r["pb_p80"],
                "pb_pct": pb_pct,
                "pb_anchor": round(pb_anchor, 3) if level == "l2" else None,
                "pb_anchor_source": pb_anchor_source if level == "l2" else None,
                "pb_anchor_key": pb_anchor_key if level == "l2" else None,
                "pb_anchor_fallback_source": pb_raw_src if level == "l2" else None,
                "pb_vs_anchor_pct": pb_vs_anchor_pct if level == "l2" else None,
                "pe_current": pe_cur,
                "pe_p0": r["pe_p0"],
                "pe_p10": r["pe_p10"],
                "pe_p20": r["pe_p20"],
                "pe_p50": r["pe_p50"],
                "pe_p80": r["pe_p80"],
                "pe_pct": pe_pct,
                "pe_anchor": round(pe_anchor, 2) if level == "l2" else None,
                "pe_anchor_source": pe_anchor_source if level == "l2" else None,
                "pe_anchor_key": pe_anchor_key if level == "l2" else None,
                "pe_anchor_fallback_source": pe_raw_src if level == "l2" else None,
                "pe_vs_anchor_pct": pe_vs_anchor_pct if level == "l2" else None,
            }
        )

    pb_avail = sum(1 for it in items if it["pb_current"] is not None)
    pe_avail = sum(1 for it in items if it["pe_current"] is not None)
    available_factors = [f for f, cnt in (("pb", pb_avail), ("pe", pe_avail)) if cnt > 0]
    asof_missing = is_stale or (
        bool(items) and (pb_avail == 0 or pe_avail == 0)
    )

    return {
        "level": level,
        "window_years": window_years,
        "asof_date": asof_date,
        "expected_asof_date": freshness.get("expected_asof_date"),
        "asof_stale": is_stale,
        "stale_reason": freshness.get("stale_reason"),
        "source_stamp": cached_source_stamp,
        "asof_missing": asof_missing,
        "pb_available_count": pb_avail,
        "pe_available_count": pe_avail,
        "available_factors": available_factors,
        "updated_at": updated_at,
        "pb_anchor_default": pb_default,
        "pe_anchor_default": pe_default,
        "config_hash": config_hash,
        "items": items,
    }


def get_industry_valuation_history(level: str, industry: str, window_years: int = 5) -> dict:
    """获取单个行业在指定窗口期内的逐日 PB / PE 中位数历史曲线（严格只读，零 DDL 写入）。"""
    if level not in VALID_LEVELS:
        raise ValueError(f"非法层级: {level}")
    if window_years not in VALID_WINDOWS:
        raise ValueError(f"非法统计窗口: {window_years}")

    sc = _load_scoring_module()
    (
        pb_default,
        pb_anchors,
        pe_default,
        pe_anchors,
        l2_to_ak,
        l2_aliases,
        config_hash,
        pb_ind_field,
        pe_ind_field,
    ) = _load_scoring_anchors()

    sum_row = None
    daily_rows = []
    with get_reference_db_readonly() as conn:
        if conn is not None:
            try:
                sel_sql = _select_summary_columns_sql(conn)
                if sel_sql:
                    sum_row = conn.execute(
                        f"""
                        SELECT {sel_sql} FROM industry_valuation_summary
                        WHERE level = ? AND industry = ? AND window_years = ?
                        """,
                        (level, industry, window_years),
                    ).fetchone()
                if sum_row:
                    asof_date = sum_row["asof_date"]
                    cutoff = (pd.Timestamp(asof_date) - pd.DateOffset(years=window_years)).strftime("%Y-%m-%d")
                    daily_rows = conn.execute(
                        """
                        SELECT trade_date, pb_median, pb_count, pe_median, pe_count
                        FROM industry_valuation_daily
                        WHERE level = ? AND industry = ? AND trade_date >= ? AND trade_date <= ?
                        ORDER BY trade_date ASC
                        """,
                        (level, industry, cutoff, asof_date),
                    ).fetchall()
            except sqlite3.OperationalError:
                sum_row = None

    if not sum_row:
        return {
            "industry": industry,
            "level": level,
            "window_years": window_years,
            "config_hash": config_hash,
            "asof_stale": False,
            "asof_missing": True,
            "stale_reason": None,
            "available_factors": [],
            "summary": None,
            "series": [],
        }

    asof_date = sum_row["asof_date"]
    cached_source_stamp = str(sum_row["source_stamp"] or "")
    freshness = _check_canonical_cache_freshness(asof_date, cached_source_stamp)
    is_stale = bool(freshness.get("asof_stale"))

    parent_l1 = sum_row["parent_l1"] or industry
    ak = l2_to_ak.get(industry, industry) if level == "l2" else industry
    row_ctx = {
        "anchor_industry": ak,
        "tdx_l2": industry if level == "l2" else "",
        "tdx_l1": parent_l1,
    }
    pb_anchor, pb_anchor_key, pb_raw_src = sc.resolve_industry_anchor_detail(
        row_ctx, pb_ind_field, pb_anchors, l2_aliases, pb_default
    )
    pe_anchor, pe_anchor_key, pe_raw_src = sc.resolve_industry_anchor_detail(
        row_ctx, pe_ind_field, pe_anchors, l2_aliases, pe_default
    )

    pb_cur = None if is_stale else sum_row["pb_current"]
    pe_cur = None if is_stale else sum_row["pe_current"]
    pb_pct = None if is_stale else sum_row["pb_pct"]
    pe_pct = None if is_stale else sum_row["pe_pct"]
    avail_factors = [f for f, v in (("pb", pb_cur), ("pe", pe_cur)) if v is not None]
    asof_missing = is_stale or (pb_cur is None or pe_cur is None)

    return {
        "level": level,
        "industry": industry,
        "parent_l1": parent_l1,
        "anchor_key": ak,
        "window_years": window_years,
        "asof_date": asof_date,
        "expected_asof_date": freshness.get("expected_asof_date"),
        "asof_stale": is_stale,
        "stale_reason": freshness.get("stale_reason"),
        "source_stamp": cached_source_stamp,
        "asof_missing": asof_missing,
        "available_factors": avail_factors,
        "config_hash": config_hash,
        "summary": {
            "stock_count": 0 if is_stale else sum_row["stock_count"],
            "sample_days": sum_row["sample_days"],
            "pb_current": pb_cur,
            "pb_p0": None if is_stale else sum_row["pb_p0"],
            "pb_p10": None if is_stale else sum_row["pb_p10"],
            "pb_p20": None if is_stale else sum_row["pb_p20"],
            "pb_p50": None if is_stale else sum_row["pb_p50"],
            "pb_p80": None if is_stale else sum_row["pb_p80"],
            "pb_pct": pb_pct,
            "pb_anchor": round(pb_anchor, 3) if level == "l2" else None,
            "pb_anchor_source": _classify_anchor_source(pb_anchor_key, ak, pb_anchors) if level == "l2" else None,
            "pb_anchor_key": pb_anchor_key if level == "l2" else None,
            "pe_current": pe_cur,
            "pe_p0": None if is_stale else sum_row["pe_p0"],
            "pe_p10": None if is_stale else sum_row["pe_p10"],
            "pe_p20": None if is_stale else sum_row["pe_p20"],
            "pe_p50": None if is_stale else sum_row["pe_p50"],
            "pe_p80": None if is_stale else sum_row["pe_p80"],
            "pe_pct": pe_pct,
            "pe_anchor": round(pe_anchor, 2) if level == "l2" else None,
            "pe_anchor_source": _classify_anchor_source(pe_anchor_key, ak, pe_anchors) if level == "l2" else None,
            "pe_anchor_key": pe_anchor_key if level == "l2" else None,
        },
        "series": [
            {
                "trade_date": r["trade_date"],
                "pb": r["pb_median"],
                "pe": r["pe_median"],
                "pb_count": r["pb_count"],
                "pe_count": r["pe_count"],
            }
            for r in daily_rows
            if not (is_stale and str(r["trade_date"]) == str(asof_date))
        ],
    }
