#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build O'Neil / Tao Doctor (陶博士2006) Relative Price Strength (RPS) daily history.

Methodology (matching Tao Doctor's TDX EXTDATA_USER specification):
1. Universe: Ordinary Shanghai/Shenzhen A-shares (.SH: 60/68, .SZ: 00/30)
   with BARSCOUNT(C) > 250 on each trade date (excludes newly listed stocks < 1 year).
2. Price basis: Multiplicative forward-adjusted (等比前复权) close computed from
   market_raw_daily + gbbq (category 1 dividend/bonus/rights, category 11 shrink,
   and verified category 15 from config/tdx_category15_adjustments.json).
3. Period returns: EXTRS_N(t) = (C_adj(t) - C_adj(t - N)) / C_adj(t - N)
   for N in (10, 20, 50, 120, 250).
4. Cross-sectional ranking: On each trade date t, rank all eligible stocks by
   EXTRS_N(t) ascending and normalize to [0.0, 100.0] (1 decimal, average rank on ties).
5. Output table in data/market.db:
   stock_rps_daily(ts_code, trade_date, rps_10, rps_20, rps_50, rps_120, rps_250)
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from bisect import bisect_left
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

import os as _os

_CODE_ROOT = Path(__file__).resolve().parents[2]
_ENV_ROOT = _os.environ.get("MIS_PROJECT_ROOT", "").strip()
PROJECT_ROOT = Path(_ENV_ROOT).expanduser().resolve() if _ENV_ROOT else _CODE_ROOT
DEFAULT_DB = PROJECT_ROOT / "data" / "market.db"
_USER_CAT15 = PROJECT_ROOT / "config" / "tdx_category15_adjustments.json"
CAT15_CONFIG = _USER_CAT15 if _USER_CAT15.is_file() else (_CODE_ROOT / "config" / "tdx_category15_adjustments.json")

PERIODS: Tuple[int, ...] = (10, 20, 50, 120, 250)
MIN_LISTED_BARS = 250  # BARSCOUNT(C) > 250 (0-based index >= 250 => 251st trading day)


def is_hs_a(code: str) -> bool:
    if not code or "." not in code:
        return False
    num, mkt = code.split(".", 1)
    if len(num) != 6 or not num.isdigit():
        return False
    if mkt == "SH":
        return num.startswith(("60", "68"))
    if mkt == "SZ":
        return num.startswith(("00", "30"))
    return False


def _load_cat15_ratios(config_path: Path = CAT15_CONFIG) -> Dict[Tuple[str, str], float]:
    """Load verified category-15 price_ratio overrides keyed by (ts_code, YYYY-MM-DD)."""
    out: Dict[Tuple[str, str], float] = {}
    if not config_path.is_file():
        return out
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        entries = (
            raw.get("entries")
            if isinstance(raw, dict) and "entries" in raw
            else raw.get("adjustments") if isinstance(raw, dict) and "adjustments" in raw
            else raw
        )
        if isinstance(entries, dict):
            for key, val in entries.items():
                if "|" in str(key) and isinstance(val, dict):
                    k_code, k_dt = str(key).split("|", 1)
                    code = str(val.get("ts_code") or k_code).upper()
                    dt = str(val.get("event_date") or k_dt)
                    r = val.get("price_ratio")
                    if code and dt and r is not None and float(r) > 0:
                        out[(code, dt)] = float(r)
                elif isinstance(val, dict):
                    for dt, sub in val.items():
                        r = sub.get("price_ratio") if isinstance(sub, dict) else sub
                        if r is not None and float(r) > 0:
                            out[(str(key).upper(), str(dt))] = float(r)
        elif isinstance(entries, list):
            for item in entries:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("ts_code") or "").upper()
                dt = str(item.get("event_date") or item.get("date") or "")
                r = item.get("price_ratio")
                if code and dt and r is not None and float(r) > 0:
                    out[(code, dt)] = float(r)
    except Exception:
        pass
    return out


