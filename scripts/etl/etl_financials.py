# -*- coding: utf-8 -*-
"""
etl_financials.py — 风险标记 ETL
---------------------------------
计算全市场风险标记（三负 + 一重大），写入 user_data.db 的 risk_flags 表。

默认推荐 source="tdx"（免 Tushare / 免 AkShare）：
  1. 资产负债率 > 行业中位数 → ok_debt=0（本地通达信 gpcw 资产负债表）
  2. (商誉+无形资产)/总资产 > 30% → ok_goodwill=0（本地通达信 gpcw 资产负债表）
  3. 质押率 > 30% → ok_pledge=0（中登公司 CSDC 每周股票质押批量公开接口 + 本地缓存兜底）
  4. ST / *ST / 退市或未在市 → is_st / has_major_event=1（通达信每日盘后代码表 .cod）

用法：
  python etl_financials.py --source tdx
  python etl_financials.py --db data/user_data.db --base stock_industry_base.csv
"""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime
import json
import math
import os
import re
import sqlite3
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd


def _resolve_user_db(root):
    """data/user_data.db 优先；兼容给定 root 下的旧位置。"""
    new = os.path.join(root, "data", "user_data.db")
    if os.path.exists(new):
        return new
    old = os.path.join(root, "user_data.db")
    return old if os.path.exists(old) else new


try:
    from web.backend.time_utils import sh_date_str, sh_timestamp_str
except ImportError:
    def sh_date_str() -> str:
        return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()

    def sh_timestamp_str() -> str:
        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


# 防代理干扰
for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
    os.environ.pop(k, None)
os.environ.setdefault("NO_PROXY", "*")

try:
    import akshare as ak
except ModuleNotFoundError:
    ak = None


_HS_FILTER = "(ts_code LIKE '%.SH' OR ts_code LIKE '%.SZ')"
_CSDC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_TDX_GPC_FIELDS = {
    "intangible_assets": 33,
    "goodwill": 35,
    "total_assets": 40,
    "total_liabilities": 63,
    "debt_ratio_direct": 210,
    "announce_yymmdd": 314,
}


# ===================== 工具函数 =====================

def ts_code_to_plain(ts_code: str) -> str:
    """600000.SH → 600000"""
    return ts_code.split(".")[0]


def is_st_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    s = name.upper()
    return ("ST" in s) or ("退市" in name) or name.strip().endswith("退")


def safe_float(val) -> Optional[float]:
    try:
        if val is None or pd.isna(val):
            return None
        number = float(val)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError, OverflowError):
        return None


# ===================== 数据获取 =====================

def fetch_balance_sheet_indicators(code6: str, sleep: float = 0.3) -> Optional[dict]:
    """
    从 AkShare 获取个股资产负债表关键指标。
    返回 {debt_ratio_pct, goodwill_intangibles_pct} 或 None
    """
    if ak is None:
        return None
    try:
        time.sleep(sleep)
        # 新浪财务指标：stock_financial_analysis_indicator
        df = ak.stock_financial_analysis_indicator(symbol=code6, start_year="2023")
        if df is None or df.empty:
            return None

        # 取最新一期
        # 资产负债率列名可能是 "资产负债率(%)" 
        debt_col = None
        for c in df.columns:
            if "资产负债率" in c:
                debt_col = c
                break

        debt_ratio = None
        if debt_col:
            debt_ratio = safe_float(df.iloc[0][debt_col])

        return {"debt_ratio_pct": debt_ratio}
    except Exception as e:
        print(f"  ⚠ {code6} 财务指标获取失败: {e}")
        return None


def fetch_balance_sheet_detail(code6: str, market: str, sleep: float = 0.3) -> Optional[dict]:
    """
    从 AkShare 获取资产负债表详情，计算商誉+无形资产占比。
    market: 'sh' 或 'sz'
    """
    if ak is None:
        return None
    try:
        time.sleep(sleep)
        stock_symbol = f"{market}{code6}"
        df = ak.stock_financial_report_sina(stock=stock_symbol, symbol="资产负债表")
        if df is None or df.empty:
            return None

        # 取最新一期（第一行）
        row = df.iloc[0]

        # 列名搜索
        total_assets = None
        goodwill = None
        intangibles = None

        for c in df.columns:
            val = safe_float(row[c])
            if "总资产" in c or "资产总计" in c:
                total_assets = val
            elif "商誉" in c and "减值" not in c:
                goodwill = val
            elif "无形资产" in c and "摊销" not in c and "减值" not in c:
                intangibles = val

        if total_assets and total_assets > 0:
            gw = goodwill or 0
            ia = intangibles or 0
            pct = (gw + ia) / total_assets * 100
            return {"goodwill_intangibles_pct": round(pct, 2)}

        return None
    except Exception as e:
        print(f"  ⚠ {code6} 资产负债表获取失败: {e}")
        return None


# ===================== Tushare 数据获取 =====================

