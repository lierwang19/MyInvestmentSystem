# -*- coding: utf-8 -*-
"""
AI Risk Analysis API — streams LLM analysis for individual stocks.
Data sources: SQLite DBs + akshare news + workstation sglang (qwen).
"""
import json
import logging
import math
import re

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from web.backend.config import USER_DB_PATH, MARKET_DB_PATH
from web.backend.database import get_db, get_market_db
from web.backend.services import sglang_client

logger = logging.getLogger(__name__)
router = APIRouter()


# ── helpers ───────────────────────────────────────────────────────────────────

def to_plain_code(ts_code: str) -> str:
    """601318.SH → 601318  (for akshare and other non-ts interfaces)"""
    return ts_code.split(".")[0]


_PERIOD_RE = re.compile(r"^([0-9]{4})-(03-31|06-30|09-30|12-31)$")


def _finite(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _compute_hist_ttm(by_period: dict[str, dict], period_end: str):
    match = _PERIOD_RE.match(period_end or "")
    if not match:
        return None
    cur_row = by_period.get(period_end)
    if not cur_row or not _finite(cur_row.get("parent_profit")):
        return None
    cur_profit = float(cur_row["parent_profit"])
    year = int(match.group(1))
    mmdd = match.group(2)
    if mmdd == "12-31":
        return cur_profit
    prev_fy = by_period.get(f"{year - 1}-12-31")
    prev_sq = by_period.get(f"{year - 1}-{mmdd}")
    if (
        not prev_fy
        or not prev_sq
        or not _finite(prev_fy.get("parent_profit"))
        or not _finite(prev_sq.get("parent_profit"))
    ):
        return None
    return cur_profit + float(prev_fy["parent_profit"]) - float(prev_sq["parent_profit"])


def _fmt(val, fmt=".2f", fallback="—"):
    try:
        num = float(val) if val is not None else None
        return format(num, fmt) if (num is not None and math.isfinite(num)) else fallback
    except (TypeError, ValueError):
        return fallback


# ── data fetching ─────────────────────────────────────────────────────────────

def _fetch_db_data(ts_code: str) -> dict:
    """
    Pull all relevant data for ts_code from user_data.db and market.db.
    Raises RuntimeError if critical tables are inaccessible.
    """
    data: dict = {}

    # user_data.db
    try:
        with get_db() as conn:
            c = conn.cursor()

            c.execute("SELECT * FROM risk_flags WHERE ts_code=? LIMIT 1", (ts_code,))
            row = c.fetchone()
            data["risk"] = dict(row) if row else {}

            c.execute("SELECT * FROM stock_pool WHERE ts_code=? LIMIT 1", (ts_code,))
            row = c.fetchone()
            data["pool"] = dict(row) if row else {}
    except Exception as e:
        raise RuntimeError(f"user_data.db 查询失败: {e}")

    # market.db
    try:
        with get_market_db() as conn:
            if not conn:
                raise RuntimeError("market.db 无法连接")
            c = conn.cursor()
            tables = {
                r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }

            if "market_raw_daily" in tables:
                c.execute(
                    "SELECT trade_date, close FROM market_raw_daily WHERE ts_code=? ORDER BY trade_date DESC LIMIT 5",
                    (ts_code,),
                )
                data["prices"] = [dict(r) for r in c.fetchall()]
            elif "daily_price" in tables:
                c.execute(
                    "SELECT trade_date, close FROM daily_price WHERE ts_code=? ORDER BY trade_date DESC LIMIT 5",
                    (ts_code,),
                )
                data["prices"] = [dict(r) for r in c.fetchall()]
            else:
                data["prices"] = []

            has_mv = "market_valuation" in tables
            has_hist = "tdx_financial_history" in tables
            has_mv_row = False
            signature_invalid = False
            period_end = None
            bvps = None
            eps_ttm = None
            parent_profit_ttm = None
            total_shares = None

            if has_mv:
                from web.backend.services import deduct_valuation

                mv_cols = {
                    r[1] for r in c.execute("PRAGMA table_info(market_valuation)").fetchall()
                }
                c.execute(
                    "SELECT trade_date, close, pb, pe_ttm, pb_status, pe_status, details "
                    "FROM market_valuation WHERE ts_code=? ORDER BY trade_date DESC LIMIT 1",
                    (ts_code,),
                )
                row = c.fetchone()
                if row:
                    has_mv_row = True
                    rdict = dict(row)
                    details = {}
                    if deduct_valuation.has_canonical_signature_tables(tables, mv_cols):
                        verified = deduct_valuation.verified_valuations(
                            conn, [ts_code], str(rdict.get("trade_date") or "")
                        )
                        vrow = verified.get(ts_code)
                        if vrow is None:
                            signature_invalid = True
                            data["valuation"] = {"source": "market_valuation"}
                        else:
                            rdict = vrow
                            if isinstance(vrow.get("details"), dict):
                                details = vrow["details"]
                    else:
                        raw_details = rdict.get("details")
                        if raw_details:
                            try:
                                parsed = json.loads(raw_details)
                                if isinstance(parsed, dict):
                                    details = parsed
                            except (TypeError, ValueError):
                                details = {}

                    if not signature_invalid:
                        raw_ttm = details.get("parent_profit_ttm")
                        if _finite(raw_ttm):
                            parent_profit_ttm = float(raw_ttm)
                        raw_bvps = details.get("bvps")
                        if _finite(raw_bvps):
                            bvps = float(raw_bvps)
                        raw_shares = (details.get("capital") or {}).get("total_shares")
                        if _finite(raw_shares) and float(raw_shares) > 0:
                            total_shares = float(raw_shares)
                        raw_period = str(details.get("period_end") or "").strip()
                        if raw_period:
                            period_end = raw_period
                        if parent_profit_ttm is not None and total_shares is not None:
                            eps_ttm = parent_profit_ttm / total_shares

                        raw_pb = rdict.get("pb")
                        raw_pe = rdict.get("pe_ttm")
                        pb_val = float(raw_pb) if (rdict.get("pb_status") == "verified" and _finite(raw_pb)) else None
                        pe_is_loss = (
                            rdict.get("pe_status") == "not_applicable"
                            or (_finite(raw_pe) and float(raw_pe) <= 0)
                            or (parent_profit_ttm is not None and parent_profit_ttm <= 0)
                        )
                        pe_val = (
                            float(raw_pe)
                            if (rdict.get("pe_status") == "verified" and not pe_is_loss and _finite(raw_pe))
                            else None
                        )
                        data["valuation"] = {
                            "pb": pb_val,
                            "pe_ttm": pe_val,
                            "pe_is_loss": pe_is_loss,
                            "trade_date": rdict.get("trade_date"),
                            "source": "market_valuation",
                        }
                else:
                    data["valuation"] = {"source": "market_valuation"}
            elif "daily_valuation" in tables:
                c.execute(
                    "SELECT pb, pe_ttm FROM daily_valuation WHERE ts_code=? ORDER BY trade_date DESC LIMIT 1",
                    (ts_code,),
                )
                row = c.fetchone()
                val = dict(row) if row else {}
                raw_pe = val.get("pe_ttm")
                if _finite(raw_pe) and float(raw_pe) <= 0:
                    val["pe_is_loss"] = True
                    val["pe_ttm"] = None
                data["valuation"] = val
            else:
                data["valuation"] = {}

            if has_mv or has_hist:
                allow_hist_lookup = (
                    has_hist
                    and not signature_invalid
                    and (bvps is None or eps_ttm is None)
                    and (period_end is not None or not has_mv_row)
                )
                if allow_hist_lookup:
                    c.execute(
                        "SELECT period_end, bvps, parent_profit, report_shares "
                        "FROM tdx_financial_history WHERE ts_code=? ORDER BY period_end DESC LIMIT 8",
                        (ts_code,),
                    )
                    hist_rows = [dict(r) for r in c.fetchall()]
                    by_period = {str(r["period_end"]): r for r in hist_rows if r.get("period_end")}
                    if period_end is not None:
                        target_row = by_period.get(period_end)
                        if target_row and bvps is None and _finite(target_row.get("bvps")):
                            bvps = float(target_row["bvps"])
                        if eps_ttm is None:
                            ttm_val = parent_profit_ttm if parent_profit_ttm is not None else _compute_hist_ttm(by_period, period_end)
                            shares = total_shares
                            if shares is None and target_row and _finite(target_row.get("report_shares")) and float(target_row["report_shares"]) > 0:
                                shares = float(target_row["report_shares"])
                            if ttm_val is not None:
                                if ttm_val <= 0:
                                    data["valuation"]["pe_is_loss"] = True
                                    data["valuation"]["pe_ttm"] = None
                                if shares is not None:
                                    eps_ttm = ttm_val / shares
                    elif hist_rows:
                        latest_row = hist_rows[0]
                        period_end = str(latest_row.get("period_end") or "").strip() or None
                        if _finite(latest_row.get("bvps")):
                            bvps = float(latest_row["bvps"])
                        if period_end:
                            ttm_val = _compute_hist_ttm(by_period, period_end)
                            shares = latest_row.get("report_shares")
                            if ttm_val is not None:
                                if ttm_val <= 0:
                                    data["valuation"]["pe_is_loss"] = True
                                    data["valuation"]["pe_ttm"] = None
                                if _finite(shares) and float(shares) > 0:
                                    eps_ttm = ttm_val / float(shares)
                data["fin"] = {
                    "bvps": bvps,
                    "eps_ttm": eps_ttm,
                    "period_end": period_end,
                }
            elif "fin_indicators_q" in tables:
                c.execute(
                    "SELECT bvps, eps_ttm FROM fin_indicators_q WHERE ts_code=? ORDER BY period_end DESC LIMIT 1",
                    (ts_code,),
                )
                row = c.fetchone()
                data["fin"] = dict(row) if row else {}
            else:
                data["fin"] = {}
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"market.db 查询失败: {e}")

    from web.backend.services import production_market
    if production_market.enabled() and production_market.ordinary(ts_code):
        with production_market.repository() as (repository,day,_):
            rows=repository.daily(ts_code,'1990-01-01',day)[-5:]
            data['prices']=[dict(trade_date=row['trade_date'],close=row['close']) for row in reversed(rows)]
            data['price_source']='tdx_local_raw'
    return data


