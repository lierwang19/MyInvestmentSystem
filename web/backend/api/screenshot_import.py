# -*- coding: utf-8 -*-
"""
Screenshot Import API — 截图 OCR 识别 + 批量导入交易

Endpoints:
  POST /screenshot/parse          — OCR + 解析 + 名称匹配 + 去重预检
  POST /screenshot/import/{account_id} — 批量导入（双层去重 + BUY 自动进做T清单）
"""
import json
import logging
import re
import threading
import uuid
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from web.backend.database import get_db
from web.backend.time_utils import sh_now
from web.backend.upload_security import MAX_IMAGE_UPLOAD_BYTES, read_limited_upload

logger = logging.getLogger(__name__)
router = APIRouter()

# ── Default keyword mapping ──
DEFAULT_KEYWORDS = {
    "BUY":          ["买入", "证券买入"],
    "SELL":         ["卖出", "证券卖出"],
    "DIVIDEND":     ["利息入账", "红利入账", "红利派息", "股息"],
    "SPLIT":        ["送股到账", "送股"],
    "RIGHTS":       ["配股缴款", "配股"],
    "DIVIDEND_TAX": ["红利税", "利息税", "红利差异税"],
    "DEPOSIT":      ["银行转证券", "银证转入"],
    "WITHDRAW":     ["证券转银行", "银证转出"],
    "FEE":          ["港股通组合费", "账户费用"],
    "IGNORE":       [],
}

_CAPITAL_FLOW_TYPES = ("DEPOSIT", "WITHDRAW", "FEE")

# ── RapidOCR 模块级线程安全懒加载单例（ONNX 模型数百 MB，仅首次加载）──
_ocr_engine = None
_ocr_lock = threading.Lock()


def _get_ocr_engine():
    global _ocr_engine
    if _ocr_engine is None:
        with _ocr_lock:
            if _ocr_engine is None:
                from rapidocr_onnxruntime import RapidOCR
                _ocr_engine = RapidOCR()
    return _ocr_engine


# ── Helpers ──

def _is_valid_keywords(obj) -> bool:
    """keywords 必须是 dict，且每个值都是非空字符串组成的 list。"""
    if not isinstance(obj, dict):
        return False
    for value in obj.values():
        if not isinstance(value, list):
            return False
        for kw in value:
            if not isinstance(kw, str) or not kw:
                return False
    return True


def _normalize_keywords_map(parsed: dict) -> dict:
    """兼容旧版 screenshot_keywords：
    1) 若尚未拆分 DEPOSIT/WITHDRAW，自动从 IGNORE 迁出银证转账关键词；
    2) 若旧配置尚未包含 FEE 键，自动补齐默认 FEE 关键词（跳过用户已在其他分类或 IGNORE 中显式配置过的词）。
    """
    normalized = {k: list(v) for k, v in parsed.items()}
    if "DEPOSIT" not in normalized and "WITHDRAW" not in normalized:
        ignore_list = list(normalized.get("IGNORE") or [])
        deposit_kws = ["银行转证券"]
        withdraw_kws = ["证券转银行"]
        for kw in ignore_list:
            if kw == "银行转证券" and kw not in deposit_kws:
                deposit_kws.append(kw)
            elif kw == "证券转银行" and kw not in withdraw_kws:
                withdraw_kws.append(kw)
        rebuilt = {}
        for k, v in normalized.items():
            if k == "IGNORE":
                continue
            rebuilt[k] = v
        rebuilt["DEPOSIT"] = deposit_kws
        rebuilt["WITHDRAW"] = withdraw_kws
        rebuilt["IGNORE"] = [kw for kw in ignore_list if kw not in ("银行转证券", "证券转银行")]
        normalized = rebuilt
    if "FEE" not in normalized:
        existing_kws = [kw for kws in normalized.values() for kw in kws if kw]
        fee_kws = [
            kw for kw in DEFAULT_KEYWORDS.get("FEE", [])
            if not any(existing in kw for existing in existing_kws)
        ]
        rebuilt = {}
        for k, v in normalized.items():
            if k == "IGNORE":
                rebuilt["FEE"] = fee_kws
            rebuilt[k] = v
        if "FEE" not in rebuilt:
            rebuilt["FEE"] = fee_kws
        normalized = rebuilt
    return normalized


def _load_keywords() -> dict:
    """Read keyword mapping from system_settings, fall back to defaults."""
    try:
        with get_db() as conn:
            c = conn.cursor()
            c.execute("SELECT value FROM system_settings WHERE key = 'screenshot_keywords'")
            row = c.fetchone()
            if row and row[0]:
                parsed = json.loads(row[0])
                if _is_valid_keywords(parsed):
                    return _normalize_keywords_map(parsed)
                logger.warning("screenshot_keywords 结构非法，回退默认关键词映射")
    except Exception:
        pass
    return DEFAULT_KEYWORDS


def _detect_screenshot_metadata(lines: List[str], accounts: list[dict]) -> tuple[Optional[int], Optional[dict]]:
    """从 OCR 文本行中自动识别截图月份年份（如 2026-06操作 -> 2026）和所属账户（如 华林证券A-01/WHQ -> A-01）。"""
    detected_year: Optional[int] = None
    for line in lines:
        m = re.search(r'(20\d{2})-(0[1-9]|1[0-2])', line)
        if m:
            detected_year = int(m.group(1))
            break

    detected_account: Optional[dict] = None
    if lines and accounts:
        head_text = "\n".join(lines[:10])
        sorted_accs = sorted(
            accounts,
            key=lambda a: max(len(str(a.get("name") or "")), len(str(a.get("id") or ""))),
            reverse=True,
        )
        for acc in sorted_accs:
            aid = str(acc.get("id") or "").strip()
            aname = str(acc.get("name") or "").strip()
            candidates = [tok for tok in (aname, aid) if len(tok) >= 2]
            matched = False
            for tok in candidates:
                pat = re.compile(r'(?<![A-Za-z0-9])' + re.escape(tok) + r'(?![A-Za-z0-9])', re.IGNORECASE)
                if pat.search(head_text):
                    matched = True
                    break
            if matched:
                detected_account = {"id": aid, "name": aname or aid}
                break

    return detected_year, detected_account


def _classify_op(op_text: str, keywords: dict) -> Optional[str]:
    """Match operation text to trans_type using keyword list."""
    for trans_type, kws in keywords.items():
        for kw in kws:
            if kw in op_text:
                return trans_type
    return None


def _build_name_index() -> Optional[dict]:
    """
    Build name → record(s) reverse index.

    Priority:
      1. stock_industry table in user_data.db  — SQLite-backed, authoritative
      2. STOCK_CACHE (in-memory CSV)           — fallback if stock_industry is empty/unsynced
      3. holdings + transactions               — supplement; ensures user-traded stocks always match

    Returns None only if all three sources yield nothing.
    """
    index: dict = {}

    def _insert(record: dict) -> None:
        """Insert a record into index, creating a list on duplicate name."""
        name = record.get('name', '').strip()
        if not name:
            return
        if name in index:
            existing = index[name]
            if isinstance(existing, list):
                existing.append(record)
            else:
                index[name] = [existing, record]
        else:
            index[name] = record

    # Source 1: stock_industry table (primary — authoritative SQLite master)
    try:
        with get_db() as conn:
            c = conn.cursor()
            c.execute(
                "SELECT ts_code, name, tdx_l1 AS industry "
                "FROM stock_industry WHERE name IS NOT NULL AND name != ''"
            )
            for row in c.fetchall():
                _insert({'ts_code': row['ts_code'], 'name': row['name'],
                         'industry': row['industry'] or ''})
        logger.info(f"_build_name_index: {len(index)} stocks from stock_industry table")
    except Exception as e:
        logger.warning(f"_build_name_index: stock_industry lookup failed: {e}")

    # Source 2: STOCK_CACHE fallback (only when stock_industry is empty/unsynced)
    if not index:
        try:
            from web.backend.api.market import STOCK_CACHE
            if STOCK_CACHE.get('list'):
                for r in STOCK_CACHE['list']:
                    _insert(r)
                logger.info(f"_build_name_index: stock_industry empty, fell back to STOCK_CACHE "
                            f"({len(index)} stocks)")
        except Exception as e:
            logger.warning(f"_build_name_index: STOCK_CACHE fallback failed: {e}")

    # Source 3: hk_stocks table (港股主档 — 位于 reference_data.db)
    try:
        from web.backend.database import get_reference_db
        with get_reference_db() as conn:
            c = conn.cursor()
            c.execute("SELECT ts_code, name FROM hk_stocks WHERE name IS NOT NULL AND name != ''")
            for row in c.fetchall():
                _insert({'ts_code': row['ts_code'], 'name': row['name'], 'industry': '港股'})
    except Exception as e:
        logger.warning(f"_build_name_index: hk_stocks lookup failed: {e}")

    # Source 4: holdings + transactions (always supplement — user-traded stocks must match)
    added_from_user_db = 0
    try:
        with get_db() as conn:
            c = conn.cursor()
            for table in ('holdings', 'transactions'):
                c.execute(
                    f"SELECT DISTINCT ts_code, name FROM {table} "
                    "WHERE ts_code IS NOT NULL AND name IS NOT NULL AND name != ''"
                )
                for row in c.fetchall():
                    name = row['name'].strip()
                    if name and name not in index:
                        index[name] = {'ts_code': row['ts_code'], 'name': name, 'industry': ''}
                        added_from_user_db += 1
                        logger.debug(f"  supplement added: {name!r} ({row['ts_code']})")
        logger.info(f"_build_name_index: supplement added {added_from_user_db} stocks from holdings/transactions, total={len(index)}")
    except Exception as e:
        logger.warning(f"_build_name_index: holdings/transactions supplement failed: {e}")

    return index if index else None


def _match_stock(name: str, name_index: Optional[dict]):
    """Returns (ts_code, candidates, match_status)."""
    if name_index is None:
        return None, None, "cache_unavailable"
    clean = name.replace(' ', '').strip()
    hit = name_index.get(clean)
    if hit is None:
        # Log repr so any invisible chars / encoding differences are visible
        logger.warning(f"_match_stock: unmatched name={clean!r} (hex: {clean.encode().hex()})")
        return None, None, "unmatched"
    if isinstance(hit, list):
        candidates = [
            {"ts_code": r["ts_code"], "name": r["name"], "industry": r.get("industry", "")}
            for r in hit
        ]
        return None, candidates, "ambiguous"
    return hit["ts_code"], None, "matched"


def _check_duplicate(conn, account_id: str, ts_code: str, trans_type: str,
                     date: str, price: float, amount: int, time_str: str) -> str:
    """
    Check if a transaction is a duplicate.
    Returns: 'new' | 'maybe_duplicate' | 'duplicate'
    All SQL uses parameterized queries — no string interpolation of user data.
    """
    c = conn.cursor()
    c.execute(
        '''
        SELECT id, remarks FROM transactions
        WHERE account_id = ? AND ts_code = ? AND trans_type = ?
          AND date = ? AND price = ? AND abs(amount) = ?
        ''',
        (account_id, ts_code, trans_type, date, price, abs(amount))
    )
    rows = c.fetchall()
    if not rows:
        return "new"
    # Matching records found in DB
    if time_str:
        for row in rows:
            remarks = row["remarks"] or ""
            if time_str in remarks:
                return "duplicate"   # same time found in remarks → definite duplicate
        # Records exist but time not found in remarks (e.g. manually entered without screenshot remark)
        # → flag as maybe_duplicate so user can decide, NOT silently allow
        return "maybe_duplicate"
    return "maybe_duplicate"


def _ocr_to_lines(img_bytes: bytes) -> List[str]:
    """
    Run RapidOCR on image bytes.
    Groups OCR result items by Y proximity into text lines,
    sorts each line by X position, and returns joined text lines.
    """
    try:
        import numpy as np
        import cv2

        nparr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("无法解码图片，请确认图片格式正确（支持 PNG/JPG/BMP）")

        engine = _get_ocr_engine()
        result, _ = engine(img)
        if not result:
            return []

        def _y(item):
            box = item[0]
            return sum(pt[1] for pt in box) / len(box)

        def _x(item):
            box = item[0]
            return sum(pt[0] for pt in box) / len(box)

        sorted_items = sorted(result, key=_y)

        # Adaptive threshold: 50% of median bounding-box height,
        # but at least 15px. For 1080p phone screenshots text is ~40px tall
        # → threshold ≈ 20px, which keeps same-row items together while
        # not merging adjacent rows (~90px apart).
        def _box_h(item):
            ys = [pt[1] for pt in item[0]]
            return max(ys) - min(ys)
        heights = sorted([_box_h(it) for it in sorted_items])
        median_h = heights[len(heights) // 2] if heights else 30
        y_threshold = max(15, int(median_h * 0.5))
        logger.info(f"OCR: {len(result)} regions, median_h={median_h:.0f}px, y_threshold={y_threshold}px")

        lines_items: List[List] = []
        cur_line = [sorted_items[0]]
        cur_y = _y(sorted_items[0])
        for item in sorted_items[1:]:
            y = _y(item)
            if abs(y - cur_y) <= y_threshold:
                cur_line.append(item)
            else:
                lines_items.append(cur_line)
                cur_line = [item]
                cur_y = y
        lines_items.append(cur_line)

        text_lines = []
        for line_items in lines_items:
            sorted_line = sorted(line_items, key=_x)
            text = ' '.join(item[1] for item in sorted_line)
            text_lines.append(text)

        logger.info(f"OCR grouped into {len(text_lines)} lines")
        for idx, tl in enumerate(text_lines):
            logger.debug(f"  ocr_line[{idx}]: {tl!r}")

        return text_lines

    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="rapidocr-onnxruntime 未安装，请运行: pip install rapidocr-onnxruntime opencv-python-headless"
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"OCR 识别失败: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"OCR failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"OCR 识别失败: {str(e)}")


