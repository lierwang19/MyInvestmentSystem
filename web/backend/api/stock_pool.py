# -*- coding: utf-8 -*-
"""
Stock Pool API — manages the scored stock screening pool.
Extracted from analysis.py for cleaner module separation.
"""
from fastapi import APIRouter, HTTPException
import errno
import os
import sys
import csv
import shutil
import subprocess
import threading
import logging
import tempfile
from copy import deepcopy

from web.backend.config import PROJECT_ROOT, MARKET_DB_PATH, USER_DB_PATH
from web.backend.database import get_db, get_db_readonly
from web.backend.utils import dict_factory, calc_roe_ttm

_DEFAULT_GET_DB = get_db


def _open_pool_db(read_only: bool = False):
    from web.backend import database as db_mod
    if read_only and get_db is _DEFAULT_GET_DB and db_mod.get_db is _DEFAULT_GET_DB:
        return get_db_readonly()
    return get_db() if get_db is not _DEFAULT_GET_DB else db_mod.get_db()

logger = logging.getLogger(__name__)
router = APIRouter()

_SCAN_LOCK = threading.Lock()

_L1_MAP_CACHE = {
    "mtime": None,
    "map": {},
}

_INDUSTRY_MAP_CACHE = {
    "mtime": None,
    "map": {},
}

_SCORING_PARAMS_CACHE = {
    "mtime": None,
    "params": None,
}

_STOCK_POOL_RESPONSE_CACHE = {
    "key": None,
    "value": None,
}


def _safe_mtime(path: str):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _db_cache_mtime(path: str):
    """数据库缓存键用的时间戳。

    WAL 模式下事务提交可能只追加 -wal，主库文件 mtime 不变；
    把 -wal/-shm 的 mtime 一并取最大，避免缓存长期不失效。
    """
    return max((_safe_mtime(p) or 0) for p in (path, path + "-wal", path + "-shm"))


def _get_stock_pool_cache_key():
    from web.backend.services import deduct_valuation, production_market
    return (
        production_market.cache_token(),
        _db_cache_mtime(USER_DB_PATH),
        _db_cache_mtime(MARKET_DB_PATH),
        deduct_valuation.cache_token(MARKET_DB_PATH),
        _safe_mtime(os.path.join(PROJECT_ROOT, "config", "scoring.yaml")),
        _safe_mtime(os.path.join(PROJECT_ROOT, "stock_industry_base.csv")),
    )


