# -*- coding: utf-8 -*-
"""
Watchlist API — 自选股跟踪
全局自选股列表（不绑定账户），展示行情/估值/打分/各账户行业持仓比例。
支持沪深 A 股（.SH/.SZ），北交所自动剔除。
"""
import logging
import math
from typing import Optional

from fastapi import APIRouter, HTTPException, File, UploadFile
from pydantic import BaseModel

from web.backend.database import get_db
from web.backend.time_utils import sh_date_str, sh_timestamp_str
from web.backend.utils import calc_roe_ttm

logger = logging.getLogger(__name__)
router = APIRouter()


# ── Pydantic Models ──

class AddWatchlistRequest(BaseModel):
    ts_code: str
    name: str = ""
    note: str = ""


class UpdateWatchlistRequest(BaseModel):
    note: Optional[str] = None
    sort_order: Optional[int] = None


# ── Helpers ──

def _valid_float(v) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return None


def _addition_quotes(codes):
    """Fetch a new live snapshot at confirmation; never substitute a daily close."""
    if not codes:return {}
    from web.backend.services.quote_manager import quote_manager
    from web.backend.api.quotes import _quote_cache
    try:
        fetched=quote_manager.fetch_a(codes) or {}
    except Exception as exc:
        logger.warning('Watchlist addition live snapshot unavailable: %s',exc)
        return {}
    result={}
    for code in codes:
        quote=fetched.get(code,{})
        price=_valid_float(quote.get('price'))
        if price is None or price<=0:continue
        result[code]=dict(quote,price=price)
        _quote_cache[code]=dict(quote,price=price)
    return result


def _get_account_l1_weights() -> tuple:
    """
    返回:
    - accounts: [{account_id, account_name}]，按 name 排序
    - l1_weights: {account_id -> {l1_industry_name -> weight_pct (float)}}
      (weight_pct 已乘以 100，单位 %)

    使用 get_industry_weight_map 轻量函数，不调用 analyze_holdings。
    """
    from web.backend.api.analysis import get_industry_weight_map

    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, name FROM accounts ORDER BY name"
        ).fetchall()
    accounts = [{"account_id": r["id"], "account_name": r["name"]} for r in rows]

    l1_weights: dict = {}
    for acc in accounts:
        acc_id = acc["account_id"]
        wmap = get_industry_weight_map(acc_id)
        # 提取 L1 行业名 -> 权重 %（同一 L1 在 wmap 中多条记录值相同，取第一个）
        l1_seen: dict = {}
        for _code, info in wmap.items():
            l1 = info.get("industry_l1", "")
            if l1 and l1 not in l1_seen:
                w = _valid_float(info.get("industry_l1_actual"))
                l1_seen[l1] = round(w * 100, 2) if w is not None else None
        l1_weights[acc_id] = l1_seen

    return accounts, l1_weights


# ── GET: 自选股列表（含丰富数据） ──

