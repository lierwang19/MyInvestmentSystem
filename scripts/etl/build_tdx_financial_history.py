# -*- coding: utf-8 -*-
"""
从统一目录 data/tdx_local/raw/financial/<YYYYMMDD>/*.zip 构建轻量个股历史财报索引表
data/market.db -> tdx_financial_history，用于 /api/stocks/valuation/{ts_code} 实时计算全历史 PB/PE。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.etl.tdx_sync.formats import parse_financial

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "market.db"
FINANCIAL_DIR = PROJECT_ROOT / "data" / "tdx_local" / "raw" / "financial"


def _statutory_visible_date(period_end: str) -> str:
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


def _classify_announce_date(period_end: str, announce_date: Optional[str]) -> tuple[str, Optional[str], int]:
    """区分真实披露日与法定推定日，返回 (effective_announce_date, raw_announce_date, announce_date_verified)。"""
    from datetime import date as _date
    fallback = _statutory_visible_date(period_end)
    raw = str(announce_date or "").strip()[:10]
    if len(raw) == 10:
        try:
            _date.fromisoformat(raw)
        except ValueError:
            raw = ""
    else:
        raw = ""
    if not raw or raw < period_end:
        return fallback, None, 0
    # 早期历史包有时会记录补录日期（远晚于法定披露截止日），超过截止年+1 视为推定/补录不可信
    try:
        ann_y = int(raw[:4])
        fb_y = int(fallback[:4])
        if ann_y > fb_y + 1:
            return fallback, raw, 0
    except ValueError:
        return fallback, None, 0
    return raw, raw, 1


def _effective_announce_date(period_end: str, announce_date: Optional[str]) -> str:
    return _classify_announce_date(period_end, announce_date)[0]


def build(db_path: Path = DEFAULT_DB_PATH, financial_dir: Path = FINANCIAL_DIR) -> dict:
    period_dirs = sorted(
        p for p in financial_dir.iterdir() if p.is_dir() and len(p.name) == 8 and p.name.isdigit()
    )
    print(f"[build] scanning {len(period_dirs)} financial packages in {financial_dir}", flush=True)

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tdx_financial_history (
                ts_code TEXT NOT NULL,
                period_end TEXT NOT NULL,
                announce_date TEXT NOT NULL,
                bvps REAL,
                parent_equity REAL,
                parent_profit REAL,
                report_shares REAL,
                source TEXT NOT NULL DEFAULT 'tdx_financial_package',
                raw_announce_date TEXT,
                announce_date_verified INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (ts_code, period_end)
            )
            """
        )
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(tdx_financial_history)").fetchall()}
        if "raw_announce_date" not in existing_cols:
            conn.execute("ALTER TABLE tdx_financial_history ADD COLUMN raw_announce_date TEXT")
        if "announce_date_verified" not in existing_cols:
            conn.execute("ALTER TABLE tdx_financial_history ADD COLUMN announce_date_verified INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tdx_fin_hist_code_ann ON tdx_financial_history (ts_code, announce_date, period_end)"
        )

        total_upserted = 0
        for idx, pdir in enumerate(period_dirs, 1):
            zips = sorted(pdir.glob("*.zip"), key=lambda x: x.stat().st_mtime)
            if not zips:
                continue
            try:
                rows, _ = parse_financial(zips[-1], pdir.name)
            except Exception as exc:
                print(f"[warn] skip {pdir.name}: {exc}", flush=True)
                continue
            batch = []
            for r in rows:
                code = r.get("ts_code")
                pe = r.get("period_end")
                if not code or not pe:
                    continue
                bvps = r.get("bvps")
                eq = r.get("parent_equity")
                profit = r.get("parent_profit_ytd")
                if profit is None:
                    profit = r.get("parent_profit")
                shares = r.get("report_shares")
                if bvps is None and eq is None and profit is None:
                    continue
                ann, raw_ann, ann_verified = _classify_announce_date(pe, r.get("announce_date"))
                batch.append((code, pe, ann, bvps, eq, profit, shares, raw_ann, ann_verified))
            if batch:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO tdx_financial_history
                    (ts_code, period_end, announce_date, bvps, parent_equity, parent_profit, report_shares, raw_announce_date, announce_date_verified)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
                conn.commit()
                total_upserted += len(batch)
            if idx % 25 == 0 or idx == len(period_dirs):
                print(f"[build] {idx}/{len(period_dirs)} packages processed, rows={total_upserted}", flush=True)

        summary = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT ts_code), MIN(period_end), MAX(period_end) FROM tdx_financial_history"
        ).fetchone()
        return {
            "status": "success",
            "total_rows": summary[0],
            "distinct_stocks": summary[1],
            "min_period": summary[2],
            "max_period": summary[3],
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="构建个股全历史通达信财报索引表 tdx_financial_history")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--financial-dir", type=Path, default=FINANCIAL_DIR)
    args = parser.parse_args()
    import json
    res = build(args.db, args.financial_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