def _rebuild_enriched_csv(base_path: str, enriched_path: str):
    """
    调用 make_market_enriched_from_db.py 重建 market_enriched.csv。
    失败时抛 HTTPException，阻断后续评分（不静默降级）。
    先输出到临时文件，成功后原子替换，避免半写入。
    """
    meipass = getattr(sys, "_MEIPASS", None)
    bundled_script = os.path.join(meipass, "scripts", "etl", "make_market_enriched_from_db.py") if meipass else ""
    script = bundled_script if (bundled_script and os.path.isfile(bundled_script)) else os.path.join(PROJECT_ROOT, "scripts", "etl", "make_market_enriched_from_db.py")
    db_path = MARKET_DB_PATH

    if not os.path.isfile(db_path):
        raise HTTPException(status_code=400, detail="market.db 不存在，无法生成 market_enriched.csv")

    tmp_path = enriched_path + ".tmp"
    cmd = [
        sys.executable, script,
        "--base", base_path,
        "--db", db_path,
        "--out", tmp_path,
        "--use-tushare", "0",
    ]
    try:
        win_kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
        result = subprocess.run(
            cmd, check=True, capture_output=True, text=True,
            encoding="utf-8", errors="replace", cwd=PROJECT_ROOT, **win_kwargs
        )
        logger.info(f"market_enriched.csv 重建成功\n{result.stdout[-500:] if result.stdout else ''}")
    except subprocess.CalledProcessError as e:
        err = (e.stderr or str(e))[-300:]
        logger.error(f"market_enriched.csv 重建失败: {err}")
        raise HTTPException(status_code=500, detail=f"market_enriched.csv 生成失败: {err}")

    if not os.path.isfile(tmp_path):
        raise HTTPException(status_code=500, detail="market_enriched.csv 临时文件未生成，脚本可能未正常输出")

    # Docker 单文件 bind mount 下 enriched_path 是挂载点，os.replace 会抛 EBUSY/EXDEV；
    # 宿主机缺失该文件时 Docker 还会误建空目录，shutil.move 会把临时文件移进目录内。
    try:
        if os.path.isdir(enriched_path):
            raise HTTPException(status_code=500, detail="market_enriched.csv 路径被误挂载为目录，请检查宿主机文件")
        import time as _time
        for _attempt in range(6 if sys.platform == "win32" else 1):
            try:
                os.replace(tmp_path, enriched_path)
                break
            except OSError as e:
                if sys.platform == "win32" and isinstance(e, PermissionError) and _attempt < 5:
                    _time.sleep(0.05 * (_attempt + 1))
                    continue
                if e.errno in (errno.EBUSY, errno.EXDEV):
                    # Docker 挂载点无法原子替换：复制覆盖（同 inode 写入），再删除临时文件。
                    shutil.copyfile(tmp_path, enriched_path)
                    os.unlink(tmp_path)
                    break
                raise
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _load_scoring_params():
    """
    从 config/scoring.yaml 读取权重和距低点分桶配置。
    失败时 fallback 到与 YAML 默认值一致的硬编码常量。
    返回 (w_pb, w_pe, w_dist, buckets, min_score, dist_direction)。
    """
    import yaml
    config_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    try:
        mtime = os.path.getmtime(config_path)
    except OSError:
        mtime = None
    if (
        mtime is not None
        and _SCORING_PARAMS_CACHE["mtime"] == mtime
        and _SCORING_PARAMS_CACHE["params"] is not None
    ):
        return _SCORING_PARAMS_CACHE["params"]
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        positives = cfg.get("positives") or {}
        weights  = positives.get("weights") or {}
        w_pb     = float(weights.get("pb",                   0.4))
        w_pe     = float(weights.get("pe_ttm",               0.4))
        w_dist   = float(weights.get("distance_from_1y_low", 0.2))
        dist_cfg = positives.get("distance_from_1y_low") or {}
        buckets  = dist_cfg.get("buckets") or []
        dist_dir = str(dist_cfg.get("direction") or "lower_better")
        raw_min  = (cfg.get("outputs") or {}).get("min_total_score")
        min_score = 70.0 if raw_min is None else float(raw_min)
        params = (w_pb, w_pe, w_dist, buckets, min_score, dist_dir)
        if mtime is not None:
            _SCORING_PARAMS_CACHE["mtime"] = mtime
            _SCORING_PARAMS_CACHE["params"] = params
        return params
    except Exception as e:
        logger.warning(f"scoring.yaml 读取失败，使用默认权重/分桶: {e}")
        return 0.4, 0.4, 0.2, [
            {"max": 3,  "score": 100},
            {"max": 6,  "score": 90},
            {"max": 10, "score": 75},
            {"max": 20, "score": 50},
            {"else": 25},
        ], 70.0, "lower_better"


def _clean_ind_str(val) -> str:
    """规范化行业字段字符串，防止 SQL NULL / 'None' / 'nan' / 'null' 污染行业键。"""
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null") else s


def _row_field(row, key: str, idx: int = 0):
    """兼容 dict / sqlite3.Row / tuple 读取字段。"""
    if isinstance(row, dict):
        return row.get(key)
    if hasattr(row, "keys"):
        try:
            return row[key]
        except (KeyError, IndexError):
            return None
    return row[idx] if isinstance(row, (tuple, list)) and len(row) > idx else None