def _compute_api_fields(trans_type: str, ocr_price: float,
                         ocr_quantity: int, ocr_total: float):
    """
    Compute (api_price, api_amount) from raw OCR numbers per trans_type rules.
    api_amount sign: BUY/DIVIDEND/SPLIT/RIGHTS = positive, SELL = negative.
    """
    if trans_type == "BUY":
        return ocr_price, abs(ocr_quantity)
    if trans_type == "SELL":
        return ocr_price, -abs(ocr_quantity)
    if trans_type == "DIVIDEND":
        if ocr_quantity > 0:
            per_share = round(ocr_total / ocr_quantity, 4)
            # 若每股 4 位小数回乘后会丢失分位精度（如 100/3000 → 99.90），直接以总额 + amount=1 精确入账
            if abs(round(per_share * ocr_quantity, 2) - round(ocr_total, 2)) < 0.005:
                return per_share, abs(ocr_quantity)
            return round(ocr_total, 2), 1
        return round(ocr_total, 2), 1     # only total amount available → price=total, amount=1
    if trans_type == "SPLIT":
        return 0.0, abs(ocr_quantity)
    if trans_type == "RIGHTS":
        return ocr_price, abs(ocr_quantity)
    if trans_type == "DIVIDEND_TAX":
        return ocr_total, 1
    if trans_type in ("DEPOSIT", "WITHDRAW", "FEE"):
        return round(ocr_total, 2), 1
    return ocr_price, abs(ocr_quantity)


def _parse_lines(lines: List[str], year: int, keywords: dict) -> List[dict]:
    """
    Parse OCR text lines into raw transaction records.

    Each transaction occupies two consecutive lines:
      Line 1: "操作[-股票名]  价格  总金额"
      Line 2: "缩写  MM-DD [HH:MM]  数量  [手续费|--]"
    """

    def _is_skip(line: str) -> bool:
        s = line.strip()
        if not s:
            return True
        # Skip month separator lines like "2025-11 -12,425.70 -0.94%"
        if re.match(r'^\d{4}-\d{2}\b', s):
            return True
        return False

    filtered = [l.strip() for l in lines if not _is_skip(l)]
    logger.info(f"parse: {len(filtered)} non-skip lines")
    for idx, fl in enumerate(filtered):
        logger.debug(f"  filtered[{idx}]: {fl!r}")

    results = []
    row_index = 0
    i = 0

    # Standalone-number pattern: a single token that looks like a price/amount (must contain at least 1 digit)
    _num_re = re.compile(r'^-?(?=.*\d)[\d,]+\.?\d*$')

    while i < len(filtered):
        line1 = filtered[i]
        extra_advance = 0  # if we consumed an extra line for the total amount

        # Split line1 tokens; last 2 should be numbers (price, total)
        tokens1 = line1.split()

        # ── Fallback: if line1 has only 2 tokens (op-name + price),
        # the total amount may be a separate OCR region on the next line.
        if len(tokens1) == 2 and i + 1 < len(filtered):
            nxt = filtered[i + 1]
            if _num_re.match(nxt):
                tokens1 = tokens1 + [nxt]
                extra_advance = 1   # consumed filtered[i+1] as the total

        if len(tokens1) < 3:
            i += 1
            continue

        try:
            ocr_total = abs(float(tokens1[-1].replace(',', '')))
            ocr_price = float(tokens1[-2].replace(',', ''))
            op_name_part = ' '.join(tokens1[:-2])
        except ValueError:
            i += 1
            continue

        # Split operation and stock name on first "-"
        if '-' in op_name_part:
            op_text, stock_name = op_name_part.split('-', 1)
            op_text = op_text.strip()
            stock_name = stock_name.strip()
        else:
            op_text = op_name_part.strip()
            stock_name = ""

        trans_type = _classify_op(op_text, keywords)

        if trans_type == "IGNORE":
            i += 2 + extra_advance
            continue
        if trans_type is None:
            i += 1
            continue
        if trans_type in ("DEPOSIT", "WITHDRAW", "FEE"):
            if not stock_name:
                stock_name = op_text
        elif not stock_name:
            # Non-trade operation without stock name
            i += 2 + extra_advance
            continue

        # ── Parse line2: short-code  MM-DD [HH:MM]  quantity  [fee|--]
        # line2 is right after the (possibly extended) line1
        line2 = filtered[i + 1 + extra_advance] if i + 1 + extra_advance < len(filtered) else ""
        date_str = ""
        time_str = ""
        ocr_quantity = 0

        tokens2 = line2.split()
        for j, tok in enumerate(tokens2):
            # Use re.search so we can match date inside merged tokens like "买03-23" or "03-2314:47"
            m_date = re.search(r'(\d{2}-\d{2})', tok)
            if not m_date:
                continue
            date_str = f"{year}-{m_date.group(1)}"
            # Check for time: either merged in the same token after the date, or in the next token
            after_date = tok[m_date.end():]
            m_time_inline = re.search(r'(\d{2}:\d{2})', after_date)
            if m_time_inline:
                time_str = m_time_inline.group(1)
                qty_idx = j + 1
            elif j + 1 < len(tokens2) and re.search(r'^\d{2}:\d{2}$', tokens2[j + 1]):
                time_str = tokens2[j + 1]
                qty_idx = j + 2
            else:
                qty_idx = j + 1
            # 严格只解析日期/时刻紧邻的数量列：若为占位符（如 '--'/'-'/'无'）或含小数的费用列，绝不越列误当股数！
            # 对分红/红利税行：若 OCR 漏掉空白数量列导致仅剩尾列整数费用（无后续列且无法用 price*qty≈total 交叉验算），
            # 同样拒绝误认作持股基数，留空由人工核对。
            if qty_idx < len(tokens2):
                qty_tok = tokens2[qty_idx].strip()
                if qty_tok not in ("--", "-", "—", "——", "无") and re.fullmatch(r"[+-]?[0-9,]*\d[0-9,]*", qty_tok):
                    try:
                        val = abs(int(qty_tok.replace(",", "")))
                    except ValueError:
                        val = 0
                    if val > 0:
                        if trans_type in ("DIVIDEND", "DIVIDEND_TAX"):
                            has_trailing_col = (qty_idx + 1) < len(tokens2)
                            price_cross_verified = (
                                ocr_price > 0
                                and ocr_total > 0
                                and abs(ocr_price * val - ocr_total) <= max(1.0, ocr_total * 0.02)
                            )
                            if has_trailing_col or price_cross_verified:
                                ocr_quantity = val
                        else:
                            ocr_quantity = val
            break

        if not date_str:
            logger.debug(f"  skip (no date): line1={line1!r} line2={line2!r}")
            i += 2 + extra_advance
            continue

        logger.debug(f"  parsed: {trans_type} {stock_name} price={ocr_price} qty={ocr_quantity} total={ocr_total} date={date_str} time={time_str}")

        api_price, api_amount = _compute_api_fields(
            trans_type, ocr_price, ocr_quantity, ocr_total
        )

        results.append({
            "row_index": row_index,
            "trans_type": trans_type,
            "stock_name": stock_name,
            "ts_code": None,
            "matched_name": None,
            "match_status": "unmatched",
            "duplicate_status": "unknown",
            "candidates": None,
            "ocr_price": ocr_price,
            "ocr_quantity": ocr_quantity,
            "ocr_total": ocr_total,
            "api_price": api_price,
            "api_amount": api_amount,
            "date": date_str,
            "time": time_str,
        })
        row_index += 1
        i += 2 + extra_advance

    return results


def _db_row_effective_sb(db_row: tuple) -> tuple:
    """统一复用 web.backend.utils.resolve_effective_share_basis 解析库内权益行的有效基数 (eff_sb, has_conflict)。"""
    from web.backend.utils import resolve_effective_share_basis
    rmk = db_row[2] if len(db_row) > 2 else ""
    col_sb = db_row[3] if len(db_row) > 3 else None
    return resolve_effective_share_basis(col_sb, rmk)


def _sb_compatible(ttype: str, inc_sb, db_eff_sb) -> bool:
    if ttype in ("DIVIDEND", "DIVIDEND_TAX") and inc_sb and db_eff_sb and int(inc_sb) > 0 and int(db_eff_sb) > 0:
        return int(inc_sb) == int(db_eff_sb)
    return True


def _db_row_total_cents(db_row: tuple) -> int:
    from web.backend.utils import to_cents
    db_price = float(db_row[1] or 0.0)
    db_total_amt = db_row[4] if len(db_row) > 4 else None
    db_amount = db_row[5] if len(db_row) > 5 else 0
    if db_total_amt is not None:
        return to_cents(db_total_amt)
    return to_cents(round(db_price * abs(int(db_amount or 0)), 2))


def _edge_matches_db_row(ttype: str, inc_price: float, inc_total_cents: int, tm: str, inc_sb, db_row: tuple) -> bool:
    """统一判断单条入参记录与库内候选行是否满足边匹配条件：
    - 权益流水（DIVIDEND / DIVIDEND_TAX）：按结算金额(total_amt 分) + 统一有效基数(列+备注)兼容 +（仅当库内备注带 HH:MM 时比对时刻）匹配，
      彻底兼容 CSV（price=0, amount=0, 无时刻）与截图/手工（price=total, amount=1 或每股分红）的交叉去重！
    - 其余交易：按价格容差 (<0.0001) +（仅当库内备注带 HH:MM 时比对时刻）匹配，兼容 CSV/手工无时刻记录与截图带时刻记录交叉去重，同时保留不同显式成交时刻区分。
    """
    _, db_price, rmk, _ = db_row[:4]
    if ttype in ("DIVIDEND", "DIVIDEND_TAX"):
        if _db_row_total_cents(db_row) != int(inc_total_cents):
            return False
        if tm and re.search(r"\b\d{2}:\d{2}\b", rmk) and tm not in rmk:
            return False
        db_eff_sb, db_sb_conf = _db_row_effective_sb(db_row)
        if db_sb_conf:
            return False
        return _sb_compatible(ttype, inc_sb, db_eff_sb)
    if abs(float(db_price) - float(inc_price)) >= 0.0001:
        return False
    if tm and re.search(r"\b\d{2}:\d{2}\b", rmk) and tm not in rmk:
        return False
    return True


def _solve_equity_bucket_flow(
    ordered_specs: list,
    db_rows: list,
    *,
    forbidden_sb_targets: Optional[set] = None,
    bonus_backfill_target: Optional[int] = None,
    use_tie_breakers: bool = True,
) -> tuple[dict, int]:
    """在单一结算金额桶内求解字典序精确最小费用最大流，返回 (matched_by_li: dict[li -> ri], exact_core_cost: int)。

    core_cost 严格分层（均为 10^9 的整数倍，完全独立于行序，不含人工价格权重）：
      1) 优先覆盖预览排除项 priority_tier == 0 (-10^20)
      2) 严格最大化同有效持股基数精确配对 Kind A: inc_sb == db_eff_sb (-10^17)
      3) 在同有效基数配对数最大前提下，最大化总匹配行数 (-10^14)
      4) 未修改行 priority_tier == 1 优先于改价行 (-10^12)
      5) 双方均有显式 HH:MM 且时刻精确一致 (-10^9)；对无时刻存量行（如 CSV），带时刻与无时刻入参等权 (0)
    tie_cost 严格限制在 [-10^5, +10^5] 内（<< 10^9），仅在 core_cost 完全相等时起确定性破平作用。
    """
    from collections import deque as _deque

    if not ordered_specs or not db_rows:
        return {}, 0

    n_left = len(ordered_specs)
    n_right = len(db_rows)
    src = 0
    sink = n_left + n_right + 1
    n_nodes = sink + 1
    adj: list = [[] for _ in range(n_nodes)]
    edge_core: dict[tuple[int, int], int] = {}

    def _add_edge(u: int, v: int, cap: int, cost: int):
        adj[u].append([v, cap, cost, len(adj[v])])
        adj[v].append([u, 0, -cost, len(adj[u]) - 1])

    for li in range(n_left):
        _add_edge(src, 1 + li, 1, 0)
    for ri in range(n_right):
        _add_edge(1 + n_left + ri, sink, 1, 0)

    db_eff_sbs = [_db_row_effective_sb(dr)[0] for dr in db_rows]
    for li, spec in enumerate(ordered_specs):
        if not spec.get("eligible", True):
            continue
        ttype = spec["ttype"]
        inc_price = float(spec["price"])
        inc_total_cents = int(spec.get("total_cents") or 0)
        tm = spec["tm"]
        inc_sb = int(spec["sb"]) if (spec["sb"] is not None and int(spec["sb"]) > 0) else None
        ptier = int(spec["priority_tier"])

        for ri, db_row in enumerate(db_rows):
            if not _edge_matches_db_row(ttype, inc_price, inc_total_cents, tm, inc_sb, db_row):
                continue
            if forbidden_sb_targets and inc_sb is not None and (ri, inc_sb) in forbidden_sb_targets:
                continue
            db_eff_sb = db_eff_sbs[ri]
            rmk = db_row[2]
            core = -(10**14)
            if ptier == 0:
                core -= 10**20
            if inc_sb is not None and db_eff_sb is not None and inc_sb == int(db_eff_sb):
                core -= 10**17
            if ptier == 1:
                core -= 10**12
            if tm and tm in rmk:
                core -= 10**9

            tie = 0
            if bonus_backfill_target is not None:
                if ri == bonus_backfill_target and inc_sb is not None:
                    tie -= 10**4
            elif use_tie_breakers:
                pref_id = spec.get("preferred_db_id")
                if pref_id is not None and int(db_row[0]) == int(pref_id):
                    # 在同 core_cost 等价解之间优先保持预览/待补基数原绑定 ID（如每股分红切总额分红口径切换），
                    # 权重 10^5 << core_cost 单位 10^9，绝不覆盖真实基数/时刻约束，也绝不干扰 Probe 1/2 歧义核验！
                    tie -= 10**5
                if inc_sb is None and db_eff_sb is None:
                    tie -= 10**4
                tie += min(li, 499) * 10 + min(ri, 9)

            edge_core[(li, ri)] = core
            _add_edge(1 + li, 1 + n_left + ri, 1, core + tie)

    inf = 10**35
    while True:
        dist = [inf] * n_nodes
        parent_node = [-1] * n_nodes
        parent_edge = [-1] * n_nodes
        in_q = [False] * n_nodes
        dist[src] = 0
        q = _deque([src])
        in_q[src] = True
        while q:
            u = q.popleft()
            in_q[u] = False
            du = dist[u]
            for ei, (v, cap, cost, _) in enumerate(adj[u]):
                if cap > 0 and du + cost < dist[v]:
                    dist[v] = du + cost
                    parent_node[v] = u
                    parent_edge[v] = ei
                    if not in_q[v]:
                        q.append(v)
                        in_q[v] = True
        if dist[sink] >= 0:
            break
        cur = sink
        while cur != src:
            pu = parent_node[cur]
            pe = parent_edge[cur]
            rev = adj[pu][pe][3]
            adj[pu][pe][1] -= 1
            adj[cur][rev][1] += 1
            cur = pu

    matched_by_li: dict[int, int] = {}
    total_core = 0
    for li in range(n_left):
        u = 1 + li
        for v, cap, _, _ in adj[u]:
            if 1 + n_left <= v < sink and cap == 0:
                ri = v - (1 + n_left)
                matched_by_li[li] = ri
                total_core += edge_core[(li, ri)]
                break
    return matched_by_li, total_core