def _load_gbbq_events(
    conn: sqlite3.Connection,
    cat15_ratios: Dict[Tuple[str, str], float],
) -> Dict[str, List[Tuple[str, int, float, float, float, float]]]:
    """Load price-affecting gbbq events per stock sorted ascending by event_date."""
    events: Dict[str, List[Tuple[str, int, float, float, float, float]]] = {}
    has_records = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
    ).fetchone()
    if not has_records:
        return events

    for code, raw in conn.execute("SELECT ts_code, payload FROM records WHERE source='gbbq'"):
        if not is_hs_a(code):
            continue
        try:
            item = json.loads(raw)
        except Exception:
            continue
        cat = item.get("category")
        if cat not in (1, 11, 15):
            continue
        ev_date = str(item.get("event_date") or "")
        if not ev_date:
            continue
        v1 = float(item.get("value1") or 0.0)
        v2 = float(item.get("value2") or 0.0)
        v3 = float(item.get("value3") or 0.0)
        v4 = float(item.get("value4") or 0.0)
        if cat == 15:
            ratio = cat15_ratios.get((code, ev_date))
            if ratio is None:
                continue
            v1 = ratio
        elif cat == 11:
            if not (v3 > 0 and v1 == 0.0 and v2 == 0.0 and v4 == 0.0):
                continue
        events.setdefault(code, []).append((ev_date, int(cat), v1, v2, v3, v4))

    for ev_list in events.values():
        ev_list.sort(key=lambda x: x[0])
    return events