def _fetch_news(plain_code: str, limit: int = 8) -> list[str]:
    """Fetch recent news titles via akshare. Returns [] on failure."""
    try:
        import akshare as ak  # lazy import
        df = ak.stock_news_em(symbol=plain_code)
        if df is None or df.empty:
            return []
        return df["新闻标题"].head(limit).tolist()
    except Exception as e:
        logger.warning(f"akshare 新闻获取失败 ({plain_code}): {e}")
        return []


# ── prompt builder ────────────────────────────────────────────────────────────

def _build_prompt(ts_code: str, name: str, data: dict, news_titles: list[str]) -> str:
    risk = data.get("risk", {})
    pool = data.get("pool", {})
    prices = data.get("prices", [])
    val = data.get("valuation", {})
    fin = data.get("fin", {})

    industry = risk.get("industry") or pool.get("industry") or "未知"
    close = _fmt(prices[0]["close"] if prices else None)
    price_trend = " → ".join(_fmt(p["close"]) for p in reversed(prices)) if prices else "—"

    is_canonical_val = val.get("source") == "market_valuation"
    raw_pb = val.get("pb") if (is_canonical_val or val.get("pb") is not None) else pool.get("pb")
    pb = _fmt(raw_pb)
    if val.get("pe_is_loss"):
        pe = "亏损"
    else:
        raw_pe = val.get("pe_ttm") if (is_canonical_val or val.get("pe_ttm") is not None) else pool.get("pe")
        pe = "亏损" if (_finite(raw_pe) and float(raw_pe) <= 0) else _fmt(raw_pe)
    bvps = _fmt(fin.get("bvps"))
    eps = _fmt(fin.get("eps_ttm"))
    as_of_parts = []
    if val.get("trade_date"):
        as_of_parts.append(f"估值日期: {val['trade_date']}")
    if fin.get("period_end"):
        as_of_parts.append(f"财报期: {fin['period_end']}")
    as_of_line = f"- {' | '.join(as_of_parts)}\n" if as_of_parts else ""

    # stock_pool 真实字段：score / pb_score / pe_score / dist_score
    total_score = _fmt(pool.get("score"), ".0f")
    pb_score    = _fmt(pool.get("pb_score"), ".0f")
    pe_score    = _fmt(pool.get("pe_score"), ".0f")
    dist_score  = _fmt(pool.get("dist_score"), ".0f")

    debt = _fmt(risk.get("debt_ratio_pct"), ".1f")
    goodwill = _fmt(risk.get("goodwill_intangibles_pct"), ".1f")
    pledge = _fmt(risk.get("controller_pledge_pct"), ".2f")
    risk_level = {"low": "低", "medium": "中", "high": "高"}.get(
        risk.get("risk_level", ""), risk.get("risk_level", "未知")
    )

    if news_titles:
        news_section = "\n".join(f"{i+1}. {t}" for i, t in enumerate(news_titles))
    else:
        news_section = "暂无新闻数据"

    return f"""你是一位专业的A股投资分析师。请根据以下数据对【{name}({ts_code})】进行风险分析。

## 基本面数据
- 行业: {industry}
- 最新收盘价: {close} 元
- 近5日价格走势: {price_trend}

## 估值指标
{as_of_line}- PB(市净率): {pb}
- PE_TTM(滚动市盈率): {pe}
- 每股净资产(BVPS): {bvps} 元
- 每股收益(EPS_TTM): {eps} 元

## 打分系统结果
- 综合得分: {total_score}/100
- PB分: {pb_score} | PE分: {pe_score} | 距低点分: {dist_score}

## 风险标志
- 资产负债率: {debt}%
- (商誉+无形资产)/总资产: {goodwill}%
- 控股股东质押比例: {pledge}%
- 系统判定风险等级: {risk_level}

## 近期新闻（最近8条标题）
{news_section}

---

请输出以下分析（中文，简洁，不要使用 HTML 标签）：
1. 综合风险评级: 低风险/中风险/高风险，一句话理由
2. 估值判断: 低估/合理/高估，参考PB和PE水平
3. 主要风险点: 2-3个
4. 新闻情绪: 正面/中性/偏负面，简要说明
5. 操作建议: 一句话总结"""


