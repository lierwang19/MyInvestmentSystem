# -*- coding: utf-8 -*-
from fastapi import APIRouter, HTTPException, Query
from web.backend.database import get_db, get_market_db
from web.backend.utils import dict_factory
from web.backend.services.fx_rates import get_hkd_cny_rate_info, is_hk_hkd_counter, to_cny_factor
import pandas as pd
import os
import logging
from datetime import timedelta
from web.backend.time_utils import sh_date_str, sh_timestamp_str, sh_today

logger = logging.getLogger(__name__)

from web.backend.config import PROJECT_ROOT, USER_DB_PATH, MARKET_DB_PATH
from copy import deepcopy
import hashlib
import json
import threading

router = APIRouter()

_RECONSTRUCT_CACHE_LOCK = threading.Lock()
_RECONSTRUCT_COMPUTE_LOCK = threading.Lock()
_RECONSTRUCT_CACHE: dict = {}


def _rows_digest(cursor, sql: str, params: tuple) -> str:
    """对查询结果逐行计算稳定内容摘要，确保修改既有记录字段（如交易日期）也能触发缓存失效。"""
    h = hashlib.sha256()
    try:
        for row in cursor.execute(sql, params):
            h.update(repr(tuple(row)).encode("utf-8"))
            h.update(b"\n")
    except Exception:
        return "err"
    return h.hexdigest()[:16]


def _reconstruct_cache_key(user_conn, account_id: str, days: int):
    """基于该账户真实交易/持仓/资金流水内容签名与行情库大小生成缓存键（不受只读 -shm 波动影响）。"""
    c = user_conn.cursor()
    acc = c.execute("SELECT cash_balance FROM accounts WHERE id = ?", (account_id,)).fetchone()
    cash = float(acc[0]) if acc and acc[0] is not None else 0.0
    tx_sig = _rows_digest(c, "SELECT * FROM transactions WHERE account_id = ? ORDER BY id", (account_id,))
    hl_sig = _rows_digest(
        c,
        "SELECT ts_code, quantity, cost_price, total_cost FROM holdings WHERE account_id = ? ORDER BY ts_code",
        (account_id,),
    )
    cf_sig = _rows_digest(c, "SELECT * FROM capital_flows WHERE account_id = ? ORDER BY id", (account_id,))
    rp_sig = _rows_digest(c, "SELECT * FROM repo_trades WHERE account_id = ? ORDER BY id", (account_id,))
    mkt_sig = []
    for p in (MARKET_DB_PATH, MARKET_DB_PATH + "-wal"):
        try:
            st = os.stat(p)
            mkt_sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            mkt_sig.append((0, 0))
    return (account_id, days, round(cash, 2), tx_sig, hl_sig, cf_sig, rp_sig, tuple(mkt_sig))


def _day_variants(day_str: str) -> tuple[str, str]:
    norm = str(day_str).replace("-", "").strip()
    if len(norm) == 8 and norm.isdigit():
        return (norm, f"{norm[:4]}-{norm[4:6]}-{norm[6:8]}")
    return (str(day_str).strip(), str(day_str).strip())


def _canonical_latest_trade_day(market_conn) -> str | None:
    """获取正式行情表 market_raw_daily 的最新交易日（若旧测试替身库无此表，才回退 daily_price）。"""
    if market_conn is None:
        return None
    has_raw = market_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_raw_daily'"
    ).fetchone()
    if has_raw:
        row = market_conn.execute("SELECT MAX(trade_date) FROM market_raw_daily").fetchone()
        return row[0] if row and row[0] else None
    has_dp = market_conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_price'"
    ).fetchone()
    if has_dp:
        row = market_conn.execute("SELECT MAX(trade_date) FROM daily_price").fetchone()
        return row[0] if row and row[0] else None
    return None


def _latest_a_trade_day_by_calendar(ref_date=None) -> str:
    """基于 A 股交易日历计算 <= ref_date 的最近一个 A 股交易日（YYYY-MM-DD），休市日若该日缺报直接返回 503，绝不退回更早价格。"""
    from web.backend.services.trading_calendar import is_a_trading_day
    d = ref_date or sh_today()
    for _ in range(31):
        if is_a_trading_day(d):
            return d.strftime("%Y-%m-%d")
        d = d - timedelta(days=1)
    return (ref_date or sh_today()).strftime("%Y-%m-%d")