@router.get("/watchlist/codes")
def get_watchlist_codes():
    """轻量接口：仅返回当前有效自选股的 ts_code 列表（不查行情，耗时 < 2ms）。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT ts_code FROM watchlist_stocks WHERE removed_at IS NULL ORDER BY sort_order ASC, id DESC"
        ).fetchall()
    return {"status": "success", "codes": [r[0] for r in rows if r[0]]}


@router.get("/watchlist")
def get_watchlist():
    """
    返回所有活跃自选股，含行情/估值/打分/各账户行业权重。

    顶层结构：
    {
      "status": "success",
      "accounts": [{account_id, account_name}],   ← 前端动态列头
      "data": [{...每条自选股数据...}]
    }
    """
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM watchlist_stocks WHERE removed_at IS NULL ORDER BY sort_order, id"
        ).fetchall()
        removed_count = conn.execute(
            "SELECT COUNT(*) FROM watchlist_stocks WHERE removed_at IS NOT NULL"
        ).fetchone()[0]

    if not rows:
        # 空列表：只查账户列表用于列头，跳过 _get_account_l1_weights()
        with get_db() as conn:
            acc_rows = conn.execute("SELECT id, name FROM accounts ORDER BY name").fetchall()
        accounts = [{"account_id": r["id"], "account_name": r["name"]} for r in acc_rows]
        return {"status": "success", "accounts": accounts, "data": [], "removed_count": removed_count}

    # 有自选股时才执行账户行业权重聚合
    accounts, l1_weights = _get_account_l1_weights()

    ts_codes = [r["ts_code"] for r in rows]

    # 批量读取风险标记（user_data.db risk_flags，耗时 < 1ms）
    risk_map: dict = {}
    if ts_codes:
        try:
            with get_db() as conn:
                for i in range(0, len(ts_codes), 500):
                    chunk = ts_codes[i:i + 500]
                    placeholders = ",".join("?" * len(chunk))
                    rrows = conn.execute(
                        f"SELECT ts_code, risk_level, debt_ratio_pct, goodwill_intangibles_pct, "
                        f"controller_pledge_pct, ok_debt, ok_goodwill, ok_pledge, is_st, "
                        f"has_major_event, updated_at FROM risk_flags WHERE ts_code IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    for rr in rrows:
                        risk_map[str(rr["ts_code"])] = dict(rr)
        except Exception as exc:
            logger.warning("读取自选股风险标记失败: %s", exc)

    # 行情 + 估值 + 行业（复用 analysis.py 的已有函数）
    from web.backend.api.analysis import _load_market_data_from_db
    market_df = _load_market_data_from_db(ts_codes)
    market_map: dict = {}
    if not market_df.empty:
        for _, mrow in market_df.iterrows():
            market_map[str(mrow["ts_code"])] = mrow.to_dict()

    # Match holdings: score the current PB/PE against unified industry anchor resolution.
    from web.backend.api.analysis import _get_scoring_config, build_portfolio
    scoring_cfg = _get_scoring_config()
    pos_cfg = scoring_cfg.get('positives', {})
    l2_aliases = build_portfolio._load_scoring().get_config_l2_aliases(scoring_cfg)

    # 组装
    data = []
    for row in rows:
        code = row["ts_code"]
        m = market_map.get(code, {})

        errors = m.get('reference_errors') if isinstance(m.get('reference_errors'), dict) else {}
        warning = m.get('reference_warning') if isinstance(m.get('reference_warning'), str) else None
        lows = {key: None if key in errors or warning and not errors else _valid_float(m.get(key))
                for key in ('low_252d', 'low_756d', 'low_all')}
        latest = _valid_float(m.get("latest"))
        added_price = _valid_float(row["added_price"])
        change_pct = None
        if latest is not None and added_price and added_price > 0:
            change_pct = round((latest - added_price) / added_price * 100, 2)

        industry_l1 = str(m.get("tdx_l1", "") or "")
        industry_l2 = str(m.get("tdx_l2", "") or "")

        # 各账户该 L1 行业权重（None = 空仓，前端显示 —）
        account_weights: dict = {}
        for acc in accounts:
            acc_id = acc["account_id"]
            if industry_l1:
                w = l1_weights.get(acc_id, {}).get(industry_l1)
                account_weights[acc_id] = w  # float 或 None
            else:
                account_weights[acc_id] = None

        pb = _valid_float(m.get('pb'))
        # raw_pe 保留 <=0 的亏损值（胜算防倒挂），仅 NaN/None 视为缺失
        raw_pe = _valid_float(m.get('pe_ttm'))
        # 亏损标记：canonical 估值明确 not_applicable（TTM 归母净利润为负），或 PE<=0；
        # 停牌股 no_trade 的回退口径已在 _load_market_data_from_db 中折算为该标记。
        pe_warning = m.get('pe_warning') if isinstance(m.get('pe_warning'), str) else None
        pe_is_loss = (pe_warning in ('not_applicable', 'negative_profit_not_scored')) or (raw_pe is not None and raw_pe <= 0)
        rise_1y = _valid_float(m.get('rise_from_1y_low_pct'))
        rise_3y = _valid_float(m.get('rise_from_3y_low_pct'))
        score = score_3y = anchor = anchor_pe = win_prob = None
        anchor_pb_key = anchor_pb_source = anchor_pe_key = anchor_pe_source = None
        pb_score = pe_score = dist_score = dist_score_3y = None
        score_reason = None
        anchor_industry = m.get('anchor_industry') or m.get('tdx_l2')
        anchor_ctx = {
            "anchor_industry": anchor_industry,
            "tdx_l2": industry_l2,
            "tdx_l1": industry_l1,
            "_l2_aliases": l2_aliases,
        }
        has_industry = any(
            isinstance(v, str) and v.strip() and v.strip() != 'Unknown'
            for v in (anchor_industry, industry_l2, industry_l1)
        )
        if pb is None:
            score_reason = '当前PB暂不可用'
        elif pb <= 0:
            score_reason = 'PB不大于零，不参与估值评分'
        elif not has_industry:
            score_reason = '行业信息暂不可用'
        else:
            anchor = build_portfolio.get_anchor(anchor_ctx, pos_cfg)
            if not math.isfinite(anchor) or anchor <= 0:
                score_reason = '行业PB锚点不可用'
            else:
                # 得分与持仓分析、大数优选池统一：三好学生综合分（PB×40%+PE×40%+距1年/3年低点×20%）
                detail_1y = build_portfolio.calc_three_good_score_detail(
                    pb, raw_pe, rise_1y, anchor_ctx, pos_cfg, pe_is_loss=pe_is_loss,
                )
                score = detail_1y["score"]
                pb_score = detail_1y["pb_score"]
                pe_score = detail_1y["pe_score"]
                dist_score = detail_1y["dist_score"]
                anchor_pe = detail_1y["anchor_pe"]
                anchor_pb_key = detail_1y.get("anchor_pb_key")
                anchor_pb_source = detail_1y.get("anchor_pb_source")
                anchor_pe_key = detail_1y.get("anchor_pe_key")
                anchor_pe_source = detail_1y.get("anchor_pe_source")
                if rise_3y is not None:
                    detail_3y = build_portfolio.calc_three_good_score_detail(
                        pb, raw_pe, rise_3y, anchor_ctx, pos_cfg, pe_is_loss=pe_is_loss,
                    )
                    score_3y = detail_3y["score"]
                    dist_score_3y = detail_3y["dist_score"]
                win_prob = build_portfolio.calc_win_prob(pb, anchor, pe=raw_pe, pe_is_loss=pe_is_loss)

        rf = risk_map.get(code, {})

        data.append({
            "id":          row["id"],
            "ts_code":     code,
            "name":        row["name"] or code,
            "added_date":  row["added_date"],
            "added_at": row["added_at"],
            "added_price": added_price,
            "added_price_time": row["added_price_time"],
            "added_price_source": row["added_price_source"],
            "note":        row["note"] or "",
            "sort_order":  row["sort_order"] or 0,
            # 行情
            "latest":                 latest,
            "change_pct":             change_pct,
            "rise_from_1y_low_pct":   _valid_float(m.get("rise_from_1y_low_pct")),
            "rise_from_3y_low_pct":   _valid_float(m.get("rise_from_3y_low_pct")),
            "rise_from_all_low_pct":  _valid_float(m.get("rise_from_all_low_pct")),
            "low_252d":  lows["low_252d"],
            "low_756d":  lows["low_756d"],
            "low_all":   lows["low_all"],
            "reference_errors": errors,
            # 估值
            "pb":     _valid_float(m.get("pb")),
            **{key:m.get(key) if isinstance(m.get(key),str) else None for key in
               ('pb_source','pb_period_end','pb_announce_date','pb_warning')},
            "pe_ttm": _valid_float(m.get("pe_ttm")),
            "roe_ttm": calc_roe_ttm(m.get("pb"), m.get("pe_ttm")),
            # 亏损识别：pe_warning + pe_is_loss 供前端区分「亏损」与「—」
            "pe_warning": pe_warning,
            "pe_is_loss": bool(pe_is_loss),
            # 三好学生综合分（1年/3年）+ 绝对胜算概率，均与持仓分析/大数优选池同口径。
            "score": score,
            "score_3y": score_3y,
            "pb_score": pb_score,
            "pe_score": pe_score,
            "dist_score": dist_score,
            "dist_score_3y": dist_score_3y,
            "win_prob": win_prob,
            "anchor_pb": anchor,
            "anchor_pe": anchor_pe,
            "anchor_pb_key": anchor_pb_key,
            "anchor_pb_source": anchor_pb_source,
            "anchor_pe_key": anchor_pe_key,
            "anchor_pe_source": anchor_pe_source,
            "score_source": "current_pb_anchor" if score is not None else None,
            "score_reason": score_reason,
            # 财务风险标记（来自 risk_flags）
            "risk_level":               rf.get("risk_level"),
            "debt_ratio_pct":           _valid_float(rf.get("debt_ratio_pct")),
            "goodwill_intangibles_pct": _valid_float(rf.get("goodwill_intangibles_pct")),
            "controller_pledge_pct":    _valid_float(rf.get("controller_pledge_pct")),
            "ok_debt":                  rf.get("ok_debt"),
            "ok_goodwill":              rf.get("ok_goodwill"),
            "ok_pledge":                rf.get("ok_pledge"),
            "is_st":                    rf.get("is_st"),
            "has_major_event":          rf.get("has_major_event"),
            "risk_updated_at":          rf.get("updated_at"),
            # 行业
            "industry_l1": industry_l1,
            "industry":    str(m.get("tdx_l2", "") or ""),
            # 各账户权重 dict
            "account_weights": account_weights,
        })

    return {"status": "success", "accounts": accounts, "data": data, "removed_count": removed_count}


# ── DELETE: 清空已软删记录（注意：必须放在 /{item_id} 之前，避免路由冲突） ──

@router.delete("/watchlist/clear-removed")
def clear_removed_watchlist():
    """物理清空所有已软删的自选股记录"""
    with get_db() as conn:
        conn.execute("DELETE FROM watchlist_stocks WHERE removed_at IS NOT NULL")
        deleted = conn.execute("SELECT changes()").fetchone()[0]
        conn.commit()
    return {"status": "success", "deleted": deleted, "message": f"已清空 {deleted} 条已删除记录"}


# ── POST: 添加自选股 ──

@router.post("/watchlist")
def add_watchlist_item(req: AddWatchlistRequest):
    """
    添加股票到自选列表。
    - 只支持沪深 A 股（.SH/.SZ）
    - added_price 为添加时的实时行情快照，持久化后不再变
    - 软删后重新添加 = 复活旧记录并刷新 added_date/added_price
    """
    ts_code = req.ts_code.strip().upper()

    from web.backend.services.production_market import ordinary
    if not ordinary(ts_code) or not ts_code.endswith((".SH", ".SZ")):
        raise HTTPException(
            status_code=400,
            detail="目前仅支持有效的沪深 A 股代码（.SH / .SZ），不包含北交所"
        )

    quote = _addition_quotes([ts_code]).get(ts_code,{})
    added_price = quote.get('price')
    price_time = quote.get('quote_time')
    price_source = ('realtime:' + str(quote.get('source') or 'live_quote')) if quote else None

    added_at = sh_timestamp_str()
    today = added_at[:10]

    with get_db() as conn:
        existing = conn.execute(
            "SELECT id, removed_at FROM watchlist_stocks WHERE ts_code = ?",
            (ts_code,)
        ).fetchone()

        if existing:
            if existing["removed_at"] is None:
                raise HTTPException(status_code=409, detail="该股票已在自选列表中")
            # 软删后重新添加：复活记录
            conn.execute(
                """
                UPDATE watchlist_stocks
                SET removed_at = NULL,
                    added_date = ?,
                    added_at = ?,
                    added_price = ?,
                    added_price_time = ?,
                    added_price_source = ?,
                    note = ?,
                    name = CASE WHEN ? != '' THEN ? ELSE name END
                WHERE ts_code = ?
                """,
                (today, added_at, added_price, price_time, price_source, req.note, req.name, req.name, ts_code)
            )
        else:
            conn.execute(
                """
                INSERT INTO watchlist_stocks (ts_code, name, added_price, added_price_time, added_price_source, added_date, added_at, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (ts_code, req.name or ts_code, added_price, price_time, price_source, today, added_at, req.note)
            )
        conn.commit()

        item = conn.execute(
            "SELECT * FROM watchlist_stocks WHERE ts_code = ?", (ts_code,)
        ).fetchone()

    return {
        "status": "success",
        "data": {
            "id":          item["id"],
            "ts_code":     item["ts_code"],
            "name":        item["name"],
            "added_date":  item["added_date"],
            "added_price": item["added_price"],
        }
    }


