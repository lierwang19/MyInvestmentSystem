# -*- coding: utf-8 -*-
"""Industry Valuation API — 一/二级行业历史 PB & PE_TTM 中位数与分位统计。"""
import math
import os
import shutil
import tempfile
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, BeforeValidator
from typing import Annotated, Optional

from web.backend.config import PROJECT_ROOT
from web.backend.response import StrictJSONRoute
from web.backend.security import require_admin_token
from web.backend.services.industry_valuation import (
    get_industry_valuation_history,
    get_industry_valuation_summary,
    rebuild_industry_valuation,
)

router = APIRouter(route_class=StrictJSONRoute)


def _reject_bool_float(v):
    if isinstance(v, bool) or type(v).__name__ == "bool_":
        raise ValueError("布尔值不能作为锚点数值")
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"非法数值: {v!r}") from exc
    if not math.isfinite(f):
        raise ValueError("锚点值必须为有限数值")
    return f


StrictFiniteFloat = Annotated[float, BeforeValidator(_reject_bool_float)]


class ApplyAnchorRequest(BaseModel):
    anchor_key: str
    metric: str  # 'pb' | 'pe_ttm'
    value: StrictFiniteFloat
    expected_hash: Optional[str] = None


@router.get("/industry-valuation/summary")
def api_industry_valuation_summary(
    level: str = Query("l2", pattern="^(l1|l2)$"),
    window: int = Query(5, ge=3, le=20),
):
    if window not in (3, 5, 10, 15, 20):
        raise HTTPException(status_code=400, detail="window 仅支持 3、5、10、15、20 年")
    data = get_industry_valuation_summary(level=level, window_years=window)
    return {"status": "success", "data": data}


@router.get("/industry-valuation/history")
def api_industry_valuation_history(
    level: str = Query("l2", pattern="^(l1|l2)$"),
    industry: str = Query(..., min_length=1),
    window: int = Query(5, ge=3, le=20),
):
    if window not in (3, 5, 10, 15, 20):
        raise HTTPException(status_code=400, detail="window 仅支持 3、5、10、15、20 年")
    data = get_industry_valuation_history(level=level, industry=industry, window_years=window)
    return {"status": "success", "data": data}


@router.post("/industry-valuation/refresh", dependencies=[Depends(require_admin_token)])
def api_industry_valuation_refresh():
    try:
        result = rebuild_industry_valuation()
        return {
            "status": "success",
            "message": f"行业估值统计已刷新（截至 {result['asof_date']}，耗时 {result['elapsed_sec']}s）",
            "data": result,
        }
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"刷新行业估值统计失败: {e}")


@router.put("/industry-valuation/apply-anchor", dependencies=[Depends(require_admin_token)])
def api_apply_industry_anchor(body: ApplyAnchorRequest):
    """用户手动确认后，在共用文件锁保护下将单个二级行业的参考锚点写入 config/scoring.yaml。"""
    from web.backend.api.settings import locked_scoring_yaml_update

    if body.metric not in ("pb", "pe_ttm"):
        raise HTTPException(status_code=400, detail="metric 必须为 pb 或 pe_ttm")
    ak = (body.anchor_key or "").strip()
    if not ak:
        raise HTTPException(status_code=400, detail="anchor_key 不能为空")
    if not math.isfinite(body.value) or body.value <= 0:
        raise HTTPException(status_code=400, detail="锚点值必须为大于 0 的有限数值")

    rounded_val = round(float(body.value), 2 if body.metric == "pb" else 1)

    def _mutate(cfg: dict):
        factor_cfg = cfg.setdefault("positives", {}).setdefault(body.metric, {})
        anchors = factor_cfg.setdefault("anchors_by_industry", {})
        anchors[ak] = rounded_val

    new_hash = locked_scoring_yaml_update(_mutate, expected_hash=body.expected_hash)

    label = "PB" if body.metric == "pb" else "PE(TTM)"
    return {
        "status": "success",
        "message": f"已将「{ak}」的 {label} 锚点更新为 {rounded_val}（原文件已备份为 .bak）",
        "data": {"anchor_key": ak, "metric": body.metric, "value": rounded_val, "config_hash": new_hash},
    }
