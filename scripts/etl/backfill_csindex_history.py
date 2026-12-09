# -*- coding: utf-8 -*-
"""
下载通达信历史财务包至统一目录 data/tdx_local/raw/financial/<YYYYMMDD>/<sha256>.zip，
并按中证指数官方 V1.1 口径离线回算历史月度总市值、净资产总额与 PB，
同时输出 2014-01 ~ 2016-12 重叠期与中证官网真实值的对账报告。
"""
from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import hashlib
import json
import sqlite3
import statistics
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.etl.tdx_sync.capital_review import CAPITAL_CATEGORIES
from scripts.etl.tdx_sync.formats import parse_financial, parse_financial_index

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "market.db"
FINANCIAL_DIR = PROJECT_ROOT / "data" / "tdx_local" / "raw" / "financial"
FIN_INDEX_URLS = [
    "https://data.tdx.com.cn/tdxfin/gpcw.txt",
    "http://down.tdx.com.cn:8001/tdxfin/gpcw.txt",
]
FIN_BASE_URLS = [
    "https://data.tdx.com.cn/tdxfin/",
    "http://down.tdx.com.cn:8001/tdxfin/",
]
SHANGHAI_TZ = timezone(timedelta(hours=8))


def _sh_now_str() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def hs_a(code: str) -> bool:
    return (code.endswith(".SZ") and code.startswith(("00", "30"))) or (
        code.endswith(".SH") and code.startswith(("60", "68"))
    )


def _download_bytes(urls: list[str], timeout: int = 20, retries: int = 3) -> bytes:
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        for url in urls:
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "MyInvestmentSystem-TDX-History/1"}
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read()
            except Exception as exc:
                last_err = exc
        time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"Download failed for {urls}: {last_err}")


def download_historical_financials(
    since: str = "19950630", until: str = "20240930", workers: int = 6
) -> dict:
    """Download all TDX financial packages in [since, until] into unified raw/financial/<period>/<sha256>.zip."""
    FINANCIAL_DIR.mkdir(parents=True, exist_ok=True)
    raw_idx = _download_bytes([f"{u}?check={time.time_ns()}" for u in FIN_INDEX_URLS])
    index = parse_financial_index(raw_idx)

    targets = [
        (period, entry)
        for period, entry in sorted(index.items())
        if since <= period <= until
    ]
    print(f"[download] target financial periods {since}..{until}: {len(targets)}", flush=True)

    downloaded = 0
    skipped = 0
    failed: list[str] = []

    def _fetch_one(item: tuple[str, dict]) -> tuple[str, str, Optional[str]]:
        period, entry = item
        period_dir = FINANCIAL_DIR / period
        period_dir.mkdir(parents=True, exist_ok=True)
        existing_zips = list(period_dir.glob("*.zip"))
        expected_md5 = entry["md5"].lower()
        for zp in existing_zips:
            if hashlib.md5(zp.read_bytes()).hexdigest().lower() == expected_md5:
                return period, "skipped", None
        try:
            urls = [f"{base}{entry['filename']}?md5={entry['md5']}" for base in FIN_BASE_URLS]
            blob = _download_bytes(urls, timeout=30, retries=3)
            actual_md5 = hashlib.md5(blob).hexdigest().lower()
            if actual_md5 != expected_md5:
                return period, "failed", f"md5 mismatch {actual_md5} != {expected_md5}"
            sha = hashlib.sha256(blob).hexdigest()
            dest = period_dir / f"{sha}.zip"
            tmp = period_dir / f".{sha}.tmp"
            tmp.write_bytes(blob)
            tmp.replace(dest)
            return period, "downloaded", None
        except Exception as exc:
            return period, "failed", str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (period, status, err) in enumerate(pool.map(_fetch_one, targets), 1):
            if status == "downloaded":
                downloaded += 1
            elif status == "skipped":
                skipped += 1
            else:
                failed.append(f"{period}: {err}")
                print(f"[warn] download {period} failed: {err}", flush=True)
            if i % 20 == 0 or i == len(targets):
                print(
                    f"[download] progress {i}/{len(targets)} downloaded={downloaded} skipped={skipped} failed={len(failed)}",
                    flush=True,
                )

    return {
        "target_periods": len(targets),
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
    }


