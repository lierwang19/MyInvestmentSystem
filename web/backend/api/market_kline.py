# -*- coding: utf-8 -*-
"""
Stock K-Line & Valuation APIs — reads from market.db
Extracted from market.py for cleaner module separation.
"""
from fastapi import APIRouter
from typing import Optional
import logging

from web.backend.database import get_market_db, get_market_db_rw
from web.backend.services import production_market

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get('/market/source-status')
def get_market_source_status():
    return dict(status='success',data=production_market.source_status())


_market_monthly_initialized = False


def _ensure_market_monthly():
    """Lazily ensure market_monthly table exists in market.db on first use."""
    global _market_monthly_initialized
    if _market_monthly_initialized:
        return
    with get_market_db_rw() as conn:
        if conn is None:
            return
        conn.execute('''
        CREATE TABLE IF NOT EXISTS market_monthly (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            year_month TEXT NOT NULL UNIQUE,
            total_mv_high REAL,
            total_mv_low REAL,
            pb_high REAL,
            pb_low REAL,
            pb_close REAL,
            net_assets REAL,
            trade_date TEXT,
            updated_at TEXT
        )
        ''')
        conn.commit()
    _market_monthly_initialized = True


@router.get("/stocks/kline/{ts_code}")
def get_stock_kline(ts_code: str, days: int = 252):
    """Get OHLCV K-line data from market.db daily_price table"""
    ts_code = ts_code.upper().strip()
    if production_market.enabled() and production_market.ordinary(ts_code):
        if not 1<=days<=10000:
            from fastapi import HTTPException
            raise HTTPException(422,'days must be between 1 and 10000')
        return production_market.kline(ts_code,days)
    
    with get_market_db() as conn:
        if conn is None:
            return {"status": "error", "message": "market.db not found"}

        c = conn.cursor()
        c.execute('''
            SELECT trade_date, open, high, low, close, volume, amount
            FROM daily_price
            WHERE ts_code = ?
            ORDER BY trade_date DESC
            LIMIT ?
        ''', (ts_code, days))
        rows = c.fetchall()

    if not rows:
        return {"status": "warning", "message": f"No K-line data for {ts_code}", "data": []}

    data = []
    for row in reversed(rows):
        data.append({
            "date": row["trade_date"],
            "open": row["open"],
            "high": row["high"],
            "low": row["low"],
            "close": row["close"],
            "volume": row["volume"],
        })

    return {"status": "success", "data": data, "count": len(data)}


