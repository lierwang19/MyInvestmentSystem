# -*- coding: utf-8 -*-
"""
Portfolio API — 大数投资组合构建与账户再平衡规划
================================================
Endpoints:
  GET  /api/portfolio/defaults    获取默认组合参数（来自策略配置、大盘 PB 与账户资产口径）
  POST /api/portfolio/generate    生成大数投资目标组合（支持全市场排雷、备选股、整手测算与持仓差距对比）
"""
from __future__ import annotations

import logging
import os
from typing import Optional

import yaml
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT, USER_DB_PATH
from web.backend.database import get_db, get_db_readonly
from web.backend.services import production_market
from web.backend.utils import dict_factory

import build_portfolio

logger = logging.getLogger(__name__)
router = APIRouter()


class PortfolioRequest(BaseModel):
    capital: float = Field(default=1_000_000, gt=0)
    industry_cap: float = Field(default=0.03, gt=0, le=1.0)
    group_by: str = "tdx_l1"          # tdx_l1 | anchor_industry
    rank_by: str = "score"            # score | win_prob | pb_rel
    exclude_loss: bool = True
    exclude_high_risk: bool = True
    min_score: float = Field(default=0.0, ge=0, le=100)
    top_n_per_industry: int = Field(default=3, ge=1, le=5)
    scale_to_cap: bool = False
    account_id: Optional[str] = None


def _load_strategy_limits() -> dict:
    """从 dashu_v1.yaml 读取默认单行业上限、总仓位上限与最低持股数。"""
    defaults = {
        "industry_cap": 0.03,
        "max_total_ratio": 0.667,
        "min_portfolio_count": 30,
    }
    path = os.path.join(PROJECT_ROOT, "config", "strategies", "dashu_v1.yaml")
    if not os.path.exists(path):
        return defaults
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        limits = ((cfg.get("buy_rules") or {}).get("position_limits") or {})
        if limits.get("max_industry_pct"):
            defaults["industry_cap"] = round(float(limits["max_industry_pct"]) / 100.0, 4)
        if limits.get("max_total_position_pct"):
            defaults["max_total_ratio"] = round(float(limits["max_total_position_pct"]) / 100.0, 4)
        if limits.get("min_portfolio_count"):
            defaults["min_portfolio_count"] = int(limits["min_portfolio_count"])
    except Exception as e:
        logger.warning(f"读取 dashu_v1.yaml 仓位上限失败: {e}")
    return defaults


def _load_market_pb_context() -> dict:
    """读取当前全市场 PB 与按全局仓位公式计算出的目标仓位。"""
    market_pb = None
    market_pb_date = None
    target_ratio = None
    try:
        import engine as strategy_engine
        market_pb, _, market_pb_date = strategy_engine._fetch_market_pb(MARKET_DB_PATH)
        if market_pb and market_pb > 0:
            from web.backend.api.market import calculate_target_position
            target_ratio = calculate_target_position(market_pb)
    except Exception as e:
        logger.warning(f"读取大盘 PB 目标仓位失败: {e}")
    return {
        "market_pb": market_pb,
        "market_pb_date": market_pb_date,
        "target_position_ratio": target_ratio,
    }


def _load_account_capital_options(account_id: Optional[str]) -> Optional[dict]:
    """返回指定账户的三种资金基准：总资产、可用现金、净投入。"""
    if not account_id:
        return None
    try:
        with get_db_readonly() as conn:
            conn.row_factory = dict_factory
            c = conn.cursor()
            c.execute("SELECT id, name, cash_balance FROM accounts WHERE id = ?", (account_id,))
            acc = c.fetchone()
            if not acc:
                return None
            c.execute("SELECT ts_code, quantity, cost_price FROM holdings WHERE account_id = ? AND quantity > 0", (account_id,))
            holdings = c.fetchall()
            c.execute("""
                SELECT
                    COALESCE(SUM(CASE WHEN flow_type = 'DEPOSIT' THEN amount ELSE 0 END), 0) -
                    COALESCE(SUM(CASE WHEN flow_type = 'WITHDRAW' THEN amount ELSE 0 END), 0) AS net_invested
                FROM capital_flows
                WHERE account_id = ?
            """, (account_id,))
            cf_row = c.fetchone()
            net_inv = float((cf_row or {}).get("net_invested") or 0.0)

        px_map = build_portfolio._fetch_prices_and_1y_low(MARKET_DB_PATH, [h["ts_code"] for h in holdings])
        mv = 0.0
        for h in holdings:
            p = (px_map.get(h["ts_code"]) or {}).get("close") or float(h.get("cost_price") or 0)
            mv += float(h.get("quantity") or 0) * p
        cash = float(acc.get("cash_balance") or 0.0)
        return {
            "account_id": acc["id"],
            "account_name": acc["name"],
            "total_assets": round(cash + mv, 2),
            "market_value": round(mv, 2),
            "cash_balance": round(cash, 2),
            "net_invested": round(net_inv, 2),
            "holding_count": len(holdings),
        }
    except Exception as e:
        logger.warning(f"读取账户资金口径失败: {e}")
        return None


@router.get("/portfolio/defaults")
def get_portfolio_defaults(account_id: Optional[str] = Query(None)):
    """获取组合构建页默认参数、大盘 PB 目标仓位与账户资金多口径。"""
    limits = _load_strategy_limits()
    market_ctx = _load_market_pb_context()
    account_ctx = _load_account_capital_options(account_id)
    return {
        "status": "success",
        "data": {
            **limits,
            **market_ctx,
            "account": account_ctx,
        },
    }


@router.post("/portfolio/generate")
def generate_portfolio(req: PortfolioRequest):
    """生成大数投资目标组合及（可选）当前账户再平衡缺口。"""
    try:
        config_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
        enriched_path = os.path.join(PROJECT_ROOT, "market_enriched.csv")
        base_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")

        limits = _load_strategy_limits()
        market_ctx = _load_market_pb_context()

        # 正式 API 入口显式读取生产行情策略，配置异常时直接 503，绝不静默降级至离线模式
        try:
            pol = production_market.policy()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"生产行情策略不可用，拒绝回退离线数据: {exc}") from exc
        official_mode = bool(pol.get("enabled") and pol.get("canonical_valuation"))

        plan = build_portfolio.generate_portfolio_plan(
            capital=req.capital,
            ind_cap=req.industry_cap,
            config_path=config_path,
            user_db_path=USER_DB_PATH,
            market_db_path=MARKET_DB_PATH,
            enriched_path=enriched_path,
            base_path=base_path,
            group_by=req.group_by,
            rank_by=req.rank_by,
            exclude_loss=req.exclude_loss,
            exclude_high_risk=req.exclude_high_risk,
            min_score=req.min_score,
            top_n_per_industry=req.top_n_per_industry,
            scale_to_cap=req.scale_to_cap,
            max_total_ratio=limits["max_total_ratio"],
            target_ratio_by_market_pb=market_ctx.get("target_position_ratio"),
            account_id=req.account_id,
            official_mode=official_mode,
        )
        if plan.get("summary") is not None:
            plan["summary"]["market_pb"] = market_ctx.get("market_pb")
            plan["summary"]["market_pb_date"] = market_ctx.get("market_pb_date")
        return plan

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Portfolio generation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
