# -*- coding: utf-8 -*-
from fastapi import APIRouter, HTTPException
from typing import Optional
import os
import math
import json
import pandas as pd
import sys
import numpy as np
from copy import deepcopy

# Add project root to sys.path
from web.backend.config import PROJECT_ROOT, MARKET_DB_PATH, USER_DB_PATH, resolve_bundled_path

try:
    import build_portfolio
except ModuleNotFoundError:
    scoring_dir = resolve_bundled_path("scripts", "scoring")
    if scoring_dir not in sys.path:
        sys.path.append(scoring_dir)
    import build_portfolio
from web.backend.api.upload import UPLOAD_DIR
from web.backend.utils import normalize_code, valid_float, dict_factory, calc_roe_ttm
from web.backend.services.fx_rates import get_hkd_cny_rate, is_hk_rmb_counter, to_cny_factor
from concurrent.futures import ThreadPoolExecutor
import datetime
import logging
import threading
import time

logger = logging.getLogger(__name__)

router = APIRouter()

_INDUSTRY_BASE_CACHE = {
    "mtime": None,
    "map": {},
}

_SCORING_CONFIG_CACHE = {
    "mtime": None,
    "config": None,
}

_ALL_L1_INDUSTRIES_CACHE = {
    "mtime": None,
    "items": [],
}

_HOLDINGS_RESPONSE_CACHE = {}


def _rise_from_low(price, low):
    """Relative rise uses the absolute adjusted low; zero/missing lows are unavailable."""
    try:
        price, low = float(price), float(low)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or not math.isfinite(low) or price <= 0 or low == 0:
        return None
    return round((price - low) / abs(low) * 100, 2)


def _decide_suggestion(
    *,
    valuation_actionable: bool,
    is_cleared: bool,
    quantity: float,
    target_weight: float,
    actual_weight: float,
    pe_is_loss: bool,
    score,
    pb,
    pe,
    l1_actual: float,
    sector_cap: float,
    cost: float,
    price: float,
    yearly_growth,
) -> tuple:
    """买卖建议判定，严格对齐《大数投资》原著纪律。返回 (suggestion, reason)。

    优先级：估值不可用 → None；已清仓/空仓 → HOLD（不参与买卖建议）；
    距1年低点涨 ≥100% → SELL{N}（原著减半卖出线，每翻倍再减一份）。
    BUY 必须同时满足五项纪律：
      1) 有加仓空间：target > actual*1.2
      2) 非亏损股（TTM归母净利润>0）
      3) 评分≥70 且 0<PB<2 且 PE缺失或<20
      4) 一级行业未超配（l1_actual < sector_cap）
      5) 不追涨/降成本：现价≤成本，或距1年低点涨幅≤20%
    其余一律 HOLD——已取消旧机械再平衡线 target < actual*0.8 → SELL，
    防止底部割肉和小涨误卖。reason 供前端悬停展示决策依据。
    """
    if not valuation_actionable:
        return None, "估值数据暂不可用"
    # 空仓行固定 HOLD：不参与买卖建议（目标权重已在源头清零）
    if is_cleared or quantity <= 0:
        return "HOLD", "已清仓"
    rise = yearly_growth if yearly_growth is not None else 0.0
    if rise >= 100:
        return f"SELL{int(rise // 100)}", f"距1年低点涨 {rise:.1f}%（≥100%），触发原著减半卖出线"
    has_room = target_weight > actual_weight * 1.2
    not_loss = not pe_is_loss
    valuation_ok = (
        score is not None and score >= 70
        and pb is not None and 0 < pb < 2.0
        and (pe is None or pe < 20.0)
    )
    industry_ok = l1_actual < sector_cap
    no_chase = (cost > 0 and price <= cost) or (yearly_growth is not None and yearly_growth <= 20.0)
    if has_room and not_loss and valuation_ok and industry_ok and no_chase:
        return "BUY", "符合大数加仓标准：低估高分、行业未超配且处于降成本/低位区间"
    if l1_actual >= sector_cap:
        reason = f"一级行业超配 ({l1_actual * 100:.1f}% ≥ 5%)，暂停加仓"
    elif pe_is_loss:
        reason = "亏损股（TTM净利润≤0），不加仓、不止损"
    elif not has_room:
        reason = "当前仓位已接近或达到目标权重，耐心持有"
    elif not valuation_ok:
        reason = "评分/估值未达买入标准（需评分≥70、PB<2、PE<20）"
    else:
        reason = "现价高于成本且距1年低点涨超20%，不追涨、耐心持有"
    return "HOLD", reason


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


def _get_latest_holdings_file_mtime(account_id: str):
    acc_dir = os.path.join(UPLOAD_DIR, "holdings", account_id)
    if not os.path.isdir(acc_dir):
        return None
    try:
        files = sorted(os.listdir(acc_dir), reverse=True)
    except OSError:
        return None
    if not files:
        return None
    return _safe_mtime(os.path.join(acc_dir, files[0]))


def _get_holdings_cache_key(account_id: str):
    from web.backend.services import production_market
    from web.backend.services import current_pb
    from web.backend.api.quotes import _quote_cache
    try:
        daily_token = production_market.cache_token()
    except (HTTPException, ValueError, OSError):
        daily_token = ('daily_unavailable',)
    try:
        pb_token = current_pb.cache_token()
    except (HTTPException, ValueError, OSError):
        pb_token = ('current_pb_unavailable',)
    industry_base_path = _resolve_industry_base_path()
    return (
        daily_token,
        pb_token,
        tuple(sorted((code, q.get('price'), q.get('change_pct'), q.get('quote_time'), q.get('time')) for code, q in list(_quote_cache.items()))),
        account_id,
        _db_cache_mtime(USER_DB_PATH),
        _db_cache_mtime(MARKET_DB_PATH),
        _safe_mtime(os.path.join(PROJECT_ROOT, "config", "scoring.yaml")),
        industry_base_path,
        _safe_mtime(industry_base_path),
        _get_latest_holdings_file_mtime(account_id),
    )


def _resolve_industry_base_path() -> str:
    """优先使用已提交的不可变行业发布 CSV，未同步过时回退根目录 stock_industry_base.csv。"""
    default_path = os.path.join(PROJECT_ROOT, "stock_industry_base.csv")
    try:
        from web.backend.api.market import resolve_committed_industry_csv
        resolved = resolve_committed_industry_csv(default_path)
        if resolved and os.path.isfile(resolved):
            return resolved
    except Exception:
        pass
    return default_path


def _get_industry_base_map() -> dict:
    """按文件路径与 mtime 缓存行业基准 CSV，避免每次请求都重读 5000+ 行。"""
    base_path = _resolve_industry_base_path()
    if not os.path.isfile(base_path):
        return {}

    try:
        mtime = (base_path, os.path.getmtime(base_path))
    except OSError:
        return {}

    if _INDUSTRY_BASE_CACHE["mtime"] == mtime and _INDUSTRY_BASE_CACHE["map"]:
        return _INDUSTRY_BASE_CACHE["map"]

    ind_map: dict = {}
    try:
        df_base = pd.read_csv(base_path, dtype=str)
        for _, r in df_base.iterrows():
            code = r.get("ts_code", "")
            if not code:
                continue
            ind_map[code] = {
                "tdx_l1": r.get("tdx_l1", "") or "",
                "tdx_l2": r.get("tdx_l2", "") or "",
                "anchor_industry": r.get("anchor_industry", "") or r.get("tdx_l2", "") or "",
                "name": r.get("name", "") or "",
            }
    except Exception:
        return {}

    _INDUSTRY_BASE_CACHE["mtime"] = mtime
    _INDUSTRY_BASE_CACHE["map"] = ind_map
    return ind_map


def _get_scoring_config():
    """按文件 mtime 缓存 scoring.yaml，避免持仓页每次都重新解析 YAML。"""
    config_path = os.path.join(PROJECT_ROOT, "config", "scoring.yaml")
    try:
        mtime = os.path.getmtime(config_path)
    except OSError:
        return build_portfolio.load_yaml(config_path)

    cached = _SCORING_CONFIG_CACHE
    if cached["mtime"] == mtime and cached["config"] is not None:
        return cached["config"]

    cfg = build_portfolio.load_yaml(config_path)
    cached["mtime"] = mtime
    cached["config"] = cfg
    return cfg


def _get_all_l1_industries() -> list[str]:
    base_path = _resolve_industry_base_path()
    try:
        mtime = (base_path, os.path.getmtime(base_path))
    except OSError:
        return []

    cached = _ALL_L1_INDUSTRIES_CACHE
    if cached["mtime"] == mtime and cached["items"]:
        return cached["items"]

    items: list[str] = []
    try:
        df_base = pd.read_csv(base_path, dtype=str, encoding="utf-8-sig")
        items = [x for x in df_base["tdx_l1"].dropna().unique().tolist() if str(x).strip()]
    except Exception:
        return []

    cached["mtime"] = mtime
    cached["items"] = items
    return items


def _resolve_market_ts_code(ts_code: str) -> str:
    """
    将持仓代码映射为 market.db 中更可能存在的行情代码。

    港股通持仓可能保存 WR 代码，例如：
      81810.HK -> 01810.HK
      83690.HK -> 03690.HK
      89988.HK -> 09988.HK
    """
    code = str(ts_code or "").strip().upper()
    if not code.endswith(".HK"):
        return code
    plain = code.split(".")[0]
    if len(plain) == 5 and plain[0] in ("8", "9"):
        return f"0{plain[1:]}.HK"
    return code


def _is_hk_wr_code(ts_code: str) -> bool:
    code = str(ts_code or "").strip().upper()
    return code.endswith(".HK") and _resolve_market_ts_code(code) != code


