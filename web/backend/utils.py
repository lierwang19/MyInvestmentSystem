# -*- coding: utf-8 -*-
"""
Common utility functions shared across backend modules.
Consolidates duplicate code patterns found in multiple API files.
"""

import os
import math
import numpy as np

# ── Project paths ──
from web.backend.config import PROJECT_ROOT


def normalize_code(code: str) -> str:
    """
    Normalize stock code to tushare format (e.g., 000001.SZ, 600519.SH,
    00700.HK, 920002.BJ).
    Handles raw 6-digit codes, 5-digit HK codes and already-suffixed codes.
    """
    code = str(code).strip().upper()
    if "." in code:
        base, _, suffix = code.partition(".")
        # 港股数字部分统一 5 位补零："700.HK" -> "00700.HK"
        if suffix == "HK" and base.isdigit():
            return f"{base.zfill(5)}.HK"
        return code
    if not code.isdigit():
        return code
    # 5 位纯数字（如 "00700"、"83690"）识别为港股
    if len(code) == 5:
        return f"{code}.HK"
    code = code.zfill(6)
    # 北交所新代码段 92xxxx
    if code.startswith("92"):
        return f"{code}.BJ"
    if code.startswith("6"):
        return f"{code}.SH"
    if code.startswith("400"):
        return f"{code}.NQ"
    if code.startswith("8") or code.startswith("4"):
        return f"{code}.BJ"
    return f"{code}.SZ"


def is_iso_date(value) -> bool:
    """严格校验补零的 YYYY-MM-DD；库内按字符串比较/排序日期，'2026-2-1' 这类必须拒绝。"""
    from datetime import datetime
    if not isinstance(value, str):
        return False
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d") == value
    except ValueError:
        return False


from decimal import Decimal, InvalidOperation
from typing import Optional, Tuple