def _default_visible_date(period_end: str) -> str:
    """Statutory A-share report visibility fallback when announce_date is missing."""
    y = int(period_end[:4])
    mmdd = period_end[5:]
    if mmdd == "12-31":
        return f"{y + 1}-04-30"
    if mmdd == "03-31":
        return f"{y}-04-30"
    if mmdd == "06-30":
        return f"{y}-08-31"
    if mmdd == "09-30":
        return f"{y}-10-31"
    return period_end


def _load_financial_history(
    min_period: str = "19941231", max_period: str = "20161231"
) -> dict[str, tuple[list[str], list[tuple[str, float, Optional[float], float]]]]:
    """
    Parse all financial packages in [min_period, max_period].
    Returns per ts_code: (sorted_visible_dates, list of (period_end, parent_equity, report_shares, non_a_shares)).
    """
    per_stock: dict[str, list[tuple[str, str, float, Optional[float], float]]] = {}
    period_dirs = sorted(
        p for p in FINANCIAL_DIR.iterdir()
        if p.is_dir() and len(p.name) == 8 and min_period <= p.name <= max_period
    )
    print(f"[parse] loading {len(period_dirs)} financial packages ({min_period}..{max_period})", flush=True)
    for idx, pdir in enumerate(period_dirs, 1):
        zips = sorted(pdir.glob("*.zip"), key=lambda x: x.stat().st_mtime)
        if not zips:
            continue
        zp = zips[-1]
        try:
            rows, _ = parse_financial(zp, pdir.name)
        except Exception as exc:
            print(f"[warn] parse {pdir.name} ({zp.name}) failed: {exc}", flush=True)
            continue
        for r in rows:
            code = r.get("ts_code")
            if not code or not hs_a(code):
                continue
            eq = r.get("parent_equity")
            if eq is None:
                continue
            period_end = r.get("period_end") or ""
            ann = r.get("announce_date")
            # 使用公告日，若缺失或早于报告期末则回退法定披露截止日
            if ann and ann >= period_end:
                vis = ann
            else:
                vis = _default_visible_date(period_end)
            rep_shares = r.get("report_shares")
            b_sh = r.get("b_shares") or 0.0
            h_sh = r.get("h_shares") or 0.0
            non_a = max(0.0, float(b_sh) + float(h_sh))
            per_stock.setdefault(code, []).append(
                (vis, period_end, float(eq), float(rep_shares) if rep_shares else None, non_a)
            )
        if idx % 20 == 0 or idx == len(period_dirs):
            print(f"[parse] {idx}/{len(period_dirs)} packages parsed, stocks={len(per_stock)}", flush=True)

    # 按可见日期排序，并保持 period_end 单调推进（忽略晚披露的更旧报告期覆盖新报告期）
    indexed: dict[str, tuple[list[str], list[tuple[str, float, Optional[float], float]]]] = {}
    for code, items in per_stock.items():
        items.sort(key=lambda x: (x[0], x[1]))
        dates: list[str] = []
        vals: list[tuple[str, float, Optional[float], float]] = []
        max_pe = ""
        for vis, pe, eq, rep_sh, non_a in items:
            if pe < max_pe:
                continue
            max_pe = pe
            if dates and dates[-1] == vis:
                vals[-1] = (pe, eq, rep_sh, non_a)
            else:
                dates.append(vis)
                vals.append((pe, eq, rep_sh, non_a))
        if dates:
            indexed[code] = (dates, vals)
    return indexed