def _default_hk_industry_info(ts_code: str) -> dict:
    code = str(ts_code or "").strip().upper()
    if code.endswith(".HK"):
        return {
            "tdx_l1": "港股",
            "tdx_l2": "港股",
            "anchor_industry": "港股",
        }
    return {}


def _calendar_window_start_expr(years: int) -> str:
    """
    生成 SQLite 日期表达式：
    以全市场最新交易日为区间终点，按自然日回溯 N 年，起点采用开区间：
      latest_date = 2026-04-16 -> 1 年窗口从 2025-04-17 开始
    """
    return f"date((SELECT MAX(trade_date) FROM daily_price), '-{years} year', '+1 day')"


def _call_prod_reference_prices(production_market, query_codes, *, read_only: bool = False):
    """仅对签名反射做兼容探测，绝不吞掉实际调用期的 TypeError/ValueError 而重试丢弃 read_only。"""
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
    except (ValueError, TypeError):
        kwargs = {"read_only": read_only, "isolate_missing": True}
    return fn(query_codes, **kwargs)


def _load_market_data_from_db(ts_codes: list, *, read_only: bool = False) -> pd.DataFrame:
    """从 market.db 直接查询市场数据，替代 market_enriched.csv。
    返回列：ts_code, tdx_l1, tdx_l2, anchor_industry,
             pb, pe_ttm, latest, low_252d, rise_from_1y_low_pct
    行业三级体系（同 incon.dat）：
      tdx_l1 = 大类（T01: 能源/材料/...）
      tdx_l2 = 中类（T0101: 银行/煤炭/...）  ← 用于锚定PB评分
      anchor_industry = tdx_l2 经别名标准化后的名称
    """
    from web.backend.database import get_market_db

    if not ts_codes:
        return pd.DataFrame(columns=[
            "ts_code", "tdx_l1", "tdx_l2", "anchor_industry",
            "pb", "pe_ttm", "latest", "low_252d", "rise_from_1y_low_pct",
            "low_756d", "rise_from_3y_low_pct", "low_all", "rise_from_all_low_pct"
        ])

    # 1. 行业数据 — 从 stock_industry_base.csv（tdx_l1/l2/anchor_industry）
    ind_map = _get_industry_base_map()  # ts_code -> {tdx_l1, tdx_l2, anchor_industry}

    # 2. 价格与近 1/3 年自然日低点 + PB/PE — 从 market.db
    resolved_by_original = {code: _resolve_market_ts_code(code) for code in ts_codes}
    query_codes = list(dict.fromkeys(resolved_by_original.values()))
    price_data: dict = {}
    pb_pe_data: dict = {}
    placeholders = ",".join("?" * len(query_codes))

    from web.backend.services import production_market
    unified=bool(production_market.policy().get('canonical_valuation'))
    legacy_codes=[code for code in query_codes if not (unified and production_market.ordinary(code))]
    placeholders=','.join('?' for _ in legacy_codes)
    with get_market_db() as conn:
        if conn is not None and legacy_codes:
            # 最新收盘价 + 按自然日窗口计算的 1/3 年低点
            try:
                one_year_start_expr = _calendar_window_start_expr(1)
                three_year_start_expr = _calendar_window_start_expr(3)
                value_rows = ",".join(["(?)"] * len(legacy_codes))
                rows = conn.execute(f"""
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
                """, legacy_codes).fetchall()
                for r in rows:
                    price_data[r[0]] = {
                        "latest":   r[1] or 0.0,
                        "low_252d": r[2] or 0.0,
                        "low_756d": r[3] or 0.0,
                        "low_all":  r[4] or 0.0,
                    }
            except Exception as e:
                logger.warning(f"market.db price query failed: {e}")

            # PB/PE — 优先 daily_valuation（估算当前值），回退 daily_snapshot
            # 估算公式：bvps = val_close / val_pb → est_pb = current_close / bvps
            try:
                rows = conn.execute(f"""
                    WITH latest_dv AS (
                        -- 每只股票取 trade_date 最大的那一行（原 GROUP BY + HAVING 写法
                        -- 在 SQLite 中对 bare column 取值未定义，不保证拿到最新行）
                        SELECT dv.ts_code, dv.pb, dv.pe_ttm, dv.trade_date
                        FROM daily_valuation dv
                        INNER JOIN (
                            SELECT ts_code, MAX(trade_date) AS max_date
                            FROM daily_valuation
                            WHERE ts_code IN ({placeholders})
                            GROUP BY ts_code
                        ) m ON dv.ts_code = m.ts_code AND dv.trade_date = m.max_date
                    )
                    SELECT lv.ts_code, lv.pb, lv.pe_ttm, lv.trade_date, dp.close AS val_close
                    FROM latest_dv lv
                    LEFT JOIN daily_price dp
                           ON lv.ts_code = dp.ts_code AND lv.trade_date = dp.trade_date
                """, legacy_codes).fetchall()
                for r in rows:
                    ts, val_pb, val_pe, val_date, val_close = r[0], r[1], r[2], r[3], r[4]
                    cur = price_data.get(ts, {}).get("latest")
                    if val_pb and val_close and cur and val_close > 0:
                        pb_pe_data[ts] = {
                            "pb":     round(cur * val_pb / val_close, 3),
                            "pe_ttm": round(cur * val_pe / val_close, 2) if val_pe else None,
                            "pb_source": "est",  # 标记为估算值
                        }
                    elif val_pb:
                        pb_pe_data[ts] = {"pb": round(val_pb, 3), "pe_ttm": round(val_pe, 2) if val_pe else None, "pb_source": "val"}
            except Exception as e:
                logger.warning(f"daily_valuation PB/PE query failed: {e}")

            # 对 daily_valuation 中没有数据的股票，回退 daily_snapshot
            missing = [c for c in legacy_codes if c not in pb_pe_data]
            if missing:
                mp = ",".join("?" * len(missing))
                try:
                    rows = conn.execute(f"""
                        SELECT ds.ts_code, ds.pb, ds.pe_ttm
                        FROM daily_snapshot ds
                        WHERE ds.ts_code IN ({mp})
                          AND ds.trade_date = (
                              SELECT MAX(trade_date) FROM daily_snapshot WHERE ts_code = ds.ts_code
                          )
                    """, missing).fetchall()
                    for r in rows:
                        if r[1]:  # pb not null/zero
                            pb_pe_data[r[0]] = {"pb": r[1], "pe_ttm": r[2], "pb_source": "snap"}
                except Exception:
                    pass

    from web.backend.services import production_market
    if production_market.enabled():
        try:
            price_data.update(_call_prod_reference_prices(production_market, query_codes, read_only=read_only))
        except HTTPException:
            # Legacy lows may use another adjustment basis. Do not present them
            # as accepted local references when the daily dataset is unavailable.
            for code in query_codes:
                if production_market.ordinary(code):
                    price_data.setdefault(code, {}).update(
                        low_252d=None, low_756d=None, low_all=None,
                        source_warning='adjusted_reference_unavailable')

    from web.backend.services.holding_prices import live_prices
    # 实时价请求同时包含原始持仓码（8xxxx.HK 人民币柜台，腾讯直查即返回 CNY 价）
    # 与解析后的行情码（0xxxx.HK），保证双柜台两侧都能拿到各自的最优报价。
    quote_codes = list(dict.fromkeys([*ts_codes, *query_codes]))
    quotes = live_prices(quote_codes)
    from web.backend.services import current_pb
    current_financials = current_pb.financials(query_codes)

    unified_values={}
    if unified:
        from web.backend.services import valuation_data
        with get_market_db() as conn:
            if conn is not None:
                conn.row_factory=__import__('sqlite3').Row
                requested=[c for c in query_codes if production_market.ordinary(c)]
                valuation_day=production_market.as_of_day()
                unified_values=valuation_data.results(conn,requested,valuation_day)
                # 停牌股（pe_status='no_trade'）回退：取该股最近一条有效估值/亏损状态记录。
                # 全市场仅约 7 只停牌，逐只参数化补查（走主键前缀），不扫描大表。
                suspended=[c for c,v in unified_values.items() if v.get('pe_status')=='no_trade']
                if suspended and conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_valuation'").fetchone():
                    for code in suspended:
                        try:
                            prev=conn.execute(
                                "SELECT pe_ttm,close,pe_status,details FROM market_valuation"
                                " WHERE ts_code = ? AND trade_date <= ? AND pe_status IN ('verified','not_applicable')"
                                " ORDER BY trade_date DESC LIMIT 1",(code,valuation_day)).fetchone()
                            if prev is None:
                                continue
                            previous_details=json.loads(prev['details'] or '{}')
                            current_details=unified_values[code].get('details',{})
                            current_period=current_financials.get(code,{}).get('pb_period_end') or current_details.get('period_end')
                            if current_period and previous_details.get('period_end')!=current_period:
                                continue
                            profit=current_details.get('parent_profit_ttm')
                            if profit is not None and previous_details.get('parent_profit_ttm')!=profit:
                                continue
                        except Exception as e:
                            logger.warning(f"market_valuation suspended PE fallback failed for {code}: {e}")
                            continue
                        if prev is not None:
                            unified_values[code]['_suspended_pe_fallback']=dict(prev)

    # 3. 组装 DataFrame
    records = []
    for ts_code in ts_codes:
        market_code = resolved_by_original.get(ts_code, ts_code)
        p = price_data.get(market_code, {})
        quote = quotes.get(market_code, {})
        # 双柜台修正：8xxxx.HK 人民币柜台持仓借用 0xxxx.HK 的行情（latest 与
        # 1/3/全历史低点均为 HKD 报价）时，必须整体按汇率折算成 CNY，
        # 否则会用 CNY 实时价去减 HKD 计价的历史低点，涨幅/低点全部失真。
        if market_code != ts_code and is_hk_rmb_counter(ts_code):
            fx = get_hkd_cny_rate()
            p = {k: (v * fx if k in ("latest", "low_252d", "low_756d", "low_all")
                     and isinstance(v, (int, float)) and v else v)
                 for k, v in p.items()}
            # 实时价优先级：人民币柜台直查（腾讯 hk8xxxx）本身就是精确 CNY 价，
            # 直接使用不乘汇率；仅当无直查报价时才回退借用港币柜台实时价并乘 fx。
            direct_quote = quotes.get(ts_code) or {}
            try:
                direct_price = float(direct_quote.get("price") or 0)
            except (TypeError, ValueError):
                direct_price = 0.0
            if direct_price > 0:
                quote = {**direct_quote, "price": direct_price}
            elif quote.get("price"):
                try:
                    quote = {**quote, "price": float(quote["price"]) * fx}
                except (TypeError, ValueError):
                    pass
        latest_for_range = p.get("latest", 0.0)
        latest = quote.get('price', latest_for_range)
        low_252d = p.get("low_252d") or 0.0
        low_756d = p.get("low_756d") or 0.0
        low_all  = p.get("low_all") or 0.0
        rise_1y = _rise_from_low(latest, low_252d)
        rise_3y = _rise_from_low(latest, low_756d)
        rise_all = _rise_from_low(latest, low_all)
        vp = dict(pb_pe_data.get(market_code, {}))
        financial = current_financials.get(market_code, {})
        if financial:
            financial=current_pb.evaluate(financial,latest,quote)
            vp.update(pb=financial['pb'], pb_source=financial['pb_source'])
        if unified and production_market.ordinary(market_code):
            valuation=unified_values.get(market_code,{})
            pe=valuation.get('pe_ttm');close=valuation.get('close')
            vp['pe_ttm']=pe*latest/close if pe is not None and close and latest else None
            # 当日结果缺失（{}）视为 pending_calculation，绝不因缺键误判为 verified/亏损
            vp['pe_warning']=valuation.get('details',{}).get('pe_warning') or (None if valuation.get('pe_status')=='verified' else valuation.get('pe_status','pending_calculation'))
            if valuation and financial and valuation.get('details',{}).get('period_end')!=financial.get('pb_period_end'):
                vp['pe_ttm']=None;vp['pe_warning']='new_report_pending_calculation'
            # 停牌回退：verified 回填最近一条有效 PE（按现价折算），not_applicable 标记亏损，
            # 避免停牌股因 pe_ttm 缺失被误当“PE 缺失回退纯 PB”而拿到虚高胜算。
            fb=valuation.get('_suspended_pe_fallback')
            if valuation.get('pe_status')=='no_trade' and vp.get('pe_warning')!='new_report_pending_calculation':
                # 停牌期间新披露亏损时，即使旧 PE 不可复用，也不能回退纯 PB 胜算。
                profit=valuation.get('details',{}).get('parent_profit_ttm')
                if isinstance(profit,(int,float)) and math.isfinite(profit) and profit<=0:
                    vp['pe_warning']='not_applicable'
                if fb:
                    vp['pe_ttm']=None
                    if fb['pe_status']=='not_applicable':
                        vp['pe_warning']='not_applicable'
                    try:
                        pe_val,latest_f,close_f=float(fb.get('pe_ttm')),float(latest),float(fb.get('close'))
                        if all(math.isfinite(v) for v in (pe_val,latest_f,close_f)) and latest_f>0 and close_f>0:
                            scaled_pe=pe_val*latest_f/close_f
                            if math.isfinite(scaled_pe):
                                vp['pe_ttm']=round(scaled_pe,2)
                                if fb['pe_status']=='verified':
                                    vp['pe_warning']=None
                    except (TypeError,ValueError,OverflowError):
                        pass
        # 港股兜底：market.db 无 .HK 估值，用腾讯实时行情自带的 pb / pe_ttm 补齐；
        # WR 人民币柜台（8xxxx.HK）同时查原代码与解析后的底层代码缓存。
        if str(ts_code).upper().endswith(".HK") and (not vp.get("pb") or vp.get("pe_ttm") is None):
            for q in (quotes.get(ts_code), quotes.get(market_code)):
                if not isinstance(q, dict):
                    continue
                if not vp.get("pb"):
                    q_pb = q.get("pb")
                    if isinstance(q_pb, (int, float)) and not isinstance(q_pb, bool) \
                            and math.isfinite(q_pb) and q_pb > 0:
                        vp["pb"] = round(float(q_pb), 3)
                        vp["pb_source"] = "tencent_hk_quote"
                if vp.get("pe_ttm") is None:
                    q_pe = q.get("pe_ttm")
                    if isinstance(q_pe, (int, float)) and not isinstance(q_pe, bool) \
                            and math.isfinite(q_pe):
                        # <=0 保留原值，作为亏损标记（如美团 PE_TTM=-9.22）
                        vp["pe_ttm"] = round(float(q_pe), 2)
                if vp.get("pb") and vp.get("pe_ttm") is not None:
                    break
        ind = ind_map.get(ts_code, {})
        if not ind:
            ind = _default_hk_industry_info(ts_code)
        records.append({
            "ts_code": ts_code,
            "name": ind.get("name", "") or "",  # 最新股票名称，供 analyze_holdings 更名同步用
            "tdx_l1": ind.get("tdx_l1", "") or "Unknown",
            "tdx_l2": ind.get("tdx_l2", "") or "Unknown",
            "anchor_industry": ind.get("anchor_industry", "") or "",
            "pb": vp.get("pb") or None,
            "pe_ttm": vp.get("pe_ttm") or None,
            "pe_warning": vp.get("pe_warning"),
            "pb_source": vp.get("pb_source"),
            **financial,
            "_rt_change_pct": quote.get('change_pct'),
            "change_amt": quote.get('change_amt'),
            "prev_close": quote.get('prev_close'),
            "price_source": 'realtime' if quote else p.get("price_source","legacy"),
            "price_time": quote.get('quote_time') or quote.get('time') if quote else None,
            "price_date": (f"{quote['quote_time'][:4]}-{quote['quote_time'][4:6]}-{quote['quote_time'][6:8]}"
                           if quote and len(quote.get('quote_time','')) == 14 else None) if quote else p.get("trade_date"),
            "reference_warning": p.get("source_warning"),
            "reference_errors": p.get("reference_errors", {}),
            "latest":   latest,
            "low_252d": low_252d,
            "low_756d": low_756d,
            "low_all":  low_all,
            "rise_from_1y_low_pct":  rise_1y,
            "rise_from_3y_low_pct":  rise_3y,
            "rise_from_all_low_pct": rise_all,
        })
    return pd.DataFrame(records)