def valid_float(val, default=0.0) -> float:
    """Ensure value is a valid finite float for JSON serialization (no bool/NaN/Inf/Overflow)."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (np.bool_,)):
        return default
    try:
        f = float(val)
    except (ValueError, TypeError, OverflowError):
        return default
    if not math.isfinite(f):
        return default
    return f


def calc_roe_ttm(pb, pe_ttm, *, round_digits: Optional[int] = 4) -> Optional[float]:
    """
    Compute derived ROE_TTM (%) = PB / PE_TTM * 100 with strict finite-value & overflow guards.
    Uses Decimal arithmetic to prevent binary floating-point drift on boundary thresholds.
    Pass round_digits=None when performing threshold comparisons (e.g. >= 10.0%) so 9.99999%
    is never prematurely rounded up to 10.0%; default round_digits=4 for API display.
    """
    if pb is None or pe_ttm is None:
        return None
    if isinstance(pb, (bool, np.bool_)) or isinstance(pe_ttm, (bool, np.bool_)):
        return None
    try:
        pb_f = float(pb)
        pe_f = float(pe_ttm)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (math.isfinite(pb_f) and math.isfinite(pe_f)):
        return None
    if pb_f <= 0.0 or pe_f <= 0.0:
        return None
    try:
        pb_d = pb if isinstance(pb, Decimal) else Decimal(str(pb).strip() if isinstance(pb, str) else str(pb_f))
        pe_d = pe_ttm if isinstance(pe_ttm, Decimal) else Decimal(str(pe_ttm).strip() if isinstance(pe_ttm, str) else str(pe_f))
        if not (pb_d.is_finite() and pe_d.is_finite()) or pb_d <= 0 or pe_d <= 0:
            return None
        roe_d = (pb_d / pe_d) * Decimal("100")
        roe = float(roe_d)
    except (InvalidOperation, ZeroDivisionError, ValueError, OverflowError):
        return None
    if not math.isfinite(roe):
        return None
    if round_digits is None:
        return roe
    return round(roe, round_digits)


def dict_factory(cursor, row) -> dict:
    """SQLite row factory that returns dict instead of tuple."""
    d = {}
    for idx, col in enumerate(cursor.description):
        d[col[0]] = row[idx]
    return d


def to_cents(val) -> int:
    """单笔金额统一量化为整数分（与 Python round(x, 2) 同口径），杜绝浮点累加与汇总漂移。"""
    if val is None:
        return 0
    return int(round(round(float(val), 2) * 100))


def from_cents(cents: int) -> float:
    """将整数分还原为两位小数元。"""
    return round(int(cents) / 100.0, 2)


def tx_cash_cents(trans_type: str, total_amt, fee=0.0, stamp_tax=0.0) -> int:
    """单笔交易对账户现金的净影响（单位：整数分）。
    全系统现金基线、重放、删改、整仓删除、归档与资产历史共用同一逐笔分级量化口径。
    """
    tot = float(total_amt or 0.0)
    f = float(fee or 0.0)
    st = float(stamp_tax or 0.0)
    if trans_type == "BUY":
        return -to_cents(tot + f + st)
    if trans_type == "SELL":
        return to_cents(tot - f - st)
    if trans_type == "RIGHTS":
        return -to_cents(tot + f + st)
    if trans_type == "DIVIDEND":
        return to_cents(tot)
    if trans_type == "DIVIDEND_TAX":
        return -to_cents(tot)
    return 0


def invested_cost_after_sell(invested_cost: float, pre_qty: int, remaining_qty: int) -> float:
    """卖出减仓后按剩余股数比例缩减移动平均投入成本（保留 3 位小数，全系统统一口径）。"""
    if pre_qty <= 0 or remaining_qty <= 0:
        return 0.0
    return round(float(invested_cost) * int(remaining_qty) / int(pre_qty), 3)


def transfer_out_cost_split(invested_cost: float, pre_qty: int, out_qty: int) -> Tuple[float, float, int]:
    """股份转出时按转出股数比例拆分剥离成本，返回 (removed_cost, remaining_cost, removed_cents)。"""
    if pre_qty <= 0 or out_qty <= 0:
        return (0.0, round(float(invested_cost), 3), 0)
    eff_out = min(int(out_qty), int(pre_qty))
    removed_cost = round(float(invested_cost) * eff_out / int(pre_qty), 3)
    remaining_cost = 0.0 if eff_out >= int(pre_qty) else round(float(invested_cost) - removed_cost, 3)
    return (removed_cost, remaining_cost, to_cents(removed_cost))


def table_columns(cursor, table_name: str) -> set:
    """返回指定表当前已存在的列名集合（兼容旧版未迁移库与轻量内存测试库）。"""
    return {r[1] for r in cursor.execute(f"PRAGMA table_info({table_name})").fetchall()}


import re as _re
_FORMAL_BOND_RE = _re.compile(r"^(?:(?:110|111|113|118)[0-9]{3}\.SH|(?:123|127|128)[0-9]{3}\.SZ)$")
SHARE_BASIS_RE = _re.compile(
    r"(?:\[SHARES:([0-9]+(?:,[0-9]{3})*)\]|(?:持股基数|登记股数|派息股数)\s*[:：=]?\s*([0-9]+(?:,[0-9]{3})*))(?![0-9.]|,[0-9])",
    _re.IGNORECASE,
)


class LedgerConflictError(ValueError):
    """账本基线、归属证据或已修订成交的身份冲突（HTTP 端点统一映射为 409；继承 ValueError 兼容直接单测）。"""


class AccountNotFoundError(ValueError):
    """指定账户不存在（HTTP 端点统一映射为 404；继承 ValueError 兼容直接单测）。"""


def is_non_security_cash_code(ts_code: str) -> bool:
    """无交易所后缀的非证券现金产品代码（如 A40006 现金宝）：仅记现金分红，不生成证券清仓归档。"""
    s = str(ts_code or "").strip()
    return bool(s) and "." not in s


def is_formal_bond_code(ts_code: str) -> bool:
    """判断是否为标准 6 位数字正式可转债代码（非认购临时代码）。手工录入与流水导入共用统一口径。"""
    return bool(_FORMAL_BOND_RE.fullmatch(str(ts_code or "").strip().upper()))


def canonical_tx_orig_sig(
    date: str,
    ts_code: str,
    trans_type: str,
    amount,
    price,
    total_amt,
    fee=0.0,
    stamp_tax=0.0,
) -> str:
    """生成交易首次落库时的不可变规范化成交签名（用于修订后重导原文件时的唯一身份识别）。"""
    amt_i = int(amount or 0)
    norm_amt = amt_i if trans_type == "SPLIT" else abs(amt_i)
    return (
        f"{str(date or '')[:10]}|{str(ts_code or '').strip().upper()}|{trans_type}|"
        f"{norm_amt}|{round(float(price or 0.0), 4):.4f}|"
        f"{to_cents(total_amt)}|{to_cents(fee)}|{to_cents(stamp_tax)}"
    )


def resolve_effective_share_basis(col_share_basis, remarks) -> tuple:
    """统一解析分红/红利税的有效持股基数，返回 (effective_sb: Optional[int], has_conflict: bool)。

    规则（CSV 去重、截图预览/去重、权益归属重放三处完全统一）：
    1. 列值 col_share_basis 仅正整数（>0）有效；NULL、0 或负数一律视为未知（绝不对负数取 abs）；
    2. 备注中的显式基数标注（[SHARES:N] / 持股基数 N 等）提取正整数集合；
    3. 若备注内含多个不同正整数，或列值与备注均有效但数值不等，返回 (None, True) 标记证据冲突，交人工核对；
    4. 否则返回唯一有效正整数或 (None, False)。
    """
    col_sb = None
    if col_share_basis is not None and not isinstance(col_share_basis, bool):
        try:
            v = int(col_share_basis)
            if v > 0:
                col_sb = v
        except (TypeError, ValueError):
            col_sb = None

    rmk_vals = set()
    rmk = str(remarks or "")
    if rmk:
        for pair in SHARE_BASIS_RE.findall(rmk):
            raw = (pair[0] or pair[1] or "").replace(",", "")
            if raw:
                try:
                    rv = int(raw)
                    if rv > 0:
                        rmk_vals.add(rv)
                except ValueError:
                    pass

    if len(rmk_vals) > 1:
        return None, True
    rmk_sb = next(iter(rmk_vals)) if rmk_vals else None

    if col_sb is not None and rmk_sb is not None:
        if col_sb != rmk_sb:
            return None, True
        return col_sb, False
    if col_sb is not None:
        return col_sb, False
    if rmk_sb is not None:
        return rmk_sb, False
    return None, False
