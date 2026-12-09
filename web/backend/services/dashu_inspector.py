# -*- coding: utf-8 -*-
"""
Dashu Investment 4-Step Account Inspection Service (Read-Only).
==============================================================
Provides deterministic, audit-friendly portfolio inspection aligned with:
  1. Canonical Aggregate Market PB (with freshness validation) -> dynamic total position ceiling
  2. Staged Halving Sells (from saved dashu_v1.yaml thresholds + executed tier dedup)
     & Overweight L1 Industry Alerts (> max_industry_pct)
  3. Dip-Buying Additions (from saved dashu_v1.yaml batch drops) guarded by
     ROE_TTM >= min_roe_add & 0 < PE < 25, deducting from shared remaining cash & industry cap
     (low-ROE / loss-making / unverified-PE holdings are isolated into frozen_holdings)
  4. New / Underweight L1 Industry Candidates guarded by ROE_TTM >= min_roe_buy
     (fallback min_roe_add if scarce), entry PB/PE & no-chase rules, using remaining shared cash.

Strictly read-only on market.db and user_data.db.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import statistics
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from web.backend.config import PROJECT_ROOT
from web.backend.database import get_db, get_db_readonly
from web.backend.services.fx_rates import to_cny_factor
from web.backend.time_utils import sh_timestamp_str
from web.backend.utils import calc_roe_ttm, is_iso_date, table_columns

logger = logging.getLogger(__name__)
_DEFAULT_GET_DB = get_db


def _open_user_db_ro():
    """严格只读打开 user_data.db（零 WAL pragma / 零写入）；仅当测试 monkeypatch get_db 时走 patch。"""
    if get_db is not _DEFAULT_GET_DB:
        return get_db()
    return get_db_readonly()

_DEFAULT_BROKER_RATES: Dict[str, float] = {
    "commission_rate": 0.0003,
    "min_commission": 5.0,
    "stamp_tax_rate": 0.001,
    "transfer_fee_rate": 0.00002,
}

_SELL_TIER_TAG_RE = re.compile(r"\[SELL_TIER:([0-9]+(?:\.[0-9]+)?)\]", re.IGNORECASE)

_DEFAULT_DASHU_CONFIG: Dict[str, Any] = {
    "buy_rules": {
        "entry": {"max_pb": 2.0, "max_pe": 20.0, "market_pb_halt": 2.5},
        "batch": {"high_pb_threshold": 1.5, "high_pb_drop_pct": 20.0, "low_pb_drop_pct": 10.0},
        "position_limits": {"max_industry_pct": 5.0, "max_total_position_pct": 90.0},
    },
    "sell_rules": {
        "method": "from_1y_low",
        "from_1y_low": {
            "thresholds": [
                {"rise_pct": 100.0, "sell_ratio": 0.5},
                {"rise_pct": 200.0, "sell_ratio": 0.5},
                {"rise_pct": 400.0, "sell_ratio": 0.5},
            ],
        },
        "from_buy_pb": {
            "thresholds": [
                {"buy_pb_max": 1.0, "rise_pct": 100.0, "sell_ratio": 0.5},
                {"buy_pb_max": 1.5, "rise_pct": 75.0, "sell_ratio": 0.5},
                {"buy_pb_max": 2.0, "rise_pct": 50.0, "sell_ratio": 0.5},
            ],
        },
    },
    "other_rules": {
        "no_stop_loss": True,
        "no_chase_rise": True,
        "max_chase_rise_pct": 50.0,
    },
}


def _load_dashu_strategy_config() -> Dict[str, Any]:
    """Load saved config/strategies/dashu_v1.yaml (read-only) with safe defaults."""
    cfg_path = Path(PROJECT_ROOT) / "config" / "strategies" / "dashu_v1.yaml"
    try:
        if cfg_path.is_file():
            with open(cfg_path, "r", encoding="utf-8") as f:
                loaded = yaml.safe_load(f) or {}
            if isinstance(loaded, dict):
                return loaded
    except Exception as exc:
        logger.warning("dashu_inspector: failed to load %s: %s", cfg_path, exc)
    return _DEFAULT_DASHU_CONFIG


def _get_latest_market_pb() -> Dict[str, Any]:
    """
    Reuse canonical whole-market PB + freshness validation from market._get_current_aggregate()
    (checks trade_date, financial/corporate_actions/capital receipts, and publication_signature).
    """
    try:
        from web.backend.api.market import _get_current_aggregate

        agg = _get_current_aggregate()
        if isinstance(agg, dict):
            pb = agg.get("pb")
            pb_valid = pb is not None and math.isfinite(float(pb)) and float(pb) > 0
            stale = bool(agg.get("stale", True)) or not bool(agg.get("signal_usable", False))
            warnings = list(agg.get("warnings") or [])
            return {
                "market_pb": round(float(pb), 4) if pb_valid else None,
                "trade_date": agg.get("trade_date"),
                "expected_trade_date": agg.get("expected_trade_date"),
                "stale": stale or (not pb_valid),
                "warnings": warnings,
                "source": "market_aggregate_current",
            }
    except Exception as exc:
        logger.warning("dashu_inspector: _get_current_aggregate failed: %s", exc)

    return {
        "market_pb": None,
        "trade_date": None,
        "expected_trade_date": None,
        "stale": True,
        "warnings": ["无法获取有效全市场整体 PB，暂不生成新增买入额度"],
        "source": "unavailable",
    }


def calc_dashu_target_position(
    market_pb: Optional[float],
    max_total_pos_pct: float = 90.0,
    market_pb_halt: float = 2.5,
) -> Optional[float]:
    """
    Qi Dongping Plan 3 (Mean PB=market_pb_halt, default 2.5, Floor PB=1.3):
      PB >= market_pb_halt -> 0%
      Linear slope: 7.5% per 0.1 PB drop below market_pb_halt, capped at max_total_pos_pct.
    """
    if market_pb is None or not math.isfinite(market_pb) or market_pb <= 0:
        return None
    if market_pb >= market_pb_halt:
        return 0.0
    raw_pct = (market_pb_halt - market_pb) * 75.0
    return round(max(0.0, min(float(max_total_pos_pct), raw_pct)), 1)


def _parse_explicit_sell_tier_with_mode(remarks: str) -> Tuple[Optional[float], Optional[str]]:
    """解析卖出备注中的显式档位百分比及其明确归属模式（from_1y_low / from_buy_pb）。

    无模式归属的裸 '+100%' 备注返回 (val, None)，不可跨模式静默抑制卖出提醒。
    """
    text = str(remarks or "")
    m = _SELL_TIER_TAG_RE.search(text)
    if not m:
        return None, None
    try:
        val = float(m.group(1))
        if not (math.isfinite(val) and val > 0):
            return None, None
    except ValueError:
        return None, None
    low_markers = ("from_1y_low", "1年低点", "一年低点", "距低点", "低点")
    pb_markers = ("from_buy_pb", "首买pb", "买入pb", "pb≤", "pb<=", "相对成本", "成本")
    lower_text = text.lower()
    is_low = any(tok in lower_text for tok in low_markers)
    is_pb = any(tok in lower_text for tok in pb_markers)
    if is_low and not is_pb:
        return val, "from_1y_low"
    if is_pb and not is_low:
        return val, "from_buy_pb"
    return val, None


def _parse_explicit_sell_tier(remarks: str) -> Optional[float]:
    val, _ = _parse_explicit_sell_tier_with_mode(remarks)
    return val


def _get_account_broker_rates(account_id: str) -> Dict[str, float]:
    """读取账户关联券商的真实费率（与 transactions.py 完全一致）。"""
    rates = dict(_DEFAULT_BROKER_RATES)
    try:
        with _open_user_db_ro() as conn:
            if conn is None:
                return rates
            row = conn.execute(
                """
                SELECT b.commission_rate, b.min_commission, b.stamp_tax_rate, b.transfer_fee_rate
                FROM accounts a
                LEFT JOIN brokers b ON a.broker_id = b.id
                WHERE a.id = ?
                """,
                (account_id,),
            ).fetchone()
            if row and row[0] is not None:
                rates["commission_rate"] = float(row[0])
                rates["min_commission"] = float(row[1]) if row[1] is not None else rates["min_commission"]
                rates["stamp_tax_rate"] = float(row[2]) if row[2] is not None else rates["stamp_tax_rate"]
                if len(row) > 3 and row[3] is not None:
                    rates["transfer_fee_rate"] = float(row[3])
    except Exception:
        pass
    return rates


def _is_fee_exempt(ts_code: str) -> bool:
    from web.backend.api.transactions import _is_exempt_stamp_and_transfer
    return _is_exempt_stamp_and_transfer(ts_code)


def _calc_buy_cost_cny(
    shares: int,
    price: float,
    ts_code: str,
    broker_rates: Optional[Dict[str, float]] = None,
) -> Tuple[float, float, float]:
    """计算买入含费总支出（CNY）、净证券市值（CNY）与预估费用（CNY）。"""
    if shares <= 0 or not (math.isfinite(price) and price > 0):
        return 0.0, 0.0, 0.0
    rates = broker_rates or _DEFAULT_BROKER_RATES
    fx = to_cny_factor(str(ts_code or ""))
    net_mv_cny = round(shares * price * fx, 2)
    is_hk = str(ts_code or "").strip().upper().endswith(".HK")
    exempt = _is_fee_exempt(ts_code)
    transfer_fee = 0.0 if (is_hk or exempt) else net_mv_cny * float(rates["transfer_fee_rate"])
    commission = max(net_mv_cny * float(rates["commission_rate"]), float(rates["min_commission"]))
    fee_cny = round(commission + transfer_fee, 2)
    total_outlay_cny = round(net_mv_cny + fee_cny, 2)
    return total_outlay_cny, net_mv_cny, fee_cny


def _calc_sell_net_cny(
    shares: int,
    price: float,
    ts_code: str,
    broker_rates: Optional[Dict[str, float]] = None,
) -> Tuple[float, float, float]:
    """计算卖出净回笼资金（CNY）、毛市值（CNY）与税费（CNY）。"""
    if shares <= 0 or not (math.isfinite(price) and price > 0):
        return 0.0, 0.0, 0.0
    rates = broker_rates or _DEFAULT_BROKER_RATES
    fx = to_cny_factor(str(ts_code or ""))
    gross_mv_cny = round(shares * price * fx, 2)
    is_hk = str(ts_code or "").strip().upper().endswith(".HK")
    exempt = _is_fee_exempt(ts_code)
    # 与 transactions.py:833-841 保持逐分一致：先分别量化佣金+过户费与印花税，再相加
    transfer_fee = 0.0 if (is_hk or exempt) else gross_mv_cny * float(rates["transfer_fee_rate"])
    commission = max(gross_mv_cny * float(rates["commission_rate"]), float(rates["min_commission"]))
    fee_cny = round(commission + transfer_fee, 2)
    stamp_tax_cny = round(0.0 if exempt else gross_mv_cny * float(rates["stamp_tax_rate"]), 2)
    fees_cny = round(fee_cny + stamp_tax_cny, 2)
    net_proceeds_cny = max(0.0, round(gross_mv_cny - fees_cny, 2))
    return net_proceeds_cny, gross_mv_cny, fees_cny


def _suggest_lots_cny(
    cash_budget_cny: float,
    ind_room_cny: float,
    price: float,
    ts_code: str = "",
    broker_rates: Optional[Dict[str, float]] = None,
) -> Tuple[int, float, float, float]:
    """按人民币含费总支出 ≤ cash_budget_cny 且 净证券市值 ≤ ind_room_cny 选最大整百手数。"""
    if not (
        math.isfinite(cash_budget_cny)
        and math.isfinite(ind_room_cny)
        and math.isfinite(price)
        and cash_budget_cny > 0
        and ind_room_cny > 0
        and price > 0
    ):
        return 0, 0.0, 0.0, 0.0
    fx = to_cny_factor(str(ts_code or ""))
    lot_mv_cny = price * fx * 100.0
    if not math.isfinite(lot_mv_cny) or lot_mv_cny <= 0:
        return 0, 0.0, 0.0, 0.0
    max_lots = int(min(cash_budget_cny, ind_room_cny) // lot_mv_cny)
    for lots in range(max_lots, 0, -1):
        outlay_cny, net_mv_cny, fee_cny = _calc_buy_cost_cny(lots * 100, price, ts_code, broker_rates)
        if outlay_cny <= cash_budget_cny + 1e-9 and net_mv_cny <= ind_room_cny + 1e-9:
            return lots, outlay_cny, net_mv_cny, fee_cny
    return 0, 0.0, 0.0, 0.0


def _suggest_lots(
    budget: float,
    price: float,
    *,
    ts_code: str = "",
    broker_rates: Optional[Dict[str, float]] = None,
) -> int:
    """兼容单预算入口：严格按账户券商佣金/最低佣金/过户费与港币汇率检验手数。"""
    lots, _, _, _ = _suggest_lots_cny(budget, budget, price, ts_code=ts_code, broker_rates=broker_rates)
    return lots


def _lookup_historical_sell_1y_lows(
    sell_queries: List[Tuple[str, str]],
) -> Dict[Tuple[str, str], Optional[float]]:
    """只读查询每笔历史卖出当日的同基准近 1 年最低价；若窗口内存在除权事件或无行情则返回 None（无法确认）。"""
    if not sell_queries:
        return {}
    unique_pairs = list(dict.fromkeys((c, d) for c, d in sell_queries if c and is_iso_date(d)))
    if not unique_pairs:
        return {}
    result: Dict[Tuple[str, str], Optional[float]] = {pair: None for pair in unique_pairs}
    try:
        from web.backend.database import get_market_db

        with get_market_db() as mconn:
            if mconn is None:
                return result
            tables = {
                r[0]
                for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            price_table = (
                "market_raw_daily"
                if "market_raw_daily" in tables
                else ("daily_price" if "daily_price" in tables else None)
            )
            if not price_table:
                return result
            has_gbbq = "records" in tables

            for code, sell_date in unique_pairs:
                win_start = (
                    datetime.strptime(sell_date, "%Y-%m-%d") - timedelta(days=365)
                ).strftime("%Y-%m-%d")
                if has_gbbq:
                    ca_hit = mconn.execute(
                        "SELECT 1 FROM records WHERE source='gbbq' AND ts_code=? "
                        "AND effective_date > ? AND effective_date <= ? LIMIT 1",
                        (code, win_start, sell_date),
                    ).fetchone()
                    if ca_hit is not None:
                        # 窗口内存在除权/送转，原始卖出价与未复权低点基准不一致，标为无法确认
                        result[(code, sell_date)] = None
                        continue
                row = mconn.execute(
                    f"SELECT MIN(low) FROM {price_table} "
                    f"WHERE ts_code = ? AND trade_date >= ? AND trade_date <= ? AND low > 0",
                    (code, win_start, sell_date),
                ).fetchone()
                if row and row[0] is not None:
                    lf = float(row[0])
                    if math.isfinite(lf) and lf > 0:
                        result[(code, sell_date)] = lf
    except Exception as exc:
        logger.warning("dashu_inspector: _lookup_historical_sell_1y_lows failed: %s", exc)
    return result


def _get_holding_trade_history(
    account_id: str,
    *,
    strategy_id: str = "dashu_v1",
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """
    只读重放账户交易流水以对齐 transactions.py 持仓周期口径：
    - 完整支持底仓基线 (stock_cost_baselines)、BUY / SELL / SPLIT(带符号拆合股) / RIGHTS / BONUS /
      TRANSFER_IN / TRANSFER_OUT / MERGE_IN(含 inherited_cost) / MERGE_OUT；
    - 持仓归零（含 SELL / 负 SPLIT / MERGE_OUT）时统一清空周期字段（last_buy_price/date、cycle_sells、cycle_cost）；
    - 送转/合股后将历史买入参考价换算到当前股本基准；
    - 严格按账户 + 策略 + 周期 + 卖出模式关联已执行策略决策，读取 sell_threshold_pct 与 sell_method。
    """
    last_buy: Dict[str, Dict[str, Any]] = {}
    cycle_sells_out: Dict[str, List[Dict[str, Any]]] = {}
    baselines_by_code: Dict[str, Tuple[float, float]] = {}

    with _open_user_db_ro() as conn:
        if conn is None:
            return last_buy, cycle_sells_out
        for r in conn.execute(
            """
            SELECT ts_code, buy_pb, cost_price
            FROM holdings
            WHERE account_id = ? AND quantity > 0
            """,
            (account_id,),
        ).fetchall():
            last_buy[str(r["ts_code"])] = {
                "buy_pb": r["buy_pb"],
                "cost_price": r["cost_price"],
                "last_buy_price": None,
                "last_buy_price_cny": None,
                "last_buy_date": None,
                "cycle_start_date": None,
                "executed_decisions": [],
                "executed_decision_tiers": [],
            }

        if not last_buy:
            return last_buy, cycle_sells_out

        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_cost_baselines'"
            ).fetchone():
                for br in conn.execute(
                    "SELECT ts_code, baseline_qty, baseline_cost FROM stock_cost_baselines WHERE account_id = ?",
                    (account_id,),
                ).fetchall():
                    bcode = str(br["ts_code"])
                    if bcode in last_buy:
                        baselines_by_code[bcode] = (
                            float(br["baseline_qty"] or 0.0),
                            float(br["baseline_cost"] or 0.0),
                        )
        except Exception:
            pass

        tx_cols = table_columns(conn.cursor(), "transactions")
        sel_cols = ["id", "ts_code", "trans_type", "price", "amount", "date"]
        for opt in (
            "total_amt", "fee", "stamp_tax", "remarks", "price_currency",
            "fx_rate", "inherited_cost", "is_unbooked", "source_seq", "share_basis",
        ):
            if opt in tx_cols:
                sel_cols.append(opt)
        order_expr = "date ASC, COALESCE(source_seq, id) ASC, id ASC" if "source_seq" in tx_cols else "date ASC, id ASC"
        tx_rows = conn.execute(
            f"""
            SELECT {', '.join(sel_cols)}
            FROM transactions
            WHERE account_id = ?
            ORDER BY {order_expr}
            """,
            (account_id,),
        ).fetchall()

        executed_decisions_by_code: Dict[str, List[Dict[str, Any]]] = {}
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_decisions'"
            ).fetchone():
                sd_cols = table_columns(conn.cursor(), "strategy_decisions")
                strat_filter = "AND sd.strategy_id = ?" if "strategy_id" in sd_cols else "AND sr.strategy_id = ?"
                run_date_expr = "COALESCE(sd.run_date, sr.run_date)" if "run_date" in sd_cols else "sr.run_date"
                if "account_id" in sd_cols:
                    acc_filter = "AND (sd.account_id = ? OR (sd.account_id IS NULL AND sr.account_id = ?))"
                    q_params: list = [account_id, account_id]
                else:
                    acc_filter = "AND sr.account_id = ?"
                    q_params = [account_id]
                q_params.append(strategy_id)
                drows = conn.execute(
                    f"""
                    SELECT sd.ts_code, sd.reason_code, sd.explain_json, {run_date_expr} AS run_date
                    FROM strategy_decisions sd
                    LEFT JOIN strategy_runs sr ON sd.run_id = sr.id
                    WHERE sd.action = 'SELL' AND sd.status = 'executed'
                      {acc_filter}
                      {strat_filter}
                    """,
                    tuple(q_params),
                ).fetchall()
                for dr in drows:
                    executed_decisions_by_code.setdefault(str(dr["ts_code"]), []).append(dict(dr))
        except Exception:
            pass

    from web.backend.api.transactions import _classify_post_rebuy_equity

    running_qty: Dict[str, float] = {}
    running_cost_cny: Dict[str, float] = {}
    cycle_sells: Dict[str, List[Dict[str, Any]]] = {}
    has_closed_cycle_map: Dict[str, bool] = {}
    last_closed_date_map: Dict[str, Optional[str]] = {}
    last_closed_pre_clear_qty_map: Dict[str, int] = {}
    cur_rebuy_date_map: Dict[str, Optional[str]] = {}
    cur_had_sell_map: Dict[str, bool] = {}
    closed_cycle_qtys_map: Dict[str, set] = {}
    cur_cycle_qtys_map: Dict[str, set] = {}
    closed_sell_qtys_map: Dict[str, set] = {}
    cur_sell_qtys_map: Dict[str, set] = {}
    cur_sold_total_map: Dict[str, int] = {}

    for code, (bqty, bcost) in baselines_by_code.items():
        if bqty > 0:
            running_qty[code] = bqty
            running_cost_cny[code] = max(0.0, bcost)
            cur_cycle_qtys_map[code] = {int(round(bqty))}

    def _reset_cycle(code: str, clear_date: Optional[str] = None, pre_clear_qty: int = 0) -> None:
        if clear_date is not None:
            has_closed_cycle_map[code] = True
            last_closed_date_map[code] = clear_date
            if pre_clear_qty > 0:
                last_closed_pre_clear_qty_map[code] = pre_clear_qty
                closed_cycle_qtys_map.setdefault(code, set()).add(pre_clear_qty)
            closed_cycle_qtys_map.setdefault(code, set()).update(cur_cycle_qtys_map.get(code, set()))
            closed_sell_qtys_map.setdefault(code, set()).update(cur_sell_qtys_map.get(code, set()))
        cur_cycle_qtys_map[code] = set()
        cur_sell_qtys_map[code] = set()
        cur_sold_total_map[code] = 0
        cur_had_sell_map[code] = False
        cur_rebuy_date_map[code] = None
        running_qty[code] = 0.0
        running_cost_cny[code] = 0.0
        cycle_sells[code] = []
        last_buy[code]["last_buy_price"] = None
        last_buy[code]["last_buy_price_cny"] = None
        last_buy[code]["last_buy_date"] = None
        last_buy[code]["cycle_start_date"] = None
        last_buy[code]["same_day_reopened_date"] = None

    last_clear_date: Dict[str, Optional[str]] = {}

    for r in tx_rows:
        code = str(r["ts_code"])
        if code not in last_buy:
            continue
        rdict = dict(r)
        if rdict.get("is_unbooked"):
            continue
        ttype = str(rdict.get("trans_type") or "").upper()
        raw_amount = float(rdict.get("amount") or 0.0)
        qty = abs(raw_amount)
        price = float(rdict.get("price") or 0.0)
        dstr = str(rdict.get("date") or "")[:10]
        remarks = str(rdict.get("remarks") or "")
        tx_sb = rdict.get("share_basis")

        p_ccy = str(rdict.get("price_currency") or "").strip().upper()
        fx_raw = rdict.get("fx_rate")
        if fx_raw is not None and math.isfinite(float(fx_raw)) and float(fx_raw) > 0:
            fx_tx = float(fx_raw)
        elif p_ccy == "CNY":
            fx_tx = 1.0
        else:
            fx_tx = to_cny_factor(code)

        total_amt = float(rdict.get("total_amt") or 0.0)
        fee = float(rdict.get("fee") or 0.0)
        stamp_tax = float(rdict.get("stamp_tax") or 0.0)
        inherited_cost = float(rdict.get("inherited_cost") or 0.0)

        if ttype in ("BUY", "RIGHTS", "BONUS", "TRANSFER_IN", "MERGE_IN"):
            was_flat = running_qty.get(code, 0.0) <= 1e-6
            if was_flat:
                _reset_cycle(code)
                last_buy[code]["cycle_start_date"] = dstr
                if has_closed_cycle_map.get(code) and qty > 0 and dstr:
                    cur_rebuy_date_map[code] = dstr
                if dstr and last_clear_date.get(code) == dstr:
                    last_buy[code]["same_day_reopened_date"] = dstr
            running_qty[code] = running_qty.get(code, 0.0) + qty
            if running_qty[code] > 1e-6:
                cur_cycle_qtys_map.setdefault(code, set()).add(int(round(running_qty[code])))
            if ttype in ("BUY", "RIGHTS"):
                cost_add = (total_amt + fee + stamp_tax) if total_amt > 0 else (price * qty * fx_tx + fee + stamp_tax)
                cost_add += max(0.0, inherited_cost)
                running_cost_cny[code] = running_cost_cny.get(code, 0.0) + cost_add
            elif ttype == "MERGE_IN":
                # 优先采用账本持久化的 inherited_cost 作为合并承接成本
                if inherited_cost > 0:
                    cost_add = inherited_cost
                elif total_amt > 0:
                    cost_add = total_amt
                else:
                    cost_add = price * qty * fx_tx
                running_cost_cny[code] = running_cost_cny.get(code, 0.0) + cost_add
                if qty > 0 and cost_add > 0:
                    eff_cny = cost_add / qty
                    last_buy[code]["last_buy_price_cny"] = eff_cny
                    last_buy[code]["last_buy_price"] = eff_cny / fx_tx if fx_tx > 0 else eff_cny
                    last_buy[code]["last_buy_date"] = dstr
            elif ttype == "TRANSFER_IN":
                cost_add = total_amt if total_amt > 0 else (price * qty * fx_tx)
                running_cost_cny[code] = running_cost_cny.get(code, 0.0) + cost_add
            if ttype == "BUY" and price > 0:
                last_buy[code]["last_buy_price"] = price
                last_buy[code]["last_buy_price_cny"] = price * fx_tx
                last_buy[code]["last_buy_date"] = dstr
        elif ttype in ("DIVIDEND", "DIVIDEND_TAX"):
            cur_q_int = int(round(max(0.0, running_qty.get(code, 0.0))))
            target, _ = _classify_post_rebuy_equity(
                ttype,
                dstr,
                tx_sb,
                remarks,
                code,
                last_closed_date_map.get(code),
                last_closed_pre_clear_qty_map.get(code, 0),
                cur_rebuy_date_map.get(code),
                cur_q_int,
                cur_had_sell_map.get(code, False),
                closed_possible_qtys=closed_cycle_qtys_map.get(code),
                active_possible_qtys=cur_cycle_qtys_map.get(code),
                closed_sell_qtys=closed_sell_qtys_map.get(code),
                active_sell_qtys=cur_sell_qtys_map.get(code),
            )
            if target != "closed" and running_qty.get(code, 0.0) > 1e-6 and total_amt != 0:
                if ttype == "DIVIDEND":
                    running_cost_cny[code] = max(0.0, running_cost_cny.get(code, 0.0) - abs(total_amt))
                else:
                    running_cost_cny[code] = running_cost_cny.get(code, 0.0) + abs(total_amt)
        elif ttype == "SPLIT":
            old_qty = running_qty.get(code, 0.0)
            new_qty = old_qty + raw_amount
            if old_qty <= 1e-6 and raw_amount > 0:
                _reset_cycle(code)
                last_buy[code]["cycle_start_date"] = dstr
                if has_closed_cycle_map.get(code) and dstr:
                    cur_rebuy_date_map[code] = dstr
                if dstr and last_clear_date.get(code) == dstr:
                    last_buy[code]["same_day_reopened_date"] = dstr
                running_qty[code] = raw_amount
                cur_cycle_qtys_map.setdefault(code, set()).add(int(round(raw_amount)))
            elif new_qty <= 1e-6:
                _reset_cycle(code, clear_date=dstr or last_clear_date.get(code) or "", pre_clear_qty=int(round(max(0.0, old_qty))))
                last_clear_date[code] = dstr
            else:
                if old_qty > 1e-6:
                    split_ratio = new_qty / old_qty
                    if split_ratio > 0 and math.isfinite(split_ratio):
                        if last_buy[code]["last_buy_price"] is not None:
                            last_buy[code]["last_buy_price"] = last_buy[code]["last_buy_price"] / split_ratio
                        if last_buy[code]["last_buy_price_cny"] is not None:
                            last_buy[code]["last_buy_price_cny"] = last_buy[code]["last_buy_price_cny"] / split_ratio
                running_qty[code] = new_qty
                cur_cycle_qtys_map.setdefault(code, set()).add(int(round(new_qty)))
        elif ttype in ("SELL", "TRANSFER_OUT", "MERGE_OUT"):
            old_qty = running_qty.get(code, 0.0)
            new_qty = old_qty - qty
            if ttype == "SELL":
                cur_had_sell_map[code] = True
                sq_int = int(round(qty))
                if sq_int > 0:
                    cur_sell_qtys_map.setdefault(code, set()).add(sq_int)
                    cur_sold_total_map[code] = cur_sold_total_map.get(code, 0) + sq_int
                    cur_sell_qtys_map[code].add(cur_sold_total_map[code])
            if ttype == "MERGE_OUT" or new_qty <= 1e-6:
                _reset_cycle(code, clear_date=dstr or last_clear_date.get(code) or "", pre_clear_qty=int(round(max(0.0, old_qty))))
                last_clear_date[code] = dstr
            else:
                avg_cost_before = (
                    running_cost_cny.get(code, 0.0) / old_qty
                    if (old_qty > 1e-6 and running_cost_cny.get(code, 0.0) > 0)
                    else None
                )
                if ttype == "SELL":
                    net_proc = (total_amt - fee - stamp_tax) if total_amt > 0 else (price * qty * fx_tx - fee - stamp_tax)
                    running_cost_cny[code] = max(0.0, running_cost_cny.get(code, 0.0) - net_proc)
                    exp_tier, exp_mode = _parse_explicit_sell_tier_with_mode(remarks)
                    cycle_sells.setdefault(code, []).append({
                        "date": dstr,
                        "price": price,
                        "price_cny": price * fx_tx,
                        "amount": qty,
                        "remarks": remarks,
                        "cycle_avg_cost_cny": avg_cost_before,
                        "explicit_tier": exp_tier,
                        "explicit_tier_mode": exp_mode,
                    })
                else:
                    if old_qty > 1e-6:
                        running_cost_cny[code] = running_cost_cny.get(code, 0.0) * (new_qty / old_qty)
                running_qty[code] = new_qty
                cur_cycle_qtys_map.setdefault(code, set()).add(int(round(new_qty)))

    for code, decs in executed_decisions_by_code.items():
        if code not in last_buy:
            continue
        cstart = last_buy[code].get("cycle_start_date") or ""
        same_day_reopened = last_buy[code].get("same_day_reopened_date") or ""
        matched_decs: List[Dict[str, Any]] = []
        tiers_hit: List[float] = []
        for dr in decs:
            rdate = str(dr.get("run_date") or "")[:10]
            if cstart and rdate and rdate < cstart:
                continue
            try:
                exp = json.loads(dr.get("explain_json") or "{}")
            except Exception:
                exp = {}
            if not isinstance(exp, dict):
                exp = {}
            t_val = None
            for k in ("sell_threshold_pct", "triggered_tier", "rise_pct", "threshold_pct"):
                if exp.get(k) is not None:
                    t_val = exp.get(k)
                    break
            dec_method = str(exp.get("sell_method") or "").strip()
            # 同日清仓并重开新周期时，仅凭日级 run_date 无法证明该决策属于新周期，降级为待核实而非已确认执行
            if same_day_reopened and rdate == same_day_reopened:
                dec_method = ""
            tf: Optional[float] = None
            if t_val is not None and not isinstance(t_val, bool):
                try:
                    _f = float(t_val)
                    if math.isfinite(_f) and _f > 0:
                        tf = _f
                except (TypeError, ValueError, OverflowError):
                    tf = None
            if tf is not None:
                matched_decs.append({
                    "tier_pct": tf,
                    "sell_method": dec_method,
                    "run_date": rdate,
                })
                if dec_method:
                    tiers_hit.append(tf)
        last_buy[code]["executed_decisions"] = matched_decs
        last_buy[code]["executed_decision_tiers"] = tiers_hit

    for code, sells in cycle_sells.items():
        if sells:
            cycle_sells_out[code] = sells

    return last_buy, cycle_sells_out


def _verify_pool_candidates_canonical(
    pool_rows: List[Dict[str, Any]],
    decision_date: Optional[str],
) -> Tuple[bool, Dict[str, Dict[str, Any]], set]:
    """正式估值模式下，对优选池候选按决策日重验交易状态、当日价格与 input_signature。

    Fail-closed 原则：只要配置声明启用 canonical_valuation，即使缺少 market.db、缺表、
    缺决策日或验签抛错，也必须返回 canonical_active=True 与空验签表，让候选转入待核实，
    绝不静默降级读取 stock_pool 缓存的旧 PB/PE/分数。
    """
    try:
        from web.backend.services import production_market, valuation_data
        from web.backend.database import get_market_db
        pol = production_market.policy()
        canonical_enabled = bool(pol.get("enabled") and pol.get("canonical_valuation"))
    except Exception as exc:
        logger.warning("dashu_inspector: failed to read production_market policy: %s", exc)
        # 无法确认是否关闭正式模式时保守按正式模式拦截，避免静默使用旧池
        return True, {}, set()

    if not canonical_enabled:
        return False, {}, set()

    if not decision_date or not is_iso_date(decision_date) or not pool_rows:
        return True, {}, set()

    try:
        codes = [
            str(r.get("ts_code") or "")
            for r in pool_rows
            if r.get("ts_code") and production_market.ordinary(str(r.get("ts_code")))
        ]
        if not codes:
            return True, {}, set()
        with get_market_db() as mconn:
            if mconn is None:
                return True, {}, set()
            tables = {
                r[0]
                for r in mconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if not {"market_valuation", "market_raw_daily", "records", "imports", "market_metadata"}.issubset(tables):
                return True, {}, set()
            mconn.row_factory = __import__("sqlite3").Row
            snap = valuation_data.snapshot(mconn, codes, decision_date)
            verified = valuation_data.results(mconn, codes, decision_date)
            return True, verified, set(snap.get("no_trade") or ())
    except Exception as exc:
        logger.warning("dashu_inspector: canonical candidate verification failed (fail-closed): %s", exc)
        return True, {}, set()


def inspect_account(
    account_id: str,
    max_industry_pct: Optional[float] = None,
    max_total_pos_pct: Optional[float] = None,
    min_roe_buy: float = 10.0,
    min_roe_add: float = 8.0,
) -> Dict[str, Any]:
    """Run deterministic 4-step Dashu account inspection (strictly read-only)."""
    from web.backend.api import analysis as analysis_api
    from web.backend.api import stock_pool as stock_pool_api

    # 0. Verify account exists independently (strict read-only; pure-cash empty accounts work cleanly)
    with _open_user_db_ro() as conn:
        if conn is None:
            raise ValueError(f"用户数据库不可用，无法读取账户 {account_id}")
        acc_row = conn.execute(
            "SELECT id, name, cash_balance, COALESCE(reserve_cash, 0.0) AS reserve_cash FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
    if acc_row is None:
        raise ValueError(f"账户 {account_id} 不存在")
    db_cash_balance = float(acc_row["cash_balance"] or 0.0)
    db_reserve_cash = max(0.0, float(acc_row["reserve_cash"] or 0.0))
    broker_rates = _get_account_broker_rates(account_id)

    # Load saved dashu_v1.yaml rules; explicit query params override only industry/total cap
    cfg = _load_dashu_strategy_config()
    buy_cfg = cfg.get("buy_rules") or {}
    entry_cfg = buy_cfg.get("entry") or {}
    batch_cfg = buy_cfg.get("batch") or {}
    pos_cfg = buy_cfg.get("position_limits") or {}
    sell_cfg = cfg.get("sell_rules") or {}
    other_cfg = cfg.get("other_rules") or {}

    eff_max_ind_pct = float(max_industry_pct) if max_industry_pct is not None else float(pos_cfg.get("max_industry_pct") or 5.0)
    eff_max_total_pct = float(max_total_pos_pct) if max_total_pos_pct is not None else float(pos_cfg.get("max_total_position_pct") or 90.0)
    min_portfolio_count = int(pos_cfg.get("min_portfolio_count") or 30)
    market_pb_halt = float(entry_cfg.get("market_pb_halt") or 2.5)
    entry_max_pb = float(entry_cfg.get("max_pb") or 2.0)
    entry_max_pe = float(entry_cfg.get("max_pe") or 20.0)
    raw_min_score = entry_cfg.get("min_score")
    entry_min_score: Optional[float] = (
        float(raw_min_score)
        if raw_min_score is not None and not isinstance(raw_min_score, bool) and math.isfinite(float(raw_min_score))
        else None
    )
    high_pb_threshold = float(batch_cfg.get("high_pb_threshold") or 1.5)
    high_pb_drop_pct = float(batch_cfg.get("high_pb_drop_pct") or 20.0)
    low_pb_drop_pct = float(batch_cfg.get("low_pb_drop_pct") or 10.0)
    sell_method = str(sell_cfg.get("method") or "from_1y_low")
    no_chase_rise = bool(other_cfg.get("no_chase_rise", True))
    max_chase_rise_pct = float(other_cfg.get("max_chase_rise_pct") or 50.0)
    reinvest_sell_proceeds = bool(other_cfg.get("reinvest_sell_proceeds", True))

    low_thresholds = sorted(
        (sell_cfg.get("from_1y_low") or {}).get("thresholds")
        or _DEFAULT_DASHU_CONFIG["sell_rules"]["from_1y_low"]["thresholds"],
        key=lambda t: float(t.get("rise_pct", 100.0)),
    )
    low_tiers = [float(t.get("rise_pct", 100.0)) for t in low_thresholds]
    buy_pb_thresholds = sorted(
        (sell_cfg.get("from_buy_pb") or {}).get("thresholds")
        or _DEFAULT_DASHU_CONFIG["sell_rules"]["from_buy_pb"]["thresholds"],
        key=lambda t: float(t.get("buy_pb_max", 99.0)),
    )

    # 1. Account holdings analysis (strict read-only unless caller monkeypatched analyze_holdings in tests)
    if getattr(analysis_api.analyze_holdings, "__module__", "") == analysis_api.__name__:
        holdings_resp = analysis_api._analyze_holdings_impl(account_id, read_only=True)
    else:
        holdings_resp = analysis_api.analyze_holdings(account_id)
    if isinstance(holdings_resp, dict) and holdings_resp.get("status") == "success":
        holdings: List[Dict[str, Any]] = [
            h for h in (holdings_resp.get("holdings") or holdings_resp.get("data") or [])
            if (h.get("quantity") or 0) > 0
        ]
        total_assets = float(holdings_resp.get("total_assets") or 0.0)
        cash_balance = float(holdings_resp.get("cash_balance") or 0.0)
        reserve_cash = max(0.0, float(holdings_resp.get("reserve_cash") if holdings_resp.get("reserve_cash") is not None else db_reserve_cash))
    elif isinstance(holdings_resp, dict) and holdings_resp.get("status") == "warning":
        holdings = []
        cash_balance = max(0.0, db_cash_balance)
        reserve_cash = db_reserve_cash
        total_assets = cash_balance
    else:
        raise ValueError(f"无法读取账户 {account_id} 的持仓分析数据")

    total_mv = max(0.0, total_assets - cash_balance)
    # 计仓总资金 = 账面总资产 + 场外备用金（用于仓位比例、单行业上限与买入预算）
    effective_total_assets = total_assets + reserve_cash
    total_available_cash = max(0.0, cash_balance) + reserve_cash
    actual_pos_pct = round((total_mv / effective_total_assets) * 100.0, 1) if effective_total_assets > 0 else 0.0

    # Market PB & target total position (stale PB halts new buy budget)
    mkt_info = _get_latest_market_pb()
    market_pb = mkt_info["market_pb"]
    market_pb_stale = bool(mkt_info["stale"])
    decision_date = mkt_info.get("trade_date") or mkt_info.get("expected_trade_date")
    market_halted = bool(market_pb_stale or (market_pb is not None and market_pb >= market_pb_halt))
    target_pos_pct = (
        None
        if market_pb_stale
        else calc_dashu_target_position(market_pb, max_total_pos_pct=eff_max_total_pct, market_pb_halt=market_pb_halt)
    )
    target_pos_formula = f"min({eff_max_total_pct:g}%, max(0%, ({market_pb_halt:g} - PB) * 75%))"

    if (not market_halted) and target_pos_pct is not None and effective_total_assets > 0:
        global_room_amt = max(0.0, effective_total_assets * (target_pos_pct / 100.0) - total_mv)
    else:
        global_room_amt = 0.0
    deployable_cash = min(total_available_cash, global_room_amt)

    # Aggregate L1 industry exposure
    l1_mv_map: Dict[str, float] = {}
    l1_stocks_map: Dict[str, List[str]] = {}
    held_codes = set()
    for h in holdings:
        code = str(h.get("ts_code") or "")
        held_codes.add(code)
        l1 = str(h.get("industry_l1") or "未分类")
        mv = float(h.get("market_value") or 0.0)
        l1_mv_map[l1] = l1_mv_map.get(l1, 0.0) + mv
        l1_stocks_map.setdefault(l1, []).append(str(h.get("name") or code))

    # Overweight L1 industries (> eff_max_ind_pct, based on effective_total_assets)
    overweight_industries: List[Dict[str, Any]] = []
    for l1, mv in sorted(l1_mv_map.items(), key=lambda x: -x[1]):
        pct = (mv / effective_total_assets * 100.0) if effective_total_assets > 0 else 0.0
        if pct > eff_max_ind_pct + 0.05:
            overweight_industries.append({
                "industry_l1": l1,
                "actual_pct": round(pct, 2),
                "cap_pct": eff_max_ind_pct,
                "excess_pct": round(pct - eff_max_ind_pct, 2),
                "market_value": round(mv, 0),
                "stock_count": len(l1_stocks_map.get(l1, [])),
                "top_stocks": l1_stocks_map.get(l1, [])[:5],
            })

    # 2. Sell candidates (with execution-day evidence dedup) & 3. Dip-buying / Frozen holdings
    last_buy_map, recent_sells_map = _get_holding_trade_history(account_id)
    sell_low_queries: List[Tuple[str, str]] = [
        (code, str(s.get("date") or "")[:10])
        for code, sells in recent_sells_map.items()
        for s in sells
        if s.get("date") and s.get("explicit_tier") is None
    ]
    hist_sell_lows = _lookup_historical_sell_1y_lows(sell_low_queries) if sell_method != "from_buy_pb" else {}

    sell_candidates: List[Dict[str, Any]] = []
    eligible_dip_rows: List[Dict[str, Any]] = []
    frozen_holdings: List[Dict[str, Any]] = []
    pending_verification: List[Dict[str, Any]] = []
    pending_seen: set = set()
    excluded_candidates: List[Dict[str, Any]] = []

    def _add_pending(item: Dict[str, Any]) -> None:
        key = (str(item.get("ts_code") or ""), str(item.get("stage") or ""))
        if key not in pending_seen:
            pending_seen.add(key)
            pending_verification.append(item)

    roe_vals: List[float] = []
    loss_count = 0
    low_roe_count = 0

    for h in holdings:
        code = str(h.get("ts_code") or "")
        name = str(h.get("name") or code)
        l1 = str(h.get("industry_l1") or "未分类")
        qty = float(h.get("quantity") or 0.0)
        price = float(h.get("price") or 0.0)
        fx_rate = to_cny_factor(code)
        price_cny = price * fx_rate if price > 0 else 0.0
        mv = float(h.get("market_value") or 0.0)
        pb = h.get("pb")
        pe = h.get("pe")
        pb_exact = h.get("pb_exact") if h.get("pb_exact") is not None else pb
        pe_exact = h.get("pe_exact") if h.get("pe_exact") is not None else pe
        pb_valid_pos = (
            pb_exact is not None
            and not isinstance(pb_exact, bool)
            and math.isfinite(float(pb_exact))
            and float(pb_exact) > 0.0
        )
        pe_valid_num = pe_exact is not None and not isinstance(pe_exact, bool) and math.isfinite(float(pe_exact))
        pe_is_loss = bool(h.get("pe_is_loss") or (pe_valid_num and float(pe_exact) <= 0))
        # 严格使用未舍入有限值做门槛判定，避免 7.999992% 因 pb/pe 展示舍入变成 8.0% 跨线
        roe_exact_raw = h.get("roe_ttm_exact")
        if (
            roe_exact_raw is not None
            and not isinstance(roe_exact_raw, bool)
            and math.isfinite(float(roe_exact_raw))
            and pb_valid_pos
            and pe_valid_num
            and not pe_is_loss
        ):
            roe_exact = float(roe_exact_raw)
        else:
            roe_exact = calc_roe_ttm(pb_exact, pe_exact, round_digits=None) if (pb_valid_pos and pe_valid_num and not pe_is_loss) else None
        roe = h.get("roe_ttm")
        if roe is None and roe_exact is not None:
            roe = round(roe_exact, 4)
        roe_cmp = roe_exact if roe_exact is not None else (float(roe) if (roe is not None and math.isfinite(float(roe))) else None)

        if pe_is_loss:
            loss_count += 1
        elif roe_cmp is not None:
            roe_vals.append(float(roe_cmp))
            if float(roe_cmp) < min_roe_add:
                low_roe_count += 1

        lb = last_buy_map.get(code, {})
        # Step 2: Staged halving sells (仅按显式档位关联或交易当日同基准证据扣减已执行档位)
        rise_1y = h.get("rise_from_1y_low_pct")
        sells_in_cycle = recent_sells_map.get(code) or []
        executed_decisions = lb.get("executed_decisions") or []
        matched_sell: Optional[Dict[str, Any]] = None
        if price > 0 and qty >= 200:
            if sell_method == "from_buy_pb":
                raw_buy_pb = lb.get("buy_pb")
                stored_buy_pb = (
                    float(raw_buy_pb)
                    if (raw_buy_pb is not None and not isinstance(raw_buy_pb, bool) and math.isfinite(float(raw_buy_pb)))
                    else 0.0
                )
                if stored_buy_pb <= 0.0:
                    _add_pending({
                        "ts_code": code,
                        "name": name,
                        "industry_l1": l1,
                        "stage": "sell_from_buy_pb",
                        "price": round(price, 2),
                        "pb": pb,
                        "reason": "from_buy_pb 卖出模式缺少有效的本周期首买 PB（>0），列为待核实，严禁回退使用无效或负 PB",
                    })
                else:
                    cost_p = h.get("cost")
                    gain_pct = ((price_cny - float(cost_p)) / float(cost_p) * 100.0) if (cost_p and float(cost_p) > 0) else None
                    if gain_pct is not None:
                        for th in buy_pb_thresholds:
                            if stored_buy_pb <= float(th.get("buy_pb_max", 99.0)):
                                target_rise = float(th.get("rise_pct", 100.0))
                                # 仅按同模式 (from_buy_pb) 且达到该目标涨幅的已执行决策，或本周期达标卖出/显式标注判定已执行
                                already_executed = any(
                                    d.get("sell_method") == "from_buy_pb"
                                    and float(d.get("tier_pct") or 0.0) >= target_rise - 1e-6
                                    for d in executed_decisions
                                )
                                unverified_sells = sum(
                                    1 for d in executed_decisions
                                    if not d.get("sell_method")
                                )
                                for s_rec in sells_in_cycle:
                                    exp_t = s_rec.get("explicit_tier")
                                    exp_m = s_rec.get("explicit_tier_mode")
                                    if exp_t is not None and exp_m == "from_buy_pb" and float(exp_t) >= target_rise - 1e-6:
                                        already_executed = True
                                        break
                                    scost = s_rec.get("cycle_avg_cost_cny")
                                    sp_cny = float(s_rec.get("price_cny") or 0.0)
                                    if scost and scost > 0 and sp_cny > 0:
                                        s_gain = (sp_cny - scost) / scost * 100.0
                                        if s_gain >= target_rise:
                                            already_executed = True
                                            break
                                    else:
                                        unverified_sells += 1
                                if gain_pct >= target_rise and not already_executed:
                                    note_unv = (
                                        f"（另有 {unverified_sells} 笔历史卖出缺少当日成本或模式证据，请人工核对）"
                                        if unverified_sells > 0
                                        else ""
                                    )
                                    matched_sell = {
                                        "rise_basis": gain_pct,
                                        "sell_ratio": float(th.get("sell_ratio", 0.5)),
                                        "stage_label": f"PB≤{th.get('buy_pb_max')} +{target_rise:g}% 减仓",
                                        "unverified_sell_count": unverified_sells,
                                        "reason": f"持仓相对成本上涨 {gain_pct:.1f}%（首买PB {stored_buy_pb:.2f} ≤ {th.get('buy_pb_max')}，阈值+{target_rise:g}%），建议减仓{note_unv}",
                                    }
                                break
            else:
                if rise_1y is not None and math.isfinite(float(rise_1y)):
                    r1y = float(rise_1y)
                    low_mode_tiers = [
                        float(d["tier_pct"])
                        for d in executed_decisions
                        if d.get("sell_method") == "from_1y_low"
                    ]
                    confirmed_tier = max(low_mode_tiers) if low_mode_tiers else 0.0
                    unverified_sells = sum(
                        1 for d in executed_decisions
                        if not d.get("sell_method")
                    )
                    for s_rec in sells_in_cycle:
                        exp_tier = s_rec.get("explicit_tier")
                        exp_mode = s_rec.get("explicit_tier_mode")
                        if exp_tier is not None and exp_mode == "from_1y_low":
                            confirmed_tier = max(confirmed_tier, float(exp_tier))
                            continue
                        s_date = str(s_rec.get("date") or "")[:10]
                        sp = float(s_rec.get("price") or 0.0)
                        low_on_day = hist_sell_lows.get((code, s_date))
                        if low_on_day is not None and low_on_day > 0 and sp > 0:
                            s_rise = (sp - low_on_day) / low_on_day * 100.0
                            for t_pct in reversed(low_tiers):
                                if s_rise >= t_pct:
                                    confirmed_tier = max(confirmed_tier, t_pct)
                                    break
                        else:
                            unverified_sells += 1

                    for idx_th, th in enumerate(reversed(low_thresholds)):
                        th_pct = float(th.get("rise_pct", 100.0))
                        if r1y >= th_pct:
                            if th_pct > confirmed_tier:
                                tier_num = len(low_thresholds) - idx_th
                                stage_label = f"+{th_pct:g}% 第{tier_num}档减半"
                                note_unv = (
                                    f"；另有 {unverified_sells} 笔历史卖出缺少当日同基准低点证据，请人工核对是否已执行"
                                    if unverified_sells > 0
                                    else ""
                                )
                                matched_sell = {
                                    "rise_basis": r1y,
                                    "sell_ratio": float(th.get("sell_ratio", 0.5)),
                                    "stage_label": stage_label,
                                    "confirmed_tier": confirmed_tier,
                                    "unverified_sell_count": unverified_sells,
                                    "reason": f"距1年低点上涨 {r1y:.1f}%，跨入{stage_label}（已确认执行档位 {confirmed_tier:g}%），建议减半降低组合成本{note_unv}",
                                }
                            break

        if matched_sell is not None:
            sell_lots = int((qty * matched_sell["sell_ratio"]) // 100.0)
            if sell_lots > 0:
                sell_shares = sell_lots * 100
                net_sell_cny, gross_sell_cny, sell_fees_cny = _calc_sell_net_cny(
                    sell_shares, price, code, broker_rates
                )
                sell_candidates.append({
                    "ts_code": code,
                    "name": name,
                    "industry_l1": l1,
                    "price": round(price, 2),
                    "fx_rate": round(fx_rate, 6),
                    "quantity": int(qty),
                    "suggested_shares": sell_shares,
                    "estimated_amount": round(gross_sell_cny, 0),
                    "estimated_net_proceeds_cny": net_sell_cny,
                    "estimated_sell_fees_cny": sell_fees_cny,
                    "rise_from_1y_low_pct": round(float(rise_1y), 1) if rise_1y is not None and math.isfinite(float(rise_1y)) else round(matched_sell["rise_basis"], 1),
                    "pb": pb,
                    "pe": pe,
                    "roe_ttm": roe,
                    "stage_label": matched_sell["stage_label"],
                    "unverified_sell_count": int(matched_sell.get("unverified_sell_count") or 0),
                    "reason": matched_sell["reason"],
                })

        # Step 3: Dip-buying check vs split-adjusted last buy price (CNY-aligned with cost fallback)
        ref_price_cny = lb.get("last_buy_price_cny") or h.get("cost")
        ref_price_display = lb.get("last_buy_price") or h.get("cost")
        raw_lb_pb = lb.get("buy_pb")
        lb_pb_pos = (
            float(raw_lb_pb)
            if (raw_lb_pb is not None and not isinstance(raw_lb_pb, bool) and math.isfinite(float(raw_lb_pb)) and float(raw_lb_pb) > 0)
            else None
        )
        buy_pb_for_drop = lb_pb_pos if lb_pb_pos is not None else (float(pb) if pb_valid_pos else None)
        if ref_price_cny and float(ref_price_cny) > 0 and price_cny > 0:
            drop_pct = (float(ref_price_cny) - price_cny) / float(ref_price_cny) * 100.0
            need_drop = (
                high_pb_drop_pct
                if (buy_pb_for_drop is not None and buy_pb_for_drop > high_pb_threshold)
                else low_pb_drop_pct
            )

            # 1) 独立校验有限正 PB（与 min_roe_add 是否为 0 完全解耦，杜绝负净资产补仓）
            if not pb_valid_pos:
                if drop_pct >= need_drop or (h.get("profit_pct") is not None and float(h["profit_pct"]) < -5.0):
                    frozen_holdings.append({
                        "ts_code": code,
                        "name": name,
                        "industry_l1": l1,
                        "price": round(price, 2),
                        "cost": h.get("cost"),
                        "profit_pct": h.get("profit_pct"),
                        "drop_from_last_buy_pct": round(drop_pct, 1),
                        "pb": pb,
                        "pe": pe,
                        "pe_is_loss": pe_is_loss,
                        "roe_ttm": roe,
                        "market_value": round(mv, 0),
                        "reason": "PB 缺失或 ≤ 0（负净资产/无效估值）：严禁补仓，列为待核实冻结",
                    })
                continue

            # 2) 亏损或未过未舍入 ROE 门槛 → 冻结补仓
            roe_failed = (roe_cmp is not None and float(roe_cmp) < min_roe_add) or (min_roe_add > 0 and roe_cmp is None)
            if pe_is_loss or roe_failed:
                if drop_pct >= need_drop or (h.get("profit_pct") is not None and float(h["profit_pct"]) < -5.0):
                    if pe_is_loss:
                        freeze_reason = "TTM 归母净利润亏损：遵守大数不止损纪律，但冻结补仓避免陷入低效陷阱"
                    elif roe_cmp is None:
                        freeze_reason = f"ROE_TTM 缺失（基金/停牌/缺财报）：无法验证 ≥{min_roe_add:g}% 补仓守卫，暂冻结自动补仓"
                    else:
                        freeze_reason = f"ROE_TTM {float(roe_cmp):.2f}% < {min_roe_add:g}% 补仓守卫：不割肉，冻结补仓等待修复"
                    frozen_holdings.append({
                        "ts_code": code,
                        "name": name,
                        "industry_l1": l1,
                        "price": round(price, 2),
                        "cost": h.get("cost"),
                        "profit_pct": h.get("profit_pct"),
                        "drop_from_last_buy_pct": round(drop_pct, 1),
                        "pb": pb,
                        "pe": pe,
                        "pe_is_loss": pe_is_loss,
                        "roe_ttm": roe,
                        "market_value": round(mv, 0),
                        "reason": freeze_reason,
                    })
                continue

            if drop_pct >= need_drop:
                # 3) 独立校验有限 0 < PE < 25（与 min_roe_add == 0 解耦）
                if not pe_valid_num or float(pe) <= 0:
                    frozen_holdings.append({
                        "ts_code": code,
                        "name": name,
                        "industry_l1": l1,
                        "price": round(price, 2),
                        "cost": h.get("cost"),
                        "profit_pct": h.get("profit_pct"),
                        "drop_from_last_buy_pct": round(drop_pct, 1),
                        "pb": pb,
                        "pe": pe,
                        "pe_is_loss": pe_is_loss,
                        "roe_ttm": roe,
                        "market_value": round(mv, 0),
                        "reason": "PE_TTM 缺失或无效：无法验证 0 < PE < 25 盈利估值条件，列为待核实暂不自动补仓",
                    })
                    continue

                if float(pe) >= 25.0:
                    frozen_holdings.append({
                        "ts_code": code,
                        "name": name,
                        "industry_l1": l1,
                        "price": round(price, 2),
                        "cost": h.get("cost"),
                        "profit_pct": h.get("profit_pct"),
                        "drop_from_last_buy_pct": round(drop_pct, 1),
                        "pb": pb,
                        "pe": pe,
                        "pe_is_loss": False,
                        "roe_ttm": roe,
                        "market_value": round(mv, 0),
                        "reason": f"PE_TTM {float(pe):.1f} ≥ 25 倍盈利上限，暂停补仓",
                    })
                    continue

                if market_halted:
                    continue

                eligible_dip_rows.append({
                    "h": h,
                    "code": code,
                    "name": name,
                    "l1": l1,
                    "price": price,
                    "price_cny": price_cny,
                    "fx_rate": fx_rate,
                    "mv": mv,
                    "pb": pb,
                    "pe": pe,
                    "roe": roe,
                    "roe_cmp": roe_cmp,
                    "ref_price": float(ref_price_display),
                    "last_buy_date": lb.get("last_buy_date"),
                    "drop_pct": drop_pct,
                    "need_drop": need_drop,
                })

    # Allocate shared remaining cash (CNY incl. fees) & per-industry cap (CNY net MV) sequentially across Step 3 -> Step 4
    rem_cash = deployable_cash
    sim_l1_mv: Dict[str, float] = dict(l1_mv_map)
    add_candidates: List[Dict[str, Any]] = []
    planned_buy_outlay_cny = 0.0

    eligible_dip_rows.sort(key=lambda x: (-x["drop_pct"], -(x["roe_cmp"] if x["roe_cmp"] is not None else -1.0)))
    for item in eligible_dip_rows:
        code = item["code"]
        l1 = item["l1"]
        price = item["price"]
        price_cny = item["price_cny"]
        pb = item["pb"]
        pe = item["pe"]
        roe = item["roe"]
        cur_l1_mv = sim_l1_mv.get(l1, 0.0)
        l1_pct = (cur_l1_mv / effective_total_assets * 100.0) if effective_total_assets > 0 else 0.0
        perpetual_bonus = 1.0 if ((pb is not None and 0 < float(pb) < 1.0) or (pe is not None and 0 < float(pe) < 10.0)) else 0.0
        ind_cap_pct = eff_max_ind_pct + perpetual_bonus
        ind_room_amt = max(0.0, effective_total_assets * (ind_cap_pct / 100.0) - cur_l1_mv)

        if ind_room_amt < price_cny * 100.0:
            frozen_holdings.append({
                "ts_code": code,
                "name": item["name"],
                "industry_l1": l1,
                "price": round(price, 2),
                "cost": item["h"].get("cost"),
                "profit_pct": item["h"].get("profit_pct"),
                "drop_from_last_buy_pct": round(item["drop_pct"], 1),
                "pb": pb,
                "pe": pe,
                "pe_is_loss": False,
                "roe_ttm": roe,
                "market_value": round(item["mv"], 0),
                "reason": f"所属行业【{l1}】占比 {l1_pct:.1f}% 已达上限 {ind_cap_pct:g}%（含已排程补仓），暂停补仓",
            })
            continue

        batch_cap_cny = effective_total_assets * (eff_max_ind_pct / 100.0) * 0.5
        lots, outlay_cny, net_mv_cny, fee_cny = _suggest_lots_cny(
            min(rem_cash, batch_cap_cny),
            min(ind_room_amt, batch_cap_cny),
            price,
            ts_code=code,
            broker_rates=broker_rates,
        )
        if lots > 0:
            add_shares = lots * 100
            rem_cash = max(0.0, round(rem_cash - outlay_cny, 2))
            sim_l1_mv[l1] = cur_l1_mv + net_mv_cny
            planned_buy_outlay_cny += outlay_cny
            add_candidates.append({
                "ts_code": code,
                "name": item["name"],
                "industry_l1": l1,
                "price": round(price, 2),
                "fx_rate": round(item["fx_rate"], 6),
                "last_buy_price": round(item["ref_price"], 2),
                "last_buy_date": item["last_buy_date"],
                "drop_pct": round(item["drop_pct"], 1),
                "need_drop_pct": item["need_drop"],
                "pb": pb,
                "pe": pe,
                "roe_ttm": roe,
                "industry_actual_pct": round(l1_pct, 2),
                "suggested_shares": add_shares,
                "estimated_amount": round(net_mv_cny, 0),
                "estimated_fee": fee_cny,
                "estimated_total_cost": outlay_cny,
                "reason": (
                    f"较上次买入价下跌 {item['drop_pct']:.1f}%（触发 -{item['need_drop']:g}% 补仓档），"
                    + (f"ROE {float(roe):.1f}% 达标" if roe is not None else "未设ROE门槛")
                ),
            })

    sell_candidates.sort(key=lambda x: -x["rise_from_1y_low_pct"])
    add_candidates.sort(key=lambda x: (-x["drop_pct"], -(x["roe_ttm"] or 0)))
    frozen_holdings.sort(key=lambda x: (x["roe_ttm"] if x["roe_ttm"] is not None else -999, x["profit_pct"] or 0))

    # 4. Step 4: New / underweight L1 industry build candidates (using shared rem_cash & sim_l1_mv)
    new_buy_candidates: List[Dict[str, Any]] = []
    if (not market_halted) and rem_cash > 0 and effective_total_assets > 0:
        try:
            if getattr(stock_pool_api.get_stock_pool, "__module__", "") == stock_pool_api.__name__:
                pool_resp = stock_pool_api.load_stock_pool(read_only=True)
            else:
                pool_resp = stock_pool_api.get_stock_pool()
            pool_rows = pool_resp.get("data") or []
            for ex_code, ex_reason in (pool_resp.get("excluded_prices") or {}).items():
                excluded_candidates.append({"ts_code": ex_code, "reason": ex_reason})
        except Exception as exc:
            logger.warning("dashu_inspector: get_stock_pool failed: %s", exc)
            pool_rows = []

        # 正式估值模式下按决策日重验交易状态、当日估值与签名，并按现行 scoring.yaml 复算得分；
        # 非正式模式下亦加载现行配置以按原始精度复算 score_exact（防止池内 2 位小数舍入分越界）
        canonical_active, verified_val_map, no_trade_codes = _verify_pool_candidates_canonical(
            pool_rows, decision_date
        )
        scoring_cfg_for_rescore = None
        try:
            scoring_cfg_for_rescore = analysis_api._get_scoring_config()
        except Exception:
            scoring_cfg_for_rescore = None

        _clean_ind_str = stock_pool_api._clean_ind_str

        db_ind_map: Dict[str, Dict[str, str]] = {}
        try:
            with _open_user_db_ro() as uind_conn:
                if uind_conn is not None:
                    db_ind_map = stock_pool_api._load_db_industry_map(uind_conn)
        except Exception:
            db_ind_map = {}
        _, auth_l2_to_l1 = stock_pool_api._build_authoritative_industry_map(db_ind_map)

        init_frac = max(0.35, min(0.75, (target_pos_pct or 60.0) / 100.0))
        ind_target_amt = effective_total_assets * (eff_max_ind_pct / 100.0) * init_frac

        def _collect_buys(roe_floor: float, tier_tag: str, existing_l1s: set[str]) -> None:
            nonlocal rem_cash, planned_buy_outlay_cny
            per_l1_best: Dict[str, Dict[str, Any]] = {}
            for r in pool_rows:
                code = str(r.get("ts_code") or "")
                if not code or code in held_codes:
                    continue
                if r.get("risk_level") == "high" or r.get("is_st"):
                    continue
                if r.get("price_excluded_reason"):
                    excluded_candidates.append({"ts_code": code, "name": r.get("name") or code, "reason": r["price_excluded_reason"]})
                    continue
                _has_explicit_l2_or_anc = ("tdx_l2" in r) or ("anchor_industry" in r)
                _has_explicit_ind = ("tdx_l1" in r) or _has_explicit_l2_or_anc
                _anchor_ind_val = _clean_ind_str(r.get("anchor_industry")) if _has_explicit_l2_or_anc else ""
                _l2_val = (
                    _clean_ind_str(r.get("tdx_l2"))
                    if _has_explicit_l2_or_anc
                    else ("" if _has_explicit_ind else _clean_ind_str(r.get("industry")))
                )
                if _has_explicit_ind:
                    l1 = _clean_ind_str(r.get("tdx_l1"))
                    if not l1 and _l2_val:
                        l1 = auth_l2_to_l1.get(_l2_val) or ""
                    if not l1:
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": "",
                            "stage": "new_buy_industry_missing",
                            "reason": "权威行业映射缺少一级行业（tdx_l1），无法核验行业额度与评分锚点，暂不纳入首仓推荐",
                        })
                        continue
                else:
                    l1 = _clean_ind_str(r.get("industry"))
                    if not l1:
                        continue
                if l1 in existing_l1s:
                    continue

                # 严格校验原始价格日期与估值日期（拒绝 "2026-11-25x" 等非法后缀，禁止截断后再校验）
                p_date = str(r.get("price_date") or "").strip()
                v_date = str(r.get("valuation_date") or "").strip()
                if decision_date and is_iso_date(decision_date):
                    if (not p_date) or (not is_iso_date(p_date)) or p_date != decision_date:
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_freshness",
                            "price_date": p_date or None,
                            "decision_date": decision_date,
                            "reason": f"个股价格日期 ({p_date or '缺失'}) 与当前决策日 ({decision_date}) 不一致，暂不纳入首仓推荐",
                        })
                        continue
                    if (not canonical_active) and ((not v_date) or (not is_iso_date(v_date)) or v_date != decision_date):
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_freshness",
                            "valuation_date": v_date or None,
                            "decision_date": decision_date,
                            "reason": f"个股估值日期 ({v_date or '缺失'}) 与当前决策日 ({decision_date}) 不一致，暂不纳入首仓推荐",
                        })
                        continue

                # 优先取未舍入的近 1 年低点涨幅（避免 50.003333% 舍入成 50.00% 放过不追涨或改变距低点分档）
                r1y_exact = r.get("rise_from_1y_low_pct_exact")
                if r1y_exact is None:
                    _lat_r = r.get("latest")
                    _low_r = r.get("low_252d")
                    if (
                        _lat_r is not None
                        and _low_r is not None
                        and not isinstance(_lat_r, bool)
                        and not isinstance(_low_r, bool)
                    ):
                        try:
                            _lf_lat = float(_lat_r)
                            _lf_low = float(_low_r)
                            if math.isfinite(_lf_lat) and math.isfinite(_lf_low) and _lf_lat > 0 and _lf_low > 0:
                                r1y_exact = (_lf_lat / _lf_low - 1.0) * 100.0
                        except (TypeError, ValueError, OverflowError):
                            r1y_exact = None
                if r1y_exact is None:
                    r1y_exact = r.get("rise_from_1y_low_pct")

                # 正式估值模式：验证个股当日交易状态与签名有效估值，并按现行配置实时复算未舍入精确得分；
                # 非正式模式亦必须按现行配置实时复算 score_exact（绝不信任或继承池行自带得分，配置缺失或复算失败时 fail-closed）
                pb_v = r.get("pb")
                pe_v = r.get("pe") if r.get("pe") is not None else r.get("pe_ttm")
                sc_v = r.get("score")
                sc_exact = None
                if canonical_active:
                    if code in no_trade_codes:
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_trade_status",
                            "reason": f"决策日 ({decision_date}) 无成交/停牌，暂不纳入首仓推荐",
                        })
                        continue
                    vrow = verified_val_map.get(code)
                    if not vrow or vrow.get("pb_status") != "verified" or vrow.get("pe_status") != "verified":
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_valuation_signature",
                            "reason": f"决策日 ({decision_date}) 正式估值缺失或输入签名已失效，暂不纳入首仓推荐",
                        })
                        continue
                    pb_v = vrow.get("pb")
                    pe_v = vrow.get("pe_ttm")
                    if scoring_cfg_for_rescore is None:
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_score_unavailable",
                            "reason": "无法加载现行 scoring.yaml 复算当日评分，暂不纳入首仓推荐",
                        })
                        continue
                    try:
                        _pos_sc = scoring_cfg_for_rescore.get("positives") or {}
                        _l2_al = analysis_api.build_portfolio._load_scoring().get_config_l2_aliases(scoring_cfg_for_rescore)
                        _re = analysis_api.build_portfolio.calc_three_good_score_detail(
                            pb_v,
                            pe_v,
                            r1y_exact,
                            {
                                "anchor_industry": _anchor_ind_val,
                                "tdx_l2": _l2_val,
                                "tdx_l1": l1,
                                "_l2_aliases": _l2_al,
                            },
                            _pos_sc,
                            pe_is_loss=False,
                            close_price=r.get("latest"),
                            low_1y=r.get("low_252d"),
                        )
                    except Exception:
                        _re = {}
                    sc_v = _re.get("score")
                    sc_exact = _re.get("score_exact")
                    if sc_exact is None or isinstance(sc_exact, bool) or not math.isfinite(float(sc_exact)):
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_score_unavailable",
                            "reason": "当日正式估值复算精确评分失败或缺失，暂不纳入首仓推荐",
                        })
                        continue
                elif (
                    scoring_cfg_for_rescore is not None
                    and pb_v is not None and not isinstance(pb_v, bool)
                    and pe_v is not None and not isinstance(pe_v, bool)
                ):
                    try:
                        _pb_f_off = float(pb_v)
                        _pe_f_off = float(pe_v)
                    except (TypeError, ValueError, OverflowError):
                        _pb_f_off = _pe_f_off = 0.0
                    if math.isfinite(_pb_f_off) and _pb_f_off > 0 and math.isfinite(_pe_f_off) and _pe_f_off > 0:
                        try:
                            _pos_sc_off = scoring_cfg_for_rescore.get("positives") or {}
                            _l2_al_off = analysis_api.build_portfolio._load_scoring().get_config_l2_aliases(scoring_cfg_for_rescore)
                            _re_off = analysis_api.build_portfolio.calc_three_good_score_detail(
                                pb_v,
                                pe_v,
                                r1y_exact,
                                {
                                    "anchor_industry": _anchor_ind_val,
                                    "tdx_l2": _l2_val,
                                    "tdx_l1": l1,
                                    "_l2_aliases": _l2_al_off,
                                },
                                _pos_sc_off,
                                pe_is_loss=False,
                                close_price=r.get("latest"),
                                low_1y=r.get("low_252d"),
                            )
                            if _re_off.get("score_exact") is not None:
                                sc_exact = _re_off["score_exact"]
                                if _re_off.get("score") is not None:
                                    sc_v = _re_off["score"]
                        except Exception:
                            sc_exact = None

                # Respect saved dashu_v1.yaml entry PB/PE, min_score, and no-chase rules
                if pb_v is None or isinstance(pb_v, bool) or not math.isfinite(float(pb_v)) or float(pb_v) <= 0 or float(pb_v) > entry_max_pb:
                    continue
                if pe_v is None or isinstance(pe_v, bool) or not math.isfinite(float(pe_v)) or float(pe_v) <= 0 or float(pe_v) > entry_max_pe:
                    continue
                if entry_min_score is not None:
                    if sc_exact is None or isinstance(sc_exact, bool) or not math.isfinite(float(sc_exact)):
                        _add_pending({
                            "ts_code": code,
                            "name": r.get("name") or code,
                            "industry_l1": l1,
                            "stage": "new_buy_score_unavailable",
                            "reason": "启用评分门槛但无法获取未舍入精确得分（评分配置缺失或复算异常），列为待核实暂不纳入首仓",
                        })
                        continue
                    if float(sc_exact) < entry_min_score:
                        continue
                if no_chase_rise:
                    from decimal import Decimal, InvalidOperation
                    _lat_nc = r.get("latest")
                    _low_nc = r.get("low_252d")
                    _nc_checked_decimal = False
                    if (
                        _lat_nc is not None
                        and _low_nc is not None
                        and not isinstance(_lat_nc, bool)
                        and not isinstance(_low_nc, bool)
                    ):
                        try:
                            _d_lat = Decimal(str(_lat_nc))
                            _d_low = Decimal(str(_low_nc))
                            if _d_lat.is_finite() and _d_low.is_finite() and _d_lat > 0 and _d_low > 0:
                                _nc_checked_decimal = True
                                if (_d_lat - _d_low) * Decimal(100) > Decimal(str(max_chase_rise_pct)) * _d_low:
                                    continue
                        except (InvalidOperation, ValueError):
                            _nc_checked_decimal = False
                    if not _nc_checked_decimal:
                        if r1y_exact is None or isinstance(r1y_exact, bool) or not math.isfinite(float(r1y_exact)):
                            _add_pending({
                                "ts_code": code,
                                "name": r.get("name") or code,
                                "industry_l1": l1,
                                "stage": "new_buy_no_chase",
                                "reason": "开启不追涨规则但缺少近 1 年低点涨幅依据，列为待核实暂不纳入首仓",
                            })
                            continue
                        if float(r1y_exact) > max_chase_rise_pct:
                            continue

                # 严格按未舍入有限 ROE_TTM 与门槛比较（杜绝 9.99999% 舍入为 10.0% 跨线）
                roe_exact = calc_roe_ttm(pb_v, pe_v, round_digits=None)
                if roe_exact is None or roe_exact < roe_floor:
                    continue
                roe_disp = round(roe_exact, 4)

                price = r.get("latest")
                if price is None or isinstance(price, bool) or not math.isfinite(float(price)) or float(price) <= 0:
                    continue
                price_f = float(price)
                price_cny = price_f * to_cny_factor(code)

                cur_l1_mv = sim_l1_mv.get(l1, 0.0)
                ind_gap = ind_target_amt - cur_l1_mv
                if cur_l1_mv > 0 and ind_gap < effective_total_assets * (eff_max_ind_pct / 100.0) * 0.30:
                    continue
                if ind_gap < price_cny * 100.0:
                    continue

                cand_row = dict(
                    r,
                    pb=float(pb_v),
                    pe=float(pe_v),
                    score=sc_v,
                    _score_exact=float(sc_exact) if (sc_exact is not None and math.isfinite(float(sc_exact))) else float(sc_v or 0),
                    _resolved_l2=_l2_val,
                    roe_ttm=roe_disp,
                    _roe_exact=roe_exact,
                )
                cur = per_l1_best.get(l1)
                if cur is None or (float(cand_row.get("_score_exact") or 0), float(roe_exact)) > (
                    float(cur.get("_score_exact") or 0),
                    float(cur.get("_roe_exact") or 0),
                ):
                    per_l1_best[l1] = cand_row

            ordered = sorted(
                per_l1_best.items(),
                key=lambda kv: (sim_l1_mv.get(kv[0], 0.0), -float(kv[1].get("_score_exact") or 0), -float(kv[1].get("_roe_exact") or 0)),
            )
            for l1, r in ordered:
                if len(new_buy_candidates) >= 12 or rem_cash <= 0:
                    break
                code = str(r["ts_code"])
                price = float(r["latest"])
                cur_l1_mv = sim_l1_mv.get(l1, 0.0)
                ind_gap = max(0.0, ind_target_amt - cur_l1_mv)
                lots, outlay_cny, net_mv_cny, fee_cny = _suggest_lots_cny(
                    rem_cash,
                    ind_gap,
                    price,
                    ts_code=code,
                    broker_rates=broker_rates,
                )
                if lots <= 0:
                    continue
                shares = lots * 100
                rem_cash = max(0.0, round(rem_cash - outlay_cny, 2))
                sim_l1_mv[l1] = cur_l1_mv + net_mv_cny
                planned_buy_outlay_cny += outlay_cny
                existing_l1s.add(l1)
                cur_l1_pct = round(cur_l1_mv / effective_total_assets * 100.0, 2)
                new_buy_candidates.append({
                    "ts_code": code,
                    "name": r.get("name") or code,
                    "industry_l1": l1,
                    "industry_l2": r.get("_resolved_l2") if r.get("_resolved_l2") is not None else (r.get("tdx_l2") or r.get("industry") or ""),
                    "price": round(price, 2),
                    "fx_rate": round(to_cny_factor(code), 6),
                    "pb": r.get("pb"),
                    "pe": r.get("pe"),
                    "roe_ttm": r.get("roe_ttm"),
                    "score": r.get("score"),
                    "risk_level": r.get("risk_level"),
                    "industry_actual_pct": cur_l1_pct,
                    "suggested_shares": shares,
                    "estimated_amount": round(net_mv_cny, 0),
                    "estimated_fee": fee_cny,
                    "estimated_total_cost": outlay_cny,
                    "roe_tier": tier_tag,
                    "reason": (
                        f"{'空缺行业' if cur_l1_pct == 0 else f'低配行业(当前{cur_l1_pct:.1f}%)'}，"
                        f"大数分 {r.get('score')} / ROE {float(r['roe_ttm']):.1f}%（{tier_tag}），按大盘PB缩放首仓"
                    ),
                })

        picked_l1s: set[str] = set()
        _collect_buys(min_roe_buy, f"优选 ≥{min_roe_buy:g}%", picked_l1s)
        if len(new_buy_candidates) < 6 and min_roe_add < min_roe_buy and rem_cash > 0:
            _collect_buys(min_roe_add, f"放宽 ≥{min_roe_add:g}%", picked_l1s)

    roe_median = round(statistics.median(roe_vals), 1) if roe_vals else None
    need_transfer_cash = max(0.0, round(planned_buy_outlay_cny - max(0.0, cash_balance), 2))

    # 最低持股数缺口 & 卖出再配置条件额度（仅在止盈卖出实际成交后方可用）
    portfolio_count_gap = max(0, min_portfolio_count - len(holdings))
    projected_holding_count = len(holdings) + len(new_buy_candidates)
    remaining_portfolio_count_gap = max(0, min_portfolio_count - projected_holding_count)
    conditional_sell_proceeds = round(
        sum(float(x.get("estimated_net_proceeds_cny") or 0.0) for x in sell_candidates), 2
    )
    sold_mv_cny = sum(
        float(x.get("suggested_shares") or 0) * float(x.get("price") or 0.0) * float(x.get("fx_rate") or 1.0)
        for x in sell_candidates
    )
    if reinvest_sell_proceeds and (not market_halted) and target_pos_pct is not None and effective_total_assets > 0:
        room_after_sells = max(0.0, effective_total_assets * (target_pos_pct / 100.0) - max(0.0, total_mv - sold_mv_cny))
        conditional_reinvest_budget = round(min(conditional_sell_proceeds, max(0.0, room_after_sells - planned_buy_outlay_cny)), 2)
    else:
        conditional_reinvest_budget = 0.0

    result = {
        "status": "success",
        "inspected_at": sh_timestamp_str(),
        "account_id": account_id,
        "params": {
            "max_industry_pct": eff_max_ind_pct,
            "max_total_pos_pct": eff_max_total_pct,
            "min_portfolio_count": min_portfolio_count,
            "reinvest_sell_proceeds": reinvest_sell_proceeds,
            "min_roe_buy": min_roe_buy,
            "min_roe_add": min_roe_add,
            "strategy_source": "dashu_v1.yaml",
            "market_pb_halt": market_pb_halt,
            "entry_max_pb": entry_max_pb,
            "entry_max_pe": entry_max_pe,
            "entry_min_score": entry_min_score,
            "sell_method": sell_method,
            "broker_rates": broker_rates,
        },
        "overview": {
            "market_pb": market_pb,
            "market_pb_date": mkt_info["trade_date"],
            "market_pb_stale": market_pb_stale,
            "market_pb_warnings": mkt_info.get("warnings") or [],
            "market_halted": market_halted,
            "target_pos_pct": target_pos_pct,
            "target_pos_formula": target_pos_formula,
            "target_pos_source": "dashu_v1.yaml",
            "actual_pos_pct": actual_pos_pct,
            "pos_gap_pct": round((target_pos_pct - actual_pos_pct), 1) if target_pos_pct is not None else None,
            "total_assets": round(total_assets, 2),
            "reserve_cash": round(reserve_cash, 2),
            "effective_total_assets": round(effective_total_assets, 2),
            "total_market_value": round(total_mv, 2),
            "cash_balance": round(cash_balance, 2),
            "global_room_amount": round(global_room_amt, 0),
            "deployable_cash": round(deployable_cash, 0),
            "remaining_deployable_cash": round(rem_cash, 2),
            "planned_buy_total_cost": round(planned_buy_outlay_cny, 2),
            "need_transfer_cash": need_transfer_cash,
            "holding_count": len(holdings),
            "min_portfolio_count": min_portfolio_count,
            "portfolio_count_gap": portfolio_count_gap,
            "projected_holding_count": projected_holding_count,
            "remaining_portfolio_count_gap": remaining_portfolio_count_gap,
            "conditional_sell_proceeds": conditional_sell_proceeds,
            "conditional_reinvest_budget": conditional_reinvest_budget,
            "covered_l1_count": len(l1_mv_map),
            "roe_median": roe_median,
            "loss_holding_count": loss_count,
            "low_roe_holding_count": low_roe_count,
        },
        "sell_candidates": sell_candidates,
        "overweight_industries": overweight_industries,
        "add_candidates": add_candidates,
        "frozen_holdings": frozen_holdings,
        "new_buy_candidates": new_buy_candidates,
        "pending_verification": pending_verification,
        "excluded_candidates": excluded_candidates,
    }
    result["snapshot_hash"] = compute_inspection_snapshot_hash(result)
    return result


def compute_inspection_snapshot_hash(inspection: Dict[str, Any]) -> str:
    """Compute a deterministic digest of an inspection snapshot (excluding volatile inspected_at)."""
    canonical = {
        "account_id": inspection.get("account_id"),
        "params": inspection.get("params"),
        "overview": inspection.get("overview"),
        "sell_candidates": inspection.get("sell_candidates"),
        "overweight_industries": inspection.get("overweight_industries"),
        "add_candidates": inspection.get("add_candidates"),
        "frozen_holdings": inspection.get("frozen_holdings"),
        "new_buy_candidates": inspection.get("new_buy_candidates"),
        "pending_verification": inspection.get("pending_verification"),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


MAX_BRIDGE_RESPONSE_BYTES = 2_000_000


def _call_ai_engine(
    system_prompt: str,
    user_prompt: str,
    fallback_markdown: str,
) -> Dict[str, Any]:
    """
    Invoke read-only Antigravity host bridge if configured; otherwise return
    a deterministic rule-based Markdown fallback so callers never get a blank error.
    """
    bridge_url = os.environ.get("ANTIGRAVITY_BRIDGE_URL", "").strip()
    bridge_token = (
        os.environ.get("ANTIGRAVITY_BRIDGE_TOKEN", "").strip()
        or os.environ.get("AGY_BRIDGE_TOKEN", "").strip()
    )
    if not bridge_token:
        token_file_env = os.environ.get("AGY_BRIDGE_TOKEN_FILE", "").strip()
        token_file = Path(token_file_env) if token_file_env else (Path(PROJECT_ROOT) / "data/data_center/antigravity-bridge.token")
        if token_file.is_file():
            try:
                import sys as _sys
                if _sys.platform == "win32":
                    bridge_token = token_file.read_text(encoding="utf-8", errors="ignore").strip()
                else:
                    st = token_file.stat()
                    if st.st_uid == os.getuid() and (st.st_mode & 0o077) == 0:
                        bridge_token = token_file.read_text(encoding="utf-8", errors="ignore").strip()
                    else:
                        logger.warning("Refusing bridge token file with insecure owner/mode: %s (mode=%o)", token_file, st.st_mode & 0o777)
            except OSError:
                bridge_token = ""
    bridge_err: Optional[str] = None
    if bridge_url:
        try:
            payload = json.dumps({
                "system_prompt": system_prompt,
                "prompt": user_prompt,
                "read_only": True,
            }).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if bridge_token:
                headers["X-Bridge-Token"] = bridge_token
            req = urllib.request.Request(
                bridge_url,
                data=payload,
                headers=headers,
                method="POST",
            )
            bridge_host = (urllib.parse.urlparse(bridge_url).hostname or "").strip().lower()
            bridge_opener = (
                urllib.request.build_opener(urllib.request.ProxyHandler({}))
                if bridge_host in {"127.0.0.1", "localhost", "::1"}
                else urllib.request
            )
            with bridge_opener.open(req, timeout=130) if bridge_opener is not urllib.request else urllib.request.urlopen(req, timeout=130) as resp:
                raw_bytes = resp.read(MAX_BRIDGE_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_BRIDGE_RESPONSE_BYTES:
                    raise ValueError(f"bridge response exceeds {MAX_BRIDGE_RESPONSE_BYTES} bytes")
                body = json.loads(raw_bytes.decode("utf-8"))
                content = body.get("content") or body.get("response") or ""
                if content:
                    return {
                        "status": "success",
                        "engine": "antigravity_bridge",
                        "generated_at": sh_timestamp_str(),
                        "content": content,
                    }
        except Exception as exc:
            bridge_err = type(exc).__name__
            logger.warning("ANTIGRAVITY_BRIDGE_URL failed (%s), trying online LLM / fallback", bridge_err)

    online_err: Optional[str] = None
    try:
        from web.backend.services import sglang_client
        if sglang_client.get_online_llm_config() is not None:
            llm_res = sglang_client.chat_messages_online_sync(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                timeout=130,
            )
            return {
                "status": "success",
                "engine": f"online_llm:{llm_res['model']}",
                "generated_at": sh_timestamp_str(),
                "content": llm_res["content"],
            }
    except Exception as exc:
        online_err = type(exc).__name__
        logger.warning("Online LLM diagnosis failed (%s), falling back to deterministic summary", online_err)

    if online_err:
        reason = f"在线大模型调用失败：{online_err}"
    elif bridge_err:
        reason = f"Antigravity 桥接异常：{bridge_err}"
    else:
        reason = "未配置 Antigravity 桥接或 DeepSeek API Key，可在「系统设置 → 数据与运维」中填入 DeepSeek API Key 开启 AI 诊断"
    note = f"\n\n> 注：{reason}；以上为规则引擎生成的确定性摘要。"
    return {
        "status": "success",
        "engine": "rule_summary_fallback",
        "generated_at": sh_timestamp_str(),
        "content": fallback_markdown + note,
    }


def _safe_account_context(account_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Build a compact read-only account context for Watchlist / StockPool AI diagnosis."""
    if not account_id:
        return None
    try:
        snap = inspect_account(account_id=account_id)
        ov = snap.get("overview", {})
        overweight = [
            {"industry_l1": x.get("industry_l1"), "actual_pct": x.get("actual_pct"), "excess_pct": x.get("excess_pct")}
            for x in (snap.get("overweight_industries") or [])[:8]
        ]
        return {
            "account_id": account_id,
            "market_pb": ov.get("market_pb"),
            "market_pb_stale": ov.get("market_pb_stale"),
            "market_halted": ov.get("market_halted"),
            "target_pos_pct": ov.get("target_pos_pct"),
            "actual_pos_pct": ov.get("actual_pos_pct"),
            "total_assets": ov.get("total_assets"),
            "reserve_cash": ov.get("reserve_cash"),
            "effective_total_assets": ov.get("effective_total_assets"),
            "cash_balance": ov.get("cash_balance"),
            "deployable_cash": ov.get("deployable_cash"),
            "need_transfer_cash": ov.get("need_transfer_cash"),
            "holding_count": ov.get("holding_count"),
            "covered_l1_count": ov.get("covered_l1_count"),
            "overweight_industries": overweight,
        }
    except Exception as exc:
        logger.warning("Failed to build account context for %s: %s", account_id, exc)
        return None


