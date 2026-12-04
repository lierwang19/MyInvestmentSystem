# -*- coding: utf-8 -*-
"""
Backtest engine for dashu_v1 and cloned strategies.

Supports two data backends seamlessly:
  1. `pit_full` (default when `market_raw_daily` + `tdx_financial_history` exist):
     Point-in-Time full-market valuation reconstruction using original unadjusted
     close prices and disclosed financial statements (zero look-ahead bias).
  2. `legacy_daily_valuation`:
     Fallback to `daily_valuation` + `daily_price` for historical/minimal DBs.
"""

from __future__ import annotations

import bisect
import copy
import logging
import math
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

COMMISSION_RATE = 0.0003  # 0.03%
STAMP_TAX_RATE = 0.001    # 0.1% (sell only)
MIN_COMMISSION = 5.0      # 5 yuan minimum per trade


def _open_readonly(db_path: str) -> sqlite3.Connection:
    """只读 URI 打开 SQLite，杜绝误写与异常分支的连接泄漏。"""
    return sqlite3.connect(
        Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15
    )


def _is_st_name(name: Any) -> bool:
    if not isinstance(name, str):
        return False
    s = name.upper()
    return ("ST" in s) or ("退市" in name)


def _deep_merge(base: Dict[str, Any], override: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


@dataclass
class BTHolding:
    ts_code: str
    name: str = ""
    industry: str = ""
    quantity: int = 0
    avg_cost: float = 0.0
    total_cost: float = 0.0
    batch_count: int = 0
    buy_pb: float = 0.0
    last_price: float = 0.0
    max_triggered_sell_tier: float = 0.0


@dataclass
class BTState:
    cash: float
    holdings: Dict[str, BTHolding] = field(default_factory=dict)

    def holding_cost(self) -> float:
        return sum(h.total_cost for h in self.holdings.values())

    def market_value(self, prices: Dict[str, float]) -> float:
        """按当日报价估值；停牌无报价沿用 last_price，完全无历史报价才回退 avg_cost。"""
        total = 0.0
        for code, h in self.holdings.items():
            p = prices.get(code)
            if p is not None and p > 0:
                h.last_price = float(p)
                total += float(p) * h.quantity
            else:
                fallback = h.last_price if h.last_price > 0 else h.avg_cost
                total += fallback * h.quantity
        return total

    def total_nav(self, prices: Dict[str, float]) -> float:
        return self.cash + self.market_value(prices)


@dataclass
class BacktestResult:
    backtest_id: int
    nav_records: List[Dict]
    trade_records: List[Dict]
    final_nav: float
    return_pct: float
    max_drawdown_pct: float
    error: str = ""
    position_records: List[Dict] = field(default_factory=list)
    summary_metrics: Dict[str, Any] = field(default_factory=dict)
    effective_params: Dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False


# ── Data range detection ──

def detect_backtest_data_range(market_db_path: str) -> Dict[str, Any]:
    """探测 market.db 可用的全市场 PIT 与旧估值回测区间。"""
    info: Dict[str, Any] = {
        "pit_available": False,
        "legacy_available": False,
        "recommended_mode": "legacy_daily_valuation",
        "pit_start": None,
        "pit_end": None,
        "pit_stock_count": 0,
        "legacy_start": None,
        "legacy_end": None,
        "legacy_stock_count": 0,
        "recommended_start": "2024-03-01",
        "recommended_end": "2024-12-31",
    }
    if not market_db_path or not os.path.exists(market_db_path):
        return info

    conn = _open_readonly(market_db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        if "market_raw_daily" in tables and "tdx_financial_history" in tables:
            px_row = conn.execute("SELECT MIN(trade_date), MAX(trade_date) FROM market_raw_daily WHERE close > 0").fetchone()
            fin_row = conn.execute("SELECT MIN(period_end), MAX(period_end), COUNT(DISTINCT ts_code) FROM tdx_financial_history").fetchone()
            if px_row and px_row[0] and fin_row and fin_row[0]:
                px_min, px_max = str(px_row[0])[:10], str(px_row[1])[:10]
                # 需要至少 1 年前置行情计算 1 年低点，从财报起始年后 1 年或行情起始+1年起算
                try:
                    start_dt = max(
                        datetime.strptime(px_min, "%Y-%m-%d") + timedelta(days=365),
                        datetime.strptime(str(fin_row[0])[:10], "%Y-%m-%d") + timedelta(days=120),
                    )
                    pit_start = min(start_dt.strftime("%Y-%m-%d"), px_max)
                except ValueError:
                    pit_start = px_min
                cnt_row = conn.execute(
                    "SELECT COUNT(DISTINCT ts_code) FROM market_raw_daily WHERE trade_date = ?",
                    (px_max,),
                ).fetchone()
                info["pit_available"] = True
                info["pit_start"] = pit_start
                info["pit_end"] = px_max
                info["pit_stock_count"] = int(cnt_row[0] or fin_row[2] or 0)
                info["recommended_mode"] = "pit_full"
                # 默认建议近 3 年区间
                try:
                    three_y = (datetime.strptime(px_max, "%Y-%m-%d") - timedelta(days=365 * 3)).strftime("%Y-%m-%d")
                    info["recommended_start"] = max(pit_start, three_y)
                except ValueError:
                    info["recommended_start"] = pit_start
                info["recommended_end"] = px_max

        if "daily_valuation" in tables:
            dv_row = conn.execute("SELECT MIN(trade_date), MAX(trade_date), COUNT(DISTINCT ts_code) FROM daily_valuation").fetchone()
            if dv_row and dv_row[0]:
                info["legacy_available"] = True
                info["legacy_start"] = str(dv_row[0])[:10]
                info["legacy_end"] = str(dv_row[1])[:10]
                info["legacy_stock_count"] = int(dv_row[2] or 0)
                if not info["pit_available"]:
                    info["recommended_start"] = info["legacy_start"]
                    info["recommended_end"] = info["legacy_end"]
    except Exception as e:
        logger.warning(f"detect_backtest_data_range 失败: {e}")
    finally:
        conn.close()
    return info


# ── Legacy & shared data helpers ──

def _get_trading_dates(market_db: str, start_date: str, end_date: str, table: str = "daily_price") -> List[str]:
    conn = _open_readonly(market_db)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        target_table = table if table in tables else ("market_raw_daily" if "market_raw_daily" in tables else "daily_price")
        if target_table not in tables:
            return []
        c = conn.cursor()
        c.execute(
            f"SELECT DISTINCT trade_date FROM {target_table} "
            "WHERE trade_date >= ? AND trade_date <= ? ORDER BY trade_date",
            (start_date, end_date),
        )
        dates = [str(r[0])[:10] for r in c.fetchall()]
    finally:
        conn.close()
    return dates


def _get_monthly_rebalance_dates(trading_dates: List[str]) -> List[str]:
    """Return the last trading day of each month."""
    monthly: Dict[str, str] = {}
    for d in trading_dates:
        ym = d[:7]
        monthly[ym] = d
    return sorted(monthly.values())


def _get_rebalance_dates(trading_dates: List[str], freq: str = "monthly") -> List[str]:
    monthly = _get_monthly_rebalance_dates(trading_dates)
    if freq == "quarterly":
        # 每季末（3/6/9/12 月）+ 首尾日期保证曲线连续
        picked = []
        for idx, d in enumerate(monthly):
            month = int(d[5:7])
            if idx == 0 or idx == len(monthly) - 1 or month in (3, 6, 9, 12):
                picked.append(d)
        return picked
    return monthly


def _fetch_snapshot(market_db: str, as_of_date: str) -> List[Dict]:
    """Legacy fallback: fetch latest fundamental + price data from daily_valuation + daily_price."""
    conn = _open_readonly(market_db)
    try:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute(
            "SELECT MAX(trade_date) FROM daily_valuation WHERE trade_date <= ?",
            (as_of_date,),
        )
        row = c.fetchone()
        latest_val_date = row[0] if row and row[0] else None
        if not latest_val_date:
            return []

        one_year_ago = (
            datetime.strptime(latest_val_date, "%Y-%m-%d") - timedelta(days=365)
        ).strftime("%Y-%m-%d")

        c.execute(
            """
            SELECT v.ts_code,
                   v.pb,
                   v.pe_ttm,
                   p.close  AS close_price,
                   lows.min_1y_low
            FROM daily_valuation v
            LEFT JOIN daily_price p
                   ON v.ts_code = p.ts_code AND p.trade_date = ?
            LEFT JOIN (
                SELECT ts_code, MIN(low) AS min_1y_low
                FROM daily_price
                WHERE trade_date >= ? AND trade_date <= ?
                  AND ts_code IN (SELECT ts_code FROM daily_valuation WHERE trade_date = ?)
                GROUP BY ts_code
            ) lows ON v.ts_code = lows.ts_code
            WHERE v.trade_date = ?
            """,
            (latest_val_date, one_year_ago, latest_val_date, latest_val_date, latest_val_date),
        )
        rows = [dict(r) for r in c.fetchall()]
    finally:
        conn.close()
    return rows


# ── PIT full-market fast valuation panel ──

def _statutory_effective_date(period_end: str, announce_date: Optional[str]) -> str:
    """财报已知生效日：优先 announce_date，缺失时用法定最晚披露日，严格杜绝未来函数。"""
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


def _load_pit_context(
    market_db: str,
    rebalance_dates: List[str],
    progress_cb: Optional[Callable[[int, str], None]] = None,
) -> Optional[Dict[str, Any]]:
    """一次性预加载 PIT 全市场回测所需的财报状态机、调仓日收盘价及月度最低价。

    通过单次批量查询避免在调仓循环中反复扫描 3GB market.db。
    返回 None 表示库内缺少全市场 PIT 表或无数据，调用方回退 legacy 模式。
    """
    if not rebalance_dates:
        return None
    conn = _open_readonly(market_db)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "market_raw_daily" not in tables or "tdx_financial_history" not in tables:
            return None

        start_date = rebalance_dates[0]
        end_date = rebalance_dates[-1]
        start_year = int(start_date[:4])
        end_year = int(end_date[:4])
        low_win_start = (datetime.strptime(start_date, "%Y-%m-%d") - timedelta(days=370)).strftime("%Y-%m-%d")

        if progress_cb:
            progress_cb(8, "加载全市场无未来函数财报面板...")

        fin_rows = conn.execute(
            """
            SELECT ts_code, period_end, announce_date, bvps, parent_profit, report_shares
            FROM tdx_financial_history
            WHERE period_end >= ? AND period_end <= ?
            """,
            (f"{start_year - 2}-01-01", f"{end_year}-12-31"),
        ).fetchall()
        if not fin_rows:
            return None

        # 按股票构造按披露日单调推进的状态机 (eff_dates, [(bvps, eps_ttm), ...])
        by_code_events: Dict[str, Dict[str, List[Tuple[str, Optional[float], Optional[float], Optional[float]]]]] = {}
        for code, pe, ann, bvps, profit, shares in fin_rows:
            eff = _statutory_effective_date(pe, ann)
            if not eff:
                continue
            bvps_v = float(bvps) if (bvps is not None and math.isfinite(float(bvps)) and float(bvps) > 0) else None
            prof_v = float(profit) if (profit is not None and math.isfinite(float(profit))) else None
            sh_v = float(shares) if (shares is not None and math.isfinite(float(shares)) and float(shares) > 0) else None
            by_code_events.setdefault(str(code), {}).setdefault(eff, []).append((str(pe), bvps_v, prof_v, sh_v))

        fin_series: Dict[str, Tuple[List[str], List[Tuple[Optional[float], Optional[float]]]]] = {}
        for code, dated_events in by_code_events.items():
            disclosed: Dict[str, Tuple[Optional[float], Optional[float], Optional[float]]] = {}
            eff_dates: List[str] = []
            vals: List[Tuple[Optional[float], Optional[float]]] = []
            for eff in sorted(dated_events.keys()):
                for pe, bvps_v, prof_v, sh_v in dated_events[eff]:
                    disclosed[pe] = (bvps_v, prof_v, sh_v)
                latest_pe = max(disclosed.keys())
                cur_bvps, cur_profit, cur_shares = disclosed[latest_pe]

                eps_ttm: Optional[float] = None
                if cur_profit is not None and cur_shares is not None and cur_shares > 0:
                    yr = int(latest_pe[:4])
                    mmdd = latest_pe[5:10]
                    if mmdd == "12-31":
                        ttm_p = cur_profit
                    else:
                        prev_ar = disclosed.get(f"{yr - 1:04d}-12-31")
                        prev_same = disclosed.get(f"{yr - 1:04d}-{mmdd}")
                        if prev_ar and prev_same and prev_ar[1] is not None and prev_same[1] is not None:
                            ttm_p = cur_profit + prev_ar[1] - prev_same[1]
                        else:
                            ttm_p = None
                    if ttm_p is not None:
                        eps_ttm = ttm_p / cur_shares
                eff_dates.append(eff)
                vals.append((cur_bvps, eps_ttm))
            fin_series[code] = (eff_dates, vals)

        if progress_cb:
            progress_cb(18, f"加载 {len(rebalance_dates)} 个调仓日全市场收盘价...")

        cols = {r[1] for r in conn.execute("PRAGMA table_info(market_raw_daily)").fetchall()}
        has_priority = "priority" in cols

        # 一次性加载调仓日全市场收盘价（分批 IN，每批 200 个日期）
        rebal_prices: Dict[str, Dict[str, float]] = {d: {} for d in rebalance_dates}
        for off in range(0, len(rebalance_dates), 200):
            dbatch = rebalance_dates[off:off + 200]
            marks = ",".join("?" * len(dbatch))
            if has_priority:
                rows = conn.execute(
                    f"SELECT ts_code, trade_date, close, priority FROM market_raw_daily "
                    f"WHERE trade_date IN ({marks}) AND close > 0 "
                    f"ORDER BY trade_date, ts_code, priority DESC",
                    dbatch,
                ).fetchall()
                for code, td, close_v, _ in rows:
                    td_s = str(td)[:10]
                    code_s = str(code)
                    if code_s not in rebal_prices[td_s]:
                        rebal_prices[td_s][code_s] = float(close_v)
            else:
                rows = conn.execute(
                    f"SELECT ts_code, trade_date, close FROM market_raw_daily "
                    f"WHERE trade_date IN ({marks}) AND close > 0",
                    dbatch,
                ).fetchall()
                for code, td, close_v in rows:
                    rebal_prices[str(td)[:10]][str(code)] = float(close_v)

        if progress_cb:
            progress_cb(28, "预计算全市场滚动 1 年最低价...")

        # 单次按月聚合各股最低价，后续 O(12) 取过去 12 个月最小 low，大幅提速
        monthly_lows: Dict[str, Dict[str, float]] = {}
        low_rows = conn.execute(
            """
            SELECT ts_code, substr(trade_date, 1, 7) AS ym, MIN(low) AS min_low
            FROM market_raw_daily
            WHERE trade_date >= ? AND trade_date <= ? AND low > 0
            GROUP BY ts_code, substr(trade_date, 1, 7)
            """,
            (low_win_start, end_date),
        ).fetchall()
        for code, ym, mlow in low_rows:
            if mlow and float(mlow) > 0:
                monthly_lows.setdefault(str(code), {})[str(ym)] = float(mlow)

        return {
            "fin_series": fin_series,
            "rebal_prices": rebal_prices,
            "monthly_lows": monthly_lows,
            "universe_count": len(fin_series),
        }
    except Exception as e:
        logger.warning(f"_load_pit_context 失败，将回退 legacy 模式: {e}")
        return None
    finally:
        conn.close()


def _trailing_12_months(ym: str) -> List[str]:
    year, month = int(ym[:4]), int(ym[5:7])
    out = []
    for i in range(12):
        m = month - i
        y = year
        while m <= 0:
            m += 12
            y -= 1
        out.append(f"{y:04d}-{m:02d}")
    return out


def _build_pit_snapshot_for_date(pit_ctx: Dict[str, Any], rebal_date: str) -> List[Dict]:
    prices_on_day = pit_ctx["rebal_prices"].get(rebal_date) or {}
    if not prices_on_day:
        return []
    fin_series = pit_ctx["fin_series"]
    monthly_lows = pit_ctx["monthly_lows"]
    yms = _trailing_12_months(rebal_date[:7])

    rows: List[Dict] = []
    for code, close_p in prices_on_day.items():
        if close_p <= 0:
            continue
        pb = None
        pe_ttm = None
        fs = fin_series.get(code)
        if fs:
            eff_dates, vals = fs
            idx = bisect.bisect_right(eff_dates, rebal_date) - 1
            if idx >= 0:
                bvps, eps_ttm = vals[idx]
                if bvps and bvps > 0:
                    pb = round(close_p / bvps, 4)
                if eps_ttm is not None and eps_ttm != 0:
                    pe_ttm = round(close_p / eps_ttm, 4)

        m_map = monthly_lows.get(code)
        min_1y = None
        if m_map:
            lows = [m_map[ym] for ym in yms if ym in m_map]
            if lows:
                min_1y = min(lows)

        rows.append({
            "ts_code": code,
            "pb": pb,
            "pe_ttm": pe_ttm,
            "close_price": close_p,
            "min_1y_low": min_1y,
        })
    return rows


def _fetch_industry(user_db: str, ts_codes: List[str]) -> Dict[str, Dict]:
    """Return {ts_code: {industry(anchor), tdx_l1, name}} from stock_industry."""
    if not ts_codes or not os.path.exists(user_db):
        return {}
    unique = list(dict.fromkeys(str(c) for c in ts_codes if c))
    conn = _open_readonly(user_db)
    result: Dict[str, Dict] = {}
    try:
        c = conn.cursor()
        for off in range(0, len(unique), 400):
            batch = unique[off:off + 400]
            placeholders = ",".join("?" * len(batch))
            c.execute(
                f"SELECT ts_code, anchor_industry, tdx_l1, name "
                f"FROM stock_industry WHERE ts_code IN ({placeholders})",
                batch,
            )
            for r in c.fetchall():
                result[r[0]] = {
                    "industry": r[1] or r[2] or "",
                    "tdx_l1": r[2] or "",
                    "name": r[3] or "",
                }
    finally:
        conn.close()
    return result


# ── Benchmark & Market PB helpers ──

def _fetch_market_pb_map(market_db: str) -> Dict[str, float]:
    """一次性加载 market_monthly / csindex_history_monthly 的月度 PB 映射 {YYYY-MM: pb}。"""
    out: Dict[str, float] = {}
    if not os.path.exists(market_db):
        return out
    conn = _open_readonly(market_db)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "market_monthly" in tables:
            for ym, pb in conn.execute("SELECT year_month, pb_close FROM market_monthly WHERE pb_close > 0").fetchall():
                out[str(ym)[:7]] = float(pb)
    except Exception as e:
        logger.warning(f"_fetch_market_pb_map failed: {e}")
    finally:
        conn.close()
    return out


def _fetch_market_pb(market_db: str, as_of_date: str) -> Optional[float]:
    """Fetch the latest market-wide PB from market_monthly on or before as_of_date."""
    try:
        conn = _open_readonly(market_db)
        try:
            c = conn.cursor()
            ym = as_of_date[:7]
            c.execute(
                "SELECT pb_close FROM market_monthly WHERE year_month <= ? ORDER BY year_month DESC LIMIT 1",
                (ym,),
            )
            row = c.fetchone()
        finally:
            conn.close()
        if row and row[0]:
            return float(row[0])
    except Exception as e:
        logger.warning(f"_fetch_market_pb failed for {as_of_date}: {e}")
    return None


def _lookup_pb_on_or_before(pb_map: Dict[str, float], as_of_date: str) -> Optional[float]:
    if not pb_map:
        return None
    ym = as_of_date[:7]
    if ym in pb_map:
        return pb_map[ym]
    earlier = [k for k in pb_map.keys() if k <= ym]
    if earlier:
        return pb_map[max(earlier)]
    return None


def _fetch_benchmark_series(market_db: str, rebalance_dates: List[str]) -> Tuple[Dict[str, float], str]:
    """获取同期基准收盘价并归一化为基准=100。优先沪深300/上证指数，回退全市场 PB 指数。"""
    if not rebalance_dates or not os.path.exists(market_db):
        return {}, ""

    conn = _open_readonly(market_db)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table in ("market_raw_daily", "daily_price"):
            if table not in tables:
                continue
            for idx_code, idx_name in (("000300.SH", "沪深300"), ("000001.SH", "上证指数"), ("399300.SZ", "沪深300")):
                rows = conn.execute(
                    f"SELECT trade_date, close FROM {table} "
                    "WHERE ts_code = ? AND trade_date >= ? AND trade_date <= ? AND close > 0 "
                    "ORDER BY trade_date",
                    (idx_code, rebalance_dates[0], rebalance_dates[-1]),
                ).fetchall()
                if len(rows) >= max(2, len(rebalance_dates) // 2):
                    dates_list = [str(r[0])[:10] for r in rows]
                    closes_list = [float(r[1]) for r in rows]
                    series: Dict[str, float] = {}
                    base_val = None
                    for rd in rebalance_dates:
                        pos = bisect.bisect_right(dates_list, rd) - 1
                        if pos >= 0:
                            val = closes_list[pos]
                            if base_val is None:
                                base_val = val
                            series[rd] = round(val / base_val * 100.0, 2)
                    if series:
                        return series, idx_name

        # 回退：使用 market_monthly 的 total_mv_high 或 pb_close 归一化作为全A参考基准
        if "market_monthly" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(market_monthly)").fetchall()}
            metric = "total_mv_high" if "total_mv_high" in cols else "pb_close"
            rows = conn.execute(
                f"SELECT year_month, {metric} FROM market_monthly WHERE {metric} > 0 ORDER BY year_month"
            ).fetchall()
            if rows:
                ym_list = [str(r[0])[:7] for r in rows]
                val_list = [float(r[1]) for r in rows]
                series = {}
                base_val = None
                for rd in rebalance_dates:
                    pos = bisect.bisect_right(ym_list, rd[:7]) - 1
                    if pos >= 0:
                        val = val_list[pos]
                        if base_val is None:
                            base_val = val
                        series[rd] = round(val / base_val * 100.0, 2)
                if series:
                    return series, "全A总市值基准" if metric == "total_mv_high" else "全A估值基准"
    except Exception as e:
        logger.warning(f"_fetch_benchmark_series failed: {e}")
    finally:
        conn.close()
    return {}, ""


# ── Config helper ──

def _parse_config(strategy_config: Dict, project_root: str = "") -> Dict:
    """Flatten nested YAML structure into params dict + load scoring.yaml anchors/weights."""
    import yaml as _yaml

    buy_rules = strategy_config.get("buy_rules", {}) or {}
    sell_rules = strategy_config.get("sell_rules", {}) or {}
    other_rules = strategy_config.get("other_rules", {}) or {}
    entry = buy_rules.get("entry", {}) or {}
    batch = buy_rules.get("batch", {}) or {}
    limits = buy_rules.get("position_limits", {}) or {}
    sell_method = sell_rules.get("method", "from_1y_low")
    sell_thresholds = (sell_rules.get(sell_method, {}) or {}).get("thresholds", [])

    sell_rise_pct = float(sell_thresholds[0].get("rise_pct", 100)) if sell_thresholds else 100.0

    anchors: Dict[str, float] = {}
    default_anchor = 1.0
    scoring_pos_cfg: Optional[Dict[str, Any]] = None
    if project_root:
        scoring_path = os.path.join(project_root, "config", "scoring.yaml")
        if os.path.exists(scoring_path):
            try:
                with open(scoring_path, "r", encoding="utf-8") as f:
                    scoring_cfg = _yaml.safe_load(f) or {}
                scoring_pos_cfg = scoring_cfg.get("positives", {}) or {}
                pb_cfg = scoring_pos_cfg.get("pb", {}) or {}
                default_anchor = float(pb_cfg.get("anchor_default", 1.0))
                raw_anchors = pb_cfg.get("anchors_by_industry", {}) or {}
                anchors = {str(k): float(v) for k, v in raw_anchors.items()}
            except Exception as e:
                logger.warning(f"Failed to load scoring.yaml anchors: {e}")

    return {
        "buy_pb_max": float(entry.get("max_pb", 2.0)),
        "buy_pe_max": float(entry.get("max_pe", 20.0)),
        "market_pb_halt": float(entry.get("market_pb_halt", 2.5)),
        "min_score": float(entry["min_score"]) if entry.get("min_score") is not None else None,
        "sell_method": sell_method,
        "sell_rise_pct": sell_rise_pct,
        "sell_thresholds": sell_thresholds,
        "anchors_by_industry": anchors,
        "default_pb_anchor": default_anchor,
        "scoring_pos_cfg": scoring_pos_cfg,
        "high_pb_threshold": float(batch.get("high_pb_threshold", 1.5)),
        "high_pb_drop_pct": float(batch.get("high_pb_drop_pct", 20.0)),
        "low_pb_drop_pct": float(batch.get("low_pb_drop_pct", 10.0)),
        "max_industry_pct": float(limits.get("max_industry_pct", 3.0)),
        "max_total_pct": float(limits.get("max_total_position_pct", 66.7)),
        "per_stock_pct": float(limits.get("max_industry_pct", 3.0)),
        "max_stocks": int(limits.get("min_portfolio_count", 30)) * 2,
        "no_chase_rise": bool(other_rules.get("no_chase_rise", False)),
        "max_chase_rise_pct": float(other_rules.get("max_chase_rise_pct", 50.0)),
    }


# ── Strategy logic ──

def _compute_signals(
    snapshot: List[Dict],
    holdings: Dict[str, BTHolding],
    industry_map: Dict[str, Dict],
    params: Dict,
    market_pb: Optional[float] = None,
) -> List[Dict]:
    signals = []

    sell_thresholds = params.get("sell_thresholds", [])
    anchors = params["anchors_by_industry"]
    default_anchor = params["default_pb_anchor"]
    buy_pb_max = params["buy_pb_max"]
    buy_pe_max = params.get("buy_pe_max", 20.0)
    market_pb_halt = params.get("market_pb_halt", 2.5)
    no_chase_rise = bool(params.get("no_chase_rise", False))
    max_chase_rise_pct = float(params.get("max_chase_rise_pct", 50.0))
    scoring_pos_cfg = params.get("scoring_pos_cfg")

    three_good_fn = None
    if scoring_pos_cfg:
        try:
            import build_portfolio as bp_mod
            three_good_fn = bp_mod.calc_three_good_score
        except Exception:
            three_good_fn = None

    market_halted = bool(market_pb is not None and market_pb > market_pb_halt)

    for row in snapshot:
        ts_code = row["ts_code"]
        pb = row.get("pb")
        pe_ttm = row.get("pe_ttm")
        close_price = row.get("close_price")
        min_1y_low = row.get("min_1y_low")

        if not close_price or close_price <= 0:
            continue

        is_held = ts_code in holdings and holdings[ts_code].quantity > 0

        if (pb is None or pb <= 0) and not is_held:
            continue

        info = industry_map.get(ts_code, {})
        industry = info.get("industry", "")
        name = info.get("name", "")

        anchor = anchors.get(industry, default_anchor)
        pb_ratio = pb / anchor if (pb and pb > 0 and anchor and anchor > 0) else None

        rise_pct = None
        if min_1y_low and min_1y_low > 0 and close_price > 0:
            rise_pct = (close_price - min_1y_low) / min_1y_low * 100

        sell_method = params.get("sell_method", "from_1y_low")
        sell_ratio = 0.5
        matched_th = None

        if is_held:
            holding = holdings[ts_code]
            holding_buy_pb = holding.buy_pb
            triggered_tier = float(getattr(holding, "max_triggered_sell_tier", 0.0) or 0.0)
            if sell_method == "from_buy_pb":
                gain_basis = (
                    (close_price - holding.avg_cost) / holding.avg_cost * 100
                    if holding.avg_cost > 0
                    else rise_pct
                )
                for th in sorted(sell_thresholds, key=lambda t: float(t.get("buy_pb_max", 99))):
                    if holding_buy_pb <= float(th.get("buy_pb_max", 99)):
                        if gain_basis is not None and gain_basis >= float(th.get("rise_pct", 100)):
                            th_pct = float(th.get("rise_pct", 100))
                            if th_pct > triggered_tier:
                                matched_th = th
                        break
            else:
                if rise_pct is not None:
                    for th in sorted(
                        sell_thresholds, key=lambda t: float(t.get("rise_pct", 100)), reverse=True
                    ):
                        th_pct = float(th.get("rise_pct", 100))
                        if rise_pct >= th_pct:
                            if th_pct > triggered_tier:
                                matched_th = th
                            break

            if matched_th is not None:
                sell_ratio = float(matched_th.get("sell_ratio", 0.5))
                sig = "SELL_CANDIDATE"
                reason = (
                    f"PB桶≤{matched_th.get('buy_pb_max')},涨幅{(rise_pct or 0):.1f}%≥{matched_th.get('rise_pct')}%"
                    if sell_method == "from_buy_pb"
                    else f"离低点{rise_pct:.1f}%≥{matched_th.get('rise_pct')}%"
                )
            else:
                sig, reason = "HOLD", "持有中"
                sell_ratio = 0
        else:
            sell_ratio = 0
            if market_halted:
                sig = "SKIP"
                reason = f"市场PB={market_pb:.2f}>暂停线{market_pb_halt}"
            elif pe_ttm is None or pe_ttm <= 0 or pe_ttm >= buy_pe_max:
                sig = "SKIP"
                reason = f"PE={'N/A' if not pe_ttm else f'{pe_ttm:.1f}'}不满足(<{buy_pe_max})"
            elif _is_st_name(name):
                sig = "SKIP"
                reason = f"ST/退市股票({name})禁止买入"
            elif no_chase_rise and rise_pct is not None and rise_pct > max_chase_rise_pct:
                sig = "SKIP"
                reason = f"不追涨: 离低点涨{rise_pct:.1f}%>{max_chase_rise_pct:.0f}%"
            elif pb_ratio and pb_ratio <= 1.0 and pb <= buy_pb_max:
                sig = "BUY_CANDIDATE"
                reason = f"PB={pb:.2f},PB比={pb_ratio:.2f},PE={pe_ttm:.1f}"
            else:
                sig = "SKIP"
                reason = f"PB={pb:.2f}不满足买入"

        if three_good_fn is not None and sig == "BUY_CANDIDATE":
            try:
                tg = three_good_fn(pb, pe_ttm, rise_pct, industry, scoring_pos_cfg, pe_is_loss=(pe_ttm is not None and pe_ttm <= 0))
                score = float(tg) if tg is not None else (round(100 * (1 - (pb_ratio or 1.0)), 1) if pb_ratio else 0)
            except Exception:
                score = round(100 * (1 - (pb_ratio or 1.0)), 1) if pb_ratio else 0
        else:
            score = round(100 * (1 - (pb_ratio or 1.0)), 1) if pb_ratio else 0

        sig_dict: Dict[str, Any] = {
            "ts_code": ts_code,
            "name": name,
            "industry": industry,
            "signal": sig,
            "score": score,
            "pb": pb,
            "pe_ttm": pe_ttm,
            "pb_anchor": anchor,
            "pb_ratio": pb_ratio,
            "close_price": close_price,
            "min_1y_low": min_1y_low,
            "rise_from_1y_low_pct": rise_pct,
            "reason": reason,
        }
        if sig == "SELL_CANDIDATE" and matched_th is not None:
            sig_dict["sell_ratio"] = sell_ratio
            sig_dict["sell_threshold_pct"] = float(matched_th.get("rise_pct", 100))
        signals.append(sig_dict)

    return signals


def _apply_decisions(
    state: BTState,
    signals: List[Dict],
    date: str,
    params: Dict,
    trade_records: List[Dict],
    prices: Dict[str, float],
    market_halted: bool = False,
) -> None:
    """Apply buy/sell/add-position decisions to state in-place."""
    max_industry_pct = params["max_industry_pct"]
    max_total_pct = params["max_total_pct"]
    max_stocks = params["max_stocks"]
    per_stock_pct = params["per_stock_pct"]
    high_pb_threshold = params["high_pb_threshold"]
    high_pb_drop_pct = params["high_pb_drop_pct"]
    low_pb_drop_pct = params["low_pb_drop_pct"]

    def _total_assets() -> float:
        return state.total_nav(prices)

    def _holding_mkt_val(code: str, holding: BTHolding) -> float:
        if code in prices and prices[code] and prices[code] > 0:
            return prices[code] * holding.quantity
        fallback = holding.last_price if holding.last_price > 0 else holding.avg_cost
        return fallback * holding.quantity

    # 1. Sells
    for sig in [s for s in signals if s["signal"] == "SELL_CANDIDATE"]:
        code = sig["ts_code"]
        if code not in state.holdings or state.holdings[code].quantity <= 0:
            continue
        h = state.holdings[code]
        price = sig["close_price"]

        sell_ratio = sig.get("sell_ratio", 0.5)
        sell_qty = (int(h.quantity * sell_ratio) // 100) * 100
        if sell_qty <= 0:
            sell_qty = h.quantity
        if sell_qty > h.quantity:
            sell_qty = h.quantity

        gross = price * sell_qty
        tax = round(gross * STAMP_TAX_RATE, 2)
        comm = max(round(gross * COMMISSION_RATE, 2), MIN_COMMISSION)
        state.cash += gross - tax - comm

        if sell_qty >= h.quantity:
            del state.holdings[code]
        else:
            h.quantity -= sell_qty
            h.total_cost = h.avg_cost * h.quantity
            tier_pct = sig.get("sell_threshold_pct")
            if tier_pct is not None:
                h.max_triggered_sell_tier = max(h.max_triggered_sell_tier, float(tier_pct))

        trade_records.append({
            "date": date, "ts_code": code, "name": sig["name"], "industry": h.industry or sig.get("industry", ""),
            "action": "SELL", "quantity": sell_qty, "price": price,
            "amount": round(gross, 2), "commission": comm, "stamp_tax": tax,
            "reason_text": sig["reason"],
        })

    # 2. Buys (sorted by score desc, then pb_ratio asc)
    buy_sigs = sorted(
        [s for s in signals if s["signal"] == "BUY_CANDIDATE"],
        key=lambda x: (-x.get("score", 0), x.get("pb_ratio") or 999.0),
    )
    for sig in buy_sigs:
        if len(state.holdings) >= max_stocks:
            break
        code = sig["ts_code"]
        if code in state.holdings:
            continue
        price = sig["close_price"]
        total_assets = _total_assets()
        target = total_assets * (per_stock_pct / 100.0)

        industry = sig["industry"]
        ind_mkt = sum(
            _holding_mkt_val(c, h)
            for c, h in state.holdings.items() if h.industry == industry
        )
        if total_assets > 0 and (ind_mkt + target) / total_assets * 100 > max_industry_pct:
            continue

        pos_mkt = state.market_value(prices)
        if total_assets > 0 and (pos_mkt + target) / total_assets * 100 > max_total_pct:
            break

        qty = int(target / price / 100) * 100
        if qty <= 0:
            continue
        gross = qty * price
        comm = max(round(gross * COMMISSION_RATE, 2), MIN_COMMISSION)
        if state.cash < gross + comm:
            continue

        state.cash -= gross + comm
        state.holdings[code] = BTHolding(
            ts_code=code, name=sig["name"], industry=industry,
            quantity=qty, avg_cost=price, total_cost=gross, batch_count=1,
            buy_pb=float(sig.get("pb") or 0.0),
            last_price=price,
        )
        trade_records.append({
            "date": date, "ts_code": code, "name": sig["name"], "industry": industry,
            "action": "BUY", "quantity": qty, "price": price,
            "amount": round(gross, 2), "commission": comm, "stamp_tax": 0,
            "reason_text": sig["reason"],
        })

    # 3. Add-position for HOLD
    if not market_halted:
        for sig in [s for s in signals if s["signal"] == "HOLD"]:
            code = sig["ts_code"]
            if code not in state.holdings or state.holdings[code].quantity <= 0:
                continue
            h = state.holdings[code]
            price = sig["close_price"]
            pb = sig.get("pb") or 0
            required_drop = high_pb_drop_pct if pb > high_pb_threshold else low_pb_drop_pct
            actual_drop = (h.avg_cost - price) / h.avg_cost * 100 if h.avg_cost > 0 else 0
            if actual_drop < required_drop:
                continue

            total_assets = _total_assets()
            target = total_assets * (per_stock_pct / 100.0)

            ind_mkt = sum(
                _holding_mkt_val(c, hh)
                for c, hh in state.holdings.items() if hh.industry == h.industry
            )
            if total_assets > 0 and (ind_mkt + target) / total_assets * 100 > max_industry_pct:
                continue

            pos_mkt = state.market_value(prices)
            if total_assets > 0 and (pos_mkt + target) / total_assets * 100 > max_total_pct:
                continue

            qty = int(target / price / 100) * 100
            if qty <= 0:
                continue
            gross = qty * price
            comm = max(round(gross * COMMISSION_RATE, 2), MIN_COMMISSION)
            if state.cash < gross + comm:
                continue

            state.cash -= gross + comm
            new_qty = h.quantity + qty
            h.avg_cost = (h.total_cost + gross) / new_qty
            h.total_cost += gross
            h.quantity = new_qty
            h.batch_count += 1
            h.last_price = price
            trade_records.append({
                "date": date, "ts_code": code, "name": sig["name"], "industry": h.industry or sig.get("industry", ""),
                "action": "BUY", "quantity": qty, "price": price,
                "amount": round(gross, 2), "commission": comm, "stamp_tax": 0,
                "reason_text": f"加仓: 跌{actual_drop:.1f}%≥{required_drop}%",
            })


def _max_drawdown(navs: List[float]) -> float:
    if len(navs) < 2:
        return 0.0
    peak, max_dd = navs[0], 0.0
    for nav in navs:
        if nav > peak:
            peak = nav
        dd = (peak - nav) / peak * 100
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 2)


def _compute_advanced_metrics(
    nav_records: List[Dict],
    trade_records: List[Dict],
    final_holdings: Dict[str, BTHolding],
    last_prices: Dict[str, float],
    init_cash: float,
    start_date: str,
    end_date: str,
    benchmark_name: str,
) -> Dict[str, Any]:
    """计算年化收益率、超额 Alpha、夏普/卡玛比率、胜率、平均仓位与总税费。"""
    if not nav_records:
        return {}

    final_nav = nav_records[-1]["total_nav"]
    return_pct = round((final_nav - init_cash) / init_cash * 100, 2) if init_cash > 0 else 0.0
    navs = [r["total_nav"] for r in nav_records]
    max_dd = _max_drawdown(navs)

    # 年化 CAGR
    try:
        d0 = datetime.strptime(nav_records[0]["date"], "%Y-%m-%d")
        d1 = datetime.strptime(nav_records[-1]["date"], "%Y-%m-%d")
        years = max((d1 - d0).days / 365.25, 1 / 12)
    except ValueError:
        years = max(len(nav_records) / 12.0, 1 / 12)

    cagr_pct = 0.0
    if init_cash > 0 and final_nav > 0:
        cagr_pct = round(((final_nav / init_cash) ** (1.0 / years) - 1.0) * 100, 2)

    # 基准收益与 Alpha
    bm_vals = [r["benchmark_nav"] for r in nav_records if r.get("benchmark_nav") is not None]
    benchmark_return_pct = round(bm_vals[-1] - bm_vals[0], 2) if len(bm_vals) >= 2 else None
    alpha_pct = round(return_pct - benchmark_return_pct, 2) if benchmark_return_pct is not None else None

    # 夏普比率（按期收益率年化，无风险利率 2.0%）
    periods_per_year = max(len(nav_records) / years, 1.0)
    period_rets = []
    for i in range(1, len(navs)):
        if navs[i - 1] > 0:
            period_rets.append((navs[i] - navs[i - 1]) / navs[i - 1])
    sharpe_ratio = None
    if len(period_rets) >= 2:
        mean_r = sum(period_rets) / len(period_rets)
        var_r = sum((r - mean_r) ** 2 for r in period_rets) / (len(period_rets) - 1)
        std_r = math.sqrt(var_r)
        if std_r > 1e-9:
            rf_per_period = 0.02 / periods_per_year
            sharpe_ratio = round(((mean_r - rf_per_period) / std_r) * math.sqrt(periods_per_year), 2)

    calmar_ratio = round(cagr_pct / max_dd, 2) if max_dd > 0 else None

    avg_position_pct = round(sum(r["position_pct"] for r in nav_records) / len(nav_records), 1)
    max_holdings = max(r["holding_count"] for r in nav_records)
    avg_holdings = round(sum(r["holding_count"] for r in nav_records) / len(nav_records), 1)

    buy_trades = [t for t in trade_records if t["action"] == "BUY"]
    sell_trades = [t for t in trade_records if t["action"] == "SELL"]
    total_commission = round(sum(float(t.get("commission") or 0) for t in trade_records), 2)
    total_stamp_tax = round(sum(float(t.get("stamp_tax") or 0) for t in trade_records), 2)
    total_fees = round(total_commission + total_stamp_tax, 2)

    # 按标的估算胜率与盈亏比（总卖出 + 期末市值 - 总买入 - 税费）
    by_stock: Dict[str, Dict[str, float]] = {}
    for t in trade_records:
        st = by_stock.setdefault(t["ts_code"], {"buy": 0.0, "sell": 0.0, "fees": 0.0})
        if t["action"] == "BUY":
            st["buy"] += float(t.get("amount") or 0)
        else:
            st["sell"] += float(t.get("amount") or 0)
        st["fees"] += float(t.get("commission") or 0) + float(t.get("stamp_tax") or 0)
    for code, h in final_holdings.items():
        p = last_prices.get(code) or h.last_price or h.avg_cost
        st = by_stock.setdefault(code, {"buy": 0.0, "sell": 0.0, "fees": 0.0})
        st["sell"] += p * h.quantity

    wins, losses = [], []
    for st in by_stock.values():
        pnl = st["sell"] - st["buy"] - st["fees"]
        if pnl > 0:
            wins.append(pnl)
        elif pnl < 0:
            losses.append(abs(pnl))
    total_stocks_traded = len(wins) + len(losses)
    win_rate_pct = round(len(wins) / total_stocks_traded * 100, 1) if total_stocks_traded > 0 else None
    profit_loss_ratio = (
        round((sum(wins) / len(wins)) / (sum(losses) / len(losses)), 2)
        if wins and losses
        else None
    )

    return {
        "final_nav": round(final_nav, 2),
        "return_pct": return_pct,
        "cagr_pct": cagr_pct,
        "max_drawdown_pct": max_dd,
        "benchmark_name": benchmark_name,
        "benchmark_return_pct": benchmark_return_pct,
        "alpha_pct": alpha_pct,
        "sharpe_ratio": sharpe_ratio,
        "calmar_ratio": calmar_ratio,
        "avg_position_pct": avg_position_pct,
        "max_holdings": max_holdings,
        "avg_holdings": avg_holdings,
        "buy_count": len(buy_trades),
        "sell_count": len(sell_trades),
        "trade_count": len(trade_records),
        "nav_count": len(nav_records),
        "stocks_traded": total_stocks_traded,
        "win_rate_pct": win_rate_pct,
        "profit_loss_ratio": profit_loss_ratio,
        "total_commission": total_commission,
        "total_stamp_tax": total_stamp_tax,
        "total_fees": total_fees,
    }


# ── Main entry point ──

def run_backtest(
    backtest_id: int,
    strategy_id: str,
    start_date: str,
    end_date: str,
    init_cash: float,
    market_db_path: str,
    user_db_path: str,
    project_root: str,
    params_override: Optional[Dict[str, Any]] = None,
    rebalance_freq: str = "monthly",
    data_mode: str = "auto",
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> BacktestResult:
    """
    Run a historical backtest simulation (full-market PIT preferred, legacy fallback).
    """
    import yaml

    config_path = os.path.join(project_root, "config", "strategies", f"{strategy_id}.yaml")
    config: Dict[str, Any] = {}
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}

    if params_override:
        config = _deep_merge(config, params_override)

    params = _parse_config(config, project_root)
    effective_params_snapshot = {
        "strategy_id": strategy_id,
        "rebalance_freq": rebalance_freq,
        "data_mode_requested": data_mode,
        "config": config,
    }

    if progress_cb:
        progress_cb(4, "读取交易日历与策略参数...")

    use_pit = False
    pit_ctx = None
    if data_mode in ("auto", "pit_full"):
        trading_dates = _get_trading_dates(market_db_path, start_date, end_date, table="market_raw_daily")
        if trading_dates:
            rebalance_dates = _get_rebalance_dates(trading_dates, rebalance_freq)
            pit_ctx = _load_pit_context(market_db_path, rebalance_dates, progress_cb=progress_cb)
            if pit_ctx:
                use_pit = True
        if data_mode == "pit_full" and not use_pit:
            return BacktestResult(
                backtest_id=backtest_id,
                nav_records=[], trade_records=[],
                final_nav=init_cash, return_pct=0.0, max_drawdown_pct=0.0,
                error="未检测到全市场 PIT 历史数据（market_raw_daily / tdx_financial_history）",
                effective_params=effective_params_snapshot,
            )

    if not use_pit:
        trading_dates = _get_trading_dates(market_db_path, start_date, end_date, table="daily_price")
        if not trading_dates:
            return BacktestResult(
                backtest_id=backtest_id,
                nav_records=[], trade_records=[],
                final_nav=init_cash, return_pct=0.0, max_drawdown_pct=0.0,
                error=f"No trading dates found between {start_date} and {end_date}",
                effective_params=effective_params_snapshot,
            )
        rebalance_dates = _get_rebalance_dates(trading_dates, rebalance_freq)

    data_mode_used = "pit_full" if use_pit else "legacy_daily_valuation"
    effective_params_snapshot["data_mode_used"] = data_mode_used

    # 预加载行业映射、月度大盘 PB、基准序列
    pb_map = _fetch_market_pb_map(market_db_path)
    benchmark_series, benchmark_name = _fetch_benchmark_series(market_db_path, rebalance_dates)

    all_industry_map: Dict[str, Dict] = {}
    if use_pit and pit_ctx:
        all_industry_map = _fetch_industry(user_db_path, list(pit_ctx["fin_series"].keys()))

    state = BTState(cash=init_cash)
    nav_records: List[Dict] = []
    trade_records: List[Dict] = []
    position_records: List[Dict] = []
    last_prices: Dict[str, float] = {}
    peak_nav = init_cash
    universe_seen: set = set()

    total_steps = max(len(rebalance_dates), 1)
    for step_idx, rebal_date in enumerate(rebalance_dates):
        if cancel_event and cancel_event.is_set():
            return BacktestResult(
                backtest_id=backtest_id,
                nav_records=nav_records,
                trade_records=trade_records,
                final_nav=nav_records[-1]["total_nav"] if nav_records else init_cash,
                return_pct=0.0,
                max_drawdown_pct=_max_drawdown([r["total_nav"] for r in nav_records]),
                error="回测已取消",
                position_records=position_records,
                effective_params=effective_params_snapshot,
                cancelled=True,
            )

        if progress_cb:
            pct = 30 + int((step_idx + 1) / total_steps * 65)
            progress_cb(min(pct, 95), f"模拟调仓 {rebal_date} ({step_idx + 1}/{total_steps})")

        try:
            if use_pit and pit_ctx:
                snapshot = _build_pit_snapshot_for_date(pit_ctx, rebal_date)
                industry_map = all_industry_map
            else:
                snapshot = _fetch_snapshot(market_db_path, rebal_date)
                if not snapshot:
                    continue
                industry_map = _fetch_industry(user_db_path, [r["ts_code"] for r in snapshot])

            if not snapshot:
                continue

            for r in snapshot:
                universe_seen.add(r["ts_code"])

            market_pb = _lookup_pb_on_or_before(pb_map, rebal_date)
            prices = {
                r["ts_code"]: r["close_price"]
                for r in snapshot
                if r.get("close_price") and r["close_price"] > 0
            }
            last_prices.update(prices)

            market_halted = bool(
                market_pb is not None and market_pb > params.get("market_pb_halt", 2.5)
            )
            signals = _compute_signals(snapshot, state.holdings, industry_map, params, market_pb)
            _apply_decisions(
                state, signals, rebal_date, params, trade_records, prices,
                market_halted=market_halted,
            )

            mkt_val = state.market_value(prices)
            total_nav = state.cash + mkt_val
            if total_nav > peak_nav:
                peak_nav = total_nav
            cur_dd = round((peak_nav - total_nav) / peak_nav * 100, 2) if peak_nav > 0 else 0.0
            pos_pct = round(mkt_val / total_nav * 100, 1) if total_nav > 0 else 0.0

            nav_records.append({
                "date": rebal_date,
                "total_nav": round(total_nav, 2),
                "cash": round(state.cash, 2),
                "market_value": round(mkt_val, 2),
                "position_pct": pos_pct,
                "holding_count": len(state.holdings),
                "benchmark_nav": benchmark_series.get(rebal_date),
                "market_pb": round(market_pb, 3) if market_pb is not None else None,
                "drawdown_pct": cur_dd,
            })

            # 记录当期持仓快照
            for code, h in state.holdings.items():
                px = prices.get(code) or h.last_price or h.avg_cost
                position_records.append({
                    "date": rebal_date,
                    "ts_code": code,
                    "name": h.name,
                    "industry": h.industry,
                    "quantity": h.quantity,
                    "avg_cost": round(h.avg_cost, 4),
                    "market_value": round(px * h.quantity, 2),
                    "batch_count": h.batch_count,
                })
        except Exception as e:
            logger.error(f"Error on rebalance date {rebal_date}: {e}", exc_info=True)
            continue

    if not nav_records:
        return BacktestResult(
            backtest_id=backtest_id,
            nav_records=[], trade_records=[],
            final_nav=init_cash, return_pct=0.0, max_drawdown_pct=0.0,
            error=f"在 {start_date} ~ {end_date} 期间无可用估值快照数据",
            effective_params=effective_params_snapshot,
        )

    metrics = _compute_advanced_metrics(
        nav_records=nav_records,
        trade_records=trade_records,
        final_holdings=state.holdings,
        last_prices=last_prices,
        init_cash=init_cash,
        start_date=start_date,
        end_date=end_date,
        benchmark_name=benchmark_name,
    )
    metrics["data_mode_used"] = data_mode_used
    metrics["universe_stock_count"] = len(universe_seen)
    metrics["rebalance_freq"] = rebalance_freq

    if progress_cb:
        progress_cb(100, "回测完成")

    return BacktestResult(
        backtest_id=backtest_id,
        nav_records=nav_records,
        trade_records=trade_records,
        final_nav=metrics["final_nav"],
        return_pct=metrics["return_pct"],
        max_drawdown_pct=metrics["max_drawdown_pct"],
        position_records=position_records,
        summary_metrics=metrics,
        effective_params=effective_params_snapshot,
    )
