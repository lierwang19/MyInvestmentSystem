# -*- coding: utf-8 -*-
"""
Market Overview API - 市场概况接口
Provides market data, target position calculation, accounts summary, and stock lookup
"""
from fastapi import APIRouter, HTTPException
from typing import Optional, List, Dict
from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import sys
import threading
from copy import deepcopy
import tushare as ts
import pandas as pd
import logging
from pypinyin import lazy_pinyin, Style

logger = logging.getLogger(__name__)

_TS_DAILY_BASIC_BACKOFF_UNTIL: Optional[datetime] = None
_TS_DAILY_BASIC_LAST_ERROR: Optional[str] = None

# Initialize Tushare with token
# Priority: settings DB > env var (no hardcoded fallback)
def _get_ts_token():
    try:
        from web.backend.api.settings import get_setting_value
        token = get_setting_value('tushare_token', '')
        if token:
            return token
    except Exception:
        pass
    return os.getenv("TUSHARE_TOKEN", "")

def _init_ts():
    """每次调用前动态读取最新 token，无需重启即可生效"""
    token = _get_ts_token()
    if token:
        return True
    logger.warning("Tushare Token 未配置，请在系统设置中设置")
    return False

from web.backend.config import PROJECT_ROOT, MARKET_DB_PATH

_MONTHLY_HISTORY_CACHE_LOCK = threading.Lock()
_MONTHLY_HISTORY_CACHE: dict = {}


def _market_db_stamp() -> tuple:
    stamps = []
    for suffix in ("", "-wal"):
        p = f"{MARKET_DB_PATH}{suffix}"
        try:
            st = os.stat(p)
            stamps.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append((0, 0))
    return tuple(stamps)

from web.backend.database import get_db, get_market_db, get_market_db_rw
from web.backend.api.settings import get_pb_settings
from web.backend.time_utils import sh_now, sh_timestamp_str

router = APIRouter()


def _should_skip_tushare_daily_basic() -> bool:
    global _TS_DAILY_BASIC_BACKOFF_UNTIL
    return bool(_TS_DAILY_BASIC_BACKOFF_UNTIL and sh_now() < _TS_DAILY_BASIC_BACKOFF_UNTIL)


def _remember_tushare_daily_basic_failure(message: str, cooldown_minutes: int = 10) -> None:
    global _TS_DAILY_BASIC_BACKOFF_UNTIL, _TS_DAILY_BASIC_LAST_ERROR
    _TS_DAILY_BASIC_LAST_ERROR = message
    _TS_DAILY_BASIC_BACKOFF_UNTIL = sh_now() + timedelta(minutes=cooldown_minutes)


def _get_tushare_failure_cooldown_minutes(message: str) -> int:
    text = (message or "").lower()
    # 权限不足通常是稳定配置问题，不是瞬时抖动，冷却时间要明显长于普通失败。
    if ("没有接口访问权限" in message) or ("permission" in text and "denied" in text):
        return 24 * 60
    return 10


def _clear_tushare_daily_basic_failure() -> None:
    global _TS_DAILY_BASIC_BACKOFF_UNTIL, _TS_DAILY_BASIC_LAST_ERROR
    _TS_DAILY_BASIC_BACKOFF_UNTIL = None
    _TS_DAILY_BASIC_LAST_ERROR = None

# --- Global Stock Cache ---
STOCK_CACHE = {
    "list": [],           # List of {ts_code, name, industry}
    "map": {},            # ts_code -> info
    "map_no_suffix": {}   # 000001 -> info
}
_STOCK_CACHE_MTIME_NS: Optional[int] = None
_STOCK_CACHE_SYNC_VERSION: Optional[str] = None
_STOCK_CACHE_PATH: Optional[str] = None


def _resolve_industry_pointer_csv(parsed: dict, root_dir: str) -> Optional[str]:
    """Resolve active industry CSV from pointer dict across host and container paths."""
    root = Path(root_dir).resolve()
    data_root = (root / "data").resolve()
    releases_root = (data_root / "industry_releases").resolve()

    csv_rel = parsed.get("csv_rel")
    if isinstance(csv_rel, str) and csv_rel and ".." not in Path(csv_rel).parts:
        rel_candidate = (data_root / csv_rel).resolve()
        if rel_candidate.is_relative_to(data_root) and rel_candidate.is_file():
            return str(rel_candidate)

    csv_path = parsed.get("csv_path")
    if isinstance(csv_path, str) and csv_path:
        if os.path.isfile(csv_path):
            return csv_path
        norm = csv_path.replace("\\", "/")
        marker = "/data/industry_releases/"
        idx = norm.find(marker)
        tail = norm[idx + len(marker):] if idx >= 0 else (
            norm[len("data/industry_releases/"):] if norm.startswith("data/industry_releases/") else ""
        )
        if tail and ".." not in Path(tail).parts:
            remapped = (releases_root / tail).resolve()
            if remapped.is_relative_to(releases_root) and remapped.is_file():
                return str(remapped)
        return csv_path
    return None


def _read_industry_sync_pointer() -> tuple[Optional[str], Optional[str]]:
    """Return (version_str, immutable_release_csv_path) from system_settings.industry_sync_version."""
    try:
        from web.backend.database import get_db_readonly
        with get_db_readonly() as conn:
            if conn is None:
                return None, None
            row = conn.execute(
                "SELECT value FROM system_settings WHERE key = 'industry_sync_version'"
            ).fetchone()
            if not row or not row[0]:
                return None, None
            raw = str(row[0])
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    ver = str(parsed.get("version") or raw)
                    return ver, _resolve_industry_pointer_csv(parsed, PROJECT_ROOT)
            except ValueError:
                pass
            return raw, None
    except Exception:
        return None, None