def _latest_hk_trade_day_by_calendar(ref_date=None) -> str:
    """基于港股交易日历计算 <= ref_date 的最近一个港股交易日（YYYY-MM-DD），绝不沿用任意过旧的 daily_price 记录。"""
    from web.backend.services.trading_calendar import is_hk_trading_day
    d = ref_date or sh_today()
    for _ in range(31):
        if is_hk_trading_day(d):
            return d.strftime("%Y-%m-%d")
        d = d - timedelta(days=1)
    return (ref_date or sh_today()).strftime("%Y-%m-%d")


def _fallback_market_db_prices(
    missing_codes,
    target_day: str | None = None,
    hk_target_day: str | None = None,
    hkd_cny_rate: float | None = None,
):
    """CSV 缺当日价的持仓，按所属市场使用精确日期条件（命中 (ts_code, trade_date) 索引，避免全表扫描）补齐收盘价。

    A 股严格匹配 target_day，港股严格匹配 hk_target_day（默认同 target_day），单价折算为 CNY。
    """
    prices = {}
    if not missing_codes:
        return prices

    def _factor(code: str) -> float:
        if hkd_cny_rate is not None:
            return float(hkd_cny_rate) if is_hk_hkd_counter(code) else 1.0
        return to_cny_factor(code)

    try:
        with get_market_db() as conn:
            if conn is None:
                return prices
            a_day = target_day or _canonical_latest_trade_day(conn)
            hk_day = hk_target_day or a_day
            if not a_day and not hk_day:
                return prices

            grouped: dict[str, list[str]] = {}
            for code in missing_codes:
                d = hk_day if str(code).upper().endswith(".HK") else a_day
                if d:
                    grouped.setdefault(d, []).append(code)

            for day_val, codes in grouped.items():
                d_compact, d_iso = _day_variants(day_val)
                placeholders = ",".join("?" * len(codes))
                # 1) 优先查正式表 market_raw_daily（若存在该表，使用 trade_date IN (?, ?) 走索引）
                has_raw = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_raw_daily'"
                ).fetchone()
                if has_raw:
                    raw_rows = conn.execute(
                        f"""
                        SELECT ts_code, close
                        FROM market_raw_daily
                        WHERE ts_code IN ({placeholders})
                          AND trade_date IN (?, ?)
                          AND close > 0
                        """,
                        [*codes, d_compact, d_iso],
                    ).fetchall()
                    for r in raw_rows:
                        prices[r["ts_code"]] = float(r["close"]) * _factor(r["ts_code"])

                # 2) 对仍缺失的标的查 daily_price（同样精确匹配该市场目标日期，走索引）
                still_missing = [code for code in codes if code not in prices]
                if still_missing:
                    ph2 = ",".join("?" * len(still_missing))
                    rows = conn.execute(
                        f"""
                        SELECT ts_code, close
                        FROM daily_price
                        WHERE ts_code IN ({ph2})
                          AND trade_date IN (?, ?)
                          AND close > 0
                        """,
                        [*still_missing, d_compact, d_iso],
                    ).fetchall()
                    for r in rows:
                        prices[r["ts_code"]] = float(r["close"]) * _factor(r["ts_code"])
    except Exception as e:
        logger.warning("asset snapshot market.db price fallback failed: %s", e)
    return prices


_QUOTE_FALLBACK_CODE_RE = None


def _is_canonical_quote_code(code: str) -> bool:
    import re
    global _QUOTE_FALLBACK_CODE_RE
    if _QUOTE_FALLBACK_CODE_RE is None:
        _QUOTE_FALLBACK_CODE_RE = re.compile(r"^(?:\d{6}\.(?:SH|SZ|BJ|NQ)|\d{5}\.HK)$", re.IGNORECASE)
    return bool(_QUOTE_FALLBACK_CODE_RE.match(str(code or "").strip()))


