# -*- coding: utf-8 -*-
"""
Backtest API — 全市场 PIT 回测、异步任务管理、持仓快照与盈亏归因
==================================================================
Endpoints:
  GET    /api/backtest/data-range        探测可用历史数据区间与模式
  POST   /api/backtest/run               提交回测（支持同步/异步、参数覆写、调仓频率）
  GET    /api/backtest/list              获取回测历史列表（含绩效与参数摘要）
  GET    /api/backtest/{id}              获取单个回测详情
  GET    /api/backtest/{id}/status       轮询运行状态与进度
  POST   /api/backtest/{id}/cancel       取消运行中的回测
  GET    /api/backtest/{id}/nav          获取净值、基准、仓位、水下回撤与大盘PB序列
  GET    /api/backtest/{id}/trades       获取交易明细
  GET    /api/backtest/{id}/positions    获取指定日期（默认期末）持仓快照与行业分布
  GET    /api/backtest/{id}/attribution  获取个股与行业盈亏归因分析
  DELETE /api/backtest/{id}              删除回测及所有关联记录
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT, USER_DB_PATH
from web.backend.database import get_db
from web.backend.time_utils import sh_timestamp_str
from web.backend.utils import dict_factory

logger = logging.getLogger(__name__)
router = APIRouter()

# 活跃后台回测任务注册表：{backtest_id: cancel_event}
_RUNNING_LOCK = threading.Lock()
_CANCEL_EVENTS: Dict[int, threading.Event] = {}


class BacktestRunRequest(BaseModel):
    strategy_id: str = "dashu_v1"
    name: Optional[str] = None
    start_date: str       # YYYY-MM-DD
    end_date: str         # YYYY-MM-DD
    init_cash: float = Field(default=1_000_000.0, gt=0)
    params_override: Optional[Dict[str, Any]] = None
    rebalance_freq: str = "monthly"   # monthly | quarterly
    data_mode: str = "auto"           # auto | pit_full | legacy_daily_valuation
    async_mode: bool = False


def _table_columns(conn, table: str) -> set:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] if isinstance(r, dict) else r[1] for r in rows}
    except Exception:
        return set()


def _update_progress(backtest_id: int, progress: int, msg: str) -> None:
    try:
        with get_db() as conn:
            cols = _table_columns(conn, "backtests")
            if "progress" in cols and "progress_msg" in cols:
                conn.execute(
                    "UPDATE backtests SET progress = ?, progress_msg = ? WHERE id = ?",
                    (int(progress), msg, backtest_id),
                )
                conn.commit()
    except Exception:
        pass


def _persist_backtest_result(backtest_id: int, result) -> dict:
    """将回测结果原子写入 backtest_nav / backtest_trades / backtest_positions / backtests。"""
    with get_db() as conn:
        c = conn.cursor()
        bt_cols = _table_columns(conn, "backtests")
        nav_cols = _table_columns(conn, "backtest_nav")
        trade_cols = _table_columns(conn, "backtest_trades")

        if result.cancelled:
            if "progress_msg" in bt_cols:
                c.execute(
                    "UPDATE backtests SET status='cancelled', progress_msg=?, result_json=? WHERE id=?",
                    ("已手动取消", json.dumps({"error": "回测已取消"}, ensure_ascii=False), backtest_id),
                )
            else:
                c.execute(
                    "UPDATE backtests SET status='cancelled', result_json=? WHERE id=?",
                    (json.dumps({"error": "回测已取消"}, ensure_ascii=False), backtest_id),
                )
            conn.commit()
            return {"status": "cancelled"}

        if result.error:
            if "progress_msg" in bt_cols:
                c.execute(
                    "UPDATE backtests SET status='failed', progress_msg=?, result_json=? WHERE id=?",
                    (result.error[:200], json.dumps({"error": result.error}, ensure_ascii=False), backtest_id),
                )
            else:
                c.execute(
                    "UPDATE backtests SET status='failed', result_json=? WHERE id=?",
                    (json.dumps({"error": result.error}, ensure_ascii=False), backtest_id),
                )
            conn.commit()
            return {"status": "failed", "error": result.error}

        # Bulk insert NAV
        if {"benchmark_nav", "market_pb", "drawdown_pct"}.issubset(nav_cols):
            c.executemany(
                "INSERT INTO backtest_nav "
                "(backtest_id, date, total_nav, cash, market_value, position_pct, holding_count, "
                "benchmark_nav, market_pb, drawdown_pct) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        backtest_id, r["date"], r["total_nav"], r["cash"],
                        r["market_value"], r["position_pct"], r["holding_count"],
                        r.get("benchmark_nav"), r.get("market_pb"), r.get("drawdown_pct"),
                    )
                    for r in result.nav_records
                ],
            )
        else:
            c.executemany(
                "INSERT INTO backtest_nav "
                "(backtest_id, date, total_nav, cash, market_value, position_pct, holding_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        backtest_id, r["date"], r["total_nav"], r["cash"],
                        r["market_value"], r["position_pct"], r["holding_count"],
                    )
                    for r in result.nav_records
                ],
            )

        # Bulk insert trades
        if "industry" in trade_cols:
            c.executemany(
                "INSERT INTO backtest_trades "
                "(backtest_id, date, ts_code, name, industry, action, quantity, price, amount, "
                "commission, stamp_tax, reason_text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        backtest_id, t["date"], t["ts_code"], t.get("name", ""),
                        t.get("industry", ""), t["action"], t["quantity"], t["price"],
                        t["amount"], t["commission"], t["stamp_tax"], t.get("reason_text", ""),
                    )
                    for t in result.trade_records
                ],
            )
        else:
            c.executemany(
                "INSERT INTO backtest_trades "
                "(backtest_id, date, ts_code, name, action, quantity, price, amount, "
                "commission, stamp_tax, reason_text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        backtest_id, t["date"], t["ts_code"], t.get("name", ""),
                        t["action"], t["quantity"], t["price"], t["amount"],
                        t["commission"], t["stamp_tax"], t.get("reason_text", ""),
                    )
                    for t in result.trade_records
                ],
            )

        # Bulk insert positions
        if result.position_records:
            c.executemany(
                "INSERT INTO backtest_positions "
                "(backtest_id, date, ts_code, name, industry, quantity, avg_cost, market_value, batch_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        backtest_id, p["date"], p["ts_code"], p.get("name", ""),
                        p.get("industry", ""), p["quantity"], p["avg_cost"],
                        p["market_value"], p["batch_count"],
                    )
                    for p in result.position_records
                ],
            )

        summary = {
            "final_nav": result.final_nav,
            "return_pct": result.return_pct,
            "max_drawdown_pct": result.max_drawdown_pct,
            "nav_count": len(result.nav_records),
            "trade_count": len(result.trade_records),
            **(result.summary_metrics or {}),
        }
        params_json_str = json.dumps(result.effective_params or {}, ensure_ascii=False, default=str)

        if {"params_json", "progress", "progress_msg"}.issubset(bt_cols):
            c.execute(
                "UPDATE backtests SET status='completed', progress=100, progress_msg='回测完成', "
                "result_json=?, params_json=? WHERE id=?",
                (json.dumps(summary, ensure_ascii=False), params_json_str, backtest_id),
            )
        else:
            c.execute(
                "UPDATE backtests SET status='completed', result_json=? WHERE id=?",
                (json.dumps(summary, ensure_ascii=False), backtest_id),
            )
        conn.commit()
        return summary


def _run_backtest_worker(backtest_id: int, body: BacktestRunRequest, cancel_event: threading.Event) -> None:
    import backtest as bt_module

    try:
        result = bt_module.run_backtest(
            backtest_id=backtest_id,
            strategy_id=body.strategy_id,
            start_date=body.start_date,
            end_date=body.end_date,
            init_cash=body.init_cash,
            market_db_path=MARKET_DB_PATH,
            user_db_path=USER_DB_PATH,
            project_root=PROJECT_ROOT,
            params_override=body.params_override,
            rebalance_freq=body.rebalance_freq,
            data_mode=body.data_mode,
            progress_cb=lambda pct, msg: _update_progress(backtest_id, pct, msg),
            cancel_event=cancel_event,
        )
        _persist_backtest_result(backtest_id, result)
    except Exception as e:
        logger.error(f"Async backtest {backtest_id} failed: {e}", exc_info=True)
        try:
            with get_db() as conn:
                conn.execute(
                    "UPDATE backtests SET status='failed', result_json=? WHERE id=?",
                    (json.dumps({"error": str(e)}, ensure_ascii=False), backtest_id),
                )
                conn.commit()
        except Exception:
            pass
    finally:
        with _RUNNING_LOCK:
            _CANCEL_EVENTS.pop(backtest_id, None)


# ── GET /api/backtest/data-range ──

@router.get("/backtest/data-range")
def get_backtest_data_range():
    """探测 market.db 可用的全市场 PIT 与旧表历史日期区间。"""
    import backtest as bt_module
    return {"status": "success", "data": bt_module.detect_backtest_data_range(MARKET_DB_PATH)}


# ── POST /api/backtest/run ──

@router.post("/backtest/run")
def run_backtest_endpoint(body: BacktestRunRequest):
    """提交回测任务（支持同步与异步进度模式、参数覆写、调仓频率）。"""
    import backtest as bt_module

    if body.start_date >= body.end_date:
        raise HTTPException(status_code=400, detail="结束日期必须晚于开始日期")
    if body.rebalance_freq not in ("monthly", "quarterly"):
        raise HTTPException(status_code=400, detail="rebalance_freq 必须为 monthly 或 quarterly")
    if body.data_mode not in ("auto", "pit_full", "legacy_daily_valuation"):
        raise HTTPException(status_code=400, detail="data_mode 无效")

    backtest_id = None
    try:
        with get_db() as conn:
            c = conn.cursor()
            bt_cols = _table_columns(conn, "backtests")
            name = (body.name or "").strip() or f"{body.strategy_id} {body.start_date}~{body.end_date}"
            now_ts = sh_timestamp_str()
            if {"params_json", "progress", "progress_msg"}.issubset(bt_cols):
                c.execute(
                    "INSERT INTO backtests "
                    "(strategy_id, name, start_date, end_date, init_cash, status, progress, progress_msg, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'running', 2, '任务已启动...', ?)",
                    (body.strategy_id, name, body.start_date, body.end_date, body.init_cash, now_ts),
                )
            else:
                c.execute(
                    "INSERT INTO backtests (strategy_id, name, start_date, end_date, init_cash, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, 'running', ?)",
                    (body.strategy_id, name, body.start_date, body.end_date, body.init_cash, now_ts),
                )
            conn.commit()
            backtest_id = c.lastrowid

        if body.async_mode:
            cancel_event = threading.Event()
            with _RUNNING_LOCK:
                _CANCEL_EVENTS[backtest_id] = cancel_event
            t = threading.Thread(
                target=_run_backtest_worker,
                args=(backtest_id, body, cancel_event),
                daemon=True,
                name=f"backtest-{backtest_id}",
            )
            t.start()
            return {
                "status": "success",
                "data": {"backtest_id": backtest_id, "status": "running", "progress": 2},
            }

        # 同步模式（向后兼容旧调用与集成测试）
        result = bt_module.run_backtest(
            backtest_id=backtest_id,
            strategy_id=body.strategy_id,
            start_date=body.start_date,
            end_date=body.end_date,
            init_cash=body.init_cash,
            market_db_path=MARKET_DB_PATH,
            user_db_path=USER_DB_PATH,
            project_root=PROJECT_ROOT,
            params_override=body.params_override,
            rebalance_freq=body.rebalance_freq,
            data_mode=body.data_mode,
        )
        summary = _persist_backtest_result(backtest_id, result)
        if result.error:
            raise HTTPException(status_code=400, detail=result.error)
        return {"status": "success", "data": {"backtest_id": backtest_id, **summary}}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Backtest run failed: {e}", exc_info=True)
        if backtest_id is not None:
            try:
                with get_db() as conn2:
                    conn2.execute(
                        "UPDATE backtests SET status='failed', result_json=? WHERE id=?",
                        (json.dumps({"error": str(e)}, ensure_ascii=False), backtest_id),
                    )
                    conn2.commit()
            except Exception:
                pass
        raise HTTPException(status_code=500, detail=str(e))


def _hydrate_bt_row(row: dict) -> dict:
    if row.get("result_json"):
        try:
            row["result"] = json.loads(row["result_json"])
        except Exception:
            row["result"] = {}
    if row.get("params_json"):
        try:
            row["params"] = json.loads(row["params_json"])
        except Exception:
            row["params"] = {}
    return row


# ── GET /api/backtest/list ──

@router.get("/backtest/list")
def list_backtests():
    """获取回测列表（最近 50 条）"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM backtests ORDER BY id DESC LIMIT 50")
        rows = [_hydrate_bt_row(r) for r in c.fetchall()]
    return {"status": "success", "data": rows}


