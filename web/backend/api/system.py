from __future__ import annotations
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, UploadFile
from web.backend import file_lock as fcntl
import hashlib
import subprocess
import os
import sys
import time
import uuid
import logging
from pathlib import Path, PurePosixPath
import re

logger = logging.getLogger(__name__)
from web.backend.security import require_admin_token, require_strict_admin_token

router = APIRouter(dependencies=[Depends(require_admin_token)])


def _win_no_window_kwargs() -> dict:
    """Suppress console window popups when spawning background subprocesses on Windows."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


@router.get('/system/data-center')
def get_data_center():
    from web.backend.services import data_center, production_market
    return {'status':'success','data':data_center.status(PROJECT_ROOT,production_market.as_of_day())}


@router.post('/system/data-center/jobs', dependencies=[Depends(require_strict_admin_token)])
def enqueue_data_center_job(body: dict):
    from fastapi import HTTPException
    from web.backend.services import data_center
    try:
        kind=body.get('kind');opts=None
        if kind in ('repair','recalculate','regrab','validation'):
            from web.backend.services import data_maintenance, production_market
            plan=data_maintenance.preview(PROJECT_ROOT,kind,body.get('options'),production_market.as_of_day())
            if plan['blocked']:raise ValueError(plan['blocked'])
            opts=plan['options']
        job,created=data_center.enqueue(PROJECT_ROOT,kind,opts)
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    return {'status':'success' if created else 'warning','data':job,
            'message':'任务已排队' if created else '已有任务执行中，请等待完成'}

@router.get('/system/data-center/diagnostics')
def data_center_diagnostics(scope: str = 'universe'):
    from fastapi import HTTPException
    from web.backend.services import data_maintenance, production_market
    try:
        return {'status':'success','data':data_maintenance.diagnose(PROJECT_ROOT,production_market.as_of_day(),scope)}
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc


@router.post('/system/data-center/preview')
def preview_data_center_job(body: dict):
    from fastapi import HTTPException
    from web.backend.services import data_maintenance, production_market
    try:
        return {'status':'success','data':data_maintenance.preview(PROJECT_ROOT,body.get('kind'),body.get('options'),production_market.as_of_day())}
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc


# Global state to track refresh status (Primitive locking)
REFRESH_STATE = {
    "status": "idle", # idle, running
    "last_run": None,
    "last_error": None
}

from web.backend.config import PROJECT_ROOT, MARKET_DB_PATH, USER_DB_PATH, REFERENCE_DB_PATH
from web.backend.time_utils import sh_compact_timestamp, sh_now, sh_timestamp_str
from web.backend.upload_security import MAX_GENERIC_UPLOAD_BYTES, read_limited_upload

_HK_CODE_RE = re.compile(r"^\d{5}\.HK$")
_YYYYMMDD_RE = re.compile(r"^\d{8}$")

def run_market_refresh_script():
    global REFRESH_STATE
    REFRESH_STATE["status"] = "running"
    REFRESH_STATE["last_error"] = None
    
    from web.backend.config import resolve_bundled_path
    script_path = resolve_bundled_path("scripts", "etl", "make_market_enriched_from_db.py")
    base_file = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    db_file = MARKET_DB_PATH
    
    # Check dependencies
    if not os.path.exists(db_file):
        REFRESH_STATE["status"] = "error"
        REFRESH_STATE["last_error"] = "market.db not found"
        return

    cmd = [
        sys.executable,
        script_path,
        "--base", base_file,
        "--db", db_file,
        "--use-tushare", "1"
    ]
    
    # Inject Tushare token from settings into subprocess environment
    env = os.environ.copy()
    try:
        from web.backend.api.settings import get_setting_value
        token = get_setting_value('tushare_token', '')
        if token:
            env["TUSHARE_TOKEN"] = token
    except Exception:
        pass
    
    try:
        # 30 分钟上限：ETL 脚本挂死时不能无限占用后台任务线程
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                cwd=PROJECT_ROOT, env=env, timeout=1800, **_win_no_window_kwargs())

        if result.returncode == 0:
            REFRESH_STATE["status"] = "idle"
            REFRESH_STATE["last_run"] = sh_now().strftime("%H:%M:%S")
            logger.info("Market Refresh Success: %s", (result.stdout or "")[-500:])
        else:
            REFRESH_STATE["status"] = "error"
            REFRESH_STATE["last_error"] = result.stderr
            logger.error("Market Refresh Failed: %s", (result.stderr or "")[-500:])

    except Exception as e:
        REFRESH_STATE["status"] = "error"
        REFRESH_STATE["last_error"] = str(e)
        logger.error("Market Refresh Exception: %s", str(e))

# ETL State (separate from refresh)
ETL_STATE = {
    "status": "idle",   # idle | running | error
    "mode": "",         # full | fill_missing | retry_failed
    "last_run": None,
    "last_error": None,
    "progress": "",
    "last_stdout": "",
    "last_stderr": "",
}

import threading
from collections import deque

def _etl_tail(dq: deque, line: str, maxlines: int = 12) -> None:
    dq.append(line.rstrip("\n"))
    while len(dq) > maxlines:
        dq.popleft()


def _build_fill_missing_base(base_path: str):
    """
    构建"补齐缺失"临时 base CSV。
    返回三元组 (ok: bool, path_or_none: str | None, error_msg: str | None)：
      - (True,  path,  None)  → 有 actionable 股票，路径已写好
      - (True,  None,  None)  → 无 actionable 股票，正常静默结束
      - (False, None,  msg)   → 环境故障（CSV 缺失/market.db 未初始化），应报错
    """
    import csv as _csv
    import tempfile
    from datetime import datetime, timedelta
    from web.backend.database import get_market_db

    # 1. load universe
    universe_rows: list = []
    seen_codes: set = set()
    try:
        with open(base_path, encoding="utf-8-sig") as f:
            reader = _csv.DictReader(f)
            for row in reader:
                code = (row.get("ts_code") or "").strip()
                if code and not code.endswith(".BJ") and code not in seen_codes:
                    universe_rows.append(row)
                    seen_codes.add(code)
    except Exception as e:
        return (False, None, f"无法读取 stock_industry_base.csv：{e}")

    if not universe_rows:
        return (False, None, "stock_industry_base.csv 为空或格式错误，无法确定目标 universe")

    # 2. query DB
    updated_set: set = set()
    max_dates: dict = {}
    latest_date: str | None = None

    with get_market_db() as conn:
        if conn:
            row = conn.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
            latest_date = row[0] if row else None
            if latest_date:
                updated_set = {
                    r[0] for r in conn.execute(
                        "SELECT DISTINCT ts_code FROM daily_price WHERE trade_date = ?",
                        [latest_date]
                    ).fetchall()
                }
                max_dates = dict(conn.execute(
                    "SELECT ts_code, MAX(trade_date) FROM daily_price GROUP BY ts_code"
                ).fetchall())

    if not latest_date:
        return (False, None, "market.db 中 daily_price 无数据，请先执行全量入库")

    # 3. classify
    universe_codes = {r["ts_code"] for r in universe_rows}
    not_covered = universe_codes - updated_set
    never_seen = {c for c in not_covered if c not in max_dates}
    stale = not_covered - never_seen

    try:
        latest_dt = datetime.strptime(latest_date, "%Y-%m-%d")
        threshold = (latest_dt - timedelta(days=10)).strftime("%Y-%m-%d")
        recently_stale = {c for c in stale if max_dates.get(c, "") >= threshold}
    except Exception:
        recently_stale = set(stale)

    actionable = never_seen | recently_stale
    if not actionable:
        return (True, None, None)  # 正常：没有缺口

    # 4. write temp CSV
    actionable_rows = [r for r in universe_rows if r["ts_code"] in actionable]
    fieldnames = list(universe_rows[0].keys())
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".csv", delete=False,
            encoding="utf-8", newline="", prefix="etl_fill_"
        ) as tmp:
            tmp_name = tmp.name
            writer = _csv.DictWriter(tmp, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(actionable_rows)
    except Exception:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise

    ETL_STATE["progress"] = (
        f"补齐模式：待补 {len(actionable)} 只"
        f"（{len(never_seen)} 只从未入库 + {len(recently_stale)} 只近期落后）"
    )
    logger.info(f"fill_missing base CSV: {tmp_name}, actionable={len(actionable)}")
    return (True, tmp_name, None)


def run_etl_market_script(mode: str = "full"):
    global ETL_STATE
    ETL_STATE["status"]  = "running"
    ETL_STATE["mode"]    = mode
    ETL_STATE["last_error"] = None
    ETL_STATE["progress"]   = "正在准备..."
    ETL_STATE["last_stdout"] = ""
    ETL_STATE["last_stderr"] = ""

    # 带超时等待写锁（避免与 drip 冲突，最多等 5 分钟）
    _mdb_lock = None
    _lock_acquired = False
    try:
        from web.backend.drip_sync import market_db_write_lock, maybe_resume_drip_after_manual_etl
        _mdb_lock = market_db_write_lock
    except Exception:
        maybe_resume_drip_after_manual_etl = lambda: None

    if _mdb_lock is not None:
        _lock_acquired = _mdb_lock.acquire(timeout=300)
        if not _lock_acquired:
            ETL_STATE["status"] = "idle"
            ETL_STATE["last_error"] = "无法获取写锁（等待超时 5 分钟），drip 可能正在运行"
            try:
                maybe_resume_drip_after_manual_etl()
            except Exception:
                pass
            return

    from web.backend.config import resolve_bundled_path
    script_path = resolve_bundled_path("scripts", "etl", "get_market_data_db_robust.py")
    db_path     = MARKET_DB_PATH
    out_path    = os.path.join(PROJECT_ROOT, "market_enriched.csv")
    base_path   = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")

    def _release_lock_and_resume():
        if _lock_acquired and _mdb_lock is not None:
            try:
                _mdb_lock.release()
            except Exception:
                pass
        try:
            maybe_resume_drip_after_manual_etl()
        except Exception:
            pass

    if not os.path.exists(script_path):
        ETL_STATE["status"]     = "error"
        ETL_STATE["last_error"] = f"ETL script not found: {script_path}"
        _release_lock_and_resume()
        return

    temp_base: str | None = None
    actual_base = base_path

    if mode == "fill_missing":
        ok, temp_path, err_msg = _build_fill_missing_base(base_path)
        if not ok:
            # 环境故障：CSV 缺失/market.db 未初始化
            ETL_STATE["status"]     = "error"
            ETL_STATE["last_error"] = err_msg
            ETL_STATE["progress"]   = ""
            ETL_STATE["mode"]       = ""
            logger.error(f"fill_missing: {err_msg}")
            _release_lock_and_resume()
            return
        if temp_path is None:
            # 正常情况：没有 actionable 缺口，静默结束
            ETL_STATE["status"]   = "idle"
            ETL_STATE["progress"] = "补齐缺失：当前无缺口，无需入库"
            ETL_STATE["mode"]     = ""
            logger.info("fill_missing: no actionable stocks, skipping ETL")
            _release_lock_and_resume()
            return
        temp_base = temp_path
        actual_base = temp_base

    cmd = [
        sys.executable, script_path,
        "--base", actual_base,
        "--end-target", "today",
        "--skip-spot", "1",
        "--order", "tx,sina,ts,em",
        "--db", db_path,
        "--out", out_path,
    ]
    if mode == "retry_failed":
        cmd += ["--retry-failed-only", "1"]

    env = os.environ.copy()
    try:
        from web.backend.api.settings import get_setting_value
        token = get_setting_value("tushare_token", "")
        if token:
            env["TUSHARE_TOKEN"] = token
    except Exception:
        pass

    stdout_dq: deque = deque()
    stderr_dq: deque = deque()

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=PROJECT_ROOT, env=env, **_win_no_window_kwargs(),
        )

        def _read_stdout():
            for line in proc.stdout:
                _etl_tail(stdout_dq, line)
                ETL_STATE["last_stdout"] = "\n".join(stdout_dq)
                stripped = line.strip()
                if stripped:
                    ETL_STATE["progress"] = stripped[-120:]

        def _read_stderr():
            for line in proc.stderr:
                _etl_tail(stderr_dq, line)
                ETL_STATE["last_stderr"] = "\n".join(stderr_dq)

        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_out.start()
        t_err.start()

        try:
            proc.wait(timeout=3600)   # 1-hour hard cap
        except subprocess.TimeoutExpired:
            proc.kill()
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            ETL_STATE["status"]     = "error"
            ETL_STATE["last_error"] = "ETL 超时（> 60 分钟）"
            ETL_STATE["progress"]   = ""
            return

        t_out.join(timeout=5)
        t_err.join(timeout=5)

        if proc.returncode == 0:
            ETL_STATE["status"] = "idle"
            ETL_STATE["progress"] = ""
            ETL_STATE["last_run"] = sh_now().strftime("%H:%M:%S")
            logger.info(f"ETL success (mode={mode})")
        else:
            ETL_STATE["status"]     = "error"
            ETL_STATE["last_error"] = (
                ETL_STATE["last_stderr"] or ETL_STATE["last_stdout"] or "Unknown error"
            )
            ETL_STATE["progress"] = ""
            logger.error(f"ETL failed (mode={mode}): {ETL_STATE['last_error'][:200]}")

    except Exception as e:
        ETL_STATE["status"]     = "error"
        ETL_STATE["last_error"] = str(e)
        ETL_STATE["progress"]   = ""
        logger.error(f"ETL exception (mode={mode}): {e}")
    finally:
        if _lock_acquired and _mdb_lock is not None:
            try:
                _mdb_lock.release()
            except Exception:
                pass
        try:
            maybe_resume_drip_after_manual_etl()
        except Exception:
            pass
        if temp_base and os.path.exists(temp_base):
            try:
                os.remove(temp_base)
            except Exception:
                pass

@router.post("/system/refresh-market")
async def refresh_market(background_tasks: BackgroundTasks):
    # pending 占位与检查之间无 await，事件循环内原子完成，防并发双击重复排队
    if REFRESH_STATE["status"] in ("running", "pending"):
        return {"status": "warning", "message": "Refresh already in progress"}

    REFRESH_STATE["status"] = "pending"
    background_tasks.add_task(run_market_refresh_script)
    return {"status": "success", "message": "Market data refresh started in background"}

@router.post("/system/etl-market", dependencies=[Depends(require_strict_admin_token)])
async def etl_market(background_tasks: BackgroundTasks, mode: str = "full"):
    from web.backend.services import production_market
    if production_market.policy().get("canonical_database"):
        raise HTTPException(status_code=409, detail="正式通达信模式下禁止旧行情 ETL 直写 market.db，请通过数据中心发布流程更新")
    if ETL_STATE["status"] in ("running", "pending"):
        return {"status": "warning", "message": "ETL already in progress", "current_mode": ETL_STATE.get("mode", "")}
    # 与估值入库互斥，两个脚本都写 market.db
    if VALUATION_ETL_STATE["status"] in ("running", "pending"):
        return {"status": "warning", "message": "估值入库正在进行中，请等待完成后再启动行情入库"}

    valid_modes = ("full", "fill_missing", "retry_failed")
    if mode not in valid_modes:
        return {"status": "error", "message": f"Invalid mode. Must be one of: {valid_modes}"}

    # 占位 + 暂停 drip（通过互斥后才执行）
    ETL_STATE["status"] = "pending"
    try:
        from web.backend.drip_sync import pause_drip_for_manual_etl
        pause_drip_for_manual_etl()
    except Exception:
        pass

    background_tasks.add_task(run_etl_market_script, mode)
    labels = {"full": "全量入库", "fill_missing": "补齐缺失", "retry_failed": "重试失败记录"}
    return {"status": "success", "message": f"{labels[mode]}已启动（后台运行）", "mode": mode}

_LATEST_TRADE_DATE_SQL = {
    "market_raw_daily": "SELECT MAX(trade_date) FROM market_raw_daily",
    "market_valuation": "SELECT MAX(trade_date) FROM market_valuation",
    "daily_price": "SELECT MAX(trade_date) FROM daily_price",
}


def _query_latest_trade_date(conn, table: str) -> Optional[str]:
    sql = _LATEST_TRADE_DATE_SQL.get(table)
    if not sql:
        return None
    try:
        row = conn.execute(sql).fetchone()
        if row and row[0]:
            return str(row[0])
    except Exception:
        return None
    return None


@router.get("/system/status")
def get_system_status():  # 同步 def：CSV/SQLite 读走线程池，不阻塞事件循环
    status = REFRESH_STATE.copy()
    status["etl"] = ETL_STATE.copy()

    # 优先读取通达信正式入库表：market_raw_daily（行情入库）与 market_valuation（估值更新）
    from web.backend.database import get_market_db
    try:
        with get_market_db() as conn:
            if conn:
                db_date = _query_latest_trade_date(conn, "market_raw_daily") or _query_latest_trade_date(conn, "daily_price")
                if db_date:
                    status["db_date"] = db_date
                valuation_date = _query_latest_trade_date(conn, "market_valuation")
                if valuation_date:
                    status["data_date"] = valuation_date
    except Exception:
        pass

    # 若 market_valuation 无数据，回退读取旧快照 CSV
    if not status.get("data_date"):
        csv_path = os.path.join(PROJECT_ROOT, "market_enriched.csv")
        if os.path.exists(csv_path):
            try:
                import csv
                with open(csv_path, 'r', encoding='utf-8', newline='') as f:
                    reader = csv.reader(f)
                    header = next(reader)
                    if "snapshot_trade_date" in header:
                        idx = header.index("snapshot_trade_date")
                        first_row = next(reader, None)
                        if first_row and len(first_row) > idx:
                            status["data_date"] = first_row[idx]
            except Exception as e:
                status["data_date_error"] = str(e)

    return status

@router.get("/system/scheduler-config")
def get_scheduler_config():  # 同步 def：文件 I/O 走线程池
    """Get current scheduler configuration with live last_run and next_run metadata"""
    from web.backend.scheduler import (
        get_schedule_config,
        get_last_run_snapshot,
        _scheduler,
        CANONICAL_JOB_NAMES,
        CANONICAL_JOB_DESCRIPTIONS,
        _format_canonical_valuation_detail,
    )
    from web.backend.services import production_market

    # 只读合并内存与 DB 持久化状态（涵盖跨进程 post_publish_catchup），绝不回写 SCHEDULER_LAST_RUN
    last_run_snapshot = get_last_run_snapshot()
    canonical_mode = bool(production_market.policy().get("canonical_valuation"))
    config = get_schedule_config()
    enriched = {}
    for job_id, cfg in config.items():
        item = dict(cfg)
        if canonical_mode:
            if job_id in CANONICAL_JOB_NAMES:
                item["name"] = CANONICAL_JOB_NAMES[job_id]
            if job_id in CANONICAL_JOB_DESCRIPTIONS:
                item["description"] = CANONICAL_JOB_DESCRIPTIONS[job_id]
        last = last_run_snapshot.get(job_id)
        if isinstance(last, dict):
            last_copy = dict(last)
            if job_id == "valuation_build" and isinstance(last_copy.get("detail"), str):
                last_copy["detail"] = _format_canonical_valuation_detail(last_copy["detail"])
            item["last_run"] = last_copy
        else:
            item["last_run"] = None
        next_run = None
        try:
            job = _scheduler.get_job(job_id) if _scheduler else None
            if job and job.next_run_time:
                next_run = job.next_run_time.strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
        item["next_run"] = next_run
        enriched[job_id] = item
    return {"status": "success", "data": enriched, "canonical_mode": canonical_mode}

@router.put("/system/scheduler-config", dependencies=[Depends(require_strict_admin_token)])
def update_scheduler_config(body: dict):  # 同步 def：文件 I/O 走线程池
    """Update scheduler configuration and apply changes"""
    from apscheduler.triggers.cron import CronTrigger
    from web.backend.scheduler import save_schedule_config, apply_schedule, get_schedule_config
    from web.backend.services import production_market

    if production_market.policy().get("canonical_valuation"):
        raise HTTPException(
            status_code=403,
            detail="正式库模式下定时任务由生产策略统一托管，禁止通过接口修改调度时间",
        )

    if not isinstance(body, dict):
        return {"status": "error", "message": "Invalid request body"}
    new_config = body.get("config", {})
    if not isinstance(new_config, dict) or not new_config:
        return {"status": "error", "message": "No config provided"}

    # Strict validation + serialized atomic apply & persist under _SCHEDULE_CONFIG_LOCK
    from copy import deepcopy
    from web.backend.scheduler import _SCHEDULE_CONFIG_LOCK

    with _SCHEDULE_CONFIG_LOCK:
        previous = get_schedule_config()
        current = deepcopy(previous)
        for job_id, cfg in new_config.items():
            if job_id not in current:
                continue
            if not isinstance(cfg, dict):
                return {"status": "error", "message": f"Invalid config entry for {job_id}"}
            hour = cfg.get("hour", current[job_id]["hour"])
            minute = cfg.get("minute", current[job_id]["minute"])
            if (
                not isinstance(hour, int)
                or isinstance(hour, bool)
                or not isinstance(minute, int)
                or isinstance(minute, bool)
                or not (0 <= hour <= 23)
                or not (0 <= minute <= 59)
            ):
                return {"status": "error", "message": f"Invalid time for {job_id}: {hour}:{minute}"}
            try:
                CronTrigger(hour=hour, minute=minute)
            except Exception as exc:
                return {"status": "error", "message": f"Invalid trigger for {job_id}: {exc}"}
            current[job_id]["hour"] = hour
            current[job_id]["minute"] = minute
            if "enabled" in cfg:
                if not isinstance(cfg["enabled"], bool):
                    return {"status": "error", "message": f"Invalid enabled flag for {job_id}"}
                current[job_id]["enabled"] = cfg["enabled"]

        # 先应用已验证计划到运行中的调度器；失败时直接回滚调度器作业（DB 尚未改动）
        try:
            apply_schedule(config_override=current)
        except Exception as exc:
            logger.error("Failed to apply updated scheduler config, restoring previous jobs: %s", exc)
            restore_err = None
            try:
                apply_schedule(config_override=previous)
            except Exception as r_exc:
                restore_err = str(r_exc)
                logger.error("Failed to restore previous scheduler jobs: %s", r_exc)
            if restore_err:
                return {
                    "status": "error",
                    "message": f"应用定时任务配置失败且回滚作业异常（请检查调度状态）: {exc}; rollback={restore_err}",
                    "rollback_ok": False,
                }
            return {
                "status": "error",
                "message": f"应用定时任务配置失败，已回滚原作业: {exc}",
                "rollback_ok": True,
            }

        # 再持久化到数据库；若持久化失败则回滚调度器作业并明确报告实际恢复结果
        if not save_schedule_config(current):
            restore_err = None
            try:
                apply_schedule(config_override=previous)
            except Exception as r_exc:
                restore_err = str(r_exc)
                logger.error("Failed to restore previous scheduler jobs after DB save failure: %s", r_exc)
            if restore_err:
                return {
                    "status": "error",
                    "message": f"保存配置失败且回滚运行中作业异常（DB 与运行态可能不一致）: {restore_err}",
                    "rollback_ok": False,
                }
            return {
                "status": "error",
                "message": "保存配置失败，已回滚运行中作业",
                "rollback_ok": True,
            }

        return {"status": "success", "message": "定时任务配置已更新", "data": current}

@router.get("/system/backup", dependencies=[Depends(require_strict_admin_token)])
def backup_system_data():
    """Create a backup of user_data.db and config/"""
    import zipfile
    import io
    from fastapi.responses import StreamingResponse
    
    # Create valid filename with timestamp
    timestamp = sh_compact_timestamp()
    filename = f"backup_{timestamp}.zip"
    
    # Create in-memory zip
    mem_zip = io.BytesIO()
    
    with zipfile.ZipFile(mem_zip, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Add user_data.db (verify parent dir & db file are non-symlink regular file before SQLite backup)
        db_path = USER_DB_PATH
        db_p = Path(db_path)
        if db_p.exists() and not db_p.is_symlink() and not db_p.parent.is_symlink() and db_p.is_file():
            import sqlite3
            import tempfile
            fd, tmp_path = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            try:
                src = sqlite3.connect(db_p.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
                try:
                    dst = sqlite3.connect(tmp_path, timeout=15)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
                zf.write(tmp_path, "data/user_data.db")
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            
        # Add whitelisted restorable config files (dir_fd+O_NOFOLLOW on POSIX; symlink-checked paths on Windows)
        project_root_raw = Path(PROJECT_ROOT)
        project_root = project_root_raw.resolve()
        if sys.platform == "win32":
            if not project_root_raw.is_symlink():
                for rel_cfg in sorted(RESTORABLE_CONFIG_FILES):
                    parts = Path(rel_cfg).parts
                    if not parts or parts[0] != "config" or any(p in {"", ".", ".."} for p in parts):
                        continue
                    probe = project_root
                    is_safe = True
                    for comp in parts:
                        probe = probe / comp
                        try:
                            if probe.is_symlink():
                                is_safe = False
                                break
                        except OSError:
                            is_safe = False
                            break
                    if not is_safe:
                        continue
                    try:
                        resolved_cfg = probe.resolve()
                        if resolved_cfg.is_relative_to(project_root) and resolved_cfg.is_file():
                            zf.writestr(rel_cfg, resolved_cfg.read_bytes())
                    except OSError:
                        continue
        else:
            dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                root_fd = os.open(str(project_root), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            except OSError:
                root_fd = None
            if root_fd is not None:
                try:
                    for rel_cfg in sorted(RESTORABLE_CONFIG_FILES):
                        parts = Path(rel_cfg).parts
                        if not parts or parts[0] != "config":
                            continue
                        cur_fd = root_fd
                        opened_fds: list[int] = []
                        try:
                            for comp in parts[:-1]:
                                nxt = os.open(comp, dir_flags, dir_fd=cur_fd)
                                opened_fds.append(nxt)
                                cur_fd = nxt
                            ffd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
                            with os.fdopen(ffd, "rb") as cfg_fp:
                                zf.writestr(rel_cfg, cfg_fp.read())
                        except OSError:
                            continue
                        finally:
                            for ofd in reversed(opened_fds):
                                os.close(ofd)
                finally:
                    os.close(root_fd)
    
    mem_zip.seek(0)
    
    return StreamingResponse(
        mem_zip, 
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

@router.post("/system/restore", dependencies=[Depends(require_strict_admin_token)])
async def restore_system_data(file: UploadFile):
    """Restore system data from backup zip"""
    import zipfile

    if not (file.filename or "").lower().endswith(".zip"):
        return {"status": "error", "message": "Invalid file type. Please upload a .zip file."}

    # W5: 旧路径兼容模式下拒绝恢复。启动时 USER_DB_PATH 若仍指向根目录旧库，
    # 恢复却会写入 data/user_data.db，当前进程继续读写旧库、重启后才切换，
    # 新旧数据分叉。先迁移 DB 到 data/ 并重启，再做恢复。
    _canonical_user_db = os.path.abspath(os.path.join(PROJECT_ROOT, "data", "user_data.db"))
    if os.path.abspath(USER_DB_PATH) != _canonical_user_db:
        return {"status": "error",
                "message": "检测到数据库仍在旧位置（项目根目录）。请先将其移动到 data/ 目录并重启后端，再恢复备份，避免新旧库数据分叉。"}

    try:
        # Read uploaded zip — 100MB 上限防超大上传耗尽内存
        from web.backend.upload_security import read_limited_upload
        content = await read_limited_upload(file, max_bytes=100 * 1024 * 1024, label="备份压缩包")
        import io
        import tempfile
        from starlette.concurrency import run_in_threadpool
        from web.backend.database import pending_restore_path, validate_user_db
        zip_file = io.BytesIO(content)

        # Verify zip
        if not zipfile.is_zipfile(zip_file):
             return {"status": "error", "message": "Invalid zip file."}

        # Extract
        with zipfile.ZipFile(zip_file, 'r') as zf:
            # W4: 保留 (zip 内原始名, 映射后目标名)：读取必须用原始名
            #（旧备份包里是根目录的 user_data.db），落盘才用映射名。
            pairs, skipped_members = _collect_restore_pairs(zf)

            if not pairs:
                return {
                    "status": "warning",
                    "message": "No valid backup files found in zip (user_data.db or whitelisted config/)",
                    "skipped_members": skipped_members,
                }

            # 阶段 1：整包解压到临时文件并全部校验；任何失败都不改动现有文件。
            # Zip Bomb 防护：分块读写并累计字节数，单成员或整包超过上限立即拒绝。
            MAX_RESTORE_UNCOMPRESSED_BYTES = 512 * 1024 * 1024

            staged = []      # [(tmp_path, target_path, is_db)]
            replaced = []    # [(target_path, backup_path or None)]
            kept_backups = []  # 回滚失败、需保留的 [(target_path, backup_path)]

            def _extract_and_validate():
                """同步解压 + validate_user_db，经 run_in_threadpool 调用，不阻塞事件循环"""
                total_written = 0
                for original_name, target_name in pairs:
                    target_path = _resolve_restore_target(target_name)
                    if target_path.exists() and not target_path.is_file():
                        raise ValueError(f"恢复目标已存在且不是普通文件：{target_name}")
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp_path = tempfile.mkstemp(suffix=".restore-tmp", dir=str(target_path.parent))
                    os.close(fd)
                    staged.append((tmp_path, target_path, target_name == "data/user_data.db"))
                    member_bytes = 0
                    with zf.open(original_name) as src, open(tmp_path, "wb") as dst:
                        while True:
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            member_bytes += len(chunk)
                            total_written += len(chunk)
                            if (member_bytes > MAX_RESTORE_UNCOMPRESSED_BYTES
                                    or total_written > MAX_RESTORE_UNCOMPRESSED_BYTES):
                                raise ValueError("备份包解压体积超出安全上限")
                            dst.write(chunk)
                    if target_name == "data/user_data.db":
                        validate_user_db(tmp_path)
                        from web.backend.database import _preflight_legacy_reference_migration
                        _preflight_legacy_reference_migration(tmp_path, REFERENCE_DB_PATH)

            try:
                await run_in_threadpool(_extract_and_validate)

                has_db = any(is_db for _, _, is_db in staged)
                if has_db:
                    # 整包含用户库时，将 user_data.db 与白名单配置打包进同一个临时目录，单次原子 os.replace 发布为整包，
                    # 绝不出现「新配置配旧待恢复库」的两步分裂发布；跨挂载点用 copy2 + unlink 避免 EXDEV。
                    from web.backend.database import pending_restore_bundle_dir
                    import shutil as _shutil
                    bundle_root = Path(pending_restore_bundle_dir(USER_DB_PATH))
                    bundle_tmp = bundle_root.with_name(bundle_root.name + f".tmp-{os.getpid()}")
                    if bundle_tmp.exists():
                        _shutil.rmtree(bundle_tmp)
                    bundle_tmp.mkdir(parents=True, exist_ok=True)
                    project_root_res = Path(PROJECT_ROOT).resolve()
                    try:
                        for tmp_path, target_path, is_db in staged:
                            if is_db:
                                dest = bundle_tmp / "user_data.db"
                                os.replace(tmp_path, dest)
                            else:
                                rel = target_path.resolve().relative_to(project_root_res)
                                dest = bundle_tmp / rel
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                _shutil.copy2(tmp_path, dest)
                                os.unlink(tmp_path)
                        bundle_prev = bundle_root.with_name(bundle_root.name + f".prev-{os.getpid()}")
                        had_prev = bundle_root.exists()
                        if had_prev:
                            if bundle_prev.exists():
                                _shutil.rmtree(bundle_prev, ignore_errors=True)
                            os.replace(bundle_root, bundle_prev)
                        try:
                            os.replace(bundle_tmp, bundle_root)
                        except Exception:
                            if had_prev and bundle_prev.exists() and not bundle_root.exists():
                                try:
                                    os.replace(bundle_prev, bundle_root)
                                except OSError:
                                    pass
                            raise
                        if had_prev and bundle_prev.exists():
                            _shutil.rmtree(bundle_prev, ignore_errors=True)
                    except Exception:
                        if bundle_tmp.exists():
                            _shutil.rmtree(bundle_tmp, ignore_errors=True)
                        raise
                else:
                    # 仅恢复配置文件（无用户库）：保留原文件以便回滚
                    for tmp_path, target_path, is_db in staged:
                        if is_db:
                            continue
                        backup_path = None
                        if target_path.exists():
                            fd, backup_path = tempfile.mkstemp(suffix=".restore-bak", dir=str(target_path.parent))
                            os.close(fd)
                            try:
                                os.replace(target_path, backup_path)
                            except OSError:
                                os.unlink(backup_path)
                                raise
                        replaced.append((target_path, backup_path))
                        os.replace(tmp_path, target_path)
            except Exception as restore_error:
                # 回滚已替换的配置；已有的待恢复快照不受影响（仅成功时才被覆盖）
                for target_path, backup_path in reversed(replaced):
                    try:
                        if backup_path:
                            os.replace(backup_path, target_path)
                        elif target_path.exists():
                            target_path.unlink()
                    except OSError:
                        if backup_path:
                            # 回滚失败的备份是原配置的唯一副本，必须保留供人工恢复
                            kept_backups.append((target_path, backup_path))
                        logger.exception("恢复回滚失败：%s（原配置备份：%s）", target_path, backup_path)
                if kept_backups:
                    hints = "；".join(f"{b} → {t}" for t, b in kept_backups)
                    raise RuntimeError(
                        f"{restore_error}。配置回滚失败，原配置备份已保留，请手动复制回原位置：{hints}"
                    ) from restore_error
                raise
            finally:
                # 提交点是发布 .restore-pending；此后的临时文件清理失败只记警告，
                # 不能把已生效的恢复报告为失败。回滚失败保留的备份不删除。
                kept = {b for _, b in kept_backups}
                leftovers = [t for t, _, _ in staged] + [b for _, b in replaced if b and b not in kept]
                for leftover in leftovers:
                    try:
                        if os.path.exists(leftover):
                            os.unlink(leftover)
                    except OSError:
                        logger.warning("恢复临时文件清理失败，可手动删除：%s", leftover, exc_info=True)
            restored_count = len(staged)

        return {
            "status": "success",
            "message": f"已接收 {restored_count} 个备份文件。用户数据库仅暂存，重启后端后才会生效；重启前继续使用当前数据库。",
            "skipped_members": skipped_members,
        }

    except Exception as e:
        return {"status": "error", "message": f"Restore failed: {str(e)}"}


def _collect_restore_pairs(zf):
    """收集 ([(zip 内原始成员名, 映射后目标名)], [被忽略成员名])。

    读取 zip 内容必须用原始成员名（旧备份包里 user_data.db 在根目录），
    而落盘目标用映射后的名字（统一为 data/user_data.db）。
    """
    pairs = []
    skipped = []
    targets = set()
    for info in zf.infolist():
        if info.is_dir():
            continue
        target_name = _normalize_restore_member_name(info.filename)
        if target_name is None:
            skipped.append(info.filename)
            continue
        if target_name in targets:
            raise ValueError(f"备份包含重复恢复目标：{target_name}")
        targets.add(target_name)
        pairs.append((info.filename, target_name))
    return pairs, skipped


RESTORABLE_CONFIG_FILES = frozenset({
    "config/scoring.yaml",
    "config/strategies/dashu_v1.yaml",
    "config/current_pb.json",
    "config/market_aggregate_metadata.json",
})


def _normalize_restore_member_name(name: str) -> str | None:
    """只允许恢复 data/user_data.db 和显式白名单内的业务配置文件。

    禁止恢复任意 config/*（如宿主机 SSH/采集配置 industry_sync.json、tdx_production.json），
    防止容器恢复接口跨越到宿主机执行边界。
    """
    normalized = PurePosixPath(name)

    if not name or normalized.is_absolute():
        return None

    parts = normalized.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None

    normalized_name = normalized.as_posix()
    if normalized_name in {"data/user_data.db", "user_data.db"}:
        return "data/user_data.db"
    if normalized_name in RESTORABLE_CONFIG_FILES:
        return normalized_name
    return None


def _resolve_restore_target(member_name: str) -> Path:
    project_root = Path(PROJECT_ROOT).resolve()
    raw_target = project_root / member_name
    # 拒绝目标或任意父目录为符号链接，避免越界写入子目录之外
    cur = raw_target
    while cur != project_root and cur != cur.parent:
        if cur.is_symlink():
            raise ValueError(f"Unsafe symlink restore target: {member_name}")
        cur = cur.parent
    target_path = raw_target.resolve()
    if member_name == "data/user_data.db":
        expected_db = (project_root / "data" / "user_data.db").resolve()
        if target_path != expected_db:
            raise ValueError(f"Unsafe restore target: {member_name}")
        return target_path
    config_root = (project_root / "config").resolve()
    if config_root not in target_path.parents:
        raise ValueError(f"Unsafe config restore target: {member_name}")
    return target_path


def _normalize_hk_sync_args(start: str | None, codes: list[str] | None) -> tuple[str | None, list[str] | None]:
    normalized_start = (start or "").strip() or None
    if normalized_start and not _YYYYMMDD_RE.fullmatch(normalized_start):
        raise ValueError("start 必须为 YYYYMMDD 格式")

    if not codes:
        return normalized_start, None

    normalized_codes: list[str] = []
    for raw_code in codes:
        code = str(raw_code or "").strip().upper()
        if not code:
            continue
        if not _HK_CODE_RE.fullmatch(code):
            raise ValueError("codes 必须为 5 位港股代码，格式如 09988.HK")
        normalized_codes.append(code)

    normalized_codes = list(dict.fromkeys(normalized_codes))
    if len(normalized_codes) > 200:
        raise ValueError("codes 最多允许 200 只股票")
    return normalized_start, normalized_codes or None


_LOG_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.log(?:\.\d+)?$")
_LOG_TAIL_MAX_SCAN_BYTES = 8 * 1024 * 1024


def _resolve_verified_logs_root() -> Path | None:
    """Validate that PROJECT_ROOT/logs itself is a real directory (not a symlink) under PROJECT_ROOT."""
    project_root = Path(PROJECT_ROOT).resolve()
    raw_logs = project_root / "logs"
    if raw_logs.is_symlink() or not raw_logs.is_dir():
        return None
    resolved = raw_logs.resolve()
    if resolved != project_root / "logs":
        return None
    return resolved


def _list_recent_log_files(limit: int = 20):
    """按文件修改时间倒序返回 logs/ 下最近的 .log 及轮转日志元信息（严格拒绝符号链接与越界路径）。"""
    from datetime import datetime
    from web.backend.time_utils import SH_TZ

    logs_root = _resolve_verified_logs_root()
    if logs_root is None:
        return []

    entries = []
    try:
        for fname in os.listdir(logs_root):
            if not _LOG_FILENAME_RE.fullmatch(fname):
                continue
            raw_path = logs_root / fname
            if raw_path.is_symlink():
                continue
            try:
                resolved = raw_path.resolve()
                if logs_root not in resolved.parents or not resolved.is_file():
                    continue
                st = resolved.stat()
                entries.append((
                    st.st_mtime,
                    {
                        "name": fname,
                        "size_kb": round(st.st_size / 1024, 1),
                        "modified": datetime.fromtimestamp(st.st_mtime, tz=SH_TZ).strftime("%Y-%m-%d %H:%M"),
                    },
                ))
            except OSError:
                continue
    except OSError:
        return []

    entries.sort(key=lambda pair: (pair[0], pair[1]["name"]), reverse=True)
    return [item for _, item in entries[:limit]]


@router.get("/system/data-health")
def get_data_health():
    """Comprehensive data health check — reports storage, freshness and counts for key data sources"""
    from datetime import datetime
    from web.backend.time_utils import SH_TZ

    health = {}

    # 1. market.db — 优先读取通达信正式表（均走 trade_date 索引，避免大表全表扫描）
    market_db = MARKET_DB_PATH
    if os.path.exists(market_db):
        sz = round(os.path.getsize(market_db) / 1024 / 1024, 1)
        from web.backend.database import get_market_db

        dp_earliest, dp_latest, dp_stocks, dp_count = None, None, 0, None
        val_latest, val_stocks = None, 0
        rps_latest = None
        canonical_table = False

        with get_market_db() as conn:
            if conn:
                existing_tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "market_raw_daily" in existing_tables:
                    canonical_table = True
                    try:
                        # 拆成 ASC/DESC LIMIT 1 精确命中 market_raw_date 索引两端（毫秒级，避免合并 MIN/MAX 扫索引）
                        r_min = conn.execute(
                            "SELECT trade_date FROM market_raw_daily ORDER BY trade_date ASC LIMIT 1"
                        ).fetchone()
                        r_max = conn.execute(
                            "SELECT trade_date FROM market_raw_daily ORDER BY trade_date DESC LIMIT 1"
                        ).fetchone()
                        dp_earliest = r_min[0] if r_min else None
                        dp_latest = r_max[0] if r_max else None
                        if dp_latest:
                            dp_stocks = conn.execute(
                                "SELECT COUNT(*) FROM market_raw_daily WHERE trade_date = ?",
                                (dp_latest,),
                            ).fetchone()[0]
                    except Exception:
                        pass
                elif "daily_price" in existing_tables:
                    try:
                        row = conn.execute(
                            "SELECT MIN(trade_date), MAX(trade_date) FROM daily_price"
                        ).fetchone()
                        if row:
                            dp_earliest, dp_latest = row[0], row[1]
                        if dp_latest:
                            dp_stocks = conn.execute(
                                "SELECT COUNT(*) FROM daily_price WHERE trade_date = ?",
                                (dp_latest,),
                            ).fetchone()[0]
                    except Exception:
                        pass

                if "market_valuation" in existing_tables:
                    try:
                        val_latest = conn.execute(
                            "SELECT MAX(trade_date) FROM market_valuation"
                        ).fetchone()[0]
                        if val_latest:
                            val_stocks = conn.execute(
                                "SELECT COUNT(*) FROM market_valuation WHERE trade_date = ?",
                                (val_latest,),
                            ).fetchone()[0]
                    except Exception:
                        pass
                elif "daily_snapshot" in existing_tables:
                    try:
                        val_latest = conn.execute(
                            "SELECT MAX(trade_date) FROM daily_snapshot"
                        ).fetchone()[0]
                        if val_latest:
                            val_stocks = conn.execute(
                                "SELECT COUNT(*) FROM daily_snapshot WHERE trade_date = ?",
                                (val_latest,),
                            ).fetchone()[0]
                    except Exception:
                        pass

                if "stock_rps_daily" in existing_tables:
                    try:
                        rps_latest = conn.execute(
                            "SELECT MAX(trade_date) FROM stock_rps_daily"
                        ).fetchone()[0]
                    except Exception:
                        pass

                # 只读获取宿主机数据中心最近发布记录与作业轨迹
                recent_publications = []
                if "market_publications" in existing_tables:
                    try:
                        import json as _json
                        pub_rows = conn.execute(
                            "SELECT id, source, as_of, published_at, receipt "
                            "FROM market_publications ORDER BY id DESC LIMIT 8"
                        ).fetchall()
                        for r in pub_rows:
                            rows_cnt = None
                            fin_only = False
                            try:
                                rc = _json.loads(r[4]) if r[4] else {}
                                rows_cnt = rc.get("rows")
                                fin_only = bool(rc.get("financial_only"))
                            except Exception:
                                pass
                            recent_publications.append({
                                "id": r[0],
                                "source": r[1],
                                "as_of": r[2],
                                "published_at": r[3],
                                "rows": rows_cnt,
                                "financial_only": fin_only,
                            })
                    except Exception:
                        pass

                recent_jobs = []
                try:
                    from web.backend.services import data_center as _dc
                    raw_jobs = _dc.jobs(PROJECT_ROOT)
                    raw_jobs.sort(
                        key=lambda j: str(j.get("finished_at") or j.get("started_at") or j.get("requested_at") or ""),
                        reverse=True,
                    )
                    for j in raw_jobs[:10]:
                        recent_jobs.append({
                            "id": str(j.get("id") or ""),
                            "kind": str(j.get("kind") or ""),
                            "status": str(j.get("status") or ""),
                            "started_at": j.get("started_at") or j.get("requested_at"),
                            "finished_at": j.get("finished_at"),
                            "detail": j.get("message") or j.get("detail") or j.get("error") or "",
                        })
                except Exception:
                    pass
            else:
                recent_publications = []
                recent_jobs = []

        health["recent_publications"] = recent_publications
        health["recent_jobs"] = recent_jobs

        health["market_db"] = {
            "exists": True,
            "size_mb": sz,
            "canonical_table": canonical_table,
            "daily_price_rows": dp_count,
            "daily_price_earliest": dp_earliest,
            "daily_price_latest": dp_latest,
            "daily_price_stocks": dp_stocks,
            "daily_snapshot_rows": val_stocks,
            "daily_snapshot_latest": val_latest,
            "market_valuation_latest": val_latest,
            "market_valuation_stocks": val_stocks,
            "stock_rps_latest": rps_latest,
        }
    else:
        health["market_db"] = {"exists": False}

    # 2. user_data.db（纯用户私有业务库）
    from web.backend.database import get_db, get_reference_db, pending_restore_path
    user_db = USER_DB_PATH
    if os.path.exists(user_db):
        sz = round(os.path.getsize(user_db) / 1024 / 1024, 2)
        with get_db() as conn:
            tables = {}
            for tbl in [
                "accounts",
                "brokers",
                "holdings",
                "archived_holdings",
                "transactions",
                "capital_flows",
                "watchlist_stocks",
                "stock_pool",
                "risk_flags",
                "asset_history",
            ]:
                try:
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    tables[tbl] = cnt
                except Exception:
                    tables[tbl] = -1  # table missing
        health["user_data_db"] = {"exists": True, "size_mb": sz, "tables": tables}
    else:
        health["user_data_db"] = {"exists": False}

    # 2b. reference_data.db（公共基础数据与可重算缓存库）
    ref_db = REFERENCE_DB_PATH
    if os.path.exists(ref_db):
        sz = round(os.path.getsize(ref_db) / 1024 / 1024, 2)
        with get_reference_db() as rconn:
            ref_tables = {}
            for tbl in [
                "industry_valuation_daily",
                "industry_valuation_summary",
                "fx_rates",
                "hk_stocks",
                "ipo_calendar",
                "reference_price_cache",
            ]:
                try:
                    cnt = rconn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    ref_tables[tbl] = cnt
                except Exception:
                    ref_tables[tbl] = -1
        health["reference_db"] = {"exists": True, "size_mb": sz, "tables": ref_tables}
    else:
        health["reference_db"] = {"exists": False}

    # 待重启恢复检测
    try:
        health["pending_restore"] = os.path.isfile(pending_restore_path(USER_DB_PATH))
    except Exception:
        health["pending_restore"] = False

    try:
        from web.backend.services import production_market
        health["canonical_mode"] = bool(production_market.policy().get("canonical_valuation"))
    except Exception:
        health["canonical_mode"] = False

    # 3. 关键数据与配置文件（反映最新架构依赖）
    builtin_rshy_exists = os.path.isfile(os.path.join(PROJECT_ROOT, "config", "tdx_rshy_dict.json"))
    csvs = {
        "stock_industry_base.csv": ("stock_industry_base.csv", False),
        "config/tdx_rshy_dict.json": (os.path.join("config", "tdx_rshy_dict.json"), False),
        "data/incon.dat": (os.path.join("data", "incon.dat"), builtin_rshy_exists),
        "data/tdxhy.cfg": (os.path.join("data", "tdxhy.cfg"), builtin_rshy_exists),
        "config/scoring.yaml": (os.path.join("config", "scoring.yaml"), False),
        "config/tdx_production.json": (os.path.join("config", "tdx_production.json"), False),
    }
    csv_health = {}
    for label, (fname, is_optional) in csvs.items():
        path = os.path.join(PROJECT_ROOT, fname)
        # isfile 而非 exists：Docker 空挂载会把缺失文件误建成目录，exists 会误报健康。
        if os.path.isfile(path):
            sz = round(os.path.getsize(path) / 1024, 1)
            mtime = datetime.fromtimestamp(os.path.getmtime(path), tz=SH_TZ).strftime("%Y-%m-%d %H:%M")
            csv_health[label] = {"exists": True, "size_kb": sz, "modified": mtime}
        else:
            entry = {"exists": False}
            if is_optional:
                entry["optional"] = True
            csv_health[label] = entry
    health["csv_files"] = csv_health

    # 4. Scheduler jobs（反映真实配置）
    try:
        from web.backend.scheduler import get_schedule_config
        sched_cfg = get_schedule_config()
        health["scheduler"] = {
            "jobs": [
                f"{jid}({cfg['hour']:02d}:{cfg['minute']:02d})"
                for jid, cfg in sched_cfg.items()
                if cfg.get("enabled", True)
            ],
            "enabled_count": sum(1 for cfg in sched_cfg.values() if cfg.get("enabled", True)),
            "total_count": len(sched_cfg),
        }
    except Exception:
        health["scheduler"] = {"jobs": [], "enabled_count": 0, "total_count": 0}

    # 5. Log files（按最新修改时间倒序）
    log_files = _list_recent_log_files(limit=20)
    health["log_files"] = log_files
    health["recent_logs"] = [f["name"] for f in log_files]

    # 6. ETL live status (so frontend can show progress without a separate poll)
    health["etl_status"] = ETL_STATE.get("status", "idle")
    health["etl_progress"] = ETL_STATE.get("progress", "")
    health["etl_last_run"] = ETL_STATE.get("last_run")
    health["etl_last_error"] = ETL_STATE.get("last_error")

    return {"status": "success", "data": health}


@router.get("/system/market-coverage")
def get_market_coverage():
    """覆盖诊断：以 stock_industry_base.csv 为目标 universe，统计最新日覆盖情况"""
    import csv as _csv
    from datetime import datetime, timedelta

    # 健康标志（前端可据此区分"数据异常"和"正常零覆盖"）
    base_csv_ok = False
    market_db_ok = False
    latest_date_available = False
    diagnostic_error: str | None = None

    # 1. load target universe
    base_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    universe_codes: set = set()
    if not os.path.exists(base_path):
        diagnostic_error = f"stock_industry_base.csv 不存在：{base_path}"
    else:
        try:
            with open(base_path, encoding="utf-8-sig") as f:
                reader = _csv.DictReader(f)
                for row in reader:
                    code = (row.get("ts_code") or "").strip()
                    if code and not code.endswith(".BJ"):
                        universe_codes.add(code)
            if universe_codes:
                base_csv_ok = True
            else:
                diagnostic_error = "stock_industry_base.csv 为空或格式错误"
        except Exception as e:
            diagnostic_error = f"读取 stock_industry_base.csv 失败：{e}"

    expected_count = len(universe_codes)

    # 2. query daily_price
    from web.backend.database import get_market_db
    latest_date: str | None = None
    updated_set: set = set()
    max_dates: dict = {}

    try:
        with get_market_db() as conn:
            if conn:
                market_db_ok = True
                row = conn.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
                latest_date = row[0] if row else None
                if latest_date:
                    latest_date_available = True
                    updated_set = {
                        r[0] for r in conn.execute(
                            "SELECT DISTINCT ts_code FROM daily_price WHERE trade_date = ?",
                            [latest_date]
                        ).fetchall()
                    }
                    max_dates = dict(conn.execute(
                        "SELECT ts_code, MAX(trade_date) FROM daily_price GROUP BY ts_code"
                    ).fetchall())
            else:
                if diagnostic_error is None:
                    diagnostic_error = "market.db 无法连接"
    except Exception as e:
        if diagnostic_error is None:
            diagnostic_error = f"查询 market.db 失败：{e}"

    # 3. compute coverage
    not_covered = universe_codes - updated_set
    never_seen = {c for c in not_covered if c not in max_dates}
    stale = not_covered - never_seen

    recently_stale: set = set()
    if latest_date:
        try:
            latest_dt = datetime.strptime(latest_date, "%Y-%m-%d")
            threshold = (latest_dt - timedelta(days=10)).strftime("%Y-%m-%d")
            recently_stale = {c for c in stale if max_dates.get(c, "") >= threshold}
        except Exception:
            recently_stale = set(stale)

    actionable = never_seen | recently_stale
    coverage_pct = round(len(updated_set) / expected_count * 100, 1) if expected_count > 0 else 0.0

    # 4. failed_hist count
    failed_hist_count = 0
    failed_hist_path = os.path.join(PROJECT_ROOT, "logs", "failed_hist.csv")
    if os.path.exists(failed_hist_path):
        try:
            with open(failed_hist_path, "r", encoding="utf-8", errors="replace") as f:
                failed_hist_count = max(0, sum(1 for _ in f) - 1)  # subtract header
        except Exception:
            pass

    return {
        "status": "success",
        "data": {
            # 健康标志
            "base_csv_ok": base_csv_ok,
            "market_db_ok": market_db_ok,
            "latest_date_available": latest_date_available,
            "diagnostic_error": diagnostic_error,
            # 统计数据
            "latest_date": latest_date,
            "expected_count": expected_count,
            "updated_count": len(updated_set),
            "coverage_pct": coverage_pct,
            "not_covered_count": len(not_covered),
            "actionable_count": len(actionable),
            "never_seen_count": len(never_seen),
            "recently_stale_count": len(recently_stale),
            "long_stale_count": len(stale) - len(recently_stale),
            "failed_hist_count": failed_hist_count,
            "not_covered_samples": sorted(list(not_covered))[:20],
        }
    }


@router.get("/system/logs", dependencies=[Depends(require_strict_admin_token)])
def list_log_files(limit: int = 30):
    """List recent .log files in logs/ sorted by mtime descending"""
    safe_limit = max(1, min(int(limit), 100))
    return {"status": "success", "data": _list_recent_log_files(limit=safe_limit)}


def _open_verified_logs_dir_fd() -> int | None:
    """Open and return a directory fd for PROJECT_ROOT/logs anchored via O_DIRECTORY|O_NOFOLLOW."""
    project_root = Path(PROJECT_ROOT).resolve()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        parent_fd = os.open(str(project_root), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return None
    try:
        return os.open("logs", dir_flags, dir_fd=parent_fd)
    except OSError:
        return None
    finally:
        os.close(parent_fd)


def _win_final_path_from_fd(fd: int) -> Path | None:
    """Resolve the canonical path of an already-opened file descriptor on Windows via GetFinalPathNameByHandleW."""
    import ctypes
    from ctypes import wintypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD

    buf_len = 1024
    buf = ctypes.create_unicode_buffer(buf_len)
    ret = kernel32.GetFinalPathNameByHandleW(wintypes.HANDLE(handle), buf, buf_len, 0)
    if ret == 0:
        return None
    if ret >= buf_len:
        buf = ctypes.create_unicode_buffer(ret + 1)
        ret = kernel32.GetFinalPathNameByHandleW(wintypes.HANDLE(handle), buf, ret + 1, 0)
        if ret == 0:
            return None
    raw = buf.value
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    return Path(raw).resolve()


def _open_verified_log_stream_windows(filename: str):
    """Windows-safe log file opener that verifies the final path of the opened handle."""
    project_root = Path(PROJECT_ROOT).resolve()
    logs_dir = project_root / "logs"
    if not logs_dir.is_dir() or logs_dir.is_symlink():
        return None, "Invalid log directory"
    try:
        logs_resolved = logs_dir.resolve()
    except OSError:
        return None, "Invalid log directory"
    if not logs_resolved.is_relative_to(project_root):
        return None, "Invalid log directory"
    target = logs_resolved / filename
    if target.is_symlink():
        return None, "Invalid log file"
    try:
        target_resolved = target.resolve()
    except OSError:
        return None, "Invalid log file"
    if target_resolved.parent != logs_resolved:
        return None, "Invalid log file"
    if not target_resolved.exists():
        return None, "Log file not found"
    if not target_resolved.is_file():
        return None, "Invalid log file"
    try:
        fp = open(target_resolved, "rb")
    except FileNotFoundError:
        return None, "Log file not found"
    except OSError:
        return None, "Invalid log file"
    try:
        final_path = _win_final_path_from_fd(fp.fileno())
        if final_path is None or final_path.parent != logs_resolved or final_path.name.lower() != filename.lower():
            fp.close()
            return None, "Invalid log file"
    except Exception:
        fp.close()
        return None, "Invalid log file"
    return fp, None


@router.get("/system/logs/{filename}", dependencies=[Depends(require_strict_admin_token)])
def read_log_file(filename: str, tail: int = 200):
    """Read tail of a log file anchored via verified directory fd + O_NOFOLLOW (or verified path on Windows)."""
    if ".." in filename or "/" in filename or "\\" in filename or not _LOG_FILENAME_RE.fullmatch(filename):
        return {"status": "error", "message": "Invalid filename"}

    safe_tail = max(10, min(int(tail), 2000))
    stream = None
    if sys.platform == "win32":
        stream, err_msg = _open_verified_log_stream_windows(filename)
        if err_msg is not None or stream is None:
            return {"status": "error", "message": err_msg or "Invalid log file"}
    else:
        logs_fd = _open_verified_logs_dir_fd()
        if logs_fd is None:
            return {"status": "error", "message": "Invalid log directory"}

        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(filename, open_flags, dir_fd=logs_fd)
        except FileNotFoundError:
            return {"status": "error", "message": "Log file not found"}
        except OSError:
            return {"status": "error", "message": "Invalid log file"}
        finally:
            os.close(logs_fd)
        stream = os.fdopen(fd, "rb")

    try:
        with stream as f:
            st = os.fstat(f.fileno())
            import stat as _stat
            if not _stat.S_ISREG(st.st_mode):
                return {"status": "error", "message": "Invalid log file"}
            file_size = st.st_size
            truncated = False
            if file_size <= _LOG_TAIL_MAX_SCAN_BYTES:
                raw_bytes = f.read()
                all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines(keepends=True)
                total_lines = len(all_lines)
                scanned_lines = total_lines
                lines = all_lines[-safe_tail:]
            else:
                chunk_size = 65536
                pos = file_size
                scanned = 0
                chunks = []
                newline_count = 0
                while pos > 0 and scanned < _LOG_TAIL_MAX_SCAN_BYTES and newline_count <= safe_tail:
                    step = min(chunk_size, pos, _LOG_TAIL_MAX_SCAN_BYTES - scanned)
                    pos -= step
                    f.seek(pos)
                    block = f.read(step)
                    chunks.append(block)
                    scanned += len(block)
                    newline_count += block.count(b"\n")
                truncated = pos > 0
                chunks.reverse()
                raw_tail = b"".join(chunks)
                if truncated:
                    first_nl = raw_tail.find(b"\n")
                    if first_nl != -1:
                        raw_tail = raw_tail[first_nl + 1:]
                decoded_lines = raw_tail.decode("utf-8", errors="replace").splitlines(keepends=True)
                lines = decoded_lines[-safe_tail:]
                scanned_lines = len(decoded_lines)
                total_lines = None if truncated else scanned_lines
        return {
            "status": "success",
            "filename": filename,
            "total_lines": total_lines,
            "scanned_lines": scanned_lines,
            "truncated": truncated,
            "lines": lines,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── Industry Sync via pytdx3 ──────────────────────────────────

# Data directory for uploaded mapping files
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
os.makedirs(DATA_DIR, exist_ok=True)

SYNC_INDUSTRY_STATE = {
    "status": "idle",   # idle, running, error
    "last_run": None,
    "last_error": None,
    "result": None,
}


def _get_pinyin_initials(name: str) -> str:
    """获取中文名称的拼音首字母（大写）。需要 pypinyin 库。"""
    try:
        from pypinyin import lazy_pinyin, Style
        initials = lazy_pinyin(name, style=Style.FIRST_LETTER, errors="ignore")
        return "".join(initials).upper()
    except ImportError:
        return ""


def _save_industry_csv_to_db(
    csv_path: str,
    synced_at: str,
    *,
    version_pointer_payload: str | None = None,
) -> int:
    """把 stock_industry_base.csv 的内容写入 user_data.db 的 stock_industry 表。
    支持在同一 BEGIN IMMEDIATE 事务内原子写入 industry_sync_version 指针。"""
    import csv as csv_module
    from web.backend.database import get_db

    if not os.path.exists(csv_path):
        return 0

    rows = []
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv_module.DictReader(f):
            name = row.get("name", "")
            rows.append((
                row.get("ts_code", ""),
                name,
                row.get("tdx_l1", ""),
                row.get("tdx_l2", ""),
                row.get("tdx_l3", ""),
                row.get("anchor_industry", ""),
                row.get("list_date", ""),
                synced_at,
                _get_pinyin_initials(name),
            ))

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM stock_industry")
        conn.executemany(
            "INSERT INTO stock_industry "
            "(ts_code, name, tdx_l1, tdx_l2, tdx_l3, anchor_industry, list_date, synced_at, name_initials) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        if version_pointer_payload is not None:
            conn.execute("CREATE TABLE IF NOT EXISTS system_settings (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute(
                """
                INSERT INTO system_settings (key, value) VALUES ('industry_sync_version', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (version_pointer_payload,),
            )
        conn.commit()

    return len(rows)


def _resolve_incon_path(data_dir: str | None = None, project_root: str | None = None):
    """优先使用 data/incon.dat，兼容旧上传目录 uploads/icon/incon.dat。"""
    d_dir = data_dir or DATA_DIR
    p_root = project_root or PROJECT_ROOT
    primary = os.path.join(d_dir, "incon.dat")
    if os.path.exists(primary):
        return primary
    legacy = os.path.join(p_root, "uploads", "icon", "incon.dat")
    if os.path.exists(legacy):
        return legacy
    return None


def _get_rshy_overrides_path() -> str:
    return os.path.join(DATA_DIR, "tdx_rshy_overrides.json")


def _get_industry_sync_report_path() -> str:
    return os.path.join(DATA_DIR, "industry_sync_report.json")


def _get_incon_meta_path() -> str:
    return os.path.join(DATA_DIR, "incon_meta.json")


def _get_tdxhy_cache_path() -> str:
    return os.path.join(DATA_DIR, "tdxhy.cfg")


def _get_industry_pull_request_path() -> str:
    return os.path.join(DATA_DIR, "data_center", "industry-pull-request.json")


def _get_industry_pull_lock_path() -> str:
    return os.path.join(DATA_DIR, "data_center", "industry-pull.lock")


def _atomic_write_json(path: str, data: dict) -> None:
    """写同目录临时文件后 os.replace 原子替换，防止异常中断损坏 JSON。"""
    import json as _json
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        _json.dump(data, f, ensure_ascii=False, indent=2)
    try:
        for _attempt in range(6 if sys.platform == "win32" else 1):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if sys.platform != "win32" or _attempt >= 5:
                    raise
                time.sleep(0.02 * (_attempt + 1))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_pull_request_with_timeout() -> dict | None:
    import json as _json
    req_path = _get_industry_pull_request_path()
    if not os.path.isfile(req_path):
        return None
    try:
        with open(req_path, "r", encoding="utf-8") as f:
            req = _json.load(f)
        if not isinstance(req, dict):
            return None
    except Exception:
        return None

    if req.get("status") in ("queued", "running"):
        updated_epoch = float(req.get("updated_epoch") or req.get("requested_epoch") or 0)
        if updated_epoch and (time.time() - updated_epoch > 300):
            req.update({
                "status": "error",
                "stage": "error",
                "finished_at": sh_timestamp_str(),
                "updated_epoch": time.time(),
                "message": "Windows 拉取或同步超时（>300s），请确认宿主机 data-center-worker 是否正常运行",
            })
            try:
                _atomic_write_json(req_path, req)
            except Exception:
                pass
    return req


def _is_pull_request_active() -> bool:
    req = _read_pull_request_with_timeout()
    return bool(req and req.get("status") in ("queued", "running"))


def execute_industry_sync(project_root: str | Path | None = None) -> dict:
    """同步行业分类的核心实现：跨进程持锁，先在暂存 CSV/报告中生成并入库，全部通过后再发布正式 CSV 与报告。"""
    from web.backend import file_lock as _fcntl
    import json as _json
    import shutil as _shutil

    p_root = str(PROJECT_ROOT if project_root is None else project_root)
    use_module_dirs = Path(p_root).resolve() == Path(PROJECT_ROOT).resolve()
    data_dir = DATA_DIR if use_module_dirs else os.path.join(p_root, "data")

    lock_dir = os.path.join(data_dir, "data_center")
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, "industry-sync.lock")

    with open(lock_path, "a+", encoding="utf-8") as lock_fp:
        _fcntl.flock(lock_fp.fileno(), _fcntl.LOCK_EX)
        try:
            script_path = os.path.join(p_root, "scripts", "etl", "sync_industry_pytdx3.py")
            if not os.path.exists(script_path):
                script_path = os.path.join(PROJECT_ROOT, "scripts", "etl", "sync_industry_pytdx3.py")
            csv_path = os.path.join(p_root, "stock_industry_base.csv")
            staged_csv_path = os.path.join(data_dir, f".stock_industry_base.{os.getpid()}.tmp.csv")
            yaml_path = os.path.join(p_root, "config", "scoring.yaml")
            incon_path = _resolve_incon_path(data_dir=data_dir, project_root=p_root)
            overrides_path = os.path.join(data_dir, "tdx_rshy_overrides.json")
            report_path = os.path.join(data_dir, "industry_sync_report.json")
            staged_report_path = os.path.join(data_dir, f".industry_sync_report.{os.getpid()}.tmp")
            tdxhy_path = os.path.join(data_dir, "tdxhy.cfg")
            market_db_path = MARKET_DB_PATH if use_module_dirs else os.path.join(data_dir, "market.db")
            log_file = os.path.join(p_root, "logs", "sync_industry.log")
            os.makedirs(os.path.dirname(log_file), exist_ok=True)

            # Seed staged CSV from committed active release CSV (fallback to root CSV)
            try:
                from web.backend.api.market import resolve_committed_industry_csv
                seed_csv = resolve_committed_industry_csv(csv_path) if use_module_dirs else csv_path
            except Exception:
                seed_csv = csv_path
            if os.path.isfile(seed_csv):
                _shutil.copyfile(seed_csv, staged_csv_path)

            cmd_prefix = (
                [sys.executable, "--mis-sync-industry"]
                if getattr(sys, "frozen", False)
                else [sys.executable, script_path]
            )
            cmd = [
                *cmd_prefix,
                "--out", staged_csv_path,
                "--skip-bj", "1",
                "--overrides", overrides_path,
                "--report", staged_report_path,
                "--tdxhy-fallback", tdxhy_path,
                "--market-db", market_db_path,
            ]
            if os.path.exists(yaml_path):
                cmd.extend(["--yaml", yaml_path])
            if incon_path:
                cmd.extend(["--incon", incon_path])

            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True,
                    encoding="utf-8", errors="replace",
                    cwd=p_root if os.path.isdir(p_root) else PROJECT_ROOT,
                    timeout=120,
                    **_win_no_window_kwargs(),
                )
                try:
                    with open(log_file, "w", encoding="utf-8") as f:
                        f.write(f"=== stdout ===\n{result.stdout}\n\n=== stderr ===\n{result.stderr}\n")
                except OSError:
                    pass

                if result.returncode != 0:
                    err_msg = (result.stderr or result.stdout or f"exit={result.returncode}")[-400:]
                    return {"status": "error", "message": err_msg, "stdout": (result.stdout or "")[-500:]}

                now_str = sh_timestamp_str()
                stdout = result.stdout or ""

                # 在写数据库或发布任何正式文件前，先完整校验暂存 CSV 与暂存报告 JSON
                if not os.path.isfile(staged_csv_path) or os.path.getsize(staged_csv_path) == 0:
                    return {
                        "status": "error",
                        "message": "行业同步未生成有效暂存 CSV（原数据未改动）",
                        "stdout": stdout[-500:],
                    }
                staged_rep = None
                if not os.path.exists(staged_report_path):
                    return {
                        "status": "error",
                        "message": "行业同步未生成暂存报告（原数据未改动）",
                        "stdout": stdout[-500:],
                    }
                try:
                    with open(staged_report_path, "r", encoding="utf-8") as rf:
                        staged_rep = _json.load(rf)
                    if not isinstance(staged_rep, dict):
                        raise ValueError("staged report root must be object")
                except Exception as rep_exc:
                    return {
                        "status": "error",
                        "message": f"暂存行业同步报告校验失败（原数据未改动）: {rep_exc}",
                        "stdout": stdout[-500:],
                    }

                # 1) 先在唯一不可变版本目录 data/industry_releases/<timestamp>_<uuid8>/ 完整落盘 CSV 与报告
                import uuid as _uuid
                version_id = f"{sh_compact_timestamp()}_{_uuid.uuid4().hex[:8]}"
                release_dir = os.path.join(data_dir, "industry_releases", version_id)
                os.makedirs(release_dir, exist_ok=False)
                release_csv = os.path.join(release_dir, "stock_industry_base.csv")
                release_report = os.path.join(release_dir, "industry_sync_report.json")
                _shutil.copyfile(staged_csv_path, release_csv)

                staged_rep["synced_at"] = now_str
                staged_rep["version"] = version_id
                staged_rep["release_csv"] = release_csv
                _atomic_write_json(release_report, staged_rep)

                pointer_payload = _json.dumps(
                    {
                        "version": version_id,
                        "synced_at": now_str,
                        "csv_rel": f"industry_releases/{version_id}/stock_industry_base.csv",
                        "report_rel": f"industry_releases/{version_id}/industry_sync_report.json",
                        "csv_path": release_csv,
                        "report_path": release_report,
                    },
                    ensure_ascii=False,
                )

                # 2) 在同一个 SQLite 事务内原子提交 stock_industry 表与唯一版本指针 industry_sync_version
                try:
                    db_rows = _save_industry_csv_to_db(
                        release_csv,
                        now_str,
                        version_pointer_payload=pointer_payload,
                    )
                    logger.info("Industry data & version pointer committed to DB: %d rows (%s)", db_rows, version_id)
                except Exception as e:
                    logger.error("Failed to save industry to DB: %s", e)
                    _shutil.rmtree(release_dir, ignore_errors=True)
                    return {
                        "status": "error",
                        "message": f"行业分类入库失败（正式版本指针、CSV 与报告均未发布）: {e}",
                        "stdout": stdout[-500:],
                    }

                # 3) 兼容同步更新根目录 CSV 与 data/industry_sync_report.json（与正式提交解耦，不掩盖已提交的正式版本）
                compat_warning = None
                rep_message = staged_rep.get("message")
                rep_summary = {
                    "roster_source": staged_rep.get("roster_source"),
                    "dict_sources": staged_rep.get("dict_sources", []),
                    "added_count": staged_rep.get("added_count", 0),
                    "removed_count": staged_rep.get("removed_count", 0),
                    "changed_count": staged_rep.get("changed_count", 0),
                    "unknown_count": len(staged_rep.get("unknown_codes", [])),
                }
                try:
                    try:
                        os.replace(staged_csv_path, csv_path)
                    except OSError:
                        _shutil.copyfile(release_csv, csv_path)
                    staged_rep["db_rows"] = db_rows
                    _atomic_write_json(report_path, staged_rep)
                except Exception as pub_exc:
                    compat_warning = f"兼容路径导出告警（正式版本 {version_id} 已提交生效）: {pub_exc}"
                    logger.warning("Compat industry CSV/report export warning: %s", pub_exc)

                cache_warning = None
                try:
                    from web.backend.api.market import load_stock_cache
                    load_stock_cache()
                    logger.info("Stock cache reloaded after industry sync")
                except Exception as e:
                    cache_warning = f"缓存刷新异常: {e}"
                    logger.warning("Failed to reload stock cache: %s", e)

                resp = {
                    "status": "success",
                    "message": rep_message or f"行业分类同步完成（{db_rows} 只）",
                    "synced_at": now_str,
                    "version": now_str,
                    "db_rows": db_rows,
                    "stdout": stdout[-500:],
                    "report": rep_summary,
                }
                if cache_warning:
                    resp["cache_warning"] = cache_warning
                if compat_warning:
                    resp["compat_warning"] = compat_warning
                return resp
            finally:
                for tmp_f in (staged_report_path, staged_csv_path):
                    if os.path.exists(tmp_f):
                        try:
                            os.unlink(tmp_f)
                        except OSError:
                            pass
        finally:
            _fcntl.flock(lock_fp.fileno(), _fcntl.LOCK_UN)


def run_sync_industry_script():
    """Background task: run sync_industry_pytdx3.py"""
    global SYNC_INDUSTRY_STATE
    SYNC_INDUSTRY_STATE["status"] = "running"
    SYNC_INDUSTRY_STATE["last_error"] = None
    SYNC_INDUSTRY_STATE["result"] = None

    try:
        res = execute_industry_sync(PROJECT_ROOT)
        if res.get("status") == "success":
            SYNC_INDUSTRY_STATE["status"] = "idle"
            SYNC_INDUSTRY_STATE["last_run"] = res.get("synced_at")
            SYNC_INDUSTRY_STATE["result"] = (
                (res.get("stdout") or "")[-400:] + f"\n[DB] 已保存 {res.get('db_rows', 0)} 条到数据库"
            )
            if res.get("report") is not None:
                SYNC_INDUSTRY_STATE["report"] = res["report"]
            logger.info("Industry sync success: %s", (res.get("stdout") or "")[-200:])
        else:
            SYNC_INDUSTRY_STATE["status"] = "error"
            SYNC_INDUSTRY_STATE["last_error"] = res.get("message") or "同步失败"
            logger.error("Industry sync failed: %s", SYNC_INDUSTRY_STATE["last_error"])

    except subprocess.TimeoutExpired:
        SYNC_INDUSTRY_STATE["status"] = "error"
        SYNC_INDUSTRY_STATE["last_error"] = "同步超时 (>120s)"
    except Exception as e:
        SYNC_INDUSTRY_STATE["status"] = "error"
        SYNC_INDUSTRY_STATE["last_error"] = str(e)
        logger.error("Industry sync exception: %s", e)


@router.post("/system/sync-industry")
async def sync_industry(background_tasks: BackgroundTasks):
    """Trigger industry classification sync via pytdx3 (or local tdxhy.cfg fallback)"""
    has_incon = bool(_resolve_incon_path())
    has_builtin = os.path.isfile(os.path.join(PROJECT_ROOT, "config", "tdx_rshy_dict.json"))
    if not has_incon and not has_builtin:
        return {"status": "warning", "message": "未找到内置行业字典且尚未上传 incon.dat，请先上传或从 Windows 拉取"}
    if SYNC_INDUSTRY_STATE["status"] == "running" or _is_pull_request_active():
        return {"status": "warning", "message": "行业同步或拉取正在进行中"}

    SYNC_INDUSTRY_STATE["status"] = "running"
    SYNC_INDUSTRY_STATE["last_error"] = None
    background_tasks.add_task(run_sync_industry_script)
    return {"status": "success", "message": "行业分类同步已启动（后台运行）"}


@router.post("/system/pull-windows-industry", dependencies=[Depends(require_strict_admin_token)])
def pull_windows_industry(body: dict = Body(default_factory=dict)):
    """Queue a host-side Windows incon.dat + tdxhy.cfg pull (and optional auto sync)."""
    auto_sync = bool((body or {}).get("auto_sync", True))
    lock_path = _get_industry_pull_lock_path()
    req_path = _get_industry_pull_request_path()
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)

    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if SYNC_INDUSTRY_STATE["status"] == "running":
            return {"status": "warning", "message": "行业同步正在进行中，请稍候"}
        existing = _read_pull_request_with_timeout()
        if existing and existing.get("status") in ("queued", "running"):
            return {
                "status": "warning",
                "message": "已有 Windows 拉取同步任务正在进行中",
                "data": existing,
            }
        now_epoch = time.time()
        request_id = sh_now().strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:12]
        req = {
            "id": request_id,
            "status": "queued",
            "stage": "queued",
            "auto_sync": auto_sync,
            "requested_at": sh_timestamp_str(),
            "requested_epoch": now_epoch,
            "updated_epoch": now_epoch,
            "message": "已提交任务，等待宿主机从 Windows 拉取 incon.dat 与 tdxhy.cfg...",
        }
        _atomic_write_json(req_path, req)
    return {
        "status": "success",
        "message": "已发起从 Windows 自动拉取并同步",
        "data": req,
    }


@router.get("/system/sync-industry/status")
def get_sync_industry_status(request_id: str = ""):
    """Get industry sync status (supports host-side Windows pull request tracking)."""
    req = _read_pull_request_with_timeout()
    if request_id:
        if req and req.get("id") == request_id:
            st = req.get("status")
            if st in ("queued", "running"):
                return {
                    "status": "success",
                    "data": {
                        "status": "running",
                        "stage": req.get("stage", st),
                        "message": req.get("message", ""),
                        "request_id": request_id,
                        "last_run": SYNC_INDUSTRY_STATE.get("last_run"),
                        "last_error": None,
                    },
                }
            if st == "done":
                return {
                    "status": "success",
                    "data": {
                        "status": "idle",
                        "stage": "done",
                        "message": req.get("message", "行业分类同步完成"),
                        "request_id": request_id,
                        "last_run": req.get("finished_at") or SYNC_INDUSTRY_STATE.get("last_run"),
                        "last_error": None,
                        "result": req.get("result"),
                        "report": req.get("report"),
                    },
                }
            if st == "error":
                return {
                    "status": "success",
                    "data": {
                        "status": "error",
                        "stage": "error",
                        "message": req.get("message", "Windows 拉取或同步失败"),
                        "request_id": request_id,
                        "last_run": SYNC_INDUSTRY_STATE.get("last_run"),
                        "last_error": req.get("message", "Windows 拉取或同步失败"),
                    },
                }
        return {"status": "success", "data": SYNC_INDUSTRY_STATE.copy()}

    state = SYNC_INDUSTRY_STATE.copy()
    if req and req.get("status") in ("queued", "running"):
        state.update({
            "status": "running",
            "stage": req.get("stage", req.get("status")),
            "message": req.get("message", ""),
            "request_id": req.get("id"),
        })
    return {"status": "success", "data": state}


@router.post("/system/upload-industry-mapping")
async def upload_industry_mapping(
    file: UploadFile,
    background_tasks: BackgroundTasks,
    auto_sync: bool = True,
):
    """
    Upload incon.dat file for industry name mapping and optionally trigger immediate sync.
    """
    if not file.filename:
        return {"status": "error", "message": "未选择文件"}

    fname = file.filename.lower()
    if not (fname.endswith(".dat") or "incon" in fname):
        return {"status": "error", "message": "仅支持 .dat 格式的行业映射文件"}

    save_path = os.path.join(DATA_DIR, "incon.dat")
    try:
        content = await read_limited_upload(file, MAX_GENERIC_UPLOAD_BYTES)
        sys.path.insert(0, PROJECT_ROOT)
        from scripts.etl.windows_industry_pull import (
            atomic_write_bytes,
            atomic_write_json,
            parse_incon_tdxrshy,
            read_optional_json,
        )
        l1r, l2r, l3r = parse_incon_tdxrshy(content)
        if not l1r:
            return {
                "status": "warning",
                "message": "文件未包含有效 #TDXRSHY 段，已拒绝覆盖现有行业映射文件，请确认文件来自通达信安装目录。",
                "has_rshy": False,
                "auto_sync_started": False,
            }

        atomic_write_bytes(Path(save_path), content)

        meta_path = Path(_get_incon_meta_path())
        meta = read_optional_json(meta_path)
        meta.update({
            "source": "manual_upload",
            "updated_at": sh_timestamp_str(),
            "incon": {
                "size_bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
                "rshy_counts": {
                    "l1": len(l1r),
                    "l2": len(l2r or {}),
                    "l3": len(l3r or {}),
                },
            },
        })
        atomic_write_json(meta_path, meta)

        auto_sync_started = False
        if auto_sync and SYNC_INDUSTRY_STATE["status"] != "running" and not _is_pull_request_active():
            SYNC_INDUSTRY_STATE["status"] = "running"
            SYNC_INDUSTRY_STATE["last_error"] = None
            background_tasks.add_task(run_sync_industry_script)
            auto_sync_started = True

        msg = f"行业映射文件已上传: #TDXRSHY(X前缀) L1={len(l1r)} L2={len(l2r or {})} L3={len(l3r or {})}"
        if auto_sync_started:
            msg += "，已自动启动全市场行业同步"
        return {
            "status": "success",
            "message": msg,
            "has_rshy": True,
            "auto_sync_started": auto_sync_started,
        }
    except Exception as e:
        return {"status": "error", "message": f"上传失败: {str(e)}"}


@router.get("/system/industry")
def get_industry_list(
    page: int = 1,
    page_size: int = 100,
    search: str = "",
    l1: str = "",   # 筛选一级行业（大类）
    l2: str = "",   # 筛选二级行业（中类）
):
    """读取行业分类（优先从 DB stock_industry 表，不存在时 fallback 到 CSV）
    行业层级：tdx_l1=大类(X10级), tdx_l2=中类(X1001级), tdx_l3=细分(X100101级)
    """
    import pandas as pd
    from fastapi import HTTPException
    from web.backend.database import get_db

    market_alignment = None
    try:
        from scripts.etl.windows_industry_pull import compute_industry_market_alignment
        market_alignment = compute_industry_market_alignment(PROJECT_ROOT)
    except Exception as exc:
        logger.warning("Failed to compute market alignment: %s", exc)

    try:
        # ── 1. 优先从 DB 读取 ──────────────────────────────
        with get_db() as conn:
            count_row = conn.execute("SELECT COUNT(*) FROM stock_industry").fetchone()
            db_count = count_row[0] if count_row else 0

        if db_count > 0:
            is_pinyin_search = bool(search) and search.replace(" ", "").isalpha() and search.isascii()

            conditions = []
            params: list = []

            if search:
                if is_pinyin_search:
                    conditions.append(
                        "(ts_code LIKE ? OR name LIKE ? OR UPPER(name_initials) LIKE UPPER(?))"
                    )
                    params += [f"%{search}%", f"%{search}%", f"%{search}%"]
                else:
                    conditions.append("(ts_code LIKE ? OR name LIKE ?)")
                    params += [f"%{search}%", f"%{search}%"]

            if l1:
                conditions.append("tdx_l1 = ?")
                params.append(l1.strip())
            if l2:
                conditions.append("tdx_l2 = ?")
                params.append(l2.strip())

            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

            with get_db() as conn:
                total_row = conn.execute(
                    f"SELECT COUNT(*) FROM stock_industry {where}", params
                ).fetchone()
                total = total_row[0] if total_row else 0

                offset = (page - 1) * page_size
                page_rows = conn.execute(
                    f"SELECT ts_code, name, tdx_l1, tdx_l2, tdx_l3, anchor_industry, list_date "
                    f"FROM stock_industry {where} ORDER BY ts_code LIMIT ? OFFSET ?",
                    params + [page_size, offset],
                ).fetchall()
                records = [dict(r) for r in page_rows]

                l1_rows = conn.execute(
                    "SELECT tdx_l1, COUNT(*) as cnt FROM stock_industry "
                    "WHERE tdx_l1 != '' GROUP BY tdx_l1"
                ).fetchall()
                l1_counts = {r["tdx_l1"]: r["cnt"] for r in l1_rows}

                l2_rows = conn.execute(
                    "SELECT tdx_l2, COUNT(*) as cnt FROM stock_industry "
                    "WHERE tdx_l2 != '' GROUP BY tdx_l2"
                ).fetchall()
                l2_counts = {r["tdx_l2"]: r["cnt"] for r in l2_rows}

                total_all_row = conn.execute("SELECT COUNT(*) FROM stock_industry").fetchone()
                total_all = total_all_row[0] if total_all_row else 0

                synced_row = conn.execute("SELECT MAX(synced_at) FROM stock_industry").fetchone()
                synced_at = str(synced_row[0]) if synced_row and synced_row[0] else ""

            return {
                "status": "success",
                "data": records,
                "total": total,
                "total_all": total_all,
                "l1_counts": l1_counts,
                "l2_counts": l2_counts,
                "synced_at": synced_at,
                "market_alignment": market_alignment,
                "source": "db",
            }

        else:
            csv_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
            if not os.path.exists(csv_path):
                return {
                    "status": "warning",
                    "message": "行业分类数据不存在，请先同步",
                    "data": [],
                    "total": 0,
                    "market_alignment": market_alignment,
                }
            df_all = pd.read_csv(csv_path, dtype=str).fillna("")
            df = df_all.copy()

            if search:
                mask = (df["ts_code"].str.contains(search, case=False, na=False) |
                        df.get("name", pd.Series(dtype=str)).str.contains(search, case=False, na=False))
                df = df[mask]
            if l1 and "tdx_l1" in df.columns:
                df = df[df["tdx_l1"].str.strip() == l1.strip()]
            if l2 and "tdx_l2" in df.columns:
                df = df[df["tdx_l2"].str.strip() == l2.strip()]

            total = len(df)
            total_all = len(df_all)
            l1_counts = df_all[df_all["tdx_l1"].str.strip() != ""]["tdx_l1"].value_counts().to_dict() if "tdx_l1" in df_all.columns else {}
            l2_counts = df_all[df_all["tdx_l2"].str.strip() != ""]["tdx_l2"].value_counts().to_dict() if "tdx_l2" in df_all.columns else {}

            start = (page - 1) * page_size
            records = df.iloc[start: start + page_size].to_dict(orient="records")
            return {
                "status": "success",
                "data": records,
                "total": total,
                "total_all": total_all,
                "l1_counts": l1_counts,
                "l2_counts": l2_counts,
                "synced_at": "",
                "market_alignment": market_alignment,
                "source": "csv",
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Valuation ETL (PB/PE — build_fundamentals_and_valuation.py) ──────────────

VALUATION_ETL_STATE = {
    "status": "idle",   # idle | running | error
    "mode": "",         # holdings | full
    "progress": "",
    "last_error": "",
    "last_stdout": "",
    "last_stderr": "",
    "last_run": None,
}


def run_valuation_etl_script(mode: str = "holdings", ts_codes: list = None, force: bool = False):
    """后台运行 build_fundamentals_and_valuation.py，补充 daily_valuation PB/PE 数据。"""
    global VALUATION_ETL_STATE
    VALUATION_ETL_STATE["status"] = "running"
    VALUATION_ETL_STATE["mode"] = mode
    VALUATION_ETL_STATE["last_error"] = ""
    VALUATION_ETL_STATE["progress"] = "正在准备..."
    VALUATION_ETL_STATE["last_stdout"] = ""
    VALUATION_ETL_STATE["last_stderr"] = ""

    # 带超时等待写锁（避免与 drip 冲突，最多等 5 分钟）
    _val_mdb_lock = None
    _val_lock_acquired = False
    try:
        from web.backend.drip_sync import market_db_write_lock, maybe_resume_drip_after_manual_etl as _val_resume
        _val_mdb_lock = market_db_write_lock
    except Exception:
        _val_resume = lambda: None

    if _val_mdb_lock is not None:
        _val_lock_acquired = _val_mdb_lock.acquire(timeout=300)
        if not _val_lock_acquired:
            VALUATION_ETL_STATE["status"] = "idle"
            VALUATION_ETL_STATE["last_error"] = "无法获取写锁（等待超时 5 分钟），drip 可能正在运行"
            try:
                _val_resume()
            except Exception:
                pass
            return

    from web.backend.config import resolve_bundled_path
    script_path = resolve_bundled_path("scripts", "etl", "build_fundamentals_and_valuation.py")
    db_path = MARKET_DB_PATH
    base_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")

    def _val_release_lock_and_resume():
        if _val_lock_acquired and _val_mdb_lock is not None:
            try:
                _val_mdb_lock.release()
            except Exception:
                pass
        try:
            _val_resume()
        except Exception:
            pass

    if not os.path.exists(script_path):
        VALUATION_ETL_STATE["status"] = "error"
        VALUATION_ETL_STATE["last_error"] = f"脚本不存在：{script_path}"
        _val_release_lock_and_resume()
        return

    import tempfile, time as _time
    tmp_out: str | None = None  # 需在 finally 里清理

    cmd = [sys.executable, script_path, "--db", db_path]

    if mode == "holdings" and ts_codes:
        # 用临时路径，避免覆盖全量 market_enriched.csv（holdings 只是子集）
        tmp_out = os.path.join(tempfile.gettempdir(), f"etl_val_{int(_time.time())}.csv")
        VALUATION_ETL_STATE["progress"] = f"补齐持仓估值：{len(ts_codes)} 只"
        cmd += ["--ts", ",".join(ts_codes), "--out", tmp_out]
    else:
        cmd += ["--base-file", base_path]

    env = os.environ.copy()
    token = ""
    try:
        from web.backend.api.settings import get_setting_value
        token = get_setting_value("tushare_token", "")
        etl_source = get_setting_value("etl_source", "akshare")
        if token:
            env["TUSHARE_TOKEN"] = token
        if etl_source == "tushare" and token:
            cmd += ["--source", "tushare"]
            # Token 通过环境变量 TUSHARE_TOKEN 传入（已在上方设置），不放进命令行参数
        elif etl_source == "tushare" and not token:
            logger.warning("etl_source=tushare 但未配置 Tushare Token，回退使用 akshare")
    except Exception:
        pass

    # holdings 模式始终需要抓取（目标就是缺失的股票），全量模式默认增量跳过已有数据
    if force or mode == "holdings":
        cmd += ["--force-refresh"]

    stdout_dq: deque = deque()
    stderr_dq: deque = deque()

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=PROJECT_ROOT, env=env, **_win_no_window_kwargs(),
        )

        def _read_stdout():
            for line in proc.stdout:
                _etl_tail(stdout_dq, line)
                VALUATION_ETL_STATE["last_stdout"] = "\n".join(stdout_dq)
                stripped = line.strip()
                if stripped:
                    VALUATION_ETL_STATE["progress"] = stripped[-120:]

        def _read_stderr():
            for line in proc.stderr:
                _etl_tail(stderr_dq, line)
                VALUATION_ETL_STATE["last_stderr"] = "\n".join(stderr_dq)

        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_out.start()
        t_err.start()

        try:
            proc.wait(timeout=7200)
        except subprocess.TimeoutExpired:
            proc.kill()
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            VALUATION_ETL_STATE["status"] = "error"
            VALUATION_ETL_STATE["last_error"] = "估值入库超时（> 120 分钟）"
            VALUATION_ETL_STATE["progress"] = ""
            return

        t_out.join(timeout=5)
        t_err.join(timeout=5)

        if proc.returncode == 0:
            VALUATION_ETL_STATE["status"] = "idle"
            VALUATION_ETL_STATE["progress"] = ""
            VALUATION_ETL_STATE["last_run"] = sh_now().strftime("%H:%M:%S")
            logger.info(f"Valuation ETL success (mode={mode})")
        else:
            VALUATION_ETL_STATE["status"] = "error"
            VALUATION_ETL_STATE["last_error"] = (
                VALUATION_ETL_STATE["last_stderr"] or VALUATION_ETL_STATE["last_stdout"] or "未知错误"
            )
            VALUATION_ETL_STATE["progress"] = ""
            logger.error(f"Valuation ETL failed (mode={mode})")

    except Exception as e:
        VALUATION_ETL_STATE["status"] = "error"
        VALUATION_ETL_STATE["last_error"] = str(e)
        VALUATION_ETL_STATE["progress"] = ""
        logger.error(f"Valuation ETL exception: {e}")
    finally:
        if _val_lock_acquired and _val_mdb_lock is not None:
            try:
                _val_mdb_lock.release()
            except Exception:
                pass
        try:
            _val_resume()
        except Exception:
            pass
        # 清理 holdings 模式生成的临时导出文件
        if tmp_out and os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass


@router.get("/system/valuation-coverage")
def get_valuation_coverage():
    """检查当前持仓股票的 daily_valuation（PB/PE）覆盖情况。"""
    from datetime import datetime, timedelta
    from web.backend.database import get_db, get_market_db

    # 1. 获取持仓股票列表
    holding_codes: list = []
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT ts_code FROM holdings WHERE quantity > 0"
            ).fetchall()
            holding_codes = [r[0] for r in rows if r[0].endswith((".SH", ".SZ", ".BJ"))]
    except Exception as e:
        return {"status": "error", "message": f"读取持仓失败：{e}"}

    if not holding_codes:
        return {"status": "success", "data": {
            "holding_count": 0, "covered": 0, "missing_count": 0,
            "missing": [], "latest_price_date": None,
        }}

    # 2. 检查 daily_valuation 覆盖（近 30 天内有无记录算"已覆盖"）
    latest_price_date: str | None = None
    covered_set: set = set()
    diagnostic_error: str | None = None
    try:
        with get_market_db() as conn:
            if conn:
                row = conn.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
                latest_price_date = row[0] if row else None
                if latest_price_date:
                    # daily_valuation.trade_date 格式为 "%Y-%m-%d"，cutoff 需一致
                    cutoff = (
                        datetime.strptime(latest_price_date, "%Y-%m-%d") - timedelta(days=30)
                    ).strftime("%Y-%m-%d")
                    placeholders = ",".join(["?"] * len(holding_codes))
                    rows = conn.execute(
                        f"SELECT DISTINCT ts_code FROM daily_valuation "
                        f"WHERE ts_code IN ({placeholders}) AND trade_date >= ?",
                        holding_codes + [cutoff],
                    ).fetchall()
                    covered_set = {r[0] for r in rows}

                    # 对 daily_valuation 缺失的股票，回退查 daily_snapshot（与持仓页口径一致）
                    dv_missing = [c for c in holding_codes if c not in covered_set]
                    if dv_missing:
                        mp = ",".join(["?"] * len(dv_missing))
                        snap_rows = conn.execute(
                            f"""SELECT DISTINCT ds.ts_code FROM daily_snapshot ds
                                WHERE ds.ts_code IN ({mp})
                                  AND ds.pb IS NOT NULL AND ds.pb != 0
                                          AND ds.pe_ttm IS NOT NULL AND ds.pe_ttm != 0
                                  AND ds.trade_date = (
                                      SELECT MAX(trade_date) FROM daily_snapshot
                                      WHERE ts_code = ds.ts_code
                                  )""",
                            dv_missing,
                        ).fetchall()
                        covered_set.update(r[0] for r in snap_rows)
            else:
                diagnostic_error = "market.db 无法连接"
    except Exception as e:
        diagnostic_error = f"查询 market.db 失败：{e}"

    missing = [c for c in holding_codes if c not in covered_set]
    return {"status": "success", "data": {
        "holding_count": len(holding_codes),
        "covered": len(holding_codes) - len(missing),
        "missing_count": len(missing),
        "missing": missing,
        "missing_samples": missing[:10],
        "latest_price_date": latest_price_date,
        "diagnostic_error": diagnostic_error,
    }}


@router.post("/system/etl-valuation", dependencies=[Depends(require_strict_admin_token)])
async def etl_valuation(background_tasks: BackgroundTasks, mode: str = "holdings", force: bool = False):
    """触发估值 ETL（PB/PE 数据入库）。mode: holdings=仅补持仓缺失, full=全量。force=true 强制重抓已有数据"""
    from web.backend.services import production_market
    if production_market.policy().get("canonical_database"):
        raise HTTPException(status_code=409, detail="正式通达信模式下禁止旧估值 ETL 直写 market.db，请通过数据中心重算正式估值")
    if VALUATION_ETL_STATE["status"] in ("running", "pending"):
        return {
            "status": "warning",
            "message": "估值入库正在进行中",
            "current_mode": VALUATION_ETL_STATE.get("mode", ""),
        }
    # 与行情入库互斥，两个脚本都写 market.db
    if ETL_STATE["status"] in ("running", "pending"):
        return {"status": "warning", "message": "行情入库正在进行中，请等待完成后再启动估值入库"}

    if mode not in ("holdings", "full"):
        return {"status": "error", "message": "无效 mode，应为 holdings 或 full"}

    ts_codes: list = []
    if mode == "holdings":
        from datetime import datetime, timedelta
        from web.backend.database import get_db, get_market_db
        try:
            with get_db() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT ts_code FROM holdings WHERE quantity > 0"
                ).fetchall()
                holding_codes = [r[0] for r in rows if r[0].endswith((".SH", ".SZ", ".BJ"))]
            if holding_codes:
                with get_market_db() as conn:
                    if conn:
                        row = conn.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
                        latest = row[0] if row else None
                        if latest:
                            # daily_valuation.trade_date 格式为 "%Y-%m-%d"，cutoff 需一致
                            cutoff = (
                                datetime.strptime(latest, "%Y-%m-%d") - timedelta(days=30)
                            ).strftime("%Y-%m-%d")
                            placeholders = ",".join(["?"] * len(holding_codes))
                            rows = conn.execute(
                                f"SELECT DISTINCT ts_code FROM daily_valuation "
                                f"WHERE ts_code IN ({placeholders}) AND trade_date >= ?",
                                holding_codes + [cutoff],
                            ).fetchall()
                            covered = {r[0] for r in rows}
                            # 回退查 daily_snapshot（与持仓页口径一致）
                            dv_missing = [c for c in holding_codes if c not in covered]
                            if dv_missing:
                                mp = ",".join(["?"] * len(dv_missing))
                                snap_rows = conn.execute(
                                    f"""SELECT DISTINCT ds.ts_code FROM daily_snapshot ds
                                        WHERE ds.ts_code IN ({mp})
                                          AND ds.pb IS NOT NULL AND ds.pb != 0
                                          AND ds.pe_ttm IS NOT NULL AND ds.pe_ttm != 0
                                          AND ds.trade_date = (
                                              SELECT MAX(trade_date) FROM daily_snapshot
                                              WHERE ts_code = ds.ts_code
                                          )""",
                                    dv_missing,
                                ).fetchall()
                                covered.update(r[0] for r in snap_rows)
                            ts_codes = [c for c in holding_codes if c not in covered]
            if not ts_codes:
                return {"status": "success", "message": "持仓股票估值数据已完整，无需补充"}
        except Exception as e:
            return {"status": "error", "message": f"获取缺失持仓失败：{e}"}

    # 占位 + 暂停 drip
    VALUATION_ETL_STATE["status"] = "pending"
    try:
        from web.backend.drip_sync import pause_drip_for_manual_etl
        pause_drip_for_manual_etl()
    except Exception:
        pass

    background_tasks.add_task(
        run_valuation_etl_script,
        mode,
        ts_codes if mode == "holdings" else None,
        force,
    )
    labels = {"holdings": "补齐持仓估值", "full": "全量估值入库"}
    return {
        "status": "success",
        "message": f"{labels[mode]}已启动（后台运行）",
        "mode": mode,
        "ts_count": len(ts_codes),
    }


@router.get("/system/valuation-etl-status")
def get_valuation_etl_status():
    """查询估值 ETL 进度"""
    return {"status": "success", "data": VALUATION_ETL_STATE.copy()}


@router.get("/system/incon-status")
def get_incon_status():
    """Check whether incon.dat has been uploaded/pulled, plus builtin/overrides/tdxhy status"""
    import json as _json
    from datetime import datetime
    from web.backend.time_utils import SH_TZ

    resp: dict = {"exists": False}
    path = _resolve_incon_path()
    if path and os.path.exists(path):
        sz = round(os.path.getsize(path) / 1024, 1)
        mtime = datetime.fromtimestamp(os.path.getmtime(path), tz=SH_TZ).strftime("%Y-%m-%d %H:%M")
        resp.update({"exists": True, "size_kb": sz, "modified": mtime})

    meta_path = _get_incon_meta_path()
    meta: dict = {}
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                loaded_meta = _json.load(f)
            if isinstance(loaded_meta, dict):
                meta = loaded_meta
        except Exception:
            meta = {}
    resp["source"] = meta.get("source")
    resp["client_dir"] = meta.get("client_dir")
    resp["rshy_counts"] = (meta.get("incon") or {}).get("rshy_counts")
    try:
        from web.backend.api.settings import get_setting_value
        resp["configured_client_dir"] = (get_setting_value("tdx_local_client_dir", "") or "").strip()
    except Exception:
        resp["configured_client_dir"] = ""
    import shutil

    in_container = os.environ.get("DATA_CENTER_IN_CONTAINER", "").strip().lower() in ("1", "true", "yes", "on") or os.path.exists("/.dockerenv")
    resp["in_container"] = in_container
    resp["platform"] = sys.platform
    resp["windows_pull_configured"] = bool(
        os.environ.get("TDX_WINDOWS_HOST", "").strip()
        or os.environ.get("TDX_LOCAL_CLIENT_MOUNT", "").strip()
        or os.environ.get("TDX_CLIENT_DIR", "").strip()
    )
    has_linux_picker = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and bool(
        shutil.which("zenity") or shutil.which("kdialog")
    )
    resp["can_pick_local_dir"] = (not in_container) and (sys.platform in ("win32", "darwin") or has_linux_picker)

    tdxhy_path = _get_tdxhy_cache_path()
    if os.path.isfile(tdxhy_path):
        hy_sz = round(os.path.getsize(tdxhy_path) / 1024, 1)
        hy_mtime = datetime.fromtimestamp(os.path.getmtime(tdxhy_path), tz=SH_TZ).strftime("%Y-%m-%d %H:%M")
        resp["tdxhy_cfg"] = {
            "exists": True,
            "size_kb": hy_sz,
            "modified": hy_mtime,
            "row_count": (meta.get("tdxhy_cfg") or {}).get("row_count"),
        }
    else:
        resp["tdxhy_cfg"] = {"exists": False}

    builtin_path = os.path.join(PROJECT_ROOT, "config", "tdx_rshy_dict.json")
    if os.path.exists(builtin_path):
        try:
            with open(builtin_path, "r", encoding="utf-8") as f:
                bd = _json.load(f)
            resp["builtin_exists"] = True
            resp["builtin_counts"] = {
                "l1": len(bd.get("l1") or {}),
                "l2": len(bd.get("l2") or {}),
                "l3": len(bd.get("l3") or {}),
            }
        except Exception:
            resp["builtin_exists"] = False
    else:
        resp["builtin_exists"] = False

    overrides_path = _get_rshy_overrides_path()
    if os.path.exists(overrides_path):
        try:
            with open(overrides_path, "r", encoding="utf-8") as f:
                od = _json.load(f)
            resp["overrides_count"] = (
                len(od.get("l1") or {}) + len(od.get("l2") or {}) + len(od.get("l3") or {})
            )
        except Exception:
            resp["overrides_count"] = 0
    else:
        resp["overrides_count"] = 0

    return resp


_TDX_DIR_PICKER_LOCK = None


def _get_tdx_dir_picker_lock():
    global _TDX_DIR_PICKER_LOCK
    if _TDX_DIR_PICKER_LOCK is None:
        import threading
        _TDX_DIR_PICKER_LOCK = threading.Lock()
    return _TDX_DIR_PICKER_LOCK


def _open_native_directory_picker(initial_dir: str = "") -> str | None:
    """Open OS native folder selection dialog on desktop host. Returns selected path or None if cancelled."""
    import base64
    import shutil

    clean_initial = str(initial_dir or "").strip()
    if "\x00" in clean_initial or "\n" in clean_initial or "\r" in clean_initial:
        clean_initial = ""

    if sys.platform == "win32":
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            "Add-Type -AssemblyName System.Windows.Forms\n"
            "[System.Windows.Forms.Application]::EnableVisualStyles()\n"
            "$owner = New-Object System.Windows.Forms.Form\n"
            "$owner.TopMost = $true\n"
            "$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen\n"
            "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog\n"
            "$dialog.Description = '请选择通达信安装根目录（包含 incon.dat）'\n"
            "$dialog.ShowNewFolderButton = $false\n"
            "if ($env:MIS_BROWSE_INITIAL_DIR -and (Test-Path -LiteralPath $env:MIS_BROWSE_INITIAL_DIR -PathType Container)) {\n"
            "    $dialog.SelectedPath = $env:MIS_BROWSE_INITIAL_DIR\n"
            "}\n"
            "$result = $dialog.ShowDialog($owner)\n"
            "$owner.Dispose()\n"
            "if ($result -eq [System.Windows.Forms.DialogResult]::OK) {\n"
            "    [Console]::Out.Write($dialog.SelectedPath)\n"
            "}\n"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
        env = os.environ.copy()
        if clean_initial:
            env["MIS_BROWSE_INITIAL_DIR"] = clean_initial
        else:
            env.pop("MIS_BROWSE_INITIAL_DIR", None)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env=env,
            **_win_no_window_kwargs(),
        )
        if proc.returncode != 0:
            err = (proc.stderr or "").strip()
            raise RuntimeError(f"打开 Windows 目录选择框失败: {err or proc.returncode}")
        selected = (proc.stdout or "").strip()
        return selected or None

    if sys.platform == "darwin":
        if clean_initial and os.path.isdir(clean_initial):
            script = (
                "on run argv\n"
                "  activate\n"
                '  POSIX path of (choose folder with prompt "请选择通达信安装根目录（包含 incon.dat）" '
                "default location POSIX file (item 1 of argv))\n"
                "end run"
            )
            osa_cmd = ["osascript", "-e", script, "--", clean_initial]
        else:
            script = (
                "activate\n"
                'POSIX path of (choose folder with prompt "请选择通达信安装根目录（包含 incon.dat）")'
            )
            osa_cmd = ["osascript", "-e", script]
        proc = subprocess.run(
            osa_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if proc.returncode != 0:
            # User cancelled (-128)
            if "-128" in (proc.stderr or "") or "User canceled" in (proc.stderr or ""):
                return None
            raise RuntimeError(f"打开 macOS 目录选择框失败: {(proc.stderr or '').strip() or proc.returncode}")
        selected = (proc.stdout or "").strip()
        if not selected:
            return None
        if selected != "/":
            selected = selected.rstrip("/") or "/"
        return selected

    deadline = time.monotonic() + 120.0
    linux_errors: list[str] = []
    if shutil.which("zenity"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd="zenity", timeout=120)
        cmd = ["zenity", "--file-selection", "--directory", "--title=请选择通达信安装根目录（包含 incon.dat）"]
        if clean_initial and os.path.isdir(clean_initial):
            cmd.append(f"--filename={clean_initial.rstrip('/')}/")
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=remaining)
        if proc.returncode == 0:
            return (proc.stdout or "").strip() or None
        err = (proc.stderr or "").strip()
        # zenity exits with 1 on cancel (typically empty stderr or Gtk warnings only)
        if proc.returncode == 1 and not any(
            k in err.lower() for k in ("cannot open display", "failed to open display", "no protocol specified", "error")
        ):
            return None
        linux_errors.append(f"zenity({proc.returncode}): {err or 'failed'}")

    if shutil.which("kdialog"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd="kdialog", timeout=120)
        start_dir = clean_initial if (clean_initial and os.path.isdir(clean_initial)) else os.path.expanduser("~")
        proc = subprocess.run(
            ["kdialog", "--getexistingdirectory", start_dir, "--title", "请选择通达信安装根目录（包含 incon.dat）"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=remaining,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip() or None
        err = (proc.stderr or "").strip()
        if proc.returncode == 1 and not err:
            return None
        linux_errors.append(f"kdialog({proc.returncode}): {err or 'failed'}")

    if linux_errors:
        raise RuntimeError(f"打开 Linux 目录选择框失败: {'; '.join(linux_errors)}")

    raise RuntimeError("当前系统环境不支持弹出本机目录选择框，请手动输入目录路径")


@router.post("/system/tdx-client-dir/browse", dependencies=[Depends(require_strict_admin_token)])
def browse_tdx_client_dir(body: dict = Body(default_factory=dict)):
    """弹出本机原生目录选择框，选择通达信安装目录。"""
    from pathlib import Path
    from scripts.etl.windows_industry_pull import _find_case_insensitive_file

    in_container = os.environ.get("DATA_CENTER_IN_CONTAINER", "").strip().lower() in ("1", "true", "yes", "on") or os.path.exists("/.dockerenv")
    if in_container:
        raise HTTPException(status_code=400, detail="当前运行在 Docker 容器中，无法弹出宿主机目录选择框，请手动填写路径")

    lock = _get_tdx_dir_picker_lock()
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="已有目录选择框打开中，请先完成或关闭当前选择框")

    initial_dir = str((body or {}).get("initial_dir") or "").strip()
    try:
        try:
            selected = _open_native_directory_picker(initial_dir)
        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=408, detail="等待目录选择超时，请重试")
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))
    finally:
        lock.release()

    if not selected:
        return {"status": "success", "cancelled": True, "client_dir": ""}

    check_path = Path(selected)
    incon_found = False
    tdxhy_found = False
    if check_path.is_dir():
        incon_found = _find_case_insensitive_file(check_path, "incon.dat") is not None
        tdxhy_found = _find_case_insensitive_file(check_path, "T0002", "hq_cache", "tdxhy.cfg") is not None

    return {
        "status": "success",
        "cancelled": False,
        "client_dir": selected,
        "incon_found": incon_found,
        "tdxhy_found": tdxhy_found,
    }


@router.put("/system/tdx-client-dir", dependencies=[Depends(require_strict_admin_token)])
def set_tdx_client_dir(body: dict = Body(default_factory=dict)):
    """保存用户本机通达信安装目录（用于行业分类免上传自动同步 incon.dat 与 tdxhy.cfg）。"""
    from pathlib import Path
    from scripts.etl.windows_industry_pull import _find_case_insensitive_file
    from web.backend.database import get_db

    raw_dir = str((body or {}).get("client_dir") or "").strip()
    if "\x00" in raw_dir or "\n" in raw_dir or "\r" in raw_dir:
        raise HTTPException(status_code=400, detail="目录路径包含非法字符")
    if raw_dir:
        p = Path(raw_dir)
        if ".." in p.parts:
            raise HTTPException(status_code=400, detail="目录路径不允许包含上级跳转 (..)")
        is_abs_win = len(raw_dir) >= 3 and raw_dir[0].isalpha() and raw_dir[1] == ":" and raw_dir[2] in ("\\", "/")
        if not (p.is_absolute() or is_abs_win):
            raise HTTPException(status_code=400, detail="请填写完整的绝对路径（例如 D:\\new_tdx 或 /Users/name/tdx）")

    with get_db() as conn:
        conn.execute(
            "INSERT INTO system_settings (key, value, updated_at) VALUES ('tdx_local_client_dir', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (raw_dir, sh_timestamp_str()),
        )
        conn.commit()

    if not raw_dir:
        return {"status": "success", "message": "已清除本地通达信目录设置", "client_dir": ""}

    in_container = os.environ.get("DATA_CENTER_IN_CONTAINER", "").strip().lower() in ("1", "true", "yes", "on") or os.path.exists("/.dockerenv")
    check_path = Path(raw_dir)
    incon_found = False
    tdxhy_found = False
    if check_path.is_dir():
        incon_found = _find_case_insensitive_file(check_path, "incon.dat") is not None
        tdxhy_found = _find_case_insensitive_file(check_path, "T0002", "hq_cache", "tdxhy.cfg") is not None

    if incon_found:
        msg = "目录已保存，已检测到 incon.dat" + (" 与 tdxhy.cfg" if tdxhy_found else "（未检测到 tdxhy.cfg，将仅使用 incon.dat）")
    elif in_container:
        msg = "目录已保存。提示：当前运行在 Docker 容器中，容器无法直接访问宿主机盘符；如需免上传请在 .env 配置 TDX_CLIENT_DIR 或使用桌面安装包版本。"
    else:
        msg = "目录已保存，但暂未在该路径下检测到 incon.dat，请确认填写的是通达信根目录（包含 incon.dat）。"

    return {
        "status": "success",
        "message": msg,
        "client_dir": raw_dir,
        "incon_found": incon_found,
        "tdxhy_found": tdxhy_found,
    }


@router.get("/system/industry-sync-report")
def get_industry_sync_report():
    """返回最近一次行业同步报告（优先读取已提交版本指针对应的不可变报告，回退兼容路径）。"""
    import json as _json

    report_path = _get_industry_sync_report_path()
    try:
        from web.backend.database import get_db_readonly
        with get_db_readonly() as vconn:
            if vconn is not None:
                row = vconn.execute(
                    "SELECT value FROM system_settings WHERE key = 'industry_sync_version'"
                ).fetchone()
                if row and row[0]:
                    ptr = _json.loads(str(row[0]))
                    if isinstance(ptr, dict) and ptr.get("report_path") and os.path.isfile(ptr["report_path"]):
                        report_path = str(ptr["report_path"])
    except Exception:
        pass
    if not os.path.exists(report_path):
        return {
            "status": "success",
            "data": {
                "exists": False,
                "roster_source": None,
                "unknown_codes": [],
                "changes": [],
                "added_count": 0,
                "added_stocks": [],
                "removed_count": 0,
                "removed_stocks": [],
                "changed_count": 0,
                "dict_sources": [],
            },
        }

    try:
        with open(report_path, "r", encoding="utf-8") as f:
            rep = _json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取行业同步报告失败: {e}")

    held_codes: set = set()
    watch_codes: set = set()
    try:
        from web.backend.database import get_db
        with get_db() as conn:
            c = conn.cursor()
            for r in c.execute("SELECT DISTINCT ts_code FROM holdings WHERE quantity > 0").fetchall():
                if r[0]:
                    held_codes.add(str(r[0]).upper())
            try:
                for r in c.execute("SELECT DISTINCT ts_code FROM watchlist_stocks WHERE removed_at IS NULL").fetchall():
                    if r[0]:
                        watch_codes.add(str(r[0]).upper())
            except Exception:
                pass
    except Exception:
        pass

    changes = []
    for item in rep.get("changes") or []:
        ts = str(item.get("ts_code") or "").upper()
        enriched = dict(item)
        enriched["in_holdings"] = ts in held_codes
        enriched["in_watchlist"] = ts in watch_codes
        changes.append(enriched)
    changes.sort(key=lambda x: (not x["in_holdings"], not x["in_watchlist"], x.get("ts_code", "")))

    return {
        "status": "success",
        "data": {
            "exists": True,
            "synced_at": rep.get("synced_at", ""),
            "roster_source": rep.get("roster_source"),
            "dict_sources": rep.get("dict_sources", []),
            "added_count": rep.get("added_count", 0),
            "added_stocks": rep.get("added_stocks", []),
            "removed_count": rep.get("removed_count", 0),
            "removed_stocks": rep.get("removed_stocks", []),
            "changed_count": rep.get("changed_count", 0),
            "changes": changes,
            "unknown_codes": rep.get("unknown_codes", []),
        },
    }


@router.post("/system/industry-unknown/confirm")
def confirm_unknown_industry_codes(payload: dict):
    """用户确认未知 X 行业编码的名称映射，持久化写入 data/tdx_rshy_overrides.json。"""
    import json as _json

    mappings = payload.get("mappings") if isinstance(payload, dict) else None
    if not isinstance(mappings, list) or not mappings:
        raise HTTPException(status_code=400, detail="请提供至少一条待确认的行业编码映射")

    overrides_path = _get_rshy_overrides_path()
    os.makedirs(os.path.dirname(overrides_path), exist_ok=True)
    overrides = {"l1": {}, "l2": {}, "l3": {}}
    if os.path.exists(overrides_path):
        try:
            with open(overrides_path, "r", encoding="utf-8") as f:
                loaded = _json.load(f)
            if isinstance(loaded, dict):
                for lv in ("l1", "l2", "l3"):
                    if isinstance(loaded.get(lv), dict):
                        overrides[lv].update(loaded[lv])
        except Exception:
            pass

    confirmed_codes: set = set()
    for item in mappings:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip().upper()
        name = str(item.get("name") or "").strip()
        if not re.match(r"^X\d{2}(\d{2})?(\d{2})?$", code):
            raise HTTPException(status_code=400, detail=f"非法的通达信 X 行业编码: {code}")
        if not name:
            raise HTTPException(status_code=400, detail=f"编码 {code} 的行业名称不能为空")
        level = "l1" if len(code) == 3 else ("l2" if len(code) == 5 else "l3")
        overrides[level][code] = name
        confirmed_codes.add(code)

    if not confirmed_codes:
        raise HTTPException(status_code=400, detail="未包含有效的行业编码映射")

    overrides["updated_at"] = sh_timestamp_str()
    _atomic_write_json(overrides_path, overrides)

    report_path = _get_industry_sync_report_path()
    remaining_unknowns = []
    if os.path.exists(report_path):
        try:
            with open(report_path, "r", encoding="utf-8") as f:
                rep = _json.load(f)
            remaining_unknowns = [
                u for u in (rep.get("unknown_codes") or [])
                if str(u.get("code") or "").upper() not in confirmed_codes
            ]
            rep["unknown_codes"] = remaining_unknowns
            _atomic_write_json(report_path, rep)
        except Exception as e:
            logger.warning("更新行业同步报告失败: %s", e)

    return {
        "status": "success",
        "message": f"已确认保存 {len(confirmed_codes)} 条行业映射，重新同步后将自动回填对应股票。",
        "confirmed_count": len(confirmed_codes),
        "remaining_unknown_count": len(remaining_unknowns),
    }


@router.get("/system/pipeline-status")
def get_pipeline_status():
    """返回今日自动任务各步骤的执行状态"""
    # lazy import 避免循环导入（scheduler.py 在内部 import 了 system.py 的函数）
    from web.backend.scheduler import SCHEDULER_LAST_RUN, _scheduler

    key_jobs = [
        ("ipo_calendar_sync", "打新日历"),
        ("market_update",   "行情验收"),
        ("valuation_build", "估值构建"),
        ("scoring",         "评分选股"),
    ]
    steps = []
    for job_id, name in key_jobs:
        last = SCHEDULER_LAST_RUN.get(job_id, {})
        next_run = None
        try:
            job = _scheduler.get_job(job_id) if _scheduler else None
            if job and job.next_run_time:
                next_run = job.next_run_time.strftime("%H:%M")
        except Exception:
            pass
        steps.append({
            "id": job_id,
            "name": name,
            "last_run_time": last.get("time"),
            "last_run_status": last.get("status"),   # ok | error | skipped | None
            "last_run_detail": last.get("detail"),
            "next_run": next_run,
        })

    return {"status": "success", "data": {
        "steps": steps,
        "manual_etl_status": ETL_STATE.get("status"),
        "manual_etl_last_run": ETL_STATE.get("last_run"),
        "valuation_etl_status": VALUATION_ETL_STATE.get("status"),
        "valuation_etl_last_run": VALUATION_ETL_STATE.get("last_run"),
    }}


# ── Drip Sync API ─────────────────────────────────────────────────────────────

@router.get("/system/drip-sync/status")
def get_drip_sync_status():
    """Drip sync 运行状态 + 队列摘要"""
    try:
        from web.backend.drip_sync import DRIP_STATE, get_queue_summary
        summary = get_queue_summary()
        return {
            "status": "success",
            "data": {
                **DRIP_STATE,
                "queue_total": summary["total"],
                "queue_candidates": summary["candidates"],
                "queue_failed_stocks": summary["failed_stocks"],
            },
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/system/drip-sync/toggle")
def toggle_drip_sync(body: dict = {}):
    """启用或暂停 drip sync"""
    try:
        from web.backend.drip_sync import pause_drip, resume_drip, DRIP_STATE
        enabled = body.get("enabled", not DRIP_STATE["enabled"])
        if enabled:
            resume_drip()
            return {"status": "success", "message": "持续补数已启用", "enabled": True}
        else:
            pause_drip()
            return {"status": "success", "message": "持续补数已暂停", "enabled": False}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/system/drip-sync/reset-cycle")
def reset_drip_cycle():
    """重置 drip sync 轮次（清空 cycle_seq 和 fail_count）"""
    try:
        from web.backend.drip_sync import reset_cycle
        reset_cycle()
        return {"status": "success", "message": "轮次已重置，所有股票将重新纳入下一轮扫描"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── HK Price Sync API ─────────────────────────────────────────────────────────

HK_PRICE_STATE: dict = {
    "status": "idle",   # idle | running | done | error
    "last_run": None,
    "last_error": None,
    "progress": "",
    "rows_written": 0,
    "last_stdout": "",
}
_hk_price_lock = threading.Lock()


def _run_hk_price_sync(start: str | None, codes: list[str] | None) -> None:
    global HK_PRICE_STATE

    from web.backend.config import resolve_bundled_path
    script = resolve_bundled_path("scripts", "etl", "sync_hk_daily_prices.py")
    user_db = USER_DB_PATH
    market_db = MARKET_DB_PATH

    if not os.path.isfile(market_db):
        HK_PRICE_STATE["status"] = "error"
        HK_PRICE_STATE["last_error"] = "market.db 不存在"
        return

    cmd = [sys.executable, script]
    if start:
        cmd += ["--start", start]
    cmd += ["--adjust", "qfq"]
    if codes:
        cmd += ["--codes"] + codes
    env = os.environ.copy()
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(k, None)
    env.setdefault("NO_PROXY", "*")

    # 与 drip_sync 互斥：先暂停 drip，持有 market.db 写锁跑入库脚本，退出时恢复。
    try:
        from web.backend.drip_sync import (market_db_write_lock, pause_drip_for_manual_etl,
                                           maybe_resume_drip_after_manual_etl)
    except Exception:  # 开发环境缺 drip 模块时降级为无锁直跑
        from contextlib import nullcontext
        market_db_write_lock = nullcontext()
        pause_drip_for_manual_etl = lambda: None
        maybe_resume_drip_after_manual_etl = lambda: None

    try:
        try:
            pause_drip_for_manual_etl()
        except Exception:
            logger.warning("港股入库：暂停 drip 失败，继续执行", exc_info=True)

        with market_db_write_lock:
            result = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=PROJECT_ROOT, env=env, timeout=600, **_win_no_window_kwargs(),  # 10 分钟上限
            )
        stdout = (result.stdout or "")[-2000:]
        HK_PRICE_STATE["last_stdout"] = stdout
        if result.returncode == 0:
            # 从输出里提取写入行数
            rows = 0
            for line in result.stdout.splitlines():
                if "共写入" in line and "行" in line:
                    import re
                    m = re.search(r"(\d+)\s*行", line)
                    if m:
                        rows = int(m.group(1))
            HK_PRICE_STATE["rows_written"] = rows
            HK_PRICE_STATE["status"] = "done"
            HK_PRICE_STATE["progress"] = f"完成，写入 {rows} 行"
            from datetime import datetime
            HK_PRICE_STATE["last_run"] = sh_timestamp_str()
        else:
            HK_PRICE_STATE["status"] = "error"
            HK_PRICE_STATE["last_error"] = (result.stderr or result.stdout or "未知错误")[-500:]
            HK_PRICE_STATE["progress"] = "失败"
    except subprocess.TimeoutExpired:
        HK_PRICE_STATE["status"] = "error"
        HK_PRICE_STATE["last_error"] = "超时（10 分钟）"
        HK_PRICE_STATE["progress"] = "超时"
    except Exception as e:
        HK_PRICE_STATE["status"] = "error"
        HK_PRICE_STATE["last_error"] = str(e)
        HK_PRICE_STATE["progress"] = "异常"
    finally:
        try:
            maybe_resume_drip_after_manual_etl()
        except Exception:
            logger.warning("港股入库：恢复 drip 失败", exc_info=True)


@router.post("/system/sync-hk-prices", dependencies=[Depends(require_strict_admin_token)])
def sync_hk_prices(body: dict = {}):
    """触发港股历史日线补全（后台运行）"""
    from web.backend.services import production_market
    if production_market.policy().get("canonical_database"):
        raise HTTPException(status_code=409, detail="正式通达信模式下禁止旧港股脚本直写 market.db")
    with _hk_price_lock:
        if HK_PRICE_STATE["status"] == "running":
            return {"status": "warning", "message": "港股入库正在运行，请稍候"}

        try:
            start, codes = _normalize_hk_sync_args(body.get("start"), body.get("codes"))
        except ValueError as e:
            return {"status": "error", "message": str(e)}

        # 在锁内原子置位，再启线程 — 避免并发双触发
        HK_PRICE_STATE["status"] = "running"
        HK_PRICE_STATE["last_error"] = None
        HK_PRICE_STATE["progress"] = "正在拉取前复权全历史日线..."
        HK_PRICE_STATE["rows_written"] = 0
        HK_PRICE_STATE["last_stdout"] = ""

        t = threading.Thread(target=_run_hk_price_sync, args=(start, codes), daemon=True)
        t.start()
    return {"status": "success", "message": "港股日线入库已启动"}


@router.get("/system/hk-price-status")
def get_hk_price_status():
    """返回港股日线入库状态"""
    return {"status": "success", "data": HK_PRICE_STATE.copy()}