def fetch_financials_tushare(ts_code: str, pro, sleep: float = 0.15) -> dict:
    """
    通过 Tushare 接口获取三项财务风险指标：
    - debt_ratio_pct:           fina_indicator.debt_to_assets（资产负债率 %）
    - goodwill_intangibles_pct: balancesheet 商誉+无形资产/总资产 %
    - controller_pledge_pct:    pledge_stat.pledge_ratio（整体质押率 %）

    缺失字段保持 None，调用失败不抛异常（记日志继续）。
    sleep 默认 0.15s（三次调用总计 0.45s/股）。
    """
    result = {
        "debt_ratio_pct": None,
        "goodwill_intangibles_pct": None,
        "controller_pledge_pct": None,
        "_errors": [],   # 内部字段：记录失败原因，run_etl 会汇总
    }

    # 1. 资产负债率 —— fina_indicator.debt_to_assets
    try:
        time.sleep(sleep)
        df = pro.fina_indicator(
            ts_code=ts_code,
            fields="ts_code,end_date,report_type,debt_to_assets",
            limit=10,
        )
        if df is not None and not df.empty:
            # 只取合并报表（report_type='1'），取最新非空期
            if "report_type" in df.columns:
                df = df[df["report_type"].astype(str) == "1"]
            series = df["debt_to_assets"].dropna() if "debt_to_assets" in df.columns else pd.Series(dtype=float)
            if not series.empty:
                result["debt_ratio_pct"] = safe_float(series.iloc[0])
            else:
                result["_errors"].append("debt_ratio_pct:字段为空")
        else:
            result["_errors"].append("debt_ratio_pct:无数据")
    except Exception as e:
        result["_errors"].append(f"debt_ratio_pct:{e}")
        print(f"  ⚠ {ts_code} fina_indicator 失败: {e}")

    # 2. 商誉+无形资产占比 —— balancesheet
    try:
        time.sleep(sleep)
        df = pro.balancesheet(
            ts_code=ts_code,
            fields="ts_code,end_date,report_type,goodwill,intan_assets,total_assets",
            limit=10,
        )
        if df is not None and not df.empty:
            if "report_type" in df.columns:
                df = df[df["report_type"].astype(str) == "1"]
            if not df.empty:
                row = df.iloc[0]
                ta = safe_float(row.get("total_assets"))
                gw = safe_float(row.get("goodwill")) or 0
                ia = safe_float(row.get("intan_assets")) or 0
                if ta and ta > 0:
                    result["goodwill_intangibles_pct"] = round((gw + ia) / ta * 100, 2)
                else:
                    result["_errors"].append("goodwill_intangibles_pct:total_assets 为零/空")
            else:
                result["_errors"].append("goodwill_intangibles_pct:合并报表无数据")
        else:
            result["_errors"].append("goodwill_intangibles_pct:无数据")
    except Exception as e:
        result["_errors"].append(f"goodwill_intangibles_pct:{e}")
        print(f"  ⚠ {ts_code} balancesheet 失败: {e}")

    # 3. 质押率 —— pledge_stat.pledge_ratio（最新一期）
    try:
        time.sleep(sleep)
        df = pro.pledge_stat(ts_code=ts_code, limit=1)
        if df is not None and not df.empty and "pledge_ratio" in df.columns:
            result["controller_pledge_pct"] = safe_float(df["pledge_ratio"].iloc[0])
        else:
            result["_errors"].append("controller_pledge_pct:无数据")
    except Exception as e:
        result["_errors"].append(f"controller_pledge_pct:{e}")
        print(f"  ⚠ {ts_code} pledge_stat 失败: {e}")

    return result


# ===================== 本地通达信 + 中登数据获取 =====================

def _finite_float(val) -> Optional[float]:
    try:
        v = float(val)
        return v if math.isfinite(v) and abs(v) < 1e30 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _code6_to_hs_ts_code(code: str) -> Optional[str]:
    if not re.fullmatch(r"[0-9]{6}", code or ""):
        return None
    if code.startswith(("60", "68")):
        return f"{code}.SH"
    if code.startswith(("00", "30")):
        return f"{code}.SZ"
    return None


def _ro_connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_gpcw_risk_blob(blob: bytes, period: str, as_of: str) -> dict[str, dict]:
    """解析单期 gpcwYYYYMMDD.dat 二进制财报，返回 {ts_code: {...}}。"""
    if len(blob) < 20:
        return {}
    _ver, file_period, count, _res, width, _unused = struct.unpack_from("<hIHIII", blob)
    if str(file_period) != period or not count or width % 4 or not 315 * 4 <= width <= 40000 or 20 + count * 11 > len(blob):
        return {}
    period_iso = f"{period[:4]}-{period[4:6]}-{period[6:]}"
    nf = width // 4
    grouped: dict[str, list[tuple]] = {}
    for i in range(count):
        code_bytes, _marker, offset = struct.unpack_from("<6scI", blob, 20 + i * 11)
        try:
            code = code_bytes.decode("ascii")
        except UnicodeDecodeError:
            continue
        ts_code = _code6_to_hs_ts_code(code)
        if ts_code is None or offset < 20 + count * 11 or offset + width > len(blob):
            continue
        vals = struct.unpack_from(f"<{nf}f", blob, offset)
        core = tuple(
            _finite_float(vals[idx1 - 1]) if idx1 <= nf else None
            for idx1 in (
                _TDX_GPC_FIELDS["intangible_assets"],
                _TDX_GPC_FIELDS["goodwill"],
                _TDX_GPC_FIELDS["total_assets"],
                _TDX_GPC_FIELDS["total_liabilities"],
                _TDX_GPC_FIELDS["debt_ratio_direct"],
                _TDX_GPC_FIELDS["announce_yymmdd"],
            )
        )
        grouped.setdefault(ts_code, []).append(core)

    rows: dict[str, dict] = {}
    for ts_code, records in grouped.items():
        if any(rec != records[0] for rec in records[1:]):
            continue
        ia, gw, ta, tl, col210, announce = records[0]
        if not announce:
            continue
        try:
            announce_date = datetime.strptime(f"{int(announce):06d}", "%y%m%d").date().isoformat()
        except (ValueError, TypeError):
            continue
        if announce_date < period_iso or announce_date > as_of:
            continue

        debt_ratio_pct = None
        if ta and ta > 0 and tl is not None and tl >= 0:
            debt_ratio_pct = round(tl / ta * 100, 4)
        elif col210 is not None and col210 >= 0:
            debt_ratio_pct = round(col210, 4)

        goodwill_pct = None
        if ta and ta > 0 and ia is not None and gw is not None and ia >= 0 and gw >= 0:
            goodwill_pct = round((ia + gw) / ta * 100, 2)

        if debt_ratio_pct is None and goodwill_pct is None:
            continue
        rows[ts_code] = {
            "period_end": period_iso,
            "announce_date": announce_date,
            "debt_ratio_pct": debt_ratio_pct,
            "goodwill_intangibles_pct": goodwill_pct,
        }
    return rows