def _load_gbbq_capital(db_path: Path) -> dict[str, tuple[list[str], list[float]]]:
    """Load gbbq capital events into per-stock sorted (dates, total_shares)."""
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    per_stock: dict[str, dict[str, float]] = {}
    try:
        cur = conn.execute("SELECT ts_code, payload FROM records WHERE source='gbbq'")
        for code, raw in cur:
            if not code or not hs_a(code):
                continue
            item = json.loads(raw)
            if item.get("category") not in CAPITAL_CATEGORIES:
                continue
            ev_date = item.get("event_date") or ""
            v4 = item.get("value4")
            if not ev_date or v4 is None:
                continue
            try:
                shares = float(v4) * 10000.0
            except (TypeError, ValueError):
                continue
            if shares > 0:
                per_stock.setdefault(code, {})[ev_date] = shares
    finally:
        conn.close()

    indexed: dict[str, tuple[list[str], list[float]]] = {}
    for code, mp in per_stock.items():
        dates = sorted(mp.keys())
        indexed[code] = (dates, [mp[d] for d in dates])
    print(f"[gbbq] loaded capital histories for {len(indexed)} A-share stocks", flush=True)
    return indexed


def compute_history(
    db_path: Path,
    start_date: str = "2003-10-01",
    end_date: str = "2026-10-31",
) -> list[dict]:
    fin_map = _load_financial_history("20030630", end_date.replace("-", ""))
    gbbq_map = _load_gbbq_capital(db_path)

    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        # 预先获取每只沪深A股在 market_raw_daily 中的首次与末次交易日，用于判断停牌区间（仅在上市存续期内沿用前收价）
        lifespan: dict[str, tuple[str, str]] = {}
        for code, dmin, dmax in conn.execute(
            "SELECT ts_code, MIN(trade_date), MAX(trade_date) FROM market_raw_daily GROUP BY ts_code"
        ).fetchall():
            if code and hs_a(code) and dmin and dmax:
                lifespan[code] = (str(dmin), str(dmax))
        print(f"[calc] loaded stock lifespans: {len(lifespan)} A-share stocks", flush=True)

        # 用起始日前一年收盘价预热 last_close，确保起始月第一天停牌股也有前收价
        warmup_start = f"{int(start_date[:4]) - 1}{start_date[4:]}"
        last_close: dict[str, tuple[str, float]] = {}
        for code, td, close in conn.execute(
            """
            SELECT m.ts_code, m.trade_date, m.close
            FROM market_raw_daily m
            JOIN (
                SELECT ts_code, MAX(trade_date) AS max_d
                FROM market_raw_daily
                WHERE trade_date >= ? AND trade_date < ?
                GROUP BY ts_code
            ) t ON m.ts_code = t.ts_code AND m.trade_date = t.max_d
            """,
            (warmup_start, start_date),
        ).fetchall():
            if code and hs_a(code) and close and close > 0:
                last_close[code] = (str(td), float(close))
        print(f"[calc] warmed up last_close for {len(last_close)} stocks before {start_date}", flush=True)

        trade_dates = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM market_raw_daily WHERE trade_date >= ? AND trade_date <= ? ORDER BY trade_date ASC",
                (start_date, end_date),
            ).fetchall()
        ]
        print(f"[calc] computing {len(trade_dates)} trading days ({start_date}..{end_date})", flush=True)

        months: dict[str, list[str]] = {}
        for td in trade_dates:
            months.setdefault(td[:7], []).append(td)

        monthly_results: list[dict] = []
        for m_idx, ym in enumerate(sorted(months.keys()), 1):
            days = months[ym]
            d_start, d_end = days[0], days[-1]
            rows = conn.execute(
                "SELECT trade_date, ts_code, close FROM market_raw_daily WHERE trade_date >= ? AND trade_date <= ?",
                (d_start, d_end),
            ).fetchall()
            by_day: dict[str, dict[str, float]] = {}
            for td, code, close in rows:
                if close and close > 0 and hs_a(code):
                    by_day.setdefault(td, {})[code] = float(close)

            # 当月可能活跃的股票集合：lifespan 与当月区间有交集
            month_active = [
                code for code, (dmin, dmax) in lifespan.items()
                if dmin <= d_end and dmax >= d_start
            ]

            day_records: list[tuple[str, float, float, float, int, int]] = []
            for td in days:
                day_quotes = by_day.get(td) or {}
                for code, close in day_quotes.items():
                    last_close[code] = (td, close)

                # 停牌沿用前收价上限：距上次成交不超过 1 年（避免长期失联僵尸股）
                cutoff_td = f"{int(td[:4]) - 1}{td[4:]}"
                mv_sum = 0.0
                eq_sum = 0.0
                valid_cnt = 0
                neg_cnt = 0
                for code in month_active:
                    dmin, dmax = lifespan[code]
                    if td < dmin or td > dmax:
                        continue
                    close = day_quotes.get(code)
                    if close is None:
                        prev = last_close.get(code)
                        if prev is None or prev[0] < cutoff_td:
                            continue
                        close = prev[1]

                    fin = fin_map.get(code)
                    if not fin:
                        continue
                    f_dates, f_vals = fin
                    fi = bisect.bisect_right(f_dates, td) - 1
                    if fi < 0:
                        continue
                    period_end, parent_eq, rep_shares, non_a = f_vals[fi]
                    if parent_eq <= 0:
                        neg_cnt += 1
                        continue
                    shares: Optional[float] = rep_shares if (rep_shares and rep_shares > 0) else None
                    gb = gbbq_map.get(code)
                    if gb:
                        g_dates, g_vals = gb
                        gi = bisect.bisect_right(g_dates, td) - 1
                        if gi >= 0 and (shares is None or g_dates[gi] > period_end):
                            shares = g_vals[gi]
                    if not shares or shares <= 0:
                        continue
                    a_shares = max(0.0, shares - non_a) if non_a > 0 else shares
                    if a_shares <= 0:
                        continue
                    if rep_shares and rep_shares > 0 and non_a > 0:
                        a_ratio = max(0.0, (rep_shares - non_a) / rep_shares)
                    else:
                        a_ratio = 1.0
                    csi_eq = parent_eq * a_ratio
                    if csi_eq <= 0:
                        continue
                    mv_sum += close * a_shares
                    eq_sum += csi_eq
                    valid_cnt += 1
                if eq_sum > 0 and valid_cnt > 0:
                    day_records.append((td, mv_sum / 1e12, eq_sum / 1e12, mv_sum / eq_sum, valid_cnt, neg_cnt))

            if day_records:
                mvs = [r[1] for r in day_records]
                pbs = [r[3] for r in day_records]
                last_td, _, last_eq, last_pb, last_cnt, last_neg = day_records[-1]
                monthly_results.append(
                    {
                        "year_month": ym,
                        "total_mv_high": round(max(mvs), 2),
                        "total_mv_low": round(min(mvs), 2),
                        "pb_high": round(max(pbs), 4),
                        "pb_low": round(min(pbs), 4),
                        "pb_close": round(last_pb, 4),
                        "net_assets": round(last_eq, 2),
                        "trade_date": last_td,
                        "sample_count": last_cnt,
                        "excluded_negative_count": last_neg,
                        "trade_days": len(day_records),
                    }
                )
            if m_idx % 36 == 0 or m_idx == len(months):
                last_item = monthly_results[-1] if monthly_results else {}
                print(
                    f"[calc] {m_idx}/{len(months)} months done, latest={last_item.get('year_month')} pb={last_item.get('pb_close')} mv={last_item.get('total_mv_high')}T eq={last_item.get('net_assets')}T stocks={last_item.get('sample_count')}",
                    flush=True,
                )
        return monthly_results
    finally:
        conn.close()


