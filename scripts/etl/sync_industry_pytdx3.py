# -*- coding: utf-8 -*-
"""
sync_industry_pytdx3.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
通过 pytdx3 从通达信行情服务器（或本地 tdxhy.cfg + market.db 兜底）获取 A 股列表 + 行业分类，
生成/更新 stock_industry_base.csv。

功能：
1. 优先连接通达信行情服务器，获取沪深 A 股完整列表及 tdxhy.cfg
   （连接不可达时，自动回退使用本地缓存 data/tdxhy.cfg + data/market.db 最新日清单）
2. 解析每只股票的行业代码（#TDXRSHY X前缀体系，与通达信终端一致）
   X10=一级行业, X1001=二级行业, X100101=细分行业
3. 三层合并行业字典：内置基准 -> 用户确认补充 -> 本地 incon.dat
4. 可选加载 scoring.yaml 的 L2 别名映射
5. 增量合并已有 list_date 与旧行业防回退保护，并输出新增/退市/变更明细报告
6. Docker 单文件 bind mount 安全写入与写入前完整性守卫
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime as _dt_cls, timedelta as _td_cls, timezone as _tz_cls
import errno
from zoneinfo import ZoneInfo as _ZoneInfo

try:
    _SH_TZ = _ZoneInfo("Asia/Shanghai")
except Exception:
    _SH_TZ = _tz_cls(_td_cls(hours=8))
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

try:
    from scripts.etl.windows_industry_pull import (
        atomic_write_bytes,
        parse_incon_tdxrshy,
        parse_tdxhy_bytes,
    )
except ImportError:
    _etl_dir = str(Path(__file__).resolve().parent)
    if _etl_dir not in sys.path:
        sys.path.insert(0, _etl_dir)
    from windows_industry_pull import (  # type: ignore
        atomic_write_bytes,
        parse_incon_tdxrshy,
        parse_tdxhy_bytes,
    )

# ── pytdx3 导入 ─────────────────────────────────────────────
try:
    from pytdx3.hq import TdxHq_API
    from pytdx3.params import TDXParams
except ImportError:
    _candidates = [
        Path(__file__).resolve().parent.parent / "pytdx3",
        Path(__file__).resolve().parent / "pytdx3",
    ]
    for _p in _candidates:
        if (_p / "pytdx3" / "hq.py").exists():
            sys.path.insert(0, str(_p))
            break
    from pytdx3.hq import TdxHq_API
    from pytdx3.params import TDXParams

try:
    import yaml  # type: ignore
except ModuleNotFoundError:
    yaml = None


def get_rshy_l1_name(tdx_code: str, mapping: dict) -> str:
    """从 X 前缀行业代码提取一级名称（取前3位 = X + 2位）"""
    if not tdx_code or len(tdx_code) < 3:
        return ""
    return mapping.get(tdx_code[:3], "")


def get_rshy_l2_name(tdx_code: str, mapping: dict) -> str:
    """从 X 前缀行业代码提取二级名称（取前5位 = X + 4位）"""
    if not tdx_code or len(tdx_code) < 5:
        return ""
    return mapping.get(tdx_code[:5], "")


def get_rshy_l3_name(tdx_code: str, mapping: dict) -> str:
    """从 X 前缀行业代码提取三级名称（取前7位 = X + 6位）"""
    if not tdx_code or len(tdx_code) < 7:
        return ""
    return mapping.get(tdx_code[:7], "")


# ── 通达信行情服务器列表 ────────────────────────────────────
TDX_SERVERS = [
    ("119.147.212.81", 7709),
    ("110.41.2.72", 7709),
    ("218.75.126.9", 7709),
    ("115.238.56.198", 7709),
    ("124.160.88.183", 7709),
    ("60.12.136.250", 7709),
    ("218.108.98.244", 7709),
    ("101.227.73.20", 7709),
    ("14.215.128.18", 7709),
]


def code_to_ts_code(code: str, market: int) -> str:
    """通达信 code + market → ts_code (000001 + 0 → 000001.SZ)"""
    code = str(code).strip().zfill(6)
    if market == 1:
        return f"{code}.SH"
    if code.startswith(("43", "83", "87", "88", "89", "92")):
        return f"{code}.BJ"
    return f"{code}.SZ"


def ts_code_to_market_code(ts_code: str) -> Optional[Tuple[int, str]]:
    """ts_code (000001.SZ / 600000.SH) → (market, 6位代码)"""
    parts = str(ts_code).strip().upper().split(".")
    if len(parts) != 2 or len(parts[0]) != 6:
        return None
    code, suffix = parts
    if suffix == "SH":
        return 1, code
    if suffix == "SZ":
        return 0, code
    return None


def is_a_share(code: str, market: int) -> bool:
    """判断是否为 A 股（排除基金、债券、权证等）"""
    if market == 0:  # 深圳
        return code.startswith(("00", "30"))
    return code.startswith(("60", "68"))


def load_incon_dat(incon_path: str) -> tuple:
    """
    从本地 incon.dat 文件解析行业映射（仅支持 #TDXRSHY X前缀体系）。
    返回: (l1_dict, l2_dict, l3_dict, prefix)
    """
    p = Path(incon_path)
    if not p.exists():
        print(f"[WARN] incon.dat 不存在: {incon_path}")
        return None, None, None, None

    data = p.read_bytes()
    l1, l2, l3 = parse_incon_tdxrshy(data)
    if l1:
        print(f"[INFO] 已加载 incon.dat #TDXRSHY: L1={len(l1)}  L2={len(l2)}  L3={len(l3)}")
        return l1, l2, l3, "X"

    print("[WARN] incon.dat 未找到 #TDXRSHY 段，行业名称将回退内置字典")
    return None, None, None, None


def _load_json_rshy_dict(path: Optional[str]) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str]]:
    """从 JSON 字典文件加载 {l1, l2, l3} 映射。"""
    if not path:
        return {}, {}, {}
    p = Path(path)
    if not p.exists():
        return {}, {}, {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, {}, {}
        l1 = {str(k).strip(): str(v).strip() for k, v in (data.get("l1") or {}).items() if str(k).strip() and str(v).strip()}
        l2 = {str(k).strip(): str(v).strip() for k, v in (data.get("l2") or {}).items() if str(k).strip() and str(v).strip()}
        l3 = {str(k).strip(): str(v).strip() for k, v in (data.get("l3") or {}).items() if str(k).strip() and str(v).strip()}
        return l1, l2, l3
    except Exception as e:
        print(f"[WARN] 读取 JSON 行业字典失败 ({path}): {e}")
        return {}, {}, {}


def load_merged_rshy_maps(
    incon_path: Optional[str] = None,
    overrides_path: Optional[str] = None,
    builtin_path: Optional[str] = None,
) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str], List[str]]:
    """
    三层合并 #TDXRSHY (X前缀) 行业字典，优先级从低到高：
      1) 内置基准字典 config/tdx_rshy_dict.json
      2) 用户确认的补充字典 data/tdx_rshy_overrides.json
      3) 上传/拉取的 incon.dat（最高优先级）
    """
    code_root = Path(__file__).resolve().parent.parent.parent
    env_root = os.environ.get("MIS_PROJECT_ROOT", "").strip()
    user_root = Path(env_root).expanduser().resolve() if env_root else code_root
    if builtin_path is None:
        user_builtin = user_root / "config" / "tdx_rshy_dict.json"
        builtin_path = str(user_builtin if user_builtin.is_file() else (code_root / "config" / "tdx_rshy_dict.json"))

    l1_map: Dict[str, str] = {}
    l2_map: Dict[str, str] = {}
    l3_map: Dict[str, str] = {}
    sources: List[str] = []

    b1, b2, b3 = _load_json_rshy_dict(builtin_path)
    if b1 or b2 or b3:
        l1_map.update(b1)
        l2_map.update(b2)
        l3_map.update(b3)
        sources.append("builtin")
        print(f"[INFO] 已加载内置 #TDXRSHY 字典: L1={len(b1)}  L2={len(b2)}  L3={len(b3)}")

    o1, o2, o3 = _load_json_rshy_dict(overrides_path)
    if o1 or o2 or o3:
        l1_map.update(o1)
        l2_map.update(o2)
        l3_map.update(o3)
        sources.append("overrides")
        print(f"[INFO] 已合并用户确认补充字典: L1={len(o1)}  L2={len(o2)}  L3={len(o3)}")

    if incon_path and Path(incon_path).exists():
        i1, i2, i3, _ = load_incon_dat(incon_path)
        if i1:
            l1_map.update(i1)
            l2_map.update(i2 or {})
            l3_map.update(i3 or {})
            sources.append("incon.dat")

    return l1_map, l2_map, l3_map, sources


def detect_unknown_x_codes(
    df_result: pd.DataFrame,
    l1_map: Dict[str, str],
    l2_map: Dict[str, str],
    l3_map: Dict[str, str],
    max_samples: int = 5,
) -> List[Dict[str, Any]]:
    """
    扫描本次 tdxhy.cfg 中的 X 前缀编码，识别字典中缺失的新编码，
    附带已知父级名称与代表成分股列表，供前端提示用户确认。
    """
    buckets: Dict[Tuple[str, str], List[Dict[str, str]]] = {}

    for _, row in df_result.iterrows():
        xc = str(row.get("tdx_code") or "").strip()
        if not xc.startswith("X"):
            continue
        ts_code = str(row.get("ts_code") or "").strip()
        name = str(row.get("name") or "").strip()
        stock_info = {"ts_code": ts_code, "name": name}

        if len(xc) >= 3 and xc[:3] not in l1_map:
            buckets.setdefault(("l1", xc[:3]), []).append(stock_info)
        if len(xc) >= 5 and xc[:5] not in l2_map:
            buckets.setdefault(("l2", xc[:5]), []).append(stock_info)
        if len(xc) >= 7 and xc[:7] not in l3_map:
            buckets.setdefault(("l3", xc[:7]), []).append(stock_info)

    unknowns: List[Dict[str, Any]] = []
    for (level, code), stocks in sorted(buckets.items(), key=lambda x: (x[0][0], x[0][1])):
        unknowns.append({
            "code": code,
            "level": level,
            "parent_l1": l1_map.get(code[:3], "") if len(code) >= 3 else "",
            "parent_l2": l2_map.get(code[:5], "") if len(code) >= 5 else "",
            "stock_count": len(stocks),
            "sample_stocks": stocks[:max_samples],
        })
    return unknowns


def detect_industry_changes(
    df_new: pd.DataFrame,
    existing_path: str,
    max_items: int = 200,
) -> Dict[str, Any]:
    """比对新旧行业分类，识别本次新增股票、清理退市股票及已有股票的行业变更明细。"""
    p = Path(existing_path)
    if not p.is_file():
        added_stocks = [
            {
                "ts_code": str(r.get("ts_code") or "").strip(),
                "name": str(r.get("name") or "").strip(),
                "tdx_l1": str(r.get("tdx_l1") or "").strip(),
                "tdx_l2": str(r.get("tdx_l2") or "").strip(),
            }
            for _, r in df_new.fillna("").iterrows()
            if str(r.get("ts_code") or "").strip()
        ]
        return {
            "added_count": len(added_stocks),
            "added_stocks": added_stocks[:max_items],
            "removed_count": 0,
            "removed_stocks": [],
            "changed_count": 0,
            "changes": [],
        }

    try:
        df_old = pd.read_csv(p, dtype=str).fillna("")
    except Exception:
        return {
            "added_count": 0,
            "added_stocks": [],
            "removed_count": 0,
            "removed_stocks": [],
            "changed_count": 0,
            "changes": [],
        }

    if "ts_code" not in df_old.columns:
        return {
            "added_count": 0,
            "added_stocks": [],
            "removed_count": 0,
            "removed_stocks": [],
            "changed_count": 0,
            "changes": [],
        }

    old_map: Dict[str, Tuple[str, str, str, str]] = {}
    for _, r in df_old.iterrows():
        code = str(r.get("ts_code") or "").strip()
        if code:
            old_map[code] = (
                str(r.get("name") or "").strip(),
                str(r.get("tdx_l1") or "").strip(),
                str(r.get("tdx_l2") or "").strip(),
                str(r.get("tdx_l3") or "").strip(),
            )

    new_codes: set[str] = set()
    added_stocks: List[Dict[str, str]] = []
    changes: List[Dict[str, str]] = []

    for _, r in df_new.fillna("").iterrows():
        code = str(r.get("ts_code") or "").strip()
        if not code:
            continue
        new_codes.add(code)
        n_name = str(r.get("name") or "").strip()
        nl1 = str(r.get("tdx_l1") or "").strip()
        nl2 = str(r.get("tdx_l2") or "").strip()
        nl3 = str(r.get("tdx_l3") or "").strip()
        if code not in old_map:
            added_stocks.append({
                "ts_code": code,
                "name": n_name,
                "tdx_l1": nl1,
                "tdx_l2": nl2,
            })
            continue
        _, ol1, ol2, ol3 = old_map[code]
        if (ol1, ol2, ol3) != (nl1, nl2, nl3) and (nl1 or nl2 or nl3):
            changes.append({
                "ts_code": code,
                "name": n_name,
                "old_l1": ol1,
                "old_l2": ol2,
                "old_l3": ol3,
                "new_l1": nl1,
                "new_l2": nl2,
                "new_l3": nl3,
            })

    removed_stocks: List[Dict[str, str]] = []
    for code in sorted(set(old_map.keys()) - new_codes):
        oname, ol1, ol2, _ = old_map[code]
        removed_stocks.append({
            "ts_code": code,
            "name": oname,
            "tdx_l1": ol1,
            "tdx_l2": ol2,
        })

    return {
        "added_count": len(added_stocks),
        "added_stocks": added_stocks[:max_items],
        "removed_count": len(removed_stocks),
        "removed_stocks": removed_stocks[:max_items],
        "changed_count": len(changes),
        "changes": changes[:max_items],
    }


def load_l2_alias_map(yaml_path: str) -> Dict[str, str]:
    """从 scoring.yaml 中读取 L2 别名映射"""
    if yaml is None:
        print("[YAML] 未安装 pyyaml，忽略 --yaml")
        return {}

    p = Path(yaml_path)
    if not p.exists():
        print(f"[YAML] 文件不存在：{yaml_path}，忽略别名映射")
        return {}

    with p.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not isinstance(data, dict):
        return {}

    alias_map: Dict[str, str] = {}
    for key in ("l2_aliases", "l2_alias_map"):
        section = data.get(key)
        if isinstance(section, dict):
            for k, v in section.items():
                alias_map[str(k).strip()] = str(v).strip()

    if alias_map:
        print(f"[YAML] 解析到别名映射：{len(alias_map)} 条")
    return alias_map


def _lookup_first_trade_dates(market_db_path: Optional[str], codes: List[str]) -> Dict[str, str]:
    """Bounded IN query to backfill list_date (YYYYMMDD) from market_raw_daily."""
    if not market_db_path or not codes:
        return {}
    p = Path(market_db_path)
    if not p.is_file():
        return {}
    result: Dict[str, str] = {}
    try:
        with closing(sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)) as conn:
            conn.execute("PRAGMA query_only=ON")
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_raw_daily'"
            ).fetchone():
                return {}
            for i in range(0, len(codes), 400):
                batch = codes[i : i + 400]
                ph = ",".join("?" for _ in batch)
                for ts_code, min_date in conn.execute(
                    f"SELECT ts_code, MIN(trade_date) FROM market_raw_daily WHERE ts_code IN ({ph}) GROUP BY ts_code",
                    batch,
                ):
                    if ts_code and min_date:
                        result[str(ts_code)] = str(min_date).replace("-", "")
    except sqlite3.Error as exc:
        print(f"[WARN] 从 market.db 回填 list_date 失败: {exc}")
    return result


def _load_confirmed_delisted_codes(market_db_path: Optional[str]) -> set[str]:
    """从权威 market_aggregate_run.excluded_delisting 及 market_aggregate_member 读取已核实退市证券集合。"""
    if not market_db_path or not os.path.isfile(market_db_path):
        return set()
    from datetime import datetime
    confirmed: set[str] = set()
    cutoff_day: Optional[str] = None
    try:
        conn = sqlite3.connect(Path(market_db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if r and r[0]
            }
            # 1) 权威来源：通过 market_aggregate_current.run_id = market_aggregate_run.id 精确读取当前正式运行回执
            active_run_id = None
            if "market_aggregate_run" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_aggregate_run)").fetchall()}
                pk_col = "id" if "id" in cols else ("run_id" if "run_id" in cols else None)
                if "payload" in cols:
                    row = None
                    if "market_aggregate_current" in tables and pk_col is not None:
                        cur_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_aggregate_current)").fetchall()}
                        if "run_id" in cur_cols:
                            order_c = "trade_date DESC" if "trade_date" in cur_cols else "rowid DESC"
                            cur_row = conn.execute(
                                f"SELECT run_id FROM market_aggregate_current ORDER BY {order_c} LIMIT 1"
                            ).fetchone()
                            if cur_row and cur_row[0]:
                                active_run_id = cur_row[0]
                                row = conn.execute(
                                    f"SELECT payload FROM market_aggregate_run WHERE {pk_col} = ? LIMIT 1",
                                    (active_run_id,),
                                ).fetchone()
                    if row is None and active_run_id is None:
                        order_col = "trade_date DESC" if "trade_date" in cols else ("as_of DESC" if "as_of" in cols else "rowid DESC")
                        row = conn.execute(f"SELECT payload FROM market_aggregate_run ORDER BY {order_col} LIMIT 1").fetchone()
                    if row and row[0]:
                        try:
                            run_info = json.loads(row[0])
                            if isinstance(run_info, dict):
                                run_day = str(run_info.get("trade_date") or "").strip()[:10]
                                cutoff_day = run_day or _dt_cls.now(_SH_TZ).strftime("%Y-%m-%d")
                                ex = run_info.get("confirmed_delisted")
                                if ex is None:
                                    ex = run_info.get("excluded_delisting") or []
                                if isinstance(ex, list):
                                    for item in ex:
                                        if isinstance(item, dict) and item.get("ts_code"):
                                            st = str(item.get("status") or item.get("reason") or "").strip().lower()
                                            eff = str(item.get("effective_date") or item.get("delisting_date") or "").strip()[:10]
                                            if eff and eff > cutoff_day:
                                                continue
                                            if item.get("delisting_confirmed") is True or (
                                                item.get("delisting_confirmed") is not False
                                                and st in ("delisted", "confirmed_delisted")
                                            ):
                                                confirmed.add(str(item["ts_code"]).strip())
                                        elif isinstance(item, str) and item.strip() and "confirmed_delisted" in run_info:
                                            confirmed.add(item.strip())
                        except Exception:
                            pass
            # 1b) 持久化的已核实摘牌证据表（market_aggregate_delisting），严格按生效日期 <= 评估日期筛选
            if "market_aggregate_delisting" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_aggregate_delisting)").fetchall()}
                if "ts_code" in cols and "effective_date" in cols:
                    eff_cutoff = locals().get("cutoff_day") or _dt_cls.now(_SH_TZ).strftime("%Y-%m-%d")
                    for (ts_code,) in conn.execute(
                        "SELECT DISTINCT ts_code FROM market_aggregate_delisting WHERE effective_date IS NOT NULL AND substr(effective_date, 1, 10) <= ?",
                        (eff_cutoff,),
                    ).fetchall():
                        if ts_code:
                            confirmed.add(str(ts_code).strip())
            # 2) 兼容 market_aggregate_member（当存在 active_run_id 与 run_id 列时仅限定到该正式运行）
            if "market_aggregate_member" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_aggregate_member)").fetchall()}
                if "ts_code" in cols and "payload" in cols:
                    if active_run_id is not None and "run_id" in cols:
                        mem_rows = conn.execute(
                            "SELECT ts_code, payload FROM market_aggregate_member WHERE run_id = ?",
                            (active_run_id,),
                        ).fetchall()
                    else:
                        mem_rows = conn.execute(
                            "SELECT ts_code, payload FROM market_aggregate_member"
                        ).fetchall()
                    for ts_code, payload_text in mem_rows:
                        if not ts_code or not payload_text:
                            continue
                        try:
                            info = json.loads(payload_text)
                        except Exception:
                            continue
                        if isinstance(info, dict):
                            st = str(info.get("status") or info.get("state") or "").strip().lower()
                            if st == "delisted" or info.get("delisted") is True:
                                confirmed.add(str(ts_code))
            if "market_aggregate_members" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(market_aggregate_members)").fetchall()}
                if "ts_code" in cols and "status" in cols:
                    for (ts_code,) in conn.execute(
                        "SELECT DISTINCT ts_code FROM market_aggregate_members WHERE lower(COALESCE(status, '')) = 'delisted'"
                    ).fetchall():
                        if ts_code:
                            confirmed.add(str(ts_code))
        finally:
            conn.close()
    except Exception:
        return set()
    return confirmed


def merge_existing_data(
    df_new: pd.DataFrame,
    existing_path: str,
    market_db_path: Optional[str] = None,
) -> pd.DataFrame:
    """增量合并：保留已有 list_date、逐列防回退，并对在线/兜底共用候选删股审查（未核实退市则保留）。"""
    df_merged = df_new.copy()
    p = Path(existing_path)
    if p.is_file():
        try:
            df_old = pd.read_csv(p, dtype=str).fillna("")
            if "ts_code" in df_old.columns:
                old_by_code = df_old.drop_duplicates("ts_code").set_index("ts_code").to_dict("index")
                if "list_date" in df_old.columns:
                    df_merged["list_date"] = df_merged.apply(
                        lambda row: (old_by_code.get(row["ts_code"], {}).get("list_date") or "").strip()
                        or ("" if pd.isna(row.get("list_date")) else str(row.get("list_date") or "").strip()),
                        axis=1,
                    )
                # 防回退：逐列保护 tdx_l1/tdx_l2/tdx_l3/anchor_industry，防止二级/三级或锚点被空值覆盖
                for idx, row in df_merged.iterrows():
                    prev = old_by_code.get(row["ts_code"])
                    if not prev:
                        continue
                    for col in ("tdx_l1", "tdx_l2", "tdx_l3", "anchor_industry"):
                        if col not in df_merged.columns:
                            continue
                        cur_val = "" if pd.isna(row.get(col)) else str(row.get(col) or "").strip()
                        if not cur_val:
                            prev_val = str(prev.get(col) or "").strip()
                            if prev_val:
                                df_merged.at[idx, col] = prev_val

                # 在线与兜底共用候选删股审查：缺席旧证券若未在权威退市表中核实退市，一律保留原行并记录删留依据
                new_codes = set(df_merged["ts_code"].astype(str))
                candidate_missing = [c for c in old_by_code.keys() if c not in new_codes]
                delisted_removed: list[str] = []
                unconfirmed_codes: list[str] = []
                if candidate_missing:
                    confirmed_delisted = _load_confirmed_delisted_codes(market_db_path)
                    delisted_removed = [c for c in candidate_missing if c in confirmed_delisted]
                    unconfirmed_codes = [c for c in candidate_missing if c not in confirmed_delisted]
                    if unconfirmed_codes:
                        preserved_rows = []
                        for code in unconfirmed_codes:
                            prev = old_by_code[code]
                            row_dict = {col: prev.get(col, "") for col in df_merged.columns}
                            row_dict["ts_code"] = code
                            preserved_rows.append(row_dict)
                        df_merged = pd.concat([df_merged, pd.DataFrame(preserved_rows)], ignore_index=True)
                        print(
                            f"[MERGE] 保留 {len(unconfirmed_codes)} 只未核实退市的既有证券"
                            f"（已核实退市移除 {len(delisted_removed)} 只）"
                        )
                df_merged.attrs["retention_audit"] = {
                    "delisted_removed_codes": sorted(delisted_removed),
                    "unconfirmed_preserved_codes": sorted(unconfirmed_codes),
                }
        except Exception as exc:
            print(f"[WARN] 读取旧行业 CSV 合并失败: {exc}")

    # 补充仍缺失的 list_date
    missing_date_codes = [
        str(row["ts_code"])
        for _, row in df_merged.iterrows()
        if pd.isna(row.get("list_date")) or not str(row.get("list_date") or "").strip()
    ]
    if missing_date_codes and market_db_path:
        inferred_dates = _lookup_first_trade_dates(market_db_path, missing_date_codes)
        if inferred_dates:
            df_merged["list_date"] = df_merged.apply(
                lambda row: (
                    inferred_dates.get(str(row["ts_code"]), "")
                    if (pd.isna(row.get("list_date")) or not str(row.get("list_date") or "").strip())
                    else str(row.get("list_date") or "").strip()
                ),
                axis=1,
            )

    return df_merged


def _write_csv_bind_mount_safe(df_out: pd.DataFrame, output_path: str) -> None:
    """兼容 Docker 单文件 bind mount 及只读父目录的安全写入（EBUSY/EXDEV/PermissionError 回退 shutil.copyfile）。"""
    import tempfile

    out = Path(output_path)
    if out.is_dir():
        raise IsADirectoryError(f"目标路径被 Docker 误挂载为目录: {output_path}")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out.with_name(f"{out.name}.tmp")
    used_fallback_tmp = False
    try:
        try:
            df_out.to_csv(tmp_path, index=False, encoding="utf-8-sig")
        except PermissionError:
            # 容器以非 root 运行时，/app 可能为 root 只读，而单文件 bind mount 目标自身可写
            fd, fallback_name = tempfile.mkstemp(prefix="industry_sync_", suffix=".csv")
            os.close(fd)
            tmp_path = Path(fallback_name)
            used_fallback_tmp = True
            df_out.to_csv(tmp_path, index=False, encoding="utf-8-sig")

        if used_fallback_tmp:
            shutil.copyfile(tmp_path, out)
        else:
            try:
                os.replace(tmp_path, out)
            except OSError as exc:
                if exc.errno not in (errno.EBUSY, errno.EXDEV, errno.EACCES, errno.EPERM):
                    raise
                shutil.copyfile(tmp_path, out)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _fetch_online_pytdx3(tdxhy_cache_path: Optional[str] = None) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Try connecting to TDX servers to fetch A-share roster and tdxhy.cfg."""
    api = TdxHq_API()
    connected = False
    for ip, port in TDX_SERVERS:
        try:
            if api.connect(ip, port):
                print(f"[CONN] 已连接: {ip}:{port}")
                connected = True
                break
        except Exception as e:
            print(f"[CONN] {ip}:{port} 连接失败: {e}")

    if not connected:
        raise ConnectionError("无法连接任何通达信服务器")

    try:
        print("[STEP 1] 获取股票列表...")
        all_stocks = []
        for market in [TDXParams.MARKET_SZ, TDXParams.MARKET_SH]:
            count = api.get_security_count(market)
            mkt_name = "SZ" if market == 0 else "SH"
            print(f"  {mkt_name}: {count} 只")
            for start in range(0, count, 1000):
                stocks = api.get_security_list(market, start)
                if stocks:
                    for s in stocks:
                        s["market"] = market
                    all_stocks.extend(stocks)

        df_stocks = pd.DataFrame(all_stocks)
        df_a = df_stocks[
            df_stocks.apply(lambda r: is_a_share(r["code"], r["market"]), axis=1)
        ].copy()
        print(f"  A 股筛选后: {len(df_a)} 只")

        print("[STEP 2] 下载行业分类配置 tdxhy.cfg...")
        content = api.get_report_file_by_size("tdxhy.cfg")
        industry_records = parse_tdxhy_bytes(content)
        if not industry_records:
            raise ValueError("在线下载 tdxhy.cfg 为空")
        if tdxhy_cache_path and len(industry_records) >= 4000 and not Path(tdxhy_cache_path).is_file():
            try:
                atomic_write_bytes(Path(tdxhy_cache_path), content)
                print(f"[INFO] 已缓存 tdxhy.cfg 到 {tdxhy_cache_path}")
            except OSError as exc:
                print(f"[WARN] 缓存 tdxhy.cfg 失败: {exc}")

        df_industry = pd.DataFrame(industry_records)
        print(f"  行业配置: {len(df_industry)} 条记录")
        return df_a, df_industry
    finally:
        api.disconnect()


