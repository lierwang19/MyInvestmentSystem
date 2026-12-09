# -*- coding: utf-8 -*-
"""
Risk Flags API — manages risk assessment/scanning for stocks.
Extracted from analysis.py for cleaner module separation.
"""
from fastapi import APIRouter, HTTPException
import os
import threading
import logging

from web.backend.config import MARKET_DB_PATH, PROJECT_ROOT, USER_DB_PATH
from web.backend.database import get_db
from web.backend.utils import dict_factory

logger = logging.getLogger(__name__)
router = APIRouter()

# ── 后台扫描状态（模块级，线程安全）──
_SCAN_STATE: dict = {
    "status":   "idle",   # idle | running | done | warning | error
    "progress": 0,
    "total":    0,
    "message":  "",
    "result":   None,
}
_SCAN_LOCK = threading.Lock()


def _get_tushare_token() -> str:
    """
    与 market.py 保持一致：优先从系统设置读取 token，再回退环境变量。
    """
    try:
        from web.backend.api.settings import get_setting_value
        token = get_setting_value("tushare_token", "")
        if token:
            return token
    except Exception:
        pass
    return os.environ.get("TUSHARE_TOKEN", "")


def _build_result_message(source: str, result: dict) -> tuple[str, str]:
    """返回 (status_out, message)。"""
    if result.get("total", 0) == 0:
        msg = result.get("message") or "无可扫描标的，请先执行「立即选股」生成优选池"
        return "warning", msg

    fetch_stats = result.get("fetch_stats", {})
    data_warnings = list(result.get("warnings") or [])
    if source == "tushare" and result.get("total", 0) > 0:
        for col, label in [
            ("debt_ratio_pct",           "负债率"),
            ("goodwill_intangibles_pct", "商誉占比"),
            ("controller_pledge_pct",    "质押率"),
        ]:
            if fetch_stats.get(col, 0) == 0:
                data_warnings.append(f"{label}全部为空（可能 Token 权限不足）")

    status_out = "warning" if data_warnings else "done"
    scope_label = "风险扫描完成" if result.get("pool_only") else "全市场风险扫描完成"
    msg = (
        f"{scope_label}：{result['total']} 只"
        f"（高风险 {result['high']} / 中风险 {result['medium']} / 低风险 {result['low']}"
        + (f" / 待核实 {result['unknown']}" if result.get("unknown") else "") + "）"
    )
    if data_warnings:
        msg += "。提示：" + "；".join(data_warnings)
    return status_out, msg


def _risk_scan_paths() -> dict:
    return {
        "market_db_path": MARKET_DB_PATH,
        "tdx_local_dir": os.path.join(PROJECT_ROOT, "data", "tdx_local"),
        "pledge_cache_path": os.path.join(PROJECT_ROOT, "data", "data_center", "csdc-pledge-cache.json"),
        "expand_universe": True,
    }


def _resolve_active_base_csv() -> str:
    default_csv = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    try:
        from web.backend.api.market import resolve_committed_industry_csv
        resolved = resolve_committed_industry_csv(default_csv)
        if resolved and os.path.isfile(resolved):
            return resolved
    except Exception:
        pass
    return default_csv


def _run_scan_background(base_path, user_db_path, skip_online, source, tushare_token, pool_only):
    """后台线程：执行 ETL，实时更新 _SCAN_STATE。"""
    def on_progress(current: int, total: int):
        with _SCAN_LOCK:
            _SCAN_STATE["progress"] = current
            _SCAN_STATE["total"]    = total

    try:
        import etl_financials
        result = etl_financials.run_etl(
            base_path=base_path,
            user_db_path=user_db_path,
            skip_online=skip_online,
            source=source,
            tushare_token=tushare_token,
            pool_only=pool_only,
            on_progress=on_progress,
            **_risk_scan_paths(),
        )
        status_out, msg = _build_result_message(source, result)
        with _SCAN_LOCK:
            _SCAN_STATE.update({
                "status":   status_out,
                "message":  msg,
                "result":   result,
                "progress": result.get("total", 0),
                "total":    result.get("total", 0),
            })
    except Exception as e:
        logger.exception("后台财务扫描失败")
        with _SCAN_LOCK:
            _SCAN_STATE.update({"status": "error", "message": str(e), "result": None})


# ── API 端点 ──────────────────────────────────────────────

