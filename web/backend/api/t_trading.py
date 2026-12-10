# -*- coding: utf-8 -*-
"""
T-Trading Items API — 做T观察清单（支持 BUY/SELL 双模式）
提供：查询清单、批量导入、单条导入、软删除、清空
"""
import csv
import os
import re
import logging
from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from web.backend.config import PROJECT_ROOT
from web.backend.database import get_db
from web.backend.time_utils import sh_now, sh_timestamp_str
from web.backend.utils import is_formal_bond_code, table_columns

logger = logging.getLogger(__name__)
router = APIRouter()

# ── 做T导入排除规则：基金 / 可转债 / 新股申购 ──
# 场内基金（ETF/LOF/封基/REITs）：50/51/52/56/58、15/16/18 开头（容忍历史流水 .SH/.SZ 后缀误标，A股正股均不占这些号段）
_FUND_PREFIXES = ("50", "51", "52", "56", "58", "15", "16", "18")
# 正式可转债前缀（同上，容忍 .SH/.SZ 后缀误标）
_BOND_PREFIXES = ("110", "111", "113", "118", "123", "127", "128")
# 可转债认购临时代码前缀（与 import_flow 口径一致）
_BOND_SUB_PREFIXES = (
    "704", "707", "708", "713", "718", "726", "733", "754", "764", "783",
    "070", "072", "073", "080", "082", "083", "370", "371", "380",
)
# 新股申购临时代码前缀（沪市）
_IPO_SUB_PREFIXES = ("730", "732", "780", "787")

_FUND_NAME_KEYWORDS = ("ETF", "LOF", "FOF", "REIT", "基金")
_BOND_NAME_KEYWORDS = ("转债", "可转债", "发债", "配债")
_IPO_NAME_KEYWORDS = ("新股", "申购")
_IPO_REMARKS_KEYWORDS = ("新股", "申购中签", "中签股份", "中签", "打新", "股份上市")
_EXCLUDED_REMARKS_KEYWORDS = _IPO_REMARKS_KEYWORDS + (
    "新债", "配债", "转债",
    "基金", "LOF",
)


# 港交所官方 ETF / 杠杆及反向产品专用号段（不含普通正股如 00700/03690/09988/09618/09888）
_HK_ETF_CODE_RANGES = (
    (2800, 2849),
    (3000, 3199),
    (3400, 3499),
    (7200, 7599),
    (9000, 9199),
    (9400, 9499),
    (9800, 9849),
    (82800, 83199),
    (83400, 83499),
)


def _is_hk_etf_code(base: str) -> bool:
    """判断港股代码是否落在港交所 ETF / ETP 专用号段。"""
    if not base.isdigit():
        return False
    num = int(base)
    return any(lo <= num <= hi for lo, hi in _HK_ETF_CODE_RANGES)


def _is_ipo_buy_record(ts_code: str, name: str = "", remarks: str = "") -> bool:
    """判断一笔 BUY 交易是否属于新股申购/中签入账。"""
    code = str(ts_code or "").strip().upper()
    name_str = str(name or "").strip()
    remarks_str = str(remarks or "").strip()
    base, _, suffix = code.partition(".")
    if suffix == "SH" and len(base) == 6 and base.isdigit() and base.startswith(_IPO_SUB_PREFIXES):
        return True
    if any(k in name_str for k in _IPO_NAME_KEYWORDS):
        return True
    if remarks_str and any(k in remarks_str for k in _IPO_REMARKS_KEYWORDS):
        return True
    return False