# ── GET /api/backtest/{id} ──

@router.get("/backtest/{backtest_id}")
def get_backtest(backtest_id: int):
    """获取单个回测详情"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM backtests WHERE id = ?", (backtest_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Backtest not found")
    return {"status": "success", "data": _hydrate_bt_row(row)}


# ── GET /api/backtest/{id}/status ──

@router.get("/backtest/{backtest_id}/status")
def get_backtest_status(backtest_id: int):
    """轮询异步回测进度与状态。"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM backtests WHERE id = ?", (backtest_id,))
        row = c.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Backtest not found")
    row = _hydrate_bt_row(row)
    return {
        "status": "success",
        "data": {
            "id": row["id"],
            "status": row["status"],
            "progress": row.get("progress") or (100 if row["status"] == "completed" else 0),
            "progress_msg": row.get("progress_msg") or "",
            "result": row.get("result"),
        },
    }


# ── POST /api/backtest/{id}/cancel ──

@router.post("/backtest/{backtest_id}/cancel")
def cancel_backtest(backtest_id: int):
    """请求取消正在运行的回测任务。"""
    with _RUNNING_LOCK:
        ev = _CANCEL_EVENTS.get(backtest_id)
    if ev:
        ev.set()
        return {"status": "success", "message": "已发送取消信号"}
    return {"status": "success", "message": "任务不在运行中"}