def _get_industry_map() -> dict:
    base_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    try:
        mtime = os.path.getmtime(base_path)
    except OSError:
        return {}

    if _INDUSTRY_MAP_CACHE["mtime"] == mtime and _INDUSTRY_MAP_CACHE["map"]:
        return _INDUSTRY_MAP_CACHE["map"]

    ind_map: dict = {}
    try:
        with open(base_path, "r", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                code = _clean_ind_str(r.get("ts_code"))
                if code:
                    ind_map[code] = {
                        "tdx_l1": _clean_ind_str(r.get("tdx_l1")),
                        "tdx_l2": _clean_ind_str(r.get("tdx_l2")),
                        "anchor_industry": _clean_ind_str(r.get("anchor_industry")),
                    }
    except Exception as e:
        logger.warning(f"stock_industry_base.csv 读取失败: {e}")
        return {}

    _INDUSTRY_MAP_CACHE["mtime"] = mtime
    _INDUSTRY_MAP_CACHE["map"] = ind_map
    _L1_MAP_CACHE["mtime"] = mtime
    _L1_MAP_CACHE["map"] = {k: v["tdx_l1"] for k, v in ind_map.items()}
    return ind_map


def _get_l1_map() -> dict:
    base_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    try:
        mtime = os.path.getmtime(base_path)
    except OSError:
        return {}
    if _L1_MAP_CACHE["mtime"] == mtime and _L1_MAP_CACHE["map"]:
        return _L1_MAP_CACHE["map"]
    ind_map = _get_industry_map()
    return {k: v["tdx_l1"] for k, v in ind_map.items()}


def _get_scoring_module():
    try:
        import scoring as scoring_mod
    except ModuleNotFoundError:
        from web.backend.config import resolve_bundled_path
        scoring_dir = resolve_bundled_path("scripts", "scoring")
        if scoring_dir not in sys.path:
            sys.path.append(scoring_dir)
        import scoring as scoring_mod
    return scoring_mod


def _apply_dist_buckets(rise_pct, buckets, direction: str = "lower_better") -> "float | None":
    """
    复用统一 scoring.score_buckets（精确十进制边界、方向感知、保留浮点精度）。
    """
    scoring_mod = _get_scoring_module()
    return scoring_mod.score_buckets(rise_pct, buckets, direction=direction)


def _calendar_window_start_expr(years: int) -> str:
    """
    生成 SQLite 日期表达式：
    以全市场最新交易日为区间终点，按自然日回溯 N 年，起点采用开区间。
    """
    return f"date((SELECT MAX(trade_date) FROM daily_price), '-{years} year', '+1 day')"


def _call_reference_prices(production_market, ts_codes, *, read_only: bool = False, excluded_out=None):
    """兼容单参数测试替身，同时在正式实现上启用只读与单标的缺价隔离。

    仅对 signature 探测使用 try/except，绝不捕获实际调用期的 TypeError/ValueError 而重试丢弃 read_only。
    """
    import inspect
    fn = production_market.reference_prices
    kwargs = {}
    try:
        params = inspect.signature(fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw or "read_only" in params:
            kwargs["read_only"] = read_only
        if has_varkw or "isolate_missing" in params:
            kwargs["isolate_missing"] = True
        if (has_varkw or "excluded_out" in params) and excluded_out is not None:
            kwargs["excluded_out"] = excluded_out
    except (ValueError, TypeError):
        # 无法反射签名（如 C 内置函数或特殊代理）时显式传递 read_only，不静默降级
        kwargs = {"read_only": read_only, "isolate_missing": True}
        if excluded_out is not None:
            kwargs["excluded_out"] = excluded_out
    return fn(ts_codes, **kwargs)


def _load_db_industry_map(conn) -> dict[str, dict[str, str]]:
    """读取库内权威 stock_industry 映射，兼容 dict / sqlite3.Row / tuple。"""
    db_ind_map: dict[str, dict[str, str]] = {}
    if conn is None:
        return db_ind_map
    try:
        for ir in conn.execute("SELECT ts_code, tdx_l1, tdx_l2, anchor_industry FROM stock_industry").fetchall():
            code = _clean_ind_str(_row_field(ir, "ts_code", 0))
            if code:
                db_ind_map[code] = {
                    "tdx_l1": _clean_ind_str(_row_field(ir, "tdx_l1", 1)),
                    "tdx_l2": _clean_ind_str(_row_field(ir, "tdx_l2", 2)),
                    "anchor_industry": _clean_ind_str(_row_field(ir, "anchor_industry", 3)),
                }
    except Exception:
        return {}
    return db_ind_map


def _build_authoritative_industry_map(
    db_ind_map: dict | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """按 ts_code 用库内 stock_industry 覆盖 CSV，并基于合并后全集计算唯一 tdx_l2 -> tdx_l1 映射。"""
    merged_ind_map: dict[str, dict[str, str]] = {}
    csv_ind_map = _get_industry_map()
    if csv_ind_map:
        for code, meta in csv_ind_map.items():
            clean_code = _clean_ind_str(code)
            if clean_code and isinstance(meta, dict):
                merged_ind_map[clean_code] = {
                    "tdx_l1": _clean_ind_str(meta.get("tdx_l1")),
                    "tdx_l2": _clean_ind_str(meta.get("tdx_l2")),
                    "anchor_industry": _clean_ind_str(meta.get("anchor_industry")),
                }
    else:
        for code, l1 in _get_l1_map().items():
            clean_code = _clean_ind_str(code)
            clean_l1 = _clean_ind_str(l1)
            if clean_code and clean_l1:
                merged_ind_map[clean_code] = {"tdx_l1": clean_l1, "tdx_l2": "", "anchor_industry": ""}

    if isinstance(db_ind_map, dict) and db_ind_map:
        for code, meta in db_ind_map.items():
            clean_code = _clean_ind_str(code)
            if clean_code and isinstance(meta, dict):
                merged_ind_map[clean_code] = {
                    "tdx_l1": _clean_ind_str(meta.get("tdx_l1")),
                    "tdx_l2": _clean_ind_str(meta.get("tdx_l2")),
                    "anchor_industry": _clean_ind_str(meta.get("anchor_industry")),
                }

    l2_l1_sets: dict[str, set[str]] = {}
    for meta in merged_ind_map.values():
        m_l1 = _clean_ind_str(meta.get("tdx_l1"))
        m_l2 = _clean_ind_str(meta.get("tdx_l2"))
        if m_l2 and m_l1:
            l2_l1_sets.setdefault(m_l2, set()).add(m_l1)
    auth_l2_to_l1 = {k: next(iter(v)) for k, v in l2_l1_sets.items() if len(v) == 1}
    return merged_ind_map, auth_l2_to_l1


def _enrich_pool_rows(
    rows: list,
    *,
    read_only: bool = False,
    excluded_out: dict = None,
    industry_map: dict = None,
) -> list:
    """
    给 stock_pool 的行补充市场数据：
    - tdx_l1 / tdx_l2 / anchor_industry (权威行业上下文：优先 stock_industry 表，回退 stock_industry_base.csv)
    - latest (最新收盘价)
    - pct_chg (当日涨跌幅 %)
    - low_252d / low_756d / low_all (近1年/3年/历史最低价，按自然日窗口)
    - rise_from_1y_low_pct / rise_from_3y_low_pct / rise_from_all_low_pct
    """
    if not rows:
        return rows

    # 1. 统一按 ts_code 合并权威行业映射（stock_industry 覆盖 CSV，再计算唯一 L2->L1 映射）
    merged_ind_map, auth_l2_to_l1 = _build_authoritative_industry_map(industry_map)

    # 2. 从 market.db 查价格数据
    ts_codes = [r["ts_code"] for r in rows if r.get("ts_code")]
    val_dates = {r["ts_code"]: r.get("valuation_date") for r in rows if r.get("ts_code")}
    price_map: dict = {}
    deduct_map: dict = {}
    excluded_prices: dict = excluded_out if isinstance(excluded_out, dict) else {}

    from web.backend.database import get_market_db
    from web.backend.services import deduct_valuation, production_market
    prod_enabled = production_market.enabled()
    if ts_codes:
        try:
            with get_market_db() as conn:
                if conn is not None:
                    if not prod_enabled:
                        # daily_price 无 pct_chg 列，用今日/昨日收盘价计算
                        one_year_start_expr = _calendar_window_start_expr(1)
                        three_year_start_expr = _calendar_window_start_expr(3)
                        value_rows = ",".join(["(?)"] * len(ts_codes))
                        db_rows = conn.execute(f"""
                            WITH codes(ts_code) AS (VALUES {value_rows})
                            SELECT c.ts_code,
                                   (
                                       SELECT close
                                       FROM daily_price
                                       WHERE ts_code = c.ts_code
                                       ORDER BY trade_date DESC
                                       LIMIT 1
                                   ) AS latest,
                                   (
                                       SELECT trade_date
                                       FROM daily_price
                                       WHERE ts_code = c.ts_code
                                       ORDER BY trade_date DESC
                                       LIMIT 1
                                   ) AS trade_date,
                                   (
                                       SELECT close
                                       FROM daily_price
                                       WHERE ts_code = c.ts_code
                                       ORDER BY trade_date DESC
                                       LIMIT 1 OFFSET 1
                                   ) AS prev_close,
                                   (
                                       SELECT MIN(low)
                                       FROM daily_price
                                       WHERE ts_code = c.ts_code
                                         AND trade_date >= {one_year_start_expr}
                                   ) AS low_252d,
                                   (
                                       SELECT MIN(low)
                                       FROM daily_price
                                       WHERE ts_code = c.ts_code
                                         AND trade_date >= {three_year_start_expr}
                                   ) AS low_756d,
                                   (
                                       SELECT MIN(low)
                                       FROM daily_price
                                       WHERE ts_code = c.ts_code
                                   ) AS low_all
                            FROM codes c
                        """, ts_codes).fetchall()
                        for r in db_rows:
                            ts, lat, tdate, prev, l252, l756, lall = r
                            lat   = float(lat  or 0)
                            prev  = float(prev or 0)
                            l252  = float(l252 or 0)
                            l756  = float(l756 or 0)
                            lall  = float(lall or 0)
                            chg   = round((lat - prev) / prev * 100, 2) if prev > 0 else None
                            price_map[ts] = {
                                "latest":   lat,
                                "trade_date": tdate,
                                "pct_chg":  chg,
                                "low_252d": l252,
                                "low_756d": l756,
                                "low_all":  lall,
                                "rise_from_1y_low_pct":  round((lat - l252) / l252 * 100, 2) if l252 > 0 else None,
                                "rise_from_3y_low_pct":  round((lat - l756) / l756 * 100, 2) if l756 > 0 else None,
                                "rise_from_all_low_pct": round((lat - lall) / lall  * 100, 2) if lall  > 0 else None,
                            }
                    try:
                        deduct_map = deduct_valuation.load_deduct_metrics(
                            conn, ts_codes, valuation_dates=val_dates
                        )
                    except Exception as e:
                        logger.warning(f"market.db deduct PE enrichment failed: {e}")
        except Exception as e:
            logger.warning(f"market.db price enrichment failed: {e}")

    if ts_codes and prod_enabled:
        price_map.update(
            _call_reference_prices(
                production_market,
                ts_codes,
                read_only=read_only,
                excluded_out=excluded_prices,
            )
        )

    # 3. 从 scoring.yaml 读取权重、分桶与方向（统一复用 scoring.py 分桶和归一化加权）
    scoring_params = _load_scoring_params()
    w_pb, w_pe, w_dist, dist_buckets = scoring_params[:4]
    dist_dir = scoring_params[5] if len(scoring_params) > 5 else "lower_better"
    scoring_mod = _get_scoring_module()
    weights_map = {"pb": w_pb, "pe_ttm": w_pe, "distance_from_1y_low": w_dist}

    # 4. 合并回 rows（共用 merged_ind_map 与 auth_l2_to_l1，不通过锚点或旧池 industry 串用）
    enriched = []
    for r in rows:
        row = dict(r)
        ts = row.get("ts_code", "")
        ind_meta = merged_ind_map.get(ts)
        if ind_meta is not None:
            resolved_l1 = _clean_ind_str(ind_meta.get("tdx_l1"))
            resolved_l2 = _clean_ind_str(ind_meta.get("tdx_l2"))
            resolved_anc = _clean_ind_str(ind_meta.get("anchor_industry"))
            if not resolved_l1 and resolved_l2:
                resolved_l1 = auth_l2_to_l1.get(resolved_l2) or ""
            row["tdx_l1"] = resolved_l1
            row["tdx_l2"] = resolved_l2
            row["anchor_industry"] = resolved_anc
        else:
            row["tdx_l1"] = _clean_ind_str(row.get("tdx_l1"))
            row["tdx_l2"] = _clean_ind_str(row.get("tdx_l2"))
            row["anchor_industry"] = _clean_ind_str(row.get("anchor_industry"))
        p = price_map.get(ts, {})
        row["latest"]   = p.get("latest")
        row["price_source"] = p.get("price_source", "legacy")
        row["price_date"] = p.get("trade_date")
        row["reference_warning"] = p.get("source_warning")
        if ts in excluded_prices:
            row["price_excluded_reason"] = excluded_prices[ts]
        row["pct_chg"]  = p.get("pct_chg")
        row["low_252d"] = p.get("low_252d")
        row["low_756d"] = p.get("low_756d")
        row["low_all"]  = p.get("low_all")
        row["rise_from_1y_low_pct"]  = p.get("rise_from_1y_low_pct")
        row["rise_from_1y_low_pct_exact"] = p.get("rise_from_1y_low_pct_exact")
        row["rise_from_3y_low_pct"]  = p.get("rise_from_3y_low_pct")
        row["rise_from_3y_low_pct_exact"] = p.get("rise_from_3y_low_pct_exact")
        row["rise_from_all_low_pct"] = p.get("rise_from_all_low_pct")

        # 3年维度评分：优先用 (latest, low_756d) 交叉相乘精确分桶，消除 3.00% 舍入/浮点漂移
        ds_3y = None
        if (
            p.get("latest") is not None
            and p.get("low_756d") is not None
            and hasattr(scoring_mod, "score_rise_from_low_buckets")
        ):
            ds_3y = scoring_mod.score_rise_from_low_buckets(
                p.get("latest"),
                p.get("low_756d"),
                dist_buckets,
                direction=dist_dir,
            )
        if ds_3y is None:
            rise_3y_cmp = (
                p.get("rise_from_3y_low_pct_exact")
                if p.get("rise_from_3y_low_pct_exact") is not None
                else p.get("rise_from_3y_low_pct")
            )
            ds_3y = _apply_dist_buckets(rise_3y_cmp, dist_buckets, direction=dist_dir)
        row["dist_score_3y"] = ds_3y
        if ds_3y is not None:
            row["score_3y"] = scoring_mod.compute_weighted_score(
                {
                    "pb": row.get("pb_score"),
                    "pe_ttm": row.get("pe_score"),
                    "distance_from_1y_low": ds_3y,
                },
                weights_map,
                round_digits=1,
            )
        else:
            row["score_3y"] = None

        # ROE_TTM (%) = PB / PE_TTM * 100（同时输出未舍入精确值 roe_ttm_exact 供前端门槛筛选与巡检完全对齐）
        pe_raw = row.get("pe_ttm") if row.get("pe_ttm") is not None else row.get("pe")
        row["roe_ttm_exact"] = calc_roe_ttm(row.get("pb"), pe_raw, round_digits=None)
        row["roe_ttm"] = calc_roe_ttm(row.get("pb"), pe_raw)

        # 扣非 PE_TTM 与非经常性损益质量标记（只展示/预警，不改变打分规则）
        row.update(deduct_map.get(ts) or deduct_valuation.empty_deduct_metrics())

        enriched.append(row)
    return enriched


@router.post("/analysis/stock-pool/scan")
def scan_stock_pool():
    """Scan market data and populate stock pool using YAML-driven scoring"""
    if not _SCAN_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="选股扫描正在进行中，请稍候")

    try:
        scoring = _get_scoring_module()

        config_path   = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
        base_path     = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
        user_db_path  = USER_DB_PATH

        if not os.path.isfile(base_path):
            raise HTTPException(status_code=400, detail="stock_industry_base.csv not found.")

        # 镜像中的项目根目录不可写，根目录 CSV 也是单文件挂载，无法原子替换。
        # 在用户库所在的可写 data 卷创建独立工作目录，避免并发扫描共用临时文件。
        with tempfile.TemporaryDirectory(
            prefix="stock-pool-", dir=os.path.dirname(user_db_path)
        ) as work_dir:
            enriched_path = os.path.join(work_dir, "market_enriched.csv")
            # 重建失败即中止，不能使用旧文件评分。
            _rebuild_enriched_csv(base_path, enriched_path)

            result = scoring.run_scoring(
                config_path=config_path,
                base_path=base_path,
                enriched_path=enriched_path,
                user_db_path=user_db_path,
                min_score=None,
                write_csv=True,
            )

        _STOCK_POOL_RESPONSE_CACHE["key"] = None
        _STOCK_POOL_RESPONSE_CACHE["value"] = None

        min_score = result.get("min_score", 70)
        return {
            "status": "success",
            "message": f"Scanned {result['total']} stocks. Found {result['pool_count']} candidates with Score >= {min_score:g}.",
            "count": result["pool_count"],
        }

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        _SCAN_LOCK.release()


def load_stock_pool(*, read_only: bool = False) -> dict:
    """内部读取优选池（支持严格只读模式，不向 reference_data.db 写缓存）。"""
    if not read_only:
        cache_key = _get_stock_pool_cache_key()
        cached = _STOCK_POOL_RESPONSE_CACHE
        if cached["key"] == cache_key and cached["value"] is not None:
            return deepcopy(cached["value"])

    with _open_pool_db(read_only=read_only) as conn:
        if conn is None:
            return {
                "status": "success",
                "data": [],
                "has_risk_data": False,
                "excluded_prices": {},
            }
        conn.row_factory = dict_factory
        c = conn.cursor()

        try:
            c.execute("SELECT COUNT(*) as cnt FROM risk_flags")
            has_risk = c.fetchone()["cnt"] > 0
        except Exception:
            has_risk = False

        if has_risk:
            c.execute('''
                SELECT sp.*,
                       rf.ok_debt, rf.ok_goodwill, rf.ok_pledge,
                       rf.is_st, rf.has_major_event,
                       rf.risk_level, rf.negative_count,
                       rf.debt_ratio_pct, rf.goodwill_intangibles_pct,
                       rf.controller_pledge_pct
                FROM stock_pool sp
                LEFT JOIN risk_flags rf ON sp.ts_code = rf.ts_code
                ORDER BY sp.score DESC, sp.industry
            ''')
        else:
            c.execute("SELECT * FROM stock_pool ORDER BY score DESC, industry")

        rows = c.fetchall()

        db_ind_map = _load_db_industry_map(c)

    excluded_prices: dict = {}
    import inspect
    enrich_kwargs: dict = {}
    try:
        params = inspect.signature(_enrich_pool_rows).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_varkw or "read_only" in params:
            enrich_kwargs["read_only"] = read_only
        if has_varkw or "excluded_out" in params:
            enrich_kwargs["excluded_out"] = excluded_prices
        if has_varkw or "industry_map" in params:
            enrich_kwargs["industry_map"] = db_ind_map
    except (TypeError, ValueError):
        enrich_kwargs = {"read_only": read_only, "excluded_out": excluded_prices, "industry_map": db_ind_map}
    enriched = _enrich_pool_rows(rows, **enrich_kwargs)
    response = {
        "status": "success",
        "data": enriched,
        "has_risk_data": has_risk,
        "excluded_prices": excluded_prices,
    }
    if not read_only:
        _STOCK_POOL_RESPONSE_CACHE["key"] = cache_key
        _STOCK_POOL_RESPONSE_CACHE["value"] = deepcopy(response)
    return response


@router.get("/analysis/stock-pool")
def get_stock_pool():
    """Get stock pool with risk flags joined, enriched with market price data"""
    return load_stock_pool(read_only=False)


@router.get("/analysis/scoring-config")
def get_scoring_config():
    """
    返回 scoring.yaml 中的权重、距低点分桶与入池阈值配置，供前端实时重算评分使用。
    保证前后端使用相同配置，YAML 调整后无需手动同步前端代码。
    """
    scoring_params = _load_scoring_params()
    w_pb, w_pe, w_dist, buckets = scoring_params[:4]
    min_score = scoring_params[4] if len(scoring_params) > 4 else 70.0
    dist_dir = scoring_params[5] if len(scoring_params) > 5 else "lower_better"
    return {
        "status": "success",
        "weights": {
            "pb":                   w_pb,
            "pe_ttm":               w_pe,
            "distance_from_1y_low": w_dist,
        },
        "distance_buckets": buckets,
        "distance_direction": dist_dir,
        "min_total_score": min_score,
    }