def is_excluded_from_t_trading(ts_code: str, name: str = "", remarks: str = "") -> bool:
    """判断一笔交易是否应从做T观察清单中过滤掉：基金、可转债交易、新股申购买入。"""
    code = str(ts_code or "").strip().upper()
    name_str = str(name or "").strip()
    name_upper = name_str.upper()
    remarks_str = str(remarks or "").strip()

    # 1. 可转债 / 场内基金 / 认购临时代码（容忍历史流水 .SH/.SZ 后缀误标，如 162719.SH）
    if is_formal_bond_code(code):
        return True
    base, _, suffix = code.partition(".")
    if len(base) == 6 and base.isdigit():
        if suffix in ("SH", "SZ") and base.startswith(_FUND_PREFIXES):
            return True
        if suffix in ("SH", "SZ") and base.startswith(_BOND_PREFIXES):
            return True
        if suffix in ("SH", "SZ") and base.startswith(_BOND_SUB_PREFIXES):
            return True
        if suffix == "SH" and base.startswith(_IPO_SUB_PREFIXES):
            return True
    if suffix == "HK" and _is_hk_etf_code(base):
        return True
    if suffix == "OF":
        return True

    # 2. 名称特征：基金 / 可转债 / 新股申购
    if any(k in name_upper for k in _FUND_NAME_KEYWORDS):
        return True
    if any(k in name_str for k in _BOND_NAME_KEYWORDS):
        return True
    if any(k in name_str for k in _IPO_NAME_KEYWORDS):
        return True

    # 3. 备注特征：新股中签/登记/入账/上市、基金申购、转债认购
    if remarks_str and any(k in remarks_str for k in _EXCLUDED_REMARKS_KEYWORDS):
        return True

    return False


def _find_ipo_sell_tx_ids(conn, account_id: str, sell_rows: list) -> set:
    """识别属于「新股卖出」的 SELL 交易 ID 集合。

    判定口径（按单只标的持仓周期重放）：
    - 在该笔 SELL 所在的当前持仓周期内（同日先处理入股再处理卖出），若所有入股来源均为新股申购/中签
      且无任何二级市场普通买入/转入/配股，则该笔 SELL 判定为新股卖出。
    - 若历史曾中签新股并已清仓，之后通过二级市场重新买入再卖出，属于新周期普通交易，不会被误过滤。
    """
    if not sell_rows:
        return set()

    target_ids = set()
    codes = set()
    for r in sell_rows:
        tx_id = r["transaction_id"] if "transaction_id" in r.keys() else r["id"]
        if tx_id is not None:
            target_ids.add(int(tx_id))
        code = r["ts_code"]
        if code:
            codes.add(code)

    if not target_ids or not codes:
        return set()

    ph = ",".join("?" for _ in codes)
    tx_cols = table_columns(conn.cursor(), "transactions")
    unbooked_clause = " AND COALESCE(is_unbooked, 0) = 0" if "is_unbooked" in tx_cols else ""
    history_rows = conn.execute(
        f"""
        SELECT id, ts_code, name, date, trans_type, amount, remarks
        FROM transactions
        WHERE account_id = ?
          AND ts_code IN ({ph})
          AND trans_type IN ('BUY', 'SELL', 'RIGHTS', 'XFER_IN', 'MERGE_IN', 'MERGE_OUT', 'TRANSFER_OUT', 'SPLIT')
          {unbooked_clause}
        """,
        (account_id, *sorted(codes)),
    ).fetchall()

    by_code: dict[str, list] = {}
    for hr in history_rows:
        by_code.setdefault(hr["ts_code"], []).append(hr)

    from web.backend.api.transactions import _read_ledger_baseline
    cur = conn.cursor()
    baseline_qty_map: dict[str, int] = {}
    for code in by_code:
        bq, _ = _read_ledger_baseline(cur, account_id, code)
        baseline_qty_map[code] = max(0, int(bq or 0))

    ipo_sell_ids: set[int] = set()

    for code, tx_list in by_code.items():
        # 同日排序：
        # - 0: 新股入账/中签 BUY 以及除权送转/配股/转入/合并到账（SPLIT/RIGHTS/XFER_IN/MERGE_IN），开盘前即可计入可卖股数；
        # - A 股（.SH/.SZ/.BJ）适用 T+1：1=卖出/转出 -> 2=当日二级市场普通买入（T+1 锁定，次日方可卖出）；
        # - 港股（.HK 等 T+0 市场）：普通买入与卖出同属优先级 1，按成交时刻与 id 顺序重放。
        is_t_plus_1 = str(code or "").strip().upper().endswith((".SH", ".SZ", ".BJ"))

        def _same_day_prio(x) -> int:
            tt = x["trans_type"]
            if tt == "BUY" and _is_ipo_buy_record(code, x["name"], x["remarks"]):
                return 0
            if tt in ("SPLIT", "RIGHTS", "XFER_IN", "MERGE_IN"):
                return 0
            if is_t_plus_1:
                if tt in ("SELL", "MERGE_OUT", "TRANSFER_OUT"):
                    return 1
                return 2
            return 1

        tx_list.sort(key=lambda x: (
            str(x["date"] or ""),
            _same_day_prio(x),
            _extract_screenshot_time(x["remarks"] or ""),
            int(x["id"]),
        ))
        base_qty = baseline_qty_map.get(code, 0)
        cycle_qty = base_qty
        cycle_has_ipo_buy = False
        cycle_has_non_ipo_inflow = base_qty > 0

        for tx in tx_list:
            ttype = tx["trans_type"]
            qty = abs(int(tx["amount"] or 0))
            tx_id = int(tx["id"])

            if ttype == "BUY":
                if _is_ipo_buy_record(code, tx["name"], tx["remarks"]):
                    cycle_has_ipo_buy = True
                else:
                    cycle_has_non_ipo_inflow = True
                cycle_qty += qty
            elif ttype in ("RIGHTS", "XFER_IN", "MERGE_IN"):
                cycle_has_non_ipo_inflow = True
                cycle_qty += qty
            elif ttype == "SPLIT":
                cycle_qty += int(tx["amount"] or 0)
                if cycle_qty < 0:
                    cycle_qty = 0
            elif ttype in ("SELL", "MERGE_OUT", "TRANSFER_OUT"):
                if ttype == "SELL" and tx_id in target_ids:
                    if cycle_has_ipo_buy and not cycle_has_non_ipo_inflow:
                        ipo_sell_ids.add(tx_id)
                cycle_qty -= qty
                if cycle_qty <= 0:
                    cycle_qty = 0
                    cycle_has_ipo_buy = False
                    cycle_has_non_ipo_inflow = False

    return ipo_sell_ids