# ── streaming generator ───────────────────────────────────────────────────────

def _sse_data(text: str) -> str:
    """Encode text as one SSE event; embedded newlines become multiple data lines."""
    return "".join(f"data: {part}\n" for part in text.split("\n")) + "\n"


def _stream_llm(prompt: str):
    """Generator: yield SSE events from sglang streaming response."""
    has_output = False
    try:
        for token in sglang_client.chat_stream(prompt, timeout=180):
            has_output = True
            yield _sse_data(token)
        yield "event: done\ndata: \n\n"
    except Exception as e:
        logger.exception("sglang 流式调用失败")
        # 保留已输出的部分内容，错误提示另起一段
        prefix = "\n\n" if has_output else ""
        yield "event: error\n" + _sse_data(f"{prefix}LLM调用异常: {e}")


# ── endpoint ──────────────────────────────────────────────────────────────────

@router.get("/ai/analyze")
def analyze_stock(ts_code: str, name: str = ""):
    """
    Stream AI risk analysis for a stock.
    Phase 1 (sync): validate data + fetch news
    Phase 2 (stream): call sglang and SSE-stream tokens
    """
    if not ts_code:
        raise HTTPException(status_code=400, detail="ts_code 不能为空")

    # Phase 1a: DB data
    try:
        data = _fetch_db_data(ts_code)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Phase 1b: news (failure is non-fatal)
    plain_code = to_plain_code(ts_code)
    news_titles = _fetch_news(plain_code)

    # Phase 1c: check sglang
    if not sglang_client.check_sglang():
        raise HTTPException(
            status_code=503,
            detail=f"AI 服务未就绪：{sglang_client.unreachable_msg()}",
        )

    # Phase 2: build prompt + stream
    display_name = name or data.get("risk", {}).get("name") or data.get("pool", {}).get("name") or ts_code
    prompt = _build_prompt(ts_code, display_name, data, news_titles)

    return StreamingResponse(
        _stream_llm(prompt),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable Nginx buffering via header too
        },
    )
