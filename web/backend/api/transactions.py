# -*- coding: utf-8 -*-
"""
Transaction & Holdings CRUD APIs
- Create/Read/Delete transactions (BUY/SELL/SPLIT/RIGHTS/DIVIDEND)
- Stock summary for detail dialog
- Holdings cost update
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional
from datetime import datetime
import logging
import math

from web.backend.database import get_db
from web.backend.utils import (
    valid_float,
    is_iso_date,
    to_cents,
    from_cents,
    tx_cash_cents,
    invested_cost_after_sell,
    transfer_out_cost_split,
    table_columns,
    is_formal_bond_code,
    is_non_security_cash_code,
    SHARE_BASIS_RE as _SHARE_BASIS_RE,
    canonical_tx_orig_sig,
    resolve_effective_share_basis,
)
from web.backend.time_utils import sh_date_str, sh_timestamp_str, sh_today

logger = logging.getLogger(__name__)
router = APIRouter()

# --- Models ---

class TransactionCreate(BaseModel):
    ts_code: str
    name: str
    trans_type: str  # BUY, SELL, SPLIT, RIGHTS, DIVIDEND
    price: float
    amount: int
    date: str
    fee: float = 0.0
    stamp_tax: float = 0.0
    buy_pb: Optional[float] = None   # PB at buy time; stored for from_buy_pb sell bucketing
    remarks: Optional[str] = None
    client_request_id: Optional[str] = None  # 单次提交幂等键，跨网络重试复用防重复扣款
    price_currency: Optional[str] = None     # 可选：'CNY' 或 'HKD'；港股 HKD 柜台默认按 'HKD' 折算为人民币结算
    fx_rate: Optional[float] = None          # 可选：显式港币兑人民币结算汇率（0.5 < rate < 2.0）
    share_basis: Optional[int] = None        # 可选：可核验的分红/红利税持股基数（独立于总额编码用的 amount=1）
    fee_source: Optional[str] = None         # 可选：'estimated'(暂估) | 'confirmed'(券商正式确认)
    allow_duplicate: bool = False            # 手工重复录入二次确认开关

VALID_TRANS_TYPES = ('BUY', 'SELL', 'SPLIT', 'RIGHTS', 'DIVIDEND', 'DIVIDEND_TAX', 'TRANSFER_OUT')


def _sync_fund_sub_links_for_tx(c, account_id: str, tx_id: int, *, deleted: bool = False) -> None:
    """在删除或修改基金申购流水时，同步清理或复核 fund_sub_links 关联记录。"""
    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fund_sub_links'").fetchone():
        return
    if deleted:
        c.execute(
            "DELETE FROM fund_sub_links WHERE account_id = ? AND sub_tx_id = ?",
            (account_id, tx_id),
        )
        return
    c.execute(
        """
        DELETE FROM fund_sub_links
        WHERE account_id = ? AND sub_tx_id = ?
          AND NOT EXISTS (
            SELECT 1 FROM transactions t
            WHERE t.id = fund_sub_links.sub_tx_id
              AND t.account_id = fund_sub_links.account_id
              AND t.ts_code = fund_sub_links.ts_code
              AND t.trans_type = 'BUY'
              AND t.remarks IN ('上证LOF申购', '开放基金申购')
              AND ABS(t.amount) = fund_sub_links.quantity
              AND COALESCE(t.is_unbooked, 0) = 0
              AND julianday(fund_sub_links.xfer_date) >= julianday(t.date)
              AND julianday(fund_sub_links.xfer_date) - julianday(t.date) <= 15
          )
        """,
        (account_id, tx_id),
    )


import re as _re
_CANONICAL_TS_CODE_RE = _re.compile(r"^(?:[0-9]{6}\.(?:SH|SZ|BJ|NQ)|[0-9]{5}\.HK)$")
_XFER_TAG_RE = _re.compile(r"\[XFER:([A-Za-z0-9_-]{4,64})\]")
_RECORD_DATE_RE = _re.compile(
    r"(?:股权登记日|登记日|除权除息日|除权日|除净日|record_date|ex_date)\s*[:：=]?\s*([0-9]{4}-[0-9]{2}-[0-9]{2})",
    _re.IGNORECASE,
)


def _extract_xfer_tag(remarks: Optional[str]) -> Optional[str]:
    if not remarks:
        return None
    m = _XFER_TAG_RE.search(str(remarks))
    return m.group(1) if m else None


def _fetch_stock_txns(c, account_id: str, ts_code: str, *, include_unbooked: bool = True, exclude_id: Optional[int] = None):
    """兼容旧版表结构读取个股交易序列（按日期、source_seq、id 正序）。"""
    tx_cols = table_columns(c, "transactions")
    inh_expr = "COALESCE(inherited_cost, 0.0) AS inherited_cost" if "inherited_cost" in tx_cols else "0.0 AS inherited_cost"
    unb_expr = "COALESCE(is_unbooked, 0) AS is_unbooked" if "is_unbooked" in tx_cols else "0 AS is_unbooked"
    sb_expr = "share_basis" if "share_basis" in tx_cols else "NULL AS share_basis"
    bpb_expr = "buy_pb" if "buy_pb" in tx_cols else "NULL AS buy_pb"
    order_expr = "date ASC, COALESCE(source_seq, id) ASC, id ASC" if "source_seq" in tx_cols else "date ASC, id ASC"
    where_parts = ["account_id = ?", "ts_code = ?"]
    params = [account_id, ts_code]
    if not include_unbooked and "is_unbooked" in tx_cols:
        where_parts.append("COALESCE(is_unbooked, 0) = 0")
    if exclude_id is not None:
        where_parts.append("id != ?")
        params.append(exclude_id)
    sql = (
        f"SELECT id, trans_type, amount, total_amt, fee, stamp_tax, date, remarks, "
        f"       {inh_expr}, {unb_expr}, {sb_expr}, {bpb_expr} "
        f"FROM transactions WHERE {' AND '.join(where_parts)} ORDER BY {order_expr}"
    )
    return [dict(r) for r in c.execute(sql, tuple(params)).fetchall()]


def _classify_post_rebuy_equity(
    tx_type: str,
    tx_date: str,
    verified_share_basis,
    tx_remarks: Optional[str],
    ts_code: str,
    last_closed_date: Optional[str],
    last_closed_pre_clear_qty: int,
    cur_rebuy_date: Optional[str],
    cur_qty: int,
    cur_had_sell: bool,
    closed_possible_qtys: Optional[set] = None,
    active_possible_qtys: Optional[set] = None,
    closed_sell_qtys: Optional[set] = None,
    active_sell_qtys: Optional[set] = None,
) -> tuple[str, Optional[str]]:
    """统一判定 DIVIDEND / DIVIDEND_TAX 的归属周期（导入重放与手工录入共用）：
    返回 (target, warning_msg)，其中 target ∈ {'closed', 'active', 'ambiguous'}。
    - 'closed'   : 可核验归属已清仓旧周期 → 更新 archived_holdings，不污染新仓成本
    - 'active'   : 可核验归属当前活跃周期 → 更新当前持仓成本
    - 'ambiguous': 清仓复买后处于延迟派息/补税窗口且缺少可核验依据 → 暂按新仓计入并输出核对提示
    注意：verified_share_basis 必须是独立传入的可核验持股基数（transactions.share_basis 或备注显式标注），
    严禁把总额分位编码用的合成字段 amount=1 当作持股基数；持股基数须结合两周期的完整持仓数量历史判定，
    仅当基数排他命中唯一周期时自动归属，两个周期均曾持有该股数时提示人工核对。
    """
    if cur_qty <= 0:
        return "closed", None
    if not last_closed_date:
        return "active", None

    dt = str(tx_date or "")[:10]
    if dt and dt <= last_closed_date:
        return "closed", None

    rmk = str(tx_remarks or "")
    if "[CYCLE:CLOSED]" in rmk or "旧周期" in rmk:
        return "closed", None
    if "[CYCLE:ACTIVE]" in rmk or "新周期" in rmk:
        return "active", None
    # 仅识别明确标注的股权登记日/除权日/除净日，绝不把方案公告日等无关早日期误当登记日
    labeled_dates = _RECORD_DATE_RE.findall(rmk)
    if labeled_dates:
        rec_date = labeled_dates[-1]
        if rec_date <= last_closed_date:
            return "closed", None
        if cur_rebuy_date and rec_date >= cur_rebuy_date:
            return "active", None
        if not cur_rebuy_date and rec_date > last_closed_date:
            return "active", None
        return (
            "ambiguous",
            f"{ts_code} {dt} 备注标注的登记日 {rec_date} 位于清仓日与复买日之间，归属不明，暂计入新仓成本，请手工核对",
        )

    if tx_type == "DIVIDEND_TAX":
        # A 股股息红利差异扣税仅在卖出股份时触发；新周期尚未发生任何卖出时必归属已清仓旧周期
        if not cur_had_sell:
            return "closed", None
        eff_sb, sb_conflict = resolve_effective_share_basis(verified_share_basis, rmk)
        if sb_conflict:
            return (
                "ambiguous",
                f"{ts_code} {dt} 股息红利税的列持股基数与备注持股基数标注冲突，当前暂计入新仓成本，请手工核对",
            )
        basis_qty = int(eff_sb or 0)
        closed_sells = {
            int(q) for q in (
                closed_sell_qtys
                if closed_sell_qtys is not None
                else ({last_closed_pre_clear_qty} if last_closed_pre_clear_qty > 0 else set())
            )
            if int(q or 0) > 0
        }
        active_sells = {
            int(q) for q in (active_sell_qtys or set())
            if int(q or 0) > 0
        }
        if basis_qty > 0 and closed_sells and active_sells:
            in_closed = basis_qty in closed_sells
            in_active = basis_qty in active_sells
            if in_closed and not in_active:
                return "closed", None
            if in_active and not in_closed:
                return "active", None
        return (
            "ambiguous",
            f"{ts_code} {dt} 股息红利税已入账（现金已扣减），但发生在清仓复买且新周期已有卖出之后、缺少可唯一区分卖出周期的归属依据，当前暂计入新仓成本，请手工核对（可在交易记录备注标注「股权登记日 YYYY-MM-DD」或 [CYCLE:CLOSED]/[CYCLE:ACTIVE]，无需重复补录）",
        )

    if tx_type == "DIVIDEND":
        # 现金分红需在股权登记日（严格早于派息日）收盘持有；新周期首次复买当日及之前不可能产生新仓现金分红
        if cur_rebuy_date and dt and dt <= cur_rebuy_date:
            return "closed", None
        eff_sb, sb_conflict = resolve_effective_share_basis(verified_share_basis, rmk)
        if sb_conflict:
            return (
                "ambiguous",
                f"{ts_code} {dt} 分红的列持股基数与备注持股基数标注冲突，当前暂计入新仓成本，请手工核对",
            )
        basis_qty = int(eff_sb or 0)
        closed_set = {
            int(q) for q in (
                closed_possible_qtys
                if closed_possible_qtys is not None
                else ({last_closed_pre_clear_qty} if last_closed_pre_clear_qty > 0 else set())
            )
            if int(q or 0) > 0
        }
        if last_closed_pre_clear_qty > 0:
            closed_set.add(int(last_closed_pre_clear_qty))
        active_set = {
            int(q) for q in (
                active_possible_qtys
                if active_possible_qtys is not None
                else ({cur_qty} if cur_qty > 0 else set())
            )
            if int(q or 0) > 0
        }
        if cur_qty > 0:
            active_set.add(int(cur_qty))
        if basis_qty > 0 and closed_set and active_set:
            in_closed = basis_qty in closed_set
            in_active = basis_qty in active_set
            if in_closed and not in_active:
                return "closed", None
            if in_active and not in_closed:
                return "active", None
        return (
            "ambiguous",
            f"{ts_code} {dt} 分红已入账（现金已计入），但发生在清仓复买之后且归属不明（缺少可唯一区分周期的登记日/持股基数），当前暂计入新仓成本，请手工核对（可在交易记录备注标注「股权登记日 YYYY-MM-DD」或 [CYCLE:CLOSED]/[CYCLE:ACTIVE]，无需重复补录）",
        )

    return "active", None


def _persist_ledger_baseline(
    c,
    account_id: str,
    ts_code: str,
    baseline_qty: int,
    baseline_cost: float,
    updated_at: Optional[str] = None,
    snapshot_as_of: Optional[str] = None,
):
    """将快照/手工成本基线持久化到独立于展示归档的账本表 stock_cost_baselines（删展示归档不丢基线）。"""
    bq = int(baseline_qty or 0)
    bc = round(float(baseline_cost or 0.0), 2)
    if bq == 0 and abs(bc) <= 1e-6:
        return
    c.execute('''
        CREATE TABLE IF NOT EXISTS stock_cost_baselines (
            account_id TEXT NOT NULL,
            ts_code TEXT NOT NULL,
            baseline_qty INTEGER NOT NULL DEFAULT 0,
            baseline_cost REAL NOT NULL DEFAULT 0.0,
            snapshot_as_of TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (account_id, ts_code)
        )
    ''')
    scb_cols = table_columns(c, "stock_cost_baselines")
    if "snapshot_as_of" not in scb_cols:
        c.execute("ALTER TABLE stock_cost_baselines ADD COLUMN snapshot_as_of TEXT")
    norm_sao = (str(snapshot_as_of).strip() if snapshot_as_of is not None else None) or None
    c.execute(
        '''
        INSERT INTO stock_cost_baselines (
            account_id, ts_code, baseline_qty, baseline_cost, snapshot_as_of, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, ts_code) DO UPDATE SET
            baseline_qty = excluded.baseline_qty,
            baseline_cost = excluded.baseline_cost,
            snapshot_as_of = COALESCE(excluded.snapshot_as_of, stock_cost_baselines.snapshot_as_of),
            updated_at = excluded.updated_at
        ''',
        (account_id, ts_code, bq, bc, norm_sao, updated_at or sh_timestamp_str()),
    )


def _read_ledger_baseline(c, account_id: str, ts_code: str) -> tuple[int, float]:
    """读取单只股票的持久化底仓/手工成本基线：以独立账本表 stock_cost_baselines 为权威来源，
    仅在账本表无记录时回退至非手工展示归档 archived_holdings（绝不被手工展示归档覆盖）。
    """
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "stock_cost_baselines" in tables:
        srow = c.execute(
            "SELECT COALESCE(baseline_qty, 0) AS baseline_qty, COALESCE(baseline_cost, 0.0) AS baseline_cost "
            "FROM stock_cost_baselines WHERE account_id = ? AND ts_code = ?",
            (account_id, ts_code),
        ).fetchone()
        if srow:
            sq = int(srow["baseline_qty"] or 0)
            sc = float(srow["baseline_cost"] or 0.0)
            if sq != 0 or abs(sc) > 1e-6:
                return sq, round(sc, 2)
    if "archived_holdings" in tables:
        arch_cols = table_columns(c, "archived_holdings")
        if "baseline_cost" in arch_cols or "baseline_qty" in arch_cols:
            bc_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols else "0.0 AS baseline_cost"
            bq_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols else "0 AS baseline_qty"
            man_where = " AND COALESCE(is_manual, 0) != 1" if "is_manual" in arch_cols else ""
            arow = c.execute(
                f"SELECT {bq_sel}, {bc_sel} FROM archived_holdings "
                f"WHERE account_id = ? AND ts_code = ?{man_where} ORDER BY id DESC LIMIT 1",
                (account_id, ts_code),
            ).fetchone()
            if arow:
                aq = int(arow["baseline_qty"] or 0)
                ac = float(arow["baseline_cost"] or 0.0)
                if aq != 0 or abs(ac) > 1e-6:
                    return aq, round(ac, 2)
    return 0, 0.0


def _delete_ledger_baseline(c, account_id: str, ts_code: Optional[str] = None):
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "stock_cost_baselines" not in tables:
        return
    if ts_code is None:
        c.execute("DELETE FROM stock_cost_baselines WHERE account_id = ?", (account_id,))
    else:
        c.execute("DELETE FROM stock_cost_baselines WHERE account_id = ? AND ts_code = ?", (account_id, ts_code))


def _upsert_archived_stats(c, account_id: str, ts_code: str, stock_name: str, stats: dict):
    """按统一周期汇总结果写入/更新 archived_holdings（同步持久化非零基线到独立账本表 stock_cost_baselines）。
    严格保护手工归档（is_manual = 1）以及升级前来源未知的存量归档（is_manual = -1 / NULL）：
    自动重放绝不覆盖手工或来源未知展示归档（须由用户显式通过 POST /archived 确认刷新），
    仅把账本级非零底仓基线持久化到独立账本表 stock_cost_baselines！
    """
    arch_cols = table_columns(c, "archived_holdings")
    has_bc = "baseline_cost" in arch_cols
    has_bq = "baseline_qty" in arch_cols
    has_man = "is_manual" in arch_cols
    has_lcd = "last_closed_date" in arch_cols
    has_lct = "last_closed_tx_id" in arch_cols
    man_sel = ", COALESCE(is_manual, -1) AS is_manual" if has_man else ", 0 AS is_manual"
    c.execute(
        f"SELECT id{man_sel} FROM archived_holdings WHERE account_id = ? AND ts_code = ? ORDER BY id DESC LIMIT 1",
        (account_id, ts_code),
    )
    existing = c.fetchone()
    archived_at = sh_timestamp_str()
    b_cost = round(float(stats.get("baseline_cost", 0.0)), 2)
    b_qty = int(stats.get("baseline_qty", 0))
    b_sao = stats.get("snapshot_as_of")
    if existing is not None:
        existing_man = int(existing["is_manual"]) if existing["is_manual"] is not None else -1
        if existing_man != 0:
            if b_qty != 0 or abs(b_cost) > 1e-6:
                _persist_ledger_baseline(
                    c, account_id, ts_code, b_qty, b_cost, archived_at,
                    snapshot_as_of=b_sao,
                )
            return
    cols = [
        "stock_name", "total_buy_amount", "total_sell_amount",
        "total_dividend", "total_profit", "profit_pct", "total_fees",
        "first_buy_date", "last_sell_date", "archived_at",
    ]
    vals = [
        stock_name or ts_code,
        round(float(stats.get("total_buy_amount", 0.0)), 2),
        round(float(stats.get("total_sell_amount", 0.0)), 2),
        round(float(stats.get("total_dividend", 0.0)), 2),
        round(float(stats.get("total_profit", 0.0)), 2),
        round(float(stats.get("profit_pct", 0.0)), 2),
        round(float(stats.get("total_fees", 0.0)), 2),
        stats.get("first_buy_date"),
        stats.get("last_sell_date"),
        archived_at,
    ]
    if has_lcd:
        cols.append("last_closed_date")
        vals.append(stats.get("last_closed_date"))
    if has_lct:
        cols.append("last_closed_tx_id")
        vals.append(stats.get("last_closed_tx_id"))
    if has_bc:
        cols.append("baseline_cost")
        vals.append(b_cost)
    if has_bq:
        cols.append("baseline_qty")
        vals.append(b_qty)
    if has_man:
        cols.append("is_manual")
        vals.append(0)
    if existing:
        set_clause = ", ".join(f"{col} = ?" for col in cols)
        c.execute(f"UPDATE archived_holdings SET {set_clause} WHERE id = ?", (*vals, existing["id"]))
    else:
        ins_cols = ["account_id", "ts_code"] + cols
        ph = ", ".join("?" for _ in ins_cols)
        c.execute(
            f"INSERT INTO archived_holdings ({', '.join(ins_cols)}) VALUES ({ph})",
            (account_id, ts_code, *vals),
        )
    if b_qty != 0 or abs(b_cost) > 1e-6:
        _persist_ledger_baseline(
            c, account_id, ts_code, b_qty, b_cost, archived_at,
            snapshot_as_of=b_sao,
        )


def _resolve_settlement_fx(ts_code: str, trans_type: str, trade_date: str,
                           price_currency: Optional[str], fx_rate: Optional[float]) -> tuple[float, str]:
    """解析单笔交易折算人民币的汇率系数。
    普通港股 HKD 柜台（非 8xxxx.HK 人民币柜台）在 BUY/SELL/RIGHTS 时，
    若未显式声明 price_currency='CNY'，则按成交日港股通汇率（或显式 fx_rate）折算为 CNY 入账。
    """
    from web.backend.services.fx_rates import is_hk_hkd_counter, get_hkd_cny_rate
    if trans_type not in ('BUY', 'SELL', 'RIGHTS'):
        return 1.0, 'CNY'
    if not is_hk_hkd_counter(ts_code):
        return 1.0, 'CNY'
    curr = (price_currency or 'HKD').strip().upper()
    if curr == 'CNY':
        return 1.0, 'CNY'
    if fx_rate is not None:
        return float(fx_rate), 'HKD'
    rate = get_hkd_cny_rate(trade_date=trade_date)
    return float(rate), 'HKD'


def _legacy_transaction_request_hash(trans: TransactionCreate) -> str:
    """兼容升级前 HEAD(afb6aa0) 仅含 10 个核心字段的幂等请求摘要。"""
    import hashlib as _hashlib
    import json as _json
    canonical = {
        "ts_code": (trans.ts_code or "").strip().upper(),
        "name": trans.name,
        "trans_type": trans.trans_type,
        "price": repr(float(trans.price)),
        "amount": int(trans.amount),
        "date": (trans.date or "").strip(),
        "fee": repr(float(trans.fee)),
        "stamp_tax": repr(float(trans.stamp_tax)),
        "buy_pb": repr(float(trans.buy_pb)) if trans.buy_pb is not None else None,
        "remarks": trans.remarks,
    }
    return _hashlib.sha256(_json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _transaction_request_hash(trans: TransactionCreate) -> str:
    import hashlib as _hashlib
    import json as _json
    canonical = {
        "ts_code": (trans.ts_code or "").strip().upper(),
        "name": trans.name,
        "trans_type": trans.trans_type,
        "price": repr(float(trans.price)),
        "amount": int(trans.amount),
        "date": (trans.date or "").strip(),
        "fee": repr(float(trans.fee)),
        "stamp_tax": repr(float(trans.stamp_tax)),
        "buy_pb": repr(float(trans.buy_pb)) if trans.buy_pb is not None else None,
        "remarks": trans.remarks,
        "price_currency": (trans.price_currency or "").strip().upper() or None,
        "fx_rate": repr(float(trans.fx_rate)) if trans.fx_rate is not None else None,
        "share_basis": int(trans.share_basis) if trans.share_basis is not None else None,
    }
    return _hashlib.sha256(_json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _validate_transaction(trans: TransactionCreate, allow_zero_price: bool = False, allow_zero_amount: bool = False):
    """拒绝非法交易输入；数量符号沿用现有约定（SELL 允许负数，统一取 abs；SPLIT 保留正负符号）。"""
    if trans.trans_type not in VALID_TRANS_TYPES:
        raise HTTPException(status_code=400, detail=f"不支持的交易类型: {trans.trans_type}")
    if not trans.ts_code or not trans.ts_code.strip():
        raise HTTPException(status_code=400, detail="股票代码不能为空")
    trans.ts_code = trans.ts_code.strip().upper()
    if trans.trans_type in ('BUY', 'RIGHTS', 'TRANSFER_OUT') and not _CANONICAL_TS_CODE_RE.fullmatch(trans.ts_code):
        raise HTTPException(status_code=400, detail=f"买入/配股/转出股票代码必须为标准 ASCII 格式（如 600519.SH / 000001.SZ / 830799.BJ / 400218.NQ / 00700.HK），收到: {trans.ts_code!r}")
    for label, value in (("价格", trans.price), ("手续费", trans.fee), ("印花税", trans.stamp_tax)):
        if not math.isfinite(value) or value < 0:
            raise HTTPException(status_code=400, detail=f"{label}必须是非负有限数值")
    if trans.trans_type == 'TRANSFER_OUT' and (trans.price != 0 or trans.fee != 0 or trans.stamp_tax != 0):
        raise HTTPException(status_code=400, detail="股份转出（TRANSFER_OUT）为无现金转出，价格、手续费与印花税必须为 0")
    if trans.buy_pb is not None and not math.isfinite(trans.buy_pb):
        raise HTTPException(status_code=400, detail="买入 PB 必须是有限数值")
    if trans.price_currency is not None and trans.price_currency.strip().upper() not in ('CNY', 'HKD'):
        raise HTTPException(status_code=400, detail="price_currency 仅支持 'CNY' 或 'HKD'")
    if trans.fx_rate is not None and (not math.isfinite(trans.fx_rate) or not (0.5 < trans.fx_rate < 2.0)):
        raise HTTPException(status_code=400, detail="汇率 fx_rate 必须是 (0.5, 2.0) 内的有限数值")
    if trans.share_basis is not None and trans.share_basis < 0:
        raise HTTPException(status_code=400, detail="持股基数 share_basis 不能为负数")
    if trans.fee_source is not None and trans.fee_source not in ("estimated", "confirmed"):
        raise HTTPException(status_code=400, detail="fee_source 仅支持 'estimated' 或 'confirmed'")
    if trans.amount == 0 and not allow_zero_amount:
        raise HTTPException(status_code=400, detail="数量不能为 0")
    if trans.trans_type in ('BUY', 'SELL') and trans.price <= 0 and not (allow_zero_price and trans.price == 0):
        raise HTTPException(status_code=400, detail="买入/卖出价格必须大于 0")
    if trans.trans_type in ('DIVIDEND', 'DIVIDEND_TAX') and trans.price <= 0 and not (allow_zero_price and trans.price == 0):
        raise HTTPException(status_code=400, detail="分红/红利税金额（单价）必须大于 0")
    if not is_iso_date(trans.date):
        raise HTTPException(status_code=400, detail="日期格式必须为补零的 YYYY-MM-DD")


# 可转债（110/111/113/118/123/127/128）与场内 ETF/LOF（51/52/56/58/159/16 开头）
# 免印花税与过户费；不影响普通 A 股正股的默认费率。
_EXEMPT_STAMP_TRANSFER_PREFIXES = (
    "110", "111", "113", "118", "123", "127", "128",
    "51", "52", "56", "58", "159", "16",
)


def _is_exempt_stamp_and_transfer(ts_code: str) -> bool:
    """可转债/场内 ETF/LOF 判定：仅 .SH/.SZ 且 6 位代码命中豁免前缀。"""
    code = str(ts_code or "").strip().upper()
    base, _, suffix = code.partition(".")
    if suffix not in ("SH", "SZ"):
        return False
    return len(base) == 6 and base.startswith(_EXEMPT_STAMP_TRANSFER_PREFIXES)


def _net_cash_effect(trans_type: str, total_amt: float, fee, stamp_tax) -> float:
    """单笔交易对账户现金的净影响（与 create_transaction / import_flow / asset_history 统一口径）。"""
    fee = fee or 0
    stamp_tax = stamp_tax or 0
    if trans_type == 'BUY':
        return -(total_amt + fee + stamp_tax)
    if trans_type == 'SELL':
        return total_amt - fee - stamp_tax
    if trans_type == 'RIGHTS':
        return -(total_amt + fee + stamp_tax)
    if trans_type == 'DIVIDEND':
        return total_amt
    if trans_type == 'DIVIDEND_TAX':
        return -total_amt
    return 0.0


class CostUpdateRequest(BaseModel):
    cost_price: float
    total_cost: float
    quantity: Optional[int] = None   # if provided, also update quantity (manual override)


class ArchiveRequest(BaseModel):
    ts_code: str
    stock_name: Optional[str] = None


def archive_holding(account_id: str, req: ArchiveRequest):
    """
    Backward-compatible shim for callers that still import archive APIs from
    transactions.py after the archive module split.
    """
    from web.backend.api.transactions_archive import archive_holding as archive_holding_impl

    return archive_holding_impl(account_id, req)

# --- Transaction APIs ---

@router.get("/transactions/{account_id}")
def get_transactions(account_id: str, ts_code: Optional[str] = None):
    """Get all transactions for an account, optionally filtered by stock"""
    with get_db() as conn:
        c = conn.cursor()
        
        if ts_code:
            c.execute('''
                SELECT * FROM transactions 
                WHERE account_id = ? AND ts_code = ?
                ORDER BY date DESC, id DESC
            ''', (account_id, ts_code))
        else:
            c.execute('''
                SELECT * FROM transactions 
                WHERE account_id = ?
                ORDER BY date DESC, id DESC
            ''', (account_id,))
        
        rows = c.fetchall()
    
    transactions = []
    for row in rows:
        rkeys = row.keys()
        transactions.append({
            "id": row["id"],
            "account_id": row["account_id"],
            "ts_code": row["ts_code"],
            "name": row["name"],
            "trans_type": row["trans_type"],
            "price": row["price"],
            "amount": row["amount"],
            "total_amt": row["total_amt"],
            "fee": row["fee"],
            "stamp_tax": row["stamp_tax"],
            "date": row["date"],
            "remarks": row["remarks"],
            "price_currency": row["price_currency"] if "price_currency" in rkeys else None,
            "fx_rate": row["fx_rate"] if "fx_rate" in rkeys else None,
            "fee_source": (row["fee_source"] if "fee_source" in rkeys and row["fee_source"] else "confirmed"),
            "est_fee": row["est_fee"] if "est_fee" in rkeys else None,
            "est_stamp_tax": row["est_stamp_tax"] if "est_stamp_tax" in rkeys else None,
            "created_at": row["created_at"]
        })
    
    return {"status": "success", "data": transactions}


@router.get("/fx-rate")
def get_trade_fx_rate(trade_date: Optional[str] = None):
    """查询指定交易日（或最新）港股通 HKD→CNY 汇率，供交易弹窗预估与后端入账保持同源。"""
    from web.backend.services.fx_rates import get_hkd_cny_rate
    return {
        "status": "success",
        "pair": "HKDCNY",
        "trade_date": trade_date,
        "rate": float(get_hkd_cny_rate(trade_date=trade_date)),
    }

def _check_idempotency_replay(c, account_id: str, trans: TransactionCreate) -> tuple[str, str, Optional[dict]]:
    """检查单次提交幂等键是否命中已有请求。返回 (req_id, req_hash, cached_replay_or_none)。"""
    req_id = (trans.client_request_id or "").strip()
    req_hash = _transaction_request_hash(trans) if req_id else ""
    if not req_id:
        return "", "", None
    import json as _json
    if not c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transaction_idempotency'"
    ).fetchone():
        c.execute('''
            CREATE TABLE IF NOT EXISTS transaction_idempotency (
                account_id TEXT NOT NULL,
                client_request_id TEXT NOT NULL,
                request_hash TEXT NOT NULL DEFAULT '',
                response_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (account_id, client_request_id)
            )
        ''')
    cols = {r[1] for r in c.execute("PRAGMA table_info(transaction_idempotency)").fetchall()}
    if "request_hash" not in cols:
        c.execute("ALTER TABLE transaction_idempotency ADD COLUMN request_hash TEXT NOT NULL DEFAULT ''")
    c.execute(
        'SELECT request_hash, response_json FROM transaction_idempotency WHERE account_id = ? AND client_request_id = ?',
        (account_id, req_id),
    )
    idem_row = c.fetchone()
    if idem_row:
        stored_hash = idem_row['request_hash'] or ""
        from web.backend.services.fx_rates import is_hk_hkd_counter
        _default_curr = (
            'HKD'
            if (is_hk_hkd_counter(trans.ts_code) and trans.trans_type in ('BUY', 'SELL', 'RIGHTS'))
            else 'CNY'
        )
        _req_curr = (trans.price_currency or "").strip().upper() or None
        legacy_match = (
            _req_curr in (None, _default_curr)
            and trans.fx_rate is None
            and trans.share_basis is None
            and stored_hash == _legacy_transaction_request_hash(trans)
        )
        if stored_hash != req_hash and not legacy_match:
            raise HTTPException(
                status_code=409,
                detail="幂等键冲突：该请求编号已用于另一笔不同内容的交易，请刷新后重新提交",
            )
        cached = _json.loads(idem_row['response_json'])
        if isinstance(cached, dict):
            cached["idempotent_replay"] = True
        return req_id, req_hash, cached
    return req_id, req_hash, None


def _find_duplicate_transactions(c, account_id: str, trans: TransactionCreate) -> list[dict]:
    """跨渠道业务级查重：不区分原录入来源（手工/截图/券商流水），检测同账户同日同标的同金额/数量记录。"""
    tx_cols = table_columns(c, "transactions")
    unb_cond = " AND COALESCE(is_unbooked, 0) = 0" if "is_unbooked" in tx_cols else ""
    fs_sel = "COALESCE(fee_source, 'confirmed') AS fee_source" if "fee_source" in tx_cols else "'confirmed' AS fee_source"
    rows = c.execute(
        f"""
        SELECT id, date, trans_type, ts_code, name, price, amount, total_amt, fee, stamp_tax, remarks, {fs_sel}
        FROM transactions
        WHERE account_id = ? AND ts_code = ? AND trans_type = ? AND date = ?{unb_cond}
        ORDER BY id DESC
        """,
        (account_id, trans.ts_code, trans.trans_type, trans.date),
    ).fetchall()
    if not rows:
        return []

    hits: list[dict] = []
    if trans.trans_type in ("DIVIDEND", "DIVIDEND_TAX"):
        fx_factor, _ = _resolve_settlement_fx(
            trans.ts_code, trans.trans_type, trans.date, trans.price_currency, trans.fx_rate
        )
        expected_total_cents = to_cents(round(abs(trans.price * trans.amount) * fx_factor, 2))
        for r in rows:
            if to_cents(r["total_amt"]) == expected_total_cents:
                hits.append(dict(r))
    elif trans.trans_type == "SPLIT":
        target_amt = int(trans.amount)
        for r in rows:
            if int(r["amount"] or 0) == target_amt:
                hits.append(dict(r))
    else:
        target_abs_amt = abs(int(trans.amount))
        target_price = float(trans.price)
        for r in rows:
            if abs(int(r["amount"] or 0)) == target_abs_amt and abs(float(r["price"] or 0.0) - target_price) < 0.001:
                hits.append(dict(r))
    return hits[:5]


def _create_transaction_in_conn(conn, account_id: str, trans: TransactionCreate) -> dict:
    """在调用方已持有的 BEGIN IMMEDIATE 写事务内创建单笔交易（不自行 commit/rollback）。
    供 create_transaction 与 screenshot_import 共用，保证跨入口串行查重与落库。
    """
    _validate_transaction(trans)
    now_ts = sh_timestamp_str()
    c = conn.cursor()

    # 服务端幂等去重：同账户 + 同 client_request_id 核对请求摘要，同内容返回首次结果，异内容返回 409 冲突
    req_id, req_hash, cached_replay = _check_idempotency_replay(c, account_id, trans)
    if cached_replay is not None:
        return cached_replay

    c.execute('SELECT 1 FROM accounts WHERE id = ?', (account_id,))
    if not c.fetchone():
        raise HTTPException(status_code=404, detail="Account not found")

    # 卖出/股份转出不能超过当前持仓；非正式转债配股需已有持仓（与导入重放口径统一，防止产生零持仓孤立配股）
    if trans.trans_type in ('SELL', 'TRANSFER_OUT'):
        c.execute('SELECT quantity FROM holdings WHERE account_id = ? AND ts_code = ?',
                  (account_id, trans.ts_code))
        held_row = c.fetchone()
        held_qty = held_row['quantity'] if held_row and held_row['quantity'] else 0
        if abs(trans.amount) > held_qty:
            act = "股份转出" if trans.trans_type == 'TRANSFER_OUT' else "卖出"
            raise HTTPException(status_code=400,
                                detail=f"{act}数量 {abs(trans.amount)} 超过当前持仓 {held_qty}")
    elif trans.trans_type == 'RIGHTS' and not is_formal_bond_code(trans.ts_code):
        c.execute('SELECT quantity FROM holdings WHERE account_id = ? AND ts_code = ?',
                  (account_id, trans.ts_code))
        held_row = c.fetchone()
        held_qty = held_row['quantity'] if held_row and held_row['quantity'] else 0
        if held_qty <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"配股需先持有对应股票底仓（{trans.ts_code} 当前持仓为 0）",
            )

    # 对分红/红利税统一在写锁内先执行已清仓快照与未知旧归档边界守卫（不依赖是否存在更晚交易 is_backdated，
    # 保证直接录入与 CSV / 截图三入口在清仓后未复买、已复买及零基线旧归档场景下口径完全一致）
    if trans.trans_type in ('DIVIDEND', 'DIVIDEND_TAX'):
        from web.backend.api.import_flow import (
            _assert_no_snapshot_overlap_for_import,
            _compute_account_baselines,
        )
        from web.backend.utils import LedgerConflictError
        try:
            _eq_baselines, _, _ = _compute_account_baselines(
                c, account_id, target_codes={trans.ts_code}
            )
            _eq_bm = _eq_baselines.get(trans.ts_code)
            if _eq_bm and (
                _eq_bm.get("closed_cycle_baseline")
                or _eq_bm.get("legacy_display_boundary")
                or _eq_bm.get("unverified_legacy")
            ):
                _assert_no_snapshot_overlap_for_import(
                    trans.ts_code,
                    trans.date,
                    trans.trans_type,
                    _eq_bm,
                )
        except LedgerConflictError as lce:
            raise HTTPException(status_code=409, detail=str(lce))

    # 补录：已有晚于本笔日期的交易时，写入后需按时间重放该股票持仓（若该股存在下游合并链则同步重算整条链）
    c.execute('SELECT 1 FROM transactions WHERE account_id = ? AND ts_code = ? AND date > ? LIMIT 1',
              (account_id, trans.ts_code, trans.date))
    is_backdated = c.fetchone() is not None
    backdate_downstream_pairs: list = []
    backdate_chain_baselines: dict[str, tuple[int, float]] = {}
    backdate_pre_opening_ids: dict[str, Optional[int]] = {}
    backdate_base_qty = 0
    backdate_base_cost = 0.0
    backdate_active_delta = 0.0

    if is_backdated:
        history = _fetch_stock_txns(c, account_id, trans.ts_code, include_unbooked=True)

        # 若为分红/红利税且存在经核验的持久化账本基线（如已清仓快照底仓 stock_cost_baselines），
        # 已通过上方共享边界守卫校验，沿用持久化底仓做同事务重放，使三入口口径一致！
        used_verified_equity_baseline = False
        if trans.trans_type in ('DIVIDEND', 'DIVIDEND_TAX'):
            lb_q_bd, lb_c_bd = _read_ledger_baseline(c, account_id, trans.ts_code)
            if lb_q_bd != 0 or abs(lb_c_bd) > 1e-6:
                _, bd_pairs_pre = _collect_merger_dependency_chain(
                    c, account_id, set(), [trans.ts_code]
                )
                eq_bq, eq_bc, eq_acd, eq_err = _capture_equity_replay_baseline(
                    c, account_id, trans.ts_code, allow_active_delta=(not bool(bd_pairs_pre))
                )
                if eq_err is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"该股票{eq_err}，无法安全补录历史分红/红利税，已拒绝",
                    )
                backdate_base_qty = int(eq_bq or 0)
                backdate_base_cost = float(eq_bc or 0.0)
                backdate_active_delta = float(eq_acd or 0.0)
                used_verified_equity_baseline = True

        if not used_verified_equity_baseline:
            # 历史不完整（快照导入/手工改过成本）时，重放会覆盖基线：拒绝自动补录
            reason = _history_incomplete_reason(c, account_id, trans.ts_code, history)
            if reason:
                raise HTTPException(
                    status_code=409,
                    detail=(f"该股票{reason}。为避免覆盖，暂不支持补录早于已有交易的记录；"
                            f"请按最新日期录入，或先补全交易历史。"))

        # 若该股存在已持久化的下游吸收合并链，补录前先捕获整条下游链的可验证基线
        bd_codes, backdate_downstream_pairs = _collect_merger_dependency_chain(
            c, account_id, set(), [trans.ts_code]
        )
        if backdate_downstream_pairs:
            for acode in bd_codes:
                bqty, bcost, berr = _capture_stock_baseline(c, account_id, acode)
                if berr is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"补录将影响下游吸收合并链，但 {berr}，已拒绝，请先手工核对",
                    )
                backdate_chain_baselines[acode] = (int(bqty), float(bcost))

        # 补录前按同一账本基线记录当前周期开仓 BUY 流水 ID，防止早日无 PB 开仓后沿用后续加仓遗留的 buy_pb
        if backdate_downstream_pairs:
            for acode, (bqty, bcost) in backdate_chain_baselines.items():
                pre_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                pre_cyc = _replay_stock_cycles(pre_seq, ts_code=acode, base_qty=bqty, base_cost=bcost)
                backdate_pre_opening_ids[acode] = pre_cyc.get("active_first_buy_tx_id")
        else:
            pre_cyc = _replay_stock_cycles(
                history, ts_code=trans.ts_code, base_qty=backdate_base_qty, base_cost=backdate_base_cost
            )
            backdate_pre_opening_ids[trans.ts_code] = pre_cyc.get("active_first_buy_tx_id")

        # 按日期插入完整序列，逐笔检查每次卖出/配股/合并转出时的可卖与转出股数一致性
        new_row = {'trans_type': trans.trans_type, 'amount': trans.amount,
                   'total_amt': 0, 'fee': 0, 'stamp_tax': 0, 'date': trans.date,
                   'remarks': trans.remarks}
        pos = next((i for i, r in enumerate(history) if r['date'] > trans.date), len(history))
        _, _, oversell = _replay_position(
            history[:pos] + [new_row] + history[pos:],
            ts_code=trans.ts_code,
            base_qty=backdate_base_qty,
            base_cost=backdate_base_cost,
            check_merger_qty=True,
            check_merger_cost=False,
        )
        if oversell is not None:
            if oversell.get('trans_type') == 'MERGE_OUT':
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"补录后 {oversell['date']} 的吸收合并转出前持仓数量与已持久化转出数量"
                        f"（{abs(oversell['amount'])} 股）不一致，已拒绝"
                    ),
                )
            if oversell.get('trans_type') == 'RIGHTS':
                raise HTTPException(
                    status_code=400,
                    detail=f"补录后 {oversell['date']} 的配股 {abs(oversell['amount'])} 股缺少对应持仓底仓")
            if oversell.get('trans_type') == 'TRANSFER_OUT':
                raise HTTPException(
                    status_code=400,
                    detail=f"补录后 {oversell['date']} 的股份转出 {abs(oversell['amount'])} 股超过当时持仓")
            raise HTTPException(
                status_code=400,
                detail=f"补录后 {oversell['date']} 的卖出 {abs(oversell['amount'])} 股超过当时持仓")

    # Get account's broker settings for fee calculation
    c.execute('''
        SELECT b.commission_rate, b.min_commission, b.stamp_tax_rate, b.transfer_fee_rate
        FROM accounts a
        LEFT JOIN brokers b ON a.broker_id = b.id
        WHERE a.id = ?
    ''', (account_id,))
    broker_row = c.fetchone()

    # Default rates if no broker linked
    commission_rate = 0.0003
    min_commission = 5.0
    stamp_tax_rate = 0.001
    transfer_fee_rate = 0.00002

    if broker_row and broker_row[0] is not None:
        commission_rate = broker_row[0]
        min_commission = broker_row[1]
        stamp_tax_rate = broker_row[2]
        transfer_fee_rate = broker_row[3] if len(broker_row) > 3 and broker_row[3] is not None else transfer_fee_rate

    # Calculate total amount in CNY (quantized to cents BEFORE DB insert & cash/cost updates)
    if trans.trans_type == 'TRANSFER_OUT':
        fx_factor, settled_currency = 1.0, 'CNY'
        total_amt = 0.0
        fee = 0.0
        stamp_tax = 0.0
        store_amount = abs(int(trans.amount))
    else:
        fx_factor, settled_currency = _resolve_settlement_fx(
            trans.ts_code, trans.trans_type, trans.date, trans.price_currency, trans.fx_rate
        )
        total_amt = round(abs(trans.price * trans.amount) * fx_factor, 2)

        # Auto-calculate fees using broker rates if not provided
        fee = trans.fee
        stamp_tax = trans.stamp_tax
        is_hk = trans.ts_code.endswith(".HK")
        # 可转债与场内 ETF/LOF：过户费恒为 0，卖出未显式传印花税时不再自动计提
        fee_exempt = _is_exempt_stamp_and_transfer(trans.ts_code)
        transfer_fee = 0.0 if (is_hk or fee_exempt) else total_amt * transfer_fee_rate

        if trans.trans_type == 'BUY' and fee == 0:
            fee = max(total_amt * commission_rate, min_commission) + transfer_fee
        elif trans.trans_type == 'SELL':
            if fee == 0:
                fee = max(total_amt * commission_rate, min_commission) + transfer_fee
            if stamp_tax == 0 and not fee_exempt:
                stamp_tax = total_amt * stamp_tax_rate

        # 统一先量化为分，保证入库字段、现金变动、持仓成本与删改冲销逐分一致
        fee = round(fee, 2)
        stamp_tax = round(stamp_tax, 2)
        store_amount = trans.amount

    try:
        # SPLIT 提前校验合股/缩股数量合法性，避免先插入交易再报错
        if trans.trans_type == 'SPLIT':
            split_delta = int(trans.amount)
            c.execute(
                'SELECT id, quantity, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?',
                (account_id, trans.ts_code),
            )
            _split_existing = c.fetchone()
            if split_delta < 0:
                cur_qty = _split_existing['quantity'] if _split_existing else 0
                if cur_qty + split_delta < 0:
                    raise HTTPException(
                        status_code=400,
                        detail=f"合股/缩股减少数量（{abs(split_delta)}）超过当前持仓（{cur_qty}）",
                    )

        norm_share_basis = (
            int(trans.share_basis)
            if (trans.share_basis is not None and int(trans.share_basis) > 0)
            else None
        )
        tx_cols_ins = table_columns(c, "transactions")
        ins_cols = [
            "account_id", "ts_code", "name", "trans_type", "price", "amount",
            "total_amt", "fee", "stamp_tax", "date", "remarks", "created_at",
        ]
        ins_vals = [
            account_id, trans.ts_code, trans.name, trans.trans_type,
            trans.price, store_amount, total_amt,
            fee, stamp_tax, trans.date, trans.remarks, now_ts,
        ]
        if "price_currency" in tx_cols_ins:
            ins_cols.append("price_currency")
            ins_vals.append(settled_currency)
        if "fx_rate" in tx_cols_ins:
            ins_cols.append("fx_rate")
            ins_vals.append(fx_factor)
        if "share_basis" in tx_cols_ins:
            ins_cols.append("share_basis")
            ins_vals.append(norm_share_basis)
        if "source_version" in tx_cols_ins:
            ins_cols.append("source_version")
            ins_vals.append(2)
        if "orig_sig" in tx_cols_ins:
            ins_cols.append("orig_sig")
            ins_vals.append(
                canonical_tx_orig_sig(
                    trans.date, trans.ts_code, trans.trans_type,
                    store_amount, trans.price, total_amt, fee, stamp_tax,
                )
                if trans.trans_type not in ("DIVIDEND", "DIVIDEND_TAX")
                else None
            )
        if "buy_pb" in tx_cols_ins:
            ins_cols.append("buy_pb")
            ins_vals.append(
                float(trans.buy_pb)
                if (
                    trans.trans_type == "BUY"
                    and trans.buy_pb is not None
                    and math.isfinite(float(trans.buy_pb))
                    and float(trans.buy_pb) > 0
                )
                else None
            )
        if trans.fee_source in ("estimated", "confirmed"):
            eff_fee_source = trans.fee_source
        elif trans.trans_type in ("BUY", "SELL"):
            eff_fee_source = "estimated"
        else:
            eff_fee_source = "confirmed"
        if "fee_source" in tx_cols_ins:
            ins_cols.append("fee_source")
            ins_vals.append(eff_fee_source)
        if "est_fee" in tx_cols_ins:
            ins_cols.append("est_fee")
            ins_vals.append(fee if eff_fee_source == "estimated" else None)
        if "est_stamp_tax" in tx_cols_ins:
            ins_cols.append("est_stamp_tax")
            ins_vals.append(stamp_tax if eff_fee_source == "estimated" else None)
        c.execute(
            f"INSERT INTO transactions ({', '.join(ins_cols)}) VALUES ({', '.join('?' for _ in ins_cols)})",
            tuple(ins_vals),
        )
        # Capture immediately — subsequent INSERT (e.g. holdings) will overwrite c.lastrowid
        trans_id = c.lastrowid
        equity_warning: Optional[str] = None

        # Update cash_balance in accounts table
        # net_cash_change is computed here for BUY/SELL/RIGHTS;
        # DIVIDEND/DIVIDEND_TAX update it in their own handlers.
        net_cash_change = 0.0
        if trans.trans_type == 'BUY':
            net_cash_change = from_cents(-to_cents(total_amt + fee + stamp_tax))
        elif trans.trans_type == 'SELL':
            net_cash_change = from_cents(to_cents(total_amt - fee - stamp_tax))
        elif trans.trans_type == 'RIGHTS':
            net_cash_change = from_cents(-to_cents(total_amt + fee + stamp_tax))

        if net_cash_change != 0:
            c.execute('UPDATE accounts SET cash_balance = ROUND(COALESCE(cash_balance, 0) + ?, 2) WHERE id = ?',
                     (net_cash_change, account_id))

        # 若该标的此前是未关联任何交易流水的纯快照持仓，在首次写入任意交易/分红前持久化其原始快照生效边界
        # （取 created_at/updated_at 的 ISO 日期上限，两者均缺省则标为 'UNKNOWN'），防止后续导入重叠流水绕过守卫！
        h_cols_cur = table_columns(c, "holdings")
        has_h_sao = "snapshot_as_of" in h_cols_cur
        latched_holding_sao: Optional[str] = None
        if has_h_sao and trans.trans_type in ('BUY', 'SELL', 'SPLIT', 'RIGHTS', 'DIVIDEND', 'DIVIDEND_TAX', 'TRANSFER_OUT'):
            c.execute(
                'SELECT id, quantity, created_at, updated_at, snapshot_as_of '
                'FROM holdings WHERE account_id = ? AND ts_code = ?',
                (account_id, trans.ts_code),
            )
            _snap_h = c.fetchone()
            if _snap_h and int(_snap_h['quantity'] or 0) > 0:
                latched_holding_sao = (_snap_h['snapshot_as_of'] or '').strip() or None
                if not latched_holding_sao:
                    _prior_for_latch = _fetch_stock_txns(
                        c, account_id, trans.ts_code, include_unbooked=False, exclude_id=trans_id
                    )
                    if not _prior_for_latch:
                        _latch_dates = []
                        for _dv in (_snap_h['created_at'], _snap_h['updated_at']):
                            _ds = str(_dv or '').strip()
                            if len(_ds) >= 10 and _ds[4] == '-' and _ds[7] == '-' and (_ds[:4] + _ds[5:7] + _ds[8:10]).isdigit():
                                _latch_dates.append(_ds[:10])
                        latched_holding_sao = max(_latch_dates) if _latch_dates else 'UNKNOWN'
                        c.execute(
                            'UPDATE holdings SET snapshot_as_of = ? WHERE id = ?',
                            (latched_holding_sao, _snap_h['id']),
                        )

        # Update holdings table
        if trans.trans_type in ('BUY', 'SELL'):
            c.execute('''
                SELECT id, quantity, total_cost FROM holdings
                WHERE account_id = ? AND ts_code = ?
            ''', (account_id, trans.ts_code))
            existing = c.fetchone()

            if trans.trans_type == 'BUY':
                buy_qty = abs(trans.amount)
                buy_cost = from_cents(to_cents(total_amt + fee + stamp_tax))

                if existing:
                    prev_qty = int(existing['quantity'] or 0)
                    new_qty = prev_qty + buy_qty
                    new_total_cost = round(float(existing['total_cost'] or 0.0) + buy_cost, 3)
                    new_cost_price = new_total_cost / new_qty if new_qty > 0 else 0
                    if prev_qty <= 0:
                        # 清仓残留 0 股行的新周期首次复买：写入本周期首买 PB（绝不继承上一周期）
                        rebuy_pb = trans.buy_pb if trans.buy_pb is not None else 0.0
                        c.execute('''
                            UPDATE holdings
                            SET quantity = ?, total_cost = ?, cost_price = ?, buy_pb = ?, updated_at = ?
                            WHERE id = ?
                        ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), rebuy_pb, now_ts, existing['id']))
                    else:
                        c.execute('''
                            UPDATE holdings
                            SET quantity = ?, total_cost = ?, cost_price = ?, updated_at = ?
                            WHERE id = ?
                        ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                        # NOTE: buy_pb is NOT updated on add-position — keeps first-buy PB of current cycle
                else:
                    cost_price = buy_cost / buy_qty if buy_qty > 0 else 0
                    first_buy_pb = trans.buy_pb if trans.buy_pb is not None else 0.0
                    c.execute('''
                        INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (account_id, trans.ts_code, trans.name, buy_qty,
                          round(cost_price, 4), round(buy_cost, 3), first_buy_pb, now_ts, now_ts))
                # 统一周期规则：清仓后复买保留已完成周期的 archived_holdings 归档记录（不再盲删），
                # 仅在删除卖出/补录重放证实历史上从未清仓时由 _rebuild_single_stock_holdings 清理无效归档。

            elif trans.trans_type == 'SELL':
                sell_qty = abs(trans.amount)
                if existing:
                    pre_clear_cost = float(existing['total_cost'] or 0.0)
                    new_qty = max(0, existing['quantity'] - sell_qty)
                    net_proceeds = from_cents(to_cents(total_amt - fee - stamp_tax))
                    new_total_cost = round(pre_clear_cost - net_proceeds, 3)
                    # 清仓截断：卖出后持仓归零，立即重置成本与 buy_pb 为 0，开启新周期
                    if new_qty == 0:
                        new_total_cost = 0.0
                    new_cost_price = new_total_cost / new_qty if new_qty > 0 else 0
                    if new_qty == 0:
                        c.execute('''
                            UPDATE holdings
                            SET quantity = ?, total_cost = ?, cost_price = ?, buy_pb = 0.0, updated_at = ?
                            WHERE id = ?
                        ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                    else:
                        c.execute('''
                            UPDATE holdings
                            SET quantity = ?, total_cost = ?, cost_price = ?, updated_at = ?
                            WHERE id = ?
                        ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                    if has_h_sao and new_qty == 0:
                        c.execute('UPDATE holdings SET snapshot_as_of = NULL WHERE id = ?', (existing['id'],))
                    # 当期卖出清仓（非补录路径）：立即写入/刷新归档汇总，保留快照底仓成本与快照边界
                    if not is_backdated and new_qty == 0:
                        _recalculate_archived_holdings(
                            c, account_id, trans.ts_code,
                            trans.name or trans.ts_code,
                            pre_clear_cost=pre_clear_cost,
                            final_sell_net=net_proceeds,
                            exclude_tx_id=trans_id,
                            pre_clear_qty=int(existing['quantity'] or 0),
                            snapshot_as_of=latched_holding_sao,
                        )

        elif trans.trans_type == 'TRANSFER_OUT':
            if not is_backdated:
                c.execute('''
                    SELECT id, quantity, total_cost, buy_pb FROM holdings
                    WHERE account_id = ? AND ts_code = ?
                ''', (account_id, trans.ts_code))
                existing = c.fetchone()
                out_qty = abs(int(store_amount))
                if existing:
                    pre_qty = int(existing['quantity'] or 0)
                    pre_clear_cost = float(existing['total_cost'] or 0.0)
                    if _history_incomplete_reason(c, account_id, trans.ts_code) is None:
                        fb_pb = existing['buy_pb'] if existing['buy_pb'] is not None else 0.0
                        xout_warns = _rebuild_single_stock_holdings(
                            conn, account_id, trans.ts_code, fallback_buy_pb=fb_pb
                        )
                        if xout_warns:
                            equity_warning = "；".join(dict.fromkeys(([equity_warning] if equity_warning else []) + xout_warns))
                    else:
                        removed_cost = round(pre_clear_cost * out_qty / pre_qty, 3) if pre_qty > 0 else 0.0
                        new_qty = max(0, pre_qty - out_qty)
                        new_total_cost = 0.0 if new_qty == 0 else round(pre_clear_cost - removed_cost, 3)
                        new_cost_price = new_total_cost / new_qty if new_qty > 0 else 0.0
                        if new_qty == 0:
                            c.execute('''
                                UPDATE holdings
                                SET quantity = ?, total_cost = ?, cost_price = ?, buy_pb = 0.0, updated_at = ?
                                WHERE id = ?
                            ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                        else:
                            c.execute('''
                                UPDATE holdings
                                SET quantity = ?, total_cost = ?, cost_price = ?, updated_at = ?
                                WHERE id = ?
                            ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                        if has_h_sao and new_qty == 0:
                            c.execute('UPDATE holdings SET snapshot_as_of = NULL WHERE id = ?', (existing['id'],))
                        if new_qty == 0:
                            _recalculate_archived_holdings(
                                c, account_id, trans.ts_code,
                                trans.name or trans.ts_code,
                                pre_clear_cost=pre_clear_cost,
                                final_sell_net=0.0,
                                exclude_tx_id=trans_id,
                                pre_clear_qty=pre_qty,
                                snapshot_as_of=latched_holding_sao,
                            )

        # Handle SPLIT/BONUS (正数为送股/拆股，负数为合股/缩股)
        elif trans.trans_type == 'SPLIT':
            c.execute('''
                SELECT id, quantity, total_cost FROM holdings
                WHERE account_id = ? AND ts_code = ?
            ''', (account_id, trans.ts_code))
            existing = c.fetchone()
            split_delta = int(trans.amount)

            if existing:
                pre_clear_cost = float(existing['total_cost'] or 0.0)
                new_qty = existing['quantity'] + split_delta
                new_total_cost = 0.0 if new_qty == 0 else existing['total_cost']
                new_cost_price = new_total_cost / new_qty if new_qty > 0 else 0.0
                if new_qty == 0:
                    c.execute('''
                        UPDATE holdings
                        SET quantity = ?, total_cost = ?, cost_price = ?, buy_pb = 0.0, updated_at = ?
                        WHERE id = ?
                    ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                else:
                    c.execute('''
                        UPDATE holdings
                        SET quantity = ?, total_cost = ?, cost_price = ?, updated_at = ?
                        WHERE id = ?
                    ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                if has_h_sao and new_qty == 0:
                    c.execute('UPDATE holdings SET snapshot_as_of = NULL WHERE id = ?', (existing['id'],))
                if not is_backdated and existing['quantity'] > 0 and new_qty == 0:
                    _recalculate_archived_holdings(
                        c, account_id, trans.ts_code,
                        trans.name or trans.ts_code,
                        pre_clear_cost=pre_clear_cost,
                        final_sell_net=0.0,
                        exclude_tx_id=trans_id,
                        pre_clear_qty=int(existing['quantity'] or 0),
                        snapshot_as_of=latched_holding_sao,
                    )
            else:
                c.execute('''
                    INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 0, 0, ?, ?)
                ''', (account_id, trans.ts_code, trans.name, split_delta, now_ts, now_ts))

        # Handle RIGHTS
        elif trans.trans_type == 'RIGHTS':
            c.execute('''
                SELECT id, quantity, total_cost FROM holdings
                WHERE account_id = ? AND ts_code = ?
            ''', (account_id, trans.ts_code))
            existing = c.fetchone()

            rights_qty = abs(trans.amount)
            rights_cost = from_cents(to_cents(total_amt + fee + stamp_tax))

            if existing:
                new_qty = existing['quantity'] + rights_qty
                new_total_cost = round(float(existing['total_cost'] or 0.0) + rights_cost, 3)
                new_cost_price = new_total_cost / new_qty if new_qty > 0 else 0
                if new_qty == 0:
                    c.execute('''
                        UPDATE holdings
                        SET quantity = ?, total_cost = ?, cost_price = ?, buy_pb = 0.0, updated_at = ?
                        WHERE id = ?
                    ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                else:
                    c.execute('''
                        UPDATE holdings
                        SET quantity = ?, total_cost = ?, cost_price = ?, updated_at = ?
                        WHERE id = ?
                    ''', (new_qty, round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
            else:
                cost_price = rights_cost / rights_qty if rights_qty > 0 else 0
                c.execute('''
                    INSERT INTO holdings (account_id, ts_code, name, quantity, cost_price, total_cost, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ''', (account_id, trans.ts_code, trans.name, rights_qty, round(cost_price, 4), round(rights_cost, 3), now_ts, now_ts))

        # Handle DIVIDEND
        elif trans.trans_type == 'DIVIDEND':
            c.execute('''
                SELECT id, quantity, total_cost FROM holdings
                WHERE account_id = ? AND ts_code = ?
            ''', (account_id, trans.ts_code))
            existing = c.fetchone()

            dividend_amount = from_cents(to_cents(total_amt))
            target_cycle = "active"
            arch = None
            cyc = None
            lb_qty_d, lb_cost_d = 0, 0.0
            if not is_backdated:
                arch_cols_d = table_columns(c, "archived_holdings")
                b_c_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols_d else "0.0 AS baseline_cost"
                b_q_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols_d else "0 AS baseline_qty"
                man_sel_d = "COALESCE(is_manual, -1) AS is_manual" if "is_manual" in arch_cols_d else "0 AS is_manual"
                c.execute(
                    f'SELECT id, total_buy_amount, total_dividend, total_profit, last_sell_date, {b_c_sel}, {b_q_sel}, {man_sel_d} '
                    'FROM archived_holdings WHERE account_id = ? AND ts_code = ? ORDER BY id DESC LIMIT 1',
                    (account_id, trans.ts_code),
                )
                arch = c.fetchone()
                lb_qty_d, lb_cost_d = _read_ledger_baseline(c, account_id, trans.ts_code)
                if existing and existing['quantity'] > 0:
                    prior_txns = _fetch_stock_txns(c, account_id, trans.ts_code, include_unbooked=False, exclude_id=trans_id)
                    cyc = _replay_stock_cycles(
                        prior_txns, trans.ts_code,
                        base_qty=lb_qty_d,
                        base_cost=lb_cost_d,
                    )
                    if (arch and int(arch["is_manual"]) == 0) or cyc["has_closed_cycle"]:
                        eff_closed_date = cyc["last_closed_date"] or (arch["last_sell_date"] if arch else None)
                        eff_rebuy_date = cyc["cur_rebuy_date"] or (prior_txns[0]["date"] if prior_txns else None)
                        target_cycle, equity_warning = _classify_post_rebuy_equity(
                            "DIVIDEND", trans.date, norm_share_basis, trans.remarks, trans.ts_code,
                            eff_closed_date, cyc["last_closed_pre_clear_qty"], eff_rebuy_date,
                            int(existing["quantity"]), cyc["cur_had_sell"],
                            closed_possible_qtys=cyc["closed_cycle_qtys"],
                            active_possible_qtys=cyc["cur_cycle_qtys"],
                        )
                elif not existing or existing['quantity'] <= 0:
                    target_cycle = "closed"

            if existing and existing['quantity'] > 0 and target_cycle != "closed":
                new_total_cost = round(float(existing['total_cost'] or 0.0) - dividend_amount, 3)
                new_cost_price = new_total_cost / existing['quantity'] if existing['quantity'] > 0 else 0
                c.execute('''
                    UPDATE holdings
                    SET total_cost = ?, cost_price = ?, updated_at = ?
                    WHERE id = ?
                ''', (round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                # 流水完整（或独立账本表存有可验证基线）的清仓复买股票若展示归档曾被删除，新增分红时同事务补建旧周期归档
                if not is_backdated and arch is None and cyc is not None and cyc["has_closed_cycle"] and cyc["first_oversell"] is None:
                    _recalculate_archived_holdings(c, account_id, trans.ts_code, trans.name or trans.ts_code)
            elif not is_backdated and arch:
                # 保护手工归档（is_manual=1）及来源未知旧归档（is_manual=-1）：仅刷新已确认的系统自动归档（is_manual=0）
                if int(arch["is_manual"]) == 0:
                    new_div = from_cents(to_cents(arch['total_dividend']) + to_cents(dividend_amount))
                    new_profit = from_cents(to_cents(arch['total_profit']) + to_cents(dividend_amount))
                    buy_amt = float(arch['total_buy_amount'] or 0.0)
                    new_pct = round(new_profit / buy_amt * 100, 2) if buy_amt > 0 else 0.0
                    c.execute(
                        'UPDATE archived_holdings SET total_dividend = ?, total_profit = ?, '
                        'profit_pct = ?, archived_at = ? WHERE id = ?',
                        (new_div, new_profit, new_pct, now_ts, arch['id']),
                    )
            elif not is_backdated and target_cycle == "closed":
                # 展示归档被删除时，优先结合独立账本表 stock_cost_baselines 校验重放；
                # 若仍出现缺底仓超卖（无任何可恢复基线），返回 409 并整笔回滚，绝不按 0 成本伪造归档！
                closed_chk = cyc
                if closed_chk is None:
                    prior_txns_closed = _fetch_stock_txns(c, account_id, trans.ts_code, include_unbooked=False, exclude_id=trans_id)
                    closed_chk = _replay_stock_cycles(
                        prior_txns_closed, trans.ts_code, base_qty=lb_qty_d, base_cost=lb_cost_d
                    )
                if closed_chk["first_oversell"] is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"{trans.ts_code} 已清仓旧周期缺少可验证底仓基线（原归档已删除且历史含快照底仓），"
                            f"无法自动按零成本归档旧仓分红，已回滚，请先恢复归档或补全旧周期买入记录"
                        ),
                    )
                _recalculate_archived_holdings(c, account_id, trans.ts_code, trans.name or trans.ts_code)

            c.execute('UPDATE accounts SET cash_balance = ROUND(COALESCE(cash_balance, 0) + ?, 2) WHERE id = ?',
                     (dividend_amount, account_id))
            net_cash_change = dividend_amount

        # Handle DIVIDEND_TAX
        elif trans.trans_type == 'DIVIDEND_TAX':
            c.execute('''
                SELECT id, quantity, total_cost FROM holdings
                WHERE account_id = ? AND ts_code = ?
            ''', (account_id, trans.ts_code))
            existing = c.fetchone()

            tax_amount = from_cents(to_cents(total_amt))
            target_cycle = "active"
            arch = None
            cyc = None
            lb_qty_t, lb_cost_t = 0, 0.0
            if not is_backdated:
                arch_cols_t = table_columns(c, "archived_holdings")
                b_c_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols_t else "0.0 AS baseline_cost"
                b_q_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols_t else "0 AS baseline_qty"
                man_sel_t = "COALESCE(is_manual, -1) AS is_manual" if "is_manual" in arch_cols_t else "0 AS is_manual"
                c.execute(
                    f'SELECT id, total_buy_amount, total_dividend, total_profit, total_fees, last_sell_date, {b_c_sel}, {b_q_sel}, {man_sel_t} '
                    'FROM archived_holdings WHERE account_id = ? AND ts_code = ? ORDER BY id DESC LIMIT 1',
                    (account_id, trans.ts_code),
                )
                arch = c.fetchone()
                lb_qty_t, lb_cost_t = _read_ledger_baseline(c, account_id, trans.ts_code)
                if existing and existing['quantity'] > 0:
                    prior_txns = _fetch_stock_txns(c, account_id, trans.ts_code, include_unbooked=False, exclude_id=trans_id)
                    cyc = _replay_stock_cycles(
                        prior_txns, trans.ts_code,
                        base_qty=lb_qty_t,
                        base_cost=lb_cost_t,
                    )
                    if (arch and int(arch["is_manual"]) == 0) or cyc["has_closed_cycle"]:
                        eff_closed_date = cyc["last_closed_date"] or (arch["last_sell_date"] if arch else None)
                        eff_rebuy_date = cyc["cur_rebuy_date"] or (prior_txns[0]["date"] if prior_txns else None)
                        target_cycle, equity_warning = _classify_post_rebuy_equity(
                            "DIVIDEND_TAX", trans.date, norm_share_basis, trans.remarks, trans.ts_code,
                            eff_closed_date, cyc["last_closed_pre_clear_qty"], eff_rebuy_date,
                            int(existing["quantity"]), cyc["cur_had_sell"],
                            closed_possible_qtys=cyc["closed_cycle_qtys"],
                            active_possible_qtys=cyc["cur_cycle_qtys"],
                            closed_sell_qtys=cyc["closed_sell_qtys"],
                            active_sell_qtys=cyc["cur_sell_qtys"],
                        )
                elif not existing or existing['quantity'] <= 0:
                    target_cycle = "closed"

            if existing and existing['quantity'] > 0 and target_cycle != "closed":
                new_total_cost = round(float(existing['total_cost'] or 0.0) + tax_amount, 3)
                new_cost_price = new_total_cost / existing['quantity']
                c.execute('''
                    UPDATE holdings
                    SET total_cost = ?, cost_price = ?, updated_at = ?
                    WHERE id = ?
                ''', (round(new_total_cost, 3), round(new_cost_price, 4), now_ts, existing['id']))
                if not is_backdated and arch is None and cyc is not None and cyc["has_closed_cycle"] and cyc["first_oversell"] is None:
                    _recalculate_archived_holdings(c, account_id, trans.ts_code, trans.name or trans.ts_code)
            elif not is_backdated and arch:
                # 保护手工归档（is_manual=1）及来源未知旧归档（is_manual=-1）：仅刷新已确认的系统自动归档（is_manual=0）
                if int(arch["is_manual"]) == 0:
                    new_div = from_cents(to_cents(arch['total_dividend']) - to_cents(tax_amount))
                    new_profit = from_cents(to_cents(arch['total_profit']) - to_cents(tax_amount))
                    new_fees = from_cents(to_cents(arch['total_fees']) + to_cents(tax_amount))
                    buy_amt = float(arch['total_buy_amount'] or 0.0)
                    new_pct = round(new_profit / buy_amt * 100, 2) if buy_amt > 0 else 0.0
                    c.execute(
                        'UPDATE archived_holdings SET total_dividend = ?, total_profit = ?, '
                        'total_fees = ?, profit_pct = ?, archived_at = ? WHERE id = ?',
                        (new_div, new_profit, new_fees, new_pct, now_ts, arch['id']),
                    )
            elif not is_backdated and target_cycle == "closed":
                closed_chk = cyc
                if closed_chk is None:
                    prior_txns_closed = _fetch_stock_txns(c, account_id, trans.ts_code, include_unbooked=False, exclude_id=trans_id)
                    closed_chk = _replay_stock_cycles(
                        prior_txns_closed, trans.ts_code, base_qty=lb_qty_t, base_cost=lb_cost_t
                    )
                if closed_chk["first_oversell"] is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"{trans.ts_code} 已清仓旧周期缺少可验证底仓基线（原归档已删除且历史含快照底仓），"
                            f"无法自动按零成本归档旧仓红利税，已回滚，请先恢复归档或补全旧周期买入记录"
                        ),
                    )
                _recalculate_archived_holdings(c, account_id, trans.ts_code, trans.name or trans.ts_code)

            c.execute('UPDATE accounts SET cash_balance = ROUND(COALESCE(cash_balance, 0) - ?, 2) WHERE id = ?',
                     (tax_amount, account_id))
            net_cash_change = -tax_amount

        # 补录历史交易：增量结果与按时间重放不一致，以重放为准，若影响下游合并链则同事务重算整条链并透出告警
        if is_backdated:
            backdate_warnings: list[str] = []
            if backdate_downstream_pairs:
                _recompute_downstream_merger_pairs(c, account_id, backdate_downstream_pairs, backdate_chain_baselines)
                for acode, (bqty, bcost) in backdate_chain_baselines.items():
                    c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, acode))
                    pb_row = c.fetchone()
                    fb_pb = (pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None
                             else (trans.buy_pb or 0.0 if acode == trans.ts_code else 0.0))
                    backdate_warnings.extend(
                        _rebuild_single_stock_holdings(
                            conn, account_id, acode, fallback_buy_pb=fb_pb, base_qty=bqty, base_cost=bcost,
                            pre_opening_tx_id=backdate_pre_opening_ids.get(acode),
                        )
                    )
            else:
                c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?',
                          (account_id, trans.ts_code))
                pb_row = c.fetchone()
                fallback_buy_pb = (pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None
                                   else (trans.buy_pb or 0.0))
                backdate_warnings = _rebuild_single_stock_holdings(
                    conn, account_id, trans.ts_code,
                    fallback_buy_pb=fallback_buy_pb,
                    base_qty=backdate_base_qty,
                    base_cost=backdate_base_cost,
                    active_cost_delta=backdate_active_delta,
                    pre_opening_tx_id=backdate_pre_opening_ids.get(trans.ts_code),
                )
            if backdate_warnings:
                merged_warns = ([equity_warning] if equity_warning else []) + backdate_warnings
                equity_warning = "；".join(dict.fromkeys(merged_warns))

        resp_payload = {
            "status": "success",
            "message": "Transaction recorded successfully",
            "id": trans_id,
            "fee": fee,
            "stamp_tax": stamp_tax,
            "fee_source": eff_fee_source,
            "cash_change": round(net_cash_change, 2),
            "fx_rate": fx_factor,
            "price_currency": settled_currency,
        }
        if equity_warning:
            resp_payload["warning"] = equity_warning
        if req_id:
            import json as _json
            c.execute(
                '''
                INSERT INTO transaction_idempotency (account_id, client_request_id, request_hash, response_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ''',
                (account_id, req_id, req_hash, _json.dumps(resp_payload, ensure_ascii=False), now_ts),
            )
        return resp_payload
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/transactions/{account_id}")
def create_transaction(account_id: str, trans: TransactionCreate):
    """Create a new transaction (Buy/Sell/Dividend)"""
    _validate_transaction(trans)
    with get_db() as conn:
        # 先取写锁：校验持仓与写入处于同一事务，避免并发卖出同时通过检查
        conn.execute('BEGIN IMMEDIATE')
        try:
            c = conn.cursor()
            _, _, cached_replay = _check_idempotency_replay(c, account_id, trans)
            if cached_replay is not None:
                conn.rollback()
                return cached_replay
            if not trans.allow_duplicate:
                dup_hits = _find_duplicate_transactions(c, account_id, trans)
                if dup_hits:
                    conn.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "DUPLICATE_TRANSACTION",
                            "message": "检测到系统内已有相同日期、股票与数量/金额的记录，请确认是否重复录入",
                            "duplicates": dup_hits,
                        },
                    )
            resp = _create_transaction_in_conn(conn, account_id, trans)
            if isinstance(resp, dict) and resp.get("idempotent_replay"):
                conn.rollback()
            else:
                conn.commit()
            return resp
        except BaseException:
            conn.rollback()
            raise


# --- Holdings Rebuild Helpers ---

def _infer_min_base_qty(txns) -> int:
    """按成交先后顺序计算最低净股数前缀谷底，反推旧周期所需的最小底仓股数（不被清仓后复买股数抵消）。"""
    run_q = 0
    min_run_q = 0
    for t in txns:
        keys = t.keys()
        if "is_unbooked" in keys and t["is_unbooked"]:
            continue
        tt = t["trans_type"]
        a = int(t["amount"] or 0)
        if tt in ("BUY", "RIGHTS", "MERGE_IN"):
            run_q += abs(a)
        elif tt in ("SELL", "MERGE_OUT", "TRANSFER_OUT"):
            run_q -= abs(a)
        elif tt == "SPLIT":
            run_q += a
        if run_q < min_run_q:
            min_run_q = run_q
    return max(0, -min_run_q)


def _replay_stock_cycles(
    txns,
    ts_code: str = "",
    base_qty: int = 0,
    base_cost: float = 0.0,
    *,
    check_merger_qty: bool = True,
    check_merger_cost: bool = True,
) -> dict:
    """按时间顺序重放单只股票交易，统一处理净投入法、清仓截断、已完成周期归档累计与复买后延后权益归属。
    所有单笔交易金额统一通过 to_cents / from_cents 按整数分量化，彻底消除浮点累加漂移。
    """
    quantity = int(base_qty or 0)
    total_cost = round(float(base_cost or 0.0), 3)
    cur_invested_cost = round(float(base_cost or 0.0), 3)
    first_oversell = None

    # 当前进行中周期累计器（清仓事件发生时整体刷入 closed_*）
    cur_buy_cents = to_cents(base_cost)
    cur_sell_cents = 0
    cur_div_cents = 0
    cur_div_tax_cents = 0
    cur_fee_cents = 0
    cur_first_buy_date = None
    cur_last_sell_date = None
    cur_had_sell = False
    cur_rebuy_date = None
    cur_cycle_qtys: set[int] = {quantity} if quantity > 0 else set()
    cur_sell_qtys: set[int] = set()
    cur_sold_total = 0

    # 已完成（清仓）周期累计器
    has_closed_cycle = False
    had_valid_closed_cycle = False
    closed_cycle_count = 0
    had_closed_merger_out = False
    last_closed_date = None
    last_closed_tx_id = None
    last_closed_pre_clear_qty = 0
    closed_cycle_qtys: set[int] = set()
    closed_sell_qtys: set[int] = set()
    closed_buy_cents = 0
    closed_sell_cents = 0
    closed_div_cents = 0
    closed_div_tax_cents = 0
    closed_fee_cents = 0
    closed_first_buy_date = None
    closed_last_sell_date = None
    cur_first_buy_pb: Optional[float] = None
    cur_first_buy_tx_id = None
    cur_cycle_opened_by_buy = False
    closed_had_recorded_buy_pb = False
    last_cycle_pre_clear_cost = 0.0
    warnings: list[str] = []

    def _flush_closed_cycle(clear_date: Optional[str], pre_qty: int, pre_cost: float, clear_tx_id=None):
        nonlocal has_closed_cycle, had_valid_closed_cycle, closed_cycle_count, last_closed_date, last_closed_tx_id, last_closed_pre_clear_qty
        nonlocal closed_buy_cents, closed_sell_cents, closed_div_cents, closed_div_tax_cents, closed_fee_cents
        nonlocal closed_first_buy_date, closed_last_sell_date, last_cycle_pre_clear_cost, cur_invested_cost
        nonlocal cur_buy_cents, cur_sell_cents, cur_div_cents, cur_div_tax_cents, cur_fee_cents
        nonlocal cur_first_buy_date, cur_last_sell_date, cur_had_sell, cur_rebuy_date, cur_cycle_qtys, cur_sell_qtys, cur_sold_total
        nonlocal cur_first_buy_pb, cur_first_buy_tx_id, cur_cycle_opened_by_buy, closed_had_recorded_buy_pb
        has_closed_cycle = True
        if first_oversell is None:
            had_valid_closed_cycle = True
        closed_cycle_count += 1
        if clear_date:
            last_closed_date = clear_date
        if clear_tx_id is not None:
            last_closed_tx_id = clear_tx_id
        if pre_qty > 0:
            last_closed_pre_clear_qty = pre_qty
            closed_cycle_qtys.add(pre_qty)
        closed_cycle_qtys.update(cur_cycle_qtys)
        cur_cycle_qtys = set()
        closed_sell_qtys.update(cur_sell_qtys)
        cur_sell_qtys = set()
        cur_sold_total = 0
        last_cycle_pre_clear_cost = round(pre_cost, 3)
        closed_buy_cents += cur_buy_cents
        closed_sell_cents += cur_sell_cents
        closed_div_cents += cur_div_cents
        closed_div_tax_cents += cur_div_tax_cents
        closed_fee_cents += cur_fee_cents
        if cur_first_buy_date and not closed_first_buy_date:
            closed_first_buy_date = cur_first_buy_date
        if cur_last_sell_date:
            closed_last_sell_date = cur_last_sell_date
        if cur_first_buy_pb is not None:
            closed_had_recorded_buy_pb = True
        cur_buy_cents = 0
        cur_sell_cents = 0
        cur_div_cents = 0
        cur_div_tax_cents = 0
        cur_fee_cents = 0
        cur_invested_cost = 0.0
        cur_first_buy_date = None
        cur_last_sell_date = None
        cur_had_sell = False
        cur_rebuy_date = None
        cur_first_buy_pb = None
        cur_first_buy_tx_id = None
        cur_cycle_opened_by_buy = False

    for txn in txns:
        keys = txn.keys()
        if 'is_unbooked' in keys and txn['is_unbooked']:
            continue
        t = txn['trans_type']
        amt = int(txn['amount'] or 0)
        total_amt_val = float(txn['total_amt'] or 0.0)
        fee = float(txn['fee'] or 0.0)
        stamp_tax = float(txn['stamp_tax'] or 0.0)
        inherited = float(txn['inherited_cost'] or 0.0) if 'inherited_cost' in keys else 0.0
        tx_date = str(txn['date'] or '') if 'date' in keys else ''
        tx_remarks = txn['remarks'] if 'remarks' in keys else None

        if t == 'BUY':
            buy_qty = abs(amt)
            if quantity == 0 and buy_qty > 0 and has_closed_cycle and cur_rebuy_date is None and tx_date:
                cur_rebuy_date = tx_date
            tx_bpb = txn['buy_pb'] if 'buy_pb' in keys else None
            # 仅当期初（或清仓归零后）股数为 0 时的首笔买入才认定为当前周期的开仓 BUY；
            # 若存在期初快照底仓（base_qty > 0）或已有持仓，后续加仓买入绝不冒充开仓首买 PB。
            if quantity == 0 and buy_qty > 0:
                cur_cycle_opened_by_buy = True
                cur_first_buy_tx_id = txn['id'] if 'id' in keys else None
                if tx_bpb is not None and not isinstance(tx_bpb, bool):
                    try:
                        _pb_f = float(tx_bpb)
                        if math.isfinite(_pb_f) and _pb_f > 0:
                            cur_first_buy_pb = _pb_f
                    except (TypeError, ValueError, OverflowError):
                        pass
            cost_cents = to_cents(total_amt_val + fee + stamp_tax) + to_cents(inherited)
            quantity += buy_qty
            total_cost = round(total_cost + from_cents(cost_cents), 3)
            cur_invested_cost = round(cur_invested_cost + from_cents(cost_cents), 3)
            cur_buy_cents += cost_cents
            cur_fee_cents += to_cents(fee + stamp_tax)
            if tx_date and not cur_first_buy_date:
                cur_first_buy_date = tx_date
            if quantity > 0:
                cur_cycle_qtys.add(quantity)
        elif t == 'SELL':
            sell_qty = abs(amt)
            pre_qty = quantity
            pre_cost = total_cost
            if sell_qty > quantity and first_oversell is None:
                first_oversell = txn
            net_cents = to_cents(total_amt_val - fee - stamp_tax)
            quantity -= sell_qty
            total_cost = round(total_cost - from_cents(net_cents), 3)
            cur_sell_cents += net_cents
            cur_fee_cents += to_cents(fee + stamp_tax)
            cur_had_sell = True
            if sell_qty > 0:
                cur_sell_qtys.add(sell_qty)
                cur_sold_total += sell_qty
                cur_sell_qtys.add(cur_sold_total)
            if tx_date:
                cur_last_sell_date = tx_date
            if quantity <= 0:
                quantity = 0
                total_cost = 0.0   # 清仓截断
                _flush_closed_cycle(
                    tx_date or cur_last_sell_date, pre_qty, pre_cost,
                    clear_tx_id=(txn['id'] if 'id' in keys else None),
                )
            else:
                cur_invested_cost = invested_cost_after_sell(cur_invested_cost, pre_qty, quantity)
                cur_cycle_qtys.add(quantity)
        elif t == 'SPLIT':
            delta = int(amt or 0)
            pre_qty = quantity
            pre_cost = total_cost
            if delta > 0 and quantity == 0 and has_closed_cycle and cur_rebuy_date is None and tx_date:
                cur_rebuy_date = tx_date
            if delta < 0 and abs(delta) > quantity and first_oversell is None:
                first_oversell = txn
            quantity += delta   # total_cost unchanged; 负数代表合股/缩股
            if quantity <= 0:
                quantity = 0
                total_cost = 0.0
                if pre_qty > 0:
                    _flush_closed_cycle(
                        tx_date, pre_qty, pre_cost,
                        clear_tx_id=(txn['id'] if 'id' in keys else None),
                    )
            else:
                cur_cycle_qtys.add(quantity)
        elif t == 'RIGHTS':
            rq = abs(amt)
            if quantity <= 0 and not is_formal_bond_code(ts_code) and first_oversell is None:
                first_oversell = txn
            if quantity == 0 and rq > 0 and has_closed_cycle and cur_rebuy_date is None and tx_date:
                cur_rebuy_date = tx_date
            r_cents = to_cents(total_amt_val + fee + stamp_tax)
            quantity += rq
            total_cost = round(total_cost + from_cents(r_cents), 3)
            cur_invested_cost = round(cur_invested_cost + from_cents(r_cents), 3)
            cur_buy_cents += r_cents
            cur_fee_cents += to_cents(fee + stamp_tax)
            if tx_date and not cur_first_buy_date:
                cur_first_buy_date = tx_date
            if quantity > 0:
                cur_cycle_qtys.add(quantity)
        elif t == 'MERGE_OUT':
            # 吸收合并转出：原股票整体注销，成本由配对到账的新股继承
            # 校验转出前股数与已持久化转出数量、转出前成本与承接成本一致性，防止缺失快照底仓或删改买入伪装成零基线完整历史
            out_qty = abs(amt)
            pre_qty = quantity
            pre_cost = total_cost
            qty_mismatch = bool(check_merger_qty and out_qty > 0 and pre_qty != out_qty)
            cost_mismatch = bool(
                check_merger_cost
                and abs(inherited) > 1e-6
                and abs(to_cents(pre_cost) + to_cents(inherited)) > 5
            )
            if (qty_mismatch or cost_mismatch) and first_oversell is None:
                first_oversell = txn
            cur_buy_cents += to_cents(inherited)
            quantity = 0
            total_cost = 0.0
            had_closed_merger_out = True
            _flush_closed_cycle(
                tx_date, pre_qty, pre_cost,
                clear_tx_id=(txn['id'] if 'id' in keys else None),
            )
        elif t == 'TRANSFER_OUT':
            out_qty = abs(amt)
            if out_qty <= 0:
                continue
            if out_qty > quantity:
                if first_oversell is None:
                    first_oversell = txn
            else:
                pre_qty = quantity
                pre_cost = total_cost
                removed_cost, cur_invested_cost, removed_cents = transfer_out_cost_split(
                    cur_invested_cost, pre_qty, out_qty
                )
                quantity -= out_qty
                total_cost = round(total_cost - removed_cost, 3)
                cur_buy_cents -= removed_cents
                if quantity == 0:
                    total_cost = 0.0
                    _flush_closed_cycle(
                        tx_date, pre_qty, pre_cost,
                        clear_tx_id=(txn['id'] if 'id' in keys else None),
                    )
                else:
                    cur_cycle_qtys.add(quantity)
        elif t == 'MERGE_IN':
            mq = abs(amt)
            if quantity == 0 and mq > 0 and has_closed_cycle and cur_rebuy_date is None and tx_date:
                cur_rebuy_date = tx_date
            inh_cents = to_cents(inherited)
            quantity += mq
            total_cost = round(total_cost + from_cents(inh_cents), 3)
            cur_invested_cost = round(cur_invested_cost + from_cents(inh_cents), 3)
            cur_buy_cents += inh_cents
            if tx_date and not cur_first_buy_date:
                cur_first_buy_date = tx_date
            if quantity > 0:
                cur_cycle_qtys.add(quantity)
        elif t == 'DIVIDEND':
            div_cents = to_cents(total_amt_val)
            tx_sb = txn['share_basis'] if 'share_basis' in keys else None
            target, warn = _classify_post_rebuy_equity(
                'DIVIDEND', tx_date, tx_sb, tx_remarks, ts_code,
                last_closed_date, last_closed_pre_clear_qty, cur_rebuy_date,
                quantity, cur_had_sell,
                closed_possible_qtys=closed_cycle_qtys,
                active_possible_qtys=cur_cycle_qtys,
            )
            if warn:
                warnings.append(warn)
            if target == 'closed':
                closed_div_cents += div_cents
            else:
                if quantity > 0:
                    total_cost = round(total_cost - from_cents(div_cents), 3)
                cur_div_cents += div_cents
        elif t == 'DIVIDEND_TAX':
            tax_cents = to_cents(total_amt_val)
            tx_sb = txn['share_basis'] if 'share_basis' in keys else None
            target, warn = _classify_post_rebuy_equity(
                'DIVIDEND_TAX', tx_date, tx_sb, tx_remarks, ts_code,
                last_closed_date, last_closed_pre_clear_qty, cur_rebuy_date,
                quantity, cur_had_sell,
                closed_possible_qtys=closed_cycle_qtys,
                active_possible_qtys=cur_cycle_qtys,
                closed_sell_qtys=closed_sell_qtys,
                active_sell_qtys=cur_sell_qtys,
            )
            if warn:
                warnings.append(warn)
            if target == 'closed':
                closed_div_tax_cents += tax_cents
                closed_fee_cents += tax_cents
            else:
                if quantity > 0:
                    total_cost = round(total_cost + from_cents(tax_cents), 3)
                cur_div_tax_cents += tax_cents
                cur_fee_cents += tax_cents

    net_closed_div_cents = closed_div_cents - closed_div_tax_cents
    closed_profit_cents = closed_sell_cents + net_closed_div_cents - closed_buy_cents
    closed_buy_f = from_cents(closed_buy_cents)
    closed_profit_f = from_cents(closed_profit_cents)
    closed_stats = {
        "total_buy_amount": closed_buy_f,
        "total_sell_amount": from_cents(closed_sell_cents),
        "total_dividend": from_cents(net_closed_div_cents),
        "total_dividend_gross": from_cents(closed_div_cents),
        "total_dividend_tax": from_cents(closed_div_tax_cents),
        "total_fees": from_cents(closed_fee_cents),
        "total_profit": closed_profit_f,
        "profit_pct": round(closed_profit_f / closed_buy_f * 100, 2) if closed_buy_f > 0 else 0.0,
        "first_buy_date": closed_first_buy_date,
        "last_sell_date": closed_last_sell_date,
        "last_closed_date": last_closed_date,
        "last_closed_tx_id": last_closed_tx_id,
        "baseline_cost": round(float(base_cost or 0.0), 2),
        "baseline_qty": int(base_qty or 0),
    }

    return {
        "quantity": quantity,
        "total_cost": total_cost,
        "first_oversell": first_oversell,
        "has_closed_cycle": has_closed_cycle,
        "had_valid_closed_cycle": had_valid_closed_cycle,
        "closed_cycle_count": closed_cycle_count,
        "had_closed_merger_out": had_closed_merger_out,
        "closed_stats": closed_stats,
        "last_closed_date": last_closed_date,
        "last_closed_tx_id": last_closed_tx_id,
        "last_closed_pre_clear_qty": last_closed_pre_clear_qty,
        "closed_cycle_qtys": closed_cycle_qtys,
        "cur_cycle_qtys": cur_cycle_qtys,
        "closed_sell_qtys": closed_sell_qtys,
        "cur_sell_qtys": cur_sell_qtys,
        "cur_rebuy_date": cur_rebuy_date,
        "cur_had_sell": cur_had_sell,
        "active_first_buy_pb": cur_first_buy_pb,
        "active_first_buy_tx_id": cur_first_buy_tx_id,
        "active_cycle_opened_by_buy": cur_cycle_opened_by_buy,
        "closed_had_recorded_buy_pb": closed_had_recorded_buy_pb,
        "last_cycle_pre_clear_cost": last_cycle_pre_clear_cost,
        "warnings": warnings,
    }


def _resolve_legacy_archive_baseline(
    c,
    account_id: str,
    ts_code: str,
    arch_row,
    txns,
    *,
    check_holding_qty: bool = False,
) -> tuple[str, int, float, Optional[str]]:
    """统一解析并校验归档记录对应的底仓基线，供 DELETE/PUT/POST 归档、再次清仓与 import_flow 共用。

    返回 (status, baseline_qty, baseline_cost, error_detail)：
    - 'explicit'         : 独立账本表 stock_cost_baselines 已有权威基线，或非手工归档携带显式非零 baseline_*；
    - 'manual'           : 已确认的新版手工展示归档（is_manual=1），绝不写入或反推账本基线；
    - 'none'             : 无需快照底仓（无流水，或完整流水本身可在零基线下无超卖重放，防止旧版 POST /manual 污染账本）；
    - 'unverified_legacy': 流水确实缺少快照底仓，但库内既无 stock_cost_baselines 又无显式非零 baseline_*（含旧版 afb6aa0
                           自动漏记 0.00 成本归档或旧版手工展示归档，无法仅凭展示表独立证明买入成本）；
                           绝不写入 stock_cost_baselines，归档操作与再次清仓返回 409 保留原档，仅允许完整券商历史买入补导在零基线下核实补正！
    """
    existing_tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "stock_cost_baselines" in existing_tables:
        srow = c.execute(
            "SELECT COALESCE(baseline_qty, 0) AS baseline_qty, COALESCE(baseline_cost, 0.0) AS baseline_cost "
            "FROM stock_cost_baselines WHERE account_id = ? AND ts_code = ? LIMIT 1",
            (account_id, ts_code),
        ).fetchone()
        if srow:
            sq = int(srow["baseline_qty"] or 0)
            sc = float(srow["baseline_cost"] or 0.0)
            if sq != 0 or abs(sc) > 1e-6:
                return "explicit", sq, round(sc, 2), None

    if arch_row is None:
        return "none", 0, 0.0, None

    keys = arch_row.keys()
    is_manual_val = int(arch_row["is_manual"]) if ("is_manual" in keys and arch_row["is_manual"] is not None) else -1
    if is_manual_val == 1:
        return "manual", 0, 0.0, None

    bqty = int(arch_row["baseline_qty"] or 0) if "baseline_qty" in keys else 0
    bcost = float(arch_row["baseline_cost"] or 0.0) if "baseline_cost" in keys else 0.0
    if bqty != 0 or abs(bcost) > 1e-6:
        return "explicit", bqty, round(bcost, 2), None

    if not txns:
        return "none", 0, 0.0, None

    inferred_bq = _infer_min_base_qty(txns)
    zero_cyc = _replay_stock_cycles(txns, ts_code=ts_code, base_qty=0, base_cost=0.0)
    # 完整流水在零基线下即可无超卖重放（或仅有历史零底仓配股且无股数缺口）：
    # 绝不从来源未知的旧版展示 total_buy_amount 反推手工基线！
    _only_zero_rights = (
        inferred_bq == 0
        and zero_cyc["first_oversell"] is not None
        and zero_cyc["first_oversell"].get("trans_type") == "RIGHTS"
    )
    if inferred_bq == 0 and (zero_cyc["first_oversell"] is None or _only_zero_rights):
        return "none", 0, 0.0, None

    # 流水确实存在缺底仓/超卖，但既无独立账本基线又无显式 baseline_* 列：
    # 来源未知旧归档的 total_buy_amount 缺少独立成交凭证，绝不自动晋升为账本基线！
    return (
        "unverified_legacy",
        int(inferred_bq),
        0.0,
        f"旧归档 {ts_code} 缺少可独立核验的底仓买入成本凭证（未保存已核验基线，可能为旧版快照或旧手工展示归档），"
        f"已保留原归档并拒绝自动写入基线或覆盖；请先导入完整历史买入流水核对补正",
    )


def _replay_position(
    txns,
    ts_code: str = "",
    base_qty: int = 0,
    base_cost: float = 0.0,
    *,
    check_merger_qty: bool = True,
    check_merger_cost: bool = True,
):
    """按时间顺序重放交易，返回 (quantity, total_cost, first_oversell)。

    规则与 create_transaction / _rebuild_holdings 完全统一（净投入法 + 清仓截断 + 周期权益归属）。
    """
    res = _replay_stock_cycles(
        txns,
        ts_code=ts_code,
        base_qty=base_qty,
        base_cost=base_cost,
        check_merger_qty=check_merger_qty,
        check_merger_cost=check_merger_cost,
    )
    return res["quantity"], res["total_cost"], res["first_oversell"]


def _history_incomplete_reason(c, account_id: str, ts_code: str, history=None):
    """交易历史能否完整解释当前持仓；不能时返回原因文本，能则返回 None。

    两种情况视为不完整（快照导入/手工改过成本）：
    - 已有历史本身出现超卖/缺底仓（如快照持仓卖出清仓或吸收合并转出缺底仓），说明缺少早期买入记录
    - 当前持仓数量/成本与按交易记录重放的结果不一致
    """
    if history is None:
        history = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=True)
    replay_qty, replay_cost, history_oversell = _replay_position(history, ts_code=ts_code)
    c.execute('SELECT quantity, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?',
              (account_id, ts_code))
    h = c.fetchone()
    held_qty = (h['quantity'] or 0) if h else 0
    held_cost = (h['total_cost'] or 0.0) if h else 0.0
    if history_oversell is not None:
        ov_type = history_oversell.get('trans_type')
        if ov_type == 'MERGE_OUT':
            return (
                f"已有交易记录中 {history_oversell['date']} 的吸收合并转出 "
                f"{abs(history_oversell['amount'])} 股缺少匹配的持仓或底仓成本记录（可能含快照底仓或归档基线缺失）"
            )
        return (f"已有交易记录中 {history_oversell['date']} 的卖出 "
                f"{abs(history_oversell['amount'])} 股缺少对应的买入记录（可能来自快照导入的持仓）")
    if held_qty != replay_qty or abs(held_cost - replay_cost) > 0.0005:
        return (f"当前持仓（{held_qty} 股，成本 {held_cost:.2f}）与交易记录重算结果"
                f"（{replay_qty} 股，成本 {replay_cost:.2f}）不一致，可能含快照导入或手工修改的持仓")
    lb_qty, lb_cost = _read_ledger_baseline(c, account_id, ts_code)
    if lb_qty != 0 or abs(lb_cost) > 1e-6:
        return f"历史清仓周期含已持久化的快照/手工底仓基线（底仓 {lb_qty} 股，成本调整 {lb_cost:.2f}）"
    return None


def _capture_stock_baseline(c, account_id: str, ts_code: str) -> tuple[Optional[int], Optional[float], Optional[str]]:
    """捕获拆对/归属重放前单只股票可验证的底仓基线 (base_qty, base_cost, error_reason)。
    必须先读取并验证 archived_holdings / stock_cost_baselines 中已持久化的底仓基线，再判定是否可用零基线重放，
    防止「快照底仓 + MERGE_OUT」或「手工调成本清仓后删展示归档」被误判为零基线而丢失基线！
    """
    history = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=True)

    c.execute('SELECT quantity, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
    h = c.fetchone()
    held_qty = int(h['quantity'] or 0) if h else 0
    held_cost = float(h['total_cost'] or 0.0) if h else 0.0

    # 1) 优先校验持久化账本基线（archived_holdings 或独立账本表 stock_cost_baselines）
    arch_bqty, arch_bcost = _read_ledger_baseline(c, account_id, ts_code)
    if arch_bqty != 0 or abs(arch_bcost) > 1e-6:
        vq, vc, vo = _replay_position(history, ts_code=ts_code, base_qty=arch_bqty, base_cost=arch_bcost)
        if vo is None and vq == held_qty and abs(vc - held_cost) <= 0.0005:
            return arch_bqty, arch_bcost, None

    # 2) 无归档底仓时，若零基线可完整解释当前持仓则直接返回零基线
    if _history_incomplete_reason(c, account_id, ts_code, history) is None:
        return 0, 0.0, None

    if held_qty > 0:
        rq, rc, ro = _replay_position(history, ts_code=ts_code)
        if ro is None:
            bqty = held_qty - rq
            bcost = round(held_cost - rc, 3)
        else:
            uq = 0
            uc_cents = 0
            for pt in history:
                if pt.get("is_unbooked"):
                    continue
                t = pt["trans_type"]
                raw = int(pt["amount"] or 0)
                a = abs(raw)
                tot = float(pt["total_amt"] or 0.0)
                f = float(pt["fee"] or 0.0)
                st = float(pt["stamp_tax"] or 0.0)
                inh = float(pt["inherited_cost"] or 0.0)
                if t == "BUY":
                    uq += a
                    uc_cents += to_cents(tot + f + st) + to_cents(inh)
                elif t == "SELL":
                    uq -= a
                    uc_cents -= to_cents(tot - f - st)
                elif t == "RIGHTS":
                    uq += a
                    uc_cents += to_cents(tot + f + st)
                elif t == "SPLIT":
                    uq += raw
                elif t == "MERGE_IN":
                    uq += a
                    uc_cents += to_cents(inh)
                elif t == "DIVIDEND":
                    uc_cents -= to_cents(tot)
                elif t == "DIVIDEND_TAX":
                    uc_cents += to_cents(tot)
            bqty = held_qty - uq
            bcost = round(held_cost - from_cents(uc_cents), 3)

        if bqty < 0:
            return None, None, f"{ts_code} 当前持仓股数（{held_qty}）低于历史流水净股数，无法安全重放基线"
        vcyc = _replay_stock_cycles(history, ts_code=ts_code, base_qty=bqty, base_cost=bcost)
        # 数学可观测性定理：仅当整段重放从未发生清仓截断（not has_closed_cycle）时，
        # 当前持仓 (held_qty, held_cost) 才唯一决定早期快照底仓成本；
        # 一旦存在已清仓周期且归档基线已被删除，旧周期成本已被截断丢失，绝不允许反推伪造！
        if (
            vcyc["has_closed_cycle"]
            or vcyc["first_oversell"] is not None
            or vcyc["quantity"] != held_qty
            or abs(vcyc["total_cost"] - held_cost) > 0.0005
        ):
            return None, None, f"{ts_code} 含已清仓快照旧周期或不可唯一还原的手工基线，缺少已保存归档基线，无法安全重算"
        return bqty, bcost, None

    return None, None, f"{ts_code} 已清仓但缺少可验证底仓基线，无法安全自动拆对"


def _infer_active_replay_base_qty(
    c,
    account_id: str,
    ts_code: str,
    booked_txns: list,
) -> Optional[int]:
    """推断用于判定当前活跃周期开仓首笔买入（active_first_buy_tx_id）的权威期初股数基线。

    若持仓建于期初快照底仓之上（base_qty > 0），后续加仓买入绝不能被误判为开仓首买；
    若存在多个不兼容的基线解释则返回 None，防止误清仓内已有首买 PB。
    """
    h = c.execute(
        "SELECT quantity FROM holdings WHERE account_id = ? AND ts_code = ?",
        (account_id, ts_code),
    ).fetchone()
    if not h:
        return None
    held_qty = int(h["quantity"] or 0)
    if held_qty <= 0:
        return None

    lbq, _ = _read_ledger_baseline(c, account_id, ts_code)
    if lbq > 0:
        cyc_lb = _replay_stock_cycles(booked_txns, ts_code=ts_code, base_qty=lbq)
        if cyc_lb["first_oversell"] is None and cyc_lb["quantity"] == held_qty:
            return int(lbq)

    cbq, _, cberr = _capture_stock_baseline(c, account_id, ts_code)
    if cberr is None:
        return int(cbq or 0)

    min_bq = _infer_min_base_qty(booked_txns)
    cyc_min = _replay_stock_cycles(booked_txns, ts_code=ts_code, base_qty=min_bq)
    if cyc_min["first_oversell"] is None and cyc_min["quantity"] == held_qty:
        return int(min_bq)

    net_delta = 0
    for pt in booked_txns:
        t = pt["trans_type"]
        raw = int(pt["amount"] or 0)
        a = abs(raw)
        if t in ("BUY", "RIGHTS", "MERGE_IN"):
            net_delta += a
        elif t in ("SELL", "MERGE_OUT", "TRANSFER_OUT"):
            net_delta -= a
        elif t == "SPLIT":
            net_delta += raw
    cand_bq = held_qty - net_delta
    if cand_bq >= max(0, min_bq):
        cyc_cand = _replay_stock_cycles(booked_txns, ts_code=ts_code, base_qty=cand_bq)
        if cyc_cand["first_oversell"] is None and cyc_cand["quantity"] == held_qty:
            return int(cand_bq)

    return None


def _capture_equity_replay_baseline(
    c,
    account_id: str,
    ts_code: str,
    *,
    allow_active_delta: bool = True,
) -> tuple[Optional[int], Optional[float], float, Optional[str]]:
    """捕获权益归属重放（备注更新/基数补写）前单只股票的基线与可核验活跃周期手工成本差额：
    返回 (base_qty, base_cost, active_cost_delta, error_reason)。
    当清仓复买后用户仅手工调整了当前活跃持仓总成本（股数严格一致、旧周期可核验且无下游合并链）时，
    按 holdings.total_cost 的 3 位小数存储精度保留 active_cost_delta，绝不抹掉 0.04 元级微调；
    若存在未核验旧归档、股数失配或无法安全保留的差异，返回 error_reason 交调用方 409 回滚。
    """
    bq, bc, berr = _capture_stock_baseline(c, account_id, ts_code)
    if berr is None:
        return int(bq or 0), float(bc or 0.0), 0.0, None
    if not allow_active_delta:
        return None, None, 0.0, berr

    history = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=True)
    h = c.execute(
        'SELECT quantity, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?',
        (account_id, ts_code),
    ).fetchone()
    held_qty = int(h['quantity'] or 0) if h else 0
    held_cost = float(h['total_cost'] or 0.0) if h else 0.0
    if held_qty <= 0:
        return None, None, 0.0, berr

    seed_bq, seed_bc = _read_ledger_baseline(c, account_id, ts_code)
    if seed_bq == 0 and abs(seed_bc) <= 1e-6:
        arch_cols = table_columns(c, "archived_holdings")
        if arch_cols:
            b_q_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols else "0 AS baseline_qty"
            b_c_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols else "0.0 AS baseline_cost"
            man_sel = "is_manual" if "is_manual" in arch_cols else "-1 AS is_manual"
            man_where = " AND COALESCE(is_manual, 0) != 1" if "is_manual" in arch_cols else ""
            arch_row = c.execute(
                f"SELECT {b_q_sel}, {b_c_sel}, {man_sel}, "
                f"COALESCE(total_buy_amount, 0.0) AS total_buy_amount, "
                f"COALESCE(total_sell_amount, 0.0) AS total_sell_amount, "
                f"COALESCE(total_dividend, 0.0) AS total_dividend, "
                f"COALESCE(total_profit, 0.0) AS total_profit, last_sell_date "
                f"FROM archived_holdings WHERE account_id = ? AND ts_code = ?{man_where} ORDER BY id DESC LIMIT 1",
                (account_id, ts_code),
            ).fetchone()
            if arch_row is not None:
                lst, lbq, lbc, lerr = _resolve_legacy_archive_baseline(
                    c, account_id, ts_code, dict(arch_row), history, check_holding_qty=False
                )
                if lst in ("ambiguous", "unverified_legacy"):
                    return None, None, 0.0, lerr
                if lst in ("explicit", "inferred"):
                    seed_bq, seed_bc = int(lbq), float(lbc)

    vcyc = _replay_stock_cycles(history, ts_code=ts_code, base_qty=seed_bq, base_cost=seed_bc)
    if (
        vcyc["first_oversell"] is None
        and vcyc["has_closed_cycle"]
        and vcyc["quantity"] == held_qty
    ):
        act_dc = round(held_cost - float(vcyc["total_cost"]), 3)
        return int(seed_bq), round(float(seed_bc), 3), act_dc, None
    return None, None, 0.0, berr


def _collect_merger_dependency_chain(
    c,
    account_id: str,
    direct_tx_ids: set,
    initial_codes: list,
) -> tuple[list, list]:
    """沿已持久化的 merge_peer_id 向下游追踪全部可达吸收合并边（支持跨股回环链如 A→B→A→C），
    再按「交易事件级因果图」执行 Kahn 拓扑排序。
    返回 (all_affected_codes, topo_downstream_pairs)，其中 topo_downstream_pairs 严格满足：
    若边 p1 的到账事件早于边 p2 在同一只股票上的转出事件（或同股先出后出），则 p1 必排在 p2 之前；
    若残余下游边构成真正循环依赖，则立即抛出 409 回滚。
    """
    from collections import deque as _deque
    import heapq as _heapq

    tx_cols = table_columns(c, "transactions")
    if "merge_peer_id" not in tx_cols:
        return list(dict.fromkeys(initial_codes)), []

    affected_codes = list(dict.fromkeys(initial_codes))
    seen_codes = set(affected_codes)
    q = _deque(affected_codes)
    raw_pairs = []  # (out_id, out_code, in_id, in_code, out_date)
    seen_pairs: set = set()
    ord_expr = "date ASC, COALESCE(source_seq, id) ASC, id ASC" if "source_seq" in tx_cols else "date ASC, id ASC"

    while q:
        cur_code = q.popleft()
        rows = c.execute(
            f"SELECT id, ts_code, date, merge_peer_id FROM transactions "
            f"WHERE account_id = ? AND ts_code = ? AND trans_type = 'MERGE_OUT' "
            f"  AND merge_peer_id IS NOT NULL "
            f"ORDER BY {ord_expr}",
            (account_id, cur_code),
        ).fetchall()
        for r in rows:
            oid = int(r["id"])
            iid = int(r["merge_peer_id"])
            if oid in direct_tx_ids or iid in direct_tx_ids:
                continue
            if (oid, iid) in seen_pairs:
                continue
            peer_row = c.execute(
                "SELECT id, ts_code FROM transactions WHERE account_id = ? AND id = ?",
                (account_id, iid),
            ).fetchone()
            if not peer_row:
                continue
            in_code = peer_row["ts_code"]
            seen_pairs.add((oid, iid))
            raw_pairs.append((oid, cur_code, iid, in_code, str(r["date"] or "")))
            if in_code not in seen_codes:
                seen_codes.add(in_code)
                affected_codes.append(in_code)
                q.append(in_code)

    if len(raw_pairs) <= 1:
        return affected_codes, [(o, oc, i, ic) for o, oc, i, ic, _ in raw_pairs]

    # 为每只受影响股票建立交易事件精确序号，按事件因果依赖对下游合并边拓扑排序
    pos_by_code: dict[str, dict[int, int]] = {}
    for code in affected_codes:
        seq = _fetch_stock_txns(c, account_id, code, include_unbooked=True)
        pos_by_code[code] = {int(row["id"]): idx for idx, row in enumerate(seq)}

    n_pairs = len(raw_pairs)
    adj: dict[int, list[int]] = {k: [] for k in range(n_pairs)}
    indeg = [0] * n_pairs
    for u in range(n_pairs):
        o1, oc1, i1, ic1, _ = raw_pairs[u]
        pos_i1 = pos_by_code.get(ic1, {}).get(i1)
        pos_o1 = pos_by_code.get(oc1, {}).get(o1)
        for v in range(n_pairs):
            if u == v:
                continue
            o2, oc2, _, _, _ = raw_pairs[v]
            pos_o2 = pos_by_code.get(oc2, {}).get(o2)
            # 1) 承接传导依赖：p1 到账于股票 X 早于 p2 从股票 X 转出（如 Apr B→A 早于 Jul A→C）
            # 2) 同股先后转出依赖：p1 与 p2 同从股票 X 转出且 p1 早于 p2
            dep = False
            if ic1 == oc2 and pos_i1 is not None and pos_o2 is not None and pos_i1 < pos_o2:
                dep = True
            elif oc1 == oc2 and pos_o1 is not None and pos_o2 is not None and pos_o1 < pos_o2:
                dep = True
            if dep and v not in adj[u]:
                adj[u].append(v)
                indeg[v] += 1

    heap = []
    for idx in range(n_pairs):
        if indeg[idx] == 0:
            oid, oc, _, _, odt = raw_pairs[idx]
            _heapq.heappush(heap, (odt, pos_by_code.get(oc, {}).get(oid, oid), oid, idx))
    topo_pairs = []
    while heap:
        _, _, _, u = _heapq.heappop(heap)
        o, oc, i, ic, _ = raw_pairs[u]
        topo_pairs.append((o, oc, i, ic))
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                vo, voc, _, _, vodt = raw_pairs[v]
                _heapq.heappush(heap, (vodt, pos_by_code.get(voc, {}).get(vo, vo), vo, v))

    if len(topo_pairs) < n_pairs:
        raise HTTPException(
            status_code=409,
            detail="下游吸收合并存在循环依赖，无法安全拓扑重算承接成本，已回滚，请手工核对合并记录",
        )
    return affected_codes, topo_pairs


def _recompute_downstream_merger_pairs(
    c,
    account_id: str,
    downstream_pairs: list,
    baselines: dict,
    *,
    strict_qty: bool = True,
):
    """按依赖顺序重算下游吸收合并边（如 A→B→C 拆掉 A→B 后重算 B→C 的承接成本，或修改/补录合并前交易后重算下游承接成本）。
    逐笔核验重放后的转出前股数（严禁零持仓或与已持久化转出数量不符仍透传成本），校验失败立即 409 回滚。
    """
    for out_id, out_code, in_id, _ in downstream_pairs:
        bqty, bcost = baselines.get(out_code, (0, 0.0))
        out_row = c.execute(
            "SELECT amount, date FROM transactions WHERE id = ?",
            (out_id,),
        ).fetchone()
        expected_out_qty = abs(int(out_row["amount"] or 0)) if out_row else 0
        seq = _fetch_stock_txns(c, account_id, out_code, include_unbooked=True)
        pre_seq = []
        for row in seq:
            if row["id"] == out_id:
                break
            pre_seq.append(row)
        pre_out_qty, pre_out_cost, pre_ov = _replay_position(
            pre_seq, ts_code=out_code, base_qty=bqty, base_cost=bcost,
            check_merger_qty=strict_qty,
        )
        if pre_ov is not None:
            raise HTTPException(
                status_code=409,
                detail=f"重算后下游合并证券 {out_code} 在 {pre_ov['date']} 出现超卖/超缩或合并转出缺口，已回滚",
            )
        if pre_out_qty <= 0 or (strict_qty and expected_out_qty > 0 and pre_out_qty != expected_out_qty):
            out_dt = out_row["date"] if out_row else ""
            raise HTTPException(
                status_code=409,
                detail=(
                    f"重算后下游合并证券 {out_code} 在 {out_dt} 转出前持仓（{pre_out_qty} 股）"
                    f"与已持久化合并转出数量（{expected_out_qty} 股）不一致，已回滚"
                ),
            )
        new_carry = from_cents(to_cents(pre_out_cost))
        c.execute("UPDATE transactions SET inherited_cost = ? WHERE id = ?", (-new_carry, out_id))
        c.execute("UPDATE transactions SET inherited_cost = ? WHERE id = ?", (new_carry, in_id))


def _purge_screenshot_idempotency_for_tx_ids(c, account_id: str, tx_ids: set):
    """删除交易或整仓时，仅清理无预览会话的旧截图幂等键（ss-%）中指向已删交易的缓存，
    使删后重新预览补录不被旧 ss-* 拦截；保留预览会话绑定键（ssp-%）以区分旧请求重试与新预览补录。
    """
    if not tx_ids:
        return
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "transaction_idempotency" not in tables:
        return
    import json as _json
    rows = c.execute(
        "SELECT client_request_id, response_json FROM transaction_idempotency "
        "WHERE account_id = ? AND client_request_id LIKE 'ss-%'",
        (account_id,),
    ).fetchall()
    stale_keys = []
    for r in rows:
        try:
            payload = _json.loads(r["response_json"] or "{}")
            if isinstance(payload, dict) and payload.get("id") in tx_ids:
                stale_keys.append(r["client_request_id"])
        except Exception:
            continue
    if stale_keys:
        ph = ",".join("?" for _ in stale_keys)
        c.execute(
            f"DELETE FROM transaction_idempotency WHERE account_id = ? AND client_request_id IN ({ph})",
            (account_id, *stale_keys),
        )


def _rebuild_single_stock_holdings(
    conn,
    account_id: str,
    ts_code: str,
    fallback_buy_pb: float = 0.0,
    base_qty: int = 0,
    base_cost: float = 0.0,
    active_cost_delta: float = 0.0,
    allow_existing_buy_pb_fallback: bool = True,
    invalidated_tx_id: Optional[int] = None,
    pre_opening_tx_id: Optional[int] = None,
):
    """
    Replay all remaining transactions for account+stock to rebuild the correct
    holdings and archived_holdings state using unified cycle rules.

    After rebuilding:
    - No transactions left & no baseline → delete holdings + archived_holdings
    - quantity > 0                       → update/insert holdings; preserve/upsert archived_holdings if a completed cycle occurred, else remove stale archive
    - quantity == 0                      → set holdings to 0, recalculate archived_holdings
    """
    c = conn.cursor()
    now_ts = sh_timestamp_str()

    txns = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=True)
    cyc = _replay_stock_cycles(txns, ts_code=ts_code, base_qty=base_qty, base_cost=base_cost)
    quantity = max(0, cyc["quantity"])
    total_cost = cyc["total_cost"]
    if quantity > 0 and abs(float(active_cost_delta or 0.0)) > 1e-6:
        total_cost = round(float(total_cost) + float(active_cost_delta), 3)
    cost_price = round(total_cost / quantity, 4) if quantity > 0 else 0.0

    # Stock name (best-effort from remaining transactions, existing holdings, or existing archive)
    c.execute('SELECT name FROM transactions WHERE account_id = ? AND ts_code = ? LIMIT 1',
              (account_id, ts_code))
    name_row = c.fetchone()
    c.execute('SELECT id, name, buy_pb, quantity FROM holdings WHERE account_id = ? AND ts_code = ?',
              (account_id, ts_code))
    existing_holding = c.fetchone()
    arch_name_row = None
    if not (name_row and name_row['name']) and not (existing_holding and existing_holding['name']):
        arch_name_row = c.execute(
            'SELECT stock_name FROM archived_holdings WHERE account_id = ? AND ts_code = ? ORDER BY id DESC LIMIT 1',
            (account_id, ts_code),
        ).fetchone()
    stock_name = (
        name_row['name'] if name_row and name_row['name']
        else (
            existing_holding['name'] if existing_holding and existing_holding['name']
            else (arch_name_row['stock_name'] if arch_name_row and arch_name_row['stock_name'] else ts_code)
        )
    )

    if not txns and base_qty == 0 and abs(base_cost) <= 1e-6:
        if existing_holding:
            c.execute('DELETE FROM holdings WHERE account_id = ? AND ts_code = ?',
                      (account_id, ts_code))
        arch_cols_del0 = table_columns(c, "archived_holdings")
        if "is_manual" in arch_cols_del0:
            c.execute(
                'DELETE FROM archived_holdings WHERE account_id = ? AND ts_code = ? AND is_manual = 0',
                (account_id, ts_code),
            )
        else:
            c.execute('DELETE FROM archived_holdings WHERE account_id = ? AND ts_code = ?',
                      (account_id, ts_code))
        _delete_ledger_baseline(c, account_id, ts_code)
        return []

    if quantity > 0:
        replayed_buy_pb = cyc.get("active_first_buy_pb")
        post_opening_tx_id = cyc.get("active_first_buy_tx_id")
        opening_tx_changed = (
            pre_opening_tx_id is not None
            and post_opening_tx_id != pre_opening_tx_id
        )
        opening_invalidated = (
            (not allow_existing_buy_pb_fallback)
            or (
                invalidated_tx_id is not None
                and post_opening_tx_id == invalidated_tx_id
            )
            or opening_tx_changed
        )
        if replayed_buy_pb is not None:
            resolved_buy_pb = float(replayed_buy_pb)
        elif opening_invalidated:
            resolved_buy_pb = 0.0
        elif cyc.get("has_closed_cycle"):
            # 若已清仓周期本身记录了 buy_pb（说明流水已启用逐笔 buy_pb），或当前无有效存量持仓 buy_pb，
            # 绝不沿用旧周期的 buy_pb；仅当旧库所有历史周期均未记录 buy_pb 且存量持仓已确认持有有效 buy_pb 时保留迁移值。
            if (
                not cyc.get("closed_had_recorded_buy_pb")
                and existing_holding
                and float(existing_holding["quantity"] or 0) > 0
                and existing_holding["buy_pb"] is not None
                and float(existing_holding["buy_pb"]) > 0
            ):
                resolved_buy_pb = float(existing_holding["buy_pb"])
            else:
                resolved_buy_pb = 0.0
        elif existing_holding and existing_holding["buy_pb"] is not None:
            resolved_buy_pb = float(existing_holding["buy_pb"])
        else:
            resolved_buy_pb = float(fallback_buy_pb or 0.0)

        if existing_holding:
            c.execute('''UPDATE holdings
                         SET quantity = ?, total_cost = ?, cost_price = ?,
                             buy_pb = ?, updated_at = ?
                         WHERE id = ?''',
                     (quantity, round(total_cost, 3), cost_price, resolved_buy_pb, now_ts, existing_holding['id']))
        else:
            c.execute('''INSERT INTO holdings
                         (account_id, ts_code, name, quantity, cost_price, total_cost, buy_pb, created_at, updated_at)
                         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                     (account_id, ts_code, stock_name, quantity,
                      cost_price, round(total_cost, 3), resolved_buy_pb, now_ts, now_ts))
        if cyc["has_closed_cycle"]:
            _upsert_archived_stats(c, account_id, ts_code, stock_name, cyc["closed_stats"])
        else:
            arch_cols_del1 = table_columns(c, "archived_holdings")
            if "is_manual" in arch_cols_del1:
                c.execute(
                    'DELETE FROM archived_holdings WHERE account_id = ? AND ts_code = ? AND is_manual = 0',
                    (account_id, ts_code),
                )
            else:
                c.execute('DELETE FROM archived_holdings WHERE account_id = ? AND ts_code = ?',
                          (account_id, ts_code))
    else:
        if existing_holding:
            c.execute('''UPDATE holdings
                         SET quantity = 0, total_cost = 0, cost_price = 0,
                             buy_pb = 0.0, updated_at = ?
                         WHERE id = ?''', (now_ts, existing_holding['id']))
            _h_cols_rb1 = table_columns(c, "holdings")
            if "snapshot_as_of" in _h_cols_rb1:
                c.execute('UPDATE holdings SET snapshot_as_of = NULL WHERE id = ?', (existing_holding['id'],))
        _recalculate_archived_holdings(
            c, account_id, ts_code, stock_name,
            explicit_base_qty=base_qty, explicit_base_cost=base_cost,
        )
    return list(cyc.get("warnings") or [])


def _recalculate_archived_holdings(
    c,
    account_id: str,
    ts_code: str,
    stock_name: str,
    pre_clear_cost: Optional[float] = None,
    final_sell_net: Optional[float] = None,
    explicit_base_qty: Optional[int] = None,
    explicit_base_cost: Optional[float] = None,
    exclude_tx_id: Optional[int] = None,
    pre_clear_qty: Optional[int] = None,
    snapshot_as_of: Optional[str] = None,
):
    """Recalculate and upsert archived_holdings from the full transaction history
    using unified cent-quantized cycle replay.

    当清仓股票包含快照底仓或手工成本调整时，通过 pre_clear_cost 与周期重放清仓前成本差值
    反推并持久化 baseline_cost/baseline_qty 到 archived_holdings。
    若存在尚未落盘基线的旧版快照归档（is_manual=-1、baseline_*=0），在覆盖归档前先以本次交易前的流水校验并持久化原基线；
    遇歧义直接抛 409 回滚本次交易，杜绝再次清仓抹掉旧快照成本！
    """
    txns = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=False)
    arch_cols = table_columns(c, "archived_holdings")
    b_c_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if "baseline_cost" in arch_cols else "0.0 AS baseline_cost"
    b_q_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if "baseline_qty" in arch_cols else "0 AS baseline_qty"
    man_sel = "is_manual" if "is_manual" in arch_cols else "-1 AS is_manual"
    c.execute(
        f'SELECT id, COALESCE(total_buy_amount, 0.0) AS total_buy_amount, '
        f'       COALESCE(total_sell_amount, 0.0) AS total_sell_amount, '
        f'       COALESCE(total_dividend, 0.0) AS total_dividend, '
        f'       COALESCE(total_profit, 0.0) AS total_profit, '
        f'       last_sell_date, {b_c_sel}, {b_q_sel}, {man_sel} '
        'FROM archived_holdings WHERE account_id = ? AND ts_code = ? ORDER BY id DESC LIMIT 1',
        (account_id, ts_code),
    )
    existing = c.fetchone()

    min_req_qty = _infer_min_base_qty(txns)

    seed_bqty, seed_bcost = _read_ledger_baseline(c, account_id, ts_code)
    if (
        explicit_base_qty is None
        and seed_bqty == 0
        and abs(seed_bcost) <= 1e-6
        and existing is not None
    ):
        prior_txns = [t for t in txns if exclude_tx_id is None or t["id"] != exclude_tx_id]
        res_st, res_bq, res_bc, res_err = _resolve_legacy_archive_baseline(
            c, account_id, ts_code, existing, prior_txns, check_holding_qty=False
        )
        if res_st in ("ambiguous", "unverified_legacy"):
            raise HTTPException(status_code=409, detail=res_err)
        if res_st == "explicit" and (res_bq != 0 or abs(res_bc) > 1e-6):
            seed_bqty, seed_bcost = int(res_bq), round(float(res_bc), 2)
            _persist_ledger_baseline(c, account_id, ts_code, seed_bqty, seed_bcost)

    baseline_cost = 0.0
    baseline_qty = 0
    if explicit_base_qty is not None and explicit_base_cost is not None and (explicit_base_qty > 0 or abs(explicit_base_cost) > 1e-6):
        baseline_qty = int(explicit_base_qty)
        baseline_cost = round(float(explicit_base_cost), 2)
    elif pre_clear_cost is not None:
        # 先按已有持久化基线（archived_holdings 或 stock_cost_baselines）重放，再用清仓前真实持仓成本与最后一周期清仓前重放成本做差
        probe = _replay_stock_cycles(txns, ts_code=ts_code, base_qty=seed_bqty, base_cost=seed_bcost)
        inferred_delta = round(float(pre_clear_cost) - float(probe["last_cycle_pre_clear_cost"]), 2)
        if seed_bqty < min_req_qty or abs(inferred_delta) > 0.0005:
            baseline_cost = round(seed_bcost + inferred_delta, 2)
            baseline_qty = max(seed_bqty, min_req_qty)
        else:
            baseline_cost = round(seed_bcost, 2)
            baseline_qty = seed_bqty
    elif existing or seed_bqty != 0 or abs(seed_bcost) > 1e-6:
        if abs(seed_bcost) > 1e-6:
            baseline_cost = round(seed_bcost, 2)
        baseline_qty = int(seed_bqty) or min_req_qty

    cyc = _replay_stock_cycles(txns, ts_code=ts_code, base_qty=baseline_qty, base_cost=baseline_cost)
    stats = dict(cyc["closed_stats"])
    if baseline_qty > 0:
        eff_sao = (snapshot_as_of or "").strip() or None
        if eff_sao:
            stats["snapshot_as_of"] = eff_sao
    if is_non_security_cash_code(ts_code) and not cyc["has_closed_cycle"] and not existing and abs(baseline_cost) <= 1e-6:
        return
    if not cyc["has_closed_cycle"] and not existing and abs(baseline_cost) <= 1e-6:
        # 若仅有清仓后分红等非清仓记录且无归档，按总流水构造归档
        if not txns:
            return
    _upsert_archived_stats(c, account_id, ts_code, stock_name, stats)


@router.delete("/transactions/{transaction_id}")
def delete_transaction(transaction_id: int, force: bool = False):
    """Delete a transaction (with cash balance reversal)"""
    with get_db() as conn:
        c = conn.cursor()
        # 先取写锁再读：完整性判断、删除与现金冲销处于同一事务，并发删除只生效一次
        conn.execute('BEGIN IMMEDIATE')

        c.execute('SELECT * FROM transactions WHERE id = ?', (transaction_id,))
        row = c.fetchone()
        
        if not row:
            raise HTTPException(status_code=404, detail="Transaction not found")
        
        trans_type = row["trans_type"]
        account_id = row["account_id"]
        tx_cols = table_columns(c, "transactions")
        cf_cols = table_columns(c, "capital_flows")

        # 统一使用逐笔整数分量化，与基线/重放/归档/整仓删除同口径
        reverse_cash_cents = -tx_cash_cents(trans_type, row["total_amt"], row["fee"], row["stamp_tax"])
        ts_code = row["ts_code"]

        # Pre-read buy_pb before deletion so rebuild can use it as fallback if INSERT is needed
        c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?',
                  (account_id, ts_code))
        pb_row = c.fetchone()
        existing_buy_pb = pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None else 0.0

        # 删除前判断历史是否完整：不完整时默认 409 拒绝（避免现金已冲销但持仓保持旧值）
        incomplete_reason = _history_incomplete_reason(c, account_id, ts_code)

        # 若该交易是吸收合并配对记录（merge_peer_id 存在或被其他记录引用），默认 409 拒绝单边删除
        merge_peer_id = row["merge_peer_id"] if "merge_peer_id" in row.keys() else None
        if "merge_peer_id" in tx_cols:
            merge_peers = c.execute(
                "SELECT id, ts_code FROM transactions WHERE account_id = ? AND (id = ? OR merge_peer_id = ?) AND id != ?",
                (account_id, merge_peer_id or -1, transaction_id, transaction_id),
            ).fetchall()
        else:
            merge_peers = []
        if merge_peers and not force:
            first_peer = merge_peers[0]
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该交易与吸收合并配对交易（{first_peer['ts_code']} #{first_peer['id']}）关联，"
                    f"单边删除会导致成本重复或丢失；请先核对两侧记录或显式确认 force=true。"
                ),
            )

        # 若该交易本身是未入账的异常跳过行（is_unbooked=1），删除时不得冲销现金
        if "is_unbooked" in row.keys() and row["is_unbooked"]:
            reverse_cash_cents = 0

        # 追踪整条下游合并依赖链（含直接合并腿拆对，以及删除合并前上游普通买入/卖出/分红对后续 MERGE_OUT 承接成本的影响）
        unpair_baselines: dict[str, tuple[int, float]] = {}
        downstream_pairs: list = []
        if merge_peers:
            direct_ids = {transaction_id} | {int(p["id"]) for p in merge_peers}
            affected_codes, downstream_pairs = _collect_merger_dependency_chain(
                c, account_id, direct_ids, [ts_code] + [p["ts_code"] for p in merge_peers]
            )
            for acode in affected_codes:
                bqty, bcost, berr = _capture_stock_baseline(c, account_id, acode)
                if berr is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"吸收合并强制拆对失败：{berr}，已回滚，请先手工核对双方持仓",
                    )
                unpair_baselines[acode] = (int(bqty), float(bcost))
        else:
            affected_codes, downstream_pairs = _collect_merger_dependency_chain(
                c, account_id, {transaction_id}, [ts_code]
            )
            if downstream_pairs:
                for acode in affected_codes:
                    bqty, bcost, berr = _capture_stock_baseline(c, account_id, acode)
                    if berr is not None:
                        raise HTTPException(
                            status_code=409,
                            detail=f"删除该交易会影响下游吸收合并承接成本，但 {berr}，已回滚，请先手工核对",
                        )
                    unpair_baselines[acode] = (int(bqty), float(bcost))

        if incomplete_reason and not force and not merge_peers and not downstream_pairs:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该股票{incomplete_reason}，无法安全重算持仓。为防止资金与持仓脱节，本次删除已拒绝；"
                    f"如需强行仅删除流水与冲销资金，请显式确认 force=true。"
                ),
            )

        # 历史完整（非合并拆对且无下游合并链）时先模拟"移除本笔后的剩余序列"：若后续卖出因此超卖，改库前拦截
        if not incomplete_reason and not merge_peers and not downstream_pairs:
            remaining_txns = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=True, exclude_id=transaction_id)
            _, _, rem_oversell = _replay_position(remaining_txns, ts_code=ts_code)
            if rem_oversell is not None:
                raise HTTPException(
                    status_code=409,
                    detail="删除该笔交易会导致后续卖出记录出现超卖，请使用修改交易功能或先调整后续卖出记录")

        # 若为合并配对记录，同一事务内原子清空所有对端配对引用、承接成本并持久化人工拆对标记（防下次导入再自动配对）
        if merge_peers:
            peer_ids = [p["id"] for p in merge_peers]
            ph = ",".join("?" for _ in peer_ids)
            unpair_set_sql = (
                "merge_peer_id = NULL, inherited_cost = 0.0, merger_unpaired = 1"
                if "merger_unpaired" in tx_cols
                else "merge_peer_id = NULL, inherited_cost = 0.0"
            )
            c.execute(f"UPDATE transactions SET {unpair_set_sql} WHERE id IN ({ph})", peer_ids)

        # 删除前记录受影响证券当前周期的首笔开仓 BUY 交易 ID，防止删除有 PB 首买后后续 NULL 加仓错误继承已删 PB
        del_pre_opening_ids: dict[str, Optional[int]] = {}
        if merge_peers or downstream_pairs:
            for acode, (bqty, _bcost) in unpair_baselines.items():
                pre_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                pre_cyc = _replay_stock_cycles(pre_seq, ts_code=acode, base_qty=bqty)
                del_pre_opening_ids[acode] = pre_cyc.get("active_first_buy_tx_id")
        else:
            pre_seq = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=True)
            pre_cyc = _replay_stock_cycles(pre_seq, ts_code=ts_code, base_qty=0)
            del_pre_opening_ids[ts_code] = pre_cyc.get("active_first_buy_tx_id")

        c.execute('DELETE FROM transactions WHERE id = ?', (transaction_id,))
        _purge_screenshot_idempotency_for_tx_ids(c, account_id, {transaction_id})
        _sync_fund_sub_links_for_tx(c, account_id, transaction_id, deleted=True)

        # 同步清理做T观察清单中关联此交易的孤儿记录（物理删除，释放 UNIQUE 槽位）
        if "t_trading_items" in {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
            c.execute('DELETE FROM t_trading_items WHERE transaction_id = ?', (transaction_id,))

        # 合并强制拆对或上游普通交易删除影响后续合并链时，先按事件因果拓扑重算整条下游链，再校验全部受影响股票无超卖/超缩与股数一致性
        if merge_peers or downstream_pairs:
            strict_merger = not bool(merge_peers)
            if downstream_pairs:
                _recompute_downstream_merger_pairs(
                    c, account_id, downstream_pairs, unpair_baselines, strict_qty=strict_merger
                )
            for acode, (bqty, bcost) in unpair_baselines.items():
                rem_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                _, _, ov = _replay_position(
                    rem_seq, ts_code=acode, base_qty=bqty, base_cost=bcost,
                    check_merger_qty=strict_merger,
                )
                if ov is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"删除后 {acode} 在 {ov['date']} 出现超卖/超缩或合并转出股数失配，已回滚，请先调整后续交易",
                    )

        # 若该交易为成对转托管入（优先不可编辑的 pair_tag 1-对-1 匹配，兼容存量 [XFER:<id>] LIMIT 1），
        # 同一事务原子冲销配对 DEPOSIT 资金流水，防止一删多或凭空制造现金
        pair_tag = row["pair_tag"] if "pair_tag" in row.keys() else None
        paired_cf_reversed_cents = 0
        if pair_tag and "pair_tag" in cf_cols:
            c.execute(
                "SELECT id, flow_type, amount FROM capital_flows WHERE account_id = ? AND pair_tag = ? LIMIT 1",
                (account_id, pair_tag),
            )
            cf_rows = c.fetchall()
        else:
            xfer_tag = _extract_xfer_tag(row["remarks"])
            if xfer_tag:
                c.execute(
                    "SELECT id, flow_type, amount FROM capital_flows WHERE account_id = ? AND remarks LIKE ? ORDER BY id ASC LIMIT 1",
                    (account_id, f"%[XFER:{xfer_tag}]%"),
                )
                cf_rows = c.fetchall()
            else:
                cf_rows = []
        for cf_row in cf_rows:
            cf_cents = to_cents(cf_row["amount"])
            c.execute("DELETE FROM capital_flows WHERE id = ?", (cf_row["id"],))
            if cf_row["flow_type"] == "DEPOSIT":
                paired_cf_reversed_cents -= cf_cents
            elif cf_row["flow_type"] == "WITHDRAW":
                paired_cf_reversed_cents += cf_cents

        total_cash_delta = from_cents(reverse_cash_cents + paired_cf_reversed_cents)
        if total_cash_delta != 0:
            c.execute('UPDATE accounts SET cash_balance = ROUND(COALESCE(cash_balance, 0) + ?, 2) WHERE id = ?',
                     (total_cash_delta, account_id))

        if merge_peers or downstream_pairs:
            del_warnings: list[str] = []
            for acode, (bqty, bcost) in unpair_baselines.items():
                c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, acode))
                p_pb_row = c.fetchone()
                p_pb = p_pb_row['buy_pb'] if p_pb_row and p_pb_row['buy_pb'] is not None else 0.0
                del_warnings.extend(
                    _rebuild_single_stock_holdings(
                        conn, account_id, acode, fallback_buy_pb=p_pb, base_qty=bqty, base_cost=bcost,
                        pre_opening_tx_id=del_pre_opening_ids.get(acode),
                    )
                )
            conn.commit()
            resp_del = {
                "status": "success",
                "message": "Transaction deleted",
                "cash_reversed": total_cash_delta,
                "holdings_rebuilt": True,
            }
            if del_warnings:
                resp_del["warning"] = "；".join(dict.fromkeys(del_warnings))
            return resp_del

        if incomplete_reason:
            conn.commit()
            return {
                "status": "success",
                "message": "Transaction deleted",
                "cash_reversed": total_cash_delta,
                "holdings_rebuilt": False,
                "warning": (f"交易已删除、资金已冲销，但该股票{incomplete_reason}。"
                            f"为避免覆盖，持仓未自动重算，请手工核对持仓数量和成本。"),
            }

        # Rebuild holdings from remaining transactions (correct for any historical deletion)
        del_warnings = _rebuild_single_stock_holdings(
            conn, account_id, ts_code, fallback_buy_pb=existing_buy_pb,
            pre_opening_tx_id=del_pre_opening_ids.get(ts_code),
        )

        conn.commit()
        resp_del = {"status": "success", "message": "Transaction deleted",
                    "cash_reversed": total_cash_delta, "holdings_rebuilt": True}
        if del_warnings:
            resp_del["warning"] = "；".join(dict.fromkeys(del_warnings))
        return resp_del


@router.put("/transactions/{transaction_id}")
def update_transaction(transaction_id: int, trans: TransactionCreate, force: bool = False):
    """原子修改一笔交易（费用、现金冲销、持仓与归档一并重算）。

    替代「先删除再补录」的绕行路径：删除早期买入会让后续卖出超卖而 409，
    本接口在同一写事务内完成校验-更新-重放，避免死锁。
    """
    with get_db() as conn:
        c = conn.cursor()
        # 先取写锁：读取原记录、校验与写入处于同一事务
        conn.execute('BEGIN IMMEDIATE')

        c.execute('SELECT * FROM transactions WHERE id = ?', (transaction_id,))
        old = c.fetchone()
        if not old:
            raise HTTPException(status_code=404, detail="Transaction not found")
        # 仅当编辑券商导入的零价记录（如吸收合并零本金到账）且保持原价格=0与类型不变时放行 price=0；
        # 对券商导入的零数量或零价有额权益流水（DIVIDEND / DIVIDEND_TAX，其真实金额来自 total_amt 而非 price*amount），
        # 仅允许修改归属元数据（备注/名称/share_basis），严禁通过改数量/价格/日期触发结算重算冲销原税款或分红！
        _pre_fields_set = getattr(trans, "model_fields_set", set())
        _old_curr_raw = (old["price_currency"] if "price_currency" in old.keys() and old["price_currency"] else "CNY").strip().upper()
        _old_fx_raw = old["fx_rate"] if "fx_rate" in old.keys() else None
        _is_broker_zero_equity = (
            old["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX")
            and (
                int(old["amount"] or 0) == 0
                or (float(old["price"] or 0.0) == 0.0 and float(old["total_amt"] or 0.0) > 0.0)
            )
        )
        _is_zero_amt_equity_meta_only = (
            _is_broker_zero_equity
            and int(trans.amount) == int(old["amount"] or 0)
            and trans.trans_type == old["trans_type"]
            and (trans.ts_code or "").strip().upper() == str(old["ts_code"] or "").strip().upper()
            and trans.date == old["date"]
            and abs(float(trans.price) - float(old["price"] or 0.0)) <= 1e-9
            and not (("fee" in _pre_fields_set) and abs(float(trans.fee) - float(old["fee"] or 0.0)) > 1e-9)
            and not (("stamp_tax" in _pre_fields_set) and abs(float(trans.stamp_tax) - float(old["stamp_tax"] or 0.0)) > 1e-9)
            and not (
                "price_currency" in _pre_fields_set
                and trans.price_currency is not None
                and trans.price_currency.strip().upper() != _old_curr_raw
            )
            and not (
                "fx_rate" in _pre_fields_set
                and trans.fx_rate is not None
                and (_old_fx_raw is None or abs(float(trans.fx_rate) - float(_old_fx_raw)) > 1e-9)
            )
        )
        if _is_broker_zero_equity and not _is_zero_amt_equity_meta_only:
            raise HTTPException(
                status_code=400,
                detail="券商导入的零价/零数量分红或红利税记录仅支持修改备注、名称或持股基数等归属元数据，不能修改价格、数量、日期或结算字段；如需更正金额请删除后重新录入",
            )
        _allow_zero_price = (
            float(old["price"] or 0.0) == 0.0
            and float(trans.price) == 0.0
            and trans.trans_type == old["trans_type"]
            and old["trans_type"] not in ("DIVIDEND", "DIVIDEND_TAX")
        )
        _validate_transaction(
            trans,
            allow_zero_price=_allow_zero_price or _is_zero_amt_equity_meta_only,
            allow_zero_amount=(_is_zero_amt_equity_meta_only and int(old["amount"] or 0) == 0),
        )
        account_id = old["account_id"]

        old_total_amt_raw = float(old["total_amt"] or 0.0)
        old_fee_raw = float(old["fee"] or 0.0)
        old_stamp_tax_raw = float(old["stamp_tax"] or 0.0)
        old_total_amt = round(old_total_amt_raw, 2)
        old_fee = round(old_fee_raw, 2)
        old_stamp_tax = round(old_stamp_tax_raw, 2)
        old_price_currency = old["price_currency"] if "price_currency" in old.keys() else None
        old_fx_rate = old["fx_rate"] if "fx_rate" in old.keys() else None

        # 区分「仅改备注/名称」与「结算字段修订」：
        # 比较实际值是否变化（不因前端携带未变更的 price_currency 误判结算变更）；
        # 元数据修改分支绝不重写 total_amt/fee/stamp_tax/pair_tag。
        from web.backend.services.fx_rates import is_hk_hkd_counter
        default_old_curr = 'HKD' if (is_hk_hkd_counter(old["ts_code"]) and old["trans_type"] in ('BUY', 'SELL', 'RIGHTS')) else 'CNY'
        eff_old_curr = (old_price_currency or default_old_curr).strip().upper()
        fields_set = getattr(trans, "model_fields_set", set())
        fee_explicitly_changed = ("fee" in fields_set) and (abs(float(trans.fee) - old_fee_raw) > 1e-9)
        stamp_explicitly_changed = ("stamp_tax" in fields_set) and (abs(float(trans.stamp_tax) - old_stamp_tax_raw) > 1e-9)
        curr_explicitly_changed = (
            "price_currency" in fields_set
            and trans.price_currency is not None
            and trans.price_currency.strip().upper() != eff_old_curr
        )
        fx_explicitly_changed = (
            "fx_rate" in fields_set
            and trans.fx_rate is not None
            and (old_fx_rate is None or abs(float(trans.fx_rate) - float(old_fx_rate)) > 1e-9)
        )
        # 比较数量时：仅 SPLIT 保留有符号差异；BUY/SELL/RIGHTS 等统一按绝对值比较，
        # 避免券商导入的正数 SELL 经编辑弹窗以负数回传时，仅改备注被误判为结算变更。
        amount_changed = (
            int(trans.amount) != int(old["amount"] or 0)
            if trans.trans_type == 'SPLIT' and old["trans_type"] == 'SPLIT'
            else abs(int(trans.amount)) != abs(int(old["amount"] or 0))
        )
        settlement_changed = (
            trans.ts_code != old["ts_code"]
            or trans.trans_type != old["trans_type"]
            or abs(float(trans.price) - float(old["price"] or 0.0)) > 1e-9
            or amount_changed
            or fee_explicitly_changed
            or stamp_explicitly_changed
            or curr_explicitly_changed
            or fx_explicitly_changed
        )
        tx_cols_all = table_columns(c, "transactions")
        old_bpb_norm = None
        if "buy_pb" in old.keys() and old["buy_pb"] is not None:
            try:
                _ob_f = float(old["buy_pb"])
                if math.isfinite(_ob_f) and _ob_f > 0:
                    old_bpb_norm = _ob_f
            except (TypeError, ValueError, OverflowError):
                old_bpb_norm = None
        new_bpb_norm = None
        if trans.trans_type == "BUY" and trans.buy_pb is not None and not isinstance(trans.buy_pb, bool):
            try:
                _nb_f = float(trans.buy_pb)
                if math.isfinite(_nb_f) and _nb_f > 0:
                    new_bpb_norm = _nb_f
            except (TypeError, ValueError, OverflowError):
                new_bpb_norm = None
        buy_pb_field_provided = (
            "buy_pb" in tx_cols_all
            and "buy_pb" in fields_set
            and trans.trans_type == "BUY"
        )
        buy_pb_explicitly_changed = (
            buy_pb_field_provided
            and (
                (new_bpb_norm is None) != (old_bpb_norm is None)
                or (
                    new_bpb_norm is not None
                    and old_bpb_norm is not None
                    and abs(new_bpb_norm - old_bpb_norm) > 1e-9
                )
            )
        )
        # 仅改备注/名称/持股基数/首买PB（结算金额、数量、单价与日期未变）时走元数据轻量更新路径：
        # 既避免手调成本持仓被历史完整性 409 误拦，又能在显式传入 buy_pb 时同步更新首买持仓 PB。
        affects_holdings = settlement_changed or (trans.date != old["date"])

        # 仅改备注/名称/持股基数：只更新 name、remarks（及显式传入的 share_basis/buy_pb），保留历史原结算金额、费用与 pair_tag 毫发无损；
        # 若编辑的是 DIVIDEND/DIVIDEND_TAX 且该股存在已归档记录或交易历史发生过清仓复买（不依赖可删除的归档行），
        # 归属备注或持股基数变更必须在同一事务内重放持仓、归档及可能受影响的下游合并链！
        if not affects_holdings:
            tx_cols_meta = table_columns(c, "transactions")
            old_sb_raw = old["share_basis"] if "share_basis" in old.keys() else None
            old_sb = int(old_sb_raw) if (old_sb_raw is not None and int(old_sb_raw or 0) > 0) else None
            new_sb_norm = int(trans.share_basis) if (trans.share_basis is not None and int(trans.share_basis) > 0) else None
            sb_explicitly_changed = ("share_basis" in fields_set) and (new_sb_norm != old_sb)
            remarks_changed = (trans.remarks or "") != (old["remarks"] or "")
            need_equity_replay = False
            if old["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX") and (remarks_changed or sb_explicitly_changed):
                arch_cols_tr = table_columns(c, "archived_holdings")
                man_cond_tr = " AND COALESCE(is_manual, 0) != 1" if "is_manual" in arch_cols_tr else ""
                has_arch_row = c.execute(
                    f"SELECT 1 FROM archived_holdings WHERE account_id = ? AND ts_code = ?{man_cond_tr} LIMIT 1",
                    (account_id, old["ts_code"]),
                ).fetchone() is not None
                if has_arch_row:
                    need_equity_replay = True
                else:
                    hist_probe = _fetch_stock_txns(c, account_id, old["ts_code"], include_unbooked=False)
                    need_equity_replay = _replay_stock_cycles(hist_probe, ts_code=old["ts_code"])["has_closed_cycle"]
            def _apply_meta_update():
                meta_sets = ["name = ?", "remarks = ?"]
                meta_vals: list = [trans.name, trans.remarks]
                if "share_basis" in fields_set and "share_basis" in tx_cols_meta:
                    meta_sets.append("share_basis = ?")
                    meta_vals.append(new_sb_norm)
                if buy_pb_field_provided:
                    meta_sets.append("buy_pb = ?")
                    meta_vals.append(new_bpb_norm)
                meta_vals.append(transaction_id)
                c.execute(f"UPDATE transactions SET {', '.join(meta_sets)} WHERE id = ?", tuple(meta_vals))
                _sync_fund_sub_links_for_tx(c, account_id, transaction_id, deleted=False)

            if not need_equity_replay:
                _apply_meta_update()
                if buy_pb_field_provided:
                    booked_txns_pb = _fetch_stock_txns(c, account_id, old["ts_code"], include_unbooked=False)
                    pb_base_qty = _infer_active_replay_base_qty(c, account_id, old["ts_code"], booked_txns_pb)
                    if pb_base_qty is not None:
                        cyc_pb = _replay_stock_cycles(
                            booked_txns_pb,
                            ts_code=old["ts_code"],
                            base_qty=pb_base_qty,
                        )
                        if cyc_pb.get("active_first_buy_tx_id") == transaction_id:
                            resolved_bpb = float(new_bpb_norm) if new_bpb_norm is not None else 0.0
                            c.execute(
                                'UPDATE holdings SET buy_pb = ?, updated_at = ? WHERE account_id = ? AND ts_code = ?',
                                (resolved_bpb, sh_timestamp_str(), account_id, old["ts_code"]),
                            )
                conn.commit()
                return {
                    "status": "success",
                    "message": "Transaction updated",
                    "id": transaction_id,
                    "fee": old_fee,
                    "stamp_tax": old_stamp_tax,
                    "cash_change": 0.0,
                    "holdings_rebuilt": True,
                }
            # 权益归属备注/基数变更：先捕获当前（及下游合并链）可解释基线，仅更新元数据，再同事务重放
            eq_codes, eq_downstream_pairs = _collect_merger_dependency_chain(
                c, account_id, set(), [old["ts_code"]]
            )
            eq_baselines: dict[str, tuple[int, float]] = {}
            eq_active_deltas: dict[str, float] = {}
            eq_berr = None
            for acode in eq_codes:
                bq, bc, acd, be = _capture_equity_replay_baseline(
                    c, account_id, acode, allow_active_delta=(not bool(eq_downstream_pairs))
                )
                if be is not None:
                    eq_berr = be
                    break
                eq_baselines[acode] = (int(bq), float(bc))
                eq_active_deltas[acode] = float(acd)
            if eq_berr is not None and not force:
                raise HTTPException(
                    status_code=409,
                    detail=f"该股票{eq_berr}，无法自动按新归属备注重算持仓与归档；请手工核对或显式确认 force=true。",
                )
            _apply_meta_update()
            if eq_berr is None:
                if eq_downstream_pairs:
                    _recompute_downstream_merger_pairs(c, account_id, eq_downstream_pairs, eq_baselines)
                post_warnings: list[str] = []
                for acode, (bq, bc) in eq_baselines.items():
                    c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, acode))
                    pb_row = c.fetchone()
                    fallback_pb = pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None else 0.0
                    post_warnings.extend(
                        _rebuild_single_stock_holdings(
                            conn, account_id, acode,
                            fallback_buy_pb=fallback_pb,
                            base_qty=bq, base_cost=bc,
                            active_cost_delta=eq_active_deltas.get(acode, 0.0),
                        )
                    )
                conn.commit()
                resp = {
                    "status": "success",
                    "message": "Transaction updated",
                    "id": transaction_id,
                    "fee": old_fee,
                    "stamp_tax": old_stamp_tax,
                    "cash_change": 0.0,
                    "holdings_rebuilt": True,
                }
                if post_warnings:
                    resp["warning"] = "；".join(dict.fromkeys(post_warnings))
                return resp
            conn.commit()
            return {
                "status": "success",
                "message": "Transaction updated",
                "id": transaction_id,
                "fee": old_fee,
                "stamp_tax": old_stamp_tax,
                "cash_change": 0.0,
                "holdings_rebuilt": False,
                "warning": f"备注已更新，但{eq_berr}，持仓与归档未自动重算，请手工核对。",
            }

        # 未入账的异常跳过行（is_unbooked=1）禁止直接走结算 PUT，避免错误改写现金余额
        if "is_unbooked" in old.keys() and old["is_unbooked"]:
            raise HTTPException(
                status_code=409,
                detail="该笔流水为未入账的异常跳过记录（is_unbooked=1），不能直接修订结算金额；请先补全底仓后删除重录或重新导入。",
            )

        # 吸收合并已配对记录（merge_peer_id 存在或被其他记录引用）禁止单边结算 PUT，防止破坏两侧承接成本
        tx_cols_upd = table_columns(c, "transactions")
        old_merge_peer = old["merge_peer_id"] if "merge_peer_id" in old.keys() else None
        if "merge_peer_id" in tx_cols_upd:
            merge_peers = c.execute(
                "SELECT id, ts_code FROM transactions WHERE account_id = ? AND (id = ? OR merge_peer_id = ?) AND id != ?",
                (account_id, old_merge_peer or -1, transaction_id, transaction_id),
            ).fetchall()
        else:
            merge_peers = []
        if merge_peers and not force:
            first_peer = merge_peers[0]
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该交易已与吸收合并配对记录（{first_peer['ts_code']} #{first_peer['id']}）关联，"
                    f"单边修改结算字段会破坏承接成本；请核对两侧记录或显式确认 force=true。"
                ),
            )

        # 在解除合并配对前捕获所有涉及股票的历史完整性及可解释基线：
        # 强拆合并配对时，若任一侧含不可安全重放的手工基线，立即 409 回滚，绝不留下单侧脱节或重复成本！
        incomplete_reason_pre_unpair = _history_incomplete_reason(c, account_id, old["ts_code"])
        if trans.ts_code != old["ts_code"]:
            incomplete_reason_pre_unpair = incomplete_reason_pre_unpair or _history_incomplete_reason(c, account_id, trans.ts_code)

        unpair_baselines: dict[str, tuple[int, float]] = {}
        downstream_pairs: list = []
        if merge_peers and force:
            direct_ids = {transaction_id} | {int(p["id"]) for p in merge_peers}
            affected_codes, downstream_pairs = _collect_merger_dependency_chain(
                c, account_id, direct_ids, [old["ts_code"], trans.ts_code] + [p["ts_code"] for p in merge_peers]
            )
            for acode in affected_codes:
                bqty, bcost, berr = _capture_stock_baseline(c, account_id, acode)
                if berr is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"吸收合并强制拆对失败：{berr}，已回滚，请先手工核对双方持仓",
                    )
                unpair_baselines[acode] = (int(bqty), float(bcost))

            all_unpair_ids = [transaction_id] + [p["id"] for p in merge_peers]
            ph = ",".join("?" for _ in all_unpair_ids)
            unpair_set_sql = (
                "merge_peer_id = NULL, inherited_cost = 0.0, merger_unpaired = 1"
                if "merger_unpaired" in tx_cols_upd
                else "merge_peer_id = NULL, inherited_cost = 0.0"
            )
            c.execute(f"UPDATE transactions SET {unpair_set_sql} WHERE id IN ({ph})", all_unpair_ids)
        elif not merge_peers:
            # 普通交易修订（如改合并前的买入价/数量/日期）：若该股存在下游吸收合并链，必须同步捕获基线并重算整条链
            affected_codes, downstream_pairs = _collect_merger_dependency_chain(
                c, account_id, set(), [old["ts_code"], trans.ts_code]
            )
            if downstream_pairs:
                for acode in affected_codes:
                    bqty, bcost, berr = _capture_stock_baseline(c, account_id, acode)
                    if berr is not None:
                        raise HTTPException(
                            status_code=409,
                            detail=f"修改该交易会影响下游吸收合并承接成本，但 {berr}，已回滚，请先手工核对",
                        )
                    unpair_baselines[acode] = (int(bqty), float(bcost))

        if settlement_changed:
            if trans.trans_type == 'TRANSFER_OUT':
                fx_factor, settled_currency = 1.0, 'CNY'
                total_amt = 0.0
                fee = 0.0
                stamp_tax = 0.0
            else:
                # 与 create_transaction 相同的券商费率与港股汇率解析（未显式修改币种/汇率时复用原记录）
                c.execute('''
                    SELECT b.commission_rate, b.min_commission, b.stamp_tax_rate, b.transfer_fee_rate
                    FROM accounts a
                    LEFT JOIN brokers b ON a.broker_id = b.id
                    WHERE a.id = ?
                ''', (account_id,))
                broker_row = c.fetchone()
                commission_rate = 0.0003
                min_commission = 5.0
                stamp_tax_rate = 0.001
                transfer_fee_rate = 0.00002
                if broker_row and broker_row[0] is not None:
                    commission_rate = broker_row[0]
                    min_commission = broker_row[1]
                    stamp_tax_rate = broker_row[2]
                    transfer_fee_rate = broker_row[3] if len(broker_row) > 3 and broker_row[3] is not None else transfer_fee_rate

                use_curr = trans.price_currency if curr_explicitly_changed else old_price_currency
                use_fx = trans.fx_rate if fx_explicitly_changed else (old_fx_rate if not curr_explicitly_changed else None)
                fx_factor, settled_currency = _resolve_settlement_fx(
                    trans.ts_code, trans.trans_type, trans.date, use_curr, use_fx
                )
                total_amt = round(abs(trans.price * trans.amount) * fx_factor, 2)
                fee = trans.fee
                stamp_tax = trans.stamp_tax
                is_hk = trans.ts_code.endswith(".HK")
                fee_exempt = _is_exempt_stamp_and_transfer(trans.ts_code)
                transfer_fee = 0.0 if (is_hk or fee_exempt) else total_amt * transfer_fee_rate
                if trans.trans_type == 'BUY' and fee == 0 and total_amt > 0:
                    fee = max(total_amt * commission_rate, min_commission) + transfer_fee
                elif trans.trans_type == 'SELL' and total_amt > 0:
                    if fee == 0:
                        fee = max(total_amt * commission_rate, min_commission) + transfer_fee
                    if stamp_tax == 0 and not fee_exempt:
                        stamp_tax = total_amt * stamp_tax_rate
                fee = round(fee, 2)
                stamp_tax = round(stamp_tax, 2)
        else:
            total_amt = old_total_amt_raw
            fee = old_fee_raw
            stamp_tax = old_stamp_tax_raw
            settled_currency = old_price_currency
            fx_factor = old_fx_rate

        old_effect_cents = tx_cash_cents(old["trans_type"], old_total_amt_raw, old_fee_raw, old_stamp_tax_raw)
        new_effect_cents = tx_cash_cents(trans.trans_type, total_amt, fee, stamp_tax)
        cash_delta = from_cents(new_effect_cents - old_effect_cents)

        # 修改前历史完整性（非合并拆对且未成功捕获已验证下游合并基线时：历史不完整默认 409）
        incomplete_reason = incomplete_reason_pre_unpair
        has_verified_chain_baseline = bool(
            downstream_pairs
            and old["ts_code"] in unpair_baselines
            and trans.ts_code in unpair_baselines
        )
        if incomplete_reason and not force and not has_verified_chain_baseline:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该股票{incomplete_reason}，无法安全重算持仓。为防止资金与持仓脱节，本次修改已拒绝；"
                    f"如需强行仅更新流水与资金，请显式确认 force=true。"
                ),
            )

        upd_sets = [
            "ts_code = ?", "name = ?", "trans_type = ?", "price = ?", "amount = ?",
            "total_amt = ?", "fee = ?", "stamp_tax = ?", "date = ?", "remarks = ?",
        ]
        upd_amt_val = abs(int(trans.amount)) if trans.trans_type == 'TRANSFER_OUT' else trans.amount
        upd_vals = [
            trans.ts_code, trans.name, trans.trans_type, trans.price, upd_amt_val,
            total_amt, fee, stamp_tax, trans.date, trans.remarks,
        ]
        if "price_currency" in tx_cols_upd:
            upd_sets.append("price_currency = ?")
            upd_vals.append(settled_currency)
        if "fx_rate" in tx_cols_upd:
            upd_sets.append("fx_rate = ?")
            upd_vals.append(fx_factor)
        if "share_basis" in fields_set and "share_basis" in tx_cols_upd:
            upd_sets.append("share_basis = ?")
            upd_vals.append(int(trans.share_basis) if (trans.share_basis is not None and int(trans.share_basis) > 0) else None)
        if "fee_source" in tx_cols_upd:
            old_fs = old["fee_source"] if ("fee_source" in old.keys() and old["fee_source"]) else "confirmed"
            if "fee_source" in fields_set and trans.fee_source in ("estimated", "confirmed"):
                new_fs = trans.fee_source
            else:
                new_fs = old_fs
            upd_sets.append("fee_source = ?")
            upd_vals.append(new_fs)
            if new_fs == "estimated":
                if "est_fee" in tx_cols_upd:
                    upd_sets.append("est_fee = ?")
                    upd_vals.append(fee)
                if "est_stamp_tax" in tx_cols_upd:
                    upd_sets.append("est_stamp_tax = ?")
                    upd_vals.append(stamp_tax)
        buy_pb_invalidated = (
            "buy_pb" in tx_cols_upd
            and "buy_pb" not in fields_set
            and (
                trans.ts_code != old["ts_code"]
                or trans.trans_type != old["trans_type"]
                or trans.date != old["date"]
            )
        )
        buy_pb_explicit_clear = (
            "buy_pb" in tx_cols_upd
            and "buy_pb" in fields_set
            and (new_bpb_norm is None)
        )
        buy_pb_cleared = buy_pb_invalidated or buy_pb_explicit_clear
        old_had_buy_pb = old_bpb_norm is not None
        if "buy_pb" in tx_cols_upd:
            if "buy_pb" in fields_set:
                upd_sets.append("buy_pb = ?")
                upd_vals.append(new_bpb_norm)
            elif buy_pb_invalidated:
                # 标的、交易类型或日期变更时，原交易记录的 buy_pb 证据失效，清空避免跨标的/跨日串味
                upd_sets.append("buy_pb = ?")
                upd_vals.append(None)
        # 存量升级行首次修订（日期/金额/费税变更）前，一次性快照修订前的原始规范化签名到 orig_sig（绝不覆盖已有 orig_sig，亦不升级 source_version）
        if (
            "orig_sig" in tx_cols_upd
            and (old["orig_sig"] is None if "orig_sig" in old.keys() else True)
            and old["trans_type"] not in ("DIVIDEND", "DIVIDEND_TAX")
        ):
            upd_sets.append("orig_sig = ?")
            upd_vals.append(
                canonical_tx_orig_sig(
                    old["date"], old["ts_code"], old["trans_type"],
                    old["amount"], old["price"], old["total_amt"],
                    old["fee"], old["stamp_tax"],
                )
            )
        # 更新交易前记录受影响证券当前周期的开仓 BUY 交易 ID，避免非首买加仓改期/失效误清已有首买 PB，也防止首买被移走后空 PB 继承
        upd_pre_opening_ids: dict[str, Optional[int]] = {}
        if merge_peers or downstream_pairs:
            for acode, (bqty, _bcost) in unpair_baselines.items():
                pre_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                pre_cyc = _replay_stock_cycles(pre_seq, ts_code=acode, base_qty=bqty)
                upd_pre_opening_ids[acode] = pre_cyc.get("active_first_buy_tx_id")
        else:
            for acode in dict.fromkeys([trans.ts_code, old["ts_code"]]):
                pre_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                pre_cyc = _replay_stock_cycles(pre_seq, ts_code=acode, base_qty=0)
                upd_pre_opening_ids[acode] = pre_cyc.get("active_first_buy_tx_id")

        upd_vals.append(transaction_id)
        c.execute(f"UPDATE transactions SET {', '.join(upd_sets)} WHERE id = ?", tuple(upd_vals))
        _sync_fund_sub_links_for_tx(c, account_id, transaction_id, deleted=False)

        # 重放校验：合并拆对或上游普通交易修订影响下游合并链时，先按事件因果拓扑重算下游链，再校验全部受影响股票（带捕获基线）；超卖/超缩或合并股数失配则 409 回滚
        if merge_peers or downstream_pairs:
            strict_merger = not bool(merge_peers)
            if downstream_pairs:
                _recompute_downstream_merger_pairs(
                    c, account_id, downstream_pairs, unpair_baselines, strict_qty=strict_merger
                )
            for acode, (bqty, bcost) in unpair_baselines.items():
                seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                _, _, oversell = _replay_position(
                    seq, ts_code=acode, base_qty=bqty, base_cost=bcost,
                    check_merger_qty=strict_merger,
                )
                if oversell is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"修改后 {acode} 在 {oversell['date']} 的卖出/缩股或合并转出数量不一致，已回滚，请先调整相关交易",
                    )
        elif not incomplete_reason:
            for check_code in dict.fromkeys([trans.ts_code, old["ts_code"]]):
                seq = _fetch_stock_txns(c, account_id, check_code, include_unbooked=True)
                _, _, oversell = _replay_position(seq, ts_code=check_code)
                if oversell is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"修改后 {oversell['date']} 的卖出/缩股超过当时持仓数量，已回滚，请先调整相关交易")

        if cash_delta != 0:
            c.execute('UPDATE accounts SET cash_balance = ROUND(COALESCE(cash_balance, 0) + ?, 2) WHERE id = ?',
                      (cash_delta, account_id))

        rebuild_warnings: list[str] = []
        inv_tx_arg = transaction_id if buy_pb_cleared else None
        if merge_peers or downstream_pairs:
            # 吸收合并拆对或上游交易修订影响下游合并链：同一事务内按捕获基线重放全部受影响股票的持仓与归档
            for acode, (bqty, bcost) in unpair_baselines.items():
                c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, acode))
                pb_row = c.fetchone()
                fallback_pb = pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None else 0.0
                rebuild_warnings.extend(
                    _rebuild_single_stock_holdings(
                        conn, account_id, acode, fallback_buy_pb=fallback_pb, base_qty=bqty, base_cost=bcost,
                        allow_existing_buy_pb_fallback=True,
                        invalidated_tx_id=inv_tx_arg,
                        pre_opening_tx_id=upd_pre_opening_ids.get(acode),
                    )
                )
            holdings_rebuilt = True
        else:
            # 非合并记录：历史不完整（且显式 force=true）时只更新交易行并冲销现金，不覆盖快照基线
            holdings_rebuilt = not incomplete_reason
            if holdings_rebuilt:
                for rebuild_code in dict.fromkeys([trans.ts_code, old["ts_code"]]):
                    c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?',
                              (account_id, rebuild_code))
                    pb_row = c.fetchone()
                    fallback_pb = pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None else 0.0
                    rebuild_warnings.extend(
                        _rebuild_single_stock_holdings(conn, account_id, rebuild_code,
                                                       fallback_buy_pb=fallback_pb,
                                                       allow_existing_buy_pb_fallback=True,
                                                       invalidated_tx_id=inv_tx_arg,
                                                       pre_opening_tx_id=upd_pre_opening_ids.get(rebuild_code))
                    )

        conn.commit()
        result = {
            "status": "success",
            "message": "Transaction updated",
            "id": transaction_id,
            "fee": round(fee, 2),
            "stamp_tax": round(stamp_tax, 2),
            "cash_change": round(cash_delta, 2),
            "holdings_rebuilt": holdings_rebuilt,
        }
        if incomplete_reason and not holdings_rebuilt:
            result["warning"] = (f"交易已修改、资金已按差额冲销，但该股票{incomplete_reason}。"
                                 f"为避免覆盖快照基线，持仓未自动重算，请手工核对持仓数量和成本。")
        elif rebuild_warnings:
            result["warning"] = "；".join(dict.fromkeys(rebuild_warnings))
        return result


# --- Holdings Rebuild API ---

@router.post("/holdings/{account_id}/{ts_code}/rebuild")
def rebuild_holding(account_id: str, ts_code: str, force: bool = False):
    """Recalculate holdings quantity and cost from transaction history.

    默认拒绝重算快照导入/手工改过成本的持仓（重放会覆盖基线）；
    确需强制覆盖时传 force=true。
    """
    with get_db() as conn:
        c = conn.cursor()
        if not force:
            reason = _history_incomplete_reason(c, account_id, ts_code)
            if reason:
                raise HTTPException(
                    status_code=409,
                    detail=f"该持仓{reason}，拒绝自动重算以保护快照底仓（如需强制覆盖请传 force=true）")
        # Pre-read buy_pb so INSERT (if needed) inherits the correct value
        c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?',
                  (account_id, ts_code))
        pb_row = c.fetchone()
        existing_buy_pb = pb_row['buy_pb'] if pb_row and pb_row['buy_pb'] is not None else 0.0
        if force:
            _delete_ledger_baseline(c, account_id, ts_code)
        _rebuild_single_stock_holdings(conn, account_id, ts_code, fallback_buy_pb=existing_buy_pb)
        conn.commit()
        c = conn.cursor()
        c.execute('SELECT quantity, cost_price, total_cost FROM holdings WHERE account_id = ? AND ts_code = ?',
                  (account_id, ts_code))
        row = c.fetchone()
    return {
        "status": "success",
        "message": f"Holdings rebuilt for {ts_code}",
        "quantity": row["quantity"] if row else 0,
        "cost_price": row["cost_price"] if row else 0,
        "total_cost": row["total_cost"] if row else 0,
    }

# --- Stock Summary API (for Stock Detail Dialog) ---

def _get_stock_summary_from_cursor(c, account_id: str, ts_code: str):
    """在既有连接/事务游标上计算个股汇总（供路由与手动归档复用同一事务快照，排除 is_unbooked=1，逐笔按分量化）。"""
    rows = _fetch_stock_txns(c, account_id, ts_code, include_unbooked=False)

    if not rows:
        return {"status": "warning", "message": "No transactions found for this stock"}

    # Calculate summary in integer cents (matches cash replay & archiving to the exact cent)
    total_buy_cents = total_sell_cents = total_dividend_cents = total_dividend_tax_cents = total_fees_cents = 0
    first_buy_date = last_sell_date = None
    current_quantity = total_buy_qty = 0

    run_qty = 0
    run_invested_cost = 0.0
    cur_buy_cents = 0
    cur_sell_cents = 0
    cur_sell_pnl = 0.0
    cur_had_sell = False
    closed_trade_pnl_cents = 0
    has_closed_cycle = False
    total_sell_qty = 0

    def _close_summary_cycle():
        nonlocal run_qty, run_invested_cost, cur_buy_cents, cur_sell_cents, cur_sell_pnl, cur_had_sell
        nonlocal closed_trade_pnl_cents, has_closed_cycle
        closed_trade_pnl_cents += (cur_sell_cents - cur_buy_cents)
        has_closed_cycle = True
        run_qty = 0
        run_invested_cost = 0.0
        cur_buy_cents = 0
        cur_sell_cents = 0
        cur_sell_pnl = 0.0
        cur_had_sell = False

    for row in rows:
        trans_type = row["trans_type"]
        amount = int(row["amount"] or 0)
        total_amt = float(row["total_amt"] or 0.0)
        fee = float(row["fee"] or 0.0)
        stamp_tax = float(row["stamp_tax"] or 0.0)
        date = row["date"]

        inherited = float(row["inherited_cost"] or 0.0)
        inh_cents = to_cents(inherited)
        if trans_type in ('BUY', 'SELL', 'RIGHTS'):
            total_fees_cents += to_cents(fee + stamp_tax)

        if trans_type == 'BUY':
            buy_c = to_cents(total_amt + fee + stamp_tax) + inh_cents
            total_buy_cents += buy_c
            cur_buy_cents += buy_c
            current_quantity += abs(amount)
            total_buy_qty += abs(amount)
            run_qty += abs(amount)
            run_invested_cost = round(run_invested_cost + from_cents(buy_c), 3)
            if not first_buy_date:
                first_buy_date = date
        elif trans_type == 'MERGE_IN':
            mq = abs(amount)
            total_buy_cents += inh_cents
            cur_buy_cents += inh_cents
            current_quantity += mq
            total_buy_qty += mq
            run_qty += mq
            run_invested_cost = round(run_invested_cost + from_cents(inh_cents), 3)
        elif trans_type == 'MERGE_OUT':
            out_qty = abs(amount)
            total_buy_cents += inh_cents
            cur_buy_cents += inh_cents
            if inh_cents < 0:
                if out_qty > 0:
                    total_buy_qty = max(0, total_buy_qty - out_qty)
                elif run_qty > 0:
                    total_buy_qty = max(0, total_buy_qty - run_qty)
            current_quantity = 0
            _close_summary_cycle()
        elif trans_type == 'TRANSFER_OUT':
            out_qty = abs(amount)
            pre_run_qty = run_qty
            current_quantity -= out_qty
            if run_qty > 0 and out_qty > 0:
                eff_out = min(out_qty, run_qty)
                removed_cost, run_invested_cost, removed_cents = transfer_out_cost_split(
                    run_invested_cost, run_qty, eff_out
                )
                total_buy_cents -= removed_cents
                cur_buy_cents -= removed_cents
                total_buy_qty = max(0, total_buy_qty - eff_out)
                run_qty -= eff_out
            else:
                run_qty = max(0, run_qty - out_qty)
            if pre_run_qty > 0 and run_qty <= 0:
                _close_summary_cycle()
            elif run_qty <= 0:
                run_qty = 0
                run_invested_cost = 0.0
        elif trans_type == 'SELL':
            net_sell_c = to_cents(total_amt - fee - stamp_tax)
            net_sell = from_cents(net_sell_c)
            total_sell_cents += net_sell_c
            sell_qty = abs(amount)
            total_sell_qty += sell_qty
            current_quantity -= sell_qty
            last_sell_date = date
            if run_qty > 0:
                cur_sell_cents += net_sell_c
                unit_cost = run_invested_cost / run_qty
                cur_sell_pnl += net_sell - unit_cost * min(sell_qty, run_qty)
                pre_run_qty = run_qty
                run_qty = max(0, run_qty - sell_qty)
                if run_qty <= 0:
                    _close_summary_cycle()
                else:
                    run_invested_cost = invested_cost_after_sell(run_invested_cost, pre_run_qty, run_qty)
                    cur_had_sell = True
            else:
                run_qty = 0
                run_invested_cost = 0.0
                cur_had_sell = True
        elif trans_type == 'RIGHTS':
            r_c = to_cents(total_amt + fee + stamp_tax)
            total_buy_cents += r_c
            cur_buy_cents += r_c
            current_quantity += abs(amount)
            total_buy_qty += abs(amount)
            run_qty += abs(amount)
            run_invested_cost = round(run_invested_cost + from_cents(r_c), 3)
        elif trans_type == 'SPLIT':
            split_delta = int(amount or 0)
            pre_run_qty = run_qty
            current_quantity += split_delta
            run_qty = max(0, run_qty + split_delta)
            if pre_run_qty > 0 and run_qty <= 0:
                _close_summary_cycle()
            else:
                total_buy_qty = max(0, total_buy_qty + split_delta)
        elif trans_type == 'DIVIDEND':
            total_dividend_cents += to_cents(total_amt)
        elif trans_type == 'DIVIDEND_TAX':
            t_c = to_cents(total_amt)
            total_dividend_tax_cents += t_c
            total_fees_cents += t_c  # 差异税也是支出，纳入总费用

    total_buy_amt = valid_float(from_cents(total_buy_cents))
    total_sell_amt = valid_float(from_cents(total_sell_cents))
    total_dividend = valid_float(from_cents(total_dividend_cents))
    total_dividend_tax = valid_float(from_cents(total_dividend_tax_cents))
    total_fees = valid_float(from_cents(total_fees_cents))
    total_buy_qty = valid_float(total_buy_qty)
    net_div_cents = total_dividend_cents - total_dividend_tax_cents
    net_dividend = valid_float(from_cents(net_div_cents))

    if current_quantity == 0:
        realized_pnl = from_cents(total_sell_cents + net_div_cents - total_buy_cents)
    elif has_closed_cycle or cur_had_sell:
        realized_pnl = from_cents(closed_trade_pnl_cents + net_div_cents) + cur_sell_pnl
    else:
        realized_pnl = net_dividend if total_sell_qty == 0 else (
            total_sell_amt - ((total_buy_amt / total_buy_qty) * total_sell_qty if total_buy_qty > 0 else 0.0) + net_dividend
        )

    holding_days = 0
    if first_buy_date:
        try:
            first_date = datetime.strptime(first_buy_date, "%Y-%m-%d").date()
            holding_days = (sh_today() - first_date).days
        except Exception:
            pass

    avg_cost = valid_float(round(total_buy_amt / total_buy_qty, 2)) if total_buy_qty > 0 else 0

    return {
        "status": "success",
        "data": {
            "ts_code": ts_code,
            "current_quantity": current_quantity,
            "avg_cost": avg_cost,
            "total_buy_amount": valid_float(round(total_buy_amt, 2)),
            "total_sell_amount": valid_float(round(total_sell_amt, 2)),
            "total_dividend": valid_float(round(total_dividend, 2)),
            "total_dividend_tax": valid_float(round(total_dividend_tax, 2)),
            "net_dividend": valid_float(round(net_dividend, 2)),
            "total_fees": valid_float(round(total_fees, 2)),
            "realized_pnl": valid_float(round(realized_pnl, 2)),
            "first_buy_date": first_buy_date,
            "last_sell_date": last_sell_date,
            "holding_days": holding_days
        }
    }


@router.get("/stock-summary/{account_id}/{ts_code}")
def get_stock_summary(account_id: str, ts_code: str):
    """Get summary stats for a specific stock (for Stock Detail Dialog)"""
    with get_db() as conn:
        return _get_stock_summary_from_cursor(conn.cursor(), account_id, ts_code)


_ORIGINAL_GET_STOCK_SUMMARY = get_stock_summary

# --- Holdings Cost Update API ---

@router.put("/holdings/{account_id}/{ts_code}/cost")
def update_holding_cost(account_id: str, ts_code: str, req: CostUpdateRequest):
    """Update cost price and total cost for a holding (server enforces quantity/cost consistency)"""
    if not math.isfinite(req.cost_price) or not math.isfinite(req.total_cost):
        raise HTTPException(status_code=400, detail="成本价与总成本必须是有限数值")
    if req.quantity is not None and req.quantity < 0:
        raise HTTPException(status_code=400, detail="持仓数量不能为负数")

    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        c = conn.cursor()

        c.execute('SELECT id, quantity FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
        holding = c.fetchone()

        if not holding:
            raise HTTPException(status_code=404, detail="Holding not found")

        effective_qty = int(req.quantity) if req.quantity is not None else int(holding['quantity'] or 0)
        if effective_qty == 0 and (abs(float(req.total_cost)) > 1e-6 or abs(float(req.cost_price)) > 1e-6):
            raise HTTPException(status_code=400, detail="持仓数量为 0 时总成本与成本价必须为 0")
        # 以 total_cost 为权威字段并派生 cost_price，保留数据库既有的 3 位小数精度（如 1000.034）
        norm_total_cost = round(float(req.total_cost), 3) if effective_qty > 0 else 0.0
        norm_cost_price = round(norm_total_cost / effective_qty, 4) if effective_qty > 0 else 0.0

        c.execute('''
            UPDATE holdings
            SET quantity = ?, cost_price = ?, total_cost = ?, updated_at = ?
            WHERE id = ?
        ''', (effective_qty, norm_cost_price, norm_total_cost, sh_timestamp_str(), holding['id']))

        conn.commit()

    return {
        "status": "success",
        "message": f"Holding updated for {ts_code}",
        "cost_price": norm_cost_price,
        "total_cost": norm_total_cost,
        "quantity": effective_qty,
    }


# --- Holdings Delete API ---

@router.delete("/holdings/{account_id}/{ts_code}")
def delete_holding(account_id: str, ts_code: str, force: bool = False):
    """Delete a holding and ALL its transactions for this account.
    This is a destructive operation — use with caution.
    若该持仓含跨股票吸收合并配对，默认 409 拒绝以防对端悬空；显式 force=true 时同事务拆对并重算下游链。
    """
    with get_db() as conn:
        c = conn.cursor()
        # 先取写锁：现金回滚与删除处于同一事务，并发删除只生效一次
        conn.execute('BEGIN IMMEDIATE')
        c.execute('SELECT id FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail="Holding not found")

        # 计算该持仓所有有效交易对现金的净影响（统一逐笔整数分量化，与基线/重放/归档同口径），删除后反向回滚 cash_balance
        tx_cols_del = table_columns(c, "transactions")
        cf_cols_del = table_columns(c, "capital_flows")
        existing_tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        # P0-18 配对完整性校验：禁止整仓删除旁路留下悬空 merge_peer_id 或归档失真
        external_merger_peers = []
        target_tx_ids: set = {
            int(r[0]) for r in c.execute(
                "SELECT id FROM transactions WHERE account_id = ? AND ts_code = ?",
                (account_id, ts_code),
            ).fetchall()
        }
        if "merge_peer_id" in tx_cols_del:
            external_merger_peers = c.execute(
                """
                SELECT DISTINCT p.id, p.ts_code
                FROM transactions t
                JOIN transactions p
                  ON p.account_id = t.account_id
                 AND (p.id = t.merge_peer_id OR p.merge_peer_id = t.id)
                WHERE t.account_id = ? AND t.ts_code = ? AND p.ts_code != ?
                """,
                (account_id, ts_code, ts_code),
            ).fetchall()
        if external_merger_peers and not force:
            peer_codes = "、".join(dict.fromkeys(p["ts_code"] for p in external_merger_peers))
            raise HTTPException(
                status_code=409,
                detail=(
                    f"该持仓包含与 {peer_codes} 关联的吸收合并配对记录，直接删除整仓会导致对端配对悬空与归档成本失真；"
                    f"请先核对两侧记录或显式确认 force=true。"
                ),
            )

        peer_unpair_baselines: dict[str, tuple[int, float]] = {}
        downstream_pairs: list = []
        if external_merger_peers:
            direct_ids = set(target_tx_ids) | {int(p["id"]) for p in external_merger_peers}
            affected_codes, downstream_pairs = _collect_merger_dependency_chain(
                c, account_id, direct_ids, [p["ts_code"] for p in external_merger_peers]
            )
            # 排除被整仓删除的目标股票本身
            downstream_pairs = [
                p for p in downstream_pairs if p[1] != ts_code and p[3] != ts_code
            ]
            for acode in affected_codes:
                if acode == ts_code:
                    continue
                bqty, bcost, berr = _capture_stock_baseline(c, account_id, acode)
                if berr is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"删除含合并配对持仓失败：{berr}，已回滚，请先手工核对对端持仓",
                    )
                peer_unpair_baselines[acode] = (int(bqty), float(bcost))

        unbooked_where = " AND COALESCE(is_unbooked, 0) = 0" if "is_unbooked" in tx_cols_del else ""
        c.execute(
            f"SELECT trans_type, total_amt, fee, stamp_tax FROM transactions "
            f"WHERE account_id = ? AND ts_code = ?{unbooked_where}",
            (account_id, ts_code),
        )
        cash_delta_cents = sum(
            tx_cash_cents(r["trans_type"], r["total_amt"], r["fee"], r["stamp_tax"])
            for r in c.fetchall()
        )

        # 若该持仓包含成对转托管入（优先不可编辑的 pair_tag 1-对-1 匹配，兼容存量 [XFER:<id>]），
        # 同一事务原子删除配对 capital_flows 并抵消其现金影响
        paired_cf_cents = 0
        if "capital_flows" in existing_tables:
            has_tx_ptag = "pair_tag" in tx_cols_del
            has_cf_ptag = "pair_tag" in cf_cols_del
            ptag_sel = "pair_tag" if has_tx_ptag else "NULL AS pair_tag"
            ptag_where = "(pair_tag IS NOT NULL OR remarks LIKE '%[XFER:%')" if has_tx_ptag else "remarks LIKE '%[XFER:%'"
            c.execute(
                f"SELECT {ptag_sel}, remarks FROM transactions WHERE account_id = ? AND ts_code = ? AND {ptag_where}",
                (account_id, ts_code),
            )
            for r in c.fetchall():
                ptag = r["pair_tag"]
                if ptag and has_cf_ptag:
                    cf_rows = c.execute(
                        "SELECT id, flow_type, amount FROM capital_flows WHERE account_id = ? AND pair_tag = ? LIMIT 1",
                        (account_id, ptag),
                    ).fetchall()
                else:
                    legacy_tag = _extract_xfer_tag(r["remarks"])
                    cf_rows = c.execute(
                        "SELECT id, flow_type, amount FROM capital_flows WHERE account_id = ? AND remarks LIKE ? ORDER BY id ASC LIMIT 1",
                        (account_id, f"%[XFER:{legacy_tag}]%"),
                    ).fetchall() if legacy_tag else []
                for cf_row in cf_rows:
                    cf_cents = to_cents(cf_row["amount"])
                    c.execute("DELETE FROM capital_flows WHERE id = ?", (cf_row["id"],))
                    if cf_row["flow_type"] == "DEPOSIT":
                        paired_cf_cents += cf_cents
                    elif cf_row["flow_type"] == "WITHDRAW":
                        paired_cf_cents -= cf_cents

        # 若含吸收合并对端（force=True）：清空对端 merge_peer_id/inherited_cost 并标记 merger_unpaired=1
        if external_merger_peers:
            peer_ids = [int(p["id"]) for p in external_merger_peers]
            ph = ",".join("?" for _ in peer_ids)
            unpair_set_sql = (
                "merge_peer_id = NULL, inherited_cost = 0.0, merger_unpaired = 1"
                if "merger_unpaired" in tx_cols_del
                else "merge_peer_id = NULL, inherited_cost = 0.0"
            )
            c.execute(f"UPDATE transactions SET {unpair_set_sql} WHERE id IN ({ph})", peer_ids)

        # 1. 删除 holdings 记录
        c.execute('DELETE FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
        # 2. 删除该股票全部交易记录（并清理旧截图无预览会话幂等键，允许删后重新确认补录）
        c.execute('DELETE FROM transactions WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
        _purge_screenshot_idempotency_for_tx_ids(c, account_id, target_tx_ids)
        # 3.（不再盲删非配对 capital_flows）仅上面的成对转托管 [XFER:<id>] 随持仓原子冲销
        # 4. 删除该股票的做 T 记录（避免孤儿数据出现在做T分析页）
        if "t_trading_items" in existing_tables:
            c.execute('DELETE FROM t_trading_items WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
        # 5. 删除该股票的清仓归档记录与持久化基线（同步清理，避免归档页出现残影或残余基线污染重建）
        if "archived_holdings" in existing_tables:
            c.execute('DELETE FROM archived_holdings WHERE account_id = ? AND ts_code = ?', (account_id, ts_code))
        _delete_ledger_baseline(c, account_id, ts_code)

        # 重算对端及下游吸收合并链并校验无超卖/超缩，最后重建全部受影响对端持仓与归档
        if external_merger_peers:
            peer_pre_opening_ids: dict[str, Optional[int]] = {}
            for acode, (bqty, bcost) in peer_unpair_baselines.items():
                pre_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                pre_cyc = _replay_stock_cycles(pre_seq, ts_code=acode, base_qty=bqty, base_cost=bcost)
                peer_pre_opening_ids[acode] = pre_cyc.get("active_first_buy_tx_id")
            if downstream_pairs:
                _recompute_downstream_merger_pairs(
                    c, account_id, downstream_pairs, peer_unpair_baselines, strict_qty=False
                )
            for acode, (bqty, bcost) in peer_unpair_baselines.items():
                rem_seq = _fetch_stock_txns(c, account_id, acode, include_unbooked=True)
                _, _, ov = _replay_position(
                    rem_seq, ts_code=acode, base_qty=bqty, base_cost=bcost, check_merger_qty=False
                )
                if ov is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"删除后对端证券 {acode} 在 {ov['date']} 出现超卖/超缩，已回滚，请先手工核对",
                    )
            for acode, (bqty, bcost) in peer_unpair_baselines.items():
                c.execute('SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?', (account_id, acode))
                p_pb_row = c.fetchone()
                p_pb = p_pb_row['buy_pb'] if p_pb_row and p_pb_row['buy_pb'] is not None else 0.0
                _rebuild_single_stock_holdings(
                    conn, account_id, acode, fallback_buy_pb=p_pb, base_qty=bqty, base_cost=bcost,
                    pre_opening_tx_id=peer_pre_opening_ids.get(acode),
                )

        # 6. 回滚 cash_balance：撤销该持仓所有交易（及成对转托管流水）的现金影响
        net_rollback = from_cents(cash_delta_cents + paired_cf_cents)
        if net_rollback != 0.0:
            c.execute("""
                UPDATE accounts SET cash_balance = ROUND(COALESCE(cash_balance, 0) - ?, 2)
                WHERE id = ?
            """, (net_rollback, account_id))
        conn.commit()

    return {
        "status": "success",
        "message": f"Holding and all transactions for {ts_code} deleted"
    }