def _load_industry_map() -> dict:
    """从 stock_industry_base.csv 加载行业映射（ts_code -> {industry_l1, industry}）"""
    ind_map: dict = {}
    base_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    try:
        with open(base_path, 'r', encoding='utf-8-sig') as f:
            for row in csv.DictReader(f):
                code = row.get('ts_code', '').strip()
                if code:
                    ind_map[code] = {
                        'industry_l1': row.get('tdx_l1', '') or '',
                        'industry':    row.get('tdx_l2', '') or '',
                    }
    except Exception:
        pass
    return ind_map


class ImportDaysRequest(BaseModel):
    days: int = 30
    side: str = 'BUY'


class ImportOneRequest(BaseModel):
    transaction_id: int
    side: str = 'BUY'


_SCREENSHOT_TIME_RE = re.compile(r"截图导入\s+([01]\d|2[0-3]):([0-5]\d)(?!\d)")


def _extract_screenshot_time(remarks: str) -> str:
    """仅从明确的「截图导入 HH:MM」标记中提取合法的 24 小时制成交时刻，避免误解析普通备注时间。"""
    if not remarks:
        return ""
    m = _SCREENSHOT_TIME_RE.search(remarks)
    if not m:
        return ""
    return f"{m.group(1)}:{m.group(2)}"


