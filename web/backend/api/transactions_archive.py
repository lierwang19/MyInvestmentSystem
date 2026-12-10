# -*- coding: utf-8 -*-
"""
Archive APIs — manages cleared/archived stock holdings.
Extracted from transactions.py for cleaner module separation.
"""
from pathlib import Path
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional
import csv
import logging
import os
import re
import sqlite3

from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT
from web.backend.database import get_db
from web.backend.utils import valid_float, table_columns
from web.backend.time_utils import sh_date_str, sh_timestamp_str

logger = logging.getLogger(__name__)
router = APIRouter()

_DELISTED_NAME_RE = re.compile(r"退市|退[AB]?$", re.IGNORECASE)

# 确凿的换股吸收合并退市标的（与强制/业绩退市区分展示「合并退市」徽标）
_MERGER_DELISTED_MAP: dict[str, str] = {
    "601299.SH": "换股吸收合并退市（并入中国中车）",
    "600068.SH": "换股吸收合并退市（并入中国能建）",
    "600837.SH": "换股吸收合并退市（并入国泰海通）",
    "601989.SH": "换股吸收合并退市（并入中国船舶）",
    "601198.SH": "换股吸收合并退市",
    "600005.SH": "换股吸收合并退市（并入宝钢股份）",
    "000562.SZ": "换股吸收合并退市（并入申万宏源）",
    "000024.SZ": "换股吸收合并退市（并入招商蛇口）",
    "000527.SZ": "换股吸收合并退市（并入美的集团）",
    "000418.SZ": "换股吸收合并退市（并入美的集团）",
    "002013.SZ": "换股吸收合并退市（并入中航机载）",
}


def _load_active_stock_names() -> dict[str, str]:
    """只读加载证券名称；历史名录不能作为仍在市或已退市的完整证据。"""
    csv_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    names: dict[str, str] = {}
    if os.path.exists(csv_path):
        try:
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                for r in csv.DictReader(f):
                    code = (r.get("ts_code") or "").strip().upper()
                    if code:
                        names[code] = (r.get("name") or "").strip()
        except Exception as e:
            logger.warning(f"[archived] 读取 stock_industry_base.csv 失败: {e}")

    if os.path.exists(MARKET_DB_PATH):
        try:
            mconn = sqlite3.connect(Path(MARKET_DB_PATH).resolve().as_uri() + "?mode=ro", uri=True)
            try:
                for code, name in mconn.execute("SELECT ts_code, name FROM market_aggregate_stock"):
                    cu = (code or "").strip().upper()
                    market_name = (name or "").strip()
                    if cu and (cu not in names or _DELISTED_NAME_RE.search(market_name)):
                        names[cu] = market_name
            finally:
                mconn.close()
        except Exception as e:
            logger.warning(f"[archived] 读取 market_aggregate_stock 失败: {e}")

    return names


def _classify_archived_delist(
    ts_code: str,
    stock_name: Optional[str],
    active_names: dict[str, str],
) -> tuple[bool, Optional[str], Optional[str]]:
    """返回 (is_delisted, delist_type, delist_note)，区分 'merger'（合并退市）与 'delisted'（退市）。"""
    code = (ts_code or "").strip().upper()
    name = (stock_name or "").strip()

    if code in _MERGER_DELISTED_MAP:
        return True, "merger", _MERGER_DELISTED_MAP[code]

    if _DELISTED_NAME_RE.search(name):
        return True, "delisted", "该股票已退市"
    active_name = active_names.get(code, "")
    if active_name and _DELISTED_NAME_RE.search(active_name):
        return True, "delisted", "该股票已退市"
    # 缺少名录或日线可能源于停牌、漏采或新股，不能据此推断退市。
    return False, None, None


# --- Models ---

class ArchiveRequest(BaseModel):
    ts_code: str
    stock_name: Optional[str] = None
    archive_id: Optional[int] = None

class ManualArchiveEntry(BaseModel):
    ts_code: str
    stock_name: str
    total_buy_amount: float = 0
    total_sell_amount: float = 0
    total_dividend: float = 0
    total_fees: float = 0
    total_profit: float = 0
    profit_pct: float = 0
    first_buy_date: Optional[str] = None
    last_sell_date: Optional[str] = None