def get_industry_weight_map(account_id: str) -> dict:
    """
    轻量行业权重聚合，与 analyze_holdings 口径一致。

    计算链：holdings × 实时价（收盘价兜底）→ industry MV 汇总
            分母 = total_holding_MV + cash_balance（同 analyze_holdings）
    不跑打分、不读 PB/PE、不查风险标记。

    返回 {ts_code -> {industry_l1, industry, industry_l1_actual, industry_actual}}
    失败时返回空 dict，不影响调用方渲染。
    """
    from web.backend.database import get_db, get_market_db

    # 1. 持仓 + 现金 + 场外备用金
    holdings: dict = {}
    cash_balance = 0.0
    reserve_cash = 0.0
    with get_db() as conn:
        for r in conn.execute(
            "SELECT ts_code, quantity FROM holdings WHERE account_id = ? AND quantity > 0",
            (account_id,)
        ).fetchall():
            holdings[str(r["ts_code"])] = float(r["quantity"] or 0)
        row = conn.execute(
            "SELECT cash_balance, COALESCE(reserve_cash, 0.0) AS reserve_cash FROM accounts WHERE id = ?",
            (account_id,)
        ).fetchone()
        if row:
            cash_balance = float(row["cash_balance"] or 0)
            reserve_cash = max(0.0, float(row["reserve_cash"] or 0))

    if not holdings:
        return {}

    # 2. 行业映射（stock_industry_base.csv）——复用 _get_industry_base_map() 的
    # mtime 缓存，不再每次请求重新解析 5000+ 行 CSV。
    def _clean_cell(v):
        # 缓存来自 pd.read_csv(dtype=str)，空单元格是 NaN（truthy），
        # 统一清成 '' 以保持与原 csv.DictReader 读法完全一致。
        return '' if v is None or (isinstance(v, float) and math.isnan(v)) else str(v)

    ind_map: dict = {
        code: {
            'industry_l1': _clean_cell(info.get('tdx_l1', '')),
            'industry':    _clean_cell(info.get('tdx_l2', '')),
        }
        for code, info in _get_industry_base_map().items()
    }

    # 3. 最新收盘价（market.db，仅查持仓股票）
    # WR→底层代码映射，与 _load_market_data_from_db() 保持一致
    prices: dict = {}
    all_codes = list(holdings.keys())
    resolved_by_original = {code: _resolve_market_ts_code(code) for code in all_codes}
    query_codes = list(dict.fromkeys(resolved_by_original.values()))
    placeholders = ','.join('?' * len(query_codes))
    try:
        with get_market_db() as mconn:
            if mconn is not None:
                rows = mconn.execute(f"""
                    WITH latest AS (
                        SELECT ts_code, MAX(trade_date) AS max_date
                        FROM daily_price WHERE ts_code IN ({placeholders})
                        GROUP BY ts_code
                    )
                    SELECT dp.ts_code, dp.close
                    FROM daily_price dp
                    JOIN latest l ON dp.ts_code = l.ts_code AND dp.trade_date = l.max_date
                """, query_codes).fetchall()
                # 将查询结果映射回原始持仓代码
                market_prices = {str(r[0]): float(r[1] or 0) for r in rows}
                for orig_code in all_codes:
                    mkt_code = resolved_by_original.get(orig_code, orig_code)
                    if mkt_code in market_prices:
                        prices[orig_code] = market_prices[mkt_code]
    except Exception as e:
        logger.warning(f"[get_industry_weight_map] market.db 查询失败: {e}")

    from web.backend.services.holding_prices import display_prices
    display = display_prices(query_codes, {resolved_by_original[c]: p for c, p in prices.items()})
    for orig_code in all_codes:
        resolved = resolved_by_original.get(orig_code, orig_code)
        if resolved in display:
            prices[orig_code] = display[resolved]

    # 4. 按行业汇总市值
    l1_mv: dict = {}
    l2_mv: dict = {}
    total_mv = 0.0
    for code, qty in holdings.items():
        price = prices.get(code, 0)
        if price <= 0:
            continue
        # 与 analyze_holdings / accounts-db 口径一致：单价先折 CNY 再汇总
        mv = price * qty * to_cny_factor(code)
        total_mv += mv
        # 行业映射：WR 代码可能在 ind_map 中没有，尝试用底层代码查找
        ind = ind_map.get(code, {})
        if not ind:
            resolved_code = resolved_by_original.get(code, code)
            if resolved_code != code:
                ind = ind_map.get(resolved_code, {})
        if not ind:
            ind = {
                'industry_l1': _default_hk_industry_info(code).get("tdx_l1", ""),
                'industry': _default_hk_industry_info(code).get("tdx_l2", ""),
            }
        l1 = ind.get('industry_l1', '')
        l2 = ind.get('industry', '')
        if l1:
            l1_mv[l1] = l1_mv.get(l1, 0) + mv
        if l2:
            l2_mv[l2] = l2_mv.get(l2, 0) + mv

    effective_total_assets = total_mv + cash_balance + reserve_cash
    if effective_total_assets <= 0:
        return {}

    # 5. 输出（含行业名称，供调用方直接使用；按计仓总资金计算行业权重）
    result: dict = {}
    for code in all_codes:
        ind = ind_map.get(code, {})
        if not ind:
            resolved_code = resolved_by_original.get(code, code)
            if resolved_code != code:
                ind = ind_map.get(resolved_code, {})
        if not ind:
            ind = {
                'industry_l1': _default_hk_industry_info(code).get("tdx_l1", ""),
                'industry': _default_hk_industry_info(code).get("tdx_l2", ""),
            }
        l1 = ind.get('industry_l1', '')
        l2 = ind.get('industry', '')
        result[code] = {
            'industry_l1':        l1,
            'industry':           l2,
            'industry_l1_actual': round(l1_mv.get(l1, 0) / effective_total_assets, 4) if l1 else 0.0,
            'industry_actual':    round(l2_mv.get(l2, 0) / effective_total_assets, 4) if l2 else 0.0,
        }
    return result