def resolve_committed_industry_csv(default_csv: str) -> str:
    """Return the committed immutable industry CSV path from industry_sync_version, falling back to default_csv."""
    _, release_csv = _read_industry_sync_pointer()
    if release_csv and os.path.isfile(release_csv):
        return release_csv
    return default_csv


def _read_industry_sync_version() -> Optional[str]:
    ver, _ = _read_industry_sync_pointer()
    return ver


def load_stock_cache():
    """Load stock list from committed immutable industry release CSV (fallback to root CSV)."""
    global _STOCK_CACHE_MTIME_NS, _STOCK_CACHE_SYNC_VERSION, _STOCK_CACHE_PATH
    sync_ver, release_csv = _read_industry_sync_pointer()
    csv_path = release_csv if (release_csv and os.path.isfile(release_csv)) else os.path.join(PROJECT_ROOT, "stock_industry_base.csv")

    if not os.path.exists(csv_path):
        logger.warning(f"Warning: {csv_path} not found. Stock lookup will rely on Tushare.")
        return

    try:
        # Read CSV with str dtype to preserve leading zeros
        df = pd.read_csv(csv_path, dtype=str)

        # Ensure columns exist
        if 'ts_code' not in df.columns or 'name' not in df.columns:
            logger.error("Error: CSV missing required columns (ts_code, name)")
            return

        # Fill NaN
        df = df.fillna('')

        # Build fresh containers first so delisted stocks don't leave stale keys behind
        new_list = df.to_dict('records')
        new_map = {}
        new_no_suffix = {}

        for record in new_list:
            ts_code = record['ts_code']
            new_map[ts_code] = record

            code_no_suffix = ts_code.split('.')[0]
            new_no_suffix[code_no_suffix] = record

            try:
                record['_initials'] = ''.join(lazy_pinyin(record['name'], style=Style.FIRST_LETTER)).lower()
            except Exception:
                record['_initials'] = ''

        STOCK_CACHE['list'] = new_list
        STOCK_CACHE['map'] = new_map
        STOCK_CACHE['map_no_suffix'] = new_no_suffix
        try:
            _STOCK_CACHE_MTIME_NS = os.stat(csv_path).st_mtime_ns
        except OSError:
            _STOCK_CACHE_MTIME_NS = None
        _STOCK_CACHE_SYNC_VERSION = sync_ver
        _STOCK_CACHE_PATH = csv_path

        logger.info(f"Loaded {len(STOCK_CACHE['list'])} stocks into cache ({csv_path})")

    except Exception as e:
        logger.error(f"Error loading stock cache: {e}")


def ensure_stock_cache_fresh():
    """Reload STOCK_CACHE when committed industry_sync_version or the active CSV file changes."""
    current_version, release_csv = _read_industry_sync_pointer()
    if current_version and current_version != _STOCK_CACHE_SYNC_VERSION:
        load_stock_cache()
        return
    active_path = release_csv if (release_csv and os.path.isfile(release_csv)) else os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    if _STOCK_CACHE_PATH and active_path != _STOCK_CACHE_PATH:
        load_stock_cache()
        return
    if _STOCK_CACHE_MTIME_NS is None:
        return
    try:
        mtime_ns = os.stat(active_path).st_mtime_ns
    except OSError:
        return
    if mtime_ns != _STOCK_CACHE_MTIME_NS:
        load_stock_cache()


# Load cache immediately
load_stock_cache()

# --- Target Position Calculation ---

def _extract_target_position_params(settings: Optional[dict] = None) -> tuple[float, float, float, float]:
    """统一提取目标仓位计算与公式展示共用的未舍入参数与跨度。"""
    cfg = settings if isinstance(settings, dict) else get_pb_settings()
    pb_bottom = float(cfg["pb_bottom"])
    pb_average = float(cfg["pb_average"])
    max_position = max(0.0, float(cfg["max_position"]))
    raw_span = pb_average - pb_bottom
    return pb_bottom, pb_average, max_position, raw_span


