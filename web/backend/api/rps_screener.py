# -*- coding: utf-8 -*-
"""
Tao Doctor (陶博士2006) RPS Relative Price Strength Screener API.

Implements 5 classic RPS strategies on top of data/market.db (stock_rps_daily + market_raw_daily + gbbq):
  1. redline        : 红线领涨股 (RPS120 >= M or RPS250 >= M)
  2. daily_watch_v3 : 每日观察选股 3.0 (2024-12-01)
  3. train_track    : 顺向火车轨 (2024-04-14)
  4. blue_diamond   : 蓝色钻石·强势回踩 (2024-06-13)
  5. resonance      : 三线共振 (RPS50 >= M and RPS120 >= M and RPS250 >= M)
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from fastapi import APIRouter, Query

from scripts.etl.build_stock_rps import (
    _load_cat15_ratios,
    _load_gbbq_events,
    build_rps,
    compute_qfq_ratio_closes,
)
from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT
from web.backend.database import get_db, get_market_db
from web.backend.utils import calc_roe_ttm

logger = logging.getLogger(__name__)
router = APIRouter()

_SCREENER_LOCK = threading.Lock()
_SCREENER_CACHE: Dict[str, Any] = {"trade_date": None, "rows": []}

STRATEGY_META = [
    {
        "key": "daily_watch_v3",
        "name": "每日观察选股 3.0",
        "subtitle": "2024-12-01 · 新高/低回撤 + 阶梯高 RPS + 换手过滤",
        "formula": "满足三组之一：(近5日创1年收盘新高且RPS120/250>96或120&50>95) / (距1年高≤15%且120/250>97) / (距1年高≤30%且120/250>98)，且换手率<20%",
    },
    {
        "key": "train_track",
        "name": "顺向火车轨",
        "subtitle": "2024-04-14 · 双线强度 + 多头排列趋势主升",
        "formula": "RPS120+RPS250>185；近30日≥25天站上MA250与MA200；站上MA20且C/HHV250>0.80；近5日MA20持续上升且MA10≥MA20",
    },
    {
        "key": "blue_diamond",
        "name": "蓝色钻石·强势回踩",
        "subtitle": "2024-06-13 · 极强股短线回踩低吸",
        "formula": "RPS50>98（短期极强）+ 收盘跌破MA20（短线回踩）+ 站上上升中的MA50（中期支撑）",
    },
    {
        "key": "resonance",
        "name": "三线共振",
        "subtitle": "短中长全周期同步站上红线 M",
        "formula": "RPS50 ≥ M 且 RPS120 ≥ M 且 RPS250 ≥ M（默认 M=90，可调 85/87/90）",
    },
    {
        "key": "redline",
        "name": "红线领涨股",
        "subtitle": "全市场前 10% 欧奈尔强势股池",
        "formula": "RPS120 ≥ M 或 RPS250 ≥ M（默认 M=90，可调 85/87/90）",
    },
]


def _load_industry_meta() -> Dict[str, Dict[str, str]]:
    """Load stock name & TDX L1/L2 industry metadata from stock_industry_base.csv / market_enriched.csv."""
    import csv

    meta: Dict[str, Dict[str, str]] = {}
    root = Path(PROJECT_ROOT)
    for fname in ("stock_industry_base.csv", "market_enriched.csv"):
        fp = root / fname
        if not fp.is_file():
            continue
        try:
            with fp.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    code = str(row.get("ts_code") or "").strip().upper()
                    if not code:
                        continue
                    cur = meta.setdefault(code, {"name": "", "industry_l1": "", "industry": ""})
                    if not cur["name"] and row.get("name"):
                        cur["name"] = str(row["name"]).strip()
                    l1 = row.get("tdx_l1") or row.get("industry_l1") or ""
                    l2 = row.get("tdx_l2") or row.get("industry") or ""
                    if not cur["industry_l1"] and l1:
                        cur["industry_l1"] = str(l1).strip()
                    if not cur["industry"] and l2:
                        cur["industry"] = str(l2).strip()
        except Exception as exc:
            logger.warning("Failed reading %s for RPS screener meta: %s", fname, exc)
    return meta


def _compute_candidate_snapshot(conn) -> tuple[Optional[str], List[Dict[str, Any]]]:
    """Build enriched snapshot of all stocks with RPS50/120/250 >= 85 on latest trade_date."""
    has_rps = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_rps_daily'"
    ).fetchone()
    if not has_rps:
        return None, []

    row = conn.execute("SELECT MAX(trade_date) FROM stock_rps_daily").fetchone()
    if not row or not row[0]:
        return None, []
    latest_date = str(row[0])

    rps_rows = conn.execute(
        """
        SELECT ts_code, rps_10, rps_20, rps_50, rps_120, rps_250
        FROM stock_rps_daily
        WHERE trade_date = ?
          AND (rps_50 >= 85.0 OR rps_120 >= 85.0 OR rps_250 >= 85.0)
        """,
        (latest_date,),
    ).fetchall()
    if not rps_rows:
        return latest_date, []

    rps_by_code: Dict[str, Dict[str, Optional[float]]] = {}
    codes: List[str] = []
    for r in rps_rows:
        code = str(r["ts_code"])
        codes.append(code)
        rps_by_code[code] = {
            "rps_10": r["rps_10"],
            "rps_20": r["rps_20"],
            "rps_50": r["rps_50"],
            "rps_120": r["rps_120"],
            "rps_250": r["rps_250"],
        }

    # Find cutoff trade_date ~310 trading days back to compute MA250 + 30d window accurately
    td_rows = conn.execute(
        """
        SELECT DISTINCT trade_date
        FROM market_raw_daily
        WHERE trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 310
        """,
        (latest_date,),
    ).fetchall()
    min_td = str(td_rows[-1][0]) if td_rows else latest_date

    # Fetch OHLCV for candidate stocks in that window
    placeholders = ",".join("?" * len(codes))
    price_rows = conn.execute(
        f"""
        SELECT ts_code, trade_date, high, close, amount
        FROM market_raw_daily
        WHERE ts_code IN ({placeholders})
          AND trade_date >= ? AND trade_date <= ?
          AND close IS NOT NULL AND close > 0
        ORDER BY ts_code ASC, trade_date ASC
        """,
        (*codes, min_td, latest_date),
    ).fetchall()

    series_by_code: Dict[str, tuple[List[str], List[float], List[float], List[float]]] = {}
    for r in price_rows:
        c = str(r["ts_code"])
        bucket = series_by_code.get(c)
        if bucket is None:
            bucket = ([], [], [], [])
            series_by_code[c] = bucket
        bucket[0].append(str(r["trade_date"]))
        bucket[1].append(float(r["high"] or r["close"]))
        bucket[2].append(float(r["close"]))
        bucket[3].append(float(r["amount"] or 0.0))

    # Load gbbq events for exact multiplicative forward adjustment
    cat15 = _load_cat15_ratios()
    gbbq_all = _load_gbbq_events(conn, cat15)

    # Load latest PB/PE/close from market_valuation + latest report_shares from tdx_financial_history
    val_map: Dict[str, Dict[str, Any]] = {}
    has_mv = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_valuation'"
    ).fetchone()
    if has_mv:
        for r in conn.execute(
            f"""
            SELECT ts_code, pb, pe_ttm, close
            FROM market_valuation
            WHERE ts_code IN ({placeholders})
            ORDER BY trade_date ASC
            """,
            codes,
        ).fetchall():
            val_map[str(r["ts_code"])] = {
                "pb": r["pb"],
                "pe_ttm": r["pe_ttm"],
                "close": r["close"],
                "total_shares": None,
            }

    has_fin = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tdx_financial_history'"
    ).fetchone()
    if has_fin:
        for r in conn.execute(
            f"""
            SELECT ts_code, report_shares
            FROM tdx_financial_history
            WHERE ts_code IN ({placeholders}) AND report_shares IS NOT NULL AND report_shares > 0
            ORDER BY period_end ASC
            """,
            codes,
        ).fetchall():
            entry = val_map.setdefault(str(r["ts_code"]), {"pb": None, "pe_ttm": None, "close": None, "total_shares": None})
            entry["total_shares"] = float(r["report_shares"])

    ind_meta = _load_industry_meta()

    out_rows: List[Dict[str, Any]] = []
    for code in codes:
        rps = rps_by_code[code]
        bucket = series_by_code.get(code)
        if not bucket or len(bucket[0]) < 20:
            continue
        s_dates, s_highs, s_closes, s_amounts = bucket
        raw_c = np.asarray(s_closes, dtype=np.float64)
        raw_h = np.asarray(s_highs, dtype=np.float64)
        adj_c = compute_qfq_ratio_closes(s_dates, raw_c, gbbq_all.get(code, []))
        # Preserve intraday high/close ratio under forward adjustment
        adj_factor = np.where(raw_c > 0, adj_c / raw_c, 1.0)
        adj_h = raw_h * adj_factor

        n = len(adj_c)
        c_now = float(adj_c[-1])
        raw_now = float(raw_c[-1])

        def _sma_series(arr: np.ndarray, win: int) -> Optional[np.ndarray]:
            if len(arr) < win:
                return None
            csum = np.cumsum(np.insert(arr, 0, 0.0))
            return (csum[win:] - csum[:-win]) / float(win)

        ma10_s = _sma_series(adj_c, 10)
        ma20_s = _sma_series(adj_c, 20)
        ma50_s = _sma_series(adj_c, 50)
        ma200_s = _sma_series(adj_c, 200)
        ma250_s = _sma_series(adj_c, 250)

        ma20_now = float(ma20_s[-1]) if ma20_s is not None else None
        ma50_now = float(ma50_s[-1]) if ma50_s is not None else None

        win250_c = adj_c[-250:] if n >= 250 else adj_c
        win250_h = adj_h[-250:] if n >= 250 else adj_h
        hhv_c_250 = float(np.max(win250_c))
        hhv_h_250 = float(np.max(win250_h))
        ratio_c_250 = (c_now / hhv_c_250) if hhv_c_250 > 0 else 0.0
        ratio_h_250 = (c_now / hhv_h_250) if hhv_h_250 > 0 else 0.0

        # Near 1y close high in last 5 trading days: COUNT(C=HHV(C,250), 5) >= 1
        near_1y_c_5d = False
        for offset in range(min(5, n)):
            end_i = n - offset
            start_i = max(0, end_i - 250)
            if adj_c[end_i - 1] >= np.max(adj_c[start_i:end_i]) - 1e-9:
                near_1y_c_5d = True
                break

        # Turnover estimate: amount / (raw_close * total_shares) * 100
        vm = val_map.get(code, {})
        total_shares = vm.get("total_shares")
        turnover_pct: Optional[float] = None
        if total_shares and float(total_shares) > 0 and raw_now > 0 and s_amounts[-1] > 0:
            # TDX amount is in RMB (yuan)
            mv = raw_now * float(total_shares)
            if mv > 0:
                turnover_pct = round(float(s_amounts[-1]) / mv * 100.0, 2)

        r50 = rps["rps_50"]
        r120 = rps["rps_120"]
        r250 = rps["rps_250"]
        rps_sum = round((r120 or 0.0) + (r250 or 0.0), 1) if (r120 is not None and r250 is not None) else None

        # ── Strategy 2: 每日观察选股 3.0 (2024-12-01) ──
        dw_tags: List[str] = []
        xg12 = (r120 is not None and r120 > 95.99) or (r250 is not None and r250 > 95.99)
        xg13 = (r120 is not None and r120 > 94.99) and (r50 is not None and r50 > 94.99)
        if near_1y_c_5d and (xg12 or xg13):
            dw_tags.append("创1年收盘新高")
        if ratio_h_250 >= 0.85 and ((r120 is not None and r120 > 96.99) or (r250 is not None and r250 > 96.99)):
            dw_tags.append("距高点≤15%·RPS>97")
        if ratio_h_250 >= 0.70 and ((r120 is not None and r120 > 97.99) or (r250 is not None and r250 > 97.99)):
            dw_tags.append("距高点≤30%·RPS>98")
        turnover_ok = (turnover_pct is None) or (turnover_pct < 20.0)
        is_daily_watch_v3 = bool(dw_tags) and turnover_ok

        # ── Strategy 3: 顺向火车轨 (2024-04-14) ──
        is_train_track = False
        if (
            rps_sum is not None
            and rps_sum > 185.0
            and ma10_s is not None
            and ma20_s is not None
            and ma200_s is not None
            and ma250_s is not None
            and len(ma250_s) >= 30
            and len(ma200_s) >= 30
            and len(ma20_s) >= 6
            and len(ma10_s) >= 5
        ):
            c_last30 = adj_c[-30:]
            above_250 = int(np.sum(c_last30 > ma250_s[-30:]))
            above_200 = int(np.sum(c_last30 > ma200_s[-30:]))
            ma20_rising_5d = bool(np.all(np.diff(ma20_s[-6:]) >= 0.0))
            ma10_above_ma20_5d = bool(np.all(ma10_s[-5:] >= ma20_s[-5:]))
            if (
                above_250 >= 25
                and above_200 >= 25
                and ma20_now is not None
                and c_now > ma20_now
                and ratio_c_250 > 0.80
                and ma20_rising_5d
                and ma10_above_ma20_5d
            ):
                is_train_track = True

        # ── Strategy 4: 蓝色钻石·强势回踩 (2024-06-13) ──
        is_blue_diamond = False
        if (
            r50 is not None
            and r50 > 98.0
            and ma20_now is not None
            and ma50_now is not None
            and ma50_s is not None
            and len(ma50_s) >= 5
            and c_now < ma20_now
            and c_now > ma50_now
            and ma50_s[-1] >= ma50_s[-5]
        ):
            is_blue_diamond = True

        meta = ind_meta.get(code, {})
        out_rows.append(
            {
                "ts_code": code,
                "name": meta.get("name") or code,
                "industry_l1": meta.get("industry_l1") or "",
                "industry": meta.get("industry") or "",
                "latest": round(float(vm.get("close") or raw_now), 2),
                "pb": round(float(vm["pb"]), 2) if vm.get("pb") is not None else None,
                "pe_ttm": round(float(vm["pe_ttm"]), 1) if vm.get("pe_ttm") is not None else None,
                "roe_ttm": calc_roe_ttm(vm.get("pb"), vm.get("pe_ttm")),
                "rps_10": rps["rps_10"],
                "rps_20": rps["rps_20"],
                "rps_50": r50,
                "rps_120": r120,
                "rps_250": r250,
                "rps_sum": rps_sum,
                "pct_to_1y_high": round(ratio_h_250 * 100.0, 1),
                "turnover_pct": turnover_pct,
                "is_daily_watch_v3": is_daily_watch_v3,
                "dw_tags": dw_tags,
                "is_train_track": is_train_track,
                "is_blue_diamond": is_blue_diamond,
            }
        )

    return latest_date, out_rows


def _get_cached_snapshot() -> tuple[Optional[str], List[Dict[str, Any]]]:
    with get_market_db() as conn:
        if conn is None:
            return None, []
        has_rps = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_rps_daily'"
        ).fetchone()
        if not has_rps:
            return None, []
        row = conn.execute("SELECT MAX(trade_date) FROM stock_rps_daily").fetchone()
        latest_date = str(row[0]) if (row and row[0]) else None
        if not latest_date:
            return None, []

        with _SCREENER_LOCK:
            if _SCREENER_CACHE["trade_date"] == latest_date:
                return latest_date, _SCREENER_CACHE["rows"]

        td, rows = _compute_candidate_snapshot(conn)
        with _SCREENER_LOCK:
            _SCREENER_CACHE["trade_date"] = td
            _SCREENER_CACHE["rows"] = rows
        return td, rows


def _filter_by_strategy(rows: List[Dict[str, Any]], strategy: str, threshold: float) -> List[Dict[str, Any]]:
    matched: List[Dict[str, Any]] = []
    for r in rows:
        r50 = r["rps_50"]
        r120 = r["rps_120"]
        r250 = r["rps_250"]
        tags: List[str] = []
        ok = False
        if strategy == "daily_watch_v3":
            ok = bool(r["is_daily_watch_v3"])
            tags = list(r["dw_tags"])
        elif strategy == "train_track":
            ok = bool(r["is_train_track"])
            if ok and r["rps_sum"] is not None:
                tags = [f"120+250={r['rps_sum']:.1f}", "多头火车轨"]
        elif strategy == "blue_diamond":
            ok = bool(r["is_blue_diamond"])
            if ok:
                tags = [f"RPS50={r50:.1f}" if r50 is not None else "RPS50>98", "破MA20·守MA50"]
        elif strategy == "resonance":
            ok = (
                r50 is not None and r50 >= threshold
                and r120 is not None and r120 >= threshold
                and r250 is not None and r250 >= threshold
            )
            if ok:
                tags = [f"三线≥{int(threshold)}"]
        elif strategy == "redline":
            ok = (r120 is not None and r120 >= threshold) or (r250 is not None and r250 >= threshold)
            if ok:
                if r120 is not None and r120 >= threshold and r250 is not None and r250 >= threshold:
                    tags = [f"120&250≥{int(threshold)}"]
                elif r120 is not None and r120 >= threshold:
                    tags = [f"RPS120≥{int(threshold)}"]
                else:
                    tags = [f"RPS250≥{int(threshold)}"]
        if ok:
            item = dict(r)
            item["matched_tags"] = tags
            matched.append(item)
    return matched


@router.get("/rps-screener")
def get_rps_screener(
    strategy: str = Query("daily_watch_v3", description="daily_watch_v3|train_track|blue_diamond|resonance|redline"),
    threshold: float = Query(90.0, ge=85.0, le=99.9),
    account_id: Optional[str] = Query(None),
):
    """Screen A-shares using Tao Doctor's 5 classic RPS strategies."""
    trade_date, all_rows = _get_cached_snapshot()
    if not trade_date:
        return {
            "status": "warning",
            "message": "尚未生成 RPS 数据，请先点击刷新",
            "trade_date": None,
            "strategies": STRATEGY_META,
            "counts": {s["key"]: 0 for s in STRATEGY_META},
            "data": [],
        }

    # Fetch user watchlist + current account holdings (read-only)
    watchlist_codes: set[str] = set()
    held_codes: set[str] = set()
    try:
        with get_db() as uconn:
            watchlist_codes = {
                str(r["ts_code"])
                for r in uconn.execute(
                    "SELECT ts_code FROM watchlist_stocks WHERE removed_at IS NULL"
                ).fetchall()
            }
            if account_id:
                held_codes = {
                    str(r["ts_code"])
                    for r in uconn.execute(
                        "SELECT ts_code FROM holdings WHERE account_id = ? AND quantity > 0",
                        (account_id,),
                    ).fetchall()
                }
    except Exception:
        pass

    counts = {
        s["key"]: len(_filter_by_strategy(all_rows, s["key"], threshold))
        for s in STRATEGY_META
    }
    valid_keys = {s["key"] for s in STRATEGY_META}
    active_key = strategy if strategy in valid_keys else "daily_watch_v3"
    matched = _filter_by_strategy(all_rows, active_key, threshold)

    # Sort descending by RPS120+RPS250 sum (or RPS50 for blue_diamond)
    if active_key == "blue_diamond":
        matched.sort(key=lambda x: (x["rps_50"] or 0.0, x["rps_120"] or 0.0), reverse=True)
    else:
        matched.sort(key=lambda x: (x["rps_sum"] or 0.0, x["rps_50"] or 0.0), reverse=True)

    for item in matched:
        item["in_watchlist"] = item["ts_code"] in watchlist_codes
        item["is_held"] = item["ts_code"] in held_codes

    return {
        "status": "success",
        "trade_date": trade_date,
        "strategy": active_key,
        "threshold": threshold,
        "strategies": STRATEGY_META,
        "counts": counts,
        "count": len(matched),
        "data": matched,
    }


@router.post("/rps-screener/refresh")
def refresh_rps_screener():
    """Run incremental RPS update on market.db and invalidate screener cache."""
    stats = build_rps(db_path=Path(MARKET_DB_PATH), incremental=True)
    with _SCREENER_LOCK:
        _SCREENER_CACHE["trade_date"] = None
        _SCREENER_CACHE["rows"] = []
    return {
        "status": "success",
        "message": f"RPS 增量刷新完成（新增 {stats.get('rows_written', 0)} 条）",
        "stats": stats,
    }