def _fetch_latest_transaction_meta(conn, account_id: str) -> Optional[dict]:
    """查询账户最近一笔交易记录（涵盖买入/卖出/分红/送股/配股/扣税），按交易日期 DESC、ID DESC 取最新一条。"""
    import sqlite3 as _sqlite3
    try:
        row = conn.execute(
            """
            SELECT date, trans_type, ts_code, name
            FROM transactions
            WHERE account_id = ? AND date IS NOT NULL AND TRIM(date) != ''
            ORDER BY date DESC, id DESC
            LIMIT 1
            """,
            (account_id,),
        ).fetchone()
    except _sqlite3.OperationalError:
        return None
    if not row:
        return None
    return {
        "date": str(row["date"]).strip()[:10],
        "trans_type": row["trans_type"] or "",
        "ts_code": row["ts_code"] or "",
        "name": row["name"] or "",
    }


def _analyze_holdings_impl(account_id: str, *, read_only: bool = False):
    """Analyze holdings with scoring and real-time prices"""
    from web.backend.services import current_pb
    cache_key = None
    if not read_only:
        cache_key = _get_holdings_cache_key(account_id)
        cached = _HOLDINGS_RESPONSE_CACHE.get(account_id)
        if cached and cached["key"] == cache_key:
            return deepcopy(cached["value"])

    from web.backend import database as _db_mod
    from web.backend.database import get_db, get_db_readonly

    def _open_analysis_db():
        # 若调用方处于只读巡检模式且测试未 monkeypatch database.get_db，使用严格只读连接
        if read_only and getattr(_db_mod.get_db, "__module__", "") == _db_mod.__name__:
            return get_db_readonly()
        return get_db()

    # 1. Load Holdings Data - Priority: Database first, then files
    with _open_analysis_db() as conn:
        if conn is None:
            db_holdings = []
            latest_transaction = None
        else:
            c = conn.cursor()
            c.execute('''
                SELECT ts_code, name, quantity, cost_price, total_cost
                FROM holdings WHERE account_id = ?
            ''', (account_id,))
            db_holdings = c.fetchall()
            latest_transaction = _fetch_latest_transaction_meta(conn, account_id)
    latest_transaction_date = latest_transaction["date"] if latest_transaction else None
    
    if db_holdings:
        # Use database holdings
        df_holdings = pd.DataFrame([dict(row) for row in db_holdings])
        # Rename columns to match expected format
        df_holdings = df_holdings.rename(columns={
            'quantity': 'Quantity',
            'cost_price': 'Cost',
            'total_cost': 'TotalCost'
        })

        # ── 名称清洗：除权期间统一加 XD/DR/SD 前缀，对用户不友好 ──
        # 对于持仓名称含 XD/DR/SD/N 前缀的，从 transactions 里找该股票最近一条
        # 不含前缀的 name 作为显示名称（只影响前端展示，不修改 holdings 表）
        EX_PREFIXES = ("XD", "DR", "SD", "N ", "XR")
        dirty_codes = [
            row["ts_code"] for _, row in df_holdings.iterrows()
            if isinstance(row.get("name"), str)
            and any(row["name"].startswith(p) for p in EX_PREFIXES)
        ]
        if dirty_codes:
            clean_map: dict = {}
            with _open_analysis_db() as conn2:
                if conn2 is not None:
                    c2 = conn2.cursor()
                    placeholders = ",".join("?" * len(dirty_codes))
                    # 取每个 ts_code 中最新的非除权名称。原写法
                    # `GROUP BY ts_code HAVING date = MAX(date)` 对 bare column
                    # name 取值未定义（不保证来自最新一行），且缺 account 过滤，
                    # 会串用其他账户的记录。改为按本账户 date DESC, id DESC 排序，
                    # Python 侧对每只股票保留第一条（即最新）干净名称。
                    clean_rows = c2.execute(f"""
                        SELECT ts_code, name
                        FROM transactions
                        WHERE account_id = ?
                          AND ts_code IN ({placeholders})
                          AND name IS NOT NULL
                          AND name NOT LIKE 'XD%'
                          AND name NOT LIKE 'DR%'
                          AND name NOT LIKE 'SD%'
                          AND name NOT LIKE 'XR%'
                        ORDER BY date DESC, id DESC
                    """, [account_id] + list(dirty_codes)).fetchall()
                    for r in clean_rows:
                        clean_map.setdefault(r["ts_code"], r["name"])
            # 更新 df_holdings 中的名称
            def _clean_name(row):
                if any(str(row.get("name","")).startswith(p) for p in EX_PREFIXES):
                    return clean_map.get(row["ts_code"], row.get("name", ""))
                return row.get("name", "")
            df_holdings["name"] = df_holdings.apply(_clean_name, axis=1)

        use_db = True
    else:
        # Fall back to file-based holdings
        acc_dir = os.path.join(UPLOAD_DIR, "holdings", account_id)
        if not os.path.exists(acc_dir):
            return {
                "status": "warning",
                "message": "No holdings uploaded for this account",
                "latest_transaction_date": latest_transaction_date,
                "latest_transaction": latest_transaction,
            }
        
        files = os.listdir(acc_dir)
        files.sort(reverse=True)
        if not files:
            return {
                "status": "warning",
                "message": "No holdings file found",
                "latest_transaction_date": latest_transaction_date,
                "latest_transaction": latest_transaction,
            }
        
        holdings_path = os.path.join(acc_dir, files[0])
        
        try:
            if holdings_path.endswith(".csv"):
                df_holdings = pd.read_csv(holdings_path, dtype=str)
            else:
                df_holdings = pd.read_excel(holdings_path, dtype=str)
        except Exception as e:
            logger.error(f"Error reading holdings {holdings_path}: {e}")
            return {"status": "error", "message": f"Failed to read holdings: {str(e)}"}
        use_db = False

    # 3. Identify Columns
    if use_db:
        # Database holdings already have standard columns
        code_col = "ts_code"
        name_col = "name"
        qty_col = "Quantity"
        cost_col = "Cost"
        mv_col = None  # Will be calculated from price * quantity
        price_col = None
        profit_col = None
        pct_col = None
        growth_col = None
    else:
        # File-based holdings need heuristic column detection
        cols = df_holdings.columns
        
        def find_col(keywords):
            for k in keywords:
                for c in cols:
                    if k in c: return c
            return None

        code_col = find_col(["证券代码", "代码", "Code", "ts_code"])
        name_col = find_col(["证券名称", "名称", "Name"])
        mv_col = find_col(["参考市值", "市值", "MarketValue", "Assets"])
        qty_col = find_col(["证券数量", "数量", "股份余额", "Quantity", "Amount"])
        cost_col = find_col(["成本价", "Cost"])
        price_col = find_col(["市价", "最新价", "Price"])
        profit_col = find_col(["盈亏金额", "盈亏", "Profit"])
        pct_col = find_col(["盈亏比例", "盈亏比", "Pct", "Ratio"])
        growth_col = find_col(["今年涨幅", "年涨幅", "涨幅", "Change", "Yearly"])

        if not code_col:
            logger.error(f"Failed to identify columns. Available: {cols.tolist()}")
            return {"status": "error", "message": f"Could not identify Stock Code column. Available: {cols.tolist()}"}
        
        # Normalize codes for file-based holdings
        df_holdings["ts_code"] = df_holdings[code_col].apply(normalize_code)

    # 3. Load Market Data from DB for these specific holdings
    ts_codes = df_holdings["ts_code"].dropna().unique().tolist()
    df_market = _load_market_data_from_db(ts_codes, read_only=True) if read_only else _load_market_data_from_db(ts_codes)

    # 3b. 可转债补丁：market.db 无可转债数据，用实时行情补名称+现价
    _BOND_PREFIXES = ("110", "113", "123", "127", "128")
    bond_codes = [c for c in ts_codes if c.split(".")[0][:3] in _BOND_PREFIXES]
    if bond_codes:
        mkt_with_price = set(df_market.loc[df_market["latest"] > 0, "ts_code"])
        missing_bonds = [c for c in bond_codes if c not in mkt_with_price]
        if missing_bonds:
            try:
                from web.backend.services.quote_manager import quote_manager
                bond_quotes = quote_manager.fetch(missing_bonds)
                for code, q in (bond_quotes or {}).items():
                    mask = df_market["ts_code"] == code
                    if mask.any():
                        if q.get("price", 0) > 0:
                            df_market.loc[mask, "latest"] = q["price"]
                        if q.get("name"):
                            df_market.loc[mask, "name"] = q["name"]
            except Exception as e:
                logger.warning(f"可转债实时行情补充失败: {e}")

    # 4. Merge
    merged = df_holdings.merge(df_market, on="ts_code", how="left", suffixes=("", "_mkt"))
    
    # Load Config
    cfg = _get_scoring_config()
    pos_cfg = cfg.get("positives", {})
    l2_aliases = build_portfolio._load_scoring().get_config_l2_aliases(cfg)
    
    results = []
    
    total_assets = 0
    if mv_col:
        merged[mv_col] = pd.to_numeric(merged[mv_col], errors="coerce").fillna(0)
        total_assets = merged[mv_col].sum()

    for row in merged.to_dict(orient="records"):
        # Basic Info
        code = row["ts_code"]
        _held_name = row[name_col] if name_col else row.get("name", "Unknown")
        # 优先用 stock_industry_base.csv 里的最新名称（股票更名后能自动同步）
        # merge 时 df_market.name → name_mkt（df_holdings.name 保留为 name）
        _csv_name = row.get("name_mkt", "") or ""
        name = _csv_name if _csv_name else (_held_name or "Unknown")
        # tdx_l1 = 大类（能源/材料/金融...），tdx_l2 = 中类（银行/煤炭...）
        tdx_l1 = row.get("tdx_l1", "") or "Unknown"
        tdx_l2 = row.get("tdx_l2", "") or "Unknown"
        if pd.isna(tdx_l1): tdx_l1 = "Unknown"
        if pd.isna(tdx_l2): tdx_l2 = "Unknown"
        if str(code).upper().endswith(".HK") and (tdx_l1 == "Unknown" or tdx_l2 == "Unknown"):
            tdx_l1 = "港股"
            tdx_l2 = "港股"
        # anchor_industry 是评分锚定行业（中类名称经别名标准化），用于锚定PB查找
        anchor_industry = row.get("anchor_industry", "") or tdx_l2
        if pd.isna(anchor_industry) or not anchor_industry: anchor_industry = tdx_l2
        # 分组/展示用行业 = 二级行业（中类），更有意义；一级行业作为补充
        industry = tdx_l2
        
        # Valuation (from Market Data)
        # Market data likely uses Chinese cols too? Let's check df_market cols if needed
        # Assuming cleaned market data has std cols 'pb', 'pe_ttm' IF generated by system
        # BUT if market data is RAW upload, we need to map there too.
        # Let's map row values flexibly
        
        pb = pd.to_numeric(row.get("pb", row.get("市净率", 0)), errors="coerce")
        pe = pd.to_numeric(row.get("pe_ttm", row.get("市盈(TTM)", 0)), errors="coerce")
        
        # Holdings Extra Info
        cost = pd.to_numeric(row.get(cost_col, 0), errors="coerce") if cost_col else 0
        quantity = pd.to_numeric(row.get(qty_col, 0), errors="coerce") if qty_col else 0
        raw_tc = pd.to_numeric(row.get("TotalCost", row.get("total_cost")), errors="coerce")
        has_total_cost = bool(pd.notna(raw_tc) and math.isfinite(float(raw_tc)))
        qty_val = valid_float(quantity)
        cost_val = valid_float(cost)
        total_cost_val = valid_float(float(raw_tc)) if has_total_cost else round(cost_val * qty_val, 3)

        # Live quote first; accepted daily close / legacy close is the fallback.
        # If unavailable, return 0 so user knows the data fetch failed
        price = 0.0
        if "latest" in row:
            system_price = pd.to_numeric(row["latest"], errors="coerce")
            if valid_float(system_price) > 0:
                price = valid_float(system_price)

        # Original profit from Excel (for first-time import)
        profit_from_excel = pd.to_numeric(row.get(profit_col, 0), errors="coerce") if profit_col else 0
        profit_pct_from_excel = pd.to_numeric(row.get(pct_col, 0), errors="coerce") if pct_col else 0

        # Real-time profit calculation (if price is available)
        # 账本成本统一为 CNY；港股 HKD 柜台需将原币报价折算为 CNY 后再与成本求差。
        # 有权威 total_cost 时直接以「市值 - total_cost」与未舍入 total_cost 判回本及算收益率，
        # 避免极小正总成本（如 0.004 元导致 cost_price 舍入为 0.0000）被误判为已回本！
        fx_factor = to_cny_factor(str(code))
        price_cny = price * fx_factor if price > 0 else 0.0
        if price_cny > 0:
            if has_total_cost:
                mv_cny = price_cny * qty_val
                profit = mv_cny - total_cost_val
                if total_cost_val > 0:
                    profit_pct = (profit / total_cost_val) * 100
                else:
                    profit_pct = 0
            else:
                profit = (price_cny - cost_val) * qty_val
                if cost_val > 0:
                    profit_pct = ((price_cny - cost_val) / cost_val) * 100
                else:
                    profit_pct = 0
        else:
            # Price unavailable, fallback to Excel
            profit = profit_from_excel
            profit_pct = profit_pct_from_excel

        # Mark if cost has been recovered (for UI display)
        cost_recovered = (total_cost_val <= 0) if has_total_cost else (cost_val <= 0)
        
        # Yearly Growth Priority: System (rise_from_1y_low_pct) > Holdings
        # 这里的 1 年 / 3 年低点已改为“自然日窗口”定义，而非 252 / 756 交易日
        growth_val = 0
        if "rise_from_1y_low_pct" in row:
             growth_val = pd.to_numeric(row["rise_from_1y_low_pct"], errors="coerce")
        elif "yearly_growth" in row:
             growth_val = pd.to_numeric(row["yearly_growth"], errors="coerce")
             
        # Extract low values (参考价格，口径与 market.db daily_price 保持一致)
        low_val     = pd.to_numeric(row.get("low_252d", 0), errors="coerce") or 0
        low_756d_val = pd.to_numeric(row.get("low_756d", 0), errors="coerce") or 0
        low_all_val  = pd.to_numeric(row.get("low_all",  0), errors="coerce") or 0
        rise_3y_val  = pd.to_numeric(row.get("rise_from_3y_low_pct",  0), errors="coerce")
        rise_all_val = pd.to_numeric(row.get("rise_from_all_low_pct", 0), errors="coerce")
        
        # If system growth is NaN or 0 (and we suspect it shouldn't be), we might still want it if it's valid 0.
        # But usually growth is non-zero. Let's just check if it's not NaN.
        if pd.notna(growth_val) and growth_val != 0:
             pass # Use system growth
        elif growth_col:
             # Fallback to holdings only if system failed
             growth_val = pd.to_numeric(row.get(growth_col, 0), errors="coerce")
        
        # Market Value: Calculate from Quantity × Current Price (real-time)
        # current_price 字段仍按证券原币展示；市值/总资产/仓位权重统一折算为 CNY
        if price > 0 and valid_float(quantity) > 0:
            mv = valid_float(quantity) * price * to_cny_factor(str(code))
        else:
            # Fallback to Excel market value if real-time calculation not possible
            mv = pd.to_numeric(row.get(mv_col, 0), errors="coerce") if mv_col else 0
            mv = valid_float(mv)
        
        # Scoring Logic — 用 anchor_industry（中类标准名）查锚定PB
        # raw_pe：保留 <=0 的亏损值供胜算防倒挂使用，仅 NaN/None 时视为缺失
        raw_pe = None
        if pd.notna(pe):
            _pe_f = float(pe)
            if math.isfinite(_pe_f):
                raw_pe = _pe_f
        # 亏损标记：canonical 估值明确 not_applicable（TTM 归母净利润为负，PE 无意义），
        # 或 PE<=0（如腾讯港股实时行情返回的负 PE_TTM）。停牌回退也经此口径识别。
        _pe_warning_val = row.get("pe_warning") if isinstance(row.get("pe_warning"), str) else None
        pe_is_loss = (_pe_warning_val in ("not_applicable", "negative_profit_not_scored")) or (raw_pe is not None and raw_pe <= 0)
        anchor = 2.5 # Default
        anchor_pe = None
        anchor_pb_key = None
        anchor_pb_source = None
        anchor_pe_key = None
        anchor_pe_source = None
        win_prob = 0.5
        ideal_ratio_raw = 0.0
        three_good_score = None
        score_3y = None
        pb_score = None
        pe_score = None
        dist_score = None
        dist_score_3y = None
        win_prob_pb = None
        win_prob_pe = None
        rise_3y_val = None if (isinstance(row.get('reference_warning'), str) and not (isinstance(row.get('reference_errors'), dict) and row.get('reference_errors'))) or (isinstance(row.get('reference_errors'), dict) and 'low_756d' in row.get('reference_errors')) else _rise_from_low(price, low_756d_val)

        anchor_ctx = {
            "anchor_industry": anchor_industry,
            "tdx_l2": tdx_l2,
            "tdx_l1": tdx_l1,
            "_l2_aliases": l2_aliases,
        }
        has_industry = any(
            isinstance(v, str) and v.strip() and v.strip() != "Unknown"
            for v in (anchor_industry, tdx_l2, tdx_l1)
        )
        if has_industry and pd.notna(pb) and pb > 0:
            anchor = build_portfolio.get_anchor(anchor_ctx, pos_cfg)
            _prob_detail = build_portfolio.calc_win_prob_detail(pb, anchor, pe=raw_pe, pe_is_loss=pe_is_loss)
            win_prob = _prob_detail["win_prob"]
            win_prob_pb = _prob_detail.get("win_prob_pb")
            win_prob_pe = _prob_detail.get("win_prob_pe")
            ideal_ratio_raw = build_portfolio.calc_allocation_ratio(win_prob)
            # 评分与大数优选池/自选股统一：三好学生综合分（PB×40%+PE×40%+距1年/3年低点×20%）
            _detail_1y = build_portfolio.calc_three_good_score_detail(
                pb, raw_pe, growth_val, anchor_ctx, pos_cfg, pe_is_loss=pe_is_loss,
            )
            three_good_score = _detail_1y["score"]
            pb_score = _detail_1y["pb_score"]
            pe_score = _detail_1y["pe_score"]
            dist_score = _detail_1y["dist_score"]
            anchor_pe = _detail_1y["anchor_pe"]
            anchor_pb_key = _detail_1y.get("anchor_pb_key")
            anchor_pb_source = _detail_1y.get("anchor_pb_source")
            anchor_pe_key = _detail_1y.get("anchor_pe_key")
            anchor_pe_source = _detail_1y.get("anchor_pe_source")
            if rise_3y_val is not None:
                _detail_3y = build_portfolio.calc_three_good_score_detail(
                    pb, raw_pe, rise_3y_val, anchor_ctx, pos_cfg, pe_is_loss=pe_is_loss,
                )
                score_3y = _detail_3y["score"]
                dist_score_3y = _detail_3y["dist_score"]
            
        ind_cap = 0.03
        target_weight = ind_cap * ideal_ratio_raw
        # 已清仓/零持仓记录（quantity<=0）不得占用目标权重：历史残留的 0 股行
        # 若参与 industry_target_raw_totals 累加与缩放，会稀释在持股票的目标仓位、
        # 误触发 SELL。
        if valid_float(quantity) <= 0:
            target_weight = 0.0
        reference_errors=row.get('reference_errors') if isinstance(row.get('reference_errors'),dict) else {}
        reference_unavailable=isinstance(row.get('reference_warning'),str) and not reference_errors
        valuation_actionable=not (row.get('pb_source')=='tdx_financial_current' and (pd.isna(pb) or pb<=0))
        
        results.append({
            "ts_code": code,
            "name": name,
            "industry": industry,         # 二级行业（中类）用于分组和展示
            "industry_l1": tdx_l1,        # 一级行业（大类）
            "anchor_industry": anchor_industry,
            "sw_industry": industry,  # Alias for frontend compatibility
            "market_value": valid_float(mv),
            "actual_weight": 0,  # Will be calculated after all MVs are computed
            "target_weight": valid_float(round(target_weight, 4)),
            "pb": round(float(pb), 2) if pd.notna(pb) and pb != 0 else None,
            "pe": round(float(pe), 2) if pd.notna(pe) and pe != 0 else None,
            "pb_exact": float(pb) if pd.notna(pb) and math.isfinite(float(pb)) and float(pb) != 0 else None,
            "pe_exact": float(pe) if pd.notna(pe) and math.isfinite(float(pe)) and float(pe) != 0 else None,
            "roe_ttm": calc_roe_ttm(pb, pe),
            "roe_ttm_exact": calc_roe_ttm(pb, pe, round_digits=None),
            "pb_source": row.get("pb_source") if pd.notna(row.get("pb_source")) else None,
            "pb_bvps": float(row['pb_bvps']) if pd.notna(row.get('pb_bvps')) else None,
            "pb_report_bvps": float(row['pb_report_bvps']) if pd.notna(row.get('pb_report_bvps')) else None,
            "pb_original_report_bvps": float(row['pb_original_report_bvps']) if pd.notna(row.get('pb_original_report_bvps')) else None,
            "pb_adjustments": row.get('pb_adjustments') if isinstance(row.get('pb_adjustments'),list) else [],
            **{key: row.get(key) if isinstance(row.get(key), str) else None for key in
               ('pb_period_end','pb_announce_date','pb_basis','pb_package_sha256','pb_checked_at','pb_warning','pe_warning')},
            "anchor_pb": valid_float(anchor),
            "anchor_pe": valid_float(anchor_pe) if anchor_pe is not None else None,
            "anchor_pb_key": anchor_pb_key,
            "anchor_pb_source": anchor_pb_source,
            "anchor_pe_key": anchor_pe_key,
            "anchor_pe_source": anchor_pe_source,
            "win_prob": valid_float(win_prob) if valuation_actionable else None,
            # 胜算明细（供前端 tooltip）：PE 缺失时 win_prob_pe 为 None（回退纯 PB）；
            # pe_is_loss=True 表示 TTM 归母净利润为负（亏损），PE 胜算固定 50% 防倒挂
            "win_prob_pb": win_prob_pb if valuation_actionable else None,
            "win_prob_pe": win_prob_pe if valuation_actionable else None,
            "pe_is_loss": bool(pe_is_loss),
            # 三好学生综合分及分项明细，与大数优选池/自选股同口径（0-100，保留 1 位小数）
            "score": three_good_score if valuation_actionable else None,
            "score_3y": score_3y if valuation_actionable else None,
            "pb_score": pb_score if valuation_actionable else None,
            "pe_score": pe_score if valuation_actionable else None,
            "dist_score": dist_score if valuation_actionable else None,
            "dist_score_3y": dist_score_3y if valuation_actionable else None,
            "valuation_actionable": valuation_actionable,
            "suggestion": "HOLD",  # Will be recalculated after actual_weight is set
            # Holdings fields
            "quantity": qty_val,
            "cost": valid_float(round(cost, 3)),
            "total_cost": total_cost_val,
            "cost_recovered": cost_recovered,  # NEW: Flag for "已回本" status
            "is_cleared": valid_float(quantity) == 0,  # NEW: Flag for cleared holdings
            "price": valid_float(round(price, 2)),
            "fx_rate": valid_float(round(fx_factor, 6)),
            "price_source": row.get("price_source") if isinstance(row.get("price_source"),str) else "legacy",
            "_rt_change_pct": float(row["_rt_change_pct"]) if pd.notna(row.get("_rt_change_pct")) else None,
            "change_amt": float(row["change_amt"]) if pd.notna(row.get("change_amt")) else None,
            "prev_close": float(row["prev_close"]) if pd.notna(row.get("prev_close")) else None,
            "price_time": row.get("price_time") if isinstance(row.get("price_time"),str) else None,
            "price_date": row.get("price_date") if isinstance(row.get("price_date"),str) else None,
            "valuation_source": "current_pb_legacy_pe" if row.get('pb_source')=='tdx_financial_current' else "legacy",
            "reference_warning": row.get("reference_warning") if isinstance(row.get("reference_warning"),str) else None,
            "reference_errors": reference_errors,
            "profit": valid_float(round(profit, 0)),
            "profit_pct": valid_float(round(profit_pct, 2)),
            "yearly_growth": None if reference_unavailable or 'low_252d' in reference_errors else _rise_from_low(price, low_val),
            "rise_from_1y_low_pct": None if reference_unavailable or 'low_252d' in reference_errors else _rise_from_low(price, low_val),
            "low_252d": None if reference_unavailable or 'low_252d' in reference_errors else valid_float(round(low_val,2)),
            "low_756d": None if reference_unavailable or 'low_756d' in reference_errors else valid_float(round(low_756d_val,2)),
            "low_all": None if reference_unavailable or 'low_all' in reference_errors else valid_float(round(low_all_val,2)),
            "rise_from_3y_low_pct": None if reference_unavailable or 'low_756d' in reference_errors else _rise_from_low(price, low_756d_val),
            "rise_from_all_low_pct": None if reference_unavailable or 'low_all' in reference_errors else _rise_from_low(price, low_all_val),
        })
    
    # Calculate total_assets = 持仓市值 + 现金余额；effective_total_assets = 账面总资产 + 场外备用金（用于仓位与行业权重）
    total_market_value = sum(r["market_value"] for r in results)
    cash_balance = 0.0
    reserve_cash = 0.0
    try:
        with _open_analysis_db() as _conn:
            if _conn is not None:
                row = _conn.execute(
                    "SELECT cash_balance, COALESCE(reserve_cash, 0.0) AS reserve_cash FROM accounts WHERE id = ?",
                    (account_id,)
                ).fetchone()
                if row:
                    cash_balance = float(row["cash_balance"] or 0)
                    reserve_cash = max(0.0, float(row["reserve_cash"] or 0))
    except Exception:
        pass
    total_assets = total_market_value + cash_balance
    effective_total_assets = total_assets + reserve_cash
    
    # Update actual_weight and suggestion for each stock (based on effective_total_assets)
    for r in results:
        if effective_total_assets > 0:
            r["actual_weight"] = valid_float(round(r["market_value"] / effective_total_assets, 4))
        else:
            r["actual_weight"] = 0
        
    SECTOR_CAP = 0.05 # 5% max per sector (User Request)
    if results:
        industry_actual_totals: dict[str, float] = {}
        industry_target_raw_totals: dict[str, float] = {}
        l1_actual_totals: dict[str, float] = {}
        l1_target_totals: dict[str, float] = {}

        for item in results:
            if effective_total_assets > 0:
                item["actual_weight"] = valid_float(round(item["market_value"] / effective_total_assets, 4))
            else:
                item["actual_weight"] = 0
            industry = item["industry"]
            industry_l1 = item["industry_l1"]
            industry_actual_totals[industry] = industry_actual_totals.get(industry, 0.0) + item["actual_weight"]
            industry_target_raw_totals[industry] = industry_target_raw_totals.get(industry, 0.0) + item["target_weight"]
            l1_actual_totals[industry_l1] = l1_actual_totals.get(industry_l1, 0.0) + item["actual_weight"]

        scale_factors: dict[str, float] = {}
        for industry, raw_total in industry_target_raw_totals.items():
            scale_factors[industry] = (SECTOR_CAP / raw_total) if raw_total > SECTOR_CAP else 1.0

        industry_target_totals: dict[str, float] = {}
        for item in results:
            industry = item["industry"]
            industry_l1 = item["industry_l1"]
            item["target_weight"] = item["target_weight"] * scale_factors.get(industry, 1.0)
            t = item["target_weight"]
            a = item["actual_weight"]
            # 一级行业实际总占比：≥5% 即超配（原著纪律：暂停加仓），供前端「超配」徽标同口径展示
            l1_actual = l1_actual_totals.get(industry_l1, 0.0)
            item["industry_overweight"] = bool(l1_actual >= SECTOR_CAP)
            # 建议判定严格对齐《大数投资》原著：取消旧机械再平衡 t < a*0.8 → SELL，
            # 防止底部割肉和小涨误卖；BUY 需同时满足五项纪律（见 _decide_suggestion）
            item["suggestion"], item["suggestion_reason"] = _decide_suggestion(
                valuation_actionable=bool(item.get("valuation_actionable", True)),
                is_cleared=bool(item.get("is_cleared")),
                quantity=valid_float(item.get("quantity", 0)),
                target_weight=t,
                actual_weight=a,
                pe_is_loss=bool(item.get("pe_is_loss", False)),
                score=item.get("score"),
                pb=item.get("pb"),
                pe=item.get("pe"),
                l1_actual=l1_actual,
                sector_cap=SECTOR_CAP,
                cost=valid_float(item.get("cost", 0)),
                price=valid_float(item.get("price", 0)),
                yearly_growth=item.get("yearly_growth"),
            )

            industry_target_totals[industry] = industry_target_totals.get(industry, 0.0) + item["target_weight"]
            l1_target_totals[industry_l1] = l1_target_totals.get(industry_l1, 0.0) + item["target_weight"]

        industry_distribution = [
            {
                "industry": industry,
                "actual_weight": valid_float(round(industry_actual_totals.get(industry, 0.0), 4)),
                "target_weight": valid_float(round(industry_target_totals.get(industry, 0.0), 4)),
            }
            for industry in sorted(industry_actual_totals.keys())
        ]
        ind_lookup = {
            row["industry"]: {"actual_weight": row["actual_weight"], "target_weight": row["target_weight"]}
            for row in industry_distribution
        }
        ind_l1_lookup = {
            industry: valid_float(round(weight, 4))
            for industry, weight in l1_actual_totals.items()
        }

        all_l1 = _get_all_l1_industries()
        if all_l1:
            l1_keys = all_l1
        else:
            l1_keys = sorted(set(l1_actual_totals.keys()) | set(l1_target_totals.keys()))
        l1_distribution = [
            {
                "industry": industry,
                "actual_weight": valid_float(round(l1_actual_totals.get(industry, 0.0), 4)),
                "target_weight": valid_float(round(l1_target_totals.get(industry, 0.0), 4)),
            }
            for industry in l1_keys
        ]

        final_results = []
        NULLABLE_FIELDS = {"pb", "pe", "roe_ttm", "pb_source"}
        for item in results:
            item["industry_actual"] = ind_lookup.get(item["industry"], {}).get("actual_weight", 0)
            item["industry_target"] = ind_lookup.get(item["industry"], {}).get("target_weight", 0)
            item["industry_l1_actual"] = ind_l1_lookup.get(item["industry_l1"], 0)
            for k, v in list(item.items()):
                if isinstance(v,bool):
                    continue
                if k in NULLABLE_FIELDS:
                    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                        item[k] = None
                elif isinstance(v, (float, int, np.float64, np.int64)):
                    item[k] = valid_float(v)
            final_results.append(item)

        final_results.sort(key=lambda x: (x["industry"], -(x["win_prob"] if x["win_prob"] is not None else -1)))
    else:
        final_results = []
        industry_distribution = []
        l1_distribution = []

    # Enrich with risk flags if available
    try:
        with _open_analysis_db() as rconn:
            if rconn is None:
                risk_map = {}
            else:
                rc = rconn.cursor()
                # 已有目标 ts_code 集合时按 IN 分块查询（SQLite 变量上限内取 500），
                # 避免每次请求全表拉 5000+ 行；无目标集合时保持原全表行为。
                target_codes = list(dict.fromkeys(r["ts_code"] for r in final_results))
                risk_map = {}
                if target_codes:
                    chunk_size = 500
                    for i in range(0, len(target_codes), chunk_size):
                        chunk = target_codes[i:i + chunk_size]
                        ph = ",".join("?" * len(chunk))
                        rc.execute(
                            "SELECT ts_code, risk_level, debt_ratio_pct, goodwill_intangibles_pct, "
                            "controller_pledge_pct, ok_debt, ok_goodwill, ok_pledge, "
                            "is_st, has_major_event, negative_count, updated_at "
                            f"FROM risk_flags WHERE ts_code IN ({ph})",
                            chunk,
                        )
                        for row in rc.fetchall():
                            risk_map[row["ts_code"]] = dict(row)
                else:
                    rc.execute(
                        "SELECT ts_code, risk_level, debt_ratio_pct, goodwill_intangibles_pct, "
                        "controller_pledge_pct, ok_debt, ok_goodwill, ok_pledge, "
                        "is_st, has_major_event, negative_count, updated_at FROM risk_flags"
                    )
                    risk_map = {row["ts_code"]: dict(row) for row in rc.fetchall()}

        for r in final_results:
            rf = risk_map.get(r["ts_code"], {})
            r["risk_level"] = rf.get("risk_level")
            r["debt_ratio_pct"] = rf.get("debt_ratio_pct")
            r["goodwill_intangibles_pct"] = rf.get("goodwill_intangibles_pct")
            r["controller_pledge_pct"] = rf.get("controller_pledge_pct")
            r["ok_debt"] = rf.get("ok_debt", 1)
            r["ok_goodwill"] = rf.get("ok_goodwill", 1)
            r["ok_pledge"] = rf.get("ok_pledge", 1)
            r["is_st"] = rf.get("is_st", 0)
            r["has_major_event"] = rf.get("has_major_event", 0)
            r["negative_count"] = rf.get("negative_count", 0)
            r["risk_updated_at"] = rf.get("updated_at")
    except Exception:
        pass  # risk_flags table may not exist yet

    response = {
        "status": "success",
        "account_id": account_id,
        "current_pb_enabled": current_pb.enabled(),
        "total_assets": float(total_assets),
        "effective_total_assets": float(effective_total_assets),
        "total_market_value": float(total_market_value),
        "cash_balance": float(cash_balance),
        "reserve_cash": float(reserve_cash),
        "latest_transaction_date": latest_transaction_date,
        "latest_transaction": latest_transaction,
        "holdings": final_results,  # Changed from 'data' to 'holdings' for frontend
        "industry_stats": industry_distribution,
        "industry_l1_stats": l1_distribution
    }
    if not read_only and cache_key is not None:
        _HOLDINGS_RESPONSE_CACHE[account_id] = {
            "key": cache_key,
            "value": deepcopy(response),
        }
    return response