def _resolve_equity_matching(left_specs: list, db_rows: list) -> tuple[dict, set]:
    """预览与提交严格共用的全局字典序权益（DIVIDEND / DIVIDEND_TAX）配对与唯一性核验引擎：
    返回 (matched_map: dict[left_key -> matched_db_id], ambiguous_keys: set[left_key])。

    按结算金额(total_cents)分桶执行（结果 100% 独立于截图行序）：
    0) 冲突预检（先于 eligible / 出现次数配额裁剪）：桶内任一存量行存在列基数与备注 [SHARES:N] 矛盾，全桶标歧义；
    1) 规范排序 + 全局字典序最小费用最大流：
       - 同有效基数配对（Kind A）拥有严格最高优先级，绝不为凑匹配数把已知基数错补到未知基数行；
       - 在同有效基数配对数最大前提下，利用剩余候选的时刻约束联合消解平局，消除行序敏感；
    2) 未知基数（NULL / <=0）归属唯一性双向探针验证（充要条件）：
       - Probe 1：对 M* 中每条已分配基数 sb 的未知存量行，禁掉 (ri, sb) 后若仍存在同 core_cost 的最优解 → 歧义；
       - Probe 2：对 M* 中每条未分配基数的未知存量行，微扰鼓励其接收已知基数后若仍同 core_cost 且被补基数 → 歧义；
       任一探针命中即标歧义（预览为 maybe_duplicate，提交返回 409）。
    """
    matched_map: dict = {}
    ambiguous: set = set()
    all_by_tc: dict = {}
    by_tc: dict = {}
    for sp in left_specs:
        if sp["ttype"] not in ("DIVIDEND", "DIVIDEND_TAX"):
            continue
        tc_val = int(sp["total_cents"])
        all_by_tc.setdefault(tc_val, []).append(sp)
        if not sp.get("eligible", True):
            continue
        by_tc.setdefault(tc_val, []).append(sp)
    if not all_by_tc:
        return matched_map, ambiguous

    db_by_tc: dict = {}
    for dr in db_rows:
        db_by_tc.setdefault(_db_row_total_cents(dr), []).append(dr)

    # Stage 0: 冲突预检（不受 eligible / 出现次数配额裁剪影响）
    conflict_tcs: set = set()
    for tc, all_specs in all_by_tc.items():
        drows = db_by_tc.get(tc, [])
        if any(_db_row_effective_sb(dr)[1] for dr in drows):
            conflict_tcs.add(tc)
            for sp in all_specs:
                ambiguous.add(sp["key"])

    for tc, specs in by_tc.items():
        if tc in conflict_tcs:
            continue
        drows = sorted(db_by_tc.get(tc, []), key=lambda dr: int(dr[0]))
        if not drows:
            continue

        # 规范化排序，确保求解结果严格独立于截图/请求原始行序
        ordered_specs = sorted(
            specs,
            key=lambda sp: (
                int(sp.get("priority_tier") or 0),
                str(sp.get("tm") or ""),
                int(sp["sb"]) if (sp.get("sb") is not None and int(sp["sb"]) > 0) else -1,
                round(float(sp.get("price") or 0.0), 6),
                int(sp.get("occ_idx") or 0),
                str(sp.get("key")),
            ),
        )
        m_star, star_core = _solve_equity_bucket_flow(ordered_specs, drows, use_tie_breakers=True)

        db_null_indices = {ri for ri, dr in enumerate(drows) if _db_row_effective_sb(dr)[0] is None}
        is_ambig = False
        alt_match_sample: Optional[dict] = None
        if db_null_indices:
            backfill_by_ri: dict[int, int] = {}
            for li, ri in m_star.items():
                sb_v = ordered_specs[li].get("sb")
                if ri in db_null_indices and sb_v is not None and int(sb_v) > 0:
                    backfill_by_ri[ri] = int(sb_v)

            # Probe 1: 检查每个获得基数的未知存量行是否可被其他基数/不补基数以相同 core_cost 替代
            for ri_chk, sb_chk in backfill_by_ri.items():
                m_alt, alt_core = _solve_equity_bucket_flow(
                    ordered_specs,
                    drows,
                    forbidden_sb_targets={(ri_chk, sb_chk)},
                    use_tie_breakers=False,
                )
                if alt_core == star_core:
                    is_ambig = True
                    alt_match_sample = m_alt
                    break

            # Probe 2: 检查每个未获基数的未知存量行是否能以相同 core_cost 被某个已知基数补写
            if not is_ambig:
                for ri_chk in sorted(db_null_indices):
                    if ri_chk in backfill_by_ri:
                        continue
                    m_alt, alt_core = _solve_equity_bucket_flow(
                        ordered_specs,
                        drows,
                        bonus_backfill_target=ri_chk,
                        use_tie_breakers=False,
                    )
                    if alt_core == star_core:
                        got_known = any(
                            ri == ri_chk and ordered_specs[li].get("sb") is not None and int(ordered_specs[li]["sb"]) > 0
                            for li, ri in m_alt.items()
                        )
                        if got_known:
                            is_ambig = True
                            alt_match_sample = m_alt
                            break

        if is_ambig:
            # 标记桶内参与未知存量行竞争（或在新旧最优解中配对发生变化）的全部条目为歧义
            for li, sp in enumerate(ordered_specs):
                touches_null = any(
                    _edge_matches_db_row(sp["ttype"], sp["price"], sp["total_cents"], sp["tm"], sp["sb"], drows[ri])
                    for ri in db_null_indices
                )
                changed = (alt_match_sample is not None) and (m_star.get(li) != alt_match_sample.get(li))
                if touches_null or changed:
                    ambiguous.add(sp["key"])
                elif li in m_star:
                    matched_map[sp["key"]] = drows[m_star[li]][0]
            continue

        for li, ri in m_star.items():
            matched_map[ordered_specs[li]["key"]] = drows[ri][0]

    return matched_map, ambiguous


def _find_ambiguous_equity_keys(left_specs: list, db_rows: list) -> set:
    """兼容旧调用方：直接复用统一分阶段权益配对引擎的歧义判定结果。"""
    _, ambiguous = _resolve_equity_matching(left_specs, db_rows)
    return ambiguous


def _solve_optimal_db_matching(left_specs: list, db_rows: list) -> dict:
    """预览与提交共用的精确最小费用最大流二分图匹配（按 base_sig 合并建图，
    以库内交易 ID 为唯一右侧节点，彻底消除不同价格组重复占用同一库内记录以及行序/贪心抢占问题）。
    left_specs: list of dict {key, ttype, price, total_cents, tm, sb, priority_tier, occ_idx, eligible}
      - priority_tier: 0=未绑定 matched_db_id 的预览排除项, 1=未修改行/预览行, 2=改价行
    db_rows: list of (rid, db_price, rmk, dbsb, db_total_amt, db_amount)
    返回 dict: left_key -> matched_db_id
    """
    from collections import deque as _deque

    if not left_specs or not db_rows:
        return {}

    n_left = len(left_specs)
    n_right = len(db_rows)
    src = 0
    sink = n_left + n_right + 1
    n_nodes = sink + 1
    adj: list = [[] for _ in range(n_nodes)]

    def _add_edge(u: int, v: int, cap: int, cost: int):
        adj[u].append([v, cap, cost, len(adj[v])])
        adj[v].append([u, 0, -cost, len(adj[u]) - 1])

    for li in range(n_left):
        _add_edge(src, 1 + li, 1, 0)
    for ri in range(n_right):
        _add_edge(1 + n_left + ri, sink, 1, 0)

    # 权重严格分层（Python 任意精度整数，无溢出）：
    #   1) 必须优先覆盖全部未绑定排除项 (-10^16)
    #   2) 全局最大化匹配行数 (-10^14)
    #   3) 未修改行优先于改价行 (-10^12)
    #   4) 精确价格优先于容差价格/跨口径匹配 (-10^10)
    #   5) 基数精确度：精确基数 (-10^8) > 双方均无基数 (-5e7) > 已知基数配库内空基数 (-10^7)
    #   6) 时刻精确度：精确时刻 (-2e6) > 双方均无时刻 (-10^6) > 带时刻配无时刻CSV (-5e5)
    #   7) 确定性平局破除：occ_idx 与 db 序号 (< 5e5)
    for li, spec in enumerate(left_specs):
        if not spec.get("eligible", True):
            continue
        ttype = spec["ttype"]
        inc_price = float(spec["price"])
        inc_total_cents = int(spec.get("total_cents") or 0)
        tm = spec["tm"]
        inc_sb = spec["sb"]
        ptier = int(spec["priority_tier"])
        occ_idx = int(spec.get("occ_idx") or 0)
        base_cost = -(10**16) if ptier == 0 else -(10**14)
        if ptier == 1:
            base_cost -= 10**12

        for ri, db_row in enumerate(db_rows):
            _, db_price, rmk, _ = db_row[:4]
            if not _edge_matches_db_row(ttype, inc_price, inc_total_cents, tm, inc_sb, db_row):
                continue
            price_diff = abs(float(db_price) - inc_price)
            cost = base_cost
            if ttype in ("DIVIDEND", "DIVIDEND_TAX"):
                # 权益流水：优先严格锁定相同有效持股基数（含备注 [SHARES:N]），绝不因合成单价（CSV=0 vs 截图=10）抢占未知基数行！
                db_eff_sb, _ = _db_row_effective_sb(db_row)
                if inc_sb is not None and db_eff_sb is not None and int(db_eff_sb) == int(inc_sb):
                    cost -= 10**11
                elif inc_sb is None and db_eff_sb is None:
                    cost -= 5 * (10**10)
                elif inc_sb is not None and db_eff_sb is None:
                    cost -= 10**10
                else:
                    cost -= 5 * (10**9)
                if price_diff < 1e-9:
                    cost -= 10**8
            else:
                if price_diff < 1e-9:
                    cost -= 10**10
            db_has_time = bool(re.search(r"\b\d{2}:\d{2}\b", rmk))
            if tm and tm in rmk:
                cost -= 2 * (10**6)
            elif not tm and not db_has_time:
                cost -= 10**6
            elif tm and not db_has_time:
                cost -= 5 * (10**5)
            cost += min(occ_idx, 499) * 1000 + min(ri, 999)
            _add_edge(1 + li, 1 + n_left + ri, 1, cost)

    inf = 10**30
    while True:
        dist = [inf] * n_nodes
        parent_node = [-1] * n_nodes
        parent_edge = [-1] * n_nodes
        in_q = [False] * n_nodes
        dist[src] = 0
        q = _deque([src])
        in_q[src] = True
        while q:
            u = q.popleft()
            in_q[u] = False
            du = dist[u]
            for ei, (v, cap, cost, _) in enumerate(adj[u]):
                if cap > 0 and du + cost < dist[v]:
                    dist[v] = du + cost
                    parent_node[v] = u
                    parent_edge[v] = ei
                    if not in_q[v]:
                        q.append(v)
                        in_q[v] = True
        if dist[sink] >= 0:
            break
        cur = sink
        while cur != src:
            pu = parent_node[cur]
            pe = parent_edge[cur]
            rev = adj[pu][pe][3]
            adj[pu][pe][1] -= 1
            adj[cur][rev][1] += 1
            cur = pu

    matched: dict = {}
    for li, spec in enumerate(left_specs):
        u = 1 + li
        for v, cap, _, _ in adj[u]:
            if 1 + n_left <= v < sink and cap == 0:
                ri = v - (1 + n_left)
                matched[spec["key"]] = db_rows[ri][0]
                break
    return matched


# ── POST /screenshot/parse ──

