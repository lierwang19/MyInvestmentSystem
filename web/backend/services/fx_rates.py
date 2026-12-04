# -*- coding: utf-8 -*-
"""港股双柜台识别、上交所港股通汇率同步与 HKD→CNY 折算。

港交所双柜台（RMB Window）：5 位数字以 `8` 开头的 `.HK` 代码（如 83690.HK、
81810.HK、89988.HK）为人民币柜台，报价原币即 CNY，折算系数恒为 1.0；
其余 `.HK` 代码（如 00700.HK、09988.HK）原币为 HKD，汇总人民币市值/总资产时
必须乘以 HKD 汇率。A 股与其他市场一律返回 1.0。

汇率优先级（读取过程绝不触发外网请求，保证离线与单测稳定）：
1. `fx_rates` 表中由上交所同步的每日港股通结算/参考汇率（支持按 trade_date 查历史）；
2. `system_settings['hkd_cny_rate']`（历史手动兼容项，0.5 < val < 2.0）；
3. 默认参考汇率 0.92。
"""
import logging
import math
from typing import Dict, Optional

from web.backend.time_utils import sh_timestamp_str

logger = logging.getLogger(__name__)

DEFAULT_HKD_CNY_RATE = 0.92
FX_PAIR_HKDCNY = "HKDCNY"


def is_hk_rmb_counter(ts_code: str) -> bool:
    """是否为港交所人民币柜台（WR）代码：5 位数字且以 8 开头，如 83690.HK。"""
    code = str(ts_code or "").strip().upper()
    if not code.endswith(".HK"):
        return False
    digits = code[:-3]
    return len(digits) == 5 and digits.isdigit() and digits.startswith("8")


def is_hk_hkd_counter(ts_code: str) -> bool:
    """是否为普通 HKD 柜台代码（含 .HK 后缀且不是人民币柜台），如 00700.HK。"""
    code = str(ts_code or "").strip().upper()
    return code.endswith(".HK") and not is_hk_rmb_counter(code)


def _valid_rate(val) -> Optional[float]:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isfinite(f) and 0.5 < f < 2.0:
        return f
    return None