@router.get("/analysis/holdings/{account_id}")
def analyze_holdings(account_id: str):
    """Analyze holdings with scoring and real-time prices"""
    return _analyze_holdings_impl(account_id, read_only=False)

def process_history_file(filename):
    """Helper to extract valuation stats from a historical file"""
    try:
        path = os.path.join(UPLOAD_DIR, filename)
        parts = filename.split("_")
        if len(parts) < 2: return None
        date_str = parts[1]
        
        if filename.endswith(".csv"):
            df = pd.read_csv(path)
        else:
            df = pd.read_excel(path)
            
        # Map Columns
        cols = df.columns
        def get_val(keys):
            for k in keys:
                for c in cols:
                    if k == c: return df[c] # Exact match first
            for k in keys:
                for c in cols:
                    if k in c: return df[c] # Partial
            return None

        s_pb = get_val(["pb", "市净率"])
        s_pe = get_val(["pe_ttm", "市盈(TTM)", "市盈率"])
        s_mv = get_val(["total_mv", "总市值"])
        
        if s_pb is None: return None
        
        # Clean Data (Coerce '--', space, etc to NaN)
        s_pb = pd.to_numeric(s_pb, errors='coerce')
        if s_pe is not None: s_pe = pd.to_numeric(s_pe, errors='coerce')
        if s_mv is not None: s_mv = pd.to_numeric(s_mv, errors='coerce')
        
        pb_median = s_pb.median(skipna=True) # skipna default is True but being explicit

        pe_median = s_pe.median() if s_pe is not None else 0
        total_cap = s_mv.sum() if s_mv is not None else 0
        
        return {
            "date": f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}",
            "pb": valid_float(round(pb_median, 2)),
            "pe": valid_float(round(pe_median, 2)),
            "market_cap": valid_float(total_cap)
        }
    except Exception as e:
        logger.error(f"Error processing {filename}: {str(e)}")
        import traceback
        traceback.print_exc()
        return None