def _load_tdx_balance_sheet_risk(
    tdx_local_dir: str | Path,
    market_db_path: str | Path,
    as_of: str,
) -> dict[str, dict]:
    """从本地通达信 gpcw 包读取最新已披露资产负债率与商誉+无形资产占比；缺失时只读 market.db 兜底。"""
    latest_by_stock: dict[str, dict] = {}
    tdx_root = Path(tdx_local_dir)
    catalog_path = tdx_root / "catalog.sqlite"
    if catalog_path.is_file():
        with closing(_ro_connect(catalog_path)) as cat:
            has_tables = {
                r[0] for r in cat.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('current_downloads', 'downloads')"
                ).fetchall()
            }
            if has_tables == {"current_downloads", "downloads"}:
                pkgs = cat.execute("""
                    SELECT c.source_key, d.local_path
                    FROM current_downloads c
                    JOIN downloads d USING(source, source_key, sha256)
                    WHERE c.source='financial' AND c.source_key >= '20231231'
                    ORDER BY c.source_key ASC
                """).fetchall()
                for period, rel_path in pkgs:
                    zp = (tdx_root / rel_path).resolve()
                    if not zp.is_file() or not zp.is_relative_to(tdx_root.resolve()):
                        continue
                    try:
                        with zipfile.ZipFile(zp) as archive:
                            blob = archive.read(f"gpcw{period}.dat")
                    except (OSError, KeyError, zipfile.BadZipFile):
                        continue
                    for ts_code, rec in _parse_gpcw_risk_blob(blob, period, as_of).items():
                        prev = latest_by_stock.get(ts_code)
                        if prev is None or (rec["period_end"], rec["announce_date"]) >= (prev["period_end"], prev["announce_date"]):
                            latest_by_stock[ts_code] = rec

    mdb = Path(market_db_path)
    if mdb.is_file():
        with closing(_ro_connect(mdb)) as conn:
            has_records = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'"
            ).fetchone()
            if has_records:
                fallback_latest: dict[str, dict] = {}
                for ts_code, payload_text in conn.execute(
                    f"SELECT ts_code, payload FROM records WHERE source='financial' AND effective_date <= ? AND {_HS_FILTER}",
                    (as_of,),
                ):
                    if not ts_code or ts_code in latest_by_stock:
                        continue
                    try:
                        payload = json.loads(payload_text) if payload_text else {}
                    except ValueError:
                        continue
                    if not isinstance(payload, dict):
                        continue
                    period_end = str(payload.get("period_end") or "")
                    announce_date = str(payload.get("announce_date") or "")
                    if not period_end or not announce_date or announce_date > as_of:
                        continue
                    ta = _finite_float(payload.get("total_assets"))
                    tl = _finite_float(payload.get("total_liabilities"))
                    ia = _finite_float(payload.get("intangible_assets"))
                    gw = _finite_float(payload.get("goodwill"))
                    debt_pct = round(tl / ta * 100, 4) if (ta and ta > 0 and tl is not None and tl >= 0) else None
                    gw_pct = (
                        round((ia + gw) / ta * 100, 2)
                        if (ta and ta > 0 and ia is not None and gw is not None and ia >= 0 and gw >= 0)
                        else None
                    )
                    if debt_pct is None and gw_pct is None:
                        continue
                    prev = fallback_latest.get(ts_code)
                    if prev is None or (period_end, announce_date) >= (prev["period_end"], prev["announce_date"]):
                        fallback_latest[ts_code] = {
                            "period_end": period_end,
                            "announce_date": announce_date,
                            "debt_ratio_pct": debt_pct,
                            "goodwill_intangibles_pct": gw_pct,
                        }
                latest_by_stock.update(fallback_latest)

    return latest_by_stock


def _load_tdx_daily_status(market_db_path: str | Path, user_db_path: str | Path) -> dict:
    """只读读取 market.db 最新交易日 .cod 名称/在市状态及 user_data.db:stock_industry。"""
    latest_day = None
    active_codes: set[str] = set()
    daily_names: dict[str, str] = {}
    industry_map: dict[str, dict] = {}

    mdb = Path(market_db_path)
    if mdb.is_file():
        with closing(_ro_connect(mdb)) as conn:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('market_raw_daily', 'records')"
                ).fetchall()
            }
            if "market_raw_daily" in tables:
                latest_day = conn.execute(
                    f"SELECT MAX(trade_date) FROM market_raw_daily WHERE {_HS_FILTER}"
                ).fetchone()[0]
                if latest_day:
                    traded_codes = {
                        r[0] for r in conn.execute(
                            f"SELECT ts_code FROM market_raw_daily WHERE trade_date=? AND {_HS_FILTER}",
                            (latest_day,),
                        ) if r[0]
                    }
                    active_codes.update(traded_codes)
                    if "records" in tables:
                        day_key = str(latest_day).replace("-", "")
                        for ts_code, payload_text in conn.execute(
                            f"SELECT ts_code, payload FROM records WHERE source='daily' AND source_key=? AND {_HS_FILTER}",
                            (day_key,),
                        ):
                            if not ts_code:
                                continue
                            active_codes.add(ts_code)
                            try:
                                payload = json.loads(payload_text) if payload_text else {}
                            except ValueError:
                                continue
                            name = str(payload.get("name") or "").strip() if isinstance(payload, dict) else ""
                            if name:
                                daily_names[ts_code] = name

    udb = Path(user_db_path)
    if udb.is_file():
        with closing(_ro_connect(udb)) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_industry'"
            ).fetchone():
                for r in conn.execute(
                    f"SELECT ts_code, name, tdx_l1, anchor_industry FROM stock_industry WHERE {_HS_FILTER}"
                ).fetchall():
                    if r["ts_code"]:
                        industry_map[r["ts_code"]] = {
                            "name": (r["name"] or "").strip(),
                            "tdx_l1": (r["tdx_l1"] or "").strip(),
                            "anchor_industry": (r["anchor_industry"] or "").strip(),
                        }

    return {
        "latest_day": latest_day,
        "active_codes": active_codes,
        "daily_names": daily_names,
        "industry_map": industry_map,
    }


def _http_get_json(url: str, timeout: int = 12) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _read_csdc_cache(cache_file: Path) -> Optional[dict]:
    if not cache_file.is_file():
        return None
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    ratios = data.get("ratios") if isinstance(data, dict) else None
    if not isinstance(ratios, dict) or not ratios:
        return None
    cleaned = {}
    for code, ratio in ratios.items():
        val = _finite_float(ratio)
        if _code6_to_hs_ts_code(str(code).split(".")[0]) == code and val is not None and 0 <= val <= 100:
            cleaned[str(code)] = round(val, 2)
    if not cleaned:
        return None
    try:
        datetime.strptime(str(data.get("trade_date") or ""), "%Y-%m-%d")
        valid_date = True
    except ValueError:
        valid_date = False
    return {
        "fetched_date": str(data.get("fetched_date") or ""),
        "trade_date": str(data.get("trade_date") or "") or None,
        "ratios": cleaned,
        # Older snapshots did not prove pagination completeness. Their known
        # values remain useful, but absence from them never proves zero pledge.
        "complete": valid_date and data.get("complete") is True and data.get("count") == len(ratios) == len(cleaned),
    }


