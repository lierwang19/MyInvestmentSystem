# -*- coding: utf-8 -*-
"""
中证指数官网「板块分类 - 市净率」历史数据拉取与增量入库脚本。

数据来源：https://www.csindex.com.cn/zh-CN#/dataService/PERatio
公开接口：https://www.csindex.com.cn/csindex-home/dataServer/queryCsiPeIndustryBytradeDate
入库目标：data/market.db -> csindex_official_pb（标注 source='csindex_official_web'）
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sqlite3
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "market.db"
CSINDEX_API_URL = "https://www.csindex.com.cn/csindex-home/dataServer/queryCsiPeIndustryBytradeDate"
CSINDEX_PAGE_URL = "https://www.csindex.com.cn/zh-CN#/dataService/PERatio"
SOURCE_TAG = "csindex_official_web"
SHANGHAI_TZ = timezone(timedelta(hours=8))


def _sh_now_str() -> str:
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "" or val == "--":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> Optional[int]:
    if val is None or val == "" or val == "--":
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS csindex_official_pb (
            trade_date TEXT NOT NULL,
            class_type INTEGER NOT NULL,
            industry_code TEXT NOT NULL,
            industry_name TEXT NOT NULL,
            pb REAL,
            pb_1m REAL,
            pb_3m REAL,
            pb_6m REAL,
            pb_1y REAL,
            cons_num INTEGER,
            loss_num INTEGER,
            source TEXT NOT NULL DEFAULT 'csindex_official_web',
            source_url TEXT NOT NULL,
            raw_json TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (trade_date, class_type, industry_code)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_csindex_official_pb_date ON csindex_official_pb (trade_date)"
    )
    conn.commit()


def fetch_csindex_sector_pb(trade_date_dash: str, class_type: int = 3, retries: int = 3) -> list[dict]:
    """Fetch PB rows for a given YYYY-MM-DD trade_date from csindex official API."""
    ymd = trade_date_dash.replace("-", "")
    url = f"{CSINDEX_API_URL}?classType={class_type}&tradeDate={ymd}"
    last_err: Optional[Exception] = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                    "Referer": "https://www.csindex.com.cn/",
                    "Accept": "application/json, text/plain, */*",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if str(payload.get("code")) != "200":
                return []
            data = payload.get("data") or {}
            returned_date = str(data.get("tradeDate") or "").strip()
            if returned_date != ymd:
                return []
            pb_items = (data.get("csipeindustryMapList") or {}).get("3") or []
            flat: list[dict] = []

            def _walk(nodes: list[dict]) -> None:
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    flat.append(node)
                    children = node.get("children")
                    if isinstance(children, list) and children:
                        _walk(children)

            _walk(pb_items)
            return flat
        except Exception as exc:
            last_err = exc
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"Failed fetching {trade_date_dash}: {last_err}")


def get_trading_dates(db_path: Path, start_date: str = "2005-01-01", end_date: Optional[str] = None) -> list[str]:
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if end_date:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM market_raw_daily WHERE trade_date >= ? AND trade_date <= ? ORDER BY trade_date ASC",
                (start_date, end_date),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM market_raw_daily WHERE trade_date >= ? ORDER BY trade_date ASC",
                (start_date,),
            ).fetchall()
        return [str(r[0]) for r in rows]
    finally:
        conn.close()


def probe_earliest_date(dates: list[str]) -> Optional[str]:
    """Binary-search earliest trade_date with non-empty csindex sector PB data."""
    lo, hi = 0, len(dates) - 1
    ans: Optional[int] = None
    while lo <= hi:
        mid = (lo + hi) // 2
        d = dates[mid]
        rows = fetch_csindex_sector_pb(d)
        print(f"[probe] {d} -> {len(rows)} rows", flush=True)
        if rows:
            ans = mid
            hi = mid - 1
        else:
            lo = mid + 1
    return dates[ans] if ans is not None else None


def sync_all(
    db_path: Path,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    workers: int = 6,
    class_type: int = 3,
) -> dict:
    all_dates = get_trading_dates(db_path, start_date=start_date or "2005-01-01", end_date=end_date)
    if not all_dates:
        return {"status": "empty", "fetched_dates": 0, "inserted_rows": 0}

    if not start_date:
        earliest = probe_earliest_date(all_dates)
        if not earliest:
            return {"status": "no_data", "fetched_dates": 0, "inserted_rows": 0}
        print(f"[info] earliest csindex official PB date: {earliest}", flush=True)
        all_dates = [d for d in all_dates if d >= earliest]

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        ensure_table(conn)
        existing = {
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT trade_date FROM csindex_official_pb WHERE class_type = ?",
                (class_type,),
            ).fetchall()
        }
        pending = [d for d in all_dates if d not in existing]
        print(
            f"[info] total_dates={len(all_dates)} existing={len(existing)} pending={len(pending)}",
            flush=True,
        )

        fetched_dates = 0
        empty_dates = 0
        failed_dates: list[str] = []
        inserted_rows = 0
        batch_rows: list[tuple] = []

        def _flush() -> None:
            nonlocal inserted_rows
            if not batch_rows:
                return
            conn.executemany(
                """
                INSERT OR REPLACE INTO csindex_official_pb (
                    trade_date, class_type, industry_code, industry_name,
                    pb, pb_1m, pb_3m, pb_6m, pb_1y,
                    cons_num, loss_num, source, source_url, raw_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch_rows,
            )
            conn.commit()
            inserted_rows += len(batch_rows)
            batch_rows.clear()

        def _worker(td: str) -> tuple[str, Optional[list[dict]], Optional[str]]:
            try:
                rows = fetch_csindex_sector_pb(td, class_type=class_type)
                return td, rows, None
            except Exception as exc:
                return td, None, str(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for idx, (td, rows, err) in enumerate(pool.map(_worker, pending), 1):
                if err is not None:
                    failed_dates.append(td)
                    print(f"[warn] {td} failed: {err}", flush=True)
                    continue
                if not rows:
                    empty_dates += 1
                else:
                    fetched_dates += 1
                    now_ts = _sh_now_str()
                    for item in rows:
                        code = str(item.get("industryCode") or "1").strip()
                        name = str(item.get("industryName") or "").strip()
                        batch_rows.append(
                            (
                                td,
                                class_type,
                                code,
                                name,
                                _to_float(item.get("pe")),
                                _to_float(item.get("pe1m")),
                                _to_float(item.get("pe3m")),
                                _to_float(item.get("pe6m")),
                                _to_float(item.get("pe1y")),
                                _to_int(item.get("consNum")),
                                _to_int(item.get("lossNum")),
                                SOURCE_TAG,
                                CSINDEX_PAGE_URL,
                                json.dumps(item, ensure_ascii=False),
                                now_ts,
                            )
                        )
                if len(batch_rows) >= 100 or idx % 200 == 0:
                    _flush()
                    print(
                        f"[progress] {idx}/{len(pending)} fetched={fetched_dates} empty={empty_dates} failed={len(failed_dates)} saved={inserted_rows}",
                        flush=True,
                    )
        _flush()
        summary = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT trade_date), MIN(trade_date), MAX(trade_date) FROM csindex_official_pb WHERE class_type = ?",
            (class_type,),
        ).fetchone()
        return {
            "status": "success",
            "total_rows": summary[0],
            "total_dates": summary[1],
            "min_date": summary[2],
            "max_date": summary[3],
            "newly_fetched_dates": fetched_dates,
            "empty_dates": empty_dates,
            "failed_dates": failed_dates[:20],
            "failed_count": len(failed_dates),
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="拉取中证指数官网板块分类市净率数据并入库")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--start", type=str, default=None, help="起始日期 YYYY-MM-DD（省略则自动探测最早可用日期）")
    parser.add_argument("--end", type=str, default=None, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--workers", type=int, default=6, help="并发线程数")
    parser.add_argument("--probe-only", action="store_true", help="仅探测最早有数据的交易日")
    args = parser.parse_args()

    if args.probe_only:
        dates = get_trading_dates(args.db, start_date=args.start or "2005-01-01", end_date=args.end)
        earliest = probe_earliest_date(dates)
        print("EARLIEST:", earliest)
        return 0

    result = sync_all(args.db, start_date=args.start, end_date=args.end, workers=args.workers)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