def _compute_tdx_valuation_history(conn, ts_code: str, days: int) -> list[dict]:
    """Compute historical PB/PE dynamically from market_raw_daily + tdx_financial_history + gbbq."""
    import bisect
    import json
    from scripts.etl.tdx_sync.capital_review import CAPITAL_CATEGORIES

    price_rows = conn.execute(
        """
        SELECT trade_date, close
        FROM market_raw_daily
        WHERE ts_code = ? AND close IS NOT NULL AND close > 0
        ORDER BY trade_date DESC
        LIMIT ?
        """,
        (ts_code, days),
    ).fetchall()
    if not price_rows:
        return []
    price_rows = list(reversed(price_rows))

    fin_rows = conn.execute(
        """
        SELECT period_end, announce_date, bvps, parent_equity, parent_profit, report_shares
        FROM tdx_financial_history
        WHERE ts_code = ?
        ORDER BY announce_date ASC, period_end ASC
        """,
        (ts_code,),
    ).fetchall()
    if not fin_rows:
        return []

    # 预计算每期归母净利润映射用于 TTM：年报直接用当年，非年报用 当期 + 上年年报 - 上年同期
    profit_by_period: dict[str, float] = {}
    for r in fin_rows:
        if r["parent_profit"] is not None:
            profit_by_period[str(r["period_end"])] = float(r["parent_profit"])

    def _ttm_profit(period_end: str, cur_profit: Optional[float]) -> Optional[float]:
        if cur_profit is None:
            return None
        mmdd = period_end[5:]
        if mmdd == "12-31":
            return cur_profit
        prev_y = int(period_end[:4]) - 1
        prev_annual = profit_by_period.get(f"{prev_y}-12-31")
        prev_same = profit_by_period.get(f"{prev_y}-{mmdd}")
        if prev_annual is not None and prev_same is not None:
            return cur_profit + prev_annual - prev_same
        return None

    # 保持 period_end 单调递增，避免迟到旧财报覆盖新财报
    fin_dates: list[str] = []
    fin_vals: list[tuple] = []
    max_pe = ""
    for r in fin_rows:
        pe = str(r["period_end"])
        ann = str(r["announce_date"])
        if pe < max_pe:
            continue
        max_pe = pe
        ttm = _ttm_profit(pe, float(r["parent_profit"]) if r["parent_profit"] is not None else None)
        entry = (
            pe,
            float(r["bvps"]) if r["bvps"] is not None else None,
            float(r["parent_equity"]) if r["parent_equity"] is not None else None,
            ttm,
            float(r["report_shares"]) if r["report_shares"] is not None else None,
        )
        if fin_dates and fin_dates[-1] == ann:
            fin_vals[-1] = entry
        else:
            fin_dates.append(ann)
            fin_vals.append(entry)

    # 加载该股 gbbq 股本变迁，用于送转股除权后折算 bvps 与计算总市值
    gbbq_map: dict[str, float] = {}
    try:
        for (raw,) in conn.execute(
            "SELECT payload FROM records WHERE source='gbbq' AND ts_code=?", (ts_code,)
        ).fetchall():
            item = json.loads(raw)
            if item.get("category") not in CAPITAL_CATEGORIES:
                continue
            ev_date = item.get("event_date") or ""
            v4 = item.get("value4")
            if ev_date and v4 is not None:
                try:
                    sh = float(v4) * 10000.0
                    if sh > 0:
                        gbbq_map[ev_date] = sh
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
    gbbq_dates = sorted(gbbq_map.keys())
    gbbq_vals = [gbbq_map[d] for d in gbbq_dates]

    out: list[dict] = []
    for pr in price_rows:
        td = str(pr["trade_date"])
        close = float(pr["close"])
        fi = bisect.bisect_right(fin_dates, td) - 1
        if fi < 0:
            continue
        period_end, bvps, parent_eq, ttm_prof, rep_shares = fin_vals[fi]

        cur_shares: Optional[float] = rep_shares if (rep_shares and rep_shares > 0) else None
        if gbbq_dates:
            gi = bisect.bisect_right(gbbq_dates, td) - 1
            if gi >= 0 and (cur_shares is None or gbbq_dates[gi] > period_end):
                cur_shares = gbbq_vals[gi]

        eff_bvps = bvps
        if eff_bvps is not None and rep_shares and cur_shares and rep_shares > 0 and cur_shares > 0:
            ratio = rep_shares / cur_shares
            # 仅在发生明显股本变动（如送转/扩股，>2%）时折算每股净资产
            if abs(ratio - 1.0) > 0.02:
                eff_bvps = eff_bvps * ratio
        elif eff_bvps is None and parent_eq is not None and cur_shares and cur_shares > 0:
            eff_bvps = parent_eq / cur_shares

        pb = (close / eff_bvps) if (eff_bvps is not None and eff_bvps > 0) else None
        pe_val = (
            (close * cur_shares / ttm_prof)
            if (ttm_prof is not None and ttm_prof > 0 and cur_shares and cur_shares > 0)
            else None
        )
        if pb is not None or pe_val is not None:
            out.append({"date": td, "pb": pb, "pe": pe_val, "close": close})
    return out