def save_and_compare(db_path: Path, monthly_results: list[dict]) -> None:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS csindex_history_monthly (
                year_month TEXT PRIMARY KEY,
                total_mv_high REAL,
                total_mv_low REAL,
                pb_high REAL,
                pb_low REAL,
                pb_close REAL,
                net_assets REAL,
                trade_date TEXT,
                sample_count INTEGER,
                excluded_negative_count INTEGER,
                trade_days INTEGER,
                source TEXT NOT NULL DEFAULT 'tdx_history_csindex_caliber',
                calculated_at TEXT NOT NULL
            )
            """
        )
        now_ts = _sh_now_str()
        conn.execute("DELETE FROM csindex_history_monthly WHERE year_month < '2003-10'")
        conn.executemany(
            """
            INSERT OR REPLACE INTO csindex_history_monthly (
                year_month, total_mv_high, total_mv_low, pb_high, pb_low, pb_close,
                net_assets, trade_date, sample_count, excluded_negative_count,
                trade_days, source, calculated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'tdx_history_csindex_caliber', ?)
            """,
            [
                (
                    r["year_month"], r["total_mv_high"], r["total_mv_low"],
                    r["pb_high"], r["pb_low"], r["pb_close"],
                    r["net_assets"], r["trade_date"], r["sample_count"],
                    r["excluded_negative_count"], r["trade_days"], now_ts,
                )
                for r in monthly_results
            ],
        )
        conn.commit()

        # 重叠期对账：2014-01 ~ 2016-12 vs csindex_official_pb
        csi_close = dict(
            conn.execute(
                """
                SELECT substr(trade_date, 1, 7) AS ym, pb
                FROM csindex_official_pb c1
                WHERE trade_date = (
                    SELECT MAX(c2.trade_date) FROM csindex_official_pb c2
                    WHERE substr(c2.trade_date, 1, 7) = substr(c1.trade_date, 1, 7) AND c2.pb IS NOT NULL
                )
                """
            ).fetchall()
        )
        csi_minmax = {
            ym: (h, l)
            for ym, h, l in conn.execute(
                "SELECT substr(trade_date, 1, 7), MAX(pb), MIN(pb) FROM csindex_official_pb WHERE pb IS NOT NULL GROUP BY 1"
            ).fetchall()
        }

        overlap = [r for r in monthly_results if "2014-01" <= r["year_month"] <= "2016-12" and r["year_month"] in csi_close]
        diffs = [r["pb_close"] - csi_close[r["year_month"]] for r in overlap]
        rel = [(r["pb_close"] - csi_close[r["year_month"]]) / csi_close[r["year_month"]] * 100 for r in overlap]
        print("\n=== 2014-01 ~ 2016-12 重叠期对账（本地中证口径回算 vs 中证官网真实值）===", flush=True)
        print(
            f"重叠月份={len(overlap)} | 平均偏差={statistics.mean(diffs):+.4f} ({statistics.mean(rel):+.2f}%) | "
            f"中位数偏差={statistics.median(diffs):+.4f} | MAE={statistics.mean(abs(x) for x in diffs):.4f} ({statistics.mean(abs(x) for x in rel):.2f}%)",
            flush=True,
        )
        for ym_show in ["2014-01", "2014-06", "2014-12", "2015-06", "2015-12", "2016-06", "2016-12"]:
            hit = [r for r in overlap if r["year_month"] == ym_show]
            if hit:
                r = hit[0]
                ch, cl = csi_minmax[ym_show]
                cc = csi_close[ym_show]
                print(
                    f"  {ym_show}: 回算收盘={r['pb_close']:.3f} vs 官网={cc:.2f} (差{r['pb_close']-cc:+.3f}, {(r['pb_close']-cc)/cc*100:+.1f}%) | "
                    f"高 {r['pb_high']:.2f} vs {ch:.2f} | 低 {r['pb_low']:.2f} vs {cl:.2f} | 样本={r['sample_count']}",
                    flush=True,
                )

        print("\n=== 1996-2013 关键年份回算抽样 ===", flush=True)
        for ym_show in ["1996-06", "1997-05", "2000-06", "2001-06", "2005-06", "2007-10", "2008-10", "2010-12", "2013-12"]:
            hit = [r for r in monthly_results if r["year_month"] == ym_show]
            if hit:
                r = hit[0]
                print(
                    f"  {ym_show}: PB高={r['pb_high']:.2f} 低={r['pb_low']:.2f} 收={r['pb_close']:.2f} | "
                    f"市值={r['total_mv_low']:.2f}-{r['total_mv_high']:.2f}万亿 | 净资产={r['net_assets']:.2f}万亿 | 样本={r['sample_count']}",
                    flush=True,
                )
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--skip-download", action="store_true")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    if not args.skip_download:
        dl = download_historical_financials(since="19950630", until="20240930", workers=args.workers)
        print("[download] summary:", json.dumps(dl, ensure_ascii=False), flush=True)

    monthly = compute_history(args.db, start_date="2003-10-01", end_date="2026-10-31")
    save_and_compare(args.db, monthly)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