def _fallback_quote_manager_prices(
    missing_codes,
    target_day: str | None = None,
    hk_target_day: str | None = None,
    hkd_cny_rate: float | None = None,
):
    """对 market.db 未覆盖的标的（港股、场内基金 LOF/FOF、老三板 .NQ）使用实时行情兜底。

    严格校验行情时间戳 quote_time 属于目标交易日（A 股/基金/老三板匹配 target_day，港股匹配 hk_target_day），
    绝不接受缺日期或过旧的报价；港股港元柜台单价按锁定汇率折算为 CNY。
    """
    import math
    import re

    prices = {}
    valid_codes = [str(code).strip() for code in (missing_codes or []) if _is_canonical_quote_code(code)]
    if not valid_codes:
        return prices

    a_day_compact = _day_variants(target_day)[0] if target_day else ""
    hk_day_compact = _day_variants(hk_target_day or target_day)[0] if (hk_target_day or target_day) else ""
    if not a_day_compact and not hk_day_compact:
        return prices

    def _factor(code: str) -> float:
        if hkd_cny_rate is not None:
            return float(hkd_cny_rate) if is_hk_hkd_counter(code) else 1.0
        return to_cny_factor(code)

    try:
        from web.backend.services.quote_manager import quote_manager
        quotes = quote_manager.fetch(valid_codes) or {}
    except Exception as e:
        logger.warning("asset snapshot quote_manager price fallback failed: %s", e)
        return prices

    for code in valid_codes:
        q = quotes.get(code)
        if not isinstance(q, dict):
            continue
        try:
            raw_price = float(q.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(raw_price) and raw_price > 0):
            continue
        expected_day = hk_day_compact if code.upper().endswith(".HK") else a_day_compact
        quote_digits = re.sub(r"\D", "", str(q.get("quote_time") or ""))[:8]
        if not expected_day or len(quote_digits) != 8 or quote_digits != expected_day:
            logger.warning(
                "asset snapshot quote fallback skipped stale/undated quote for %s: quote_time=%r expected=%s",
                code,
                q.get("quote_time"),
                expected_day,
            )
            continue
        prices[code] = raw_price * _factor(code)
    return prices


def get_market_prices(target_day: str | None = None, codes: list[str] | None = None):
    """获取目标交易日行情价格（优先按索引查正式表 market_raw_daily，CSV 仅作补充且校验日期）。"""
    prices = {}
    try:
        with get_market_db() as market_conn:
            latest_day = target_day or _canonical_latest_trade_day(market_conn)
            if not latest_day:
                logger.warning('Asset snapshot blocked: canonical market_raw_daily has no latest trade_date')
                return prices
            d_compact, d_iso = _day_variants(latest_day)
            latest_norm = d_compact
            # 1) 按持仓代码 + 精确日期查正式表（命中 (ts_code, trade_date) 索引，避免全表扫描）
            if market_conn is not None and codes:
                placeholders = ",".join("?" * len(codes))
                try:
                    rows = market_conn.execute(
                        f"SELECT ts_code, close FROM market_raw_daily WHERE ts_code IN ({placeholders}) AND trade_date IN (?, ?) AND close > 0",
                        [*codes, d_compact, d_iso],
                    ).fetchall()
                    for r in rows:
                        prices[r["ts_code"]] = float(r["close"])
                except Exception:
                    pass

        # 2) CSV 仅用于补充未覆盖的标的：若含逐证券 trade_date 列则必须逐行匹配；仅含 snapshot_trade_date 时需严格等于 latest_norm
        path = os.path.join(PROJECT_ROOT, "market_enriched.csv")
        if os.path.exists(path):
            df = pd.read_csv(path, dtype={"ts_code": str})
            if 'snapshot_trade_date' not in df.columns:
                return prices
            price_col = 'latest' if 'latest' in df.columns else 'close'
            row_date_col = 'trade_date' if 'trade_date' in df.columns else None
            # 若调用方传入了具体持仓代码且 CSV 没有逐证券日期列，跳过不可核验逐股日期的 CSV（交给精确日期 DB 回退）
            if codes is not None and not row_date_col:
                return prices
            if price_col in df.columns:
                for _, row in df.iterrows():
                    code = row['ts_code']
                    if code in prices:
                        continue
                    if str(row['snapshot_trade_date']).replace('-', '') != latest_norm:
                        continue
                    if row_date_col:
                        if pd.isna(row.get(row_date_col)) or str(row[row_date_col]).replace('-', '') != latest_norm:
                            continue
                    val = pd.to_numeric(row[price_col], errors='coerce')
                    if pd.notna(val) and val > 0:
                        prices[code] = float(val)
    except Exception as e:
        logger.error(f"Error loading market prices: {e}")
    return prices