def _fmt_exact_decimal(val: "Decimal") -> str:
    """将 Decimal 格式化为无科学计数法精度截断的十进制字符串，确保公式可精确复算。"""
    s = format(val.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def get_target_position_formula_meta(settings: Optional[dict] = None) -> dict:
    """Return active formula text, numeric parameters, and source from system_settings.

    与 calculate_target_position() 共用同一组未舍入参数和分支判定，并显式表达上下限裁剪。
    """
    from decimal import Decimal
    pb_bottom, pb_average, max_position, raw_span = _extract_target_position_params(settings)
    dec_avg = Decimal(str(pb_average))
    dec_bot = Decimal(str(pb_bottom))
    dec_span = dec_avg - dec_bot
    dec_max_pct = Decimal(str(max_position)) * Decimal("100")
    pb_span_val = float(dec_span)
    max_position_pct = float(dec_max_pct)
    avg_s = _fmt_exact_decimal(dec_avg)
    span_s = _fmt_exact_decimal(dec_span)
    max_pct_s = _fmt_exact_decimal(dec_max_pct)
    if dec_span > 0:
        formula = f"clamp(({avg_s} - PB) / {span_s} * {max_pct_s}%, 0%, {max_pct_s}%)"
    else:
        formula = f"PB < {avg_s} ? {max_pct_s}% : 0%"
    return {
        "formula": formula,
        "formula_params": {
            "pb_bottom": pb_bottom,
            "pb_average": pb_average,
            "pb_span": pb_span_val,
            "max_position": max_position,
            "max_position_pct": max_position_pct,
        },
        "params_source": "system_settings",
    }


def calculate_target_position(pb: float, settings: Optional[dict] = None) -> float:
    """
    Calculate target position based on market PB.
    Uses dynamic settings from database.
    Formula: clamp((pb_average - PB) / (pb_average - pb_bottom) * max_position, 0, max_position)
    Uses Decimal arithmetic so tiny spans match the exposed formula down to full IEEE digits.
    """
    from decimal import Decimal, localcontext
    if pb is None or isinstance(pb, bool):
        return 0.0
    try:
        pb_f = float(pb)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    if not math.isfinite(pb_f):
        return 0.0

    pb_bottom, pb_average, max_position, _ = _extract_target_position_params(settings)
    d_bot = Decimal(str(pb_bottom))
    d_avg = Decimal(str(pb_average))
    d_max = Decimal(str(max_position))
    d_pb = Decimal(str(pb_f))
    d_span = d_avg - d_bot

    if d_pb >= d_avg:
        return 0.0
    if d_span <= 0 or d_pb <= d_bot:
        return round(float(d_max), 4)

    with localcontext() as ctx:
        ctx.prec = 64
        d_pos = (d_avg - d_pb) / d_span * d_max
    pos_f = float(d_pos)
    return round(max(0.0, min(float(d_max), pos_f)), 4)

# --- Market Data APIs ---

def _get_current_from_market_db() -> Optional[dict]:
    """Fallback: read latest market PB from local market_monthly table."""
    try:
        with get_market_db() as conn:
            if not conn:
                return None
            c = conn.cursor()
            c.execute(
                "SELECT year_month, pb_close, trade_date, total_mv_high "
                "FROM market_monthly ORDER BY year_month DESC LIMIT 1"
            )
            row = c.fetchone()
            if not row:
                return None
            pb = float(row[1]) if row[1] else 0
            trade_date = row[2] or row[0]
            if pb <= 0:
                return None
            target_position = calculate_target_position(pb)
            return {
                "trade_date": trade_date,
                "pb": round(pb, 3),
                "target_position": target_position,
                "target_position_pct": f"{target_position * 100:.1f}%",
                "source": "local_db"
            }
    except Exception as e:
        logger.warning(f"market.db fallback failed: {e}")
        return None


def _get_current_aggregate():
    """Read the newest attempt, never silently fall back to a different PB method."""
    import json
    with get_market_db() as conn:
        if conn is None:return None
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_aggregate_run'").fetchone()
        if not exists:return None
        row=conn.execute('''SELECT r.payload FROM market_aggregate_current c JOIN market_aggregate_run r ON r.id=c.run_id
                            ORDER BY c.trade_date DESC LIMIT 1''').fetchone()
        if not row:return None
        result=json.loads(row[0])
        latest=conn.execute('SELECT MAX(trade_date) FROM market_raw_daily').fetchone()[0]
        from scripts.etl.market_aggregate import receipt_fingerprint,publication_fingerprint
        receipts={k:json.loads(v) for k,v in conn.execute("SELECT key,value FROM market_metadata WHERE key IN ('financial_receipt','corporate_actions_receipt','capital_receipt')")}
        from web.backend.services import production_market
        try:expected_day=production_market.as_of_day()
        except ValueError:expected_day=None
        result['expected_trade_date']=expected_day
        result['stale']=(latest!=result['trade_date'] or receipt_fingerprint(receipts)!=receipt_fingerprint(result.get('receipts',{}))
                         or result.get('publication_signature')!=publication_fingerprint(conn,result['trade_date'])
                         or expected_day is None or result['trade_date']<expected_day)
        # A missing ex-bank ratio (e.g. one new listing without an industry) must
        # not lock the exact whole-market PB; only that value itself or staleness can.
        usable=result['pb'] is not None and not result['stale']
        result['signal_usable']=usable
        target=calculate_target_position(result['pb']) if usable else None
        result.update(target_position=target,target_position_pct=f'{target*100:.1f}%' if target is not None else None)
        # CSI-index comparison mirrors the main signal gate but never drives it.
        csindex=result.get('csindex')
        if isinstance(csindex,dict):
            cs_target=calculate_target_position(csindex['pb']) if usable and csindex.get('pb') is not None else None
            csindex.update(target_position=cs_target,target_position_pct=f'{cs_target*100:.1f}%' if cs_target is not None else None)
        if result['stale']:result['warnings']=result['warnings']+['整体PB尚未跟上最新已入库输入，暂不生成仓位建议']
        return result


@router.get('/market/aggregate/history')
def get_aggregate_history(limit: int = 260):
    import json
    if not 1<=limit<=2000:raise HTTPException(422,'limit须为1至2000')
    with get_market_db() as conn:
        if conn is None:return {'status':'success','data':[]}
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_aggregate_run'").fetchone():
            return {'status':'success','data':[]}
        rows=conn.execute('''SELECT r.payload FROM market_aggregate_current c JOIN market_aggregate_run r ON r.id=c.run_id
            ORDER BY c.trade_date DESC LIMIT ?''',(limit,)).fetchall()
        return {'status':'success','data':[json.loads(r[0]) for r in reversed(rows)]}


@router.get("/market/current")
def get_current_market():
    """Get latest A-share market data. Tries Tushare first, falls back to market.db."""
    from web.backend.services import production_market
    if production_market.policy().get('canonical_database'):
        result = _get_current_aggregate()
        if result is None:
            raise HTTPException(503, '正式市场库尚无可用的全市场估值，请先完成数据入库')
        return {'status':'success','data':result}
    tushare_error = _TS_DAILY_BASIC_LAST_ERROR
    try:
        if not _init_ts():
            raise ValueError("Tushare Token 未配置")
        if _should_skip_tushare_daily_basic():
            raise ValueError(f"Tushare daily_basic 暂时跳过，最近错误：{_TS_DAILY_BASIC_LAST_ERROR or 'unknown'}")
        pro = ts.pro_api(token=_get_ts_token())

        # Try recent trading days (markets may be closed)
        for days_back in range(0, 10):
            trade_date = (sh_now() - timedelta(days=days_back)).strftime("%Y%m%d")
            df = pro.daily_basic(
                trade_date=trade_date,
                fields='ts_code,total_mv,pb'
            )
            if df is not None and not df.empty:
                break
        else:
            raise ValueError("No recent trading data from Tushare")

        # Filter A-shares only: SH (60xxxx, 68xxxx) + SZ (00xxxx, 30xxxx)
        # Exclude: B-shares (2xxxxx.SH, 9xxxxx.SZ), Beijing (xxxxx.BJ)
        a_shares = df[
            (df['ts_code'].str.endswith('.SH') | df['ts_code'].str.endswith('.SZ')) &
            ~df['ts_code'].str.startswith('2') &
            ~df['ts_code'].str.startswith('9')
        ].copy()

        a_shares['total_mv'] = pd.to_numeric(a_shares['total_mv'], errors='coerce').fillna(0)
        a_shares['pb'] = pd.to_numeric(a_shares['pb'], errors='coerce').fillna(0)

        # daily_basic total_mv unit is 万元
        total_mv_wanyuan = a_shares['total_mv'].sum()
        total_mv_wanyi = total_mv_wanyuan / 1e8  # 万元 -> 万亿

        # Net assets per stock = total_mv / pb (where pb > 0)
        valid = a_shares[a_shares['pb'] > 0].copy()
        valid['net_assets'] = valid['total_mv'] / valid['pb']
        total_net_wanyuan = valid['net_assets'].sum()
        total_net_wanyi = total_net_wanyuan / 1e8

        combined_pb = total_mv_wanyi / total_net_wanyi if total_net_wanyi > 0 else 0
        target_position = calculate_target_position(combined_pb)
        _clear_tushare_daily_basic_failure()

        # Split by exchange
        sh = a_shares[a_shares['ts_code'].str.endswith('.SH')]
        sz = a_shares[a_shares['ts_code'].str.endswith('.SZ')]

        return {
            "status": "success",
            "data": {
                "trade_date": trade_date,
                "total_mv": round(total_mv_wanyi, 2),
                "net_assets": round(total_net_wanyi, 2),
                "pb": round(combined_pb, 3),
                "target_position": target_position,
                "target_position_pct": f"{target_position * 100:.1f}%",
                "sh_mv": round(sh['total_mv'].sum() / 1e8, 2),
                "sz_mv": round(sz['total_mv'].sum() / 1e8, 2),
                "stock_count": len(a_shares)
            }
        }

    except Exception as e:
        tushare_error = str(e)
        if "daily_basic 暂时跳过" not in tushare_error:
            _remember_tushare_daily_basic_failure(
                tushare_error,
                cooldown_minutes=_get_tushare_failure_cooldown_minutes(tushare_error),
            )
        logger.warning(f"Tushare daily_basic failed, falling back to market.db: {e}")

    # Fallback: read from local market.db
    fallback = _get_current_from_market_db()
    if fallback:
        return {"status": "success", "data": fallback}

    return {"status": "error", "message": f"行情数据暂不可用（{tushare_error}）"}

def _aggregate_daily_to_monthly(conn) -> list[dict]:
    """Aggregate valid canonical daily aggregate runs into monthly points (CSI official caliber)."""
    try:
        rows = conn.execute(
            """
            SELECT r.trade_date, r.status, r.payload
            FROM market_aggregate_current c
            JOIN market_aggregate_run r ON r.id = c.run_id
            ORDER BY r.trade_date ASC
            """
        ).fetchall()
    except Exception:
        return []

    parsed: list[tuple[str, dict]] = []
    latest_method: Optional[str] = None
    for row in rows:
        if row["status"] == "blocked":
            continue
        try:
            payload = json.loads(row["payload"])
        except Exception:
            continue
        if not isinstance(payload, dict) or payload.get("pb") is None:
            continue
        if payload.get("signal_usable") is False:
            continue
        method = payload.get("method")
        parsed.append((str(row["trade_date"]), payload))
        if method:
            latest_method = method

    if not parsed:
        return []

    buckets: dict[str, list[tuple[str, dict]]] = {}
    for trade_date, payload in parsed:
        if latest_method and payload.get("method") != latest_method:
            continue
        ym = trade_date[:7]
        buckets.setdefault(ym, []).append((trade_date, payload))

    monthly: list[dict] = []
    for ym in sorted(buckets.keys()):
        items = buckets[ym]
        mvs: list[float] = []
        pbs: list[float] = []
        latest_eq: Optional[float] = None
        latest_pb: Optional[float] = None
        for _, payload in items:
            # 优先取中证官方口径字段，缺失再回退 all_market
            csi = payload.get("csindex") or {}
            am = csi.get("all_market") or payload.get("all_market") or {}
            pb_raw = csi.get("pb") if csi.get("pb") is not None else payload.get("pb")
            try:
                mv = float(am.get("market_value")) / 1e12
                mvs.append(mv)
            except (TypeError, ValueError):
                pass
            try:
                pb = float(pb_raw)
                pbs.append(pb)
                latest_pb = pb
            except (TypeError, ValueError):
                pass
            try:
                latest_eq = float(am.get("parent_equity")) / 1e12
            except (TypeError, ValueError):
                pass
        if not mvs or not pbs:
            continue
        monthly.append({
            "year_month": ym,
            "total_mv_high": round(max(mvs), 2),
            "total_mv_low": round(min(mvs), 2),
            "pb_high": round(max(pbs), 4),
            "pb_low": round(min(pbs), 4),
            "pb_close": round(latest_pb if latest_pb is not None else pbs[-1], 4),
            "net_assets": round(latest_eq, 2) if latest_eq is not None else None,
            "caliber": "csindex_official",
            "trade_days": len(items),
        })
    return monthly


def _load_csindex_official_monthly(conn) -> dict[str, dict]:
    """Aggregate csindex_official_pb (official website daily PB) into monthly high/low/close."""
    try:
        rows = conn.execute(
            """
            SELECT substr(trade_date, 1, 7) AS ym,
                   MAX(pb) AS pb_high,
                   MIN(pb) AS pb_low,
                   COUNT(*) AS trade_days
            FROM csindex_official_pb
            WHERE pb IS NOT NULL
            GROUP BY ym
            ORDER BY ym ASC
            """
        ).fetchall()
        close_rows = conn.execute(
            """
            SELECT substr(trade_date, 1, 7) AS ym, pb
            FROM csindex_official_pb c1
            WHERE pb IS NOT NULL
              AND trade_date = (
                  SELECT MAX(c2.trade_date)
                  FROM csindex_official_pb c2
                  WHERE substr(c2.trade_date, 1, 7) = substr(c1.trade_date, 1, 7)
                    AND c2.pb IS NOT NULL
              )
            """
        ).fetchall()
    except Exception:
        return {}

    close_map = {str(r["ym"]): float(r["pb"]) for r in close_rows}
    out: dict[str, dict] = {}
    for r in rows:
        ym = str(r["ym"])
        out[ym] = {
            "pb_high": round(float(r["pb_high"]), 4),
            "pb_low": round(float(r["pb_low"]), 4),
            "pb_close": round(close_map.get(ym, float(r["pb_low"])), 4),
            "trade_days": int(r["trade_days"]),
        }
    return out


def _load_csindex_backfill_monthly(conn) -> list[dict]:
    """Load local TDX historical CSI-caliber monthly series (2003-10 onwards)."""
    try:
        rows = conn.execute(
            """
            SELECT year_month, total_mv_high, total_mv_low, pb_high, pb_low, pb_close, net_assets
            FROM csindex_history_monthly
            WHERE year_month >= '2003-11'
            ORDER BY year_month ASC
            """
        ).fetchall()
    except Exception:
        return []
    return [
        {
            "year_month": str(r["year_month"]),
            "total_mv_high": r["total_mv_high"],
            "total_mv_low": r["total_mv_low"],
            "pb_high": r["pb_high"],
            "pb_low": r["pb_low"],
            "pb_close": r["pb_close"],
            "net_assets": r["net_assets"],
            "caliber": "csindex_backfill",
        }
        for r in rows
    ]


@router.get("/market/monthly")
def get_monthly_history(years: int = 0):
    """Get monthly market history in unified CSI official caliber.

    - 2003-10..2013-12: local TDX backfill under CSI V1.1 caliber
    - 2014-01..present: official CSI website PB paired with local CSI-caliber market value & equity
    - Fallback to legacy market_monthly only if csindex_history_monthly is unavailable
    """
    start_month = (sh_now() - timedelta(days=years * 365)).strftime("%Y-%m") if (years and years > 0) else ""
    cache_stamp = (_market_db_stamp(), years, start_month)
    with _MONTHLY_HISTORY_CACHE_LOCK:
        cached = _MONTHLY_HISTORY_CACHE.get(cache_stamp)
        if cached is not None:
            return deepcopy(cached)

    with get_market_db() as conn:
        if not conn:
            return {"status": "error", "message": "market.db not found"}

        backfill = _load_csindex_backfill_monthly(conn)
        official_pb = _load_csindex_official_monthly(conn)
        daily_monthly = _aggregate_daily_to_monthly(conn)

        legacy_rows = []
        if not backfill:
            legacy_rows = conn.execute(
                "SELECT * FROM market_monthly ORDER BY year_month ASC"
            ).fetchall()

    data: list[dict] = []
    caliber_split_month: Optional[str] = None

    if backfill:
        max_backfill_month = ""
        for item in backfill:
            ym = item["year_month"]
            if ym > max_backfill_month:
                max_backfill_month = ym
            if ym in official_pb:
                if caliber_split_month is None:
                    caliber_split_month = ym
                item = {
                    **item,
                    "pb_high": official_pb[ym]["pb_high"],
                    "pb_low": official_pb[ym]["pb_low"],
                    "pb_close": official_pb[ym]["pb_close"],
                    "caliber": "csindex_official",
                }
            data.append(item)

        for item in daily_monthly:
            ym = item["year_month"]
            if not max_backfill_month or ym > max_backfill_month:
                if ym in official_pb:
                    item = {
                        **item,
                        "pb_high": official_pb[ym]["pb_high"],
                        "pb_low": official_pb[ym]["pb_low"],
                        "pb_close": official_pb[ym]["pb_close"],
                        "caliber": "csindex_official",
                    }
                if caliber_split_month is None:
                    caliber_split_month = ym
                data.append(item)
    else:
        legacy_max_month = ""
        for row in legacy_rows:
            ym = row["year_month"]
            if ym > legacy_max_month:
                legacy_max_month = ym
            data.append({
                "year_month": ym,
                "total_mv_high": row["total_mv_high"],
                "total_mv_low": row["total_mv_low"],
                "pb_high": row["pb_high"],
                "pb_low": row["pb_low"],
                "pb_close": row["pb_close"],
                "net_assets": row["net_assets"],
                "caliber": "legacy_monthly",
            })
        for item in daily_monthly:
            if not legacy_max_month or item["year_month"] > legacy_max_month:
                if caliber_split_month is None:
                    caliber_split_month = item["year_month"]
                data.append(item)

    if start_month:
        data = [item for item in data if item["year_month"] >= start_month]

    result = {
        "status": "success",
        "data": data,
        "count": len(data),
        "caliber_split_month": caliber_split_month,
    }
    with _MONTHLY_HISTORY_CACHE_LOCK:
        if len(_MONTHLY_HISTORY_CACHE) > 16:
            _MONTHLY_HISTORY_CACHE.clear()
        _MONTHLY_HISTORY_CACHE[cache_stamp] = deepcopy(result)
    return result

@router.post("/market/sync")
def sync_market_data(start_date: Optional[str] = None):
    """Sync market monthly data from Tushare (SH + SZ combined)"""
    from web.backend.services import production_market
    if production_market.policy().get('canonical_database'):
        raise HTTPException(409,'每日整体PB由数据中心入库后自动计算；旧月度口径不再从此入口同步')
    from web.backend.api.market_kline import _ensure_market_monthly
    _ensure_market_monthly()
    try:
        _init_ts()
        pro = ts.pro_api(token=_get_ts_token())

        # Default: last 6 years
        if not start_date:
            start_date = (sh_now() - timedelta(days=6*365)).strftime("%Y%m%d")
        end_date = sh_now().strftime("%Y%m%d")
        
        # Fetch Shanghai Index (000001.SH)
        sh_df = pro.index_dailybasic(
            ts_code='000001.SH',
            start_date=start_date,
            end_date=end_date,
            fields='trade_date,total_mv,pb'
        )
        
        # Fetch Shenzhen Component (399001.SZ)
        sz_df = pro.index_dailybasic(
            ts_code='399001.SZ',
            start_date=start_date,
            end_date=end_date,
            fields='trade_date,total_mv,pb'
        )
        
        if sh_df.empty or sz_df.empty:
            return {"status": "error", "message": "Failed to fetch market data from Tushare"}
        
        # Merge SH + SZ by trade_date
        sh_df = sh_df.rename(columns={'total_mv': 'sh_mv', 'pb': 'sh_pb'})
        sz_df = sz_df.rename(columns={'total_mv': 'sz_mv', 'pb': 'sz_pb'})
        
        merged = pd.merge(sh_df, sz_df, on='trade_date', how='inner')
        
        # Calculate combined values
        merged['total_mv'] = merged['sh_mv'] + merged['sz_mv']
        merged['sh_net'] = merged['sh_mv'] / merged['sh_pb']
        merged['sz_net'] = merged['sz_mv'] / merged['sz_pb']
        merged['total_net'] = merged['sh_net'] + merged['sz_net']
        merged['combined_pb'] = merged['total_mv'] / merged['total_net']
        
        # Add year_month column
        merged['year_month'] = merged['trade_date'].str[:4] + '-' + merged['trade_date'].str[4:6]
        
        # Aggregate by month
        monthly = merged.groupby('year_month').agg({
            'total_mv': ['max', 'min', 'last'],
            'combined_pb': ['max', 'min', 'last'],
            'total_net': 'last',
            'trade_date': 'max'  # Last trading day of month
        }).reset_index()
        
        # Flatten column names
        monthly.columns = ['year_month', 'mv_high', 'mv_low', 'mv_close', 
                          'pb_high', 'pb_low', 'pb_close', 'net_assets', 'trade_date']
        
        # Insert into database (market.db)
        with get_market_db_rw() as conn:
            if not conn:
                return {"status": "error", "message": "market.db not found"}
            c = conn.cursor()
            
            inserted = 0
            updated = 0
            
            for _, row in monthly.iterrows():
                try:
                    updated_at = sh_timestamp_str()
                    c.execute('''
                        INSERT INTO market_monthly 
                        (year_month, total_mv_high, total_mv_low, pb_high, pb_low, pb_close, net_assets, trade_date, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(year_month) DO UPDATE SET
                            total_mv_high = excluded.total_mv_high,
                            total_mv_low = excluded.total_mv_low,
                            pb_high = excluded.pb_high,
                            pb_low = excluded.pb_low,
                            pb_close = excluded.pb_close,
                            net_assets = excluded.net_assets,
                            trade_date = excluded.trade_date,
                            updated_at = ?
                    ''', (
                        row['year_month'],
                        round(row['mv_high'] / 1e12, 2),
                        round(row['mv_low'] / 1e12, 2),
                        round(row['pb_high'], 3),
                        round(row['pb_low'], 3),
                        round(row['pb_close'], 3),
                        round(row['net_assets'] / 1e12, 2),
                        row['trade_date'],
                        updated_at,
                        updated_at,
                    ))
                    inserted += 1
                except Exception as e:
                    logger.error(f"Error inserting {row['year_month']}: {e}")
            
            conn.commit()
        
        return {
            "status": "success",
            "message": f"Synced {inserted} months of market data",
            "months": inserted
        }
        
    except Exception as e:
        import traceback
        return {"status": "error", "message": str(e), "trace": traceback.format_exc()}

# --- Accounts Summary API ---

@router.get("/market/accounts-summary")
def get_accounts_summary():
    """Get summary of all accounts with market value"""
    with get_db() as conn:
        c = conn.cursor()
        
        c.execute('''
            SELECT id, name, broker_id, cash_balance
            FROM accounts
        ''')
        
        accounts = c.fetchall()
    
    if not accounts:
        return {
            "status": "success",
            "data": {
                "account_count": 0,
                "total_market_value": 0,
                "total_cash": 0,
                "total_assets": 0,
                "position_ratio": 0
            }
        }
    
    total_mv = 0.0
    total_cash = 0

    # 一次性批量计算各账户持仓市值（口径与 analyze_holdings 的 DB 路径一致：
    # 最新收盘价 × 数量 × to_cny_factor），不再逐账户跑重型打分链路。
    try:
        from web.backend.api.accounts_db import _calc_holdings_market_values
        mv_map = _calc_holdings_market_values([acc["id"] for acc in accounts])
    except Exception as e:
        logger.error(f"Error computing holdings market values: {e}")
        mv_map = {}

    for acc in accounts:
        total_cash += acc["cash_balance"] or 0
        total_mv += mv_map.get(acc["id"], 0.0)

    total_assets = total_mv + total_cash
    position_ratio = (total_mv / total_assets * 100) if total_assets > 0 else 0
    
    return {
        "status": "success",
        "data": {
            "account_count": len(accounts),
            "total_market_value": round(total_mv, 2),
            "total_cash": round(total_cash, 2),
            "total_assets": round(total_assets, 2),
            "position_ratio": round(position_ratio, 2),
            "accounts": [{"id": a["id"], "name": a["name"], "cash": a["cash_balance"] or 0} for a in accounts]
        }
    }

@router.get("/market/target-position")
def get_target_position():
    """Get current market PB and target position with live formula parameters and source."""
    result = get_current_market()

    if result.get("status") != "success":
        return result

    data = result["data"]
    settings = get_pb_settings()
    formula_meta = get_target_position_formula_meta(settings)
    pb_val = data.get("pb")
    signal_usable = data.get("signal_usable")
    if signal_usable is False or data.get("target_position") is None:
        target_pos = None
        target_pos_pct = None
    elif pb_val is not None:
        target_pos = calculate_target_position(pb_val, settings=settings)
        target_pos_pct = f"{target_pos * 100:.1f}%"
    else:
        target_pos = data.get("target_position")
        target_pos_pct = data.get("target_position_pct")

    return {
        "status": "success",
        "data": {
            "pb": pb_val,
            "target_position": target_pos,
            "target_position_pct": target_pos_pct,
            "formula": formula_meta["formula"],
            "formula_params": formula_meta["formula_params"],
            "params_source": formula_meta["params_source"],
        }
    }

# --- Stock Info & Search API ---

@router.get("/market/search")
def search_stocks(q: str):
    """Search stocks by code or name (local cache + hk_stocks table)"""
    ensure_stock_cache_fresh()
    q = q.strip().upper()
    if not q:
        return {"status": "success", "data": []}

    results = []
    q_lower = q.lower()

    # A-share search from STOCK_CACHE
    for stock in STOCK_CACHE['list']:
        if (q in stock['ts_code'] or q in stock['name']
                or q_lower in stock.get('_initials', '')):
            results.append({
                "ts_code": stock['ts_code'],
                "name": stock['name'],
                "industry": stock.get('industry', ''),
                "value": stock['ts_code'],
                "label": f"{stock['ts_code']} {stock['name']}",
            })
            if len(results) >= 20:
                break

    # HK stock search from hk_stocks table (append up to 10 results)
    if len(results) < 20:
        try:
            from web.backend.database import get_reference_db
            pattern = f"%{q}%"
            with get_reference_db() as conn:
                c = conn.cursor()
                c.execute(
                    "SELECT ts_code, name FROM hk_stocks "
                    "WHERE ts_code LIKE ? OR name LIKE ? ORDER BY ts_code LIMIT ?",
                    (pattern, pattern, 20 - len(results)),
                )
                for row in c.fetchall():
                    results.append({
                        "ts_code": row["ts_code"],
                        "name": row["name"] or "",
                        "industry": "港股",
                        "value": row["ts_code"],
                        "label": f"{row['ts_code']} {row['name'] or ''}",
                    })
        except Exception as e:
            logger.warning(f"search_stocks HK fallback failed: {e}")

    return {"status": "success", "data": results}

@router.get("/stocks/info/{ts_code}")
def get_stock_info(ts_code: str):
    """Get stock basic info and current price (Cache + Tushare)"""
    try:
        ensure_stock_cache_fresh()
        raw_code = ts_code
        ts_code = ts_code.upper().strip()
        logger.debug(f"get_stock_info received '{raw_code}' -> '{ts_code}' (len={len(ts_code)})")
        
        # Check if cache is loaded
        if not STOCK_CACHE['map']:
            logger.debug("Cache is empty!")

        # 1. Look up in local cache
        name = ""
        industry = ""
        cached_info = STOCK_CACHE['map'].get(ts_code)
        
        if cached_info:
            logger.debug(f"Found {ts_code} in cache")
        else:
            logger.debug(f"{ts_code} NOT found in cache map keys (sample: {list(STOCK_CACHE['map'].keys())[:5]})")
        
        # If not found, try no suffix (e.g. 600519)
        if not cached_info and '.' not in ts_code:
            cached_info = STOCK_CACHE['map_no_suffix'].get(ts_code)
            if cached_info:
                logger.debug(f"Found {ts_code} in no-suffix map -> {cached_info['ts_code']}")
                ts_code = cached_info['ts_code'] # Use full code
        
        if cached_info:
            name = cached_info['name']
            industry = cached_info.get('industry', '')
            # If we found in cache, we trust it exists.
        else:
            # Fallback to Tushare if not in cache (e.g. new stock not in CSV)
             # Get stock basic info - 按 ts_code 精确查询，避免每次拉全市场 5000+ 行
            _init_ts()
            pro = ts.pro_api(token=_get_ts_token())
            df_basic = pro.stock_basic(exchange='', list_status='L', ts_code=ts_code, fields='ts_code,name,industry')
            stock_row = df_basic[df_basic['ts_code'] == ts_code]

            if stock_row.empty:
                 # Try adding suffix if missing
                if '.' not in ts_code:
                    if ts_code.startswith('6'): suffix = '.SH'
                    elif ts_code.startswith('0') or ts_code.startswith('3'): suffix = '.SZ'
                    elif ts_code.startswith('4') or ts_code.startswith('8'): suffix = '.BJ'
                    else: suffix = ''

                    if suffix:
                        ts_code_suffix = ts_code + suffix
                        df_basic = pro.stock_basic(
                            exchange='', list_status='L', ts_code=ts_code_suffix,
                            fields='ts_code,name,industry')
                        stock_row = df_basic[df_basic['ts_code'] == ts_code_suffix]
                        if not stock_row.empty:
                            ts_code = ts_code_suffix
            
            if not stock_row.empty:
                 name = stock_row.iloc[0]['name']
                 industry = stock_row.iloc[0]['industry']
            else:
                # 第三层 fallback：实时行情（覆盖可转债等 tushare 不收录的品种）
                try:
                    from web.backend.services.quote_manager import quote_manager
                    qt = quote_manager.fetch([ts_code])
                    q = (qt or {}).get(ts_code)
                    if q and q.get("price", 0) > 0:
                        name = q.get("name") or ts_code
                        industry = ""
                        return {"status": "success", "data": {"ts_code": ts_code, "name": name, "industry": industry, "price": q["price"]}}
                except Exception as _qe:
                    logger.warning(f"quote fallback for {ts_code} failed: {_qe}")
                return {"status": "error", "message": "Stock not found"}

        # 2. 现价：本地行情库 + 实时行情服务优先（与持仓页口径一致），
        #    两者都拿不到价且配置了 Tushare Token 时才回退 pro.daily。
        price = 0.0
        fallback: dict = {}
        try:
            with get_market_db() as mconn:
                if mconn is not None:
                    row = mconn.execute(
                        "SELECT close FROM daily_price WHERE ts_code = ? ORDER BY trade_date DESC LIMIT 1",
                        (ts_code,),
                    ).fetchone()
                    if row and row["close"]:
                        fallback[ts_code] = float(row["close"])
        except Exception as e:
            logger.warning(f"local daily_price lookup failed for {ts_code}: {e}")

        try:
            from web.backend.services.holding_prices import display_prices
            price = float(display_prices([ts_code], fallback).get(ts_code) or 0.0)
        except Exception as e:
            logger.warning(f"display_prices unavailable for {ts_code}: {e}")
            price = float(next(iter(fallback.values()), 0.0))

        if price <= 0 and _init_ts():
            try:
                pro = ts.pro_api(token=_get_ts_token()) # init api
                today = sh_now().strftime('%Y%m%d')
                start = (sh_now() - timedelta(days=10)).strftime('%Y%m%d') # look back 10 days for trading halt

                df_price = pro.daily(ts_code=ts_code, start_date=start, end_date=today, fields='close')
                if not df_price.empty:
                    price = float(df_price.iloc[0]['close'])
            except Exception as e:
                logger.error(f"Error fetching price for {ts_code}: {e}")
                # Non-fatal, return info without price (or 0)
        
        return {
            "status": "success",
            "data": {
                "ts_code": ts_code,
                "name": name,
                "industry": industry,
                "price": price
            }
        }
        
    except Exception as e:
        import traceback
        logger.info(traceback.format_exc())
        return {"status": "error", "message": str(e)}
# --- K-Line & Valuation APIs moved to market_kline.py ---
