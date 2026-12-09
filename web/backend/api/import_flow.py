# -*- coding: utf-8 -*-
"""
交易流水导入 API — 按券商提供不同解析器

支持券商：
  - 民生证券：Sheet1，第2行为表头，第3行起为数据
  - 平安证券：第1行为表头，第2行起为数据
"""
import io
import logging
import math
from contextlib import contextmanager
from datetime import datetime
from typing import List, Dict, Any, Tuple, Optional

from fastapi import APIRouter, UploadFile, File, HTTPException
from fastapi.params import Form

import openpyxl

from web.backend.database import get_db
from web.backend.time_utils import sh_timestamp_str
from web.backend.upload_security import MAX_GENERIC_UPLOAD_BYTES, read_limited_upload

logger = logging.getLogger(__name__)
router = APIRouter()


# ──────────────────────────────────────────
# 通用工具
# ──────────────────────────────────────────

def _to_float(val) -> float:
    try:
        v = float(val or 0)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _infer_ts_code(code: str) -> str:
    """将 6 位 A 股 / 5 位港股代码推断为带交易所后缀的 ts_code"""
    if not code:
        return ""
    code = str(code).strip().split(".")[0]  # 去掉可能存在的后缀
    if not (code.isascii() and code.isdigit()):
        return ""
    # 港股为 5 位纯数字（如 00700、83690；含 8xxxx.HK 人民币柜台）
    if len(code) == 5:
        return f"{code}.HK"
    if len(code) != 6:
        return ""
    # 北交所 92xxxx 代码段
    if code.startswith("92"):
        return f"{code}.BJ"
    # 老三板 / 退市板块 400xxx 代码段
    if code.startswith("400"):
        return f"{code}.NQ"
    if code.startswith(("60", "68", "11", "50",
                         "70", "71", "72", "73", "78")):  # 沪市正股/债/可转债认购
        return f"{code}.SH"
    if code.startswith(("00", "30", "12", "15",
                         "37", "08")):  # 深市正股/债/可转债认购
        return f"{code}.SZ"
    return f"{code}.SH"


def _parse_date(raw) -> str:
    """解析日期为 YYYY-MM-DD 格式。
    兼容多种来源：
      1. openpyxl / xlrd 读出的 datetime/date 对象
      2. YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD（支持单一位月/日，以及末尾附带时间）
      3. YYYYMMDD 纯数字字符串（如 "20240115"）
    """
    from datetime import date as date_type
    if isinstance(raw, datetime):
        return raw.strftime("%Y-%m-%d")
    if isinstance(raw, date_type):
        return raw.strftime("%Y-%m-%d")
    s = str(raw).strip()
    if not s:
        raise ValueError("空日期")
    if "T" in s or " " in s:
        s = s.split("T")[0].split()[0].strip()
    if "-" in s:
        return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
    if "/" in s:
        return datetime.strptime(s, "%Y/%m/%d").strftime("%Y-%m-%d")
    if "." in s:
        parts = s.split(".")
        if len(parts) == 3:
            return datetime.strptime(s, "%Y.%m.%d").strftime("%Y-%m-%d")
        if len(parts) == 2 and parts[1] == "0":
            s = parts[0]
    if not (len(s) == 8 and s.isdigit()):
        raise ValueError(f"无法解析日期: {raw}")
    return datetime.strptime(s, "%Y%m%d").strftime("%Y-%m-%d")


# ──────────────────────────────────────────
# 可转债认购辅助函数
# ──────────────────────────────────────────

def _is_bond_subscription_name(name: str) -> bool:
    """判断证券名称是否为可转债认购期（发债/配债，尚未上市的认购代码）"""
    return "发债" in name or "配债" in name


def _bond_name_parts(name: str) -> Tuple[str, str, bool]:
    """拆解债券名称为 (发行人根部, 期次后缀, 是否认购简称)，保留期次以免不同期债券碰撞。

    示例：
      兴业发债/配债 -> ('兴业', '', True)
      兴业转债      -> ('兴业', '', False)
      兴业转债01    -> ('兴业', '01', False)
      柳工转2       -> ('柳工', '2', False)
    """
    import re
    s = (name or "").strip()
    if s in ("新代码", "申购款", "新股"):
        return "", "", False
    for sfx in ("发债", "配债"):
        if s.endswith(sfx):
            return s[:-len(sfx)], "", True
    m = re.match(r'^(.+?)转债(\w+)$', s)
    if m:
        return m.group(1), m.group(2), False
    m = re.match(r'^(.+?)转债$', s)
    if m:
        return m.group(1), "", False
    m = re.match(r'^(.+?)转(\d+)$', s)
    if m:
        return m.group(1), m.group(2), False
    return s, "", False


def _bond_name_root(name: str) -> str:
    """提取债券名称身份标识（保留期次后缀），用于区分同发行人不同期转债。

    示例：
      兴业发债/配债 → 兴业
      兴业转债     → 兴业
      兴业转债01   → 兴业#01
      兴业转债02   → 兴业#02
      柳工转2      → 柳工#2
      占位名称（新代码/申购款）返回空串，避免误触发名称冲突。
    """
    issuer, issue, _ = _bond_name_parts(name)
    if not issuer:
        return ""
    return f"{issuer}#{issue}" if issue else issuer


from web.backend.utils import is_formal_bond_code as _is_formal_bond_code
from web.backend.utils import is_non_security_cash_code


def _normalize_bond_subscription_codes(
    transactions: List[Dict],
    warnings_out: List[str],
    skipped_out: Optional[List[Dict]] = None,
) -> None:
    """将可转债认购记录（remarks='配债认购'）中的认购临时代码替换为正式交易代码。

    策略：
      1. 扫描 transactions 中所有正式转债代码，建立 精确根部 与 发行人唯一候选 映射
      2. 扫描 remarks='配债认购' 的记录，优先精确根部匹配；若认购名未带期次且发行人仅有唯一正式转债时归并
      3. 归并成功 → 买入记录挂到正式代码下
      4. 归并失败 → 从 transactions 中移除（避免幽灵持仓），记入 skipped_out 供 CSV 导出

    注意：不使用市场后缀做 key。原因：认购期临时代码（072xxx/073xxx/078xxx）
    经 _infer_ts_code 推断为 .SH，但对应正式转债可能是 .SZ（如 128xxx 前缀）。
    两者 market 不一致时，用 (root, market) 做 key 会导致匹配失败。

    Args:
        transactions:  当前解析的交易记录列表（in-place 修改）
        warnings_out:  追加人类可读 warning 字符串
        skipped_out:   若非 None，追加结构化跳过记录 dict（用于 CSV 导出）
    """
    # 建立正式转债代码映射：exact root -> (ts_code, name)，issuer -> distinct targets
    formal_map: Dict[str, Tuple[str, str]] = {}
    issuer_formal_map: Dict[str, Dict[str, str]] = {}
    for tx in transactions:
        if not _is_formal_bond_code(tx["ts_code"]):
            continue
        root = _bond_name_root(tx["name"])
        if root and root not in formal_map:
            formal_map[root] = (tx["ts_code"], tx["name"])
        issuer, _, _ = _bond_name_parts(tx["name"])
        if issuer:
            issuer_formal_map.setdefault(issuer, {})[tx["ts_code"]] = tx["name"]

        # 替换认购记录的代码；无期次认购简称先校验发行人名下唯一候选（多期并存时拒绝强行归并）；归并失败的加入移除列表
    to_remove = []
    for tx in transactions:
        if tx["remarks"] != "配债认购":
            continue
        root = _bond_name_root(tx["name"])
        issuer, issue, is_sub = _bond_name_parts(tx["name"])
        if is_sub and not issue and issuer:
            cands = issuer_formal_map.get(issuer, {})
            if len(cands) == 1:
                only_code, only_name = next(iter(cands.items()))
                matched = (only_code, only_name)
            else:
                matched = None
        else:
            matched = formal_map.get(root)
        if matched is not None:
            tx["ts_code"], tx["name"] = matched
        else:
            to_remove.append(tx)
            warnings_out.append(
                f"⚠️ 可转债认购记录已跳过（无法归并）：{tx['name']}（{tx['ts_code']}）"
                f" 认购日期 {tx.get('date','')}，数量 {tx.get('amount','')}，"
                f"请在正式转债代码下手动补录买入记录。"
            )
            if skipped_out is not None:
                # 构建完整导出行：先放解析字段，再展开原始行（_raw），最后加说明
                entry: Dict[str, Any] = {
                    "日期":     tx.get("date", ""),
                    "认购代码": tx.get("ts_code", ""),
                    "认购名称": tx.get("name", ""),
                    "数量":     tx.get("amount", ""),
                    "认购金额": tx.get("total_amt", ""),
                    "业务标志": tx.get("_biz_type", ""),
                }
                # 展开原始行（华林 CSV parser 存的完整行）
                raw = tx.get("_raw", {})
                for k, v in (raw.items() if isinstance(raw, dict) else []):
                    col = str(k).strip()
                    if col and col not in entry:  # 不覆盖已有字段
                        entry[col] = v
                entry["说明"] = "无法归并到正式转债代码，请手动在正式代码下补录买入"
                skipped_out.append(entry)


    # 移除无法归并的认购记录，避免创建临时代码幽灵持仓
    for tx in to_remove:
        transactions.remove(tx)

    # ── 步骤 5：移除归并后的重复"到账"记录 ──────────────────────────────────
    # 可转债认购链路：
    #   认购缴款(BUY) → [已归并] → 配售股份/股份上市/配股入账(RIGHTS/BUY) ← 重复！
    # 这些"到账"记录在不同券商 remarks 里叫不同名字，但有共同特征：
    #   - 业务类型属于"通知/到账"，不代表实际资金流动的买入
    #   - 出现在同一正式转债代码下，且该代码已经有归并过来的 BUY
    # 判断依据：remarks 是否是已知的"到账通知"业务标志
    _ARRIVAL_REMARKS = {
        "配股入账", "配股入帐",   # 华林/民生 配售股份到账
        "配股到账", "配股到帐",   # 平安 客户端配债到账
        "股份上市",               # 平安 转债上市到账
        "新股入账", "新股入帐",   # 部分券商新债上市入账
        "国债新股上市和配股到账", # 民生 可转债上市
        "配售股份",               # 到账通知（无资金流动）
    }
    # 收集已成功归并的正式代码（归并后 remarks 仍为 "配债认购"）
    merged_formal_codes = {
        tx["ts_code"]
        for tx in transactions
        if tx["remarks"] == "配债认购" and _is_formal_bond_code(tx["ts_code"])
    }
    if merged_formal_codes:
        arrival_to_remove = [
            tx for tx in transactions
            if tx.get("ts_code") in merged_formal_codes
            and tx.get("trans_type") in ("RIGHTS", "BUY")
            and tx["remarks"] in _ARRIVAL_REMARKS
        ]
        for tx in arrival_to_remove:
            transactions.remove(tx)
            warnings_out.append(
                f"ℹ️ 已移除可转债重复到账记录：{tx['name']}（{tx['ts_code']}）"
                f" {tx.get('date','')} {tx.get('remarks','')} qty={tx.get('amount','')}"
            )




# ──────────────────────────────────────────
# 民生证券解析器
# ──────────────────────────────────────────

# (系统交易类型, 是否为特殊来源需在remarks标注)
MINSHENG_TYPE_MAP = {
    # 买入
    "证券买入":         ("BUY",      False),
    "新股入帐":         ("BUY",      True),
    "新股入账":         ("BUY",      True),
    "中签股份下账":     ("BUY",      True),
    "市值申购中签":     ("BUY",      True),
    "申购中签":         ("BUY",      True),
    "权证上账":         ("BUY",      True),
    "转托管入":         ("XFER_IN",  True),
    "指定入帐":         ("XFER_IN",  True),   # 从其他账户转入持仓，同转托管入
    # 配股 → RIGHTS（与持仓分析配股操作一致）
    "配股入帐":         ("RIGHTS",   True),
    "配股入账":         ("RIGHTS",   True),
    "配股缴款":         ("RIGHTS",   True),
    "配售股份":         ("RIGHTS",   True),
    "配售缴款":         ("RIGHTS",   True),
    # 卖出
    "证券卖出":         ("SELL",     False),
    "托管转出":         ("SELL",     True),
    "股份转出":         ("MERGE_OUT", True),   # 吸收合并/摘牌转出（无现金）
    # 分红（现金）
    "红利入账":         ("DIVIDEND",     False),
    "股息入账":         ("DIVIDEND",     False),
    "债券兑息":         ("DIVIDEND",     False),
    "债券兑息兑付扣税": ("DIVIDEND",     False),
    # 送股（股票股利）→ 增加股数，不消耗现金，等同拆股
    "红股入账":         ("SPLIT",        True),
    # 股息税补扣（记录在对应股票名下）
    "股息红利差异扣税": ("DIVIDEND_TAX", False),
    # 银证转账
    "银行转证券":       ("DEPOSIT",  False),
    "银行转取":         ("WITHDRAW", False),  # 资金从账户转出
    "证券转银行":       ("WITHDRAW", False),
    "OTC资金划出":      ("WITHDRAW", False),
    # 利息 → 资金流入
    "利息归本":         ("DEPOSIT",  False),
}

MINSHENG_IGNORE = {
    "指定交易", "证券清理", "新股申购", "新股申购确认缴款",
    "申购还款", "申购配号", "市值申购中签扣款", "市值申购中签扣款回冲",
    "配股权证", "交收资金冻结", "交收资金冻结取消",
    "转账冻结取消", "转账取预冻结",
    "融券回购", "融券购回", "质押回购拆出", "拆出质押购回",
}


def parse_minsheng(content: bytes) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if len(rows) < 3:
        raise ValueError("文件行数不足，请确认是民生证券流水文件")

    header = rows[1]
    expected = ["资金账号", "客户名称", "股东账号", "日期", "业务摘要"]
    if not all(str(h or "").strip().startswith(e) for h, e in zip(header, expected)):
        raise ValueError(f"表头不匹配，当前表头: {header[:5]}")

    transactions, capital_flows, warnings, skipped = [], [], [], []

    for row_idx, row in enumerate(rows[2:], start=3):
        if not row or not row[3]:
            continue
        try:
            date_str = _parse_date(row[3])
        except Exception:
            warnings.append(f"第{row_idx}行日期格式异常: {row[3]}")
            continue

        biz_type = str(row[4] or "").strip()
        if biz_type in MINSHENG_IGNORE:
            continue
        if biz_type not in MINSHENG_TYPE_MAP:
            warnings.append(f"第{row_idx}行未知业务类型: [{biz_type}]，已跳过")
            continue

        sys_type, is_special = MINSHENG_TYPE_MAP[biz_type]
        ts_code = _infer_ts_code(str(row[6] or ""))
        name = str(row[7] or "").strip()
        quantity  = _to_float(row[8])
        price     = _to_float(row[9])
        total_amt = _to_float(row[10])
        fund_chg  = _to_float(row[11])
        if sys_type == "SELL" and fund_chg == 0 and abs(total_amt) > 0:
            sys_type = "MERGE_OUT"  # 资金发生金额=0：股权置换转出，非真实卖出
        commission= _to_float(row[14])
        stamp_tax = _to_float(row[15])
        xfer_fee  = _to_float(row[16])
        other_fee = _to_float(row[17]) if len(row) > 17 else 0.0
        fee = commission + xfer_fee + other_fee
        remarks = biz_type if is_special else None

        if sys_type in ("BUY", "SELL", "RIGHTS", "SPLIT", "MERGE_OUT"):
            if not ts_code or quantity == 0:
                continue
            # 可转债认购归并：任何业务下只要名称含"发债"/"配债"，统一走归并逻辑
            if _is_bond_subscription_name(name):
                if sys_type == "RIGHTS":
                    if fund_chg < 0:
                        calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
                        transactions.append({
                            "ts_code": ts_code, "name": name,
                            "trans_type": "BUY",
                            "price": calc_price,
                            "amount": int(abs(quantity)),
                            "total_amt": abs(total_amt),
                            "fee": fee, "stamp_tax": stamp_tax,
                            "date": date_str, "remarks": "配债认购",
                            "_biz_type": biz_type,
                        })
                else:  # BUY 分支（如 配股缴款 被映射为 BUY 特殊）
                    calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
                    transactions.append({
                        "ts_code": ts_code, "name": name,
                        "trans_type": "BUY",
                        "price": calc_price,
                        "amount": int(abs(quantity)),
                        "total_amt": abs(total_amt),
                        "fee": fee, "stamp_tax": stamp_tax,
                        "date": date_str, "remarks": "配债认购",
                        "_biz_type": biz_type,
                    })
                continue
            calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
            tx_amount = int(quantity) if sys_type == "SPLIT" else int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": sys_type,
                "price": calc_price,
                "amount": tx_amount,
                "total_amt": abs(total_amt),
                "fee": fee, "stamp_tax": stamp_tax,
                "date": date_str, "remarks": remarks,
            })

        elif sys_type == "XFER_IN":
            # 转托管入：股票从其他券商迁入。
            # 使用不可编辑的 1-对-1 pair_tag 绑定 BUY 与 DEPOSIT，防一删多或改备注脱钩
            if not ts_code or quantity == 0:
                continue
            import hashlib as _hashlib
            calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
            deposit_amt = round(abs(total_amt) if abs(total_amt) > 0 else abs(fund_chg), 2)
            deposit_cents = round(deposit_amt * 100)
            xfer_seq = sum(
                1 for t in transactions
                if t.get("pair_tag")
                and t["date"] == date_str
                and t["ts_code"] == ts_code
                and abs(int(t["amount"])) == int(abs(quantity))
                and round(float(t["total_amt"]) * 100) == deposit_cents
            )
            pair_tag = "xfer-" + _hashlib.sha1(
                f"ms|{date_str}|{ts_code}|{int(abs(quantity))}|{deposit_amt:.2f}|{xfer_seq}".encode("utf-8")
            ).hexdigest()[:12]
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "BUY",
                "price": calc_price,
                "amount": int(abs(quantity)),
                "total_amt": deposit_amt,
                "fee": fee, "stamp_tax": stamp_tax,
                "date": date_str, "remarks": biz_type,
                "pair_tag": pair_tag,
            })
            if deposit_amt > 0:
                capital_flows.append({
                    "flow_type": "DEPOSIT", "amount": deposit_amt,
                    "date": date_str, "remarks": f"转托管入({name})",
                    "pair_tag": pair_tag,
                })

        elif sys_type == "DIVIDEND":
            if not ts_code:
                continue
            div_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
            div_qty = int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "DIVIDEND",
                "price": price, "amount": div_qty,
                "total_amt": div_amount,
                "fee": 0.0, "stamp_tax": 0.0,
                "date": date_str, "remarks": biz_type,
                "share_basis": div_qty if div_qty > 0 else None,
            })

        elif sys_type == "DIVIDEND_TAX":
            if not ts_code:
                continue
            tax_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
            if tax_amount == 0:
                continue
            tax_sb = int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "DIVIDEND_TAX",
                "price": 0.0, "amount": 0,
                "total_amt": tax_amount,
                "fee": 0.0, "stamp_tax": 0.0,
                "date": date_str, "remarks": biz_type,
                "share_basis": tax_sb if tax_sb > 0 else None,
            })

        elif sys_type in ("DEPOSIT", "WITHDRAW"):
            amt = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
            if amt == 0:
                continue
            capital_flows.append({
                "flow_type": sys_type, "amount": amt,
                "date": date_str, "remarks": biz_type,
            })

    _normalize_bond_subscription_codes(transactions, warnings, skipped)
    return transactions, capital_flows, warnings, skipped


# ──────────────────────────────────────────
# 民生证券 CSV 解析器
# ──────────────────────────────────────────
# CSV 格式与 Excel 格式相比：
#   - 无"客户名称"列，列数少1
#   - 首行即表头，第2行起为数据
#   - 用 DictReader 按列名访问，更稳定
#
# 列名（16列）：
#   资金账号, 股东账号, 日期, 业务摘要, 币种,
#   证券代码, 证券名称, 成交数量, 成交价格, 成交金额,
#   资金发生金额, 交易后账户\n证券余额, 佣金, 印花税, 过户费, 其他税费

def parse_minsheng_csv(content: bytes) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析民生证券 CSV 格式流水（utf-8-sig 编码，首行表头）"""
    import csv as csv_module

    for encoding in ("utf-8-sig", "gbk", "gb2312"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("无法识别文件编码，请确认是民生证券导出的 CSV 文件")

    reader = csv_module.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV 文件为空或无表头")

    # 归一化列名（去掉换行符/空格）
    def _col(row: dict, name: str) -> str:
        for k, v in row.items():
            if k and k.strip().replace("\n", "").replace("\r", "") == name:
                return str(v or "").strip()
        return ""

    transactions, capital_flows, warnings, skipped = [], [], [], []

    for row_idx, row in enumerate(reader, start=2):
        date_raw = _col(row, "日期")
        if not date_raw:
            continue
        try:
            date_str = _parse_date(date_raw)
        except Exception:
            warnings.append(f"第{row_idx}行日期格式异常: {date_raw}")
            continue

        biz_type = _col(row, "业务摘要")
        if biz_type in MINSHENG_IGNORE:
            continue
        if biz_type not in MINSHENG_TYPE_MAP:
            warnings.append(f"第{row_idx}行未知业务类型: [{biz_type}]，已跳过")
            continue

        sys_type, is_special = MINSHENG_TYPE_MAP[biz_type]
        ts_code   = _infer_ts_code(_col(row, "证券代码"))
        name      = _col(row, "证券名称")
        quantity  = _to_float(_col(row, "成交数量"))
        price     = _to_float(_col(row, "成交价格"))
        total_amt = _to_float(_col(row, "成交金额"))
        fund_chg  = _to_float(_col(row, "资金发生金额"))
        if sys_type == "SELL" and fund_chg == 0 and abs(total_amt) > 0:
            sys_type = "MERGE_OUT"  # 资金发生金额=0：股权置换转出，非真实卖出
        commission= _to_float(_col(row, "佣金"))
        stamp_tax = _to_float(_col(row, "印花税"))
        xfer_fee  = _to_float(_col(row, "过户费"))
        other_fee = _to_float(_col(row, "其他税费"))
        fee       = commission + xfer_fee + other_fee
        remarks   = biz_type if is_special else None

        if sys_type in ("BUY", "SELL", "RIGHTS", "SPLIT", "MERGE_OUT"):
            if not ts_code or quantity == 0:
                continue
            if _is_bond_subscription_name(name):
                if sys_type == "RIGHTS":
                    if fund_chg < 0:
                        calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
                        transactions.append({
                            "ts_code": ts_code, "name": name,
                            "trans_type": "BUY",
                            "price": calc_price,
                            "amount": int(abs(quantity)),
                            "total_amt": abs(total_amt),
                            "fee": fee, "stamp_tax": stamp_tax,
                            "date": date_str, "remarks": "配债认购",
                            "_biz_type": biz_type,
                        })
                else:
                    calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
                    transactions.append({
                        "ts_code": ts_code, "name": name,
                        "trans_type": "BUY",
                        "price": calc_price,
                        "amount": int(abs(quantity)),
                        "total_amt": abs(total_amt),
                        "fee": fee, "stamp_tax": stamp_tax,
                        "date": date_str, "remarks": "配债认购",
                        "_biz_type": biz_type,
                    })
                continue
            calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
            tx_amount = int(quantity) if sys_type == "SPLIT" else int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": sys_type,
                "price": calc_price,
                "amount": tx_amount,
                "total_amt": abs(total_amt),
                "fee": fee, "stamp_tax": stamp_tax,
                "date": date_str, "remarks": remarks,
            })

        elif sys_type == "XFER_IN":
            # 转托管入：股票从其他券商迁入。
            # 使用不可编辑的 1-对-1 pair_tag 绑定 BUY 与 DEPOSIT，防一删多或改备注脱钩
            if not ts_code or quantity == 0:
                continue
            import hashlib as _hashlib
            calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
            deposit_amt = round(abs(total_amt) if abs(total_amt) > 0 else abs(fund_chg), 2)
            deposit_cents = round(deposit_amt * 100)
            xfer_seq = sum(
                1 for t in transactions
                if t.get("pair_tag")
                and t["date"] == date_str
                and t["ts_code"] == ts_code
                and abs(int(t["amount"])) == int(abs(quantity))
                and round(float(t["total_amt"]) * 100) == deposit_cents
            )
            pair_tag = "xfer-" + _hashlib.sha1(
                f"ms|{date_str}|{ts_code}|{int(abs(quantity))}|{deposit_amt:.2f}|{xfer_seq}".encode("utf-8")
            ).hexdigest()[:12]
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "BUY",
                "price": calc_price,
                "amount": int(abs(quantity)),
                "total_amt": deposit_amt,
                "fee": fee, "stamp_tax": stamp_tax,
                "date": date_str, "remarks": biz_type,
                "pair_tag": pair_tag,
            })
            if deposit_amt > 0:
                capital_flows.append({
                    "flow_type": "DEPOSIT", "amount": deposit_amt,
                    "date": date_str, "remarks": f"转托管入({name})",
                    "pair_tag": pair_tag,
                })

        elif sys_type == "DIVIDEND":
            if not ts_code:
                continue
            div_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
            div_qty = int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "DIVIDEND",
                "price": price, "amount": div_qty,
                "total_amt": div_amount,
                "fee": 0.0, "stamp_tax": 0.0,
                "date": date_str, "remarks": biz_type,
                "share_basis": div_qty if div_qty > 0 else None,
            })

        elif sys_type == "DIVIDEND_TAX":
            if not ts_code:
                continue
            tax_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
            if tax_amount == 0:
                continue
            tax_sb = int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "DIVIDEND_TAX",
                "price": 0.0, "amount": 0,
                "total_amt": tax_amount,
                "fee": 0.0, "stamp_tax": 0.0,
                "date": date_str, "remarks": biz_type,
                "share_basis": tax_sb if tax_sb > 0 else None,
            })

        elif sys_type in ("DEPOSIT", "WITHDRAW"):
            amt = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
            if amt == 0:
                continue
            capital_flows.append({
                "flow_type": sys_type, "amount": amt,
                "date": date_str, "remarks": biz_type,
            })

    _normalize_bond_subscription_codes(transactions, warnings, skipped)
    return transactions, capital_flows, warnings, skipped


# ──────────────────────────────────────────
# 平安证券解析器
# ──────────────────────────────────────────

PINGAN_TYPE_MAP = {
    # 买入
    "买入":                       ("BUY",      False),
    "证券买入清算":               ("BUY",      False),
    "基金申购清算":               ("BUY",      True),
    # 新股/新债（按买入记录）
    "新股上市":                   ("BUY",      True),
    "新股登记":                   ("BUY",      True),
    "国债新股上市和配股到账":     ("BUY",      True),
    "股份上市":                   ("BUY",      True),
    "股份登记（权益、新股）":     ("BUY",      True),
    "新债上市":                   ("BUY",      True),
    "普通转托管入":               ("XFER_IN",  True),
    "转托管转入":                 ("XFER_IN",  True),
    # 配股 → RIGHTS
    "配股缴款":                   ("RIGHTS",   True),
    "配股（债）到帐":             ("RIGHTS",   True),
    "配股到帐":                   ("RIGHTS",   True),
    "配股到账":                   ("RIGHTS",   True),
    # 卖出
    "卖出":                       ("SELL",     False),
    "证券卖出清算":               ("SELL",     False),
    "普通转托管出":               ("SELL",     True),
    "转托管转出":                 ("SELL",     True),
    "清算过户转出":               ("SELL",     True),
    # 分红（现金）
    "红利发放":                   ("DIVIDEND",     False),
    "红利入账":                   ("DIVIDEND",     False),
    "股息派发":                   ("DIVIDEND",     False),
    "股息入账":                   ("DIVIDEND",     False),
    "债券兑息":                   ("DIVIDEND",     False),
    # 送股（股票股利）→ 增加股数，不消耗现金
    "红股":                       ("SPLIT",        True),
    "红股派发":                   ("SPLIT",        True),
    "红股入账":                   ("SPLIT",        True),
    "红股派息":                   ("SPLIT",        True),
    # 股息税补扣（记录在对应股票名下）
    "上海市场股息红利个人所得税扣款": ("DIVIDEND_TAX", False),
    "深圳市场股息红利个人所得税扣款": ("DIVIDEND_TAX", False),
    "红利税差异化扣除":           ("DIVIDEND_TAX", False),
    "股息红利差异扣税":           ("DIVIDEND_TAX", False),
    "红利税扣收":                 ("DIVIDEND_TAX", False),
    # 银证转账
    "银证转入":                   ("DEPOSIT",  False),
    "银行转证券":                 ("DEPOSIT",  False),
    "银证转出":                   ("WITHDRAW", False),
    "证券转银行":                 ("WITHDRAW", False),
    # 吸收合并/退市（股票置换为另一只，无现金）
    "摘牌":                       ("MERGE_OUT", True),
    "摘牌/注销":                  ("MERGE_OUT", True),
    "摘牌/注销/退出结算系统":         ("MERGE_OUT", True),
    # 利息 → 资金流入
    "利息归本":                   ("DEPOSIT",  False),
}

PINGAN_IGNORE = {
    "其它上账",               # 新股入账重复通知，跳过避免重复记录
    "批量客户利息归本",
    "回购融券清算", "融券购回清算",
    "债券质押式融券回购", "债券质押式融券购回",
    "通用回购逆回购", "通用回购购回(逆)", "通用回购购回（逆）",
    "质押式回购", "质押式购回",
    "债券逆回购", "债券逆回购购回",
    "LOF申购", "基金申购", "基金赎回",
    "新股申购", "申购还款",
    "市值认购资金扣收",
    "退出结算系统",
    "现金产品快速取现客户方",
    "资产账户币种开户",
    "带资金补登",
    "配股权证到帐",
    "配股（债）权证到帐",  # 配股权证，非实际配股
}

_PINGAN_PC_REQUIRED_COLS = ("发生日期", "业务名称", "证券代码", "证券名称", "成交数量", "成交金额", "发生金额")
_PINGAN_REPO_BUY_TYPES = {"通用回购逆回购", "质押式回购", "债券逆回购"}
_PINGAN_REPO_RETURN_TYPES = {"通用回购购回(逆)", "通用回购购回（逆）", "质押式购回", "债券逆回购购回"}


def _normalize_repo_code(raw_code: Any) -> str:
    """归一化国债逆回购证券代码（1318xx -> .SZ, 204xxx -> .SH）。"""
    raw_code = _unwrap_excel_text(raw_code)
    if raw_code is None:
        return ""
    if isinstance(raw_code, float) and raw_code.is_integer():
        code_str = str(int(raw_code))
    else:
        code_str = str(raw_code).strip().split(".")[0]
    if not (code_str.isascii() and code_str.isdigit()):
        return ""
    if code_str.startswith("1318"):
        return f"{code_str.zfill(6)}.SZ"
    if code_str.startswith("204"):
        return f"{code_str.zfill(6)}.SH"
    return _infer_pingan_pc_ts_code(code_str)


def _normalize_repo_trade_no(raw_no: Any, fallback_key: str) -> str:
    """归一化逆回购成交编号，剥离前导零确保 .xls 与 .xlsx 一致。"""
    raw_no = _unwrap_excel_text(raw_no)
    if raw_no is None:
        return fallback_key
    if isinstance(raw_no, float) and raw_no.is_integer():
        s = str(int(raw_no))
    else:
        s = str(raw_no).strip()
    if not s:
        return fallback_key
    if s.isascii() and s.isdigit():
        return s.lstrip("0") or "0"
    return s


def _unwrap_excel_text(val: Any) -> Any:
    """剥离平安客户端导出文本/表格中的 Excel 防丢前导零公式壳（如 ="000823"）及外围双引号。"""
    if not isinstance(val, str):
        return val
    s = val.strip()
    if len(s) >= 3 and s.startswith('="') and s.endswith('"'):
        return s[2:-1].replace('""', '"').strip()
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        return s[1:-1].replace('""', '"').strip()
    return s


def _infer_pingan_pc_ts_code(raw_code: Any, currency: str = "", biz_type: str = "") -> str:
    """归一化平安证券电脑客户端（22列）证券代码，兼容 Excel 另存 .xlsx 丢失前导零及 ="..." 文本壳。"""
    raw_code = _unwrap_excel_text(raw_code)
    if raw_code is None:
        return ""
    if isinstance(raw_code, float) and raw_code.is_integer():
        code_str = str(int(raw_code))
    else:
        code_str = str(raw_code).strip().split(".")[0]
    if not (code_str.isascii() and code_str.isdigit()):
        return ""
    if len(code_str) in (5, 6):
        return _infer_ts_code(code_str)
    if 1 <= len(code_str) <= 4:
        ccy_upper = str(currency or "").upper()
        if "港" in ccy_upper or "HK" in ccy_upper or "港股" in str(biz_type or ""):
            return f"{code_str.zfill(5)}.HK"
        return _infer_ts_code(code_str.zfill(6))
    return ""


def _is_pingan_pc_header(header) -> bool:
    """判断首行表头是否匹配平安电脑客户端手工导出的 22 列交割单/流水表头。"""
    cols = {str(_unwrap_excel_text(h) or "").strip() for h in (header or [])}
    return all(req in cols for req in _PINGAN_PC_REQUIRED_COLS)


def _process_pingan_row(
    *,
    row_idx: int,
    date_raw: Any,
    biz_type: str,
    raw_code: Any,
    name: str,
    quantity: float,
    price: float,
    total_amt: float,
    fund_chg: float,
    fee: float,
    stamp_tax: float,
    transactions: List[Dict],
    capital_flows: List[Dict],
    warnings: List[str],
    currency: str = "",
    is_pc_format: bool = False,
) -> None:
    """处理单行平安流水记录（共用业务规则：App 对账单与电脑端 22 列）。"""
    try:
        date_str = _parse_date(date_raw)
    except Exception:
        warnings.append(f"第{row_idx}行日期格式异常: {date_raw}")
        return

    if biz_type in PINGAN_IGNORE:
        return
    if biz_type not in PINGAN_TYPE_MAP:
        warnings.append(f"第{row_idx}行未知业务类型: [{biz_type}]，已跳过")
        return

    sys_type, is_special = PINGAN_TYPE_MAP[biz_type]
    ts_code = (
        _infer_pingan_pc_ts_code(raw_code, currency=currency, biz_type=biz_type)
        if is_pc_format
        else _infer_ts_code(str(raw_code or ""))
    )
    remarks = biz_type if is_special else None

    if sys_type == "DIVIDEND" and not ts_code:
        raw_code_clean = str(_unwrap_excel_text(raw_code) or "").strip()
        if raw_code_clean and raw_code_clean.isascii() and raw_code_clean.isalnum():
            if abs(fund_chg) > 0 or abs(total_amt) > 0:
                ts_code = raw_code_clean.upper()

    if is_pc_format and sys_type in (
        "BUY", "SELL", "RIGHTS", "SPLIT", "MERGE_OUT",
        "XFER_IN", "DIVIDEND", "DIVIDEND_TAX",
    ) and not ts_code:
        warnings.append(f"第{row_idx}行证券代码无法识别: [{raw_code}] ({biz_type} {name})，已跳过")
        return

    # 平安电脑客户端中「红股派息」有现金发生额时为纯现金分红（沪市成交数量列填的是持股基数而非送股数）
    if is_pc_format and biz_type == "红股派息":
        if not ts_code:
            return
        div_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
        if div_amount > 0:
            div_qty = int(abs(quantity))
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "DIVIDEND",
                "price": 0.0, "amount": div_qty,
                "total_amt": round(div_amount, 2),
                "fee": 0.0, "stamp_tax": 0.0,
                "date": date_str, "remarks": biz_type,
                "share_basis": div_qty if div_qty > 0 else None,
            })
        elif quantity != 0:
            transactions.append({
                "ts_code": ts_code, "name": name,
                "trans_type": "SPLIT",
                "price": 0.0, "amount": int(quantity),
                "total_amt": 0.0,
                "fee": 0.0, "stamp_tax": 0.0,
                "date": date_str, "remarks": biz_type,
            })
        return

    if sys_type in ("BUY", "SELL", "RIGHTS", "SPLIT", "MERGE_OUT"):
        if not ts_code or quantity == 0:
            # 红股派息 quantity=0 的行是现金派息部分，应按 DIVIDEND 记录（旧版对账单）
            if sys_type == "SPLIT" and biz_type == "红股派息" and ts_code and quantity == 0:
                div_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
                if div_amount > 0:
                    transactions.append({
                        "ts_code": ts_code, "name": name,
                        "trans_type": "DIVIDEND",
                        "price": 0.0, "amount": 0,
                        "total_amt": div_amount,
                        "fee": 0.0, "stamp_tax": 0.0,
                        "date": date_str, "remarks": biz_type,
                    })
            return
        # 平安：负qty行为注销临时认购代码记录，跳过
        if quantity < 0 and sys_type == "BUY":
            return
        if _is_bond_subscription_name(name):
            if sys_type == "RIGHTS":
                if fund_chg < 0:
                    calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
                    transactions.append({
                        "ts_code": ts_code, "name": name,
                        "trans_type": "BUY",
                        "price": calc_price,
                        "amount": int(abs(quantity)),
                        "total_amt": abs(total_amt),
                        "fee": fee, "stamp_tax": stamp_tax,
                        "date": date_str, "remarks": "配债认购",
                        "_biz_type": biz_type,
                    })
            elif sys_type == "BUY":  # 仅按买入处理，SELL不误入
                calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
                transactions.append({
                    "ts_code": ts_code, "name": name,
                    "trans_type": "BUY",
                    "price": calc_price,
                    "amount": int(abs(quantity)),
                    "total_amt": abs(total_amt),
                    "fee": fee, "stamp_tax": stamp_tax,
                    "date": date_str, "remarks": "配债认购",
                    "_biz_type": biz_type,
                })
            return
        calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
        tx_amount = int(quantity) if sys_type == "SPLIT" else int(abs(quantity))
        tx_total_amt = abs(total_amt)
        if (
            biz_type == "基金申购清算"
            and fund_chg != 0
            and abs(abs(fund_chg) - tx_total_amt) < 0.02
            and (fee + stamp_tax) > 0
        ):
            tx_total_amt = max(0.0, round(abs(fund_chg) - fee - stamp_tax, 2))
        transactions.append({
            "ts_code": ts_code, "name": name,
            "trans_type": sys_type,
            "price": calc_price,
            "amount": tx_amount,
            "total_amt": tx_total_amt,
            "fee": fee, "stamp_tax": stamp_tax,
            "date": date_str, "remarks": remarks,
        })
        # 红股派息 quantity>0 时已记送股(SPLIT)，若同行含现金派息(fund_chg>0)，额外追加 DIVIDEND（旧版对账单）
        if sys_type == "SPLIT" and biz_type == "红股派息":
            div_amount = abs(fund_chg) if fund_chg != 0 else 0
            if div_amount > 0:
                transactions.append({
                    "ts_code": ts_code, "name": name,
                    "trans_type": "DIVIDEND",
                    "price": 0.0, "amount": 0,
                    "total_amt": div_amount,
                    "fee": 0.0, "stamp_tax": 0.0,
                    "date": date_str, "remarks": biz_type,
                })

    elif sys_type == "XFER_IN":
        # 转托管入：股票从其他券商迁入。
        # 使用不可编辑的 1-对-1 pair_tag 绑定 BUY 与 DEPOSIT，防一删多或改备注脱钩
        if not ts_code or quantity == 0:
            return
        import hashlib as _hashlib
        calc_price = price if price > 0 else (abs(total_amt) / abs(quantity) if quantity else 0)
        deposit_amt = round(abs(total_amt) if abs(total_amt) > 0 else abs(fund_chg), 2)
        deposit_cents = round(deposit_amt * 100)
        xfer_seq = sum(
            1 for t in transactions
            if t.get("pair_tag")
            and t["date"] == date_str
            and t["ts_code"] == ts_code
            and abs(int(t["amount"])) == int(abs(quantity))
            and round(float(t["total_amt"]) * 100) == deposit_cents
        )
        pair_tag = "xfer-" + _hashlib.sha1(
            f"pa|{date_str}|{ts_code}|{int(abs(quantity))}|{deposit_amt:.2f}|{xfer_seq}".encode("utf-8")
        ).hexdigest()[:12]
        transactions.append({
            "ts_code": ts_code, "name": name,
            "trans_type": "BUY",
            "price": calc_price,
            "amount": int(abs(quantity)),
            "total_amt": deposit_amt,
            "fee": fee, "stamp_tax": stamp_tax,
            "date": date_str, "remarks": biz_type,
            "pair_tag": pair_tag,
        })
        if deposit_amt > 0:
            capital_flows.append({
                "flow_type": "DEPOSIT", "amount": deposit_amt,
                "date": date_str, "remarks": f"转托管入({name})",
                "pair_tag": pair_tag,
            })

    elif sys_type == "DIVIDEND":
        if not ts_code:
            return
        div_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
        div_qty = int(abs(quantity))
        transactions.append({
            "ts_code": ts_code, "name": name,
            "trans_type": "DIVIDEND",
            "price": price, "amount": div_qty,
            "total_amt": div_amount,
            "fee": 0.0, "stamp_tax": 0.0,
            "date": date_str, "remarks": biz_type,
            "share_basis": div_qty if div_qty > 0 else None,
        })

    elif sys_type == "DIVIDEND_TAX":
        if not ts_code:
            return
        tax_amount = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
        if tax_amount == 0:
            return
        tax_sb = int(abs(quantity))
        transactions.append({
            "ts_code": ts_code, "name": name,
            "trans_type": "DIVIDEND_TAX",
            "price": 0.0, "amount": 0,
            "total_amt": tax_amount,
            "fee": 0.0, "stamp_tax": 0.0,
            "date": date_str, "remarks": biz_type,
            "share_basis": tax_sb if tax_sb > 0 else None,
        })

    elif sys_type in ("DEPOSIT", "WITHDRAW"):
        amt = abs(fund_chg) if fund_chg != 0 else abs(total_amt)
        if amt == 0:
            return
        capital_flows.append({
            "flow_type": sys_type, "amount": amt,
            "date": date_str, "remarks": biz_type,
        })


_IPO_ARRIVAL_REMARKS = {
    "新股登记",
    "新股入账",
    "新股入帐",
    "国债新股上市和配股到账",
    "股份上市",
    "新股上市",
    "新债上市",
    "配股到帐",
    "配股到账",
    "配股入账",
    "配股入帐",
}
_IPO_SUB_PREFIXES = ("730", "732", "780", "787")


def _parse_iso_date_safe(val: Any):
    from datetime import date as _dt_date
    if not val:
        return None
    try:
        return _dt_date.fromisoformat(str(val).strip())
    except Exception:
        return None


def _normalize_raw_code_digits(raw_code: Any) -> str:
    val = _unwrap_excel_text(raw_code)
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        s = str(int(val))
    else:
        s = str(val).strip().split(".")[0]
    return s if (s.isascii() and s.isdigit()) else ""


_BOND_SUB_PREFIXES = (
    "704", "713", "718", "733", "754", "764", "783", "070", "072", "080", "082", "370", "371", "380",
)


_SH_IPO_SUB_PREFIX_MAP = {
    "600": ("730", "700"),
    "601": ("780", "760"),
    "603": ("732", "703"),
    "605": ("707",),
    "688": ("787",),
    "689": ("789",),
}


def _stock_sub_code_matches(d_code: str, ts_code: str) -> bool:
    """按市场规则严格校验申购/配股代码与正式股票代码的对应关系（沪市映射 + 同码，深市仅同码）。"""
    if not d_code or not ts_code or "." not in ts_code:
        return False
    code6, mkt = ts_code.split(".", 1)
    if len(d_code) != 6 or len(code6) != 6:
        return False
    if d_code == code6:
        return True
    if mkt == "SH":
        expected_prefixes = _SH_IPO_SUB_PREFIX_MAP.get(code6[:3], ())
        return any(d_code == p + code6[3:] for p in expected_prefixes)
    return False


def _stock_name_root(name: str) -> str:
    import re as _re
    s = _re.sub(r"\s+", "", (name or "")).upper()
    if s in ("新代码", "申购款", "新股"):
        return ""
    s = _re.sub(r"^(?:\*?ST|N|C)", "", s)
    s = _re.sub(r"(?:申购|新股|配股|发债|配债|转债|可转债)$", "", s)
    s = _re.sub(r"[UW\-]+$", "", s)
    return s


# 经实盘交割单核验的新股/配股简称映射：(正式证券代码, 扣款名称根) -> 到账简称根
_VERIFIED_IPO_NAME_ALIASES: Dict[Tuple[str, str], str] = {
    ("600930.SH", "华新"): "华电新能",
    ("600219.SH", "南山"): "南山铝业",
    ("601096.SH", "宏盛"): "宏盛华源",
    ("603205.SH", "健尔"): "健尔康",
    ("688825.SH", "长鑫"): "长鑫科技",
    ("688806.SH", "泰诺"): "泰诺麦博",
    ("601668.SH", "中建"): "中国建筑",
    ("601618.SH", "中冶"): "中国中冶",
    ("601319.SH", "人保"): "中国人保",
    ("688016.SH", "心脉"): "心脉医疗",
    ("601077.SH", "渝农"): "渝农商行",
    ("603893.SH", "瑞芯"): "瑞芯微",
}


def _debit_edge_kind(tx: Dict, deb: Dict, tx_d, d_d) -> Optional[str]:
    """判定单笔扣款与单笔零成本到账的关联强度：'strong' / 'weak' / None（身份冲突或不相关）。"""
    if tx_d is None or d_d is None:
        return None
    gap = (tx_d - d_d).days
    if gap < 0 or gap > 45:
        return None
    ts_code = tx.get("ts_code") or ""
    tx_code6 = ts_code.split(".")[0]
    tx_name = tx.get("name") or ""
    tx_qty = int(abs(tx.get("amount") or 0))
    is_bond = _is_formal_bond_code(ts_code)
    d_code = deb.get("code") or ""
    d_name = deb.get("name") or ""
    d_qty = int(deb.get("qty") or 0)
    d_amt = float(deb.get("amt") or 0.0)
    if d_qty > 0 and d_qty != tx_qty:
        return None

    if is_bond:
        if d_code and d_code != tx_code6 and not d_code.startswith(_BOND_SUB_PREFIXES):
            return None
        iss_d, ver_d, sub_d = _bond_name_parts(d_name) if d_name else ("", "", False)
        iss_t, ver_t, _ = _bond_name_parts(tx_name) if tx_name else ("", "", False)
        if iss_d and iss_t:
            if iss_d != iss_t:
                return None
            if ver_d and ver_t and ver_d != ver_t:
                return None
            # 正式债券名不得跨期次或无期次混配（如 兴业转债01 vs 兴业转债02）
            if (not sub_d) and ver_d != ver_t:
                return None
        if d_code and d_code == tx_code6:
            return "strong"
        if iss_d and iss_t:
            if abs(d_amt - tx_qty * 100.0) < 0.01:
                return "weak"
            return None
        if abs(d_amt - tx_qty * 100.0) < 0.01:
            return "weak"
        return None

    # 正股/其他非转债：禁止转债扣款；名称存在明确冲突时一律拒绝（即使代码命中）
    if d_name and any(k in d_name for k in ("发债", "配债", "转债", "可转")):
        return None
    if d_name and tx_name:
        dr = _stock_name_root(d_name)
        tr = _stock_name_root(tx_name)
        if dr and tr and dr != tr and _VERIFIED_IPO_NAME_ALIASES.get((ts_code, dr)) != tr:
            return None
    if d_code:
        if _stock_sub_code_matches(d_code, ts_code):
            return "strong"
        return None
    if (
        tx_code6
        and tx_code6[0] in ("0", "3", "6")
        and tx_qty % 500 == 0
        and gap <= 25
        and abs(d_amt - 1000.0) >= 0.01
        and not d_name
        and abs(round(d_amt / tx_qty, 2) * tx_qty - d_amt) < 0.01
    ):
        return "weak"
    return None


def _unique_match_rounds(edges: Dict[int, set]) -> Tuple[List[Tuple[int, int]], set, set]:
    """按连通分量验证唯一完备匹配：仅当分量平衡（|T|==|D|）且度-1 消元完全清空时提交，歧义分量整体拒绝并标记阻塞。"""
    from collections import deque as _bfs_deque

    tx_edges = {i: set(js) for i, js in edges.items() if js}
    deb_edges: Dict[int, set] = {}
    for i, js in tx_edges.items():
        for j in js:
            deb_edges.setdefault(j, set()).add(i)

    visited_t: set = set()
    visited_d: set = set()
    pairs: List[Tuple[int, int]] = []
    blocked_t: set = set()
    blocked_d: set = set()

    for start_t in tx_edges:
        if start_t in visited_t:
            continue
        comp_t: set = set()
        comp_d: set = set()
        q = _bfs_deque([("T", start_t)])
        visited_t.add(start_t)
        comp_t.add(start_t)
        while q:
            side, nid = q.popleft()
            if side == "T":
                for nb in tx_edges[nid]:
                    if nb not in visited_d:
                        visited_d.add(nb)
                        comp_d.add(nb)
                        q.append(("D", nb))
            else:
                for nb in deb_edges[nid]:
                    if nb not in visited_t:
                        visited_t.add(nb)
                        comp_t.add(nb)
                        q.append(("T", nb))

        solved: List[Tuple[int, int]] = []
        solved_uniquely = False
        if len(comp_t) == len(comp_d):
            loc_t = {i: set(tx_edges[i]) for i in comp_t}
            loc_d = {j: set(deb_edges[j]) for j in comp_d}
            stranded = False
            while loc_t and loc_d:
                progressed = False
                for i in list(loc_t.keys()):
                    js = loc_t.get(i)
                    if js is None:
                        continue
                    if len(js) == 0:
                        stranded = True
                        break
                    if len(js) == 1:
                        j = next(iter(js))
                        solved.append((i, j))
                        loc_t.pop(i, None)
                        loc_d.pop(j, None)
                        for s in loc_d.values():
                            s.discard(i)
                        for s in loc_t.values():
                            s.discard(j)
                        progressed = True
                if stranded:
                    break
                for j in list(loc_d.keys()):
                    is_ = loc_d.get(j)
                    if is_ is None:
                        continue
                    if len(is_) == 0:
                        stranded = True
                        break
                    if len(is_) == 1:
                        i = next(iter(is_))
                        solved.append((i, j))
                        loc_d.pop(j, None)
                        loc_t.pop(i, None)
                        for s in loc_d.values():
                            s.discard(i)
                        for s in loc_t.values():
                            s.discard(j)
                        progressed = True
                if stranded or not progressed:
                    break
            solved_uniquely = (not stranded) and (not loc_t) and (not loc_d)

        if solved_uniquely:
            pairs.extend(solved)
        else:
            blocked_t.update(comp_t)
            blocked_d.update(comp_d)
    return pairs, blocked_t, blocked_d


def _match_ipo_debits(txs: List[Dict], debits: List[Dict]) -> List[Tuple[int, int]]:
    """全局两阶段匹配：先强身份（歧义分量节点阻塞），再在无强身份竞争的剩余项上做连通分量唯一弱匹配。"""
    tx_dates = [_parse_iso_date_safe(t.get("date")) for t in txs]
    d_dates = [_parse_iso_date_safe(d.get("date")) for d in debits]
    kinds: Dict[Tuple[int, int], str] = {}
    for i, tx in enumerate(txs):
        for j, deb in enumerate(debits):
            k = _debit_edge_kind(tx, deb, tx_dates[i], d_dates[j])
            if k:
                kinds[(i, j)] = k
    result: List[Tuple[int, int]] = []
    used_t: set = set()
    used_d: set = set()
    blocked_t: set = set()
    blocked_d: set = set()
    for stage in ("strong", "weak"):
        edges: Dict[int, set] = {}
        for (i, j), k in kinds.items():
            if k == stage and i not in used_t and j not in used_d and i not in blocked_t and j not in blocked_d:
                edges.setdefault(i, set()).add(j)
        stage_pairs, st_bt, st_bd = _unique_match_rounds(edges)
        for i, j in stage_pairs:
            result.append((i, j))
            used_t.add(i)
            used_d.add(j)
        blocked_t.update(st_bt)
        blocked_d.update(st_bd)
    return result


def _is_stock_candidate_debit(deb: Dict) -> bool:
    """判定认购扣款是否可能对应 A 股新股：优先按代码/名称/数量识别，仅在全空无特征时排除 1000 元转债默值。"""
    name = deb.get("name") or ""
    code = (deb.get("code") or "").strip()
    qty = int(abs(deb.get("qty") or 0))
    if any(k in name for k in ("发债", "配债", "转债", "可转")):
        return False
    if code:
        if code.startswith(_BOND_SUB_PREFIXES) or _is_formal_bond_code(code):
            return False
        return True
    if qty >= 100:
        return True
    if 0 < qty <= 50:
        return False
    return abs(float(deb.get("amt") or 0.0) - 1000.0) >= 0.01


# 经交易所公告核实的 A 股吸收合并映射：旧代码 -> (新代码, 换股比例, 容差)
KNOWN_ABSORBED_MERGERS = {
    "600837.SH": ("601211.SH", 0.62, 0.02),    # 2025-03 海通证券 -> 国泰君安
    "601989.SH": ("600150.SH", 0.1339, 0.01),  # 2025-09 中国重工 -> 中国船舶
}
_KNOWN_MERGER_TARGETS = {v[0] for v in KNOWN_ABSORBED_MERGERS.values()}
# 经交易所公告核实的 A 股退市摘牌证券（华林交割单将退市摘牌记为「股份转出」且剩余数量归零）
KNOWN_DELISTED_SECURITIES = {
    "600978.SH",  # 2021-03 *ST宜生（宜华生活）退市摘牌
    "000671.SZ",  # 2023-08 ST阳光城 退市摘牌
}


def _persist_and_match_ipo_debits(
    c,
    account_id: str,
    ipo_debits,
    newly_ids: set,
    consumed_debits: Optional[List[Tuple[Dict, int]]] = None,
) -> tuple:
    """统一持久化已消费与未匹配的 A 股新股扣款，并与库内零成本新股到账做全局唯一匹配。

    - 文件内已消费扣款写入/转为 status='MATCHED'（与跨文件共享消费状态，防止重复导入被二次消费）；
    - 未消费扣款按全表（含 MATCHED）多重集去重后写入 status='OPEN'；
    - 剩余 OPEN 扣款与库内零成本新股到账全局唯一匹配并原地回填成本。
    """
    from collections import Counter
    from web.backend.utils import to_cents, canonical_tx_orig_sig, table_columns

    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ipo_debits'").fetchone():
        return 0, 0
    now_ts = sh_timestamp_str()
    inserted_debits = 0

    def _dkey(d: Dict) -> tuple:
        return (d["date"], d.get("code") or "", int(d.get("qty") or 0), to_cents(d["amt"]))

    # 1) 登记文件内已消费的扣款：若库内已有同 key 的 OPEN 扣款则原地转 MATCHED，否则补记 MATCHED 消费凭证
    for deb, matched_tx_id in (consumed_debits or []):
        if not _is_stock_candidate_debit(deb):
            continue
        d_date, d_code, d_qty, _ = _dkey(deb)
        d_amt = round(float(deb["amt"]), 2)
        open_hit = c.execute(
            "SELECT id FROM ipo_debits WHERE account_id = ? AND status = 'OPEN' "
            "AND debit_date = ? AND raw_code = ? AND quantity = ? AND ABS(amount - ?) < 0.005 ORDER BY id LIMIT 1",
            (account_id, d_date, d_code, d_qty, d_amt),
        ).fetchone()
        if open_hit is not None:
            c.execute(
                "UPDATE ipo_debits SET status = 'MATCHED', matched_tx_id = ?, updated_at = ? WHERE id = ?",
                (matched_tx_id, now_ts, open_hit["id"]),
            )
            inserted_debits += 1
            continue
        matched_hit = c.execute(
            "SELECT id FROM ipo_debits WHERE account_id = ? AND status = 'MATCHED' AND matched_tx_id = ? "
            "AND debit_date = ? AND raw_code = ? AND quantity = ? AND ABS(amount - ?) < 0.005 LIMIT 1",
            (account_id, matched_tx_id, d_date, d_code, d_qty, d_amt),
        ).fetchone()
        if matched_hit is None:
            c.execute(
                "INSERT INTO ipo_debits (account_id, debit_date, raw_code, name, quantity, amount, status, matched_tx_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'MATCHED', ?, ?, ?)",
                (account_id, d_date, d_code, deb.get("name") or "", d_qty, d_amt, matched_tx_id, now_ts, now_ts),
            )
            inserted_debits += 1

    # 2) 持久化本批未消费的扣款（按全表 OPEN+MATCHED 多重集去重，已消费的扣款重导不会再生 OPEN）
    incoming = [d for d in (ipo_debits or []) if _is_stock_candidate_debit(d)]
    if incoming:
        existing_cnt: Counter = Counter()
        for r in c.execute(
            "SELECT debit_date, raw_code, quantity, amount FROM ipo_debits WHERE account_id = ?", (account_id,)
        ).fetchall():
            existing_cnt[(r[0], r[1], int(r[2] or 0), to_cents(r[3]))] += 1
        seen_cnt: Counter = Counter()
        for d in incoming:
            key = _dkey(d)
            seen_cnt[key] += 1
            if seen_cnt[key] > existing_cnt[key]:
                c.execute(
                    "INSERT INTO ipo_debits (account_id, debit_date, raw_code, name, quantity, amount, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)",
                    (account_id, d["date"], d.get("code") or "", d.get("name") or "",
                     int(d.get("qty") or 0), round(float(d["amt"]), 2), now_ts, now_ts),
                )
                inserted_debits += 1

    open_rows = c.execute(
        "SELECT id, debit_date, raw_code, name, quantity, amount FROM ipo_debits "
        "WHERE account_id = ? AND status = 'OPEN' ORDER BY id", (account_id,)
    ).fetchall()
    if not open_rows:
        return 0, inserted_debits
    tx_cols = table_columns(c, "transactions")
    mp_cond = " AND COALESCE(merge_peer_id, 0) = 0" if "merge_peer_id" in tx_cols else ""
    ph = ",".join("?" for _ in _IPO_ARRIVAL_REMARKS)
    arrivals = [
        dict(r) for r in c.execute(
            f"SELECT id, ts_code, name, amount, date, remarks FROM transactions "
            f"WHERE account_id = ? AND trans_type = 'BUY' AND COALESCE(total_amt, 0) = 0 AND COALESCE(fee, 0) = 0 "
            f"AND pair_tag IS NULL AND remarks IN ({ph}){mp_cond} ORDER BY id",
            (account_id, *sorted(_IPO_ARRIVAL_REMARKS)),
        ).fetchall()
        if r["ts_code"] not in _KNOWN_MERGER_TARGETS and not _is_formal_bond_code(r["ts_code"])
    ]
    if not arrivals:
        return 0, inserted_debits
    debits = [
        {"date": r["debit_date"], "code": r["raw_code"] or "", "name": r["name"] or "",
         "qty": int(r["quantity"] or 0), "amt": float(r["amount"]), "_id": r["id"]}
        for r in open_rows
    ]
    updated_existing = 0
    for i, j in _match_ipo_debits(arrivals, debits):
        tx = arrivals[i]
        deb = debits[j]
        qty = int(abs(tx["amount"]))
        amt = round(float(deb["amt"]), 2)
        price = round(amt / qty, 4)
        sets = "price = ?, total_amt = ?"
        params: List[Any] = [price, amt]
        if "orig_sig" in tx_cols:
            sets += ", orig_sig = ?"
            params.append(canonical_tx_orig_sig(tx["date"], tx["ts_code"], "BUY", tx["amount"], price, amt, 0.0, 0.0))
        params.append(tx["id"])
        c.execute(f"UPDATE transactions SET {sets} WHERE id = ?", tuple(params))
        c.execute(
            "UPDATE ipo_debits SET status = 'MATCHED', matched_tx_id = ?, updated_at = ? WHERE id = ?",
            (tx["id"], now_ts, deb["_id"]),
        )
        if tx["id"] not in newly_ids:
            updated_existing += 1
    return updated_existing, inserted_debits


def _zero_cost_ipo_warnings(c, account_id: str) -> List[str]:
    """重建后仍为零成本且未承接合并的 A 股新股到账，输出待核对提示（不作为普通零成本买入静默忽略）。"""
    from web.backend.utils import table_columns
    tx_cols = table_columns(c, "transactions")
    mp_cond = " AND COALESCE(merge_peer_id, 0) = 0" if "merge_peer_id" in tx_cols else ""
    ph = ",".join("?" for _ in _IPO_ARRIVAL_REMARKS)
    out: List[str] = []
    for r in c.execute(
        f"SELECT ts_code, name, date, amount FROM transactions WHERE account_id = ? AND trans_type = 'BUY' "
        f"AND COALESCE(total_amt, 0) = 0 AND COALESCE(fee, 0) = 0 AND pair_tag IS NULL "
        f"AND remarks IN ({ph}){mp_cond} ORDER BY date",
        (account_id, *sorted(_IPO_ARRIVAL_REMARKS)),
    ).fetchall():
        code = r["ts_code"] or ""
        if code in _KNOWN_MERGER_TARGETS or _is_formal_bond_code(code) or not code[:1] in ("0", "3", "6"):
            continue
        out.append(f"{code}（{r['name'] or ''}）{r['date']} 新股到账 {int(abs(r['amount'] or 0))} 股暂无对应认购扣款，成本暂记为 0，请导入包含扣款的流水或手工补录成本")
    return out


def _apply_pingan_ipo_debits(
    transactions: List[Dict],
    ipo_debits: List[Dict],
    remaining_out: Optional[List[Dict]] = None,
) -> None:
    """将平安电脑端『市值认购资金扣收』全局唯一匹配至零金额新股/转债到账行；跨月正式转债按面值 100 元兜底。

    未消费的扣款通过 remaining_out 返回，供跨文件持久化后继续匹配。
    """
    cand_idx: List[int] = []
    for k, tx in enumerate(transactions):
        if tx.get("trans_type") not in ("BUY", "RIGHTS"):
            continue
        if (tx.get("remarks") or "") not in _IPO_ARRIVAL_REMARKS:
            continue
        if float(tx.get("total_amt") or 0.0) != 0.0 or float(tx.get("fee") or 0.0) != 0.0:
            continue
        if int(abs(tx.get("amount") or 0)) <= 0:
            continue
        cand_idx.append(k)

    cand_txs = [transactions[k] for k in cand_idx]
    pairs = _match_ipo_debits(cand_txs, ipo_debits) if cand_txs and ipo_debits else []
    used_debits = {j for _, j in pairs}
    matched_tx = set()
    for i, j in pairs:
        tx = cand_txs[i]
        qty = int(abs(tx.get("amount") or 0))
        amt = float(ipo_debits[j]["amt"])
        tx["total_amt"] = round(amt, 2)
        tx["price"] = round(amt / qty, 4)
        tx["_ipo_debit"] = ipo_debits[j]
        matched_tx.add(i)
    for i, tx in enumerate(cand_txs):
        if i in matched_tx:
            continue
        if _is_formal_bond_code(tx.get("ts_code") or ""):
            qty = int(abs(tx.get("amount") or 0))
            tx["total_amt"] = round(qty * 100.0, 2)
            tx["price"] = 100.0
    if remaining_out is not None:
        remaining_out.extend(d for j, d in enumerate(ipo_debits) if j not in used_debits)


def _parse_pingan_pc_rows(
    header,
    data_rows,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析平安证券电脑客户端（通达信版）手工导出的 22 列交易流水。"""
    col_idx = {
        str(_unwrap_excel_text(h) or "").strip(): i
        for i, h in enumerate(header)
        if str(_unwrap_excel_text(h) or "").strip()
    }

    def _cell(row, col_name: str, default=None):
        idx = col_idx.get(col_name)
        if idx is None or idx >= len(row):
            return default
        val = _unwrap_excel_text(row[idx])
        return default if val is None else val

    transactions, capital_flows, warnings, skipped = [], [], [], []
    ipo_debits: List[Dict[str, Any]] = []
    for row_idx, row in enumerate(data_rows, start=2):
        if not row:
            continue
        date_raw = _cell(row, "发生日期")
        if date_raw is None or str(date_raw).strip() == "":
            continue
        biz_type = str(_cell(row, "业务名称", "") or "").strip()
        if biz_type == "市值认购资金扣收":
            try:
                date_str = _parse_date(date_raw)
            except Exception:
                warnings.append(f"第{row_idx}行日期格式异常: {date_raw}")
                continue
            fund_val = _to_float(_cell(row, "发生金额"))
            amt_val = _to_float(_cell(row, "成交金额"))
            debit_amt = round(abs(fund_val) if fund_val != 0 else abs(amt_val), 2)
            if debit_amt > 0:
                ipo_debits.append({
                    "date": date_str,
                    "code": _normalize_raw_code_digits(_cell(row, "证券代码")).zfill(6)
                    if _normalize_raw_code_digits(_cell(row, "证券代码"))
                    else "",
                    "name": str(_cell(row, "证券名称", "") or "").strip(),
                    "qty": int(abs(_to_float(_cell(row, "成交数量")))),
                    "amt": debit_amt,
                })
            continue
        price_raw = _cell(row, "成交均价")
        if price_raw is None:
            price_raw = _cell(row, "成交价格")
        fee = (
            abs(_to_float(_cell(row, "手续费")))
            + abs(_to_float(_cell(row, "过户费")))
            + abs(_to_float(_cell(row, "其他费")))
        )
        if repo_events_out is not None and biz_type in (_PINGAN_REPO_BUY_TYPES | _PINGAN_REPO_RETURN_TYPES):
            try:
                date_str = _parse_date(date_raw)
            except Exception:
                warnings.append(f"第{row_idx}行日期格式异常: {date_raw}")
                continue
            repo_code = _normalize_repo_code(_cell(row, "证券代码"))
            if not repo_code:
                warnings.append(f"第{row_idx}行逆回购代码无法识别: [{_cell(row, '证券代码')}]，已跳过")
                continue
            side = "BUY" if biz_type in _PINGAN_REPO_BUY_TYPES else "RETURN"
            qty_val = int(abs(_to_float(_cell(row, "成交数量"))))
            amt_val = abs(_to_float(_cell(row, "成交金额")))
            rate_val = abs(_to_float(price_raw))
            fund_val = _to_float(_cell(row, "发生金额"))
            order_no_raw = _cell(row, "委托编号", "")
            if isinstance(order_no_raw, float) and order_no_raw.is_integer():
                order_no = str(int(order_no_raw))
            else:
                order_no = str(order_no_raw or "").strip()
            if order_no.isascii() and order_no.isdigit():
                order_no = order_no.lstrip("0") or "0"
            trade_no = _normalize_repo_trade_no(
                _cell(row, "成交编号", ""),
                f"ROW-{row_idx}-{date_str}-{qty_val}-{amt_val:.2f}",
            )
            repo_events_out.append({
                "side": side,
                "date": date_str,
                "ts_code": repo_code,
                "name": str(_cell(row, "证券名称", "") or "").strip(),
                "trade_no": trade_no,
                "order_no": order_no,
                "quantity": qty_val,
                "rate": rate_val,
                "amt": amt_val,
                "fee": fee,
                "fund_chg": fund_val,
            })
            continue
        _process_pingan_row(
            row_idx=row_idx,
            date_raw=date_raw,
            biz_type=biz_type,
            raw_code=_cell(row, "证券代码"),
            name=str(_cell(row, "证券名称", "") or "").strip(),
            quantity=_to_float(_cell(row, "成交数量")),
            price=_to_float(price_raw),
            total_amt=_to_float(_cell(row, "成交金额")),
            fund_chg=_to_float(_cell(row, "发生金额")),
            fee=fee,
            stamp_tax=abs(_to_float(_cell(row, "印花税"))),
            transactions=transactions,
            capital_flows=capital_flows,
            warnings=warnings,
            currency=str(_cell(row, "币种", "") or "").strip(),
            is_pc_format=True,
        )

    _normalize_bond_subscription_codes(transactions, warnings, skipped)
    _apply_pingan_ipo_debits(transactions, ipo_debits, remaining_out=ipo_debits_out)
    return transactions, capital_flows, warnings, skipped


def _parse_pingan_statement_rows(rows) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析平安证券 App/柜台 18 列对账单（第1行表头：记账日期, 业务摘要, 资产账户）。"""
    # 列索引：记账日期,业务摘要,资产账户,股东帐号,证券代码,证券名称,
    #         成交股数,成交价格,成交金额,利息金额,发生金额,资金余额,手续费,印花税,过户费等
    COL_DATE, COL_TYPE, COL_CODE, COL_NAME = 0, 1, 4, 5
    COL_QTY, COL_PRICE, COL_AMT, COL_FUND = 6, 7, 8, 10
    COL_FEE, COL_STAMP, COL_XFER = 12, 13, 14

    transactions, capital_flows, warnings, skipped = [], [], [], []
    for row_idx, row in enumerate(rows[1:], start=2):
        if not row or not row[COL_DATE]:
            continue

        def _at(idx: int, default=None):
            return row[idx] if idx < len(row) else default

        fee = abs(_to_float(_at(COL_FEE))) + abs(_to_float(_at(COL_XFER)))
        _process_pingan_row(
            row_idx=row_idx,
            date_raw=_at(COL_DATE),
            biz_type=str(_at(COL_TYPE, "") or "").strip(),
            raw_code=_at(COL_CODE),
            name=str(_at(COL_NAME, "") or "").strip(),
            quantity=_to_float(_at(COL_QTY)),
            price=_to_float(_at(COL_PRICE)),
            total_amt=_to_float(_at(COL_AMT)),
            fund_chg=_to_float(_at(COL_FUND)),
            fee=fee,
            stamp_tax=abs(_to_float(_at(COL_STAMP))),
            transactions=transactions,
            capital_flows=capital_flows,
            warnings=warnings,
            is_pc_format=False,
        )

    _normalize_bond_subscription_codes(transactions, warnings, skipped)
    return transactions, capital_flows, warnings, skipped


def _parse_pingan_workbook_rows(
    rows,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """统一分发平安证券表格行：兼容电脑端 22 列（发生日期）与旧版 18 列（记账日期）。"""
    if len(rows) < 2:
        raise ValueError("文件行数不足，请确认是平安证券流水文件")

    header = rows[0]
    if _is_pingan_pc_header(header):
        return _parse_pingan_pc_rows(header, rows[1:], repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)

    expected_cols = ["记账日期", "业务摘要", "资产账户"]
    if not all(str(h or "").strip().startswith(e) for h, e in zip(header, expected_cols)):
        raise ValueError(f"表头不匹配，当前表头: {header[:3]}")

    return _parse_pingan_statement_rows(rows)


def _read_ole_xls_rows(content: bytes) -> List[Tuple[Any, ...]]:
    """读取二进制 OLE .xls 工作簿首个工作表的全部行。"""
    import xlrd
    try:
        wb = xlrd.open_workbook(file_contents=content)
    except Exception as e:
        raise ValueError(f"无法读取 .xls 文件: {e}")
    if wb.nsheets == 0:
        return []
    sheet = wb.sheet_by_index(0)
    rows: List[Tuple[Any, ...]] = []
    for r in range(sheet.nrows):
        row_vals = []
        for c in range(sheet.ncols):
            cell = sheet.cell(r, c)
            if cell.ctype == xlrd.XL_CELL_DATE:
                row_vals.append(xlrd.xldate_as_datetime(cell.value, wb.datemode))
            elif cell.ctype == xlrd.XL_CELL_NUMBER and isinstance(cell.value, float) and cell.value.is_integer():
                row_vals.append(int(cell.value))
            else:
                row_vals.append(cell.value)
        rows.append(tuple(row_vals))
    return rows


def parse_pingan(
    content: bytes,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    if content[:4] != b'PK\x03\x04':
        raise ValueError("文件内容不是有效的 .xlsx 表格，请确认导出格式")
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
    except Exception as e:
        raise ValueError(f"无法读取 .xlsx 文件，请确认导出格式: {e}")

    return _parse_pingan_workbook_rows(rows, repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)


# ──────────────────────────────────────────
# 平安证券 CSV / 文本 XLS 解析器
# ──────────────────────────────────────────
# 1. App/柜台 CSV 格式：
#   - 表头为双语（中文\nEnglish），首行即表头，第2行起为数据
# 2. 电脑客户端手工导出 .xls / .csv 格式：
#   - 首行即 22 列表头（发生日期, 业务名称, 证券代码, ...），制表符或逗号分隔（GBK / UTF-8）

def parse_pingan_csv(
    content: bytes,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析平安证券 CSV / 制表符文本流水（兼容双语表头与电脑端 22 列格式）"""
    import csv as csv_module

    for encoding in ("utf-8-sig", "gb18030", "gbk", "gb2312"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ValueError("无法识别文件编码，请确认是平安证券导出的流水文件")

    raw_lines = [ln for ln in text.splitlines() if ln.strip()]
    if not raw_lines:
        raise ValueError("CSV 文件为空或无表头")

    first_line = raw_lines[0]
    if "\t" in first_line and first_line.count("\t") >= 2 and first_line.count("\t") >= first_line.count(","):
        parsed_rows = [[_unwrap_excel_text(part) for part in ln.split("\t")] for ln in raw_lines]
        if _is_pingan_pc_header(parsed_rows[0]):
            return _parse_pingan_pc_rows(parsed_rows[0], parsed_rows[1:], repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)
        raise ValueError(f"表头不匹配，当前表头: {parsed_rows[0][:3]}")

    csv_rows = list(csv_module.reader(io.StringIO(text)))
    if not csv_rows or not csv_rows[0]:
        raise ValueError("CSV 文件为空或无表头")
    cleaned_csv_header = [_unwrap_excel_text(c) for c in csv_rows[0]]
    if _is_pingan_pc_header(cleaned_csv_header):
        return _parse_pingan_pc_rows(cleaned_csv_header, csv_rows[1:], repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)

    reader = csv_module.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV 文件为空或无表头")

    # 校验表头（首列应含"记账日期"）
    if "记账日期" not in (reader.fieldnames[0] or ""):
        raise ValueError(f"表头不匹配，首列为: {reader.fieldnames[0]}")

    transactions, capital_flows, warnings, skipped = [], [], [], []

    for row_idx, row in enumerate(reader, start=2):
        # 归一化列名：取 \n 前的中文部分
        r = {(k or "").split("\n")[0].strip(): str(v or "").strip()
             for k, v in row.items() if k}

        date_raw = r.get("记账日期", "")
        if not date_raw:
            continue

        fee = abs(_to_float(r.get("手续费", 0))) + abs(_to_float(r.get("过户费等", 0)))
        _process_pingan_row(
            row_idx=row_idx,
            date_raw=date_raw,
            biz_type=r.get("业务摘要", ""),
            raw_code=r.get("证券代码", ""),
            name=r.get("证券名称", ""),
            quantity=_to_float(r.get("成交股数", 0)),
            price=_to_float(r.get("成交价格", 0)),
            total_amt=_to_float(r.get("成交金额", 0)),
            fund_chg=_to_float(r.get("发生金额", 0)),
            fee=fee,
            stamp_tax=abs(_to_float(r.get("印花税", 0))),
            transactions=transactions,
            capital_flows=capital_flows,
            warnings=warnings,
            is_pc_format=False,
        )

    _normalize_bond_subscription_codes(transactions, warnings, skipped)
    return transactions, capital_flows, warnings, skipped


def parse_pingan_xls(
    content: bytes,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析平安证券 .xls 流水（兼容实际为 xlsx、二进制 OLE .xls 或制表符文本 .xls）"""
    if content[:4] == b'PK\x03\x04':
        return parse_pingan(content, repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)
    if content[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
        return _parse_pingan_workbook_rows(_read_ole_xls_rows(content), repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)
    return parse_pingan_csv(content, repo_events_out=repo_events_out, ipo_debits_out=ipo_debits_out)


# ──────────────────────────────────────────
# 写入数据库
# ──────────────────────────────────────────

def _assert_no_snapshot_overlap_for_import(
    ts_code: str,
    tx_date: Optional[str],
    trans_type: str,
    bmeta: Optional[Dict],
) -> None:
    """统一校验单笔待导入成交/权益是否与持仓快照或已清仓基线边界冲突（CSV 导入与截图导入唯一共用实现）。
    冲突时直接 fail-closed 抛出 LedgerConflictError，调用方在写事务内回滚并返回 409。
    """
    if not bmeta:
        return
    from web.backend.utils import LedgerConflictError

    _nr_date = (tx_date or "").strip()
    if bmeta.get("pure_snapshot"):
        _sdate = bmeta.get("snapshot_date")
        if not _sdate or not _nr_date or _nr_date <= _sdate:
            _sdesc = f"快照日期 {_sdate}" if _sdate else "快照生效日期未知"
            raise LedgerConflictError(
                f"{ts_code} 存在未关联历史交易的持仓快照（当前 {int(bmeta['base_qty'])} 股，"
                f"成本 {float(bmeta['base_cost']):.2f}，{_sdesc}），本次导入包含 {_nr_date or '未知日期'} 的历史记录，"
                f"无法确认是否已反映在快照持仓与账户现金中，为避免重复计入持仓与重复扣款已拒绝，请先核对或清理重叠快照后重试"
            )
    elif bmeta.get("active_snapshot") and int(bmeta.get("base_qty") or 0) > 0:
        _sao = (bmeta.get("snapshot_as_of") or "").strip()
        _sunk = bool(bmeta.get("snapshot_unknown")) or not _sao
        if _sunk:
            raise LedgerConflictError(
                f"{ts_code} 当前持仓含快照底仓基线（{int(bmeta['base_qty'])} 股，缺少可验证的快照生效日），"
                f"本次导入包含 {_nr_date or '未知日期'} 的交易记录，无法确认是否与快照底仓及账户现金重叠，"
                f"为避免重复计入持仓与重复扣款已拒绝，请先核对历史记录"
            )
        if not _nr_date or _nr_date <= _sao:
            raise LedgerConflictError(
                f"{ts_code} 当前持仓含快照底仓基线（{int(bmeta['base_qty'])} 股，快照生效日 {_sao}），"
                f"本次导入包含 {_nr_date or '未知日期'} 的历史交易，无法确认是否已反映在快照底仓与账户现金中，"
                f"为避免重复计入持仓与重复扣款已拒绝，请先核对历史记录"
            )
    elif bmeta.get("unverified_legacy"):
        _als = (bmeta.get("arch_last_sell") or "").strip()
        if not _als or not _nr_date or _nr_date <= _als:
            raise LedgerConflictError(
                bmeta.get("unverified_reason")
                or f"{ts_code} 存在来源未知的旧归档且缺少现金归属凭证，已拒绝补录 {_nr_date or '未知日期'} 历史记录"
            )

    if bmeta.get("legacy_display_boundary"):
        _lbd = (bmeta.get("legacy_boundary_date") or "").strip()
        if not _lbd or not _nr_date or _nr_date <= _lbd:
            raise LedgerConflictError(
                f"{ts_code} 存在来源未知的旧归档（清仓日 {_lbd or '未知'}）且缺少对应历史建仓与清仓流水，"
                f"本次导入的 {_nr_date or '未知日期'} 记录落入旧周期边界内（或边界未知），"
                f"为避免重复扣款或篡改历史账本已拒绝，请先人工核对"
            )

    # 先按已保存的快照生效日校验边界（即使清仓日早于快照日，快照生效日及之前的记录仍已被快照反映；
    # 若已清仓快照底仓（base_qty > 0）缺少可验证的快照生效日，无论是否已复买，对分红/红利税一律 fail-closed 409！）
    if bmeta.get("closed_cycle_baseline"):
        _bl_sao_early = (bmeta.get("baseline_snapshot_as_of") or "").strip()
        if _bl_sao_early:
            if not _nr_date or _nr_date <= _bl_sao_early:
                raise LedgerConflictError(
                    f"{ts_code} 本次导入的 {_nr_date or '未知日期'} 记录落入已清仓快照生效边界内（快照日 {_bl_sao_early}），"
                    f"无法确认是否已计入原快照成本与账户现金，为防重复扣款或重复入账已拒绝"
                )
        elif trans_type in ("DIVIDEND", "DIVIDEND_TAX") and int(bmeta.get("base_qty") or 0) > 0:
            raise LedgerConflictError(
                f"{ts_code} 已清仓快照底仓缺少可验证的快照生效日，无法确认 {_nr_date or '未知日期'} 的分红/红利税是否已计入原快照成本与账户现金，"
                f"为防重复入账已拒绝，请先人工核对"
            )

    _lclose = (bmeta.get("last_closed_date") or "").strip()
    if not _lclose or (_nr_date and _nr_date > _lclose):
        return
    _has_act_ov = int(bmeta.get("active_qty_delta") or 0) != 0 or abs(float(bmeta.get("active_cost_delta") or 0.0)) > 1e-6
    if _has_act_ov:
        raise LedgerConflictError(
            f"{ts_code} 复买后已手工调整新仓成本，新增的 {_nr_date or '未知日期'} 历史记录早于或等于旧周期清仓日（{_lclose}），"
            f"无法同时可靠保留新旧两周期成本，已拒绝，请先手工核对"
        )
    if bmeta.get("closed_cycle_baseline"):
        if trans_type in ("BUY", "SELL", "RIGHTS", "SPLIT", "MERGE_IN", "MERGE_OUT", "TRANSFER_OUT"):
            raise LedgerConflictError(
                f"{ts_code} 本次导入的 {_nr_date or '未知日期'} 历史交易落入已清仓快照/手工基线旧周期（清仓日 {_lclose}），"
                f"为避免重复扣款、漏扣或篡改历史归档已拒绝自动补导核销，请先人工核对"
            )
        if trans_type in ("DIVIDEND", "DIVIDEND_TAX"):
            _bl_sao = (bmeta.get("baseline_snapshot_as_of") or "").strip()
            if not _bl_sao or not _nr_date or _nr_date <= _bl_sao:
                raise LedgerConflictError(
                    f"{ts_code} 本次导入的 {_nr_date or '未知日期'} 分红/红利税落入已清仓快照生效边界内（快照日 {_bl_sao or '未知'}），"
                    f"无法确认是否已计入原快照成本与账户现金，为防重复入账已拒绝"
                )


def _compute_account_baselines(
    c,
    account_id: str,
    target_codes: Optional[set] = None,
) -> Tuple[Dict[str, Dict], float, set]:
    """统一计算账户的底仓基线 pre_tx_baselines、手工现金基线 cash_baseline 与导入前已入账交易 ID 集合。
    供 _write_to_db 与 rebuild_all_holdings 共用，且逐笔现金统一按整数分量化（与 _rebuild_holdings 同口径）。
    同时区分「已清仓旧周期基线」与「复买后当前持仓的手工成本调整（active_qty_delta / active_cost_delta）」，
    杜绝导入无关证券时把新仓手工成本写进旧仓、或无法同时保留两周期时静默篡改账本。
    """
    from web.backend.utils import (
        LedgerConflictError,
        to_cents,
        from_cents,
        tx_cash_cents,
        invested_cost_after_sell,
        transfer_out_cost_split,
        table_columns,
    )
    from web.backend.api.transactions import (
        _fetch_stock_txns,
        _infer_min_base_qty,
        _replay_stock_cycles,
        _resolve_legacy_archive_baseline,
    )

    tx_cols = table_columns(c, "transactions")
    arch_cols = table_columns(c, "archived_holdings")
    has_unbooked = "is_unbooked" in tx_cols
    has_source_seq = "source_seq" in tx_cols
    has_merge_peer = "merge_peer_id" in tx_cols
    has_arch_bc = "baseline_cost" in arch_cols
    has_arch_bq = "baseline_qty" in arch_cols
    has_arch_manual = "is_manual" in arch_cols

    # 预先读取独立账本表 stock_cost_baselines（权威优先）与非手工 archived_holdings 中持久化的快照/手工成本基线
    arch_baselines: Dict[str, Dict] = {}
    legacy_zero_arch_rows: Dict[str, dict] = {}
    unknown_legacy_arch_rows: Dict[str, List[dict]] = {}
    non_manual_arch_codes: set = set()
    existing_tbls = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "stock_cost_baselines" in existing_tbls:
        scb_cols_b = table_columns(c, "stock_cost_baselines")
        scb_sao_sel = "snapshot_as_of" if "snapshot_as_of" in scb_cols_b else "NULL AS snapshot_as_of"
        for _sb in c.execute(
            f"SELECT ts_code, COALESCE(baseline_qty, 0) AS baseline_qty, COALESCE(baseline_cost, 0.0) AS baseline_cost, "
            f"       {scb_sao_sel} "
            f"FROM stock_cost_baselines WHERE account_id = ?",
            (account_id,),
        ).fetchall():
            if target_codes is not None and _sb["ts_code"] not in target_codes:
                continue
            _sb_q = int(_sb["baseline_qty"] or 0)
            _sb_c = float(_sb["baseline_cost"] or 0.0)
            if _sb_q != 0 or abs(_sb_c) > 1e-6:
                arch_baselines[_sb["ts_code"]] = {
                    "base_qty": _sb_q,
                    "base_cost": _sb_c,
                    "snapshot_as_of": _sb["snapshot_as_of"],
                }
    if "archived_holdings" in existing_tbls:
        b_q_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if has_arch_bq else "0 AS baseline_qty"
        b_c_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if has_arch_bc else "0.0 AS baseline_cost"
        man_sel = "is_manual" if has_arch_manual else "-1 AS is_manual"
        lcd_arch_sel = "last_closed_date" if "last_closed_date" in arch_cols else "NULL AS last_closed_date"
        man_where = " AND COALESCE(is_manual, 0) != 1" if has_arch_manual else ""
        for _ab in c.execute(
            f"SELECT ts_code, {b_q_sel}, {b_c_sel}, {man_sel}, "
            f"       COALESCE(total_buy_amount, 0.0) AS total_buy_amount, "
            f"       COALESCE(total_sell_amount, 0.0) AS total_sell_amount, "
            f"       COALESCE(total_dividend, 0.0) AS total_dividend, "
            f"       COALESCE(total_profit, 0.0) AS total_profit, first_buy_date, last_sell_date, {lcd_arch_sel} "
            f"FROM archived_holdings WHERE account_id = ?{man_where} ORDER BY id DESC",
            (account_id,),
        ).fetchall():
            _ac = _ab["ts_code"]
            if target_codes is not None and _ac not in target_codes:
                continue
            non_manual_arch_codes.add(_ac)
            _ab_q = int(_ab["baseline_qty"] or 0)
            _ab_c = float(_ab["baseline_cost"] or 0.0)
            if _ab_q == 0 and abs(_ab_c) <= 1e-6:
                # 独立登记所有零基线/来源未知归档（即使同标的已存在 stock_cost_baselines 也不跳过）
                unknown_legacy_arch_rows.setdefault(_ac, []).append(dict(_ab))
            if _ac in arch_baselines:
                continue
            if _ab_q != 0 or abs(_ab_c) > 1e-6:
                arch_baselines[_ac] = {"base_qty": _ab_q, "base_cost": _ab_c}
            elif _ac not in legacy_zero_arch_rows:
                legacy_zero_arch_rows[_ac] = dict(_ab)

    def _extract_iso_date(val) -> Optional[str]:
        s = str(val or "").strip()
        if len(s) >= 10 and s[4] == "-" and s[7] == "-" and (s[:4] + s[5:7] + s[8:10]).isdigit():
            return s[:10]
        return None

    h_cols = table_columns(c, "holdings")
    h_ca_sel = "created_at" if "created_at" in h_cols else "NULL AS created_at"
    h_ua_sel = "updated_at" if "updated_at" in h_cols else "NULL AS updated_at"
    h_sao_sel = "snapshot_as_of" if "snapshot_as_of" in h_cols else "NULL AS snapshot_as_of"
    c.execute(
        f"SELECT ts_code, quantity, total_cost, {h_ca_sel}, {h_ua_sel}, {h_sao_sel} "
        f"FROM holdings WHERE account_id = ? AND quantity > 0",
        (account_id,),
    )
    pre_holdings = {
        r["ts_code"]: {
            "qty": int(r["quantity"] or 0),
            "total_cost": float(r["total_cost"] or 0.0),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "snapshot_as_of": r["snapshot_as_of"],
        }
        for r in c.fetchall()
        if target_codes is None or r["ts_code"] in target_codes
    }
    pre_tx_baselines: Dict[str, Dict] = {}
    if pre_holdings:
        for _code, _ph in pre_holdings.items():
            _pre_txs = _fetch_stock_txns(c, account_id, _code, include_unbooked=False)
            _raw_sao = str(_ph.get("snapshot_as_of") or "").strip()
            if not _pre_txs:
                if _raw_sao.upper() == "UNKNOWN":
                    _sdate = None
                else:
                    _snap_dates = [
                        d for d in (
                            _extract_iso_date(_raw_sao),
                            _extract_iso_date(_ph["created_at"]),
                            _extract_iso_date(_ph["updated_at"]),
                        ) if d
                    ]
                    _sdate = max(_snap_dates) if _snap_dates else None
                pre_tx_baselines[_code] = {
                    "base_qty": _ph["qty"],
                    "base_cost": round(_ph["total_cost"], 3),
                    "pure_snapshot": True,
                    "snapshot_date": _sdate,
                    "snapshot_as_of_persist": _sdate if _sdate else "UNKNOWN",
                }
                continue

            if _code in arch_baselines:
                _seed_bq = int(arch_baselines[_code]["base_qty"])
                _seed_bc = float(arch_baselines[_code]["base_cost"])
            elif _code in legacy_zero_arch_rows:
                _lst, _lbq, _lbc, _lerr = _resolve_legacy_archive_baseline(
                    c, account_id, _code, legacy_zero_arch_rows[_code], _pre_txs, check_holding_qty=False
                )
                if _lst == "ambiguous":
                    raise LedgerConflictError(_lerr)
                if _lst == "unverified_legacy":
                    _pre_vcyc = _replay_stock_cycles(_pre_txs, ts_code=_code, base_qty=int(_lbq), base_cost=0.0)
                    _clean_active = (
                        _pre_vcyc["first_oversell"] is None
                        and _ph["qty"] == _pre_vcyc["quantity"]
                        and abs(_ph["total_cost"] - _pre_vcyc["total_cost"]) <= 0.0005
                    )
                    _arch_row_a = legacy_zero_arch_rows[_code]
                    _arch_ls_a = str(_arch_row_a.get("last_sell_date") or "").strip()
                    _pre_up_a = [t for t in _pre_txs if (t["date"] or "") <= _arch_ls_a] if _arch_ls_a else []
                    _pre_cl_a = _replay_stock_cycles(_pre_up_a, ts_code=_code, base_qty=int(_lbq), base_cost=0.0) if _pre_up_a else None
                    _pre_sell_a = round(float(_pre_cl_a["closed_stats"]["total_sell_amount"] or 0.0), 2) if _pre_cl_a else 0.0
                    pre_tx_baselines[_code] = {
                        "base_qty": int(_lbq),
                        "base_cost": 0.0,
                        "unverified_legacy": True,
                        "unverified_reason": _lerr,
                        "arch_last_sell": _arch_ls_a,
                        "pre_held_qty": int(_ph["qty"]),
                        "backfill_allowed": _clean_active,
                        "pre_clear_tx_id": (
                            _pre_cl_a["last_closed_tx_id"]
                            if (_pre_cl_a and _pre_cl_a["has_closed_cycle"] and _pre_cl_a["quantity"] == 0)
                            else None
                        ),
                        "pre_clear_sell_amt": _pre_sell_a,
                    }
                    continue
                _seed_bq, _seed_bc = (_lbq, _lbc) if _lst in ("explicit", "inferred") else (0, 0.0)
            else:
                _seed_bq, _seed_bc = 0, 0.0

            _vcyc = _replay_stock_cycles(_pre_txs, ts_code=_code, base_qty=_seed_bq, base_cost=_seed_bc)
            if _vcyc["first_oversell"] is None and _vcyc["has_closed_cycle"]:
                # 旧清仓周期已被 (_seed_bq, _seed_bc) 完整解释：
                # 1) 若复买后手工改过持仓股数（_act_dq != 0），因未记录调整在交易中的先后位置，
                #    无法判定是否把部分卖出误判为清仓（或改变清仓边界），必须整批回滚拒绝继续！
                # 2) 股数一致时，保留旧周期基线不动，并将复买后的手工成本差额独立记到活跃周期。
                _act_dq = _ph["qty"] - _vcyc["quantity"]
                if _act_dq != 0:
                    raise LedgerConflictError(
                        f"{_code} 存在手工修改持仓股数（当前 {_ph['qty']} 股与流水重放 {_vcyc['quantity']} 股相差 {_act_dq:+d} 股）"
                        f"且历史含卖出/清仓记录，无法唯一确定股数调整与清仓边界的先后顺序，已整批回滚，请先核对历史交易"
                    )
                _act_dc = round(_ph["total_cost"] - _vcyc["total_cost"], 3)
                _eff_act_dc = _act_dc if abs(_act_dc) > 0.0005 else 0.0
                if _seed_bq != 0 or abs(_seed_bc) > 1e-6 or abs(_eff_act_dc) > 1e-6:
                    _ab_meta = arch_baselines.get(_code) or {}
                    pre_tx_baselines[_code] = {
                        "base_qty": int(_seed_bq),
                        "base_cost": round(float(_seed_bc), 3),
                        "active_qty_delta": 0,
                        "active_cost_delta": _eff_act_dc,
                        "pre_closed_cycles": int(_vcyc["closed_cycle_count"]),
                        "last_closed_date": _vcyc["last_closed_date"],
                        "pre_closed_tx_id": _vcyc["last_closed_tx_id"],
                        "pre_held_qty": int(_ph["qty"]),
                        "pre_closed_buy": round(float(_vcyc["closed_stats"]["total_buy_amount"] or 0.0), 2),
                        "pre_closed_sell": round(float(_vcyc["closed_stats"]["total_sell_amount"] or 0.0), 2),
                        "pre_closed_profit": round(float(_vcyc["closed_stats"]["total_profit"] or 0.0), 2),
                        "closed_cycle_baseline": bool(_seed_bq != 0 or abs(_seed_bc) > 1e-6),
                        "baseline_snapshot_as_of": _extract_iso_date(_ab_meta.get("snapshot_as_of")),
                    }
            elif _vcyc["first_oversell"] is not None:
                # 仅当此前从未发生有效清仓、无已持久化旧基线且无非手工归档时，才允许尝试单周期无截断快照底仓反推；
                # 若含已清仓旧周期或无法唯一还原两周期成本，整批回滚拒绝继续！
                _can_try_single_cycle = (
                    not _vcyc["had_valid_closed_cycle"]
                    and _seed_bq == 0
                    and abs(_seed_bc) <= 1e-6
                    and _code not in non_manual_arch_codes
                )
                _chk = None
                _cand_bq = -1
                _cand_bc = 0.0
                if _can_try_single_cycle:
                    unclamped_qty = 0
                    unclamped_cost_cents = 0
                    for _pt in _pre_txs:
                        _t = _pt["trans_type"]
                        _raw = int(_pt["amount"] or 0)
                        _a = abs(_raw)
                        _tot = float(_pt["total_amt"] or 0.0)
                        _f = float(_pt["fee"] or 0.0)
                        _st = float(_pt["stamp_tax"] or 0.0)
                        _inh = float(_pt["inherited_cost"] or 0.0)
                        if _t == "BUY":
                            unclamped_qty += _a
                            unclamped_cost_cents += to_cents(_tot + _f + _st) + to_cents(_inh)
                        elif _t == "SELL":
                            unclamped_qty -= _a
                            unclamped_cost_cents -= to_cents(_tot - _f - _st)
                        elif _t == "RIGHTS":
                            unclamped_qty += _a
                            unclamped_cost_cents += to_cents(_tot + _f + _st)
                        elif _t == "SPLIT":
                            unclamped_qty += _raw
                        elif _t == "MERGE_IN":
                            unclamped_qty += _a
                            unclamped_cost_cents += to_cents(_inh)
                        elif _t == "DIVIDEND":
                            unclamped_cost_cents -= to_cents(_tot)
                        elif _t == "DIVIDEND_TAX":
                            unclamped_cost_cents += to_cents(_tot)
                    _cand_bq = _ph["qty"] - unclamped_qty
                    _cand_bc = round(_ph["total_cost"] - from_cents(unclamped_cost_cents), 3)
                    if _cand_bq >= 0:
                        _chk = _replay_stock_cycles(_pre_txs, ts_code=_code, base_qty=_cand_bq, base_cost=_cand_bc)
                if (
                    _chk is not None
                    and not _chk["has_closed_cycle"]
                    and _chk["first_oversell"] is None
                    and _chk["quantity"] == _ph["qty"]
                    and abs(_chk["total_cost"] - _ph["total_cost"]) <= 0.0005
                ):
                    _first_pre_dt = min((t["date"] for t in _pre_txs if t["date"]), default=None)
                    _act_sao_iso = _extract_iso_date(_raw_sao)
                    _act_sao_unk = _raw_sao.upper() == "UNKNOWN"
                    pre_tx_baselines[_code] = {
                        "base_qty": int(_cand_bq),
                        "base_cost": _cand_bc,
                        "active_snapshot": bool(int(_cand_bq) > 0),
                        "first_pre_date": _first_pre_dt,
                        "snapshot_created_date": _extract_iso_date(_ph["created_at"]),
                        "snapshot_as_of": _act_sao_iso,
                        "snapshot_unknown": _act_sao_unk,
                        "snapshot_as_of_persist": ("UNKNOWN" if _act_sao_unk else _act_sao_iso),
                    }
                else:
                    raise LedgerConflictError(
                        f"{_code} 含已清仓旧周期或无法唯一还原的底仓/手工成本差额，"
                        f"无法同时可靠保留新旧周期成本，已整批回滚，请先核对历史交易记录"
                    )
            else:
                # 从未清仓的单活跃周期
                _first_pre_dt = min((t["date"] for t in _pre_txs if t["date"]), default=None)
                _act_sao_iso = _extract_iso_date(_raw_sao)
                _act_sao_unk = _raw_sao.upper() == "UNKNOWN"
                if _ph["qty"] != _vcyc["quantity"] or abs(_ph["total_cost"] - _vcyc["total_cost"]) > 0.0005:
                    _new_bq = _seed_bq + (_ph["qty"] - _vcyc["quantity"])
                    if _new_bq < 0:
                        raise LedgerConflictError(
                            f"{_code} 当前持仓股数（{_ph['qty']}）低于流水净股数（{_vcyc['quantity']}），"
                            f"无法安全推导底仓基线，已整批回滚，请先核对历史记录"
                        )
                    pre_tx_baselines[_code] = {
                        "base_qty": int(_new_bq),
                        "base_cost": round(float(_seed_bc) + (_ph["total_cost"] - _vcyc["total_cost"]), 3),
                        "active_snapshot": bool(int(_new_bq) > 0),
                        "first_pre_date": _first_pre_dt,
                        "snapshot_created_date": _extract_iso_date(_ph["created_at"]),
                        "snapshot_as_of": _act_sao_iso,
                        "snapshot_unknown": _act_sao_unk,
                        "snapshot_as_of_persist": ("UNKNOWN" if _act_sao_unk else _act_sao_iso),
                    }
                elif _seed_bq != 0 or abs(_seed_bc) > 1e-6:
                    pre_tx_baselines[_code] = {
                        "base_qty": int(_seed_bq),
                        "base_cost": round(float(_seed_bc), 3),
                        "active_snapshot": bool(int(_seed_bq) > 0),
                        "first_pre_date": _first_pre_dt,
                        "snapshot_created_date": _extract_iso_date(_ph["created_at"]),
                        "snapshot_as_of": _act_sao_iso,
                        "snapshot_unknown": _act_sao_unk,
                        "snapshot_as_of_persist": ("UNKNOWN" if _act_sao_unk else _act_sao_iso),
                    }

    # 已清仓快照持仓（含存量仅有 baseline_cost 而 baseline_qty=0 的旧归档）：恢复底仓防止后续导入误判原卖出超卖
    unb_where = " AND COALESCE(is_unbooked, 0) = 0" if has_unbooked else ""
    for _acode, _arch_b in arch_baselines.items():
        if _acode in pre_tx_baselines:
            continue
        _atxs = _fetch_stock_txns(c, account_id, _acode, include_unbooked=False)
        _bqty = int(_arch_b["base_qty"] or 0)
        if _bqty <= 0:
            _bqty = _infer_min_base_qty(_atxs)
        _bcost = round(float(_arch_b["base_cost"] or 0.0), 2)
        if _bqty > 0 or abs(_bcost) > 1e-6:
            _acyc = _replay_stock_cycles(_atxs, ts_code=_acode, base_qty=_bqty, base_cost=_bcost)
            pre_tx_baselines[_acode] = {
                "base_qty": _bqty,
                "base_cost": _bcost,
                "last_closed_date": _acyc["last_closed_date"],
                "pre_closed_tx_id": _acyc["last_closed_tx_id"],
                "pre_held_qty": 0,
                "pre_closed_buy": round(float(_acyc["closed_stats"]["total_buy_amount"] or 0.0), 2),
                "pre_closed_sell": round(float(_acyc["closed_stats"]["total_sell_amount"] or 0.0), 2),
                "pre_closed_profit": round(float(_acyc["closed_stats"]["total_profit"] or 0.0), 2),
                "closed_cycle_baseline": True,
                "baseline_snapshot_as_of": _extract_iso_date(_arch_b.get("snapshot_as_of")),
            }

    # 覆盖只有旧版快照归档、尚未复买（无活跃持仓）的证券：
    # 来源未知旧归档缺少独立买入成本凭证时标为 unverified_legacy：
    # 仅允许完整历史券商流水在零基线下核验并补正；其余导入或全量重建一律整批回滚，绝不自动写入错误基线！
    for _lcode, _lrow in legacy_zero_arch_rows.items():
        if _lcode in pre_tx_baselines:
            continue
        _ltxs = _fetch_stock_txns(c, account_id, _lcode, include_unbooked=False)
        if not _ltxs:
            continue
        _lst, _lbq, _lbc, _lerr = _resolve_legacy_archive_baseline(
            c, account_id, _lcode, _lrow, _ltxs, check_holding_qty=True
        )
        if _lst == "ambiguous":
            raise LedgerConflictError(_lerr)
        if _lst == "unverified_legacy":
            _arch_ls_l = str(_lrow.get("last_sell_date") or "").strip()
            _pre_up_l = [t for t in _ltxs if (t["date"] or "") <= _arch_ls_l] if _arch_ls_l else []
            _pre_cl_l = _replay_stock_cycles(_pre_up_l, ts_code=_lcode, base_qty=int(_lbq), base_cost=0.0) if _pre_up_l else None
            _pre_sell_l = round(float(_pre_cl_l["closed_stats"]["total_sell_amount"] or 0.0), 2) if _pre_cl_l else 0.0
            pre_tx_baselines[_lcode] = {
                "base_qty": int(_lbq),
                "base_cost": 0.0,
                "unverified_legacy": True,
                "unverified_reason": _lerr,
                "arch_last_sell": _arch_ls_l,
                "pre_held_qty": 0,
                "backfill_allowed": True,
                "pre_clear_tx_id": (
                    _pre_cl_l["last_closed_tx_id"]
                    if (_pre_cl_l and _pre_cl_l["has_closed_cycle"] and _pre_cl_l["quantity"] == 0)
                    else None
                ),
                "pre_clear_sell_amt": _pre_sell_l,
            }
            continue
        if _lst in ("explicit", "inferred") and (_lbq != 0 or abs(_lbc) > 1e-6):
            _lcyc = _replay_stock_cycles(_ltxs, ts_code=_lcode, base_qty=int(_lbq), base_cost=round(float(_lbc), 2))
            pre_tx_baselines[_lcode] = {
                "base_qty": int(_lbq),
                "base_cost": round(float(_lbc), 2),
                "last_closed_date": _lcyc["last_closed_date"],
                "pre_closed_tx_id": _lcyc["last_closed_tx_id"],
                "pre_held_qty": 0,
                "pre_closed_buy": round(float(_lcyc["closed_stats"]["total_buy_amount"] or 0.0), 2),
                "pre_closed_sell": round(float(_lcyc["closed_stats"]["total_sell_amount"] or 0.0), 2),
                "closed_cycle_baseline": True,
            }

    # 兜底保护所有来源未知旧归档（is_manual < 0 / NULL，以及 0 流水旧归档，即使同标的已存在持久化底仓表也不跳过）：
    # 仅当已入账流水在零基线下能逐日逐分核验对应归档的具体清仓周期（清仓日、开仓日与买卖总额严格吻合）时才解除保护；
    # 否则保留旧归档清仓边界（清仓日缺失则标为未知边界），在 CSV 与截图两入口均阻止旧周期内补导导致重复扣款或重复入账！
    for _lcode, _lrows in unknown_legacy_arch_rows.items():
        _cur_bm = pre_tx_baselines.get(_lcode)
        if _cur_bm and _cur_bm.get("unverified_legacy"):
            continue
        _ltxs_b = _fetch_stock_txns(c, account_id, _lcode, include_unbooked=False)
        _has_unbacked = False
        _unbacked_unknown_date = False
        _unbacked_max_date: Optional[str] = None
        for _lrow in _lrows:
            _man_v = int(_lrow["is_manual"]) if _lrow.get("is_manual") is not None else -1
            if _man_v >= 0 and _ltxs_b:
                continue
            _arch_ls_iso = _extract_iso_date(_lrow.get("last_sell_date"))
            _arch_lcd_iso = _extract_iso_date(_lrow.get("last_closed_date"))
            _arch_fb_iso = _extract_iso_date(_lrow.get("first_buy_date"))
            _eff_arch_close = _arch_lcd_iso or _arch_ls_iso
            _row_backed = False
            if _eff_arch_close and _ltxs_b:
                _up_l = [t for t in _ltxs_b if (t["date"] or "") <= _eff_arch_close]
                if _up_l:
                    _up_cyc = _replay_stock_cycles(_up_l, ts_code=_lcode, base_qty=0, base_cost=0.0)
                    _up_lcd = str(_up_cyc["last_closed_date"] or "").strip()[:10]
                    _up_lsd = str(_up_cyc["closed_stats"].get("last_sell_date") or "").strip()[:10]
                    _up_fbd = str(_up_cyc["closed_stats"].get("first_buy_date") or "").strip()[:10]
                    _close_date_ok = (
                        (_up_lcd == _arch_lcd_iso and (not _arch_ls_iso or _up_lsd == _arch_ls_iso))
                        if _arch_lcd_iso
                        else (_arch_ls_iso in {d for d in (_up_lcd, _up_lsd) if d})
                    )
                    _first_buy_ok = (not _arch_fb_iso) or (_up_fbd == _arch_fb_iso)
                    _amts_ok = (
                        to_cents(_up_cyc["closed_stats"]["total_buy_amount"]) == to_cents(_lrow.get("total_buy_amount") or 0.0)
                        and to_cents(_up_cyc["closed_stats"]["total_sell_amount"]) == to_cents(_lrow.get("total_sell_amount") or 0.0)
                        and to_cents(_up_cyc["closed_stats"]["total_dividend"]) == to_cents(_lrow.get("total_dividend") or 0.0)
                        and to_cents(_up_cyc["closed_stats"]["total_profit"]) == to_cents(_lrow.get("total_profit") or 0.0)
                    )
                    if (
                        _up_cyc["first_oversell"] is None
                        and _up_cyc["has_closed_cycle"]
                        and _up_cyc["quantity"] == 0
                        and _close_date_ok
                        and _first_buy_ok
                        and _amts_ok
                    ):
                        _row_backed = True
            if not _row_backed:
                _has_unbacked = True
                if not _eff_arch_close:
                    _unbacked_unknown_date = True
                elif not _unbacked_unknown_date:
                    if _unbacked_max_date is None or _eff_arch_close > _unbacked_max_date:
                        _unbacked_max_date = _eff_arch_close
        if _has_unbacked:
            _eff_bd = None if _unbacked_unknown_date else _unbacked_max_date
            if _cur_bm is None:
                pre_tx_baselines[_lcode] = {
                    "base_qty": 0,
                    "base_cost": 0.0,
                    "legacy_display_boundary": True,
                    "legacy_boundary_date": _eff_bd,
                }
            else:
                _cur_bm["legacy_display_boundary"] = True
                _cur_bm["legacy_boundary_date"] = _eff_bd

    c.execute("SELECT COALESCE(cash_balance, 0) AS cash_balance FROM accounts WHERE id = ?", (account_id,))
    _pre_cash_row = c.fetchone()
    pre_import_cash_cents = to_cents(_pre_cash_row["cash_balance"] if _pre_cash_row else 0.0)

    pre_replayed_cash_cents = 0
    for _cf in c.execute("SELECT flow_type, amount FROM capital_flows WHERE account_id = ?", (account_id,)).fetchall():
        if _cf["flow_type"] == "DEPOSIT":
            pre_replayed_cash_cents += to_cents(_cf["amount"])
        elif _cf["flow_type"] in ("WITHDRAW", "FEE"):
            pre_replayed_cash_cents -= to_cents(_cf["amount"])
    _pre_qty_by_code: Dict[str, int] = {
        _code: int(_info["base_qty"]) for _code, _info in pre_tx_baselines.items()
    }
    pre_booked_tx_ids: set = set()
    mp_sel = "COALESCE(merge_peer_id, 0) AS merge_peer_id" if has_merge_peer else "0 AS merge_peer_id"
    ord_expr = "date ASC, COALESCE(source_seq, id) ASC, id ASC" if has_source_seq else "date ASC, id ASC"
    for _ptx in c.execute(
        f"SELECT id, date, ts_code, trans_type, amount, total_amt, fee, stamp_tax, {mp_sel} "
        f"FROM transactions WHERE account_id = ?{unb_where} ORDER BY {ord_expr}",
        (account_id,),
    ).fetchall():
        _tid = _ptx["id"]
        _code = _ptx["ts_code"]
        if target_codes is not None and _code not in target_codes:
            continue
        _tt = _ptx["trans_type"]
        _raw = int(_ptx["amount"] or 0)
        _q = abs(_raw)
        _tot = float(_ptx["total_amt"] or 0.0)
        _f = float(_ptx["fee"] or 0.0)
        _st = float(_ptx["stamp_tax"] or 0.0)
        _cur_q = _pre_qty_by_code.get(_code, 0)
        if _tt == "BUY":
            _pre_qty_by_code[_code] = _cur_q + _q
            if not (_ptx["merge_peer_id"] and _tot == 0 and _f == 0):
                pre_replayed_cash_cents += tx_cash_cents("BUY", _tot, _f, _st)
            pre_booked_tx_ids.add(_tid)
        elif _tt == "SELL":
            if _q > _cur_q:
                # 凡库内 COALESCE(is_unbooked, 0) = 0 的存量卖出均属于已入账成交（如升级前快照清仓并删除了旧归档）：
                # 严禁静默跳过将其逐出 pre_booked_tx_ids 与现金基线重放，否则会被改成 is_unbooked=1 并在后续补导买入时重复计入回款！
                raise LedgerConflictError(
                    f"{_code} 存在已入账历史卖出（{_ptx['date'] or ''}，{_q} 股），"
                    f"但库内缺少可验证的对应买入流水或底仓基线（当前可用 {_cur_q} 股，可能已删除旧归档），"
                    f"为避免重复计入卖出回款或篡改入账状态已整批回滚，请先核对历史交易记录"
                )
            _pre_qty_by_code[_code] = _cur_q - _q
            pre_replayed_cash_cents += tx_cash_cents("SELL", _tot, _f, _st)
            pre_booked_tx_ids.add(_tid)
        elif _tt == "RIGHTS":
            # 凡数据库中 COALESCE(is_unbooked, 0) = 0 的存量配股均属于已入账交易（历史手工入口与旧版重放均已实际扣款并计入持仓），
            # 无论用户后续是否删除归档记录，均必须无条件纳入已入账保护集，禁止后续导入静默将其改为 is_unbooked=1
            _pre_qty_by_code[_code] = _cur_q + _q
            pre_replayed_cash_cents += tx_cash_cents("RIGHTS", _tot, _f, _st)
            pre_booked_tx_ids.add(_tid)
        elif _tt == "SPLIT":
            if _raw < 0 and _cur_q + _raw < 0:
                raise LedgerConflictError(
                    f"{_code} 存在已入账历史缩股/合股（{_ptx['date'] or ''}，{_raw} 股），"
                    f"但库内缺少可验证的对应底仓股数（当前可用 {_cur_q} 股），"
                    f"为避免账本错位已整批回滚，请先核对历史交易记录"
                )
            _pre_qty_by_code[_code] = _cur_q + _raw
            pre_booked_tx_ids.add(_tid)
        elif _tt == "MERGE_OUT":
            _pre_qty_by_code[_code] = 0
            pre_booked_tx_ids.add(_tid)
        elif _tt == "TRANSFER_OUT":
            if _q > _cur_q:
                raise LedgerConflictError(
                    f"{_code} 存在已入账历史股份转出（{_ptx['date'] or ''}，{_q} 股），"
                    f"但库内缺少可验证的对应底仓股数（当前可用 {_cur_q} 股），"
                    f"为避免账本错位已整批回滚，请先核对历史交易记录"
                )
            _pre_qty_by_code[_code] = _cur_q - _q
            pre_booked_tx_ids.add(_tid)
        elif _tt == "MERGE_IN":
            _pre_qty_by_code[_code] = _cur_q + _q
            pre_booked_tx_ids.add(_tid)
        elif _tt == "DIVIDEND":
            pre_replayed_cash_cents += tx_cash_cents("DIVIDEND", _tot)
            pre_booked_tx_ids.add(_tid)
        elif _tt == "DIVIDEND_TAX":
            pre_replayed_cash_cents += tx_cash_cents("DIVIDEND_TAX", _tot)
            pre_booked_tx_ids.add(_tid)
    if "repo_trades" in existing_tbls:
        for _rp in c.execute(
            "SELECT COALESCE(net_profit, 0.0) AS net_profit FROM repo_trades WHERE account_id = ? AND status = 'CLOSED'",
            (account_id,),
        ).fetchall():
            pre_replayed_cash_cents += to_cents(_rp["net_profit"])
    cash_baseline = from_cents(pre_import_cash_cents - pre_replayed_cash_cents)
    return pre_tx_baselines, cash_baseline, pre_booked_tx_ids


_REPO_TENOR_WINDOW_DAYS = {
    "131810.SZ": (1, 15), "204001.SH": (1, 15),
    "131811.SZ": (2, 16), "204002.SH": (2, 16),
    "131800.SZ": (3, 17), "204003.SH": (3, 17),
    "131809.SZ": (4, 18), "204004.SH": (4, 18),
    "131801.SZ": (7, 22), "204007.SH": (7, 22),
    "131802.SZ": (14, 30), "204014.SH": (14, 30),
    "131803.SZ": (28, 45), "204028.SH": (28, 45),
    "131805.SZ": (91, 110), "204091.SH": (91, 110),
    "131806.SZ": (182, 205), "204182.SH": (182, 205),
}


def _repo_pair_compatible(
    ts_code: str,
    buy_date,
    ret_date,
    buy_principal: float,
    ret_principal: float,
    buy_qty: int,
    ret_qty: int,
    buy_order_no: str,
    ret_order_no: str,
    ret_amount: float,
    buy_rate: float,
    ret_rate: float,
) -> bool:
    """逆回购买入/购回两端严格兼容性校验：产品期限窗口、本金、数量、委托编号、有限正购回金额（>=本金）、利率均需相容。"""
    import math as _math

    bd = _parse_iso_date_safe(buy_date)
    rd = _parse_iso_date_safe(ret_date)
    if bd is None or rd is None:
        return False
    min_d, max_d = _REPO_TENOR_WINDOW_DAYS.get(ts_code, (1, 205))
    if not (min_d <= (rd - bd).days <= max_d):
        return False
    if not (_math.isfinite(buy_principal) and buy_principal > 0):
        return False
    if not (_math.isfinite(ret_amount) and ret_amount > 0):
        return False
    if ret_amount + 0.005 < buy_principal:
        return False
    if _math.isfinite(ret_principal) and ret_principal > 0 and abs(buy_principal - ret_principal) >= 0.01:
        return False
    if buy_qty > 0 and ret_qty > 0 and buy_qty != ret_qty:
        return False
    if buy_order_no and ret_order_no and buy_order_no != ret_order_no:
        return False
    if buy_rate > 0 and ret_rate > 0 and abs(buy_rate - ret_rate) >= 0.001:
        return False
    return True


def _upsert_repo_events(c, account_id: str, repo_events: List[Dict]) -> Dict[str, Any]:
    """两阶段双向配对写入逆回购流水：OPEN（已买待购回）与 PENDING_BUY（已购回待补买）互遇即结算为 CLOSED。

    Pass 1：全批事件先做精确 trade_no 唯一配对（不触发 order_no 回退，杜绝乱序分笔抢占）；
    Pass 2：对剩余 OPEN 与 PENDING_BUY 按 (ts_code, order_no) 构建二分兼容图，仅当双方均唯一（双向度=1）时结算。
    """
    from web.backend.utils import to_cents, from_cents

    summary: Dict[str, Any] = {
        "matched": 0,
        "opened": 0,
        "pending_buy": 0,
        "skipped": 0,
        "net_profit_cents": 0,
        "net_profit": 0.0,
    }
    if not repo_events:
        return summary
    has_tbl = c.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'"
    ).fetchone()
    if not has_tbl:
        return summary

    cols = {r[1] for r in c.execute("PRAGMA table_info(repo_trades)").fetchall()}
    has_ret_tno = "return_trade_no" in cols
    now_ts = sh_timestamp_str()
    opened_in_batch: set = set()
    pending_in_batch: set = set()
    touched_codes: set = set()
    ret_tno_col = "return_trade_no" if has_ret_tno else "'' AS return_trade_no"

    def _exact_tno_rows(status: str, ts_code: str, trade_no: str):
        if has_ret_tno:
            return c.execute(
                f"SELECT id, principal, quantity, order_no, rate, buy_fee, buy_date, return_date, return_amount, "
                f"trade_no, {ret_tno_col} FROM repo_trades "
                f"WHERE account_id = ? AND ts_code = ? AND status = ? AND (trade_no = ? OR return_trade_no = ?) "
                f"ORDER BY id ASC",
                (account_id, ts_code, status, trade_no, trade_no),
            ).fetchall()
        return c.execute(
            f"SELECT id, principal, quantity, order_no, rate, buy_fee, buy_date, return_date, return_amount, "
            f"trade_no, {ret_tno_col} FROM repo_trades "
            f"WHERE account_id = ? AND ts_code = ? AND status = ? AND trade_no = ? "
            f"ORDER BY id ASC",
            (account_id, ts_code, status, trade_no),
        ).fetchall()

    # Pass 1: 全批精确 trade_no 配对；未命中者先落 OPEN / PENDING_BUY，避免逐行 order_no 回退抢占后续精确配对
    for ev in repo_events:
        side = ev.get("side")
        ts_code = ev.get("ts_code") or ""
        trade_no = ev.get("trade_no") or ""
        ev_date = ev.get("date") or ""
        order_no = ev.get("order_no") or ""
        if not ts_code or not trade_no or side not in ("BUY", "RETURN"):
            continue
        touched_codes.add(ts_code)
        qty_val = int(abs(ev.get("quantity") or 0))
        rate_val = float(ev.get("rate") or 0.0)

        if side == "BUY":
            dup = c.execute(
                "SELECT id FROM repo_trades WHERE account_id = ? AND ts_code = ? AND trade_no = ? AND buy_date = ?",
                (account_id, ts_code, trade_no, ev_date),
            ).fetchone()
            if dup is not None:
                summary["skipped"] += 1
                continue

            principal_val = round(float(ev.get("amt") or 0.0), 2)
            buy_fee_val = round(abs(float(ev.get("fee") or 0.0)), 2)
            buy_fund_val = round(float(ev.get("fund_chg") or 0.0), 2)

            cands = [
                r for r in _exact_tno_rows("PENDING_BUY", ts_code, trade_no)
                if _repo_pair_compatible(
                    ts_code, ev_date, r["return_date"],
                    principal_val, float(r["principal"] or 0.0),
                    qty_val, int(r["quantity"] or 0),
                    order_no, r["order_no"] or "",
                    float(r["return_amount"] or 0.0),
                    rate_val, float(r["rate"] or 0.0),
                )
            ]
            matched_pb = cands[0] if len(cands) == 1 else None

            if matched_pb is not None:
                eff_principal_c = to_cents(principal_val) if principal_val > 0 else to_cents(matched_pb["principal"] or 0.0)
                ret_amt_c = to_cents(matched_pb["return_amount"] or 0.0)
                buy_fee_c = to_cents(buy_fee_val)
                gross_c = ret_amt_c - eff_principal_c
                net_c = gross_c - buy_fee_c
                pb_ret_tno = (matched_pb["return_trade_no"] or "") or matched_pb["trade_no"] or trade_no
                if has_ret_tno:
                    c.execute(
                        """
                        UPDATE repo_trades
                        SET name = CASE WHEN ? != '' THEN ? ELSE name END,
                            trade_no = ?,
                            return_trade_no = ?,
                            order_no = CASE WHEN ? != '' THEN ? ELSE order_no END,
                            quantity = CASE WHEN ? > 0 THEN ? ELSE quantity END,
                            principal = ?, rate = ?, buy_date = ?, buy_fee = ?, buy_fund = ?,
                            gross_interest = ?, net_profit = ?, status = 'CLOSED', updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            ev.get("name") or "", ev.get("name") or "",
                            trade_no, pb_ret_tno,
                            order_no, order_no,
                            qty_val, qty_val,
                            from_cents(eff_principal_c), rate_val, ev_date, buy_fee_val, buy_fund_val,
                            from_cents(gross_c), from_cents(net_c), now_ts,
                            matched_pb["id"],
                        ),
                    )
                else:
                    c.execute(
                        """
                        UPDATE repo_trades
                        SET name = CASE WHEN ? != '' THEN ? ELSE name END,
                            order_no = CASE WHEN ? != '' THEN ? ELSE order_no END,
                            quantity = CASE WHEN ? > 0 THEN ? ELSE quantity END,
                            principal = ?, rate = ?, buy_date = ?, buy_fee = ?, buy_fund = ?,
                            gross_interest = ?, net_profit = ?, status = 'CLOSED', updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            ev.get("name") or "", ev.get("name") or "",
                            order_no, order_no,
                            qty_val, qty_val,
                            from_cents(eff_principal_c), rate_val, ev_date, buy_fee_val, buy_fund_val,
                            from_cents(gross_c), from_cents(net_c), now_ts,
                            matched_pb["id"],
                        ),
                    )
                if matched_pb["id"] in pending_in_batch:
                    pending_in_batch.discard(matched_pb["id"])
                    summary["pending_buy"] -= 1
                summary["matched"] += 1
                summary["net_profit_cents"] += net_c
            else:
                c.execute(
                    """
                    INSERT INTO repo_trades (
                        account_id, ts_code, name, trade_no, order_no, quantity,
                        principal, rate, buy_date, buy_fee, buy_fund,
                        status, gross_interest, net_profit, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 0.0, 0.0, ?, ?)
                    """,
                    (
                        account_id, ts_code, ev.get("name") or "", trade_no, order_no,
                        qty_val, principal_val, rate_val, ev_date, buy_fee_val, buy_fund_val,
                        now_ts, now_ts,
                    ),
                )
                opened_in_batch.add(c.lastrowid)
                summary["opened"] += 1

        else:  # side == "RETURN"
            # 购回去重仅以购回自身身份（return_trade_no）为准；仅兼容历史未填充 return_trade_no 的旧行
            if has_ret_tno:
                dup = c.execute(
                    "SELECT id FROM repo_trades WHERE account_id = ? AND ts_code = ? AND return_date = ? "
                    "AND (return_trade_no = ? OR (COALESCE(return_trade_no, '') = '' AND trade_no = ?))",
                    (account_id, ts_code, ev_date, trade_no, trade_no),
                ).fetchone()
            else:
                dup = c.execute(
                    "SELECT id FROM repo_trades WHERE account_id = ? AND ts_code = ? AND return_date = ? AND trade_no = ?",
                    (account_id, ts_code, ev_date, trade_no),
                ).fetchone()
            if dup is not None:
                summary["skipped"] += 1
                continue

            ret_amt_raw = abs(float(ev.get("fund_chg") or 0.0))
            if ret_amt_raw == 0:
                ret_amt_raw = abs(float(ev.get("amt") or 0.0))
            ret_amt_val = round(ret_amt_raw, 2)
            inferred_principal = round(qty_val * 100.0, 2) if qty_val > 0 else round(abs(float(ev.get("amt") or 0.0)), 2)

            cands = [
                r for r in _exact_tno_rows("OPEN", ts_code, trade_no)
                if _repo_pair_compatible(
                    ts_code, r["buy_date"], ev_date,
                    float(r["principal"] or 0.0), inferred_principal,
                    int(r["quantity"] or 0), qty_val,
                    r["order_no"] or "", order_no,
                    ret_amt_val,
                    float(r["rate"] or 0.0), rate_val,
                )
            ]
            matched_open = cands[0] if len(cands) == 1 else None

            if matched_open is not None:
                principal_c = to_cents(matched_open["principal"] or 0.0)
                buy_fee_c = to_cents(matched_open["buy_fee"] or 0.0)
                ret_amt_c = to_cents(ret_amt_val)
                gross_c = ret_amt_c - principal_c
                net_c = gross_c - buy_fee_c
                if has_ret_tno:
                    c.execute(
                        """
                        UPDATE repo_trades
                        SET return_date = ?, return_amount = ?, return_trade_no = ?,
                            gross_interest = ?, net_profit = ?, status = 'CLOSED', updated_at = ?
                        WHERE id = ?
                        """,
                        (ev_date, ret_amt_val, trade_no, from_cents(gross_c), from_cents(net_c), now_ts, matched_open["id"]),
                    )
                else:
                    c.execute(
                        """
                        UPDATE repo_trades
                        SET return_date = ?, return_amount = ?,
                            gross_interest = ?, net_profit = ?, status = 'CLOSED', updated_at = ?
                        WHERE id = ?
                        """,
                        (ev_date, ret_amt_val, from_cents(gross_c), from_cents(net_c), now_ts, matched_open["id"]),
                    )
                if matched_open["id"] in opened_in_batch:
                    opened_in_batch.discard(matched_open["id"])
                    summary["opened"] -= 1
                summary["matched"] += 1
                summary["net_profit_cents"] += net_c
            else:
                gross_c = to_cents(ret_amt_val) - to_cents(inferred_principal)
                if has_ret_tno:
                    c.execute(
                        """
                        INSERT INTO repo_trades (
                            account_id, ts_code, name, trade_no, return_trade_no, order_no, quantity,
                            principal, rate, return_date, return_amount,
                            gross_interest, net_profit, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'PENDING_BUY', ?, ?)
                        """,
                        (
                            account_id, ts_code, ev.get("name") or "", trade_no, trade_no, order_no,
                            qty_val, inferred_principal, rate_val, ev_date, ret_amt_val,
                            from_cents(gross_c), now_ts, now_ts,
                        ),
                    )
                else:
                    c.execute(
                        """
                        INSERT INTO repo_trades (
                            account_id, ts_code, name, trade_no, order_no, quantity,
                            principal, rate, return_date, return_amount,
                            gross_interest, net_profit, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'PENDING_BUY', ?, ?)
                        """,
                        (
                            account_id, ts_code, ev.get("name") or "", trade_no, order_no,
                            qty_val, inferred_principal, rate_val, ev_date, ret_amt_val,
                            from_cents(gross_c), now_ts, now_ts,
                        ),
                    )
                pending_in_batch.add(c.lastrowid)
                summary["pending_buy"] += 1

    # Pass 2: 仅对 Pass 1 后仍未结算的 OPEN / PENDING_BUY 执行全局双方唯一 order_no 回退（兼容早期 6 位 vs 15 位编号）
    for tc in sorted(touched_codes):
        open_rows = c.execute(
            f"SELECT id, principal, quantity, order_no, rate, buy_fee, buy_date, trade_no, {ret_tno_col} "
            f"FROM repo_trades WHERE account_id = ? AND ts_code = ? AND status = 'OPEN' AND COALESCE(order_no, '') != '' ORDER BY id ASC",
            (account_id, tc),
        ).fetchall()
        pb_rows = c.execute(
            f"SELECT id, principal, quantity, order_no, rate, return_date, return_amount, trade_no, {ret_tno_col} "
            f"FROM repo_trades WHERE account_id = ? AND ts_code = ? AND status = 'PENDING_BUY' AND COALESCE(order_no, '') != '' ORDER BY id ASC",
            (account_id, tc),
        ).fetchall()
        if not open_rows or not pb_rows:
            continue
        open_by_id = {r["id"]: r for r in open_rows}
        pb_by_id = {r["id"]: r for r in pb_rows}
        o_to_p: Dict[int, List[int]] = {}
        p_to_o: Dict[int, List[int]] = {}
        for o in open_rows:
            for p in pb_rows:
                if (o["order_no"] or "") != (p["order_no"] or ""):
                    continue
                if _repo_pair_compatible(
                    tc, o["buy_date"], p["return_date"],
                    float(o["principal"] or 0.0), float(p["principal"] or 0.0),
                    int(o["quantity"] or 0), int(p["quantity"] or 0),
                    o["order_no"] or "", p["order_no"] or "",
                    float(p["return_amount"] or 0.0),
                    float(o["rate"] or 0.0), float(p["rate"] or 0.0),
                ):
                    o_to_p.setdefault(o["id"], []).append(p["id"])
                    p_to_o.setdefault(p["id"], []).append(o["id"])
        for oid, pids in o_to_p.items():
            if len(pids) != 1:
                continue
            pid = pids[0]
            if len(p_to_o.get(pid, [])) != 1:
                continue
            o = open_by_id[oid]
            p = pb_by_id[pid]
            principal_c = to_cents(o["principal"] or 0.0)
            buy_fee_c = to_cents(o["buy_fee"] or 0.0)
            ret_amt_val = round(float(p["return_amount"] or 0.0), 2)
            ret_amt_c = to_cents(ret_amt_val)
            gross_c = ret_amt_c - principal_c
            net_c = gross_c - buy_fee_c
            ret_tno = (p["return_trade_no"] or "") or p["trade_no"] or ""
            if has_ret_tno:
                c.execute(
                    """
                    UPDATE repo_trades
                    SET return_date = ?, return_amount = ?, return_trade_no = ?,
                        gross_interest = ?, net_profit = ?, status = 'CLOSED', updated_at = ?
                    WHERE id = ?
                    """,
                    (p["return_date"], ret_amt_val, ret_tno, from_cents(gross_c), from_cents(net_c), now_ts, oid),
                )
            else:
                c.execute(
                    """
                    UPDATE repo_trades
                    SET return_date = ?, return_amount = ?,
                        gross_interest = ?, net_profit = ?, status = 'CLOSED', updated_at = ?
                    WHERE id = ?
                    """,
                    (p["return_date"], ret_amt_val, from_cents(gross_c), from_cents(net_c), now_ts, oid),
                )
            c.execute("DELETE FROM repo_trades WHERE id = ?", (pid,))
            if oid in opened_in_batch:
                opened_in_batch.discard(oid)
                summary["opened"] -= 1
            if pid in pending_in_batch:
                pending_in_batch.discard(pid)
                summary["pending_buy"] -= 1
            summary["matched"] += 1
            summary["net_profit_cents"] += net_c

    summary["net_profit"] = from_cents(summary["net_profit_cents"])
    return summary


def _write_to_db(
    account_id: str,
    transactions: List[Dict],
    capital_flows: List[Dict],
    repo_events: Optional[List[Dict]] = None,
    ipo_debits: Optional[List[Dict]] = None,
) -> Dict:
    """
    写入交易和资金流水，去重策略：
    - 交易：按 (date, ts_code, trans_type, amount, price, total_amt_cents) 分组计数，
            DB 已有 N 条相同记录时，本批次只插入超出 N 的部分。
            同一天同一股票多笔不同价格/金额的真实成交会被正确区分。
    - 资金流水：按 (date, flow_type, amount_cents) 分组计数，同上。
            同一天两笔相同金额的银证转账会被正确区分。
    """
    from collections import Counter
    from web.backend.utils import (
        LedgerConflictError,
        to_cents,
        from_cents,
        tx_cash_cents,
        invested_cost_after_sell,
        transfer_out_cost_split,
        table_columns,
    )

    inserted_tx = skipped_tx = reconciled_tx = inserted_cf = skipped_cf = 0
    reconciled_fee_delta_cents = 0

    def _tx_key(tx: Dict):
        return (
            tx["date"],
            tx["ts_code"],
            tx["trans_type"],
            tx["amount"],
            round(float(tx["price"] or 0.0), 4),
            to_cents(tx["total_amt"]),
            tx_cash_cents(tx["trans_type"], tx["total_amt"], tx.get("fee", 0.0), tx.get("stamp_tax", 0.0)),
        )

    def _cf_key(cf: Dict):
        return (cf["date"], cf["flow_type"], to_cents(cf["amount"]))

    incoming_cf_by_tag: Dict[str, Dict] = {
        cf["pair_tag"]: cf for cf in capital_flows if cf.get("pair_tag")
    }

    with get_db() as conn:
        # 先取写锁再查重与写入，杜绝并发导入竞态导致重复入账
        conn.execute("BEGIN IMMEDIATE")
        c = conn.cursor()
        c.execute("SELECT id FROM accounts WHERE id = ?", (account_id,))
        if not c.fetchone():
            from web.backend.utils import AccountNotFoundError
            raise AccountNotFoundError(f"账户 {account_id} 不存在")

        pre_tx_baselines, cash_baseline, pre_booked_tx_ids = _compute_account_baselines(c, account_id)

        # ── 防二次消费守卫：在写入/核销前核对文件内已配对扣款与库内 ipo_debits.MATCHED 归属（顺序无关） ──
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ipo_debits'").fetchone():
            _matched_deb_txs: Dict[tuple, List[tuple]] = {}
            for _mr in c.execute(
                "SELECT d.debit_date, d.raw_code, d.quantity, d.amount, d.matched_tx_id, "
                "t.date AS tx_date, t.ts_code AS tx_code, t.amount AS tx_amt "
                "FROM ipo_debits d LEFT JOIN transactions t ON t.id = d.matched_tx_id "
                "WHERE d.account_id = ? AND d.status = 'MATCHED' ORDER BY d.id",
                (account_id,),
            ).fetchall():
                _mk = (_mr["debit_date"], _mr["raw_code"] or "", int(_mr["quantity"] or 0), to_cents(_mr["amount"]))
                _matched_deb_txs.setdefault(_mk, []).append(
                    (_mr["matched_tx_id"], _mr["tx_date"], _mr["tx_code"], int(_mr["tx_amt"] or 0))
                )
            if _matched_deb_txs:
                _matched_deb_keys = set(_matched_deb_txs.keys())
                _reimport_ok_idx: set = set()
                # Pass A: 先认领幂等重导的原归属交易
                for _idx, _ptx in enumerate(transactions):
                    _pdeb = _ptx.get("_ipo_debit")
                    if not _pdeb or not _is_stock_candidate_debit(_pdeb):
                        continue
                    _dk = (_pdeb["date"], _pdeb.get("code") or "", int(_pdeb.get("qty") or 0), to_cents(_pdeb["amt"]))
                    _links = _matched_deb_txs.get(_dk)
                    if not _links:
                        continue
                    _hit = next(
                        (
                            k for k, (_, _td, _tc, _ta) in enumerate(_links)
                            if _td == _ptx.get("date") and _tc == _ptx.get("ts_code") and _ta == int(_ptx.get("amount") or 0)
                        ),
                        None,
                    )
                    if _hit is not None:
                        _links.pop(_hit)
                        _reimport_ok_idx.add(_idx)
                # Pass B: 其余企图复用已 MATCHED 扣款的新到账交易，一律剥离成本退回零成本待核对（不依赖 Pass A 剩余计数）
                for _idx, _ptx in enumerate(transactions):
                    if _idx in _reimport_ok_idx:
                        continue
                    _pdeb = _ptx.get("_ipo_debit")
                    if not _pdeb or not _is_stock_candidate_debit(_pdeb):
                        continue
                    _dk = (_pdeb["date"], _pdeb.get("code") or "", int(_pdeb.get("qty") or 0), to_cents(_pdeb["amt"]))
                    if _dk in _matched_deb_keys:
                        _ptx["total_amt"] = 0.0
                        _ptx["price"] = 0.0
                        _ptx.pop("_ipo_debit", None)

        # ── 新股/转债到账跨批次原地核销：库内已有零成本到账行、本批带成本的同笔到账 -> 原地 UPDATE（不新增交易，持股不翻倍）；
        #    库内已有带成本到账行、本批仅零成本重复到账 -> 直接视为重复跳过 ──
        from web.backend.utils import canonical_tx_orig_sig as _pre_canon_sig, table_columns as _pre_tcols
        _pre_cols = _pre_tcols(c, "transactions")
        _pre_mp = " AND COALESCE(merge_peer_id, 0) = 0" if "merge_peer_id" in _pre_cols else ""
        _pre_ph = ",".join("?" for _ in _IPO_ARRIVAL_REMARKS)
        _pre_used_ids: set = set()
        _pre_keep: List[Dict] = []
        consumed_ipo_debits: List[Tuple[Dict, int]] = []
        for _ptx in transactions:
            if (
                _ptx.get("trans_type") == "BUY"
                and (_ptx.get("remarks") or "") in _IPO_ARRIVAL_REMARKS
                and not _ptx.get("pair_tag")
                and float(_ptx.get("fee") or 0.0) == 0.0
                and int(_ptx.get("amount") or 0) > 0
            ):
                _prows = c.execute(
                    f"SELECT id, total_amt FROM transactions WHERE account_id = ? AND date = ? AND ts_code = ? "
                    f"AND trans_type = 'BUY' AND amount = ? AND pair_tag IS NULL AND COALESCE(fee, 0) = 0 "
                    f"AND remarks IN ({_pre_ph}){_pre_mp} ORDER BY id",
                    (account_id, _ptx["date"], _ptx["ts_code"], int(_ptx["amount"]), *sorted(_IPO_ARRIVAL_REMARKS)),
                ).fetchall()
                _in_total = round(float(_ptx.get("total_amt") or 0.0), 2)
                if _in_total > 0:
                    _zero = next(
                        (r for r in _prows if r["id"] not in _pre_used_ids and float(r["total_amt"] or 0.0) == 0.0),
                        None,
                    )
                    if _zero is not None:
                        _pre_used_ids.add(_zero["id"])
                        _pp = round(float(_ptx.get("price") or 0.0), 4)
                        _sets, _pv = "price = ?, total_amt = ?", [_pp, _in_total]
                        if "orig_sig" in _pre_cols:
                            _sets += ", orig_sig = ?"
                            _pv.append(_pre_canon_sig(_ptx["date"], _ptx["ts_code"], "BUY", int(_ptx["amount"]), _pp, _in_total, 0.0, 0.0))
                        _pv.append(_zero["id"])
                        c.execute(f"UPDATE transactions SET {_sets} WHERE id = ?", tuple(_pv))
                        if _ptx.get("_ipo_debit"):
                            consumed_ipo_debits.append((_ptx["_ipo_debit"], _zero["id"]))
                        reconciled_tx += 1
                        skipped_tx += 1
                        continue
                else:
                    if any(float(r["total_amt"] or 0.0) > 0.0 for r in _prows):
                        skipped_tx += 1
                        continue
            _pre_keep.append(_ptx)
        transactions = _pre_keep

        # ── 交易记录去重与多锚点保序合并写入 ──
        from web.backend.services.fx_rates import is_hk_hkd_counter
        from web.backend.utils import (
            LedgerConflictError,
            canonical_tx_orig_sig,
            resolve_effective_share_basis,
        )

        # 统一在 Python 侧用 to_cents / tx_cash_cents 精确比对（消除 SQLite ROUND 半分分歧，并把净交收分纳入精确签名）
        # 对已规范化的港股 HKD 传入行，精确匹配仅优先消费库内已规范化（price_currency='HKD'）的记录，
        # 绝不让旧版未规范化港股行抢占精确命中从而绕过回滚保护！
        _tx_cols_dedup = table_columns(c, "transactions")
        _has_sb_col = "share_basis" in _tx_cols_dedup
        _has_sv_col = "source_version" in _tx_cols_dedup
        _has_osig_col = "orig_sig" in _tx_cols_dedup
        _has_fs_col = "fee_source" in _tx_cols_dedup
        _has_est_fee_col = "est_fee" in _tx_cols_dedup
        _has_est_st_col = "est_stamp_tax" in _tx_cols_dedup
        _has_unb_col = "is_unbooked" in _tx_cols_dedup
        _sb_col_sql = "share_basis" if _has_sb_col else "NULL AS share_basis"
        _osig_col_sql = "orig_sig" if _has_osig_col else "NULL AS orig_sig"
        _fs_col_sql = "COALESCE(fee_source, 'confirmed') AS fee_source" if _has_fs_col else "'confirmed' AS fee_source"
        _est_fee_sql = "est_fee" if _has_est_fee_col else "NULL AS est_fee"
        _est_st_sql = "est_stamp_tax" if _has_est_st_col else "NULL AS est_stamp_tax"
        _unb_col_sql = "COALESCE(is_unbooked, 0) AS is_unbooked" if _has_unb_col else "0 AS is_unbooked"

        unpaired_txs = [tx for tx in transactions if not tx.get("pair_tag")]
        unpaired_base_cands: Dict[tuple, List[dict]] = {}
        est_cands_by_broad_key: Dict[tuple, List[dict]] = {}
        existing_sb_by_id: Dict[int, Optional[int]] = {}
        existing_rmk_by_id: Dict[int, str] = {}
        existing_date_by_id: Dict[int, str] = {}
        existing_is_edited_by_id: Dict[int, bool] = {}
        existing_fs_by_id: Dict[int, str] = {}
        existing_is_unbooked_by_id: Dict[int, bool] = {}
        for tx in unpaired_txs:
            if tx["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX"):
                # 权益流水（分红/红利税）跨渠道口径统一：CSV 常存 price=0/amount=0，截图/手工常存 price=total/amount=1 或每股分红，
                # 故按 (date, ts_code, trans_type) 拉取全部无 pair_tag 候选，以结算金额(total_amt)+现金影响+统一有效基数(列+备注)做去重！
                bkey = ("EQUITY", tx["date"], tx["ts_code"], tx["trans_type"])
                if bkey not in unpaired_base_cands:
                    rows_u = c.execute(f"""
                        SELECT id, total_amt, fee, stamp_tax, price_currency, remarks, {_sb_col_sql} FROM transactions
                        WHERE account_id=? AND date=? AND ts_code=? AND trans_type=?
                          AND pair_tag IS NULL
                        ORDER BY COALESCE(source_seq, id) ASC, id ASC
                    """, (account_id, tx["date"], tx["ts_code"], tx["trans_type"])).fetchall()
                    cand_list = [dict(r) for r in rows_u]
                    unpaired_base_cands[bkey] = cand_list
                    for _r in cand_list:
                        existing_sb_by_id[_r["id"]] = _r.get("share_basis")
                        existing_rmk_by_id[_r["id"]] = str(_r.get("remarks") or "")
                        existing_date_by_id[_r["id"]] = tx["date"]
                        existing_fs_by_id[_r["id"]] = "confirmed"
            else:
                bkey = (tx["date"], tx["ts_code"], tx["trans_type"], tx["amount"], round(float(tx["price"] or 0.0), 4))
                if bkey not in unpaired_base_cands:
                    rows_u = c.execute(f"""
                        SELECT id, price, amount, total_amt, fee, stamp_tax, price_currency, {_sb_col_sql}, {_osig_col_sql}, {_fs_col_sql}, {_unb_col_sql} FROM transactions
                        WHERE account_id=? AND date=? AND ts_code=? AND trans_type=?
                          AND amount=? AND ABS(price-?)<0.0001
                          AND pair_tag IS NULL
                        ORDER BY COALESCE(source_seq, id) ASC, id ASC
                    """, (account_id, *bkey)).fetchall()
                    cand_list = [dict(r) for r in rows_u]
                    unpaired_base_cands[bkey] = cand_list
                    for _r in cand_list:
                        existing_sb_by_id[_r["id"]] = _r.get("share_basis")
                        existing_date_by_id[_r["id"]] = tx["date"]
                        _fs_val = str(_r.get("fee_source") or "confirmed")
                        existing_fs_by_id[_r["id"]] = _fs_val
                        existing_is_unbooked_by_id[_r["id"]] = bool(int(_r.get("is_unbooked") or 0))
                        _row_osig = _r.get("orig_sig")
                        if _row_osig and _fs_val != "estimated":
                            _cur_sig = canonical_tx_orig_sig(
                                tx["date"], tx["ts_code"], tx["trans_type"],
                                _r.get("amount"), _r.get("price"), _r.get("total_amt"),
                                _r.get("fee"), _r.get("stamp_tax"),
                            )
                            existing_is_edited_by_id[_r["id"]] = (_row_osig != _cur_sig)
                        else:
                            existing_is_edited_by_id[_r["id"]] = False
                if _has_fs_col and tx["trans_type"] in ("BUY", "SELL"):
                    ekey = (tx["date"], tx["ts_code"], tx["trans_type"], abs(int(tx["amount"] or 0)))
                    if ekey not in est_cands_by_broad_key:
                        rows_e = c.execute(f"""
                            SELECT id, price, amount, total_amt, fee, stamp_tax, price_currency, fx_rate, {_est_fee_sql}, {_est_st_sql}, {_unb_col_sql}
                            FROM transactions
                            WHERE account_id=? AND date=? AND ts_code=? AND trans_type=?
                              AND ABS(amount)=? AND pair_tag IS NULL
                              AND COALESCE(fee_source, 'confirmed') = 'estimated'
                            ORDER BY COALESCE(source_seq, id) ASC, id ASC
                        """, (account_id, *ekey)).fetchall()
                        est_cands_by_broad_key[ekey] = [dict(r) for r in rows_e]

        def _tx_exact_pool_key(tx: Dict):
            if tx["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX"):
                return (
                    "EQUITY",
                    tx["date"],
                    tx["ts_code"],
                    tx["trans_type"],
                    to_cents(tx["total_amt"]),
                    tx_cash_cents(tx["trans_type"], tx["total_amt"], tx.get("fee", 0.0), tx.get("stamp_tax", 0.0)),
                )
            is_hk_norm = tx.get("price_currency") == "HKD" and tx["trans_type"] in ("BUY", "SELL", "RIGHTS")
            return (_tx_key(tx), is_hk_norm)

        def _norm_share_basis(tx: Dict) -> Optional[int]:
            if tx.get("trans_type") not in ("DIVIDEND", "DIVIDEND_TAX"):
                return None
            eff_sb, sb_conf = resolve_effective_share_basis(tx.get("share_basis"), tx.get("remarks"))
            if sb_conf:
                conn.rollback()
                raise LedgerConflictError(
                    f"{tx['date']} {tx['ts_code']} 导入流水中的持股基数与备注基数标注冲突，已整批回滚，请人工核对"
                )
            return eff_sb

        existing_rows_by_key: Dict[tuple, List[int]] = {}
        existing_edited_rows_by_key: Dict[tuple, List[int]] = {}
        for pool_key in Counter(_tx_exact_pool_key(tx) for tx in unpaired_txs):
            if pool_key[0] == "EQUITY":
                _, date, ts_code, trans_type, amt_cents, net_cents = pool_key
                bkey = ("EQUITY", date, ts_code, trans_type)
                existing_rows_by_key[pool_key] = [
                    r["id"] for r in unpaired_base_cands.get(bkey, [])
                    if to_cents(r["total_amt"]) == amt_cents
                    and tx_cash_cents(trans_type, r["total_amt"], r["fee"], r["stamp_tax"]) == net_cents
                ]
            else:
                key, is_hk_norm = pool_key
                date, ts_code, trans_type, amount, price, amt_cents, net_cents = key
                bkey = (date, ts_code, trans_type, amount, price)
                all_matching = [
                    r["id"] for r in unpaired_base_cands.get(bkey, [])
                    if to_cents(r["total_amt"]) == amt_cents
                    and tx_cash_cents(trans_type, r["total_amt"], r["fee"], r["stamp_tax"]) == net_cents
                    and (not is_hk_norm or str(r.get("price_currency") or "").strip().upper() == "HKD")
                    and not (
                        _has_fs_col
                        and trans_type in ("BUY", "SELL")
                        and existing_fs_by_id.get(r["id"]) == "estimated"
                    )
                ]
                existing_rows_by_key[pool_key] = sorted(
                    [cid for cid in all_matching if not existing_is_edited_by_id.get(cid, False)],
                    key=lambda cid: 1 if existing_is_unbooked_by_id.get(cid, False) else 0,
                )
                existing_edited_rows_by_key[pool_key] = [
                    cid for cid in all_matching if existing_is_edited_by_id.get(cid, False)
                ]

        # 预采集未规范化的存量旧版港股记录（仅匹配 price_currency IS NULL 或 != 'HKD'，绝不覆盖已规范化拆单）
        pre_existing_hk_by_sig: Dict[tuple, List[dict]] = {}
        for tx in unpaired_txs:
            if tx.get("price_currency") == "HKD" and tx["trans_type"] in ("BUY", "SELL", "RIGHTS"):
                hsig = (tx["date"], tx["ts_code"], tx["trans_type"], tx["amount"], round(float(tx["price"] or 0.0), 4))
                if hsig not in pre_existing_hk_by_sig:
                    rows_hk = c.execute("""
                        SELECT id, price, total_amt, fee, stamp_tax, price_currency FROM transactions
                        WHERE account_id=? AND date=? AND ts_code=? AND trans_type=?
                          AND amount=? AND ABS(price-?)<0.0001 AND pair_tag IS NULL
                          AND (price_currency IS NULL OR UPPER(price_currency) != 'HKD')
                        ORDER BY id ASC
                    """, (account_id, *hsig)).fetchall()
                    pre_existing_hk_by_sig[hsig] = [dict(r) for r in rows_hk]

        # 多阶段预分配无 pair_tag 交易的去重命中（解耦批次行顺序，防止旧版 HEAD 华林港股/非港股行抢占精确命中或被重复入账）：
        # 1a) 非权益未修订存量行按精确 _tx_key 消费（港股仅限已规范化 price_currency='HKD' 记录）；
        # 1b) 经 PUT 修订过费税/价格/日期的新版存量行按不可变 orig_sig 原始导入签名 1-对-1 命中（重导原文件不重复扣款）；
        # 1c) 若剩余未命中入参撞上未消费的已修订存量行现值，身份不可区分（无法区分改后原单与独立新单），409 回滚；
        #     分红/红利税统一使用 resolve_effective_share_basis(列+备注) 按已知基数分别计数，非正列值视为未知、冲突证据 409 回滚；
        # 2) 港股旧版 1-对-1 规范化 + 歧义回滚；
        # 3) 华林旧版（afb6aa0，source_version<2）A 股/非港股联合去重。
        pre_exact_match_by_idx: Dict[int, int] = {}
        pre_sb_backfill_by_idx: Dict[int, int] = {}
        pre_hk_legacy_match_by_idx: Dict[int, int] = {}
        pre_alloc_tx_ids: set = set()
        _temp_existing_by_key = {k: list(v) for k, v in existing_rows_by_key.items()}
        _equity_pools_by_pk: Dict[tuple, List[int]] = {}
        for _ti, _tx in enumerate(transactions):
            if _tx.get("pair_tag"):
                continue
            _pk = _tx_exact_pool_key(_tx)
            if _tx["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX"):
                _equity_pools_by_pk.setdefault(_pk, []).append(_ti)
                continue
            _elist = _temp_existing_by_key.get(_pk) or []
            while _elist:
                _cid = _elist.pop(0)
                if _cid not in pre_alloc_tx_ids:
                    pre_alloc_tx_ids.add(_cid)
                    pre_exact_match_by_idx[_ti] = _cid
                    break

        # Pass 1b: 不可变原始导入签名 orig_sig 1-对-1 匹配（先按批去重收集全部待查签名，再分批 IN 查询，
        #   配合 idx_transactions_account_orig_sig 索引彻底消除写锁内逐行全表扫描）：
        #   - Wave-2 精确原签名 (_w2_osig) 匹配任意来源版本（含经 PUT 改费/改期的 Wave-2 成交）；
        #   - 旧版华林 A 股签名 (_leg_osig) 与旧版港股通签名 (_leg_hk_osig) 严格仅匹配 source_version < 2 的旧存量行，
        #     绝不让旧签名误吞独立的 Wave-2 异费拆单！
        #   - 命中旧版港股通已改期/已修订原签名（历史未保存真实人民币交收）时，立即 409 回滚保留已修订记录，防重复入账！
        legacy_osig_alloc_ids: set = set()
        if _has_osig_col:
            _sv_sel_1b = "COALESCE(source_version, 0) AS source_version" if _has_sv_col else "0 AS source_version"
            _tx_osig_plan: List[tuple] = []
            _all_needed_osigs: set = set()
            for _ti, _tx in enumerate(transactions):
                if _tx.get("pair_tag") or _ti in pre_exact_match_by_idx:
                    continue
                if _tx["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX"):
                    continue
                _w2_osig = canonical_tx_orig_sig(
                    _tx["date"], _tx["ts_code"], _tx["trans_type"],
                    _tx["amount"], _tx["price"], _tx["total_amt"],
                    _tx.get("fee", 0.0), _tx.get("stamp_tax", 0.0),
                )
                _lookup_specs = [(_w2_osig, False)]
                _all_needed_osigs.add(_w2_osig)
                _ls_1b = _tx.get("_legacy_hl_sig")
                if _ls_1b:
                    _lp1, _lt1, _lf1, _lst1 = _ls_1b
                    _leg_osig = canonical_tx_orig_sig(
                        _tx["date"], _tx["ts_code"], _tx["trans_type"],
                        _tx["amount"], _lp1, _lt1, _lf1, _lst1,
                    )
                    if _leg_osig != _w2_osig:
                        _lookup_specs.append((_leg_osig, True))
                        _all_needed_osigs.add(_leg_osig)
                _leg_hk_osig = None
                _lhk_1b = _tx.get("_legacy_hk_sig")
                if _lhk_1b:
                    _lhp1, _lht1, _lhf1, _lhst1 = _lhk_1b
                    _leg_hk_osig = canonical_tx_orig_sig(
                        _tx["date"], _tx["ts_code"], _tx["trans_type"],
                        _tx["amount"], _lhp1, _lht1, _lhf1, _lhst1,
                    )
                    _all_needed_osigs.add(_leg_hk_osig)
                _tx_osig_plan.append((_ti, _tx, _lookup_specs, _leg_hk_osig))

            _osig_all_rows: Dict[str, List[dict]] = {}
            _osig_leg_rows: Dict[str, List[dict]] = {}
            _osig_est_rows: Dict[str, List[dict]] = {}
            if _all_needed_osigs:
                _sorted_osigs = sorted(_all_needed_osigs)
                _chunk_size = 500
                for _ci in range(0, len(_sorted_osigs), _chunk_size):
                    _chunk = _sorted_osigs[_ci : _ci + _chunk_size]
                    _ph_os = ",".join("?" for _ in _chunk)
                    for _r in c.execute(
                        f"SELECT id, date, ts_code, trans_type, amount, price, orig_sig, {_sv_sel_1b}, {_fs_col_sql}, {_unb_col_sql} FROM transactions "
                        f"WHERE account_id = ? AND orig_sig IN ({_ph_os}) AND pair_tag IS NULL "
                        "ORDER BY COALESCE(source_seq, id) ASC, id ASC",
                        (account_id, *_chunk),
                    ).fetchall():
                        _rd = dict(_r)
                        _os_val = _rd["orig_sig"]
                        if str(_rd.get("fee_source") or "confirmed") == "estimated":
                            _osig_est_rows.setdefault(_os_val, []).append(_rd)
                            continue
                        _osig_all_rows.setdefault(_os_val, []).append(_rd)
                        if (not _has_sv_col) or int(_rd.get("source_version") or 0) < 2:
                            _osig_leg_rows.setdefault(_os_val, []).append(_rd)

            for _ti, _tx, _lookup_specs, _leg_hk_osig in _tx_osig_plan:
                _matched_1b = False
                for _cand_osig, _leg_only in _lookup_specs:
                    _cands_1b = (_osig_leg_rows if _leg_only else _osig_all_rows).get(_cand_osig) or []
                    for _orow in _cands_1b:
                        _oid = _orow["id"]
                        if _oid not in pre_alloc_tx_ids:
                            pre_alloc_tx_ids.add(_oid)
                            pre_exact_match_by_idx[_ti] = _oid
                            existing_date_by_id[_oid] = str(_orow["date"] or "")
                            if int(_orow.get("source_version") or 0) < 2:
                                legacy_osig_alloc_ids.add(_oid)
                            _matched_1b = True
                            break
                    if _matched_1b:
                        break
                if _matched_1b:
                    continue
                if _has_fs_col:
                    _est_osig_hits = [
                        _er for _er in (_osig_est_rows.get(_lookup_specs[0][0]) or [])
                        if _er["id"] not in pre_alloc_tx_ids
                    ]
                    for _er in _est_osig_hits:
                        _er_changed_identity = (
                            str(_er.get("date") or "") != str(_tx["date"])
                            or str(_er.get("ts_code") or "") != str(_tx["ts_code"])
                            or str(_er.get("trans_type") or "") != str(_tx["trans_type"])
                            or abs(int(_er.get("amount") or 0)) != abs(int(_tx["amount"] or 0))
                            or abs(float(_er.get("price") or 0.0) - float(_tx["price"] or 0.0)) >= 0.001
                        )
                        if _er_changed_identity:
                            conn.rollback()
                            raise LedgerConflictError(
                                f"{_tx['date']} {_tx['ts_code']} 原始签名命中已人工改期/改价/改量的暂估记录 #{_er['id']}"
                                f"（现值 {str(_er.get('date') or '')} 价¥{float(_er.get('price') or 0):.3f}×{abs(int(_er.get('amount') or 0))}股），"
                                f"无法安全区分归属，已整批回滚，请先人工核对"
                            )
                # 港股通旧版原签名检查（覆盖升级后改期/修订的 afb6aa0 港股通成交，命中不可自动核验旧交收即 409 回滚）
                if _leg_hk_osig:
                    _hk_orig_hits = [
                        _orow for _orow in (_osig_leg_rows.get(_leg_hk_osig) or [])
                        if _orow["id"] not in pre_alloc_tx_ids
                    ]
                    if _hk_orig_hits:
                        conn.rollback()
                        raise LedgerConflictError(
                            f"{_tx['date']} {_tx['ts_code']} 命中经修订的旧版未规范化港股通存量记录（历史未保存真实人民币交收），"
                            f"已整批回滚并保留已修订成交，请先人工核对"
                        )

        # Pass 1c: 若未命中的入参撞上未消费的已修订存量行现值（或与旧版 source_version<2 的 orig_sig 命中行发生争用），
        # 身份不可区分（无法区分改后原单与独立新单），409 回滚！
        for _ti, _tx in enumerate(transactions):
            if _tx.get("pair_tag") or _ti in pre_exact_match_by_idx:
                continue
            if _tx["trans_type"] in ("DIVIDEND", "DIVIDEND_TAX"):
                continue
            _pk = _tx_exact_pool_key(_tx)
            _contended_edited = [
                cid for cid in (existing_edited_rows_by_key.get(_pk) or [])
                if cid not in pre_alloc_tx_ids or cid in legacy_osig_alloc_ids
            ]
            if _contended_edited:
                _erow = c.execute(
                    "SELECT id, price, amount, fee, stamp_tax FROM transactions WHERE id = ?",
                    (_contended_edited[0],),
                ).fetchone()
                _db_detail = (
                    f"库内记录 #{_erow['id']}（价 ¥{float(_erow['price'] or 0):.3f} × {abs(int(_erow['amount'] or 0))}股，"
                    f"佣金 ¥{float(_erow['fee'] or 0):.2f}/印花税 ¥{float(_erow['stamp_tax'] or 0):.2f}）"
                    if _erow else f"库内记录 #{_contended_edited[0]}"
                )
                _inc_detail = (
                    f"券商流水（价 ¥{float(_tx['price'] or 0):.3f} × {abs(int(_tx['amount'] or 0))}股，"
                    f"佣金 ¥{float(_tx.get('fee') or 0):.2f}/印花税 ¥{float(_tx.get('stamp_tax') or 0):.2f}）"
                )
                conn.rollback()
                raise LedgerConflictError(
                    f"{_tx['date']} {_tx['ts_code']} 存在经手工修订后与当前导入成交现值重合的历史记录（原始导入签名不同或旧版记录存在争用），"
                    f"无法安全区分是已修订原单还是独立新成交，已整批回滚，请先人工核对。\n{_db_detail} vs {_inc_detail}"
                )

        # Pass 1d: 暂估单（fee_source='estimated'）1-对-1 唯一核销（按容差 <0.001 连通分量判重，杜绝跨 round(price, 3) 边界误占）：
        # 仅当同一 (date, ts_code, trans_type, abs(amount)) 内连通分量严格为 1 入参 : 1 未入账禁止外暂估单时原地核销转正；
        # 任何多对一 / 一对多 / 多对多容差重叠或命中 is_unbooked=1 一律保守 409 回滚，绝不跨单误配或影响 confirmed 拆单。
        pre_est_reconcile_by_idx: Dict[int, dict] = {}
        if _has_fs_col:
            _est_broad_groups: Dict[tuple, List[int]] = {}
            for _ti, _tx in enumerate(transactions):
                if _tx.get("pair_tag") or _ti in pre_exact_match_by_idx:
                    continue
                if _tx["trans_type"] not in ("BUY", "SELL"):
                    continue
                _bkey_est = (
                    _tx["date"],
                    _tx["ts_code"],
                    _tx["trans_type"],
                    abs(int(_tx["amount"] or 0)),
                )
                _est_broad_groups.setdefault(_bkey_est, []).append(_ti)
            for _bkey_est, _inc_idxs in _est_broad_groups.items():
                _edt, _ecode, _etype, _eamt_abs = _bkey_est
                _avail_est = [
                    r for r in (est_cands_by_broad_key.get(_bkey_est) or [])
                    if r["id"] not in pre_alloc_tx_ids
                ]
                if not _avail_est:
                    continue
                _adj_l: Dict[int, List[int]] = {i: [] for i in range(len(_inc_idxs))}
                _adj_r: Dict[int, List[int]] = {j: [] for j in range(len(_avail_est))}
                for li, _ti in enumerate(_inc_idxs):
                    _p_inc = float(transactions[_ti]["price"] or 0.0)
                    for ri, _er in enumerate(_avail_est):
                        if abs(float(_er["price"] or 0.0) - _p_inc) < 0.001:
                            _adj_l[li].append(ri)
                            _adj_r[ri].append(li)

                _vis_l: set[int] = set()
                _vis_r: set[int] = set()
                for li_start in range(len(_inc_idxs)):
                    if li_start in _vis_l or not _adj_l[li_start]:
                        continue
                    _comp_l: List[int] = []
                    _comp_r: List[int] = []
                    _bfs_q = [("L", li_start)]
                    _vis_l.add(li_start)
                    while _bfs_q:
                        _side, _node = _bfs_q.pop(0)
                        if _side == "L":
                            _comp_l.append(_node)
                            for _rn in _adj_l[_node]:
                                if _rn not in _vis_r:
                                    _vis_r.add(_rn)
                                    _bfs_q.append(("R", _rn))
                        else:
                            _comp_r.append(_node)
                            for _ln in _adj_r[_node]:
                                if _ln not in _vis_l:
                                    _vis_l.add(_ln)
                                    _bfs_q.append(("L", _ln))
                    if any(int(_avail_est[rn].get("is_unbooked") or 0) == 1 for rn in _comp_r):
                        _unb_er = next(_avail_est[rn] for rn in _comp_r if int(_avail_est[rn].get("is_unbooked") or 0) == 1)
                        conn.rollback()
                        raise LedgerConflictError(
                            f"{_edt} {_ecode} 命中异常未入账(is_unbooked=1)的暂估记录 #{_unb_er['id']}，"
                            f"无法自动核销转正，已整批回滚，请先人工核对"
                        )
                    if len(_comp_l) == 1 and len(_comp_r) == 1:
                        _ti_match = _inc_idxs[_comp_l[0]]
                        _er_match = _avail_est[_comp_r[0]]
                        pre_alloc_tx_ids.add(_er_match["id"])
                        pre_est_reconcile_by_idx[_ti_match] = _er_match
                    else:
                        _db_desc = "；".join(
                            f"#{_avail_est[rn]['id']}(价¥{float(_avail_est[rn]['price'] or 0):.4f}×{_eamt_abs}股,"
                            f"估佣¥{float(_avail_est[rn]['fee'] or 0):.2f}/估税¥{float(_avail_est[rn]['stamp_tax'] or 0):.2f})"
                            for rn in _comp_r[:3]
                        )
                        _inc_desc = "；".join(
                            f"(价¥{float(transactions[_inc_idxs[ln]]['price'] or 0):.4f}×{_eamt_abs}股,"
                            f"佣¥{float(transactions[_inc_idxs[ln]].get('fee') or 0):.2f}/税¥{float(transactions[_inc_idxs[ln]].get('stamp_tax') or 0):.2f})"
                            for ln in _comp_l[:3]
                        )
                        conn.rollback()
                        raise LedgerConflictError(
                            f"{_edt} {_ecode} 存在多笔同日同价(容差内)同量暂估记录或流水，无法唯一 1-对-1 核销税费，已整批回滚，请人工核对。\n"
                            f"库内暂估记录：{_db_desc}\n"
                            f"券商流水记录：{_inc_desc}"
                        )

        # 权益行（DIVIDEND / DIVIDEND_TAX）统一使用 resolve_effective_share_basis(列+备注) 精确分配 + 未知基数唯一补写
        for _pk, _inc_list in _equity_pools_by_pk.items():
            _db_ids = [cid for cid in (existing_rows_by_key.get(_pk) or []) if cid not in pre_alloc_tx_ids]
            _db_by_sb: Dict[int, List[int]] = {}
            _db_null: List[int] = []
            for _cid in _db_ids:
                _raw_db_sb = existing_sb_by_id.get(_cid)
                _raw_db_rmk = existing_rmk_by_id.get(_cid, "")
                _db_sb, _db_conf = resolve_effective_share_basis(_raw_db_sb, _raw_db_rmk)
                if _db_conf:
                    _sample_tx = transactions[_inc_list[0]]
                    conn.rollback()
                    raise LedgerConflictError(
                        f"{_sample_tx['date']} {_sample_tx['ts_code']} 存量分红/红利税记录 #{_cid} 的列持股基数与备注基数标注冲突，"
                        f"已整批回滚，请先人工核对历史流水"
                    )
                if _db_sb is not None:
                    _db_by_sb.setdefault(_db_sb, []).append(_cid)
                else:
                    _db_null.append(_cid)

            _inc_by_sb: Dict[int, List[int]] = {}
            _inc_null: List[int] = []
            for _ti in _inc_list:
                _isb = _norm_share_basis(transactions[_ti])
                if _isb is not None:
                    _inc_by_sb.setdefault(_isb, []).append(_ti)
                else:
                    _inc_null.append(_ti)

            # Step 1: 已知有效基数（含列值与备注 [SHARES:N]）严格按相同基数 1-对-1 匹配（不同基数绝不互吞）
            _rem_inc_known: List[int] = []
            for _sb_val, _idxs in _inc_by_sb.items():
                _dlist = _db_by_sb.get(_sb_val, [])
                _matched_n = min(len(_idxs), len(_dlist))
                for _k in range(_matched_n):
                    _cid = _dlist.pop(0)
                    _ti_m = _idxs[_k]
                    pre_alloc_tx_ids.add(_cid)
                    pre_exact_match_by_idx[_ti_m] = _cid
                    # 若存量行是通过备注 [SHARES:N] 命中且 share_basis 列本身非正/为空，顺带规范化落列
                    _col_sb_cur = existing_sb_by_id.get(_cid)
                    if _has_sb_col and (_col_sb_cur is None or int(_col_sb_cur or 0) <= 0):
                        pre_sb_backfill_by_idx[_ti_m] = _sb_val
                if _matched_n < len(_idxs):
                    _rem_inc_known.extend(_idxs[_matched_n:])

            # Step 2: 剩余已知基数入参 vs 存量未知有效基数旧行（仅关系唯一时匹配并补写，否则 409 回滚）
            if _rem_inc_known and _db_null:
                _rem_sbs = {_norm_share_basis(transactions[_i]) for _i in _rem_inc_known}
                if (
                    not _inc_null
                    and len(_rem_sbs) == 1
                    and (len(_db_null) == 1 or len(_db_null) == len(_rem_inc_known))
                ):
                    _uniq_sb = next(iter(_rem_sbs))
                    _bf_n = min(len(_rem_inc_known), len(_db_null))
                    for _k in range(_bf_n):
                        _cid = _db_null.pop(0)
                        _ti = _rem_inc_known[_k]
                        pre_alloc_tx_ids.add(_cid)
                        pre_exact_match_by_idx[_ti] = _cid
                        if _has_sb_col and _uniq_sb is not None:
                            pre_sb_backfill_by_idx[_ti] = _uniq_sb
                else:
                    _sample_tx = transactions[_rem_inc_known[0]]
                    conn.rollback()
                    raise LedgerConflictError(
                        f"{_sample_tx['date']} {_sample_tx['ts_code']} 存在同日同额但扣税/分红持股基数无法唯一对应的存量记录，"
                        f"已整批回滚，请先人工核对历史流水"
                    )

            # Step 3: 无基数入参（如未带股数的旧格式券商表）按剩余未分配存量行去重（优先消费 NULL 行，绝不覆盖已有基数）
            if _inc_null:
                _rem_db_for_null = list(_db_null)
                for _dlist in _db_by_sb.values():
                    _rem_db_for_null.extend(_dlist)
                for _ti in _inc_null:
                    while _rem_db_for_null:
                        _cid = _rem_db_for_null.pop(0)
                        if _cid not in pre_alloc_tx_ids:
                            pre_alloc_tx_ids.add(_cid)
                            pre_exact_match_by_idx[_ti] = _cid
                            break

        # Pass 1: 仅对可核验真实人民币净交收的未规范化旧港股行做 1-对-1 规范化
        import math as _math
        for _ti, _tx in enumerate(transactions):
            if _tx.get("pair_tag") or _ti in pre_exact_match_by_idx or _ti in pre_est_reconcile_by_idx:
                continue
            if _tx.get("price_currency") == "HKD" and _tx["trans_type"] in ("BUY", "SELL", "RIGHTS"):
                _nt = round(float(_tx["total_amt"] or 0.0), 2)
                _nf = round(float(_tx["fee"] or 0.0), 2)
                _ns = round(float(_tx["stamp_tax"] or 0.0), 2)
                _nnet = tx_cash_cents(_tx["trans_type"], _nt, _nf, _ns)
                _qty_abs = abs(int(_tx["amount"] or 0))
                # HEAD 先用未舍入原价算 total_amt 再把单价四舍五入到 4 位小数（±0.00005/股），叠加分位舍入 ±1 分；
                # 凡落入 [stored_price*qty ± (ceil(0.00005*qty*100) + 1)分] 区间的旧行均可能源自 HEAD 公式而非真实人民币交收。
                _head_round_tol_cents = _math.ceil(0.00005 * _qty_abs * 100) + 1
                _hsig = (_tx["date"], _tx["ts_code"], _tx["trans_type"], _tx["amount"], round(float(_tx["price"] or 0.0), 4))
                for _cr in pre_existing_hk_by_sig.get(_hsig, []):
                    if _cr["id"] in pre_alloc_tx_ids:
                        continue
                    _old_tot_cents = to_cents(_cr["total_amt"])
                    _old_price = float(_cr["price"] if _cr.get("price") is not None else (_tx["price"] or 0.0))
                    _nominal_hkd_cents = to_cents(_old_price * _qty_abs)
                    if abs(_old_tot_cents - _nominal_hkd_cents) <= _head_round_tol_cents:
                        continue
                    # 仅当旧行人民币本金、费用、印花税与净交收均按分完全一致时，才做原地元数据归一化（绝不改写金额/吞掉同净额异本金的独立成交）
                    if (
                        _old_tot_cents == to_cents(_nt)
                        and to_cents(_cr["fee"]) == to_cents(_nf)
                        and to_cents(_cr["stamp_tax"]) == to_cents(_ns)
                        and tx_cash_cents(_tx["trans_type"], _cr["total_amt"], _cr["fee"], _cr["stamp_tax"]) == _nnet
                    ):
                        pre_alloc_tx_ids.add(_cr["id"])
                        pre_hk_legacy_match_by_idx[_ti] = _cr["id"]
                        break

        # Pass 2: 任何仍未命中的港股行若撞上未消费的同签旧版未规范化港股行，立即回滚拒绝重复入账
        for _ti, _tx in enumerate(transactions):
            if _tx.get("pair_tag") or _ti in pre_exact_match_by_idx or _ti in pre_est_reconcile_by_idx or _ti in pre_hk_legacy_match_by_idx:
                continue
            if _tx.get("price_currency") == "HKD" and _tx["trans_type"] in ("BUY", "SELL", "RIGHTS"):
                _hsig = (_tx["date"], _tx["ts_code"], _tx["trans_type"], _tx["amount"], round(float(_tx["price"] or 0.0), 4))
                _unmatched_legacy = [
                    _cr for _cr in pre_existing_hk_by_sig.get(_hsig, [])
                    if _cr["id"] not in pre_alloc_tx_ids
                ]
                if _unmatched_legacy:
                    _u0 = _unmatched_legacy[0]
                    conn.rollback()
                    raise LedgerConflictError(
                        f"{_tx['date']} {_tx['ts_code']} 存在同日同价同量的旧版未规范化港股记录（历史未保存真实人民币净交收），"
                        f"无法安全区分重复导入与拆单，已整批回滚，请先核对或删除旧港股记录后重新导入。\n"
                        f"库内记录 #{_u0['id']}（价 ¥{float(_u0['price'] or 0):.3f}，总金额 ¥{float(_u0['total_amt'] or 0):.2f}，"
                        f"佣金 ¥{float(_u0['fee'] or 0):.2f}/印花税 ¥{float(_u0['stamp_tax'] or 0):.2f}）"
                        f" vs 券商流水（价 ¥{float(_tx['price'] or 0):.3f}，总金额 ¥{float(_tx['total_amt'] or 0):.2f}，"
                        f"佣金 ¥{float(_tx.get('fee') or 0):.2f}/印花税 ¥{float(_tx.get('stamp_tax') or 0):.2f}）"
                    )

        # Pass 2b: 华林旧版（afb6aa0）A 股/非港股成交兼容去重（如卖出负数股数导致旧版写入 total_amt=abs(fund_chg) 或旧版未吸收杂费）：
        # 两步联合校验：
        #   Pass 2b-1: 先全组校验精确旧签名（含检测是否与新版精确匹配争用同一存量行，如争用立即 422 回滚；否则按完整旧签名 1-对-1 分配）；
        #   Pass 2b-2: 所有完整旧签名分配完毕后，再对仍未命中的旧签名入参检查剩余未分配存量行是否存在同本金异费税歧义！
        pre_hl_legacy_match_by_idx: Dict[int, int] = {}
        _hl_legacy_groups: Dict[tuple, List[int]] = {}
        _hl_cand_cache: Dict[tuple, List[dict]] = {}
        for _ti, _tx in enumerate(transactions):
            if _tx.get("pair_tag") or _ti in pre_exact_match_by_idx or _ti in pre_est_reconcile_by_idx or _ti in pre_hk_legacy_match_by_idx:
                continue
            _ls = _tx.get("_legacy_hl_sig")
            if not _ls:
                continue
            _lp, _lt, _lf, _lst = _ls
            _gkey = (
                _tx["date"],
                _tx["ts_code"],
                _tx["trans_type"],
                int(_tx["amount"] or 0),
                round(float(_lp), 4),
                to_cents(_lt),
                to_cents(_lf),
                to_cents(_lst),
            )
            _hl_legacy_groups.setdefault(_gkey, []).append(_ti)

        _hl_sv_filter = " AND COALESCE(source_version, 0) < 2" if _has_sv_col else ""
        _hl_fs_filter = " AND COALESCE(fee_source, 'confirmed') != 'estimated'" if _has_fs_col else ""

        def _get_hl_cands(_bkey_hl: tuple) -> List[dict]:
            if _bkey_hl not in _hl_cand_cache:
                _hl_cand_cache[_bkey_hl] = [
                    dict(r) for r in c.execute(f"""
                        SELECT id, total_amt, fee, stamp_tax FROM transactions
                        WHERE account_id=? AND date=? AND ts_code=? AND trans_type=?
                          AND amount=? AND ABS(price-?)<0.0001 AND pair_tag IS NULL
                          {_hl_sv_filter} {_hl_fs_filter}
                        ORDER BY COALESCE(source_seq, id) ASC, id ASC
                    """, (account_id, *_bkey_hl)).fetchall()
                ]
            return _hl_cand_cache[_bkey_hl]

        # Pass 2b-1: 完整旧签名精确匹配与精确匹配争用检测（仅针对 source_version < 2 的旧版存量行）
        for _gkey, _inc_idxs in _hl_legacy_groups.items():
            _gdt, _gcode, _gtype, _gamt, _gprice, _gtot_c, _gfee_c, _gst_c = _gkey
            _all_cands = _get_hl_cands((_gdt, _gcode, _gtype, _gamt, _gprice))
            _all_exact_leg = [
                r for r in _all_cands
                if to_cents(r["total_amt"]) == _gtot_c
                and to_cents(r["fee"]) == _gfee_c
                and to_cents(r["stamp_tax"]) == _gst_c
            ]
            # 争用守卫：若存量旧行既符合本笔旧版签名又已被另一笔入参通过精确匹配抢占，身份不可区分，整批回滚！
            if any(r["id"] in pre_alloc_tx_ids for r in _all_exact_leg):
                conn.rollback()
                raise LedgerConflictError(
                    f"{_gdt} {_gcode} 存在与新版精确匹配争用同一存量记录的旧版华林成交（无法区分哪笔为既有旧记录），"
                    f"已整批回滚防止重复入账或漏记，请先人工核对历史流水"
                )
            if _all_exact_leg:
                _inc_w2_keys = {_tx_key(transactions[_i]) for _i in _inc_idxs}
                if len(_all_exact_leg) == len(_inc_idxs) and len(_inc_w2_keys) == 1:
                    for _i, _cr in zip(_inc_idxs, _all_exact_leg):
                        pre_alloc_tx_ids.add(_cr["id"])
                        pre_hl_legacy_match_by_idx[_i] = _cr["id"]
                else:
                    conn.rollback()
                    raise LedgerConflictError(
                        f"{_gdt} {_gcode} 存在旧版华林格式成交记录但条数或金额与当前文件无法唯一 1-对-1 对应，"
                        f"已整批回滚防止重复入账，请先人工核对历史流水"
                    )

        # Pass 2b-2: 所有完整旧签名分配后，检查剩余未匹配旧签名入参针对旧版存量行（source_version < 2）的宽签名歧义与 Phase 1 争用：
        # 1) Wave 2 正式入账行（source_version >= 2）已由 _get_hl_cands 排除，绝不误伤合法异费拆单；
        # 2) 旧版存量行（含经旧版/新版 PUT 改费并重算本金为 price*qty 的负股数旧卖单，其 source_version 保持 0）：
        #    同时核对旧签名本金 (_gtot_c) 与重算本金 (w2_tot_cents)，遇未分配或被 Phase 1 抢占且费税不同一律 409 回滚！
        _hl_exact_alloc_ids = set(pre_hl_legacy_match_by_idx.values())
        for _gkey, _inc_idxs in _hl_legacy_groups.items():
            _unmatched_idxs = [_i for _i in _inc_idxs if _i not in pre_hl_legacy_match_by_idx]
            if not _unmatched_idxs:
                continue
            _gdt, _gcode, _gtype, _gamt, _gprice, _gtot_c, _gfee_c, _gst_c = _gkey
            _w2_tot_cents_set = {to_cents(transactions[_i]["total_amt"]) for _i in _unmatched_idxs}
            _rem_broad = [
                r for r in _get_hl_cands((_gdt, _gcode, _gtype, _gamt, _gprice))
                if (to_cents(r["total_amt"]) == _gtot_c or to_cents(r["total_amt"]) in _w2_tot_cents_set)
                and r["id"] not in _hl_exact_alloc_ids
                and (
                    r["id"] not in pre_alloc_tx_ids
                    or any(
                        to_cents(r["total_amt"]) != to_cents(transactions[_i]["total_amt"])
                        or to_cents(r["fee"]) != to_cents(transactions[_i]["fee"])
                        or to_cents(r["stamp_tax"]) != to_cents(transactions[_i]["stamp_tax"])
                        for _i in _unmatched_idxs
                    )
                )
            ]
            if _rem_broad:
                _rb0 = _rem_broad[0]
                _it0 = transactions[_unmatched_idxs[0]]
                conn.rollback()
                raise LedgerConflictError(
                    f"{_gdt} {_gcode} 存在同日同价同量且本金与旧版华林成交吻合的旧存量记录（费税存在差异或与新版精确匹配争用），"
                    f"无法安全区分重复导入与新成交，已整批回滚，请先人工核对。\n"
                    f"库内记录 #{_rb0['id']}（本金 ¥{float(_rb0['total_amt'] or 0):.2f}，佣金 ¥{float(_rb0['fee'] or 0):.2f}/印花税 ¥{float(_rb0['stamp_tax'] or 0):.2f}）"
                    f" vs 券商流水（本金 ¥{float(_it0['total_amt'] or 0):.2f}，佣金 ¥{float(_it0.get('fee') or 0):.2f}/印花税 ¥{float(_it0.get('stamp_tax') or 0):.2f}）"
                )

        # 按日期收集「已匹配旧行 ID」与「新插入行 ID」，随后与库内全部旧行按多锚点安全合并赋 source_seq
        def _resolve_tx_currency_and_fx(
            tx_dict: Dict, tx_code: str, tx_type: str, tx_price: float, tx_amt: int, tx_total: float
        ) -> tuple[str, float]:
            if tx_dict.get("price_currency"):
                return str(tx_dict["price_currency"]).strip().upper(), float(tx_dict.get("fx_rate") or 1.0)
            if is_hk_hkd_counter(tx_code) and tx_type in ("BUY", "SELL", "RIGHTS") and tx_price > 0 and abs(tx_amt) > 0 and tx_total > 0:
                implied = tx_total / (tx_price * abs(tx_amt))
                if 0.5 < implied < 2.0:
                    return "HKD", round(implied, 6)
            return "CNY", 1.0

        _has_fsl_tbl = bool(
            c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fund_sub_links'").fetchone()
        )
        existing_fsl_counts: Counter = Counter()
        fund_links_pruned = 0
        if _has_fsl_tbl:
            # 先按当前库内有效申购记录清理失配/孤儿 fund_sub_links（防删改申购后遗留假关联吞并新转入或漏检）
            c.execute(
                """
                DELETE FROM fund_sub_links
                WHERE account_id = ?
                  AND NOT EXISTS (
                    SELECT 1 FROM transactions t
                    WHERE t.id = fund_sub_links.sub_tx_id
                      AND t.account_id = fund_sub_links.account_id
                      AND t.ts_code = fund_sub_links.ts_code
                      AND t.trans_type = 'BUY'
                      AND t.remarks IN ('上证LOF申购', '开放基金申购')
                      AND ABS(t.amount) = fund_sub_links.quantity
                      AND COALESCE(t.is_unbooked, 0) = 0
                      AND julianday(fund_sub_links.xfer_date) >= julianday(t.date)
                      AND julianday(fund_sub_links.xfer_date) - julianday(t.date) <= 15
                  )
                """,
                (account_id,),
            )
            fund_links_pruned = c.rowcount or 0
            for _flr in c.execute(
                "SELECT ts_code, quantity, xfer_date FROM fund_sub_links WHERE account_id = ?",
                (account_id,),
            ).fetchall():
                existing_fsl_counts[(_flr["ts_code"], int(_flr["quantity"] or 0), _flr["xfer_date"])] += 1

        pending_fund_links: List[Tuple[int, str, str, int]] = []
        pending_in_sub_xfer_info: Dict[int, Tuple[str, str, int]] = {}
        pending_rev_cleanup_by_in_sub: Dict[int, Tuple[int, Optional[str], str, str, int]] = {}
        db_xfers_to_delete: List[Tuple[int, Optional[str]]] = []
        pre_fsl_idempotent_skip: set = set()
        in_file_unified_skip: set = set()
        cross_file_fund_match: Dict[int, int] = {}
        cross_file_fund_blocked: set = set()
        fund_links_inserted = 0
        fund_dedup_warnings: List[str] = []
        fund_dedup_info_warnings: List[str] = []

        if _has_fsl_tbl:
            rem_in_xfer_idxs: List[int] = []
            for _xi, _xtx in enumerate(transactions):
                if not _xtx.get("_fund_xfer_zero_cash"):
                    continue
                _x_ptag = _xtx.get("pair_tag")
                if _x_ptag:
                    _pt_hit = c.execute(
                        "SELECT 1 FROM transactions WHERE account_id = ? AND pair_tag = ? LIMIT 1",
                        (account_id, _x_ptag),
                    ).fetchone() or c.execute(
                        "SELECT 1 FROM capital_flows WHERE account_id = ? AND pair_tag = ? LIMIT 1",
                        (account_id, _x_ptag),
                    ).fetchone()
                    if _pt_hit:
                        continue
                _fkey = (_xtx["ts_code"], abs(int(_xtx["amount"] or 0)), _xtx["date"])
                if existing_fsl_counts.get(_fkey, 0) > 0:
                    existing_fsl_counts[_fkey] -= 1
                    pre_fsl_idempotent_skip.add(_xi)
                else:
                    rem_in_xfer_idxs.append(_xi)

            in_sub_idxs: List[int] = [
                _si for _si, _stx in enumerate(transactions)
                if not _stx.get("pair_tag")
                and _stx.get("trans_type") == "BUY"
                and _stx.get("remarks") in ("上证LOF申购", "开放基金申购")
                and _si not in pre_exact_match_by_idx
                and _si not in pre_est_reconcile_by_idx
                and _si not in pre_hl_legacy_match_by_idx
                and _si not in pre_hk_legacy_match_by_idx
            ]

            _xf_codes = sorted(
                {transactions[i]["ts_code"] for i in rem_in_xfer_idxs}
                | {transactions[i]["ts_code"] for i in in_sub_idxs}
            )
            if _xf_codes:
                _ph_fc = ",".join("?" for _ in _xf_codes)
                _unlinked_db_subs = [
                    dict(r) for r in c.execute(
                        f"""
                        SELECT id, ts_code, date, amount, remarks FROM transactions
                        WHERE account_id = ? AND ts_code IN ({_ph_fc}) AND trans_type = 'BUY'
                          AND remarks IN ('上证LOF申购', '开放基金申购')
                          AND COALESCE(is_unbooked, 0) = 0
                          AND id NOT IN (SELECT sub_tx_id FROM fund_sub_links WHERE account_id = ?)
                        ORDER BY date ASC, id ASC
                        """,
                        (account_id, *_xf_codes, account_id),
                    ).fetchall()
                ]
                _unlinked_db_xfers = [
                    dict(r) for r in c.execute(
                        f"""
                        SELECT id, ts_code, date, amount, name, pair_tag FROM transactions
                        WHERE account_id = ? AND ts_code IN ({_ph_fc}) AND trans_type = 'BUY'
                          AND remarks = '股份转入' AND ABS(fee) < 0.005
                          AND COALESCE(is_unbooked, 0) = 0
                          AND (
                            ABS(total_amt) < 0.005
                            OR (
                              pair_tag LIKE 'xfer-%'
                              AND EXISTS (
                                SELECT 1 FROM capital_flows cf
                                WHERE cf.account_id = transactions.account_id
                                  AND cf.pair_tag = transactions.pair_tag
                                  AND cf.flow_type = 'DEPOSIT'
                                  AND ABS(cf.amount - transactions.total_amt) < 0.005
                              )
                            )
                          )
                        ORDER BY date ASC, id ASC
                        """,
                        (account_id, *_xf_codes),
                    ).fetchall()
                ]

                _s_nodes: List[Tuple[tuple, str, int, Any, str]] = []
                _s_meta: Dict[tuple, dict] = {}
                for _sr in _unlinked_db_subs:
                    _sn = ("db_sub", _sr["id"])
                    _sd = _parse_iso_date_safe(_sr["date"])
                    _sq = abs(int(_sr["amount"] or 0))
                    _s_nodes.append((_sn, _sr["ts_code"], _sq, _sd, _sr["date"]))
                    _s_meta[_sn] = _sr
                for _si in in_sub_idxs:
                    _stx = transactions[_si]
                    _sn = ("in_sub", _si)
                    _sd = _parse_iso_date_safe(_stx.get("date"))
                    _sq = abs(int(_stx.get("amount") or 0))
                    _s_nodes.append((_sn, _stx["ts_code"], _sq, _sd, _stx["date"]))
                    _s_meta[_sn] = _stx

                _x_nodes: List[Tuple[tuple, str, int, Any, str]] = []
                _x_meta: Dict[tuple, dict] = {}
                for _xr in _unlinked_db_xfers:
                    _xn = ("db_xfer", _xr["id"])
                    _xd = _parse_iso_date_safe(_xr["date"])
                    _xq = abs(int(_xr["amount"] or 0))
                    _x_nodes.append((_xn, _xr["ts_code"], _xq, _xd, _xr["date"]))
                    _x_meta[_xn] = _xr
                for _xi in rem_in_xfer_idxs:
                    _xtx = transactions[_xi]
                    _xn = ("in_xfer", _xi)
                    _xd = _parse_iso_date_safe(_xtx.get("date"))
                    _xq = abs(int(_xtx.get("amount") or 0))
                    _x_nodes.append((_xn, _xtx["ts_code"], _xq, _xd, _xtx["date"]))
                    _x_meta[_xn] = _xtx

                if _s_nodes and _x_nodes:
                    _u_edges: Dict[tuple, set] = {}
                    for _xn, _xc, _xq, _xd, _ in _x_nodes:
                        if _xd is None or _xq <= 0:
                            continue
                        for _sn, _sc, _sq, _sd, _ in _s_nodes:
                            if _sd is None or _sc != _xc or _sq != _xq:
                                continue
                            if 0 <= (_xd - _sd).days <= 15:
                                _u_edges.setdefault(_xn, set()).add(_sn)

                    if _u_edges:
                        _u_pairs, _u_bx, _u_bs = _unique_match_rounds(_u_edges)
                        if _u_bx:
                            _adj_s_x: Dict[tuple, set] = {}
                            for _xk, _svs in _u_edges.items():
                                for _sv in _svs:
                                    _adj_s_x.setdefault(_sv, set()).add(_xk)
                            _seen_bx: set = set()
                            for _sx in _u_bx:
                                if _sx in _seen_bx:
                                    continue
                                _bq = [_sx]
                                _seen_bx.add(_sx)
                                _cbx = {_sx}
                                _cbs: set = set()
                                while _bq:
                                    _cx = _bq.pop()
                                    for _cs in _u_edges.get(_cx, ()):
                                        if _cs in _u_bs and _cs not in _cbs:
                                            _cbs.add(_cs)
                                            for _nx2 in _adj_s_x.get(_cs, ()):
                                                if _nx2 in _u_bx and _nx2 not in _seen_bx:
                                                    _seen_bx.add(_nx2)
                                                    _cbx.add(_nx2)
                                                    _bq.append(_nx2)
                                if any(n[0] == "db_xfer" for n in _cbx) and any(n[0] == "in_sub" for n in _cbs):
                                    conn.rollback()
                                    raise LedgerConflictError(
                                        "存在无法唯一一一对应的逆序基金申购与历史零成本股份转入记录（可能造成份额翻倍），"
                                        "已整批回滚，请先核对或删除历史 股份转入 记录后再补导申购单"
                                    )

                        for _xn, _sn in _u_pairs:
                            _xm = _x_meta[_xn]
                            _sm = _s_meta[_sn]
                            _x_dt = _xm["date"]
                            _f_code = _xm["ts_code"]
                            _f_qty = abs(int(_xm["amount"] or 0))
                            if _xn[0] == "in_xfer" and _sn[0] == "db_sub":
                                cross_file_fund_match[_xn[1]] = _sm["id"]
                                fund_dedup_info_warnings.append(
                                    f"ℹ️ 已跳过基金申购重复到账记录：{_xm['name']}（{_f_code}） "
                                    f"{_x_dt} 股份转入 qty={_f_qty}（匹配 {_sm['date']} {_sm.get('remarks') or ''}）"
                                )
                            elif _xn[0] == "in_xfer" and _sn[0] == "in_sub":
                                in_file_unified_skip.add(_xn[1])
                                pending_in_sub_xfer_info[_sn[1]] = (_x_dt, _f_code, _f_qty)
                                fund_dedup_info_warnings.append(
                                    f"ℹ️ 已跳过基金申购重复到账记录：{_xm['name']}（{_f_code}） "
                                    f"{_x_dt} 股份转入 qty={_f_qty}（匹配 {_sm['date']} {_sm.get('remarks') or ''}）"
                                )
                            elif _xn[0] == "db_xfer" and _sn[0] == "in_sub":
                                pending_rev_cleanup_by_in_sub[_sn[1]] = (
                                    _xm["id"], _xm.get("pair_tag"), _x_dt, _f_code, _f_qty
                                )
                            elif _xn[0] == "db_xfer" and _sn[0] == "db_sub":
                                db_xfers_to_delete.append((_xm["id"], _xm.get("pair_tag")))
                                pending_fund_links.append((_sm["id"], _x_dt, _f_code, _f_qty))

                        for _xn in _u_bx:
                            if _xn[0] == "in_xfer":
                                cross_file_fund_blocked.add(_xn[1])

        newly_inserted_tx_ids: List[int] = []
        inserted_pair_tags: set = set()
        consumed_existing_tx_ids: set = set()
        consumed_existing_cf_ids: set = set()
        normalized_hk_tx = 0
        backfilled_sb_tx = 0
        # date -> list of ("existing", id) | ("new", id) in incoming batch order
        batch_order_by_date: Dict[str, List[tuple]] = {}
        _HEAD_XFER_BIZ = ("转托管入", "指定入帐", "指定入账", "普通转托管入", "转托管转入", "股份认领")

        for tx_idx, tx in enumerate(transactions):
            dt = tx["date"]
            pair_tag = tx.get("pair_tag")
            if pair_tag:
                # 1) 精确 pair_tag 查重（最高优先级）
                tx_exists = c.execute(
                    "SELECT id FROM transactions WHERE account_id = ? AND pair_tag = ? LIMIT 1",
                    (account_id, pair_tag),
                ).fetchone()
                cf_exists = c.execute(
                    "SELECT id FROM capital_flows WHERE account_id = ? AND pair_tag = ? LIMIT 1",
                    (account_id, pair_tag),
                ).fetchone()
                if tx_exists or cf_exists:
                    skipped_tx += 1
                    if tx_exists:
                        consumed_existing_tx_ids.add(tx_exists[0])
                        batch_order_by_date.setdefault(dt, []).append(("existing", tx_exists[0]))
                    if cf_exists:
                        consumed_existing_cf_ids.add(cf_exists[0])
                    continue

                # 2) 存量迁移 legacy-* 完整配对精确去重（统一使用 Python to_cents，杜绝 SQLite ROUND 半分分歧）
                inc_cf = incoming_cf_by_tag.get(pair_tag)
                tx_amt_cents = to_cents(tx["total_amt"])
                cf_amt_cents = to_cents(inc_cf["amount"]) if inc_cf else 0
                if inc_cf and cf_amt_cents > 0:
                    raw_leg_rows = c.execute("""
                        SELECT t.id AS tx_id, t.total_amt AS tx_total_amt, cf.id AS cf_id, cf.amount AS cf_amount
                        FROM transactions t
                        INNER JOIN capital_flows cf
                          ON cf.account_id = t.account_id AND cf.pair_tag = t.pair_tag
                         AND cf.flow_type = 'DEPOSIT'
                        WHERE t.account_id=? AND t.date=? AND t.ts_code=? AND t.trans_type=?
                          AND t.amount=? AND t.pair_tag LIKE 'legacy-%'
                        ORDER BY t.id ASC
                    """, (account_id, dt, tx["ts_code"], tx["trans_type"], tx["amount"])).fetchall()
                    leg_rows = [
                        r for r in raw_leg_rows
                        if to_cents(r["cf_amount"]) == cf_amt_cents
                        and to_cents(r["tx_total_amt"]) in (tx_amt_cents, 0)
                    ]
                else:
                    raw_leg_rows = c.execute("""
                        SELECT t.id AS tx_id, t.total_amt AS tx_total_amt, NULL AS cf_id
                        FROM transactions t
                        LEFT JOIN capital_flows cf
                          ON cf.account_id = t.account_id AND cf.pair_tag = t.pair_tag
                        WHERE t.account_id=? AND t.date=? AND t.ts_code=? AND t.trans_type=?
                          AND t.amount=? AND t.pair_tag LIKE 'legacy-%'
                          AND cf.id IS NULL
                        ORDER BY t.id ASC
                    """, (account_id, dt, tx["ts_code"], tx["trans_type"], tx["amount"])).fetchall()
                    leg_rows = [r for r in raw_leg_rows if to_cents(r["tx_total_amt"]) == 0]

                matched_leg = None
                for lr in leg_rows:
                    if lr["tx_id"] not in consumed_existing_tx_ids and (lr["cf_id"] is None or lr["cf_id"] not in consumed_existing_cf_ids):
                        matched_leg = lr
                        break
                if matched_leg is not None:
                    consumed_existing_tx_ids.add(matched_leg["tx_id"])
                    if matched_leg["cf_id"] is not None:
                        consumed_existing_cf_ids.add(matched_leg["cf_id"])
                    batch_order_by_date.setdefault(dt, []).append(("existing", matched_leg["tx_id"]))
                    skipped_tx += 1
                    continue

                # 3) 兼容未经 init_db() 迁移的旧版 HEAD 无标签转托管入记录（不依赖可编辑的 BUY.remarks / BUY.name，合并交易与资金证据）
                stock_name_clean = str(tx.get("name") or "").strip()
                _MERGER_ARRIVAL_RMKS = ("新股入帐", "新股入账", "新股上市")
                _tx_cols_w = table_columns(c, "transactions")
                _mp_col_sql = "COALESCE(merge_peer_id, 0) AS merge_peer_id" if "merge_peer_id" in _tx_cols_w else "0 AS merge_peer_id"
                raw_day_buys = [
                    dict(r) for r in c.execute(f"""
                        SELECT id, ts_code, name, amount, price, total_amt, fee, stamp_tax, remarks,
                               {_mp_col_sql}
                        FROM transactions
                        WHERE account_id=? AND date=? AND trans_type='BUY' AND pair_tag IS NULL
                          AND (ts_code=? OR (? != '' AND TRIM(COALESCE(name, '')) = ?))
                        ORDER BY id ASC
                    """, (account_id, dt, tx["ts_code"], stock_name_clean, stock_name_clean)).fetchall()
                    if r["id"] not in consumed_existing_tx_ids
                    and not r["merge_peer_id"]
                    and str(r["remarks"] or "") not in _MERGER_ARRIVAL_RMKS
                ]
                day_xfer_cfs = [
                    dict(r) for r in c.execute("""
                        SELECT id, amount, remarks FROM capital_flows
                        WHERE account_id=? AND date=? AND flow_type='DEPOSIT' AND pair_tag IS NULL
                          AND (remarks LIKE '转托管入(%)' OR remarks LIKE '转入持仓(%)')
                        ORDER BY id ASC
                    """, (account_id, dt)).fetchall()
                    if r["id"] not in consumed_existing_cf_ids
                ]
                has_day_cf_amt_match = bool(
                    inc_cf and cf_amt_cents > 0 and any(to_cents(cf["amount"]) == cf_amt_cents for cf in day_xfer_cfs)
                )
                # 候选集合覆盖：原始转托管备注行、所有非合并零本金 BUY（即使备注/名称已被手工修改）、
                # 以及同日存在同金额无标签转托管资金流水时的同代码同量 BUY（即使本金/价格、备注、名称全部被手工修改！）
                grp_txs = [
                    r for r in raw_day_buys
                    if str(r["remarks"] or "") in _HEAD_XFER_BIZ
                    or to_cents(r["total_amt"]) == 0
                    or (
                        has_day_cf_amt_match
                        and r["ts_code"] == tx["ts_code"]
                        and int(r["amount"] or 0) == int(tx["amount"] or 0)
                    )
                ]
                # 收集当前导入名称与全部同日同股旧 BUY 历史简称，核对不可编辑的资金侧转托管流水
                candidate_names = {
                    n for n in ([stock_name_clean] + [str(r["name"] or "").strip() for r in raw_day_buys]) if n
                }
                expected_cf_remarks = set()
                for _cn in candidate_names:
                    expected_cf_remarks.add(f"转托管入({_cn})")
                    expected_cf_remarks.add(f"转入持仓({_cn})")
                grp_cfs = [cf for cf in day_xfer_cfs if str(cf["remarks"] or "") in expected_cf_remarks]
                if grp_txs:
                    if inc_cf and cf_amt_cents > 0:
                        if (
                            len(grp_txs) == 1
                            and len(grp_cfs) == 1
                            and str(grp_txs[0]["remarks"] or "") in _HEAD_XFER_BIZ
                        ):
                            _gt = grp_txs[0]
                            _gc = grp_cfs[0]
                            if (
                                _gt["ts_code"] == tx["ts_code"]
                                and int(_gt["amount"] or 0) == int(tx["amount"] or 0)
                                and to_cents(_gc["amount"]) == cf_amt_cents
                                and to_cents(_gt["total_amt"]) in (tx_amt_cents, 0)
                            ):
                                consumed_existing_tx_ids.add(_gt["id"])
                                consumed_existing_cf_ids.add(_gc["id"])
                                batch_order_by_date.setdefault(dt, []).append(("existing", _gt["id"]))
                                skipped_tx += 1
                                continue
                        has_zero_buy = any(to_cents(r["total_amt"]) == 0 for r in grp_txs)
                        if has_zero_buy:
                            # 同日同代码存在无标签零本金旧行且无法唯一 1-对-1 关联未修改资金侧（含修改过旧交易名称或备注）：
                            # 只要命中同代码同数量，或同日存在同金额转托管资金流水，一律整批回滚拒绝重复入账或跨配！
                            has_ambig_tx = any(
                                r["ts_code"] == tx["ts_code"]
                                and int(r["amount"] or 0) == int(tx["amount"] or 0)
                                and to_cents(r["total_amt"]) in (tx_amt_cents, 0)
                                for r in grp_txs
                            )
                            if has_ambig_tx or has_day_cf_amt_match:
                                conn.rollback()
                                raise LedgerConflictError(
                                    f"{dt} {tx['ts_code']} 存在旧版无标签零本金转托管入记录且无法唯一关联资金侧，"
                                    f"无法安全判定与新导入记录（{tx['amount']} 股 / {from_cents(cf_amt_cents):.2f} 元）的对应关系，"
                                    f"已回滚，请先人工核对旧流水"
                                )
                        else:
                            exact_txs = [r for r in grp_txs if to_cents(r["total_amt"]) == tx_amt_cents]
                            exact_cfs = [r for r in grp_cfs if to_cents(r["amount"]) == cf_amt_cents]
                            same_code_amt_exact = [
                                r for r in exact_txs
                                if r["ts_code"] == tx["ts_code"] and int(r["amount"] or 0) == int(tx["amount"] or 0)
                            ]
                            same_code_amt_any = [
                                r for r in grp_txs
                                if r["ts_code"] == tx["ts_code"] and int(r["amount"] or 0) == int(tx["amount"] or 0)
                            ]
                            if same_code_amt_exact:
                                all_unmodified_xfer = all(str(r["remarks"] or "") in _HEAD_XFER_BIZ for r in exact_txs)
                                uniq_sigs = {
                                    (
                                        r["ts_code"],
                                        int(r["amount"] or 0),
                                        round(float(r["price"] or 0.0), 4),
                                        to_cents(r["fee"]),
                                        to_cents(r["stamp_tax"]),
                                        str(r["remarks"] or ""),
                                    )
                                    for r in exact_txs
                                }
                                if all_unmodified_xfer and exact_cfs and len(exact_txs) == len(exact_cfs) and (len(exact_txs) == 1 or len(uniq_sigs) == 1):
                                    _utx_id = same_code_amt_exact[0]["id"]
                                    _ucf_id = exact_cfs[0]["id"]
                                    consumed_existing_tx_ids.add(_utx_id)
                                    consumed_existing_cf_ids.add(_ucf_id)
                                    batch_order_by_date.setdefault(dt, []).append(("existing", _utx_id))
                                    skipped_tx += 1
                                    continue
                                conn.rollback()
                                raise LedgerConflictError(
                                    f"{dt} {tx['ts_code']} 存在旧版无标签同金额转托管入记录且无法唯一关联资金侧，"
                                    f"已回滚，请先人工核对旧流水"
                                )
                            if same_code_amt_any and has_day_cf_amt_match:
                                conn.rollback()
                                raise LedgerConflictError(
                                    f"{dt} {tx['ts_code']} 存在同日同量旧买单及同金额无标签转托管资金流水（可能已手工改价或改备注），"
                                    f"无法唯一核对归属，已回滚，请先人工核对旧流水"
                                )
                    else:
                        zero_match_txs = [
                            r for r in grp_txs
                            if r["ts_code"] == tx["ts_code"]
                            and int(r["amount"] or 0) == int(tx["amount"] or 0)
                            and to_cents(r["total_amt"]) == 0
                        ]
                        if zero_match_txs:
                            if (
                                len(zero_match_txs) == 1
                                and str(zero_match_txs[0]["remarks"] or "") in _HEAD_XFER_BIZ
                                and not grp_cfs
                                and not day_xfer_cfs
                            ):
                                _utx_id = zero_match_txs[0]["id"]
                                consumed_existing_tx_ids.add(_utx_id)
                                batch_order_by_date.setdefault(dt, []).append(("existing", _utx_id))
                                skipped_tx += 1
                                continue
                            conn.rollback()
                            raise LedgerConflictError(
                                f"{dt} {tx['ts_code']} 存在旧版无标签零本金转托管入记录（含备注修改或同日旧入金），无法唯一判定，已回滚，请先人工核对"
                            )
                elif inc_cf and cf_amt_cents > 0 and any(to_cents(cf["amount"]) == cf_amt_cents for cf in grp_cfs):
                    conn.rollback()
                    raise LedgerConflictError(
                        f"{dt} {tx['ts_code']} 存在同日同名同金额的旧版无标签转托管资金流水，无法唯一核对，已回滚，请先人工核对旧流水"
                    )
            else:
                matched_id = pre_exact_match_by_idx.get(tx_idx)
                if matched_id is not None and matched_id not in consumed_existing_tx_ids:
                    consumed_existing_tx_ids.add(matched_id)
                    if tx.get("_ipo_debit"):
                        consumed_ipo_debits.append((tx["_ipo_debit"], matched_id))
                    if tx.get("_fund_xfer_date"):
                        pending_fund_links.append(
                            (matched_id, tx["_fund_xfer_date"], tx["ts_code"], int(abs(tx["amount"] or 0)))
                        )
                    _bf_sb = pre_sb_backfill_by_idx.get(tx_idx)
                    _cur_db_sb = existing_sb_by_id.get(matched_id)
                    if _has_sb_col and _bf_sb is not None and (_cur_db_sb is None or int(_cur_db_sb or 0) <= 0):
                        c.execute(
                            "UPDATE transactions SET share_basis = ? WHERE id = ? AND (share_basis IS NULL OR share_basis <= 0)",
                            (_bf_sb, matched_id),
                        )
                        if c.rowcount > 0:
                            existing_sb_by_id[matched_id] = _bf_sb
                            backfilled_sb_tx += c.rowcount
                    if existing_date_by_id.get(matched_id, dt) == dt:
                        batch_order_by_date.setdefault(dt, []).append(("existing", matched_id))
                    skipped_tx += 1
                    continue

                # Pass 1d 命中：暂估单（fee_source='estimated'）1-对-1 原地核销为券商正式税费并转正
                _est_row = pre_est_reconcile_by_idx.get(tx_idx)
                if _est_row is not None and _est_row["id"] not in consumed_existing_tx_ids:
                    _est_id = _est_row["id"]
                    consumed_existing_tx_ids.add(_est_id)
                    _r_code = tx["ts_code"]
                    _r_type = tx["trans_type"]
                    _r_price = float(tx["price"] or 0.0)
                    _r_amt = int(tx["amount"] or 0)
                    _r_total = round(float(tx["total_amt"] or 0.0), 2)
                    _r_new_fee = round(float(tx.get("fee") or 0.0), 2)
                    _r_new_st = round(float(tx.get("stamp_tax") or 0.0), 2)
                    _r_curr, _r_fx = _resolve_tx_currency_and_fx(tx, _r_code, _r_type, _r_price, _r_amt, _r_total)
                    _r_old_fee = round(float(_est_row.get("fee") or 0.0), 2)
                    _r_old_st = round(float(_est_row.get("stamp_tax") or 0.0), 2)
                    reconciled_fee_delta_cents += (to_cents(_r_new_fee) + to_cents(_r_new_st)) - (to_cents(_r_old_fee) + to_cents(_r_old_st))

                    _rec_sets = [
                        "price = ?", "amount = ?", "total_amt = ?", "fee = ?", "stamp_tax = ?",
                        "price_currency = ?", "fx_rate = ?",
                    ]
                    _rec_vals: List[Any] = [_r_price, _r_amt, _r_total, _r_new_fee, _r_new_st, _r_curr, _r_fx]
                    if _has_fs_col:
                        _rec_sets.append("fee_source = 'confirmed'")
                    if _has_est_fee_col:
                        _rec_sets.append("est_fee = COALESCE(est_fee, ?)")
                        _rec_vals.append(_r_old_fee)
                    if _has_est_st_col:
                        _rec_sets.append("est_stamp_tax = COALESCE(est_stamp_tax, ?)")
                        _rec_vals.append(_r_old_st)
                    if _has_sv_col:
                        _rec_sets.append("source_version = 2")
                    if _has_osig_col:
                        _rec_sets.append("orig_sig = ?")
                        _rec_vals.append(
                            canonical_tx_orig_sig(dt, _r_code, _r_type, _r_amt, _r_price, _r_total, _r_new_fee, _r_new_st)
                        )
                    _rec_vals.append(_est_id)
                    c.execute(f"UPDATE transactions SET {', '.join(_rec_sets)} WHERE id = ?", tuple(_rec_vals))
                    reconciled_tx += 1
                    skipped_tx += 1
                    if tx.get("_fund_xfer_date"):
                        pending_fund_links.append(
                            (_est_id, tx["_fund_xfer_date"], tx["ts_code"], int(abs(tx["amount"] or 0)))
                        )
                    batch_order_by_date.setdefault(dt, []).append(("existing", _est_id))
                    continue

                # 华林旧版 A 股/非港股成交 1-对-1 兼容去重（保持已入账历史金额与现金逐分不变，杜绝重复记账）
                _hl_leg_id = pre_hl_legacy_match_by_idx.get(tx_idx)
                if _hl_leg_id is not None and _hl_leg_id not in consumed_existing_tx_ids:
                    consumed_existing_tx_ids.add(_hl_leg_id)
                    if tx.get("_fund_xfer_date"):
                        pending_fund_links.append(
                            (_hl_leg_id, tx["_fund_xfer_date"], tx["ts_code"], int(abs(tx["amount"] or 0)))
                        )
                    batch_order_by_date.setdefault(dt, []).append(("existing", _hl_leg_id))
                    skipped_tx += 1
                    continue

                # 华林旧版港股流水 1-对-1 兼容去重（使用两阶段预分配的精确净交收命中结果）
                _hk_dup = pre_hk_legacy_match_by_idx.get(tx_idx)
                if _hk_dup is not None and _hk_dup not in consumed_existing_tx_ids:
                    _new_tot = round(float(tx["total_amt"] or 0.0), 2)
                    _new_fee = round(float(tx["fee"] or 0.0), 2)
                    _new_st = round(float(tx["stamp_tax"] or 0.0), 2)
                    consumed_existing_tx_ids.add(_hk_dup)
                    _hk_upd_sets = "total_amt = ?, fee = ?, stamp_tax = ?, price_currency = ?, fx_rate = ?"
                    _hk_upd_vals = [_new_tot, _new_fee, _new_st, tx.get("price_currency"), tx.get("fx_rate")]
                    if _has_sv_col:
                        _hk_upd_sets += ", source_version = 2"
                    if _has_osig_col:
                        _hk_upd_sets += ", orig_sig = COALESCE(orig_sig, ?)"
                        _hk_upd_vals.append(
                            canonical_tx_orig_sig(
                                dt, tx["ts_code"], tx["trans_type"], tx["amount"],
                                tx["price"], _new_tot, _new_fee, _new_st,
                            )
                        )
                    _hk_upd_vals.append(_hk_dup)
                    c.execute(f"UPDATE transactions SET {_hk_upd_sets} WHERE id = ?", tuple(_hk_upd_vals))
                    normalized_hk_tx += 1
                    batch_order_by_date.setdefault(dt, []).append(("existing", _hk_dup))
                    skipped_tx += 1
                    continue

            tx_code = tx["ts_code"]
            tx_type = tx["trans_type"]
            tx_amt = int(tx["amount"] or 0)

            # 基金申购防翻倍：零现金 股份转入 经统一二分图（库内未核销申购 + 本批申购）唯一核销或歧义阻断后均跳过不重复入股
            if _has_fsl_tbl and tx.get("_fund_xfer_zero_cash"):
                qty_f = abs(tx_amt)
                if tx_idx in pre_fsl_idempotent_skip or tx_idx in in_file_unified_skip:
                    skipped_tx += 1
                    continue
                if tx_idx in cross_file_fund_match:
                    _matched_sid = cross_file_fund_match[tx_idx]
                    c.execute(
                        """
                        INSERT OR IGNORE INTO fund_sub_links (
                            account_id, sub_tx_id, xfer_date, ts_code, quantity, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (account_id, _matched_sid, dt, tx_code, qty_f, sh_timestamp_str()),
                    )
                    if c.rowcount > 0:
                        fund_links_inserted += 1
                    skipped_tx += 1
                    continue
                if tx_idx in cross_file_fund_blocked:
                    fund_dedup_warnings.append(
                        f"⚠️ 跨文件基金申购到账存在多笔候选申购或重复转入歧义，已跳过重复入股请人工核对："
                        f"{tx['name']}（{tx_code}） {dt} 股份转入 qty={qty_f}"
                    )
                    skipped_tx += 1
                    continue

            tx_price = float(tx["price"] or 0.0)
            tx_total = round(float(tx["total_amt"] or 0.0), 2)
            p_curr, p_fx = _resolve_tx_currency_and_fx(tx, tx_code, tx_type, tx_price, tx_amt, tx_total)

            created_at = sh_timestamp_str()
            tx_sb_raw = tx.get("share_basis")
            tx_share_basis = (
                int(abs(tx_sb_raw))
                if tx_type in ("DIVIDEND", "DIVIDEND_TAX") and tx_sb_raw is not None and int(abs(tx_sb_raw)) > 0
                else None
            )
            ins_cols = [
                "account_id", "ts_code", "name", "trans_type", "price", "amount", "total_amt",
                "fee", "stamp_tax", "date", "remarks", "price_currency", "fx_rate", "pair_tag", "created_at",
            ]
            ins_vals = [
                account_id, tx_code, tx["name"], tx_type,
                tx_price, tx_amt, tx_total,
                round(tx["fee"] or 0, 2), round(tx["stamp_tax"] or 0, 2), dt,
                tx["remarks"], p_curr, p_fx, pair_tag, created_at,
            ]
            if _has_sb_col:
                ins_cols.append("share_basis")
                ins_vals.append(tx_share_basis)
            if _has_sv_col:
                ins_cols.append("source_version")
                ins_vals.append(2)
            if _has_fs_col:
                ins_cols.append("fee_source")
                ins_vals.append("confirmed")
            if _has_osig_col:
                ins_cols.append("orig_sig")
                ins_vals.append(
                    canonical_tx_orig_sig(
                        dt, tx_code, tx_type, tx_amt, tx_price,
                        tx_total, round(tx["fee"] or 0, 2), round(tx["stamp_tax"] or 0, 2),
                    )
                    if tx_type not in ("DIVIDEND", "DIVIDEND_TAX")
                    else None
                )
            c.execute(
                f"INSERT INTO transactions ({', '.join(ins_cols)}) VALUES ({', '.join('?' for _ in ins_cols)})",
                tuple(ins_vals),
            )
            new_id = c.lastrowid
            newly_inserted_tx_ids.append(new_id)
            if tx.get("_ipo_debit"):
                consumed_ipo_debits.append((tx["_ipo_debit"], new_id))
            if tx.get("_fund_xfer_date"):
                pending_fund_links.append((new_id, tx["_fund_xfer_date"], tx_code, abs(tx_amt)))
            elif tx_idx in pending_in_sub_xfer_info:
                _px_dt, _px_code, _px_qty = pending_in_sub_xfer_info[tx_idx]
                pending_fund_links.append((new_id, _px_dt, _px_code, _px_qty))
            elif tx_idx in pending_rev_cleanup_by_in_sub:
                _dx_id, _dx_ptag, _dx_dt, _dx_code, _dx_qty = pending_rev_cleanup_by_in_sub[tx_idx]
                db_xfers_to_delete.append((_dx_id, _dx_ptag))
                pending_fund_links.append((new_id, _dx_dt, _dx_code, _dx_qty))
            batch_order_by_date.setdefault(dt, []).append(("new", new_id))
            if pair_tag:
                inserted_pair_tags.add(pair_tag)
            inserted_tx += 1

        # ── 多锚点同日保序合并：对所有命中日期先校验锚点单调性（含全旧成交+新增入金批次），再合并新增行 ──
        new_id_set = set(newly_inserted_tx_ids)
        for dt, items in batch_order_by_date.items():
            existing_order = [
                r[0] for r in c.execute(
                    "SELECT id FROM transactions WHERE account_id = ? AND date = ? "
                    "ORDER BY COALESCE(source_seq, id) ASC, id ASC",
                    (account_id, dt),
                ).fetchall()
                if r[0] not in new_id_set
            ]
            merged = list(existing_order)
            anchor_positions = [merged.index(tid) for kind, tid in items if kind == "existing" and tid in merged]
            if any(anchor_positions[k] > anchor_positions[k + 1] for k in range(len(anchor_positions) - 1)):
                conn.rollback()
                raise LedgerConflictError(f"{dt} 的同日交易顺序与库内已有记录冲突，已回滚，请人工核对")
            if not any(kind == "new" for kind, _ in items):
                continue
            # 两锚点间新增行插在「下一个锚点之前」，尾部新增行追加在「merged 末尾」（保留所有已有买入在前）
            pending_new: List[int] = []
            for kind, tid in items:
                if kind == "existing":
                    if pending_new and tid in merged:
                        pos = merged.index(tid)
                        for k, nid in enumerate(pending_new):
                            merged.insert(pos + k, nid)
                        pending_new.clear()
                else:
                    pending_new.append(tid)
            if pending_new:
                merged.extend(pending_new)
            for seq_idx, tid in enumerate(merged):
                c.execute("UPDATE transactions SET source_seq = ? WHERE id = ?", (seq_idx, tid))

        # ── 资金流水：配对转托管 DEPOSIT 按 pair_tag 与配对 BUY 耦合写入；普通流水统一用 Python to_cents 去重 ──
        unpaired_cfs = [cf for cf in capital_flows if not cf.get("pair_tag")]
        unpaired_cf_cands: Dict[tuple, List[dict]] = {}
        for cf in unpaired_cfs:
            cf_bkey = (cf["date"], cf["flow_type"])
            if cf_bkey not in unpaired_cf_cands:
                rows_cf = c.execute("""
                    SELECT id, amount FROM capital_flows
                    WHERE account_id=? AND date=? AND flow_type=? AND pair_tag IS NULL
                """, (account_id, *cf_bkey)).fetchall()
                unpaired_cf_cands[cf_bkey] = [dict(r) for r in rows_cf]

        cf_skip_remaining: Dict[tuple, int] = {}
        for key, needed in Counter(_cf_key(cf) for cf in unpaired_cfs).items():
            date, flow_type, amt_cents = key
            existing_cf_ids = [
                r["id"] for r in unpaired_cf_cands.get((date, flow_type), [])
                if r["id"] not in consumed_existing_cf_ids and to_cents(r["amount"]) == amt_cents
            ]
            to_skip = min(needed, len(existing_cf_ids))
            cf_skip_remaining[key] = to_skip
            skipped_cf += to_skip

        for cf in capital_flows:
            pair_tag = cf.get("pair_tag")
            if pair_tag:
                if pair_tag not in inserted_pair_tags:
                    skipped_cf += 1
                    continue
            else:
                key = _cf_key(cf)
                if cf_skip_remaining.get(key, 0) > 0:
                    cf_skip_remaining[key] -= 1
                    continue
            created_at = sh_timestamp_str()
            cf_amt = round(cf["amount"], 2)
            c.execute("""
                INSERT INTO capital_flows (account_id, flow_type, amount, date, remarks, pair_tag, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (account_id, cf["flow_type"], cf_amt, cf["date"], cf.get("remarks"), pair_tag, created_at))
            inserted_cf += 1

        repo_res = _upsert_repo_events(c, account_id, repo_events or [])
        repo_public = {k: v for k, v in repo_res.items() if k != "net_profit_cents"}
        _ipo_updated_existing, _ipo_inserted_debits = _persist_and_match_ipo_debits(
            c, account_id, ipo_debits, set(newly_inserted_tx_ids), consumed_debits=consumed_ipo_debits
        )
        reconciled_tx += _ipo_updated_existing

        # 持久化基金申购 <-> 股份转入核销关联（含乱序先导 股份转入 后补 申购单 的唯一消重）
        if _has_fsl_tbl:
            for _dx_id, _dx_ptag in db_xfers_to_delete:
                c.execute("DELETE FROM transactions WHERE id = ?", (_dx_id,))
                if c.rowcount > 0:
                    reconciled_tx += 1
                if _dx_ptag:
                    c.execute(
                        "DELETE FROM capital_flows WHERE account_id = ? AND pair_tag = ?",
                        (account_id, _dx_ptag),
                    )

            for _sub_id, _xfer_dt, _f_code, _f_qty in pending_fund_links:
                c.execute(
                    """
                    INSERT OR IGNORE INTO fund_sub_links (
                        account_id, sub_tx_id, xfer_date, ts_code, quantity, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (account_id, _sub_id, _xfer_dt, _f_code, _f_qty, sh_timestamp_str()),
                )
                if c.rowcount > 0:
                    fund_links_inserted += 1

        # 无任何新增交易、资金流水、存量分红基数补写或暂估核销：若有逆回购/新股扣款/港股规范化/基金核销关联则提交，否则回滚
        if inserted_tx == 0 and inserted_cf == 0 and backfilled_sb_tx == 0 and reconciled_tx == 0:
            if repo_res["matched"] > 0 and repo_res["net_profit_cents"] != 0:
                _rc = c.execute("SELECT COALESCE(cash_balance, 0) FROM accounts WHERE id = ?", (account_id,)).fetchone()
                _new_cash = from_cents(to_cents(_rc[0] if _rc else 0.0) + repo_res["net_profit_cents"])
                c.execute("UPDATE accounts SET cash_balance = ? WHERE id = ?", (_new_cash, account_id))
            if (
                normalized_hk_tx > 0
                or _ipo_inserted_debits > 0
                or fund_links_inserted > 0
                or fund_links_pruned > 0
                or repo_res["matched"] > 0
                or repo_res["opened"] > 0
                or repo_res["pending_buy"] > 0
            ):
                conn.commit()
            else:
                conn.rollback()
            return {
                "transactions": {"inserted": 0, "skipped": skipped_tx},
                "capital_flows": {"inserted": 0, "skipped": skipped_cf},
                "reconciled": 0,
                "reconciled_fee_delta": 0.0,
                "skipped_sells": [],
                "attribution_warnings": fund_dedup_warnings,
                "fund_dedup_info_warnings": fund_dedup_info_warnings,
                "_fund_dedup_warnings": list(fund_dedup_warnings),
                "_rebuild_attribution_warnings": None,
                "repo": repo_public,
            }

        # 来源未知旧归档守卫（Unverified Legacy Snapshot Axiom）：
        # 来源未知旧归档既无独立底仓表记录，也无经勾稽的快照日期与现金归属凭证，
        # 无论是否补录历史买入，均无法判断账户现金余额是否已反映该笔买入成本（擅自扣除会导致重复扣款，不扣则可能漏扣）；
        # 一律 fail-closed 回滚并拒绝继续，绝不做猜测型自动补正！
        _unverified_codes = [
            (_ucode, _ubm)
            for _ucode, _ubm in list(pre_tx_baselines.items())
            if _ubm.get("unverified_legacy")
        ]
        if _unverified_codes:
            _ucode0, _ubm0 = _unverified_codes[0]
            conn.rollback()
            raise LedgerConflictError(
                _ubm0.get("unverified_reason")
                or f"旧归档 {_ucode0} 缺少可独立核验的快照日期与现金归属凭证，为防重复扣款或漏扣已整批回滚，请先人工核对"
            )

        # 统一快照/基线边界守卫（与截图导入共用 _assert_no_snapshot_overlap_for_import）：
        # 纯快照、活跃快照、复买后手工调整新仓以及已清仓快照/手工基线旧周期（含快照生效边界内的分红/红利税）一律 fail-closed 409 回滚，
        # 彻底杜绝自动核销猜测导致的重复扣款、漏扣、误激活旧送股或篡改历史归档。
        if newly_inserted_tx_ids:
            ph_new = ",".join("?" for _ in newly_inserted_tx_ids)
            for _nr in c.execute(
                f"SELECT ts_code, date, trans_type FROM transactions WHERE id IN ({ph_new})",
                newly_inserted_tx_ids,
            ).fetchall():
                _code_n = _nr["ts_code"]
                _bmeta = pre_tx_baselines.get(_code_n)
                if not _bmeta:
                    continue
                try:
                    _assert_no_snapshot_overlap_for_import(
                        _code_n, (_nr["date"] or "").strip(), _nr["trans_type"], _bmeta
                    )
                except LedgerConflictError:
                    conn.rollback()
                    raise

        # 纯补写存量分红 share_basis 时记录重建前现金余额，重放后校验现金严格不变（存在暂估税费核销或逆回购结算时会合法更新现金）
        _pre_sb_cash_cents = None
        if inserted_tx == 0 and inserted_cf == 0 and backfilled_sb_tx > 0 and reconciled_tx == 0 and repo_res["matched"] == 0:
            _row_c = c.execute("SELECT COALESCE(cash_balance, 0) FROM accounts WHERE id = ?", (account_id,)).fetchone()
            _pre_sb_cash_cents = to_cents(_row_c[0] if _row_c else 0.0)

        # 重建持仓和现金余额（cash_baseline 保证多轮导入均精确继承手工校准现金）
        all_skipped_after: set = set()
        rebuild_attribution_warnings: List[str] = []
        skipped_sells, quarantined_ids = _rebuild_holdings(
            account_id,
            conn,
            newly_inserted_tx_ids=set(newly_inserted_tx_ids),
            pre_tx_baselines=pre_tx_baselines,
            cash_baseline=cash_baseline,
            out_all_skipped=all_skipped_after,
            out_attribution_warnings=rebuild_attribution_warnings,
        )
        rebuild_attribution_warnings.extend(_zero_cost_ipo_warnings(c, account_id))
        attribution_warnings: List[str] = list(fund_dedup_warnings) + rebuild_attribution_warnings
        # P0-11 守卫：禁止任何新增导入使库内「原本已成功入账」的历史交易失效变为 is_unbooked=1
        broken_existing = pre_booked_tx_ids & all_skipped_after
        if broken_existing:
            conn.rollback()
            raise LedgerConflictError(
                f"导入的交易顺序或历史记录与库内 {len(broken_existing)} 笔已入账交易冲突（导致已有成交失效），已整批回滚，请人工核对"
            )
        if _pre_sb_cash_cents is not None:
            _post_c = c.execute("SELECT COALESCE(cash_balance, 0) FROM accounts WHERE id = ?", (account_id,)).fetchone()
            _post_sb_cash_cents = to_cents(_post_c[0] if _post_c else 0.0)
            if _post_sb_cash_cents != _pre_sb_cash_cents:
                conn.rollback()
                raise LedgerConflictError(
                    f"补写分红基数后现金余额发生漂移（{from_cents(_pre_sb_cash_cents):.2f} -> {from_cents(_post_sb_cash_cents):.2f}），"
                    f"已整批回滚，请人工核对"
                )
        if quarantined_ids:
            inserted_tx -= len(quarantined_ids)
        conn.commit()

    return {
        "transactions": {"inserted": inserted_tx, "skipped": skipped_tx},
        "capital_flows": {"inserted": inserted_cf, "skipped": skipped_cf},
        "reconciled": reconciled_tx,
        "reconciled_fee_delta": round(reconciled_fee_delta_cents / 100.0, 2),
        "skipped_sells": skipped_sells,
        "attribution_warnings": attribution_warnings,
        "fund_dedup_info_warnings": fund_dedup_info_warnings,
        "_fund_dedup_warnings": list(fund_dedup_warnings),
        "_rebuild_attribution_warnings": rebuild_attribution_warnings,
        "repo": repo_public,
    }


# ──────────────────────────────────────────
# 重建持仓（从交易记录重放）
# ──────────────────────────────────────────

def _rebuild_holdings(
    account_id: str,
    conn,
    newly_inserted_tx_ids: Optional[set] = None,
    pre_tx_baselines: Optional[Dict[str, Dict]] = None,
    cash_baseline: float = 0.0,
    out_all_skipped: Optional[set] = None,
    out_attribution_warnings: Optional[List[str]] = None,
):
    """
    按时间顺序重放该账户所有交易记录，重建 holdings、archived_holdings 和 cash_balance。
    在同一个 DB 连接事务内执行。
    返回 (skipped_sells, quarantined_ids)：
    - skipped_sells：无法匹配买入记录的卖出/无底仓配股/超缩合股/有歧义吸收合并/归属不明权益提示，需用户手动核对。
    - quarantined_ids：本次新增但无法入账的异常交易 ID（已从 transactions 中移除以防删改错账）；
      存量跳过行持久化标记 is_unbooked = 1，确保删持仓、手动归档与资产历史口径一致。
    """
    from collections import deque as _deque
    from web.backend.utils import (
        LedgerConflictError,
        to_cents,
        from_cents,
        tx_cash_cents,
        invested_cost_after_sell,
        transfer_out_cost_split,
        table_columns,
    )
    from web.backend.api.transactions import _classify_post_rebuy_equity, _upsert_archived_stats

    c = conn.cursor()
    newly_inserted_tx_ids = newly_inserted_tx_ids or set()
    pre_tx_baselines = pre_tx_baselines or {}

    tx_cols = table_columns(c, "transactions")
    arch_cols = table_columns(c, "archived_holdings")
    has_inh = "inherited_cost" in tx_cols
    has_mp = "merge_peer_id" in tx_cols
    has_unpaired = "merger_unpaired" in tx_cols
    has_seq = "source_seq" in tx_cols
    has_unb = "is_unbooked" in tx_cols
    has_sb = "share_basis" in tx_cols

    # 保存旧持仓的 buy_pb、原始 created_at 与 snapshot_as_of（重建后必须原样延续快照生效边界）
    _h_cols_rb = table_columns(c, "holdings")
    _has_h_sao_rb = "snapshot_as_of" in _h_cols_rb
    _old_created_sel = ", created_at" if "created_at" in _h_cols_rb else ", NULL AS created_at"
    _old_sao_sel = ", snapshot_as_of" if _has_h_sao_rb else ", NULL AS snapshot_as_of"
    c.execute(f"SELECT ts_code, buy_pb{_old_created_sel}{_old_sao_sel} FROM holdings WHERE account_id = ?", (account_id,))
    _old_buy_pb = {}
    _old_created_at = {}
    _old_snapshot_as_of = {}
    for row in c.fetchall():
        if row["buy_pb"]:
            _old_buy_pb[row["ts_code"]] = row["buy_pb"]
        if row["created_at"]:
            _old_created_at[row["ts_code"]] = row["created_at"]
        if row["snapshot_as_of"]:
            _old_snapshot_as_of[row["ts_code"]] = row["snapshot_as_of"]

    # 纯快照底仓：当前有持仓但 transactions 表中无任何已入账（is_unbooked=0）记录（快照导入/手工建仓）。
    _snap_sao_sel = ", h.snapshot_as_of" if _has_h_sao_rb else ", NULL AS snapshot_as_of"
    _snap_unb_cond = " AND COALESCE(t.is_unbooked, 0) = 0" if has_unb else ""
    c.execute(f"""
        SELECT h.ts_code, h.name, h.quantity, h.cost_price, h.total_cost,
               h.buy_pb, h.created_at, h.updated_at{_snap_sao_sel}
        FROM holdings h
        WHERE h.account_id = ? AND h.quantity > 0
          AND NOT EXISTS (SELECT 1 FROM transactions t
                          WHERE t.account_id = h.account_id AND t.ts_code = h.ts_code{_snap_unb_cond})
    """, (account_id,))
    _snapshot_rows = [dict(r) for r in c.fetchall()]

    # 清空旧持仓
    c.execute("DELETE FROM holdings WHERE account_id = ?", (account_id,))

    # 按日期与持久化 source_seq 正序读取全部交易（兼容旧版内存表结构）
    inh_sel = "COALESCE(inherited_cost, 0.0) AS inherited_cost" if has_inh else "0.0 AS inherited_cost"
    mp_sel = "merge_peer_id" if has_mp else "NULL AS merge_peer_id"
    unp_sel = "COALESCE(merger_unpaired, 0) AS merger_unpaired" if has_unpaired else "0 AS merger_unpaired"
    sb_sel = "share_basis" if has_sb else "NULL AS share_basis"
    unb_sel = "COALESCE(is_unbooked, 0) AS is_unbooked" if has_unb else "0 AS is_unbooked"
    ord_expr = "date ASC, COALESCE(source_seq, id) ASC, id ASC" if has_seq else "date ASC, id ASC"
    c.execute(f"""
        SELECT id, ts_code, name, trans_type, price, amount, total_amt,
               fee, stamp_tax, date, remarks,
               {inh_sel}, {mp_sel}, {unp_sel}, {sb_sel}, {unb_sel}
        FROM transactions
        WHERE account_id = ?
        ORDER BY {ord_expr}
    """, (account_id,))
    raw_txs = list(c.fetchall())

    # 铁律 1：存量 is_unbooked=1 记录在重建时永不自动复活（始终保留 is_unbooked=1 不参与重放），
    # 彻底杜绝后续导入或全量重建意外激活历史未入账卖单/送股导致现金漂移、虚增持股或删毁归档。
    blocked_unbooked_ids: set = set()
    txs = []
    for tx in raw_txs:
        if (tx["id"] not in newly_inserted_tx_ids) and int(tx["is_unbooked"] or 0) == 1:
            blocked_unbooked_ids.add(tx["id"])
            continue
        txs.append(tx)

    def _new_cycle_state(
        base_qty: int = 0,
        base_cost: float = 0.0,
        active_qty_delta: int = 0,
        active_cost_delta: float = 0.0,
        pre_closed_cycles: int = 0,
    ) -> dict:
        bq = int(base_qty)
        return {
            "cur_buy_cents": to_cents(base_cost),
            "cur_invested_cost": round(float(base_cost), 3),
            "cur_sell_cents": 0,
            "cur_div_cents": 0,
            "cur_div_tax_cents": 0,
            "cur_fee_cents": 0,
            "cur_first_buy_date": None,
            "cur_last_sell_date": None,
            "cur_had_sell": False,
            "cur_rebuy_date": None,
            "cur_cycle_qtys": {bq} if bq > 0 else set(),
            "cur_sell_qtys": set(),
            "cur_sold_total": 0,
            "has_closed_cycle": False,
            "closed_cycle_count": 0,
            "had_closed_merger_out": False,
            "last_closed_date": None,
            "last_closed_tx_id": None,
            "last_closed_pre_clear_qty": 0,
            "closed_cycle_qtys": set(),
            "closed_sell_qtys": set(),
            "closed_buy_cents": 0,
            "closed_sell_cents": 0,
            "closed_div_cents": 0,
            "closed_div_tax_cents": 0,
            "closed_fee_cents": 0,
            "closed_first_buy_date": None,
            "closed_last_sell_date": None,
            "baseline_qty": bq,
            "baseline_cost": round(float(base_cost), 2),
            "active_qty_delta": int(active_qty_delta),
            "active_cost_delta": round(float(active_cost_delta), 3),
            "pre_closed_cycles": int(pre_closed_cycles),
            "active_delta_applied": False,
        }

    def _maybe_apply_active_delta(h: dict, st: dict):
        if (
            not st["active_delta_applied"]
            and st["pre_closed_cycles"] > 0
            and st["closed_cycle_count"] == st["pre_closed_cycles"]
            and (st["active_qty_delta"] != 0 or abs(st["active_cost_delta"]) > 1e-6)
        ):
            st["active_delta_applied"] = True
            h["qty"] += st["active_qty_delta"]
            h["total_cost"] = round(h["total_cost"] + st["active_cost_delta"], 3)
            st["cur_invested_cost"] = round(st["cur_invested_cost"] + st["active_cost_delta"], 3)
            st["cur_buy_cents"] += to_cents(st["active_cost_delta"])
            if h["qty"] > 0:
                st["cur_cycle_qtys"].add(h["qty"])

    def _flush_cycle(st: dict, clear_date: Optional[str], pre_qty: int, ts_code: str = "", clear_tx_id=None):
        st["has_closed_cycle"] = True
        st["closed_cycle_count"] += 1
        if clear_date:
            st["last_closed_date"] = clear_date
        if clear_tx_id is not None:
            st["last_closed_tx_id"] = clear_tx_id
        if pre_qty > 0:
            st["last_closed_pre_clear_qty"] = pre_qty
            st["closed_cycle_qtys"].add(pre_qty)
        st["closed_cycle_qtys"].update(st["cur_cycle_qtys"])
        st["cur_cycle_qtys"] = set()
        st["closed_sell_qtys"].update(st["cur_sell_qtys"])
        st["cur_sell_qtys"] = set()
        st["cur_sold_total"] = 0
        st["closed_buy_cents"] += st["cur_buy_cents"]
        st["closed_sell_cents"] += st["cur_sell_cents"]
        st["closed_div_cents"] += st["cur_div_cents"]
        st["closed_div_tax_cents"] += st["cur_div_tax_cents"]
        st["closed_fee_cents"] += st["cur_fee_cents"]
        if st["cur_first_buy_date"] and not st["closed_first_buy_date"]:
            st["closed_first_buy_date"] = st["cur_first_buy_date"]
        if st["cur_last_sell_date"]:
            st["closed_last_sell_date"] = st["cur_last_sell_date"]
        if st["active_delta_applied"] and st["closed_cycle_count"] == st["pre_closed_cycles"] + 1:
            if st["active_qty_delta"] != 0 or st["had_closed_merger_out"]:
                raise LedgerConflictError(
                    f"{ts_code} 复买后的手工股数调整或含吸收合并旧周期在本次清仓时无法合并至单一基线，"
                    f"已整批回滚，请先手工核对"
                )
            st["baseline_cost"] = round(st["baseline_cost"] + st["active_cost_delta"], 2)
        st["cur_buy_cents"] = 0
        st["cur_invested_cost"] = 0.0
        st["cur_sell_cents"] = 0
        st["cur_div_cents"] = 0
        st["cur_div_tax_cents"] = 0
        st["cur_fee_cents"] = 0
        st["cur_first_buy_date"] = None
        st["cur_last_sell_date"] = None
        st["cur_had_sell"] = False
        st["cur_rebuy_date"] = None

    tx_codes_present = {tx["ts_code"] for tx in txs}
    holdings: dict = {}  # ts_code -> {qty, total_cost, name}
    cycle_states: dict = {}  # ts_code -> cycle accumulator
    # 仅对有交易流水的股票初始化底仓基线；纯快照股票（0 流水）交由 _snapshot_rows 原样恢复，保留原名称与 3 位精度
    for _b_code, _b_info in pre_tx_baselines.items():
        if _b_code in tx_codes_present:
            _bq = int(_b_info["base_qty"])
            _bc = float(_b_info["base_cost"])
            holdings[_b_code] = {
                "name": "",
                "qty": _bq,
                "total_cost": round(_bc, 3),
            }
            cycle_states[_b_code] = _new_cycle_state(
                _bq,
                _bc,
                active_qty_delta=int(_b_info.get("active_qty_delta") or 0),
                active_cost_delta=float(_b_info.get("active_cost_delta") or 0.0),
                pre_closed_cycles=int(_b_info.get("pre_closed_cycles") or 0),
            )

    skipped_sells: list = []      # 无法入账/歧义/权益核对提示
    quarantined_ids: list = []    # 本次新增且被跳过，需从 transactions 移除
    all_skipped_tx_ids: set = set(blocked_unbooked_ids)  # 含存量被跳过行与受快照边界拦截的存量未入账行，持久化 is_unbooked = 1
    cash_cents = to_cents(cash_baseline)

    # ── 吸收合并配对：优先复用已持久化的 merge_peer_id，未配对候选按连通分量做唯一完备匹配消元 ──
    MERGER_ARRIVAL_BIZ = {"新股入帐", "新股入账", "新股上市", "新股登记"}
    _DELIST_UNPAIRED_REMARKS = {"摘牌/注销", "摘牌/注销/退出结算系统"}
    from datetime import date as _dt_date

    def _is_stock_code(ts: str) -> bool:
        c6 = ts.split(".")[0]
        return bool(c6) and c6[0] in ("6", "3", "0")

    def _is_valid_delist_or_ipo_merger_pair(out_tx, in_tx) -> bool:
        if (
            out_tx["trans_type"] != "MERGE_OUT"
            or in_tx["trans_type"] != "BUY"
            or out_tx["ts_code"] == in_tx["ts_code"]
            or not _is_stock_code(out_tx["ts_code"])
            or not _is_stock_code(in_tx["ts_code"])
            or out_tx["merger_unpaired"]
            or in_tx["merger_unpaired"]
            or (in_tx["total_amt"] or 0) != 0
            or (in_tx["fee"] or 0) != 0
        ):
            return False
        out_remarks = (out_tx["remarks"] or "").strip()
        in_remarks = (in_tx["remarks"] or "").strip()
        if in_remarks not in MERGER_ARRIVAL_BIZ:
            return False
        # 纯退市/注销类备注绝不允许承接成本给任何证券
        if out_remarks in _DELIST_UNPAIRED_REMARKS or "注销" in out_remarks or "退出结算" in out_remarks:
            return False
        if "摘牌" in out_remarks or in_remarks == "新股登记":
            spec = KNOWN_ABSORBED_MERGERS.get(out_tx["ts_code"])
            if not spec:
                return False
            target_code, expected_ratio, ratio_tol = spec
            out_qty = int(abs(out_tx["amount"] or 0))
            in_qty = int(abs(in_tx["amount"] or 0))
            if in_tx["ts_code"] != target_code or out_qty <= 0 or in_qty <= 0:
                return False
            if abs((in_qty / out_qty) - expected_ratio) > ratio_tol:
                return False
        return True

    _tx_by_id = {tx["id"]: tx for tx in txs}
    _unique_out_to_in: Dict[int, int] = {}
    _unique_in_to_out: Dict[int, int] = {}
    _invalid_persisted_merge_ids: set = set()
    _warned_merge_out_ids: set = set()

    # 1) 复用历史已确认的持久化配对（同步核验交易类型/白名单/换股比例/双方唯一性，阻断旧版历史错配继续污染持仓成本）
    _persisted_peer_claims: Dict[int, List[int]] = {}
    for tx in txs:
        peer = tx["merge_peer_id"]
        if tx["trans_type"] == "MERGE_OUT" and peer and peer in _tx_by_id:
            _persisted_peer_claims.setdefault(peer, []).append(tx["id"])
    for tx in txs:
        peer = tx["merge_peer_id"]
        if tx["trans_type"] == "MERGE_OUT" and peer and peer in _tx_by_id:
            peer_tx = _tx_by_id[peer]
            back_peer = peer_tx["merge_peer_id"]
            mutually_unique = (
                len(_persisted_peer_claims.get(peer, [])) == 1
                and (not back_peer or back_peer == tx["id"])
            )
            if mutually_unique and _is_valid_delist_or_ipo_merger_pair(tx, peer_tx):
                _unique_out_to_in[tx["id"]] = peer
                _unique_in_to_out[peer] = tx["id"]
            else:
                _invalid_persisted_merge_ids.add(tx["id"])
                _invalid_persisted_merge_ids.add(peer)
                if back_peer and back_peer in _tx_by_id:
                    _invalid_persisted_merge_ids.add(back_peer)
                _warned_merge_out_ids.add(tx["id"])
                skipped_sells.append(
                    f"{tx['ts_code']} {tx['date']} -> {peer_tx['ts_code']} {peer_tx['date']} "
                    f"历史持久化合并配对未通过白名单/换股比例/唯一性核验，已阻断成本承接并解除关联，请人工核对"
                )

    # 不动点撤销：任何已被纳入 _unique_* 的配对若任一端落入 _invalid_persisted_merge_ids，必须同步撤销并将对端一并纳入清理
    _evict_changed = True
    while _evict_changed:
        _evict_changed = False
        for _eoid, _epid in list(_unique_out_to_in.items()):
            if _eoid in _invalid_persisted_merge_ids or _epid in _invalid_persisted_merge_ids:
                _unique_out_to_in.pop(_eoid, None)
                _unique_in_to_out.pop(_epid, None)
                _invalid_persisted_merge_ids.add(_eoid)
                _invalid_persisted_merge_ids.add(_epid)
                if _eoid not in _warned_merge_out_ids:
                    _warned_merge_out_ids.add(_eoid)
                    _etx_o = _tx_by_id[_eoid]
                    _etx_i = _tx_by_id[_epid]
                    skipped_sells.append(
                        f"{_etx_o['ts_code']} {_etx_o['date']} -> {_etx_i['ts_code']} {_etx_i['date']} "
                        f"历史持久化合并配对受相邻反向指向冲突牵连，已阻断成本承接并解除关联，请人工核对"
                    )
                _evict_changed = True

    # 2) 构建未配对候选二分图，并按连通分量独立消元：
    #    图论充要条件：一个平衡连通二分分量（|O| == |I|）存在唯一完备匹配 ⟺ 迭代度为 1 消元可将整个分量完全清空。
    #    任何不平衡分量（1对2、2对1）或消元后仍有残余的分量（如 K_{2,2} 或带环）均整分量拒绝，不写入任何承接成本！
    _merge_outs = [
        (tx["id"], tx["ts_code"], tx["date"])
        for tx in txs
        if tx["trans_type"] == "MERGE_OUT"
        and _is_stock_code(tx["ts_code"])
        and (tx["remarks"] or "").strip() not in _DELIST_UNPAIRED_REMARKS
        and not tx["merger_unpaired"]
        and tx["id"] not in _unique_out_to_in
        and tx["id"] not in _invalid_persisted_merge_ids
    ]
    _merge_in_candidates = [
        (tx["id"], tx["ts_code"], tx["date"])
        for tx in txs
        if tx["trans_type"] == "BUY"
        and _is_stock_code(tx["ts_code"])
        and (tx["total_amt"] or 0) == 0
        and (tx["fee"] or 0) == 0
        and (tx["remarks"] or "") in MERGER_ARRIVAL_BIZ
        and not tx["merger_unpaired"]
        and tx["id"] not in _unique_in_to_out
        and tx["id"] not in _invalid_persisted_merge_ids
    ]
    _out_info_map = {oid: (oid, code, dt) for oid, code, dt in _merge_outs}
    _in_info_map = {iid: (iid, code, dt) for iid, code, dt in _merge_in_candidates}

    _out_to_ins: Dict[int, List[int]] = {oid: [] for oid, _, _ in _merge_outs}
    _in_to_outs: Dict[int, List[int]] = {iid: [] for iid, _, _ in _merge_in_candidates}
    for oid, out_code, out_date in _merge_outs:
        try:
            out_d = _dt_date.fromisoformat(out_date)
        except Exception:
            continue
        out_tx = _tx_by_id[oid]
        for iid, in_code, in_date in _merge_in_candidates:
            try:
                in_d = _dt_date.fromisoformat(in_date)
            except Exception:
                continue
            if in_code != out_code and 0 <= (in_d - out_d).days <= 60:
                in_tx = _tx_by_id[iid]
                if not _is_valid_delist_or_ipo_merger_pair(out_tx, in_tx):
                    continue
                _out_to_ins[oid].append(iid)
                _in_to_outs[iid].append(oid)

    visited_outs: set = set()
    visited_ins: set = set()
    for start_oid, ins_list in _out_to_ins.items():
        if not ins_list or start_oid in visited_outs:
            continue
        # BFS 提取当前连通分量
        comp_outs: set = set()
        comp_ins: set = set()
        q = _deque([("O", start_oid)])
        visited_outs.add(start_oid)
        comp_outs.add(start_oid)
        while q:
            side, nid = q.popleft()
            if side == "O":
                for nb in _out_to_ins[nid]:
                    if nb not in visited_ins:
                        visited_ins.add(nb)
                        comp_ins.add(nb)
                        q.append(("I", nb))
            else:
                for nb in _in_to_outs[nid]:
                    if nb not in visited_outs:
                        visited_outs.add(nb)
                        comp_outs.add(nb)
                        q.append(("O", nb))

        # 仅当分量平衡且迭代度-1 消元可将整个分量完全清空时，提交该分量的唯一完备匹配
        solved_pairs: List[tuple] = []
        solved_uniquely = False
        if len(comp_outs) == len(comp_ins):
            loc_out = {oid: set(_out_to_ins[oid]) for oid in comp_outs}
            loc_in = {iid: set(_in_to_outs[iid]) for iid in comp_ins}
            stranded = False
            while loc_out and loc_in:
                progressed = False
                for oid in list(loc_out.keys()):
                    ins = loc_out.get(oid)
                    if ins is None:
                        continue
                    if len(ins) == 0:
                        stranded = True
                        break
                    if len(ins) == 1:
                        iid = next(iter(ins))
                        solved_pairs.append((oid, iid))
                        loc_out.pop(oid, None)
                        loc_in.pop(iid, None)
                        for s in loc_in.values():
                            s.discard(oid)
                        for s in loc_out.values():
                            s.discard(iid)
                        progressed = True
                if stranded:
                    break
                for iid in list(loc_in.keys()):
                    outs = loc_in.get(iid)
                    if outs is None:
                        continue
                    if len(outs) == 0:
                        stranded = True
                        break
                    if len(outs) == 1:
                        oid = next(iter(outs))
                        solved_pairs.append((oid, iid))
                        loc_in.pop(iid, None)
                        loc_out.pop(oid, None)
                        for s in loc_in.values():
                            s.discard(oid)
                        for s in loc_out.values():
                            s.discard(iid)
                        progressed = True
                if stranded or not progressed:
                    break
            solved_uniquely = (not stranded) and (not loc_out) and (not loc_in)

        if solved_uniquely:
            for oid, iid in solved_pairs:
                _unique_out_to_in[oid] = iid
                _unique_in_to_out[iid] = oid
        else:
            for oid in sorted(comp_outs):
                out_info = _out_info_map.get(oid)
                if out_info:
                    if len(_out_to_ins[oid]) > 1:
                        skipped_sells.append(
                            f"{out_info[1]} {out_info[2]} 吸收合并存在多个候选到账证券，未自动承接成本，请手工核对"
                        )
                    else:
                        skipped_sells.append(
                            f"{out_info[1]} {out_info[2]} 吸收合并所属候选组存在多对一或环状歧义，未自动承接成本，请手工核对"
                        )
                    _warned_merge_out_ids.add(oid)
            for iid in sorted(comp_ins):
                if len(_in_to_outs[iid]) > 1:
                    in_info = _in_info_map.get(iid)
                    if in_info:
                        skipped_sells.append(
                            f"{in_info[1]} {in_info[2]} 合并到账对应多个候选转出证券，未自动承接成本，请手工核对"
                        )

    # 同日合并依赖拓扑排序（Kahn + heapq 保原序）：
    # 一次性满足当天所有「个股内部先后顺序」与所有「已确认合并 MERGE_OUT → 到账」边，
    # 彻底支持同日连续换股（如 A → B → C）且不破坏任何股票自身的买卖顺序。
    import heapq as _heapq
    same_day_merger_dates = {
        _tx_by_id[oid]["date"]
        for oid, iid in _unique_out_to_in.items()
        if oid in _tx_by_id and iid in _tx_by_id and _tx_by_id[oid]["date"] == _tx_by_id[iid]["date"]
    }
    if same_day_merger_dates:
        reordered_txs = []
        i = 0
        n_txs = len(txs)
        while i < n_txs:
            cur_date = txs[i]["date"]
            j = i
            while j < n_txs and txs[j]["date"] == cur_date:
                j += 1
            day_slice = txs[i:j]
            if cur_date not in same_day_merger_dates or len(day_slice) <= 1:
                reordered_txs.extend(day_slice)
            else:
                def _run_kahn(slice_rows, pairs_out_to_in):
                    _id_to_pos = {t["id"]: idx for idx, t in enumerate(slice_rows)}
                    _adj: Dict[int, List[int]] = {idx: [] for idx in range(len(slice_rows))}
                    _indeg = [0] * len(slice_rows)
                    _last_by_code: Dict[str, int] = {}
                    for idx, t in enumerate(slice_rows):
                        code = t["ts_code"]
                        if code in _last_by_code:
                            u = _last_by_code[code]
                            _adj[u].append(idx)
                            _indeg[idx] += 1
                        _last_by_code[code] = idx
                    _merger_edges = []
                    for oid, iid in pairs_out_to_in.items():
                        if oid in _id_to_pos and iid in _id_to_pos:
                            u, v = _id_to_pos[oid], _id_to_pos[iid]
                            _merger_edges.append((oid, iid, u, v))
                            if v not in _adj[u]:
                                _adj[u].append(v)
                                _indeg[v] += 1
                    _heap = [idx for idx, d in enumerate(_indeg) if d == 0]
                    _heapq.heapify(_heap)
                    _topo = []
                    while _heap:
                        u = _heapq.heappop(_heap)
                        _topo.append(slice_rows[u])
                        for v in _adj[u]:
                            _indeg[v] -= 1
                            if _indeg[v] == 0:
                                _heapq.heappush(_heap, v)
                    return _topo, _indeg, _merger_edges

                topo_order, rem_indeg, same_day_edges = _run_kahn(day_slice, _unique_out_to_in)
                if len(topo_order) < len(day_slice):
                    # 同日合并依赖成环：撤回涉及环的所有同日配对并告警，绝不静默丢弃成本；剩余无环配对重新拓扑排序
                    cyclic_pos = {idx for idx, d in enumerate(rem_indeg) if d > 0}
                    dropped_pairs = [
                        (oid, iid) for oid, iid, u, v in same_day_edges
                        if u in cyclic_pos or v in cyclic_pos
                    ]
                    if not dropped_pairs:
                        dropped_pairs = [(oid, iid) for oid, iid, _, _ in same_day_edges]
                    for oid, iid in dropped_pairs:
                        _unique_out_to_in.pop(oid, None)
                        _unique_in_to_out.pop(iid, None)
                        _warned_merge_out_ids.add(oid)
                        out_t = _tx_by_id.get(oid)
                        in_t = _tx_by_id.get(iid)
                        if out_t and in_t:
                            skipped_sells.append(
                                f"{out_t['ts_code']} → {in_t['ts_code']} {cur_date} 存在同日吸收合并循环依赖，未自动承接成本，请手工核对"
                            )
                    topo_order, _, _ = _run_kahn(day_slice, _unique_out_to_in)
                reordered_txs.extend(topo_order if len(topo_order) == len(day_slice) else day_slice)
            i = j
        txs = reordered_txs

    _merge_cost_by_out_id: Dict[int, tuple] = {}  # out_tx_id -> (out_ts_code, out_cost)
    _applied_merge_out_ids: set = set()           # 实际完成到账侧承接的 MERGE_OUT ID 集合
    _persisted_inherited_updates: List[tuple] = []  # (inherited_cost, peer_id, tx_id)

    # 资金流水（逐笔按整数分量化，与 _compute_account_baselines 同口径）
    if "capital_flows" in {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
        c.execute("""
            SELECT flow_type, amount FROM capital_flows WHERE account_id = ? ORDER BY date ASC, id ASC
        """, (account_id,))
        for cf in c.fetchall():
            if cf["flow_type"] == "DEPOSIT":
                cash_cents += to_cents(cf["amount"])
            elif cf["flow_type"] in ("WITHDRAW", "FEE"):
                cash_cents -= to_cents(cf["amount"])

    for tx in txs:
        tx_id    = tx["id"]
        ts_code  = tx["ts_code"]
        raw_amt  = int(tx["amount"] or 0)
        qty      = abs(raw_amt)
        total    = float(tx["total_amt"] or 0.0)
        fee      = float(tx["fee"] or 0.0)
        stamp    = float(tx["stamp_tax"] or 0.0)
        ttype    = tx["trans_type"]
        name     = tx["name"] or ""
        tx_date  = tx["date"] or ""
        remarks  = tx["remarks"]

        if ts_code not in holdings:
            holdings[ts_code] = {"name": name, "qty": 0, "total_cost": 0.0}
            cycle_states[ts_code] = _new_cycle_state(0, 0.0)

        h = holdings[ts_code]
        st = cycle_states[ts_code]
        if name:
            h["name"] = name

        if ttype == "BUY":
            if h["qty"] == 0 and qty > 0:
                if st["has_closed_cycle"] and st["cur_rebuy_date"] is None and tx_date:
                    st["cur_rebuy_date"] = tx_date
                _maybe_apply_active_delta(h, st)
            matched_out_id = _unique_in_to_out.get(tx_id)
            if matched_out_id is not None and matched_out_id in _merge_cost_by_out_id:
                out_code, transferred_cost = _merge_cost_by_out_id.pop(matched_out_id)
                _applied_merge_out_ids.add(matched_out_id)
                tr_cents = to_cents(transferred_cost)
                h["qty"] += qty
                h["total_cost"] = round(h["total_cost"] + from_cents(tr_cents), 3)
                st["cur_invested_cost"] = round(st["cur_invested_cost"] + from_cents(tr_cents), 3)
                st["cur_buy_cents"] += tr_cents
                if out_code in cycle_states:
                    cycle_states[out_code]["closed_buy_cents"] -= tr_cents
                if tx_date and not st["cur_first_buy_date"]:
                    st["cur_first_buy_date"] = tx_date
                _persisted_inherited_updates.append((from_cents(tr_cents), matched_out_id, tx_id))
                _persisted_inherited_updates.append((from_cents(-tr_cents), tx_id, matched_out_id))
            else:
                cost_cents = to_cents(total + fee + stamp)
                h["qty"] += qty
                h["total_cost"] = round(h["total_cost"] + from_cents(cost_cents), 3)
                st["cur_invested_cost"] = round(st["cur_invested_cost"] + from_cents(cost_cents), 3)
                cash_cents -= cost_cents
                st["cur_buy_cents"] += cost_cents
                st["cur_fee_cents"] += to_cents(fee + stamp)
                if tx_date and not st["cur_first_buy_date"]:
                    st["cur_first_buy_date"] = tx_date
            if h["qty"] > 0:
                st["cur_cycle_qtys"].add(h["qty"])

        elif ttype == "SELL":
            sell_qty = qty
            if sell_qty > h["qty"]:
                skipped_sells.append(
                    f"{ts_code}（{h['name'] or name}）{tx_date} 卖出{sell_qty}股"
                    f"（无对应买入记录，已跳过未入库，请先补录底仓或手动补录）"
                )
                all_skipped_tx_ids.add(tx_id)
                if tx_id in newly_inserted_tx_ids:
                    quarantined_ids.append(tx_id)
                continue
            pre_qty = h["qty"]
            net_cents = to_cents(total - fee - stamp)
            h["total_cost"] = round(h["total_cost"] - from_cents(net_cents), 3)
            h["qty"] -= sell_qty
            cash_cents += net_cents
            st["cur_sell_cents"] += net_cents
            st["cur_fee_cents"] += to_cents(fee + stamp)
            st["cur_had_sell"] = True
            if sell_qty > 0:
                st["cur_sell_qtys"].add(sell_qty)
                st["cur_sold_total"] += sell_qty
                st["cur_sell_qtys"].add(st["cur_sold_total"])
            if tx_date:
                st["cur_last_sell_date"] = tx_date
            if h["qty"] == 0:
                h["total_cost"] = 0.0
                _flush_cycle(st, tx_date, pre_qty, ts_code, clear_tx_id=tx_id)
            elif h["qty"] > 0:
                st["cur_invested_cost"] = invested_cost_after_sell(st["cur_invested_cost"], pre_qty, h["qty"])
                st["cur_cycle_qtys"].add(h["qty"])

        elif ttype == "RIGHTS":
            if h["qty"] <= 0:
                if _is_formal_bond_code(ts_code):
                    if st["has_closed_cycle"] and st["cur_rebuy_date"] is None and tx_date:
                        st["cur_rebuy_date"] = tx_date
                    _maybe_apply_active_delta(h, st)
                    cost_cents = to_cents(total + fee + stamp)
                    h["qty"] += qty
                    h["total_cost"] = round(h["total_cost"] + from_cents(cost_cents), 3)
                    st["cur_invested_cost"] = round(st["cur_invested_cost"] + from_cents(cost_cents), 3)
                    cash_cents -= cost_cents
                    st["cur_buy_cents"] += cost_cents
                    st["cur_fee_cents"] += to_cents(fee + stamp)
                    if tx_date and not st["cur_first_buy_date"]:
                        st["cur_first_buy_date"] = tx_date
                    if h["qty"] > 0:
                        st["cur_cycle_qtys"].add(h["qty"])
                    continue
                skipped_sells.append(
                    f"{ts_code}（{h['name'] or name}）{tx_date} 配股{qty}股"
                    f"（无对应持仓记录，已跳过未入库，请先补录底仓或手动补录）"
                )
                all_skipped_tx_ids.add(tx_id)
                if tx_id in newly_inserted_tx_ids:
                    quarantined_ids.append(tx_id)
                continue
            rights_cents = to_cents(total + fee + stamp)
            h["qty"] += qty
            h["total_cost"] = round(h["total_cost"] + from_cents(rights_cents), 3)
            st["cur_invested_cost"] = round(st["cur_invested_cost"] + from_cents(rights_cents), 3)
            cash_cents -= rights_cents
            st["cur_buy_cents"] += rights_cents
            st["cur_fee_cents"] += to_cents(fee + stamp)
            if tx_date and not st["cur_first_buy_date"]:
                st["cur_first_buy_date"] = tx_date
            if h["qty"] > 0:
                st["cur_cycle_qtys"].add(h["qty"])

        elif ttype == "DIVIDEND":
            div_cents = to_cents(total)
            target, warn = _classify_post_rebuy_equity(
                "DIVIDEND", tx_date, tx["share_basis"], remarks, ts_code,
                st["last_closed_date"], st["last_closed_pre_clear_qty"],
                st["cur_rebuy_date"], h["qty"], st["cur_had_sell"],
                closed_possible_qtys=st["closed_cycle_qtys"],
                active_possible_qtys=st["cur_cycle_qtys"],
            )
            if warn and out_attribution_warnings is not None:
                out_attribution_warnings.append(warn)
            if target == "closed":
                st["closed_div_cents"] += div_cents
            else:
                if h["qty"] > 0:
                    h["total_cost"] = round(h["total_cost"] - from_cents(div_cents), 3)
                st["cur_div_cents"] += div_cents
            cash_cents += div_cents

        elif ttype == "DIVIDEND_TAX":
            tax_cents = to_cents(total)
            target, warn = _classify_post_rebuy_equity(
                "DIVIDEND_TAX", tx_date, tx["share_basis"], remarks, ts_code,
                st["last_closed_date"], st["last_closed_pre_clear_qty"],
                st["cur_rebuy_date"], h["qty"], st["cur_had_sell"],
                closed_possible_qtys=st["closed_cycle_qtys"],
                active_possible_qtys=st["cur_cycle_qtys"],
                closed_sell_qtys=st["closed_sell_qtys"],
                active_sell_qtys=st["cur_sell_qtys"],
            )
            if warn and out_attribution_warnings is not None:
                out_attribution_warnings.append(warn)
            if target == "closed":
                st["closed_div_tax_cents"] += tax_cents
                st["closed_fee_cents"] += tax_cents
            else:
                if h["qty"] > 0:
                    h["total_cost"] = round(h["total_cost"] + from_cents(tax_cents), 3)
                st["cur_div_tax_cents"] += tax_cents
                st["cur_fee_cents"] += tax_cents
            cash_cents -= tax_cents

        elif ttype == "SPLIT":
            if raw_amt < 0 and h["qty"] + raw_amt < 0:
                skipped_sells.append(
                    f"{ts_code}（{h['name'] or name}）{tx_date} 合股/缩股{raw_amt}股"
                    f"（超过当前持仓{h['qty']}股，已跳过未入库，请核对底仓）"
                )
                all_skipped_tx_ids.add(tx_id)
                if tx_id in newly_inserted_tx_ids:
                    quarantined_ids.append(tx_id)
                continue
            pre_qty = h["qty"]
            if raw_amt > 0 and pre_qty == 0:
                if st["has_closed_cycle"] and st["cur_rebuy_date"] is None and tx_date:
                    st["cur_rebuy_date"] = tx_date
                _maybe_apply_active_delta(h, st)
            h["qty"] += raw_amt
            if h["qty"] == 0:
                h["total_cost"] = 0.0
                if pre_qty > 0:
                    _flush_cycle(st, tx_date, pre_qty, ts_code, clear_tx_id=tx_id)
            elif h["qty"] > 0:
                st["cur_cycle_qtys"].add(h["qty"])

        elif ttype == "MERGE_OUT":
            if qty > 0 and qty != h["qty"]:
                skipped_sells.append(
                    f"{ts_code}（{h['name'] or name}）{tx_date} 合并/退市转出{qty}股"
                    f"（与当前持仓{h['qty']}股不一致，已跳过未入库，请核对底仓或确认是否为部分转出）"
                )
                all_skipped_tx_ids.add(tx_id)
                _warned_merge_out_ids.add(tx_id)
                if tx_id in newly_inserted_tx_ids:
                    quarantined_ids.append(tx_id)
                continue
            pre_qty = h["qty"]
            if tx_id in _unique_out_to_in:
                out_cost = float(h["total_cost"])
                _merge_cost_by_out_id[tx_id] = (ts_code, out_cost)
            h["total_cost"] = 0.0
            h["qty"] = 0
            st["had_closed_merger_out"] = True
            _flush_cycle(st, tx_date, pre_qty, ts_code, clear_tx_id=tx_id)

        elif ttype == "TRANSFER_OUT":
            if qty <= 0:
                continue
            if qty > h["qty"]:
                skipped_sells.append(
                    f"{ts_code}（{h['name'] or name}）{tx_date} 股份转出{qty}股"
                    f"（超过当前持仓{h['qty']}股，已跳过未入库，请核对底仓）"
                )
                all_skipped_tx_ids.add(tx_id)
                if tx_id in newly_inserted_tx_ids:
                    quarantined_ids.append(tx_id)
                continue
            pre_qty = h["qty"]
            removed_cost, st["cur_invested_cost"], removed_cents = transfer_out_cost_split(
                st["cur_invested_cost"], pre_qty, qty
            )
            h["qty"] -= qty
            h["total_cost"] = round(h["total_cost"] - removed_cost, 3)
            st["cur_buy_cents"] -= removed_cents
            if h["qty"] == 0:
                h["total_cost"] = 0.0
                _flush_cycle(st, tx_date, pre_qty, ts_code, clear_tx_id=tx_id)
            else:
                st["cur_cycle_qtys"].add(h["qty"])

        elif ttype == "MERGE_IN":
            if h["qty"] == 0 and qty > 0:
                if st["has_closed_cycle"] and st["cur_rebuy_date"] is None and tx_date:
                    st["cur_rebuy_date"] = tx_date
                _maybe_apply_active_delta(h, st)
            matched_out_id = _unique_in_to_out.get(tx_id)
            if matched_out_id is not None and matched_out_id in _merge_cost_by_out_id:
                out_code, transferred_cost = _merge_cost_by_out_id.pop(matched_out_id)
                _applied_merge_out_ids.add(matched_out_id)
                tr_cents = to_cents(transferred_cost)
                h["qty"] += qty
                h["total_cost"] = round(h["total_cost"] + from_cents(tr_cents), 3)
                st["cur_invested_cost"] = round(st["cur_invested_cost"] + from_cents(tr_cents), 3)
                st["cur_buy_cents"] += tr_cents
                if out_code in cycle_states:
                    cycle_states[out_code]["closed_buy_cents"] -= tr_cents
                if tx_date and not st["cur_first_buy_date"]:
                    st["cur_first_buy_date"] = tx_date
                if h["qty"] > 0:
                    st["cur_cycle_qtys"].add(h["qty"])
                _persisted_inherited_updates.append((from_cents(tr_cents), matched_out_id, tx_id))
                _persisted_inherited_updates.append((from_cents(-tr_cents), tx_id, matched_out_id))
            else:
                h["qty"] += qty

    # 收尾校验：对清仓后手工恢复持仓（无复买流水）的情况补施活跃周期差额；
    # 若任一股票存在复买后手工成本/股数差额但在导入重放后未命中原清仓周期边界，整批回滚拒绝继续！
    for _ck_code, _ck_st in cycle_states.items():
        if _ck_st["active_qty_delta"] != 0 or abs(_ck_st["active_cost_delta"]) > 1e-6:
            _maybe_apply_active_delta(holdings[_ck_code], _ck_st)
            if not _ck_st["active_delta_applied"]:
                raise LedgerConflictError(
                    f"{_ck_code} 导入后历史清仓周期结构变化，无法同时可靠保留新旧两周期的手工成本基线，"
                    f"已整批回滚，请先人工核对"
                )

    # 守卫：以实际完成到账承接的转出集合为准，为全部未承接（含无到账候选）且非人工拆对的股票 MERGE_OUT 显式告警
    for tx in txs:
        if (
            tx["trans_type"] == "MERGE_OUT"
            and _is_stock_code(tx["ts_code"])
            and (tx["remarks"] or "") != "摘牌/注销"
            and not tx["merger_unpaired"]
            and tx["id"] not in _applied_merge_out_ids
            and tx["id"] not in _warned_merge_out_ids
        ):
            skipped_sells.append(
                f"{tx['ts_code']} {tx['date']} 吸收合并未匹配到对应到账证券，已保留原归档成本，请手工核对或补录到账流水"
            )

    if out_all_skipped is not None:
        out_all_skipped.update(all_skipped_tx_ids)

    # 持久化吸收合并承接成本与双方配对 ID（后续导入/卖出/删改直接复用）；同步清除历史非法错配的持久化关联并置 merger_unpaired=1 防止再次自动配回
    if has_inh and has_mp:
        _has_mu = "merger_unpaired" in tx_cols
        for bad_id in _invalid_persisted_merge_ids:
            if _has_mu:
                c.execute(
                    "UPDATE transactions SET inherited_cost = 0.0, merge_peer_id = NULL, merger_unpaired = 1 WHERE id = ?",
                    (bad_id,),
                )
            else:
                c.execute(
                    "UPDATE transactions SET inherited_cost = 0.0, merge_peer_id = NULL WHERE id = ?",
                    (bad_id,),
                )
        for inh_val, peer_id, inh_tx_id in _persisted_inherited_updates:
            if inh_tx_id in _invalid_persisted_merge_ids or peer_id in _invalid_persisted_merge_ids:
                continue
            c.execute(
                "UPDATE transactions SET inherited_cost = ?, merge_peer_id = ? WHERE id = ?",
                (inh_val, peer_id, inh_tx_id),
            )

    # 从 transactions 移除本次新增但被跳过的异常行
    if quarantined_ids:
        placeholders = ",".join("?" for _ in quarantined_ids)
        c.execute(f"DELETE FROM transactions WHERE id IN ({placeholders})", quarantined_ids)

    # 存量跳过行持久化标记 is_unbooked = 1，有效行复位为 0
    if has_unb:
        quarantined_set = set(quarantined_ids)
        legacy_skipped = sorted(all_skipped_tx_ids - quarantined_set)
        c.execute("UPDATE transactions SET is_unbooked = 0 WHERE account_id = ?", (account_id,))
        if legacy_skipped:
            ph = ",".join("?" for _ in legacy_skipped)
            c.execute(f"UPDATE transactions SET is_unbooked = 1 WHERE id IN ({ph})", legacy_skipped)

    has_arch_table = "archived_holdings" in {
        r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    has_arch_bc = "baseline_cost" in arch_cols
    has_arch_bq = "baseline_qty" in arch_cols
    has_arch_manual_rb = "is_manual" in arch_cols

    def _build_closed_archive_payload(ts_code: str, st: dict, existing_arch) -> Optional[dict]:
        # 若调用方绕过 _compute_account_baselines 直接调 _rebuild_holdings，则兜底保留既有归档的 baseline_cost
        extra_base_cents = 0
        eff_base_cost = st["baseline_cost"]
        eff_base_qty = st["baseline_qty"]
        if ts_code not in pre_tx_baselines and existing_arch:
            ex_bc = float(existing_arch["baseline_cost"] or 0.0)
            ex_bq = int(existing_arch["baseline_qty"] or 0)
            if abs(ex_bc) > 1e-6:
                extra_base_cents = to_cents(ex_bc)
                eff_base_cost = round(ex_bc, 2)
            if ex_bq > 0:
                eff_base_qty = ex_bq

        buy_c = st["closed_buy_cents"] + extra_base_cents
        sell_c = st["closed_sell_cents"]
        net_div_c = st["closed_div_cents"] - st["closed_div_tax_cents"]
        fees_c = st["closed_fee_cents"]
        eff_first = st["closed_first_buy_date"] or (existing_arch["first_buy_date"] if existing_arch else None)
        eff_last = st["closed_last_sell_date"] or (existing_arch["last_sell_date"] if existing_arch else None)
        if (
            is_non_security_cash_code(ts_code)
            and not st["has_closed_cycle"]
            and not existing_arch
            and buy_c == 0
            and sell_c == 0
            and abs(eff_base_cost) <= 1e-6
            and eff_base_qty == 0
        ):
            return None
        if (
            not eff_first
            and not eff_last
            and not existing_arch
            and buy_c == 0
            and sell_c == 0
            and net_div_c == 0
            and abs(eff_base_cost) <= 1e-6
            and eff_base_qty == 0
        ):
            return None
        profit_c = sell_c + net_div_c - buy_c
        buy_f = from_cents(buy_c)
        profit_f = from_cents(profit_c)
        _bm_pl = pre_tx_baselines.get(ts_code) or {}
        _pl_sao = (
            _bm_pl.get("snapshot_as_of_persist")
            or _bm_pl.get("baseline_snapshot_as_of")
            or _old_snapshot_as_of.get(ts_code)
        )
        _pl_sao_s = (str(_pl_sao).strip() if _pl_sao else None) or None
        return {
            "total_buy_amount": buy_f,
            "total_sell_amount": from_cents(sell_c),
            "total_dividend": from_cents(net_div_c),
            "total_profit": profit_f,
            "profit_pct": round(profit_f / buy_f * 100, 2) if buy_f > 0 else 0.0,
            "total_fees": from_cents(fees_c),
            "first_buy_date": eff_first,
            "last_sell_date": eff_last,
            "last_closed_date": st["last_closed_date"],
            "last_closed_tx_id": st["last_closed_tx_id"],
            "baseline_cost": eff_base_cost,
            "baseline_qty": eff_base_qty,
            "snapshot_as_of": _pl_sao_s,
        }

    # 写回 holdings；存在已完成周期（含同批[买入、卖清、复买]）或最终清仓时按整数分写入/更新 archived_holdings
    for ts_code, h in holdings.items():
        st = cycle_states[ts_code]
        existing_arch = None
        if has_arch_table:
            b_c_sel = "COALESCE(baseline_cost, 0.0) AS baseline_cost" if has_arch_bc else "0.0 AS baseline_cost"
            b_q_sel = "COALESCE(baseline_qty, 0) AS baseline_qty" if has_arch_bq else "0 AS baseline_qty"
            man_where_rb = " AND COALESCE(is_manual, 0) != 1" if has_arch_manual_rb else ""
            existing_arch = c.execute(
                f"SELECT id, {b_c_sel}, {b_q_sel}, first_buy_date, last_sell_date "
                f"FROM archived_holdings WHERE account_id=? AND ts_code=?{man_where_rb} ORDER BY id DESC LIMIT 1",
                (account_id, ts_code),
            ).fetchone()

        if h["qty"] > 0:
            cost_price = h["total_cost"] / h["qty"] if h["qty"] > 0 else 0
            preserved_buy_pb = _old_buy_pb.get(ts_code, 0.0)
            now_ts = sh_timestamp_str()
            preserved_created_at = _old_created_at.get(ts_code) or now_ts
            _bmeta_rb = pre_tx_baselines.get(ts_code) or {}
            preserved_sao = (
                None if st["has_closed_cycle"]
                else (_bmeta_rb.get("snapshot_as_of_persist") or _old_snapshot_as_of.get(ts_code))
            )
            _ins_h_cols = ["account_id", "ts_code", "name", "quantity", "cost_price", "total_cost", "buy_pb"]
            _ins_h_vals = [account_id, ts_code, h["name"], h["qty"], round(cost_price, 4), round(h["total_cost"], 3), preserved_buy_pb]
            if _has_h_sao_rb:
                _ins_h_cols.append("snapshot_as_of")
                _ins_h_vals.append(preserved_sao)
            _ins_h_cols.extend(["created_at", "updated_at"])
            _ins_h_vals.extend([preserved_created_at, now_ts])
            c.execute(
                f"INSERT INTO holdings ({', '.join(_ins_h_cols)}) VALUES ({', '.join('?' for _ in _ins_h_cols)})",
                tuple(_ins_h_vals),
            )
            if has_arch_table:
                if st["has_closed_cycle"]:
                    payload = _build_closed_archive_payload(ts_code, st, existing_arch)
                    if payload:
                        _upsert_archived_stats(c, account_id, ts_code, h["name"] or ts_code, payload)
                else:
                    if "is_manual" in table_columns(c, "archived_holdings"):
                        c.execute(
                            "DELETE FROM archived_holdings WHERE account_id=? AND ts_code=? AND is_manual = 0",
                            (account_id, ts_code),
                        )
                    else:
                        c.execute("DELETE FROM archived_holdings WHERE account_id=? AND ts_code=?",
                                  (account_id, ts_code))
        elif has_arch_table:
            payload = _build_closed_archive_payload(ts_code, st, existing_arch)
            if payload:
                _upsert_archived_stats(c, account_id, ts_code, h["name"] or ts_code, payload)

    # 纯快照底仓原样插回（保留原始 created_at / updated_at / snapshot_as_of，不伪造快照日期）
    for _snap in _snapshot_rows:
        if _snap["ts_code"] in holdings:
            continue
        _sn_cols = ["account_id", "ts_code", "name", "quantity", "cost_price", "total_cost", "buy_pb"]
        _sn_vals = [
            account_id, _snap["ts_code"], _snap["name"], _snap["quantity"],
            _snap["cost_price"] or 0.0, _snap["total_cost"] or 0.0, _snap["buy_pb"] or 0.0,
        ]
        if _has_h_sao_rb:
            _sn_cols.append("snapshot_as_of")
            _sn_vals.append(_snap.get("snapshot_as_of"))
        _sn_cols.extend(["created_at", "updated_at"])
        _sn_vals.extend([_snap["created_at"], _snap["updated_at"]])
        c.execute(
            f"INSERT INTO holdings ({', '.join(_sn_cols)}) VALUES ({', '.join('?' for _ in _sn_cols)})",
            tuple(_sn_vals),
        )

    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='repo_trades'").fetchone():
        for _rp in c.execute(
            "SELECT COALESCE(net_profit, 0.0) AS net_profit FROM repo_trades WHERE account_id = ? AND status = 'CLOSED'",
            (account_id,),
        ).fetchall():
            cash_cents += to_cents(_rp["net_profit"])

    c.execute("UPDATE accounts SET cash_balance = ? WHERE id = ?",
              (from_cents(cash_cents), account_id))

    return skipped_sells, quarantined_ids



# ──────────────────────────────────────────
# 华林证券解析器（仅 CSV）
# ──────────────────────────────────────────

# 华林证券 CSV 字段说明：
#   日    期  业务标志  银    行  证券代码  证券名称  股东账号
#   价    格  发 生 数  发生金额  资金余额
#   手 续 费  印 花 税  过 户 费  净手续费  财汇局征费
#   操作方式  备    注
#
# 列名含多余空格，需 strip 后比较。
# 发生金额：买入为负，卖出为正；发 生 数 始终为正。

HUALIN_TYPE_MAP = {
    # 买入
    "证券买入":     ("BUY",          False),
    "港股通买入":   ("BUY",          True),
    "新股入账":     ("BUY",          True),
    "中签股份下账": ("BUY",          True),
    "申购中签":     ("BUY",          True),
    "指定入账":     ("XFER_IN",      True),   # 从其他账户转入持仓，同转托管入
    "股份认领":     ("BUY",          True),   # 开户时带入的持仓
    # 卖出
    "证券卖出":     ("SELL",         False),
    "港股通卖出":   ("SELL",         True),
    "股份转出":         ("TRANSFER_OUT", True),  # 统一走 _classify_hualin_transfer_out 严格分类
    # 配股
    "配股入账":     ("RIGHTS",       True),
    "配股缴款":     ("RIGHTS",       True),
    "配售股份":     ("RIGHTS",       True),
    "配售缴款":     ("RIGHTS",       True),
    # 送股（股票股利）
    "红股入账":     ("SPLIT",        True),
    # 现金分红（qty=0）或送转股（qty>0）在解析时分别处理
    "红利入账":     ("DIVIDEND",     False),
    # 债券利息
    "债券兑息":             ("DIVIDEND",     False),
    "债券兑息兑付扣税":     ("DIVIDEND",     False),
    # 股息税
    "股息红利差异扣税": ("DIVIDEND_TAX", False),
    # 基金上折/下折按有符号 SPLIT 处理
    "基金上折":     ("SPLIT",        True),
    "基金下折":     ("SPLIT",        True),
    # 银证转账
    "银行转证券":   ("DEPOSIT",      False),
    "证券转银行":   ("WITHDRAW",     False),
    "利息归本":     ("DEPOSIT",      False),  # 账户利息入账，与民生/平安处理一致
}

HUALIN_IGNORE = {
    "融券回购", "融券购回",          # 融资融券，不影响现货持仓

    "港股通组合费",                   # 手续费，不影响持仓
    "删除过期证券",                   # 无效证券清理
    "开放基金申购",                   # 基金，不处理
    "新股申购", "申购还款",           # 打新流程，成交前无须处理
    "指定交易",                       # 指定交易关系，无实际交割
    "配股权证",                       # 权证，不处理
}


def _parse_hualin_pc_tsv_rows(
    header: List[str],
    data_rows: List[List[str]],
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
    defer_fund_xfer_dedup: bool = False,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析华林证券电脑端（通达信版）导出的 A 股交割单或港股通交割单（TSV，含 ="..." 文本包裹）。"""
    import hashlib as _hashlib
    from web.backend.services.fx_rates import is_hk_hkd_counter as _hl_is_hkd

    col_idx = {
        str(_unwrap_excel_text(h) or "").strip(): i
        for i, h in enumerate(header)
        if str(_unwrap_excel_text(h) or "").strip()
    }
    is_hk_connect = "结算汇率" in col_idx

    def _cell(row: List[str], col_name: str, default: str = "") -> str:
        idx = col_idx.get(col_name)
        if idx is None or idx >= len(row):
            return default
        val = _unwrap_excel_text(row[idx])
        return default if val is None else str(val).strip()

    transactions: List[Dict] = []
    capital_flows: List[Dict] = []
    warnings: List[str] = []
    skipped: List[Dict] = []
    ipo_debits: List[Dict[str, Any]] = []
    same_day_sh_codes: Dict[Tuple[str, str], set] = {}

    _HL_PC_IGNORE = {
        "新股申购", "申购还款", "指定交易", "配股权证", "删除过期证券",
    }
    _HL_PC_DEBIT_BIZ = {"配售缴款", "申购中签", "配股缴款"}
    _HL_PC_ARRIVAL_BIZ = {"新股入账", "新股入帐", "配股入账", "配股入帐"}

    for row_idx, row in enumerate(data_rows, start=2):
        if not row:
            continue
        date_raw = _cell(row, "成交日期")
        if not date_raw or date_raw == "合计":
            continue
        try:
            date_str = _parse_date(date_raw)
        except Exception:
            warnings.append(f"第{row_idx}行日期格式异常: {date_raw}")
            continue

        biz_type = _cell(row, "业务名称")
        if not biz_type or biz_type in _HL_PC_IGNORE:
            continue

        code_raw = _normalize_raw_code_digits(_cell(row, "证券代码")) or _cell(row, "证券代码")
        name = _cell(row, "证券名称")
        price = _to_float(_cell(row, "成交价格"))
        qty_raw = _cell(row, "成交数量")
        rem_raw = _cell(row, "剩余数量")
        strict_qty = _strict_finite_number(qty_raw)
        strict_rem_qty = _strict_finite_number(rem_raw)
        quantity = strict_qty if strict_qty is not None else 0.0
        rem_qty = strict_rem_qty if strict_rem_qty is not None else 0.0
        amt_val = _to_float(_cell(row, "成交金额"))
        fund_chg = _to_float(_cell(row, "清算金额"))  # 正=现金入账，负=现金出账
        trade_no = _cell(row, "成交编号")
        sh_code = _cell(row, "股东代码")
        if sh_code and code_raw:
            _sh_ts = _infer_ts_code(code_raw)
            if _sh_ts:
                same_day_sh_codes.setdefault((date_str, _sh_ts), set()).add(sh_code)

        # ── 港股通交割单 ──
        if is_hk_connect:
            if biz_type == "港股通组合费":
                fee_amt = round(abs(fund_chg), 2)
                if fee_amt > 0:
                    capital_flows.append({
                        "flow_type": "FEE",
                        "amount":    fee_amt,
                        "date":      date_str,
                        "remarks":   biz_type,
                    })
                continue

            ts_code = _infer_ts_code(code_raw)
            if biz_type in ("港股通买入", "港股通卖出"):
                if not ts_code or quantity == 0:
                    continue
                sys_type = "BUY" if biz_type == "港股通买入" else "SELL"
                qty_int = int(abs(quantity))
                stamp_tax = round(abs(_to_float(_cell(row, "印花税"))), 2)
                raw_fee = round(
                    abs(_to_float(_cell(row, "手续费")))
                    + abs(_to_float(_cell(row, "交易征费")))
                    + abs(_to_float(_cell(row, "交易费")))
                    + abs(_to_float(_cell(row, "交易系统使用费")))
                    + abs(_to_float(_cell(row, "股份交收费")))
                    + abs(_to_float(_cell(row, "其他费")))
                    + abs(_to_float(_cell(row, "财汇局征费"))),
                    2,
                )
                total_amt = round(abs(amt_val), 2) if abs(amt_val) > 0 else round(abs(price * qty_int), 2)
                fee = raw_fee
                if sys_type == "BUY" and fund_chg < 0:
                    actual_out = round(abs(fund_chg), 2)
                    if abs(actual_out - (total_amt + fee + stamp_tax)) >= 0.005:
                        res_fee = round(actual_out - total_amt - stamp_tax, 2)
                        if res_fee >= 0:
                            fee = res_fee
                        else:
                            total_amt = round(max(0.0, actual_out - fee - stamp_tax), 2)
                elif sys_type == "SELL" and fund_chg > 0:
                    actual_in = round(fund_chg, 2)
                    if abs(actual_in - (total_amt - fee - stamp_tax)) >= 0.005:
                        res_fee = round(total_amt - actual_in - stamp_tax, 2)
                        if res_fee >= 0:
                            fee = res_fee
                        else:
                            total_amt = round(actual_in + fee + stamp_tax, 2)
                settle_fx = _to_float(_cell(row, "结算汇率"))
                price_cny = price if price > 0 else (total_amt / qty_int if qty_int else 0.0)
                if _hl_is_hkd(ts_code) and 0.5 < settle_fx < 2.0:
                    calc_price = round(price_cny / settle_fx, 4)
                    p_curr = "HKD"
                    p_fx = round(settle_fx, 6)
                else:
                    calc_price = round(price_cny, 4)
                    p_curr = "CNY"
                    p_fx = 1.0
                transactions.append({
                    "ts_code":        ts_code,
                    "name":           name,
                    "trans_type":     sys_type,
                    "price":          calc_price,
                    "amount":         qty_int,
                    "total_amt":      round(total_amt, 2),
                    "fee":            round(fee, 2),
                    "stamp_tax":      round(stamp_tax, 2),
                    "date":           date_str,
                    "remarks":        None,
                    "price_currency": p_curr,
                    "fx_rate":        p_fx,
                })
                continue

            if biz_type in ("港股通红利发放", "港股通红利入账"):
                cash_div = round(abs(fund_chg), 2)
                if ts_code and cash_div > 0:
                    transactions.append({
                        "ts_code":    ts_code,
                        "name":       name,
                        "trans_type": "DIVIDEND",
                        "price":      0.0,
                        "amount":     0,
                        "total_amt":  cash_div,
                        "fee":        0.0,
                        "stamp_tax":  0.0,
                        "date":       date_str,
                        "remarks":    biz_type,
                    })
                continue

            if biz_type in ("港股通红利税", "港股通股息红利税", "港股通红利差异扣税"):
                tax_amt = round(abs(fund_chg), 2)
                if ts_code and tax_amt > 0:
                    transactions.append({
                        "ts_code":    ts_code,
                        "name":       name,
                        "trans_type": "DIVIDEND_TAX",
                        "price":      0.0,
                        "amount":     0,
                        "total_amt":  tax_amt,
                        "fee":        0.0,
                        "stamp_tax":  0.0,
                        "date":       date_str,
                        "remarks":    biz_type,
                    })
                continue

            if biz_type in ("港股通红股", "港股通红股入账"):
                if ts_code and abs(quantity) > 0:
                    transactions.append({
                        "ts_code":    ts_code,
                        "name":       name,
                        "trans_type": "SPLIT",
                        "price":      0.0,
                        "amount":     int(abs(quantity)),
                        "total_amt":  0.0,
                        "fee":        0.0,
                        "stamp_tax":  0.0,
                        "date":       date_str,
                        "remarks":    biz_type,
                    })
                continue

            warnings.append(f"第{row_idx}行未知港股通业务类型: [{biz_type}]，已跳过")
            continue

        # ── A 股电脑端交割单 ──
        # 1) 国债逆回购（走独立 repo_trades 双向配对引擎）
        if biz_type in ("通用回购逆回购", "通用回购逆回购购回"):
            ts_code = _infer_ts_code(code_raw)
            if not ts_code or not trade_no:
                reason = "缺少成交编号" if not trade_no else "证券代码无法识别"
                warnings.append(
                    f"⚠️ 第{row_idx}行逆回购业务（{biz_type} {name or code_raw} {date_str}）{reason}，未能接入逆回购配对引擎，请人工核对"
                )
                skipped.append({
                    "row": row_idx,
                    "date": date_str,
                    "biz_type": biz_type,
                    "code": code_raw,
                    "name": name,
                    "amount": int(abs(quantity)),
                    "fund_chg": round(fund_chg, 2),
                    "reason": f"逆回购{reason}",
                })
                continue
            if repo_events_out is not None:
                fee_sum = round(
                    abs(_to_float(_cell(row, "佣金")))
                    + abs(_to_float(_cell(row, "过户费")))
                    + abs(_to_float(_cell(row, "结算费")))
                    + abs(_to_float(_cell(row, "附加费"))),
                    2,
                )
                repo_events_out.append({
                    "side":     "BUY" if biz_type == "通用回购逆回购" else "RETURN",
                    "date":     date_str,
                    "ts_code":  ts_code,
                    "name":     name,
                    "trade_no": trade_no,
                    "order_no": "",
                    "quantity": int(abs(quantity)),
                    "rate":     price,
                    "amt":      round(abs(amt_val), 2),
                    "fee":      fee_sum,
                    "fund_chg": round(fund_chg, 2),
                })
            continue

        # 2) 新股/转债/配股认购扣款（走统一 ipo_debits 文件内 + 跨文件对账引擎）
        if biz_type in _HL_PC_DEBIT_BIZ:
            debit_amt = round(abs(fund_chg) if fund_chg != 0 else abs(amt_val), 2)
            if debit_amt > 0:
                ipo_debits.append({
                    "date": date_str,
                    "code": code_raw,
                    "name": name,
                    "qty":  int(abs(quantity)),
                    "amt":  debit_amt,
                })
            continue

        # 3) 银证转账 / 利息归本
        if biz_type in ("银行转证券", "利息归本", "证券转银行"):
            cf_amt = round(abs(fund_chg), 2)
            if cf_amt > 0:
                capital_flows.append({
                    "flow_type": "WITHDRAW" if biz_type == "证券转银行" else "DEPOSIT",
                    "amount":    cf_amt,
                    "date":      date_str,
                    "remarks":   biz_type,
                })
            continue

        ts_code = _infer_ts_code(code_raw)

        # 4) 买卖 / 基金申购
        if biz_type in ("证券买入", "证券卖出", "开放基金申购", "上证LOF申购"):
            if not ts_code or quantity == 0:
                continue
            sys_type = "SELL" if biz_type == "证券卖出" else "BUY"
            qty_int = int(abs(quantity))
            stamp_tax = round(abs(_to_float(_cell(row, "印花税"))), 2)
            fee = round(
                abs(_to_float(_cell(row, "佣金")))
                + abs(_to_float(_cell(row, "过户费")))
                + abs(_to_float(_cell(row, "结算费")))
                + abs(_to_float(_cell(row, "附加费"))),
                2,
            )
            total_amt = round(abs(amt_val), 2) if abs(amt_val) > 0 else round(abs(price * qty_int), 2)
            if sys_type == "BUY" and fund_chg < 0:
                actual_out = round(abs(fund_chg), 2)
                if abs(actual_out - (total_amt + fee + stamp_tax)) >= 0.005:
                    res_fee = round(actual_out - total_amt - stamp_tax, 2)
                    if res_fee >= 0:
                        fee = res_fee
                    else:
                        total_amt = round(max(0.0, actual_out - fee - stamp_tax), 2)
            elif sys_type == "SELL" and fund_chg > 0:
                actual_in = round(fund_chg, 2)
                if abs(actual_in - (total_amt - fee - stamp_tax)) >= 0.005:
                    res_fee = round(total_amt - actual_in - stamp_tax, 2)
                    if res_fee >= 0:
                        fee = res_fee
                    else:
                        total_amt = round(actual_in + fee + stamp_tax, 2)
            calc_price = round(price if price > 0 else (total_amt / qty_int if qty_int else 0.0), 4)
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": sys_type,
                "price":      calc_price,
                "amount":     qty_int,
                "total_amt":  round(total_amt, 2),
                "fee":        round(fee, 2),
                "stamp_tax":  round(stamp_tax, 2),
                "date":       date_str,
                "remarks":    biz_type if biz_type in ("开放基金申购", "上证LOF申购") else None,
            })
            continue

        # 5) 新股入账 / 配股入账（清算金额=0 时先记零成本，由 ipo_debits/面值100/吸收合并 分别承接成本）
        if biz_type in _HL_PC_ARRIVAL_BIZ:
            if not ts_code or quantity == 0:
                continue
            qty_int = int(abs(quantity))
            if abs(fund_chg) > 0:
                tot = round(abs(fund_chg), 2)
                pr = round(tot / qty_int, 4)
            else:
                tot = 0.0
                pr = 0.0
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": "BUY",
                "price":      pr,
                "amount":     qty_int,
                "total_amt":  tot,
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    biz_type,
            })
            continue

        # 6) 红股入账 / 基金上折 / 基金下折
        if biz_type in ("红股入账", "基金上折", "基金下折"):
            if not ts_code or quantity == 0:
                continue
            signed_qty = -int(abs(quantity)) if biz_type == "基金下折" else int(abs(quantity))
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": "SPLIT",
                "price":      0.0,
                "amount":     signed_qty,
                "total_amt":  0.0,
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    biz_type,
            })
            continue

        # 7) 红利入账 / 债券兑息 / 红利税 / 债券扣税
        if biz_type in ("红利入账", "债券兑息"):
            cash_div = round(abs(fund_chg), 2)
            if ts_code and cash_div > 0:
                div_sb = int(abs(quantity))
                transactions.append({
                    "ts_code":     ts_code,
                    "name":        name,
                    "trans_type":  "DIVIDEND",
                    "price":       0.0,
                    "amount":      0,
                    "total_amt":   cash_div,
                    "fee":         0.0,
                    "stamp_tax":   0.0,
                    "date":        date_str,
                    "remarks":     biz_type,
                    "share_basis": div_sb if div_sb > 0 else None,
                })
            continue

        if biz_type in ("股息红利差异扣税", "债券兑息兑付扣税"):
            tax_amt = round(abs(fund_chg), 2)
            if ts_code and tax_amt > 0:
                tax_sb = int(abs(quantity))
                transactions.append({
                    "ts_code":     ts_code,
                    "name":        name,
                    "trans_type":  "DIVIDEND_TAX",
                    "price":       0.0,
                    "amount":      0,
                    "total_amt":   tax_amt,
                    "fee":         0.0,
                    "stamp_tax":   0.0,
                    "date":        date_str,
                    "remarks":     biz_type,
                    "share_basis": tax_sb if tax_sb > 0 else None,
                })
            continue

        # 8) 指定入账 / 股份认领 / 股份转入（零现金转入持仓；跨日及跨文件 LOF/开放基金申购防翻倍由后续消重与 fund_sub_links 统一核销）
        if biz_type in ("指定入账", "股份认领", "股份转入"):
            if not ts_code:
                continue
            if (qty_raw != "" and strict_qty is None) or (strict_qty is not None and strict_qty < 0):
                warnings.append(
                    f"第{row_idx}行 {name}({ts_code}) {biz_type} 成交数量无效"
                    f"（成交数量={qty_raw!r}，剩余数量={rem_raw!r}），已跳过请人工核对"
                )
                continue
            used_rem_fallback = False
            if strict_qty is not None and strict_qty > 0:
                eff_qty = int(round(strict_qty))
            elif strict_rem_qty is not None and strict_rem_qty > 0:
                eff_qty = int(round(strict_rem_qty))
                used_rem_fallback = True
            else:
                if rem_raw != "" and (strict_rem_qty is None or strict_rem_qty < 0):
                    warnings.append(
                        f"第{row_idx}行 {name}({ts_code}) {biz_type} 数量/剩余数量无效"
                        f"（成交数量={qty_raw!r}，剩余数量={rem_raw!r}），已跳过请人工核对"
                    )
                continue
            if eff_qty <= 0:
                continue
            is_zero_cash_fund_xfer = (biz_type == "股份转入" and abs(fund_chg) == 0)
            xfer_amt = round(abs(fund_chg) if abs(fund_chg) > 0 else abs(amt_val), 2)
            calc_price = round(price if price > 0 else (xfer_amt / eff_qty if eff_qty else 0.0), 4)
            xfer_cents = round(xfer_amt * 100)
            xfer_seq = sum(
                1 for t in transactions
                if t.get("pair_tag")
                and t["date"] == date_str
                and t["ts_code"] == ts_code
                and abs(int(t["amount"])) == eff_qty
                and round(float(t["total_amt"]) * 100) == xfer_cents
            )
            pair_tag = "xfer-" + _hashlib.sha1(
                f"hlpc|{date_str}|{ts_code}|{eff_qty}|{xfer_amt:.2f}|{xfer_seq}".encode("utf-8")
            ).hexdigest()[:12]
            xfer_tx: Dict[str, Any] = {
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": "BUY",
                "price":      calc_price,
                "amount":     eff_qty,
                "total_amt":  xfer_amt,
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    biz_type,
                "pair_tag":   pair_tag,
            }
            if is_zero_cash_fund_xfer:
                xfer_tx["_fund_xfer_zero_cash"] = True
            if biz_type == "股份认领" and used_rem_fallback:
                xfer_tx["_is_opening_claim"] = True
            transactions.append(xfer_tx)
            if xfer_amt > 0:
                capital_flows.append({
                    "flow_type": "DEPOSIT",
                    "amount":    xfer_amt,
                    "date":      date_str,
                    "remarks":   f"转入持仓({name})",
                    "pair_tag":  pair_tag,
                })
            continue

        # 9) 股份转出（调用统一分类函数：仅剩余数量明确归零且属已知吸收合并/退市证券才走 MERGE_OUT）
        if biz_type == "股份转出":
            if not ts_code or quantity == 0:
                continue
            if code_raw.startswith(_BOND_SUB_PREFIXES) or _is_bond_subscription_name(name):
                continue
            out_type, out_rem = _classify_hualin_transfer_out(ts_code, name, rem_raw, row_idx, warnings)
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": out_type,
                "price":      0.0,
                "amount":     int(abs(quantity)),
                "total_amt":  0.0,
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    out_rem,
            })
            continue

        warnings.append(f"第{row_idx}行未知业务类型: [{biz_type}]，已跳过")

    if not is_hk_connect:
        if not defer_fund_xfer_dedup:
            # 独立调用解析器（无数据库连接）时执行文件内 0~15 天唯一完备消重；走 import_flow 入库时延迟至 _write_to_db 与库内未核销申购统一建图
            sub_idxs = [
                i for i, t in enumerate(transactions)
                if t.get("trans_type") == "BUY" and t.get("remarks") in ("上证LOF申购", "开放基金申购")
            ]
            xfer_idxs = [i for i, t in enumerate(transactions) if t.get("_fund_xfer_zero_cash")]
            if sub_idxs and xfer_idxs:
                f_edges: Dict[int, set] = {}
                for xi in xfer_idxs:
                    xt = transactions[xi]
                    xd = _parse_iso_date_safe(xt.get("date"))
                    if xd is None:
                        continue
                    x_qty = int(abs(xt.get("amount") or 0))
                    for si in sub_idxs:
                        stx = transactions[si]
                        if stx.get("ts_code") != xt.get("ts_code"):
                            continue
                        if int(abs(stx.get("amount") or 0)) != x_qty:
                            continue
                        sd = _parse_iso_date_safe(stx.get("date"))
                        if sd is not None and 0 <= (xd - sd).days <= 15:
                            f_edges.setdefault(xi, set()).add(si)
                f_pairs, f_blocked_xfers, _ = _unique_match_rounds(f_edges)
                drop_tx_idxs: set = set()
                drop_cf_tags: set = set()
                for xi, si in f_pairs:
                    sub_tx = transactions[si]
                    xfer_tx = transactions[xi]
                    sub_tx["_fund_xfer_date"] = xfer_tx["date"]
                    drop_tx_idxs.add(xi)
                    if xfer_tx.get("pair_tag"):
                        drop_cf_tags.add(xfer_tx["pair_tag"])
                    warnings.append(
                        f"ℹ️ 已跳过基金申购重复到账记录：{xfer_tx['name']}（{xfer_tx['ts_code']}） "
                        f"{xfer_tx['date']} 股份转入 qty={xfer_tx['amount']}（匹配 {sub_tx['date']} {sub_tx['remarks']}）"
                    )
                for xi in sorted(f_blocked_xfers):
                    xfer_tx = transactions[xi]
                    drop_tx_idxs.add(xi)
                    if xfer_tx.get("pair_tag"):
                        drop_cf_tags.add(xfer_tx["pair_tag"])
                    warnings.append(
                        f"⚠️ 基金申购到账存在多笔候选申购，已跳过重复入股请人工核对："
                        f"{xfer_tx['name']}（{xfer_tx['ts_code']}） {xfer_tx['date']} 股份转入 qty={xfer_tx['amount']}"
                    )
                if drop_tx_idxs:
                    transactions = [t for i, t in enumerate(transactions) if i not in drop_tx_idxs]
                if drop_cf_tags:
                    capital_flows = [cf for cf in capital_flows if cf.get("pair_tag") not in drop_cf_tags]

        _apply_pingan_ipo_debits(transactions, ipo_debits, remaining_out=ipo_debits_out)

    for (_sh_dt, _sh_code), _sh_set in sorted(same_day_sh_codes.items()):
        if len(_sh_set) > 1:
            warnings.append(
                f"⚠️ {_sh_dt} {_sh_code} 同日存在多个股东代码（{', '.join(sorted(_sh_set))}）的记录，"
                f"跨股东分块顺序无法唯一确定，请人工核对"
            )

    # 华林导出文件内同日顺序即真实成交顺序（成交编号/剩余数量链可校验）：仅按日期稳定排序，绝不按业务类型重排，
    # 否则「先卖清后复买 / 先卖清后转入」会被并成单一周期。仅对可证明的同日原子依赖（基金下折+上折、开户股份认领）按标的独立局部重排。
    transactions.sort(key=lambda t: t["date"])
    transactions = _hl_reorder_fund_fold_pairs(transactions)
    for _t in transactions:
        _t.pop("_is_opening_claim", None)
    return transactions, capital_flows, warnings, skipped


def _strict_finite_number(raw) -> Optional[float]:
    """严格解析数值：空串/占位符/非数字/非有限值一律返回 None（不同于 _to_float 的默认 0.0）。"""
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip().replace(",", "")
    if not s:
        return None
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _classify_hualin_transfer_out(
    ts_code: str,
    name: str,
    rem_raw: str,
    row_idx: int,
    warnings: List[str],
) -> Tuple[str, str]:
    """统一分类华林 TSV 与旧版 CSV 的「股份转出」：
    仅当剩余数量经严格有限数值解析明确归零，且属已知吸收合并/经公告核实的退市摘牌证券或退市整理期("…退")时才判为 MERGE_OUT；
    若候选合并/退市证券缺失或无法识别剩余数量（含空白/'--'/'未知'/'NaN'/'inf' 或旧版 CSV 无剩余数量列），
    绝不盲目判为注销亏损，统一降级为 TRANSFER_OUT 并输出明确人工核对告警。
    """
    rem_val = _strict_finite_number(rem_raw)
    is_rem_zero = bool(rem_val is not None and abs(rem_val) < 1e-6)
    is_merger = ts_code in KNOWN_ABSORBED_MERGERS
    is_delist = bool(ts_code in KNOWN_DELISTED_SECURITIES or (name or "").strip().endswith("退"))
    if rem_val is None and (is_merger or is_delist):
        warnings.append(
            f"第{row_idx}行 {name}({ts_code}) 股份转出的剩余数量无法识别或缺失，"
            f"已按普通股份转出处理，未判定为摘牌/吸收合并，请人工核对"
        )
    if is_rem_zero and is_merger:
        return "MERGE_OUT", "吸收合并"
    if is_rem_zero and is_delist:
        return "MERGE_OUT", "摘牌/注销"
    return "TRANSFER_OUT", "股份转出"


def _hl_reorder_fund_fold_pairs(transactions: List[Dict]) -> List[Dict]:
    """同日按标的独立执行局部依赖重排（绝不在遍历中复用失效索引，绝不移动普通买入或普通股份转入）：
    1) 同日同标的「基金下折」先于「基金上折」时，将后置「基金上折」提前至首个「基金下折」之前；
    2) 同日同标的开户期初「股份认领」（成交数量=0 且以剩余数量兜底）排在首个转出类行之后时，提前至该转出类行之前。
    其余所有交易（含普通 SELL→BUY、SELL→股份转入）严格保持文件内真实先后顺序。
    """
    def _is_debit(t: Dict) -> bool:
        tt = t.get("trans_type")
        return tt in ("SELL", "TRANSFER_OUT", "MERGE_OUT")

    def _move_indices_before(seq: List[Dict], target_idx: int, move_idxs: List[int]) -> List[Dict]:
        move_set = set(move_idxs)
        rebuilt: List[Dict] = []
        inserted = False
        for idx, item in enumerate(seq):
            if idx in move_set:
                continue
            if idx == target_idx and not inserted:
                rebuilt.extend(seq[m] for m in move_idxs)
                inserted = True
            rebuilt.append(item)
        return rebuilt

    result: List[Dict] = []
    i, n = 0, len(transactions)
    while i < n:
        j = i + 1
        while j < n and transactions[j]["date"] == transactions[i]["date"]:
            j += 1
        day = list(transactions[i:j])
        if len(day) > 1:
            slots_by_code: Dict[str, List[int]] = {}
            for k, t in enumerate(day):
                slots_by_code.setdefault(t["ts_code"], []).append(k)
            for code, slots in slots_by_code.items():
                if len(slots) <= 1:
                    continue
                sub = [day[k] for k in slots]
                # 1) 基金下折 + 基金上折原子折算对：同标的独立重排
                downs = [m for m, t in enumerate(sub) if t.get("trans_type") == "SPLIT" and int(t.get("amount") or 0) < 0 and t.get("remarks") == "基金下折"]
                ups = [m for m, t in enumerate(sub) if t.get("trans_type") == "SPLIT" and int(t.get("amount") or 0) > 0 and t.get("remarks") == "基金上折"]
                if downs and ups and min(downs) < max(ups):
                    first_down = min(downs)
                    late_ups = [m for m in ups if m > first_down]
                    if late_ups:
                        sub = _move_indices_before(sub, first_down, late_ups)
                # 2) 开户期初「股份认领」（仅限 _is_opening_claim，绝不含普通股份转入）
                debits = [m for m, t in enumerate(sub) if _is_debit(t)]
                claims = [m for m, t in enumerate(sub) if t.get("_is_opening_claim")]
                if debits and claims and min(debits) < max(claims):
                    first_debit = min(debits)
                    late_claims = [m for m in claims if m > first_debit]
                    if late_claims:
                        sub = _move_indices_before(sub, first_debit, late_claims)
                for m, slot in enumerate(slots):
                    day[slot] = sub[m]
        result.extend(day)
        i = j
    return result


def _decode_hualin_text(content: bytes) -> Tuple[str, str]:
    """按「解码 + 表头匹配」联合判定华林文本交割单编码，避免 UTF-8 被 gb18030 解出乱码后提前停机。"""
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk", "gb2312"):
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        lines = [l for l in text.splitlines() if l.strip()]
        if not lines:
            return text, "empty"
        first_non_empty = lines[0]
        first_cols = [str(_unwrap_excel_text(c) or "").strip() for c in first_non_empty.split("\t")]
        if "成交日期" in first_cols and "业务名称" in first_cols and "清算金额" in first_cols:
            return text, "pc_tsv"
        if "业务标志" in first_non_empty:
            return text, "legacy_csv"
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "gbk", "gb2312"):
        try:
            text = content.decode(encoding)
            if not any(l.strip() for l in text.splitlines()):
                return text, "empty"
            return text, "unknown_header"
        except UnicodeDecodeError:
            continue
    raise ValueError("无法识别文件编码，请确认是华林证券导出的交割单文件")


def parse_hualin_xls(
    content: bytes,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
    defer_fund_xfer_dedup: bool = False,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析华林证券电脑端导出的 .xls（实为 GB18030/UTF-8 制表符分隔文本，兼容 A 股与港股通交割单）。"""
    if content[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
        raise ValueError("不支持旧版二进制 OLE .xls 格式，请导出华林电脑端制表符 .xls 或 .csv 文件")
    text, fmt = _decode_hualin_text(content)
    if fmt == "empty":
        raise ValueError("交割单文件为空")
    if fmt == "pc_tsv":
        lines = [l for l in text.splitlines() if l.strip()]
        first_cols = [str(_unwrap_excel_text(c) or "").strip() for c in lines[0].split("\t")]
        data_rows = [l.split("\t") for l in lines[1:]]
        return _parse_hualin_pc_tsv_rows(
            first_cols,
            data_rows,
            repo_events_out=repo_events_out,
            ipo_debits_out=ipo_debits_out,
            defer_fund_xfer_dedup=defer_fund_xfer_dedup,
        )
    if fmt == "legacy_csv":
        return parse_hualin_csv(
            content,
            repo_events_out=repo_events_out,
            ipo_debits_out=ipo_debits_out,
            defer_fund_xfer_dedup=defer_fund_xfer_dedup,
        )
    raise ValueError("表头不匹配，请确认是华林证券交割单文件")


def parse_hualin_csv(
    content: bytes,
    *,
    repo_events_out: Optional[List[Dict]] = None,
    ipo_debits_out: Optional[List[Dict]] = None,
    defer_fund_xfer_dedup: bool = False,
) -> Tuple[List[Dict], List[Dict], List[str], List[Dict]]:
    """解析华林证券 CSV/TSV 格式流水（兼容旧版逗号 CSV 与电脑端 TSV 交割单）"""
    import csv as csv_module

    text, fmt = _decode_hualin_text(content)
    if fmt == "empty":
        raise ValueError("CSV 文件为空或无表头")
    if fmt == "pc_tsv":
        lines = [l for l in text.splitlines() if l.strip()]
        first_cols = [str(_unwrap_excel_text(c) or "").strip() for c in lines[0].split("\t")]
        return _parse_hualin_pc_tsv_rows(
            first_cols,
            [l.split("\t") for l in lines[1:]],
            repo_events_out=repo_events_out,
            ipo_debits_out=ipo_debits_out,
            defer_fund_xfer_dedup=defer_fund_xfer_dedup,
        )

    reader = csv_module.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("CSV 文件为空或无表头")

    # 列名含多余空格，归一化后比较
    def _col(row: dict, name: str) -> str:
        for k, v in row.items():
            if k and k.strip() == name:
                return str(v or "").strip()
        return ""

    # 校验表头
    first_row = None
    for row in reader:
        first_row = row
        break
    if first_row is None or not _col(first_row, "业务标志"):
        raise ValueError("表头不匹配，请确认是华林证券 CSV 流水文件")

    # 重新建立 reader（已消耗第一行，重新解析）
    reader2 = csv_module.DictReader(io.StringIO(text))

    transactions: List[Dict] = []
    capital_flows: List[Dict] = []
    warnings: List[str] = []
    skipped: List[Dict] = []

    for row_idx, row in enumerate(reader2, start=2):
        date_raw = _col(row, "日    期")
        if not date_raw:
            continue
        try:
            date_str = _parse_date(date_raw)
        except Exception:
            warnings.append(f"第{row_idx}行日期格式异常: {date_raw}")
            continue

        biz_type = _col(row, "业务标志")
        if biz_type in HUALIN_IGNORE:
            continue
        if biz_type not in HUALIN_TYPE_MAP:
            if biz_type:
                warnings.append(f"第{row_idx}行未知业务类型: [{biz_type}]，已跳过")
            continue

        sys_type, is_special = HUALIN_TYPE_MAP[biz_type]

        code_raw  = _col(row, "证券代码")
        name      = _col(row, "证券名称")
        ts_code   = _infer_ts_code(code_raw)
        price     = _to_float(_col(row, "价    格"))
        quantity  = _to_float(_col(row, "发 生 数"))
        fund_chg  = _to_float(_col(row, "发生金额"))  # 正=现金入账，负=现金出账
        # 发生金额=0 的 SELL → 吸收合并置换，不是真实卖出
        if sys_type == "SELL" and fund_chg == 0 and abs(quantity) > 0:
            sys_type = "MERGE_OUT"
        commission= _to_float(_col(row, "手 续 费"))
        stamp_tax = _to_float(_col(row, "印 花 税"))
        xfer_fee  = _to_float(_col(row, "过 户 费"))
        hk_fee    = _to_float(_col(row, "财汇局征费"))
        fee = commission + xfer_fee + hk_fee
        remarks = biz_type if is_special else None

        # ── 股份转出：与电脑端 TSV 共用严格分类函数，禁止旧版 CSV 绕过剩余数量校验直接判为 MERGE_OUT ──
        if biz_type == "股份转出":
            if not ts_code or quantity == 0:
                continue
            _norm_code = _normalize_raw_code_digits(code_raw) or code_raw
            if _norm_code.startswith(_BOND_SUB_PREFIXES) or _is_bond_subscription_name(name):
                continue
            csv_rem_raw = _col(row, "剩余数量") or _col(row, "股份余额")
            out_type, out_rem = _classify_hualin_transfer_out(ts_code, name, csv_rem_raw, row_idx, warnings)
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": out_type,
                "price":      0.0,
                "amount":     int(round(abs(quantity))),
                "total_amt":  0.0,
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    out_rem,
            })
            continue

        # ── 银证转账 ──
        if sys_type in ("DEPOSIT", "WITHDRAW"):
            amount = abs(fund_chg)
            if amount == 0:
                continue
            capital_flows.append({
                "flow_type": sys_type,
                "amount":    round(amount, 2),
                "date":      date_str,
                "remarks":   biz_type,
            })
            continue

        # ── 买卖 / 配股 / 送股 ──
        if sys_type in ("BUY", "SELL", "RIGHTS", "SPLIT", "MERGE_OUT"):
            if not ts_code or quantity == 0:
                continue
            # 华林的"发生金额"（fund_chg）是账户实际净交收额（CNY，含全部规费/征费）。
            # 港股 HKD 柜台：price 为港币原价，fund_chg/fee/stamp_tax 为人民币，必须直接从 fund_chg
            # 反推人民币本金并计算汇率，绝不把汇率差记成手续费！
            from web.backend.services.fx_rates import is_hk_hkd_counter as _hl_is_hkd
            raw_hl_fee = round(fee, 2)
            raw_hl_stamp = round(stamp_tax, 2)
            fee = raw_hl_fee
            stamp_tax = raw_hl_stamp
            hl_price_currency = None
            hl_fx_rate = None
            if _hl_is_hkd(ts_code) and sys_type in ("BUY", "SELL", "RIGHTS") and fund_chg != 0:
                net_abs = round(abs(fund_chg), 2)
                if sys_type in ("BUY", "RIGHTS"):
                    total_amt = round(max(0.0, net_abs - fee - stamp_tax), 2)
                else:
                    total_amt = round(net_abs + fee + stamp_tax, 2)
                if price > 0 and abs(quantity) > 0:
                    implied_fx = total_amt / (price * abs(quantity))
                    if 0.5 < implied_fx < 2.0:
                        hl_price_currency = "HKD"
                        hl_fx_rate = round(implied_fx, 6)
            elif price > 0 and abs(quantity) > 0:
                total_amt = round(price * abs(quantity), 2)
                if sys_type in ("BUY", "RIGHTS") and fund_chg < 0:
                    actual_out = round(abs(fund_chg), 2)
                    expected_out = round(total_amt + fee + stamp_tax, 2)
                    if abs(actual_out - expected_out) >= 0.005:
                        residual_fee = round(actual_out - total_amt - stamp_tax, 2)
                        if residual_fee >= 0:
                            fee = residual_fee
                        else:
                            total_amt = round(max(0.0, actual_out - fee - stamp_tax), 2)
                elif sys_type == "SELL" and fund_chg > 0:
                    actual_in = round(fund_chg, 2)
                    expected_in = round(total_amt - fee - stamp_tax, 2)
                    if abs(actual_in - expected_in) >= 0.005:
                        residual_fee = round(total_amt - actual_in - stamp_tax, 2)
                        if residual_fee >= 0:
                            fee = residual_fee
                        else:
                            total_amt = round(actual_in + fee + stamp_tax, 2)
            else:
                net_abs = round(abs(fund_chg), 2)
                if sys_type in ("BUY", "RIGHTS"):
                    total_amt = round(max(0.0, net_abs - fee - stamp_tax), 2)
                elif sys_type == "SELL":
                    total_amt = round(net_abs + fee + stamp_tax, 2)
                else:
                    total_amt = net_abs
            calc_price = price if price > 0 else (total_amt / abs(quantity) if quantity else 0)
            # 计算 afb6aa0 旧版华林解析公式对应的 (price, total_amt, fee, stamp_tax)，供升级后重导同文件 1-对-1 去重/冲突检测
            _leg_hl_sig = None
            _leg_hk_sig = None
            if sys_type in ("BUY", "SELL", "RIGHTS"):
                _leg_tot = round(price * quantity, 2) if (price > 0 and quantity > 0) else round(abs(fund_chg), 2)
                _leg_price = round(price if price > 0 else (_leg_tot / quantity if quantity else 0.0), 4)
                _cand_leg = (_leg_price, _leg_tot, raw_hl_fee, raw_hl_stamp)
                _cur_w2 = (round(calc_price, 4), round(total_amt, 2), round(fee, 2), round(stamp_tax, 2))
                if hl_price_currency:
                    _leg_hk_sig = _cand_leg
                elif _cand_leg != _cur_w2:
                    _leg_hl_sig = _cand_leg
            # 可转债认购归并：名称含"发债"/"配债"，无论业务类型统一走归并逻辑
            if _is_bond_subscription_name(name):
                if sys_type == "RIGHTS":
                    if fund_chg < 0:
                        _btx = {
                            "ts_code":    ts_code,
                            "name":       name,
                            "trans_type": "BUY",
                            "price":      round(calc_price, 4),
                            "amount":     int(abs(quantity)),
                            "total_amt":  round(total_amt, 2),
                            "fee":        round(fee, 2),
                            "stamp_tax":  round(stamp_tax, 2),
                            "date":       date_str,
                            "remarks":    "配债认购",
                            "_raw":       {(k or "").strip(): (v or "") for k, v in row.items()},
                        }
                        if _leg_hl_sig is not None:
                            _btx["_legacy_hl_sig"] = _leg_hl_sig
                        transactions.append(_btx)
                elif sys_type == "BUY":  # 仅按买入处理，SELL不误入
                    _btx = {
                        "ts_code":    ts_code,
                        "name":       name,
                        "trans_type": "BUY",
                        "price":      round(calc_price, 4),
                        "amount":     int(abs(quantity)),
                        "total_amt":  round(total_amt, 2),
                        "fee":        round(fee, 2),
                        "stamp_tax":  round(stamp_tax, 2),
                        "date":       date_str,
                        "remarks":    "配债认购",
                        "_raw":       {(k or "").strip(): (v or "") for k, v in row.items()},
                    }
                    if _leg_hl_sig is not None:
                        _btx["_legacy_hl_sig"] = _leg_hl_sig
                    transactions.append(_btx)
                continue
            tx_amount = int(quantity) if sys_type == "SPLIT" else int(abs(quantity))
            _hl_tx = {
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": sys_type,
                "price":      round(calc_price, 4),
                "amount":     tx_amount,
                "total_amt":  round(total_amt, 2),
                "fee":        round(fee, 2),
                "stamp_tax":  round(stamp_tax, 2),
                "date":       date_str,
                "remarks":    remarks,
            }
            if hl_price_currency:
                _hl_tx["price_currency"] = hl_price_currency
                _hl_tx["fx_rate"] = hl_fx_rate
                if _leg_hk_sig is not None:
                    _hl_tx["_legacy_hk_sig"] = _leg_hk_sig
            elif _leg_hl_sig is not None:
                _hl_tx["_legacy_hl_sig"] = _leg_hl_sig
            transactions.append(_hl_tx)
            continue

        # ── 指定入账 / 转托管入：使用不可编辑 1-对-1 pair_tag 绑定 BUY + DEPOSIT（仅按同日同股同量同额计数，扩大导出区间标签不变）──
        if sys_type == "XFER_IN":
            if not ts_code or quantity == 0:
                continue
            import hashlib as _hashlib
            calc_price = price if price > 0 else (abs(fund_chg) / abs(quantity) if quantity else 0)
            xfer_amt = round(abs(fund_chg) if abs(fund_chg) > 0 else calc_price * abs(quantity), 2)
            xfer_cents = round(xfer_amt * 100)
            xfer_seq = sum(
                1 for t in transactions
                if t.get("pair_tag")
                and t["date"] == date_str
                and t["ts_code"] == ts_code
                and abs(int(t["amount"])) == int(abs(quantity))
                and round(float(t["total_amt"]) * 100) == xfer_cents
            )
            pair_tag = "xfer-" + _hashlib.sha1(
                f"hl|{date_str}|{ts_code}|{int(abs(quantity))}|{xfer_amt:.2f}|{xfer_seq}".encode("utf-8")
            ).hexdigest()[:12]
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": "BUY",
                "price":      round(calc_price, 4),
                "amount":     int(abs(quantity)),
                "total_amt":  xfer_amt,
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    biz_type,
                "pair_tag":   pair_tag,
            })
            if xfer_amt > 0:
                capital_flows.append({
                    "flow_type": "DEPOSIT",
                    "amount":    xfer_amt,
                    "date":      date_str,
                    "remarks":   f"转入持仓({name})",
                    "pair_tag":  pair_tag,
                })
            continue

        # ── 红利入账：华林 CSV 里 quantity 是持股基数（分红对象股数），不是送股数 ──
        # 真正的送股/转增已经由 红股入账 → SPLIT 独立处理，这里只写现金分红
        if sys_type == "DIVIDEND":
            if not ts_code:
                continue
            cash_div = abs(fund_chg)
            div_sb = int(abs(quantity))
            if cash_div > 0:
                transactions.append({
                    "ts_code":    ts_code,
                    "name":       name,
                    "trans_type": "DIVIDEND",
                    "price":      0.0,
                    "amount":     0,
                    "total_amt":  round(cash_div, 2),
                    "fee":        0.0,
                    "stamp_tax":  0.0,
                    "date":       date_str,
                    "remarks":    biz_type,
                    "share_basis": div_sb if div_sb > 0 else None,
                })
            continue

        # ── 股息税 ──
        if sys_type == "DIVIDEND_TAX":
            if not ts_code:
                continue
            tax_amount = abs(fund_chg)
            if tax_amount == 0:
                continue
            tax_sb = int(abs(quantity))
            transactions.append({
                "ts_code":    ts_code,
                "name":       name,
                "trans_type": "DIVIDEND_TAX",
                "price":      0.0,
                "amount":     0,
                "total_amt":  round(tax_amount, 2),
                "fee":        0.0,
                "stamp_tax":  0.0,
                "date":       date_str,
                "remarks":    biz_type,
                "share_basis": tax_sb if tax_sb > 0 else None,
            })

    _normalize_bond_subscription_codes(transactions, warnings, skipped)
    return transactions, capital_flows, warnings, skipped


# ──────────────────────────────────────────
# API 端点
# ──────────────────────────────────────────

PARSERS = {
    "minsheng": parse_minsheng,
    "pingan":   parse_pingan,
}

XLS_PARSERS = {
    "pingan":   parse_pingan_xls,
    "hualin":   parse_hualin_xls,
}

CSV_PARSERS = {
    "minsheng": parse_minsheng_csv,
    "pingan":   parse_pingan_csv,
    "hualin":   parse_hualin_csv,
}


MAX_BATCH_IMPORT_FILES = 300
MAX_BATCH_IMPORT_TOTAL_BYTES = 100 * 1024 * 1024  # 100 MB


def _parse_single_flow_bytes(filename: str, content: bytes, broker_type: str) -> Dict:
    """Validate and parse one uploaded broker statement file without touching the DB."""
    fname = (filename or "").lower()
    is_csv = fname.endswith(".csv")
    is_excel = fname.endswith(".xlsx")
    is_xls = fname.endswith(".xls")

    if not (is_csv or is_excel or is_xls):
        raise HTTPException(status_code=400, detail=f"[{filename}] 请上传 Excel（.xlsx / .xls）或 CSV（.csv）文件")

    if is_csv and broker_type not in CSV_PARSERS:
        raise HTTPException(status_code=400, detail=f"[{filename}] 券商 [{broker_type}] 暂不支持 CSV 格式，请使用 Excel")

    if is_excel and broker_type not in PARSERS:
        raise HTTPException(status_code=400, detail=f"[{filename}] 不支持的券商类型: {broker_type}")

    if is_xls and broker_type not in XLS_PARSERS:
        raise HTTPException(status_code=400, detail=f"[{filename}] 券商 [{broker_type}] 暂不支持 .xls 格式，请上传 .xlsx 或 .csv")

    # 按内容实际格式路由，覆盖扩展名（平安证券有时导出 .csv 但实际是 xlsx binary，或 .xls 实际是文本/OLE）
    is_actually_xlsx = content[:4] == b'PK\x03\x04'
    is_actually_ole_xls = content[:8] == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
    if is_actually_xlsx:
        if broker_type not in PARSERS:
            raise HTTPException(status_code=400, detail=f"[{filename}] 不支持的券商类型: {broker_type}")
        is_csv, is_excel, is_xls = False, True, False
    elif is_actually_ole_xls:
        if broker_type not in XLS_PARSERS:
            raise HTTPException(status_code=400, detail=f"[{filename}] 券商 [{broker_type}] 暂不支持 .xls 格式，请上传 .xlsx 或 .csv")
        is_csv, is_excel, is_xls = False, False, True

    repo_events: List[Dict] = []
    ipo_debits: List[Dict] = []
    if broker_type == "hualin":
        if is_xls:
            transactions, capital_flows, warnings, skipped = parse_hualin_xls(
                content, repo_events_out=repo_events, ipo_debits_out=ipo_debits, defer_fund_xfer_dedup=True
            )
        elif is_csv:
            transactions, capital_flows, warnings, skipped = parse_hualin_csv(
                content, repo_events_out=repo_events, ipo_debits_out=ipo_debits, defer_fund_xfer_dedup=True
            )
        else:
            transactions, capital_flows, warnings, skipped = PARSERS[broker_type](
                content, repo_events_out=repo_events, ipo_debits_out=ipo_debits
            )
    elif broker_type == "pingan":
        if is_xls:
            transactions, capital_flows, warnings, skipped = XLS_PARSERS[broker_type](
                content, repo_events_out=repo_events, ipo_debits_out=ipo_debits
            )
        elif is_csv:
            transactions, capital_flows, warnings, skipped = CSV_PARSERS[broker_type](
                content, repo_events_out=repo_events, ipo_debits_out=ipo_debits
            )
        else:
            transactions, capital_flows, warnings, skipped = PARSERS[broker_type](
                content, repo_events_out=repo_events, ipo_debits_out=ipo_debits
            )
    else:
        if is_xls:
            transactions, capital_flows, warnings, skipped = XLS_PARSERS[broker_type](content)
        elif is_csv:
            transactions, capital_flows, warnings, skipped = CSV_PARSERS[broker_type](content)
        else:
            transactions, capital_flows, warnings, skipped = PARSERS[broker_type](content)

    dates = [
        str(d)
        for d in (
            [t.get("date") for t in transactions]
            + [c.get("date") for c in capital_flows]
            + [r.get("date") for r in repo_events]
            + [d.get("date") for d in ipo_debits]
        )
        if d
    ]
    return {
        "filename": filename,
        "transactions": transactions,
        "capital_flows": capital_flows,
        "warnings": warnings,
        "skipped": skipped,
        "repo_events": repo_events,
        "ipo_debits": ipo_debits,
        "min_date": min(dates) if dates else None,
        "max_date": max(dates) if dates else None,
    }


def _build_import_response_payload(
    broker_type: str,
    file_label: str,
    result: Dict,
    warnings: List[str],
    skipped: List[Dict],
    *,
    files_count: Optional[int] = None,
    ordered_files: Optional[List[Dict]] = None,
) -> Dict:
    """Assemble standardized import response payload (shared by single and batch endpoints)."""
    skipped_bonds_csv = ""
    if skipped:
        import csv as _csv
        seen_fields: list = []
        seen_set: set = set()
        for entry in skipped:
            for k in entry:
                if k not in seen_set and not str(k).startswith("_"):
                    seen_fields.append(k)
                    seen_set.add(k)
        buf = io.StringIO()
        writer = _csv.DictWriter(buf, fieldnames=seen_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(skipped)
        skipped_bonds_csv = "\ufeff" + buf.getvalue()

    prefix = f"批量导入完成（共 {files_count} 个文件，已按时间顺序录入）" if files_count is not None else "导入完成"
    msg_base = (
        f"{prefix}：交易记录 +{result['transactions']['inserted']} 条"
        f"（跳过重复 {result['transactions']['skipped']} 条），"
        f"资金流水 +{result['capital_flows']['inserted']} 条"
        f"（跳过重复 {result['capital_flows']['skipped']} 条）"
    )
    reconciled_cnt = int(result.get("reconciled") or 0)
    reconciled_delta = float(result.get("reconciled_fee_delta") or 0.0)
    if reconciled_cnt > 0:
        msg_base += f"，核销暂估交易 {reconciled_cnt} 条（税费补差 ¥{reconciled_delta:+.2f}）"
    repo_info = result.get("repo") or {}
    repo_matched = int(repo_info.get("matched") or 0)
    repo_opened = int(repo_info.get("opened") or 0)
    repo_pending_buy = int(repo_info.get("pending_buy") or 0)
    repo_profit = float(repo_info.get("net_profit") or 0.0)
    if repo_matched > 0 or repo_opened > 0 or repo_pending_buy > 0:
        parts = []
        if repo_matched > 0:
            parts.append(f"配对结算 {repo_matched} 笔（净收益 ¥{repo_profit:+.2f}）")
        if repo_opened > 0:
            parts.append(f"新增待到期 {repo_opened} 笔")
        if repo_pending_buy > 0:
            parts.append(f"待补买入 {repo_pending_buy} 笔")
        msg_base += "；逆回购" + "、".join(parts)
    if skipped:
        msg_base += f"；⚠️ {len(skipped)} 条可转债认购无法自动归并，请下载 CSV 手动补录买入。"
    skipped_sells = result.get("skipped_sells", [])
    attribution_warnings = result.get("attribution_warnings", [])
    if skipped_sells:
        msg_base += f"；⚠️ {len(skipped_sells)} 笔卖出无对应买入记录（如开户转入的股份），已跳过，请手动补录：" + "；".join(skipped_sells[:5])
        if len(skipped_sells) > 5:
            msg_base += f"…等共 {len(skipped_sells)} 笔"
    if attribution_warnings:
        msg_base += (
            f"；ℹ️ {len(attribution_warnings)} 笔分红/红利税已入账（现金已更新），周期归属待核对（暂计新仓，无需重复补录）："
            + "；".join(attribution_warnings[:5])
        )
        if len(attribution_warnings) > 5:
            msg_base += f"…等共 {len(attribution_warnings)} 笔"

    payload: Dict = {
        "status": "success",
        "broker": broker_type,
        "file": file_label,
        "result": result,
        "warnings": warnings[:20],
        "skipped_bonds_count": len(skipped),
        "skipped_bonds_csv": skipped_bonds_csv,
        "skipped_sells": skipped_sells,
        "attribution_warnings": attribution_warnings,
        "message": msg_base,
    }
    if files_count is not None:
        payload["files_count"] = files_count
    if ordered_files is not None:
        payload["ordered_files"] = ordered_files
    return payload


@router.post("/import/flow")
async def import_flow(
    account_id: str = Form(...),
    broker_type: str = Form(...),
    file: UploadFile = File(...),
):
    """导入券商交易流水（Excel 或 CSV）。broker_type: minsheng | pingan | hualin"""
    from starlette.concurrency import run_in_threadpool

    content = await read_limited_upload(file, MAX_GENERIC_UPLOAD_BYTES)
    fname = file.filename or "statement"

    def _run_one():
        parsed = _parse_single_flow_bytes(fname, content, broker_type)
        result = _write_to_db(
            account_id,
            parsed["transactions"],
            parsed["capital_flows"],
            repo_events=parsed["repo_events"],
            ipo_debits=parsed["ipo_debits"],
        )
        warnings = list(parsed["warnings"])
        fund_dedup_info = result.pop("fund_dedup_info_warnings", [])
        result.pop("_fund_dedup_warnings", None)
        result.pop("_rebuild_attribution_warnings", None)
        if fund_dedup_info:
            warnings.extend(fund_dedup_info)
        return result, warnings, parsed["skipped"]

    try:
        result, warnings, skipped = await run_in_threadpool(_run_one)
    except HTTPException:
        raise
    except ValueError as e:
        from web.backend.utils import AccountNotFoundError as _AccountNotFoundError, LedgerConflictError as _LedgerConflictError
        if isinstance(e, _AccountNotFoundError):
            raise HTTPException(status_code=404, detail=str(e))
        if isinstance(e, _LedgerConflictError):
            raise HTTPException(status_code=409, detail=str(e))
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        logger.error(f"导入失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"解析失败: {e}")

    return _build_import_response_payload(broker_type, fname, result, warnings, skipped)


@router.post("/import/flow/batch")
async def import_flow_batch(
    account_id: str = Form(...),
    broker_type: str = Form(...),
    files: List[UploadFile] = File(...),
):
    """批量导入多个券商流水文件：先全部校验解析，再按文件内实际数据时间从早到晚依次录入。"""
    from starlette.concurrency import run_in_threadpool

    if not files:
        raise HTTPException(status_code=400, detail="请至少选择一个流水文件")
    if len(files) > MAX_BATCH_IMPORT_FILES:
        raise HTTPException(
            status_code=400,
            detail=f"单次最多上传 {MAX_BATCH_IMPORT_FILES} 个文件（当前 {len(files)} 个），请分批上传",
        )

    raw_items: List[Tuple[int, str, bytes]] = []
    total_bytes = 0
    for idx, f in enumerate(files):
        fname = f.filename or f"file_{idx + 1}"
        content = await read_limited_upload(f, MAX_GENERIC_UPLOAD_BYTES)
        total_bytes += len(content)
        if total_bytes > MAX_BATCH_IMPORT_TOTAL_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"批量上传总大小超过上限（{MAX_BATCH_IMPORT_TOTAL_BYTES // (1024 * 1024)} MB），请分批上传",
            )
        raw_items.append((idx, fname, content))

    def _run_batch():
        import hashlib

        # Phase 1: 解析所有文件（任一文件格式错误则整体拒绝，避免半导入；同批完全相同的重复文件自动跳过）
        parsed_items: List[Tuple[int, Dict]] = []
        seen_hashes: Dict[str, str] = {}
        for idx, fname, content in raw_items:
            file_hash = hashlib.sha256(content).hexdigest()
            if file_hash in seen_hashes:
                continue
            seen_hashes[file_hash] = fname
            try:
                parsed = _parse_single_flow_bytes(fname, content, broker_type)
            except HTTPException:
                raise
            except ValueError as exc:
                raise ValueError(f"[{fname}] {exc}") from exc
            except Exception as exc:
                raise RuntimeError(f"[{fname}] 解析失败: {exc}") from exc
            parsed_items.append((idx, parsed))

        # Phase 2: 按文件内实际数据的最早日期 -> 最晚日期 -> 文件名 -> 原始序号排序
        parsed_items.sort(
            key=lambda item: (
                item[1]["min_date"] or "9999-99-99",
                item[1]["max_date"] or "9999-99-99",
                item[1]["filename"],
                item[0],
            )
        )

        # Phase 2.5: 校验不同文件间不存在时间范围重叠（防止跨文件买卖顺序错乱导致合法卖出被误删）
        prev_dated: Optional[Dict] = None
        for _, parsed in parsed_items:
            if not parsed["min_date"] or not parsed["max_date"]:
                continue
            if prev_dated is not None and parsed["min_date"] <= prev_dated["max_date"]:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"批量文件时间范围存在重叠，无法保证跨文件交易先后顺序："
                        f"[{prev_dated['filename']}] ({prev_dated['min_date']} ~ {prev_dated['max_date']}) 与 "
                        f"[{parsed['filename']}] ({parsed['min_date']} ~ {parsed['max_date']})。"
                        f"请移除重叠文件或分批按时间顺序上传。"
                    ),
                )
            prev_dated = parsed

        # Phase 3: 按时间顺序逐文件入库（完整保留跨文件幂等去重、新股扣款配对、逆回购配对与持仓重建）
        agg_result: Dict = {
            "transactions": {"inserted": 0, "skipped": 0},
            "capital_flows": {"inserted": 0, "skipped": 0},
            "reconciled": 0,
            "reconciled_fee_delta": 0.0,
            "repo": {"matched": 0, "opened": 0, "pending_buy": 0, "net_profit": 0.0},
            "skipped_sells": [],
            "attribution_warnings": [],
        }
        agg_warnings: List[str] = []
        agg_skipped: List[Dict] = []
        ordered_files: List[Dict] = []

        def _repo_status_ids() -> Tuple[set, set]:
            open_ids: set = set()
            pending_ids: set = set()
            with get_db() as rconn:
                rows = rconn.execute(
                    "SELECT id, status FROM repo_trades WHERE account_id = ? AND status IN ('OPEN', 'PENDING_BUY')",
                    (account_id,),
                ).fetchall()
                for row in rows:
                    if row[1] == "OPEN":
                        open_ids.add(row[0])
                    elif row[1] == "PENDING_BUY":
                        pending_ids.add(row[0])
            return open_ids, pending_ids

        before_open_repo_ids, before_pending_repo_ids = _repo_status_ids()
        batch_fund_dedup_warnings: List[str] = []
        final_rebuild_attr_warnings: List[str] = []
        saw_split_attr = False

        for _, parsed in parsed_items:
            fname = parsed["filename"]
            res = _write_to_db(
                account_id,
                parsed["transactions"],
                parsed["capital_flows"],
                repo_events=parsed["repo_events"],
                ipo_debits=parsed["ipo_debits"],
            )
            agg_result["transactions"]["inserted"] += int(res["transactions"]["inserted"])
            agg_result["transactions"]["skipped"] += int(res["transactions"]["skipped"])
            agg_result["capital_flows"]["inserted"] += int(res["capital_flows"]["inserted"])
            agg_result["capital_flows"]["skipped"] += int(res["capital_flows"]["skipped"])
            agg_result["reconciled"] += int(res.get("reconciled") or 0)
            agg_result["reconciled_fee_delta"] = round(
                agg_result["reconciled_fee_delta"] + float(res.get("reconciled_fee_delta") or 0.0), 2
            )
            repo_info = res.get("repo") or {}
            agg_result["repo"]["matched"] += int(repo_info.get("matched") or 0)
            agg_result["repo"]["net_profit"] = round(
                agg_result["repo"]["net_profit"] + float(repo_info.get("net_profit") or 0.0), 2
            )
            agg_result["skipped_sells"].extend(res.get("skipped_sells") or [])
            has_split = "_fund_dedup_warnings" in res or "_rebuild_attribution_warnings" in res
            file_fund_dedup = res.pop("_fund_dedup_warnings", None)
            file_rebuild_attr = res.pop("_rebuild_attribution_warnings", None)
            if has_split:
                saw_split_attr = True
                if file_fund_dedup:
                    batch_fund_dedup_warnings.extend(file_fund_dedup)
                if file_rebuild_attr is not None:
                    final_rebuild_attr_warnings = list(file_rebuild_attr)
            else:
                batch_fund_dedup_warnings.extend(res.get("attribution_warnings") or [])

            file_warnings = list(parsed["warnings"])
            fund_dedup_info = res.pop("fund_dedup_info_warnings", [])
            if fund_dedup_info:
                file_warnings.extend(fund_dedup_info)
            for w in file_warnings:
                agg_warnings.append(f"[{fname}] {w}")
            agg_skipped.extend(parsed["skipped"])

            ordered_files.append({
                "filename": fname,
                "min_date": parsed["min_date"],
                "max_date": parsed["max_date"],
                "tx_inserted": int(res["transactions"]["inserted"]),
                "tx_skipped": int(res["transactions"]["skipped"]),
                "cf_inserted": int(res["capital_flows"]["inserted"]),
                "cf_skipped": int(res["capital_flows"]["skipped"]),
            })

        after_open_repo_ids, after_pending_repo_ids = _repo_status_ids()
        agg_result["repo"]["opened"] = len(after_open_repo_ids - before_open_repo_ids)
        agg_result["repo"]["pending_buy"] = len(after_pending_repo_ids - before_pending_repo_ids)
        agg_result["skipped_sells"] = list(dict.fromkeys(agg_result["skipped_sells"]))
        agg_result["attribution_warnings"] = list(
            dict.fromkeys(
                [*batch_fund_dedup_warnings, *final_rebuild_attr_warnings]
                if saw_split_attr
                else batch_fund_dedup_warnings
            )
        )

        return agg_result, agg_warnings, agg_skipped, ordered_files

    try:
        agg_result, agg_warnings, agg_skipped, ordered_files = await run_in_threadpool(_run_batch)
    except HTTPException:
        raise
    except ValueError as e:
        from web.backend.utils import AccountNotFoundError as _AccountNotFoundError, LedgerConflictError as _LedgerConflictError
        if isinstance(e, _AccountNotFoundError):
            raise HTTPException(status_code=404, detail=str(e))
        if isinstance(e, _LedgerConflictError):
            raise HTTPException(status_code=409, detail=str(e))
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        logger.error(f"批量导入失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"批量导入失败: {e}")

    file_label = f"{len(ordered_files)} 个文件"
    return _build_import_response_payload(
        broker_type,
        file_label,
        agg_result,
        agg_warnings,
        agg_skipped,
        files_count=len(ordered_files),
        ordered_files=ordered_files,
    )


@contextmanager
def _savepoint(conn, name="sp_rebuild"):
    """SQLite SAVEPOINT 上下文管理器。

    使用固定 savepoint 名（无 f-string 拼接，避免标识符注入面）；
    异常时 ROLLBACK TO，保证 RELEASE 一定执行，savepoint 栈不泄漏。
    """
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except Exception:
        conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        raise
    finally:
        conn.execute(f"RELEASE SAVEPOINT {name}")


@router.post("/import/rebuild-all-holdings")
async def rebuild_all_holdings():
    """对所有账户重跑 _rebuild_holdings，修复持仓成本价。
    用于逻辑变更后批量修正存量数据。"""
    from web.backend.utils import LedgerConflictError
    results = {}
    errors = {}
    error_details = {}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        c = conn.cursor()
        account_ids = [row["id"] for row in c.execute("SELECT id FROM accounts").fetchall()]
        for aid in account_ids:
            try:
                with _savepoint(conn):
                    pre_tx_baselines, cash_baseline, pre_booked_tx_ids = _compute_account_baselines(c, aid)
                    for _bm in pre_tx_baselines.values():
                        if _bm.get("unverified_legacy"):
                            raise LedgerConflictError(_bm["unverified_reason"])
                    all_skipped_after: set = set()
                    skipped, _ = _rebuild_holdings(
                        aid,
                        conn,
                        pre_tx_baselines=pre_tx_baselines,
                        cash_baseline=cash_baseline,
                        out_all_skipped=all_skipped_after,
                    )
                    broken_existing = pre_booked_tx_ids & all_skipped_after
                    if broken_existing:
                        raise LedgerConflictError(
                            f"重建会导致库内 {len(broken_existing)} 笔已入账历史交易失效，已回滚该账户，请先人工核对底仓"
                        )
            except LedgerConflictError as e:
                errors[aid] = str(e)
                error_details[aid] = {"status_code": 409, "code": "LEDGER_CONFLICT", "detail": str(e)}
            except Exception as e:
                # 回滚本账户的改动，继续处理下一个账户
                errors[aid] = str(e)
                error_details[aid] = {"status_code": 500, "code": "REBUILD_ERROR", "detail": str(e)}
            else:
                results[aid] = {"skipped_sells": len(skipped)}
        conn.commit()
    if errors and not results and all(d["status_code"] == 409 for d in error_details.values()):
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"全部 {len(errors)} 个账户因账本冲突回滚，请先人工核对",
                "errors": errors,
                "error_details": error_details,
            },
        )
    return {
        "status": "ok" if not errors else "partial",
        "rebuilt": results,
        "errors": errors,
        "error_details": error_details,
        "message": f"已重建 {len(results)} 个账户的持仓数据" + (f"，{len(errors)} 个失败" if errors else ""),
    }