@router.get("/stocks/valuation/{ts_code}")
def get_stock_valuation(ts_code: str, days: int = 252):
    """Get PB/PE valuation history — prefer TDX full history (tdx_financial_history + market_valuation), fallback legacy."""
    ts_code = ts_code.upper().strip()

    with get_market_db() as conn:
        if conn is None:
            return {"status": "error", "message": "market.db not found"}

        c = conn.cursor()
        tables = {
            r[0]
            for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('tdx_financial_history', 'market_valuation', 'daily_valuation', 'daily_snapshot')"
            ).fetchall()
        }

        by_date: dict[str, dict] = {}
        source_tag = "legacy"

        # 1. Preferred: TDX full historical financial packages + market_raw_daily
        if "tdx_financial_history" in tables:
            tdx_rows = _compute_tdx_valuation_history(conn, ts_code, days)
            if tdx_rows:
                source_tag = "tdx_full_history"
                for item in tdx_rows:
                    by_date[item["date"]] = item

        # 2. Fallback to legacy daily_valuation only if TDX full history had no data
        if not by_date and "daily_valuation" in tables:
            rows = c.execute(
                """
                SELECT v.trade_date, v.pb, v.pe_ttm, p.close
                FROM daily_valuation v
                LEFT JOIN daily_price p ON v.ts_code = p.ts_code AND v.trade_date = p.trade_date
                WHERE v.ts_code = ? AND (v.pb IS NOT NULL OR v.pe_ttm IS NOT NULL)
                ORDER BY v.trade_date DESC
                LIMIT ?
                """,
                (ts_code, days),
            ).fetchall()
            for r in rows:
                by_date[str(r["trade_date"])] = {
                    "date": str(r["trade_date"]),
                    "pb": r["pb"],
                    "pe": r["pe_ttm"],
                    "close": r["close"],
                }

        # 3. Canonical daily market_valuation overrides same dates (2026-10-28 onwards)
        if "market_valuation" in tables:
            rows = c.execute(
                """
                SELECT trade_date, pb, pe_ttm, close
                FROM market_valuation
                WHERE ts_code = ? AND (pb IS NOT NULL OR pe_ttm IS NOT NULL)
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (ts_code, days),
            ).fetchall()
            if rows:
                source_tag = "tdx_canonical_full" if source_tag == "tdx_full_history" else "canonical_plus_legacy"
                for r in rows:
                    by_date[str(r["trade_date"])] = {
                        "date": str(r["trade_date"]),
                        "pb": r["pb"],
                        "pe": r["pe_ttm"],
                        "close": r["close"],
                    }

        if by_date:
            dates = sorted(by_date.keys())[-days:]
            data = [by_date[d] for d in dates]
            return {
                "status": "success",
                "data": data,
                "count": len(data),
                "metadata": {"source": source_tag, "purpose": "historical_valuation"},
            }

        # Fallback: daily_snapshot
        if "daily_snapshot" in tables:
            rows = c.execute(
                """
                SELECT trade_date, pb, pe_ttm, latest AS close
                FROM daily_snapshot
                WHERE ts_code = ?
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (ts_code, days),
            ).fetchall()
            if rows:
                data = [
                    {"date": r["trade_date"], "pb": r["pb"], "pe": r["pe_ttm"], "close": r["close"]}
                    for r in reversed(rows)
                ]
                return {
                    "status": "success",
                    "data": data,
                    "count": len(data),
                    "metadata": {"source": "legacy", "purpose": "historical_valuation"},
                }

    return {"status": "warning", "message": f"No valuation data for {ts_code}", "data": []}


@router.get("/stocks/rps/{ts_code}")
def get_stock_rps(ts_code: str, days: int = 10000):
    """Get O'Neil / Tao Doctor Relative Price Strength (RPS 10/20/50/120/250) daily history."""
    ts_code = ts_code.upper().strip()
    days = max(1, min(int(days or 10000), 20000))

    with get_market_db() as conn:
        if conn is None:
            return {"status": "error", "message": "market.db not found", "data": []}

        c = conn.cursor()
        has_tbl = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_rps_daily'"
        ).fetchone()
        if not has_tbl:
            return {"status": "warning", "message": "RPS table not initialized", "data": []}

        rows = c.execute(
            """
            SELECT trade_date, rps_10, rps_20, rps_50, rps_120, rps_250
            FROM stock_rps_daily
            WHERE ts_code = ?
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            (ts_code, days),
        ).fetchall()

    if not rows:
        return {"status": "warning", "message": f"No RPS data for {ts_code}", "data": []}

    data = [
        {
            "date": r["trade_date"],
            "rps_10": r["rps_10"],
            "rps_20": r["rps_20"],
            "rps_50": r["rps_50"],
            "rps_120": r["rps_120"],
            "rps_250": r["rps_250"],
        }
        for r in reversed(rows)
    ]
    return {
        "status": "success",
        "data": data,
        "count": len(data),
        "metadata": {"source": "tdx_rps_daily", "periods": [10, 20, 50, 120, 250]},
    }