@router.get("/analysis/risk-flags")
def get_risk_flags(industry: str = None, risk_level: str = None):
    """Get risk flags data, optionally filtered"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()

        try:
            c.execute("SELECT COUNT(*) as cnt FROM risk_flags")
            count = c.fetchone()["cnt"]
        except Exception:
            return {"status": "warning", "message": "risk_flags 表不存在或为空，请先运行风险标记扫描", "data": []}

        if count == 0:
            return {"status": "warning", "message": "无风险标记数据，请先运行风险标记扫描", "data": []}

        query = "SELECT * FROM risk_flags WHERE 1=1"
        params = []
        if industry:
            query += " AND industry = ?"
            params.append(industry)
        if risk_level:
            query += " AND risk_level = ?"
            params.append(risk_level)
        query += " ORDER BY negative_count DESC, ts_code"

        c.execute(query, params)
        rows = c.fetchall()
        return {"status": "success", "data": rows, "total": len(rows)}


@router.get("/analysis/risk-flags/scan-status")
def get_scan_status():
    """返回当前财务扫描进度（前端轮询用）。"""
    with _SCAN_LOCK:
        return dict(_SCAN_STATE)


@router.post("/analysis/risk-flags/scan")
def scan_risk_flags(
    skip_online: bool = False,
    source: str = None,       # "tdx" | "offline" | "akshare" | "tushare"
    pool_only: bool = False,  # True = 只扫活跃标的
):
    """
    触发风险标记 ETL 扫描。

    - source=tdx（默认）：本地通达信 gpcw/.cod + 中登周度质押批量接口，秒级覆盖全市场
    - source=offline：仅 ST 检测，秒级返回
    - source=tushare：后台异步执行，需配置 Tushare Token
    """
    effective_source = source or ("offline" if skip_online else "tdx")

    base_path    = _resolve_active_base_csv()
    user_db_path = USER_DB_PATH

    if not os.path.exists(base_path):
        raise HTTPException(status_code=400, detail="stock_industry_base.csv not found.")

    if effective_source not in {"tdx", "offline", "akshare", "tushare"}:
        raise HTTPException(status_code=400, detail=f"Unsupported risk source: {effective_source}")

    with _SCAN_LOCK:
        if _SCAN_STATE["status"] == "running":
            return {
                "status": "running",
                "message": f"风险扫描正在进行中 ({_SCAN_STATE['progress']}/{_SCAN_STATE['total']})，请稍候...",
                "progress": _SCAN_STATE["progress"],
                "total": _SCAN_STATE["total"],
            }
        _SCAN_STATE.update(status="running", progress=0, total=0,
                           message="正在扫描风险数据...", result=None)

    try:
        import etl_financials
        if effective_source == "tushare":
            token = _get_tushare_token()
            if not token:
                raise HTTPException(status_code=400, detail="未配置 Tushare Token，请在系统设置中填写")
            thread = threading.Thread(
                target=_run_scan_background,
                args=(base_path, user_db_path, skip_online, effective_source, token, pool_only),
                daemon=True,
            )
            thread.start()
            return {"status": "started", "message": "财务扫描已启动，请通过进度接口查询结果"}

        def on_progress(current, total):
            with _SCAN_LOCK:
                _SCAN_STATE.update(progress=current, total=total)

        result = etl_financials.run_etl(
            base_path=base_path, user_db_path=user_db_path,
            skip_online=skip_online, source=effective_source, tushare_token="",
            pool_only=pool_only, on_progress=on_progress,
            **_risk_scan_paths(),
        )
        status_out, message = _build_result_message(effective_source, result)
        with _SCAN_LOCK:
            _SCAN_STATE.update(status=status_out, message=message, result=result,
                               progress=result.get("total", 0), total=result.get("total", 0))
        return {**result, "status": "warning" if status_out == "warning" else "success", "message": message}
    except HTTPException:
        with _SCAN_LOCK:
            _SCAN_STATE.update(status="idle", message="", result=None)
        raise
    except Exception as exc:
        # A host worker or scheduler can own the cross-process ETL lock even
        # though this API's in-memory state was idle.
        busy = isinstance(exc, etl_financials.RiskScanBusy) if "etl_financials" in locals() else False
        if busy:
            logger.warning("风险扫描暂不可用: %s", exc)
        else:
            logger.exception("风险扫描失败")
        with _SCAN_LOCK:
            _SCAN_STATE.update(status="warning" if busy else "error", message=str(exc), result=None)
        if busy:
            return {"status": "warning", "message": str(exc)}
        raise HTTPException(status_code=500, detail=str(exc))