def run_ai_diagnosis(inspection: Dict[str, Any]) -> Dict[str, Any]:
    """
    Generate read-only AI portfolio diagnosis & fundamental risk review from deterministic inspection JSON.
    """
    ov = inspection["overview"]
    compact_snapshot = {
        "account_id": inspection["account_id"],
        "params": inspection["params"],
        "overview": ov,
        "sell_candidates": inspection["sell_candidates"][:8],
        "overweight_industries": inspection["overweight_industries"][:8],
        "add_candidates": inspection["add_candidates"][:8],
        "frozen_holdings_count": len(inspection["frozen_holdings"]),
        "frozen_holdings_sample": inspection["frozen_holdings"][:6],
        "new_buy_candidates": inspection["new_buy_candidates"][:8],
    }

    system_prompt = (
        "你是齐东平《大数投资》体系的资深量化投研顾问（只读模式，不自动下单）。"
        "请基于传入的精确账户巡检 JSON 快照，输出结构化中文诊断报告（Markdown 格式），包含：\n"
        "1. **账户体检结论**：结合当前大盘整体 PB、目标仓位与实际仓位差、行业覆盖与超配、持仓 ROE 质量做出客观评价；\n"
        "2. **本周优先操作顺序**：按「先卖/减半 → 再补仓 → 后新行业建仓」给出可执行清单与金额纪律；\n"
        "3. **拟建仓/补仓标的排雷提示**：逐一点评前几只重点候选股的估值、ROE 合理性及需重点人工核查的基本面风险（周期拐点、商誉/质押、现金流等）；\n"
        "4. **低效/亏损老持仓处置建议**：提醒遵守大数不止损纪律、冻结补仓等待自然换血。\n"
        "要求：严谨、克制、直接引用快照中的精确数字，绝不编造未提供的数据。"
    )
    user_prompt = f"以下是账户 {inspection['account_id']} 的最新 4 步大数巡检快照：\n```json\n{json.dumps(compact_snapshot, ensure_ascii=False, indent=2)}\n```"

    reserve_note = (
        f"，场外备用金 ¥{ov['reserve_cash']:,.0f}，计仓总资金 ¥{ov['effective_total_assets']:,.0f}"
        + (f"，其中需转入 ¥{ov['need_transfer_cash']:,.0f}" if (ov.get("need_transfer_cash") or 0) > 0 else "")
        if (ov.get("reserve_cash") or 0) > 0
        else ""
    )
    fallback_lines = [
        f"### 账户 {inspection['account_id']} 大数巡检摘要（规则引擎自动生成）",
        f"- **大盘与仓位**：当前全市场整体 PB **{ov['market_pb']}**，目标仓位 **{ov['target_pos_pct']}%**，账户当前实际仓位 **{ov['actual_pos_pct']}%**（场内现金 ¥{ov['cash_balance']:,.0f}{reserve_note}，可新增额度 ¥{ov['deployable_cash']:,.0f}）。",
        f"- **持仓质量**：共持有 **{ov['holding_count']}** 只股票，覆盖 **{ov['covered_l1_count']}** 个一级行业，盈利股 ROE 中位数 **{ov['roe_median']}%**，亏损股 **{ov['loss_holding_count']}** 只、低 ROE（<{inspection['params']['min_roe_add']:g}%）**{ov['low_roe_holding_count']}** 只。",
        f"- **操作清单**：减半卖出候选 **{len(inspection['sell_candidates'])}** 只，超配行业 **{len(inspection['overweight_industries'])}** 个，达标补仓候选 **{len(inspection['add_candidates'])}** 只，冻结补仓 **{len(inspection['frozen_holdings'])}** 只，新行业建仓候选 **{len(inspection['new_buy_candidates'])}** 只。",
    ]
    out = _call_ai_engine(system_prompt, user_prompt, "\n".join(fallback_lines))
    out["snapshot_hash"] = inspection.get("snapshot_hash") or compute_inspection_snapshot_hash(inspection)
    return out