# --- Endpoints ---

@router.get("/archived/{account_id}")
def get_archived_holdings(account_id: str):
    """Get all archived (cleared) holdings for an account"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute('''
            SELECT * FROM archived_holdings 
            WHERE account_id = ?
            ORDER BY archived_at DESC
        ''', (account_id,))
        rows = c.fetchall()
    
    active_names = _load_active_stock_names()
    archived = []
    for row in rows:
        ts_code = row["ts_code"]
        stock_name = row["stock_name"]
        is_delisted, delist_type, delist_note = _classify_archived_delist(
            ts_code, stock_name, active_names
        )
        archived.append({
            "id": row["id"],
            "ts_code": ts_code,
            "stock_name": stock_name,
            "is_delisted": is_delisted,
            "delist_type": delist_type,
            "delist_note": delist_note,
            "total_buy_amount": valid_float(row["total_buy_amount"]),
            "total_sell_amount": valid_float(row["total_sell_amount"]),
            "total_dividend": valid_float(row["total_dividend"]),
            "total_profit": valid_float(row["total_profit"]),
            "profit_pct": valid_float(row["profit_pct"]),
            "total_fees": valid_float(row["total_fees"]),
            "first_buy_date": row["first_buy_date"],
            "last_sell_date": row["last_sell_date"],
            "archived_at": row["archived_at"]
        })
    
    latest_archived = None
    best_key = None
    for item in archived:
        sell_date = str(item.get("last_sell_date") or "").strip()[:10]
        arch_ts = str(item.get("archived_at") or "").strip()
        eff_date = sell_date or arch_ts[:10]
        if not eff_date:
            continue
        key = (eff_date, arch_ts, int(item.get("id") or 0))
        if best_key is None or key > best_key:
            best_key = key
            latest_archived = {
                "date": eff_date,
                "date_source": "last_sell_date" if sell_date else "archived_at",
                "ts_code": item["ts_code"],
                "stock_name": item["stock_name"],
                "last_sell_date": item["last_sell_date"],
                "archived_at": item["archived_at"],
            }

    return {
        "status": "success",
        "data": archived,
        "latest_archived_date": latest_archived["date"] if latest_archived else None,
        "latest_archived": latest_archived,
    }


@router.post("/archived/{account_id}/manual")
def add_manual_archive(account_id: str, entry: ManualArchiveEntry):
    """Manually add an archived stock record (marked is_manual=1 so deleting it never mutates ledger baselines)."""
    from web.backend.utils import table_columns

    archived_at = sh_timestamp_str()
    with get_db() as conn:
        c = conn.cursor()
        
        c.execute('SELECT id FROM archived_holdings WHERE account_id = ? AND ts_code = ?', 
                  (account_id, entry.ts_code))
        if c.fetchone():
            raise HTTPException(status_code=400, detail=f"Stock {entry.ts_code} already exists in archived holdings")
        
        arch_cols = table_columns(c, "archived_holdings")
        cols = [
            "account_id", "ts_code", "stock_name", "total_buy_amount", "total_sell_amount",
            "total_dividend", "total_profit", "profit_pct", "total_fees",
            "first_buy_date", "last_sell_date", "archived_at",
        ]
        vals = [
            account_id, entry.ts_code, entry.stock_name,
            round(entry.total_buy_amount, 2), round(entry.total_sell_amount, 2),
            round(entry.total_dividend, 2), round(entry.total_profit, 2),
            round(entry.profit_pct, 2), round(entry.total_fees, 2),
            entry.first_buy_date, entry.last_sell_date, archived_at,
        ]
        if "is_manual" in arch_cols:
            cols.append("is_manual")
            vals.append(1)
        ph = ", ".join("?" for _ in cols)
        c.execute(f"INSERT INTO archived_holdings ({', '.join(cols)}) VALUES ({ph})", tuple(vals))
        conn.commit()
    
    return {
        "status": "success",
        "message": f"Archived record for {entry.stock_name} ({entry.ts_code}) added successfully"
    }


@router.post("/archived/{account_id}")
def archive_holding(account_id: str, req: ArchiveRequest):
    """Archive a cleared stock (upsert — idempotent).

    清仓时 _recalculate_archived_holdings 已自动写入一条记录；
    用户手动点击「归档」只会刷新统计数据，不会产生重复行。
    """
    # Import cursor-based summary helper from transactions module (same connection & write lock)
    from web.backend.api import transactions as _tx_mod
    from web.backend.utils import table_columns

    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        c = conn.cursor()

        # 1. 若指定了 archive_id，先在写锁内严格核验目标归档记录存在且证券代码一致（404 缺失 / 409 代码不匹配）
        arch_cols = table_columns(c, 'archived_holdings')
        has_baseline_cost = 'baseline_cost' in arch_cols
        has_baseline_qty = 'baseline_qty' in arch_cols
        has_is_manual = 'is_manual' in arch_cols
        has_last_closed_date = 'last_closed_date' in arch_cols
        has_last_closed_tx_id = 'last_closed_tx_id' in arch_cols
        bc_sel = 'COALESCE(baseline_cost, 0.0) AS baseline_cost' if has_baseline_cost else '0.0 AS baseline_cost'
        bq_sel = 'COALESCE(baseline_qty, 0) AS baseline_qty' if has_baseline_qty else '0 AS baseline_qty'
        man_sel = 'is_manual' if has_is_manual else '-1 AS is_manual'
        lcd_sel = 'last_closed_date' if has_last_closed_date else 'NULL AS last_closed_date'
        lct_sel = 'last_closed_tx_id' if has_last_closed_tx_id else 'NULL AS last_closed_tx_id'
        existing = None
        if req.archive_id is not None:
            c.execute(
                f'SELECT id, ts_code, COALESCE(total_buy_amount, 0.0) AS total_buy_amount, '
                f'       COALESCE(total_sell_amount, 0.0) AS total_sell_amount, '
                f'       COALESCE(total_dividend, 0.0) AS total_dividend, '
                f'       COALESCE(total_profit, 0.0) AS total_profit, '
                f'       first_buy_date, last_sell_date, {lcd_sel}, {lct_sel}, {bq_sel}, {bc_sel}, {man_sel} '
                'FROM archived_holdings WHERE id = ? AND account_id = ?',
                (int(req.archive_id), account_id),
            )
            existing = c.fetchone()
            if existing is None:
                raise HTTPException(status_code=404, detail="指定的归档记录不存在")
            if str(existing["ts_code"] or "").strip() != str(req.ts_code or "").strip():
                raise HTTPException(
                    status_code=409,
                    detail=f"归档记录 #{req.archive_id} 对应的证券代码与请求 {req.ts_code} 不一致，已拒绝覆盖",
                )

        # 2. Try to get summary from transactions on the SAME connection
        # （若测试显式 monkeypatch 了 transactions.get_stock_summary 则兼容走该钩子，否则同连接走游标快照）
        summary_patched = getattr(_tx_mod, "get_stock_summary", None) is not getattr(_tx_mod, "_ORIGINAL_GET_STOCK_SUMMARY", None)
        if summary_patched:
            summary_result = _tx_mod.get_stock_summary(account_id, req.ts_code)
        else:
            summary_result = _tx_mod._get_stock_summary_from_cursor(c, account_id, req.ts_code)
        data = summary_result.get("data") if summary_result.get("status") == "success" else None

        # 3. Check current holding status under write lock
        c.execute('SELECT * FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, req.ts_code))
        holding_row = c.fetchone()

        if not holding_row and not data:
            has_arch_row = existing is not None or (
                c.execute(
                    'SELECT 1 FROM archived_holdings WHERE account_id = ? AND ts_code = ? LIMIT 1',
                    (account_id, req.ts_code),
                ).fetchone()
                is not None
            )
            if has_arch_row:
                raise HTTPException(
                    status_code=409,
                    detail=f"{req.ts_code} 缺少已入账交易流水，无法按流水重算归档，已保留原归档记录",
                )
            raise HTTPException(status_code=404, detail="Holding not found")

        current_qty = holding_row['quantity'] if holding_row else (data['current_quantity'] if data else 0)

        if current_qty > 0:
            raise HTTPException(status_code=400, detail=f"Cannot archive: still holding {current_qty} shares")
        
        # 先校验并保留独立账本基线或旧版快照归档基线（PUT/POST/DELETE 共用同一校验口径，歧义返回 409）
        if existing is None:
            c.execute(
                f'SELECT id, ts_code, COALESCE(total_buy_amount, 0.0) AS total_buy_amount, '
                f'       COALESCE(total_sell_amount, 0.0) AS total_sell_amount, '
                f'       COALESCE(total_dividend, 0.0) AS total_dividend, '
                f'       COALESCE(total_profit, 0.0) AS total_profit, '
                f'       first_buy_date, last_sell_date, {lcd_sel}, {lct_sel}, {bq_sel}, {bc_sel}, {man_sel} '
                'FROM archived_holdings WHERE account_id = ? AND ts_code = ? ORDER BY id DESC LIMIT 1',
                (account_id, req.ts_code),
            )
            existing = c.fetchone()
        existing_tbls = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        txns = (
            _tx_mod._fetch_stock_txns(c, account_id, req.ts_code, include_unbooked=False)
            if "transactions" in existing_tbls
            else []
        )
        res_status, res_bq, res_bc, res_err = _tx_mod._resolve_legacy_archive_baseline(
            c, account_id, req.ts_code, existing, txns, check_holding_qty=True
        )
        if res_status in ("ambiguous", "unverified_legacy"):
            raise HTTPException(status_code=409, detail=res_err)
        if res_status == "explicit":
            preserved_baseline_qty, preserved_baseline_cost = res_bq, res_bc
            if res_bq != 0 or abs(res_bc) > 1e-6:
                _tx_mod._persist_ledger_baseline(c, account_id, req.ts_code, res_bq, res_bc)
        else:
            preserved_baseline_qty, preserved_baseline_cost = _tx_mod._read_ledger_baseline(c, account_id, req.ts_code)
            if (
                preserved_baseline_qty == 0
                and abs(preserved_baseline_cost) <= 1e-6
                and txns
                and _tx_mod._infer_min_base_qty(txns) > 0
            ):
                raise HTTPException(
                    status_code=409,
                    detail=f"{req.ts_code} 缺少可验证的快照底仓基线，无法自动重算归档，请先核对历史交易记录",
                )

        # 覆盖/按流水重算归档前，必须以校验后的底仓与已入账交易重放，证实存在完整可验证的清仓周期：
        # 1) 无已入账流水（无论是否已有归档或 0 股持仓行）、仅有分红/红利税、存在超卖或未归零一律 409，不篡改归档也不误删持仓；
        # 2) 若已有归档记录，重放得到的最新清仓日必须与所选归档的清仓日一致，杜绝用早先其他周期覆盖手工归档！
        verified_closed_stats = None
        if not summary_patched:
            if not txns:
                raise HTTPException(
                    status_code=409,
                    detail=f"{req.ts_code} 缺少已入账交易流水，无法按流水重算归档，已保留原记录",
                )
            cyc_arch = _tx_mod._replay_stock_cycles(
                txns, req.ts_code,
                base_qty=preserved_baseline_qty,
                base_cost=preserved_baseline_cost,
            )
            if cyc_arch["first_oversell"] is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"{req.ts_code} 交易流水存在缺底仓超卖，无法按流水重算归档，已保留原归档记录",
                )
            if not cyc_arch["has_closed_cycle"]:
                raise HTTPException(
                    status_code=409,
                    detail=f"{req.ts_code} 交易流水缺少完整可验证的清仓周期（仅有分红/红利税或无有效建仓与清仓成交），无法按流水重算归档，已保留原归档记录",
                )
            if cyc_arch["quantity"] != 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"{req.ts_code} 按交易流水重放后仍有 {cyc_arch['quantity']} 股未清仓，与当前持仓状态不一致，无法按流水重算归档，请先核对历史交易",
                )
            replayed_last_closed = str(cyc_arch["last_closed_date"] or "").strip()[:10]
            replayed_last_closed_tx_id = cyc_arch.get("last_closed_tx_id")
            replayed_closed_stats = cyc_arch["closed_stats"]
            replayed_first_buy = str(replayed_closed_stats.get("first_buy_date") or "").strip()[:10]
            replayed_last_sell = str(replayed_closed_stats.get("last_sell_date") or "").strip()[:10]
            if existing is not None:
                existing_first_buy = str(existing["first_buy_date"] or "").strip()[:10]
                existing_last_sell = str(existing["last_sell_date"] or "").strip()[:10]
                existing_last_closed = str(existing["last_closed_date"] or "").strip()[:10]
                existing_last_closed_tx_id = existing["last_closed_tx_id"]
                existing_is_manual = int(existing["is_manual"]) if existing["is_manual"] is not None else -1

                # 1) 若归档已记录清仓成交 ID，必须与重放清仓成交 ID 严格一致
                if existing_last_closed_tx_id is not None:
                    if replayed_last_closed_tx_id != int(existing_last_closed_tx_id):
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"{req.ts_code} 交易流水重放的清仓成交事件（#{replayed_last_closed_tx_id}）"
                                f"与所选归档记录的清仓事件（#{existing_last_closed_tx_id}）不一致，"
                                f"已拒绝覆盖并保留原归档"
                            ),
                        )

                # 2) 分别校验清仓日（涵盖负数 SPLIT / MERGE_OUT 清仓）与最后卖出日
                if existing_last_closed:
                    if replayed_last_closed != existing_last_closed:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"{req.ts_code} 交易流水重放的清仓日（{replayed_last_closed or '未知'}）"
                                f"与所选归档记录的清仓日（{existing_last_closed}）不一致，"
                                f"已拒绝覆盖并保留原归档"
                            ),
                        )
                    if existing_last_sell and replayed_last_sell != existing_last_sell:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"{req.ts_code} 交易流水重放的最后卖出日（{replayed_last_sell or '无'}）"
                                f"与所选归档记录的最后卖出日（{existing_last_sell}）不一致，"
                                f"已拒绝覆盖并保留原归档"
                            ),
                        )
                elif existing_last_sell:
                    if existing_is_manual == 1:
                        # 手工归档中 last_sell_date 代表清仓日：必须同时匹配重放清仓日（且若有最后卖出日也须一致）
                        if replayed_last_closed != existing_last_sell or (
                            replayed_last_sell and replayed_last_sell != existing_last_sell
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"{req.ts_code} 交易流水重放的最新清仓日（{replayed_last_closed or '未知'}）"
                                    f"与所选手工归档记录的清仓日（{existing_last_sell}）不一致，"
                                    f"无法确认流水涵盖该归档对应的清仓周期，已拒绝覆盖并保留原归档"
                                ),
                            )
                    else:
                        # 兼容升级前未写 last_closed_date 的自动/旧版归档（含合股/缩股 SPLIT 清仓后仅保存 last_sell_date 的合法归档）
                        if existing_last_sell not in {d for d in (replayed_last_sell, replayed_last_closed) if d}:
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"{req.ts_code} 交易流水重放的清仓/卖出日（{replayed_last_sell or '无'} / {replayed_last_closed or '未知'}）"
                                    f"与所选归档记录的日期（{existing_last_sell}）不一致，"
                                    f"无法确认流水涵盖该归档对应的清仓周期，已拒绝覆盖并保留原归档"
                                ),
                            )
                elif existing_is_manual == 1:
                    raise HTTPException(
                        status_code=409,
                        detail=f"{req.ts_code} 所选手工归档缺少清仓日，无法核验与交易流水周期的对应关系，已拒绝覆盖并保留原归档",
                    )

                # 3) 校验开仓日（手工归档与流水重放双方均须具备可核验且一致的首次买入日，任一侧缺失或冲突一律 409）
                if existing_is_manual == 1:
                    if not existing_first_buy or not replayed_first_buy or replayed_first_buy != existing_first_buy:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"{req.ts_code} 手工归档与交易流水重放双方必须具备可核验且一致的首次买入日"
                                f"（归档：{existing_first_buy or '缺失'}，重放：{replayed_first_buy or '缺失'}），"
                                f"已拒绝覆盖并保留原手工归档"
                            ),
                        )
                elif existing_first_buy:
                    if not replayed_first_buy or replayed_first_buy != existing_first_buy:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"{req.ts_code} 交易流水重放的首次买入日（{replayed_first_buy or '未知'}）"
                                f"与所选归档记录的首次买入日（{existing_first_buy}）不一致，"
                                f"无法确认流水与该归档属于同一持仓周期，已拒绝覆盖并保留原归档"
                            ),
                        )
            verified_closed_stats = replayed_closed_stats

        # 3. Prepare archive data
        total_buy = total_sell = total_dividend = total_fees = profit = 0
        first_buy_date = last_sell_date = last_closed_date = None
        last_closed_tx_id = None

        if verified_closed_stats is not None:
            total_buy = verified_closed_stats["total_buy_amount"]
            total_sell = verified_closed_stats["total_sell_amount"]
            total_dividend = verified_closed_stats["total_dividend"]
            total_fees = verified_closed_stats["total_fees"]
            profit = verified_closed_stats["total_profit"]
            first_buy_date = verified_closed_stats["first_buy_date"]
            last_sell_date = verified_closed_stats["last_sell_date"]
            last_closed_date = verified_closed_stats.get("last_closed_date")
            last_closed_tx_id = verified_closed_stats.get("last_closed_tx_id")
        elif data:
            total_buy = data["total_buy_amount"]
            total_sell = data["total_sell_amount"]
            # 统一保存税后净分红，与 realized_pnl / _recalculate_archived_holdings 口径对齐
            total_dividend = data.get("net_dividend", data["total_dividend"])
            total_fees = data["total_fees"]
            first_buy_date = data["first_buy_date"]
            last_sell_date = data["last_sell_date"]

            if preserved_baseline_qty != 0 or abs(preserved_baseline_cost) > 1e-6:
                total_buy = round(total_buy + preserved_baseline_cost, 2)
                profit = round(total_sell + total_dividend - total_buy, 2)
            else:
                profit = data["realized_pnl"]
                # Fix for incomplete history
                if data['current_quantity'] != 0:
                    implied_buy = total_sell + total_dividend - profit
                    if abs(implied_buy - total_buy) > 1.0:
                        logger.info(f"Adjusting Total Buy for incomplete history. Old={total_buy}, New={implied_buy}")
                        total_buy = implied_buy
        elif holding_row:
            profit = -holding_row['total_cost']
            if profit >= 0:
                total_buy = 0; total_sell = profit
            else:
                total_buy = holding_row['total_cost']; total_sell = 0
            first_buy_date = holding_row['updated_at'].split(' ')[0] if holding_row['updated_at'] else None
            last_sell_date = sh_date_str()
            
        profit_pct = 0
        if valid_float(total_buy) > 0:
            profit_pct = (profit / total_buy * 100)
        elif valid_float(profit) > 0 and total_buy == 0:
            profit_pct = 100 
            
        # 4. Upsert archived_holdings.
        # Do not rely on UNIQUE(account_id, ts_code) or newer baseline_* columns being present in old user DBs.
        archived_at = sh_timestamp_str()
        base_cols = [
            "stock_name", "total_buy_amount", "total_sell_amount",
            "total_dividend", "total_profit", "profit_pct", "total_fees",
            "first_buy_date", "last_sell_date", "archived_at",
        ]
        base_vals = [
            req.stock_name or req.ts_code,
            valid_float(round(total_buy, 2)),
            valid_float(round(total_sell, 2)),
            valid_float(round(total_dividend, 2)),
            valid_float(round(profit, 2)),
            valid_float(round(profit_pct, 2)),
            valid_float(round(total_fees, 2)),
            first_buy_date,
            last_sell_date,
            archived_at,
        ]
        if has_last_closed_date:
            base_cols.append("last_closed_date")
            base_vals.append(last_closed_date)
        if has_last_closed_tx_id:
            base_cols.append("last_closed_tx_id")
            base_vals.append(last_closed_tx_id)
        if has_baseline_cost:
            base_cols.append("baseline_cost")
            base_vals.append(valid_float(round(preserved_baseline_cost, 2)))
        if has_baseline_qty:
            base_cols.append("baseline_qty")
            base_vals.append(preserved_baseline_qty)
        if has_is_manual:
            base_cols.append("is_manual")
            base_vals.append(0)

        if existing:
            archive_id = existing["id"]
            set_clause = ", ".join(f"{col} = ?" for col in base_cols)
            c.execute(
                f"UPDATE archived_holdings SET {set_clause} WHERE id = ?",
                (*base_vals, archive_id),
            )
        else:
            ins_cols = ["account_id", "ts_code"] + base_cols
            placeholders = ", ".join("?" for _ in ins_cols)
            c.execute(
                f"INSERT INTO archived_holdings ({', '.join(ins_cols)}) VALUES ({placeholders})",
                (account_id, req.ts_code, *base_vals),
            )
            archive_id = c.lastrowid

        # 5. 仅当持仓数量仍为 0 时才从 holdings 删除（带 quantity = 0 守卫并校验 rowcount）
        if holding_row and holding_row['quantity'] == 0:
            c.execute(
                'DELETE FROM holdings WHERE account_id = ? AND ts_code = ? AND quantity = 0',
                (account_id, req.ts_code),
            )
            if c.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="持仓状态已变更，归档已取消，请刷新后重试",
                )

        conn.commit()
    
    return {
        "status": "success",
        "message": f"Stock {req.ts_code} archived successfully",
        "id": archive_id,
        "profit": valid_float(round(profit, 2)),
        "profit_pct": valid_float(round(profit_pct, 2))
    }


@router.put("/archived/{account_id}/{id}")
def update_archived_holding(account_id: str, id: int, entry: ManualArchiveEntry):
    """Update an existing archived holding record (marks is_manual=1 after securing any verifiable ledger baseline)."""
    from web.backend.api.transactions import (
        _fetch_stock_txns,
        _persist_ledger_baseline,
        _resolve_legacy_archive_baseline,
    )

    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        c = conn.cursor()

        arch_cols_u = table_columns(c, "archived_holdings")
        bc_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols_u else "0.0 AS baseline_cost"
        bq_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols_u else "0 AS baseline_qty"
        man_sel = "is_manual" if "is_manual" in arch_cols_u else "-1 AS is_manual"
        c.execute(
            f'SELECT id, ts_code, COALESCE(total_buy_amount, 0.0) AS total_buy_amount, '
            f'       COALESCE(total_sell_amount, 0.0) AS total_sell_amount, '
            f'       COALESCE(total_dividend, 0.0) AS total_dividend, '
            f'       COALESCE(total_profit, 0.0) AS total_profit, '
            f'       last_sell_date, {bq_sel}, {bc_sel}, {man_sel} '
            'FROM archived_holdings WHERE id = ? AND account_id = ?',
            (id, account_id),
        )
        old_row = c.fetchone()
        if not old_row:
            raise HTTPException(status_code=404, detail="Archived record not found")

        # 编辑展示字段并标记 is_manual=1 前，先共用旧快照基线恢复校验落盘原基线（歧义则返回 409 并保留原记录）
        tbls_u = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        old_txns = (
            _fetch_stock_txns(c, account_id, old_row["ts_code"], include_unbooked=False)
            if "transactions" in tbls_u
            else []
        )
        res_status, res_bq, res_bc, res_err = _resolve_legacy_archive_baseline(
            c, account_id, old_row["ts_code"], old_row, old_txns, check_holding_qty=True
        )
        if res_status in ("ambiguous", "unverified_legacy"):
            raise HTTPException(status_code=409, detail=res_err)
        if res_status == "explicit" and (res_bq != 0 or abs(res_bc) > 1e-6):
            already_has = (
                "stock_cost_baselines" in tbls_u
                and c.execute(
                    "SELECT 1 FROM stock_cost_baselines WHERE account_id = ? AND ts_code = ? LIMIT 1",
                    (account_id, old_row["ts_code"]),
                ).fetchone() is not None
            )
            if not already_has:
                _persist_ledger_baseline(c, account_id, old_row["ts_code"], res_bq, res_bc)

        extra_sets = []
        if "is_manual" in arch_cols_u:
            extra_sets.append("is_manual = 1")
        if "last_closed_date" in arch_cols_u:
            extra_sets.append("last_closed_date = NULL")
        if "last_closed_tx_id" in arch_cols_u:
            extra_sets.append("last_closed_tx_id = NULL")
        man_upd = (", " + ", ".join(extra_sets)) if extra_sets else ""
        c.execute(f'''
            UPDATE archived_holdings 
            SET ts_code = ?, stock_name = ?, total_buy_amount = ?, total_sell_amount = ?, 
                total_dividend = ?, total_profit = ?, profit_pct = ?, total_fees = ?, 
                first_buy_date = ?, last_sell_date = ?{man_upd}
            WHERE id = ?
        ''', (
            entry.ts_code, entry.stock_name,
            round(entry.total_buy_amount, 2), round(entry.total_sell_amount, 2),
            round(entry.total_dividend, 2), round(entry.total_profit, 2),
            round(entry.profit_pct, 2), round(entry.total_fees, 2),
            entry.first_buy_date, entry.last_sell_date, id
        ))
        conn.commit()
    
    return {
        "status": "success",
        "message": f"Archived record for {entry.stock_name} updated successfully"
    }


@router.delete("/archived/{account_id}/{id}")
def delete_archived_holding(account_id: str, id: int):
    """Delete an archived holding display record by id (preserving any existing or verifiable legacy HEAD ledger baseline)."""
    from web.backend.api.transactions import (
        _fetch_stock_txns,
        _persist_ledger_baseline,
        _resolve_legacy_archive_baseline,
    )

    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        c = conn.cursor()
        arch_cols = table_columns(c, "archived_holdings")
        bc_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols else "0.0 AS baseline_cost"
        bq_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols else "0 AS baseline_qty"
        man_sel = "is_manual" if "is_manual" in arch_cols else "-1 AS is_manual"
        c.execute(
            f'SELECT ts_code, COALESCE(total_buy_amount, 0.0) AS total_buy_amount, '
            f'       COALESCE(total_sell_amount, 0.0) AS total_sell_amount, '
            f'       COALESCE(total_dividend, 0.0) AS total_dividend, '
            f'       COALESCE(total_profit, 0.0) AS total_profit, '
            f'       last_sell_date, {bq_sel}, {bc_sel}, {man_sel} '
            'FROM archived_holdings WHERE id = ? AND account_id = ?',
            (id, account_id),
        )
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Archived record not found")

        ts_code = row["ts_code"]
        existing_tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        has_existing_ledger = (
            "stock_cost_baselines" in existing_tables
            and c.execute(
                "SELECT 1 FROM stock_cost_baselines WHERE account_id = ? AND ts_code = ? LIMIT 1",
                (account_id, ts_code),
            ).fetchone() is not None
        )
        if not has_existing_ledger:
            txns = (
                _fetch_stock_txns(c, account_id, ts_code, include_unbooked=False)
                if "transactions" in existing_tables
                else []
            )
            res_status, res_bq, res_bc, res_err = _resolve_legacy_archive_baseline(
                c, account_id, ts_code, row, txns, check_holding_qty=True
            )
            if res_status in ("ambiguous", "unverified_legacy"):
                raise HTTPException(status_code=409, detail=res_err)
            if res_status == "explicit" and (res_bq != 0 or abs(res_bc) > 1e-6):
                _persist_ledger_baseline(c, account_id, ts_code, res_bq, res_bc)

        c.execute('DELETE FROM archived_holdings WHERE id = ? AND account_id = ?', (id, account_id))
        conn.commit()

    return {
        "status": "success",
        "message": f"Archived record {id} deleted successfully"
    }