@router.post("/screenshot/parse")
async def parse_screenshot(
    file: UploadFile = File(...),
    year: Optional[int] = Form(None),
    account_id: Optional[str] = Form(None),
    year_explicit: bool = Form(False),
):
    """
    OCR a screenshot image, parse transactions, match stock names, and check duplicates.
    Returns structured parse results ready for frontend preview.
    """
    filename = (file.filename or "").lower()
    if not filename.endswith((".png", ".jpg", ".jpeg", ".bmp", ".webp")):
        raise HTTPException(status_code=400, detail="仅支持 PNG/JPG/JPEG/BMP/WEBP 图片")

    img_bytes = await read_limited_upload(file, MAX_IMAGE_UPLOAD_BYTES)
    # OCR 是 CPU 密集同步调用，放线程池执行，避免阻塞异步事件循环
    lines = await run_in_threadpool(_ocr_to_lines, img_bytes)

    accounts_list: list[dict] = []
    try:
        with get_db() as conn:
            accounts_list = [
                {"id": r["id"], "name": r["name"]}
                for r in conn.execute("SELECT id, name FROM accounts").fetchall()
            ]
    except Exception:
        accounts_list = []

    detected_year, detected_account = _detect_screenshot_metadata(lines, accounts_list)
    if not year_explicit and detected_year is not None:
        applied_year = detected_year
    elif year is not None:
        applied_year = int(year)
    else:
        applied_year = sh_now().year

    keywords = _load_keywords()
    records = _parse_lines(lines, applied_year, keywords)

    # ── Stock name matching ──
    name_index = _build_name_index()
    for rec in records:
        if rec["trans_type"] in ("DEPOSIT", "WITHDRAW", "FEE"):
            rec["match_status"] = "matched"
            rec["ts_code"] = ""
            rec["matched_name"] = rec["stock_name"]
        else:
            ts_code, candidates, status = _match_stock(rec["stock_name"], name_index)
            rec["match_status"] = status
            rec["ts_code"] = ts_code
            rec["matched_name"] = rec["stock_name"] if status == "matched" else None
            if candidates:
                rec["candidates"] = candidates

    # ── Duplicate pre-check (parse stage — 与 import_screenshot 共用精确最小费用最大流二分图匹配，全局最大基数优先，完全消除行序/交叉缺失抢占) ──
    if account_id:
        from web.backend.utils import table_columns as _ss_table_columns, to_cents as _ss_to_cents

        with get_db() as conn:
            c_prev = conn.cursor()
            has_prev_sb = "share_basis" in _ss_table_columns(c_prev, "transactions")
            sb_prev_sel = "share_basis" if has_prev_sb else "NULL AS share_basis"
            prev_base_rows: dict = {}
            prev_occ_counts: dict = {}
            entries_by_bsig: dict = {}
            cf_db_cands: dict = {}
            cf_consumed_ids: set[int] = set()
            for idx_rec, rec in enumerate(records):
                if rec["match_status"] == "matched" and rec["trans_type"] in ("DEPOSIT", "WITHDRAW", "FEE"):
                    ttype = rec["trans_type"]
                    dt = rec["date"]
                    price_repr = repr(float(rec["api_price"]))
                    tm = (rec["time"] or "").strip()
                    sig = ("", ttype, dt, price_repr, 1, tm)
                    occ_i = prev_occ_counts.get(sig, 0)
                    prev_occ_counts[sig] = occ_i + 1
                    rec["batch_occurrence_index"] = occ_i
                    rec["batch_sig_hash"] = _ss_hashlib.sha256(
                        "|".join(map(str, sig)).encode("utf-8")
                    ).hexdigest()[:16]
                    cf_key = (ttype, dt)
                    if cf_key not in cf_db_cands:
                        c_prev.execute(
                            "SELECT id, amount FROM capital_flows "
                            "WHERE account_id = ? AND flow_type = ? AND date = ? ORDER BY id ASC",
                            (account_id, ttype, dt),
                        )
                        cf_db_cands[cf_key] = [
                            (int(r[0]), _ss_to_cents(r[1])) for r in c_prev.fetchall()
                        ]
                    inc_cents = _ss_to_cents(round(float(rec["api_price"]), 2))
                    hit_cf_id = None
                    for cf_id, cf_cents in cf_db_cands[cf_key]:
                        if cf_id not in cf_consumed_ids and cf_cents == inc_cents:
                            cf_consumed_ids.add(cf_id)
                            hit_cf_id = cf_id
                            break
                    if hit_cf_id is not None:
                        rec["matched_db_id"] = hit_cf_id
                        rec["duplicate_status"] = "maybe_duplicate"
                    else:
                        rec["duplicate_status"] = "new"
                    continue
                if rec["match_status"] == "matched" and rec["ts_code"]:
                    code = rec["ts_code"].strip().upper()
                    ttype = rec["trans_type"]
                    dt = rec["date"]
                    price_repr = repr(float(rec["api_price"]))
                    abs_amt = abs(int(rec["api_amount"]))
                    inc_total_cents = _ss_to_cents(round(float(rec["api_price"]) * abs_amt, 2))
                    tm = (rec["time"] or "").strip()
                    inc_sb = (
                        int(rec["ocr_quantity"])
                        if ttype in ("DIVIDEND", "DIVIDEND_TAX") and (rec.get("ocr_quantity") or 0) > 0
                        else None
                    )
                    sig = (code, ttype, dt, price_repr, abs_amt, tm, inc_sb) if inc_sb is not None else (code, ttype, dt, price_repr, abs_amt, tm)
                    occ_i = prev_occ_counts.get(sig, 0)
                    prev_occ_counts[sig] = occ_i + 1
                    rec["batch_occurrence_index"] = occ_i
                    rec["batch_sig_hash"] = _ss_hashlib.sha256(
                        "|".join(map(str, sig)).encode("utf-8")
                    ).hexdigest()[:16]
                    # 权益流水（DIVIDEND / DIVIDEND_TAX）按 (code, ttype, date) 拉取全部候选并用结算金额+基数匹配，
                    # 兼容 CSV（price=0, amount=0）与截图（price=total, amount=1 或每股分红）的交叉去重；
                    # 其余交易保持按 (code, ttype, date, abs_amount) 合并建图。
                    if ttype in ("DIVIDEND", "DIVIDEND_TAX"):
                        base_sig = ("EQUITY", code, ttype, dt)
                        if base_sig not in prev_base_rows:
                            c_prev.execute(
                                f"SELECT id, price, remarks, {sb_prev_sel}, total_amt, amount FROM transactions "
                                "WHERE account_id = ? AND ts_code = ? AND trans_type = ? AND date = ? "
                                "ORDER BY id ASC",
                                (account_id, code, ttype, dt),
                            )
                            prev_base_rows[base_sig] = [
                                (int(r[0]), float(r[1] or 0.0), str(r[2] or ""), r[3], r[4], r[5])
                                for r in c_prev.fetchall()
                            ]
                    else:
                        base_sig = (code, ttype, dt, abs_amt)
                        if base_sig not in prev_base_rows:
                            c_prev.execute(
                                f"SELECT id, price, remarks, {sb_prev_sel}, total_amt, amount FROM transactions "
                                "WHERE account_id = ? AND ts_code = ? AND trans_type = ? AND date = ? "
                                "  AND ABS(amount) = ? "
                                "ORDER BY id ASC",
                                (account_id, code, ttype, dt, abs_amt),
                            )
                            prev_base_rows[base_sig] = [
                                (int(r[0]), float(r[1] or 0.0), str(r[2] or ""), r[3], r[4], r[5])
                                for r in c_prev.fetchall()
                            ]
                    entries_by_bsig.setdefault(base_sig, []).append({
                        "key": idx_rec,
                        "rec": rec,
                        "ttype": ttype,
                        "price": float(price_repr),
                        "total_cents": inc_total_cents,
                        "tm": tm,
                        "sb": inc_sb,
                        "priority_tier": 1,
                        "occ_idx": occ_i,
                        "eligible": True,
                    })
                else:
                    rec["duplicate_status"] = "unknown"

            for base_sig, specs in entries_by_bsig.items():
                db_cands = prev_base_rows.get(base_sig, [])
                db_cand_by_id = {dr[0]: dr for dr in db_cands}
                if base_sig[0] == "EQUITY":
                    matched_map, ambig_keys = _resolve_equity_matching(specs, db_cands)
                else:
                    ambig_keys = set()
                    matched_map = _solve_optimal_db_matching(specs, db_cands)
                for sp in specs:
                    rec = sp["rec"]
                    if sp["key"] in ambig_keys:
                        rec["duplicate_status"] = "maybe_duplicate"
                        continue
                    hit_id = matched_map.get(sp["key"])
                    if hit_id is not None:
                        rec["matched_db_id"] = hit_id
                        # 权益流水显式透传命中的存量行是否缺失持股基数，供前端允许用户就地补填基数并转为待补状态
                        if base_sig[0] == "EQUITY":
                            hit_dr = db_cand_by_id.get(hit_id)
                            hit_eff_sb, _ = _db_row_effective_sb(hit_dr) if hit_dr is not None else (None, False)
                            rec["matched_db_basis_unknown"] = (hit_eff_sb is None)
                            if sp["sb"] is not None and int(sp["sb"]) > 0 and hit_eff_sb is None:
                                rec["duplicate_status"] = "pending_basis"
                                continue
                        rec["duplicate_status"] = "duplicate"
                    else:
                        rec["duplicate_status"] = "new"
    else:
        for rec in records:
            rec["duplicate_status"] = "unknown"

    # ── Build summary ──
    total = len(records)
    matched = sum(1 for r in records if r["match_status"] == "matched")
    unmatched = sum(1 for r in records if r["match_status"] == "unmatched")
    ambiguous = sum(1 for r in records if r["match_status"] == "ambiguous")
    duplicates = sum(1 for r in records if r["duplicate_status"] in ("duplicate", "maybe_duplicate"))
    pending_basis = sum(1 for r in records if r["duplicate_status"] == "pending_basis")
    errors = sum(1 for r in records if r["match_status"] == "cache_unavailable")

    # Remove None candidates fields from response，并整理预览已匹配去重上下文供前端筛选后原样回传
    clean_records = []
    preview_duplicates = []
    for rec in records:
        r = dict(rec)
        if r.get("candidates") is None:
            r.pop("candidates", None)
        clean_records.append(r)
        is_tx_dup = r.get("duplicate_status") == "duplicate" and r.get("match_status") == "matched" and r.get("ts_code")
        is_cf_dup = (
            r.get("duplicate_status") == "maybe_duplicate"
            and r.get("trans_type") in ("DEPOSIT", "WITHDRAW", "FEE")
            and r.get("matched_db_id") is not None
        )
        if is_tx_dup or is_cf_dup:
            preview_duplicates.append({
                "row_index": r.get("row_index"),
                "ts_code": r.get("ts_code") or "",
                "name": r.get("matched_name") or r.get("stock_name") or r.get("ts_code") or "",
                "trans_type": r["trans_type"],
                "price": r["api_price"],
                "amount": r["api_amount"],
                "date": r["date"],
                "time": r.get("time") or "",
                "batch_occurrence_index": r.get("batch_occurrence_index"),
                "batch_sig_hash": r.get("batch_sig_hash"),
                "share_basis": r.get("ocr_quantity") if r["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX") and (r.get("ocr_quantity") or 0) > 0 else None,
                "matched_db_id": r.get("matched_db_id"),
            })

    return {
        "status": "success",
        "preview_id": uuid.uuid4().hex,
        "detected_year": detected_year,
        "applied_year": applied_year,
        "detected_account": detected_account,
        "account_mismatch": bool(account_id and detected_account and detected_account["id"] != account_id),
        "data": clean_records,
        "preview_duplicates": preview_duplicates,
        "summary": {
            "total": total,
            "matched": matched,
            "unmatched": unmatched,
            "ambiguous": ambiguous,
            "duplicates": duplicates,
            "pending_basis": pending_basis,
            "errors": errors,
        },
    }


# ── POST /screenshot/import/{account_id} ──

class ImportTransaction(BaseModel):
    row_index: Optional[int] = None
    ts_code: str = ""
    name: str
    trans_type: str
    price: float
    amount: int
    date: str
    time: str = ""
    batch_occurrence_index: Optional[int] = None
    batch_sig_hash: Optional[str] = None
    share_basis: Optional[int] = None
    matched_db_id: Optional[int] = None
    allow_duplicate: bool = False


class ImportRequest(BaseModel):
    transactions: List[ImportTransaction]
    excluded_duplicates: List[ImportTransaction] = []
    preview_id: Optional[str] = None


import hashlib as _ss_hashlib
import threading as _ss_threading

_SCREENSHOT_IMPORT_LOCK = _ss_threading.Lock()