# ── GET /api/backtest/{id}/nav ──

@router.get("/backtest/{backtest_id}/nav")
def get_backtest_nav(backtest_id: int):
    """获取 NAV 净值曲线（含基准、大盘 PB 与水下回撤）"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        nav_cols = _table_columns(conn, "backtest_nav")
        extra = ""
        if {"benchmark_nav", "market_pb", "drawdown_pct"}.issubset(nav_cols):
            extra = ", benchmark_nav, market_pb, drawdown_pct"
        c.execute(
            f"SELECT date, total_nav, cash, market_value, position_pct, holding_count{extra} "
            "FROM backtest_nav WHERE backtest_id = ? ORDER BY date",
            (backtest_id,),
        )
        rows = c.fetchall()
    return {"status": "success", "data": rows}


# ── GET /api/backtest/{id}/trades ──

@router.get("/backtest/{backtest_id}/trades")
def get_backtest_trades(backtest_id: int):
    """获取回测交易明细"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute(
            "SELECT * FROM backtest_trades WHERE backtest_id = ? ORDER BY date, action DESC",
            (backtest_id,),
        )
        rows = c.fetchall()
    return {"status": "success", "data": rows}


# ── GET /api/backtest/{id}/positions ──

@router.get("/backtest/{backtest_id}/positions")
def get_backtest_positions(backtest_id: int, date: Optional[str] = Query(None)):
    """获取指定调仓日（默认期末）的持仓快照与行业分布汇总。"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute(
            "SELECT DISTINCT date FROM backtest_positions WHERE backtest_id = ? ORDER BY date",
            (backtest_id,),
        )
        dates = [r["date"] for r in c.fetchall()]
        if not dates:
            return {"status": "success", "data": {"dates": [], "active_date": None, "positions": [], "industries": []}}

        active_date = date if (date and date in dates) else dates[-1]
        c.execute(
            "SELECT * FROM backtest_positions WHERE backtest_id = ? AND date = ? ORDER BY market_value DESC",
            (backtest_id, active_date),
        )
        positions = c.fetchall()

    total_mv = sum(float(p.get("market_value") or 0) for p in positions)
    ind_agg: Dict[str, Dict[str, Any]] = {}
    for p in positions:
        mv = float(p.get("market_value") or 0)
        cost_val = float(p.get("avg_cost") or 0) * int(p.get("quantity") or 0)
        pnl = round(mv - cost_val, 2)
        p["weight_pct"] = round(mv / total_mv * 100, 2) if total_mv > 0 else 0.0
        p["unrealized_pnl"] = pnl
        p["unrealized_pnl_pct"] = round(pnl / cost_val * 100, 2) if cost_val > 0 else 0.0
        ind = p.get("industry") or "未分类"
        b = ind_agg.setdefault(ind, {"industry": ind, "market_value": 0.0, "count": 0})
        b["market_value"] += mv
        b["count"] += 1

    industries = sorted(
        [
            {
                "industry": v["industry"],
                "market_value": round(v["market_value"], 2),
                "weight_pct": round(v["market_value"] / total_mv * 100, 2) if total_mv > 0 else 0.0,
                "count": v["count"],
            }
            for v in ind_agg.values()
        ],
        key=lambda x: -x["market_value"],
    )

    return {
        "status": "success",
        "data": {
            "dates": dates,
            "active_date": active_date,
            "total_market_value": round(total_mv, 2),
            "positions": positions,
            "industries": industries,
        },
    }


# ── GET /api/backtest/{id}/attribution ──

@router.get("/backtest/{backtest_id}/attribution")
def get_backtest_attribution(backtest_id: int):
    """按个股与行业汇总回测全周期盈亏归因（已实现 + 期末未实现 - 税费）。"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        c.execute("SELECT * FROM backtest_trades WHERE backtest_id = ?", (backtest_id,))
        trades = c.fetchall()

        c.execute("SELECT MAX(date) AS md FROM backtest_positions WHERE backtest_id = ?", (backtest_id,))
        md_row = c.fetchone()
        final_positions = []
        if md_row and md_row.get("md"):
            c.execute(
                "SELECT * FROM backtest_positions WHERE backtest_id = ? AND date = ?",
                (backtest_id, md_row["md"]),
            )
            final_positions = c.fetchall()

    stock_map: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        code = t["ts_code"]
        st = stock_map.setdefault(code, {
            "ts_code": code,
            "name": t.get("name") or code,
            "industry": t.get("industry") or "",
            "buy_amount": 0.0,
            "sell_amount": 0.0,
            "fees": 0.0,
            "ending_mv": 0.0,
            "buy_count": 0,
            "sell_count": 0,
        })
        if not st["industry"] and t.get("industry"):
            st["industry"] = t["industry"]
        if t["action"] == "BUY":
            st["buy_amount"] += float(t.get("amount") or 0)
            st["buy_count"] += 1
        else:
            st["sell_amount"] += float(t.get("amount") or 0)
            st["sell_count"] += 1
        st["fees"] += float(t.get("commission") or 0) + float(t.get("stamp_tax") or 0)

    for p in final_positions:
        code = p["ts_code"]
        st = stock_map.setdefault(code, {
            "ts_code": code,
            "name": p.get("name") or code,
            "industry": p.get("industry") or "",
            "buy_amount": 0.0,
            "sell_amount": 0.0,
            "fees": 0.0,
            "ending_mv": 0.0,
            "buy_count": 0,
            "sell_count": 0,
        })
        st["ending_mv"] += float(p.get("market_value") or 0)
        if not st["industry"] and p.get("industry"):
            st["industry"] = p["industry"]

    by_stock = []
    ind_map: Dict[str, Dict[str, Any]] = {}
    for st in stock_map.values():
        pnl = round(st["sell_amount"] + st["ending_mv"] - st["buy_amount"] - st["fees"], 2)
        roi = round(pnl / st["buy_amount"] * 100, 2) if st["buy_amount"] > 0 else 0.0
        item = {
            **st,
            "buy_amount": round(st["buy_amount"], 2),
            "sell_amount": round(st["sell_amount"], 2),
            "ending_mv": round(st["ending_mv"], 2),
            "fees": round(st["fees"], 2),
            "net_pnl": pnl,
            "roi_pct": roi,
            "is_holding": st["ending_mv"] > 0,
        }
        by_stock.append(item)

        ind = st["industry"] or "未分类"
        ib = ind_map.setdefault(ind, {
            "industry": ind,
            "stock_count": 0,
            "buy_amount": 0.0,
            "sell_amount": 0.0,
            "ending_mv": 0.0,
            "fees": 0.0,
            "net_pnl": 0.0,
        })
        ib["stock_count"] += 1
        ib["buy_amount"] += item["buy_amount"]
        ib["sell_amount"] += item["sell_amount"]
        ib["ending_mv"] += item["ending_mv"]
        ib["fees"] += item["fees"]
        ib["net_pnl"] += pnl

    by_stock.sort(key=lambda x: -x["net_pnl"])
    by_industry = sorted(
        [
            {
                **v,
                "buy_amount": round(v["buy_amount"], 2),
                "sell_amount": round(v["sell_amount"], 2),
                "ending_mv": round(v["ending_mv"], 2),
                "fees": round(v["fees"], 2),
                "net_pnl": round(v["net_pnl"], 2),
                "roi_pct": round(v["net_pnl"] / v["buy_amount"] * 100, 2) if v["buy_amount"] > 0 else 0.0,
            }
            for v in ind_map.values()
        ],
        key=lambda x: -x["net_pnl"],
    )

    return {
        "status": "success",
        "data": {
            "by_stock": by_stock,
            "by_industry": by_industry,
        },
    }


# ── DELETE /api/backtest/{id} ──

@router.delete("/backtest/{backtest_id}")
def delete_backtest(backtest_id: int):
    """删除回测及其 NAV / 交易 / 持仓记录"""
    with _RUNNING_LOCK:
        ev = _CANCEL_EVENTS.get(backtest_id)
    if ev:
        ev.set()

    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT id FROM backtests WHERE id = ?", (backtest_id,))
        if not c.fetchone():
            raise HTTPException(status_code=404, detail="Backtest not found")
        c.execute("DELETE FROM backtest_nav WHERE backtest_id = ?", (backtest_id,))
        c.execute("DELETE FROM backtest_trades WHERE backtest_id = ?", (backtest_id,))
        c.execute("DELETE FROM backtest_positions WHERE backtest_id = ?", (backtest_id,))
        c.execute("DELETE FROM backtests WHERE id = ?", (backtest_id,))
        conn.commit()
    return {"status": "success", "message": "回测已删除"}