def _read_db_pledge_fallback(user_db_path: str | Path) -> dict[str, float]:
    udb = Path(user_db_path)
    if not udb.is_file():
        return {}
    try:
        with closing(_ro_connect(udb)) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_flags'"
            ).fetchone():
                return {}
            ratios = {}
            for code, raw in conn.execute(
                "SELECT ts_code, controller_pledge_pct FROM risk_flags WHERE controller_pledge_pct IS NOT NULL"
            ):
                val = _finite_float(raw)
                if code and val is not None and 0 <= val <= 100:
                    ratios[code] = round(val, 2)
            return ratios
    except sqlite3.Error:
        return {}


def fetch_csdc_pledge_map(
    cache_path: str | Path,
    user_db_path: str | Path,
    use_pledge_cache_if_today: bool = False,
) -> tuple[Optional[dict[str, float]], Optional[str], str, list[str]]:
    """
    批量拉取中登公司（CSDC）最新一期全市场股票质押统计。
    返回 (pledge_map, trade_date, source_tag, warnings)。
    source_tag: 'csdc_online' | 'cache_today' | 'cache_fallback' | 'cache_partial_fallback' | 'db_fallback' | 'unavailable'
    """
    cache_file = Path(cache_path)
    cached = _read_csdc_cache(cache_file)
    today = sh_date_str()
    if use_pledge_cache_if_today and cached and cached["complete"] and cached["fetched_date"] == today and len(cached["ratios"]) >= 500:
        return cached["ratios"], cached["trade_date"], "cache_today", []

    try:
        head_params = urllib.parse.urlencode({
            "reportName": "RPT_CSDC_LIST",
            "columns": "TRADE_DATE",
            "pageNumber": "1",
            "pageSize": "1",
            "sortTypes": "-1",
            "sortColumns": "TRADE_DATE",
        })
        head = _http_get_json(f"{_CSDC_URL}?{head_params}")
        head_rows = (head.get("result") or {}).get("data") or []
        if not head_rows or not head_rows[0].get("TRADE_DATE"):
            raise ValueError("中登质押接口未返回最新统计日")
        latest_dt = str(head_rows[0]["TRADE_DATE"])[:10]
        datetime.strptime(latest_dt, "%Y-%m-%d")

        pledge_map: dict[str, float] = {}
        page = 1
        max_pages = 20
        expected_pages = None
        expected_count = None
        seen_codes: set[str] = set()
        while page <= max_pages:
            page_params = urllib.parse.urlencode({
                "reportName": "RPT_CSDC_LIST",
                "columns": "SECURITY_CODE,TRADE_DATE,PLEDGE_RATIO",
                "filter": f"(TRADE_DATE='{latest_dt}')",
                "pageNumber": str(page),
                "pageSize": "500",
                "sortColumns": "SECURITY_CODE",
                "sortTypes": "1",
            })
            payload = _http_get_json(f"{_CSDC_URL}?{page_params}")
            res = payload.get("result") or {}
            rows = res.get("data") or []
            total_pages = int(res.get("pages") or 0)
            raw_count = res.get("count")
            if not str(raw_count).isdigit() or int(raw_count) <= 0:
                raise ValueError("中登质押总行数缺失或无效，拒绝使用不完整快照")
            count = int(raw_count)
            if not 1 <= total_pages <= max_pages:
                raise ValueError("中登质押分页数缺失或超限，拒绝使用不完整快照")
            if total_pages != math.ceil(count / 500):
                raise ValueError("中登质押分页数与总行数不符")
            if expected_pages is None:
                expected_pages, expected_count = total_pages, count
            if (total_pages, count) != (expected_pages, expected_count):
                raise ValueError("中登质押分页总量发生变化，拒绝使用不完整快照")
            if not isinstance(rows, list) or not rows or len(rows) > 500 or (page < total_pages and len(rows) != 500):
                raise ValueError(f"中登质押第 {page} 页缺失或数量异常")
            for r in rows:
                code = str(r.get("SECURITY_CODE") or "")
                if not re.fullmatch(r"[0-9]{6}", code) or code in seen_codes or str(r.get("TRADE_DATE") or "")[:10] != latest_dt:
                    raise ValueError("中登质押分页包含重复代码、无效代码或不同统计日")
                seen_codes.add(code)
                ts_code = _code6_to_hs_ts_code(code)
                ratio = _finite_float(r.get("PLEDGE_RATIO"))
                if ratio is None or not 0 <= ratio <= 100:
                    raise ValueError("中登质押比例缺失或超出有效范围")
                if ts_code:
                    pledge_map[ts_code] = round(ratio, 2)
            if page >= total_pages:
                break
            page += 1

        if expected_count is not None and len(seen_codes) != expected_count:
            raise ValueError("中登质押分页总行数不符，拒绝覆盖缓存")
        if len(pledge_map) < 500:
            raise ValueError(f"中登质押样本过少（{len(pledge_map)} 只），拒绝覆盖缓存")

        _write_json_atomic(
            cache_file,
            {
                "fetched_date": today,
                "trade_date": latest_dt,
                "fetched_at": sh_timestamp_str(),
                "count": len(pledge_map),
                "ratios": pledge_map,
                "complete": True,
            },
        )
        return pledge_map, latest_dt, "csdc_online", []
    except Exception as exc:
        if cached and cached["ratios"]:
            label = cached["trade_date"] or cached["fetched_date"] or "历史快照"
            return (
                cached["ratios"],
                cached["trade_date"],
                "cache_fallback" if cached["complete"] else "cache_partial_fallback",
                [f"质押率在线更新失败（{exc}），已沿用本地缓存（{label}）"],
            )
        db_fallback = _read_db_pledge_fallback(user_db_path)
        if db_fallback:
            return (
                db_fallback,
                None,
                "db_fallback",
                [f"质押率在线更新失败且无本地缓存（{exc}），已沿用库内历史质押率"],
            )
        return (
            None,
            None,
            "unavailable",
            [f"质押率在线更新失败且无历史数据（{exc}），本次未更新质押率"],
        )


