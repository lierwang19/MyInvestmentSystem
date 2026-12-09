# -*- coding: utf-8 -*-
"""
Account Management API
- List/Create/Update/Delete accounts (DB-based)
- Capital flow records (Deposit/Withdraw)
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional, Iterable
import hashlib
import json
import logging
import math
import os
import shutil
import uuid

from web.backend.database import get_db, get_market_db
from web.backend.config import PROJECT_ROOT
from web.backend.time_utils import sh_timestamp_str
from web.backend.utils import is_iso_date, to_cents, table_columns

logger = logging.getLogger(__name__)
router = APIRouter()


def _calc_holdings_market_values(account_ids: Optional[Iterable[str]] = None) -> dict[str, float]:
    """批量计算账户持仓市值，避免 /accounts-db 对 market.db 逐账户重复查询。"""
    with get_db() as conn:
        c = conn.cursor()
        params: list[str] = []
        query = (
            "SELECT account_id, ts_code, quantity FROM holdings "
            "WHERE quantity > 0"
        )
        if account_ids is not None:
            account_ids = list(account_ids)
            if not account_ids:
                return {}
            placeholders = ",".join("?" * len(account_ids))
            query += f" AND account_id IN ({placeholders})"
            params.extend(account_ids)
        query += " ORDER BY account_id, ts_code"
        c.execute(query, params)
        rows = c.fetchall()

    if not rows:
        return {}

    ts_codes = list(dict.fromkeys(r["ts_code"] for r in rows))

    # 从 market.db 取每只股票最新一条收盘价
    price_map: dict = {}
    try:
        placeholders = ",".join("?" * len(ts_codes))
        with get_market_db() as mconn:
            if mconn is not None:
                rows_price = mconn.execute(
                    f"""
                    SELECT dp.ts_code, dp.close
                    FROM daily_price dp
                    JOIN (
                        SELECT ts_code, MAX(trade_date) AS trade_date
                        FROM daily_price
                        WHERE ts_code IN ({placeholders})
                        GROUP BY ts_code
                    ) latest
                      ON latest.ts_code = dp.ts_code
                     AND latest.trade_date = dp.trade_date
                    """,
                    ts_codes,
                ).fetchall()
                price_map = {r["ts_code"]: r["close"] for r in rows_price if r["close"]}
    except Exception as e:
        logger.warning(f"market.db batch price query failed for accounts-db: {e}")

    from web.backend.services.holding_prices import display_prices
    price_map = display_prices(ts_codes, price_map)

    # 缺价时用 0（与 analyze_holdings 对 DB 持仓的行为一致，两页口径统一）
    # 单价一律按 to_cny_factor 折算为 CNY 再汇总：8xxxx.HK 人民币柜台系数恒为 1.0，
    # 普通 00700.HK 等 HKD 柜台自动折算，避免跨币种混算总资产。
    from web.backend.services.fx_rates import to_cny_factor
    totals: dict[str, float] = {}
    for row in rows:
        account_id = row["account_id"]
        code = row["ts_code"]
        qty = row["quantity"]
        price = price_map.get(code, 0.0)
        totals[account_id] = totals.get(account_id, 0.0) + qty * price * to_cny_factor(code)
    return totals


def _calc_holdings_market_value(account_id: str) -> float:
    """兼容单账户调用。"""
    return _calc_holdings_market_values([account_id]).get(account_id, 0.0)


def _apply_capital_flow_cash(c, account_id: str, flow_type: str, amount: float):
    """按资金流水增减现金余额；amount 为负表示冲销。"""
    delta = amount if flow_type == "DEPOSIT" else -amount
    c.execute("UPDATE accounts SET cash_balance = COALESCE(cash_balance, 0) + ? WHERE id = ?",
              (delta, account_id))


# --- Models ---

class AccountCreate(BaseModel):
    name: str
    broker_id: Optional[int] = None
    remarks: Optional[str] = None
    reserve_cash: Optional[float] = 0.0
    show_in_header: Optional[bool] = True

class AccountUpdate(BaseModel):
    name: Optional[str] = None
    broker_id: Optional[int] = None
    remarks: Optional[str] = None
    cash_balance: Optional[float] = None
    reserve_cash: Optional[float] = None
    show_in_header: Optional[bool] = None
    expected_name: Optional[str] = None
    expected_broker_id: Optional[int] = None
    expected_remarks: Optional[str] = None
    expected_cash_balance: Optional[float] = None
    expected_reserve_cash: Optional[float] = None

class AccountOrderUpdate(BaseModel):
    account_ids: list[str]

class CapitalFlowCreate(BaseModel):
    flow_type: str  # DEPOSIT or WITHDRAW
    amount: float
    date: str  # YYYY-MM-DD
    remarks: Optional[str] = None
    sync_reserve_cash: bool = False
    allow_duplicate: bool = False
    client_request_id: Optional[str] = None

# --- Account Endpoints ---

@router.get("/accounts-db")
def list_accounts_db():
    """获取所有账户（从数据库）"""
    with get_db() as conn:
        c = conn.cursor()
        acc_cols = table_columns(c, "accounts")
        has_show_in_header = "show_in_header" in acc_cols
        has_display_order = "display_order" in acc_cols
        show_sel = "COALESCE(a.show_in_header, 1) as show_in_header" if has_show_in_header else "1 as show_in_header"
        order_sel = "a.display_order as display_order" if has_display_order else "NULL as display_order"
        order_clause = (
            "ORDER BY CASE WHEN a.display_order IS NULL THEN 1 ELSE 0 END ASC, a.display_order ASC, a.name ASC"
            if has_display_order
            else "ORDER BY a.name ASC"
        )

        c.execute(f'''
            SELECT a.id, a.name, a.broker_id, a.migrated, a.remarks, a.cash_balance,
                   COALESCE(a.reserve_cash, 0.0) as reserve_cash,
                   {show_sel}, {order_sel}, a.created_at,
                   b.name as broker_name
            FROM accounts a
            LEFT JOIN brokers b ON a.broker_id = b.id
            {order_clause}
        ''')
        rows = c.fetchall()

        account_ids = [row["id"] for row in rows]

        capital_totals: dict[str, dict[str, float]] = {}
        if account_ids:
            placeholders = ",".join("?" * len(account_ids))
            c.execute(f'''
                SELECT account_id,
                       COALESCE(SUM(CASE WHEN flow_type = 'DEPOSIT' THEN amount ELSE 0 END), 0) as total_deposit,
                       COALESCE(SUM(CASE WHEN flow_type = 'WITHDRAW' THEN amount ELSE 0 END), 0) as total_withdraw
                FROM capital_flows
                WHERE account_id IN ({placeholders})
                GROUP BY account_id
            ''', account_ids)
            capital_totals = {
                row["account_id"]: {
                    "total_deposit": row["total_deposit"],
                    "total_withdraw": row["total_withdraw"],
                }
                for row in c.fetchall()
            }

        repo_totals: dict[str, dict[str, float]] = {}
        has_repo_tbl = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'"
        ).fetchone()
        if account_ids and has_repo_tbl:
            placeholders = ",".join("?" * len(account_ids))
            c.execute(f'''
                SELECT account_id,
                       COALESCE(SUM(CASE WHEN status = 'CLOSED' THEN net_profit ELSE 0 END), 0) AS repo_income,
                       COALESCE(SUM(CASE WHEN status = 'OPEN' THEN principal ELSE 0 END), 0) AS repo_open_principal
                FROM repo_trades
                WHERE account_id IN ({placeholders})
                GROUP BY account_id
            ''', account_ids)
            repo_totals = {
                row["account_id"]: {
                    "repo_income": round(float(row["repo_income"] or 0.0), 2),
                    "repo_open_principal": round(float(row["repo_open_principal"] or 0.0), 2),
                }
                for row in c.fetchall()
            }

    holdings_values: dict[str, float] = {}
    try:
        holdings_values = _calc_holdings_market_values(account_ids)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calculating holdings value for accounts-db: {e}")
        
    accounts = []
    for row in rows:
        account_id = row["id"]
        capital_row = capital_totals.get(account_id, {})
        total_deposit = capital_row.get("total_deposit", 0.0)
        total_withdraw = capital_row.get("total_withdraw", 0.0)
        net_invested = total_deposit - total_withdraw
        holdings_value = holdings_values.get(account_id, 0.0)
        cash_balance = row["cash_balance"] or 0.0
        reserve_cash = max(0.0, float(row["reserve_cash"] or 0.0))
        total_assets = holdings_value + cash_balance
        effective_total_assets = total_assets + reserve_cash
        profit = total_assets - net_invested if net_invested > 0 else 0
        profit_ratio = (profit / net_invested * 100) if net_invested > 0 else 0

        repo_row = repo_totals.get(account_id, {})
        accounts.append({
            "id": account_id,
            "name": row["name"],
            "broker_id": row["broker_id"],
            "broker_name": row["broker_name"],
            "remarks": row["remarks"],
            "migrated": row["migrated"],
            "total_deposit": total_deposit,
            "total_withdraw": total_withdraw,
            "net_invested": net_invested,
            "repo_income": repo_row.get("repo_income", 0.0),
            "repo_open_principal": repo_row.get("repo_open_principal", 0.0),
            "holdings_value": holdings_value,
            "cash_balance": cash_balance,
            "reserve_cash": reserve_cash,
            "total_assets": total_assets,
            "effective_total_assets": effective_total_assets,
            "profit": profit,
            "profit_ratio": round(profit_ratio, 2),
            "show_in_header": bool(row["show_in_header"]),
            "display_order": row["display_order"],
            "created_at": row["created_at"]
        })
    
    return {"status": "success", "data": accounts}

@router.post("/accounts-db")
def create_account_db(account: AccountCreate):
    """创建新账户（使用 URL 安全的稳定 ID，与显示名称解耦）"""
    display_name = (account.name or "").strip()
    if not display_name:
        raise HTTPException(status_code=400, detail="账户名称不能为空")
    account_id = f"acc_{uuid.uuid4().hex[:12]}"
    created_at = sh_timestamp_str()
    reserve_cash = float(account.reserve_cash or 0.0)
    if not math.isfinite(reserve_cash) or reserve_cash < 0:
        raise HTTPException(status_code=400, detail="场外备用金必须是非负有限数值")

    show_in_header_int = 1 if account.show_in_header is not False else 0

    with get_db() as conn:
        c = conn.cursor()
        try:
            conn.execute("BEGIN IMMEDIATE")
            dup = c.execute("SELECT 1 FROM accounts WHERE name = ? OR id = ?", (display_name, account_id)).fetchone()
            if dup:
                raise HTTPException(status_code=400, detail=f"账户名称 '{display_name}' 已存在")
            acc_cols = table_columns(c, "accounts")
            insert_cols = ["id", "name", "broker_id", "remarks", "reserve_cash", "created_at"]
            insert_vals: list = [account_id, display_name, account.broker_id, account.remarks, reserve_cash, created_at]
            if "show_in_header" in acc_cols:
                insert_cols.append("show_in_header")
                insert_vals.append(show_in_header_int)
            if "display_order" in acc_cols:
                max_ord_row = c.execute(
                    "SELECT MAX(display_order) AS max_ord FROM accounts WHERE display_order IS NOT NULL"
                ).fetchone()
                next_order = (
                    int(max_ord_row["max_ord"]) + 1
                    if (max_ord_row and max_ord_row["max_ord"] is not None)
                    else None
                )
                insert_cols.append("display_order")
                insert_vals.append(next_order)
            placeholders = ", ".join("?" * len(insert_cols))
            c.execute(
                f"INSERT INTO accounts ({', '.join(insert_cols)}) VALUES ({placeholders})",
                insert_vals,
            )
            conn.commit()
            return {"status": "success", "message": f"账户 {display_name} 创建成功", "id": account_id}
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception as e:
            if conn.in_transaction:
                conn.rollback()
            raise HTTPException(status_code=400, detail=str(e))

@router.get("/accounts-db/ledger-watermarks")
def list_ledger_watermarks():
    """汇总所有账户的记账水位线（最近交易日、最近分红送股日、最近资金流水日、待核销暂估笔数）。"""
    with get_db() as conn:
        c = conn.cursor()
        tx_cols = table_columns(c, "transactions")
        has_fs = "fee_source" in tx_cols
        unb_cond = " AND COALESCE(is_unbooked, 0) = 0" if "is_unbooked" in tx_cols else ""
        est_expr = (
            "SUM(CASE WHEN trans_type IN ('BUY', 'SELL') AND COALESCE(fee_source, 'confirmed') = 'estimated' THEN 1 ELSE 0 END)"
            if has_fs
            else "0"
        )
        acc_rows = c.execute(
            """
            SELECT a.id, a.name, a.broker_id, b.name AS broker_name, COALESCE(a.cash_balance, 0.0) AS cash_balance
            FROM accounts a
            LEFT JOIN brokers b ON a.broker_id = b.id
            ORDER BY a.name ASC
            """
        ).fetchall()
        tx_stats: dict[str, dict] = {}
        for r in c.execute(
            f"""
            SELECT account_id,
                   MAX(CASE WHEN trans_type IN ('BUY', 'SELL') AND TRIM(COALESCE(date, '')) != '' THEN TRIM(date) END) AS latest_trade_date,
                   MAX(CASE WHEN trans_type IN ('DIVIDEND', 'SPLIT', 'RIGHTS', 'DIVIDEND_TAX') AND TRIM(COALESCE(date, '')) != '' THEN TRIM(date) END) AS latest_equity_date,
                   {est_expr} AS estimated_count
            FROM transactions
            WHERE 1=1{unb_cond}
            GROUP BY account_id
            """
        ).fetchall():
            tx_stats[r["account_id"]] = {
                "latest_trade_date": r["latest_trade_date"],
                "latest_equity_date": r["latest_equity_date"],
                "estimated_count": int(r["estimated_count"] or 0),
            }
        cf_stats: dict[str, Optional[str]] = {}
        for r in c.execute(
            """
            SELECT account_id, MAX(CASE WHEN TRIM(COALESCE(date, '')) != '' THEN TRIM(date) END) AS latest_flow_date
            FROM capital_flows
            GROUP BY account_id
            """
        ).fetchall():
            cf_stats[r["account_id"]] = r["latest_flow_date"]

    data = []
    for a in acc_rows:
        aid = a["id"]
        ts = tx_stats.get(aid, {})
        data.append({
            "account_id": aid,
            "account_name": a["name"],
            "broker_id": a["broker_id"],
            "broker_name": a["broker_name"],
            "cash_balance": float(a["cash_balance"] or 0.0),
            "latest_trade_date": ts.get("latest_trade_date"),
            "latest_equity_date": ts.get("latest_equity_date"),
            "latest_flow_date": cf_stats.get(aid),
            "estimated_count": int(ts.get("estimated_count", 0)),
        })
    return {"status": "success", "data": data}


@router.put("/accounts-db/order")
def update_accounts_order(payload: AccountOrderUpdate):
    """更新账户自定义展示顺序（同时作用于账户管理列表与顶栏账户标签）"""
    raw_ids = [str(aid).strip() for aid in (payload.account_ids or [])]
    if any(not aid for aid in raw_ids):
        raise HTTPException(status_code=400, detail="账户ID不能为空")
    if len(set(raw_ids)) != len(raw_ids):
        raise HTTPException(status_code=400, detail="账户排序列表包含重复ID")

    with get_db() as conn:
        c = conn.cursor()
        try:
            conn.execute("BEGIN IMMEDIATE")
            acc_cols = table_columns(c, "accounts")
            if "display_order" not in acc_cols:
                c.execute("ALTER TABLE accounts ADD COLUMN display_order INTEGER")
            existing_rows = c.execute(
                "SELECT id FROM accounts "
                "ORDER BY CASE WHEN display_order IS NULL THEN 1 ELSE 0 END ASC, display_order ASC, name ASC"
            ).fetchall()
            existing_ids = [r["id"] for r in existing_rows]
            existing_set = set(existing_ids)
            unknown = [aid for aid in raw_ids if aid not in existing_set]
            if unknown:
                raise HTTPException(status_code=400, detail=f"包含不存在的账户ID: {', '.join(unknown)}")
            if existing_ids and not raw_ids:
                raise HTTPException(status_code=400, detail="账户排序列表不能为空")
            # 保留未包含在请求中的并发新增账户，顺延排在末尾
            submitted_set = set(raw_ids)
            final_order = raw_ids + [aid for aid in existing_ids if aid not in submitted_set]
            for idx, aid in enumerate(final_order):
                c.execute("UPDATE accounts SET display_order = ? WHERE id = ?", (idx, aid))
            conn.commit()
            return {"status": "success", "message": "账户顺序已更新", "data": final_order}
        except HTTPException:
            if conn.in_transaction:
                conn.rollback()
            raise
        except Exception as e:
            if conn.in_transaction:
                conn.rollback()
            raise HTTPException(status_code=400, detail=str(e))


@router.put("/accounts-db/{account_id}")
def update_account_db(account_id: str, account: AccountUpdate):
    """更新账户信息"""
    updates = []
    params = []
    trimmed_name = None

    if account.name is not None:
        trimmed_name = account.name.strip()
        if not trimmed_name:
            raise HTTPException(status_code=400, detail="账户名称不能为空")
        updates.append("name = ?"); params.append(trimmed_name)
    if account.broker_id is not None:
        updates.append("broker_id = ?"); params.append(account.broker_id)
    if account.remarks is not None:
        updates.append("remarks = ?"); params.append(account.remarks)
    if account.cash_balance is not None:
        if not math.isfinite(account.cash_balance) or account.cash_balance < 0:
            raise HTTPException(status_code=400, detail="可用资金必须是非负有限数值")
        updates.append("cash_balance = ?"); params.append(account.cash_balance)
    if account.reserve_cash is not None:
        if not math.isfinite(account.reserve_cash) or account.reserve_cash < 0:
            raise HTTPException(status_code=400, detail="场外备用金必须是非负有限数值")
        updates.append("reserve_cash = ?"); params.append(account.reserve_cash)
    if account.show_in_header is not None:
        updates.append("show_in_header = ?"); params.append(1 if account.show_in_header else 0)
    
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    
    params.append(account_id)
    query = f"UPDATE accounts SET {', '.join(updates)} WHERE id = ?"
    
    with get_db() as conn:
        c = conn.cursor()
        try:
            conn.execute("BEGIN IMMEDIATE")
            acc_cols = table_columns(c, "accounts")
            if account.show_in_header is not None and "show_in_header" not in acc_cols:
                c.execute("ALTER TABLE accounts ADD COLUMN show_in_header INTEGER NOT NULL DEFAULT 1")
                acc_cols.add("show_in_header")
            show_col_expr = "COALESCE(show_in_header, 1) AS show_in_header" if "show_in_header" in acc_cols else "1 AS show_in_header"
            cur_row = c.execute(
                f"SELECT name, broker_id, remarks, cash_balance, COALESCE(reserve_cash, 0.0) AS reserve_cash, {show_col_expr} FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if not cur_row:
                raise HTTPException(status_code=404, detail="Account not found")
            if trimmed_name is not None:
                dup_row = c.execute("SELECT 1 FROM accounts WHERE name = ? AND id != ?", (trimmed_name, account_id)).fetchone()
                if dup_row:
                    raise HTTPException(status_code=400, detail=f"账户名称 '{trimmed_name}' 已存在")
            cur_name = str(cur_row["name"] or "")
            cur_broker_id = cur_row["broker_id"]
            cur_remarks = str(cur_row["remarks"] or "")
            cur_cash = float(cur_row["cash_balance"] or 0.0)
            cur_reserve = float(cur_row["reserve_cash"] or 0.0)
            cur_show_in_header = bool(cur_row["show_in_header"])
            conflict_payload = {
                "code": "ACCOUNT_BALANCE_CONFLICT",
                "message": "账户信息已被其他操作更新，请核对最新基线后重试",
                "current_name": cur_name,
                "current_broker_id": cur_broker_id,
                "current_remarks": cur_remarks,
                "current_cash_balance": cur_cash,
                "current_reserve_cash": cur_reserve,
                "current_show_in_header": cur_show_in_header,
            }
            fields_set = account.model_fields_set if hasattr(account, "model_fields_set") else account.__fields_set__
            if "expected_name" in fields_set:
                exp_name = "" if account.expected_name is None else str(account.expected_name)
                if cur_name != exp_name:
                    raise HTTPException(status_code=409, detail={**conflict_payload, "message": "账户名称已被其他操作更新，请核对最新基线后重试"})
            if "expected_broker_id" in fields_set:
                if cur_broker_id != account.expected_broker_id:
                    raise HTTPException(status_code=409, detail={**conflict_payload, "message": "关联券商已被其他操作更新，请核对最新基线后重试"})
            if "expected_remarks" in fields_set:
                exp_remarks = "" if account.expected_remarks is None else str(account.expected_remarks)
                if cur_remarks != exp_remarks:
                    raise HTTPException(status_code=409, detail={**conflict_payload, "message": "账户备注已被其他操作更新，请核对最新基线后重试"})
            if account.expected_cash_balance is not None:
                if abs(cur_cash - float(account.expected_cash_balance)) > 0.005:
                    raise HTTPException(status_code=409, detail={**conflict_payload, "message": "可用资金已被其他操作更新，请核对最新基线后重试"})
            if account.expected_reserve_cash is not None:
                if abs(cur_reserve - float(account.expected_reserve_cash)) > 0.005:
                    raise HTTPException(status_code=409, detail={**conflict_payload, "message": "场外备用金已被其他操作更新，请核对最新基线后重试"})
            c.execute(query, params)
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    
    return {"status": "success", "message": "账户信息已更新"}

@router.delete("/accounts-db/{account_id}")
def delete_account_db(account_id: str):
    """删除账户（含所有关联数据：持仓、交易、资金流水、资产快照）"""
    with get_db() as conn:
        c = conn.cursor()

        c.execute("SELECT id FROM accounts WHERE id = ?", (account_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail="账户不存在")

        # 级联删除所有关联数据
        c.execute("DELETE FROM holdings WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM transactions WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM capital_flows WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM asset_history WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM archived_holdings WHERE account_id = ?", (account_id,))
        if "stock_cost_baselines" in {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            c.execute("DELETE FROM stock_cost_baselines WHERE account_id = ?", (account_id,))
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'").fetchone():
            c.execute("DELETE FROM repo_trades WHERE account_id = ?", (account_id,))
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ipo_debits'").fetchone():
            c.execute("DELETE FROM ipo_debits WHERE account_id = ?", (account_id,))
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fund_sub_links'").fetchone():
            c.execute("DELETE FROM fund_sub_links WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM t_trading_items WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM strategy_runs WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM strategy_signals WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM strategy_decisions WHERE account_id = ?", (account_id,))
        c.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        conn.commit()

    # 清理持仓上传文件目录（路径穿越防护：确认解析后路径在允许范围内）
    holdings_base = os.path.realpath(os.path.join(PROJECT_ROOT, "web", "backend", "uploads", "holdings"))
    uploads_dir = os.path.realpath(os.path.join(holdings_base, account_id))
    if uploads_dir.startswith(holdings_base + os.sep) and os.path.isdir(uploads_dir):
        shutil.rmtree(uploads_dir, ignore_errors=True)
        logger.info(f"已删除上传目录: {uploads_dir}")

    return {"status": "success", "message": "账户及所有关联数据已删除"}

# --- Capital Flow Endpoints ---

@router.get("/accounts-db/{account_id}/ledger-watermark")
def get_account_ledger_watermark(account_id: str, limit: int = 10):
    """查询单账户对账单水位线与最近混合流水（transactions + capital_flows 按日期倒序混排）。"""
    from web.backend.api.t_trading import _extract_screenshot_time

    eff_limit = max(1, min(30, int(limit)))
    with get_db() as conn:
        c = conn.cursor()
        acc = c.execute(
            "SELECT id, name, broker_id, COALESCE(cash_balance, 0.0) AS cash_balance FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
        if not acc:
            raise HTTPException(status_code=404, detail="Account not found")

        tx_cols = table_columns(c, "transactions")
        has_fs = "fee_source" in tx_cols
        fs_sel = "COALESCE(fee_source, 'confirmed') AS fee_source" if has_fs else "'confirmed' AS fee_source"
        unb_cond = " AND COALESCE(is_unbooked, 0) = 0" if "is_unbooked" in tx_cols else ""

        def _pick_latest_tx(types_sql: str) -> Optional[dict]:
            max_row = c.execute(
                f"SELECT MAX(TRIM(date)) AS md FROM transactions WHERE account_id = ? AND trans_type IN ({types_sql}) "
                f"AND date IS NOT NULL AND TRIM(date) != ''{unb_cond}",
                (account_id,),
            ).fetchone()
            md = max_row["md"] if max_row else None
            if not md:
                return None
            cands = c.execute(
                f"SELECT id, date, trans_type, ts_code, name, price, amount, total_amt, fee, stamp_tax, remarks, created_at, {fs_sel} "
                f"FROM transactions WHERE account_id = ? AND trans_type IN ({types_sql}) AND TRIM(date) = ?{unb_cond} "
                "ORDER BY id DESC",
                (account_id, md),
            ).fetchall()
            best = None
            best_key = ("", -1)
            for r in cands:
                tm = _extract_screenshot_time(r["remarks"] or "")
                k = (tm, int(r["id"]))
                if best is None or k > best_key:
                    best = r
                    best_key = k
            if not best:
                return None
            return {
                "id": best["id"],
                "date": str(best["date"]).strip(),
                "time": best_key[0],
                "trans_type": best["trans_type"],
                "ts_code": best["ts_code"],
                "name": best["name"] or "",
                "price": float(best["price"] or 0.0),
                "amount": int(best["amount"] or 0),
                "total_amt": float(best["total_amt"] or 0.0),
                "fee": float(best["fee"] or 0.0),
                "stamp_tax": float(best["stamp_tax"] or 0.0),
                "fee_source": best["fee_source"] or "confirmed",
                "remarks": best["remarks"] or "",
            }

        latest_trade = _pick_latest_tx("'BUY', 'SELL'")
        latest_equity = _pick_latest_tx("'DIVIDEND', 'SPLIT', 'RIGHTS', 'DIVIDEND_TAX'")

        cf_max_row = c.execute(
            "SELECT MAX(TRIM(date)) AS md FROM capital_flows WHERE account_id = ? AND date IS NOT NULL AND TRIM(date) != ''",
            (account_id,),
        ).fetchone()
        latest_cf = None
        if cf_max_row and cf_max_row["md"]:
            cf_cands = c.execute(
                "SELECT id, date, flow_type, amount, remarks, created_at FROM capital_flows "
                "WHERE account_id = ? AND TRIM(date) = ? ORDER BY created_at DESC, id DESC",
                (account_id, cf_max_row["md"]),
            ).fetchall()
            best_cf = None
            best_cf_key = ("", "", -1)
            for r in cf_cands:
                tm = _extract_screenshot_time(r["remarks"] or "")
                k = (tm, str(r["created_at"] or ""), int(r["id"]))
                if best_cf is None or k > best_cf_key:
                    best_cf = r
                    best_cf_key = k
            if best_cf:
                latest_cf = {
                    "id": best_cf["id"],
                    "date": str(best_cf["date"]).strip(),
                    "time": best_cf_key[0],
                    "flow_type": best_cf["flow_type"],
                    "amount": float(best_cf["amount"] or 0.0),
                    "remarks": best_cf["remarks"] or "",
                }

        estimated_count = 0
        if has_fs:
            est_row = c.execute(
                f"SELECT COUNT(*) FROM transactions WHERE account_id = ? AND trans_type IN ('BUY', 'SELL') "
                f"AND COALESCE(fee_source, 'confirmed') = 'estimated'{unb_cond}",
                (account_id,),
            ).fetchone()
            estimated_count = int(est_row[0] if est_row else 0)

        tx_cutoff_row = c.execute(
            f"SELECT TRIM(date) AS d FROM transactions WHERE account_id = ?{unb_cond} "
            "ORDER BY TRIM(date) DESC, id DESC LIMIT 1 OFFSET ?",
            (account_id, eff_limit - 1),
        ).fetchone()
        if tx_cutoff_row and tx_cutoff_row["d"]:
            recent_tx_rows = c.execute(
                f"SELECT id, date, trans_type, ts_code, name, price, amount, total_amt, fee, stamp_tax, remarks, created_at, {fs_sel} "
                f"FROM transactions WHERE account_id = ? AND TRIM(date) >= ?{unb_cond} "
                "ORDER BY TRIM(date) DESC, id DESC",
                (account_id, tx_cutoff_row["d"]),
            ).fetchall()
        else:
            recent_tx_rows = c.execute(
                f"SELECT id, date, trans_type, ts_code, name, price, amount, total_amt, fee, stamp_tax, remarks, created_at, {fs_sel} "
                f"FROM transactions WHERE account_id = ?{unb_cond} "
                "ORDER BY TRIM(date) DESC, id DESC",
                (account_id,),
            ).fetchall()

        cf_cutoff_row = c.execute(
            "SELECT TRIM(date) AS d FROM capital_flows WHERE account_id = ? "
            "ORDER BY TRIM(date) DESC, id DESC LIMIT 1 OFFSET ?",
            (account_id, eff_limit - 1),
        ).fetchone()
        if cf_cutoff_row and cf_cutoff_row["d"]:
            recent_cf_rows = c.execute(
                "SELECT id, date, flow_type, amount, remarks, created_at FROM capital_flows "
                "WHERE account_id = ? AND TRIM(date) >= ? ORDER BY TRIM(date) DESC, created_at DESC, id DESC",
                (account_id, cf_cutoff_row["d"]),
            ).fetchall()
        else:
            recent_cf_rows = c.execute(
                "SELECT id, date, flow_type, amount, remarks, created_at FROM capital_flows "
                "WHERE account_id = ? ORDER BY TRIM(date) DESC, created_at DESC, id DESC",
                (account_id,),
            ).fetchall()

        merged: list[tuple[tuple, dict]] = []
        for r in recent_tx_rows:
            dt = str(r["date"] or "").strip()[:10]
            tm = _extract_screenshot_time(r["remarks"] or "")
            ca = str(r["created_at"] or "")
            merged.append((
                (dt, tm, ca, int(r["id"])),
                {
                    "entry_kind": "transaction",
                    "id": int(r["id"]),
                    "date": dt,
                    "time": tm,
                    "type": r["trans_type"],
                    "ts_code": r["ts_code"] or "",
                    "name": r["name"] or "",
                    "price": float(r["price"] or 0.0),
                    "amount": int(r["amount"] or 0),
                    "total_amt": float(r["total_amt"] or 0.0),
                    "fee": float(r["fee"] or 0.0),
                    "stamp_tax": float(r["stamp_tax"] or 0.0),
                    "fee_source": r["fee_source"] or "confirmed",
                    "remarks": r["remarks"] or "",
                },
            ))
        for r in recent_cf_rows:
            dt = str(r["date"] or "").strip()[:10]
            tm = _extract_screenshot_time(r["remarks"] or "")
            ca = str(r["created_at"] or "")
            ftype = r["flow_type"]
            merged.append((
                (dt, tm, ca, int(r["id"])),
                {
                    "entry_kind": "capital_flow",
                    "id": int(r["id"]),
                    "date": dt,
                    "time": tm,
                    "type": ftype,
                    "ts_code": "",
                    "name": "银行转证券" if ftype == "DEPOSIT" else ("账户费用" if ftype == "FEE" else "证券转银行"),
                    "price": float(r["amount"] or 0.0),
                    "amount": 1,
                    "total_amt": float(r["amount"] or 0.0),
                    "fee": 0.0,
                    "stamp_tax": 0.0,
                    "fee_source": "confirmed",
                    "remarks": r["remarks"] or "",
                },
            ))
        merged.sort(key=lambda item: item[0], reverse=True)
        recent_entries = [entry for _, entry in merged[:eff_limit]]

    return {
        "status": "success",
        "account_id": account_id,
        "latest_trade": latest_trade,
        "latest_equity": latest_equity,
        "latest_capital_flow": latest_cf,
        "estimated_count": estimated_count,
        "recent_entries": recent_entries,
    }


@router.get("/accounts-db/{account_id}/capital-flows")
def list_capital_flows(account_id: str):
    """获取账户的资金流水记录（含逆回购收益汇总与明细）"""
    from web.backend.utils import to_cents, from_cents

    with get_db() as conn:
        c = conn.cursor()
        c.execute('''
            SELECT * FROM capital_flows 
            WHERE account_id = ? 
            ORDER BY date DESC, created_at DESC, id DESC
        ''', (account_id,))
        rows = c.fetchall()

        repo_rows = []
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'").fetchone():
            c.execute('''
                SELECT id, ts_code, name, trade_no, order_no, quantity,
                       principal, rate, buy_date, buy_fee, buy_fund,
                       return_date, return_amount, gross_interest, net_profit,
                       status, created_at, updated_at
                FROM repo_trades
                WHERE account_id = ?
                ORDER BY COALESCE(return_date, buy_date) DESC, id DESC
            ''', (account_id,))
            repo_rows = c.fetchall()
    
    flows = []
    total_fee_cents = 0
    fee_count = 0
    for row in rows:
        if row["flow_type"] == "FEE":
            total_fee_cents += to_cents(row["amount"] or 0.0)
            fee_count += 1
        flows.append({
            "id": row["id"],
            "flow_type": row["flow_type"],
            "amount": row["amount"],
            "date": row["date"],
            "remarks": row["remarks"],
            "created_at": row["created_at"]
        })

    repo_trades = []
    total_profit_cents = 0
    open_principal_cents = 0
    closed_count = open_count = pending_buy_count = 0
    for r in repo_rows:
        st = r["status"]
        np_val = float(r["net_profit"] or 0.0)
        pr_val = float(r["principal"] or 0.0)
        if st == "CLOSED":
            closed_count += 1
            total_profit_cents += to_cents(np_val)
        elif st == "OPEN":
            open_count += 1
            open_principal_cents += to_cents(pr_val)
        elif st == "PENDING_BUY":
            pending_buy_count += 1
        repo_trades.append({
            "id": r["id"],
            "ts_code": r["ts_code"],
            "name": r["name"],
            "trade_no": r["trade_no"],
            "order_no": r["order_no"],
            "quantity": int(r["quantity"] or 0),
            "principal": round(pr_val, 2),
            "rate": float(r["rate"] or 0.0),
            "buy_date": r["buy_date"],
            "buy_fee": round(float(r["buy_fee"] or 0.0), 2),
            "return_date": r["return_date"],
            "return_amount": round(float(r["return_amount"]), 2) if r["return_amount"] is not None else None,
            "gross_interest": round(float(r["gross_interest"] or 0.0), 2),
            "net_profit": round(np_val, 2),
            "status": st,
        })

    latest_flow = None
    for item in flows:
        d = str(item.get("date") or "").strip()[:10]
        if d:
            latest_flow = {
                "date": d,
                "flow_type": item["flow_type"],
                "amount": item["amount"],
            }
            break
    
    return {
        "status": "success",
        "data": flows,
        "latest_flow_date": latest_flow["date"] if latest_flow else None,
        "latest_flow": latest_flow,
        "repo_trades": repo_trades,
        "repo_summary": {
            "total_net_profit": from_cents(total_profit_cents),
            "closed_count": closed_count,
            "open_count": open_count,
            "open_principal": from_cents(open_principal_cents),
            "pending_buy_count": pending_buy_count,
        },
        "fee_summary": {
            "total_fee": from_cents(total_fee_cents),
            "count": fee_count,
        },
    }

@router.post("/accounts-db/{account_id}/capital-flows")
def add_capital_flow(account_id: str, flow: CapitalFlowCreate):
    """添加资金流水记录"""
    if flow.flow_type not in ["DEPOSIT", "WITHDRAW", "FEE"]:
        raise HTTPException(status_code=400, detail="Invalid flow_type. Must be DEPOSIT, WITHDRAW or FEE")
    if not math.isfinite(flow.amount) or flow.amount <= 0:
        raise HTTPException(status_code=400, detail="金额必须是大于 0 的有限数值")
    if not is_iso_date(flow.date):
        raise HTTPException(status_code=400, detail="日期格式必须为补零的 YYYY-MM-DD")
    created_at = sh_timestamp_str()
    req_id = (flow.client_request_id or "").strip()
    req_hash = (
        hashlib.sha256(
            f"{flow.flow_type}|{to_cents(flow.amount)}|{flow.date}|{int(bool(flow.sync_reserve_cash))}|{(flow.remarks or '').strip()}".encode("utf-8")
        ).hexdigest()
        if req_id
        else ""
    )

    with get_db() as conn:
        c = conn.cursor()
        conn.execute("BEGIN IMMEDIATE")
        has_cf_idem = bool(
            req_id
            and c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='capital_flow_idempotency'"
            ).fetchone()
            is not None
        )
        if has_cf_idem:
            idem_row = c.execute(
                "SELECT request_hash, response_json FROM capital_flow_idempotency "
                "WHERE account_id = ? AND client_request_id = ?",
                (account_id, req_id),
            ).fetchone()
            if idem_row:
                stored_hash = str(idem_row["request_hash"] or "")
                if stored_hash and req_hash and stored_hash != req_hash:
                    conn.rollback()
                    raise HTTPException(status_code=409, detail="幂等请求键冲突，请刷新后重试")
                conn.rollback()
                cached = json.loads(idem_row["response_json"])
                cached["idempotent_replay"] = True
                return cached

        c.execute("SELECT id, COALESCE(reserve_cash, 0.0) AS reserve_cash FROM accounts WHERE id = ?", (account_id,))
        acc_row = c.fetchone()
        if not acc_row:
            conn.rollback()
            raise HTTPException(status_code=404, detail="Account not found")

        if not flow.allow_duplicate:
            amt_cents = to_cents(flow.amount)
            cand_rows = c.execute(
                """
                SELECT id, date, flow_type, amount, remarks, created_at
                FROM capital_flows
                WHERE account_id = ? AND flow_type = ? AND date = ?
                ORDER BY id DESC
                """,
                (account_id, flow.flow_type, flow.date),
            ).fetchall()
            dup_hits = [dict(r) for r in cand_rows if to_cents(r["amount"]) == amt_cents][:5]
            if dup_hits:
                conn.rollback()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "DUPLICATE_CAPITAL_FLOW",
                        "message": "检测到同日已有相同方向与金额的资金流水，请确认是否重复录入",
                        "duplicates": dup_hits,
                    },
                )

        reserve_delta = 0.0
        if flow.sync_reserve_cash and flow.flow_type in ("DEPOSIT", "WITHDRAW"):
            cur_reserve = max(0.0, float(acc_row["reserve_cash"] or 0.0))
            if flow.flow_type == "DEPOSIT":
                new_reserve = max(0.0, round(cur_reserve - flow.amount, 2))
            else:
                new_reserve = round(cur_reserve + flow.amount, 2)
            reserve_delta = round(new_reserve - cur_reserve, 2)
            c.execute("UPDATE accounts SET reserve_cash = ? WHERE id = ?", (new_reserve, account_id))

        c.execute('''
            INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, reserve_cash_delta, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (account_id, flow.flow_type, flow.amount, flow.date, flow.remarks, reserve_delta, created_at))
        flow_id = c.lastrowid
        # 资金流水只影响现金：增量调整，不重放持仓（快照导入的持仓可能没有交易历史）
        _apply_capital_flow_cash(c, account_id, flow.flow_type, flow.amount)
        action = {"DEPOSIT": "转入", "WITHDRAW": "转出", "FEE": "费用"}.get(flow.flow_type, flow.flow_type)
        resp_payload = {
            "status": "success",
            "message": f"{action} ¥{flow.amount} 记录成功",
            "id": flow_id,
            "reserve_cash_delta": reserve_delta,
        }
        if has_cf_idem:
            c.execute(
                "INSERT INTO capital_flow_idempotency "
                "(account_id, client_request_id, request_hash, response_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (account_id, req_id, req_hash, json.dumps(resp_payload, ensure_ascii=False), created_at),
            )
        conn.commit()

    return resp_payload

@router.delete("/capital-flows/{flow_id}")
def delete_capital_flow(flow_id: int):
    """删除资金流水记录"""
    with get_db() as conn:
        c = conn.cursor()
        # 先取写锁再读：并发删除同一笔流水时只能有一个请求冲销现金与场外备用金
        conn.execute("BEGIN IMMEDIATE")
        from web.backend.utils import table_columns
        cf_cols = table_columns(c, "capital_flows")
        tx_cols = table_columns(c, "transactions")
        cf_pair_sel = "pair_tag" if "pair_tag" in cf_cols else "NULL AS pair_tag"
        c.execute(
            f"SELECT account_id, flow_type, amount, COALESCE(reserve_cash_delta, 0.0) AS reserve_cash_delta, "
            f"       remarks, {cf_pair_sel} "
            f"FROM capital_flows WHERE id = ?",
            (flow_id,),
        )
        row = c.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Record not found")
        account_id = row["account_id"]
        flow_type = row["flow_type"]
        amount = row["amount"]
        reserve_delta = float(row["reserve_cash_delta"] or 0.0)
        # 若该资金流水是成对转托管入（不可编辑的 pair_tag 或存量 [XFER:<id>] 标记）且配对交易仍存在，拒绝单边删除
        import re as _re
        _pair_tag = row["pair_tag"]
        if not _pair_tag:
            _xfer_m = _re.search(r"\[XFER:([A-Za-z0-9_-]{4,64})\]", str(row["remarks"] or ""))
            _pair_tag = _xfer_m.group(1) if _xfer_m else None
        if _pair_tag:
            if "pair_tag" in tx_cols:
                paired_tx = c.execute(
                    "SELECT id FROM transactions WHERE account_id = ? AND (pair_tag = ? OR remarks LIKE ?) LIMIT 1",
                    (account_id, _pair_tag, f"%[XFER:{_pair_tag}]%"),
                ).fetchone()
            else:
                paired_tx = c.execute(
                    "SELECT id FROM transactions WHERE account_id = ? AND remarks LIKE ? LIMIT 1",
                    (account_id, f"%[XFER:{_pair_tag}]%"),
                ).fetchone()
            if paired_tx:
                raise HTTPException(
                    status_code=409,
                    detail="该笔入金与转托管买入交易成对关联，请通过删除对应交易或持仓来原子冲销，避免账本资金失衡",
                )
        next_reserve: Optional[float] = None
        if abs(reserve_delta) > 1e-9:
            acc_row = c.execute(
                "SELECT COALESCE(reserve_cash, 0.0) AS reserve_cash FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            cur_reserve = float(acc_row["reserve_cash"] or 0.0) if acc_row else 0.0
            next_reserve = round(cur_reserve - reserve_delta, 2)
            if next_reserve < 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"当前场外备用金（¥{cur_reserve:.2f}）不足以冲销该笔流水的备用金变动（¥{reserve_delta:+.2f}），请先调整备用金或删除后续联动流水",
                )
        c.execute("DELETE FROM capital_flows WHERE id = ?", (flow_id,))
        if c.rowcount != 1:
            raise HTTPException(status_code=404, detail="Record not found")
        # 反向冲销该笔流水的现金影响，不重放持仓
        _apply_capital_flow_cash(c, account_id, flow_type, -amount)
        # 若录入时同步改动了场外备用金，按实际记录的 reserve_cash_delta 精确冲销（不允许截断）
        if next_reserve is not None:
            c.execute(
                "UPDATE accounts SET reserve_cash = ? WHERE id = ?",
                (next_reserve, account_id),
            )
        conn.commit()

    return {"status": "success", "message": "记录已删除"}


@router.delete("/repo-trades/{trade_id}")
def delete_repo_trade(trade_id: int):
    """删除逆回购配对记录；若已结算(CLOSED)，同步冲销对应净收益对账户现金的影响。"""
    from web.backend.utils import to_cents, from_cents

    with get_db() as conn:
        c = conn.cursor()
        conn.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'").fetchone():
            raise HTTPException(status_code=404, detail="Record not found")
        row = c.execute(
            "SELECT account_id, status, COALESCE(net_profit, 0.0) AS net_profit FROM repo_trades WHERE id = ?",
            (trade_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Record not found")
        c.execute("DELETE FROM repo_trades WHERE id = ?", (trade_id,))
        if c.rowcount != 1:
            raise HTTPException(status_code=404, detail="Record not found")
        if row["status"] == "CLOSED":
            profit_cents = to_cents(row["net_profit"])
            if profit_cents != 0:
                acc_row = c.execute(
                    "SELECT COALESCE(cash_balance, 0.0) AS cash_balance FROM accounts WHERE id = ?",
                    (row["account_id"],),
                ).fetchone()
                cur_cash_cents = to_cents(acc_row["cash_balance"] if acc_row else 0.0)
                c.execute(
                    "UPDATE accounts SET cash_balance = ? WHERE id = ?",
                    (from_cents(cur_cash_cents - profit_cents), row["account_id"]),
                )
        conn.commit()

    return {"status": "success", "message": "逆回购记录已删除"}