def run_watchlist_ai_diagnosis(
    items: List[Dict[str, Any]],
    account_id: Optional[str] = None,
    filter_summary: Optional[str] = None,
    total_count: Optional[int] = None,
    sort_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Generate read-only AI diagnosis for the user's current Watchlist view,
    cross-referenced with the active account's holdings/industry limits.
    """
    compact_items = []
    for row in items[:45]:
        compact_items.append({
            "ts_code": row.get("ts_code"),
            "name": row.get("name"),
            "industry_l1": row.get("industry_l1") or row.get("tdx_l1") or row.get("industry"),
            "price": row.get("price") if row.get("price") is not None else row.get("latest"),
            "pb": row.get("pb"),
            "pe_ttm": row.get("pe_ttm") if row.get("pe_ttm") is not None else row.get("pe"),
            "roe_ttm": row.get("roe_ttm"),
            "score": row.get("score"),
            "risk_level": row.get("risk_level"),
            "change_from_added_pct": row.get("change_from_added_pct"),
            "is_held": bool(row.get("is_held")),
            "note": (str(row.get("note") or "")[:60]) or None,
        })

    real_total = max(len(compact_items), int(total_count)) if total_count is not None else len(items)
    account_ctx = _safe_account_context(account_id)
    snapshot = {
        "total_in_view": real_total,
        "analyzed_sample_count": len(compact_items),
        "is_truncated_sample": real_total > len(compact_items),
        "sort_summary": sort_summary or "当前列表排序",
        "filter_summary": filter_summary or "全部自选",
        "account_context": account_ctx,
        "watchlist_items": compact_items,
    }

    system_prompt = (
        "你是齐东平《大数投资》体系的资深量化投研顾问（只读模式，不自动下单）。"
        "请基于用户当前【自选股跟踪】抽样快照与当前选中账户的行业/仓位上下文 JSON，输出结构化中文诊断报告（Markdown 格式，善用表格），包含：\n"
        "1. **自选池整体质量体检**：明确区分完整筛选总数（`total_in_view`）与本次抽样数（`analyzed_sample_count`），基于抽样样本评估估值水平、ROE 分布、行业集中度及与账户仓位/超配行业的匹配度；\n"
        "2. **优先击球区 Top 精选（建议优先关注/建仓）**：用表格挑出 5-8 只估值低（低 PB/PE）、ROE 达标、风险可控且不触碰账户超配行业的优质候选，说明入选依据；\n"
        "3. **自选清理/降级观察清单**：点名 ROE 偏低或亏损、估值偏高、高财务风险或与账户超配行业重复的标的，建议移出或降级；\n"
        "4. **基本面排雷与入场纪律**：列出重点候选股需人工核查的基本面要点（周期拐点、商誉/质押、现金流等）及分批建仓节奏。\n"
        "要求：严谨克制，直接引用 JSON 中的精确数据，绝不把抽样统计夸大为全量统计。"
    )
    user_prompt = f"以下是当前自选股跟踪快照：\n```json\n{json.dumps(snapshot, ensure_ascii=False, indent=2)}\n```"

    high_score = sum(1 for x in compact_items if (x.get("score") or 0) >= 80)
    high_roe = sum(1 for x in compact_items if x.get("roe_ttm") is not None and float(x["roe_ttm"]) >= 10)
    fallback_md = (
        f"### 自选股跟踪诊断摘要（规则引擎自动生成）\n"
        f"- **范围**：{snapshot['filter_summary']}，完整命中 **{real_total}** 只（按「{snapshot['sort_summary']}」抽样分析前 **{len(compact_items)}** 只）。\n"
        f"- **样本质量概览**：抽样样本中大数分 ≥80 共 **{high_score}** 只，ROE_TTM ≥10% 共 **{high_roe}** 只。\n"
        f"- **关联账户**：`{account_id or '未选择'}`。"
    )
    return _call_ai_engine(system_prompt, user_prompt, fallback_md)


def _normalize_l1_holding_count(raw: Any, has_account: bool) -> Optional[int]:
    if not has_account or raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw >= 0:
        return raw
    return None


def run_stock_pool_ai_diagnosis(
    items: List[Dict[str, Any]],
    account_id: Optional[str] = None,
    filter_summary: Optional[str] = None,
    total_count: Optional[int] = None,
    sort_summary: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Generate read-only AI diagnosis for the user's current filtered StockPool view,
    focusing on peer comparison, value-trap screening, and portfolio industry complementarity.
    """
    has_account = bool(str(account_id or "").strip())
    compact_items = []
    for row in items[:45]:
        compact_items.append({
            "ts_code": row.get("ts_code"),
            "name": row.get("name"),
            "industry_l1": row.get("industry_l1") or row.get("tdx_l1") or row.get("industry"),
            "score": row.get("score"),
            "latest": row.get("latest"),
            "pb": row.get("pb"),
            "pe_ttm": row.get("pe") if row.get("pe") is not None else row.get("pe_ttm"),
            "roe_ttm": row.get("roe_ttm"),
            "rise_from_1y_low_pct": row.get("rise_from_1y_low_pct"),
            "risk_level": row.get("risk_level"),
            "debt_ratio_pct": row.get("debt_ratio_pct"),
            "goodwill_intangibles_pct": row.get("goodwill_intangibles_pct"),
            "pledge_ratio_pct": (
                row.get("pledge_ratio_pct")
                if row.get("pledge_ratio_pct") is not None
                else row.get("controller_pledge_pct")
            ),
            "is_held": bool(row.get("is_held")),
            "in_watchlist": bool(row.get("in_watchlist")),
            "l1_holding_count": _normalize_l1_holding_count(row.get("l1_holding_count"), has_account),
        })

    real_total = max(len(compact_items), int(total_count)) if total_count is not None else len(items)
    account_ctx = _safe_account_context(account_id)
    snapshot = {
        "total_in_filter": real_total,
        "analyzed_sample_count": len(compact_items),
        "is_truncated_sample": real_total > len(compact_items),
        "sort_summary": sort_summary or "当前列表排序",
        "filter_summary": filter_summary or "当前估值选股池",
        "account_context": account_ctx,
        "candidates": compact_items,
    }

    system_prompt = (
        "你是齐东平《大数投资》体系的资深量化投研顾问（只读模式，不自动下单）。"
        "请基于用户当前【估值选股】抽样筛选池与当前选中账户上下文 JSON，输出结构化中文诊断报告（Markdown 格式，善用表格），包含：\n"
        "1. **当前筛选池结构画像**：明确区分完整命中总数（`total_in_filter`）与本次抽样数（`analyzed_sample_count`），总结抽样样本的行业分布、大数分/估值/ROE 质量，指出是否存在单一行业扎堆；\n"
        "2. **优中选优 Top 5–10 横向对比**：用 Markdown 表格横向对比最值得关注的头部标的（代码、名称、行业、大数分、PB/PE、ROE_TTM、风险等级、是否补齐账户空缺行业），给出核心理由；\n"
        "3. **低 PB 价值陷阱与财务排雷预警**：点名低估值但 ROE 偏低、处于周期高点、或存在高负债/高商誉/高质押风险的标的，提醒避坑；\n"
        "4. **落地行动建议**：区分「建议优先加入自选深度跟踪」与「结合当前账户可部署资金可小仓位试探」两类清单，并提示避开账户已超配行业。\n"
        "要求：严谨克制，直接引用 JSON 中的精确数据，绝不把抽样统计夸大为全量统计。"
    )
    user_prompt = f"以下是当前估值选股筛选池快照：\n```json\n{json.dumps(snapshot, ensure_ascii=False, indent=2)}\n```"

    low_risk = sum(1 for x in compact_items if x.get("risk_level") == "low")
    empty_l1 = sum(1 for x in compact_items if has_account and x.get("l1_holding_count") == 0)
    fallback_md = (
        f"### 估值选股池诊断摘要（规则引擎自动生成）\n"
        f"- **筛选条件**：{snapshot['filter_summary']}，完整命中 **{real_total}** 只（按「{snapshot['sort_summary']}」抽样分析前 **{len(compact_items)}** 只）。\n"
        f"- **样本结构概览**：抽样样本中低财务风险 **{low_risk}** 只，可补齐账户空缺一级行业 **{empty_l1}** 只。\n"
        f"- **关联账户**：`{account_id or '未选择'}`。"
    )
    return _call_ai_engine(system_prompt, user_prompt, fallback_md)