def _prepare_tdx_universe(
    df_base: pd.DataFrame,
    daily_status: dict,
    allow_expand: bool,
) -> pd.DataFrame:
    """对齐基表与当日在市/股票行业全集，优先采用通达信 .cod 最新简称。"""
    base_map: dict[str, dict] = {}
    for _, row in df_base.iterrows():
        code = str(row.get("ts_code") or "").strip()
        if not code:
            continue
        base_map[code] = {
            "ts_code": code,
            "name": str(row.get("name") or "").strip(),
            "industry": str(row.get("tdx_l1") or row.get("anchor_industry") or "").strip(),
        }

    industry_map = daily_status.get("industry_map") or {}
    active_codes = daily_status.get("active_codes") or set()
    daily_names = daily_status.get("daily_names") or {}

    if allow_expand:
        all_codes = sorted(set(base_map) | set(industry_map) | set(active_codes))
    else:
        all_codes = list(base_map.keys())

    records = []
    for ts_code in all_codes:
        b = base_map.get(ts_code, {})
        ind_row = industry_map.get(ts_code, {})
        name = (daily_names.get(ts_code) or b.get("name") or ind_row.get("name") or "").strip()
        industry = (
            b.get("industry")
            or ind_row.get("tdx_l1")
            or ind_row.get("anchor_industry")
            or "未分类"
        )
        records.append({"ts_code": ts_code, "name": name, "industry": industry})
    return pd.DataFrame(records)


def _write_risk_flags_db(user_db_path: str, df_result: pd.DataFrame, pool_only: bool) -> None:
    insert_cols = [
        "ts_code", "name", "industry", "debt_ratio_pct", "industry_debt_median",
        "ok_debt", "goodwill_intangibles_pct", "ok_goodwill", "controller_pledge_pct",
        "ok_pledge", "is_st", "has_major_event", "major_event_text", "risk_level", "negative_count",
    ]
    placeholders = ", ".join(["?"] * (len(insert_cols) + 1))
    now_str = sh_timestamp_str()

    conn = sqlite3.connect(user_db_path, timeout=30)
    try:
        with conn:
            conn.execute('''
            CREATE TABLE IF NOT EXISTS risk_flags (
                ts_code TEXT PRIMARY KEY,
                name TEXT,
                industry TEXT,
                debt_ratio_pct REAL,
                industry_debt_median REAL,
                ok_debt INTEGER DEFAULT 1,
                goodwill_intangibles_pct REAL,
                ok_goodwill INTEGER DEFAULT 1,
                controller_pledge_pct REAL,
                ok_pledge INTEGER DEFAULT 1,
                is_st INTEGER DEFAULT 0,
                has_major_event INTEGER DEFAULT 0,
                major_event_text TEXT DEFAULT '',
                risk_level TEXT DEFAULT 'low',
                negative_count INTEGER DEFAULT 0,
                updated_at TEXT
            )
            ''')
            existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(risk_flags)").fetchall()}
            if "major_event_text" not in existing_cols:
                conn.execute("ALTER TABLE risk_flags ADD COLUMN major_event_text TEXT DEFAULT ''")

            # 保留既有重大事项正文：排雷指标刷新不得清空用户或公告同步写入的 major_event_text
            preserved_texts: dict[str, str] = {}
            for r in conn.execute(
                "SELECT ts_code, major_event_text FROM risk_flags WHERE TRIM(COALESCE(major_event_text, '')) != ''"
            ).fetchall():
                preserved_texts[str(r[0])] = str(r[1])

            batch_params = []
            for _, row in df_result.iterrows():
                code = str(row.get("ts_code") or "")
                vals = []
                for col in insert_cols:
                    if col == "major_event_text":
                        raw_txt = row.get("major_event_text")
                        txt = "" if (raw_txt is None or (isinstance(raw_txt, float) and pd.isna(raw_txt))) else str(raw_txt).strip()
                        vals.append(txt if txt else preserved_texts.get(code, ""))
                        continue
                    v = row.get(col)
                    if v is None or (isinstance(v, float) and pd.isna(v)):
                        vals.append(None)
                    elif col in ("ok_debt", "ok_goodwill", "ok_pledge", "is_st", "has_major_event", "negative_count"):
                        vals.append(int(v))
                    else:
                        vals.append(v)
                vals.append(now_str)
                batch_params.append(tuple(vals))

            if not pool_only:
                # 仅清理不含重大事项文本的旧行，保留已记录 major_event_text 避免某次批漏扫永久丢失公告原文；
                # 同步将保留旧行的财务指标置空，防止漏扫标的的过期比率参与当轮行业中位数并误杀同业标的。
                conn.execute("DELETE FROM risk_flags WHERE TRIM(COALESCE(major_event_text, '')) = ''")
                conn.execute(
                    """
                    UPDATE risk_flags
                    SET debt_ratio_pct = NULL,
                        industry_debt_median = NULL,
                        ok_debt = NULL,
                        goodwill_intangibles_pct = NULL,
                        ok_goodwill = NULL,
                        controller_pledge_pct = NULL,
                        ok_pledge = NULL,
                        negative_count = CASE
                            WHEN COALESCE(is_st, 0) != 0 OR COALESCE(has_major_event, 0) != 0 THEN 1
                            ELSE 0
                        END,
                        risk_level = CASE
                            WHEN COALESCE(is_st, 0) != 0 OR COALESCE(has_major_event, 0) != 0 THEN 'high'
                            ELSE NULL
                        END
                    """
                )

            update_assignments = ", ".join(
                (
                    "major_event_text = CASE WHEN TRIM(COALESCE(excluded.major_event_text, '')) != '' "
                    "THEN excluded.major_event_text ELSE COALESCE(risk_flags.major_event_text, '') END"
                )
                if col == "major_event_text"
                else f"{col} = excluded.{col}"
                for col in insert_cols
                if col != "ts_code"
            )
            conn.executemany(
                f'''INSERT INTO risk_flags ({", ".join(insert_cols)}, updated_at)
                    VALUES ({placeholders})
                    ON CONFLICT(ts_code) DO UPDATE SET {update_assignments}, updated_at = excluded.updated_at''',
                batch_params,
            )
    finally:
        conn.close()


# ===================== 主流程 =====================

class RiskScanBusy(RuntimeError):
    """Another process is already updating this user's risk snapshot."""