def _load_local_roster_and_tdxhy(
    market_db_path: Optional[str],
    tdxhy_fallback_path: Optional[str],
    existing_csv_path: str,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Fallback roster from market.db latest active day + local cached tdxhy.cfg."""
    if not tdxhy_fallback_path or not Path(tdxhy_fallback_path).is_file():
        raise FileNotFoundError(f"本地兜底 tdxhy.cfg 不存在: {tdxhy_fallback_path}")
    if not market_db_path or not Path(market_db_path).is_file():
        raise FileNotFoundError(f"本地兜底 market.db 不存在: {market_db_path}")

    hy_bytes = Path(tdxhy_fallback_path).read_bytes()
    industry_records = parse_tdxhy_bytes(hy_bytes)
    if not industry_records:
        raise ValueError(f"本地 tdxhy.cfg 解析为空: {tdxhy_fallback_path}")
    df_industry = pd.DataFrame(industry_records)

    old_names: Dict[str, str] = {}
    if Path(existing_csv_path).is_file():
        try:
            df_old = pd.read_csv(existing_csv_path, dtype=str).fillna("")
            if "ts_code" in df_old.columns and "name" in df_old.columns:
                old_names = dict(zip(df_old["ts_code"], df_old["name"]))
        except Exception:
            pass

    hs_cond = "(ts_code LIKE '%.SH' OR ts_code LIKE '%.SZ')"
    stock_rows: List[Dict[str, Any]] = []
    with closing(
        sqlite3.connect(Path(market_db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
    ) as conn:
        conn.execute("PRAGMA query_only=ON")
        latest_row = conn.execute(
            f"SELECT MAX(trade_date) FROM market_raw_daily WHERE {hs_cond}"
        ).fetchone()
        latest_date = str(latest_row[0]) if latest_row and latest_row[0] else ""
        if not latest_date:
            raise ValueError("market.db market_raw_daily 无行情日期，无法兜底生成股票列表")

        traded_codes = {
            str(r[0])
            for r in conn.execute(
                f"SELECT ts_code FROM market_raw_daily WHERE trade_date=? AND {hs_cond}",
                (latest_date,),
            )
            if r[0]
        }
        rec_names: Dict[str, str] = {}
        has_records = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone()
        )
        if has_records:
            for ts_code, payload_text in conn.execute(
                f"SELECT ts_code, payload FROM records WHERE source='daily' AND source_key=? AND {hs_cond}",
                (latest_date.replace("-", ""),),
            ):
                if not ts_code:
                    continue
                name = ""
                try:
                    parsed = json.loads(payload_text) if payload_text else {}
                    if isinstance(parsed, dict):
                        name = str(parsed.get("name") or "").strip()
                except ValueError:
                    pass
                rec_names[str(ts_code)] = name

        # 本地兜底仅使用最新日实际成交与官网 records 作为新清单；
        # 其余缺席旧证券的删留审查与审计统一交由 merge_existing_data() 完成（在线与兜底共用同一套审查与报告记录）。
        all_codes = sorted(traded_codes | set(rec_names.keys()))
        for ts_code in all_codes:
            parsed_mc = ts_code_to_market_code(ts_code)
            if not parsed_mc:
                continue
            market, code = parsed_mc
            if not is_a_share(code, market):
                continue
            stock_rows.append({
                "market": market,
                "code": code,
                "name": rec_names.get(ts_code) or old_names.get(ts_code, ""),
            })

    if not stock_rows:
        raise ValueError("本地兜底未获取到任何沪深 A 股")

    df_a = pd.DataFrame(stock_rows)
    print(f"[FALLBACK] 本地 market.db ({latest_date}) + tdxhy.cfg 加载 {len(df_a)} 只 A 股")
    return df_a, df_industry


def sync_industry(
    incon_path: Optional[str] = None,
    yaml_path: Optional[str] = None,
    output_path: str = "stock_industry_base.csv",
    skip_bj: bool = True,
    overrides_path: Optional[str] = None,
    builtin_path: Optional[str] = None,
    report_path: Optional[str] = None,
    tdxhy_fallback_path: Optional[str] = None,
    market_db_path: Optional[str] = None,
    min_stocks: int = 4500,
) -> dict:
    """
    同步全市场行业分类数据。
    优先走 pytdx3 在线主站；不可达时自动回退本地 tdxhy.cfg + market.db。
    """
    roster_source = "pytdx3_online"
    try:
        df_a, df_industry = _fetch_online_pytdx3(tdxhy_cache_path=tdxhy_fallback_path)
        # 若在线个别股票 tdx_code 缺失而本地 tdxhy.cfg 存在，补齐缺失的 tdx_code
        if tdxhy_fallback_path and Path(tdxhy_fallback_path).is_file():
            try:
                local_hy = parse_tdxhy_bytes(Path(tdxhy_fallback_path).read_bytes())
                if local_hy:
                    df_local_hy = pd.DataFrame(local_hy)
                    df_industry = (
                        pd.concat(
                            [
                                df_industry.assign(_priority=0),
                                df_local_hy.assign(_priority=1),
                            ],
                            ignore_index=True,
                        )
                        .assign(_non_empty=lambda d: d["tdx_code"].fillna("").str.strip() != "")
                        .sort_values(
                            ["_non_empty", "_priority"],
                            ascending=[False, True],
                            kind="mergesort",
                        )
                        .drop_duplicates(subset=["market", "code"], keep="first")
                        .drop(columns=["_non_empty", "_priority"])
                    )
            except Exception as exc:
                print(f"[WARN] 读取本地 tdxhy.cfg 补充映射失败: {exc}")
    except Exception as online_exc:
        print(f"[WARN] 通达信在线通道不可用 ({online_exc})，尝试本地 tdxhy.cfg + market.db 兜底...")
        try:
            df_a, df_industry = _load_local_roster_and_tdxhy(
                market_db_path=market_db_path,
                tdxhy_fallback_path=tdxhy_fallback_path,
                existing_csv_path=output_path,
            )
            roster_source = "local_fallback"
        except Exception as fallback_exc:
            return {
                "status": "error",
                "message": f"通达信在线拉取失败 ({online_exc})，且本地兜底失败 ({fallback_exc})",
            }

    try:
        # ── 3. 合并股票列表与行业分类 ──
        df_result = df_a.merge(df_industry, on=["market", "code"], how="left")

        # ── 4. 解析行业名称（三层字典：内置基准 → 用户确认补充 → 上传/拉取 incon.dat） ──
        print("[STEP 3] 解析行业名称...")
        l1_map, l2_map, l3_map, dict_sources = load_merged_rshy_maps(
            incon_path=incon_path,
            overrides_path=overrides_path,
            builtin_path=builtin_path,
        )

        if not l1_map:
            msg = "未找到可用的 #TDXRSHY 行业字典（内置字典与 incon.dat 均不可用），行业同步已中止。"
            print(f"  ⚠ {msg}")
            return {"status": "error", "message": msg}

        df_result["ts_code"] = df_result.apply(
            lambda r: code_to_ts_code(r["code"], r["market"]), axis=1
        )
        if skip_bj:
            n_before = len(df_result)
            df_result = df_result[~df_result["ts_code"].str.endswith(".BJ")]
            print(f"[FILTER] 跳过北交所: {n_before - len(df_result)} 条")

        unknown_codes = detect_unknown_x_codes(df_result, l1_map, l2_map, l3_map)
        if unknown_codes:
            print(f"  ⚠ 检测到 {len(unknown_codes)} 个未知 X 行业编码，需用户确认或上传新版 incon.dat")

        df_result["industry_l1"] = df_result["tdx_code"].apply(
            lambda x: get_rshy_l1_name(str(x), l1_map) if pd.notna(x) else ""
        )
        df_result["industry_l2"] = df_result["tdx_code"].apply(
            lambda x: get_rshy_l2_name(str(x), l2_map) if pd.notna(x) else ""
        )
        df_result["industry_l3"] = df_result["tdx_code"].apply(
            lambda x: get_rshy_l3_name(str(x), l3_map) if pd.notna(x) else ""
        )

        # ── 5. 构建输出 DataFrame ──
        df_result["tdx_l1"] = df_result["industry_l1"]
        df_result["tdx_l2"] = df_result["industry_l2"]
        df_result["tdx_l3"] = df_result["industry_l3"]

        alias_map: Dict[str, str] = {}
        if yaml_path:
            alias_map = load_l2_alias_map(yaml_path)

        def map_anchor(l2: Any) -> Optional[str]:
            if pd.isna(l2) or not str(l2).strip():
                return None
            k = str(l2).strip()
            return alias_map.get(k, k)

        df_result["anchor_industry"] = df_result["tdx_l2"].map(map_anchor)
        df_result["list_date"] = pd.NA

        df_out = df_result[
            ["ts_code", "name", "tdx_l1", "tdx_l2", "tdx_l3", "anchor_industry", "list_date"]
        ].copy()
        df_out = df_out.dropna(subset=["ts_code"])
        df_out = df_out.drop_duplicates("ts_code").sort_values("ts_code").reset_index(drop=True)

        # ── 6. 增量合并与防回退（先合并旧行业防回退与 list_date，再做变更比对与写入守卫） ──
        df_out = merge_existing_data(df_out, output_path, market_db_path=market_db_path)

        # 写入前完整性守卫：防止异常结果覆盖正式行业表
        if len(df_out) < min_stocks:
            msg = f"同步结果仅 {len(df_out)} 只股票（低于安全下限 {min_stocks}），已拒绝覆盖 {output_path}"
            print(f"❌ {msg}")
            return {"status": "error", "message": msg}
        if len(df_out) > 0:
            non_empty_ratio = float((df_out["tdx_l1"].fillna("").str.strip() != "").mean())
            if non_empty_ratio < 0.90:
                msg = (
                    f"一级行业非空率仅 {non_empty_ratio:.1%}（低于 90% 安全下限），"
                    f"请检查 incon.dat 或 tdxhy.cfg，已拒绝覆盖 {output_path}"
                )
                print(f"❌ {msg}")
                return {"status": "error", "message": msg}
            l2_ratio = float((df_out["tdx_l2"].fillna("").str.strip() != "").mean())
            if l2_ratio < 0.80:
                msg = (
                    f"二级行业非空率仅 {l2_ratio:.1%}（低于 80% 安全下限），"
                    f"请检查 incon.dat 或 tdxhy.cfg，已拒绝覆盖 {output_path}"
                )
                print(f"❌ {msg}")
                return {"status": "error", "message": msg}

        diff_info = detect_industry_changes(df_out, output_path)
        if diff_info["changed_count"] > 0 or diff_info["added_count"] > 0 or diff_info["removed_count"] > 0:
            print(
                f"[DIFF] 新增 {diff_info['added_count']} 只，清理退市 {diff_info['removed_count']} 只，"
                f"行业变更 {diff_info['changed_count']} 只"
            )

        _write_csv_bind_mount_safe(df_out, output_path)

        n_stocks = len(df_out)
        n_l1 = int(df_out["tdx_l1"].replace("", pd.NA).dropna().nunique())
        n_l2 = int(df_out["tdx_l2"].replace("", pd.NA).dropna().nunique())
        n_l3 = int(df_out["tdx_l3"].replace("", pd.NA).dropna().nunique())

        msg = (
            f"同步完成: {n_stocks} 只股票, {n_l1} 个一级行业, {n_l2} 个二级行业, {n_l3} 个细分行业"
            f"（新增 {diff_info['added_count']}，退市清理 {diff_info['removed_count']}，"
            f"行业变更 {diff_info['changed_count']}，未知编码 {len(unknown_codes)}）"
        )
        print(f"\n✅ {msg}")
        print(f"   输出: {output_path}")

        retention_audit = df_out.attrs.get("retention_audit") if hasattr(df_out, "attrs") else None
        report = {
            "status": "success",
            "message": msg,
            "roster_source": roster_source,
            "dict_sources": dict_sources,
            "stocks": n_stocks,
            "industries_l1": n_l1,
            "industries_l2": n_l2,
            "industries_l3": n_l3,
            "added_count": diff_info["added_count"],
            "added_stocks": diff_info["added_stocks"],
            "removed_count": diff_info["removed_count"],
            "removed_stocks": diff_info["removed_stocks"],
            "changed_count": diff_info["changed_count"],
            "changes": diff_info["changes"],
            "unknown_codes": unknown_codes,
            "delisted_removed_codes": (retention_audit or {}).get("delisted_removed_codes", []),
            "unconfirmed_preserved_codes": (retention_audit or {}).get("unconfirmed_preserved_codes", []),
        }
        if report_path:
            _write_json_atomic(Path(report_path), report)

        return report

    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


# ── CLI 入口 ──

def main():
    ap = argparse.ArgumentParser(
        description="通过 pytdx3（或本地 tdxhy.cfg + market.db 兜底）同步行业分类数据"
    )
    ap.add_argument("--incon", default="", help="本地 incon.dat 文件路径")
    ap.add_argument("--yaml", default="", help="scoring.yaml 路径，用于读取 L2 别名映射")
    ap.add_argument("--out", default="stock_industry_base.csv", help="输出 CSV 文件")
    ap.add_argument("--skip-bj", type=int, default=1, help="是否跳过北交所（默认 1=跳过）")
    ap.add_argument("--overrides", default="", help="用户手动确认的补充字典 JSON 路径")
    ap.add_argument("--report", default="", help="同步报告 JSON 输出路径")
    ap.add_argument("--tdxhy-fallback", default="", help="本地缓存 tdxhy.cfg 路径（用于兜底或补充）")
    ap.add_argument("--market-db", default="", help="只读 market.db 路径（用于本地兜底与补齐 list_date）")
    ap.add_argument("--min-stocks", type=int, default=4500, help="写入前最小股票数安全下限")
    args = ap.parse_args()
    result = sync_industry(
        incon_path=args.incon or None,
        yaml_path=args.yaml or None,
        output_path=args.out,
        skip_bj=bool(args.skip_bj),
        overrides_path=args.overrides or None,
        report_path=args.report or None,
        tdxhy_fallback_path=args.tdxhy_fallback or None,
        market_db_path=args.market_db or None,
        min_stocks=args.min_stocks,
    )
    if result["status"] != "success":
        print(f"❌ {result['message']}")
        sys.exit(1)


if __name__ == "__main__":
    main()