def _fetch_latest_transaction_meta(conn, account_id: str) -> Optional[dict]:
    """查询账户最近一笔交易记录（涵盖买入/卖出/分红/送股/配股/扣税）。

    按交易日期取最新一日，同日优先按合法截图成交时刻降序、再按 id 降序，
    避免券商倒序截图逐条入库时较早成交获得更大 id 而覆盖较晚成交。
    """
    latest_date_row = conn.execute(
        """
        SELECT MAX(TRIM(date)) AS max_date
        FROM transactions
        WHERE account_id = ? AND date IS NOT NULL AND TRIM(date) != ''
        """,
        (account_id,),
    ).fetchone()
    max_date = latest_date_row["max_date"] if latest_date_row else None
    if not max_date:
        return None

    rows = conn.execute(
        """
        SELECT id, date, trans_type, ts_code, name, price, amount, remarks, created_at
        FROM transactions
        WHERE account_id = ? AND TRIM(date) = ?
        ORDER BY id DESC
        """,
        (account_id, max_date),
    ).fetchall()
    if not rows:
        return None

    best_row = None
    best_time = ""
    best_key = ("", -1)
    for r in rows:
        t_str = _extract_screenshot_time(r["remarks"] or "")
        key = (t_str, int(r["id"]))
        if best_row is None or key > best_key:
            best_row = r
            best_time = t_str
            best_key = key

    return {
        "date": str(best_row["date"]).strip(),
        "time": best_time,
        "trans_type": best_row["trans_type"] or "",
        "ts_code": best_row["ts_code"] or "",
        "name": best_row["name"] or "",
        "price": best_row["price"],
        "amount": best_row["amount"],
        "remarks": best_row["remarks"] or "",
        "created_at": best_row["created_at"] or "",
    }


# ── GET: 获取账户做T条目（按 side 筛选）──

@router.get("/t-trading/{account_id}")
def get_t_trading_items(
    account_id: str,
    side: str = Query('BUY'),
    days: Optional[int] = None,
):
    """获取该账户做T观察清单条目（按 trade_side 及可选近 N 天筛选，INNER JOIN 过滤孤儿，LEFT JOIN 带真实持仓量）"""
    # 校验 side 参数
    if side not in ('BUY', 'SELL'):
        raise HTTPException(status_code=400, detail="side must be 'BUY' or 'SELL'")
    if days is not None and (days < 1 or days > 366):
        raise HTTPException(status_code=400, detail="days must be between 1 and 366")

    cutoff_date = (sh_now() - timedelta(days=days)).strftime("%Y-%m-%d") if days is not None else None

    with get_db() as conn:
        c = conn.cursor()
        sql = '''
            SELECT
                ti.id,
                ti.ts_code,
                ti.name,
                ti.buy_price,
                ti.buy_quantity,
                ti.buy_date,
                ti.trade_side,
                ti.transaction_id,
                t.remarks AS tx_remarks,
                h.quantity AS holding_quantity
            FROM t_trading_items ti
            INNER JOIN transactions t ON t.id = ti.transaction_id
            LEFT JOIN holdings h
                ON h.account_id = ti.account_id AND h.ts_code = ti.ts_code
            WHERE ti.account_id = ?
              AND ti.trade_side = ?
              AND ti.removed_at IS NULL
        '''
        params: list = [account_id, side]
        if cutoff_date is not None:
            sql += ' AND ti.buy_date >= ?'
            params.append(cutoff_date)
        sql += ' ORDER BY ti.buy_date DESC, ti.id DESC'
        c.execute(sql, tuple(params))
        raw_rows = c.fetchall()
        ipo_sell_ids = _find_ipo_sell_tx_ids(conn, account_id, raw_rows) if side == 'SELL' else set()
        rows = [
            r for r in raw_rows
            if not is_excluded_from_t_trading(r["ts_code"], r["name"], r["tx_remarks"])
            and int(r["transaction_id"]) not in ipo_sell_ids
        ]
        latest_transaction = _fetch_latest_transaction_meta(conn, account_id)

    # 行业名称 + 权重：优先从轻量共享函数取（与持仓分析页口径一致）
    # weight_map: {ts_code -> {industry_l1, industry, industry_l1_actual, industry_actual}}
    # ind_map: 兜底，用于已清仓但仍在做T列表的股票（只有名称，无权重）
    ind_map = _load_industry_map()
    weight_map: dict = {}
    try:
        from web.backend.api.analysis import get_industry_weight_map
        weight_map = get_industry_weight_map(account_id)
    except Exception as e:
        logger.warning(f"[t_trading] get_industry_weight_map 失败，行业权重将为空: {e}")

    items = []
    for row in rows:
        code = row["ts_code"]
        wt = weight_map.get(code)
        if wt:
            industry_l1        = wt["industry_l1"]
            industry           = wt["industry"]
            industry_l1_actual = wt["industry_l1_actual"]
            industry_actual    = wt["industry_actual"]
        else:
            ind = ind_map.get(code, {})
            industry_l1        = ind.get("industry_l1", "")
            industry           = ind.get("industry", "")
            industry_l1_actual = 0.0
            industry_actual    = 0.0
        items.append({
            "id": row["id"],
            "transaction_id": row["transaction_id"],
            "ts_code": code,
            "name": row["name"],
            "trade_side": row["trade_side"],
            "industry_l1":        industry_l1,
            "industry":           industry,
            "industry_l1_actual": industry_l1_actual,
            "industry_actual":    industry_actual,
            # 统一别名：前端可直接使用 base_price/base_quantity/base_date
            "base_price": row["buy_price"],
            "base_quantity": row["buy_quantity"],
            "base_date": row["buy_date"],
            # 保留原始字段名以兼容
            "buy_price": row["buy_price"],
            "buy_quantity": row["buy_quantity"],
            "buy_date": row["buy_date"],
            "holding_quantity": row["holding_quantity"] if row["holding_quantity"] is not None else 0,
        })

    return {
        "status": "success",
        "data": items,
        "latest_transaction_date": latest_transaction["date"] if latest_transaction else None,
        "latest_transaction": latest_transaction,
    }