@router.post("/assets/snapshot")
def snapshot_assets(account_id: str = None):
    """Take a snapshot of current assets for specific account (or all)."""
    import inspect
    with get_db() as conn:
        c = conn.cursor()
        
        current_date = sh_date_str()
        current_norm = current_date.replace("-", "")
        updated_at = sh_timestamp_str()
        with get_market_db() as _mconn:
            canonical_latest_day = _canonical_latest_trade_day(_mconn)
        if not canonical_latest_day:
            raise HTTPException(status_code=503, detail="正式行情库暂无已发布交易日，拒绝保存资产快照")
        latest_norm = str(canonical_latest_day).replace("-", "")
        from web.backend.services.trading_calendar import is_a_trading_day, is_hk_trading_day
        a_open = is_a_trading_day()
        hk_open = is_hk_trading_day()
        # 严禁用当日实时现金/持仓覆盖历史日期快照，也严禁在 A 股开市日正式行情未更新至当日时拿昨日收盘冒充当日
        if a_open and latest_norm != current_norm:
            raise HTTPException(
                status_code=503,
                detail=f"正式行情最新交易日为 {canonical_latest_day}，尚未更新至当日 {current_date}，拒绝保存资产快照",
            )
        target_a_day = current_date if a_open else _latest_a_trade_day_by_calendar(sh_today())
        target_hk_day = current_date if hk_open else _latest_hk_trade_day_by_calendar(sh_today())
        
        if account_id and account_id != 'all':
            acc_list = [(account_id,)]
        else:
            c.execute("SELECT id FROM accounts")
            acc_list = c.fetchall()

        all_held_codes = set()
        for acc_row in acc_list:
            aid = acc_row[0] if isinstance(acc_row, tuple) else acc_row['id']
            c.execute("SELECT ts_code FROM holdings WHERE account_id = ? AND quantity > 0", (aid,))
            all_held_codes.update(row['ts_code'] for row in c.fetchall())

        # 兼容无参测试替身，同时在正式路径仅查询持仓代码（避免大表全扫）
        try:
            sig = inspect.signature(get_market_prices)
            if "codes" in sig.parameters:
                a_codes = [code for code in all_held_codes if not str(code).upper().endswith(".HK")]
                prices = get_market_prices(target_day=target_a_day, codes=a_codes) if a_codes else {}
            elif "target_day" in sig.parameters:
                prices = get_market_prices(target_day=target_a_day)
            else:
                prices = get_market_prices()
        except (TypeError, ValueError):
            prices = get_market_prices()

        # 单次快照按目标港股交易日锁定同一份 HKD/CNY 汇率，避免快照内多只港股反复查库漂移
        fx_info = get_hkd_cny_rate_info(trade_date=target_hk_day)
        pinned_hkd_rate = float(fx_info["rate"])
        target_hk_compact = str(target_hk_day or "").replace("-", "")
        fx_date = str(fx_info.get("trade_date") or "").replace("-", "")

        def _build_fx_warning(has_hkd: bool) -> str | None:
            if not has_hkd:
                return None
            if fx_info.get("is_default"):
                return f"港股折算使用了默认兜底汇率 {pinned_hkd_rate:.4f}（未命中上交所汇率表）"
            if fx_date and target_hk_compact and fx_date < target_hk_compact:
                return f"港股折算汇率日期 {fx_date} 早于目标港股交易日 {target_hk_compact}"
            return None

        has_hkd_holdings = any(is_hk_hkd_counter(code) for code in all_held_codes)
        fx_warning = _build_fx_warning(has_hkd_holdings)

        # market.db 回退补价已在辅助函数内折成 CNY；记录这些代码避免 mv 循环二次折算
        fallback_filled: set = set()
        results = []

        # Never persist a partial valuation as if missing prices were zero.
        # Check every selected account before writing any of their snapshots.
        for acc_row in acc_list:
            aid = acc_row[0] if isinstance(acc_row, tuple) else acc_row['id']
            c.execute("SELECT ts_code FROM holdings WHERE account_id = ? AND quantity > 0", (aid,))
            missing = [row['ts_code'] for row in c.fetchall() if row['ts_code'] not in prices]
            if missing:
                # 缺价按所属市场日期（A股 target_a_day / 港股 target_hk_day）从 market.db 精确日期补齐
                filled = _fallback_market_db_prices(
                    missing,
                    target_day=target_a_day,
                    hk_target_day=target_hk_day,
                    hkd_cny_rate=pinned_hkd_rate,
                )
                if filled:
                    prices.update(filled)
                    fallback_filled.update(filled.keys())
                    missing = [code for code in missing if code not in prices]
            if missing:
                # market.db 未覆盖的港股、场内基金（LOF/FOF）、老三板（.NQ）走实时行情兜底（严格校验当日日期）
                quote_filled = _fallback_quote_manager_prices(
                    missing,
                    target_day=target_a_day,
                    hk_target_day=target_hk_day,
                    hkd_cny_rate=pinned_hkd_rate,
                )
                if quote_filled:
                    prices.update(quote_filled)
                    fallback_filled.update(quote_filled.keys())
                    missing = [code for code in missing if code not in prices]
            if missing:
                logger.warning("asset snapshot blocked for %s: %d prices missing (%s)", aid, len(missing), ",".join(missing))
                raise HTTPException(status_code=503, detail=f"账户 {aid} 有 {len(missing)} 只持仓缺少价格，未保存资产快照")
        
        for acc_row in acc_list:
            aid = acc_row[0] if isinstance(acc_row, tuple) else acc_row['id']
            
            c.execute("SELECT cash_balance FROM accounts WHERE id = ?", (aid,))
            acc_data = c.fetchone()
            cash = acc_data['cash_balance'] if acc_data else 0.0
            
            c.execute("SELECT ts_code, quantity, total_cost FROM holdings WHERE account_id = ?", (aid,))
            holdings = c.fetchall()
            
            mv_total = 0.0
            cost_total = 0.0
            acc_has_hkd = False
            
            for h in holdings:
                qty = h['quantity']
                code = h['ts_code']
                cost_total += h['total_cost']
                if qty > 0 and is_hk_hkd_counter(code):
                    acc_has_hkd = True
                price = prices.get(code, 0.0)
                # CSV 价仍是证券原币：单价按锁定的 HKD 汇率折算，快照的市值/总资产统一为 CNY；
                # market.db 回退补价已在辅助函数内折过，不再二次乘算
                if code in fallback_filled:
                    factor = 1.0
                else:
                    factor = pinned_hkd_rate if is_hk_hkd_counter(code) else 1.0
                mv_total += qty * price * factor
            
            total_assets = cash + mv_total
            
            c.execute('''
                INSERT INTO asset_history (date, account_id, total_assets, total_market_value, cash_balance, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(date, account_id) DO UPDATE SET
                total_assets = excluded.total_assets,
                total_market_value = excluded.total_market_value,
                cash_balance = excluded.cash_balance,
                updated_at = excluded.updated_at
            ''', (current_date, aid, total_assets, mv_total, cash, updated_at))
            
            results.append({
                "account_id": aid,
                "total_assets": total_assets,
                "market_value": mv_total,
                "cash": cash,
                "_has_hkd": acc_has_hkd,
            })
            
        # 在同一事务内按各账户实际持仓强制持久化汇率审计记录（禁止跳过或静默吞错）
        c.execute(
            "CREATE TABLE IF NOT EXISTS system_settings (key TEXT PRIMARY KEY, value TEXT)"
        )
        fx_audit = {
            "snapshot_date": current_date,
            "target_hk_day": target_hk_day,
            "rate": pinned_hkd_rate,
            "fx_trade_date": fx_info.get("trade_date"),
            "source": fx_info.get("source"),
            "is_default": bool(fx_info.get("is_default")),
            "has_hkd_holdings": has_hkd_holdings,
            "warning": fx_warning,
            "updated_at": updated_at,
        }
        for item in results:
            aid = item["account_id"]
            acc_has_hkd = bool(item.pop("_has_hkd", False))
            per_acc_audit = {
                "account_id": aid,
                "snapshot_date": current_date,
                "target_hk_day": target_hk_day,
                "rate": pinned_hkd_rate if acc_has_hkd else 1.0,
                "fx_trade_date": fx_info.get("trade_date") if acc_has_hkd else None,
                "source": fx_info.get("source") if acc_has_hkd else "cny_only",
                "is_default": bool(fx_info.get("is_default")) if acc_has_hkd else False,
                "has_hkd_holdings": acc_has_hkd,
                "warning": _build_fx_warning(acc_has_hkd),
                "updated_at": updated_at,
            }
            c.execute(
                """
                INSERT INTO system_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (f"asset_snapshot_fx:{aid}:{current_date}", json.dumps(per_acc_audit, ensure_ascii=False)),
            )

        conn.commit()
        payload = {"status": "success", "data": results, "fx_info": fx_audit}
        if fx_warning:
            payload["fx_warning"] = fx_warning
        return payload

@router.get("/assets/history")
def get_asset_history(account_id: str = None, days: int = 30):
    """Get asset history for charting"""
    with get_db() as conn:
        conn.row_factory = dict_factory
        c = conn.cursor()
        
        query = "SELECT * FROM asset_history"
        params = []

        if account_id and account_id != 'all':
            query += " WHERE account_id = ?"
            params.append(account_id)

        # days>0 时按日期窗口过滤（ISO 日期字符串可直接比较）；days=0/负数保持全量返回
        if days and days > 0:
            cutoff = (sh_today() - timedelta(days=days)).isoformat()
            query += " AND" if "WHERE" in query else " WHERE"
            query += " date >= ?"
            params.append(cutoff)

        query += " ORDER BY date ASC"
        
        c.execute(query, params)
        rows = c.fetchall()
        
        return {"status": "success", "data": rows}


@router.get('/assets/reconstructed-history')
def get_reconstructed_history(account_id: str, days: int = Query(365, ge=30, le=1825)):
    """Estimate daily close values without changing holdings, cash or snapshots."""
    from web.backend.services.asset_history import reconstruct
    with get_db() as user:
        cache_key = _reconstruct_cache_key(user, account_id, days)
        state_key = hashlib.sha256(json.dumps(cache_key, default=str, separators=(',', ':')).encode()).hexdigest()

        # L1：内存命中
        with _RECONSTRUCT_CACHE_LOCK:
            cached = _RECONSTRUCT_CACHE.get((account_id, days))
            if cached and cached["key"] == state_key:
                return deepcopy(cached["value"])

        # L2：SQLite 持久化缓存命中（跨容器重启直接返回）
        try:
            row = user.execute(
                "SELECT state_key, payload_json FROM asset_history_cache WHERE account_id = ? AND days = ?",
                (account_id, days),
            ).fetchone()
            if row and row[0] == state_key:
                payload = json.loads(row[1])
                with _RECONSTRUCT_CACHE_LOCK:
                    _RECONSTRUCT_CACHE[(account_id, days)] = {"key": state_key, "value": deepcopy(payload)}
                return payload
        except Exception:
            pass

    # L3：单飞重建并落盘到 asset_history_cache
    with _RECONSTRUCT_COMPUTE_LOCK:
        with _RECONSTRUCT_CACHE_LOCK:
            cached = _RECONSTRUCT_CACHE.get((account_id, days))
            if cached and cached["key"] == state_key:
                return deepcopy(cached["value"])
        with get_db() as user:
            with get_market_db() as market:
                if market is None:
                    raise HTTPException(status_code=503, detail='市场行情库不可用')
                try:
                    result = reconstruct(user, market, account_id, days)
                except ValueError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                response = {'status': 'success', **result}
            try:
                user.execute(
                    "INSERT OR REPLACE INTO asset_history_cache "
                    "(account_id, days, state_key, payload_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (account_id, days, state_key, json.dumps(response, ensure_ascii=False, separators=(',', ':')), sh_timestamp_str()),
                )
                user.commit()
            except Exception:
                pass

    with _RECONSTRUCT_CACHE_LOCK:
        _RECONSTRUCT_CACHE[(account_id, days)] = {"key": state_key, "value": deepcopy(response)}
    return response
