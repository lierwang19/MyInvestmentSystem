# -*- coding: utf-8 -*-
"""
engine.py — 策略引擎核心
========================
三层架构:
  1. generate_signals()  — 信号生成 (候选资格)
  2. make_decisions()    — 持仓决策 (最终操作建议)
  3. run_strategy()      — 编排入口 (调用上面两层 + 写库)
  4. preview_strategy()  — 内存试算 (Dry-run，对比新旧配置差异，不写库)

当前实现: 大数投资 (dashu_v1 及衍生策略)
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from web.backend.config import resolve_db_path
from web.backend.time_utils import sh_date_str, sh_timestamp_str

logger = logging.getLogger(__name__)


# ===================== 数据结构 =====================

@dataclass
class Signal:
    ts_code: str
    name: str
    industry: str
    signal: str               # BUY_CANDIDATE / SELL_CANDIDATE / HOLD / SKIP
    score: Optional[float] = None
    pb: Optional[float] = None
    pe_ttm: Optional[float] = None
    pb_anchor: Optional[float] = None
    pb_ratio: Optional[float] = None
    rise_from_1y_low_pct: Optional[float] = None
    reason_code: str = ""
    reason_text: str = ""
    sell_ratio: float = 0.0   # matched sell ratio; non-zero only for SELL_CANDIDATE
    explain: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Decision:
    ts_code: str
    name: str
    industry: str
    action: str               # BUY / SELL / NO_ACTION
    quantity: int = 0
    reason_code: str = ""     # first_buy / add_position / sell_on_rise / blocked_by_cash / ...
    reason_text: str = ""
    blocked_by: Optional[str] = None  # None / cash / industry_limit / position_limit
    current_price: float = 0.0
    target_amount: float = 0.0
    industry_position_pct: float = 0.0
    total_position_pct: float = 0.0
    explain: Dict[str, Any] = field(default_factory=dict)
    priority: int = 0
    status: str = "pending"


@dataclass
class StrategyRunResult:
    strategy_id: str
    run_date: str
    run_id: int = 0
    signals: List[Signal] = field(default_factory=list)
    decisions: List[Decision] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None


# ===================== 配置与数据库读取 =====================

def load_strategy_config(config_path: str) -> Dict[str, Any]:
    """Load strategy YAML configuration."""
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _to_float(x) -> Optional[float]:
    try:
        if x is None:
            return None
        v = float(x)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError):
        return None


def _open_market_db_readonly(market_db_path: str) -> sqlite3.Connection:
    """只读 URI 打开 market.db，避免误写与异常分支连接泄漏。"""
    return sqlite3.connect(
        Path(market_db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15
    )


def _existing_tables(conn: sqlite3.Connection) -> set:
    return {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] if isinstance(r, (dict, sqlite3.Row)) else r[1] for r in rows}
    except sqlite3.Error:
        return set()


def _fetch_market_prices(market_db_path: str, ts_codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """
    从 market.db 查每只股票的最新收盘价和近一年最低价。
    优先读取正式表 market_raw_daily（多源按 priority DESC 去重），无数据或不存在时回退 daily_price。
    一年低点窗口以库内 MAX(trade_date) 为基准日回推 365 个自然日。
    返回: {ts_code: {close_price, min_1y_low, rise_from_1y_low_pct, trade_date}}
    """
    if not os.path.exists(market_db_path) or not ts_codes:
        return {}

    unique_codes = list(dict.fromkeys(str(c) for c in ts_codes if c))
    if not unique_codes:
        return {}

    result: Dict[str, Dict[str, Any]] = {}
    try:
        conn = _open_market_db_readonly(market_db_path)
    except sqlite3.Error as e:
        logger.warning(f"_fetch_market_prices 只读打开失败: {e}")
        return {}

    try:
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        tables = _existing_tables(conn)

        # 优先正式日线表 market_raw_daily，空表/不存在时无缝回退 daily_price
        price_table = None
        has_priority = False
        for candidate in ("market_raw_daily", "daily_price"):
            if candidate in tables:
                cnt_row = c.execute(f"SELECT MAX(trade_date) FROM {candidate}").fetchone()
                if cnt_row and cnt_row[0]:
                    price_table = candidate
                    has_priority = "priority" in _table_columns(conn, candidate)
                    base_date = str(cnt_row[0])[:10]
                    break
        if not price_table:
            return {}

        try:
            window_start = (
                datetime.strptime(base_date, "%Y-%m-%d") - timedelta(days=365)
            ).strftime("%Y-%m-%d")
        except ValueError:
            window_start = None

        # 按 400 只分批避免 SQLite 绑定变量上限
        for offset in range(0, len(unique_codes), 400):
            batch = unique_codes[offset:offset + 400]
            placeholders = ",".join("?" * len(batch))

            if has_priority:
                c.execute(f"""
                    SELECT ts_code, close, trade_date FROM (
                        SELECT ts_code, close, trade_date,
                               ROW_NUMBER() OVER (
                                   PARTITION BY ts_code
                                   ORDER BY trade_date DESC, priority DESC
                               ) AS rn
                        FROM {price_table}
                        WHERE ts_code IN ({placeholders}) AND close > 0
                    ) WHERE rn = 1
                """, batch)
            else:
                c.execute(f"""
                    SELECT dp.ts_code, dp.close, dp.trade_date
                    FROM {price_table} dp
                    INNER JOIN (
                        SELECT ts_code, MAX(trade_date) AS max_date
                        FROM {price_table}
                        WHERE ts_code IN ({placeholders})
                        GROUP BY ts_code
                    ) latest ON dp.ts_code = latest.ts_code AND dp.trade_date = latest.max_date
                """, batch)
            for row in c.fetchall():
                v = _to_float(row["close"])
                if v and v > 0:
                    result[row["ts_code"]] = {
                        "close_price": v,
                        "trade_date": str(row["trade_date"])[:10] if row["trade_date"] else base_date,
                    }

            if window_start is not None:
                c.execute(f"""
                    SELECT ts_code, MIN(low) AS min_1y_low
                    FROM {price_table}
                    WHERE ts_code IN ({placeholders})
                      AND trade_date >= ?
                      AND low > 0
                    GROUP BY ts_code
                """, [*batch, window_start])
            else:
                c.execute(f"""
                    SELECT ts_code, MIN(low) AS min_1y_low
                    FROM {price_table}
                    WHERE ts_code IN ({placeholders})
                      AND trade_date >= date('now', '-365 days')
                      AND low > 0
                    GROUP BY ts_code
                """, batch)

            for row in c.fetchall():
                ts = row["ts_code"]
                min_low = _to_float(row["min_1y_low"])
                if ts in result and min_low and min_low > 0:
                    close = result[ts]["close_price"]
                    rise_pct = round((close - min_low) / min_low * 100, 2)
                    result[ts]["min_1y_low"] = min_low
                    result[ts]["rise_from_1y_low_pct"] = rise_pct
    except Exception as e:
        logger.warning(f"_fetch_market_prices 失败: {e}")
    finally:
        conn.close()

    return result


def _load_pb_anchors(project_root: str) -> Tuple[Dict[str, float], float]:
    """从 config/scoring.yaml 读取行业 PB 锚点（anchor_industry → 锚点值）与默认值。"""
    try:
        scoring_path = os.path.join(project_root, "config", "scoring.yaml")
        with open(scoring_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        pb_cfg = cfg.get("positives", {}).get("pb", {})
        anchors = {str(k): float(v) for k, v in (pb_cfg.get("anchors_by_industry") or {}).items()}
        return anchors, float(pb_cfg.get("anchor_default", 1.0))
    except Exception as e:
        logger.warning(f"加载 scoring.yaml PB 锚点失败: {e}")
        return {}, 1.0


def _fetch_valuation_snapshot(market_db_path: str, ts_codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """从 market.db 取每只股票最近一期的 pb/pe_ttm。

    优先级：market_valuation（正式全市场表）→ daily_valuation → daily_snapshot；
    全部只读、失败不抛出。
    返回: {ts_code: {"pb": float|None, "pe_ttm": float|None, "pe_is_loss": bool}}
    """
    if not os.path.exists(market_db_path) or not ts_codes:
        return {}

    unique_codes = list(dict.fromkeys(str(c) for c in ts_codes if c))
    if not unique_codes:
        return {}

    result: Dict[str, Dict[str, Any]] = {}
    try:
        conn = _open_market_db_readonly(market_db_path)
    except sqlite3.Error as e:
        logger.warning(f"_fetch_valuation_snapshot 只读打开失败: {e}")
        return result

    try:
        tables = _existing_tables(conn)
        for table in ("market_valuation", "daily_valuation", "daily_snapshot"):
            if table not in tables:
                continue
            cols = _table_columns(conn, table)
            has_pe_status = "pe_status" in cols
            select_extra = ", v.pe_status" if has_pe_status else ""

            for offset in range(0, len(unique_codes), 400):
                batch = unique_codes[offset:offset + 400]
                placeholders = ",".join("?" * len(batch))
                try:
                    rows = conn.execute(f"""
                        SELECT v.ts_code, v.pb, v.pe_ttm{select_extra}
                        FROM {table} v
                        INNER JOIN (
                            SELECT ts_code, MAX(trade_date) AS max_date
                            FROM {table}
                            WHERE ts_code IN ({placeholders})
                            GROUP BY ts_code
                        ) m ON v.ts_code = m.ts_code AND v.trade_date = m.max_date
                    """, batch).fetchall()
                except sqlite3.Error as e:
                    logger.warning(f"读取 {table} 估值失败: {e}")
                    rows = []

                for r in rows:
                    code = str(r[0])
                    pb_v = _to_float(r[1])
                    pe_v = _to_float(r[2])
                    pe_status = str(r[3]) if has_pe_status and len(r) > 3 and r[3] is not None else ""
                    cur = result.setdefault(code, {})
                    if cur.get("pb") is None and pb_v is not None:
                        cur["pb"] = pb_v
                    if cur.get("pe_ttm") is None and pe_v is not None:
                        cur["pe_ttm"] = pe_v
                    if has_pe_status and pe_status == "not_applicable":
                        cur["pe_is_loss"] = True
                    elif pe_v is not None and pe_v <= 0:
                        cur.setdefault("pe_is_loss", True)
    finally:
        conn.close()

    return result


def _fetch_market_pb(market_db_path: str) -> Tuple[Optional[float], str, Optional[str]]:
    """读取全市场最新 PB：优先正式整体估值表 market_aggregate_current，回退 market_monthly。

    返回: (market_pb, source_label, trade_date)
    """
    if not os.path.exists(market_db_path):
        return None, "none", None

    try:
        conn = _open_market_db_readonly(market_db_path)
    except sqlite3.Error as e:
        logger.warning(f"_fetch_market_pb 只读打开失败: {e}")
        return None, "none", None

    try:
        conn.row_factory = sqlite3.Row
        tables = _existing_tables(conn)

        if "market_aggregate_current" in tables and "market_aggregate_run" in tables:
            try:
                row = conn.execute("""
                    SELECT c.trade_date, r.payload
                    FROM market_aggregate_current c
                    JOIN market_aggregate_run r ON r.id = c.run_id
                    ORDER BY c.trade_date DESC LIMIT 1
                """).fetchone()
                if row and row["payload"]:
                    payload = json.loads(row["payload"])
                    pb_val = _to_float(payload.get("pb"))
                    if pb_val and pb_val > 0:
                        return round(pb_val, 4), "market_aggregate", str(row["trade_date"])[:10]
            except Exception as e:
                logger.warning(f"读取 market_aggregate_current 失败，回退 market_monthly: {e}")

        if "market_monthly" in tables:
            try:
                cols = _table_columns(conn, "market_monthly")
                date_col = "trade_date" if "trade_date" in cols else "year_month"
                row = conn.execute(f"""
                    SELECT pb_close, {date_col} AS ref_date
                    FROM market_monthly
                    ORDER BY year_month DESC LIMIT 1
                """).fetchone()
                if row:
                    pb_val = _to_float(row["pb_close"])
                    if pb_val and pb_val > 0:
                        return round(pb_val, 4), "market_monthly", str(row["ref_date"])[:10]
            except Exception as e:
                logger.warning(f"读取 market_monthly 失败: {e}")
    finally:
        conn.close()

    return None, "none", None


def _fetch_risk_flags(conn_user: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """读取 user_data.db 的 risk_flags 表（如不存在则返回空字典）。"""
    tables = _existing_tables(conn_user)
    if "risk_flags" not in tables:
        return {}
    try:
        cols = _table_columns(conn_user, "risk_flags")
        wanted = [
            col for col in (
                "ts_code", "risk_level", "is_st", "has_major_event",
                "ok_debt", "ok_goodwill", "ok_pledge", "negative_count"
            )
            if col in cols
        ]
        if "ts_code" not in wanted:
            return {}
        rows = conn_user.execute(f"SELECT {', '.join(wanted)} FROM risk_flags").fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            d = dict(r) if isinstance(r, sqlite3.Row) else dict(zip(wanted, r))
            out[str(d["ts_code"])] = d
        return out
    except sqlite3.Error as e:
        logger.warning(f"读取 risk_flags 失败: {e}")
        return {}


def _fetch_recent_sell_counts(conn_user: sqlite3.Connection, account_id: str, run_date: str) -> Dict[str, int]:
    """统计该账户过去 365 天内各持仓股已执行的 SELL 次数，用于防重复触发同一止盈档位。"""
    if not account_id or "transactions" not in _existing_tables(conn_user):
        return {}
    try:
        try:
            cutoff = (datetime.strptime(run_date[:10], "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
        except ValueError:
            cutoff = "1900-01-01"
        rows = conn_user.execute("""
            SELECT ts_code, COUNT(*) AS cnt
            FROM transactions
            WHERE account_id = ? AND trans_type = 'SELL' AND date >= ?
            GROUP BY ts_code
        """, (account_id, cutoff)).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}
    except sqlite3.Error:
        return {}


# ===================== 第一层: 信号生成 =====================

def generate_signals(
    strategy_config: Dict[str, Any],
    market_data: List[Dict[str, Any]],
    holdings_map: Dict[str, Dict[str, Any]],
    market_pb: Optional[float] = None,
    run_date: str = "",
    risk_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Signal]:
    """
    Generate signals for each stock based on strategy rules.

    Args:
        strategy_config: Parsed dashu_v1.yaml config
        market_data: List of dicts from stock_pool or market_enriched
        holdings_map: {ts_code: {quantity, cost_price, ...}} current holdings
        market_pb: Current market-wide PB (if available)
        run_date: Date string for the run
        risk_map: Optional {ts_code: risk_flag_dict} for negative risk filtering

    Returns:
        List of Signal objects
    """
    buy_rules = strategy_config.get("buy_rules", {})
    sell_rules = strategy_config.get("sell_rules", {})
    other_rules = strategy_config.get("other_rules", {}) or {}
    entry = buy_rules.get("entry", {})

    max_pb = float(entry.get("max_pb", 2.0))
    max_pe = float(entry.get("max_pe", 20.0))
    market_pb_halt = float(entry.get("market_pb_halt", 2.5))
    min_score = _to_float(entry.get("min_score"))

    no_chase_rise = bool(other_rules.get("no_chase_rise", False))
    max_chase_rise_pct = float(other_rules.get("max_chase_rise_pct", 50.0))

    sell_method = sell_rules.get("method", "from_1y_low")
    sell_thresholds = sell_rules.get(sell_method, {}).get("thresholds", [])

    market_halted = bool(market_pb is not None and market_pb > market_pb_halt)
    risk_lookup = risk_map or {}

    signals: List[Signal] = []

    for row in market_data:
        ts_code = str(row.get("ts_code", ""))
        name = str(row.get("name", ""))
        industry = str(row.get("industry", ""))
        pb = _to_float(row.get("pb"))
        pe_ttm = _to_float(row.get("pe_ttm") if row.get("pe_ttm") is not None else row.get("pe"))
        anchor_pb = _to_float(row.get("anchor_pb") if row.get("anchor_pb") is not None else row.get("pb_anchor"))
        score = _to_float(row.get("score"))
        rise_pct = _to_float(row.get("rise_from_1y_low_pct"))
        close_price = _to_float(row.get("close_price"))
        pe_is_loss = bool(row.get("pe_is_loss")) or (pe_ttm is not None and pe_ttm <= 0)
        risk_info = risk_lookup.get(ts_code, {})

        pb_ratio = None
        if pb is not None and anchor_pb is not None and anchor_pb > 0:
            pb_ratio = round(pb / anchor_pb, 3)

        explain: Dict[str, Any] = {
            "pb": pb,
            "pe_ttm": pe_ttm,
            "pe_is_loss": pe_is_loss,
            "pb_anchor": anchor_pb,
            "pb_ratio": pb_ratio,
            "score": score,
            "rise_from_1y_low_pct": rise_pct,
            "close_price": close_price,
            "market_pb": market_pb,
            "risk_level": risk_info.get("risk_level"),
            "is_st": bool(risk_info.get("is_st")),
            "has_major_event": bool(risk_info.get("has_major_event")),
        }

        is_held = ts_code in holdings_map

        # ── 持仓路径（优先处理，避免被误判为新买入候选）──
        if is_held:
            held_info = holdings_map.get(ts_code) or {}
            if held_info.get("recent_sell_count"):
                explain["recent_sell_count"] = int(held_info["recent_sell_count"])

            if rise_pct is not None:
                matched_threshold = None
                gain_basis_pct = rise_pct
                if sell_method == "from_buy_pb":
                    cost_price = _to_float(held_info.get("cost_price"))
                    if cost_price and cost_price > 0 and close_price and close_price > 0:
                        gain_basis_pct = (close_price - cost_price) / cost_price * 100.0
                    stored_buy_pb = float(held_info.get("buy_pb") or 0.0)
                    if stored_buy_pb > 0:
                        holding_pb = stored_buy_pb
                    else:
                        holding_pb = pb
                        pb_text = f"{pb:.2f}" if pb is not None else "缺失"
                        logger.warning(
                            f"{ts_code}: buy_pb 未记录，用当前 PB={pb_text} 近似分桶（建议补录首买 PB）"
                        )
                    for th in sorted(sell_thresholds, key=lambda t: float(t.get("buy_pb_max", 99))):
                        if holding_pb is not None and holding_pb <= float(th.get("buy_pb_max", 99)):
                            if gain_basis_pct is not None and gain_basis_pct >= float(th.get("rise_pct", 100)):
                                matched_threshold = th
                            break
                else:
                    triggered_tier = float(held_info.get("max_triggered_sell_tier") or 0.0)
                    for th in sorted(sell_thresholds, key=lambda t: float(t.get("rise_pct", 100)), reverse=True):
                        threshold_pct = float(th.get("rise_pct", 100))
                        if rise_pct >= threshold_pct:
                            if threshold_pct > triggered_tier:
                                matched_threshold = th
                            break

                if matched_threshold is not None:
                    threshold_pct = float(matched_threshold.get("rise_pct", 100))
                    sell_ratio = float(matched_threshold.get("sell_ratio", 0.5))
                    if sell_method == "from_buy_pb":
                        reason_text = (
                            f"PB桶≤{matched_threshold.get('buy_pb_max')},"
                            f"涨幅{gain_basis_pct:.1f}%≥{threshold_pct}%,卖出{int(sell_ratio*100)}%"
                        )
                    else:
                        reason_text = f"离一年低点涨幅{rise_pct:.1f}%已达{threshold_pct}%阈值,卖出{int(sell_ratio*100)}%"
                    signals.append(Signal(
                        ts_code=ts_code, name=name, industry=industry,
                        signal="SELL_CANDIDATE",
                        score=score, pb=pb, pe_ttm=pe_ttm,
                        pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                        rise_from_1y_low_pct=rise_pct,
                        reason_code="sell_on_rise",
                        reason_text=reason_text,
                        sell_ratio=sell_ratio,
                        explain={
                            **explain,
                            "sell_threshold_pct": threshold_pct,
                            "sell_ratio": sell_ratio,
                            "sell_method": sell_method,
                            "gain_basis_pct": round(gain_basis_pct, 2) if gain_basis_pct is not None else None,
                        },
                    ))
                else:
                    signals.append(Signal(
                        ts_code=ts_code, name=name, industry=industry,
                        signal="HOLD",
                        score=score, pb=pb, pe_ttm=pe_ttm,
                        pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                        rise_from_1y_low_pct=rise_pct,
                        reason_code="holding",
                        reason_text="持有中，未达到卖出阈值",
                        explain=explain,
                    ))
            else:
                signals.append(Signal(
                    ts_code=ts_code, name=name, industry=industry,
                    signal="HOLD",
                    score=score, pb=pb, pe_ttm=pe_ttm,
                    pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                    rise_from_1y_low_pct=None,
                    reason_code="holding_no_rise_data",
                    reason_text="持有中，暂无一年低点数据，跳过卖出判断",
                    explain=explain,
                ))
            continue

        # ── 买入信号判断 ──
        if market_halted:
            signals.append(Signal(
                ts_code=ts_code, name=name, industry=industry,
                signal="SKIP",
                score=score, pb=pb, pe_ttm=pe_ttm,
                pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                rise_from_1y_low_pct=rise_pct,
                reason_code="market_pb_halt",
                reason_text=f"市场PB({market_pb:.2f})超过{market_pb_halt}，暂停买入",
                explain=explain,
            ))
            continue

        # 风险标记过滤（高风险 / ST / 重大事项禁止新建仓）
        if risk_info:
            if risk_info.get("is_st") or risk_info.get("has_major_event") or risk_info.get("risk_level") == "high":
                reasons = []
                if risk_info.get("is_st"):
                    reasons.append("ST股")
                if risk_info.get("has_major_event"):
                    reasons.append("重大负面事件")
                if risk_info.get("risk_level") == "high":
                    reasons.append("高风险排雷拦截")
                signals.append(Signal(
                    ts_code=ts_code, name=name, industry=industry,
                    signal="SKIP",
                    score=score, pb=pb, pe_ttm=pe_ttm,
                    pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                    rise_from_1y_low_pct=rise_pct,
                    reason_code="risk_rejected",
                    reason_text="风险拦截: " + "、".join(reasons),
                    explain=explain,
                ))
                continue

        # 最低评分门槛（如策略配置显式指定）
        if min_score is not None and (score is None or score < min_score):
            signals.append(Signal(
                ts_code=ts_code, name=name, industry=industry,
                signal="SKIP",
                score=score, pb=pb, pe_ttm=pe_ttm,
                pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                rise_from_1y_low_pct=rise_pct,
                reason_code="score_below_min",
                reason_text=f"评分({'N/A' if score is None else f'{score:.1f}'})低于门槛{min_score:.0f}",
                explain=explain,
            ))
            continue

        # 不追涨规则（显式开启且离一年低点涨幅超过上限）
        if no_chase_rise and rise_pct is not None and rise_pct > max_chase_rise_pct:
            signals.append(Signal(
                ts_code=ts_code, name=name, industry=industry,
                signal="SKIP",
                score=score, pb=pb, pe_ttm=pe_ttm,
                pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                rise_from_1y_low_pct=rise_pct,
                reason_code="no_chase_rise",
                reason_text=f"不追涨拦截: 离一年低点已涨{rise_pct:.1f}%>{max_chase_rise_pct:.0f}%",
                explain=explain,
            ))
            continue

        # Check PB/PE entry conditions
        pb_ok = pb is not None and 0 < pb < max_pb
        pe_ok = (not pe_is_loss) and pe_ttm is not None and 0 < pe_ttm < max_pe

        if pb_ok and pe_ok:
            signals.append(Signal(
                ts_code=ts_code, name=name, industry=industry,
                signal="BUY_CANDIDATE",
                score=score, pb=pb, pe_ttm=pe_ttm,
                pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                rise_from_1y_low_pct=rise_pct,
                reason_code="entry_qualified",
                reason_text=f"PB={pb:.2f}<{max_pb}, PE={pe_ttm:.1f}<{max_pe}",
                explain=explain,
            ))
        else:
            skip_reasons = []
            if not pb_ok:
                skip_reasons.append(f"PB={'N/A' if pb is None else f'{pb:.2f}'}不满足(0~{max_pb})")
            if not pe_ok:
                if pe_is_loss:
                    skip_reasons.append("亏损股(PE≤0)")
                else:
                    skip_reasons.append(f"PE={'N/A' if pe_ttm is None else f'{pe_ttm:.1f}'}≥{max_pe}")
            signals.append(Signal(
                ts_code=ts_code, name=name, industry=industry,
                signal="SKIP",
                score=score, pb=pb, pe_ttm=pe_ttm,
                pb_anchor=anchor_pb, pb_ratio=pb_ratio,
                rise_from_1y_low_pct=rise_pct,
                reason_code="entry_failed",
                reason_text="; ".join(skip_reasons),
                explain=explain,
            ))

    return signals


# ===================== 第二层: 持仓决策 =====================

def make_decisions(
    strategy_config: Dict[str, Any],
    signals: List[Signal],
    holdings: List[Dict[str, Any]],
    account: Dict[str, Any],
    run_date: str = "",
) -> List[Decision]:
    """
    Convert signals into actionable decisions, considering:
    - Current holdings and positions
    - Cash balance (optionally reinvesting sell proceeds when other_rules.reinvest_sell_proceeds=true)
    - Industry limits
    - Total position limits

    Priority semantics:
    - Larger `priority` value means higher priority (matches SQL `ORDER BY priority DESC`
      and Python `-d.priority`), fixing the historical priority inversion bug.
    """
    buy_rules = strategy_config.get("buy_rules", {})
    limits = buy_rules.get("position_limits", {})
    batch_cfg = buy_rules.get("batch", {})
    entry_cfg = buy_rules.get("entry", {})
    other_rules = strategy_config.get("other_rules", {}) or {}

    max_industry_pct = float(limits.get("max_industry_pct", 3.0))
    max_total_pct = float(limits.get("max_total_position_pct", 66.7))
    max_pb = float(entry_cfg.get("max_pb", 2.0))
    max_pe = float(entry_cfg.get("max_pe", 20.0))

    high_pb_threshold = float(batch_cfg.get("high_pb_threshold", 1.5))
    high_pb_drop_pct = float(batch_cfg.get("high_pb_drop_pct", 20.0))
    low_pb_drop_pct = float(batch_cfg.get("low_pb_drop_pct", 10.0))

    reinvest_sell_proceeds = bool(other_rules.get("reinvest_sell_proceeds", False))

    cash = float(account.get("cash_balance", 0))
    total_assets = float(account.get("total_assets", 0))
    if total_assets <= 0:
        total_assets = cash

    holdings_by_code: Dict[str, Dict[str, Any]] = {}
    industry_mv: Dict[str, float] = {}
    total_mv = 0.0

    for h in holdings:
        ts = str(h.get("ts_code", ""))
        mv = float(h.get("market_value", 0))
        ind = str(h.get("industry", ""))
        holdings_by_code[ts] = h
        industry_mv[ind] = industry_mv.get(ind, 0.0) + mv
        total_mv += mv

    total_position_pct = (total_mv / total_assets * 100) if total_assets > 0 else 0.0

    decisions: List[Decision] = []
    rank_counter = 0

    def _next_priority() -> int:
        nonlocal rank_counter
        rank_counter += 1
        return max(1, 100000 - rank_counter)

    # ── 阶段 1: 先处理所有卖出信号（按涨幅降序）──
    sell_signals = sorted(
        [s for s in signals if s.signal == "SELL_CANDIDATE"],
        key=lambda s: -(s.rise_from_1y_low_pct or 0.0),
    )
    for sig in sell_signals:
        held = holdings_by_code.get(sig.ts_code)
        if not held:
            continue

        qty = int(held.get("quantity", 0))
        if qty <= 0:
            continue

        sell_ratio = sig.sell_ratio if sig.sell_ratio > 0 else 0.5
        sell_qty = (int(qty * sell_ratio) // 100) * 100
        if sell_qty > qty:
            sell_qty = qty
        if sell_qty < qty:
            sell_qty = (sell_qty // 100) * 100
            if sell_qty == 0:
                sell_qty = qty

        current_price = float(held.get("current_price", held.get("cost_price", 0)))
        ind = sig.industry
        ind_mv_before = industry_mv.get(ind, 0.0)
        ind_pct_before = (ind_mv_before / total_assets * 100) if total_assets > 0 else 0.0
        total_pct_before = total_position_pct

        sell_amount = round(sell_qty * current_price, 2)
        est_comm = max(round(sell_amount * 0.0003, 2), 5.0) if sell_amount > 0 else 0.0
        est_tax = round(sell_amount * 0.001, 2)
        est_net_proceeds = max(sell_amount - est_comm - est_tax, 0.0)

        post_ind_pct = (max(ind_mv_before - sell_amount, 0.0) / total_assets * 100) if total_assets > 0 else 0.0
        post_total_pct = (max(total_mv - sell_amount, 0.0) / total_assets * 100) if total_assets > 0 else 0.0

        decisions.append(Decision(
            ts_code=sig.ts_code,
            name=sig.name,
            industry=ind,
            action="SELL",
            quantity=sell_qty,
            reason_code="sell_on_rise",
            reason_text=sig.reason_text,
            current_price=current_price,
            target_amount=sell_amount,
            industry_position_pct=round(ind_pct_before, 2),
            total_position_pct=round(total_pct_before, 2),
            explain={
                **sig.explain,
                "sell_ratio": sell_ratio,
                "current_qty": qty,
                "sell_qty": sell_qty,
                "estimated_fee": round(est_comm + est_tax, 2),
                "estimated_net_proceeds": round(est_net_proceeds, 2),
                "post_industry_position_pct": round(post_ind_pct, 2),
                "post_total_position_pct": round(post_total_pct, 2),
                "max_industry_pct": max_industry_pct,
                "max_total_position_pct": max_total_pct,
            },
            priority=_next_priority(),
        ))

        if reinvest_sell_proceeds and sell_amount > 0:
            cash += est_net_proceeds
            industry_mv[ind] = max(industry_mv.get(ind, 0.0) - sell_amount, 0.0)
            total_mv = sum(industry_mv.values())
            total_position_pct = (total_mv / total_assets * 100) if total_assets > 0 else 0.0

    # ── 阶段 2: 新建仓买入（按综合分降序、PB/锚点升序优先配置高胜算标的）──
    buy_signals = sorted(
        [s for s in signals if s.signal == "BUY_CANDIDATE"],
        key=lambda s: (
            -(s.score if s.score is not None else -1.0),
            s.pb_ratio if s.pb_ratio is not None else 999.0,
            s.pb if s.pb is not None else 999.0,
        ),
    )

    for sig in buy_signals:
        ind = sig.industry
        ind_mv = industry_mv.get(ind, 0.0)
        ind_pct = (ind_mv / total_assets * 100) if total_assets > 0 else 0.0

        base_explain = {
            **sig.explain,
            "max_industry_pct": max_industry_pct,
            "max_total_position_pct": max_total_pct,
            "cash_before": round(cash, 2),
        }

        if ind_pct >= max_industry_pct:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="blocked_by_industry",
                reason_text=f"行业{ind}仓位{ind_pct:.1f}%已达上限{max_industry_pct}%",
                blocked_by="industry_limit",
                current_price=_to_float(sig.explain.get("close_price")) or 0.0,
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        if total_position_pct >= max_total_pct:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="blocked_by_position",
                reason_text=f"总仓位{total_position_pct:.1f}%已达上限{max_total_pct}%",
                blocked_by="position_limit",
                current_price=_to_float(sig.explain.get("close_price")) or 0.0,
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        current_price = _to_float(sig.explain.get("close_price"))
        if not current_price or current_price <= 0:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="no_price",
                reason_text="无最新收盘价，无法计算买入股数",
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        available_for_industry = max(total_assets * max_industry_pct / 100 - ind_mv, 0.0)
        available_for_total = max(total_assets * max_total_pct / 100 - total_mv, 0.0)
        if cash <= 0:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="blocked_by_cash",
                reason_text=f"现金不足(¥{cash:.0f})",
                blocked_by="cash",
                current_price=current_price,
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        buy_budget = min(available_for_industry, available_for_total, cash)
        buy_qty = int(buy_budget / current_price / 100) * 100
        if buy_qty <= 0:
            lot_cost = 100 * current_price
            new_ind_pct = ((ind_mv + lot_cost) / total_assets * 100) if total_assets > 0 else 0.0
            new_total_pct = ((total_mv + lot_cost) / total_assets * 100) if total_assets > 0 else 0.0
            if cash < lot_cost:
                decisions.append(Decision(
                    ts_code=sig.ts_code, name=sig.name, industry=ind,
                    action="NO_ACTION",
                    reason_code="blocked_by_cash",
                    reason_text=f"现金不足一手(¥{cash:.0f} < ¥{lot_cost:.0f})",
                    blocked_by="cash",
                    current_price=current_price,
                    industry_position_pct=round(ind_pct, 2),
                    total_position_pct=round(total_position_pct, 2),
                    explain=base_explain,
                ))
                continue
            if total_assets > 0 and new_ind_pct > max_industry_pct:
                decisions.append(Decision(
                    ts_code=sig.ts_code, name=sig.name, industry=ind,
                    action="NO_ACTION",
                    reason_code="blocked_by_industry",
                    reason_text=(
                        f"预算不足一手，强买一手将突破行业上限: "
                        f"{ind} {new_ind_pct:.1f}%>{max_industry_pct}%"
                    ),
                    blocked_by="industry_limit",
                    current_price=current_price,
                    industry_position_pct=round(ind_pct, 2),
                    total_position_pct=round(total_position_pct, 2),
                    explain=base_explain,
                ))
                continue
            if total_assets > 0 and new_total_pct > max_total_pct:
                decisions.append(Decision(
                    ts_code=sig.ts_code, name=sig.name, industry=ind,
                    action="NO_ACTION",
                    reason_code="blocked_by_position",
                    reason_text=(
                        f"预算不足一手，强买一手将突破总仓位上限: "
                        f"{new_total_pct:.1f}%>{max_total_pct}%"
                    ),
                    blocked_by="position_limit",
                    current_price=current_price,
                    industry_position_pct=round(ind_pct, 2),
                    total_position_pct=round(total_position_pct, 2),
                    explain=base_explain,
                ))
                continue
            buy_qty = 100

        buy_amount = round(buy_qty * current_price, 2)
        buy_fee = max(round(buy_amount * 0.0003, 2), 5.0)
        if buy_amount > cash:
            buy_qty = int(cash / current_price / 100) * 100
            if buy_qty <= 0:
                continue
            buy_amount = round(buy_qty * current_price, 2)
            buy_fee = max(round(buy_amount * 0.0003, 2), 5.0)

        reason_text = f"首次建仓: PB={sig.pb:.2f}, PE={sig.pe_ttm:.1f}" if sig.pb and sig.pe_ttm else "首次建仓"

        post_ind_pct = ((ind_mv + buy_amount) / total_assets * 100) if total_assets > 0 else 0.0
        post_total_pct = ((total_mv + buy_amount) / total_assets * 100) if total_assets > 0 else 0.0

        decisions.append(Decision(
            ts_code=sig.ts_code,
            name=sig.name,
            industry=ind,
            action="BUY",
            quantity=buy_qty,
            reason_code="first_buy",
            reason_text=reason_text,
            current_price=current_price,
            target_amount=buy_amount,
            industry_position_pct=round(ind_pct, 2),
            total_position_pct=round(total_position_pct, 2),
            explain={
                **base_explain,
                "buy_budget": round(buy_budget, 2),
                "buy_qty": buy_qty,
                "estimated_fee": buy_fee,
                "cash_after": round(max(cash - buy_amount - buy_fee, 0.0), 2),
                "post_industry_position_pct": round(post_ind_pct, 2),
                "post_total_position_pct": round(post_total_pct, 2),
            },
            priority=_next_priority(),
        ))

        cash -= buy_amount + buy_fee
        industry_mv[ind] = industry_mv.get(ind, 0.0) + buy_amount
        total_mv = sum(industry_mv.values())
        total_position_pct = (total_mv / total_assets * 100) if total_assets > 0 else 0.0

    # ── 阶段 3: 持仓分批加仓（HOLD）──
    hold_signals = [s for s in signals if s.signal == "HOLD"]
    for sig in hold_signals:
        held = holdings_by_code.get(sig.ts_code)
        if not held:
            continue
        if sig.pb is None or sig.pb <= 0 or sig.pb >= max_pb:
            continue
        if sig.pe_ttm is None or sig.pe_ttm <= 0 or sig.pe_ttm >= max_pe:
            continue
        if sig.explain.get("pe_is_loss"):
            continue

        current_price = _to_float(sig.explain.get("close_price"))
        if not current_price or current_price <= 0:
            continue

        cost_price = float(held.get("cost_price", 0))
        if cost_price <= 0:
            continue

        required_drop_pct = high_pb_drop_pct if (sig.pb > high_pb_threshold) else low_pb_drop_pct
        actual_drop_pct = (cost_price - current_price) / cost_price * 100
        if actual_drop_pct < required_drop_pct:
            continue

        ind = sig.industry
        ind_mv = industry_mv.get(ind, 0.0)
        ind_pct = (ind_mv / total_assets * 100) if total_assets > 0 else 0.0
        base_explain = {
            **sig.explain,
            "cost_price": cost_price,
            "actual_drop_pct": round(actual_drop_pct, 2),
            "required_drop_pct": required_drop_pct,
            "max_industry_pct": max_industry_pct,
            "max_total_position_pct": max_total_pct,
            "cash_before": round(cash, 2),
        }

        if ind_pct >= max_industry_pct:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="blocked_by_industry",
                reason_text=f"加仓被行业仓位限制: {ind} {ind_pct:.1f}%≥{max_industry_pct}%",
                blocked_by="industry_limit",
                current_price=current_price,
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        if total_position_pct >= max_total_pct:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="blocked_by_position",
                reason_text=f"加仓被总仓位限制: {total_position_pct:.1f}%≥{max_total_pct}%",
                blocked_by="position_limit",
                current_price=current_price,
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        if cash <= 0:
            decisions.append(Decision(
                ts_code=sig.ts_code, name=sig.name, industry=ind,
                action="NO_ACTION",
                reason_code="blocked_by_cash",
                reason_text=f"现金不足(¥{cash:.0f})",
                blocked_by="cash",
                current_price=current_price,
                industry_position_pct=round(ind_pct, 2),
                total_position_pct=round(total_position_pct, 2),
                explain=base_explain,
            ))
            continue

        available_for_industry = max(total_assets * max_industry_pct / 100 - ind_mv, 0.0)
        available_for_total = max(total_assets * max_total_pct / 100 - total_mv, 0.0)
        buy_budget = min(available_for_industry, available_for_total, cash)
        buy_qty = int(buy_budget / current_price / 100) * 100
        if buy_qty <= 0:
            lot_cost = 100 * current_price
            if (
                cash >= lot_cost
                and total_assets > 0
                and (ind_mv + lot_cost) / total_assets * 100 <= max_industry_pct
                and (total_mv + lot_cost) / total_assets * 100 <= max_total_pct
            ):
                buy_qty = 100
        if buy_qty <= 0:
            continue

        buy_amount = round(buy_qty * current_price, 2)
        buy_fee = max(round(buy_amount * 0.0003, 2), 5.0)
        if buy_amount > cash:
            buy_qty = int(cash / current_price / 100) * 100
            if buy_qty <= 0:
                continue
            buy_amount = round(buy_qty * current_price, 2)
            buy_fee = max(round(buy_amount * 0.0003, 2), 5.0)

        post_ind_pct = ((ind_mv + buy_amount) / total_assets * 100) if total_assets > 0 else 0.0
        post_total_pct = ((total_mv + buy_amount) / total_assets * 100) if total_assets > 0 else 0.0

        decisions.append(Decision(
            ts_code=sig.ts_code,
            name=sig.name,
            industry=ind,
            action="BUY",
            quantity=buy_qty,
            reason_code="add_position",
            reason_text=(
                f"分批加仓: 较均价已跌{actual_drop_pct:.1f}%≥{required_drop_pct:.0f}%"
                f"（PB={sig.pb:.2f}，{'偏高' if sig.pb > high_pb_threshold else '偏低'}入场规则）"
            ),
            current_price=current_price,
            target_amount=buy_amount,
            industry_position_pct=round(ind_pct, 2),
            total_position_pct=round(total_position_pct, 2),
            explain={
                **base_explain,
                "buy_budget": round(buy_budget, 2),
                "buy_qty": buy_qty,
                "estimated_fee": buy_fee,
                "cash_after": round(max(cash - buy_amount - buy_fee, 0.0), 2),
                "post_industry_position_pct": round(post_ind_pct, 2),
                "post_total_position_pct": round(post_total_pct, 2),
            },
            priority=_next_priority(),
        ))

        cash -= buy_amount + buy_fee
        industry_mv[ind] = industry_mv.get(ind, 0.0) + buy_amount
        total_mv = sum(industry_mv.values())
        total_position_pct = (total_mv / total_assets * 100) if total_assets > 0 else 0.0

    decisions.sort(key=lambda d: (
        0 if d.action == "SELL" else (1 if d.action == "BUY" else 2),
        -d.priority,
    ))
    return decisions


# ===================== 第三层: 数据收集与编排 =====================

def _gather_runtime_inputs(
    conn_user: sqlite3.Connection,
    market_db_path: str,
    project_root: str,
    account_id: str,
    run_date: str,
    strategy_config: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Any], Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """统一收集一次策略评估所需的持仓、候选池、行情、风险标记与市场上下文。"""
    c = conn_user.cursor()

    holdings: List[Dict[str, Any]] = []
    holdings_map: Dict[str, Dict[str, Any]] = {}
    account_name = ""

    if account_id:
        c.execute("""
            SELECT h.ts_code, h.name, h.quantity, h.cost_price, h.total_cost,
                   h.buy_pb,
                   COALESCE(NULLIF(si.anchor_industry, ''), si.tdx_l1, '') as industry
            FROM holdings h
            LEFT JOIN stock_industry si ON h.ts_code = si.ts_code
            WHERE h.account_id = ? AND h.quantity > 0
        """, (account_id,))
        recent_sells = _fetch_recent_sell_counts(conn_user, account_id, run_date)
        sell_cfg = strategy_config.get("sell_rules", {}) or {}
        low_tiers = sorted(
            float(t.get("rise_pct", 100))
            for t in (sell_cfg.get("from_1y_low", {}) or {}).get("thresholds", [])
        )
        for row in c.fetchall():
            h = dict(row)
            s_cnt = recent_sells.get(h["ts_code"], 0)
            h["recent_sell_count"] = s_cnt
            if s_cnt > 0 and low_tiers:
                tier_idx = min(s_cnt - 1, len(low_tiers) - 1)
                h["max_triggered_sell_tier"] = low_tiers[tier_idx]
            holdings.append(h)
            holdings_map[h["ts_code"]] = h

    c.execute("SELECT * FROM stock_pool")
    market_data = [dict(r) for r in c.fetchall()]

    if holdings:
        pool_code_set = {r["ts_code"] for r in market_data}
        missing_holdings = [h for h in holdings if h["ts_code"] not in pool_code_set]
        if missing_holdings:
            anchor_map, default_anchor = _load_pb_anchors(project_root)
            val_map = _fetch_valuation_snapshot(
                market_db_path, [h["ts_code"] for h in missing_holdings]
            )
            for h in missing_holdings:
                vinfo = val_map.get(h["ts_code"], {})
                ind = str(h.get("industry") or "")
                market_data.append({
                    "ts_code": h["ts_code"],
                    "name": h.get("name") or "",
                    "industry": ind,
                    "pb": vinfo.get("pb"),
                    "pe": vinfo.get("pe_ttm"),
                    "pe_is_loss": bool(vinfo.get("pe_is_loss", False)),
                    "anchor_pb": anchor_map.get(ind, default_anchor),
                    "score": None,
                    "_holding_only": True,
                })

    all_codes = list({r["ts_code"] for r in market_data} | {h["ts_code"] for h in holdings})
    price_data = _fetch_market_prices(market_db_path, all_codes)

    data_date = ""
    for row in market_data:
        pinfo = price_data.get(row["ts_code"], {})
        row["close_price"] = pinfo.get("close_price")
        row["rise_from_1y_low_pct"] = pinfo.get("rise_from_1y_low_pct")
        td = pinfo.get("trade_date", "")
        if td and td > data_date:
            data_date = td

    for h in holdings:
        pinfo = price_data.get(h["ts_code"], {})
        close = pinfo.get("close_price")
        if close and close > 0:
            h["current_price"] = close
            h["market_value"] = h["quantity"] * close
        else:
            h["current_price"] = h["cost_price"]
            h["market_value"] = h["quantity"] * h["cost_price"]
            logger.warning(f"持仓 {h['ts_code']} 无最新收盘价，用成本价估算市值")

    account_info = {"cash_balance": 0.0, "total_assets": 0.0}
    if account_id:
        c.execute("SELECT name, cash_balance FROM accounts WHERE id = ?", (account_id,))
        acc_row = c.fetchone()
        if acc_row:
            account_name = str(acc_row["name"] or "")
            account_info["cash_balance"] = float(acc_row["cash_balance"] or 0.0)
            total_mv = sum(h.get("market_value", 0.0) for h in holdings)
            account_info["total_assets"] = account_info["cash_balance"] + total_mv

    market_pb, market_pb_source, market_pb_date = _fetch_market_pb(market_db_path)
    risk_map = _fetch_risk_flags(conn_user)

    ctx = {
        "account_id": account_id or None,
        "account_name": account_name,
        "data_date": data_date or market_pb_date or run_date,
        "market_pb": market_pb,
        "market_pb_source": market_pb_source,
        "market_pb_date": market_pb_date,
    }
    return market_data, holdings, holdings_map, account_info, risk_map, ctx


def _build_run_meta(
    strategy_config: Dict[str, Any],
    signals: List[Signal],
    decisions: List[Decision],
    holdings: List[Dict[str, Any]],
    account_info: Dict[str, Any],
    ctx: Dict[str, Any],
    strategy_name: str = "",
) -> Dict[str, Any]:
    buy_decs = [d for d in decisions if d.action == "BUY"]
    sell_decs = [d for d in decisions if d.action == "SELL"]
    blocked_decs = [d for d in decisions if d.action == "NO_ACTION"]
    buy_cands = [s for s in signals if s.signal == "BUY_CANDIDATE"]
    sell_cands = [s for s in signals if s.signal == "SELL_CANDIDATE"]
    hold_sigs = [s for s in signals if s.signal == "HOLD"]

    total_assets = float(account_info.get("total_assets", 0.0))
    cash_balance = float(account_info.get("cash_balance", 0.0))
    total_mv = sum(float(h.get("market_value", 0.0)) for h in holdings)
    position_pct = round(total_mv / total_assets * 100, 2) if total_assets > 0 else 0.0

    buy_amount = round(sum(d.target_amount for d in buy_decs), 2)
    sell_amount = round(sum(d.target_amount for d in sell_decs), 2)
    projected_mv = max(total_mv - sell_amount + buy_amount, 0.0)
    projected_position_pct = round(projected_mv / total_assets * 100, 2) if total_assets > 0 else 0.0

    entry_cfg = (strategy_config.get("buy_rules", {}) or {}).get("entry", {}) or {}
    limits_cfg = (strategy_config.get("buy_rules", {}) or {}).get("position_limits", {}) or {}
    market_pb = ctx.get("market_pb")
    market_pb_halt = float(entry_cfg.get("market_pb_halt", 2.5))

    return {
        "strategy_name": strategy_name or (strategy_config.get("strategy", {}) or {}).get("name", ""),
        "account_id": ctx.get("account_id"),
        "account_name": ctx.get("account_name", ""),
        "data_date": ctx.get("data_date", ""),
        "market_pb": market_pb,
        "market_pb_halt": market_pb_halt,
        "market_halted": bool(market_pb is not None and market_pb > market_pb_halt),
        "market_pb_source": ctx.get("market_pb_source", "none"),
        "max_industry_pct": float(limits_cfg.get("max_industry_pct", 3.0)),
        "max_total_position_pct": float(limits_cfg.get("max_total_position_pct", 66.7)),
        "total_assets": round(total_assets, 2),
        "cash_balance": round(cash_balance, 2),
        "holding_count": len(holdings),
        "position_pct": position_pct,
        "projected_position_pct": projected_position_pct,
        "buy_amount": buy_amount,
        "sell_amount": sell_amount,
        "total_signals": len([s for s in signals if s.signal != "SKIP"]),
        "total_evaluated": len(signals),
        "buy_candidates": len(buy_cands),
        "sell_candidates": len(sell_cands),
        "hold_signals": len(hold_sigs),
        "buy_decisions": len(buy_decs),
        "sell_decisions": len(sell_decs),
        "blocked_decisions": len(blocked_decs),
    }


def run_strategy(
    strategy_id: str = "dashu_v1",
    account_id: str = "",
    run_date: str = "",
    project_root: str = "",
    run_type: str = "manual",
) -> StrategyRunResult:
    """
    Full orchestration: load config, gather data, generate signals,
    make decisions, and persist results to DB.
    """
    if not run_date:
        run_date = sh_date_str()
    if not project_root:
        project_root = str(Path(__file__).resolve().parent.parent.parent)

    result = StrategyRunResult(strategy_id=strategy_id, run_date=run_date)
    user_db_path = resolve_db_path("user_data.db", project_root)
    market_db_path = resolve_db_path("market.db", project_root)

    try:
        conn_user = sqlite3.connect(user_db_path)
        conn_user.row_factory = sqlite3.Row
        try:
            c = conn_user.cursor()
            c.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,))
            strategy_row = c.fetchone()
            if not strategy_row:
                result.error = f"Strategy '{strategy_id}' not found"
                return result

            config_path = os.path.join(project_root, strategy_row["config_path"])
            if not os.path.exists(config_path):
                result.error = f"Config file not found: {config_path}"
                return result

            strategy_config = load_strategy_config(config_path)
            market_data, holdings, holdings_map, account_info, risk_map, ctx = _gather_runtime_inputs(
                conn_user, market_db_path, project_root, account_id, run_date, strategy_config
            )

            if not market_data and not holdings:
                result.error = "stock_pool is empty and account has no active holdings."
                return result

            signals = generate_signals(
                strategy_config=strategy_config,
                market_data=market_data,
                holdings_map=holdings_map,
                market_pb=ctx.get("market_pb"),
                run_date=run_date,
                risk_map=risk_map,
            )

            decisions = make_decisions(
                strategy_config=strategy_config,
                signals=signals,
                holdings=holdings,
                account=account_info,
                run_date=run_date,
            )

            meta = _build_run_meta(
                strategy_config, signals, decisions, holdings, account_info, ctx,
                strategy_name=str(strategy_row["name"] or ""),
            )
            result.signals = signals
            result.decisions = decisions
            result.meta = meta

            _persist_run(
                conn_user, strategy_id, account_id, run_date,
                signals, decisions, result, run_type=run_type, meta=meta,
            )
        finally:
            conn_user.close()

    except Exception as e:
        logger.error(f"Strategy run failed: {e}", exc_info=True)
        result.error = str(e)

    return result


def preview_strategy(
    strategy_id: str,
    override_config: Dict[str, Any],
    account_id: str = "",
    project_root: str = "",
    run_date: str = "",
) -> Dict[str, Any]:
    """Dry-run 内存试算：对比当前线上配置与 override_config 对操作建议的影响，绝不写库。"""
    if not run_date:
        run_date = sh_date_str()
    if not project_root:
        project_root = str(Path(__file__).resolve().parent.parent.parent)

    user_db_path = resolve_db_path("user_data.db", project_root)
    market_db_path = resolve_db_path("market.db", project_root)

    conn_user = sqlite3.connect(user_db_path)
    conn_user.row_factory = sqlite3.Row
    try:
        row = conn_user.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
        if not row:
            raise ValueError(f"Strategy '{strategy_id}' not found")
        config_path = os.path.join(project_root, row["config_path"])
        if not os.path.exists(config_path):
            raise ValueError(f"Config file not found: {config_path}")

        if not account_id:
            acc = conn_user.execute("SELECT id FROM accounts ORDER BY created_at LIMIT 1").fetchone()
            if acc:
                account_id = str(acc["id"])

        current_cfg = load_strategy_config(config_path)
        market_data, holdings, holdings_map, account_info, risk_map, ctx = _gather_runtime_inputs(
            conn_user, market_db_path, project_root, account_id, run_date, current_cfg
        )

        # 当前配置试算
        cur_signals = generate_signals(
            current_cfg, copy.deepcopy(market_data), holdings_map, ctx.get("market_pb"), run_date, risk_map
        )
        cur_decisions = make_decisions(current_cfg, cur_signals, holdings, account_info, run_date)
        cur_meta = _build_run_meta(current_cfg, cur_signals, cur_decisions, holdings, account_info, ctx, str(row["name"] or ""))

        # 新配置试算
        new_signals = generate_signals(
            override_config, copy.deepcopy(market_data), holdings_map, ctx.get("market_pb"), run_date, risk_map
        )
        new_decisions = make_decisions(override_config, new_signals, holdings, account_info, run_date)
        new_meta = _build_run_meta(override_config, new_signals, new_decisions, holdings, account_info, ctx, str(row["name"] or ""))

        def _actionable_map(decs: List[Decision]) -> Dict[str, Decision]:
            return {f"{d.action}:{d.ts_code}": d for d in decs if d.action in ("BUY", "SELL")}

        cur_map = _actionable_map(cur_decisions)
        new_map = _actionable_map(new_decisions)

        def _dec_brief(d: Decision) -> Dict[str, Any]:
            return {
                "ts_code": d.ts_code,
                "name": d.name,
                "industry": d.industry,
                "action": d.action,
                "quantity": d.quantity,
                "target_amount": d.target_amount,
                "reason_text": d.reason_text,
            }

        added = [_dec_brief(d) for k, d in new_map.items() if k not in cur_map]
        removed = [_dec_brief(d) for k, d in cur_map.items() if k not in new_map]
        changed = []
        for k in set(cur_map) & set(new_map):
            a, b = cur_map[k], new_map[k]
            if a.quantity != b.quantity or abs(a.target_amount - b.target_amount) > 1.0:
                changed.append({
                    "ts_code": b.ts_code,
                    "name": b.name,
                    "action": b.action,
                    "old_quantity": a.quantity,
                    "new_quantity": b.quantity,
                    "old_amount": a.target_amount,
                    "new_amount": b.target_amount,
                })

        return {
            "account_id": account_id or None,
            "account_name": ctx.get("account_name", ""),
            "data_date": ctx.get("data_date", ""),
            "current": cur_meta,
            "preview": new_meta,
            "diff": {
                "added": added,
                "removed": removed,
                "changed": changed,
            },
            "preview_decisions": [_dec_brief(d) for d in new_decisions if d.action in ("BUY", "SELL")][:30],
        }
    finally:
        conn_user.close()


def _persist_run(
    conn: sqlite3.Connection,
    strategy_id: str,
    account_id: str,
    run_date: str,
    signals: List[Signal],
    decisions: List[Decision],
    result: StrategyRunResult,
    run_type: str = "manual",
    meta: Optional[Dict[str, Any]] = None,
):
    """Persist signals and decisions to the database."""
    c = conn.cursor()
    acc = account_id or None
    now_ts = sh_timestamp_str()

    run_cols = _table_columns(conn, "strategy_runs")
    dec_cols = _table_columns(conn, "strategy_decisions")
    meta_str = json.dumps(meta or {}, ensure_ascii=False, default=str)

    non_skip_signals = [s for s in signals if s.signal != "SKIP"]
    if "meta_json" in run_cols:
        c.execute("""
            INSERT INTO strategy_runs
            (strategy_id, account_id, run_date, run_type, signal_count, decision_count, status, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, ?)
        """, (strategy_id, acc, run_date, run_type, len(non_skip_signals), len(decisions), meta_str, now_ts))
    else:
        c.execute("""
            INSERT INTO strategy_runs
            (strategy_id, account_id, run_date, run_type, signal_count, decision_count, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'completed', ?)
        """, (strategy_id, acc, run_date, run_type, len(non_skip_signals), len(decisions), now_ts))

    run_id = c.lastrowid
    result.run_id = run_id

    sig_records = [
        (
            run_id, strategy_id, acc, run_date, s.ts_code, s.name, s.industry,
            s.signal, s.score, s.pb, s.pe_ttm, s.pb_anchor, s.pb_ratio,
            s.rise_from_1y_low_pct, s.reason_code, s.reason_text,
            json.dumps(s.explain, ensure_ascii=False, default=str), now_ts,
        )
        for s in non_skip_signals
    ]
    c.executemany("""
        INSERT INTO strategy_signals
        (run_id, strategy_id, account_id, run_date, ts_code, name, industry,
         signal, score, pb, pe_ttm, pb_anchor, pb_ratio,
         rise_from_1y_low_pct, reason_code, reason_text, explain_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, sig_records)

    if "status" in dec_cols and "updated_at" in dec_cols:
        dec_records = [
            (
                run_id, strategy_id, acc, run_date, d.ts_code, d.name, d.industry,
                d.action, d.quantity, d.reason_code, d.reason_text, d.blocked_by,
                d.current_price, d.target_amount, d.industry_position_pct,
                d.total_position_pct,
                json.dumps(d.explain, ensure_ascii=False, default=str),
                d.priority, d.status, now_ts, now_ts,
            )
            for d in decisions
        ]
        c.executemany("""
            INSERT INTO strategy_decisions
            (run_id, strategy_id, account_id, run_date, ts_code, name, industry,
             action, quantity, reason_code, reason_text, blocked_by,
             current_price, target_amount, industry_position_pct,
             total_position_pct, explain_json, priority, status, updated_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, dec_records)
    else:
        dec_records = [
            (
                run_id, strategy_id, acc, run_date, d.ts_code, d.name, d.industry,
                d.action, d.quantity, d.reason_code, d.reason_text, d.blocked_by,
                d.current_price, d.target_amount, d.industry_position_pct,
                d.total_position_pct,
                json.dumps(d.explain, ensure_ascii=False, default=str),
                d.priority, now_ts,
            )
            for d in decisions
        ]
        c.executemany("""
            INSERT INTO strategy_decisions
            (run_id, strategy_id, account_id, run_date, ts_code, name, industry,
             action, quantity, reason_code, reason_text, blocked_by,
             current_price, target_amount, industry_position_pct,
             total_position_pct, explain_json, priority, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, dec_records)

    conn.commit()
    logger.info(
        f"Strategy run saved: run_id={run_id}, "
        f"signals={len(sig_records)}, decisions={len(dec_records)}"
    )