@router.get("/analysis/market-overview")
def get_market_overview():
    # 1. Get List of Market Files
    files = [f for f in os.listdir(UPLOAD_DIR) if f.startswith("market_") and (f.endswith(".xlsx") or f.endswith(".csv"))]
    files.sort()
    
    if not files:
         return {"status": "warning", "message": "No market data uploaded"}

    # 3. Calculate Trend (Process all files)
    history = []
    # No ThreadPool for now to avoid context issues with simple script
    # Or keep it simple
    for f in files:
        r = process_history_file(f)
        if r: history.append(r)
            
    history.sort(key=lambda x: x["date"])
    
    if not history:
        return {"status": "warning", "message": "Failed to parse any market files"}

    latest = history[-1]
    
    return {
        "status": "success",
        "latest": {
            "date": latest["date"],
            "pb": latest["pb"],
            "pe": latest["pe"],
            "total_cap": latest["market_cap"],
        },
        "history": history
    }


# NOTE: Stock pool endpoints moved to stock_pool.py
# NOTE: Risk flags endpoints moved to risk.py

# NOTE: Stock pool endpoints moved to stock_pool.py
# NOTE: Risk flags endpoints moved to risk.py

@router.get("/analysis/dividends/{account_id}")
def analyze_dividends(account_id: str):
    """Aggregate dividend history by year/month and stock"""
    from web.backend.database import get_db
    
    with get_db() as conn:
        c = conn.cursor()
        c.execute('''
            SELECT ts_code, name, total_amt, date 
            FROM transactions 
            WHERE account_id = ? AND trans_type = 'DIVIDEND'
            ORDER BY date DESC
        ''', (account_id,))
        rows = c.fetchall()
    
    # Aggregations
    monthly = {} # "YYYY-MM": amount
    yearly = {}  # "YYYY": amount
    by_stock = {} # "code": {name, amount}
    
    total_dividend = 0.0
    
    for row in rows:
        amount = row['total_amt']
        date = row['date'] # YYYY-MM-DD
        code = row['ts_code']
        name = row['name']
        
        # Monthly
        month_key = date[:7]
        monthly[month_key] = monthly.get(month_key, 0) + amount
        
        # Yearly
        year_key = date[:4]
        yearly[year_key] = yearly.get(year_key, 0) + amount
        
        # By Stock
        if code not in by_stock:
            by_stock[code] = {"name": name, "amount": 0.0, "code": code}
        by_stock[code]["amount"] += amount
        
        total_dividend += amount
        
    # Convert to lists for frontend
    monthly_list = [{"date": k, "amount": round(v, 2), "year": k[:4]} for k, v in monthly.items()]
    monthly_list.sort(key=lambda x: x["date"])
    
    yearly_list = [{"year": k, "amount": round(v, 2)} for k, v in yearly.items()]
    yearly_list.sort(key=lambda x: x["year"])
    
    stock_list = list(by_stock.values())
    stock_list.sort(key=lambda x: x["amount"], reverse=True)
    for item in stock_list:
        item["amount"] = round(item["amount"], 2)

    return {
        "status": "success",
        "data": {
            "total": round(total_dividend, 2),
            "stock_count": len(stock_list),
            "monthly": monthly_list,
            "yearly": yearly_list,
            "by_stock": stock_list,
        }
    }