# ── POST: 批量导入近 N 天交易 ──

@router.post("/t-trading/{account_id}/import")
def import_t_trading_items(account_id: str, req: ImportDaysRequest):
    """按天数批量导入该账户的 BUY/SELL 交易到做T观察清单（INSERT OR IGNORE 防重复）"""
    side = req.side
    if side not in ('BUY', 'SELL'):
        raise HTTPException(status_code=400, detail="side must be 'BUY' or 'SELL'")
    if req.days < 1 or req.days > 366:
        raise HTTPException(status_code=400, detail="days must be between 1 and 366")

    # BUY 导入 trans_type='BUY'，SELL 导入 trans_type='SELL'
    trans_type = side
    cutoff_date = (sh_now() - timedelta(days=req.days)).strftime("%Y-%m-%d")

    with get_db() as conn:
        c = conn.cursor()

        # 查询符合条件的交易
        c.execute('''
            SELECT id, ts_code, name, price, amount, date, remarks
            FROM transactions
            WHERE account_id = ? AND trans_type = ? AND date >= ?
            ORDER BY date DESC
        ''', (account_id, trans_type, cutoff_date))
        rows = c.fetchall()
        ipo_sell_ids = _find_ipo_sell_tx_ids(conn, account_id, rows) if side == 'SELL' else set()

        imported = 0
        skipped = 0
        for row in rows:
            if is_excluded_from_t_trading(row["ts_code"], row["name"], row["remarks"]) or int(row["id"]) in ipo_sell_ids:
                skipped += 1
                continue
            result = c.execute('''
                INSERT INTO t_trading_items
                    (account_id, transaction_id, ts_code, name, buy_price, buy_quantity, buy_date, trade_side)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, transaction_id, trade_side) DO UPDATE SET removed_at = NULL
                    WHERE t_trading_items.removed_at IS NOT NULL
            ''', (account_id, row["id"], row["ts_code"], row["name"],
                  abs(row["price"]), abs(row["amount"]), row["date"], side))
            if result.rowcount > 0:
                imported += 1

        # 当前总条目数（该 side 未删除）
        c.execute('SELECT COUNT(*) FROM t_trading_items WHERE account_id = ? AND trade_side = ? AND removed_at IS NULL',
                  (account_id, side))
        total = c.fetchone()[0]

        conn.commit()

    label = "买入" if side == "BUY" else "卖出"
    return {
        "status": "success",
        "imported": imported,
        "skipped": skipped,
        "total": total,
        "message": f"导入 {imported} 条{label}记录，当前清单共 {total} 条"
    }