@router.post("/screenshot/import/{account_id}")
def import_screenshot(account_id: str, req: ImportRequest):
    """
    Batch-import confirmed transactions from screenshot parse result.
    Acquires SQLite BEGIN IMMEDIATE write lock BEFORE reading duplicate candidates
    and holds it across matching, share_basis backfill/attribution replay,
    per-item savepoint transaction creation, and t_trading_items upsert so concurrent
    CSV/screenshot imports are strictly serialized on the same SQLite write lock.
    """
    from web.backend.api.transactions import (
        TransactionCreate,
        _capture_equity_replay_baseline,
        _collect_merger_dependency_chain,
        _create_transaction_in_conn,
        _fetch_stock_txns,
        _rebuild_single_stock_holdings,
        _recompute_downstream_merger_pairs,
        _replay_stock_cycles,
    )
    from web.backend.utils import table_columns as _ss_table_columns, to_cents as _ss_to_cents

    with _SCREENSHOT_IMPORT_LOCK:
        # ── Second-pass duplicate quota check（按真实 DB 交易行 ID 分配配额，全批每个 ID 最多消耗一次）──
        # 优先级（与请求行顺序完全无关）：
        #   1) 带确切时刻的未修改行 → 2) 带确切时刻的改价行 → 3) 无时刻的未修改行 → 4) 无时刻的改价行
        # 彻底杜绝同一库内成交同时被带时刻行与无时刻行重复消费，也杜绝改价行排在前面挤占未修改行配额。
        def _item_eff_sb(it: ImportTransaction) -> Optional[int]:
            if it.trans_type in ("DIVIDEND", "DIVIDEND_TAX") and it.share_basis is not None and int(it.share_basis) > 0:
                return int(it.share_basis)
            return None

        def _item_sig(it: ImportTransaction):
            sb = _item_eff_sb(it)
            base = (
                account_id,
                it.date,
                it.ts_code.strip().upper(),
                it.trans_type,
                repr(float(it.price)),
                abs(int(it.amount)),
                (it.time or "").strip(),
            )
            return (*base, sb) if sb is not None else base

        def _base_sig(it: ImportTransaction):
            if it.trans_type in ("DIVIDEND", "DIVIDEND_TAX"):
                return (
                    "EQUITY",
                    it.ts_code.strip().upper(),
                    it.trans_type,
                    it.date,
                )
            return (
                it.ts_code.strip().upper(),
                it.trans_type,
                it.date,
                abs(int(it.amount)),
            )

        def _item_total_cents(it: ImportTransaction) -> int:
            return _ss_to_cents(round(float(it.price) * abs(int(it.amount)), 2))

        def _sig_hash_for(it: ImportTransaction, tm: str) -> str:
            sb = _item_eff_sb(it)
            parts = (
                it.ts_code.strip().upper(),
                it.trans_type,
                it.date,
                repr(float(it.price)),
                abs(int(it.amount)),
                tm,
            )
            if sb is not None:
                parts = (*parts, sb)
            return _ss_hashlib.sha256("|".join(map(str, parts)).encode("utf-8")).hexdigest()[:16]

        def _row_key_for(it: ImportTransaction, cur_sig_hash: str, fallback_idx: Optional[int] = None) -> Optional[str]:
            if it.row_index is not None:
                return f"row:{int(it.row_index)}"
            if it.batch_occurrence_index is not None:
                return f"sig:{it.batch_sig_hash or cur_sig_hash}:{int(it.batch_occurrence_index)}"
            if fallback_idx is not None:
                return f"pos:{int(fallback_idx)}:{cur_sig_hash}"
            return None

        preview_nonce = (req.preview_id or "").strip()
        results = []
        used_occ_by_sig: dict = {}
        consumed_db_ids: set = set()
        item_meta = []
        submitted_sig_occs: set = set()
        current_tx_rkeys: set = set()
        for idx, item in enumerate(req.transactions):
            sig = _item_sig(item)
            bsig = _base_sig(item)
            tm = (item.time or "").strip()
            sb = _item_eff_sb(item)
            cur_sig_hash = _sig_hash_for(item, tm)
            use_batch_occ = (
                item.batch_occurrence_index is not None
                and (not item.batch_sig_hash or item.batch_sig_hash == cur_sig_hash)
            )
            rkey = _row_key_for(item, cur_sig_hash, fallback_idx=idx)
            if rkey:
                current_tx_rkeys.add(rkey)
            if use_batch_occ:
                submitted_sig_occs.add((sig, int(item.batch_occurrence_index)))
            item_meta.append((idx, item, sig, bsig, tm, use_batch_occ, sb, rkey, cur_sig_hash))

        # 收集前端预览已判重/本预览会话已完成并过滤掉的同批记录（先保留原始信息，进写锁后结合会话进度表核验）
        raw_excluded = []
        seen_excluded_keys: set = set()
        for ex in req.excluded_duplicates:
            sig = _item_sig(ex)
            bsig = _base_sig(ex)
            tm = (ex.time or "").strip()
            sb = _item_eff_sb(ex)
            cur_sig_hash = _sig_hash_for(ex, tm)
            ex_rkey = _row_key_for(ex, cur_sig_hash, fallback_idx=None)
            if ex.batch_occurrence_index is not None:
                ekey = (sig, int(ex.batch_occurrence_index))
                if ekey in submitted_sig_occs or ekey in seen_excluded_keys:
                    continue
                seen_excluded_keys.add(ekey)
            raw_excluded.append((ex, bsig, tm, sb, cur_sig_hash, ex_rkey))

        all_bsigs = {
            _base_sig(it)
            for it in list(req.transactions) + list(req.excluded_duplicates)
            if it.trans_type not in ("DEPOSIT", "WITHDRAW", "FEE")
        }

        with get_db() as conn:
            # 统一在读取候选前先获取 SQLite 写锁（BEGIN IMMEDIATE），与 CSV import_flow._write_to_db 严格串行化
            conn.execute("BEGIN IMMEDIATE")
            try:
                c_tx = conn.cursor()
                if preview_nonce:
                    has_prog_tbl = c_tx.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='screenshot_import_progress'"
                    ).fetchone() is not None
                    if not has_prog_tbl:
                        c_tx.execute(
                            """
                            CREATE TABLE IF NOT EXISTS screenshot_import_progress (
                                account_id TEXT NOT NULL,
                                preview_id TEXT NOT NULL,
                                row_key TEXT NOT NULL,
                                transaction_id INTEGER,
                                status TEXT NOT NULL,
                                item_sig TEXT DEFAULT '',
                                preview_sig TEXT DEFAULT '',
                                created_at TEXT NOT NULL,
                                PRIMARY KEY (account_id, preview_id, row_key)
                            )
                            """
                        )
                    else:
                        prog_cols = _ss_table_columns(c_tx, "screenshot_import_progress")
                        if "item_sig" not in prog_cols:
                            c_tx.execute("ALTER TABLE screenshot_import_progress ADD COLUMN item_sig TEXT DEFAULT ''")
                        if "preview_sig" not in prog_cols:
                            c_tx.execute("ALTER TABLE screenshot_import_progress ADD COLUMN preview_sig TEXT DEFAULT ''")

                # 读取同一预览会话此前已提交成功的原始行记录：
                # - 无论已完成行是否再次出现在本次重试载荷中（只重试失败行 vs 完整重发），
                #   其对应的账本 ID 统一计入 all_session_done_db_ids / consumed_db_ids，
                #   使 Step 0 与 Step 2 共用完全一致的可分配候选集（杜绝完整重发误报 409 与拆单错配）；
                # - 同时保留每条已完成行的实际提交签名 (item_sig) 与原预览分组签名 (preview_sig)，
                #   即使首笔在预览内改价后再重试失败行，也能按原预览分组严格对齐出现次数配额！
                prev_done_by_rkey: dict[str, tuple[Optional[int], str, str, str]] = {}
                all_session_done_db_ids: set[int] = set()
                all_session_done_cf_ids: set[int] = set()
                if preview_nonce:
                    for pr in c_tx.execute(
                        "SELECT row_key, transaction_id, status, "
                        "       COALESCE(item_sig, '') AS item_sig, "
                        "       COALESCE(preview_sig, '') AS preview_sig "
                        "FROM screenshot_import_progress "
                        "WHERE account_id = ? AND preview_id = ?",
                        (account_id, preview_nonce),
                    ).fetchall():
                        pr_tid = int(pr["transaction_id"]) if pr["transaction_id"] is not None else None
                        pr_st = str(pr["status"] or "")
                        prev_done_by_rkey[str(pr["row_key"])] = (
                            pr_tid,
                            pr_st,
                            str(pr["item_sig"] or ""),
                            str(pr["preview_sig"] or ""),
                        )
                        if pr_tid is not None:
                            if pr_st.endswith("_cf"):
                                all_session_done_cf_ids.add(pr_tid)
                            else:
                                consumed_db_ids.add(pr_tid)
                                all_session_done_db_ids.add(pr_tid)

                excluded_meta = []
                for ex, bsig, tm, sb, cur_sig_hash, ex_rkey in raw_excluded:
                    if ex.trans_type in ("DEPOSIT", "WITHDRAW", "FEE"):
                        continue
                    if ex_rkey and ex_rkey in prev_done_by_rkey:
                        # 该行已由同一预览会话记录并锁定其真实账本 ID，跳过重复校验与占位
                        continue
                    if ex.batch_sig_hash and ex.batch_sig_hash != cur_sig_hash:
                        raise HTTPException(
                            status_code=409,
                            detail="预览校验摘要不匹配，请重新识别预览后再提交",
                        )
                    excluded_meta.append((ex, bsig, tm, sb))

                has_chk_sb = "share_basis" in _ss_table_columns(c_tx, "transactions")
                sb_chk_sel = "share_basis" if has_chk_sb else "NULL AS share_basis"
                db_rows_by_base: dict = {}
                db_row_by_id: dict = {}
                for bsig in all_bsigs:
                    if bsig[0] == "EQUITY":
                        _, code, ttype, dt = bsig
                        c_tx.execute(
                            f"SELECT id, price, remarks, {sb_chk_sel}, total_amt, amount FROM transactions "
                            "WHERE account_id = ? AND ts_code = ? AND trans_type = ? AND date = ? "
                            "ORDER BY id ASC",
                            (account_id, code, ttype, dt),
                        )
                    else:
                        code, ttype, dt, abs_amt = bsig
                        c_tx.execute(
                            f"SELECT id, price, remarks, {sb_chk_sel}, total_amt, amount FROM transactions "
                            "WHERE account_id = ? AND ts_code = ? AND trans_type = ? AND date = ? "
                            "  AND ABS(amount) = ? "
                            "ORDER BY id ASC",
                            (account_id, code, ttype, dt, abs_amt),
                        )
                    rows_fetched = [
                        (int(r[0]), float(r[1] or 0.0), str(r[2] or ""), r[3], r[4], r[5])
                        for r in c_tx.fetchall()
                    ]
                    db_rows_by_base[bsig] = rows_fetched
                    for dr in rows_fetched:
                        db_row_by_id[dr[0]] = dr

                def _matching_db_ids(
                    bsig: tuple,
                    inc_price: float,
                    inc_total_cents: int,
                    tm: str,
                    ttype: str,
                    inc_sb: Optional[int],
                    exclude_ids: Optional[set] = None,
                ) -> list:
                    rows = db_rows_by_base.get(bsig, [])
                    return [
                        dr[0] for dr in rows
                        if (not exclude_ids or dr[0] not in exclude_ids)
                        and _edge_matches_db_row(ttype, inc_price, inc_total_cents, tm, inc_sb, dr)
                    ]

                skip_mask = [False] * len(req.transactions)
                matched_id_by_idx: dict[int, Optional[int]] = {}
                session_replayed_mask = [False] * len(req.transactions)
                for idx, _, _, _, _, _, _, rkey, _ in item_meta:
                    if rkey and rkey in prev_done_by_rkey:
                        skip_mask[idx] = True
                        session_replayed_mask[idx] = True
                        matched_id_by_idx[idx] = prev_done_by_rkey[rkey][0]

                def _effective_occ_cands(
                    bsig: tuple,
                    item: ImportTransaction,
                    inc_tc: int,
                    tm: str,
                    sb: Optional[int],
                    cur_sig_hash: str,
                    cur_rkey: Optional[str],
                    occ_i: int,
                ) -> int:
                    # 出现次数 occ_i 以整批原始预览分组（preview_sig = batch_sig_hash or cur_sig_hash）为基数，
                    # 因此「只重试失败行」与「完整重发」共用完全一致的服务端会话规则：
                    # 1) 已知 preview_sig 的本会话已完成行：
                    #    - 若属于其他原预览分组（r_preview_sig != target_preview_sig），其账本 ID 绝不计入本组配额；
                    #    - 若属于目标原预览分组且账本 ID 不在当前匹配集合（预览内改价或入账后删改），补计 +1 配额；
                    # 2) 缺少 preview_sig 的旧版迁移进度行：原预览分组完全未知（绝不把实际提交签名 item_sig 当成原分组证据），
                    #    分别计算其归入/不归入目标组时的最小与最大配额 [min_cands, max_cands]；
                    #    只要归属差异会翻转本次入账/判重结果（min_cands <= occ_i < max_cands），立即返回 409 拒绝重试！
                    raw_match_ids = set(_matching_db_ids(bsig, float(item.price), inc_tc, tm, item.trans_type, sb))
                    if occ_i <= 0 or not raw_match_ids:
                        return len(raw_match_ids)
                    target_preview_sig = (item.batch_sig_hash or cur_sig_hash).strip()
                    foreign_session_ids: set[int] = set()
                    known_prior_unmatched = 0
                    unknown_in_match = 0
                    unknown_outside_match = 0
                    for rk, (tid, pr_st, _r_item_sig, r_preview_sig) in prev_done_by_rkey.items():
                        if cur_rkey and rk == cur_rkey:
                            continue
                        if pr_st.endswith("_cf"):
                            continue
                        in_raw = tid is not None and tid in raw_match_ids
                        if r_preview_sig:
                            if r_preview_sig == target_preview_sig:
                                if not in_raw:
                                    known_prior_unmatched += 1
                            else:
                                if in_raw:
                                    foreign_session_ids.add(tid)
                        else:
                            # 旧版进度缺少 preview_sig：原预览分组未知
                            if in_raw:
                                unknown_in_match += 1
                            else:
                                unknown_outside_match += 1
                    known_base_ids = raw_match_ids - foreign_session_ids
                    min_cands = len(known_base_ids) + known_prior_unmatched - unknown_in_match
                    max_cands = len(known_base_ids) + known_prior_unmatched + unknown_outside_match
                    if min_cands <= occ_i < max_cands:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                "预览会话历史进度缺少原预览分组签名，无法唯一确定已完成行的原分组归属，"
                                "为防重复入账或漏记成交已拒绝重试，请重新识别预览后再提交"
                            ),
                        )
                    return min_cands if len(known_base_ids) > 0 else 0

                assigned_occ: list = [None] * len(req.transactions)
                # (matched_db_id -> (new_share_basis, ts_code)) 供未知基数存量行同事务唯一补写与归属重放
                pending_sb_backfills: dict[int, tuple[int, str]] = {}

                bound_excluded = [e for e in excluded_meta if e[0].matched_db_id is not None]
                unbound_excluded = [e for e in excluded_meta if e[0].matched_db_id is None]

                # 守卫：只要提交中修改了原预览行（batch_sig_hash != cur_sig_hash，覆盖首次提交 orig_occ == 0 与重试），
                # 而当前库内存在与修改后口径匹配且未被本会话/已绑定重复占用的成交记录时，无法唯一确认归属：
                # 直接返回 409 并保留现有预览进度，杜绝把库内另一笔同分钟成交误判为更正行的重复而静默漏记！
                bound_ex_ids_guard = {int(ex.matched_db_id) for ex, _, _, _ in bound_excluded if ex.matched_db_id is not None}
                busy_guard_ids = all_session_done_db_ids | bound_ex_ids_guard
                for idx, item, _, i_bsig, tm, use_batch_occ, sb, rkey, cur_sh in item_meta:
                    if session_replayed_mask[idx]:
                        continue
                    edited_from_preview = bool(item.batch_sig_hash and item.batch_sig_hash != cur_sh)
                    if not edited_from_preview:
                        continue
                    if item.matched_db_id is not None:
                        still_matches_bound = int(item.matched_db_id) in _matching_db_ids(
                            i_bsig, float(item.price), _item_total_cents(item), tm, item.trans_type, sb,
                        )
                        if still_matches_bound:
                            continue
                    unclaimed_cands = _matching_db_ids(
                        i_bsig, float(item.price), _item_total_cents(item), tm, item.trans_type, sb,
                        exclude_ids=busy_guard_ids,
                    )
                    if unclaimed_cands:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"预览提交中修改了 {item.ts_code}（{item.date}"
                                f"{(' ' + tm) if tm else ''}）的原识别内容且库内已存在匹配成交，"
                                f"无法唯一确认归属，为防漏记或重复入账已拒绝提交，请重新识别预览"
                            ),
                        )

                # 0) 写锁内先对全组（含 bound_excluded + unbound_excluded + 未重放 items，排除本会话全部已完成行占用的 ID）
                #    以同等权重（priority_tier=1，与 parse_screenshot 完全同构）执行统一求解：
                #    - 权益类立即核验与存量未知基数（NULL/0）的唯一性（歧义 409）；
                #    - 保存全组最优解 full_matched_by_bsig，随后核对若沿用旧预览 matched_db_id 绑定是否导致
                #      总匹配数下降、同基数配对数下降或基数补写方案漂移（如修正 OCR 金额后冲突），若发生则直接 409 要求重新预览！
                full_matched_by_bsig: dict[tuple, tuple[dict, list]] = {}
                for bsig in all_bsigs:
                    bsig_has_bound = any(e[1] == bsig for e in bound_excluded)
                    if bsig[0] != "EQUITY" and not bsig_has_bound:
                        continue
                    step0_db_rows = [
                        r for r in db_rows_by_base.get(bsig, [])
                        if r[0] not in all_session_done_db_ids
                    ]
                    all_full_specs = []
                    for bi, (ex, e_bsig, tm, sb) in enumerate(bound_excluded):
                        if e_bsig == bsig:
                            all_full_specs.append({
                                "key": ("bex", bi),
                                "ttype": ex.trans_type,
                                "price": float(ex.price),
                                "total_cents": _item_total_cents(ex),
                                "tm": tm,
                                "sb": sb,
                                "priority_tier": 1,
                                "occ_idx": int(ex.batch_occurrence_index) if ex.batch_occurrence_index is not None else 0,
                                "eligible": True,
                                "preferred_db_id": ex.matched_db_id,
                            })
                    for ei, (ex, e_bsig, tm, sb) in enumerate(unbound_excluded):
                        if e_bsig == bsig:
                            all_full_specs.append({
                                "key": ("ex", ei),
                                "ttype": ex.trans_type,
                                "price": float(ex.price),
                                "total_cents": _item_total_cents(ex),
                                "tm": tm,
                                "sb": sb,
                                "priority_tier": 1,
                                "occ_idx": int(ex.batch_occurrence_index) if ex.batch_occurrence_index is not None else 0,
                                "eligible": True,
                            })
                    for idx, item, _, i_bsig, tm, use_batch_occ, sb, rkey, cur_sh in item_meta:
                        if i_bsig == bsig and not session_replayed_mask[idx]:
                            inc_tc = _item_total_cents(item)
                            occ_i = int(item.batch_occurrence_index) if use_batch_occ else 0
                            eligible = (
                                occ_i < _effective_occ_cands(bsig, item, inc_tc, tm, sb, cur_sh, rkey, occ_i)
                            ) if use_batch_occ else True
                            all_full_specs.append({
                                "key": ("item", idx),
                                "ttype": item.trans_type,
                                "price": float(item.price),
                                "total_cents": inc_tc,
                                "tm": tm,
                                "sb": sb,
                                "priority_tier": 1 if use_batch_occ else 2,
                                "occ_idx": occ_i,
                                "eligible": eligible,
                                "preferred_db_id": item.matched_db_id,
                            })
                    if bsig[0] == "EQUITY":
                        full_map, ambig_keys = _resolve_equity_matching(all_full_specs, step0_db_rows)
                        if ambig_keys:
                            _, eq_code, _, eq_dt = bsig
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"{eq_dt} {eq_code} 存在同日同额但持股基数无法唯一对应的存量分红/红利税记录，"
                                    f"已拒绝导入以防重复入账，请先人工核对历史流水"
                                ),
                            )
                    else:
                        full_map = _solve_optimal_db_matching(all_full_specs, step0_db_rows)
                    full_matched_by_bsig[bsig] = (full_map, all_full_specs)

                def _record_sb_backfill(matched_id: int, ttype: str, ts_code: str, inc_sb: Optional[int], item_idx: Optional[int] = None):
                    if not has_chk_sb or ttype not in ("DIVIDEND", "DIVIDEND_TAX") or inc_sb is None or int(inc_sb) <= 0:
                        return
                    dr = db_row_by_id.get(matched_id)
                    if dr is None:
                        return
                    db_eff_sb, db_sb_conf = _db_row_effective_sb(dr)
                    if db_sb_conf:
                        return
                    # 仅当存量列值非正/为空，且有效基数为空或与 inc_sb 一致（备注已标明同基数）时落库
                    cur_col_sb = dr[3]
                    if (cur_col_sb is None or int(cur_col_sb or 0) <= 0) and (db_eff_sb is None or db_eff_sb == int(inc_sb)):
                        pending_sb_backfills[matched_id] = (int(inc_sb), ts_code.strip().upper())
                        if item_idx is not None:
                            backfill_id_by_item_idx[item_idx] = matched_id

                backfill_id_by_item_idx: dict[int, int] = {}
                backfilled_db_ids: set[int] = set()

                # 1) 优先校验并锁定带有明确 matched_db_id 的预览排除项（严格绑定预览阶段实际命中的库内记录）
                for ex, bsig, tm, sb in bound_excluded:
                    cand_ids = _matching_db_ids(bsig, float(ex.price), _item_total_cents(ex), tm, ex.trans_type, sb)
                    target_id = int(ex.matched_db_id)
                    if target_id not in cand_ids or target_id in consumed_db_ids:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"预览已失效：曾判定为重复的 {ex.ts_code}（{ex.date}"
                                f"{(' ' + tm) if tm else ''}，记录 #{target_id}）在库内已变更或删除，请重新识别预览后再提交"
                            ),
                        )
                    consumed_db_ids.add(target_id)
                    _record_sb_backfill(target_id, ex.trans_type, ex.ts_code, sb)

                # 2) 按 base_sig 合并求解精确最小费用最大流二分图匹配（与 parse_screenshot 共用同一匹配引擎）：
                #    权益流水按结算金额+基数匹配并阻断与存量未知基数（NULL/0）的歧义冲突；交易流水按价格容差+时刻匹配。
                def _summarize_equity_assignment(assign_pairs: list[tuple[Optional[int], int]]) -> tuple[int, dict[int, int]]:
                    """统计 (同有效基数配对数, 未知存量基数补写映射 {db_id: sb}) 供核对预览绑定是否漂移。"""
                    same_sb_cnt = 0
                    bf_map: dict[int, int] = {}
                    for inc_sb_v, did in assign_pairs:
                        dr = db_row_by_id.get(did)
                        if dr is None:
                            continue
                        db_eff_sb, _ = _db_row_effective_sb(dr)
                        if inc_sb_v is not None and int(inc_sb_v) > 0:
                            if db_eff_sb is not None and int(db_eff_sb) == int(inc_sb_v):
                                same_sb_cnt += 1
                            elif db_eff_sb is None:
                                bf_map[did] = int(inc_sb_v)
                    return same_sb_cnt, bf_map

                for bsig in all_bsigs:
                    avail_db_rows = [r for r in db_rows_by_base.get(bsig, []) if r[0] not in consumed_db_ids]
                    left_specs = []
                    bsig_bound_ex = [(bi, e) for bi, e in enumerate(bound_excluded) if e[1] == bsig]
                    bsig_unbound_ex = [(ei, e) for ei, e in enumerate(unbound_excluded) if e[1] == bsig]
                    for ei, (ex, _, tm, sb) in bsig_unbound_ex:
                        left_specs.append({
                            "key": ("ex", ei),
                            "ttype": ex.trans_type,
                            "price": float(ex.price),
                            "total_cents": _item_total_cents(ex),
                            "tm": tm,
                            "sb": sb,
                            "priority_tier": 0,
                            "occ_idx": int(ex.batch_occurrence_index) if ex.batch_occurrence_index is not None else 0,
                            "eligible": True,
                        })
                    bsig_items = [
                        m for m in item_meta
                        if m[1].trans_type not in ("DEPOSIT", "WITHDRAW", "FEE")
                        and m[3] == bsig
                        and not session_replayed_mask[m[0]]
                    ]
                    for idx, item, sig, _, tm, use_batch_occ, sb, rkey, cur_sh in bsig_items:
                        inc_tc = _item_total_cents(item)
                        occ_i = int(item.batch_occurrence_index) if use_batch_occ else 0
                        eligible = (
                            occ_i < _effective_occ_cands(bsig, item, inc_tc, tm, sb, cur_sh, rkey, occ_i)
                        ) if use_batch_occ else True
                        left_specs.append({
                            "key": ("item", idx),
                            "ttype": item.trans_type,
                            "price": float(item.price),
                            "total_cents": inc_tc,
                            "tm": tm,
                            "sb": sb,
                            "priority_tier": 1 if use_batch_occ else 2,
                            "occ_idx": occ_i,
                            "eligible": eligible,
                            "preferred_db_id": item.matched_db_id,
                        })
                    if bsig[0] == "EQUITY":
                        matched_map, ambig_keys = _resolve_equity_matching(left_specs, avail_db_rows)
                        if ambig_keys:
                            _, eq_code, _, eq_dt = bsig
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"{eq_dt} {eq_code} 存在同日同额但持股基数无法唯一对应的存量分红/红利税记录，"
                                    f"已拒绝导入以防重复入账，请先人工核对历史流水"
                                ),
                            )
                    else:
                        matched_map = _solve_optimal_db_matching(left_specs, avail_db_rows)

                    # 核对旧预览 bound_excluded 绑定是否与写锁内全组最优分配一致：
                    # 若用户修正了 OCR 金额/基数（如 11.00 -> 10.00）导致重新分配可以多匹配或改变基数补写归属，
                    # 立即返回 409 要求重新预览，绝不沿用过期绑定重复入账！
                    if bsig_bound_ex and bsig in full_matched_by_bsig:
                        full_map, full_specs = full_matched_by_bsig[bsig]
                        constrained_cnt = len(bsig_bound_ex) + len(matched_map)
                        stale_binding = constrained_cnt < len(full_map)
                        if not stale_binding and bsig[0] == "EQUITY":
                            spec_sb_by_key = {sp["key"]: sp.get("sb") for sp in full_specs}
                            full_pairs = [(spec_sb_by_key.get(k), did) for k, did in full_map.items()]
                            left_sb_by_key = {sp["key"]: sp.get("sb") for sp in left_specs}
                            constrained_pairs = [
                                (sb, int(ex.matched_db_id)) for _, (ex, _, _, sb) in bsig_bound_ex
                            ] + [
                                (left_sb_by_key.get(k), did) for k, did in matched_map.items()
                            ]
                            full_same_sb, full_bf = _summarize_equity_assignment(full_pairs)
                            con_same_sb, con_bf = _summarize_equity_assignment(constrained_pairs)
                            if con_same_sb < full_same_sb or con_bf != full_bf:
                                stale_binding = True
                        elif not stale_binding:
                            def _score_non_equity(pairs: list[tuple[float, str, int]]) -> tuple[int, int]:
                                exact_p = 0
                                t_score = 0
                                for p_val, tm_val, did in pairs:
                                    dr = db_row_by_id.get(int(did))
                                    if dr is not None and abs(float(dr[1]) - float(p_val)) < 1e-9:
                                        exact_p += 1
                                    rmk_v = str(dr[2] or "") if dr is not None else ""
                                    has_t = bool(re.search(r"\b\d{2}:\d{2}\b", rmk_v))
                                    if tm_val and tm_val in rmk_v:
                                        t_score += 4
                                    elif not tm_val and not has_t:
                                        t_score += 2
                                    elif tm_val and not has_t:
                                        t_score += 1
                                return exact_p, t_score

                            full_spec_by_key = {sp["key"]: sp for sp in full_specs}
                            full_ne_pairs = [
                                (float(full_spec_by_key[k]["price"]), str(full_spec_by_key[k].get("tm") or ""), int(did))
                                for k, did in full_map.items()
                                if k in full_spec_by_key
                            ]
                            left_spec_by_key = {sp["key"]: sp for sp in left_specs}
                            con_ne_pairs = [
                                (float(ex.price), str(ex_tm or ""), int(ex.matched_db_id))
                                for _, (ex, _, ex_tm, _) in bsig_bound_ex
                                if ex.matched_db_id is not None
                            ] + [
                                (float(left_spec_by_key[k]["price"]), str(left_spec_by_key[k].get("tm") or ""), int(did))
                                for k, did in matched_map.items()
                                if k in left_spec_by_key
                            ]
                            if _score_non_equity(con_ne_pairs) < _score_non_equity(full_ne_pairs):
                                stale_binding = True
                        if stale_binding:
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    "预览已失效：修正同日记录金额或基数后与原预览已判重记录的绑定关系发生冲突，"
                                    "为防重复入账已拒绝提交，请重新识别预览后再提交"
                                ),
                            )

                    for ei, (ex, _, tm, sb) in bsig_unbound_ex:
                        hit_ex_id = matched_map.get(("ex", ei))
                        if hit_ex_id is None:
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"预览已失效：曾判定为重复的 {ex.ts_code}（{ex.date}"
                                    f"{(' ' + tm) if tm else ''}）在库内已不存在，请重新识别预览后再提交"
                                ),
                            )
                        _record_sb_backfill(hit_ex_id, ex.trans_type, ex.ts_code, sb)
                    # 先为未修改行分配 occ_idx，再为改价行分配，保持与原先完全一致的幂等键号段分配
                    unmod_unmatched = []
                    edited_unmatched = []
                    for m in bsig_items:
                        idx, item, sig, _, tm, use_batch_occ, sb, _, _ = m
                        hit_item_id = matched_map.get(("item", idx))
                        # 携带原 matched_db_id 的待补基数权益行（含前端从 duplicate 转入 pending_basis）：
                        # 必须在写锁内严格命中原存量记录 ID，若该记录已被删除/修改或发生归属漂移则 409 回滚！
                        if bsig[0] == "EQUITY" and item.matched_db_id is not None:
                            expected_tid = int(item.matched_db_id)
                            if (
                                expected_tid not in db_row_by_id
                                or expected_tid in consumed_db_ids
                                or hit_item_id != expected_tid
                            ):
                                raise HTTPException(
                                    status_code=409,
                                    detail=(
                                        f"预览已失效：待补持股基数的 {item.ts_code}（{item.date}，"
                                        f"记录 #{expected_tid}）在库内已变更或归属冲突，请重新识别预览后再提交"
                                    ),
                                )
                        if hit_item_id is not None:
                            skip_mask[idx] = True
                            matched_id_by_idx[idx] = hit_item_id
                            _record_sb_backfill(hit_item_id, item.trans_type, item.ts_code, sb, item_idx=idx)
                        elif use_batch_occ:
                            unmod_unmatched.append(m)
                        else:
                            edited_unmatched.append(m)
                    for idx, item, sig, _, _, _, _, _, _ in sorted(unmod_unmatched, key=lambda m: (int(m[1].batch_occurrence_index), m[0])):
                        used_set = used_occ_by_sig.setdefault(sig, set())
                        alloc_occ = int(item.batch_occurrence_index)
                        while alloc_occ in used_set:
                            alloc_occ += 1
                        used_set.add(alloc_occ)
                        assigned_occ[idx] = alloc_occ
                    for idx, item, sig, _, tm, _, sb, _, _ in edited_unmatched:
                        used_set = used_occ_by_sig.setdefault(sig, set())
                        alloc_occ = len(_matching_db_ids(bsig, float(item.price), _item_total_cents(item), tm, item.trans_type, sb))
                        while alloc_occ in used_set:
                            alloc_occ += 1
                        used_set.add(alloc_occ)
                        assigned_occ[idx] = alloc_occ

                # 3) 对唯一核验命中的未知基数（NULL / <=0）存量分红/红利税行：
                #    在同一写事务内先捕获改前可验证基线，再持久化 share_basis 并重放归属（严格校验现金不变）！
                if pending_sb_backfills:
                    arch_cols_bf = _ss_table_columns(c_tx, "archived_holdings")
                    man_cond_bf = " AND COALESCE(is_manual, 0) != 1" if "is_manual" in arch_cols_bf else ""
                    replay_bf_codes: set[str] = set()
                    for _, (_, bf_code) in pending_sb_backfills.items():
                        has_arch_bf = c_tx.execute(
                            f"SELECT 1 FROM archived_holdings WHERE account_id = ? AND ts_code = ?{man_cond_bf} LIMIT 1",
                            (account_id, bf_code),
                        ).fetchone() is not None
                        if has_arch_bf:
                            replay_bf_codes.add(bf_code)
                        else:
                            hist_bf = _fetch_stock_txns(c_tx, account_id, bf_code, include_unbooked=False)
                            if _replay_stock_cycles(hist_bf, ts_code=bf_code)["has_closed_cycle"]:
                                replay_bf_codes.add(bf_code)

                    bf_downstream_pairs: list = []
                    bf_baselines: dict[str, tuple[int, float]] = {}
                    bf_active_deltas: dict[str, float] = {}
                    pre_bf_cash_cents = None
                    if replay_bf_codes:
                        row_cash_pre = c_tx.execute(
                            "SELECT COALESCE(cash_balance, 0) FROM accounts WHERE id = ?",
                            (account_id,),
                        ).fetchone()
                        pre_bf_cash_cents = _ss_to_cents(row_cash_pre[0] if row_cash_pre else 0.0)
                        eq_codes_bf, bf_downstream_pairs = _collect_merger_dependency_chain(
                            c_tx, account_id, set(), sorted(replay_bf_codes)
                        )
                        for acode in eq_codes_bf:
                            bq, bc, acd, be = _capture_equity_replay_baseline(
                                c_tx, account_id, acode, allow_active_delta=(not bool(bf_downstream_pairs))
                            )
                            if be is not None:
                                raise HTTPException(
                                    status_code=409,
                                    detail=f"该股票{be}，补写持股基数后无法自动按新归属重算持仓与归档，已回滚，请先手工核对",
                                )
                            bf_baselines[acode] = (int(bq), float(bc))
                            bf_active_deltas[acode] = float(acd)

                    actually_updated_codes: set[str] = set()
                    for matched_id, (new_sb, bf_code) in pending_sb_backfills.items():
                        c_tx.execute(
                            "UPDATE transactions SET share_basis = ? WHERE id = ? AND (share_basis IS NULL OR share_basis <= 0)",
                            (new_sb, matched_id),
                        )
                        if c_tx.rowcount > 0:
                            actually_updated_codes.add(bf_code)
                            backfilled_db_ids.add(matched_id)

                    if actually_updated_codes and bf_baselines:
                        if bf_downstream_pairs:
                            _recompute_downstream_merger_pairs(c_tx, account_id, bf_downstream_pairs, bf_baselines)
                        for acode, (bq, bc) in bf_baselines.items():
                            pb_row = c_tx.execute(
                                "SELECT buy_pb FROM holdings WHERE account_id = ? AND ts_code = ?",
                                (account_id, acode),
                            ).fetchone()
                            fallback_pb = pb_row["buy_pb"] if pb_row and pb_row["buy_pb"] is not None else 0.0
                            _rebuild_single_stock_holdings(
                                conn, account_id, acode,
                                fallback_buy_pb=fallback_pb,
                                base_qty=bq, base_cost=bc,
                                active_cost_delta=bf_active_deltas.get(acode, 0.0),
                            )
                        row_cash_post = c_tx.execute(
                            "SELECT COALESCE(cash_balance, 0) FROM accounts WHERE id = ?",
                            (account_id,),
                        ).fetchone()
                        post_bf_cash_cents = _ss_to_cents(row_cash_post[0] if row_cash_post else 0.0)
                        if pre_bf_cash_cents is not None and post_bf_cash_cents != pre_bf_cash_cents:
                            raise HTTPException(
                                status_code=409,
                                detail="补写持股基数并重放归属后现金余额发生漂移，已整批回滚，请手工核对",
                            )

                # 3b) 对银证转账（DEPOSIT / WITHDRAW）在写锁内执行二次查重与配额消耗（与 transactions ID 空间隔离）
                pending_cf_items = [
                    m for m in item_meta
                    if m[1].trans_type in ("DEPOSIT", "WITHDRAW", "FEE") and not session_replayed_mask[m[0]]
                ]
                replayed_cf_items = [
                    m for m in item_meta
                    if m[1].trans_type in ("DEPOSIT", "WITHDRAW", "FEE")
                    and session_replayed_mask[m[0]]
                    and m[1].matched_db_id is not None
                    and int(m[1].matched_db_id) not in all_session_done_cf_ids
                ]
                if pending_cf_items:
                    cf_avail_by_key: dict[tuple[str, str, int], list[int]] = {}
                    cf_pairs_needed = {(m[1].date, m[1].trans_type) for m in pending_cf_items}
                    cf_pairs_needed.update((m[1].date, m[1].trans_type) for m in replayed_cf_items)
                    for ex, _, _, _, _, ex_rkey in raw_excluded:
                        if ex.trans_type in ("DEPOSIT", "WITHDRAW", "FEE"):
                            if ex_rkey and ex_rkey in current_tx_rkeys:
                                continue
                            not_replayed = not (ex_rkey and ex_rkey in prev_done_by_rkey)
                            has_orig_db_id = ex.matched_db_id is not None and int(ex.matched_db_id) not in all_session_done_cf_ids
                            if not_replayed or has_orig_db_id:
                                cf_pairs_needed.add((ex.date, ex.trans_type))
                    for cf_dt, cf_tt in cf_pairs_needed:
                        c_tx.execute(
                            "SELECT id, amount FROM capital_flows "
                            "WHERE account_id = ? AND flow_type = ? AND date = ? ORDER BY id ASC",
                            (account_id, cf_tt, cf_dt),
                        )
                        for cf_r in c_tx.fetchall():
                            cf_cid = int(cf_r[0])
                            if cf_cid in all_session_done_cf_ids:
                                continue
                            cf_cents = _ss_to_cents(cf_r[1])
                            cf_avail_by_key.setdefault((cf_dt, cf_tt, cf_cents), []).append(cf_cid)

                    def _consume_bound_cf_id(dt_v: str, tt_v: str, price_v: float, bound_id: int, label: str) -> int:
                        cands = cf_avail_by_key.get((dt_v, tt_v, _ss_to_cents(round(float(price_v), 2))))
                        if not cands or bound_id not in cands:
                            raise HTTPException(
                                status_code=409,
                                detail=(
                                    f"预览已失效：曾匹配的资金流水记录 #{bound_id}（{dt_v} {label} ¥{round(float(price_v), 2):.2f}）"
                                    "在库内已删除、变更或存在重复争用，请重新识别预览后再提交"
                                ),
                            )
                        cands.remove(bound_id)
                        return bound_id

                    def _pop_unbound_cf_hit(dt_v: str, tt_v: str, price_v: float) -> Optional[int]:
                        cands = cf_avail_by_key.get((dt_v, tt_v, _ss_to_cents(round(float(price_v), 2))))
                        if not cands:
                            return None
                        return cands.pop(0)

                    # Pass 3b-1: 严格校验并独占消费所有携带预览绑定 matched_db_id 的项，绝不静默回退到另一条记录
                    for _, item, _, _, _, _, _, _, _ in replayed_cf_items:
                        _consume_bound_cf_id(item.date, item.trans_type, item.price, int(item.matched_db_id), item.name)

                    for ex, _, _, _, ex_cur_sh, ex_rkey in raw_excluded:
                        if ex.trans_type not in ("DEPOSIT", "WITHDRAW", "FEE"):
                            continue
                        if ex_rkey and ex_rkey in current_tx_rkeys:
                            continue
                        if ex_rkey and ex_rkey in prev_done_by_rkey:
                            if ex.matched_db_id is not None and int(ex.matched_db_id) not in all_session_done_cf_ids:
                                _consume_bound_cf_id(ex.date, ex.trans_type, ex.price, int(ex.matched_db_id), ex.name)
                        else:
                            if ex.batch_sig_hash and ex.batch_sig_hash != ex_cur_sh:
                                raise HTTPException(
                                    status_code=409,
                                    detail="预览校验摘要不匹配，请重新识别预览后再提交",
                                )
                            if ex.matched_db_id is not None:
                                _consume_bound_cf_id(ex.date, ex.trans_type, ex.price, int(ex.matched_db_id), ex.name)

                    for idx, item, _, _, _, _, _, _, _ in pending_cf_items:
                        if item.matched_db_id is not None:
                            bound_hit = _consume_bound_cf_id(
                                item.date, item.trans_type, item.price, int(item.matched_db_id), item.name
                            )
                            if not item.allow_duplicate:
                                skip_mask[idx] = True
                                matched_id_by_idx[idx] = bound_hit

                    # Pass 3b-2: 无 matched_db_id 绑定的排除重复项消费独立配额（缺失则 409 防失效漂移）
                    for ex, _, _, _, _, ex_rkey in raw_excluded:
                        if ex.trans_type not in ("DEPOSIT", "WITHDRAW", "FEE"):
                            continue
                        if ex_rkey and ex_rkey in current_tx_rkeys:
                            continue
                        if not (ex_rkey and ex_rkey in prev_done_by_rkey) and ex.matched_db_id is None:
                            hit = _pop_unbound_cf_hit(ex.date, ex.trans_type, ex.price)
                            if hit is None:
                                raise HTTPException(
                                    status_code=409,
                                    detail="预览已失效：曾判定为重复的资金流水在库内已不存在或发生变更，请重新识别预览后再提交",
                                )

                    # Pass 3b-3: 仅无 matched_db_id 且未 confirm allow_duplicate 的待提交项参与剩余库内配额查重跳过
                    for idx, item, _, _, _, _, _, _, _ in pending_cf_items:
                        if item.allow_duplicate or item.matched_db_id is not None:
                            continue
                        hit_cf_id = _pop_unbound_cf_hit(item.date, item.trans_type, item.price)
                        if hit_cf_id is not None:
                            skip_mask[idx] = True
                            matched_id_by_idx[idx] = hit_cf_id

                # 4) 按原始请求顺序在同一写事务内逐条使用 SAVEPOINT 执行落库（失败仅回滚单条，不破坏其余已成功条目与基数补写）
                from web.backend.api.import_flow import (
                    _assert_no_snapshot_overlap_for_import,
                    _compute_account_baselines,
                )
                from web.backend.utils import LedgerConflictError
                prog_ts = sh_now().strftime("%Y-%m-%d %H:%M:%S")
                for idx, item, sig, _, _, _, sb, rkey, cur_sh in item_meta:
                    orig_prev_sh = (item.batch_sig_hash or cur_sh).strip()
                    if item.trans_type in ("DEPOSIT", "WITHDRAW", "FEE"):
                        if skip_mask[idx]:
                            hit_mid = matched_id_by_idx.get(idx)
                            if preview_nonce and rkey and not session_replayed_mask[idx]:
                                c_tx.execute(
                                    "INSERT OR REPLACE INTO screenshot_import_progress "
                                    "(account_id, preview_id, row_key, transaction_id, status, item_sig, preview_sig, created_at) "
                                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                    (account_id, preview_nonce, rkey, hit_mid, "duplicate_skipped_cf", cur_sh, orig_prev_sh, prog_ts),
                                )
                            skip_cf_entry = {
                                "ts_code": "",
                                "name": item.name,
                                "status": "duplicate_skipped",
                                "entry_kind": "capital_flow",
                            }
                            if hit_mid is not None:
                                skip_cf_entry["matched_db_id"] = hit_mid
                            results.append(skip_cf_entry)
                            continue
                        sp_name = f"sp_ss_item_{idx}"
                        c_tx.execute(f"SAVEPOINT {sp_name}")
                        try:
                            import math as _ss_math
                            from web.backend.utils import is_iso_date as _ss_is_iso_date
                            from web.backend.time_utils import sh_timestamp_str as _ss_ts_str
                            from web.backend.api.accounts_db import _apply_capital_flow_cash

                            if not c_tx.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
                                raise HTTPException(status_code=404, detail="Account not found")
                            cf_amt = round(float(item.price), 2)
                            if not _ss_math.isfinite(cf_amt) or cf_amt <= 0:
                                raise HTTPException(status_code=400, detail="资金流水金额必须是大于 0 的有限数值")
                            if not _ss_is_iso_date(item.date):
                                raise HTTPException(status_code=400, detail="日期格式必须为补零的 YYYY-MM-DD")
                            cf_remarks = (
                                f"截图导入 {item.time} {item.name}".strip()
                                if item.time
                                else f"截图导入 {item.name}".strip()
                            )
                            c_tx.execute(
                                "INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, reserve_cash_delta, created_at) "
                                "VALUES (?, ?, ?, ?, ?, 0.0, ?)",
                                (account_id, item.trans_type, cf_amt, item.date, cf_remarks, _ss_ts_str()),
                            )
                            flow_id = c_tx.lastrowid
                            _apply_capital_flow_cash(c_tx, account_id, item.trans_type, cf_amt)
                            if preview_nonce and rkey:
                                c_tx.execute(
                                    "INSERT OR REPLACE INTO screenshot_import_progress "
                                    "(account_id, preview_id, row_key, transaction_id, status, item_sig, preview_sig, created_at) "
                                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                    (account_id, preview_nonce, rkey, flow_id, "created_cf", cur_sh, orig_prev_sh, prog_ts),
                                )
                            c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                            results.append({
                                "ts_code": "",
                                "name": item.name,
                                "status": "created",
                                "id": flow_id,
                                "entry_kind": "capital_flow",
                            })
                        except HTTPException as e:
                            c_tx.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                            results.append({
                                "ts_code": "",
                                "name": item.name,
                                "status": "error",
                                "status_code": e.status_code,
                                "message": e.detail,
                                "entry_kind": "capital_flow",
                            })
                        except Exception as e:
                            c_tx.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                            results.append({
                                "ts_code": "",
                                "name": item.name,
                                "status": "error",
                                "status_code": 500,
                                "message": str(e),
                                "entry_kind": "capital_flow",
                            })
                        continue
                    if skip_mask[idx]:
                        hit_mid = matched_id_by_idx.get(idx)
                        if preview_nonce and rkey and not session_replayed_mask[idx]:
                            c_tx.execute(
                                "INSERT OR REPLACE INTO screenshot_import_progress "
                                "(account_id, preview_id, row_key, transaction_id, status, item_sig, preview_sig, created_at) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (account_id, preview_nonce, rkey, hit_mid, "duplicate_skipped", cur_sh, orig_prev_sh, prog_ts),
                            )
                        skip_entry = {
                            "ts_code": item.ts_code,
                            "name": item.name,
                            "status": "duplicate_skipped",
                        }
                        if hit_mid is not None:
                            skip_entry["matched_db_id"] = hit_mid
                        bf_mid = backfill_id_by_item_idx.get(idx)
                        if bf_mid is not None and bf_mid in backfilled_db_ids:
                            skip_entry["basis_backfilled"] = True
                        results.append(skip_entry)
                        continue
                    occ_idx = int(assigned_occ[idx])

                    if preview_nonce:
                        # 绑定单次预览会话的幂等键（ssp-*）：同一预览重发严格幂等（即使旧交易已被删除也不复活）；
                        # 带 row_index 时纳入稳定行号，避免同批某行改价/改量后与另一行碰撞；
                        # 删除交易后重新预览获得新 preview_id，可正常确认补录。
                        row_salt = f"row:{int(item.row_index)}|" if item.row_index is not None else ""
                        idem_key = "ssp-" + _ss_hashlib.sha256(
                            f"{preview_nonce}|{row_salt}{'|'.join(map(str, sig))}|{occ_idx}".encode("utf-8")
                        ).hexdigest()[:32]
                    else:
                        idem_key = "ss-" + _ss_hashlib.sha256(
                            f"{'|'.join(map(str, sig))}|{occ_idx}".encode("utf-8")
                        ).hexdigest()[:32]

                    remarks = f"截图导入 {item.time}".strip() if item.time else "截图导入"
                    sp_name = f"sp_ss_item_{idx}"
                    c_tx.execute(f"SAVEPOINT {sp_name}")
                    try:
                        trans = TransactionCreate(
                            ts_code=item.ts_code,
                            name=item.name,
                            trans_type=item.trans_type,
                            price=item.price,
                            amount=item.amount,
                            date=item.date,
                            fee=0.0,
                            stamp_tax=0.0,
                            remarks=remarks,
                            client_request_id=idem_key,
                            share_basis=sb,
                            fee_source=("estimated" if item.trans_type in ("BUY", "SELL") else "confirmed"),
                        )
                        # 共用 CSV 快照边界校验（单点 fail-closed 409，阻止快照边界内或边界未知的导入落库）
                        try:
                            ss_item_baselines, _, _ = _compute_account_baselines(
                                c_tx, account_id, target_codes={item.ts_code}
                            )
                            _assert_no_snapshot_overlap_for_import(
                                item.ts_code,
                                item.date,
                                item.trans_type,
                                ss_item_baselines.get(item.ts_code),
                            )
                        except LedgerConflictError as lce:
                            raise HTTPException(status_code=409, detail=str(lce))
                        resp = _create_transaction_in_conn(conn, account_id, trans)
                        if isinstance(resp, dict) and resp.get("idempotent_replay"):
                            c_tx.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                            c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                            replay_id = resp.get("id")
                            if preview_nonce and rkey:
                                c_tx.execute(
                                    "INSERT OR REPLACE INTO screenshot_import_progress "
                                    "(account_id, preview_id, row_key, transaction_id, status, item_sig, preview_sig, created_at) "
                                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                    (account_id, preview_nonce, rkey, replay_id, "duplicate_skipped", cur_sh, orig_prev_sh, prog_ts),
                                )
                            skip_rep = {
                                "ts_code": item.ts_code,
                                "name": item.name,
                                "status": "duplicate_skipped",
                            }
                            if replay_id is not None:
                                skip_rep["matched_db_id"] = replay_id
                            results.append(skip_rep)
                            continue
                        trans_id = resp.get("id") if isinstance(resp, dict) else None
                        item_warning = resp.get("warning") if isinstance(resp, dict) else None

                        # ── Auto-add BUY/SELL to t_trading_items (on SAME conn inside SAME savepoint) ──
                        if item.trans_type in ("BUY", "SELL"):
                            from web.backend.api.t_trading import is_excluded_from_t_trading, _find_ipo_sell_tx_ids
                            if is_excluded_from_t_trading(item.ts_code, item.name, remarks):
                                row_id = None
                            else:
                                trade_side = item.trans_type
                                if trans_id is not None:
                                    row_id = trans_id
                                else:
                                    c_tx.execute(
                                        "SELECT id FROM transactions "
                                        "WHERE account_id = ? AND ts_code = ? AND trans_type = ? "
                                        "  AND date = ? AND price = ? AND remarks = ? "
                                        "ORDER BY id DESC LIMIT 1",
                                        (account_id, item.ts_code, trade_side, item.date, item.price, remarks),
                                    )
                                    row = c_tx.fetchone()
                                    row_id = row["id"] if row else None
                                if row_id is not None:
                                    is_ipo_sell = (
                                        trade_side == "SELL"
                                        and int(row_id) in _find_ipo_sell_tx_ids(
                                            conn, account_id, [{"id": row_id, "ts_code": item.ts_code}]
                                        )
                                    )
                                    if not is_ipo_sell:
                                        c_tx.execute(
                                            "INSERT INTO t_trading_items "
                                            "  (account_id, transaction_id, ts_code, name, "
                                            "   buy_price, buy_quantity, buy_date, trade_side) "
                                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                                            "ON CONFLICT(account_id, transaction_id, trade_side) DO UPDATE "
                                            "  SET removed_at = NULL "
                                            "  WHERE t_trading_items.removed_at IS NOT NULL",
                                            (account_id, row_id, item.ts_code, item.name,
                                             abs(item.price), abs(item.amount), item.date, trade_side),
                                        )
                                else:
                                    logger.warning(
                                        f"t_trading_items: could not find transaction for "
                                        f"{item.ts_code} date={item.date} price={item.price} remarks={remarks!r}"
                                    )

                        if preview_nonce and rkey:
                            c_tx.execute(
                                "INSERT OR REPLACE INTO screenshot_import_progress "
                                "(account_id, preview_id, row_key, transaction_id, status, item_sig, preview_sig, created_at) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (account_id, preview_nonce, rkey, trans_id, "created", cur_sh, orig_prev_sh, prog_ts),
                            )

                        c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                        res_entry = {"ts_code": item.ts_code, "name": item.name, "status": "created"}
                        if trans_id is not None:
                            res_entry["id"] = trans_id
                        if item_warning:
                            res_entry["warning"] = item_warning
                        results.append(res_entry)

                    except HTTPException as e:
                        c_tx.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                        logger.error(f"HTTPException creating transaction {item.ts_code}: {e.detail}")
                        results.append({
                            "ts_code": item.ts_code,
                            "name": item.name,
                            "status": "error",
                            "status_code": e.status_code,
                            "message": e.detail,
                        })
                    except Exception as e:
                        c_tx.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        c_tx.execute(f"RELEASE SAVEPOINT {sp_name}")
                        logger.error(f"Error creating transaction {item.ts_code}: {e}", exc_info=True)
                        results.append({
                            "ts_code": item.ts_code,
                            "name": item.name,
                            "status": "error",
                            "status_code": 500,
                            "message": str(e),
                        })

                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    created = sum(1 for r in results if r["status"] == "created")
    skipped = sum(1 for r in results if r["status"] == "duplicate_skipped")
    errors = sum(1 for r in results if r["status"] == "error")
    basis_backfilled = len(backfilled_db_ids)

    # 若整批全部因账本冲突（409）失败且无任何成功/跳过/补写项，直接以 HTTP 409 返回明确原因（与直接录入统一）
    if errors > 0 and created == 0 and skipped == 0 and basis_backfilled == 0:
        err_items = [r for r in results if r["status"] == "error"]
        if all(int(r.get("status_code") or 0) == 409 for r in err_items):
            raise HTTPException(
                status_code=409,
                detail="；".join(str(r.get("message") or "账本冲突") for r in err_items),
            )

    return {
        "status": "partial" if errors > 0 else "success",
        "results": results,
        "summary": {
            "created": created,
            "duplicate_skipped": skipped,
            "basis_backfilled": basis_backfilled,
            "errors": errors,
        },
    }