def compute_qfq_ratio_closes(
    dates: List[str],
    raw_closes: np.ndarray,
    events: List[Tuple[str, int, float, float, float, float]],
) -> np.ndarray:
    """Compute multiplicative forward-adjusted close array (strictly positive)."""
    n = len(dates)
    if n == 0 or not events:
        return raw_closes.astype(np.float64, copy=True)

    # Group events by their target ex-date index (first bar with trade_date >= event_date)
    step_ratios = np.ones(n, dtype=np.float64)
    # Chain events that share the same prior bar
    by_idx: Dict[int, List[Tuple[int, float, float, float, float]]] = {}
    for ev_date, cat, v1, v2, v3, v4 in events:
        idx = bisect_left(dates, ev_date)
        if idx <= 0 or idx >= n:
            continue
        by_idx.setdefault(idx, []).append((cat, v1, v2, v3, v4))

    for idx, evs in by_idx.items():
        prior_close = float(raw_closes[idx - 1])
        if prior_close <= 0:
            continue
        ref = prior_close
        for cat, v1, v2, v3, v4 in evs:
            if cat == 1:
                m = (10.0 + v3 + v4) / 10.0
                c = (v1 - v4 * v2) / 10.0
                if m > 0:
                    nxt = (ref - c) / m
                    if nxt > 0:
                        ref = nxt
            elif cat == 11:
                if v3 > 0:
                    ref = ref / v3
            elif cat == 15:
                if v1 > 0:
                    ref = ref * v1
        ratio = ref / prior_close
        if ratio > 0 and np.isfinite(ratio):
            step_ratios[idx] = ratio

    # Cumulative multiplier from future back to past:
    # bar i is multiplied by product of step_ratios[j] for all j > i
    cum = np.ones(n, dtype=np.float64)
    if n > 1:
        cum[:-1] = np.cumprod(step_ratios[1:][::-1])[::-1]
    return raw_closes * cum


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stock_rps_daily (
            ts_code TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            rps_10 REAL,
            rps_20 REAL,
            rps_50 REAL,
            rps_120 REAL,
            rps_250 REAL,
            PRIMARY KEY (ts_code, trade_date)
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_stock_rps_daily_trade_date
        ON stock_rps_daily (trade_date, ts_code)
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS market_metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _collect_rps_input_watermark(conn: sqlite3.Connection, cat15_ratios: Dict) -> Dict:
    import hashlib
    import json

    gbbq_sha = ""
    daily_shas: Dict[str, str] = {}
    if _table_exists(conn, "imports"):
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(imports)").fetchall()}
        has_rv = "reader_version" in cols
        if has_rv:
            row = conn.execute(
                "SELECT sha256, reader_version FROM imports WHERE source='gbbq' AND source_key='current'"
            ).fetchone()
            if row and row[0]:
                gbbq_sha = f"{row[0]}:{row[1] or ''}"
            daily_rows = conn.execute(
                "SELECT source_key, sha256, reader_version FROM imports WHERE source='daily' ORDER BY source_key ASC"
            ).fetchall()
        else:
            row = conn.execute(
                "SELECT sha256 FROM imports WHERE source='gbbq' AND source_key='current'"
            ).fetchone()
            if row and row[0]:
                gbbq_sha = str(row[0])
            daily_rows = [
                (r[0], r[1], "")
                for r in conn.execute(
                    "SELECT source_key, sha256 FROM imports WHERE source='daily' ORDER BY source_key ASC"
                ).fetchall()
            ]
        for sk, sha, rv in daily_rows:
            if sk and sha:
                sk_s = str(sk).strip()
                iso_key = f"{sk_s[:4]}-{sk_s[4:6]}-{sk_s[6:8]}" if len(sk_s) == 8 and sk_s.isdigit() else sk_s
                daily_shas[iso_key] = f"{sha}:{rv or ''}" if has_rv else str(sha)

    pub_sigs: Dict[str, str] = {}
    if _table_exists(conn, "market_publications"):
        for source, as_of, published_at, receipt in conn.execute(
            "SELECT source, as_of, published_at, receipt FROM market_publications WHERE source IN ('official', 'desktop') ORDER BY as_of ASC"
        ).fetchall():
            sig = str(published_at or "")
            try:
                rec = json.loads(receipt) if receipt else {}
                if isinstance(rec, dict) and rec.get("signature"):
                    sig = f"{source}:{rec['signature']}"
            except Exception:
                pass
            day_key = str(as_of)
            prev = pub_sigs.get(day_key, "")
            pub_sigs[day_key] = f"{prev}|{sig}" if prev else sig

    cat15_items = sorted(
        ([list(k) if isinstance(k, tuple) else str(k), v] for k, v in (cat15_ratios or {}).items()),
        key=lambda item: str(item[0]),
    )
    cat15_digest = hashlib.sha256(
        json.dumps(cat15_items, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    return {
        "gbbq_sha": gbbq_sha,
        "cat15_sha": cat15_digest,
        "daily_shas": daily_shas,
        "pub_sigs": pub_sigs,
    }


def _load_saved_rps_watermark(conn: sqlite3.Connection) -> Optional[Dict]:
    import json

    row = conn.execute(
        "SELECT value FROM market_metadata WHERE key='stock_rps_watermark'"
    ).fetchone()
    if not row or not row[0]:
        return None
    try:
        data = json.loads(row[0])
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_rps(
    db_path: Path = DEFAULT_DB,
    min_date: Optional[str] = None,
    incremental: bool = False,
) -> Dict[str, int]:
    t0 = time.time()
    conn = sqlite3.connect(str(db_path), timeout=60)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    _ensure_table(conn)

    # Fetch sorted distinct trading dates from market_raw_daily
    if not _table_exists(conn, "market_raw_daily"):
        conn.close()
        raise RuntimeError("market_raw_daily 表不存在，无法确认行情输入状态")
    all_dates = [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT trade_date FROM market_raw_daily ORDER BY trade_date ASC"
        ).fetchall()
        if r and r[0]
    ]
    if not all_dates:
        # 若输入行情已确认撤销为空，在同一事务中清空旧 RPS 截面并提交当前水位
        import json as _json
        cat15_ratios = _load_cat15_ratios()
        current_wm = _collect_rps_input_watermark(conn, cat15_ratios)
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM stock_rps_daily")
            conn.execute(
                "INSERT OR REPLACE INTO market_metadata (key, value) VALUES ('stock_rps_watermark', ?)",
                (_json.dumps(current_wm, sort_keys=True, ensure_ascii=False),),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        conn.close()
        return {"rows_written": 0, "dates": 0, "stocks": 0}

    # Load gbbq events & input watermark up front so incremental builds detect revisions
    cat15_ratios = _load_cat15_ratios()
    current_wm = _collect_rps_input_watermark(conn, cat15_ratios)
    saved_wm = _load_saved_rps_watermark(conn) if incremental else None

    write_after_date: Optional[str] = None
    revised_from_date: Optional[str] = None
    if incremental:
        row = conn.execute("SELECT MAX(trade_date) FROM stock_rps_daily").fetchone()
        if row and row[0]:
            write_after_date = str(row[0])
        if saved_wm is None and write_after_date is not None:
            # 存量老库首次启用水位机制：执行一次对账确保历史截面与当前输入一致
            revised_from_date = min_date or all_dates[0]
        elif saved_wm is not None:
            if (
                saved_wm.get("gbbq_sha") != current_wm.get("gbbq_sha")
                or saved_wm.get("cat15_sha") != current_wm.get("cat15_sha")
            ):
                # 公司行为或复权因子变动会影响前复权历史收益，回退全量重算
                revised_from_date = min_date or all_dates[0]
            else:
                changed_days: List[str] = []
                old_daily = saved_wm.get("daily_shas") if isinstance(saved_wm.get("daily_shas"), dict) else {}
                new_daily = current_wm.get("daily_shas") or {}
                for d in set(old_daily.keys()) | set(new_daily.keys()):
                    if old_daily.get(d) != new_daily.get(d):
                        changed_days.append(d)
                old_pubs = saved_wm.get("pub_sigs") if isinstance(saved_wm.get("pub_sigs"), dict) else {}
                new_pubs = current_wm.get("pub_sigs") or {}
                for d in set(old_pubs.keys()) | set(new_pubs.keys()):
                    if old_pubs.get(d) != new_pubs.get(d):
                        changed_days.append(d)
                if changed_days:
                    revised_from_date = min(changed_days)
        if write_after_date:
            print(
                f"[rps] incremental mode: watermark={write_after_date}, revised_from={revised_from_date}",
                flush=True,
            )

    # Determine if stale RPS rows exist beyond all_dates[-1] (e.g. latest trading day was revoked)
    stale_tail_cutoff: Optional[str] = None
    if write_after_date and write_after_date > all_dates[-1]:
        stale_tail_cutoff = all_dates[-1]

    if write_after_date and all_dates[-1] <= write_after_date and not revised_from_date and not stale_tail_cutoff:
        print(f"[rps] already up to date ({write_after_date})", flush=True)
        conn.close()
        return {"rows_written": 0, "dates": 0, "stocks": 0}

    # Determine date window to rank & write
    target_start_date = min_date or all_dates[0]
    cleanup_start_date: Optional[str] = None
    if revised_from_date:
        effective_start = max(target_start_date, revised_from_date) if min_date else revised_from_date
        cleanup_start_date = effective_start
        pos = bisect_left(all_dates, effective_start)
        target_dates = all_dates[pos:]
    elif write_after_date and write_after_date >= target_start_date:
        # First date strictly after write_after_date
        pos = bisect_left(all_dates, write_after_date)
        if pos < len(all_dates) and all_dates[pos] == write_after_date:
            pos += 1
        target_dates = all_dates[pos:]
    else:
        pos = bisect_left(all_dates, target_start_date)
        target_dates = all_dates[pos:]

    if not target_dates:
        # Even if no new target dates remain (e.g., latest day was revoked), purge vanished RPS dates & commit watermark
        if cleanup_start_date or stale_tail_cutoff:
            import json as _json
            conn.execute("BEGIN")
            try:
                if cleanup_start_date:
                    conn.execute("DELETE FROM stock_rps_daily WHERE trade_date >= ?", (cleanup_start_date,))
                if stale_tail_cutoff:
                    conn.execute("DELETE FROM stock_rps_daily WHERE trade_date > ?", (stale_tail_cutoff,))
                conn.execute(
                    "INSERT OR REPLACE INTO market_metadata (key, value) VALUES ('stock_rps_watermark', ?)",
                    (_json.dumps(current_wm, sort_keys=True, ensure_ascii=False),),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        conn.close()
        return {"rows_written": 0, "dates": 0, "stocks": 0}

    target_date_to_idx = {d: i for i, d in enumerate(target_dates)}
    num_t_dates = len(target_dates)

    gbbq_events = _load_gbbq_events(conn, cat15_ratios)
    print(f"[rps] loaded gbbq events for {len(gbbq_events)} stocks in {time.time() - t0:.1f}s", flush=True)

    # Stream market_raw_daily ordered by (ts_code, trade_date) so we process one stock at a time
    # and never hold all raw rows in Python lists simultaneously.
    raw_codes = [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT ts_code FROM market_raw_daily WHERE trade_date >= ? ORDER BY ts_code ASC",
            (target_dates[0],),
        ).fetchall()
    ]
    stock_codes = [c for c in raw_codes if is_hs_a(c)]
    code_to_col = {c: i for i, c in enumerate(stock_codes)}
    num_stocks = len(stock_codes)
    print(
        f"[rps] target_dates={num_t_dates} ({target_dates[0]}..{target_dates[-1]}), "
        f"eligible_stocks={num_stocks}",
        flush=True,
    )

    # Allocate return matrices (num_t_dates, num_stocks) in float32
    ret_mats = {p: np.full((num_t_dates, num_stocks), np.nan, dtype=np.float32) for p in PERIODS}

    t1 = time.time()
    # Bounded lookback scan: 280 trading days before target_dates[0] covers MIN_LISTED_BARS(250) + suspension buffer.
    target_start_pos = bisect_left(all_dates, target_dates[0])
    scan_start_date: Optional[str] = None
    if target_start_pos > MIN_LISTED_BARS + 30:
        scan_start_date = all_dates[target_start_pos - (MIN_LISTED_BARS + 30)]

    if scan_start_date:
        cur = conn.execute(
            """
            SELECT ts_code, trade_date, close
            FROM market_raw_daily
            WHERE trade_date >= ? AND close IS NOT NULL AND close > 0
            ORDER BY ts_code ASC, trade_date ASC
            """,
            (scan_start_date,),
        )
    else:
        cur = conn.execute(
            """
            SELECT ts_code, trade_date, close
            FROM market_raw_daily
            WHERE close IS NOT NULL AND close > 0
            ORDER BY ts_code ASC, trade_date ASC
            """
        )

    needs_backfill: Dict[str, Tuple[List[str], List[float]]] = {}

    def _flush_stock(code: str, s_dates: List[str], s_closes: List[float], *, allow_defer: bool = True) -> None:
        col = code_to_col.get(code)
        if col is None:
            return
        pre_count = bisect_left(s_dates, target_dates[0])
        if allow_defer and scan_start_date and pre_count < MIN_LISTED_BARS and len(s_dates) > pre_count:
            needs_backfill[code] = (list(s_dates), list(s_closes))
            return
        if len(s_dates) <= MIN_LISTED_BARS:
            return
        raw_arr = np.asarray(s_closes, dtype=np.float64)
        adj = compute_qfq_ratio_closes(s_dates, raw_arr, gbbq_events.get(code, []))
        # Indices in s_dates that are >= MIN_LISTED_BARS AND fall into target_dates
        start_i = max(MIN_LISTED_BARS, pre_count)
        if start_i >= len(s_dates):
            return
        t_indices = []
        s_indices = []
        for i in range(start_i, len(s_dates)):
            ti = target_date_to_idx.get(s_dates[i])
            if ti is not None:
                t_indices.append(ti)
                s_indices.append(i)
        if not t_indices:
            return
        t_idx_arr = np.asarray(t_indices, dtype=np.int32)
        s_idx_arr = np.asarray(s_indices, dtype=np.int32)
        cur_p = adj[s_idx_arr]
        for p in PERIODS:
            prev_p = adj[s_idx_arr - p]
            valid = prev_p > 0
            if np.any(valid):
                ret_mats[p][t_idx_arr[valid], col] = (
                    (cur_p[valid] / prev_p[valid]) - 1.0
                ).astype(np.float32)

    cur_code: Optional[str] = None
    buf_dates: List[str] = []
    buf_closes: List[float] = []
    for code, td, close in cur:
        if code != cur_code:
            if cur_code is not None:
                _flush_stock(cur_code, buf_dates, buf_closes)
            cur_code = code
            buf_dates = [td]
            buf_closes = [float(close)]
        else:
            buf_dates.append(td)
            buf_closes.append(float(close))
    if cur_code is not None:
        _flush_stock(cur_code, buf_dates, buf_closes)

    if scan_start_date and needs_backfill:
        for code, (win_dates, win_closes) in needs_backfill.items():
            need = MIN_LISTED_BARS + 5 - bisect_left(win_dates, target_dates[0])
            earlier = conn.execute(
                """
                SELECT trade_date, close
                FROM market_raw_daily
                WHERE ts_code = ? AND trade_date < ? AND close IS NOT NULL AND close > 0
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                (code, scan_start_date, max(need, 1)),
            ).fetchall()
            if earlier:
                earlier.reverse()
                full_dates = [str(r[0]) for r in earlier] + win_dates
                full_closes = [float(r[1]) for r in earlier] + win_closes
            else:
                full_dates = win_dates
                full_closes = win_closes
            _flush_stock(code, full_dates, full_closes, allow_defer=False)

    print(f"[rps] computed forward-adjusted returns in {time.time() - t1:.1f}s", flush=True)

    # Cross-sectional percentile ranking per date (0..1000 int16, -1 = NULL)
    t2 = time.time()
    rps_mats: Dict[int, np.ndarray] = {}
    for p in PERIODS:
        mat = ret_mats[p]
        out_mat = np.full((num_t_dates, num_stocks), -1, dtype=np.int16)
        for ti in range(num_t_dates):
            row = mat[ti]
            valid = np.flatnonzero(np.isfinite(row))
            cnt = len(valid)
            if cnt < 2:
                continue
            vals = row[valid]
            svals = np.sort(vals)
            lo = np.searchsorted(svals, vals, side="left")
            hi = np.searchsorted(svals, vals, side="right") - 1
            # Normalize to 0..1000 (tenths of a percent, matching TDX EXTDATA_USER)
            pct10 = np.rint(((lo + hi) * 0.5 / (cnt - 1)) * 1000.0).astype(np.int16)
            out_mat[ti, valid] = pct10
        rps_mats[p] = out_mat
        del ret_mats[p]
    print(f"[rps] ranked cross-sections for {PERIODS} in {time.time() - t2:.1f}s", flush=True)

    # Write results to SQLite stock_rps_daily
    t3 = time.time()
    r10, r20, r50, r120, r250 = (rps_mats[p] for p in PERIODS)
    rows_written = 0
    batch: List[Tuple] = []
    BATCH_SIZE = 50000

    conn.execute("BEGIN")
    try:
        # 同一事务内先清理本次重算覆盖的完整截面区间（含尾部已撤销日期），防止行情修订后失效旧排名残留
        del_start = min(cleanup_start_date, target_dates[0]) if cleanup_start_date else target_dates[0]
        conn.execute(
            "DELETE FROM stock_rps_daily WHERE trade_date >= ?",
            (del_start,),
        )
        for col, code in enumerate(stock_codes):
            # Find target dates where at least one RPS value is valid
            mask = (
                (r10[:, col] >= 0)
                | (r20[:, col] >= 0)
                | (r50[:, col] >= 0)
                | (r120[:, col] >= 0)
                | (r250[:, col] >= 0)
            )
            valid_tis = np.flatnonzero(mask)
            if len(valid_tis) == 0:
                continue
            c10 = r10[valid_tis, col]
            c20 = r20[valid_tis, col]
            c50 = r50[valid_tis, col]
            c120 = r120[valid_tis, col]
            c250 = r250[valid_tis, col]
            for k in range(len(valid_tis)):
                ti = int(valid_tis[k])
                v10 = int(c10[k])
                v20 = int(c20[k])
                v50 = int(c50[k])
                v120 = int(c120[k])
                v250 = int(c250[k])
                batch.append(
                    (
                        code,
                        target_dates[ti],
                        v10 / 10.0 if v10 >= 0 else None,
                        v20 / 10.0 if v20 >= 0 else None,
                        v50 / 10.0 if v50 >= 0 else None,
                        v120 / 10.0 if v120 >= 0 else None,
                        v250 / 10.0 if v250 >= 0 else None,
                    )
                )
            if len(batch) >= BATCH_SIZE:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO stock_rps_daily
                    (ts_code, trade_date, rps_10, rps_20, rps_50, rps_120, rps_250)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                rows_written += len(batch)
                batch.clear()
        if batch:
            conn.executemany(
                """
                INSERT OR REPLACE INTO stock_rps_daily
                (ts_code, trade_date, rps_10, rps_20, rps_50, rps_120, rps_250)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            rows_written += len(batch)
            batch.clear()
        import json as _json
        current_wm["max_trade_date"] = target_dates[-1]
        conn.execute(
            "INSERT OR REPLACE INTO market_metadata (key, value) VALUES (?, ?)",
            ("stock_rps_watermark", _json.dumps(current_wm, sort_keys=True, ensure_ascii=False)),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    print(
        f"[rps] wrote {rows_written:,} rows in {time.time() - t3:.1f}s "
        f"(total {time.time() - t0:.1f}s)",
        flush=True,
    )
    return {"rows_written": rows_written, "dates": num_t_dates, "stocks": num_stocks}


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Tao Doctor RPS daily table in market.db")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to market.db")
    parser.add_argument("--min-date", type=str, default=None, help="Optional YYYY-MM-DD start date")
    parser.add_argument("--incremental", action="store_true", help="Only compute dates newer than MAX(trade_date)")
    args = parser.parse_args()
    build_rps(db_path=args.db, min_date=args.min_date, incremental=args.incremental)


if __name__ == "__main__":
    main()