# ── POST: 单条导入（交易成功后自动调用）──

@router.post("/t-trading/{account_id}/import-one")
def import_one_t_trading_item(account_id: str, req: ImportOneRequest):
    """按 transaction_id 单条导入到做T观察清单"""
    side = req.side
    if side not in ('BUY', 'SELL'):
        raise HTTPException(status_code=400, detail="side must be 'BUY' or 'SELL'")

    with get_db() as conn:
        c = conn.cursor()

        # 查询并校验交易
        c.execute('SELECT * FROM transactions WHERE id = ?', (req.transaction_id,))
        row = c.fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Transaction not found")
        if row["account_id"] != account_id:
            raise HTTPException(status_code=404, detail="Transaction not found in this account")
        if row["trans_type"] != side:
            raise HTTPException(status_code=400, detail=f"Transaction type {row['trans_type']} does not match requested side {side}")

        is_ipo_sell = (
            side == 'SELL' and int(row["id"]) in _find_ipo_sell_tx_ids(conn, account_id, [row])
        )
        if is_excluded_from_t_trading(row["ts_code"], row["name"], row["remarks"]) or is_ipo_sell:
            return {
                "status": "success",
                "imported": False,
                "skipped": True,
                "data": None,
            }

        result = c.execute('''
            INSERT INTO t_trading_items
                (account_id, transaction_id, ts_code, name, buy_price, buy_quantity, buy_date, trade_side)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, transaction_id, trade_side) DO UPDATE SET removed_at = NULL
                WHERE t_trading_items.removed_at IS NOT NULL
        ''', (account_id, row["id"], row["ts_code"], row["name"],
              abs(row["price"]), abs(row["amount"]), row["date"], side))

        conn.commit()

        # 查询插入或已存在的条目
        c.execute('SELECT * FROM t_trading_items WHERE account_id = ? AND transaction_id = ? AND trade_side = ?',
                  (account_id, req.transaction_id, side))
        item = c.fetchone()

    return {
        "status": "success",
        "imported": result.rowcount > 0,
        "data": {
            "id": item["id"],
            "ts_code": item["ts_code"],
            "name": item["name"],
            "trade_side": item["trade_side"],
            "base_price": item["buy_price"],
            "base_quantity": item["buy_quantity"],
            "base_date": item["buy_date"],
        }
    }


# ── DELETE: 软删除单条 ──

@router.delete("/t-trading/{item_id}")
def delete_t_trading_item(item_id: int):
    """软删除做T观察清单条目（设 removed_at，不物理删除）"""
    with get_db() as conn:
        c = conn.cursor()

        c.execute('SELECT id FROM t_trading_items WHERE id = ?', (item_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail="T-trading item not found")

        removed_at = sh_timestamp_str()
        c.execute('UPDATE t_trading_items SET removed_at = ? WHERE id = ?',
                  (removed_at, item_id))
        conn.commit()

    return {"status": "success", "message": "Item removed from T-trading list"}


# ── DELETE: 清空账户做T记录（支持按 side 清空）──

@router.delete("/t-trading/{account_id}/clear")
def clear_t_trading_items(account_id: str, side: Optional[str] = Query(None)):
    """物理清空该账户做T记录。传 side=BUY|SELL 只清对应侧；不传则清空全部。"""
    # 严格校验 side 参数：非法值返回 400，仅 None 时清空全部
    if side is not None and side not in ('BUY', 'SELL'):
        raise HTTPException(status_code=400, detail="side must be 'BUY' or 'SELL'")

    with get_db() as conn:
        c = conn.cursor()
        if side is not None:
            c.execute('DELETE FROM t_trading_items WHERE account_id = ? AND trade_side = ?',
                      (account_id, side))
        else:
            c.execute('DELETE FROM t_trading_items WHERE account_id = ?', (account_id,))
        deleted = c.rowcount
        conn.commit()

    return {
        "status": "success",
        "deleted": deleted,
        "message": f"已清空 {deleted} 条做T记录"
    }