_ACCOUNT_OVERVIEW_CACHE_LOCK = threading.Lock()
_ACCOUNT_OVERVIEW_CACHE_TTL_SEC = 15.0
_ACCOUNT_OVERVIEW_CACHE: dict = {"key": None, "ts": 0.0, "payload": None}


def _file_wal_stamp(path: str) -> tuple:
    stamps = []
    for suffix in ("", "-wal"):
        p = f"{path}{suffix}"
        try:
            st = os.stat(p)
            stamps.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append((0, 0))
    return tuple(stamps)


def _single_file_stamp(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


@router.get("/analysis/account-overview")
def get_account_overview():
    """行业分类 × 账户 矩阵——所有账户的 L1/L2 行业持仓权重"""
    from web.backend.database import get_db

    # 1. 全部账户 + 强一致依赖键（用户库 WAL、市场库 WAL、行业映射 CSV、港股汇率 + 15s 短 TTL）
    with get_db() as conn:
        accounts = [dict(r) for r in conn.execute(
            "SELECT id, name, cash_balance, COALESCE(reserve_cash, 0.0) AS reserve_cash FROM accounts ORDER BY name"
        ).fetchall()]
        holdings_rows = conn.execute(
            "SELECT account_id, ts_code, quantity, cost_price FROM holdings ORDER BY account_id, ts_code"
        ).fetchall()

    if not accounts:
        return {"accounts": [], "rows": []}

    industry_csv_path = _resolve_industry_base_path()
    cache_key = (
        tuple((a["id"], a["name"], a.get("cash_balance"), a.get("reserve_cash")) for a in accounts),
        tuple((r[0], r[1], r[2], r[3]) for r in holdings_rows),
        _file_wal_stamp(USER_DB_PATH),
        _file_wal_stamp(MARKET_DB_PATH),
        _single_file_stamp(industry_csv_path),
        get_hkd_cny_rate(),
    )
    now_mono = time.monotonic()
    with _ACCOUNT_OVERVIEW_CACHE_LOCK:
        if (
            _ACCOUNT_OVERVIEW_CACHE["key"] == cache_key
            and _ACCOUNT_OVERVIEW_CACHE["payload"] is not None
            and (now_mono - _ACCOUNT_OVERVIEW_CACHE["ts"]) < _ACCOUNT_OVERVIEW_CACHE_TTL_SEC
        ):
            return deepcopy(_ACCOUNT_OVERVIEW_CACHE["payload"])

    # 2. 每个账户的行业权重（复用 get_industry_weight_map 保持口径一致）
    # wmap: {ts_code -> {industry_l1, industry, industry_l1_actual, industry_actual}}
    # 注意：同一 L1 下多只股票的 industry_l1_actual 相同，取 max 而不是 sum
    all_weights: dict = {}  # {account_id: {l1: {"_l1_weight": float, l2: float, ...}}}
    for acct in accounts:
        wmap = get_industry_weight_map(acct["id"])
        l1l2: dict = {}
        for _code, info in wmap.items():
            l1 = info.get("industry_l1") or ""
            l2 = info.get("industry") or ""
            l1_w = info.get("industry_l1_actual", 0)
            l2_w = info.get("industry_actual", 0)
            if not l1:
                continue
            if l1 not in l1l2:
                l1l2[l1] = {"_l1_weight": l1_w}
            else:
                # 同一 L1 下取 max（值本来就相同，防御性写法）
                l1l2[l1]["_l1_weight"] = max(l1l2[l1]["_l1_weight"], l1_w)
            if l2 and l2 not in l1l2[l1]:
                l1l2[l1][l2] = l2_w
            elif l2:
                l1l2[l1][l2] = max(l1l2[l1][l2], l2_w)
        all_weights[acct["id"]] = l1l2

    # 3. 收集所有 L1→L2 结构（全账户并集）
    all_l1l2: dict = {}
    for acct_weights in all_weights.values():
        for l1, l2_map in acct_weights.items():
            if l1 not in all_l1l2:
                all_l1l2[l1] = set()
            for l2 in l2_map:
                if l2 != "_l1_weight":
                    all_l1l2[l1].add(l2)

    # 4. 组装矩阵行
    rows = []
    for l1 in sorted(all_l1l2.keys()):
        # L1 汇总行
        weights: dict = {}
        for acct in accounts:
            w = all_weights.get(acct["id"], {}).get(l1, {}).get("_l1_weight")
            weights[acct["id"]] = round(w, 4) if w is not None else 0.0
        rows.append({
            "l1_industry": l1,
            "l2_industry": "",
            "row_type": "l1",
            "parent_l1": l1,
            "weights": weights,
        })
        # L2 明细行
        for l2 in sorted(all_l1l2[l1]):
            weights = {}
            for acct in accounts:
                w = all_weights.get(acct["id"], {}).get(l1, {}).get(l2)
                weights[acct["id"]] = round(w, 4) if w is not None else 0.0
            rows.append({
                "l1_industry": l1,
                "l2_industry": l2,
                "row_type": "l2",
                "parent_l1": l1,
                "weights": weights,
            })

    payload = {
        "accounts": [{"account_id": a["id"], "account_name": a["name"]} for a in accounts],
        "rows": rows,
    }
    with _ACCOUNT_OVERVIEW_CACHE_LOCK:
        _ACCOUNT_OVERVIEW_CACHE["key"] = cache_key
        _ACCOUNT_OVERVIEW_CACHE["ts"] = time.monotonic()
        _ACCOUNT_OVERVIEW_CACHE["payload"] = deepcopy(payload)
    return payload