@contextmanager
def _risk_scan_lock(user_db_path):
    # API imports and scheduler/host workers may use separate module names or
    # processes. A lock beside the shared user DB covers all of those callers.
    try:
        import fcntl
    except ImportError:
        import sys as _sys
        _code_root = str(Path(__file__).resolve().parents[2])
        if _code_root not in _sys.path:
            _sys.path.insert(0, _code_root)
        from web.backend import file_lock as fcntl
    path = Path(user_db_path).resolve()
    with path.with_name(path.name + ".risk-scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RiskScanBusy("另一个风险扫描正在运行，请稍后重试") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _default_project_root() -> Path:
    env_root = os.environ.get("MIS_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def run_etl(
    base_path=None, user_db_path=None, sleep=0.3, max_stocks=0,
    skip_online=False, source=None, tushare_token="", pool_only=False,
    on_progress=None, market_db_path=None, tdx_local_dir=None,
    pledge_cache_path=None, use_pledge_cache_if_today=False, expand_universe=None,
) -> dict:
    """Refresh the user risk snapshot under a process-shared lock; market inputs stay read-only."""
    source = source or ("offline" if skip_online else "tdx")
    if source not in {"tdx", "offline", "akshare", "tushare"}:
        raise ValueError(f"Unsupported risk source: {source}")
    root = _default_project_root()
    user = Path(user_db_path or _resolve_user_db(str(root))).resolve()
    market = Path(market_db_path or root / "data/market.db").resolve()
    cache = Path(pledge_cache_path or root / "data/data_center/csdc-pledge-cache.json").resolve()
    protected = {market, (root / "data/market.db").resolve()}
    for target in (user, cache):
        if target.name == "market.db" or any(
            target == db or (target.exists() and db.exists() and target.samefile(db)) for db in protected
        ):
            raise ValueError("风险扫描禁止写入 market.db，请检查用户库及质押缓存路径")
    with _risk_scan_lock(user):
        return _run_etl_unlocked(
            base_path=base_path, user_db_path=str(user), sleep=sleep, max_stocks=max_stocks,
            skip_online=skip_online, source=source, tushare_token=tushare_token,
            pool_only=pool_only, on_progress=on_progress, market_db_path=str(market),
            tdx_local_dir=tdx_local_dir, pledge_cache_path=str(cache),
            use_pledge_cache_if_today=use_pledge_cache_if_today, expand_universe=expand_universe,
        )


def _run_etl_unlocked(
    base_path: str = None,
    user_db_path: str = None,
    sleep: float = 0.3,
    max_stocks: int = 0,
    skip_online: bool = False,
    source: str = None,          # "tdx" | "offline" | "akshare" | "tushare"
    tushare_token: str = "",
    pool_only: bool = False,     # True 时仅扫描活跃标的（优选池 ∪ 自选 ∪ 持仓）
    on_progress=None,            # callable(current, total)
    market_db_path: str = None,
    tdx_local_dir: str = None,
    pledge_cache_path: str = None,
    use_pledge_cache_if_today: bool = False,
    expand_universe: Optional[bool] = None,
) -> dict:
    """
    执行风险标记 ETL。

    source 参数控制财务数据来源：
      "tdx"      — 本地通达信 gpcw/.cod + 中登公司每周质押批量接口（默认，秒级、免 Token）
      "offline"  — 仅做 ST 检测，不抓财务数据
      "akshare"  — 通过 AkShare 抓取负债率/商誉（旧兼容通道）
      "tushare"  — 通过 Tushare 抓取三项指标（旧兼容通道，需 Token）
    """
    if source is None:
        source = "offline" if skip_online else "tdx"

    project_root = str(_default_project_root())
    default_base_path = os.path.join(project_root, "stock_industry_base.csv")
    if base_path is None:
        base_path = default_base_path
    if user_db_path is None:
        user_db_path = _resolve_user_db(project_root)
    if market_db_path is None:
        market_db_path = os.path.join(project_root, "data", "market.db")
    if tdx_local_dir is None:
        tdx_local_dir = os.path.join(project_root, "data", "tdx_local")
    if pledge_cache_path is None:
        pledge_cache_path = os.path.join(project_root, "data", "data_center", "csdc-pledge-cache.json")

    df = pd.read_csv(base_path, dtype=str).fillna("")
    df["ts_code"] = df["ts_code"].astype(str)
    print(f"基表标的数: {len(df)}")

    df = df[~df["ts_code"].str.endswith(".BJ")].copy()
    print(f"排除北交所后: {len(df)}")

    pool_codes: Optional[set[str]] = None
    if pool_only:
        try:
            pool_codes = set()
            with closing(_ro_connect(user_db_path)) as conn_pool:
                for sql in (
                    "SELECT ts_code FROM stock_pool",
                    "SELECT ts_code FROM watchlist_stocks WHERE removed_at IS NULL",
                    "SELECT ts_code FROM holdings WHERE quantity > 0",
                ):
                    try:
                        pool_codes.update(row[0] for row in conn_pool.execute(sql).fetchall() if row[0])
                    except sqlite3.Error:
                        pass
            if source != "tdx":
                df = df[df["ts_code"].isin(pool_codes)].copy()
                print(f"仅扫描优选池+自选+持仓: {len(df)} 只")
        except Exception as e:
            print(f"警告: 读取活跃标的集合失败（{e}），扫描全量标的")
            pool_codes = None

    if max_stocks > 0 and source != "tdx":
        df = df.head(max_stocks)
        print(f"限制处理数: {max_stocks}")

    fetch_ok = {"debt_ratio_pct": 0, "goodwill_intangibles_pct": 0, "controller_pledge_pct": 0}
    fetch_err_sample: dict[str, str] = {}
    warnings: list[str] = []
    pledge_trade_date: Optional[str] = None
    pledge_source = source
    print(f"数据来源: {source}")

    if source == "tdx":
        as_of = sh_date_str()
        daily_status = _load_tdx_daily_status(market_db_path, user_db_path)
        active_codes = daily_status["active_codes"]
        is_default_base = Path(base_path).resolve() == Path(default_base_path).resolve()
        should_expand = is_default_base if expand_universe is None else bool(expand_universe)
        df_universe = _prepare_tdx_universe(df, daily_status, allow_expand=should_expand)

        fin_map = _load_tdx_balance_sheet_risk(tdx_local_dir, market_db_path, as_of=as_of)
        pledge_map, pledge_trade_date, pledge_source, pledge_warnings = fetch_csdc_pledge_map(
            pledge_cache_path,
            user_db_path,
            use_pledge_cache_if_today=use_pledge_cache_if_today,
        )
        warnings.extend(pledge_warnings)

        has_full_market_day = len(active_codes) >= 4000
        is_full_pledge_snapshot = pledge_source in ("csdc_online", "cache_today")
        if not has_full_market_day:
            warnings.append("缺少完整当日在市股票池，退市状态待核实")

        records = []
        total_universe = len(df_universe)
        for idx, (_, row) in enumerate(df_universe.iterrows()):
            ts_code = row["ts_code"]
            name = row["name"]
            industry = row["industry"]
            is_active = (not has_full_market_day) or (ts_code in active_codes)
            st = is_st_name(name)
            fin = fin_map.get(ts_code, {})
            debt_val = fin.get("debt_ratio_pct")
            gw_val = fin.get("goodwill_intangibles_pct")

            if pledge_map is not None:
                if ts_code in pledge_map:
                    pledge_val = pledge_map[ts_code]
                elif is_full_pledge_snapshot and is_active:
                    pledge_val = 0.0
                else:
                    pledge_val = None
            else:
                pledge_val = None

            records.append({
                "ts_code": ts_code,
                "name": name,
                "industry": industry,
                "debt_ratio_pct": debt_val,
                "goodwill_intangibles_pct": gw_val,
                "controller_pledge_pct": pledge_val,
                "is_st": 1 if st else 0,
                "has_major_event": 1 if (st or not is_active) else 0,
            })
            if on_progress and total_universe > 0 and ((idx + 1) % 200 == 0 or idx + 1 == total_universe):
                on_progress(idx + 1, total_universe)

        df_all = pd.DataFrame(records)
        if df_all.empty:
            msg = "标的列表为空，无可扫描标的"
            return {
                "total": 0, "high": 0, "medium": 0, "low": 0,
                "source": source, "pool_only": pool_only,
                "pledge_trade_date": pledge_trade_date, "pledge_source": pledge_source,
                "fetch_stats": fetch_ok, "fetch_errors": fetch_err_sample,
                "warnings": warnings, "message": msg,
            }

        df_all["debt_ratio_pct_num"] = pd.to_numeric(df_all["debt_ratio_pct"], errors="coerce")
        active_mask = pd.Series(True, index=df_all.index)
        if has_full_market_day:
            active_mask = df_all["ts_code"].isin(active_codes)
        industry_medians = df_all.loc[active_mask].groupby("industry")["debt_ratio_pct_num"].median()
        global_median = safe_float(df_all.loc[active_mask, "debt_ratio_pct_num"].median())
        df_all["industry_debt_median"] = df_all["industry"].map(industry_medians)
        if global_median is not None:
            missing_med = df_all["industry_debt_median"].isna() | (df_all["industry"] == "未分类") | (df_all["industry"] == "")
            df_all.loc[missing_med, "industry_debt_median"] = global_median

        df_result = df_all[df_all["ts_code"].isin(pool_codes)].copy() if (pool_only and pool_codes is not None) else df_all
        if max_stocks > 0:
            df_result = df_result.head(max_stocks).copy()

        total = len(df_result)
        if total == 0:
            msg = "优选池为空，无可扫描标的（请先执行选股扫描）" if pool_only else "标的列表为空，无可扫描标的"
            return {
                "total": 0, "high": 0, "medium": 0, "low": 0,
                "source": source, "pool_only": pool_only,
                "pledge_trade_date": pledge_trade_date, "pledge_source": pledge_source,
                "fetch_stats": fetch_ok, "fetch_errors": fetch_err_sample,
                "warnings": warnings, "message": msg,
            }

        for col in fetch_ok:
            fetch_ok[col] = int(pd.to_numeric(df_result[col], errors="coerce").notna().sum())
    else:
        # 初始化 Tushare Pro（仅旧兼容 source=tushare 时）
        ts_pro = None
        if source == "tushare":
            if not tushare_token:
                tushare_token = os.environ.get("TUSHARE_TOKEN", "")
            if not tushare_token:
                raise ValueError("source=tushare 需提供 TUSHARE_TOKEN 环境变量或 tushare_token 参数")
            try:
                import tushare as ts_lib
                ts_pro = ts_lib.pro_api(tushare_token, timeout=60)
                print(f"Tushare Pro 已初始化，准备扫描 {len(df)} 只")
            except Exception as e:
                raise RuntimeError(f"Tushare 初始化失败: {e}")

        records = []
        total = len(df)
        if total == 0:
            msg = "优选池为空，无可扫描标的（请先执行选股扫描）" if pool_only else "标的列表为空，无可扫描标的"
            print(f"⚠ {msg}")
            return {
                "total": 0, "high": 0, "medium": 0, "low": 0,
                "source": source, "pool_only": pool_only,
                "fetch_stats": fetch_ok, "fetch_errors": fetch_err_sample,
                "warnings": warnings, "message": msg,
            }

        for idx, (_, row) in enumerate(df.iterrows()):
            ts_code = row["ts_code"]
            name = row.get("name", "")
            industry = row.get("tdx_l1", row.get("anchor_industry", ""))
            code6 = ts_code_to_plain(ts_code)
            market = "sh" if ts_code.endswith(".SH") else "sz"
            st = is_st_name(name)

            rec = {
                "ts_code": ts_code,
                "name": name,
                "industry": industry,
                "debt_ratio_pct": None,
                "goodwill_intangibles_pct": None,
                "controller_pledge_pct": None,
                "is_st": 1 if st else 0,
                "has_major_event": 1 if st else 0,
            }

            if (idx + 1) % 50 == 0 or idx == 0:
                print(f"  处理中: {idx + 1}/{total} ({ts_code} {name})")
            if on_progress and (idx + 1) % 5 == 0:
                on_progress(idx + 1, total)

            if source == "akshare" and ak is not None:
                indicators = fetch_balance_sheet_indicators(code6, sleep=sleep)
                if indicators:
                    rec["debt_ratio_pct"] = indicators.get("debt_ratio_pct")
                detail = fetch_balance_sheet_detail(code6, market, sleep=sleep)
                if detail:
                    rec["goodwill_intangibles_pct"] = detail.get("goodwill_intangibles_pct")
            elif source == "tushare" and ts_pro is not None:
                fin = fetch_financials_tushare(ts_code, ts_pro, sleep=sleep if sleep else 0.15)
                rec["debt_ratio_pct"] = fin["debt_ratio_pct"]
                rec["goodwill_intangibles_pct"] = fin["goodwill_intangibles_pct"]
                rec["controller_pledge_pct"] = fin["controller_pledge_pct"]
                for col in fetch_ok:
                    if fin.get(col) is not None:
                        fetch_ok[col] += 1
                for err in fin.get("_errors", []):
                    col_key = err.split(":")[0]
                    if col_key not in fetch_err_sample:
                        fetch_err_sample[col_key] = err

            records.append(rec)

        df_result = pd.DataFrame(records)
        df_result["debt_ratio_pct_num"] = pd.to_numeric(df_result["debt_ratio_pct"], errors="coerce")
        industry_medians = df_result.groupby("industry")["debt_ratio_pct_num"].median()
        df_result["industry_debt_median"] = df_result["industry"].map(industry_medians)

    # ========== 判定三负 ==========
    df_result["ok_debt"] = pd.Series(1, index=df_result.index, dtype=object)
    mask_debt = (
        df_result["debt_ratio_pct_num"].notna()
        & df_result["industry_debt_median"].notna()
        & (df_result["debt_ratio_pct_num"] > df_result["industry_debt_median"])
    )
    df_result.loc[mask_debt, "ok_debt"] = 0
    df_result.loc[df_result["debt_ratio_pct_num"].isna() | df_result["industry_debt_median"].isna(), "ok_debt"] = None

    df_result["ok_goodwill"] = pd.Series(1, index=df_result.index, dtype=object)
    gw_pct = pd.to_numeric(df_result["goodwill_intangibles_pct"], errors="coerce")
    df_result.loc[gw_pct > 30, "ok_goodwill"] = 0
    df_result.loc[gw_pct.isna(), "ok_goodwill"] = None

    df_result["ok_pledge"] = pd.Series(1, index=df_result.index, dtype=object)
    pledge_pct = pd.to_numeric(df_result["controller_pledge_pct"], errors="coerce")
    df_result.loc[pledge_pct > 30, "ok_pledge"] = 0
    df_result.loc[pledge_pct.isna(), "ok_pledge"] = None

    # ========== 汇总风险等级 ==========
    df_result["negative_count"] = (
        df_result["ok_debt"].eq(0).astype(int)
        + df_result["ok_goodwill"].eq(0).astype(int)
        + df_result["ok_pledge"].eq(0).astype(int)
        + df_result[["is_st", "has_major_event"]].max(axis=1)
    ).astype(int)

    def calc_risk_level(row):
        if row["is_st"] or row["has_major_event"]:
            return "high"
        if row["negative_count"] >= 2:
            return "high"
        if row["negative_count"] == 1:
            return "medium"
        if any(pd.isna(row[col]) for col in ("ok_debt", "ok_goodwill", "ok_pledge")):
            return None
        return "low"

    df_result["risk_level"] = df_result.apply(calc_risk_level, axis=1)

    unknown_count = int(df_result["risk_level"].isna().sum())
    missing_counts = {col: int(pd.to_numeric(df_result[col], errors="coerce").isna().sum()) for col in fetch_ok}
    if any(missing_counts.values()):
        warnings.append("风险指标缺失待核实：" + " / ".join(f"{label} {missing_counts[col]} 只" for col, label in (
            ("debt_ratio_pct", "负债率"), ("goodwill_intangibles_pct", "商誉无形资产"), ("controller_pledge_pct", "质押率"))))
    _write_risk_flags_db(user_db_path, df_result, pool_only=pool_only or max_stocks > 0)

    n_high = int((df_result["risk_level"] == "high").sum())
    n_medium = int((df_result["risk_level"] == "medium").sum())
    n_low = int((df_result["risk_level"] == "low").sum())

    print(f"\n✅ 风险标记完成 ({source}): {len(df_result)} 只")
    print(f"   高风险: {n_high}  |  中风险: {n_medium}  |  低风险: {n_low}")
    if warnings:
        for w in warnings:
            print(f"   ⚠ {w}")

    if source == "tushare" and total > 0:
        print(f"\n📊 Tushare 抓取成功率（共 {total} 只）:")
        for col, label in [
            ("debt_ratio_pct", "负债率"),
            ("goodwill_intangibles_pct", "商誉占比"),
            ("controller_pledge_pct", "质押率"),
        ]:
            n = fetch_ok[col]
            pct = round(n / total * 100)
            sample_err = fetch_err_sample.get(col, "")
            warn = f"  ⚠ 首条错误: {sample_err}" if n == 0 and sample_err else ""
            print(f"   {label}: {n}/{total} ({pct}%){warn}")

    return {
        "total": len(df_result),
        "high": n_high,
        "medium": n_medium,
        "low": n_low,
        "unknown": unknown_count,
        "source": source,
        "pool_only": pool_only,
        "pledge_trade_date": pledge_trade_date,
        "pledge_source": pledge_source,
        "fetch_stats": fetch_ok,
        "fetch_errors": fetch_err_sample,
        "warnings": warnings,
    }


# ===================== CLI =====================

def main():
    parser = argparse.ArgumentParser(description="风险标记 ETL — 三负 + 一重大")
    parser.add_argument("--base", default=None, help="stock_industry_base.csv 路径")
    parser.add_argument("--db", default=None, help="user_data.db 路径")
    parser.add_argument("--sleep", type=float, default=0.3, help="API 请求间隔 (秒)")
    parser.add_argument("--max", type=int, default=0, help="最大处理数量 (0=全部)")
    parser.add_argument("--skip-online", action="store_true", help="跳过在线抓取，仅做 ST 检测（同 --source offline）")
    parser.add_argument("--source", default=None, choices=["tdx", "offline", "akshare", "tushare"],
                        help="数据来源: tdx(默认)|offline|akshare|tushare")
    parser.add_argument("--token", default="", help="Tushare Token（也可通过 TUSHARE_TOKEN 环境变量传入）")
    parser.add_argument("--pool-only", action="store_true", help="只扫描优选池+自选+持仓里的标的")
    args = parser.parse_args()

    run_etl(
        base_path=args.base,
        user_db_path=args.db,
        sleep=args.sleep,
        max_stocks=args.max,
        skip_online=args.skip_online,
        source=args.source,
        tushare_token=args.token,
        pool_only=args.pool_only,
    )


if __name__ == "__main__":
    main()