# ── PUT: 更新备注/排序 ──

@router.put("/watchlist/{item_id}")
def update_watchlist_item(item_id: int, req: UpdateWatchlistRequest):
    """更新自选股的备注或排序权重"""
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM watchlist_stocks WHERE id = ? AND removed_at IS NULL",
            (item_id,)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="自选股记录不存在")

        if req.note is not None:
            conn.execute(
                "UPDATE watchlist_stocks SET note = ? WHERE id = ?",
                (req.note, item_id)
            )
        if req.sort_order is not None:
            conn.execute(
                "UPDATE watchlist_stocks SET sort_order = ? WHERE id = ?",
                (req.sort_order, item_id)
            )
        conn.commit()

    return {"status": "success"}


# ── DELETE: 软删除单条 ──

@router.delete("/watchlist/{item_id}")
def delete_watchlist_item(item_id: int):
    """软删除自选股（设 removed_at，不物理删除）"""
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM watchlist_stocks WHERE id = ? AND removed_at IS NULL",
            (item_id,)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="自选股记录不存在")

        conn.execute(
            "UPDATE watchlist_stocks SET removed_at = ? WHERE id = ?",
            (sh_timestamp_str(), item_id)
        )
        conn.commit()

    return {"status": "success", "message": "已从自选列表移除"}


