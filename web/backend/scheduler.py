import os
import sys
import logging
import subprocess
import threading
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# Setup logging
from logging.handlers import RotatingFileHandler
logger = logging.getLogger("scheduler")
logger.setLevel(logging.INFO)

from web.backend.config import PROJECT_ROOT, MARKET_DB_PATH, USER_DB_PATH, resolve_bundled_path
from web.backend.time_utils import sh_date_str, sh_now, sh_today


def _attach_scheduler_file_handler():
    """挂载滚动日志文件 logs/scheduler.log，使运维页日志查看器可直接查看每日定时任务轨迹。"""
    try:
        log_dir = os.path.join(PROJECT_ROOT, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.abspath(os.path.join(log_dir, "scheduler.log"))
        for h in logger.handlers:
            if isinstance(h, RotatingFileHandler) and os.path.abspath(getattr(h, "baseFilename", "")) == log_path:
                return
        fh = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
        logger.addHandler(fh)
    except Exception as exc:
        logger.warning("Failed to attach scheduler rolling file handler: %s", exc)


_attach_scheduler_file_handler()

def _persist_last_run(changed_key: str | None = None):
    import json
    try:
        from web.backend.database import get_db
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            merged = {}
            row = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'scheduler_last_run'"
            ).fetchone()
            if row and row[0]:
                try:
                    existing = json.loads(row[0])
                    if isinstance(existing, dict):
                        merged.update(existing)
                except Exception:
                    pass
            if changed_key is not None and changed_key in SCHEDULER_LAST_RUN:
                merged[changed_key] = SCHEDULER_LAST_RUN[changed_key]
            else:
                merged.update(dict(SCHEDULER_LAST_RUN))
            conn.execute(
                """
                INSERT INTO system_settings (key, value) VALUES ('scheduler_last_run', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(merged, ensure_ascii=False),),
            )
            conn.commit()
    except Exception as exc:
        logger.warning("Failed to persist scheduler_last_run: %s", exc)


class _PersistingLastRunDict(dict):
    """拦截所有对 SCHEDULER_LAST_RUN[job_id] 的写入，自动补齐 date 并按 key 合并持久化到 DB。"""

    def __setitem__(self, key, value):
        if isinstance(value, dict) and "date" not in value:
            value = {**value, "date": _scheduler_day_key()}
        super().__setitem__(key, value)
        _persist_last_run(changed_key=key)


# Last run status for each job (persisted to system_settings.scheduler_last_run)
# status 取值: "running" | "ok" | "error" | "skipped"
SCHEDULER_LAST_RUN: dict = _PersistingLastRunDict()


def _load_persisted_last_run(mark_running_interrupted: bool = True):
    """启动时从 system_settings 恢复上次任务运行记录；子进程补跑读取时传 mark_running_interrupted=False，避免误把常驻 Cron 标为中断。"""
    import json
    try:
        from web.backend.database import get_db_readonly
        with get_db_readonly() as conn:
            row = (
                conn.execute(
                    "SELECT value FROM system_settings WHERE key = 'scheduler_last_run'"
                ).fetchone()
                if conn is not None
                else None
            )
        if row and row[0]:
            data = json.loads(row[0])
            if isinstance(data, dict):
                dirty_keys = []
                for k, v in data.items():
                    if isinstance(v, dict):
                        if mark_running_interrupted and v.get("status") == "running":
                            v = {**v, "status": "error", "detail": "服务重启导致任务中断"}
                            dirty_keys.append(k)
                        dict.__setitem__(SCHEDULER_LAST_RUN, k, v)
                for dk in dirty_keys:
                    _persist_last_run(changed_key=dk)
    except Exception as exc:
        logger.warning("Failed to load persisted scheduler_last_run: %s", exc)


def _last_run_rank(entry: object) -> tuple[str, str, str, int]:
    """用于只读合并内存与持久化状态：按 (date, time, updated_at, 非 running) 比较新旧。"""
    if not isinstance(entry, dict):
        return ("", "", "", -1)
    date_str = str(entry.get("date") or "")
    time_str = str(entry.get("time") or "")
    updated_at = str(entry.get("updated_at") or "")
    status = str(entry.get("status") or "")
    is_terminal = 0 if status == "running" else 1
    return (date_str, time_str, updated_at, is_terminal)


def get_last_run_snapshot() -> dict[str, dict]:
    """返回只读的任务最近运行状态快照（合并当前进程内存与 DB 持久化记录，绝不修改 SCHEDULER_LAST_RUN）。"""
    import json

    merged: dict[str, dict] = {}
    for k, v in list(SCHEDULER_LAST_RUN.items()):
        if isinstance(v, dict):
            merged[k] = dict(v)

    try:
        from web.backend.database import get_db_readonly
        with get_db_readonly() as conn:
            row = (
                conn.execute(
                    "SELECT value FROM system_settings WHERE key = 'scheduler_last_run'"
                ).fetchone()
                if conn is not None
                else None
            )
        if row and row[0]:
            data = json.loads(row[0])
            if isinstance(data, dict):
                for k, v in data.items():
                    if not isinstance(v, dict):
                        continue
                    cur = merged.get(k)
                    if cur is None or _last_run_rank(v) > _last_run_rank(cur):
                        merged[k] = dict(v)
    except Exception as exc:
        logger.warning("Failed to read persisted scheduler_last_run snapshot: %s", exc)

    return merged


def _record_job_run(job_id: str, status: str, detail: str, reason: str = None, **extra):
    """统一记录任务运行状态到内存与数据库，保证运维页在重启后依然可见。"""
    now = sh_now()
    entry = {
        "time": now.strftime("%H:%M"),
        "date": now.strftime("%Y%m%d"),
        "updated_at": now.isoformat(timespec="microseconds"),
        "status": status,
        "detail": detail,
    }
    if reason:
        entry["reason"] = reason
    for k, v in extra.items():
        if v is not None:
            entry[k] = v
    SCHEDULER_LAST_RUN[job_id] = entry


# 正式通达信模式（canonical_valuation=True）下的真实任务说明（仅影响展示，不改动执行时间）
CANONICAL_JOB_NAMES = {
    "market_update": "行情验收检查",
}

CANONICAL_JOB_DESCRIPTIONS = {
    "market_update": "校验宿主机通达信通道当日行情是否已验收发布到正式库 market.db",
    "valuation_build": "重算全市场正式估值表（market_valuation），并增量刷新 RPS 与全市场风险扫描",
    "asset_snapshot": "自动同步上交所港股通汇率后，记录当日各账户资产净值快照",
    "scoring": "基于最新行情、估值与风险扫描结果刷新股票池评分",
    "strategy_run": "基于最新评分和持仓为各账户生成买卖建议与决策",
    "ipo_calendar_sync": "同步今天到未来 7 天的沪深 A 股、北交所打新日历",
}

# Pipeline sequencing Events（初始均为 set，表示"未在运行"）
# market_update 启动时 clear → 完成/失败后 set
# valuation_build 等 _market_update_done，自身启动时 clear _valuation_done → 完成/失败后 set
# scoring 等 _valuation_done
_market_update_done = threading.Event()
_market_update_done.set()
_valuation_done = threading.Event()
_valuation_done.set()
_snapshot_done = threading.Event()
_snapshot_done.set()
_scoring_done = threading.Event()
_scoring_done.set()

# 子进程超时上限（秒）：外部数据源卡住时强制终止，避免长期占用写锁
MARKET_UPDATE_TIMEOUT_SEC = 10800

# Default schedule config
DEFAULT_SCHEDULES = {
    "market_update": {
        "name": "行情数据入库",
        "hour": 17, "minute": 0,
        "enabled": True,
        "description": "收盘后拉取日线数据写入 market.db"
    },
    "valuation_build": {
        "name": "估值数据构建",
        "hour": 17, "minute": 10,
        "enabled": True,
        "description": "补充持仓+优选池股票的 PB/PE 估值数据（daily_valuation 表）"
    },
    "asset_snapshot": {
        "name": "资产快照",
        "hour": 17, "minute": 20,
        "enabled": True,
        "description": "记录当日各账户资产净值"
    },
    "scoring": {
        "name": "评分选股",
        "hour": 17, "minute": 30,
        "enabled": True,
        "description": "根据最新数据刷新股票池评分"
    },
    "strategy_run": {
        "name": "策略信号生成",
        "hour": 17, "minute": 35,
        "enabled": True,
        "description": "基于最新评分和持仓生成买卖建议"
    },
    "ipo_calendar_sync": {
        "name": "股票打新日历同步",
        "hour": 7, "minute": 30,
        "enabled": True,
        "description": "同步今天到未来 7 天的沪深A股、北交所打新日历"
    },
}

# Job function mapping
JOB_FUNCTIONS = {}


def _scheduler_hm() -> str:
    return sh_now().strftime("%H:%M")


def _scheduler_day_key() -> str:
    return sh_now().strftime("%Y%m%d")


def _upstream_ok_today(job_id: str) -> bool:
    """上游任务今日是否成功。W9 熔断：misfire 补跑窗口内（如休眠唤醒），
    上游任务可能因超出 grace 被跳过（SCHEDULER_LAST_RUN 停留在昨日 ok），
    此时下游必须跳过，不能基于旧数据计算。要求 status=ok 且日期为今日；
    进程重启导致无记录时同样熔断（保守跳过，可手动触发）。"""
    entry = SCHEDULER_LAST_RUN.get(job_id, {})
    return entry.get("status") == "ok" and entry.get("date") == _scheduler_day_key()


def _complete_job(event):
    """Release dependent jobs on every exit, including early skip and failure."""
    from functools import wraps

    def decorate(func):
        @wraps(func)
        def run(*args, **kwargs):
            event.clear()
            try:
                return func(*args, **kwargs)
            finally:
                event.set()
        return run
    return decorate


def _canonical_market_ready_today() -> bool:
    """检查今日行情是否已就绪：优先看 market_update 今日 ok，正式模式下允许实时验收通过（兼容迟到发布）。"""
    if _upstream_ok_today("market_update"):
        return True
    try:
        from pathlib import Path
        from web.backend.services import production_market
        if production_market.policy().get("canonical_valuation"):
            from web.backend.services.data_center import status as _dc_status
            if _dc_status(Path(PROJECT_ROOT), production_market.as_of_day()).get("ready"):
                _record_job_run("market_update", "ok", "正式库当日行情实时验收通过（迟到发布）")
                return True
    except Exception as exc:
        logger.warning("_canonical_market_ready_today check failed: %s", exc)
    return False


def _wait_for_upstream(job_id, event, dependent):
    if event.wait(timeout=40 * 60) and (_upstream_ok_today(job_id) or (job_id == "market_update" and _canonical_market_ready_today())):
        return True
    detail = f"上游 {job_id} 今日未成功或等待超时，已跳过"
    _record_job_run(dependent, "skipped", detail, reason="upstream_not_fresh")
    logger.warning("%s: %s", dependent, detail)
    return False


# ─── Calibrator helpers ────────────────────────────────────────────────────────

def _build_calibrator_base(base_csv: str, market_db: str):
    """
    为 scheduler 日终行情校准器构建补漏 base CSV。
    返回三元组 (ok, temp_path_or_none, info_msg)：
      - (True,  path,  msg)  → 覆盖率 >90%，有待补股票，临时 CSV 已写好
      - (True,  None,  msg)  → 覆盖率 >90% 且无缺口，正常跳过
      - (False, None,  msg)  → 覆盖率 <90% 或读取失败，应走全量 ETL
    """
    import csv as _csv
    import tempfile

    # 1. 读取 universe
    universe_rows = []
    seen: set = set()
    try:
        with open(base_csv, encoding="utf-8-sig", newline="") as f:
            reader = _csv.DictReader(f)
            for row in reader:
                code = (row.get("ts_code") or "").strip()
                if code and not code.endswith(".BJ") and code not in seen:
                    universe_rows.append(row)
                    seen.add(code)
    except Exception as e:
        return (False, None, f"无法读取 stock_industry_base.csv：{e}")

    if not universe_rows:
        return (False, None, "stock_industry_base.csv 为空或格式错误")

    universe_list_dates = {
        r["ts_code"]: (r.get("list_date") or "").strip()
        for r in universe_rows
    }

    # 2. 查 market.db 最新交易日覆盖情况（尊重入参路径；只读 URI 连接：不泄漏、也不会误建 0 字节空库）
    if not market_db or not os.path.isfile(market_db):
        return (False, None, "market.db 不存在，应走全量 ETL")
    try:
        import contextlib
        import sqlite3
        from pathlib import Path
        from web.backend.services.trading_calendar import (
            is_a_trading_day,
            compute_daily_price_gaps,
            normalize_iso_date,
        )
        with contextlib.closing(sqlite3.connect(
                Path(market_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as con:
            row = con.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
            latest_date = row[0] if row else None
            if not latest_date:
                return (False, None, "market.db 中 daily_price 无数据，应走全量 ETL")
            today_iso = sh_date_str()
            latest_iso = normalize_iso_date(str(latest_date)) or str(latest_date)[:10]
            latest_norm = latest_iso.replace("-", "")[:8]
            today_norm = today_iso.replace("-", "")
            if is_a_trading_day() and latest_norm < today_norm:
                return (
                    False,
                    None,
                    f"market.db 最新交易日 {latest_date} 早于目标交易日 {today_iso}，走全量 ETL",
                )
            gaps = compute_daily_price_gaps(con, universe_list_dates, latest_iso)
    except Exception as e:
        return (False, None, f"读取 market.db 失败：{e}")

    # 3. 计算覆盖率（统一扣除上市前日期与已核实停牌日期）
    target_expected = gaps["target_day_expected_count"]
    target_missing = gaps["target_day_missing"]
    covered_cnt = max(0, target_expected - len(target_missing))
    coverage_ratio = covered_cnt / target_expected if target_expected else 1.0

    if coverage_ratio < 0.9:
        return (False, None, f"覆盖率 {coverage_ratio:.0%}（<90%），走全量 ETL")

    missing = set(gaps["gaps_by_code"].keys())
    if not missing:
        return (True, None, f"全市场已覆盖（{covered_cnt}/{target_expected}），跳过")

    # 4. 写临时 base CSV（仅含缺失股票）
    missing_rows = [r for r in universe_rows if r["ts_code"] in missing]
    fieldnames = list(universe_rows[0].keys())
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".csv", delete=False,
            encoding="utf-8", newline="", prefix="sched_fill_"
        ) as tmp:
            tmp_name = tmp.name
            writer = _csv.DictWriter(tmp, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(missing_rows)
    except Exception:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise
    return (True, tmp_name, f"补漏模式：{len(missing)}/{len(universe_list_dates)}（覆盖率 {coverage_ratio:.0%}）")


def _check_daily_price_coverage_readonly(base_csv: str, market_db: str) -> tuple[bool, int, int, str]:
    """只读核对目标交易日及统一窗口内 daily_price 覆盖率，不生成任何临时文件。"""
    import csv as _csv
    import contextlib
    import sqlite3
    from pathlib import Path
    from web.backend.services.trading_calendar import (
        is_a_trading_day,
        compute_daily_price_gaps,
        normalize_iso_date,
    )

    universe_list_dates: dict[str, str] = {}
    try:
        with open(base_csv, encoding="utf-8-sig", newline="") as f:
            for row in _csv.DictReader(f):
                code = (row.get("ts_code") or "").strip()
                if code and not code.endswith(".BJ") and code not in universe_list_dates:
                    universe_list_dates[code] = (row.get("list_date") or "").strip()
    except Exception as e:
        return (False, 0, 0, f"无法读取 stock_industry_base.csv：{e}")

    if not universe_list_dates or not market_db or not os.path.isfile(market_db):
        return (False, 0, len(universe_list_dates), "market.db 或基础清单不可用")

    try:
        with contextlib.closing(sqlite3.connect(
                Path(market_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as con:
            row = con.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
            latest_date = row[0] if row else None
            if not latest_date:
                return (False, 0, len(universe_list_dates), "daily_price 无数据")
            today_iso = sh_date_str()
            latest_iso = normalize_iso_date(str(latest_date)) or str(latest_date)[:10]
            latest_norm = latest_iso.replace("-", "")[:8]
            today_norm = today_iso.replace("-", "")
            if is_a_trading_day() and latest_norm < today_norm:
                return (False, 0, len(universe_list_dates), f"最新交易日 {latest_date} 早于目标日 {today_iso}")
            gaps = compute_daily_price_gaps(con, universe_list_dates, latest_iso)
    except Exception as e:
        return (False, 0, len(universe_list_dates), f"复核 market.db 失败：{e}")

    target_expected = gaps["target_day_expected_count"]
    target_missing_cnt = len(gaps["target_day_missing"])
    covered_cnt = max(0, target_expected - target_missing_cnt)
    gaps_by_day = gaps["gaps_by_day"]
    expected_by_day = gaps["expected_count_by_day"]
    gap_days = [
        f"{d}({expected_by_day[d] - len(codes)}/{expected_by_day[d]})"
        for d, codes in sorted(gaps_by_day.items(), reverse=True)
    ]
    if target_missing_cnt > 0 or gap_days:
        mid_gap_msg = f"；窗口内应有交易日存在缺口 {', '.join(gap_days[:5])}" + (f" 等{len(gap_days)}天" if len(gap_days) > 5 else "") if gap_days else ""
        return (
            False,
            covered_cnt,
            len(gaps["gaps_by_code"]),
            f"目标日 {latest_date} 仍有 {target_missing_cnt}/{target_expected} 只股票缺口{mid_gap_msg}",
        )
    return (True, covered_cnt, 0, f"目标日 {latest_date} 全覆盖（{covered_cnt}/{target_expected}）")


def _get_strict_valuation_coverage(market_db: str, base_csv: str):
    """
    查 daily_valuation 表的真实缺口（不 fallback 到 daily_snapshot）。
    target_date = MAX(trade_date) FROM daily_price（对齐行情口径）。
    返回 (missing_ts_codes: list, target_date: str | None)。
    """
    import csv as _csv

    # 1. 读取 universe
    universe_codes: set = set()
    try:
        with open(base_csv, encoding="utf-8-sig", newline="") as f:
            reader = _csv.DictReader(f)
            for row in reader:
                code = (row.get("ts_code") or "").strip()
                if code and not code.endswith(".BJ"):
                    universe_codes.add(code)
    except Exception:
        return [], None

    if not universe_codes:
        return [], None

    # 2. 查 market.db（尊重入参路径；只读 URI 连接：不泄漏、也不会误建 0 字节空库）
    if not market_db or not os.path.isfile(market_db):
        return [], None
    try:
        import contextlib
        import sqlite3
        from pathlib import Path
        with contextlib.closing(sqlite3.connect(
                Path(market_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as con:
            row = con.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
            target_date = row[0] if row else None
            if not target_date:
                return [], None
            covered_val = {
                r[0] for r in con.execute(
                    "SELECT DISTINCT ts_code FROM daily_valuation WHERE trade_date = ?",
                    (target_date,)
                ).fetchall()
            }
    except Exception as e:
        logger.error(f"_get_strict_valuation_coverage: {e}")
        return [], None

    missing = list(universe_codes - covered_val)
    return missing, target_date


def run_canonical_risk_scan(*, root=None, user_db_path=None, market_db_path=None):
    """统一的全市场风险扫描入口（自动估值、定时估值、迟到补跑共用）：解析活动行业 CSV 并显式开启 expand_universe=True。"""
    from pathlib import Path as _Path
    from scripts.etl import etl_financials
    from web.backend.api.market import resolve_committed_industry_csv

    base_root = _Path(root) if root is not None else _Path(PROJECT_ROOT)
    active_industry_csv = resolve_committed_industry_csv(str(base_root / "stock_industry_base.csv"))
    return etl_financials.run_etl(
        base_path=active_industry_csv,
        user_db_path=str(user_db_path or USER_DB_PATH),
        source="tdx",
        pool_only=False,
        use_pledge_cache_if_today=True,
        market_db_path=str(market_db_path or MARKET_DB_PATH),
        tdx_local_dir=str(base_root / "data" / "tdx_local"),
        pledge_cache_path=str(base_root / "data" / "data_center" / "csdc-pledge-cache.json"),
        expand_universe=True,
    )


def _format_canonical_valuation_detail(stats: object) -> str:
    """将正式估值构建返回字典（或历史持久化字典字符串）格式化为易读中文摘要。"""
    if isinstance(stats, str):
        text = stats.strip()
        if text.startswith("{") and text.endswith("}"):
            import ast
            try:
                parsed = ast.literal_eval(text)
                if isinstance(parsed, dict) and ("rows" in parsed or "pb" in parsed or "pe" in parsed):
                    stats = parsed
                else:
                    return stats
            except (ValueError, SyntaxError):
                return stats
        else:
            return stats
    if not isinstance(stats, dict):
        return str(stats)
    start = str(stats.get("start") or "").strip()
    end = str(stats.get("end") or "").strip()
    date_part = start if start == end else f"{start}~{end}".strip("~")
    rows = stats.get("rows")
    pb = stats.get("pb") if isinstance(stats.get("pb"), dict) else {}
    pe = stats.get("pe") if isinstance(stats.get("pe"), dict) else {}

    status_labels = (
        ("verified", "有效"),
        ("not_applicable", "不适用"),
        ("no_trade", "停牌/无成交"),
        ("unmatched", "未匹配"),
        ("stale_financial", "财报较旧"),
    )
    known_keys = {key for key, _ in status_labels}

    def _fmt_counts(d: dict) -> str:
        parts = [f"{label} {d[key]}" for key, label in status_labels if key in d and d[key] is not None]
        for k, v in d.items():
            if k not in known_keys and v is not None:
                parts.append(f"{k} {v}")
        return " / ".join(parts)

    segments = []
    header = f"完成（{date_part}）" if date_part else "完成"
    if rows is not None:
        header = f"{header}：共 {rows} 只"
    segments.append(header)
    pb_text = _fmt_counts(pb)
    if pb_text:
        segments.append(f"PB：{pb_text}")
    pe_text = _fmt_counts(pe)
    if pe_text:
        segments.append(f"PE：{pe_text}")
    return "；".join(segments)


def _canonical_job(name):
    from web.backend.services import production_market, data_maintenance
    if not production_market.policy().get('canonical_valuation'):return False
    from pathlib import Path
    day=production_market.as_of_day();root=Path(PROJECT_ROOT)
    try:
        if name=='market_update':
            from web.backend.services.data_center import status
            if not status(root,day)['ready']:raise ValueError('当日行情尚未通过通道验收，请在数据中心补齐')
            detail='正式库当日行情已验收'
        elif name=='valuation_build':
            from web.backend.services.canonical_valuation import calculate
            detail=_format_canonical_valuation_detail(calculate(root,dict(scope='universe',start=day,end=day)))
            # 日终估值完成后顺带增量刷新全市场 RPS（异常隔离，不影响估值/因子/打分下游）
            try:
                from scripts.etl.build_stock_rps import build_rps
                rps_stats = build_rps(db_path=Path(MARKET_DB_PATH), incremental=True)
                logger.info("Canonical valuation_build: incremental RPS refreshed: %s", rps_stats)
            except Exception as rps_exc:
                logger.warning("Canonical valuation_build: incremental RPS refresh failed (non-blocking): %s", rps_exc)
            # 顺带自动刷新全市场风险库（与 --auto-valuation 共用同一入口：活动行业 CSV + expand_universe=True）
            try:
                risk_stats = run_canonical_risk_scan(
                    root=root,
                    user_db_path=USER_DB_PATH,
                    market_db_path=MARKET_DB_PATH,
                )
                logger.info("Canonical valuation_build: full-market risk scan refreshed: %s", risk_stats)
            except Exception as risk_exc:
                logger.warning("Canonical valuation_build: risk scan refresh failed (non-blocking): %s", risk_exc)
        else:
            plan=data_maintenance.preview(root,'recalculate',dict(target='scoring',scope='universe'),day)
            if plan['blocked']:raise ValueError(plan['blocked'])
            return False
        _record_job_run(name, 'ok', detail)
    except Exception as exc:
        logger.error('Canonical %s: %s',name,exc)
        _record_job_run(name, 'error', str(exc))
    return True


@_complete_job(_market_update_done)
def run_daily_market_update():
    """Run get_market_data_db_robust.py to fetch daily prices and update market_enriched.csv"""
    if _canonical_job('market_update'):return
    from web.backend.services.trading_calendar import is_a_trading_day
    if not is_a_trading_day():
        logger.info("market_update: 今日非交易日，跳过")
        SCHEDULER_LAST_RUN["market_update"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "non_trading_day",
            "detail": "今日非交易日",
        }
        return

    logger.info("Starting Daily Market Data Update...")

    # [P0] 占用 Event，让 valuation_build 等待
    _market_update_done.clear()
    SCHEDULER_LAST_RUN["market_update"] = {
        "time": _scheduler_hm(),
        "status": "running",
        "detail": "运行中",
    }

    # 等待 drip_sync 释放写锁（最多 15 分钟）
    # [P0] 超时后必须中止，不能在未持锁情况下写 market.db
    lock_acquired = False
    try:
        from web.backend.drip_sync import market_db_write_lock
        lock_acquired = market_db_write_lock.acquire(timeout=900)
    except Exception as e:
        logger.error(f"market_update: 获取写锁异常：{e}")

    if not lock_acquired:
        logger.error("market_update: 等待写锁超时（15 min），已跳过，保持写入互斥")
        SCHEDULER_LAST_RUN["market_update"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "lock_timeout",
            "detail": "等待 drip 写锁超时（15 min），已跳过",
        }
        _market_update_done.set()
        return

    fill_base: str | None = None  # 临时补漏 base CSV 路径，finally 中清理

    try:
        script_path = resolve_bundled_path("scripts", "etl", "get_market_data_db_robust.py")
        log_file = os.path.join(PROJECT_ROOT, "logs", f"scheduler_daily_{_scheduler_day_key()}.log")
        market_db = MARKET_DB_PATH
        from web.backend.api.market import resolve_committed_industry_csv
        base_csv = resolve_committed_industry_csv(os.path.join(PROJECT_ROOT, "stock_industry_base.csv"))

        # Ensure logs dir exists (inside try/finally so lock and event are always released on failure)
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # [Calibrator] 校准器：先检查覆盖率，>90% 走补漏，否则全量
        ok_fill, fill_base, fill_msg = _build_calibrator_base(base_csv, market_db)

        if ok_fill and fill_base is None:
            # 跳过分支同样复用只读覆盖判定：仅当目标日及近期交易日全覆盖时才跳过，存在中间缺口时退回全量补齐
            skip_ok, _, skip_missing, skip_msg = _check_daily_price_coverage_readonly(base_csv, market_db)
            if skip_ok:
                logger.info(f"market_update calibrator: {fill_msg} ({skip_msg})")
                SCHEDULER_LAST_RUN["market_update"] = {
                    "time": _scheduler_hm(),
                    "date": _scheduler_day_key(),
                    "status": "ok",
                    "detail": "drip已覆盖，跳过",
                }
                return
            logger.warning(f"market_update calibrator: 目标日已覆盖但近期存在缺口，转为全量补齐（{skip_msg}）")
            ok_fill = False

        if ok_fill and fill_base:
            # 补漏模式：只同步缺失的股票
            logger.info(f"market_update calibrator: {fill_msg}")
            cmd = [
                sys.executable, script_path,
                "--base", fill_base,
                "--skip-spot", "1",
                "--order", "tx,sina,ts,em",
                "--db", market_db,
                "--out", os.path.join(PROJECT_ROOT, "market_enriched.csv"),
            ]
        else:
            # 全量模式：覆盖率不足 90% 或读取失败
            if fill_msg:
                logger.info(f"market_update full mode: {fill_msg}")
            cmd = [
                sys.executable, script_path,
                "--base", base_csv,
                "--end-target", "today",
                "--skip-spot", "1",
                "--order", "tx,sina,ts,em",
                "--db", market_db,
                "--out", os.path.join(PROJECT_ROOT, "market_enriched.csv"),
            ]

        win_kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
        with open(log_file, "w", encoding="utf-8") as f:
            subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT, check=True, cwd=PROJECT_ROOT,
                           timeout=MARKET_UPDATE_TIMEOUT_SEC, **win_kwargs)
        # 只读复核目标交易日覆盖率，不生成临时文件；存在任何剩余缺口时记录 warning 而非盲目记 ok
        if os.path.isfile(market_db):
            post_ok, _, post_missing, post_msg = _check_daily_price_coverage_readonly(base_csv, market_db)
            if not post_ok:
                logger.warning("Daily Market Data Update completed with coverage warning: %s", post_msg)
                SCHEDULER_LAST_RUN["market_update"] = {
                    "time": _scheduler_hm(),
                    "date": _scheduler_day_key(),
                    "status": "warning",
                    "missing_count": post_missing,
                    "detail": f"子进程结束但存在缺口：{post_msg}",
                }
            else:
                logger.info("Daily Market Data Update Completed Successfully.")
                SCHEDULER_LAST_RUN["market_update"] = {
                    "time": _scheduler_hm(),
                    "date": _scheduler_day_key(),
                    "status": "ok",
                    "detail": fill_msg if (ok_fill and fill_base) else "全量完成",
                }
        else:
            logger.info("Daily Market Data Update Completed Successfully.")
            SCHEDULER_LAST_RUN["market_update"] = {
                "time": _scheduler_hm(),
                "date": _scheduler_day_key(),
                "status": "ok",
                "detail": fill_msg if (ok_fill and fill_base) else "全量完成",
            }
    except subprocess.TimeoutExpired:
        logger.error(f"Daily Market Data Update Timeout (> {MARKET_UPDATE_TIMEOUT_SEC}s).")
        SCHEDULER_LAST_RUN["market_update"] = {
            "time": _scheduler_hm(),
            "status": "error",
            "detail": f"market_update 子进程超时（> {MARKET_UPDATE_TIMEOUT_SEC} 秒），已终止",
        }
    except subprocess.CalledProcessError as e:
        logger.error(f"Daily Market Data Update Failed: {e}")
        SCHEDULER_LAST_RUN["market_update"] = {
            "time": _scheduler_hm(),
            "status": "error",
            "detail": str(e),
        }
    except Exception as e:
        logger.error(f"Daily Market Data Update Error: {e}")
        SCHEDULER_LAST_RUN["market_update"] = {
            "time": _scheduler_hm(),
            "status": "error",
            "detail": str(e),
        }
    finally:
        # 清理补漏临时 base CSV
        if fill_base and os.path.exists(fill_base):
            try:
                os.remove(fill_base)
            except Exception:
                pass
        # 释放写锁
        try:
            if lock_acquired:
                from web.backend.drip_sync import market_db_write_lock
                market_db_write_lock.release()
        except Exception:
            pass
        # 无论成功/失败，都释放 Event，让 valuation_build 可以继续
        _market_update_done.set()

# run_monthly_market_sync 已下线：每日整体 PB 由数据中心入库后自动计算，不再保留旧月度同步定时任务。
# run_factor_build 已下线：评分选股改为直接等待 valuation_build 并按需即时构建输入。


@_complete_job(_valuation_done)
def run_valuation_build():
    """校准器：补全 daily_valuation 真实缺口（build_fundamentals_and_valuation.py）"""
    # 完成事件由装饰器统一管理，节假日及其他提前返回也会释放等待者。
    from web.backend.services.trading_calendar import is_a_trading_day
    if not is_a_trading_day():
        logger.info("valuation_build: 今日非交易日，跳过")
        SCHEDULER_LAST_RUN["valuation_build"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "non_trading_day",
            "detail": "今日非交易日",
        }
        return

    # 正式模式下也必须先等待当日行情验收完成，防止行情迟发时估值抢跑
    from web.backend.services import production_market
    if production_market.policy().get('canonical_valuation'):
        _record_job_run("valuation_build", "running", "等待上游行情验收完成…")
        if not _market_update_done.wait(timeout=40 * 60):
            _record_job_run("valuation_build", "skipped", "上游行情验收超时未完成，已跳过", reason="upstream_failed")
            return
        if not _canonical_market_ready_today():
            market_status = SCHEDULER_LAST_RUN.get("market_update", {}).get("status")
            _record_job_run(
                "valuation_build",
                "skipped",
                f"上游行情今日未验收通过（{market_status}），已跳过",
                reason="upstream_not_fresh",
            )
            return
        if _canonical_job('valuation_build'):
            return

    logger.info("Starting Valuation Build calibrator (strict daily_valuation coverage)...")

    # 立即写 running 状态（在等待上游期间也应显示为 running，让前端卡片反映真实链路状态）
    SCHEDULER_LAST_RUN["valuation_build"] = {
        "time": _scheduler_hm(),
        "status": "running",
        "detail": "等待上游行情入库完成…",
    }

    # [P0] 等待行情入库完成后再写 daily_valuation（最多等 40 分钟）
    if not _market_update_done.wait(timeout=40 * 60):
        logger.error("Valuation Build: market_update 仍在运行（等待 40 min 超时），跳过本次估值构建")
        SCHEDULER_LAST_RUN["valuation_build"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "upstream_failed",
            "detail": "上游行情入库超时未完成，已跳过",
        }
        return

    # 上游失败或非今日成功时跳过，避免基于旧/残缺行情计算估值。
    # W9: misfire 补跑时上游可能因超 grace 被跳过（状态停留昨日 ok），
    # 必须按日期熔断；进程重启无记录时同样跳过（可手动触发）。
    if not _upstream_ok_today("market_update"):
        market_status = SCHEDULER_LAST_RUN.get("market_update", {}).get("status")
        logger.warning(f"Valuation Build: market_update 今日未成功（{market_status!r}），跳过本次估值构建")
        SCHEDULER_LAST_RUN["valuation_build"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "upstream_not_fresh",
            "detail": f"上游行情入库今日未成功（{market_status}），已跳过",
        }
        return

    # 上游就绪，更新 detail 为实际执行中
    SCHEDULER_LAST_RUN["valuation_build"]["detail"] = "执行中"

    # 等待 drip_sync 释放写锁（由 run_daily_market_update 转让后立即可获得）
    # [P0] 超时后必须中止，不能在未持锁情况下写 market.db
    lock_acquired_val = False
    try:
        from web.backend.drip_sync import market_db_write_lock
        lock_acquired_val = market_db_write_lock.acquire(timeout=900)
    except Exception as e:
        logger.error(f"valuation_build: 获取写锁异常：{e}")

    if not lock_acquired_val:
        logger.error("valuation_build: 等待写锁超时（15 min），已跳过，保持写入互斥")
        SCHEDULER_LAST_RUN["valuation_build"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "lock_timeout",
            "detail": "等待 drip 写锁超时（15 min），已跳过",
        }
        return

    tmp_out = None
    try:
        script_path = resolve_bundled_path("scripts", "etl", "build_fundamentals_and_valuation.py")
        log_file = os.path.join(PROJECT_ROOT, "logs", f"scheduler_valuation_{_scheduler_day_key()}.log")
        market_db = MARKET_DB_PATH
        base_csv = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        import tempfile
        import time as _t
        tmp_out = os.path.join(tempfile.gettempdir(), f"val_sched_{int(_t.time())}.csv")

        # 1. [Calibrator] 查 daily_valuation 真实缺口（严格口径，不 fallback daily_snapshot）
        ts_codes, target_date = _get_strict_valuation_coverage(market_db, base_csv)

        if target_date is None:
            logger.warning("Valuation Build: 无法获取目标日期（market.db 可能为空），跳过")
            SCHEDULER_LAST_RUN["valuation_build"] = {
                "time": _scheduler_hm(),
                "status": "skipped",
                "reason": "no_target_date",
                "detail": "market.db 无行情数据",
            }
            return

        if not ts_codes:
            logger.info(f"Valuation Build: {target_date} 估值全覆盖，跳过")
            SCHEDULER_LAST_RUN["valuation_build"] = {
                "time": _scheduler_hm(),
                "date": _scheduler_day_key(),
                "status": "ok",
                "detail": f"drip已覆盖 {target_date}，跳过",
            }
            return

        logger.info(f"Valuation Build: {target_date} 缺 {len(ts_codes)} 只，开始补全")

        # 2. 构建命令（增量模式，不加 --force-refresh；drip 全天已拉增量，校准器只补漏）
        cmd = [
            sys.executable, script_path,
            "--db", market_db,
            "--ts", ",".join(ts_codes),
            "--out", tmp_out,
        ]
        env = os.environ.copy()
        try:
            from web.backend.api.settings import get_setting_value
            token = get_setting_value("tushare_token", "")
            etl_source = get_setting_value("etl_source", "akshare")
            if token:
                env["TUSHARE_TOKEN"] = token
            if etl_source == "tushare" and token:
                cmd += ["--source", "tushare"]
            elif etl_source == "tushare" and not token:
                logger.warning("scheduler: etl_source=tushare 但未配置 Tushare Token，回退使用 akshare")
        except Exception:
            pass

        # 3. 执行
        win_kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
        with open(log_file, "w", encoding="utf-8") as f:
            result = subprocess.run(
                cmd, stdout=f, stderr=subprocess.STDOUT,
                cwd=PROJECT_ROOT, env=env, timeout=7200, **win_kwargs
            )
        if result.returncode == 0:
            logger.info(f"Valuation Build Completed ({len(ts_codes)} stocks missing for {target_date}).")
            SCHEDULER_LAST_RUN["valuation_build"] = {
                "time": _scheduler_hm(),
                "date": _scheduler_day_key(),
                "status": "ok",
                "detail": f"补全 {len(ts_codes)} 只（{target_date}）",
            }
        else:
            logger.error("Valuation Build Failed (non-zero return code).")
            SCHEDULER_LAST_RUN["valuation_build"] = {
                "time": _scheduler_hm(),
                "status": "error",
                "detail": "returncode != 0",
            }
    except subprocess.TimeoutExpired:
        logger.error("Valuation Build Timeout (> 120 min).")
        SCHEDULER_LAST_RUN["valuation_build"] = {
            "time": _scheduler_hm(),
            "status": "error",
            "detail": "超时",
        }
    except Exception as e:
        logger.error(f"Valuation Build Error: {e}")
        SCHEDULER_LAST_RUN["valuation_build"] = {
            "time": _scheduler_hm(),
            "status": "error",
            "detail": str(e),
        }
    finally:
        try:
            if lock_acquired_val:
                from web.backend.drip_sync import market_db_write_lock
                market_db_write_lock.release()
        except Exception:
            pass
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except Exception:
                pass


@_complete_job(_scoring_done)
def run_daily_scoring():
    """Run scoring to refresh the stock pool after market data update"""
    from web.backend.services.trading_calendar import is_a_trading_day
    if not is_a_trading_day():
        logger.info("scoring: 今日非交易日，跳过")
        SCHEDULER_LAST_RUN["scoring"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "non_trading_day",
            "detail": "今日非交易日",
        }
        return

    if not _wait_for_upstream("valuation_build", _valuation_done, "scoring"):
        return
    # 遵循「行情 → 估值 → 快照 → 打分」顺序：等待进行中的快照结束；若快照挂起超时则保守跳过，失败结束则会释放 Event 不阻塞打分
    if not _snapshot_done.wait(timeout=15 * 60):
        detail = "上游 asset_snapshot 等待超时（15 min），已跳过本次打分"
        logger.warning("scoring: %s", detail)
        _record_job_run("scoring", "skipped", detail, reason="upstream_timeout")
        return

    if _canonical_job('scoring'):
        return

    logger.info("Starting Daily Scoring...")
    _record_job_run("scoring", "running", "运行中")
    
    try:
        from web.backend.api.stock_pool import scan_stock_pool
        result = scan_stock_pool()
        pool_count = int(result.get("count", 0))
        logger.info(f"Daily Scoring Completed: {pool_count} stocks in pool")
        _record_job_run("scoring", "ok", f"完成，{pool_count} 只候选")
    except Exception as e:
        logger.error(f"Daily Scoring Error: {e}")
        _record_job_run("scoring", "error", str(e))

def run_daily_strategy():
    """Run strategy engine for all accounts to generate signals and decisions after scoring"""
    # 账户级任务：A 股或港股任一开市即需生成信号，避免港股交易日漏跑策略
    from web.backend.services.trading_calendar import is_a_trading_day, is_hk_trading_day
    if not (is_a_trading_day() or is_hk_trading_day()):
        logger.info("strategy_run: 今日 A 股与港股均非交易日，跳过")
        SCHEDULER_LAST_RUN["strategy_run"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "non_trading_day",
            "detail": "今日 A 股与港股均非交易日",
        }
        return

    logger.info("Starting Daily Strategy Run...")
    # HK-only trading days intentionally use the most recent A-share scoring.
    if is_a_trading_day() and not _wait_for_upstream("scoring", _scoring_done, "strategy_run"):
        return
    _record_job_run("strategy_run", "running", "运行中")
    try:
        import engine as strategy_engine
        from web.backend.database import get_db_readonly
        with get_db_readonly() as conn:
            if conn is not None:
                c = conn.cursor()
                c.execute("SELECT id FROM accounts ORDER BY created_at ASC")
                account_ids = [row["id"] for row in c.fetchall()]
            else:
                account_ids = []

        if not account_ids:
            logger.warning("Daily Strategy Run: no accounts found, running without account context")
            account_ids = [""]

        total_signals = 0
        total_decisions = 0
        errors = []
        for account_id in account_ids:
            result = strategy_engine.run_strategy(
                strategy_id="dashu_v1",
                account_id=account_id,
                project_root=PROJECT_ROOT,
            )
            if result.error:
                logger.error(f"Daily Strategy Run Failed (account={account_id}): {result.error}")
                errors.append(f"{account_id}: {result.error}")
            else:
                total_signals += len(result.signals)
                total_decisions += len(result.decisions)
                logger.info(
                    f"Daily Strategy Run Completed (account={account_id}): "
                    f"{len(result.signals)} signals, {len(result.decisions)} decisions"
                )
        if errors:
            _record_job_run("strategy_run", "error", "; ".join(errors[:2]))
        else:
            _record_job_run(
                "strategy_run",
                "ok",
                f"{len(account_ids)} 账户完成，{total_signals} 条信号 / {total_decisions} 条决策",
            )
    except Exception as e:
        logger.error(f"Daily Strategy Run Error: {e}")
        _record_job_run("strategy_run", "error", str(e))

@_complete_job(_snapshot_done)
def run_daily_asset_snapshot():
    """Take asset snapshot for all accounts to build net worth curve"""
    # 账户级任务：A 股或港股任一开市即需记录净值，避免港股交易日漏记快照
    from web.backend.services.trading_calendar import is_a_trading_day, is_hk_trading_day
    if not (is_a_trading_day() or is_hk_trading_day()):
        logger.info("asset_snapshot: 今日 A 股与港股均非交易日，跳过")
        _record_job_run("asset_snapshot", "skipped", "今日 A 股与港股均非交易日", reason="non_trading_day")
        return

    logger.info("Starting Daily Asset Snapshot...")
    if is_a_trading_day():
        if not _wait_for_upstream("market_update", _market_update_done, "asset_snapshot"):
            return
        # 等待估值任务结束（确保行情→估值→快照顺序；挂起超时则保守跳过，失败结束已释放 Event 不阻断快照）
        if not _valuation_done.wait(timeout=40 * 60):
            detail = "上游 valuation_build 等待超时（40 min），已跳过本次资产快照"
            logger.warning("asset_snapshot: %s", detail)
            _record_job_run("asset_snapshot", "skipped", detail, reason="upstream_timeout")
            return
    _record_job_run("asset_snapshot", "running", "同步汇率与生成快照中")
    fx_sync_warning = None
    try:
        from web.backend.services.fx_rates import sync_sse_hk_fx_rates
        fx_res = sync_sse_hk_fx_rates()
        logger.info(
            "SSE HK FX Rate synced before snapshot: effective=%s rows=%s",
            fx_res.get("effective_rate"),
            fx_res.get("synced_rows"),
        )
        if fx_res.get("partial_failure"):
            fx_sync_warning = "汇率部分接口降级: " + "; ".join(fx_res.get("warnings") or [])
    except Exception as e:
        logger.warning(f"SSE HK FX Rate sync skipped before snapshot: {e}")
        fx_sync_warning = f"汇率同步失败（沿用已存汇率）: {type(e).__name__}"
    try:
        from web.backend.api.assets import snapshot_assets
        result = snapshot_assets(account_id="all")
        if result.get("status") == "success":
            cnt = len(result.get("data", []))
            warnings = [w for w in (fx_sync_warning, result.get("fx_warning")) if w]
            detail = f"已记录 {cnt} 个账户快照"
            if warnings:
                detail = f"{detail}（注意：{'；'.join(warnings)}）"
            logger.info(f"Asset Snapshot Success: {cnt} accounts")
            # 主任务状态与汇率告警分离：快照已提交保持 ok（防止补跑重复覆盖），告警单独挂在 fx_warning 字段
            _record_job_run(
                "asset_snapshot",
                "ok",
                detail,
                fx_warning=result.get("fx_warning") or fx_sync_warning,
                fx_info=result.get("fx_info"),
            )
        else:
            msg = result.get("message") or str(result)
            logger.error(f"Asset Snapshot Failed: {msg}")
            _record_job_run("asset_snapshot", "error", msg)
    except Exception as e:
        logger.error(f"Asset Snapshot Error: {e}")
        _record_job_run("asset_snapshot", "error", str(e))


_PIPELINE_LOCK_LOCAL = threading.local()


def _acquire_pipeline_lock(nonblocking: bool = False):
    """跨进程共享流水线锁（Cron 与迟到发布补跑共用，支持同线程可重入，避免估值/快照/打分重叠执行）。"""
    from web.backend import file_lock as fcntl
    from contextlib import contextmanager

    @contextmanager
    def _lock_ctx():
        depth = getattr(_PIPELINE_LOCK_LOCAL, "depth", 0)
        if depth > 0:
            _PIPELINE_LOCK_LOCAL.depth = depth + 1
            try:
                yield
            finally:
                _PIPELINE_LOCK_LOCAL.depth -= 1
            return
        lock_path = os.path.join(PROJECT_ROOT, "data", ".scheduler_catchup.lock")
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, "a", encoding="utf-8") as lf:
            flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0)
            fcntl.flock(lf, flags)
            _PIPELINE_LOCK_LOCAL.depth = 1
            try:
                yield
            finally:
                _PIPELINE_LOCK_LOCAL.depth = 0
                fcntl.flock(lf, fcntl.LOCK_UN)

    return _lock_ctx()


def _with_pipeline_lock(func):
    from functools import wraps

    @wraps(func)
    def wrapped(*args, **kwargs):
        with _acquire_pipeline_lock(nonblocking=False):
            return func(*args, **kwargs)

    return wrapped


def run_post_publish_catchup(day: str | None = None):
    """宿主机迟到发布正式行情后，按依赖顺序补跑当日尚未完成的下游阶段（估值 → 快照 → 打分）。"""
    from pathlib import Path
    from web.backend.services import production_market
    from web.backend.services.data_center import status as _dc_status

    today_key = _scheduler_day_key()
    raw_day = str(day or production_market.as_of_day()).strip()
    day_compact = raw_day.replace("-", "")
    if len(day_compact) == 8 and day_compact.isdigit():
        day_iso = f"{day_compact[:4]}-{day_compact[4:6]}-{day_compact[6:8]}"
    else:
        day_iso = raw_day
    if day_compact != today_key:
        logger.info("post_publish_catchup: 目标日 %s 非今日 %s，跳过当日下游补跑", day_iso, today_key)
        return {"status": "skipped", "reason": "not_today", "day": day_iso}
    if not _dc_status(Path(PROJECT_ROOT), day_iso).get("ready"):
        logger.warning("post_publish_catchup: %s 行情尚未验收就绪，跳过补跑", day_iso)
        return {"status": "skipped", "reason": "market_not_ready", "day": day_iso}

    try:
        with _acquire_pipeline_lock(nonblocking=True):
            # 只读合并常驻进程的最新状态（不把常驻进程正在执行的 running 任务误标为中断）
            _load_persisted_last_run(mark_running_interrupted=False)
            if not _upstream_ok_today("market_update"):
                _record_job_run("market_update", "ok", f"正式库 {day_iso} 行情验收通过（迟到发布补跑触发）")
            executed = []
            for stage, fn in (
                ("valuation_build", run_valuation_build),
                ("asset_snapshot", run_daily_asset_snapshot),
                ("scoring", run_daily_scoring),
            ):
                _load_persisted_last_run(mark_running_interrupted=False)
                cur_entry = SCHEDULER_LAST_RUN.get(stage, {})
                if cur_entry.get("date") == today_key and cur_entry.get("status") in ("ok", "running"):
                    continue
                fn()
                executed.append(stage)
            logger.info("post_publish_catchup completed for %s: executed=%s", day_iso, executed)
            return {"status": "ok", "day": day_iso, "executed": executed}
    except BlockingIOError:
        logger.info("post_publish_catchup: 已有调度或补跑进程持锁运行中，跳过重复触发")
        return {"status": "skipped", "reason": "already_running", "day": day_iso}


def run_ipo_calendar_sync():
    """同步 IPO 日历（today ~ today+7d），不依赖 A 股交易日"""
    logger.info("Starting IPO Calendar Sync...")
    SCHEDULER_LAST_RUN["ipo_calendar_sync"] = {
        "time": _scheduler_hm(),
        "status": "running",
        "detail": "运行中",
    }

    try:
        from datetime import timedelta
        from scripts.etl.sync_ipo_calendar import sync_ipo_calendar

        start_date = sh_today()
        end_date = start_date + timedelta(days=7)
        result = sync_ipo_calendar(start_date, end_date)
        rows_written = int(result.get("rows_written", 0))
        failed_markets = result.get("failed_markets") or []
        if result.get("partial_failure") or failed_markets:
            detail = f"部分完成，写入 {rows_written} 条；失败市场: {', '.join(failed_markets)}"
            logger.warning(
                "IPO Calendar Sync Partial Failure: %s ~ %s, rows=%s, failed=%s",
                result.get("start_date"), result.get("end_date"), rows_written, failed_markets
            )
            _record_job_run("ipo_calendar_sync", "warning", detail, failed_markets=failed_markets)
        else:
            detail = f"完成，写入 {rows_written} 条"
            logger.info(
                "IPO Calendar Sync Completed: %s ~ %s, rows=%s",
                result.get("start_date"), result.get("end_date"), rows_written
            )
            _record_job_run("ipo_calendar_sync", "ok", detail)
    except Exception as e:
        logger.error(f"IPO Calendar Sync Error: {e}")
        _record_job_run("ipo_calendar_sync", "error", str(e))

def run_ai_briefing():
    """AI 持仓简报：扫描所有持仓股，逐只生成简报并存库。"""
    from web.backend.services.trading_calendar import is_a_trading_day
    if not is_a_trading_day():
        logger.info("ai_briefing: 今日非交易日，跳过")
        SCHEDULER_LAST_RUN["ai_briefing"] = {
            "time": _scheduler_hm(),
            "status": "skipped",
            "reason": "non_trading_day",
            "detail": "今日非交易日",
        }
        return

    logger.info("Starting AI Holdings Briefing...")
    SCHEDULER_LAST_RUN["ai_briefing"] = {
        "time": _scheduler_hm(),
        "status": "running",
        "detail": "运行中",
    }
    try:
        from web.backend.api.ai_briefing import run_holdings_briefing
        result = run_holdings_briefing()
        status = result.get("status", "error")
        detail = (
            f"完成 {result.get('completed', 0)}/{result.get('total', 0)} 只"
            if status == "done"
            else result.get("detail", str(result))
        )
        SCHEDULER_LAST_RUN["ai_briefing"] = {
            "time": _scheduler_hm(),
            "status": "ok" if status == "done" else "error",
            "detail": detail,
        }
        logger.info(f"AI Holdings Briefing finished: {detail}")
    except Exception as e:
        logger.error(f"AI Briefing Scheduler Error: {e}")
        SCHEDULER_LAST_RUN["ai_briefing"] = {
            "time": _scheduler_hm(),
            "status": "error",
            "detail": str(e),
        }
# Map job_id -> function
JOB_FUNCTIONS = {
    "market_update": run_daily_market_update,
    "valuation_build": run_valuation_build,
    "asset_snapshot": run_daily_asset_snapshot,
    "scoring": run_daily_scoring,
    "strategy_run": run_daily_strategy,
    "ipo_calendar_sync": run_ipo_calendar_sync,
}

# Global scheduler reference & serialization lock for config updates
_scheduler = None
_SCHEDULE_CONFIG_LOCK = threading.RLock()

def _sanitize_schedule_entry(job_id: str, defaults: dict, raw: object) -> dict:
    """隔离并迁移历史调度配置中的异常条目（如浮点小时/分钟或越界值），防止阻断调度器启动。"""
    merged = defaults.copy()
    if not isinstance(raw, dict):
        return merged

    def _coerce_int(val, low: int, high: int, fallback: int, field: str) -> int:
        if isinstance(val, bool):
            logger.warning("Scheduler config %s.%s is bool (%r), falling back to default %s", job_id, field, val, fallback)
            return fallback
        if isinstance(val, int) and low <= val <= high:
            return val
        if isinstance(val, float) and val.is_integer() and low <= int(val) <= high:
            return int(val)
        logger.warning("Scheduler config %s.%s invalid (%r), falling back to default %s", job_id, field, val, fallback)
        return fallback

    merged.update(raw)
    merged["hour"] = _coerce_int(merged.get("hour"), 0, 23, defaults["hour"], "hour")
    merged["minute"] = _coerce_int(merged.get("minute"), 0, 59, defaults["minute"], "minute")
    if "enabled" in raw:
        merged["enabled"] = bool(raw["enabled"])
    return merged


def get_schedule_config():
    """Load schedule config from DB settings, falling back to defaults"""
    import json
    try:
        from web.backend.database import get_db_readonly
        with get_db_readonly() as conn:
            if conn is not None:
                c = conn.cursor()
                c.execute("SELECT value FROM system_settings WHERE key = 'scheduler_config'")
                row = c.fetchone()
            else:
                row = None
        if row:
            saved = json.loads(row[0])
            if isinstance(saved, dict):
                # Merge with defaults (add any new jobs not yet in saved config, sanitize legacy entries)
                config = {}
                for job_id, defaults in DEFAULT_SCHEDULES.items():
                    if job_id in saved:
                        config[job_id] = _sanitize_schedule_entry(job_id, defaults, saved[job_id])
                    else:
                        config[job_id] = defaults.copy()
                return config
    except Exception as e:
        logger.warning(f"Failed to load scheduler config from DB: {e}")
    
    return {k: v.copy() for k, v in DEFAULT_SCHEDULES.items()}

def save_schedule_config(config):
    """Save schedule config to DB settings"""
    import json
    try:
        from web.backend.database import get_db
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            c = conn.cursor()
            c.execute("""
                INSERT INTO system_settings (key, value) VALUES ('scheduler_config', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """, (json.dumps(config, ensure_ascii=False),))
            conn.commit()
        return True
    except Exception as e:
        logger.error(f"Failed to save scheduler config: {e}")
        return False

def _get_scheduler_tz():
    """从系统设置读取时区，返回 pytz timezone 对象，默认 Asia/Shanghai"""
    try:
        import pytz
        from web.backend.api.settings import get_setting_value
        tz_name = get_setting_value("system_timezone", "Asia/Shanghai") or "Asia/Shanghai"
        return pytz.timezone(tz_name)
    except Exception:
        try:
            import pytz
            return pytz.timezone("Asia/Shanghai")
        except Exception:
            return None


def apply_schedule(scheduler=None, tz=None, config_override=None):
    """Apply current schedule config (or validated config_override) to the scheduler."""
    global _scheduler
    if scheduler:
        _scheduler = scheduler
    if not _scheduler:
        return

    if tz is None:
        tz = _get_scheduler_tz()

    config = config_override if config_override is not None else get_schedule_config()

    # Phase 1: Validate and pre-build all triggers before mutating existing jobs.
    prepared: list[tuple[str, object, object | None, dict]] = []
    for job_id, cfg in config.items():
        func = JOB_FUNCTIONS.get(job_id)
        if not func:
            continue
        if job_id in ("valuation_build", "asset_snapshot", "scoring"):
            func = _with_pipeline_lock(func)
        if cfg.get("enabled", True):
            hour = cfg.get("hour")
            minute = cfg.get("minute")
            if (
                not isinstance(hour, int)
                or isinstance(hour, bool)
                or not isinstance(minute, int)
                or isinstance(minute, bool)
                or not (0 <= hour <= 23)
                or not (0 <= minute <= 59)
            ):
                raise ValueError(f"Invalid schedule time for {job_id}: {hour!r}:{minute!r}")
            trigger_kwargs = {"hour": hour, "minute": minute}
            if tz is not None:
                trigger_kwargs["timezone"] = tz
            trigger = CronTrigger(**trigger_kwargs)
            prepared.append((job_id, func, trigger, cfg))
        else:
            prepared.append((job_id, func, None, cfg))

    # Phase 2: Apply validated plan cleanly.
    for job_id, func, trigger, cfg in prepared:
        if trigger is not None:
            _scheduler.add_job(
                func,
                trigger,
                id=job_id,
                name=cfg.get("name", job_id),
                replace_existing=True,
                # 防堆积：机器休眠/任务超时后不补跑过期任务，同类任务不重叠执行
                max_instances=1,
                coalesce=True,
                misfire_grace_time=3600,
            )
            logger.info(f"Scheduled '{cfg.get('name', job_id)}' at {cfg['hour']:02d}:{cfg['minute']:02d} ({tz})")
        else:
            from apscheduler.jobstores.base import JobLookupError
            try:
                _scheduler.remove_job(job_id)
            except JobLookupError:
                pass
            logger.info(f"Skipped '{cfg.get('name', job_id)}' (disabled)")


def start_scheduler():
    global _scheduler
    _load_persisted_last_run()
    tz = _get_scheduler_tz()
    _scheduler = BackgroundScheduler(timezone=tz)
    apply_schedule(_scheduler, tz=tz)

    # 初始化滴灌同步（正式库模式下已由宿主机 data_center_worker 接管，跳过轮巡与进度表写入）
    try:
        from web.backend.services import production_market
        from web.backend.drip_sync import DRIP_STATE, init_drip_sync, run_one_slice
        if production_market.policy().get("canonical_valuation"):
            DRIP_STATE["enabled"] = False
            DRIP_STATE["status"] = "paused"
            logger.info("Drip sync skipped in canonical_valuation mode")
        else:
            init_drip_sync()
            from apscheduler.triggers.interval import IntervalTrigger
            # [P2 fix] 从设置读取调度间隔，默认 8 分钟
            try:
                from web.backend.api.settings import get_setting_value
                interval_min = int(get_setting_value("drip_sync_interval_min", "8"))
                if interval_min < 1:
                    interval_min = 8
            except Exception:
                interval_min = 8
            _scheduler.add_job(
                run_one_slice,
                IntervalTrigger(minutes=interval_min),
                id="drip_sync",
                name="持续补数（切片滴灌）",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
                replace_existing=True,
            )
            logger.info(f"Drip sync job registered (every {interval_min} min)")
    except Exception as e:
        logger.error(f"Failed to init drip sync: {e}")

    _scheduler.start()
    logger.info("Scheduler started")
    return _scheduler
