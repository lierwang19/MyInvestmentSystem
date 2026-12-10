# -*- coding: utf-8 -*-
"""
交易日历工具 — 基于 exchange-calendars 判断各市场交易日

支持：
  - A 股（XSHG，上交所日历，同步适用深交所）
  - 港股（XHKG）

如果 exchange-calendars 未安装或初始化失败，自动降级为"仅周末过滤"模式，
行为与原 is_trading_hours() 一致，不影响基本功能。

使用方式：
    from web.backend.services.trading_calendar import is_a_trading_day, is_hk_trading_day

    if not is_a_trading_day():
        return  # 今日非交易日，跳过

依赖：pip install exchange-calendars>=4.0,<5.0
"""

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)
CST = timezone(timedelta(hours=8))

try:
    import exchange_calendars as xcals
    _XCALS_AVAILABLE = True
    logger.info("[trading_calendar] exchange-calendars 已加载")
except ImportError:
    xcals = None  # type: ignore[assignment]
    _XCALS_AVAILABLE = False
    logger.warning("[trading_calendar] exchange-calendars 未安装，降级为周末过滤模式（节假日不检测）")


# 日期级缓存：避免每次轮询都查询日历（key: "XSHG:2026-03-25"）
_cache: dict = {}


def _today_cst() -> date:
    return datetime.now(CST).date()


def is_trading_day(market_code: str, dt: Optional[date] = None) -> bool:
    """
    判断给定日期是否为指定市场交易日。

    Args:
        market_code: 'XSHG'（A 股上交所）或 'XHKG'（港交所）
        dt: 日期，默认当天（CST）

    Returns:
        True = 交易日，False = 非交易日（含周末、节假日）
    """
    if dt is None:
        dt = _today_cst()

    cache_key = f"{market_code}:{dt}"
    if cache_key in _cache:
        return _cache[cache_key]

    if not _XCALS_AVAILABLE:
        # 降级：只过滤周末，不检测节假日
        result = dt.weekday() < 5
        _cache[cache_key] = result
        return result

    try:
        cal = xcals.get_calendar(market_code)
        result = bool(cal.is_session(str(dt)))
        _cache[cache_key] = result
        return result
    except Exception as e:
        logger.warning(f"[trading_calendar] {market_code} 日历查询失败: {e}，降级为周末过滤")
        result = dt.weekday() < 5
        _cache[cache_key] = result
        return result


def is_a_trading_day(dt: Optional[date] = None) -> bool:
    """当天是否为 A 股交易日（含节假日检测）"""
    return is_trading_day('XSHG', dt)


def is_hk_trading_day(dt: Optional[date] = None) -> bool:
    """当天是否为港股交易日（含节假日检测）"""
    return is_trading_day('XHKG', dt)


DEFAULT_GAP_WINDOW_CAL_DAYS = 30


def normalize_iso_date(raw: Optional[str]) -> str:
    """将 YYYYMMDD 或 YYYY-MM-DD 规范为 YYYY-MM-DD；无效返回空串。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    digits = s.replace("-", "")
    if len(digits) >= 8 and digits[:8].isdigit():
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def compute_daily_price_gaps(
    con,
    universe_list_dates: dict[str, str],
    end_date_iso: str,
    *,
    window_cal_days: int = DEFAULT_GAP_WINDOW_CAL_DAYS,
) -> dict:
    """
    统一计算 daily_price 在近 window_cal_days 自然日内的 A 股交易日缺口。

    口径（调度跳过、补漏选股、ETL 起点回补、采后验收共用）：
    - 严格限定在 universe_list_dates 键集合内（不被清单外证券掩盖）；
    - 按个股 list_date 自动排除上市前日期（d < list_date）；
    - 若 market.db 存在 market_aggregate_suspension 表，自动排除已核实停牌日期
      （since <= d 且 (valid_through 为空或 d <= valid_through)）。
    """
    end_iso = normalize_iso_date(end_date_iso)
    if not end_iso or not universe_list_dates:
        return {
            "expected_days": [],
            "gaps_by_code": {},
            "gaps_by_day": {},
            "expected_count_by_day": {},
            "target_day_missing": set(),
            "target_day_expected_count": 0,
        }

    end_d = date.fromisoformat(end_iso)
    start_d = end_d - timedelta(days=max(0, int(window_cal_days)))
    expected_days: list[str] = []
    cur = start_d
    while cur <= end_d:
        if is_a_trading_day(cur):
            expected_days.append(cur.isoformat())
        cur += timedelta(days=1)
    if not expected_days:
        expected_days = [end_iso]

    # 读取已核实停牌证据（如存在）
    suspensions: dict[str, tuple[str, str]] = {}
    try:
        has_susp = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_aggregate_suspension'"
        ).fetchone()
        if has_susp:
            cols = {str(r[1]) for r in con.execute("PRAGMA table_info(market_aggregate_suspension)").fetchall()}
            if "ts_code" in cols and "since" in cols:
                if "valid_through" in cols:
                    srows = con.execute(
                        "SELECT ts_code, since, valid_through FROM market_aggregate_suspension"
                    ).fetchall()
                else:
                    srows = [
                        (r[0], r[1], "")
                        for r in con.execute("SELECT ts_code, since FROM market_aggregate_suspension").fetchall()
                    ]
                for code, since_raw, vt_raw in srows:
                    c = str(code or "").strip()
                    since_iso = normalize_iso_date(since_raw)
                    vt_iso = normalize_iso_date(vt_raw)
                    if c and since_iso:
                        suspensions[c] = (since_iso, vt_iso)
    except Exception:
        suspensions = {}

    # 一次性读取窗口内已有行情（兼容 YYYY-MM-DD 与 YYYYMMDD）
    start_iso = expected_days[0]
    start_compact = start_iso.replace("-", "")
    end_compact = end_iso.replace("-", "")
    have_by_code: dict[str, set[str]] = {}
    rows = con.execute(
        """
        SELECT ts_code, trade_date FROM daily_price
        WHERE (trade_date >= ? AND trade_date <= ?)
           OR (trade_date >= ? AND trade_date <= ?)
        """,
        (start_iso, end_iso, start_compact, end_compact),
    ).fetchall()
    for code, td in rows:
        if code in universe_list_dates:
            td_iso = normalize_iso_date(td)
            if td_iso:
                have_by_code.setdefault(code, set()).add(td_iso)

    gaps_by_code: dict[str, list[str]] = {}
    gaps_by_day: dict[str, list[str]] = {}
    expected_count_by_day: dict[str, int] = {d: 0 for d in expected_days}

    for code, list_raw in universe_list_dates.items():
        list_iso = normalize_iso_date(list_raw)
        susp = suspensions.get(code)
        have = have_by_code.get(code, set())
        for d in expected_days:
            if list_iso and d < list_iso:
                continue
            if susp is not None:
                s_since, s_vt = susp
                if d >= s_since and (not s_vt or d <= s_vt):
                    continue
            expected_count_by_day[d] += 1
            if d not in have:
                gaps_by_code.setdefault(code, []).append(d)
                gaps_by_day.setdefault(d, []).append(code)

    target_day_missing = set(gaps_by_day.get(end_iso, []))
    target_day_expected_count = expected_count_by_day.get(end_iso, 0)
    return {
        "expected_days": expected_days,
        "gaps_by_code": gaps_by_code,
        "gaps_by_day": gaps_by_day,
        "expected_count_by_day": expected_count_by_day,
        "target_day_missing": target_day_missing,
        "target_day_expected_count": target_day_expected_count,
    }