@router.post('/watchlist/import')
async def import_watchlist(file: UploadFile = File(...), preview: bool = True):
    """Preview/merge a broker export; existing records and notes are preserved."""
    from web.backend.services.watchlist_import import parse_watchlist, MAX_BYTES
    try:
        parsed = parse_watchlist(await file.read(MAX_BYTES + 1), file.filename or '')
    except (ValueError, UnicodeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        await file.close()
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(_merge_watchlist_import, parsed, preview)


def _merge_watchlist_import(parsed, preview):
    items = parsed['items']
    with get_db() as conn:
        existing = {r['ts_code']: r['removed_at'] for r in conn.execute(
            'SELECT ts_code,removed_at FROM watchlist_stocks')}
    for item in items:
        code = item['ts_code']
        item['action'] = 'existing' if code in existing and existing[code] is None else 'restore' if code in existing else 'new'
    counts = {action: sum(item['action'] == action for item in items) for action in ('new', 'restore', 'existing')}
    if preview:
        return dict(status='success', preview=True, items=items, skipped=parsed['skipped'], counts=counts)

    from web.backend.api.analysis import _get_industry_base_map
    candidates = [item['ts_code'] for item in items if item['action'] != 'existing']
    quotes = _addition_quotes(candidates)
    names = _get_industry_base_map()
    added_at = sh_timestamp_str()
    added = restored = unchanged = no_price = 0
    with get_db() as conn:
        try:
            conn.execute('BEGIN IMMEDIATE')
            for item in items:
                code = item['ts_code']
                old = conn.execute('SELECT removed_at FROM watchlist_stocks WHERE ts_code=?', (code,)).fetchone()
                if old is not None and old['removed_at'] is None:
                    unchanged += 1
                    continue
                name = item['name'] or names.get(code, {}).get('name') or code
                quote = quotes.get(code,{})
                price = quote.get('price')
                price_time = quote.get('quote_time')
                price_source = ('realtime:' + str(quote.get('source') or 'live_quote')) if quote else None
                if price is None: no_price += 1
                if old is not None:
                    conn.execute('UPDATE watchlist_stocks SET removed_at=NULL,added_date=?,added_at=?,added_price=?,added_price_time=?,added_price_source=?,name=? WHERE ts_code=?',
                                 (added_at[:10], added_at, price, price_time, price_source, name, code))
                    restored += 1
                else:
                    conn.execute('INSERT INTO watchlist_stocks(ts_code,name,added_price,added_price_time,added_price_source,added_date,added_at,note,created_at) VALUES(?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)',
                                 (code, name, price, price_time, price_source, added_at[:10], added_at, ''))
                    added += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return dict(status='success', preview=False, added=added, restored=restored, unchanged=unchanged,
                no_price=no_price, skipped=parsed['skipped'], message=f'新增 {added} 只，恢复 {restored} 只，已存在 {unchanged} 只')