def _normalize_trade_date(raw) -> str:
    s = str(raw or "").strip().replace("-", "").replace("/", "")
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def _ensure_fx_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fx_rates (
            trade_date TEXT NOT NULL,
            pair TEXT NOT NULL DEFAULT 'HKDCNY',
            settle_buy REAL,
            settle_sell REAL,
            ref_buy REAL,
            ref_sell REAL,
            mid_rate REAL NOT NULL,
            source TEXT DEFAULT 'sse',
            updated_at TEXT,
            PRIMARY KEY (trade_date, pair)
        )
        """
    )


def get_hkd_cny_rate_info(trade_date: Optional[str] = None) -> dict:
    """读取 HKD→CNY 汇率及元数据（严格只读，优先上交所同步的 fx_rates，绝不联网、绝不写库）。

    返回: {"rate": float, "trade_date": Optional[str], "source": str, "is_default": bool}
    """
    norm_date = _normalize_trade_date(trade_date) if trade_date else ""
    try:
        from web.backend.database import get_db_readonly, get_reference_db_readonly

        # 1. 优先只读读取 reference_data.db 的 fx_rates 表（上交所港股通汇率）
        try:
            with get_reference_db_readonly() as rconn:
                if rconn is not None:
                    if norm_date:
                        row = rconn.execute(
                            """
                            SELECT trade_date, mid_rate, settle_sell, settle_buy, ref_sell, ref_buy, source
                            FROM fx_rates
                            WHERE pair = ? AND trade_date <= ?
                            ORDER BY trade_date DESC
                            LIMIT 1
                            """,
                            (FX_PAIR_HKDCNY, norm_date),
                        ).fetchone()
                    else:
                        # 优先取已发布盘后结算汇率的最新交易日；若无则取最新参考汇率
                        row = rconn.execute(
                            """
                            SELECT trade_date, mid_rate, settle_sell, settle_buy, ref_sell, ref_buy, source
                            FROM fx_rates
                            WHERE pair = ? AND (settle_sell IS NOT NULL OR settle_buy IS NOT NULL)
                            ORDER BY trade_date DESC
                            LIMIT 1
                            """,
                            (FX_PAIR_HKDCNY,),
                        ).fetchone()
                        if row is None:
                            row = rconn.execute(
                                """
                                SELECT trade_date, mid_rate, settle_sell, settle_buy, ref_sell, ref_buy, source
                                FROM fx_rates
                                WHERE pair = ?
                                ORDER BY trade_date DESC
                                LIMIT 1
                                """,
                                (FX_PAIR_HKDCNY,),
                            ).fetchone()
                    if row is not None:
                        rate = _valid_rate(row["mid_rate"])
                        if rate is not None:
                            return {
                                "rate": rate,
                                "trade_date": row["trade_date"],
                                "source": row["source"] or "sse",
                                "is_default": False,
                            }
        except Exception:
            pass

        # 2. 兼容旧的 system_settings['hkd_cny_rate']（严格只读）
        with get_db_readonly() as conn:
            if conn is not None:
                row = conn.execute(
                    "SELECT value FROM system_settings WHERE key = 'hkd_cny_rate'"
                ).fetchone()
                if row is not None:
                    rate = _valid_rate(row["value"])
                    if rate is not None:
                        return {
                            "rate": rate,
                            "trade_date": None,
                            "source": "system_settings",
                            "is_default": False,
                        }
    except Exception:
        pass

    return {
        "rate": DEFAULT_HKD_CNY_RATE,
        "trade_date": None,
        "source": "default",
        "is_default": True,
    }


def get_hkd_cny_rate(trade_date: Optional[str] = None) -> float:
    """读取 HKD→CNY 汇率（严格只读，优先上交所同步的 fx_rates，绝不联网、绝不写库）。

    Args:
        trade_date: 可选 YYYYMMDD 或 YYYY-MM-DD；传入时返回该日及之前最近一个交易日的汇率，
                    不传则返回最新生效汇率（优先有结算汇率的最新交易日）。
    """
    return float(get_hkd_cny_rate_info(trade_date=trade_date)["rate"])


def get_hk_fx_status() -> dict:
    """获取当前港股通汇率同步状态（严格只读，供系统设置/数据运维展示）。"""
    effective = get_hkd_cny_rate()
    result = {
        "pair": FX_PAIR_HKDCNY,
        "effective_rate": round(effective, 5),
        "source": "default",
        "total_days": 0,
        "latest_settle": None,
        "latest_ref": None,
    }
    try:
        from web.backend.database import get_reference_db_readonly

        with get_reference_db_readonly() as conn:
            if conn is None:
                return result
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM fx_rates WHERE pair = ?",
                (FX_PAIR_HKDCNY,),
            ).fetchone()
            total_days = int(cnt_row["cnt"]) if cnt_row else 0
            result["total_days"] = total_days

            settle_row = conn.execute(
                """
                SELECT trade_date, settle_buy, settle_sell, mid_rate, source, updated_at
                FROM fx_rates
                WHERE pair = ? AND (settle_buy IS NOT NULL OR settle_sell IS NOT NULL)
                ORDER BY trade_date DESC
                LIMIT 1
                """,
                (FX_PAIR_HKDCNY,),
            ).fetchone()
            if settle_row is not None:
                result["source"] = settle_row["source"] or "sse"
                result["latest_settle"] = {
                    "trade_date": settle_row["trade_date"],
                    "buy": settle_row["settle_buy"],
                    "sell": settle_row["settle_sell"],
                    "mid": settle_row["mid_rate"],
                    "updated_at": settle_row["updated_at"],
                }

            ref_row = conn.execute(
                """
                SELECT trade_date, ref_buy, ref_sell, mid_rate, source, updated_at
                FROM fx_rates
                WHERE pair = ? AND (ref_buy IS NOT NULL OR ref_sell IS NOT NULL)
                ORDER BY trade_date DESC
                LIMIT 1
                """,
                (FX_PAIR_HKDCNY,),
            ).fetchone()
            if ref_row is not None:
                if result["source"] == "default":
                    result["source"] = ref_row["source"] or "sse"
                result["latest_ref"] = {
                    "trade_date": ref_row["trade_date"],
                    "buy": ref_row["ref_buy"],
                    "sell": ref_row["ref_sell"],
                    "mid": ref_row["mid_rate"],
                    "updated_at": ref_row["updated_at"],
                }
    except Exception:
        pass
    return result


def sync_sse_hk_fx_rates() -> dict:
    """从上交所同步港股通每日结算汇兑比率与参考汇率并写入 fx_rates 表。"""
    import akshare as ak
    from web.backend.database import get_reference_db

    merged: Dict[str, Dict[str, Optional[float]]] = {}
    warnings: list[str] = []

    # 1. 上交所港股通结算汇兑比率（独立容错，不因单一接口波动阻断参考汇率）
    try:
        settle_df = ak.stock_sgt_settlement_exchange_rate_sse()
        if settle_df is not None and not settle_df.empty:
            for _, r in settle_df.iterrows():
                if str(r.get("货币种类", "HKD")).strip().upper() != "HKD":
                    continue
                d = _normalize_trade_date(r.get("适用日期"))
                if not d:
                    continue
                buy = _valid_rate(r.get("买入结算汇兑比率"))
                sell = _valid_rate(r.get("卖出结算汇兑比率"))
                if buy is None and sell is None:
                    continue
                item = merged.setdefault(d, {"settle_buy": None, "settle_sell": None, "ref_buy": None, "ref_sell": None})
                item["settle_buy"] = buy
                item["settle_sell"] = sell
    except Exception as exc:
        logger.warning("SSE settlement FX feed failed: %s", exc)
        warnings.append(f"settlement_feed_error: {type(exc).__name__}")

    # 2. 上交所港股通参考汇率（独立容错）
    try:
        ref_df = ak.stock_sgt_reference_exchange_rate_sse()
        if ref_df is not None and not ref_df.empty:
            for _, r in ref_df.iterrows():
                if str(r.get("货币种类", "HKD")).strip().upper() != "HKD":
                    continue
                d = _normalize_trade_date(r.get("适用日期"))
                if not d:
                    continue
                buy = _valid_rate(r.get("参考汇率买入价"))
                sell = _valid_rate(r.get("参考汇率卖出价"))
                if buy is None and sell is None:
                    continue
                item = merged.setdefault(d, {"settle_buy": None, "settle_sell": None, "ref_buy": None, "ref_sell": None})
                item["ref_buy"] = buy
                item["ref_sell"] = sell
    except Exception as exc:
        logger.warning("SSE reference FX feed failed: %s", exc)
        warnings.append(f"reference_feed_error: {type(exc).__name__}")

    if not merged:
        detail = "; ".join(warnings) if warnings else "empty response"
        raise RuntimeError(f"上交所港股通汇率接口未返回有效数据 ({detail})")

    now_str = sh_timestamp_str()
    rows_to_write = []
    for d, vals in sorted(merged.items()):
        sb, ss = vals["settle_buy"], vals["settle_sell"]
        rb, rs = vals["ref_buy"], vals["ref_sell"]
        if sb is not None and ss is not None:
            mid = round((sb + ss) / 2.0, 5)
        elif ss is not None:
            mid = round(ss, 5)
        elif sb is not None:
            mid = round(sb, 5)
        elif rb is not None and rs is not None:
            mid = round((rb + rs) / 2.0, 5)
        elif rs is not None:
            mid = round(rs, 5)
        elif rb is not None:
            mid = round(rb, 5)
        else:
            continue
        rows_to_write.append((d, FX_PAIR_HKDCNY, sb, ss, rb, rs, mid, "sse", now_str))

    with get_reference_db() as conn:
        _ensure_fx_table(conn)
        conn.executemany(
            """
            INSERT INTO fx_rates
                (trade_date, pair, settle_buy, settle_sell, ref_buy, ref_sell, mid_rate, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(trade_date, pair) DO UPDATE SET
                settle_buy  = COALESCE(excluded.settle_buy, fx_rates.settle_buy),
                settle_sell = COALESCE(excluded.settle_sell, fx_rates.settle_sell),
                ref_buy     = COALESCE(excluded.ref_buy, fx_rates.ref_buy),
                ref_sell    = COALESCE(excluded.ref_sell, fx_rates.ref_sell),
                mid_rate    = CASE
                    WHEN COALESCE(excluded.settle_buy, fx_rates.settle_buy) IS NOT NULL
                     AND COALESCE(excluded.settle_sell, fx_rates.settle_sell) IS NOT NULL
                        THEN ROUND((COALESCE(excluded.settle_buy, fx_rates.settle_buy)
                                  + COALESCE(excluded.settle_sell, fx_rates.settle_sell)) / 2.0, 5)
                    WHEN COALESCE(excluded.settle_sell, fx_rates.settle_sell) IS NOT NULL
                        THEN ROUND(COALESCE(excluded.settle_sell, fx_rates.settle_sell), 5)
                    WHEN COALESCE(excluded.settle_buy, fx_rates.settle_buy) IS NOT NULL
                        THEN ROUND(COALESCE(excluded.settle_buy, fx_rates.settle_buy), 5)
                    WHEN COALESCE(excluded.ref_buy, fx_rates.ref_buy) IS NOT NULL
                     AND COALESCE(excluded.ref_sell, fx_rates.ref_sell) IS NOT NULL
                        THEN ROUND((COALESCE(excluded.ref_buy, fx_rates.ref_buy)
                                  + COALESCE(excluded.ref_sell, fx_rates.ref_sell)) / 2.0, 5)
                    ELSE excluded.mid_rate
                END,
                source      = excluded.source,
                updated_at  = excluded.updated_at
            """,
            rows_to_write,
        )
        conn.commit()

    status = get_hk_fx_status()
    status["synced_rows"] = len(rows_to_write)
    status["warnings"] = warnings
    status["partial_failure"] = bool(warnings)
    return status


def to_cny_factor(ts_code: str, trade_date: Optional[str] = None) -> float:
    """按代码返回折算为 CNY 的乘数：HKD 柜台=汇率，A 股及人民币柜台=1.0。"""
    return get_hkd_cny_rate(trade_date=trade_date) if is_hk_hkd_counter(ts_code) else 1.0
